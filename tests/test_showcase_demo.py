import pytest
from scripts.seed_demo import DEMO_LINE, DEMO_TITLE, seed_demo
from src.writer.documents import DocumentSave, DocumentStore
from src.writer.store import ProjectStore, WorkspaceConflict, WorkspaceNotFound
from src.writer.schemas import ProjectCreate
from src.writer.runtime import get_runtime
from src.builder.runtime import managed_enabled

def test_demo_is_explicit_synthetic_and_persists(tmp_path):
    project, scene, saved = seed_demo(tmp_path / "fresh")
    assert project.title == DEMO_TITLE
    assert saved.version == 1
    assert DEMO_LINE in saved.screenplay
    assert saved.dialogue_areas == 2 and saved.completed_dialogue_areas == 1
    projects = ProjectStore(tmp_path / "fresh" / "writer.sqlite3")
    documents = DocumentStore(projects)
    reopened = documents.get(project.id, scene.id)
    assert reopened == saved
    newer = documents.save(project.id, scene.id, DocumentSave(
        expected_version=1, blocks=reopened.blocks, label="Saved synthetic revision"))
    assert newer.version == 2
    assert documents.version(project.id, scene.id, 1).screenplay == saved.screenplay
    with pytest.raises(WorkspaceConflict):
        documents.save(project.id, scene.id, DocumentSave(expected_version=1, blocks=[]))
    other = projects.create_project(ProjectCreate(title="Unrelated example"))
    with pytest.raises(WorkspaceNotFound):
        documents.get(other.id, scene.id)

def test_demo_never_overwrites_existing_database(tmp_path):
    seed_demo(tmp_path)
    with pytest.raises(FileExistsError):
        seed_demo(tmp_path)

def test_model_execution_defaults_to_disabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("WRITER_EXECUTION_ENABLED", "WRITER_FRONTIER_ENABLED", "BUILDER_EXECUTION_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    assert not get_runtime()["execution_enabled"]
    assert not managed_enabled()


def test_original_showcase_taxonomy_is_valid():
    from src.classification.taxonomy import load_taxonomy
    labels = load_taxonomy()
    assert len(labels) == 120
    assert labels["1.01"] == "Story structure / Premise"
