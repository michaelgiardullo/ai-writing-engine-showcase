"""One author-facing ChatGPT job: plan searches, retrieve, write an editable scene.

Only the worker performs inference. Every original input and retrieved passage
is saved with the run. No local generative model or legacy writing stage is scheduled.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import traceback
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from src.writer.compose_ai import ComposePlan, ComposeQuestion, ComposeResult, FrontierComposer, ResearchBundle
from src.writer.context_budget import ContextBudgetExceeded
from src.writer.documents import DialogueArea, DocumentStore, DraftSource, ScreenplayBlock, TextBlock, render_screenplay
from src.writer.store import ProjectStore, WorkspaceConflict, WorkspaceNotFound


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StudioNotes(Input):
    text: str
    revision: int


class StudioNotesSave(Input):
    text: str = Field(max_length=1_000_000)
    expected_revision: int = Field(ge=0, strict=True)


class ComposeSubmission(Input):
    expected_document_version: int = Field(ge=0, strict=True)
    model: str = Field(default="gpt-6.3-astra", min_length=1, max_length=200)
    effort: Literal["low", "medium", "high", "xhigh"] = "low"


class ComposeAnswer(Input):
    question_id: str
    text: str = Field(min_length=1, max_length=50_000)


class ComposeAnswers(Input):
    answers: list[ComposeAnswer] = Field(min_length=1)


class ComposeApply(Input):
    expected_document_version: int = Field(ge=0, strict=True)


class ComposeJob(Input):
    id: UUID
    project_id: UUID
    scene_id: UUID
    status: Literal["queued", "running", "needs_information", "completed", "failed", "awaiting_apply"]
    stage: Literal["planning", "research", "writing", "complete"]
    model: str
    effort: str
    questions: list[ComposeQuestion] = Field(default_factory=list)
    error: str | None = None
    document_version: int | None = None
    created_at: datetime
    updated_at: datetime
    # Submission, the first worker claim and the generated result are distinct.
    started_at: datetime | None = None
    completed_at: datetime | None = None


class ComposeJobs:
    def __init__(self, projects: ProjectStore):
        self.projects = projects
        self.documents = DocumentStore(projects)
        with projects._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS writer_studio_notes (
                    project_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    text TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(project_id, revision),
                    FOREIGN KEY(project_id) REFERENCES writer_projects(id)
                );
                CREATE TABLE IF NOT EXISTS writer_compose_jobs (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, scene_id TEXT NOT NULL,
                    status TEXT NOT NULL, stage TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    record_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
                    FOREIGN KEY(project_id, scene_id) REFERENCES writer_scenes(project_id,id)
                );
                CREATE INDEX IF NOT EXISTS writer_compose_queue ON writer_compose_jobs(status, created_at);
                CREATE INDEX IF NOT EXISTS writer_compose_scene ON writer_compose_jobs(project_id, scene_id, created_at);
            """)

    def _notes(self, db, project_id) -> StudioNotes:
        self.projects._require_project(db, project_id)
        row = db.execute("SELECT text,revision FROM writer_studio_notes WHERE project_id=? ORDER BY revision DESC LIMIT 1",
                         (str(project_id),)).fetchone()
        if row:
            return StudioNotes.model_validate(dict(row))
        # Show old author notes in one editable area; originals stay archived.
        rows = db.execute("""SELECT n.*, c.name FROM writer_notes n
            LEFT JOIN writer_characters c ON n.character_id=c.id AND n.project_id=c.project_id
            WHERE n.project_id=? AND n.author='user' ORDER BY n.created_at,n.id""", (str(project_id),))
        parts = []
        for item in rows:
            label = (item["name"] + ": ") if item["name"] else ("Continuity: " if item["scope"] == "continuity" else "")
            parts.append(label + item["text"])
        return StudioNotes(text="\n\n".join(parts), revision=0)

    def notes(self, project_id) -> StudioNotes:
        with self.projects._connect() as db:
            return self._notes(db, project_id)

    def save_notes(self, project_id, request: StudioNotesSave) -> StudioNotes:
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._notes(db, project_id)
            if current.revision != request.expected_revision:
                raise WorkspaceConflict("Project notes changed in another window. Reload before saving; your notes were not overwritten.")
            if current.text == request.text:
                return current
            saved = StudioNotes(text=request.text, revision=current.revision + 1)
            db.execute("INSERT INTO writer_studio_notes VALUES (?,?,?,?)",
                       (str(project_id), saved.revision, saved.text, self.projects._now()))
            self.projects._touch(db, project_id, self.projects._now())
            return saved

    def _context(self, db, project_id, scene_id):
        workspace = self.projects._workspace(db, project_id)
        scene = next((scene for scene in workspace.scenes if scene.id == scene_id), None)
        if scene is None:
            raise WorkspaceNotFound("Scene not found in this project")
        notes = self._notes(db, project_id)
        names = {character.id: character.name for character in workspace.characters}
        preceding = {str(item.id): item for item in workspace.scenes if item.position < scene.position}
        prior = []
        for draft in workspace.current_drafts:
            before = preceding.get(str(draft.scene_id))
            if before:
                prior.append({"title": before.title, "position": before.position,
                              **draft.model_dump(mode="json")})
        return {
            "project": {"title": workspace.project.title, "notes": notes.text},
            "scene": {"title": scene.title, "outline": scene.outline, "notes": scene.notes,
                      "characters": [names[cid] for cid in scene.character_ids if cid in names]},
            "project_character_names": list(names.values()),
            "prior_scenes": prior,
            "clarification_answers": [],
        }, scene.updated_at.isoformat(), notes.revision

    @staticmethod
    def _record(row) -> ComposeJob | None:
        return ComposeJob.model_validate_json(row["record_json"]) if row else None

    def _get_row(self, db, project_id, scene_id, job_id):
        self.projects._require_scene(db, project_id, scene_id)
        row = db.execute("SELECT * FROM writer_compose_jobs WHERE id=? AND project_id=? AND scene_id=?",
                         (str(job_id), str(project_id), str(scene_id))).fetchone()
        if row is None:
            raise WorkspaceNotFound("Writing run not found in this scene")
        return row

    def get(self, project_id, scene_id, job_id):
        with self.projects._connect() as db:
            return self._record(self._get_row(db, project_id, scene_id, job_id))

    def latest(self, project_id, scene_id):
        with self.projects._connect() as db:
            self.projects._require_scene(db, project_id, scene_id)
            return self._record(db.execute("SELECT * FROM writer_compose_jobs WHERE project_id=? AND scene_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                                           (str(project_id), str(scene_id))).fetchone())

    def runs(self, project_id, scene_id):
        with self.projects._connect() as db:
            self.projects._require_scene(db, project_id, scene_id)
            return [self._record(row) for row in db.execute("SELECT * FROM writer_compose_jobs WHERE project_id=? AND scene_id=? ORDER BY created_at DESC,rowid DESC",
                                                            (str(project_id), str(scene_id)))]

    def evidence(self, project_id, scene_id, job_id):
        with self.projects._connect() as db:
            return json.loads(self._get_row(db, project_id, scene_id, job_id)["evidence_json"])

    def _save(self, db, job, evidence):
        job.updated_at = datetime.fromisoformat(self.projects._now())
        db.execute("""UPDATE writer_compose_jobs SET status=?,stage=?,updated_at=?,record_json=?,evidence_json=? WHERE id=?""",
                   (job.status, job.stage, job.updated_at.isoformat(), job.model_dump_json(),
                    json.dumps(evidence, ensure_ascii=False), str(job.id)))
        return job

    def submit(self, project_id, scene_id, request: ComposeSubmission):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.documents._get(db, project_id, scene_id)
            self.documents._check_version(current, request.expected_document_version)
            active = db.execute("SELECT * FROM writer_compose_jobs WHERE project_id=? AND scene_id=? AND status IN ('queued','running','needs_information')",
                                (str(project_id), str(scene_id))).fetchone()
            context, scene_updated, notes_revision = self._context(db, project_id, scene_id)
            if active:
                previous, captured = self._record(active), json.loads(active["evidence_json"])
                old_context = captured["context"] | {"clarification_answers": []}
                if previous.status != "needs_information" or old_context == context:
                    raise WorkspaceConflict("This scene already has a writing run. Wait for it or answer its question before starting another.")
                previous.status = "failed"
                previous.error = "Superseded by your updated outline or notes. This run's questions and inputs remain in its history."
                self._save(db, previous, captured)
            now = self.projects._now()
            job = ComposeJob(id=uuid4(), project_id=project_id, scene_id=scene_id, status="queued",
                             stage="planning", model=request.model, effort=request.effort, created_at=now, updated_at=now)
            evidence = {"context": context, "expected_document_version": request.expected_document_version,
                        "scene_updated_at": scene_updated, "project_notes_revision": notes_revision,
                        "protect_human_dialogue": bool(current and any(isinstance(block, DialogueArea) and block.speeches for block in current.blocks)),
                        "plan_round": 0, "plans": [], "input_prompts": {}, "context_usage": {},
                        "plan": None, "research": None, "result": None}
            db.execute("INSERT INTO writer_compose_jobs VALUES (?,?,?,?,?,?,?,?,?)",
                       (str(job.id), str(project_id), str(scene_id), job.status, job.stage, now, now,
                        job.model_dump_json(), json.dumps(evidence, ensure_ascii=False)))
            return job

    def answer(self, project_id, scene_id, job_id, request: ComposeAnswers):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get_row(db, project_id, scene_id, job_id)
            job, evidence = self._record(row), json.loads(row["evidence_json"])
            if job.status != "needs_information":
                raise WorkspaceConflict("This writing run is not waiting for an answer")
            expected = {question.id for question in job.questions}
            answers = {answer.question_id: answer.text for answer in request.answers}
            if set(answers) != expected or len(answers) != len(request.answers) or any(not text.strip() for text in answers.values()):
                raise WorkspaceConflict("Answer each displayed question once before continuing")
            context, scene_updated, notes_revision = self._context(db, project_id, scene_id)
            context["clarification_answers"] = evidence["context"]["clarification_answers"] + [
                {"question_id": question.id, "question": question.question, "text": answers[question.id]}
                for question in job.questions]
            evidence.update(context=context, scene_updated_at=scene_updated, project_notes_revision=notes_revision,
                            plan_round=evidence["plan_round"] + 1, plan=None, research=None)
            job.status, job.stage, job.questions, job.error = "queued", "planning", [], None
            return self._save(db, job, evidence)

    def claim(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM writer_compose_jobs WHERE status='queued' ORDER BY created_at,rowid LIMIT 1").fetchone()
            if row is None:
                return None
            job, evidence = self._record(row), json.loads(row["evidence_json"])
            if job.started_at is None and job.stage == "planning" and evidence["plan_round"] == 0:
                job.started_at = datetime.fromisoformat(self.projects._now())
            job.status = "running"
            self._save(db, job, evidence)
            return job, evidence

    def progress(self, job, evidence):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._get_row(db, job.project_id, job.scene_id, job.id)
            return self._save(db, job, evidence)

    @staticmethod
    def _blocks(result: ComposeResult) -> list[ScreenplayBlock]:
        return [DialogueArea(id=str(uuid4()), character=block.character) if block.type == "dialogue"
                else TextBlock(id=str(uuid4()), type=block.type, text=block.text) for block in result.blocks]

    def finish(self, job, evidence, result: ComposeResult):
        blocks = self._blocks(result)
        evidence["result"] = {"blocks": [block.model_dump(mode="json") for block in blocks],
                              "screenplay": render_screenplay(blocks)}
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.documents._get(db, job.project_id, job.scene_id)
            latest_context, _, _ = self._context(db, job.project_id, job.scene_id)
            stale = ((current.version if current else 0) != evidence["expected_document_version"]
                     or latest_context != (evidence["context"] | {"clarification_answers": []}))
            job.stage, job.error = "complete", None
            job.completed_at = datetime.fromisoformat(self.projects._now())
            if stale or evidence["protect_human_dialogue"]:
                job.status = "awaiting_apply"
            else:
                saved = self._activate(db, job, evidence, current)
                job.status, job.document_version = "completed", saved.version
            return self._save(db, job, evidence)

    def _activate(self, db, job, evidence, current):
        from pydantic import TypeAdapter
        blocks = TypeAdapter(list[ScreenplayBlock]).validate_python(evidence["result"]["blocks"])
        source = DraftSource(job_id=job.id, draft_number=0, model=job.model,
                             screenplay=evidence["result"]["screenplay"], created_at=job.created_at,
                             importable=True, writer_contract_version=3)
        return self.documents._save(db, job.project_id, job.scene_id, blocks, "ChatGPT action draft", current, source)

    def apply(self, project_id, scene_id, job_id, request: ComposeApply):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get_row(db, project_id, scene_id, job_id)
            job, evidence = self._record(row), json.loads(row["evidence_json"])
            if job.status != "awaiting_apply" or not evidence["result"]:
                raise WorkspaceConflict("This run has no pending generated draft to open")
            current = self.documents._get(db, project_id, scene_id)
            self.documents._check_version(current, request.expected_document_version)
            # For an older pending draft its last update was the completion.
            if job.completed_at is None:
                job.completed_at = job.updated_at
            saved = self._activate(db, job, evidence, current)
            job.status, job.document_version = "completed", saved.version
            return self._save(db, job, evidence)

    def recover_interrupted(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM writer_compose_jobs WHERE status='running'").fetchall()
            for row in rows:
                job, evidence = self._record(row), json.loads(row["evidence_json"])
                job.status = "failed"
                job.error = "The writing worker stopped during this run. Its saved inputs remain available; no model call was automatically repeated."
                self._save(db, job, evidence)


def passage_search():
    from src.writer.hybrid import HybridSearch
    return HybridSearch(
        os.environ["CRAFT_DSN"],
        os.environ["SCREENPLAY_DSN"])


class ComposeWorker:
    def __init__(self, jobs: ComposeJobs, composer_factory=None, searcher_factory=passage_search):
        self.jobs = jobs
        self.root = jobs.projects.database.parent / "writer-studio"
        self.searcher_factory = searcher_factory
        self.composer_factory = composer_factory or (lambda job, evidence: FrontierComposer(
            self.root / str(job.id) / ("round-" + str(evidence["plan_round"])), job.model, job.effort,
            candidate_searcher_factory=self.searcher_factory))

    def run_once(self):
        work = self.jobs.claim()
        if work is None:
            return False
        job, evidence = work
        composer = None
        try:
            composer = self.composer_factory(job, evidence)
            if job.stage == "planning":
                plan = composer.plan(evidence["context"])
                evidence["plan"] = plan.model_dump(mode="json")
                evidence["plans"].append(evidence["plan"])
                job.questions = plan.questions
                if plan.status == "needs_information":
                    job.status = "needs_information"
                else:
                    job.status, job.stage = "queued", "research"
            elif job.stage == "research":
                research = composer.research(ComposePlan.model_validate(evidence["plan"]), evidence["context"], self.searcher_factory())
                evidence["research"] = research.model_dump(mode="json")
                job.status, job.stage = "queued", "writing"
            else:
                result = composer.write(evidence["context"], ComposePlan.model_validate(evidence["plan"]), ResearchBundle.model_validate(evidence["research"]))
                self._capture(evidence, composer)
                self.jobs.finish(job, evidence, result)
                print("STUDIO_COMPLETE", job.id, job.model, flush=True)
                return True
        except Exception as error:
            from src.classification.budget import BudgetPause
            from pydantic import ValidationError
            folder = self.root / str(job.id)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            job.status = "failed"
            if isinstance(error, (BudgetPause, ContextBudgetExceeded)):
                job.error = str(error)
            elif isinstance(error, ValidationError):
                messages = [item["msg"] for item in error.errors(include_input=False, include_url=False)]
                job.error = "ChatGPT's " + job.stage + " response could not be used: " + "; ".join(messages)
            elif isinstance(error, (ValueError, RuntimeError)):
                job.error = "The " + job.stage + " step could not finish: " + str(error)
            else:
                job.error = "The " + job.stage + " step failed (" + type(error).__name__ + "). Your screenplay was not replaced. Saved run details are available for diagnosis."
            print("STUDIO_ERROR", job.id, job.stage, type(error).__name__, flush=True)
        if composer:
            self._capture(evidence, composer)
        self.jobs.progress(job, evidence)
        return True

    @staticmethod
    def _capture(evidence, composer):
        suffix = "-" + str(evidence["plan_round"])
        evidence["input_prompts"].update({key + suffix: value for key, value in composer.input_prompts.items()})
        evidence["context_usage"].update({key + suffix: value for key, value in composer.context_usage.items()})
