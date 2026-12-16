"""Legacy assessment archives remain readable; their public execution routes are retired."""
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from src.writer.api import get_project_store
from src.writer.assessments import AssessmentStore
from src.writer.worker import WriterWorker
from src.writer.store import ProjectStore
from src.writer.schemas import NoteCreate
from src.classification.budget import BudgetPause


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from main import app
    store = ProjectStore(tmp_path / "writer.sqlite3")
    app.dependency_overrides[get_project_store] = lambda: store
    try:
        with TestClient(app) as client:
            project = client.post("/writer/projects", json={"title":"Gallery opening"}).json()
            path = "/writer/projects/" + project["id"]
            scene = client.post(path + "/scenes", json={
                "title":"A missing frame","outline":"An exhibitor needs a spare picture frame before the gallery opens.",
                "target_words":500,"goal":"Prepare the exhibition","conflict":"The first frame is the wrong size",
                "audience_knowledge":"A spare frame has not yet been found","character_knowledge":"Exhibitor knows the storage room has frames"
            }).json()
            yield client, store, path + "/scenes/" + scene["id"], project["id"], scene
    finally:
        app.dependency_overrides.pop(get_project_store, None)


def screening_pass(prompt, schema):
    assert "Exhibitor knows the storage room has frames" in prompt
    return {"passed":True,"notes":"Sufficient creative direction.","revisions":[]}


def questions(prompt, schema):
    assert "Exhibitor knows the storage room has frames" in prompt
    return {"status":"clarification_required","assignment":None,"questions":[
        {"id":"q1","question":"Is the curator in a hurry?","reason":"Controls tone","delegatable":True}]}


def ready(scene):
    return {"status":"ready","questions":[],"assignment":{
        "scene_id":scene["id"],"target_words":500,"setting_and_time":"Gallery",
        "dramatic_purpose":"Preparation","conflict":"Wrong frame size","required_outcome":"The exhibit is ready",
        "beats":[{"event":"A spare frame arrives","dramatic_function":"Setup","emotional_shift":"Relief","information_change":"An alternative is available"}],
        "characters":[],"audience":{key:"Show the preparation in order" for key in (
            "prior_knowledge","beliefs_and_suspicions","revelations","withheld_information","revelation_timing","emotional_progression")},
        "tone_and_atmosphere":"Restrained","pacing_and_transitions":"Measured","dialogue_direction":"Natural",
        "continuity_constraints":[],"mandatory_elements":[],"prohibited_deviations":["Skip the preparation"],
        "delegated_decisions":[],"research_objectives":[
            {"collection":"craft","objective":"Subtext","reason":"Time pressure"},
            {"collection":"screenplays","objective":"Workplace dialogue","reason":"Naturalism"}],
        "acceptance_criteria":["Preserve the preparation sequence"]}}


def archived_assessment(store, pid, scene):
    """Seed a historical assessment directly, without reviving its public workflow."""
    return AssessmentStore(store).submit(UUID(pid), UUID(scene["id"])).model_dump(mode="json")


def archived_writing(store, pid, scene, options=None, **annotation):
    """Create old-format data for archive/storage regression tests only."""
    from src.writer.scene_writing import WritingOptions
    from src.writer.writing_jobs import WritingJobs
    return WritingJobs(store).submit(UUID(pid), UUID(scene["id"]),
        WritingOptions.model_validate(options or {}), **annotation).model_dump(mode="json")


@pytest.mark.parametrize("suffix,body", [
    ("/assessment", {}),
    ("/assessment/answers", {"assessment_id": str(uuid4()), "round_number": 0,
        "answers": [{"question_id": "old", "answer": "An old answer", "delegate": False}]}),
    ("/research/job", {}),
    ("/writing", {"local_model": "gemma4:12b", "writer_provider": "frontier",
        "writer_model": "gpt-6.2-astra", "evidence_mode": "prepared"}),
])
def test_retired_generation_routes_cannot_queue_legacy_work(setup, suffix, body):
    client, store, url, pid, scene = setup
    listings = ("/writer/projects/assessments", "/writer/projects/research-jobs", "/writer/projects/writing-jobs")
    before = [client.get(path).json() for path in listings]
    response = client.post(url + suffix, json=body)
    assert response.status_code == 410
    assert [client.get(path).json() for path in listings] == before == [[], [], []]


def test_prescreen_schema_and_lowest_reasoning():
    from pydantic import ValidationError
    from src.writer.prescreen import PrescreenResult, lowest_screening_effort
    with pytest.raises(ValidationError):
        PrescreenResult.model_validate({"passed":False,"notes":"Missing","revisions":[]})
    with pytest.raises(ValidationError):
        PrescreenResult.model_validate({"passed":True,"notes":"OK","revisions":[{"field":"outline","instruction":"Edit"}]})
    with pytest.raises(ValidationError):
        PrescreenResult.model_validate({"passed":False,"notes":"Missing","revisions":[{"field":"random","instruction":"Edit"}]})
    assert lowest_screening_effort([{"model":"a","efforts":["high","low","minimal"]}],"a") == "minimal"
    assert lowest_screening_effort([{"model":"a","efforts":["high","low"]}],"a") == "low"
    with pytest.raises(RuntimeError):
        lowest_screening_effort([{"model":"a","efforts":["high"]}],"a")


def test_global_writer_job_list_tracks_prescreen_and_assignment(setup):
    client, store, url, pid, scene = setup
    path = url + "/assessment"
    listing = "/writer/projects/assessments"
    assert client.get(listing).json() == []
    queued = archived_assessment(store, pid, scene)
    jobs = client.get(listing).json()
    assert len(jobs) == 1
    assert jobs[0]["id"] == queued["id"]
    assert jobs[0]["project_title"] == "Gallery opening"
    assert jobs[0]["scene_title"] == "A missing frame"
    assert jobs[0]["phase"] == "prescreen"
    assert jobs[0]["status"] == "queued"
    assert jobs[0]["screening_passed"] is None
    assert "response" not in jobs[0] and "context_json" not in jobs[0]
    worker = WriterWorker(AssessmentStore(store),lambda r:screening_pass if r.phase.value == "prescreen" else lambda p,s:ready(scene))
    assert worker.run_once()
    jobs = client.get(listing).json()
    assert jobs[0]["phase"] == "assignment"
    assert jobs[0]["screening_passed"] is True
    assert worker.run_once()
    assert client.get(listing).json()[0]["status"] == "ready"
    from uuid import UUID
    store.add_user_note(UUID(pid), NoteCreate(scope="project", text="Timeline changed"))
    assert client.get(listing).json()[0]["status"] == "stale"


def test_prescreen_prompt_preserves_scene_specific_age():
    from src.writer.prescreen import PRESCREEN_PROMPT
    assert "flashbacks" in PRESCREEN_PROMPT
    assert "Do not instruct the author to replace a scene-specific age" in PRESCREEN_PROMPT


def test_approved_scene_survives_reload_and_identical_save(setup):
    from src.writer.schemas import SceneBrief
    client, store, url, pid, scene = setup
    path = url + "/assessment"
    note = client.post("/writer/projects/" + pid + "/notes",
                       json={"scope":"project","text":"Same note"}).json()
    queued = archived_assessment(store, pid, scene)
    calls = []
    def provider(record):
        calls.append(record.phase.value)
        return screening_pass if record.phase.value == "prescreen" else lambda p,s:ready(scene)
    worker = WriterWorker(AssessmentStore(store), provider)
    assert worker.run_once()
    assert worker.run_once()
    # Saving identical values updates metadata but not the creative inputs.
    brief = SceneBrief.model_validate({key:scene[key] for key in SceneBrief.model_fields})
    assert client.put(url,json=brief.model_dump(mode="json")).status_code == 200
    assert client.patch("/writer/projects/" + pid + "/notes/" + note["id"],
                        json={"text":"Same note"}).status_code == 200
    from uuid import UUID
    reopened = AssessmentStore(ProjectStore(store.database)).latest(UUID(pid),UUID(scene["id"]))
    assert reopened.status.value == "ready"
    assert str(reopened.id) == queued["id"]
    assert client.get(path).json()["status"] == "ready"
    assert archived_assessment(store, pid, scene)["id"] == queued["id"]
    assert not worker.run_once()
    assert calls == ["prescreen","assignment"]


@pytest.mark.parametrize("complete", [True, False])
def test_recover_previously_invalidated_approval_without_rescreen(setup, complete):
    from src.writer.assessments import AssessmentStatus
    from src.writer.schemas import SceneBrief
    from uuid import UUID
    client, store, url, pid, scene = setup
    path = url + "/assessment"
    queued = archived_assessment(store, pid, scene)
    calls = []
    def provider(record):
        calls.append(record.phase.value)
        return screening_pass if record.phase.value == "prescreen" else lambda p,s:ready(scene)
    assessments = AssessmentStore(store)
    worker = WriterWorker(assessments,provider)
    assert worker.run_once()
    if complete:
        assert worker.run_once()
    record = assessments.latest(UUID(pid),UUID(scene["id"]))
    # Reproduce an older release invalidating the approval using timestamps.
    record.context_fingerprint = "old-timestamp-based-fingerprint"
    record.status = AssessmentStatus.STALE
    record.error = "Scene or project context changed."
    with store._connect() as db:
        assessments._write(db,record)
    brief = SceneBrief.model_validate({key:scene[key] for key in SceneBrief.model_fields})
    assert client.put(url,json=brief.model_dump(mode="json")).status_code == 200
    result = client.get(path).json()
    assert result["id"] == queued["id"]
    assert result["prescreen_result"]["passed"]
    assert result["status"] == ("ready" if complete else "paused")
    assert archived_assessment(store, pid, scene)["id"] == queued["id"]
    if not complete:
        assert worker.run_once()
    assert client.get(path).json()["status"] == "ready"
    assert not worker.run_once()
    assert calls == ["prescreen","assignment"]


def test_old_approval_not_recovered_after_real_content_change(setup):
    from src.writer.assessments import AssessmentStatus
    from uuid import UUID
    client, store, url, pid, scene = setup
    path = url + "/assessment"
    archived_assessment(store, pid, scene)
    assessments = AssessmentStore(store)
    assert WriterWorker(assessments,lambda _:screening_pass).run_once()
    record = assessments.latest(UUID(pid),UUID(scene["id"]))
    record.status = AssessmentStatus.STALE
    record.context_fingerprint = "old-fingerprint"
    with store._connect() as db:
        assessments._write(db,record)
    store.add_user_note(UUID(pid),NoteCreate(scope="project",text="Material new information"))
    assert client.get(path).json()["status"] == "stale"


def test_saved_research_endpoint_requires_current_assignment(setup):
    from pathlib import Path
    from src.writer.research import ResearchReport
    from src.writer.schemas import NoteCreate
    from uuid import UUID
    client,store,url,pid,scene=setup
    assert client.get(url+"/research").json() is None
    queued=archived_assessment(store, pid, scene)
    worker=WriterWorker(AssessmentStore(store),lambda r:screening_pass if r.phase.value=="prescreen" else lambda p,s:ready(scene))
    assert worker.run_once()
    assert worker.run_once()
    record=client.get(url+"/assessment").json()
    assert client.get(url+"/research").json() is None
    plan={"queries":[{"collection":c,"mode":m,"query":m+" query","reason":"Test"} for c in ("craft","screenplays") for m in ("passage","explanation")]}
    report=ResearchReport.model_validate(dict(assessment_id=queued["id"],
        context_fingerprint=record["context_fingerprint"],model="test",plan=plan,
        candidates=[],offered_candidate_ids=[],decision={"selections":[{"candidate_id":"test","application":"Test"}],"gaps":[]},
        selected_words=0))
    folder=store.database.parent/"writer-assessments"/queued["id"]
    folder.mkdir(parents=True)
    (folder/"gemma-research-report.json").write_text(report.model_dump_json())
    assert client.get(url+"/research").json()["model"]=="test"
    store.add_user_note(UUID(pid),NoteCreate(scope="project",text="Changed creative context"))
    assert client.get(url+"/research").json() is None
