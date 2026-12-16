import os
from pathlib import Path

import psycopg
from psycopg import sql
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from src.config import Settings
from src.extraction.fingerprint import fingerprint
from src.extraction.pdf import PDFExtractor
from src.jobs.schemas import DocumentReference, JobRecord, ProcessingStage


class LegacyManifestEntry(BaseModel):
    """Identify an original source and its saved extraction evidence."""

    collection: Literal["craft", "screenplays"]
    source: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    pages: int = Field(ge=1)
    path: str


class LegacyQueueEntry(BaseModel):
    """Represent a persisted classification checkpoint."""

    collection: Literal["craft", "screenplays"]
    source: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cursor: int = Field(ge=1)
    status: Literal["pending", "in_progress", "complete"]


class DocumentInventoryItem(BaseModel):
    """Describe the available processing evidence for one source PDF."""

    document: DocumentReference
    status: Literal[
        "unprocessed", "classified", "classification_incomplete",
        "review_required", "queued", "running", "paused", "complete", "failed"
    ]
    next_stage: ProcessingStage | None = None
    legacy_page_count: int | None = None
    job_id: UUID | None = None
    detail: str | None = None


class CorpusInventory:
    """Reconcile original PDFs with existing processing records without writing data."""

    def __init__(self, settings: Settings, environment=None) -> None:
        """Load the legacy extraction manifest and classification queue."""
        self.settings = settings
        self.environment = os.environ if environment is None else environment
        self.entries: dict[tuple[str, str], tuple[LegacyManifestEntry, LegacyQueueEntry]] = {}
        self.names: set[tuple[str, str]] = set()
        self.load_legacy()
        self.database_evidence = self.load_database_evidence()
        self.external = self.load_external_evidence()

    def load_legacy(self) -> None:
        """Load matching metadata; reject incomplete or ambiguous legacy directories."""
        import json

        processed = self.settings.data_root / "processed"
        if not processed.exists():
            # A fresh installation may have no existing corpus.
            return

        manifests = sorted(processed.glob("stage1-complete-*/manifest.json"))
        queues = sorted(processed.glob("stage4-frontier-v2-max8-*/queue.json"))
        if len(manifests) != 1 or len(queues) != 1:
            raise ValueError("Existing corpus metadata is missing or ambiguous")

        manifest = [
            LegacyManifestEntry.model_validate(row)
            for row in json.loads(manifests[0].read_text(encoding="utf-8"))
        ]
        queue_data = json.loads(queues[0].read_text(encoding="utf-8"))
        if queue_data.get("policy_version") != "v2-max8":
            raise ValueError("Unexpected classification policy")
        queue = [
            LegacyQueueEntry.model_validate(row)
            for row in queue_data["documents"]
        ]

        # Join the two datasets by their source identity, not their row position.
        def key(row):
            """Return the common source identity in both legacy datasets."""
            return row.collection, row.source, row.sha256

        by_source = {key(row): row for row in queue}
        if (not manifest or len(by_source) != len(queue)
                or len({key(row) for row in manifest}) != len(manifest)
                or {key(row) for row in manifest} != set(by_source)):
            raise ValueError("Extraction manifest and classification queue disagree")

        self.extraction_root = manifests[0].parent.resolve()
        self.classification_root = queues[0].parent.resolve()

        from src.builder.removal import legacy_removed
        for row in manifest:
            if legacy_removed(self.settings, row.collection, row.sha256):
                continue
            identity = (row.collection, row.sha256)
            if identity in self.entries:
                raise ValueError("Duplicate source identity in existing corpus")
            self.entries[identity] = (row, by_source[key(row)])
            self.names.add((row.collection, row.source))

    def load_database_evidence(self):
        """Read persisted knowledge status by source hash, without changing either database."""
        evidence = {}
        for collection, env, prefix in (("craft", "CRAFT_DSN", "craft"), ("screenplays", "SCREENPLAY_DSN", "screenplay")):
            dsn = self.environment.get(env)
            if not dsn:
                continue
            with psycopg.connect(dsn, connect_timeout=5) as conn:
                conn.execute("SET TRANSACTION READ ONLY")
                rows = conn.execute(sql.SQL("""SELECT d.source_sha256,d.filename,d.page_count,
                    count(k.knowledge_id),count(k.embedding),
                    count(k.knowledge_id) FILTER (WHERE k.embedding_model='qwen3-embedding:0.6b'
                        AND k.embedding_input_sha256 IS NOT NULL)
                    FROM {} d LEFT JOIN {} k USING(document_id)
                    GROUP BY d.document_id""").format(sql.Identifier(prefix+'_documents'),sql.Identifier(prefix+'_knowledge'))).fetchall()
            for sha, name, pages, total, embedded, compatible in rows:
                key = (collection, sha)
                if key in evidence:
                    raise ValueError("Duplicate PostgreSQL source identity")
                evidence[key] = (pages, total > 0 and total == embedded == compatible)
                self.names.add((collection, name))
        return evidence

    def load_external_evidence(self):
        """Recognize the existing five-book backfill even outside the SQLite queue."""
        import json
        root = self.settings.job_database.parent / "new-craft-v1"
        manifest = root / "sources.json"
        if not manifest.exists():
            return {}
        entries = {}
        from src.builder.removal import legacy_removed
        for row in json.loads(manifest.read_text()):
            if legacy_removed(self.settings, "craft", row["sha256"]):
                continue
            key = ("craft", row["sha256"])
            folder = root / row["sha256"] / "classification"
            entries[key] = (row["pages"], (folder / "records.json").is_file())
            self.names.add(("craft", row["source"]))
        return entries

    def describe(
        self, document: DocumentReference, job: JobRecord | None = None
    ) -> DocumentInventoryItem:
        """Determine the next stage using available legacy evidence or local job state."""
        import hashlib

        from src.builder.removal import pending_removal
        key = (document.collection, document.sha256)
        if pending_removal(self.settings, *key):
            return DocumentInventoryItem(document=document, status="review_required",
                job_id=job.job_id if job else None, detail="Removal pending; retry Delete document.")
        if job and job.status.value in ("queued","running","paused","failed"):
            return DocumentInventoryItem(document=document, status=job.status.value, next_stage=job.stage, job_id=job.job_id)
        if key in self.database_evidence:
            pages, complete = self.database_evidence[key]
            return DocumentInventoryItem(document=document, status="complete" if complete else "review_required",
                legacy_page_count=pages, detail="PostgreSQL embeddings present" if complete else "Incomplete PostgreSQL ingestion; do not reclassify")
        if key in self.external:
            pages, classified = self.external[key]
            return DocumentInventoryItem(document=document, status="classified" if classified else "classification_incomplete",
                legacy_page_count=pages, next_stage=ProcessingStage.EMBEDDING if classified else ProcessingStage.CLASSIFICATION,
                detail="Existing external classification checkpoints; do not reprocess")
        entry = self.entries.get(key)
        if entry is not None:
            manifest, queue = entry
            evidence = (self.extraction_root / manifest.path).resolve()
            folder = hashlib.sha256(manifest.source.encode()).hexdigest()[:20]
            records = self.classification_root / "documents" / folder

            # A completion flag alone is not sufficient: basic evidence must exist.
            # Full passage-by-passage integrity verification happens during import.
            if (not evidence.is_relative_to(self.extraction_root)
                    or not evidence.is_file()
                    or (queue.status == "complete" and
                        (queue.cursor <= 1 or not any(records.glob("cursor-*/run-*/validated.json"))))):
                return DocumentInventoryItem(
                    document=document, status="review_required",
                    legacy_page_count=manifest.pages,
                    detail="Existing processing evidence is missing; do not reprocess automatically"
                )

            if queue.status == "complete":
                return DocumentInventoryItem(
                    document=document, status="classified",
                    legacy_page_count=manifest.pages,
                    next_stage=ProcessingStage.EMBEDDING,
                    detail="Legacy classification marked complete; full record audit pending"
                )

            return DocumentInventoryItem(
                document=document, status="classification_incomplete",
                legacy_page_count=manifest.pages,
                next_stage=ProcessingStage.CLASSIFICATION,
                detail="Resume existing classification checkpoints, not extraction"
            )

        if (document.collection, document.filename) in self.names:
            return DocumentInventoryItem(
                document=document, status="review_required",
                detail="Existing source filename has a different fingerprint"
            )

        if job is not None:
            return DocumentInventoryItem(
                document=document, status=job.status.value,
                next_stage=None if job.status.value == "complete" else job.stage,
                job_id=job.job_id
            )

        return DocumentInventoryItem(
            document=document, status="unprocessed",
            next_stage=ProcessingStage.EXTRACTION
        )

    def list_documents(
        self, collection: str, jobs: list[JobRecord] | None = None
    ) -> list[DocumentInventoryItem]:
        """Discover source PDFs and reconcile their processing status."""
        directory = self.settings.get_collection_path(collection)
        job_index = {
            (job.document.collection, job.document.sha256): job
            for job in (jobs or [])
        }
        items = []
        for path in PDFExtractor(directory).find_pdfs():
            if path.is_symlink():
                continue
            with path.open("rb") as stream:
                document = DocumentReference(
                    collection=collection, filename=path.name,
                    sha256=fingerprint(stream)
                )
            items.append(self.describe(
                document, job_index.get((collection, document.sha256))
            ))
        return items
