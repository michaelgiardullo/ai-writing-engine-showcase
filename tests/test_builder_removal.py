"""Removal controls: local-only fixtures, plus a disposable PostgreSQL integration."""
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import psycopg
from psycopg import sql

from src.builder import removal
from src.builder.runtime import BuilderRuntime, ManagedJobStore
from src.config import Settings
from src.jobs.schemas import DocumentReference, JobCreate, JobStatus, ProcessingStage
from src.jobs.store import JobStore, JobStopRequested, CANCEL_REQUEST, REMOVAL_PENDING
from src.jobs.worker import Worker
from src.knowledge.database import vector_literal
from src.knowledge.craft import CraftDatabase
from src.knowledge.screenplay import ScreenplayDatabase
from src.knowledge.passage_vectors import PassageVectors


@pytest.fixture
def local(tmp_path, monkeypatch):
    for name in ("craft", "screenplays"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("BUILDER_EXECUTION_ENABLED", "1")
    settings = Settings(data_root=tmp_path, job_database=tmp_path / "jobs.sqlite3", _env_file=None)
    runtime = BuilderRuntime(settings)
    return runtime, ManagedJobStore(runtime.database)


def make_source(runtime, store, name="sample.pdf", collection="craft", data=b"test source", register=True):
    path = runtime.settings.get_collection_path(collection) / name
    path.write_bytes(data)
    doc = DocumentReference(collection=collection, filename=name, sha256=hashlib.sha256(data).hexdigest())
    job = None
    if register:
        job = store.create(JobCreate(document=doc))
        store.activate(job.job_id)
    return doc, job, path


def complete(store, job):
    assert store.claim_next().job_id == job.job_id
    store.update_progress(job.job_id, ProcessingStage.INDEXING, 1, 1)
    store.finish(job.job_id, JobStatus.COMPLETE)
    return store.get(job.job_id)


def test_pause_queued_and_resume_without_processing_other_jobs(local):
    runtime, store = local
    _, job, _ = make_source(runtime, store)
    _, other, _ = make_source(runtime, store, "other.pdf", data=b"other")
    paused = store.request_stop(job.job_id)
    assert paused.status == JobStatus.PAUSED
    assert store.claim_next().job_id == other.job_id
    assert store.resume(job.job_id).status == JobStatus.QUEUED


def test_worker_honors_running_pause_after_saved_progress(local):
    runtime, store = local
    _, job, _ = make_source(runtime, store)
    class Pipeline:
        def process(self, claimed, progress):
            store.request_stop(claimed.job_id)
            progress(ProcessingStage.CLASSIFICATION, 15, 100)
            pytest.fail("Work continued past a pause checkpoint")
    assert Worker(store, Pipeline()).run_once()
    result = store.get(job.job_id)
    assert result.status == JobStatus.PAUSED and result.stage_done == 15
    assert store.resume(job.job_id).status == JobStatus.QUEUED


def test_worker_cancels_and_cleans_only_selected_job(local, monkeypatch):
    runtime, store = local
    doc, job, source = make_source(runtime, store)
    _, other, other_path = make_source(runtime, store, "other.pdf", data=b"other")
    monkeypatch.setattr(removal, "remove_index", lambda *args: (0,0,True))
    class Pipeline:
        def process(self, claimed, progress):
            store.request_stop(claimed.job_id, cancel=True)
            progress(ProcessingStage.CLASSIFICATION, 10, 100)
            pytest.fail("Work continued after cancellation")
    worker = Worker(store, Pipeline(), cleanup=lambda j: removal.remove_document(runtime,store,j.document,j))
    assert worker.run_once()
    assert store.get(job.job_id).pause_reason == CANCEL_REQUEST
    with pytest.raises(ValueError):
        store.resume(job.job_id)
    assert worker.run_once()
    assert store.get(job.job_id) is None and not source.exists()
    assert store.get(other.job_id).status == JobStatus.QUEUED
    assert other_path.read_bytes() == b"other"
    assert removal.legacy_removed(runtime.settings,doc.collection,doc.sha256)


def test_cancel_wins_race_with_completion(local):
    runtime,store = local
    _,job,_ = make_source(runtime,store)
    store.claim_next()
    store.update_progress(job.job_id, ProcessingStage.INDEXING,1,1)
    store.request_stop(job.job_id,cancel=True)
    store.finish(job.job_id,JobStatus.COMPLETE)
    assert store.next_cancellation().job_id == job.job_id


def test_interrupted_cancel_not_resumed_as_ingestion(local):
    runtime,store = local
    _,job,_ = make_source(runtime,store)
    store.claim_next()
    store.request_stop(job.job_id,cancel=True)
    store.pause_interrupted()
    assert store.next_cancellation().job_id == job.job_id
    assert store.claim_next() is None


def test_delete_exact_complete_source_and_recovery_copy(local, monkeypatch):
    runtime,store = local
    doc,job,source = make_source(runtime,store)
    job = complete(store,job)
    checkpoint = store.database.parent / "ingestion" / str(job.job_id)
    checkpoint.mkdir(parents=True)
    (checkpoint/"saved.json").write_text("{}")
    _,other,other_path = make_source(runtime,store,"other.pdf",data=b"other")
    calls=[]
    monkeypatch.setattr(removal,"remove_index",lambda rt, d: calls.append(d) or (7,3,True))
    result=removal.remove_document(runtime,store,doc,job)
    assert calls == [doc] and result.knowledge_rows_removed==7 and result.passage_vectors_removed==3
    assert not source.exists() and not checkpoint.exists()
    assert store.get(job.job_id) is None and store.get(other.job_id).status==JobStatus.QUEUED
    assert other_path.read_bytes()==b"other"
    receipt=removal.receipt_path(runtime.settings,doc.collection,doc.sha256)
    assert json.loads(receipt.read_text())["state"]=="complete"
    assert (receipt.parent/"source.pdf").read_bytes()==b"test source"
    assert (store.database.parent/".builder-trash/checkpoints"/str(job.job_id)/"saved.json").read_text()=="{}"


def test_fingerprint_and_duplicate_guard_precede_database_changes(local, monkeypatch):
    runtime,store=local
    doc,job,source=make_source(runtime,store)
    job=complete(store,job)
    monkeypatch.setattr(removal,"remove_index",lambda *args: pytest.fail("Database should not be touched"))
    source.write_bytes(b"changed")
    with pytest.raises(removal.RemovalConflict,match="changed"):
        removal.remove_document(runtime,store,doc,job)
    source.write_bytes(b"test source")
    (source.parent/"duplicate.pdf").write_bytes(source.read_bytes())
    with pytest.raises(removal.RemovalConflict,match="identical"):
        removal.remove_document(runtime,store,doc,job)
    assert source.exists() and store.get(job.job_id).status==JobStatus.COMPLETE


def test_failed_export_preserves_source_and_retry_receipt(local, monkeypatch):
    runtime,store=local
    doc,job,source=make_source(runtime,store)
    store.request_stop(job.job_id,cancel=True,interrupted=True)
    job=store.get(job.job_id)
    def fail(*args):
        raise OSError("synthetic export failure")
    monkeypatch.setattr(removal,"remove_index",fail)
    with pytest.raises(OSError):
        removal.remove_document(runtime,store,doc,job)
    assert source.exists() and removal.pending_removal(runtime.settings,doc.collection,doc.sha256)
    assert store.get(job.job_id).pause_reason==REMOVAL_PENDING
    with pytest.raises(ValueError):
        store.resume(job.job_id)
    monkeypatch.setattr(removal,"remove_index",lambda *args:(0,0,True))
    removal.remove_document(runtime,store,doc,store.get(job.job_id))
    assert not source.exists() and store.get(job.job_id) is None


def test_delete_requires_worker_lock(local):
    runtime,store=local
    with removal.idle_worker_lock(runtime):
        with pytest.raises(removal.RemovalConflict,match="active"):
            with removal.idle_worker_lock(runtime):
                pytest.fail("Two removals acquired the worker lock")


def test_confirmation_and_collection_validation(local):
    runtime,store=local
    doc,_,_=make_source(runtime,store)
    for confirmation in ("", "different.pdf"):
        with pytest.raises(ValueError):
            removal.RemovalRequest(document=doc,confirmation=confirmation)
    with pytest.raises(ValueError):
        removal.RemovalRequest(document=doc.model_copy(update={"collection":"other"}),confirmation=doc.filename)


def test_actual_postgres_source_deletion_and_export(local, monkeypatch):
    """No production connection is accepted. Workflow creates and drops a unique empty DB."""
    dsn=os.environ.get("BUILDER_REMOVAL_TEST_DSN")
    if not dsn:
        pytest.skip("Disposable PostgreSQL test database not configured")
    from psycopg.conninfo import conninfo_to_dict
    name=conninfo_to_dict(dsn).get("dbname","")
    assert name.startswith("builder_removal_qa_") and name not in ("ai_writing_craft","ai_writing_screenplays")
    runtime,store=local
    monkeypatch.setenv("CRAFT_DSN",dsn)
    monkeypatch.setenv("SCREENPLAY_DSN",dsn)
    monkeypatch.delenv("PGOPTIONS",raising=False)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT current_database()").fetchone()[0]==name
    craft=CraftDatabase(dsn)
    screen=ScreenplayDatabase(dsn)
    craft.initialize()
    screen.initialize()
    PassageVectors(craft,"craft").initialize()
    PassageVectors(screen,"screenplays").initialize()
    doc,job,source=make_source(runtime,store,"selected.pdf","screenplays",b"selected")
    job=complete(store,job)
    other,_,other_path=make_source(runtime,store,"neighbor.pdf","screenplays",b"neighbor",register=False)
    book,_,book_path=make_source(runtime,store,"book.pdf","craft",b"book",register=False)
    vector=vector_literal([1.0]+[0.0]*1023)
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO taxonomy VALUES ('scene','Scene','scene.01','Action')")
        for ref,key,prefix in [(doc,"target","screenplay"),(other,"neighbor","screenplay"),(book,"book","craft")]:
            if prefix=="screenplay":
                conn.execute("INSERT INTO screenplay_documents VALUES (%s,%s,%s,%s,%s,%s,%s)",(key,ref.filename,key,["Drama"],2001,1,ref.sha256))
            else:
                conn.execute("INSERT INTO craft_documents VALUES (%s,%s,%s,%s)",(key,ref.filename,1,ref.sha256))
            conn.execute(sql.SQL("""INSERT INTO {} (knowledge_id,passage_id,document_id,subcategory_id,subcategory_rank,
              subcategory_explanation,passage_explanation,original_text,start_line,end_exclusive,text_sha256,
              embedding,embedding_model,embedding_input_sha256)
              VALUES (%s,%s,%s,'scene.01',1,'explanation','reason',%s,1,2,'hash',%s::vector,'test','hash')""").format(sql.Identifier(prefix+"_knowledge")),
              (key+"-k",key+"-p",key,b"source",vector))
            conn.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,'hash','test',%s::vector)").format(sql.Identifier(prefix+"_passage_vectors")),(key+"-p",key,vector))
    with removal.idle_worker_lock(runtime):
        result=removal.remove_document(runtime,store,doc,job)
    assert result.knowledge_rows_removed==result.passage_vectors_removed==1 and result.local_export_updated
    with psycopg.connect(dsn) as conn:
        for table in ("screenplay_documents","screenplay_knowledge","screenplay_passage_vectors"):
            assert conn.execute(sql.SQL("SELECT document_id FROM {}").format(sql.Identifier(table))).fetchall()==[("neighbor",)]
        for table in ("craft_documents","craft_knowledge","craft_passage_vectors"):
            assert conn.execute(sql.SQL("SELECT document_id FROM {}").format(sql.Identifier(table))).fetchall()==[("book",)]
        assert conn.execute("SELECT count(*) FROM taxonomy").fetchone()[0]==1
    assert other_path.read_bytes()==b"neighbor" and book_path.read_bytes()==b"book"
    assert not source.exists() and store.get(job.job_id) is None
    archive=runtime.settings.data_root/"databases/screenplays.dump"
    assert archive.is_file() and archive.stat().st_size>0
    import subprocess
    rendered=subprocess.run(["pg_restore","--data-only","--table=screenplay_documents","--file=-",str(archive)],capture_output=True,text=True,check=True).stdout
    assert "neighbor.pdf" in rendered and "selected.pdf" not in rendered
