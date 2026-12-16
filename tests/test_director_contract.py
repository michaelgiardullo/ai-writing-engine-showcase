"""Director contract tests: deterministic fixtures, never real inference."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.writer.director import (
    ClarificationRound, DirectorContext, DirectorResponse, assess,
)
from src.writer.schemas import CharacterCreate, NoteCreate, ProjectCreate, SceneBrief
from src.writer.store import ProjectStore


@pytest.fixture
def context(tmp_path):
    store = ProjectStore(tmp_path / "writer.sqlite3")
    project = store.create_project(ProjectCreate(title="Example"))
    character = store.add_character(project.id, CharacterCreate(name="Scientist"))
    store.add_user_note(project.id, NoteCreate(scope="project", text="An invented scientific discovery."))
    scene = store.create_scene(project.id, SceneBrief(
        title="Celebration", outline="A team gathers and disagrees.",
        target_words=2000, goal="Establish division", conflict="Disagreement",
        character_ids=[character.id], character_knowledge="Scientist knows the truth.",
        audience_knowledge="Viewers do not know the truth.",
    ))
    return DirectorContext.from_workspace(store.workspace(project.id), scene.id)


def question():
    return {"id":"q1", "question":"What does the team learn?", "reason":"Controls the reveal.", "delegatable":True}


def ready(context):
    return {
        "status":"ready", "questions":[], "assignment":{
            "scene_id":str(context.scene.id), "target_words":2000,
            "setting_and_time":"Lab at night", "dramatic_purpose":"Establish division",
            "conflict":"Disagreement", "required_outcome":"Distrust",
            "beats":[{"event":"Team gathers","dramatic_function":"Setup",
                      "emotional_shift":"Comfort to unease","information_change":"None"}],
            "characters":[{
                "character_id":str(context.scene.character_ids[0]),
                **{key:"Explicit direction" for key in (
                    "objective","motivation","knowledge_at_start","beliefs_and_suspicions",
                    "unknown_or_withheld","deliberately_concealed","discoveries",
                    "emotional_progression","tactics_and_behavior","dialogue_voice_and_subtext")}
            }],
            "audience":{key:"Explicit direction" for key in (
                "prior_knowledge","beliefs_and_suspicions","revelations","withheld_information",
                "revelation_timing","emotional_progression")},
            "tone_and_atmosphere":"Unease", "pacing_and_transitions":"Gradual",
            "dialogue_direction":"Natural", "continuity_constraints":[],
            "mandatory_elements":[], "prohibited_deviations":["Reveal secret"],
            "delegated_decisions":[], "research_objectives":[
                {"collection":"craft","objective":"Subtext","reason":"Conflict"},
                {"collection":"screenplays","objective":"Ensemble dialogue","reason":"Voices"}],
            "acceptance_criteria":["Secret stays hidden"]
        }
    }


def test_assessment_clarifies_and_reuses_answers(context):
    def first(prompt, schema):
        assert "Scientist knows the truth" in prompt
        assert "Viewers do not know the truth" in prompt
        assert "status" in schema["properties"]
        return {"status":"clarification_required","questions":[question()],"assignment":None}
    response = assess(first, context, [])
    assert response.assignment is None
    round_ = ClarificationRound(questions=response.questions, answers=[
        {"question_id":"q1","answer":"Only a small clue.","delegate":False}
    ])
    def second(prompt, schema):
        assert "Only a small clue." in prompt
        return ready(context)
    assert assess(second, context, [round_]).assignment.scene_id == context.scene.id


def test_ready_requires_complete_assignment(context):
    for invalid in [
        {"status":"ready","questions":[],"assignment":None},
        {"status":"clarification_required","questions":[],"assignment":None},
        {"status":"clarification_required","questions":[question(),question()],"assignment":None},
        ready(context) | {"questions":[question()]},
    ]:
        with pytest.raises(ValidationError):
            DirectorResponse.model_validate(invalid)


def test_assignment_must_match_identity_cast_and_length(context):
    for key,value in [("scene_id",str(uuid4())),("target_words",3000),("characters",[])]:
        invalid = ready(context)
        invalid["assignment"][key] = value
        with pytest.raises(ValueError):
            DirectorResponse.model_validate(invalid).validate_for(context)


def test_invalid_clarification_answers():
    for answer in [
        {"question_id":"q2","answer":"Unrelated","delegate":False},
        {"question_id":"q1","answer":"","delegate":False},
        {"question_id":"q1","answer":"Both","delegate":True},
    ]:
        with pytest.raises(ValidationError):
            ClarificationRound(questions=[question()],answers=[answer])
    with pytest.raises(ValidationError):
        ClarificationRound(questions=[question() | {"delegatable":False}],answers=[
            {"question_id":"q1","answer":"","delegate":True}])
    assert ClarificationRound(questions=[question()],answers=[
        {"question_id":"q1","answer":"","delegate":True}]).answers[0].delegate


def test_context_fingerprint_changes_for_scene_or_notes(context):
    other = context.model_copy(deep=True)
    assert other.fingerprint() == context.fingerprint()
    other.scene.audience_knowledge = "Viewers know."
    assert other.fingerprint() != context.fingerprint()
    other = context.model_copy(deep=True)
    other.notes[0].text = "Changed note."
    assert other.fingerprint() != context.fingerprint()


def test_complete_outline_other_saved_scenes_and_author_continuity_reach_director(tmp_path):
    from src.writer.documents import DocumentSave, DocumentStore
    store = ProjectStore(tmp_path / "writer.sqlite3")
    project = store.create_project(ProjectCreate(title="Full story"))
    scenes = [store.create_scene(project.id, SceneBrief(title=title, outline="Detailed " + title,
        goal="Advance the story", conflict="Competing objectives", target_words=800))
        for title in ("Opening", "Current", "Ending")]
    previous, current, future = scenes
    author = store.add_user_note(project.id, NoteCreate(scope="continuity", text="The author plans a delayed revelation."))
    earlier = store.add_gemma_note(project.id, NoteCreate(scope="continuity", text="An earlier observed action."), previous.id)
    later = store.add_gemma_note(project.id, NoteCreate(scope="continuity", text="A later observed action."), future.id)
    documents = DocumentStore(store)
    complete_text = "A precise earlier action. " * 1000
    documents.save(project.id, previous.id, DocumentSave(expected_version=0, blocks=[
        {"id": "earlier-action", "type": "action", "text": complete_text}]))
    documents.save(project.id, future.id, DocumentSave(expected_version=0, blocks=[
        {"id": "later-action", "type": "action", "text": "An ending already drafted."}]))
    before = DirectorContext.from_workspace(store.workspace(project.id), current.id)
    assert [scene.id for scene in before.project_outline] == [scene.id for scene in scenes]
    assert [draft.scene_id for draft in before.drafted_scenes] == [previous.id, future.id]
    assert before.drafted_scenes[0].screenplay == complete_text
    assert before.drafted_scenes[0].source == "human_workspace"
    assert {note.id for note in before.notes} == {author.id, earlier.id}
    assert later.id not in {note.id for note in before.notes}

    # Saving or editing this scene's own output must not stale the assignment
    # that produced it. Other saved scenes remain relevant creative inputs.
    documents.save(project.id, current.id, DocumentSave(expected_version=0, blocks=[
        {"id": "current-action", "type": "action", "text": "The current action draft."}]))
    same = DirectorContext.from_workspace(store.workspace(project.id), current.id)
    assert same.fingerprint() == before.fingerprint()
    documents.save(project.id, current.id, DocumentSave(expected_version=1, blocks=[]))
    assert DirectorContext.from_workspace(store.workspace(project.id), current.id).fingerprint() == before.fingerprint()
    documents.save(project.id, previous.id, DocumentSave(expected_version=1, blocks=[
        {"id": "earlier-action", "type": "action", "text": "A changed earlier choice."}]))
    changed = DirectorContext.from_workspace(store.workspace(project.id), current.id)
    assert changed.fingerprint() != before.fingerprint()
    store.update_scene(project.id, future.id, SceneBrief(title=future.title, outline="The author's revised ending.",
        goal=future.goal, conflict=future.conflict, target_words=future.target_words))
    assert DirectorContext.from_workspace(store.workspace(project.id), current.id).fingerprint() != changed.fingerprint()
