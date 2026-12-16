"""Actual job execution timestamps, separate from immutable historical payloads."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from src.config import Settings

router = APIRouter(tags=["processing jobs"])
TERMINAL = frozenset(("complete", "ready", "failed", "needs_revision", "clarification_required"))


def table_exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def record_transition(conn, kind, job_id, previous, current, now):
    """Persist first observed worker claim and final transition in the same transaction."""
    if previous == current or current not in TERMINAL | {"running", "queued"}:
        return
    # Restoring a historical stale record is not a new execution or completion.
    if current in TERMINAL and previous not in ("running", "queued", "clarification_required"):
        return
    stamp = now.isoformat() if isinstance(now, datetime) else now
    conn.execute("""CREATE TABLE IF NOT EXISTS processing_job_times (
        kind TEXT NOT NULL, job_id TEXT NOT NULL, started_at TEXT, finished_at TEXT,
        PRIMARY KEY(kind, job_id)
    )""")
    conn.execute("INSERT OR IGNORE INTO processing_job_times(kind,job_id) VALUES (?,?)",
                 (kind, str(job_id)))
    if current == "running":
        conn.execute("""UPDATE processing_job_times
            SET started_at=COALESCE(started_at,?),finished_at=NULL WHERE kind=? AND job_id=?""",
            (stamp, kind, str(job_id)))
    elif current == "queued":
        conn.execute("UPDATE processing_job_times SET finished_at=NULL WHERE kind=? AND job_id=?",
                     (kind, str(job_id)))
    else:
        conn.execute("UPDATE processing_job_times SET finished_at=? WHERE kind=? AND job_id=?",
                     (stamp, kind, str(job_id)))


def writer_transition(conn, kind, table, job, now):
    previous = conn.execute("SELECT status FROM " + table + " WHERE id=?", (str(job.id),)).fetchone()
    if previous is not None:
        record_transition(conn, kind, job.id, previous["status"], job.status, now)


def remove_timing(conn, kind, job_id):
    if table_exists(conn, "processing_job_times"):
        conn.execute("DELETE FROM processing_job_times WHERE kind=? AND job_id=?", (kind, str(job_id)))


class JobTimes(BaseModel):
    started_at: datetime | None = None
    finished_at: datetime | None = None
    submitted_at: datetime
    last_update_at: datetime
    stored_status: str


def timestamp_rows(path, *, writer):
    """Read-only even for legacy databases; never fabricate historical start/finish."""
    if not Path(path).is_file():
        return {}
    result = {}
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        timings = {}
        if table_exists(conn, "processing_job_times"):
            timings = {(r["kind"],r["job_id"]):dict(r) for r in conn.execute("SELECT * FROM processing_job_times")}
        if not writer:
            if not table_exists(conn,"jobs"):
                return result
            for row in conn.execute("SELECT job_id,created_at,updated_at,status FROM jobs"):
                key = ("builder",row["job_id"])
                timing = timings.get(key,{})
                result[":".join(key)] = JobTimes(started_at=timing.get("started_at"),
                    finished_at=timing.get("finished_at"),submitted_at=row["created_at"],
                    last_update_at=row["updated_at"],stored_status=row["status"])
            return result
        for kind,table in (("assessment","writer_assessments"),("research","writer_research_jobs"),("writing","writer_writing_jobs")):
            if not table_exists(conn,table):
                continue
            rows = conn.execute("SELECT id,created_at,status,json_extract(record_json,'$.updated_at') AS updated_at,"
                "json_extract(record_json,'$.assessment_id') AS assessment_id FROM "+table)
            for row in rows:
                key = (kind,row["id"])
                timing = timings.get(key,{})
                started = timing.get("started_at")
                if kind=="writing" and row["assessment_id"]:
                    # Include the linked Director execution only when it began
                    # during this run, not an older reused assignment.
                    assessment_start = timings.get(("assessment",row["assessment_id"]),{}).get("started_at")
                    if assessment_start and datetime.fromisoformat(assessment_start)>=datetime.fromisoformat(row["created_at"]):
                        if started is None or datetime.fromisoformat(assessment_start)<datetime.fromisoformat(started):
                            started = assessment_start
                result[":".join(key)] = JobTimes(started_at=started,finished_at=timing.get("finished_at"),
                    submitted_at=row["created_at"],last_update_at=row["updated_at"] or row["created_at"],
                    stored_status=row["status"])
    return result


@router.get("/processing-job-times", response_model=dict[str, JobTimes])
def processing_job_times():
    settings = Settings()
    try:
        return timestamp_rows(settings.job_database,writer=False) | timestamp_rows(
            settings.data_root/"writer.sqlite3",writer=True)
    except (OSError,sqlite3.Error,ValueError) as error:
        raise HTTPException(503,"Processing timestamps unavailable") from error
