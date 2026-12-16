"""Read saved Writer records without invoking migrations, inference or writes."""
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID
import json
import sqlite3

MAX_RECORD_BYTES = 2 * 1024 * 1024
MAX_RUNS = 20

class RecordUnavailable(LookupError):
    """Safe failure; never include manuscript text, SQL parameters or paths."""

class WriterReader:
    def __init__(self, database: Path, project_id: UUID):
        self.database = Path(database).resolve()
        self.project_id = str(UUID(str(project_id)))

    @contextmanager
    def _read(self):
        # No ProjectStore/WritingJobs constructor: those perform schema writes.
        connection = None
        try:
            connection = sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            if not connection.execute("SELECT 1 FROM writer_projects WHERE id=?", (self.project_id,)).fetchone():
                raise RecordUnavailable("Configured project is unavailable")
            yield connection
        except (sqlite3.Error, OSError, json.JSONDecodeError) as exc:
            raise RecordUnavailable("Writer database unavailable or incompatible") from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _decode(row):
        if row is None:
            raise RecordUnavailable("Requested saved record is unavailable")
        if row[0] is None:
            raise RecordUnavailable("Saved record exceeds the safe response size")
        return json.loads(row[0])

    @staticmethod
    def _bounded(column):
        # Only called with static internal column names, never tool arguments.
        return f"CASE WHEN length(CAST({column} AS BLOB)) <= {MAX_RECORD_BYTES} THEN {column} END"

    def _run(self, db, run_id):
        row = db.execute(
            "SELECT " + self._bounded("record_json") +
            " FROM writer_writing_jobs WHERE project_id=? AND id=?",
            (self.project_id, str(run_id))).fetchone()
        return self._decode(row)

    @staticmethod
    def _summary(record):
        fields = ("id", "project_id", "scene_id", "scene_title", "project_title", "run_label",
                  "run_notes", "status", "stage", "created_at", "updated_at", "target_words",
                  "revisions_done", "reviews_done", "draft_count", "reference_count",
                  "research_status", "last_research_outcome", "audit_version", "options", "error")
        return {key: record[key] for key in fields if key in record}

    def list_runs(self, limit=10, scene_id=None, completed_only=False):
        if type(limit) is not int or not 1 <= limit <= MAX_RUNS:
            raise RecordUnavailable("Run limit must be 1–20")
        with self._read() as db:
            params = [self.project_id]
            where = "project_id=?"
            if scene_id is not None:
                where += " AND scene_id=?"
                params.append(str(scene_id))
            if completed_only:
                where += " AND status='ready' AND json_extract(record_json,'$.stage')='complete'"
            rows = db.execute(
                "SELECT " + self._bounded("record_json") +
                " FROM writer_writing_jobs WHERE " + where +
                " ORDER BY created_at DESC,rowid DESC LIMIT ?", (*params, limit))
            return [self._summary(self._decode(row)) for row in rows]

    def latest_run(self, scene_id=None, completed_only=False):
        runs = self.list_runs(1, scene_id, completed_only)
        if not runs:
            raise RecordUnavailable("No matching writing runs")
        return runs[0]

    def version_index(self, run_id):
        with self._read() as db:
            record = self._run(db, run_id)
            indexes = {}
            for table, name in (("writer_draft_versions", "drafts"),
                                ("writer_director_reviews", "reviews"),
                                ("writer_research_snapshots", "research_steps")):
                rows = db.execute("SELECT number, " + self._bounded("metadata_json") +
                                  " FROM " + table + " WHERE job_id=? ORDER BY number",
                                  (str(run_id),))
                indexes[name] = [json.loads(row[1]) if row[1] else {"number": row[0]}
                                 for row in rows]
            return {"run": self._summary(record), **indexes}

    def _numbered(self, run_id, table, number=None):
        with self._read() as db:
            self._run(db, run_id)
            sql = "SELECT " + self._bounded("record_json") + " FROM " + table + " WHERE job_id=?"
            params = [str(run_id)]
            if number is not None:
                if type(number) is not int or not 0 <= number <= 100:
                    raise RecordUnavailable("Invalid saved version number")
                sql += " AND number=?"
                params.append(number)
            sql += " ORDER BY number DESC LIMIT 1"
            return self._decode(db.execute(sql, params).fetchone())

    def draft(self, run_id, number=None):
        return self._numbered(run_id, "writer_draft_versions", number)

    def review(self, run_id, number):
        return self._numbered(run_id, "writer_director_reviews", number)

    def research(self, run_id, number, include_passages=False):
        data = self._numbered(run_id, "writer_research_snapshots", number)
        if not include_passages:
            # Preserve references, rationale, query provenance and decisions,
            # but do not send original source passage text by default.
            for ref in data.get("effective_references") or []:
                ref.pop("passage", None)
            trace = data.get("trace") or {}
            for ref in trace.get("references") or []:
                ref.pop("passage", None)
            for ref in data.get("excluded_references") or []:
                if isinstance(ref, dict):
                    ref.pop("passage", None)
        return data

    def captured_inputs(self, run_id, include_prompt=False):
        with self._read() as db:
            self._run(db, run_id)
            # Match the attempt that actually produced version zero.
            initial = db.execute("SELECT json_extract(record_json,'$.attempt') FROM writer_draft_versions WHERE job_id=? AND number=0", (str(run_id),)).fetchone()
            sql = "SELECT " + self._bounded("record_json") + " FROM writer_input_snapshots WHERE job_id=?"
            params = [str(run_id)]
            if initial:
                sql += " AND attempt=?"
                params.append(initial[0] or 1)
            sql += " ORDER BY attempt DESC LIMIT 1"
            row = db.execute(sql, params).fetchone()
            if row is None:
                return {"source_status": "not_captured", "job_id": str(run_id)}
            data = self._decode(row)
            if not include_prompt:
                data.pop("initial_writer_prompt", None)
            return data
