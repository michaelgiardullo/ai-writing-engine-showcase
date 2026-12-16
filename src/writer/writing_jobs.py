"""One scene job drives assessment, structural research and local skeleton generation."""
from datetime import datetime
from typing import Literal
from uuid import UUID,uuid4
from hashlib import sha256
import json

from pydantic import BaseModel,Field,ValidationError
from src.writer.assessments import AssessmentStore,AssessmentStatus
from src.writer.research_jobs import ResearchJobs
from src.writer.store import ProjectStore,WorkspaceConflict,WorkspaceNotFound
from src.writer.scene_writing import WritingOptions, LocalScreenplayWriter, FrontierScreenplayWriter, TrackedIssue, writing_prompt, validate_draft, SkeletonValidationError
from src.classification.budget import BudgetPause
from src.writer.context_budget import ContextBudgetExceeded, screenplay_output_tokens
from src.writer.resources import MemoryPressurePause
from src.writer.preparation import PreparationContractError
from src.writer.research_audit import (ResearchAudit,ResearchRequest,ResearchAuditContractError,
    build_research_trace)
from src.writer.run_evidence import identified_references,reference_words
from src.writer.research import MAX_RESEARCH_WORDS, INITIAL_RESEARCH_POLICY_VERSION
from src.writer.run_evidence import MAX_ACTIVE_REFERENCES
from src.writer.run_metadata import RunAnnotation

Status=Literal["queued","running","ready","paused","failed","stale","needs_revision","clarification_required"]
Stage=Literal["assessment","research","preparation","writing","reviewing","revision_research","revising","complete"]
_JOB_COLUMNS=("record_json,CASE WHEN json_extract(record_json,'$.reference_count') IS NULL "
    "THEN coalesce(json_array_length(research_json),0) END AS legacy_reference_count")


class WritingJob(BaseModel):
    id: UUID
    project_id: UUID
    scene_id: UUID
    assessment_id: UUID
    context_fingerprint: str
    project_title: str
    scene_title: str
    target_words: int | None=None
    options: WritingOptions
    status: Status="queued"
    stage: Stage="assessment"
    research_job_id: UUID | None=None
    retry_initial_research: bool=False
    research_status: str | None=None
    last_research_outcome: str | None=None
    reference_count: int=Field(default=0,ge=0)
    audit_version: int=Field(default=0,ge=0)
    run_label: str=""
    run_notes: str=""
    annotation_updated_at: datetime | None=None
    revisions_done: int=Field(default=0,ge=0)
    draft_count: int=Field(default=0,ge=0)
    reviews_done: int=Field(default=0,ge=0)
    phase_attempt: int=Field(default=1,ge=1)
    error: str | None=None
    created_at: datetime
    updated_at: datetime


class DraftVersion(BaseModel):
    number: int
    model: str
    effort: str | None=None
    screenplay: str
    created_at: datetime
    context_usage: dict | None=None
    attempt: int=1


class DirectorReview(BaseModel):
    number: int
    input_draft_number: int
    model: str
    effort: str
    summary: str
    strengths: list[str]
    issues: list[TrackedIssue]
    research_audit: ResearchAudit | None=None
    audit_warnings: list[str]=Field(default_factory=list)
    next_action: Literal["rewrite","research_then_rewrite"]="rewrite"
    research_request: ResearchRequest | None=None
    created_at: datetime
    context_usage: dict | None=None
    attempt: int=1


class DraftSummary(BaseModel):
    number: int
    model: str
    effort: str | None=None
    word_count: int
    created_at: datetime
    context_usage: dict | None=None
    attempt: int=1


class ReviewSummary(BaseModel):
    number: int
    input_draft_number: int
    model: str
    effort: str
    created_at: datetime
    context_usage: dict | None=None
    attempt: int=1


class VersionIndex(BaseModel):
    job: WritingJob
    drafts: list[DraftSummary]
    reviews: list[ReviewSummary]


class WritingResult(BaseModel):
    job: WritingJob
    drafts: list[DraftVersion]
    reviews: list[DirectorReview]=Field(default_factory=list)


class WritingJobs:
    def __init__(self,projects):
        self.projects=projects
        self.assessments=AssessmentStore(projects)
        self.research=ResearchJobs(projects)
        with projects._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS writer_writing_jobs (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, scene_id TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, record_json TEXT NOT NULL,
                    research_json TEXT);
                CREATE INDEX IF NOT EXISTS writer_writing_queue ON writer_writing_jobs(status,created_at);
                CREATE TABLE IF NOT EXISTS writer_draft_versions (
                    job_id TEXT NOT NULL, number INTEGER NOT NULL, record_json TEXT NOT NULL,
                    metadata_json TEXT,
                    PRIMARY KEY(job_id,number), FOREIGN KEY(job_id) REFERENCES writer_writing_jobs(id));
                CREATE TABLE IF NOT EXISTS writer_director_reviews (
                    job_id TEXT NOT NULL, number INTEGER NOT NULL, record_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    PRIMARY KEY(job_id,number), FOREIGN KEY(job_id) REFERENCES writer_writing_jobs(id));
                CREATE TABLE IF NOT EXISTS writer_preparations (
                    job_id TEXT PRIMARY KEY,record_json TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES writer_writing_jobs(id));
                CREATE TABLE IF NOT EXISTS writer_input_snapshots (
                    job_id TEXT NOT NULL, attempt INTEGER NOT NULL, record_json TEXT NOT NULL,
                    PRIMARY KEY(job_id,attempt), FOREIGN KEY(job_id) REFERENCES writer_writing_jobs(id));
                CREATE TABLE IF NOT EXISTS writer_research_snapshots (
                    job_id TEXT NOT NULL, number INTEGER NOT NULL, record_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    PRIMARY KEY(job_id,number), FOREIGN KEY(job_id) REFERENCES writer_writing_jobs(id));
            """)
            # Browsing history must not migrate or backfill existing records.
            # Legacy metadata is derived on read; a missing metadata column is
            # added only when an explicit generation appends a new draft.

    @staticmethod
    def _draft_summary(draft):
        return DraftSummary(**draft.model_dump(exclude={"screenplay"}),
            word_count=len(draft.screenplay.split()))

    @staticmethod
    def _read(row):
        if row is None:
            return None
        value=json.loads(row["record_json"])
        if value.get("reference_count") is None and "legacy_reference_count" in row.keys():
            # A reused report has no new research_job_id. Present the actual
            # saved reference count without rewriting a legacy run's JSON.
            value["reference_count"]=row["legacy_reference_count"] or 0
        return WritingJob.model_validate(value)

    @staticmethod
    def _has_metadata(db,table):
        return any(row["name"]=="metadata_json" for row in db.execute("PRAGMA table_info("+table+")"))

    @classmethod
    def _summary_rows(cls,db,table,job_id,number=None):
        """Read archived text only for a legacy row that lacks its own metadata."""
        if table not in ("writer_draft_versions","writer_director_reviews"):
            raise ValueError("Unknown screenplay history table")
        selected=("metadata_json,CASE WHEN metadata_json IS NULL THEN record_json END AS legacy_record_json"
            if cls._has_metadata(db,table) else "NULL AS metadata_json,record_json AS legacy_record_json")
        params=[str(job_id)]
        where="job_id=?"
        if number is not None:
            where+=" AND number=?"
            params.append(number)
        return db.execute("SELECT "+selected+" FROM "+table+" WHERE "+where+" ORDER BY number",params)

    @classmethod
    def _draft_metadata(cls,row):
        return (DraftSummary.model_validate_json(row["metadata_json"]) if row["metadata_json"] is not None
            else cls._draft_summary(DraftVersion.model_validate_json(row["legacy_record_json"])))

    @staticmethod
    def _review_metadata(row):
        return ReviewSummary.model_validate_json(row["metadata_json"]
            if row["metadata_json"] is not None else row["legacy_record_json"])

    @staticmethod
    def _queue_rows(db,statuses):
        """Read at most 32 job records at once while allowing status updates safely."""
        anchor=None
        placeholders=",".join("?" for _ in statuses)
        while True:
            after=""
            params=list(statuses)
            if anchor is not None:
                after=" AND (created_at>? OR (created_at=? AND rowid>?))"
                params.extend([anchor[0],anchor[0],anchor[1]])
            rows=db.execute("SELECT rowid AS queue_rowid,created_at,"+_JOB_COLUMNS+" FROM writer_writing_jobs "+
                "WHERE status IN ("+placeholders+")"+after+
                " ORDER BY created_at,rowid LIMIT 32",params).fetchall()
            if not rows:
                return
            yield from rows
            anchor=(rows[-1]["created_at"],rows[-1]["queue_rowid"])

    def _get(self,db,job_id):
        return self._read(db.execute("SELECT "+_JOB_COLUMNS+" FROM writer_writing_jobs WHERE id=?",(str(job_id),)).fetchone())

    def _latest(self,db,pid,sid):
        return self._read(db.execute("SELECT "+_JOB_COLUMNS+" FROM writer_writing_jobs WHERE project_id=? AND scene_id=?"
            " ORDER BY created_at DESC,rowid DESC LIMIT 1",(str(pid),str(sid))).fetchone())

    @staticmethod
    def _save(db,job):
        job.updated_at=datetime.fromisoformat(ProjectStore._now())
        from src.jobs.timing import writer_transition
        writer_transition(db,"writing","writer_writing_jobs",job,job.updated_at)
        db.execute("UPDATE writer_writing_jobs SET status=?,record_json=? WHERE id=?",
            (job.status,job.model_dump_json(),str(job.id)))
        return job

    def _current(self,db,pid,sid,*,persist=True):
        context=self.assessments._context(db,pid,sid)
        record=self.assessments._invalidate(db,self.assessments._latest(db,pid,sid),context,
            recover_latest=True,persist=persist)
        return record,context

    def _check(self,db,job,record,context,*,persist=True):
        if job and job.status!="stale" and (record is None or record.id!=job.assessment_id
                or context.fingerprint()!=job.context_fingerprint):
            job.status="stale"
            job.error="Creative inputs changed. Start a new scene job."
            if persist:
                self._save(db,job)
        return job

    def submit(self,pid,sid,options,*,run_label="",run_notes=""):
        if options.revisions:
            raise WorkspaceConflict("Automatic revisions are archived. Start a scene skeleton instead.")
        annotation=RunAnnotation(run_label=run_label,run_notes=run_notes)
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            record,context=self._current(db,pid,sid)
            # Reject an impossible single-scene length before any paid assessment or
            # local research can start. No creative text is truncated to fit.
            screenplay_output_tokens(context.scene.target_words)
            old=self._check(db,self._latest(db,pid,sid),record,context)
            if old and old.options.revisions and old.status in ("queued","running","clarification_required"):
                old.status="paused"
                old.error="Automatic revision workflow archived; saved drafts and reviews are retained."
                self._save(db,old)
            if old and not old.options.revisions and old.status in ("queued","running"):
                return old
            if old and not old.options.revisions and old.status in ("paused","failed") and old.options.model_dump(exclude={"assignment_effort"})==options.model_dump(exclude={"assignment_effort"}):
                if old.status=="failed" and old.stage=="writing":
                    old.phase_attempt+=1
                if (old.status=="paused" and old.stage=="writing"
                        and (old.error or "").startswith("Estimated input (")):
                    # The prior prompt failed before inference. An explicit resume
                    # permits a new captured input while keeping the failed attempt.
                    old.phase_attempt+=1
                if old.stage=="research":
                    # The explicit resume permits a new initial research attempt.
                    # Successful reports are still reused before any new work.
                    old.research_job_id=None
                    old.retry_initial_research=True
                if old.stage=="assessment":
                    record=self.assessments.submit_in_transaction(db,pid,sid,options.assignment_effort)
                    old.options=old.options.model_copy(update={"assignment_effort":record.assignment_effort})
                old.status="queued"
                old.error=None
                return self._save(db,old)
            record=self.assessments.submit_in_transaction(db,pid,sid,options.assignment_effort)
            if record.status==AssessmentStatus.NEEDS_REVISION:
                raise WorkspaceConflict("Edit the brief as requested by the Director before starting again.")
            now=datetime.fromisoformat(ProjectStore._now())
            job=WritingJob(id=uuid4(),project_id=pid,scene_id=sid,assessment_id=record.id,
                context_fingerprint=record.context_fingerprint,project_title=context.project.title,
                scene_title=context.scene.title,target_words=context.scene.target_words,
                options=options,audit_version=1,**annotation.model_dump(),created_at=now,updated_at=now)
            db.execute("INSERT INTO writer_writing_jobs VALUES(?,?,?,?,?,?,NULL)",
                (str(job.id),str(pid),str(sid),job.status,now.isoformat(),job.model_dump_json()))
            return job

    def latest(self,pid,sid):
        with self.projects._connect() as db:
            db.execute("BEGIN")
            record,context=self._current(db,pid,sid,persist=False)
            return self._check(db,self._latest(db,pid,sid),record,context,persist=False)

    def list_jobs(self):
        with self.projects._connect() as db:
            db.execute("BEGIN")
            out=[]
            for row in db.execute("SELECT "+_JOB_COLUMNS+" FROM writer_writing_jobs ORDER BY created_at DESC,rowid DESC LIMIT 100"):
                job=self._read(row)
                record,context=self._current(db,job.project_id,job.scene_id,persist=False)
                out.append(self._check(db,job,record,context,persist=False))
            return out

    def claim(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in self._queue_rows(db,("queued","clarification_required")):
                job=self._read(row)
                if job.options.revisions or job.stage in ("reviewing","revision_research","revising"):
                    job.status="paused"
                    job.error="Automatic revision workflow archived; saved drafts and reviews are retained."
                    self._save(db,job)
                    continue
                record,context=self._current(db,job.project_id,job.scene_id)
                if self._check(db,job,record,context).status=="stale":
                    continue
                if record.status in (AssessmentStatus.QUEUED,AssessmentStatus.RUNNING):
                    continue
                if record.status!=AssessmentStatus.READY or not record.response or not record.response.assignment:
                    if job.status!=record.status.value or job.error!=record.error:
                        job.status=record.status.value
                        job.error=record.error
                        self._save(db,job)
                    continue
                if job.stage=="assessment":
                    job.stage="research"
                job.target_words=record.response.assignment.target_words
                job.status="running"
                self._save(db,job)
                return job,record.response.assignment,context
            return None

    def _running(self,db,job_id):
        job=self._get(db,job_id)
        if job is None:
            return None
        record,context=self._current(db,job.project_id,job.scene_id)
        self._check(db,job,record,context)
        if job.status!="running":
            return None
        return job

    def research_wait(self,job_id,research_id):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._running(db,job_id)
            if job:
                job.research_job_id=research_id
                job.status="queued"
                self._save(db,job)

    def research_ready(self,job_id,report,status):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._running(db,job_id)
            if job:
                if job.stage!="research":
                    raise ValueError("Initial research outside the research stage")
                if report is not None and (str(report.assessment_id)!=str(job.assessment_id)
                        or report.context_fingerprint!=job.context_fingerprint):
                    raise ResearchAuditContractError("Initial research belongs to a different approved assignment")
                if report is not None and job.options.local_model is not None and report.model!=job.options.local_model:
                    raise ResearchAuditContractError("Initial research used a different local model")
                trace=build_research_trace(report)
                references=trace["references"] if trace else []
                if len(references)>MAX_ACTIVE_REFERENCES or reference_words(references)>MAX_RESEARCH_WORDS:
                    raise ResearchAuditContractError("Initial research exceeds the active evidence budget")
                if not {"craft","screenplays"}.issubset({ref.get("collection") for ref in references}):
                    raise ResearchAuditContractError("Initial writing requires selected research from both craft and screenplays")
                db.execute("UPDATE writer_writing_jobs SET research_json=? WHERE id=?",
                    (json.dumps(references,ensure_ascii=False),str(job.id)))
                self._save_research_snapshot(db,job,0,"initial",status,trace,references)
                job.research_status=status
                job.retry_initial_research=False
                job.last_research_outcome="selected" if references else "no_useful_results"
                job.reference_count=len(references)
                job.stage="preparation" if job.options.evidence_mode=="prepared" else "writing"
                job.phase_attempt=1
                job.status="queued"
                self._save(db,job)

    def preparation(self,job_id,db=None):
        if db is None:
            with self.projects._connect() as conn:
                return self.preparation(job_id,conn)
        row=db.execute("SELECT record_json FROM writer_preparations WHERE job_id=?",(str(job_id),)).fetchone()
        return json.loads(row["record_json"]) if row else None

    def preparation_ready(self,job_id,prepared):
        from src.writer.preparation import validate_preparation
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._running(db,job_id)
            if not job:
                return
            if job.stage!="preparation" or job.options.evidence_mode!="prepared":
                raise ValueError("Local preparation outside its stage")
            if job.options.local_model is not None and prepared["model"]!=job.options.local_model:
                raise ValueError("Preparation must use the selected local research model")
            validate_preparation(prepared["result"],self.references(job_id,db))
            db.execute("INSERT INTO writer_preparations VALUES(?,?)",(str(job.id),json.dumps(prepared,ensure_ascii=False)))
            job.stage="writing"
            job.status="queued"
            self._save(db,job)

    def references(self,job_id,db=None):
        if db is None:
            with self.projects._connect() as conn:
                return self.references(job_id,conn)
        row=db.execute("SELECT research_json FROM writer_writing_jobs WHERE id=?",(str(job_id),)).fetchone()
        return identified_references(json.loads(row["research_json"] or "[]")) if row else []

    @staticmethod
    def _save_research_snapshot(db,job,number,kind,status,trace,references,*,request=None,excluded=None,added_count=None):
        metadata={"number":number,"kind":kind,"status":status,
            "trace_id":trace["trace_id"] if trace else None,
            "reference_count":len(trace["references"]) if trace else 0,
            "selected_words":trace["selected_words"] if trace else 0,
            "effective_reference_count":len(references),"effective_words":reference_words(references),
            "added_reference_count":len(references) if added_count is None else added_count,
            "excluded_reference_count":len(excluded or []),"created_at":ProjectStore._now()}
        snapshot={**metadata,"job_id":str(job.id),"assessment_id":str(job.assessment_id),
            "context_fingerprint":job.context_fingerprint,"request":request,
            "trace":trace,"effective_references":references,"excluded_references":excluded or []}
        db.execute("INSERT INTO writer_research_snapshots VALUES(?,?,?,?)",
            (str(job.id),number,json.dumps(snapshot,ensure_ascii=False),json.dumps(metadata,ensure_ascii=False)))
        return snapshot

    def annotate(self,pid,sid,job_id,annotation):
        annotation=RunAnnotation.model_validate(annotation)
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._owned_job(db,pid,sid,job_id)
            job.run_label=annotation.run_label
            job.run_notes=annotation.run_notes
            job.annotation_updated_at=datetime.fromisoformat(ProjectStore._now())
            # Notes describe the experiment. They do not change model input, job
            # state, the completion timestamp, or the scene approval fingerprint.
            db.execute("UPDATE writer_writing_jobs SET record_json=? WHERE id=?",
                (job.model_dump_json(),str(job.id)))
            return job

    @staticmethod
    def _assessment_inputs(db,job):
        row=db.execute("SELECT context_json,record_json FROM writer_assessments WHERE id=?",
            (str(job.assessment_id),)).fetchone()
        if row is None:
            return {"author_context":None,"assignment":None,"clarification_rounds":[]}
        record=json.loads(row["record_json"])
        return {"author_context":json.loads(row["context_json"]),
            "assignment":(record.get("response") or {}).get("assignment"),
            "clarification_rounds":record.get("rounds",[])}

    def author_inputs(self,job_id):
        with self.projects._connect() as db:
            job=self._get(db,job_id)
            if job is None:
                raise WorkspaceNotFound("Writing run not found")
            return self._assessment_inputs(db,job)

    def capture_inputs(self,job_id,prompt,model,settings):
        """Persist exactly what is about to be submitted, before inference starts."""
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._running(db,job_id)
            if job is None:
                return None
            if job.stage!="writing":
                raise ValueError("Initial writer input outside the writing stage")
            digest=sha256(prompt.encode("utf-8")).hexdigest()
            old=db.execute("SELECT record_json FROM writer_input_snapshots WHERE job_id=? AND attempt=?",
                (str(job.id),job.phase_attempt)).fetchone()
            if old:
                snapshot=json.loads(old["record_json"])
                if (snapshot["initial_writer_prompt_sha256"]!=digest
                        or snapshot["writer_model"]!=model or snapshot["generation_settings"]!=settings):
                    raise ResearchAuditContractError("Writer input changed during an interrupted attempt; retry as a new attempt")
                return snapshot
            snapshot={"source_status":"captured_before_inference","job_id":str(job.id),
                "writer_contract_version":2,
                "assessment_id":str(job.assessment_id),"context_fingerprint":job.context_fingerprint,
                "attempt":job.phase_attempt,"captured_at":ProjectStore._now(),
                **self._assessment_inputs(db,job),"local_preparation":self.preparation(job.id,db),"initial_writer_prompt":prompt,
                "initial_writer_prompt_sha256":digest,"writer_model":model,"generation_settings":settings}
            db.execute("INSERT INTO writer_input_snapshots VALUES(?,?,?)",
                (str(job.id),job.phase_attempt,json.dumps(snapshot,ensure_ascii=False)))
            return snapshot

    def _input_snapshot(self,db,job):
        row=self._summary_rows(db,"writer_draft_versions",job.id,number=0).fetchone()
        draft=self._draft_metadata(row) if row else None
        attempt=draft.attempt if draft else job.phase_attempt
        row=db.execute("SELECT record_json FROM writer_input_snapshots WHERE job_id=? AND attempt=?",
            (str(job.id),attempt)).fetchone()
        if row:
            snapshot=json.loads(row["record_json"])
            snapshot["initial_draft_saved"]=draft is not None
            return snapshot
        return {"source_status":"legacy_not_captured" if job.audit_version==0 else "not_yet_captured",
            "job_id":str(job.id),"assessment_id":str(job.assessment_id),
            "initial_writer_prompt":None,"initial_writer_prompt_sha256":None,"local_preparation":self.preparation(job.id,db),
            "writer_model":draft.model if draft else None,"generation_settings":None,
            "initial_draft_saved":draft is not None,**self._assessment_inputs(db,job)}

    def input_detail(self,pid,sid,job_id):
        with self.projects._connect() as db:
            job=self._owned_job(db,pid,sid,job_id)
            return self._input_snapshot(db,job)

    def research_history(self,pid,sid,job_id):
        with self.projects._connect() as db:
            self._owned_job(db,pid,sid,job_id)
            return [json.loads(row["metadata_json"]) for row in db.execute(
                "SELECT metadata_json FROM writer_research_snapshots WHERE job_id=? ORDER BY number",
                (str(job_id),))]

    def research_detail(self,pid,sid,job_id,number):
        with self.projects._connect() as db:
            self._owned_job(db,pid,sid,job_id)
            row=db.execute("SELECT record_json FROM writer_research_snapshots WHERE job_id=? AND number=?",
                (str(job_id),number)).fetchone()
            if not row:
                raise WorkspaceNotFound("Research snapshot not found")
            return json.loads(row["record_json"])

    def drafts(self,job_id,db=None):
        if db is None:
            with self.projects._connect() as conn:
                return self.drafts(job_id,conn)
        return [DraftVersion.model_validate_json(r["record_json"]) for r in db.execute(
            "SELECT record_json FROM writer_draft_versions WHERE job_id=? ORDER BY number",(str(job_id),))]

    def draft(self,job_id,number,db=None):
        if db is None:
            with self.projects._connect() as conn:
                return self.draft(job_id,number,conn)
        row=db.execute("SELECT record_json FROM writer_draft_versions WHERE job_id=? AND number=?",
            (str(job_id),number)).fetchone()
        return DraftVersion.model_validate_json(row["record_json"]) if row else None

    def review(self,job_id,number,db=None):
        if db is None:
            with self.projects._connect() as conn:
                return self.review(job_id,number,conn)
        row=db.execute("SELECT record_json FROM writer_director_reviews WHERE job_id=? AND number=?",
            (str(job_id),number)).fetchone()
        return DirectorReview.model_validate_json(row["record_json"]) if row else None

    def _owned_job(self,db,pid,sid,job_id):
        # Historical runs remain readable after edits/new runs; ownership still matters.
        job=self._get(db,job_id)
        if job is None or str(job.project_id)!=str(pid) or str(job.scene_id)!=str(sid):
            raise WorkspaceNotFound("Writing run not found for this scene")
        return job

    def runs(self,pid,sid,limit=20,before=None):
        with self.projects._connect() as db:
            self.assessments._context(db,pid,sid)
            params=[str(pid),str(sid)]
            cursor=""
            if before is not None:
                anchor=self._owned_job(db,pid,sid,before)
                cursor=" AND (created_at < ? OR (created_at = ? AND id < ?))"
                params.extend([anchor.created_at.isoformat(),anchor.created_at.isoformat(),str(anchor.id)])
            params.append(limit)
            return [self._read(row) for row in db.execute(
                "SELECT "+_JOB_COLUMNS+" FROM writer_writing_jobs WHERE project_id=? AND scene_id=?"+
                cursor+" ORDER BY created_at DESC,id DESC LIMIT ?",params)]

    def versions(self,pid,sid,job_id):
        with self.projects._connect() as db:
            job=self._owned_job(db,pid,sid,job_id)
            drafts=[self._draft_metadata(row) for row in self._summary_rows(db,"writer_draft_versions",job_id)]
            reviews=[self._review_metadata(row) for row in self._summary_rows(db,"writer_director_reviews",job_id)]
            return VersionIndex(job=job,drafts=drafts,reviews=reviews)

    def draft_detail(self,pid,sid,job_id,number):
        with self.projects._connect() as db:
            self._owned_job(db,pid,sid,job_id)
            result=self.draft(job_id,number,db)
            if result is None:
                raise WorkspaceNotFound("Draft version not found")
            return result

    def review_detail(self,pid,sid,job_id,number):
        with self.projects._connect() as db:
            self._owned_job(db,pid,sid,job_id)
            result=self.review(job_id,number,db)
            if result is None:
                raise WorkspaceNotFound("Director review not found")
            return result

    def result(self,pid,sid):
        with self.projects._connect() as db:
            db.execute("BEGIN")
            record,context=self._current(db,pid,sid,persist=False)
            job=self._check(db,self._latest(db,pid,sid),record,context,persist=False)
            if not job:
                return None
            reviews=[DirectorReview.model_validate_json(row["record_json"]) for row in db.execute(
                "SELECT record_json FROM writer_director_reviews WHERE job_id=? ORDER BY number",(str(job.id),))]
            return WritingResult(job=job,drafts=self.drafts(job.id,db),reviews=reviews)

    def append(self,job_id,screenplay,model,effort=None,context_usage=None):
        from src.writer.documents import DocumentStore, DraftSource
        documents=DocumentStore(self.projects)
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._running(db,job_id)
            if not job:
                return
            number=db.execute("SELECT COUNT(*) FROM writer_draft_versions WHERE job_id=?",(str(job.id),)).fetchone()[0]
            if number!=0 or job.draft_count!=0 or job.stage!="writing":
                raise ValueError("Initial skeleton already exists or writing stage is inactive")
            expected=job.options.effective_writer_model
            if job.options.writer_provider=="frontier":
                if model!=expected or effort!=job.options.writer_effort:
                    raise ValueError("Screenplay must use the selected frontier model and reasoning effort")
            elif effort is not None or (expected is not None and model!=expected):
                raise ValueError("Screenplay must use the selected local writer")
            draft=DraftVersion(number=number,model=model,effort=effort,
                screenplay=validate_draft(screenplay),created_at=datetime.fromisoformat(ProjectStore._now()),
                context_usage=context_usage,attempt=job.phase_attempt)
            if not self._has_metadata(db,"writer_draft_versions"):
                db.execute("ALTER TABLE writer_draft_versions ADD COLUMN metadata_json TEXT")
            db.execute("INSERT INTO writer_draft_versions(job_id,number,record_json,metadata_json) VALUES(?,?,?,?)",
                (str(job.id),number,draft.model_dump_json(),self._draft_summary(draft).model_dump_json()))
            # A successful generation creates a new current document and archives
            # the old version, atomically with the immutable run draft.
            documents.activate_generated(db,job.project_id,job.scene_id,
                DraftSource(job_id=job.id,draft_number=number,model=draft.model,
                    screenplay=draft.screenplay,created_at=draft.created_at,
                    importable=True,writer_contract_version=2))
            job.draft_count=number+1
            job.revisions_done=number
            job.error=None
            job.phase_attempt=1
            job.stage="complete"
            job.status="ready"
            self._save(db,job)

    def stop(self,job_id,status,error):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job=self._running(db,job_id)
            if job:
                job.status=status
                job.error=error
                if job.stage=="research":
                    job.research_status="unavailable"
                self._save(db,job)

    def recover_interrupted(self):
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in self._queue_rows(db,("running",)):
                job=self._read(row)
                job.status="paused"
                job.error="Worker interrupted. Resume to continue from the saved version."
                self._save(db,job)


class WritingWorker:
    def __init__(self,jobs,local_factory=LocalScreenplayWriter,frontier_factory=FrontierScreenplayWriter,preparer=None):
        self.jobs=jobs
        self.local_factory=local_factory
        self.frontier_factory=frontier_factory
        self.preparer=preparer

    def prepare(self,job,assignment,references):
        if self.preparer is not None:
            return self.preparer(assignment,references,job.options.local_model)
        from src.writer.preparation import prepare_scene
        folder=self.jobs.projects.database.parent/"writer-preparation-attempts"/str(job.id)/str(uuid4())
        return prepare_scene(assignment,references,job.options.local_model,diagnostic_dir=folder)

    def local_writer(self,job):
        model=job.options.effective_writer_model
        temperature=job.options.writing_temperature
        provider=self.local_factory(model=model,temperature=temperature) if model is not None or temperature!=0.5 else self.local_factory()
        if model is not None and provider.model!=model:
            raise ValueError("Selected local writing model was not used")
        return provider

    def run_once(self):
        work=self.jobs.claim()
        if work is None:
            return False
        job,assignment,context=work
        try:
            if job.stage=="research":
                # Reuse one initial report. Empty successful research is explicit;
                # technical failure is not silently presented as RAG-supported work.
                try:
                    if job.research_job_id is not None:
                        report=self.jobs.research.report_for_job(job.research_job_id)
                    elif not job.retry_initial_research:
                        report=self.jobs.research.report(job.project_id,job.scene_id,model=job.options.local_model)
                    else:
                        report=None
                    if report is not None:
                        trace=build_research_trace(report)
                        covered={"craft","screenplays"}.issubset({ref.get("collection") for ref in trace["references"]})
                        if covered and (job.research_job_id is not None
                                or report.research_policy_version >= INITIAL_RESEARCH_POLICY_VERSION):
                            self.jobs.research_ready(job.id,report,"complete" if job.research_job_id else "reused")
                            return True
                        if job.research_job_id is not None:
                            self.jobs.stop(job.id,"paused","Initial research lacks selected craft or screenplay evidence. Resume to retry research; no screenplay was generated.")
                            return True
                        # Older or one-sided cached research may have been deliberately sparse.
                        # Refresh it locally without repeating the approved Director assignment.
                    if job.research_job_id is None:
                        research=self.jobs.research.submit(job.project_id,job.scene_id,model=job.options.local_model)
                        self.jobs.research_wait(job.id,research.id)
                        return True
                    research=self.jobs.research.get(job.research_job_id)
                    if research and research.id==job.research_job_id and research.status in ("queued","running"):
                        self.jobs.research_wait(job.id,research.id)
                        return False
                    detail=research.error if research and research.error else "Research report unavailable."
                    self.jobs.stop(job.id,"paused","Initial research did not complete: "+detail+" Resume to retry research; no screenplay was generated without the required research.")
                except Exception as error:
                    self.jobs.stop(job.id,"paused","Initial research unavailable ("+type(error).__name__+"). Resume to retry; no screenplay was generated without the required research.")
                    print("WRITING_RESEARCH_UNAVAILABLE",type(error).__name__,flush=True)
                return True
            if job.stage=="preparation":
                prepared=self.prepare(job,assignment,self.jobs.references(job.id))
                self.jobs.preparation_ready(job.id,prepared)
                return True
            cast=[{"id":str(c.id),"name":c.name} for c in context.characters if c.id in context.scene.character_ids]
            if job.stage=="writing":
                if job.options.writer_provider=="frontier":
                    provider=self.frontier_factory(self.jobs.projects.database.parent/"writer-frontier-drafts"/str(job.id),
                        job.options.effective_writer_model,job.options.writer_effort)
                    if provider.model!=job.options.effective_writer_model or provider.effort!=job.options.writer_effort:
                        raise ValueError("Selected frontier writer was not used")
                else:
                    provider=self.local_writer(job)
                inputs=self.jobs.author_inputs(job.id)
                references=self.jobs.references(job.id)
                prepared=self.jobs.preparation(job.id) if job.options.evidence_mode=="prepared" else None
                if job.options.evidence_mode=="prepared" and prepared is None:
                    raise ResearchAuditContractError("Required local preparation is missing")
                # Preparation prioritizes evidence but must not discard it from
                # the frontier handoff. The existing context preflight governs fit.
                prompt=writing_prompt(assignment,cast,references,inputs["author_context"],
                    prepared["result"] if prepared else None,
                    frontier=job.options.writer_provider=="frontier")
                if hasattr(provider,"prepare_prompt"):
                    prompt=provider.prepare_prompt(prompt)
                settings=provider.generation_settings(assignment.target_words) if hasattr(provider,"generation_settings") else None
                snapshot=self.jobs.capture_inputs(job.id,prompt,provider.model,settings)
                if snapshot is None:
                    return True
                script=provider(snapshot["initial_writer_prompt"],assignment.target_words)
                self.jobs.append(job.id,script,provider.model,
                    effort=job.options.writer_effort if job.options.writer_provider=="frontier" else None,
                    context_usage=getattr(provider,"last_context_usage",None))
                return True
        except (BudgetPause,ContextBudgetExceeded,MemoryPressurePause) as error:
            self.jobs.stop(job.id,"paused",str(error))
        except ResearchAuditContractError as error:
            self.jobs.stop(job.id,"failed",str(error)+". Resume to retry this stage; saved drafts and earlier reviews are retained.")
        except PreparationContractError as error:
            self.jobs.stop(job.id,"failed","Local preparation failed: "+str(error)+". Resume to retry only preparation; Director and research are retained.")
            print("PREPARATION_CONTRACT_FAILED",job.id,str(error),flush=True)
        except SkeletonValidationError as error:
            self.jobs.stop(job.id,"failed","Action draft rejected: "+str(error)+". Resume to retry; saved drafts and your dialogue are retained.")
        except ValidationError:
            self.jobs.stop(job.id,"failed","Scene skeleton did not match the required format. Resume to retry this stage; saved drafts and reviews are retained.")
        except Exception as error:
            detail=type(error).__name__
            self.jobs.stop(job.id,"failed","Scene writing failed: "+detail)
            print("WRITING_ERROR",job.id,detail,flush=True)
        return True
