"""Persistent, scene-scoped Director assessment queue."""
from enum import Enum
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import Field

from src.writer.director import (
    DirectorContext, DirectorResponse, DirectorStatus, ClarificationAnswer, ClarificationRound,
)
from src.writer.schemas import InputModel
from src.writer.scene_writing import Effort
from src.writer.prescreen import PrescreenResult
from src.writer.store import ProjectStore, WorkspaceConflict, WorkspaceNotFound


class AssessmentStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    CLARIFICATION_REQUIRED = "clarification_required"
    READY = "ready"
    NEEDS_REVISION = "needs_revision"
    PAUSED = "paused"
    FAILED = "failed"
    STALE = "stale"


class AssessmentPhase(str, Enum):
    PRESCREEN = "prescreen"
    ASSIGNMENT = "assignment"


class AssessmentRecord(InputModel):
    id: UUID
    project_id: UUID
    scene_id: UUID
    context_fingerprint: str
    status: AssessmentStatus
    phase: AssessmentPhase = AssessmentPhase.ASSIGNMENT  # legacy records
    assignment_effort: Effort = "high"
    prescreen_result: PrescreenResult | None = None
    rounds: list[ClarificationRound]
    response: DirectorResponse | None
    error: str | None
    created_at: datetime
    updated_at: datetime


class AssessmentJobSummary(InputModel):
    """Compact monitoring record; no manuscript or full assignment payload."""
    id: UUID
    project_id: UUID
    scene_id: UUID
    project_title: str
    scene_title: str
    status: AssessmentStatus
    phase: AssessmentPhase
    screening_passed: bool | None
    notes: str | None
    revision_fields: list[str]
    error: str | None
    created_at: datetime
    updated_at: datetime


class AssessmentSubmission(InputModel):
    assignment_effort: Effort = "high"


class AnswerSubmission(InputModel):
    assessment_id: UUID
    round_number: int = Field(ge=0, strict=True)
    answers: list[ClarificationAnswer]


class AssessmentStore:
    """Use the existing local writer SQLite file, not another server."""
    def __init__(self, projects: ProjectStore):
        self.projects = projects
        with projects._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS writer_assessments (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    context_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(project_id, scene_id) REFERENCES writer_scenes(project_id, id)
                );
                CREATE INDEX IF NOT EXISTS writer_assessments_scene
                    ON writer_assessments(project_id, scene_id, created_at);
                CREATE INDEX IF NOT EXISTS writer_assessments_queue
                    ON writer_assessments(status, created_at);
            """)

    def _context(self, db, project_id, scene_id):
        try:
            return DirectorContext.from_workspace(self.projects._workspace(db, project_id), scene_id)
        except LookupError as error:
            raise WorkspaceNotFound(str(error)) from error

    @staticmethod
    def _latest(db, project_id, scene_id):
        row = db.execute("""SELECT * FROM writer_assessments
            WHERE project_id=? AND scene_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (str(project_id), str(scene_id))).fetchone()
        return AssessmentRecord.model_validate_json(row["record_json"]) if row else None

    @staticmethod
    def _write(db, record):
        record.updated_at = datetime.fromisoformat(ProjectStore._now())
        from src.jobs.timing import writer_transition
        writer_transition(db,"assessment","writer_assessments",record,record.updated_at)
        db.execute("UPDATE writer_assessments SET status=?,record_json=? WHERE id=?",
                   (record.status.value, record.model_dump_json(), str(record.id)))
        return record

    def _invalidate(self, db, record, context, *, recover_latest=False, persist=True):
        """Compare the stored input snapshot, not storage metadata.

        Explicit writes may migrate old fingerprints without inference. Reads
        compute the same status in memory while preserving every stored byte.
        Only the latest assessment may be recovered; older history must not
        restart a superseded job.
        """
        if record is None:
            return None
        current = context.fingerprint()
        if record.context_fingerprint == current and record.status != AssessmentStatus.STALE:
            return record
        row = db.execute("SELECT context_json FROM writer_assessments WHERE id=?",
                         (str(record.id),)).fetchone()
        snapshot = DirectorContext.model_validate_json(row["context_json"])
        if snapshot.fingerprint() != current:
            if record.status != AssessmentStatus.STALE:
                record.status = AssessmentStatus.STALE
                record.error = "Scene or project creative content changed. Submit a fresh assessment."
                if persist:
                    self._write(db, record)
            return record

        changed = record.context_fingerprint != current
        if changed:
            record.context_fingerprint = current
            if persist:
                db.execute("UPDATE writer_assessments SET fingerprint=? WHERE id=?",
                           (current, str(record.id)))
        if record.status == AssessmentStatus.STALE and recover_latest:
            # Previous versions could mark a valid approval stale on a no-op
            # save. Restore only evidence actually persisted in this record.
            if record.response is not None:
                record.response.validate_for(context)
                if record.response.status == DirectorStatus.READY:
                    record.status = AssessmentStatus.READY
                elif record.prescreen_result is not None:
                    record.status = AssessmentStatus.NEEDS_REVISION
                else:
                    record.status = AssessmentStatus.CLARIFICATION_REQUIRED
                record.error = None
            elif record.prescreen_result is not None:
                if record.prescreen_result.passed:
                    record.phase = AssessmentPhase.ASSIGNMENT
                    record.status = AssessmentStatus.PAUSED
                    record.error = "Saved pre-screen approval restored. Resume the Director assignment without repeating the pre-screen."
                else:
                    record.status = AssessmentStatus.NEEDS_REVISION
                    record.error = None
            else:
                record.status = AssessmentStatus.PAUSED
                record.error = "Original creative inputs restored. Resume the existing assessment."
            changed = True
        if changed and persist:
            self._write(db, record)
        return record

    def latest(self, project_id, scene_id):
        with self.projects._connect() as db:
            db.execute("BEGIN")
            context = self._context(db, project_id, scene_id)
            return self._invalidate(db, self._latest(db, project_id, scene_id), context,
                                    recover_latest=True, persist=False)

    def list_jobs(self) -> list[AssessmentJobSummary]:
        """Expose existing and historical Writer jobs without submitting new work."""
        with self.projects._connect() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT a.record_json, p.title AS project_title,
                s.title AS scene_title FROM writer_assessments a
                JOIN writer_projects p ON p.id=a.project_id
                JOIN writer_scenes s ON s.project_id=a.project_id AND s.id=a.scene_id
                ORDER BY a.created_at DESC, a.rowid DESC""").fetchall()
            workspaces = {}
            seen_scenes = set()
            result = []
            for row in rows:
                record = AssessmentRecord.model_validate_json(row["record_json"])
                key = (record.project_id, record.scene_id)
                latest = key not in seen_scenes
                seen_scenes.add(key)
                if latest or record.status != AssessmentStatus.STALE:
                    if record.project_id not in workspaces:
                        workspaces[record.project_id] = self.projects._workspace(db, record.project_id)
                    context = DirectorContext.from_workspace(workspaces[record.project_id], record.scene_id)
                    self._invalidate(db, record, context, recover_latest=latest, persist=False)
                screen = record.prescreen_result
                result.append(AssessmentJobSummary(
                    id=record.id, project_id=record.project_id, scene_id=record.scene_id,
                    project_title=row["project_title"], scene_title=row["scene_title"],
                    status=record.status, phase=record.phase,
                    screening_passed=screen.passed if screen else None,
                    notes=screen.notes if screen else None,
                    revision_fields=[r.field for r in screen.revisions] if screen else [],
                    error=record.error, created_at=record.created_at, updated_at=record.updated_at,
                ))
            return result

    def submit(self, project_id, scene_id, assignment_effort: Effort | None = None):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.submit_in_transaction(db, project_id, scene_id, assignment_effort)

    def submit_in_transaction(self, db, project_id, scene_id, assignment_effort: Effort | None = None):
        """Register the assessment atomically with its downstream writing job."""
        context = self._context(db, project_id, scene_id)
        existing = self._invalidate(db, self._latest(db, project_id, scene_id), context, recover_latest=True)
        if existing and existing.status != AssessmentStatus.STALE:
            if existing.status in (AssessmentStatus.PAUSED, AssessmentStatus.FAILED):
                if assignment_effort is not None:
                    existing.assignment_effort = assignment_effort
                existing.status = AssessmentStatus.QUEUED
                existing.error = None
                return self._write(db, existing)
            if existing.status == AssessmentStatus.QUEUED and assignment_effort is not None and existing.assignment_effort != assignment_effort:
                existing.assignment_effort = assignment_effort
                return self._write(db, existing)
            # Never change the effort recorded for a completed or running assignment.
            return existing
        now = datetime.fromisoformat(ProjectStore._now())
        record = AssessmentRecord(id=uuid4(), project_id=project_id, scene_id=scene_id,
            context_fingerprint=context.fingerprint(), status=AssessmentStatus.QUEUED,
            phase=AssessmentPhase.PRESCREEN, assignment_effort=assignment_effort or "high", rounds=[], response=None, error=None,
            created_at=now, updated_at=now)
        db.execute("""INSERT INTO writer_assessments
            (id,project_id,scene_id,fingerprint,context_json,status,record_json,created_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (str(record.id),str(project_id),str(scene_id),record.context_fingerprint,
             context.model_dump_json(),record.status.value,record.model_dump_json(),now.isoformat()))
        return record

    def answer(self, project_id, scene_id, submission: AnswerSubmission):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            context = self._context(db, project_id, scene_id)
            record = self._invalidate(db, self._latest(db, project_id, scene_id), context, recover_latest=True)
            if not record or record.id != submission.assessment_id:
                raise WorkspaceConflict("Assessment has changed; refresh before answering.")
            if record.context_fingerprint != context.fingerprint():
                raise WorkspaceConflict("Context changed; submit a fresh assessment.")
            if record.status != AssessmentStatus.CLARIFICATION_REQUIRED or not record.response:
                raise WorkspaceConflict("Assessment is not awaiting answers.")
            if len(record.rounds) != submission.round_number:
                raise WorkspaceConflict("Clarification round changed; refresh before answering.")
            try:
                round_ = ClarificationRound(questions=record.response.questions, answers=submission.answers)
            except ValueError as error:
                raise WorkspaceConflict(str(error)) from error
            record.rounds.append(round_)
            record.status = AssessmentStatus.QUEUED
            record.response = None
            record.error = None
            return self._write(db, record)

    def claim(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM writer_assessments WHERE status='queued' ORDER BY created_at,rowid").fetchall()
            for row in rows:
                record = AssessmentRecord.model_validate_json(row["record_json"])
                current = self._context(db, record.project_id, record.scene_id)
                self._invalidate(db, record, current)
                if record.status == AssessmentStatus.STALE:
                    continue
                context = DirectorContext.model_validate_json(row["context_json"])
                record.status = AssessmentStatus.RUNNING
                self._write(db, record)
                return record, context
            return None

    def finish(self, assessment_id, response=None, *, screening=None, failure=None, paused=False):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM writer_assessments WHERE id=?", (str(assessment_id),)).fetchone()
            if row is None:
                raise WorkspaceNotFound("Assessment not found")
            record = AssessmentRecord.model_validate_json(row["record_json"])
            if record.status != AssessmentStatus.RUNNING:
                return record
            context = self._context(db, record.project_id, record.scene_id)
            self._invalidate(db, record, context)
            if record.status == AssessmentStatus.STALE:
                return record
            if screening is not None:
                if record.phase != AssessmentPhase.PRESCREEN:
                    raise WorkspaceConflict("Pre-screen result does not match the job phase.")
                record.prescreen_result = screening
                record.error = None
                if screening.passed:
                    # Same durable job advances automatically, no second click.
                    record.phase = AssessmentPhase.ASSIGNMENT
                    record.status = AssessmentStatus.QUEUED
                else:
                    record.status = AssessmentStatus.NEEDS_REVISION
            elif response is not None:
                if record.phase != AssessmentPhase.ASSIGNMENT:
                    raise WorkspaceConflict("Assignment cannot bypass the pre-screen.")
                record.response = response.validate_for(context)
                if record.prescreen_result is not None and response.status == DirectorStatus.CLARIFICATION_REQUIRED:
                    # The full Director may catch a genuine ambiguity the cheap screen missed.
                    # New jobs ask for edits to the original form, not another questionnaire.
                    record.status = AssessmentStatus.NEEDS_REVISION
                else:
                    record.status = AssessmentStatus(response.status.value)
                record.error = None
            else:
                record.status = AssessmentStatus.PAUSED if paused else AssessmentStatus.FAILED
                record.error = failure or "Assessment failed."
            return self._write(db, record)

    def recover_interrupted(self):
        """Do not silently spend more quota on interrupted jobs."""
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT record_json FROM writer_assessments WHERE status='running'").fetchall():
                record = AssessmentRecord.model_validate_json(row["record_json"])
                record.status = AssessmentStatus.PAUSED
                record.error = "Worker interrupted. Resume explicitly."
                self._write(db, record)
