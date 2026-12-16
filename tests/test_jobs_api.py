from io import BytesIO
import hashlib
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from src.config import Settings
from src.registry import DocumentRegistry
from src.jobs.store import JobStore


@pytest.fixture
def job_client(tmp_path, monkeypatch):
    """Use synthetic source files and an isolated job database."""
    (tmp_path / "craft").mkdir()
    (tmp_path / "screenplays").mkdir()
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("BUILDER_EXECUTION_ENABLED", "0")
    import main
    monkeypatch.setattr(main, "registry", DocumentRegistry(Settings(data_root=tmp_path)))
    store = JobStore(tmp_path / "jobs.sqlite3")
    main.app.dependency_overrides[main.get_job_store] = lambda: store
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    stream = BytesIO()
    writer.write(stream)
    payload = stream.getvalue()
    (tmp_path / "craft" / "book.pdf").write_bytes(payload)
    document = {"collection": "craft", "filename": "book.pdf", "sha256": hashlib.sha256(payload).hexdigest()}
    try:
        with TestClient(main.app) as client:
            yield client, document
    finally:
        main.app.dependency_overrides.pop(main.get_job_store, None)


def test_create_and_retrieve_job(job_client):
    """Register a job, then retrieve it individually and in the queue."""
    client, document = job_client
    assert client.get("/documents/list?collection=craft").json() == [document]
    response = client.post("/jobs", json={"document": document})
    assert response.status_code == 202
    job = response.json()
    assert job["status"] == "queued"
    assert client.get("/jobs/" + job["job_id"]).json() == job
    assert client.get("/jobs").json() == [job]
    assert client.post("/jobs", json={"document": document}).status_code == 409


@pytest.mark.parametrize("change, status", [
    ({"filename": "../book.pdf"}, 422),
    ({"filename": "missing.pdf"}, 404),
    ({"sha256": "b" * 64}, 409),
    ({"collection": "archive"}, 422),
])
def test_reject_invalid_job_source(job_client, change, status):
    """Reject unsafe paths, missing files, changed content and invalid collections."""
    client, document = job_client
    assert client.post("/jobs", json={"document": {**document, **change}}).status_code == status
    assert client.get("/jobs").json() == []


def test_unknown_job(job_client):
    """Return 404 for a valid but unknown job UUID."""
    client, _ = job_client
    assert client.get("/jobs/" + str(uuid4())).status_code == 404


def test_screenplay_metadata_and_resume(job_client):
    import main
    client, document = job_client
    path = main.registry.settings.get_collection_path("craft") / document["filename"]
    (main.registry.settings.get_collection_path("screenplays") / document["filename"]).write_bytes(path.read_bytes())
    screenplay = {**document,"collection":"screenplays"}
    assert client.post("/jobs",json={"document":screenplay}).status_code == 422
    film = {"title":"Test film","release_year":2004,"genre":["Drama","Science Fiction"]}
    assert client.post("/jobs",json={"document":screenplay,"film":{**film,"genre":["Invalid"]}}).status_code == 422
    assert client.post("/jobs",json={"document":document,"film":film}).status_code == 422
    response = client.post("/jobs",json={"document":screenplay,"film":film})
    assert response.status_code == 202
    job = response.json()
    assert client.get("/jobs/"+job["job_id"]).json()["film"] == film
    assert client.post("/jobs/"+job["job_id"]+"/resume").status_code == 409


def test_manual_review_evidence_and_allowed_resume(job_client):
    import json
    import main
    from uuid import UUID
    from src.jobs.schemas import JobStatus, ProcessingStage

    client, document = job_client
    job = client.post("/jobs", json={"document": document}).json()
    job_id = UUID(job["job_id"])
    store = main.app.dependency_overrides[main.get_job_store]()
    assert store.claim_next().job_id == job_id
    store.update_progress(job_id, ProcessingStage.CLASSIFICATION, 2, 2)
    store.finish(job_id, JobStatus.FAILED, "Classifier flagged passages for manual review; no import performed")
    assert client.get(f"/jobs/{job_id}/review").status_code == 404
    path = store.database.parent / "ingestion" / str(job_id) / "classification" / "records.json"
    path.parent.mkdir(parents=True)
    flag = {"kind":"needs_review", "start":1, "end_exclusive":3,
            "start_page_line":[1,1], "end_exclusive_page_line":None,
            "reason":"OCR damage", "text":"Unreadable source"}
    path.write_text(json.dumps({"records":[flag, {"kind":"exclude","start":3,"end_exclusive":4}]}))
    response = client.get(f"/jobs/{job_id}/review")
    assert response.status_code == 200
    assert response.json()["flags"] == [{k:v for k,v in flag.items() if k!="kind"}]
    assert response.json()["summary"]["flagged_lines"] == 2
    assert response.json()["summary"]["total_lines"] == 3
    assert client.post(f"/jobs/{job_id}/resume").status_code == 202
    assert client.get(f"/jobs/{job_id}").json()["status"] == "queued"
    pdf = client.get(f"/jobs/{job_id}/source")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert pdf.headers["content-disposition"].startswith("inline")
    (main.registry.settings.get_collection_path("craft") / document["filename"]).write_bytes(b"changed")
    assert client.get(f"/jobs/{job_id}/source").status_code == 409
