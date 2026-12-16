import sqlite3
import json
from datetime import datetime, timezone
from src.jobs.schemas import JobStatus, ProcessingStage, ReviewSummary
from src.knowledge.screenplay_metadata import FilmMetadata
from contextlib import closing
from pathlib import Path
from uuid import UUID

from src.jobs.schemas import DocumentReference, JobCreate, JobRecord
from src.jobs.timing import record_transition, remove_timing


PAUSE_REQUEST = "Pause requested; stopping at the next safe checkpoint."
CANCEL_REQUEST = "Cancellation requested; stopping at the next safe checkpoint before removing the source."
REMOVAL_PENDING = "Removal pending; retry Delete document or Cancel to finish cleanup."
CANCEL_RETRY = "Cancellation cleanup incomplete; retry Cancel or Delete document."


class JobStopRequested(RuntimeError):
    """Cooperative stop after the current durable unit of work."""


class JobAlreadyExistsError(ValueError):
    """Indicate that a processing job already exists for the document."""


class JobStore:
    """Persist processing jobs in a local SQLite database."""

    def __init__(self, database: str | Path) -> None:
        """Initialize the database and create the jobs table if necessary."""
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)

        # The connection context commits successful writes or rolls them back.
        # closing() also closes the connection when the block exits.
        with closing(self._connect()) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    collection TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error TEXT,
                    UNIQUE (collection, sha256)
                )
            """)

            columns = {r["name"] for r in connection.execute("PRAGMA table_info(jobs)")}
            for name, declaration in (("film","TEXT"),("stage_done","INTEGER NOT NULL DEFAULT 0"),
                    ("stage_total","INTEGER NOT NULL DEFAULT 0"),("pause_reason","TEXT")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE jobs ADD COLUMN {name} {declaration}")

    def _connect(self) -> sqlite3.Connection:
        """Open a short-lived database connection with named columns."""
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        return connection

    def _from_row(self, row: sqlite3.Row) -> JobRecord:
        """Reconstruct and validate a Pydantic job from a database row."""
        values = dict(row)
        document = DocumentReference(
            collection=values.pop("collection"),
            filename=values.pop("filename"),
            sha256=values.pop("sha256")
        )
        if values.get("film"):
            values["film"] = json.loads(values["film"])
        summary = self.database.parent / "ingestion" / values["job_id"] / "review-summary.json"
        if summary.is_file():
            values["review_summary"] = ReviewSummary.model_validate_json(summary.read_text(encoding="utf-8"))
        return JobRecord(document=document, **values)

    def create(self, request: JobCreate) -> JobRecord:
        """Register a new queued job, rejecting repeated document content."""
        job = JobRecord(document=request.document, film=request.film)

        try:
            with closing(self._connect()) as connection, connection:
                # Bind parameters instead of interpolating values into SQL.
                connection.execute("""
                    INSERT INTO jobs (
                        job_id, collection, filename, sha256, status, stage,
                        created_at, updated_at, error, film
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    str(job.job_id),
                    job.document.collection,
                    job.document.filename,
                    job.document.sha256,
                    job.status.value,
                    job.stage.value,
                    job.created_at.isoformat(),
                    job.updated_at.isoformat(),
                    job.error,
                    job.film.model_dump_json() if job.film else None
                ))
        except sqlite3.IntegrityError as error:
            raise JobAlreadyExistsError(
                "A processing job already exists for this document"
            ) from error

        return job

    def get(self, job_id: UUID) -> JobRecord | None:
        """Retrieve one job by its unique ID, or return None."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (str(job_id),)
            ).fetchone()

        return self._from_row(row) if row is not None else None

    def list_jobs(self) -> list[JobRecord]:
        """Return persisted jobs in creation order."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM jobs ORDER BY created_at, job_id"
            ).fetchall()

        return [self._from_row(row) for row in rows]

    def claim_next(self):
        """Atomically claim the oldest pending job."""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at,job_id LIMIT 1").fetchone()
            if row is None:
                return None
            now = datetime.now(timezone.utc).isoformat()
            record_transition(conn,"builder",row["job_id"],"queued","running",now)
            conn.execute("UPDATE jobs SET status='running',updated_at=?,pause_reason=NULL WHERE job_id=?",
                         (now,row["job_id"]))
            return self._from_row(conn.execute("SELECT * FROM jobs WHERE job_id=?",(row["job_id"],)).fetchone())

    def update_progress(self, job_id, stage, done, total):
        if not 0 <= done <= total:
            raise ValueError("Invalid progress")
        with closing(self._connect()) as conn, conn:
            changed = conn.execute("UPDATE jobs SET stage=?,stage_done=?,stage_total=?,updated_at=? WHERE job_id=? AND status='running'",
                (stage.value,done,total,datetime.now(timezone.utc).isoformat(),str(job_id)))
            if changed.rowcount != 1:
                raise ValueError("Job is not running")

        self.check_stop(job_id)

    def check_stop(self, job_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT pause_reason FROM jobs WHERE job_id=? AND status='running'",
                               (str(job_id),)).fetchone()
        if row and row["pause_reason"] in (PAUSE_REQUEST, CANCEL_REQUEST):
            raise JobStopRequested(row["pause_reason"])

    def request_stop(self, job_id, *, cancel=False, interrupted=False):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status,pause_reason FROM jobs WHERE job_id=?", (str(job_id),)).fetchone()
            if row is None:
                raise ValueError("Job not found")
            if row["status"] == "complete":
                raise ValueError("This job is complete; use Delete document")
            if not cancel and row["status"] not in ("queued", "running"):
                raise ValueError("Only queued or running jobs can be paused")
            if not cancel and row["pause_reason"] in (CANCEL_REQUEST, CANCEL_RETRY, REMOVAL_PENDING):
                raise ValueError("A removal is already pending")
            active = row["status"] == "running" and not interrupted
            reason = CANCEL_REQUEST if cancel else PAUSE_REQUEST if active else "Paused by user. Resume to continue."
            conn.execute("UPDATE jobs SET status=?,pause_reason=?,error=NULL,updated_at=? WHERE job_id=?",
                         ("running" if active else "paused", reason, datetime.now(timezone.utc).isoformat(), str(job_id)))
        return self.get(job_id)

    def next_cancellation(self):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE status='paused' AND pause_reason=? ORDER BY updated_at LIMIT 1",
                               (CANCEL_REQUEST,)).fetchone()
        return self._from_row(row) if row else None

    def mark_removal(self, job_id, reason=REMOVAL_PENDING):
        with closing(self._connect()) as conn, conn:
            changed = conn.execute("UPDATE jobs SET pause_reason=?,updated_at=? WHERE job_id=? AND status NOT IN ('queued','running')",
                                   (reason, datetime.now(timezone.utc).isoformat(), str(job_id)))
            if changed.rowcount != 1:
                raise ValueError("Stop the selected job before removing it")

    def remove(self, job_id, document):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (str(job_id),)).fetchone()
            if row is None:
                return
            if (row["collection"],row["filename"],row["sha256"]) != (document.collection,document.filename,document.sha256) or row["status"] in ("queued","running"):
                raise ValueError("Removal job identity or status changed")
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='builder_requests'").fetchone():
                conn.execute("DELETE FROM builder_requests WHERE job_id=?", (str(job_id),))
            remove_timing(conn,"builder",job_id)
            conn.execute("DELETE FROM jobs WHERE job_id=?", (str(job_id),))

    def finish(self, job_id, status, reason=None):
        if status not in (JobStatus.COMPLETE, JobStatus.FAILED, JobStatus.PAUSED):
            raise ValueError("Invalid terminal state")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT pause_reason FROM jobs WHERE job_id=? AND status='running'", (str(job_id),)).fetchone()
            if row and row["pause_reason"] in (PAUSE_REQUEST, CANCEL_REQUEST):
                status = JobStatus.PAUSED
                reason = CANCEL_REQUEST if row["pause_reason"] == CANCEL_REQUEST else "Paused by user. Resume to continue."
            now = datetime.now(timezone.utc).isoformat()
            changed = conn.execute("UPDATE jobs SET status=?,error=?,pause_reason=?,updated_at=? WHERE job_id=? AND status='running'",
                (status.value,reason if status==JobStatus.FAILED else None,
                 reason if status==JobStatus.PAUSED else None,now,str(job_id)))
            if changed.rowcount != 1:
                raise ValueError("Job is not running")

            record_transition(conn,"builder",job_id,"running",status.value,now)

    def recover_interrupted(self):
        """Called only after obtaining the exclusive worker lock."""
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE jobs SET status='paused',updated_at=? WHERE status='running' AND pause_reason IN (?,?)",
                         (datetime.now(timezone.utc).isoformat(),PAUSE_REQUEST,CANCEL_REQUEST))
            conn.execute("UPDATE jobs SET status='queued',updated_at=? WHERE status='running'",
                         (datetime.now(timezone.utc).isoformat(),))

    def resume(self, job_id):
        with closing(self._connect()) as conn, conn:
            now = datetime.now(timezone.utc).isoformat()
            changed=conn.execute("UPDATE jobs SET status='queued',error=NULL,pause_reason=NULL,updated_at=? WHERE job_id=? AND status IN ('failed','paused') AND COALESCE(pause_reason,'') NOT IN (?,?,?)",
                                 (now,str(job_id),CANCEL_REQUEST,CANCEL_RETRY,REMOVAL_PENDING))
            if changed.rowcount != 1:
                raise ValueError("Only failed or paused jobs can resume")
            record_transition(conn,"builder",job_id,"paused","queued",now)
        return self.get(job_id)
