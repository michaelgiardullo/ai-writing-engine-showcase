from enum import Enum
from pathlib import Path
from typing import Annotated
from uuid import UUID
import sqlite3
import json
import psycopg

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from src.extraction.fingerprint import fingerprint
from src.extraction.pdf_validator import PDFValidator
from src.config import Settings
from src.registry import DocumentRegistry
from src.jobs.schemas import DocumentReference, JobCreate, JobRecord, ReviewSummary
from src.inventory import CorpusInventory, DocumentInventoryItem
from src.jobs.store import JobAlreadyExistsError, JobStore
from src.extraction.pdf import PDFExtractor


from src.writer.api import router as writer_router
from src.writer.compose_api import router as compose_router
from src.writer.review_api import router as review_router
from src.writer.runtime import router as writer_runtime_router
from src.builder.api import router as builder_router, activate as activate_builder_job
from src.builder.search import router as builder_search_router
from src.builder.runtime import BuilderUnavailable, managed_enabled, runtime_for, configured_environment


app = FastAPI()
app.include_router(writer_router)
app.include_router(compose_router)
app.include_router(review_router)
app.include_router(writer_runtime_router)
app.include_router(builder_router)
app.include_router(builder_search_router)
from src.jobs.timing import router as processing_timing_router
app.include_router(processing_timing_router)

settings = Settings()
registry = DocumentRegistry(settings)

# Resolve the frontend directory relative to this Python file.
# This works on Mac, Windows and Ubuntu.
FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"

# Register a URL prefix for serving static frontend assets.
app.mount(
    "/static",
    StaticFiles(directory=FRONTEND_DIR),
    name="static"
)


class DocumentCounts(BaseModel):
    """Define the response schema for document counts."""

    craft_books: int = Field(ge=0)
    screenplays: int = Field(ge=0)


@app.get("/")
async def root():
    """Return the application health status."""

    return {"status": "healthy"}


@app.get("/builder", response_class=FileResponse)
def builder() -> FileResponse:
    """Serve the single application with native Builder, Writer and Jobs sections."""
    return FileResponse(FRONTEND_DIR / "index.html", media_type="text/html")


@app.get("/library", include_in_schema=False)
def library_builder() -> RedirectResponse:
    """Compatibility for old bookmarks; never serve a separate interface."""
    return RedirectResponse("/builder", status_code=302)


@app.get("/writer/studio", include_in_schema=False)
def writer_studio() -> RedirectResponse:
    """Compatibility for old bookmarks; select the Writer tab of the same page."""
    return RedirectResponse("/builder#writer", status_code=302)


@app.get("/documents", response_model=DocumentCounts)
def get_documents() -> DocumentCounts:
    """Retrieve and return the current document counts."""

    return DocumentCounts(
        craft_books=registry.count_documents("craft"),
        screenplays=registry.count_documents("screenplays")
    )


class CollectionType(str, Enum):
    """Define the knowledge collections currently accepting uploads."""

    CRAFT = "craft"
    SCREENPLAYS = "screenplays"


class UploadResponse(BaseModel):
    """Define the metadata returned after receiving an uploaded document."""

    filename: str
    collection: str
    content_type: str | None
    size_bytes: int = Field(ge=0)
    page_count: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


@app.post("/documents/upload", response_model=UploadResponse, status_code=201)
def upload_document(
    file: UploadFile = File(...),
    collection: CollectionType = Form(...)
) -> UploadResponse:
    """Validate and store a PDF, returning metadata without starting processing."""

    try:
        # Synchronous PDF parsing runs in FastAPI's thread pool.
        page_count = PDFValidator().validate(file.file)
        sha256 = fingerprint(file.file)
        saved = registry.save_document(collection.value, file.filename or "", file.file, sha256)
        return UploadResponse(
            filename=saved.name,
            collection=collection.value,
            content_type=file.content_type,
            size_bytes=file.size or 0,
            page_count=page_count,
            sha256=sha256
        )
    except FileExistsError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except OSError as error:
        raise HTTPException(status_code=503, detail="Collection storage unavailable") from error
    except ValueError as error:
        # Translate a domain validation error into an HTTP client error.
        raise HTTPException(status_code=422, detail=str(error)) from error
    finally:
        # Release the temporary uploaded file after inspecting it.
        file.file.close()


def get_job_store() -> JobStore:
    """Provide the local persistent job store to FastAPI endpoints."""
    return JobStore(settings.job_database)


@app.get("/documents/list", response_model=list[DocumentReference])
def list_documents(collection: CollectionType) -> list[DocumentReference]:
    """List source PDFs and fingerprints in the selected collection."""
    try:
        directory = registry.settings.get_collection_path(collection.value)
        documents = []
        for path in PDFExtractor(directory).find_pdfs():
            # Ignore symlinks to avoid exposing files outside the collection.
            if path.is_symlink():
                continue
            with path.open("rb") as stream:
                documents.append(DocumentReference(
                    collection=collection.value, filename=path.name,
                    sha256=fingerprint(stream)
                ))
        return documents
    except OSError as error:
        raise HTTPException(503, "Collection storage unavailable") from error


def get_corpus_inventory() -> CorpusInventory:
    """Provide a read-only inventory or reject unavailable legacy metadata."""
    try:
        return CorpusInventory(registry.settings, environment=configured_environment(registry.settings))
    except (ValueError, OSError, KeyError, TypeError, psycopg.Error) as error:
        raise HTTPException(503, "Existing corpus metadata unavailable or inconsistent") from error


@app.get("/documents/inventory", response_model=list[DocumentInventoryItem])
def document_inventory(
    collection: CollectionType,
    inventory: Annotated[CorpusInventory, Depends(get_corpus_inventory)],
    store: Annotated[JobStore, Depends(get_job_store)]
) -> list[DocumentInventoryItem]:
    """Return source documents with their real recorded processing state."""
    try:
        return inventory.list_documents(collection.value, store.list_jobs())
    except (OSError, ValueError, sqlite3.Error) as error:
        raise HTTPException(503, "Unable to reconcile document inventory") from error


@app.post("/jobs", response_model=JobRecord, status_code=202)
def create_job(
    request: JobCreate,
    store: Annotated[JobStore, Depends(get_job_store)],
    inventory: Annotated[CorpusInventory, Depends(get_corpus_inventory)]
) -> JobRecord:
    """Verify the selected source and register a job without running inference."""
    document = request.document
    if (document.collection == "screenplays") != (request.film is not None):
        raise HTTPException(422, "Film metadata is required for screenplay jobs only")
    try:
        collection = CollectionType(document.collection)
    except ValueError as error:
        raise HTTPException(422, "Unsupported collection") from error

    try:
        directory = registry.settings.get_collection_path(collection.value)
        path = directory / document.filename
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, "Source PDF not found")

        # Verify that the file still matches the fingerprint selected by the client.
        with path.open("rb") as stream:
            if fingerprint(stream) != document.sha256:
                raise HTTPException(409, "Source PDF has changed")
            PDFValidator().validate(stream)

        # Never start extraction again for a known legacy document or pending removal.
        state = inventory.describe(document)
        if state.status != "unprocessed":
            raise HTTPException(409, "Existing processing evidence: " + state.status)

        if managed_enabled():
            runtime = runtime_for(registry.settings, store.database)
            with runtime.locked_submission():
                runtime.require_ready()
                runtime.ensure_worker()
                job = store.create(request)
                activate_builder_job(runtime, job, store)
                return store.get(job.job_id)
        return store.create(request)
    except BuilderUnavailable as error:
        raise HTTPException(503, str(error)) from error
    except JobAlreadyExistsError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "Source or job storage unavailable") from error


@app.get("/jobs", response_model=list[JobRecord])
def list_jobs(
    store: Annotated[JobStore, Depends(get_job_store)]
) -> list[JobRecord]:
    """Return all persistent processing jobs."""
    jobs = store.list_jobs()
    interrupted = runtime_for(registry.settings, store.database).interrupted_job_ids() if managed_enabled() else set()
    return [job.model_copy(update={"interrupted": str(job.job_id) in interrupted}) for job in jobs]


@app.get("/jobs/{job_id}", response_model=JobRecord)
def get_job(
    job_id: UUID, store: Annotated[JobStore, Depends(get_job_store)]
) -> JobRecord:
    """Return a single job, or HTTP 404 if its UUID is unknown."""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if managed_enabled() and str(job.job_id) in runtime_for(registry.settings, store.database).interrupted_job_ids():
        return job.model_copy(update={"interrupted": True})
    return job



class ReviewFlag(BaseModel):
    """Read-only evidence for a classification range that needs human review."""
    start: int = Field(ge=1)
    end_exclusive: int = Field(ge=2)
    start_page_line: tuple[int, int]
    end_exclusive_page_line: tuple[int, int] | None = None
    reason: str
    text: str


class JobReview(BaseModel):
    job_id: UUID
    filename: str
    flags: list[ReviewFlag]
    summary: ReviewSummary


@app.get("/jobs/{job_id}/review", response_model=JobReview)
def get_job_review(job_id: UUID, store: Annotated[JobStore, Depends(get_job_store)]):
    """Expose saved classification flags without launching another inference call."""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    path = store.database.parent / "ingestion" / str(job_id) / "classification" / "records.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8"))["records"]
        flags = [ReviewFlag.model_validate(record) for record in records if record["kind"] == "needs_review"]
        summary = ReviewSummary.from_records(records)
    except FileNotFoundError as error:
        raise HTTPException(404, "Classification review evidence not available") from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise HTTPException(503, "Unable to read saved classification evidence") from error
    return JobReview(job_id=job_id, filename=job.document.filename, flags=flags, summary=summary)


@app.get("/jobs/{job_id}/source", response_class=FileResponse)
def get_job_source(job_id: UUID, store: Annotated[JobStore, Depends(get_job_store)]):
    """Serve the exact registered PDF for visual inspection."""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    try:
        collection = CollectionType(job.document.collection)
        path = registry.settings.get_collection_path(collection.value) / job.document.filename
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, "Source PDF not available")
        with path.open("rb") as stream:
            if fingerprint(stream) != job.document.sha256:
                raise HTTPException(409, "Source PDF has changed since registration")
        return FileResponse(path, media_type="application/pdf", filename=job.document.filename,
                            content_disposition_type="inline")
    except (OSError, ValueError) as error:
        raise HTTPException(503, "Unable to open registered source PDF") from error


@app.post("/jobs/{job_id}/resume", response_model=JobRecord, status_code=202)
def resume_job(job_id: UUID, store: Annotated[JobStore, Depends(get_job_store)]):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404,"Job not found")
    try:
        if managed_enabled():
            runtime = runtime_for(registry.settings, store.database)
            with runtime.locked_submission():
                job = store.get(job_id)
                from src.builder.removal import pending_removal
                from src.jobs.store import CANCEL_REQUEST, CANCEL_RETRY, REMOVAL_PENDING
                if job.pause_reason in (CANCEL_REQUEST,CANCEL_RETRY,REMOVAL_PENDING) or pending_removal(runtime.settings,job.document.collection,job.document.sha256):
                    raise ValueError("Removal is pending. Retry Cancel or Delete rather than resuming.")
                interrupted = str(job_id) in runtime.interrupted_job_ids()
                if job.status.value not in ("failed", "paused") and not interrupted:
                    raise ValueError("Only failed, paused or interrupted Builder jobs can resume")
                interrupted_queued = interrupted and job.status.value == "queued"
                runtime.require_ready()
                runtime.ensure_worker()
                if interrupted_queued:
                    # A fresh worker can claim an already activated queued job
                    # during its handshake. Do not reset that legitimate work.
                    job = store.get(job_id)
                    activate_builder_job(runtime, job, store)
                    return store.get(job_id)
                if interrupted:
                    # Production startup pauses all owned interruptions before
                    # its ready handshake. This selected job is then resumed.
                    job = store.get(job_id)
                    if job.status.value == "running":
                        raise BuilderUnavailable("The interrupted job could not be recovered safely. Retry after the worker is ready.")
                job = store.resume(job_id)
                activate_builder_job(runtime, job, store)
                return store.get(job.job_id)
        return store.resume(job_id)
    except BuilderUnavailable as error:
        raise HTTPException(503, str(error)) from error
    except ValueError as error:
        raise HTTPException(409,str(error)) from error
