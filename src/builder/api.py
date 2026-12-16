"""One explicit Builder action saves a PDF and schedules its managed processing."""
import json
from pathlib import Path
from uuid import UUID
import subprocess
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import ValidationError
import psycopg

from src.builder.runtime import BuilderUnavailable, runtime_for, pause_unstarted
from src.builder.schemas import BuilderDocument, BuilderRuntimeStatus, BuilderSubmission
from src.config import Settings
from src.extraction.fingerprint import fingerprint
from src.extraction.pdf import PDFExtractor
from src.extraction.pdf_validator import PDFValidator
from src.inventory import CorpusInventory
from src.jobs.schemas import DocumentReference, JobCreate, JobStatus
from src.jobs.store import JobAlreadyExistsError, JobStore
from src.knowledge.screenplay_metadata import FilmMetadata
from src.registry import DocumentRegistry
from src.builder.removal import (RemovalRequest, RemovalResult, RemovalConflict, idle_worker_lock,
                                 remove_document, pending_removal)
from src.jobs.store import CANCEL_REQUEST, REMOVAL_PENDING

router = APIRouter(prefix="/builder", tags=["builder"])


def get_builder_runtime():
    """Injectable runtime; construction performs no probes or writes."""
    return runtime_for(Settings())


@router.get("/runtime", response_model=BuilderRuntimeStatus)
def builder_runtime(runtime=Depends(get_builder_runtime), refresh: bool = False):
    return runtime.status(force=refresh)


def film_metadata(collection, raw):
    if collection == "craft":
        if raw not in (None, "", "null"):
            raise ValueError("Film metadata is only accepted for screenplays.")
        return None
    if not raw:
        raise ValueError("Enter the film title, release year and at least one genre.")
    film = FilmMetadata.model_validate_json(raw)
    if not film.title.strip() or len(film.title.strip()) > 200:
        raise ValueError("Enter a film title between 1 and 200 characters.")
    return film.model_copy(update={"title": film.title.strip()})


def same_film(left, right):
    if left is None or right is None:
        return left is right
    return (left.title, left.release_year, set(left.genre)) == (right.title, right.release_year, set(right.genre))


def find_source(settings, collection, sha256):
    """Match source bytes without following collection symlinks."""
    for path in PDFExtractor(settings.get_collection_path(collection)).find_pdfs():
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            if fingerprint(stream) == sha256:
                return path
    return None


def activate(runtime, job, store):
    try:
        runtime.activate(job.job_id, store)
    except Exception as error:
        # A saved source/job must remain visible and resumable if activation
        # fails after registration. Never let a retry silently start it again.
        pause_unstarted(store, job.job_id,
                        "Builder could not activate this job. Resume it after checking processing readiness.")
        raise BuilderUnavailable("The document was saved, but processing could not start. Its paused job is available in Builder.") from error


@router.post("/documents", response_model=BuilderSubmission, status_code=202)
def build_document(
    file: UploadFile = File(...),
    collection: Literal["craft", "screenplays"] = Form(...),
    film: str | None = Form(None),
    runtime=Depends(get_builder_runtime),
):
    """Validate, save and activate one document; identical retries reuse its job."""
    try:
        runtime.require_enabled()
        metadata = film_metadata(collection, film)
        pages = PDFValidator().validate(file.file)
        sha256 = fingerprint(file.file)
        requested = DocumentReference(collection=collection, filename=file.filename or "", sha256=sha256)
        with runtime.locked_submission():
            if pending_removal(runtime.settings, collection, sha256):
                raise HTTPException(409, "Removal is pending. Retry Delete document before uploading this source.")
            store = JobStore(runtime.settings.job_database)
            existing = next((job for job in store.list_jobs()
                             if job.document.collection == collection and job.document.sha256 == sha256), None)
            if existing is not None:
                if not same_film(existing.film, metadata):
                    raise HTTPException(409, "This PDF already has a job with different film metadata. Open its existing job.")
                source = runtime.settings.get_collection_path(collection) / existing.document.filename
                if source.is_symlink() or not source.is_file():
                    raise HTTPException(409, "The existing job's source PDF is unavailable. Restore its source before resuming.")
                with source.open("rb") as stream:
                    if fingerprint(stream) != sha256:
                        raise HTTPException(409, "The existing job's source PDF has changed. Processing was not restarted.")
                if existing.status == JobStatus.QUEUED:
                    runtime.require_ready()
                    runtime.ensure_worker()
                    activate(runtime, existing, store)
                return BuilderSubmission(document=BuilderDocument(filename=source.name, collection=collection,
                    content_type=file.content_type, size_bytes=source.stat().st_size, page_count=pages, sha256=sha256),
                    job=store.get(existing.job_id), reused=True)

            source = find_source(runtime.settings, collection, sha256)
            reference = requested if source is None else requested.model_copy(update={"filename": source.name})
            inventory = CorpusInventory(runtime.settings, environment=runtime.environment())
            state = inventory.describe(reference)
            if state.status != "unprocessed":
                raise HTTPException(409, "This PDF is already present in the knowledge corpus (" + state.status + "). It was not reprocessed.")
            if source is None and (runtime.settings.get_collection_path(collection) / requested.filename).exists():
                raise HTTPException(409, "A different PDF already uses this filename. Rename the new source before submitting it.")

            runtime.require_ready()
            runtime.ensure_worker()
            reused = source is not None
            if source is None:
                source = DocumentRegistry(runtime.settings).save_document(collection, requested.filename, file.file, sha256)
            job = store.create(JobCreate(document=reference, film=metadata))
            activate(runtime, job, store)
            return BuilderSubmission(document=BuilderDocument(filename=source.name, collection=collection,
                content_type=file.content_type, size_bytes=source.stat().st_size, page_count=pages, sha256=sha256),
                job=store.get(job.job_id), reused=reused)
    except BuilderUnavailable as error:
        raise HTTPException(503, str(error)) from error
    except (FileExistsError, JobAlreadyExistsError) as error:
        raise HTTPException(409, str(error)) from error
    except (ValidationError, ValueError) as error:
        raise HTTPException(422, "Invalid document or film metadata: " + str(error)) from error
    except (OSError, sqlite3.Error, psycopg.Error) as error:
        raise HTTPException(503, "Document or job storage is unavailable. No existing source was overwritten.") from error
    finally:
        file.file.close()


def matching_job(store, document):
    return next((job for job in store.list_jobs() if job.document.collection == document.collection
                 and job.document.sha256 == document.sha256), None)


def removal_failure(error):
    if isinstance(error, BuilderUnavailable):
        return HTTPException(503, str(error))
    if isinstance(error, ValueError):
        return HTTPException(409, str(error))
    return HTTPException(503, "Removal could not finish. Retry Delete or Cancel; the local recovery receipt protects the selected source.")


@router.post("/documents/delete", response_model=RemovalResult)
def delete_document(request: RemovalRequest, runtime=Depends(get_builder_runtime)):
    try:
        with runtime.locked_submission(), idle_worker_lock(runtime):
            store = JobStore(runtime.settings.job_database)
            job = matching_job(store, request.document)
            if job and job.document != request.document:
                raise RemovalConflict("The selected source does not match its registered job")
            if job and job.status.value in ("queued","running"):
                raise RemovalConflict("Cancel the unfinished job before deleting it")
            return remove_document(runtime, store, request.document, job)
    except (BuilderUnavailable, ValueError, OSError, sqlite3.Error, psycopg.Error, subprocess.SubprocessError) as error:
        raise removal_failure(error) from error


@router.post("/jobs/{job_id}/pause")
def pause_document(job_id: UUID, runtime=Depends(get_builder_runtime)):
    try:
        with runtime.locked_submission():
            store = JobStore(runtime.settings.job_database)
            interrupted = str(job_id) in runtime.interrupted_job_ids()
            return store.request_stop(job_id, interrupted=interrupted)
    except (BuilderUnavailable, ValueError, OSError, sqlite3.Error) as error:
        raise removal_failure(error) from error


@router.post("/jobs/{job_id}/cancel")
def cancel_document(job_id: UUID, request: RemovalRequest, runtime=Depends(get_builder_runtime)):
    try:
        with runtime.locked_submission():
            store = JobStore(runtime.settings.job_database)
            job = store.get(job_id)
            if job is None or job.document != request.document:
                raise RemovalConflict("The selected job or source identity changed")
            if job.status == JobStatus.COMPLETE:
                raise RemovalConflict("This job is complete; use Delete document")
            if runtime._lock_busy():
                if not runtime.worker_running():
                    raise RemovalConflict("A different worker is using this queue; retry after it stops")
                job = store.request_stop(job_id, cancel=True)
                return {"pending":True, "job":job}
            with idle_worker_lock(runtime):
                job = store.request_stop(job_id, cancel=True, interrupted=True)
                return {"pending":False, "removed":remove_document(runtime, store, request.document, job)}
    except (BuilderUnavailable, ValueError, OSError, sqlite3.Error, psycopg.Error, subprocess.SubprocessError) as error:
        raise removal_failure(error) from error
