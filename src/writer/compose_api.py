"""Minimal studio HTTP surface. Creating a scene never requires model analysis."""
from uuid import UUID

from fastapi import APIRouter

from src.writer.api import Store, execute
from src.writer.compose_jobs import (ComposeAnswers, ComposeApply, ComposeJob, ComposeJobs,
                                     ComposeSubmission, StudioNotes, StudioNotesSave)
from src.writer.runtime import require_execution

router = APIRouter(prefix="/writer/projects", tags=["ChatGPT studio"])


@router.get("/{project_id}/studio-notes", response_model=StudioNotes)
def project_notes(project_id: UUID, store: Store):
    return execute(lambda: ComposeJobs(store).notes(project_id))


@router.put("/{project_id}/studio-notes", response_model=StudioNotes)
def save_project_notes(project_id: UUID, request: StudioNotesSave, store: Store):
    return execute(lambda: ComposeJobs(store).save_notes(project_id, request))


@router.post("/{project_id}/scenes/{scene_id}/compose", response_model=ComposeJob, status_code=202)
def compose(project_id: UUID, scene_id: UUID, request: ComposeSubmission, store: Store):
    require_execution()
    return execute(lambda: ComposeJobs(store).submit(project_id, scene_id, request))


@router.get("/{project_id}/scenes/{scene_id}/compose", response_model=ComposeJob | None)
def latest(project_id: UUID, scene_id: UUID, store: Store):
    return execute(lambda: ComposeJobs(store).latest(project_id, scene_id))


@router.get("/{project_id}/scenes/{scene_id}/compose/runs", response_model=list[ComposeJob])
def runs(project_id: UUID, scene_id: UUID, store: Store):
    return execute(lambda: ComposeJobs(store).runs(project_id, scene_id))


@router.get("/{project_id}/scenes/{scene_id}/compose/{job_id}", response_model=ComposeJob)
def get_run(project_id: UUID, scene_id: UUID, job_id: UUID, store: Store):
    return execute(lambda: ComposeJobs(store).get(project_id, scene_id, job_id))


@router.get("/{project_id}/scenes/{scene_id}/compose/{job_id}/evidence")
def evidence(project_id: UUID, scene_id: UUID, job_id: UUID, store: Store):
    return execute(lambda: ComposeJobs(store).evidence(project_id, scene_id, job_id))


@router.post("/{project_id}/scenes/{scene_id}/compose/{job_id}/answers", response_model=ComposeJob, status_code=202)
def answers(project_id: UUID, scene_id: UUID, job_id: UUID, request: ComposeAnswers, store: Store):
    require_execution()
    return execute(lambda: ComposeJobs(store).answer(project_id, scene_id, job_id, request))


@router.post("/{project_id}/scenes/{scene_id}/compose/{job_id}/apply", response_model=ComposeJob)
def apply(project_id: UUID, scene_id: UUID, job_id: UUID, request: ComposeApply, store: Store):
    return execute(lambda: ComposeJobs(store).apply(project_id, scene_id, job_id, request))
