from datetime import datetime, timezone
from enum import Enum
from uuid import UUID, uuid4
from pathlib import PureWindowsPath
from src.knowledge.screenplay_metadata import FilmMetadata

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class JobStatus(str, Enum):
    """Represent the lifecycle of a processing job."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETE = "complete"
    FAILED = "failed"


class ProcessingStage(str, Enum):
    """Identify a checkpoint in the document processing pipeline."""

    EXTRACTION = "extraction"
    VALIDATION = "validation"
    CLEANING = "cleaning"
    CLASSIFICATION = "classification"
    SUMMARIZATION = "summarization"
    EMBEDDING = "embedding"
    INDEXING = "indexing"


class DocumentReference(BaseModel):
    """Identify the exact uploaded source document to process."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    collection: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    filename: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        """Accept a PDF basename, never a path supplied by a client."""
        if (value != value.strip() or any(c in '< >:"/\\\\|?*'.replace(" ", "") or ord(c) < 32 for c in value)
                or PureWindowsPath(value).is_reserved() or not value.lower().endswith(".pdf")):
            raise ValueError("Invalid PDF filename")
        return value


class JobCreate(BaseModel):
    """Validate a request to process one registered document."""

    model_config = ConfigDict(extra="forbid")
    document: DocumentReference
    film: FilmMetadata | None = None


class ReviewSummary(BaseModel):
    """Line coverage of the saved semantic partition, not PDF OCR accuracy."""
    total_lines: int = Field(gt=0)
    retained_lines: int = Field(ge=0)
    excluded_lines: int = Field(ge=0)
    flagged_lines: int = Field(ge=0)
    flagged_sections: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_coverage(self):
        if self.retained_lines + self.excluded_lines + self.flagged_lines != self.total_lines:
            raise ValueError("Classification line counts disagree")
        return self

    @classmethod
    def from_records(cls, records):
        counts = {"passage":0,"exclude":0,"needs_review":0}
        cursor = 1
        for record in records:
            start, end = record["start"], record["end_exclusive"]
            if start != cursor or end <= start:
                raise ValueError("Noncontiguous classification evidence")
            counts[record["kind"]] += end - start
            cursor = end
        return cls(total_lines=cursor-1, retained_lines=counts["passage"],
                   excluded_lines=counts["exclude"], flagged_lines=counts["needs_review"],
                   flagged_sections=sum(r["kind"]=="needs_review" for r in records))


class JobRecord(BaseModel):
    """Represent the persistent state of a document processing job."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    job_id: UUID = Field(default_factory=uuid4)
    document: DocumentReference
    film: FilmMetadata | None = None
    stage_done: int = Field(default=0, ge=0)
    stage_total: int = Field(default=0, ge=0)
    pause_reason: str | None = None
    review_summary: ReviewSummary | None = None
    status: JobStatus = JobStatus.QUEUED
    stage: ProcessingStage = ProcessingStage.EXTRACTION
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    error: str | None = None
    # Derived at the HTTP boundary; never persisted or used as a worker status.
    interrupted: bool = False

    @model_validator(mode="after")
    def validate_state(self) -> "JobRecord":
        """Reject contradictory status, error and timestamp combinations."""
        if self.stage_done > self.stage_total:
            raise ValueError("Progress exceeds stage total")
        if self.created_at.utcoffset() is None or self.updated_at.utcoffset() is None:
            raise ValueError("Job timestamps must include a timezone")
        if self.updated_at < self.created_at:
            raise ValueError("Job update cannot precede creation")
        if self.status == JobStatus.FAILED and not (self.error or "").strip():
            raise ValueError("Failed jobs require an error message")
        if self.status != JobStatus.FAILED and self.error is not None:
            raise ValueError("Only failed jobs may contain an error message")
        if self.status == JobStatus.COMPLETE and self.stage != ProcessingStage.INDEXING:
            raise ValueError("Completed jobs must have reached indexing")
        return self
