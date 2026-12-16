"""Author-only acceptance, evidence anchoring, and minimal proofreading inputs."""
from copy import deepcopy
from uuid import uuid4
import pytest

from test_writer_manual_reviews import workspace, http, submit
from src.writer.review_worker import ManualReviewWorker
from src.writer.schemas import KnowledgeSave
from src.writer.documents import DocumentSave
from src.writer.story_intelligence import validate_story, validate_proofreading, ProposalAcceptance
from src.writer.store import WorkspaceConflict
from src.writer.director import DirectorContext

def story_result(w):
    character=str(w.scene.character_ids[0])
    evidence={"block_id":"action","quote":"The visitor sets a sealed envelope on the desk."}
    return {"summary":"The visitor brings a sealed envelope.","knowledge":[
        {"id":"K1","entry":{"fact":"The envelope exists.","holder":"audience","phase":"after","state":"knows",
            "character_id":None,"about_character_id":None,"perceived_state":None,"detail":""},"evidence":evidence,"rationale":"The audience sees it."},
        {"id":"K2","entry":{"fact":"The envelope exists.","holder":"audience","phase":"after","state":"knows",
            "character_id":None,"about_character_id":character,"perceived_state":"knows","detail":""},"evidence":evidence,"rationale":"The visitor places it."}],
        "observations":[{"id":"O1","category":"character","character_id":character,"text":"The visitor acts deliberately.","evidence":evidence}],
        "warnings":[{"title":"Check envelope ownership","explanation":"Confirm the intended ownership.","related_fact":"The concealed purpose.","evidence":evidence}]}

def no_retrieval(*args):
    pytest.fail("Proofreading or story extraction should not invoke RAG")

def test_story_analysis_is_read_only_until_explicit_approval_and_preserves_history(workspace,http):
    w=workspace
    before=w.documents.get(w.pid,w.sid)
    job=submit(w,"story_intelligence")
    inputs=w.jobs.inputs(w.pid,job.id)
    assert inputs["knowledge_revision"]==0
    def model(prompt,schema):
        assert "SECRET_STORY_NOTE" in prompt and "perceived_state" in prompt
        return story_result(w)
    assert ManualReviewWorker(w.jobs,lambda _:model,retriever=no_retrieval).run_once()
    saved=w.jobs.get(w.pid,job.id)
    assert saved.status=="ready" and saved.stage=="complete" and saved.research_count==0
    assert len(saved.intelligence.knowledge)==2
    assert w.projects.knowledge_history(w.pid,w.sid)==[]
    assert w.documents.get(w.pid,w.sid)==before
    url=f"/writer/projects/{w.pid}/reviews/{job.id}/accept-story"
    payload={"expected_version":1,"expected_knowledge_revision":0,"proposal_ids":["K2","O1"]}
    r=http.post(url,json=payload)
    assert r.status_code==200,r.text
    record=r.json()
    assert record["entries"][0]["state"]=="knows" and record["entries"][0]["perceived_state"]=="knows"
    assert record["source_review_id"]==str(job.id) and record["source_document_version"]==1
    assert record["observations"][0]["source_review_id"]==str(job.id)
    assert not record["reviewed"]
    assert len(record["entries"])==1 and len(record["observations"])==1
    assert http.post(url,json=payload).status_code==409
    context=DirectorContext.from_workspace(w.projects.workspace(w.pid),w.sid)
    assert context.knowledge_ledger[0].observations[0].text=="The visitor acts deliberately."
    prior=w.projects.knowledge_history(w.pid,w.sid)[0]
    newer=w.projects.save_knowledge(w.pid,w.sid,KnowledgeSave(expected_revision=1,reviewed=True,entries=prior.entries))
    assert newer.observations==prior.observations
    removed=w.projects.save_knowledge(w.pid,w.sid,KnowledgeSave(expected_revision=2,entries=prior.entries,remove_observation_ids=[prior.observations[0].id]))
    assert removed.observations==[] and len(w.projects.knowledge_history(w.pid,w.sid))==3
    assert w.documents.get(w.pid,w.sid)==before

@pytest.mark.parametrize("damage",["quote","unknown_character","missing_perceived","duplicate_id","placeholder"])
def test_story_rejects_invalid_evidence_and_identities(workspace,damage):
    w=workspace
    job=submit(w,"story_intelligence")
    inputs=w.jobs.inputs(w.pid,job.id)
    result=story_result(w)
    if damage=="quote": result["knowledge"][0]["evidence"]["quote"]="Unseen dialogue"
    if damage=="unknown_character": result["observations"][0]["character_id"]=str(uuid4())
    if damage=="missing_perceived": result["knowledge"][1]["entry"]["perceived_state"]=None
    if damage=="duplicate_id": result["observations"][0]["id"]="K1"
    if damage=="placeholder":
        inputs["documents"][0]["blocks"][0]["text"]="INSERT DIALOGUE HERE"
        result["knowledge"][0]["evidence"]={"block_id":"heading","quote":"INSERT DIALOGUE HERE"}
    with pytest.raises(ValueError):
        validate_story(result,inputs)

def test_story_rejects_stale_scene_and_changed_knowledge(workspace):
    w=workspace
    job=submit(w,"story_intelligence")
    assert ManualReviewWorker(w.jobs,lambda _:lambda p,s:story_result(w),retriever=no_retrieval).run_once()
    w.projects.save_knowledge(w.pid,w.sid,KnowledgeSave(expected_revision=0,reviewed=True,entries=[]))
    with pytest.raises(WorkspaceConflict):
        w.jobs.accept_story(w.pid,job.id,ProposalAcceptance(expected_version=1,expected_knowledge_revision=0,proposal_ids=["K1"]))

def test_proofread_uses_only_speeches_and_applies_selected_text_as_new_version(workspace,http):
    w=workspace
    before=w.documents.get(w.pid,w.sid)
    original=before.blocks[2].speeches[0].text
    corrected=original.replace("Exact words.","Exact words!")
    job=submit(w,"proofread")
    def model(prompt,schema):
        assert "SECRET_" not in prompt and "sealed envelope" not in prompt
        return {"summary":"One punctuation change.","edits":[{"speech_id":"speech","before":original,"after":corrected,"reason":"Punctuation"}]}
    assert ManualReviewWorker(w.jobs,lambda _:model,retriever=no_retrieval).run_once()
    saved=w.jobs.get(w.pid,job.id)
    assert saved.status=="ready" and saved.proofreading.edits[0].after==corrected
    assert w.documents.get(w.pid,w.sid)==before
    url=f"/writer/projects/{w.pid}/reviews/{job.id}/accept-proofreading"
    payload={"expected_version":1,"proposal_ids":["speech"]}
    result=http.post(url,json=payload)
    assert result.status_code==200,result.text
    after=w.documents.get(w.pid,w.sid)
    assert after.version==2 and after.blocks[2].speeches[0].text==corrected
    expected=before.blocks[2].model_copy(deep=True)
    expected.speeches[0].text=corrected
    assert after.blocks[2]==expected
    assert after.blocks[:2]==before.blocks[:2] and after.blocks[3:]==before.blocks[3:]
    assert w.documents.version(w.pid,w.sid,1)==before
    assert http.post(url,json=payload).status_code==409

def test_proofreading_rejects_wrong_original_and_changed_boundaries(workspace):
    w=workspace
    job=submit(w,"proofread")
    inputs=w.jobs.inputs(w.pid,job.id)
    original=inputs["speeches"][0]["text"]
    for before,after in [("different",original), (original,original.strip()), (original,original.replace("\n"," ",1)), (original,original)]:
        with pytest.raises(ValueError):
            validate_proofreading({"summary":"Test","edits":[{"speech_id":"speech","before":before,"after":after,"reason":"Test"}]},inputs)
