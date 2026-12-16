"""HTTP endpoints for explicit, versioned review requests."""
from uuid import UUID
from threading import Lock
from fastapi import APIRouter
from src.writer.api import Store, execute, retired_generation
from src.writer.manual_reviews import ManualReviewStore, ManualReview, ReviewSubmission, ReviewDecision, EditRequest
from src.writer.story_intelligence import ProposalAcceptance
from src.writer.schemas import KnowledgeSnapshot
from src.writer.documents import DocumentRecord
from src.writer.runtime import require_execution

router=APIRouter(prefix="/writer/projects",tags=["writer reviews"])
_suggestion_lock=Lock()


@router.get("/{project_id}/scenes/{scene_id}/reviews",response_model=list[ManualReview])
def scene_reviews(project_id:UUID,scene_id:UUID,store:Store):
    return execute(lambda:ManualReviewStore(store).list(project_id,scene_id))


@router.post("/{project_id}/scenes/{scene_id}/reviews",response_model=ManualReview,status_code=202)
def submit_scene_review(project_id:UUID,scene_id:UUID,request:ReviewSubmission,store:Store):
    if request.kind!="studio":
        retired_generation()
    require_execution()
    return execute(lambda:ManualReviewStore(store).submit(project_id,scene_id,request))


@router.get("/{project_id}/reviews",response_model=list[ManualReview])
def project_reviews(project_id:UUID,store:Store):
    return execute(lambda:ManualReviewStore(store).list(project_id))


@router.post("/{project_id}/reviews",response_model=ManualReview,status_code=202)
def submit_project_review(project_id:UUID,request:ReviewSubmission,store:Store):
    retired_generation()


@router.get("/{project_id}/reviews/{review_id}",response_model=ManualReview)
def get_review(project_id:UUID,review_id:UUID,store:Store):
    return execute(lambda:ManualReviewStore(store).get(project_id,review_id))


@router.get("/{project_id}/reviews/{review_id}/inputs")
def review_inputs(project_id:UUID,review_id:UUID,store:Store):
    return execute(lambda:ManualReviewStore(store).inputs(project_id,review_id))


@router.post("/{project_id}/reviews/{review_id}/edits",response_model=DocumentRecord)
def edit_review_line(project_id:UUID,review_id:UUID,request:EditRequest,store:Store):
    return execute(lambda:ManualReviewStore(store).edit(project_id,review_id,request))


@router.post("/{project_id}/reviews/{review_id}/decisions",response_model=ManualReview)
def decide_review(project_id:UUID,review_id:UUID,request:ReviewDecision,store:Store):
    return execute(lambda:ManualReviewStore(store).decide(project_id,review_id,request))

@router.post("/{project_id}/reviews/{review_id}/accept-story",response_model=KnowledgeSnapshot)
def accept_story(project_id:UUID,review_id:UUID,request:ProposalAcceptance,store:Store):
    return execute(lambda:ManualReviewStore(store).accept_story(project_id,review_id,request))


@router.post("/{project_id}/reviews/{review_id}/accept-proofreading",response_model=DocumentRecord)
def accept_proofreading(project_id:UUID,review_id:UUID,request:ProposalAcceptance,store:Store):
    return execute(lambda:ManualReviewStore(store).accept_proofreading(project_id,review_id,request))


@router.post("/{project_id}/reviews/{review_id}/suggestions/{finding_id}",response_model=ManualReview)
def propose_review_passage(project_id:UUID,review_id:UUID,finding_id:str,store:Store):
    from src.writer.review_worker import suggest_replacement
    require_execution()
    # Serialize duplicate browser requests before checking for a saved preview.
    with _suggestion_lock:
        return execute(suggest_replacement,ManualReviewStore(store),project_id,review_id,finding_id)
