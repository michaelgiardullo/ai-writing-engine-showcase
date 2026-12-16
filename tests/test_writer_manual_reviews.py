"""Manual reviews use saved evidence and require an explicit author click to edit human dialogue."""
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.classification.budget import BudgetPause
from src.writer.api import get_project_store, router as writer_router
from src.writer.documents import ActionEdits, DocumentSave, DocumentStore
from src.writer.manual_reviews import (
    ManualReviewStore, ReviewDecision, ReviewSubmission, review_prompt,
    validate_action_proposal, validate_report,
)
from src.writer.review_api import router as review_router
from src.writer.review_worker import (
    ManualReviewWorker, ReviewResearchUnavailable, manual_review_provider,
    retrieve_review_references,
)
from src.writer.runtime import router as runtime_router
from src.writer.schemas import CharacterCreate, NoteCreate, SceneBrief, ProjectCreate
from src.writer.store import ProjectStore, WorkspaceConflict, WorkspaceNotFound


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WRITER_EXECUTION_ENABLED", "1")
    projects = ProjectStore(tmp_path / "writer.sqlite3")
    project = projects.create_project(ProjectCreate(title="Review boundary test"))
    character = projects.add_character(project.id, CharacterCreate(name="Visitor"))
    scene = projects.create_scene(project.id, SceneBrief(title="SECRET_OUTLINE_TITLE", outline="A concealed purpose.",
        target_words=700, goal="Leave with the file", conflict="The owner refuses", character_ids=[character.id]))
    projects.add_user_note(project.id, NoteCreate(scope="project", text="SECRET_STORY_NOTE"))
    projects.add_user_note(project.id, NoteCreate(scope="character", character_id=character.id,
        text="SECRET_CHARACTER_NOTE"))
    projects.add_user_note(project.id, NoteCreate(scope="continuity", text="SECRET_CONTINUITY_NOTE"))
    blocks = [
        {"id":"heading", "type":"scene_heading", "text":"INT. OFFICE - DAY"},
        {"id":"action", "type":"action", "text":"The visitor sets a sealed envelope on the desk."},
        {"id":"dialogue", "type":"dialogue_area", "purpose":"SECRET_PURPOSE", "complete":True,
         "speeches":[{"id":"speech", "character":"Visitor", "text":"  Exact words.\n日本語 — unchanged.\r\n  ",
                      "parenthetical":"(softly)"}]},
        {"id":"exit", "type":"action", "text":"The owner slides the envelope back."},
    ]
    documents = DocumentStore(projects)
    documents.save(project.id, scene.id, DocumentSave(expected_version=0, blocks=blocks))
    jobs = ManualReviewStore(projects)
    return SimpleNamespace(projects=projects, pid=project.id, sid=scene.id,
        scene=scene, documents=documents, jobs=jobs, blocks=blocks)


@pytest.fixture
def http(workspace):
    app = FastAPI()
    app.include_router(writer_router)
    app.include_router(review_router)
    app.include_router(runtime_router)
    app.dependency_overrides[get_project_store] = lambda: workspace.projects
    with TestClient(app) as client:
        yield client


def submit(w, kind="action", **kwargs):
    scene = None if kind in ("overview", "blind") else w.sid
    values = {"kind":kind, "provider":"local", "model":"gemma3:12b"}
    if scene is not None:
        values["document_version"] = 1
    return w.jobs.submit(w.pid, scene, ReviewSubmission(**(values | kwargs)))


def references():
    return [{"reference_id":"craft-1", "collection":"craft", "passage":"WHOLE_CRAFT_PASSAGE"},
            {"reference_id":"screenplay-1", "collection":"screenplays", "passage":"WHOLE_SCRIPT_PASSAGE"}]


def report(w, **changes):
    return {"summary":"The exchange has a visible physical obstacle.", "scope_limits":[],
        "findings":[{"id":"F1", "category":"progression", "severity":"question", "title":"Test the turn",
            "observation":"What changes when the envelope is returned?",
            "evidence":[{"scene_id":str(w.sid), "document_version":1, "block_id":"exit",
                         "quote":"The owner slides the envelope back."}],
            "suggested_next_step":"Clarify the consequence in the action.", "research_ids":["craft-1"]}],
        "action_changes":[]} | changes


def finish_review(w, kind="action"):
    job = submit(w, kind)
    worker = ManualReviewWorker(w.jobs, lambda _: lambda prompt, schema: report(w),
        retriever=lambda *_: references())
    assert worker.run_once()
    return w.jobs.get(w.pid, job.id)


def test_deduplicated_snapshot_survives_restart_and_tracks_story_changes(workspace):
    w = workspace
    job = submit(w)
    assert submit(w).id == job.id
    inputs = w.jobs.inputs(w.pid, job.id)
    encoded = json.dumps(inputs, ensure_ascii=False)
    for value in ("SECRET_STORY_NOTE", "SECRET_CHARACTER_NOTE", "SECRET_CONTINUITY_NOTE", "SECRET_PURPOSE"):
        assert value in encoded
    assert w.blocks[2]["speeches"][0]["text"] in inputs["documents"][0]["blocks"][2]["text"]
    reopened = ManualReviewStore(ProjectStore(w.projects.database))
    assert reopened.inputs(w.pid, job.id) == inputs
    assert not reopened.get(w.pid, job.id).stale
    w.projects.add_user_note(w.pid, NoteCreate(scope="project", text="Changed project context"))
    assert reopened.get(w.pid, job.id).stale
    assert reopened.inputs(w.pid, job.id) == inputs
    assert reopened.claim() is None
    assert reopened.get(w.pid, job.id).status == "paused"
    assert submit(w).id != job.id


def test_review_of_old_document_cannot_be_submitted(workspace):
    w = workspace
    w.documents.save(w.pid, w.sid, DocumentSave(expected_version=1, blocks=w.blocks))
    with pytest.raises(WorkspaceConflict, match="changed"):
        submit(w)


def test_partial_dialogue_review_allowed_complete_review_waits_for_all_areas(workspace):
    w = workspace
    blocks = deepcopy(w.blocks)
    blocks[2]["complete"] = False
    w.documents.save(w.pid, w.sid, DocumentSave(expected_version=1, blocks=blocks))
    submit(w, "dialogue", document_version=2)
    with pytest.raises(WorkspaceConflict, match="Finish the dialogue"):
        submit(w, "complete", document_version=2)
    blocks[2]["speeches"] = []
    w.documents.save(w.pid, w.sid, DocumentSave(expected_version=2, blocks=blocks))
    with pytest.raises(WorkspaceConflict, match="Write and save"):
        submit(w, "dialogue", document_version=3)


def test_overview_contains_all_current_scenes_and_full_context(workspace):
    w = workspace
    later = w.projects.create_scene(w.pid, SceneBrief(title="The return", outline="Return the file.",
        target_words=500, goal="Resolve the debt", conflict="The office is empty"))
    w.documents.save(w.pid, later.id, DocumentSave(expected_version=0,
        blocks=[{"id":"later-action", "type":"action", "text":"Later scene text in full."}]))
    job = submit(w, "overview")
    inputs = w.jobs.inputs(w.pid, job.id)
    assert [d["scene_id"] for d in inputs["documents"]] == [str(w.sid), str(later.id)]
    assert len(inputs["project_context"]["outline"]) == 2
    assert len(job.document_versions) == 2
    assert "Later scene text in full." in review_prompt("overview", inputs)


def test_blind_input_and_final_prompt_exclude_all_private_context(workspace):
    w = workspace
    job = submit(w, "blind")
    inputs = w.jobs.inputs(w.pid, job.id)
    assert "project_context" not in inputs
    encoded = json.dumps(inputs)
    assert "SECRET_" not in encoded
    # Even if an upstream caller accidentally includes private fields, the last
    # boundary passes only script text and evidence identifiers to the reader.
    polluted = deepcopy(inputs)
    polluted["project_context"] = {"secret":"SECRET_STORY_NOTE"}
    polluted["research"] = references()
    polluted["prior_review"] = "SECRET_PRIOR_CRITIQUE"
    polluted["documents"][0]["blocks"][0]["conversation_purpose"] = "SECRET_PURPOSE"
    prompt = review_prompt("blind", polluted)
    assert "SECRET_" not in prompt and "WHOLE_CRAFT_PASSAGE" not in prompt
    assert "source_job_id" not in prompt and "human_workspace" not in prompt
    assert "Exact words." in prompt
    w.projects.add_user_note(w.pid, NoteCreate(scope="project", text="Notes should not stale blind reads"))
    assert not w.jobs.get(w.pid, job.id).stale
    w.documents.save(w.pid, w.sid, DocumentSave(expected_version=1, blocks=w.blocks))
    assert w.jobs.get(w.pid, job.id).stale


def test_frontier_cli_cannot_masquerade_as_an_isolated_blind_reader(workspace, tmp_path):
    w = workspace
    with pytest.raises(WorkspaceConflict, match="script-only"):
        submit(w, "blind", provider="frontier", model="gpt-6.2-astra")
    with pytest.raises(BudgetPause, match="not isolated"):
        manual_review_provider(tmp_path, SimpleNamespace(kind="blind", provider="frontier"))
    assert w.jobs.list(w.pid) == []


def test_blind_worker_never_retrieves_or_writes_and_runs_once(workspace):
    w = workspace
    job = submit(w, "blind")
    before = w.documents.get(w.pid, w.sid)
    calls = []
    def provider(prompt, schema):
        calls.append(prompt)
        assert "SECRET_" not in prompt
        value = report(w)
        value["findings"][0]["research_ids"] = []
        return value
    def forbidden_retrieval(*args):
        pytest.fail("A blind read attempted retrieval")
    worker = ManualReviewWorker(w.jobs, lambda _: provider, retriever=forbidden_retrieval)
    assert worker.run_once() and not worker.run_once()
    assert len(calls) == 1
    complete = w.jobs.get(w.pid, job.id)
    assert complete.status == "ready" and complete.research_count == 0
    assert w.documents.get(w.pid, w.sid) == before


@pytest.mark.parametrize("damage", ["quote", "whitespace", "version", "scene", "block", "research", "rewrite", "duplicate"])
def test_reviews_reject_fabricated_evidence_and_replacement_writing(workspace, damage):
    w = workspace
    job = submit(w)
    inputs = w.jobs.inputs(w.pid, job.id) | {"research":references()}
    value = report(w)
    evidence = value["findings"][0]["evidence"][0]
    if damage == "quote": evidence["quote"] = "Invented passage"
    if damage == "whitespace": evidence["quote"] = " "
    if damage == "version": evidence["document_version"] = 20
    if damage == "scene": evidence["scene_id"] = str(uuid4())
    if damage == "block": evidence["block_id"] = "absent"
    if damage == "research": value["findings"][0]["research_ids"] = ["unknown"]
    if damage == "rewrite": value["action_changes"] = [{"block_id":"action", "before":"A", "after":"B", "reason":"Rewrite"}]
    if damage == "duplicate": value["findings"].append(deepcopy(value["findings"][0]))
    with pytest.raises(ValueError):
        validate_report(value, inputs)


def test_review_decisions_do_not_edit_script_and_are_project_scoped(workspace):
    w = workspace
    before = w.documents.get(w.pid, w.sid)
    job = finish_review(w)
    assert job.status == "ready" and job.research_count == 2
    updated = w.jobs.decide(w.pid, job.id, ReviewDecision(finding_id="F1", decision="address"))
    assert updated.decisions[0].decision == "address"
    assert w.documents.get(w.pid, w.sid) == before
    with pytest.raises(WorkspaceNotFound):
        w.jobs.get(uuid4(), job.id)
    with pytest.raises(WorkspaceNotFound):
        w.jobs.list(w.pid, uuid4())


def test_action_revision_is_proposal_only_and_acceptance_preserves_human_dialogue(workspace):
    w = workspace
    before = w.documents.get(w.pid, w.sid)
    review = finish_review(w)
    revision = submit(w, "action_revision", review_id=review.id, finding_ids=["F1"], block_ids=["exit"])
    def provider(prompt, schema):
        assert "SECRET_CHARACTER_NOTE" in prompt and "Exact words." in prompt
        return {"summary":"Make the consequence visible.", "edits":[{
            "block_id":"exit", "text":"The owner slides the envelope back and locks the drawer.", "reason":"Clarifies the refusal."}]}
    worker = ManualReviewWorker(w.jobs, lambda _:provider, retriever=lambda kind, inputs:inputs["research"])
    assert worker.run_once() and not worker.run_once()
    ready = w.jobs.get(w.pid, revision.id)
    assert ready.status == "ready"
    assert w.documents.get(w.pid, w.sid) == before
    changes = ready.result.action_changes
    assert changes[0].before == w.blocks[3]["text"]
    accepted = w.documents.apply_action_edits(w.pid, w.sid, ActionEdits(expected_version=1,
        edits=[{"block_id":c.block_id, "text":c.after} for c in changes]))
    assert accepted.blocks[2].model_dump() == before.blocks[2].model_dump()
    assert [b.id for b in accepted.blocks] == [b.id for b in before.blocks]
    assert w.jobs.get(w.pid, revision.id).stale
    with pytest.raises(WorkspaceConflict):
        w.documents.apply_action_edits(w.pid, w.sid, ActionEdits(expected_version=1,
            edits=[{"block_id":"exit", "text":"A stale edit."}]))


@pytest.mark.parametrize("target,text", [("dialogue","Replace speech"), ("action","Unselected action"),
    ("exit","VISITOR\nInvented dialogue."), ("exit",'"Invented dialogue."'),
    ("exit","******\nINSERT DIALOGUE HERE\n******")])
def test_revision_validator_blocks_dialogue_and_unselected_changes(workspace, target, text):
    w = workspace
    review = finish_review(w)
    revision = submit(w, "action_revision", review_id=review.id, finding_ids=["F1"], block_ids=["exit"])
    inputs = w.jobs.inputs(w.pid, revision.id)
    with pytest.raises(ValueError):
        validate_action_proposal({"summary":"Edit", "edits":[{"block_id":target, "text":text, "reason":"Test"}]}, inputs)


def test_stale_review_cannot_propose_action_changes(workspace):
    w = workspace
    review = finish_review(w)
    w.projects.add_user_note(w.pid, NoteCreate(scope="project", text="The outcome changed."))
    with pytest.raises(WorkspaceConflict, match="story inputs changed"):
        submit(w, "action_revision", review_id=review.id, finding_ids=["F1"], block_ids=["exit"])


def test_review_without_both_rag_collections_pauses_before_model(workspace):
    w = workspace
    job = submit(w)
    def model(*args): pytest.fail("Missing research reached the model")
    worker = ManualReviewWorker(w.jobs, lambda _:model, retriever=lambda *_:references()[:1])
    assert worker.run_once()
    ready = w.jobs.get(w.pid, job.id)
    assert ready.status == "paused" and "Both craft and screenplay" in ready.error
    assert not worker.run_once()


def test_interrupted_review_is_paused_and_never_auto_retried(workspace):
    w = workspace
    job = submit(w)
    assert w.jobs.claim()[0].id == job.id
    w.jobs.recover_interrupted()
    assert w.jobs.get(w.pid, job.id).status == "paused"
    assert w.jobs.claim() is None


def test_retrieval_preserves_whole_passages_and_keeps_both_collections(monkeypatch):
    seen = []
    class Retriever:
        def search(self, request):
            seen.append(request)
            return [SimpleNamespace(passage_id=request.collection+"-1", filename=request.collection+".pdf",
                start_line=10, end_exclusive=20, original_text="A whole passage\nwith its ending.",
                passage_explanation="Why it applies")]
    refs = retrieve_review_references("action", {}, Retriever())
    assert len(refs) == 2
    assert {r["collection"] for r in refs} == {"craft", "screenplays"}
    assert all(r["passage"] == "A whole passage\nwith its ending." for r in refs)
    assert all(r.mode == "combined" for r in seen)
    monkeypatch.setenv("WRITER_REVIEW_RESEARCH_WORDS", "1")
    with pytest.raises(ReviewResearchUnavailable):
        retrieve_review_references("action", {}, Retriever())


def test_retired_review_submissions_preserve_readable_history_and_author_saves(workspace, http, monkeypatch):
    w = workspace
    scene = f"/writer/projects/{w.pid}/scenes/{w.sid}"
    project = f"/writer/projects/{w.pid}"
    result = http.post(scene+"/reviews", json={"kind":"action", "document_version":1,
        "provider":"local", "model":"gemma3:12b"})
    assert result.status_code == 410
    assert w.jobs.list(w.pid, w.sid) == []
    # Seed historical data directly; the retired HTTP route never queues work.
    job = submit(w).model_dump(mode="json")
    assert job["effort"] == "low"
    assert http.get(scene+"/reviews").json()[0]["id"] == job["id"]
    assert http.get(project+"/reviews").json() == []
    assert http.get(project+"/reviews/"+job["id"]+"/inputs").status_code == 200
    monkeypatch.setenv("WRITER_EXECUTION_ENABLED", "0")
    assert http.get("/writer/runtime").json()["execution_enabled"] is False
    for path, body in [(scene+"/assessment", {}), (scene+"/research/job", {}),
        (scene+"/writing", {}), (scene+"/reviews", {"kind":"action", "document_version":1}),
        (project+"/reviews", {"kind":"overview"})]:
        assert http.post(path, json=body).status_code == 410, path
    assert http.get(scene+"/document").status_code == 200
    # The author can still save; only inference submission is disabled.
    assert http.put(scene+"/document", json={"expected_version":1, "blocks":w.blocks}).status_code == 200
    assert len(w.jobs.list(w.pid, w.sid)) == 1


def test_studio_review_is_scene_only_and_saves_teaching_links(workspace,http):
    from src.writer.compose_jobs import ComposeJobs,StudioNotesSave
    w=workspace
    route=f"/writer/projects/{w.pid}/scenes/{w.sid}/reviews"
    studio=ComposeJobs(w.projects)
    studio.save_notes(w.pid,StudioNotesSave(text="PROJECT_LEAK",expected_revision=0))
    other=w.projects.add_character(w.pid,CharacterCreate(name="GLOBAL_NAME"))
    w.projects.create_scene(w.pid,SceneBrief(title="OTHER_SCENE",outline="FUTURE_OUTLINE",target_words=700,character_ids=[other.id]))
    legacy=submit(w)
    before=w.documents.get(w.pid,w.sid)
    response=http.post(route,json={"kind":"studio","document_version":before.version})
    assert response.status_code==202,response.text
    review=response.json()
    assert review["provider"]=="frontier" and review["effort"]=="low"
    assert http.post(route,json={"kind":"studio","document_version":before.version}).json()["id"]==review["id"]
    job=w.jobs.get(w.pid,__import__("uuid").UUID(review["id"]))
    inputs=w.jobs.inputs(w.pid,job.id)
    assert set(inputs)=={"kind","protocol","scene","documents"}
    assert inputs["scene"]["characters"]==["Visitor"]
    assert inputs["documents"][0]["version"]==before.version
    calls=[]
    def fake(prompt,schema):
        calls.append(prompt)
        assert "Exact words." in prompt and "A concealed purpose." in prompt
        for hidden in ("PROJECT_LEAK","GLOBAL_NAME","OTHER_SCENE","FUTURE_OUTLINE","SECRET_PURPOSE","SECRET_CHARACTER_NOTE","SECRET_STORY_NOTE"):
            assert hidden not in prompt
        if len(calls)==1:
            assert "WHOLE_SCRIPT_PASSAGE" not in prompt
            assert set(schema["required"])==set(search_plan())
            return search_plan()
        assert "formatting pre-screen" in prompt and "WHOLE_SCRIPT_PASSAGE" in prompt
        assert "pure deletion" in prompt and "empty string" in prompt
        assert "WHOLE_CRAFT_PASSAGE" in prompt
        result=report(w,assessment=assessment())
        result["findings"][0]["evidence"][0].update(block_id="dialogue",quote="Exact words.")
        return result
    def search(kind,inputs):
        assert kind=="studio"
        assert {(s["topic"],s["collection"]) for s in inputs["searches"]}=={
            (topic,collection) for topic in search_plan() for collection in ("craft","screenplays")}
        return references()
    worker=ManualReviewWorker(w.jobs,lambda _:fake,retriever=search,studio_only=True)
    assert worker.run_once()
    saved=w.jobs.get(w.pid,job.id)
    assert saved.status=="ready" and saved.result is not None
    assert len(calls)==2 and saved.research_count==2
    assert saved.result.assessment.lessons[0].exercise
    assert saved.result.assessment.checks.model_dump()==assessment()["checks"]
    assert saved.result.findings[0].research_ids==["craft-1","screenplay-1"]
    assert w.jobs.get(w.pid,legacy.id).status=="queued"
    assert not worker.run_once()
    assert w.documents.get(w.pid,w.sid)==before
    studio.save_notes(w.pid,StudioNotesSave(text="Changed elsewhere",expected_revision=1))
    assert not w.jobs.get(w.pid,job.id).stale
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=before.version,blocks=w.blocks))
    assert w.jobs.get(w.pid,job.id).stale


def searches():
    return [dict(collection=c,query="subtext OR refusal",purpose="An evasive refusal.") for c in ("craft","screenplays")]


def search_plan():
    return {area:dict(purpose="Technique for "+area,craft_query=area+" OR example",
                      screenplay_query="folder OR desk") for area in
                      ("visual_action","dialogue","formatting","construction")}


def assessment():
    return dict(checks=dict(visual_action="The envelope shows intent.",formatting="A clear heading.",
                            dialogue="A clipped reply.",construction="The returned envelope is a turn."),
        works="Strong beat",weaknesses="Unclear intent",first_revision="Check the turn",
        lessons=[dict(finding_id="F1",craft_id="craft-1",screenplay_id="screenplay-1",
                      principle="Evasion.",example="The response delays.",exercise="Try a pause.")],evidence_gap="")


def test_studio_review_execution_gate_version_and_provider(workspace,http,monkeypatch):
    w=workspace
    route=f"/writer/projects/{w.pid}/scenes/{w.sid}/reviews"
    assert http.post(route,json={"kind":"studio","document_version":2}).status_code==409
    assert http.post(route,json={"kind":"studio","document_version":1,"provider":"local","model":"gemma3:12b"}).status_code==409
    monkeypatch.setenv("WRITER_EXECUTION_ENABLED","0")
    assert http.post(route,json={"kind":"studio","document_version":1}).status_code==503
    assert not w.jobs.list(w.pid,w.sid)

def test_studio_research_is_fresh_whole_and_deduplicated(workspace):
    w=workspace
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    inputs=w.jobs.inputs(w.pid,job.id) | {"searches":searches(),"source_research":[{"passage":"OBSOLETE"}]}
    class Engine:
        def discover(self,items,limit):
            return [(item,[dict(collection=item.collection,passage_id="same",filename="book",
                     start_line=1,end_exclusive=8,original_text="FULL "+item.collection+"\nSecond line",
                     passage_explanation="A refusal")],mode)
                    for mode in ("dual_vector","full_text") for item in items]
    refs=retrieve_review_references("studio",inputs,Engine())
    assert len(refs)==2 and len(inputs["retrieval"])==4
    prompt=review_prompt("studio",inputs | {"research":refs})
    assert "OBSOLETE" not in prompt
    assert all(r["passage"].endswith("Second line") for r in refs)
    assert "FULL craft" in prompt and "FULL screenplays" in prompt


@pytest.mark.parametrize("key,value",[("craft_id","screenplay-1"),("screenplay_id","made-up"),("finding_id","missing")])
def test_lessons_cannot_fabricate_sources_or_links(workspace,key,value):
    w=workspace
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    inputs=w.jobs.inputs(w.pid,job.id) | {"research":references()}
    raw=report(w,assessment=assessment())
    raw["assessment"]["lessons"][0][key]=value
    with pytest.raises(ValueError,match="Lesson"):
        validate_report(raw,inputs)


def cached_baseline(w):
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    running,inputs=w.jobs.claim(studio_only=True)
    inputs["searches"]=searches()
    inputs=w.jobs.attach_research(running,inputs,references())
    raw=report(w,assessment=assessment())
    return w.jobs.finish(job,result=validate_report(raw,inputs))


def test_ready_review_and_research_reuse_are_distinct(workspace):
    w=workspace
    old=cached_baseline(w)
    assert old.model=="gpt-6.3-astra"
    assert w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1)).id==old.id
    assert not w.jobs.claim(studio_only=True)
    blocks=deepcopy(w.blocks)
    blocks[2]["speeches"][0]["text"]="Exact words. Really.\n日本語 — unchanged."
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=1,blocks=blocks))
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=2))
    assert job.research_from==old.id and job.changed_block_ids==["dialogue"]
    calls=[]
    def coach(prompt,schema):
        calls.append(prompt)
        assert "INT. OFFICE" not in prompt and "Really." in prompt
        assert "WHOLE_SCRIPT_PASSAGE" in prompt and "WHOLE_CRAFT_PASSAGE" in prompt
        raw=report(w,assessment=assessment())
        raw["findings"][0]["evidence"][0].update(block_id="dialogue",quote="Really.",document_version=2)
        return raw
    worker=ManualReviewWorker(w.jobs,lambda _:coach,retriever=lambda *_:pytest.fail("repeat search"),studio_only=True)
    assert worker.run_once()
    saved=w.jobs.get(w.pid,job.id)
    assert saved.status=="ready" and len(calls)==1 and saved.context_usage["calls"]==1
    assert saved.result.assessment.checks is None
    assert w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=2)).id==job.id
    assert not worker.run_once()
    assert w.jobs.inputs(w.pid,old.id)["documents"][0]["version"]==1
    whole=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=2,options={"scope":"scene"}))
    assert whole.research_from==old.id and not whole.changed_block_ids


@pytest.mark.parametrize("settings,reuse",[
    ({"refresh":True},False),({"options":{"depth":"deep"}},False),
    ({"effort":"medium"},True),({"model":"gpt-6.2-astra"},True)])
def test_cache_respects_settings(workspace,settings,reuse):
    w=workspace
    old=cached_baseline(w)
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1,**settings))
    assert job.id!=old.id and bool(job.research_from)==reuse


@pytest.mark.parametrize("change",["cast","intent","structure","decision","different_scene","rewrite"])
def test_cache_rejects_stale_research(workspace,change):
    from src.writer.review_cache import small_edit
    w=workspace
    old=w.jobs.inputs(w.pid,cached_baseline(w).id)
    new=deepcopy(old)
    doc=new["documents"][0]
    if change=="cast": new["scene"]["characters"]=[]
    if change=="intent": new["scene"]["notes"]="New goal"
    if change=="structure": doc["blocks"].reverse()
    if change=="decision": doc["blocks"][2]["text"]+=" Never."
    if change=="different_scene": doc["scene_id"]=str(uuid4())
    if change=="rewrite": doc["blocks"][2]["text"]="VISITOR\nI have nothing left to bargain with."
    assert small_edit(old,new) is None


def test_lean_references_keep_whole_pair_and_reduce_payload(workspace):
    from src.writer.scene_coaching import fit_sources
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)
    pool=[dict(r,reference_id=f"r{i}",passage=f"{i} "+r["passage"]*70,
               explanation="DO_NOT_SEND_METADATA") for i,r in enumerate(references()*20)]
    refs=fit_sources(inputs,pool)
    assert {r["collection"] for r in refs}=={"craft","screenplays"}
    assert all(r in pool for r in refs) and len(refs)<len(pool)
    assert inputs["research_estimated_tokens"]<=6000
    assert "DO_NOT_SEND_METADATA" not in review_prompt("studio",dict(inputs,research=refs))
    assert len(fit_sources(dict(inputs,depth="standard"),pool))>len(refs)


def editable_review(w):
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    running,inputs=w.jobs.claim(studio_only=True)
    inputs=w.jobs.attach_research(running,inputs,references())
    raw=report(w,assessment=assessment())
    raw["replacements"]=[]
    for ident,block,quote,after in [
        ("F1","dialogue","Exact words.","My words."),
        ("F2","action","sets","drops"),
        ("F3","heading","DAY","NIGHT"),
        ("F4","dialogue","VISITOR","NEW NAME"),
        ("F5","heading","DAY","NIGHT\nEXTRA"),
        ("F6","exit","back.","  "),
    ]:
        note=deepcopy(raw["findings"][0])
        note["id"]=ident
        note["evidence"][0].update(block_id=block,quote=quote)
        if ident=="F1":
            raw["findings"]=[]
        raw["findings"].append(note)
        raw["replacements"].append({"finding_id":ident,"after":after})
    return w.jobs.finish(job,result=validate_report(raw,inputs))


def test_review_buttons_are_explicit_versioned_and_independently_reversible(workspace,http):
    w=workspace
    review=editable_review(w)
    assert set(review.edits)=={"F1","F2","F3"}
    route=f"/writer/projects/{w.pid}/reviews/{review.id}"
    def edit(finding,operation,version,code=200,**kwargs):
        response=http.post(route+"/edits",json=dict(finding_id=finding,operation=operation,expected_version=version,**kwargs))
        assert response.status_code==code,response.text
        return response.json()
    saved_blocks=w.documents.get(w.pid,w.sid).model_dump(mode="json")["blocks"]
    original=deepcopy(saved_blocks)
    assert w.documents.get(w.pid,w.sid).version==1
    edit("F1","undo",1,409)
    edit("F4","update",1,409)
    edit("F1","update",1,422,after="client cannot supply words")
    result=edit("F1","update",1)
    assert result["version"]==2
    wanted=deepcopy(original)
    wanted[2]["speeches"][0]["text"]="  My words.\n日本語 — unchanged.\r\n  "
    assert result["blocks"]==wanted
    assert http.get(route).json()["edits"]["F1"]["applied"]
    edit("F1","update",2,409)
    edit("F2","update",1,409)
    edit("F2","update",2)
    edit("F3","update",3)
    original[0]["text"]="INT. OFFICE - NIGHT"
    original[1]["text"]=original[1]["text"].replace("sets","drops")
    assert edit("F1","undo",4)["blocks"]==original
    assert not http.get(route).json()["edits"]["F1"]["applied"]
    edit("F1","undo",5,409)
    edit("F3","undo",5)
    assert edit("F2","undo",6)["blocks"]==saved_blocks
    assert w.documents.version(w.pid,w.sid,1).screenplay==w.documents.get(w.pid,w.sid).screenplay
    assert len(w.jobs.list(w.pid,w.sid))==1


def test_changed_lines_protected_on_update_and_undo(workspace,http):
    w=workspace
    job=editable_review(w)
    route=f"/writer/projects/{w.pid}/reviews/{job.id}/edits"
    request={"finding_id":"F1","operation":"update","expected_version":1}
    assert http.post(route,json=request).status_code==200
    modified=deepcopy(w.blocks)
    modified[2]["speeches"][0]["text"]="My newer dialogue."
    modified[1]["text"]="The visitor waits."
    saved=w.documents.save(w.pid,w.sid,DocumentSave(expected_version=2,blocks=modified))
    assert http.post(route,json=request|{"operation":"undo","expected_version":3}).status_code==409
    assert http.post(route,json=request|{"finding_id":"F2","expected_version":3}).status_code==409
    assert w.documents.get(w.pid,w.sid)==saved


def test_ambiguous_or_out_of_scope_quote_has_no_update_button(workspace):
    from src.writer.manual_reviews import CoachingReport, verified_edits
    w=workspace
    raw=report(w,assessment=assessment(),replacements=[{"finding_id":"F1","after":"offers"}])
    raw["findings"][0]["evidence"][0]["quote"]="slides"
    coaching=CoachingReport.model_validate(raw)
    doc=w.documents.get(w.pid,w.sid)
    assert verified_edits(coaching,doc,["dialogue"])=={}
    assert verified_edits(coaching,doc,["exit"])["F1"].after=="The owner offers the envelope back."
    doc.blocks[-1].text="She slides it over. He slides it back."
    assert verified_edits(coaching,doc,[])=={}


def test_scene_checks_required_only_for_new_whole_reviews(workspace):
    from src.writer.manual_reviews import coaching_contract, director_review_schema
    from src.writer.review_cache import small_edit
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)
    raw=report(w,assessment=assessment())
    del raw["assessment"]["checks"]
    legacy=inputs|{"protocol":"scene-coaching-v3"}
    assert validate_report(raw,legacy).assessment.checks is None
    assert small_edit(legacy,inputs) is None
    with pytest.raises(ValueError,match="checks"):
        validate_report(raw,inputs)
    schema=director_review_schema(coaching_contract(inputs))
    assert set(schema["$defs"]["SceneChecks"]["required"])==set(search_plan())
    assert "checks" in schema["$defs"]["WholeAssessment"]["required"]
    assert validate_report(raw,inputs|{"changed_block_ids":["exit"]}).assessment.checks is None
    prompt=review_prompt("studio",inputs)
    for term in ("Show, don't tell","scene headings","pronouns","first-use capitals","camera direction",
                 "subtext","physical continuity","deliberately quiet"):
        assert term in prompt
    assert "dialogue above all" not in prompt


def test_silent_scene_research_omits_blank_cues(workspace):
    from src.writer.scene_coaching import plan_searches
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)
    block=inputs["documents"][0]["blocks"][2]
    block.update(complete=False,has_speech=False,text="VISITOR\n******\nINSERT DIALOGUE HERE\n******")
    def planner(prompt,schema):
        assert "dialogue" not in schema["properties"]
        return {k:v for k,v in search_plan().items() if k!="dialogue"}
    result=plan_searches(planner,inputs)
    assert len(result)==6
    assert len({s["purpose"] for s in result})==3
    assert all(s["topic"]!="dialogue" for s in result)


def test_retrieval_distributes_first_hits_across_topics_before_repeats(workspace):
    from src.writer.scene_coaching import plan_searches,coaching_references
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)
    inputs["searches"]=plan_searches(lambda *_:search_plan(),inputs)
    class Engine:
        def discover(self,items,limit):
            assert len(items)==8
            for mode in ("dual_vector","full_text"):
                for item in items:
                    key=item.collection+" "+item.purpose
                    rows=[dict(passage_id=key+str(n),filename="file",start_line=1,end_exclusive=9,
                               original_text=key+str(n),passage_explanation="explanation") for n in range(3)]
                    yield item,rows,mode
    refs=coaching_references(inputs,Engine())
    assert len(inputs["retrieval"])==16
    assert len(refs)==len({r["passage_id"] for r in refs})==24
    assert {(r["topic"],r["collection"]) for r in refs[:8]}=={
        (topic,c) for topic in search_plan() for c in ("craft","screenplays")}


def test_misdirected_quotes_recover_without_moving_secondary_edit_targets(workspace):
    w=workspace
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    inputs=w.jobs.inputs(w.pid,job.id)|{"research":references()}
    raw=report(w,assessment=assessment(),replacements=[{"finding_id":"F1","after":"The owner returns it."}])
    evidence=raw["findings"][0]["evidence"]
    evidence[0]["block_id"]="nonexistent"
    evidence.append(evidence[0]|{"block_id":"heading","quote":"Exact words."})
    saved=validate_report(raw,inputs)
    assert [e.block_id for e in saved.findings[0].evidence]==["exit","dialogue"]
    from src.writer.manual_reviews import verified_edits
    edits=verified_edits(saved,w.documents.get(w.pid,w.sid),[])
    assert edits["F1"].block_id=="exit"
    assert edits["F1"].before==w.blocks[-1]["text"]


@pytest.mark.parametrize("quote",["envelope","Invented sentence.","    "])
def test_unverifiable_note_cannot_discard_other_notes_or_redirect_edits(workspace,quote):
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)
    raw=report(w,assessment=assessment(),replacements=[{"finding_id":"F1","after":"Replacement"}])
    first=raw["findings"][0]
    raw["findings"].append(deepcopy(first)|{"id":"F2"})
    first["evidence"].insert(0,first["evidence"][0]|{"block_id":"missing","quote":quote})
    result=validate_report(raw,inputs)
    assert [n.id for n in result.findings]==["F2"]
    assert not result.replacements and not result.assessment.lessons
    assert result.assessment.evidence_gap and result.scope_limits


@pytest.mark.parametrize("field,value",[("scene_id",str(uuid4())),("document_version",2)])
def test_studio_quote_cannot_cross_scene_or_version(workspace,field,value):
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)
    raw=report(w,assessment=assessment())
    raw["findings"][0]["evidence"][0][field]=value
    with pytest.raises(ValueError,match="scene or version"):
        validate_report(raw,inputs)


def test_focus_never_reanchors_outside_supplied_excerpt(workspace):
    w=workspace
    inputs=w.jobs.inputs(w.pid,cached_baseline(w).id)|{"changed_block_ids":["dialogue"]}
    raw=report(w,assessment=assessment())
    raw["findings"][0]["evidence"][0].update(block_id="dialogue",quote="INT. OFFICE - DAY")
    result=validate_report(raw,inputs)
    assert not result.findings and result.scope_limits


def test_cache_recovery_requires_exact_input_and_failed_status(workspace,tmp_path):
    from scripts.recover_scene_review import recover
    from src.classification.frontier import call_identity
    from src.writer.manual_reviews import coaching_contract,director_review_schema
    w=workspace
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    running,inputs=w.jobs.claim(studio_only=True)
    inputs=w.jobs.attach_research(running,inputs,references())
    w.jobs.finish(running,error="Review failed")
    doc=w.documents.get(w.pid,w.sid)
    root=tmp_path/"writer-reviews"
    folder=root/str(job.id)/"calls"
    wrong=folder/"other"
    wrong.mkdir(parents=True)
    raw=report(w,assessment=assessment())
    raw["findings"][0]["evidence"][0]["block_id"]="heading"
    (wrong/"completed.json").write_text(json.dumps({"answer":raw}))
    with pytest.raises(FileNotFoundError):
        recover(w.jobs,w.pid,job.id,root)
    assert w.jobs.get(w.pid,job.id).status=="failed"
    key=call_identity(job.model,job.effort,review_prompt("studio",inputs),
                      director_review_schema(coaching_contract(inputs)))
    wrong.rename(folder/key)
    saved=recover(w.jobs,w.pid,job.id,root)
    assert saved.status=="ready" and saved.error is None and saved.context_usage["recovered"]
    assert saved.result.findings[0].evidence[0].block_id=="exit"
    assert w.jobs.inputs(w.pid,job.id)==inputs and w.documents.get(w.pid,w.sid)==doc
    with pytest.raises(WorkspaceConflict):
        recover(w.jobs,w.pid,job.id,root)


def test_worker_reports_safe_validation_reason_without_disclosing_writing(workspace):
    w=workspace
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    raw=report(w,assessment=assessment())
    raw["findings"][0]["evidence"][0]["document_version"]=9
    calls=iter([search_plan(),raw])
    worker=ManualReviewWorker(w.jobs,lambda _:lambda *_:next(calls),retriever=lambda *_:references(),studio_only=True)
    assert worker.run_once()
    saved=w.jobs.get(w.pid,job.id)
    assert saved.status=="failed" and "different scene or version" in saved.error
    assert "envelope" not in saved.error and "ValueError" not in saved.error
    assert saved.context_usage["calls"]==2


def cut_review(w,block_id,quote,*,second=None,advice=None):
    doc=w.documents.get(w.pid,w.sid)
    w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=doc.version))
    running,inputs=w.jobs.claim(studio_only=True)
    inputs=w.jobs.attach_research(running,inputs,references())
    raw=report(w,assessment=assessment())
    note=raw["findings"][0]
    note["evidence"][0].update(block_id=block_id,quote=quote,document_version=doc.version)
    if second:
        note["evidence"].append(note["evidence"][0]|{"quote":second})
    if advice:
        note["suggested_next_step"]=advice
    else:
        raw["replacements"]=[{"finding_id":"F1","after":""}]
    saved=w.jobs.finish(running,result=validate_report(raw,inputs))
    return f"/writer/projects/{w.pid}/reviews/{saved.id}"


def apply_cut(http,route,version,operation="update",code=200):
    result=http.post(route+"/edits",json={"finding_id":"F1","operation":operation,"expected_version":version})
    assert result.status_code==code,result.text
    return result.json()


@pytest.mark.parametrize("block_id,index", [("dialogue",2),("exit",3)])
def test_whole_speech_or_action_cut_has_no_orphan_cue_and_undo_preserves_other_edits(workspace,http,block_id,index):
    w=workspace
    original=w.documents.get(w.pid,w.sid).model_dump(mode="json")["blocks"]
    block=original[index]
    quote=block["speeches"][0]["text"] if block_id=="dialogue" else block["text"]
    route=cut_review(w,block_id,quote)
    preview=http.get(route).json()["edits"]["F1"]
    assert preview["cut"]==quote and preview["after"]==""
    assert w.documents.get(w.pid,w.sid).version==1
    removed=apply_cut(http,route,1)
    assert removed["blocks"]==original[:index]+original[index+1:]
    if block_id=="dialogue":
        assert "VISITOR" not in removed["screenplay"] and "INSERT DIALOGUE" not in removed["screenplay"]
    assert http.get(route).json()["edits"]["F1"]["applied"]
    removed["blocks"][0]["text"]=original[0]["text"]="INT. OFFICE - NIGHT"
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=2,blocks=removed["blocks"]))
    assert apply_cut(http,route,3,"undo")["blocks"]==original
    assert not http.get(route).json()["edits"]["F1"]["applied"]


def test_one_speaker_cut_preserves_other_speakers_and_restores_exact_position(workspace,http):
    w=workspace
    speeches=w.blocks[2]["speeches"]
    speeches.append(dict(id="reply",character="Owner",text="Come back tomorrow.",parenthetical=""))
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=1,blocks=w.blocks))
    route=cut_review(w,"dialogue",speeches[0]["text"])
    assert apply_cut(http,route,2)["blocks"][2]["speeches"]==speeches[1:]
    assert apply_cut(http,route,3,"undo")["blocks"][2]["speeches"]==speeches


def test_undo_never_overwrites_a_replaced_block_or_guesses_a_new_gap(workspace,http):
    w=workspace
    route=cut_review(w,"action",w.blocks[1]["text"])
    blocks=apply_cut(http,route,1)["blocks"]
    blocks.insert(1,dict(type="action",id="different",text="The visitor sits."))
    changed=w.documents.save(w.pid,w.sid,DocumentSave(expected_version=2,blocks=blocks))
    apply_cut(http,route,3,"undo",409)
    assert w.documents.get(w.pid,w.sid)==changed


def test_sentence_cut_and_undo_preserve_exact_spacing(workspace,http):
    w=workspace
    body="Wait.  I have already explained that.  Please."
    w.blocks[2]["speeches"][0]["text"]=body
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=1,blocks=w.blocks))
    route=cut_review(w,"dialogue","I have already explained that.")
    assert http.get(route).json()["edits"]["F1"]["after"]=="Wait.  Please."
    assert apply_cut(http,route,2)["blocks"][2]["speeches"][0]["text"]=="Wait.  Please."
    assert apply_cut(http,route,3,"undo")["blocks"][2]["speeches"][0]["text"]==body


def test_saved_cut_advice_gets_local_preview_and_does_not_start_another_review(workspace,http):
    w=workspace
    body="Wait here.  I know these records, every single one. I can recite them by heart."
    w.blocks[2]["speeches"][0]["text"]=body
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=1,blocks=w.blocks))
    route=cut_review(w,"dialogue","I know these records",second="recite them by heart.",advice="Cut the explanation.")
    # Historical reports did not store a replacement for this type of note.
    with w.projects._connect() as db:
        db.execute("UPDATE writer_manual_reviews SET record_json=json_remove(record_json,'$.edits')")
    preview=http.get(route).json()["edits"]["F1"]
    assert preview["from_quotes"] and preview["after"]=="Wait here." and preview["cut"]==body[12:]
    assert apply_cut(http,route,2)["blocks"][2]["speeches"][0]["text"]=="Wait here."
    assert apply_cut(http,route,3,"undo")["blocks"][2]["speeches"][0]["text"]==body
    assert len(w.jobs.list(w.pid,w.sid))==1


def test_no_cut_inferred_from_ambiguous_fragments_or_ordinary_advice(workspace,http):
    w=workspace
    route=cut_review(w,"action","sets a sealed",advice="Cut the description.")
    assert not http.get(route).json()["edits"]
    apply_cut(http,route,1,code=409)


def exchange_lines():
    return [{"character":"Visitor","text":"Did you open it?"},
            {"character":"","text":"The owner turns the envelope over."},
            {"character":"Visitor","text":"Look at the seal."}]


def test_review_proposes_structured_passage_with_no_extra_call(workspace,http):
    w=workspace
    original=w.documents.get(w.pid,w.sid)
    job=w.jobs.submit(w.pid,w.sid,ReviewSubmission(kind="studio",document_version=1))
    calls=[]
    def front(prompt,schema):
        calls.append(prompt)
        if len(calls)==1:
            return search_plan()
        assert "passages" in schema["required"] and "construction" in prompt
        raw=report(w,assessment=assessment(),passages=[dict(finding_id="F1",lines=exchange_lines())])
        raw["findings"][0]["evidence"][0].update(block_id="dialogue",quote="Exact words.")
        return raw
    worker=ManualReviewWorker(w.jobs,lambda _:front,retriever=lambda *_:references(),studio_only=True)
    assert worker.run_once() and len(calls)==2
    route=f"/writer/projects/{w.pid}/reviews/{job.id}"
    preview=http.get(route).json()["edits"]["F1"]
    assert preview["before"]==original.screenplay.split("\n\n")[2]
    assert preview["after"]=="VISITOR\nDid you open it?\n\nThe owner turns the envelope over.\n\nVISITOR\nLook at the seal."
    assert w.documents.get(w.pid,w.sid)==original
    updated=apply_cut(http,route,1)["blocks"]
    assert [b["type"] for b in updated[2:5]]==["dialogue_area","action","dialogue_area"]
    assert updated[2]["speeches"][0]["text"]=="Did you open it?"
    assert http.get(route).json()["edits"]["F1"]["applied"]
    updated[-1]["text"]="A later edit."
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=2,blocks=updated))
    restored=apply_cut(http,route,3,"undo")["blocks"]
    assert restored[:-1]==original.model_dump(mode="json")["blocks"][:-1]
    assert restored[-1]["text"]=="A later edit."
    assert len(calls)==2


def test_saved_advice_can_request_one_cached_preview_without_overwriting_new_work(workspace,http,monkeypatch):
    from src.writer import review_worker
    w=workspace
    saved=cached_baseline(w)
    blocks=deepcopy(w.blocks)
    blocks[1]["text"]="An unrelated revision."
    original=w.documents.save(w.pid,w.sid,DocumentSave(expected_version=1,blocks=blocks))
    calls=[]
    def front(prompt,schema):
        calls.append(prompt)
        assert "The owner slides" in prompt and "SECRET_STORY_NOTE" not in prompt
        assert "SECRET_CHARACTER_NOTE" not in prompt and "SECRET_PURPOSE" not in prompt
        return {"lines":exchange_lines()}
    monkeypatch.setattr(review_worker,"replacement_provider",lambda *_:front)
    route=f"/writer/projects/{w.pid}/reviews/{saved.id}"
    url=route+"/suggestions/F1"
    for _ in range(2):
        result=http.post(url)
        assert result.status_code==200,result.text
        assert "Look at the seal." in result.json()["edits"]["F1"]["after"]
    assert len(calls)==1 and w.documents.get(w.pid,w.sid)==original
    updated=apply_cut(http,route,2)["blocks"]
    updated[-2]["text"]="A newer action."
    manual=w.documents.save(w.pid,w.sid,DocumentSave(expected_version=3,blocks=updated))
    apply_cut(http,route,4,"undo",409)
    assert w.documents.get(w.pid,w.sid)==manual


def test_stale_or_unknown_suggestion_never_calls_chatgpt(workspace,http,monkeypatch):
    from src.writer import review_worker
    w=workspace
    old=cached_baseline(w)
    monkeypatch.setattr(review_worker,"replacement_provider",lambda *_:pytest.fail("unexpected call"))
    blocks=deepcopy(w.blocks)
    blocks[-1]["text"]="Rewritten since review."
    w.documents.save(w.pid,w.sid,DocumentSave(expected_version=1,blocks=blocks))
    route=f"/writer/projects/{w.pid}/reviews/{old.id}/suggestions/"
    for ident in ("F1","missing"):
        assert http.post(route+ident).status_code==409


def test_proposed_passage_rejects_invented_speaker(workspace,http,monkeypatch):
    from src.writer import review_worker
    w=workspace
    saved=cached_baseline(w)
    monkeypatch.setattr(review_worker,"replacement_provider",
        lambda *_:lambda *_:{"lines":[{"character":"Stranger","text":"Wait."}]})
    route=f"/writer/projects/{w.pid}/reviews/{saved.id}"
    assert http.post(route+"/suggestions/F1").status_code==409
    assert not http.get(route).json()["edits"]
    assert w.documents.get(w.pid,w.sid).version==1
