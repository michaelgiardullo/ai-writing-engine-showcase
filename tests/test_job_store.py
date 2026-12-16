from uuid import uuid4

import pytest

from src.jobs.schemas import DocumentReference, JobCreate
from src.jobs.store import JobAlreadyExistsError, JobStore


def request(collection="craft", filename="book.pdf", sha256="a" * 64):
    """Create a synthetic job request without using the private corpus."""
    return JobCreate(document=DocumentReference(
        collection=collection, filename=filename, sha256=sha256
    ))


def test_job_persists(tmp_path):
    """A fresh store instance must retrieve the same persisted job."""
    database = tmp_path / "local" / "jobs.sqlite3"
    job = JobStore(database).create(request())
    assert JobStore(database).get(job.job_id) == job


def test_missing_job(tmp_path):
    """An unknown UUID returns None."""
    assert JobStore(tmp_path / "jobs.sqlite3").get(uuid4()) is None


def test_list_jobs(tmp_path):
    """Return an empty list initially, then saved jobs in creation order."""
    store = JobStore(tmp_path / "jobs.sqlite3")
    assert store.list_jobs() == []
    first = store.create(request())
    second = store.create(request(sha256="b" * 64))
    assert store.list_jobs() == [first, second]


def test_duplicate_job(tmp_path):
    """Reject identical content in the same collection, even under another name."""
    store = JobStore(tmp_path / "jobs.sqlite3")
    first = store.create(request())
    with pytest.raises(JobAlreadyExistsError):
        store.create(request(filename="renamed.pdf"))
    assert store.list_jobs() == [first]


def test_same_content_other_collection(tmp_path):
    """Keep the two collections independent."""
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create(request())
    store.create(request(collection="screenplays"))
    assert len(store.list_jobs()) == 2
