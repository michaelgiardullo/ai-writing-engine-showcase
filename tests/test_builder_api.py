"""Integrated Builder requests exercise real PDF/file/job persistence, no models."""
from io import BytesIO
import json

from fastapi.testclient import TestClient
from pypdf import PdfWriter
import pytest

from src.builder.api import get_builder_runtime
from src.builder.runtime import BuilderRuntime, BuilderUnavailable, ManagedJobStore
from src.config import Settings
from src.jobs.schemas import JobStatus, ProcessingStage
from src.jobs.store import JobStore


class TestRuntime(BuilderRuntime):
    __test__ = False

    def __init__(self, settings):
        super().__init__(settings)
        self.starts = 0
        self.blocked = False
        self.start_failure = False
        self.activation_failure = False

    def environment(self):
        return {}

    def require_ready(self):
        self.require_enabled()
        if self.blocked:
            raise BuilderUnavailable("Local embeddings are unavailable.")

    def ensure_worker(self):
        if self.start_failure:
            raise BuilderUnavailable("The document worker could not start.")
        self.starts += 1
        ManagedJobStore(self.database).pause_interrupted()

    def activate(self, job_id, store):
        if self.activation_failure:
            raise RuntimeError("synthetic activation failure")
        super().activate(job_id, store)


@pytest.fixture
def builder_client(tmp_path, monkeypatch):
    for collection in ("craft", "screenplays"):
        (tmp_path / collection).mkdir()
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JOB_DATABASE", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("BUILDER_EXECUTION_ENABLED", "1")
    import main
    runtime = TestRuntime(Settings(data_root=tmp_path, job_database=tmp_path / "jobs.sqlite3"))
    store = JobStore(runtime.database)
    main.app.dependency_overrides[get_builder_runtime] = lambda: runtime
    main.app.dependency_overrides[main.get_job_store] = lambda: store
    from src.registry import DocumentRegistry
    monkeypatch.setattr(main, "registry", DocumentRegistry(runtime.settings))
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_blank_page(width=612, height=792)
    stream = BytesIO()
    writer.write(stream)
    try:
        with TestClient(main.app) as client:
            yield client, runtime, store, stream.getvalue()
    finally:
        main.app.dependency_overrides.pop(get_builder_runtime, None)
        main.app.dependency_overrides.pop(main.get_job_store, None)


def build(client, payload, collection="craft", filename="new.pdf", film=None):
    data = {"collection": collection}
    if film is not None:
        data["film"] = json.dumps(film)
    return client.post("/builder/documents", data=data,
                       files={"file": (filename, payload, "application/pdf")})


def test_build_saves_and_activates_exact_document(builder_client):
    client, runtime, store, payload = builder_client
    response = build(client, payload)
    assert response.status_code == 202, response.text
    data = response.json()
    assert data["document"]["page_count"] == 2
    assert data["document"]["size_bytes"] == len(payload)
    assert data["job"]["document"]["sha256"] == data["document"]["sha256"]
    assert data["job"]["status"] == "queued" and not data["reused"]
    assert (runtime.settings.data_root / "craft/new.pdf").read_bytes() == payload
    assert runtime.starts == 1
    assert ManagedJobStore(store.database).claim_next().job_id == store.list_jobs()[0].job_id


def test_same_hash_metadata_retry_reuses_job_even_when_filename_changes(builder_client):
    client, runtime, store, payload = builder_client
    first = build(client, payload).json()
    second = build(client, payload, filename="renamed.pdf")
    assert second.status_code == 202
    assert second.json()["reused"] is True
    assert second.json()["job"]["job_id"] == first["job"]["job_id"]
    assert second.json()["document"]["filename"] == "new.pdf"
    assert len(store.list_jobs()) == 1
    assert not (runtime.settings.data_root / "craft/renamed.pdf").exists()


def test_screenplay_metadata_required_before_storage_and_is_immutable(builder_client):
    client, runtime, store, payload = builder_client
    for film in (None, {"title":" ", "release_year":2005, "genre":["Crime"]},
                 {"title":"x"*201, "release_year":2005, "genre":["Crime"]}):
        assert build(client, payload, "screenplays", film=film).status_code == 422
    assert not store.list_jobs() and runtime.starts == 0
    assert not list((runtime.settings.data_root / "screenplays").iterdir())
    film = {"title":"Sin City", "release_year":2005, "genre":["Crime", "Thriller"]}
    first = build(client, payload, "screenplays", film=film)
    assert first.status_code == 202
    equivalent = build(client, payload, "screenplays", film={**film, "genre":["Thriller", "Crime"]})
    assert equivalent.status_code == 202 and equivalent.json()["reused"]
    for field, value in (("title", "Another film"), ("release_year", 2006), ("genre", ["Drama"])):
        response = build(client, payload, "screenplays", film={**film, field:value})
        assert response.status_code == 409
    assert len(store.list_jobs()) == 1


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.PAUSED, JobStatus.COMPLETE])
def test_reupload_never_retries_or_reprocesses_terminal_job(builder_client, status):
    client, runtime, store, payload = builder_client
    build(client, payload)
    managed = ManagedJobStore(store.database)
    job = managed.claim_next()
    if status == JobStatus.COMPLETE:
        store.update_progress(job.job_id, ProcessingStage.INDEXING, 1, 1)
    store.finish(job.job_id, status, "synthetic failure" if status == JobStatus.FAILED else None)
    starts = runtime.starts
    response = build(client, payload)
    assert response.status_code == 202
    assert response.json()["job"]["status"] == status.value
    assert response.json()["reused"] and runtime.starts == starts
    assert managed.claim_next() is None


@pytest.mark.parametrize("failure", ["blocked", "start_failure"])
def test_readiness_or_startup_failure_saves_no_source_or_job(builder_client, failure):
    client, runtime, store, payload = builder_client
    setattr(runtime, failure, True)
    response = build(client, payload)
    assert response.status_code == 503
    assert store.list_jobs() == []
    assert not list((runtime.settings.data_root / "craft").iterdir())


def test_disabled_builder_does_not_save_file_or_activate(builder_client, monkeypatch):
    client, runtime, store, payload = builder_client
    monkeypatch.setenv("BUILDER_EXECUTION_ENABLED", "0")
    assert build(client, payload).status_code == 503
    assert not store.list_jobs() and runtime.starts == 0
    assert not list((runtime.settings.data_root / "craft").iterdir())


def test_failed_activation_pauses_saved_job_and_retry_does_not_restart(builder_client):
    client, runtime, store, payload = builder_client
    runtime.activation_failure = True
    assert build(client, payload).status_code == 503
    job = store.list_jobs()[0]
    assert job.status == JobStatus.PAUSED
    assert "Resume" in job.pause_reason
    starts = runtime.starts
    response = build(client, payload)
    assert response.status_code == 202 and response.json()["job"]["status"] == "paused"
    assert runtime.starts == starts


def test_completed_legacy_source_is_not_queued(builder_client, monkeypatch):
    from types import SimpleNamespace
    import src.builder.api as api
    client, runtime, store, payload = builder_client
    source = runtime.settings.data_root / "craft/old.pdf"
    source.write_bytes(payload)
    monkeypatch.setattr(api, "CorpusInventory", lambda *a, **k: SimpleNamespace(
        describe=lambda ref: SimpleNamespace(status="complete")))
    response = build(client, payload)
    assert response.status_code == 409 and "not reprocessed" in response.json()["detail"]
    assert not store.list_jobs() and runtime.starts == 0
    assert source.read_bytes() == payload


def test_occupied_filename_and_invalid_pdf_do_not_overwrite(builder_client):
    client, runtime, store, payload = builder_client
    path = runtime.settings.data_root / "craft/new.pdf"
    path.write_bytes(b"existing content")
    assert build(client, payload).status_code == 409
    assert path.read_bytes() == b"existing content" and not store.list_jobs()
    assert build(client, b"not a PDF", filename="bad.pdf").status_code == 422
    assert build(client, payload, filename="../escape.pdf").status_code == 422


def test_explicit_legacy_resume_uses_managed_activation(builder_client, monkeypatch):
    import main
    client, runtime, store, payload = builder_client
    build(client, payload)
    job = ManagedJobStore(store.database).claim_next()
    store.finish(job.job_id, JobStatus.PAUSED, "usage pause")
    monkeypatch.setattr(main, "runtime_for", lambda *args: runtime)
    starts = runtime.starts
    response = client.post(f"/jobs/{job.job_id}/resume")
    assert response.status_code == 202 and response.json()["status"] == "queued"
    assert runtime.starts == starts + 1
    assert ManagedJobStore(store.database).claim_next().job_id == job.job_id


@pytest.mark.parametrize("claimed", [False, True])
def test_interrupted_managed_job_resumes_without_uploading_another_pdf(builder_client, monkeypatch, claimed):
    import main
    client, runtime, store, payload = builder_client
    build(client, payload)
    managed = ManagedJobStore(store.database)
    job = managed.claim_next() if claimed else store.list_jobs()[0]
    monkeypatch.setattr(main, "runtime_for", lambda *args: runtime)
    before = store.database.read_bytes()
    one = client.get(f"/jobs/{job.job_id}")
    assert one.status_code == 200 and one.json()["interrupted"] is True
    assert client.get("/jobs").json()[0]["interrupted"] is True
    assert store.database.read_bytes() == before
    response = client.post(f"/jobs/{job.job_id}/resume")
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    assert len(store.list_jobs()) == 1
    assert managed.claim_next().job_id == job.job_id


def test_running_job_with_live_worker_cannot_be_resumed(builder_client, monkeypatch):
    import fcntl
    import main
    client, runtime, store, payload = builder_client
    build(client, payload)
    job = ManagedJobStore(store.database).claim_next()
    monkeypatch.setattr(main, "runtime_for", lambda *args: runtime)
    with runtime.worker_lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert client.get(f"/jobs/{job.job_id}").json()["interrupted"] is False
        assert client.post(f"/jobs/{job.job_id}/resume").status_code == 409
    assert store.get(job.job_id).status == JobStatus.RUNNING


def test_delete_endpoint_requires_exact_confirmation_and_registered_identity(builder_client,monkeypatch):
    from src.builder import removal
    client,runtime,store,payload=builder_client
    job=build(client,payload).json()["job"]
    ref=job["document"]
    calls=[]
    monkeypatch.setattr(removal,"remove_index",lambda rt,d: calls.append(d) or (2,1,True))
    assert client.post("/builder/documents/delete",json={"document":ref,"confirmation":"wrong.pdf"}).status_code==422
    assert client.post("/builder/documents/delete",json={"document":ref,"confirmation":ref["filename"]}).status_code==409
    paused=client.post("/builder/jobs/"+job["job_id"]+"/pause")
    assert paused.status_code==200 and paused.json()["status"]=="paused"
    cancel=client.post("/builder/jobs/"+job["job_id"]+"/cancel",json={"document":ref,"confirmation":ref["filename"]})
    assert cancel.status_code==200 and cancel.json()["pending"] is False
    assert len(calls)==1 and store.list_jobs()==[]
    assert not (runtime.settings.data_root/"craft/new.pdf").exists()


def test_completed_delete_endpoint_does_not_start_worker(builder_client,monkeypatch):
    from src.builder import removal
    client,runtime,store,payload=builder_client
    job=build(client,payload).json()["job"]
    record=ManagedJobStore(store.database).claim_next()
    store.update_progress(record.job_id,ProcessingStage.INDEXING,1,1)
    store.finish(record.job_id,JobStatus.COMPLETE)
    monkeypatch.setattr(removal,"remove_index",lambda rt,d:(210,61,True))
    starts=runtime.starts
    response=client.post("/builder/documents/delete",json={"document":job["document"],"confirmation":job["document"]["filename"]})
    assert response.status_code==200,response.text
    assert response.json()["knowledge_rows_removed"]==210 and response.json()["passage_vectors_removed"]==61
    assert runtime.starts==starts and not store.list_jobs()
