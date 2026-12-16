"""FastAPI boundary for the local screenplay project workspace."""
from typing import Annotated
from uuid import UUID
import sqlite3

from fastapi import APIRouter, Depends, HTTPException,Query

from src.config import Settings
from src.writer.assessments import AssessmentStore, AssessmentRecord, AssessmentJobSummary, AnswerSubmission, AssessmentSubmission
from src.writer.schemas import (
    CharacterCreate, CharacterRecord, NoteCreate, NoteEdit, NoteRecord,
    ProjectCreate, ProjectRecord, ProjectWorkspace, SceneBrief, SceneRecord, KnowledgeSave, KnowledgeSnapshot,
)
from src.writer.store import ProjectStore, WorkspaceConflict, WorkspaceNotFound
from src.writer.research import ResearchReport
from src.writer.research_jobs import ResearchJobs,ResearchJob
from src.writer.writing_jobs import (WritingJobs,WritingJob,WritingResult,
    VersionIndex,DraftVersion,DirectorReview)
from src.writer.scene_writing import frontier_choices
from src.writer.run_metadata import RunAnnotation,WritingSubmission
from src.writer.context_budget import ContextBudgetExceeded
from src.writer.documents import (
    ActionEdits, DocumentImport, DocumentRecord, DocumentSave, DocumentStore,
    DocumentVersion, DraftSource, GeneratedSourceSummary,
)

from src.writer.revision_text import RevisionView,RevisionSave,RevisionSaved

router = APIRouter(prefix="/writer/projects", tags=["writer"])


def get_project_store() -> ProjectStore:
    """Resolve storage from the local data root, not the repository or cloud."""
    try:
        return ProjectStore(Settings().data_root / "writer.sqlite3")
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "Writer storage unavailable") from error


Store = Annotated[ProjectStore, Depends(get_project_store)]


def retired_generation():
    raise HTTPException(410, "This local-model workflow has been replaced. Open the writing studio at /builder to write with ChatGPT. Existing runs remain readable.")


def execute(operation, *args):
    """Translate storage errors at the HTTP boundary."""
    try:
        return operation(*args)
    except WorkspaceNotFound as error:
        raise HTTPException(404, str(error)) from error
    except WorkspaceConflict as error:
        raise HTTPException(409, str(error)) from error
    except ContextBudgetExceeded as error:
        raise HTTPException(422, str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "Writer storage unavailable") from error


@router.post("", response_model=ProjectRecord, status_code=201)
def create_project(request: ProjectCreate, store: Store):
    return execute(store.create_project, request)


@router.get("", response_model=list[ProjectRecord])
def list_projects(store: Store):
    return execute(store.list_projects)


@router.get("/assessments", response_model=list[AssessmentJobSummary])
def list_assessments(store: Store):
    """List Writer job summaries across local projects for the Jobs tab."""
    return execute(lambda: AssessmentStore(store).list_jobs())


@router.get("/research-jobs", response_model=list[ResearchJob])
def list_research_jobs(store: Store):
    return execute(lambda: ResearchJobs(store).list_jobs())


@router.get("/writing-jobs", response_model=list[WritingJob])
def list_writing_jobs(store: Store):
    return execute(lambda: WritingJobs(store).list_jobs())


@router.get("/local-models")
def list_local_models():
    retired_generation()


@router.get("/frontier-models")
def list_frontier_models():
    try:
        return frontier_choices()
    except (RuntimeError,OSError) as error:
        raise HTTPException(503,"Frontier model discovery unavailable") from error


@router.get("/{project_id}", response_model=ProjectWorkspace)
def get_project(project_id: UUID, store: Store):
    return execute(store.workspace, project_id)


@router.post("/{project_id}/characters", response_model=CharacterRecord, status_code=201)
def create_character(project_id: UUID, request: CharacterCreate, store: Store):
    return execute(store.add_character, project_id, request)


@router.post("/{project_id}/notes", response_model=NoteRecord, status_code=201)
def create_note(project_id: UUID, request: NoteCreate, store: Store):
    return execute(store.add_user_note, project_id, request)


@router.patch("/{project_id}/notes/{note_id}", response_model=NoteRecord)
def update_note(project_id: UUID, note_id: UUID, request: NoteEdit, store: Store):
    return execute(store.edit_user_note, project_id, note_id, request)


@router.delete("/{project_id}/notes/{note_id}", response_model=NoteRecord)
def delete_note(project_id: UUID, note_id: UUID, store: Store):
    """Remove a note only from its owning project, returning the deleted record."""
    return execute(store.delete_note, project_id, note_id)


@router.post("/{project_id}/scenes", response_model=SceneRecord, status_code=201)
def create_scene(project_id: UUID, request: SceneBrief, store: Store):
    """Persist creative direction without running a model."""
    return execute(store.create_scene, project_id, request)


@router.put("/{project_id}/scenes/{scene_id}", response_model=SceneRecord)
def update_scene(project_id: UUID, scene_id: UUID, request: SceneBrief, store: Store):
    """Replace an existing scene brief, preserving its identity and position."""
    return execute(store.update_scene, project_id, scene_id, request)


@router.get("/{project_id}/scenes/{scene_id}/assessment", response_model=AssessmentRecord | None)
def latest_assessment(project_id: UUID, scene_id: UUID, store: Store):
    return execute(lambda: AssessmentStore(store).latest(project_id, scene_id))


@router.post("/{project_id}/scenes/{scene_id}/assessment", response_model=AssessmentRecord, status_code=202)
def submit_assessment(project_id: UUID, scene_id: UUID, store: Store, request: AssessmentSubmission | None = None):
    retired_generation()


@router.post("/{project_id}/scenes/{scene_id}/assessment/answers", response_model=AssessmentRecord, status_code=202)
def answer_assessment(project_id: UUID, scene_id: UUID, request: AnswerSubmission, store: Store):
    retired_generation()


@router.get("/{project_id}/scenes/{scene_id}/research", response_model=ResearchReport | None)
def get_scene_research(project_id: UUID, scene_id: UUID, store: Store):
    try:
        return execute(lambda: ResearchJobs(store).report(project_id,scene_id))
    except ValueError as error:
        raise HTTPException(503,"Saved research report invalid") from error


@router.get("/{project_id}/scenes/{scene_id}/research/job", response_model=ResearchJob | None)
def get_research_job(project_id: UUID, scene_id: UUID, store: Store):
    return execute(lambda: ResearchJobs(store).latest(project_id,scene_id))


@router.post("/{project_id}/scenes/{scene_id}/research/job", response_model=ResearchJob,status_code=202)
def submit_research_job(project_id: UUID, scene_id: UUID, store: Store):
    retired_generation()


@router.get("/{project_id}/scenes/{scene_id}/writing",response_model=WritingJob | None)
def get_writing_job(project_id: UUID,scene_id: UUID,store: Store):
    return execute(lambda: WritingJobs(store).latest(project_id,scene_id))


@router.get("/{project_id}/scenes/{scene_id}/drafts",response_model=WritingResult | None)
def get_scene_drafts(project_id: UUID,scene_id: UUID,store: Store):
    return execute(lambda: WritingJobs(store).result(project_id,scene_id))


@router.get("/{project_id}/scenes/{scene_id}/writing-runs",response_model=list[WritingJob])
def get_writing_runs(project_id: UUID,scene_id: UUID,store: Store,
        limit: Annotated[int,Query(ge=1,le=100)]=20,before: UUID | None=None):
    return execute(lambda: WritingJobs(store).runs(project_id,scene_id,limit,before))


@router.get("/{project_id}/scenes/{scene_id}/writing/{job_id}/versions",response_model=VersionIndex)
def get_writing_versions(project_id: UUID,scene_id: UUID,job_id: UUID,store: Store):
    return execute(lambda: WritingJobs(store).versions(project_id,scene_id,job_id))


@router.get("/{project_id}/scenes/{scene_id}/writing/{job_id}/drafts/{number}",response_model=DraftVersion)
def get_draft_version(project_id: UUID,scene_id: UUID,job_id: UUID,
        number: int,store: Store):
    return execute(lambda: WritingJobs(store).draft_detail(project_id,scene_id,job_id,number))


@router.get("/{project_id}/scenes/{scene_id}/writing/{job_id}/reviews/{number}",response_model=DirectorReview)
def get_director_review(project_id: UUID,scene_id: UUID,job_id: UUID,
        number: int,store: Store):
    return execute(lambda: WritingJobs(store).review_detail(project_id,scene_id,job_id,number))


@router.patch("/{project_id}/scenes/{scene_id}/writing/{job_id}/annotation",response_model=WritingJob)
def annotate_writing_run(project_id: UUID,scene_id: UUID,job_id: UUID,
        request: RunAnnotation,store: Store):
    return execute(lambda: WritingJobs(store).annotate(project_id,scene_id,job_id,request))


@router.get("/{project_id}/scenes/{scene_id}/writing/{job_id}/inputs")
def get_writing_inputs(project_id: UUID,scene_id: UUID,job_id: UUID,store: Store):
    return execute(lambda: WritingJobs(store).input_detail(project_id,scene_id,job_id))


@router.get("/{project_id}/scenes/{scene_id}/writing/{job_id}/research-history")
def get_writing_research_history(project_id: UUID,scene_id: UUID,job_id: UUID,store: Store):
    return execute(lambda: WritingJobs(store).research_history(project_id,scene_id,job_id))


@router.get("/{project_id}/scenes/{scene_id}/writing/{job_id}/research/{number}")
def get_writing_research(project_id: UUID,scene_id: UUID,job_id: UUID,
        number: int,store: Store):
    return execute(lambda: WritingJobs(store).research_detail(project_id,scene_id,job_id,number))


@router.post("/{project_id}/scenes/{scene_id}/writing",response_model=WritingJob,status_code=202)
def submit_scene_writing(project_id: UUID,scene_id: UUID,options: WritingSubmission,store: Store):
    retired_generation()


@router.get("/{project_id}/scenes/{scene_id}/document", response_model=DocumentRecord | None)
def get_scene_document(project_id: UUID, scene_id: UUID, store: Store):
    return execute(lambda: DocumentStore(store).get(project_id, scene_id))


@router.put("/{project_id}/scenes/{scene_id}/document", response_model=DocumentRecord)
def save_scene_document(project_id: UUID, scene_id: UUID, request: DocumentSave, store: Store):
    """An explicit author save; stale browser tabs cannot overwrite newer words."""
    return execute(lambda: DocumentStore(store).save(project_id, scene_id, request))


@router.get("/{project_id}/scenes/{scene_id}/document/source", response_model=DraftSource | None)
def get_scene_document_source(project_id: UUID, scene_id: UUID, store: Store,
                              job_id: UUID | None = None, draft_number: int | None = Query(default=None, ge=0)):
    if (job_id is None) != (draft_number is None):
        raise HTTPException(422,"Select both generated run and draft number")
    return execute(lambda: DocumentStore(store).source(project_id, scene_id,job_id,draft_number))


@router.get("/{project_id}/scenes/{scene_id}/document/generated-sources",response_model=list[GeneratedSourceSummary])
def get_generated_sources(project_id: UUID,scene_id: UUID,store: Store):
    return execute(lambda:DocumentStore(store).generated_sources(project_id,scene_id))


@router.get("/{project_id}/scenes/{scene_id}/document/revision",response_model=RevisionView)
def get_revision_view(project_id: UUID,scene_id: UUID,store: Store):
    return execute(lambda:DocumentStore(store).revision_view(project_id,scene_id))


@router.put("/{project_id}/scenes/{scene_id}/document/revision",response_model=RevisionSaved)
def save_revision_text(project_id: UUID,scene_id: UUID,request: RevisionSave,store: Store):
    return execute(lambda:DocumentStore(store).save_revision(project_id,scene_id,request))


@router.post("/{project_id}/scenes/{scene_id}/document/import", response_model=DocumentRecord, status_code=201)
def import_scene_document(project_id: UUID, scene_id: UUID, request: DocumentImport, store: Store):
    return execute(lambda: DocumentStore(store).import_draft(project_id, scene_id, request))


@router.get("/{project_id}/scenes/{scene_id}/document/versions", response_model=list[DocumentVersion])
def get_scene_document_versions(project_id: UUID, scene_id: UUID, store: Store):
    return execute(lambda: DocumentStore(store).list_versions(project_id, scene_id))


@router.get("/{project_id}/scenes/{scene_id}/document/versions/{version}", response_model=DocumentRecord)
def get_scene_document_version(project_id: UUID, scene_id: UUID, version: int, store: Store):
    return execute(lambda: DocumentStore(store).version(project_id, scene_id, version))


@router.post("/{project_id}/scenes/{scene_id}/document/action-edits", response_model=DocumentRecord)
def apply_scene_action_edits(project_id: UUID, scene_id: UUID, request: ActionEdits, store: Store):
    """Accept reviewed text changes while preserving every dialogue area in place."""
    return execute(lambda: DocumentStore(store).apply_action_edits(project_id, scene_id, request))


@router.get("/{project_id}/scenes/{scene_id}/knowledge", response_model=list[KnowledgeSnapshot])
def scene_knowledge_history(project_id: UUID, scene_id: UUID, store: Store):
    return execute(store.knowledge_history,project_id,scene_id)


@router.put("/{project_id}/scenes/{scene_id}/knowledge", response_model=KnowledgeSnapshot)
def save_scene_knowledge(project_id: UUID, scene_id: UUID, request: KnowledgeSave, store: Store):
    return execute(store.save_knowledge,project_id,scene_id,request)
