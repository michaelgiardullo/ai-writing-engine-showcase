"""Local, identity-scoped document removal. Caller holds submission and worker locks."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Literal

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from pydantic import BaseModel, ConfigDict, model_validator

from src.extraction.fingerprint import fingerprint
from src.jobs.schemas import DocumentReference
from src.jobs.store import REMOVAL_PENDING


class RemovalConflict(ValueError):
    pass


class RemovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: DocumentReference
    confirmation: str

    @model_validator(mode="after")
    def validate_confirmation(self):
        if self.document.collection not in ("craft", "screenplays") or self.confirmation != self.document.filename:
            raise ValueError("Confirm the exact source filename and collection")
        return self


class RemovalResult(BaseModel):
    collection: Literal["craft", "screenplays"]
    filename: str
    sha256: str
    knowledge_rows_removed: int
    passage_vectors_removed: int
    local_export_updated: bool
    archived_locally: bool = True


def receipt_path(settings, collection, sha256):
    return settings.data_root / ".builder-trash" / collection / sha256 / "receipt.json"


def receipt_state(settings, collection, sha256):
    path = receipt_path(settings, collection, sha256)
    if not path.is_file():
        return None
    if path.is_symlink():
        raise RemovalConflict("Removal receipt is linked; check local storage")
    value = json.loads(path.read_text())
    if value.get("collection") != collection or value.get("sha256") != sha256 or value.get("state") not in ("pending", "complete"):
        raise RemovalConflict("Removal receipt identity is invalid")
    return value


def pending_removal(settings, collection, sha256):
    receipt = receipt_state(settings, collection, sha256)
    return receipt is not None and receipt["state"] == "pending"


def legacy_removed(settings, collection, sha256):
    receipt = receipt_state(settings, collection, sha256)
    return receipt is not None and receipt["state"] == "complete"


@contextmanager
def idle_worker_lock(runtime):
    with runtime.worker_lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RemovalConflict("The ingestion worker is still active. Pause or cancel the job, then retry Delete when the worker is idle.") from error
        yield


def verify_pdf(path, sha256):
    if path.is_symlink() or not path.is_file():
        raise RemovalConflict("The selected source is missing or linked")
    with path.open("rb") as stream:
        if fingerprint(stream) != sha256:
            raise RemovalConflict("The selected PDF has changed; nothing was removed")


def ordinary_directory(path):
    if path.is_symlink():
        raise RemovalConflict("Removal storage must not be a symbolic link")
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise RemovalConflict("Removal storage is not a directory")


def write_receipt(path, value):
    # Atomic publication; keep retry evidence local.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".receipt-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def refresh_export(settings, collection, dsn, env):
    folder = settings.data_root / "databases"
    ordinary_directory(folder)
    fd, name = tempfile.mkstemp(dir=folder, prefix=".removal-", suffix=".dump")
    os.close(fd)
    temporary = Path(name)
    try:
        subprocess.run(["pg_dump", "-Fc", "-f", str(temporary), dsn], env=env,
                       check=True, capture_output=True, timeout=300)
        subprocess.run(["pg_restore", "-l", str(temporary)], env=env,
                       check=True, capture_output=True, timeout=30)
        temporary.replace(folder / (collection + ".dump"))
    finally:
        temporary.unlink(missing_ok=True)


def remove_index(runtime, document):
    env = runtime.environment()
    prefix = "craft" if document.collection == "craft" else "screenplay"
    dsn = env.get("CRAFT_DSN" if document.collection == "craft" else "SCREENPLAY_DSN")
    if not dsn:
        raise RemovalConflict("The selected knowledge database is not configured")
    options = conninfo_to_dict(dsn).get("options", env.get("PGOPTIONS", ""))
    docs, knowledge, vectors = [sql.Identifier(prefix + suffix) for suffix in
                                ("_documents", "_knowledge", "_passage_vectors")]
    with psycopg.connect(dsn, options=options, connect_timeout=5, autocommit=True) as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (prefix + "_incremental",)).fetchone()[0]:
            raise RemovalConflict("This collection is being modified. Retry after ingestion finishes.")
        with conn.transaction():
            exists = conn.execute("SELECT to_regclass(%s)", (prefix + "_documents",)).fetchone()[0]
            if not exists:
                return 0, 0, False
            rows = conn.execute(sql.SQL("SELECT document_id,filename FROM {} WHERE source_sha256=%s FOR UPDATE").format(docs),
                                (document.sha256,)).fetchall()
            if len(rows) > 1 or (rows and rows[0][1] != document.filename):
                raise RemovalConflict("Database source identity is ambiguous or has a different filename")
            k = v = 0
            if rows:
                key = rows[0][0]
                if conn.execute("SELECT to_regclass(%s)", (prefix + "_passage_vectors",)).fetchone()[0]:
                    v = conn.execute(sql.SQL("DELETE FROM {} WHERE document_id=%s").format(vectors), (key,)).rowcount
                k = conn.execute(sql.SQL("DELETE FROM {} WHERE document_id=%s").format(knowledge), (key,)).rowcount
                if conn.execute(sql.SQL("DELETE FROM {} WHERE document_id=%s AND source_sha256=%s").format(docs),
                                (key, document.sha256)).rowcount != 1:
                    raise RemovalConflict("Selected document changed during removal")
        # Same advisory lock remains held until the verified replacement export is published.
        refresh_export(runtime.settings, document.collection, dsn, env)
        return k, v, True


def remove_document(runtime, store, document, job=None):
    """Idempotent cleanup after explicit confirmation. Never delete unrelated rows."""
    settings = runtime.settings
    collection = settings.get_collection_path(document.collection)
    if collection.is_symlink():
        raise RemovalConflict("Linked collections cannot be removed through Builder")
    source = collection / document.filename
    receipt = receipt_path(settings, document.collection, document.sha256)
    prior = receipt_state(settings, document.collection, document.sha256)
    archive = receipt.parent / "source.pdf"
    job_id = str(job.job_id) if job else None
    if job and (job.document != document or job.status.value in ("queued", "running")):
        raise RemovalConflict("Stop the selected job before removing it")
    if source.exists() or source.is_symlink():
        verify_pdf(source, document.sha256)
        # A duplicate physical source with the same hash could expose a stale inventory.
        for path in collection.iterdir():
            if path == source or path.is_symlink() or not path.is_file() or path.suffix.lower() != ".pdf":
                continue
            with path.open("rb") as stream:
                if fingerprint(stream) == document.sha256:
                    raise RemovalConflict("Another PDF has identical content; resolve the duplicate before removing")
    else:
        if not prior or prior.get("filename") != document.filename or prior.get("job_id") != job_id:
            raise RemovalConflict("The selected source is unavailable")
        verify_pdf(archive, document.sha256)
    for folder in (settings.data_root / ".builder-trash", receipt.parent.parent, receipt.parent):
        ordinary_directory(folder)
    if archive.exists() or archive.is_symlink():
        verify_pdf(archive, document.sha256)
    checkpoint = store.database.parent / "ingestion" / job_id if job else None
    checkpoint_archive = None
    if checkpoint is not None:
        trash = store.database.parent / ".builder-trash"
        ordinary_directory(trash)
        ordinary_directory(trash / "checkpoints")
        checkpoint_archive = trash / "checkpoints" / job_id
        if checkpoint.parent.is_symlink() or checkpoint.is_symlink() or checkpoint_archive.is_symlink() or (checkpoint.exists() and checkpoint_archive.exists()):
            raise RemovalConflict("Checkpoint storage is linked or ambiguous")
    if prior and prior["state"] == "pending" and (prior.get("filename"),prior.get("job_id")) != (document.filename,job_id):
        raise RemovalConflict("A different removal of this source is pending")
    record = {"collection":document.collection, "filename":document.filename, "sha256":document.sha256,
              "job_id":job_id, "state":"pending"}
    write_receipt(receipt, record)
    if job:
        store.mark_removal(job.job_id, REMOVAL_PENDING)
    # If the database or export fails, leave the source/job available for an explicit retry.
    k,v,exported = remove_index(runtime, document)
    if checkpoint is not None and checkpoint.exists():
        checkpoint.replace(checkpoint_archive)
    if source.exists():
        verify_pdf(source, document.sha256)
        if archive.exists():
            verify_pdf(archive, document.sha256)
            source.unlink()
        else:
            source.replace(archive)
    write_receipt(receipt, {**record,"state":"complete"})
    if job:
        store.remove(job.job_id, document)
    return RemovalResult(collection=document.collection, filename=document.filename, sha256=document.sha256,
                         knowledge_rows_removed=k, passage_vectors_removed=v, local_export_updated=exported)
