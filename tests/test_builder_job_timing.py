"""Lifecycle timestamp regressions, without model calls or real project writes."""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.builder.runtime import ManagedJobStore
from src.jobs.schemas import DocumentReference, JobCreate, JobStatus, ProcessingStage
from src.jobs.store import JobStore
from src.jobs.timing import timestamp_rows, record_transition, writer_transition, table_exists


def build(store):
    return store.create(JobCreate(document=DocumentReference(collection="craft", filename="timing.pdf",
        sha256=hashlib.sha256(b"synthetic").hexdigest())))


@pytest.mark.parametrize("managed",[False,True])
def test_actual_claim_progress_pause_resume_and_completion(tmp_path,managed):
    path=tmp_path/"jobs.sqlite3"
    store=(ManagedJobStore if managed else JobStore)(path)
    job=build(store)
    key="builder:"+str(job.job_id)
    before=timestamp_rows(path,writer=False)[key]
    assert before.started_at is None and before.finished_at is None
    if managed: store.activate(job.job_id)
    running=store.claim_next()
    first=timestamp_rows(path,writer=False)[key]
    assert first.started_at == running.updated_at
    assert first.started_at >= first.submitted_at and first.finished_at is None
    store.update_progress(job.job_id,ProcessingStage.CLASSIFICATION,1,10)
    assert timestamp_rows(path,writer=False)[key].started_at==first.started_at
    store.finish(job.job_id,JobStatus.PAUSED,"test pause")
    assert timestamp_rows(path,writer=False)[key].finished_at is None
    store.resume(job.job_id)
    if managed:store.activate(job.job_id)
    store.claim_next()
    store.finish(job.job_id,JobStatus.FAILED,"synthetic error")
    failed=timestamp_rows(path,writer=False)[key]
    assert failed.started_at==first.started_at and failed.finished_at==store.get(job.job_id).updated_at
    store.resume(job.job_id)
    assert timestamp_rows(path,writer=False)[key].finished_at is None
    if managed:store.activate(job.job_id)
    store.claim_next()
    store.update_progress(job.job_id,ProcessingStage.INDEXING,1,1)
    store.finish(job.job_id,JobStatus.COMPLETE)
    done=timestamp_rows(path,writer=False)[key]
    assert done.finished_at==store.get(job.job_id).updated_at
    assert done.started_at==first.started_at and done.finished_at>=done.started_at
    store.mark_removal(job.job_id)
    assert timestamp_rows(path,writer=False)[key].finished_at==done.finished_at
    store.remove(job.job_id,job.document)
    assert key not in timestamp_rows(path,writer=False)


def test_legacy_rows_read_without_migration(tmp_path):
    path=tmp_path/"jobs.sqlite3"
    store=JobStore(path)
    job=build(store)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE jobs SET status='complete',stage='indexing' WHERE job_id=?",(str(job.job_id),))
        assert not table_exists(db,"processing_job_times")
    old=path.read_bytes()
    row=timestamp_rows(path,writer=False)["builder:"+str(job.job_id)]
    assert row.started_at is None and row.finished_at is None
    assert row.stored_status=="complete"
    assert path.read_bytes()==old


def test_writer_timing_separate_from_status_and_reused_assessment(tmp_path):
    path=tmp_path/"writer.sqlite3"
    a="2026-12-07T14:00:00+00:00"
    b="2026-12-07T15:00:00+00:00"
    c="2026-12-07T15:01:00+00:00"
    d="2026-12-07T15:02:00+00:00"
    e="2026-12-07T15:03:00+00:00"
    with sqlite3.connect(path) as db:
        db.row_factory=sqlite3.Row
        for table in ("writer_assessments","writer_research_jobs","writer_writing_jobs"):
            db.execute("CREATE TABLE "+table+" (id TEXT PRIMARY KEY,created_at TEXT,status TEXT,record_json TEXT)")
        def row(table,id,created,status,assessment=None,updated=None):
            db.execute("INSERT INTO "+table+" VALUES(?,?,?,?)",(id,created,status,json.dumps({"updated_at":updated or created,"assessment_id":assessment})))
        row("writer_assessments","a",b,"ready",updated=d)
        row("writer_writing_jobs","w",b,"ready","a",e)
        row("writer_writing_jobs","reused",e,"queued","a")
        row("writer_research_jobs","r",c,"ready","a",e)
        record_transition(db,"assessment","a","queued","running",c)
        record_transition(db,"assessment","a","running","ready",d)
        record_transition(db,"writing","w","queued","running",d)
        record_transition(db,"writing","w","running","ready",e)
        record_transition(db,"research","r","queued","running",d)
        record_transition(db,"research","r","running","ready",e)
        record_transition(db,"writing","w","ready","stale","2026-12-08T00:00:00+00:00")
    result=timestamp_rows(path,writer=True)
    assert result["assessment:a"].started_at==datetime.fromisoformat(c)
    assert result["assessment:a"].finished_at==datetime.fromisoformat(d)
    assert result["writing:w"].started_at==datetime.fromisoformat(c)
    assert result["writing:w"].finished_at==datetime.fromisoformat(e)
    assert result["writing:reused"].started_at is None
    assert result["research:r"].started_at==datetime.fromisoformat(d)
    assert result["research:r"].finished_at==datetime.fromisoformat(e)
