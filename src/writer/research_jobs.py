"""Durable, scene-scoped local research jobs; never trigger frontier inference."""
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID,uuid4
import os

from pydantic import BaseModel
from src.writer.context_budget import ContextBudgetExceeded
from src.writer.assessments import AssessmentStore,AssessmentStatus
from src.writer.store import ProjectStore,WorkspaceConflict
from src.writer.research import (ResearchReport,brief_from_assignment,plan_research,
    collect_candidates,offer_candidates,select_ranked_research,INITIAL_RESEARCH_POLICY_VERSION)
from src.classification.frontier import write_json

Status=Literal["queued","running","ready","paused","failed","stale"]
Stage=Literal["queued","abstracting","planning","retrieving","selecting","complete"]


class ResearchJob(BaseModel):
    id: UUID
    project_id: UUID
    scene_id: UUID
    assessment_id: UUID
    context_fingerprint: str
    project_title: str
    scene_title: str
    local_model: str | None = None
    status: Status
    stage: Stage
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class ResearchJobs:
    def __init__(self,projects: ProjectStore):
        self.projects=projects
        self.assessments=AssessmentStore(projects)
        with projects._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS writer_research_jobs (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, scene_id TEXT NOT NULL,
                    assessment_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    record_json TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS writer_research_queue ON writer_research_jobs(status,created_at);
                CREATE INDEX IF NOT EXISTS writer_research_scene ON writer_research_jobs(project_id,scene_id,created_at);
            """)

    @staticmethod
    def _read(row):
        return ResearchJob.model_validate_json(row["record_json"]) if row else None

    def _current(self,db,pid,sid,*,persist=True):
        context=self.assessments._context(db,pid,sid)
        record=self.assessments._invalidate(db,self.assessments._latest(db,pid,sid),context,
            recover_latest=True,persist=persist)
        return record,context

    @staticmethod
    def _matches(job,record):
        return bool(record and record.status==AssessmentStatus.READY and record.response
            and record.response.assignment and record.id==job.assessment_id
            and record.context_fingerprint==job.context_fingerprint)

    @staticmethod
    def _save(db,job):
        job.updated_at=datetime.fromisoformat(ProjectStore._now())
        from src.jobs.timing import writer_transition
        writer_transition(db,"research","writer_research_jobs",job,job.updated_at)
        db.execute("UPDATE writer_research_jobs SET status=?,record_json=? WHERE id=?",
            (job.status,job.model_dump_json(),str(job.id)))
        return job

    def _invalidate(self,db,job,record,*,persist=True):
        if job.status in ("queued","running","paused") and not self._matches(job,record):
            job.status="stale"
            job.error="The saved Director assignment changed."
            if persist:
                self._save(db,job)
        return job

    def submit(self,pid,sid,model=None):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record,context=self._current(db,pid,sid)
            if not record or record.status!=AssessmentStatus.READY or not record.response or not record.response.assignment:
                raise WorkspaceConflict("A current, completed Director assignment is required.")
            active=db.execute("""SELECT record_json FROM writer_research_jobs
                WHERE project_id=? AND scene_id=? AND status IN ('queued','running')
                ORDER BY created_at DESC,rowid DESC""",(str(pid),str(sid))).fetchall()
            for row in active:
                old=self._invalidate(db,self._read(row),record)
                if old.status in ("queued","running") and old.local_model==model:
                    return old
            now=datetime.fromisoformat(ProjectStore._now())
            job=ResearchJob(id=uuid4(),project_id=pid,scene_id=sid,assessment_id=record.id,
                context_fingerprint=record.context_fingerprint,project_title=context.project.title,
                scene_title=context.scene.title,local_model=model,status="queued",stage="queued",created_at=now,updated_at=now)
            db.execute("INSERT INTO writer_research_jobs VALUES(?,?,?,?,?,?,?)",
                (str(job.id),str(pid),str(sid),str(record.id),job.status,now.isoformat(),job.model_dump_json()))
            return job

    def latest(self,pid,sid):
        with self.projects._connect() as db:
            db.execute("BEGIN")
            record,_=self._current(db,pid,sid,persist=False)
            job=self._read(db.execute("""SELECT record_json FROM writer_research_jobs
                WHERE project_id=? AND scene_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1""",
                (str(pid),str(sid))).fetchone())
            return self._invalidate(db,job,record,persist=False) if job else None

    def get(self,job_id):
        """Resolve the research attempt linked to a writing job, not another run."""
        with self.projects._connect() as db:
            db.execute("BEGIN")
            job=self._read(db.execute("SELECT record_json FROM writer_research_jobs WHERE id=?",
                (str(job_id),)).fetchone())
            if job is None:
                return None
            record,_=self._current(db,job.project_id,job.scene_id,persist=False)
            return self._invalidate(db,job,record,persist=False)

    def report_for_job(self,job_id):
        """A retry must not fall back to an older successful but unusable report."""
        job=self.get(job_id)
        if job is None or job.status!="ready":
            return None
        path=self.folder(job)/"report.json"
        if not path.is_file():
            return None
        report=ResearchReport.model_validate_json(path.read_text(encoding="utf-8"))
        if report.assessment_id!=str(job.assessment_id) or report.context_fingerprint!=job.context_fingerprint:
            raise ValueError("Saved research report belongs to a different assignment")
        if job.local_model is not None and report.model!=job.local_model:
            raise ValueError("Saved research report uses a different local model")
        return report

    def list_jobs(self):
        with self.projects._connect() as db:
            db.execute("BEGIN")
            jobs=[]
            for row in db.execute("SELECT record_json FROM writer_research_jobs ORDER BY created_at DESC,rowid DESC").fetchall():
                job=self._read(row)
                if job.status in ("queued","running","paused"):
                    record,_=self._current(db,job.project_id,job.scene_id,persist=False)
                    self._invalidate(db,job,record,persist=False)
                jobs.append(job)
            return jobs

    def claim(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT record_json FROM writer_research_jobs WHERE status='queued' ORDER BY created_at,rowid").fetchall():
                job=self._read(row)
                record,_=self._current(db,job.project_id,job.scene_id)
                if self._invalidate(db,job,record).status=="stale":
                    continue
                job.status="running"
                job.stage="abstracting"
                self._save(db,job)
                return job,record.response.assignment
            return None

    def progress(self,job_id,stage):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._read(db.execute("SELECT record_json FROM writer_research_jobs WHERE id=?",(str(job_id),)).fetchone())
            record,_=self._current(db,job.project_id,job.scene_id)
            if self._invalidate(db,job,record).status!="running":
                return False
            job.stage=stage
            self._save(db,job)
            return True

    def folder(self,job):
        return self.projects.database.parent/"writer-assessments"/str(job.assessment_id)/"research-jobs"/str(job.id)

    def finish(self,job_id,report=None,error=None):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._read(db.execute("SELECT record_json FROM writer_research_jobs WHERE id=?",(str(job_id),)).fetchone())
            record,_=self._current(db,job.project_id,job.scene_id)
            if self._invalidate(db,job,record).status!="running":
                return job
            if report is not None:
                if report.assessment_id!=str(job.assessment_id) or report.context_fingerprint!=job.context_fingerprint:
                    raise ValueError("Research report does not match job")
                if job.local_model is not None and report.model!=job.local_model:
                    raise ValueError("Research report uses a different local model")
                folder=self.folder(job)
                folder.mkdir(parents=True,exist_ok=True)
                write_json(folder/"report.json",report.model_dump(mode="json"))
                job.status="ready"
                job.stage="complete"
            else:
                job.status="failed"
                job.error=error or "Research failed."
            return self._save(db,job)

    def recover_interrupted(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT record_json FROM writer_research_jobs WHERE status='running'").fetchall():
                job=self._read(row)
                job.status="paused"
                job.error="Worker interrupted. Start research again explicitly."
                self._save(db,job)

    def report(self,pid,sid,model=None):
        """Latest successful result for this exact assignment; preserve earlier experiments."""
        with self.projects._connect() as db:
            db.execute("BEGIN")
            record,_=self._current(db,pid,sid,persist=False)
            if not record or record.status!=AssessmentStatus.READY:
                return None

            rows=db.execute("""SELECT record_json FROM writer_research_jobs WHERE assessment_id=?
                AND status='ready' ORDER BY created_at DESC,rowid DESC""",(str(record.id),)).fetchall()
            paths=[]
            for row in rows:
                job=self._read(row)
                if model is None or job.local_model in (None,model):
                    paths.append(self.folder(job)/"report.json")
                if model is None:
                    break
            if not rows or model is not None:
                paths.append(self.projects.database.parent/"writer-assessments"/str(record.id)/"gemma-research-report.json")
            for path in paths:
                if not path.is_file():
                    continue
                report=ResearchReport.model_validate_json(path.read_text(encoding="utf-8"))
                if model is not None and report.model!=model:
                    continue
                return report if report.assessment_id==str(record.id) and report.context_fingerprint==record.context_fingerprint else None
            return None


def local_research_components(model=None):
    """Use explicitly configured DSNs for the knowledge collections."""
    from src.knowledge.retrieval import DualRetriever
    from src.knowledge.craft import CraftDatabase
    from src.knowledge.screenplay import ScreenplayDatabase
    from src.embedding.ollama import OllamaEmbedder,EmbeddingConfig
    from src.writer.local_model import installed_gemma,require_local_model,LocalStructuredModel,LocalModelConfig
    craft=os.environ["CRAFT_DSN"]
    scripts=os.environ["SCREENPLAY_DSN"]
    # Writer queries are bounded to 2,000 characters; avoid reserving a large
    # embedding context and request release before the next Gemma stage.
    # Ollama-compatible proxies may ignore keep_alive; diagnostics say so.
    embedder=OllamaEmbedder(EmbeddingConfig(context_tokens=4096,keep_alive_seconds=0))
    engine=DualRetriever(CraftDatabase(craft),ScreenplayDatabase(scripts),embedder)
    model=require_local_model(model) if model is not None else installed_gemma()
    return engine,LocalStructuredModel(LocalModelConfig(model=model)),model


class ResearchWorker:
    def __init__(self,jobs,components=local_research_components):
        self.jobs=jobs
        self.components=components

    def run_once(self):
        work=self.jobs.claim()
        if work is None:
            return False
        job,assignment=work
        try:
            engine,provider,model=self.components(model=job.local_model) if job.local_model is not None else self.components()
            if job.local_model is not None and model!=job.local_model:
                raise ValueError("Selected local research model was not used")
            taxonomy={c:engine.taxonomy(c) for c in ("craft","screenplays")}
            folder=self.jobs.folder(job)
            folder.mkdir(parents=True,exist_ok=True)
            brief=brief_from_assignment(assignment)
            write_json(folder/"brief.json",brief.model_dump())
            if not self.jobs.progress(job.id,"planning"): return True
            plan=plan_research(provider,brief,taxonomy,assignment=assignment)
            write_json(folder/"plan.json",plan.model_dump())
            if not self.jobs.progress(job.id,"retrieving"): return True
            candidates=collect_candidates(engine,plan)
            offered=offer_candidates(candidates,len(plan.queries))
            write_json(folder/"candidates.json",{"candidates":[c.model_dump() for c in candidates],
                "offered":[c.candidate_id for c in offered]})
            if not self.jobs.progress(job.id,"selecting"): return True
            decision,words=select_ranked_research(offered)
            report=ResearchReport(assessment_id=str(job.assessment_id),context_fingerprint=job.context_fingerprint,
                model=model,plan=plan,candidates=candidates,offered_candidate_ids=[c.candidate_id for c in offered],
                decision=decision,selected_words=words,research_policy_version=INITIAL_RESEARCH_POLICY_VERSION,brief=brief)
            self.jobs.finish(job.id,report)
            print("GEMMA_RESEARCH_COMPLETE",job.id,len(plan.queries),len(decision.selections),flush=True)
        except Exception as error:
            # Only known bounded validation messages are displayed; never leak raw input.
            detail=str(error)[:350] if (isinstance(error,ContextBudgetExceeded) or
                isinstance(error,RuntimeError) and str(error).startswith("Local ")) else type(error).__name__
            self.jobs.finish(job.id,error="Research failed: "+detail)
            print("GEMMA_RESEARCH_ERROR",job.id,detail,flush=True)
        return True
