import pytest
from pydantic import ValidationError

from src.jobs.schemas import DocumentReference, JobCreate, JobRecord


def document():
    """Return a synthetic source reference."""
    return DocumentReference(collection="craft", filename="book.pdf", sha256="a" * 64)


def test_job_defaults():
    """New jobs start queued at extraction with independent IDs."""
    first = JobRecord(document=document())
    second = JobRecord(document=document())
    assert first.status.value == "queued"
    assert first.stage.value == "extraction"
    assert first.job_id != second.job_id
    assert first.created_at <= first.updated_at


def test_job_round_trip():
    """Persistent JSON preserves the validated job record."""
    job = JobRecord(document=document())
    assert JobRecord.model_validate_json(job.model_dump_json()) == job


def test_invalid_fingerprint():
    """Reject malformed fingerprints in job requests."""
    with pytest.raises(ValidationError):
        JobCreate(document={"collection": "craft", "filename": "book.pdf", "sha256": "bad"})


@pytest.mark.parametrize("fields", [
    {"status": "unknown"},
    {"status": "failed"},
    {"error": "unexpected"},
    {"status": "complete", "stage": "cleaning"},
])
def test_invalid_job_state(fields):
    """Reject inconsistent or unknown job states."""
    with pytest.raises(ValidationError):
        JobRecord(document=document(), **fields)
