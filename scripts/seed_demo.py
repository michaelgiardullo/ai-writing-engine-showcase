"""Create only synthetic demo data in a new local project database."""
from argparse import ArgumentParser
from pathlib import Path
from src.writer.documents import DocumentSave, DocumentStore
from src.writer.schemas import CharacterCreate, NoteCreate, ProjectCreate, SceneBrief
from src.writer.store import ProjectStore

DEMO_TITLE = "The Lantern Parade"
DEMO_LINE = "We still have ten minutes."

def seed_demo(data_root: Path):
    data_root = data_root.resolve()
    database = data_root / "writer.sqlite3"
    if database.exists():
        raise FileExistsError("A writer database already exists. Choose a new demo data directory.")
    for name in ("craft", "screenplays"):
        (data_root / name).mkdir(parents=True, exist_ok=True)
    projects = ProjectStore(database)
    project = projects.create_project(ProjectCreate(title=DEMO_TITLE))
    river = projects.add_character(project.id, CharacterCreate(name="RIVER"))
    sky = projects.add_character(project.id, CharacterCreate(name="SKY"))
    projects.add_user_note(project.id, NoteCreate(scope="project",
        text="An original fictional demo about volunteers preparing a neighborhood lantern parade."))
    scene = projects.create_scene(project.id, SceneBrief(
        title="A missing string of lights",
        outline="Two volunteers try to restore the courtyard lights before the parade begins. "
                "One finds a spare string and the other tests the outlet.",
        character_ids=[river.id, sky.id],
        setting="Community hall courtyard at dusk",
        goal="Prepare the courtyard before the parade arrives.",
        conflict="The first string of lights does not turn on.",
        outcome="A spare string glows, and the volunteers open the gate."))
    blocks = [
        {"id":"heading","type":"scene_heading","text":"EXT. COMMUNITY HALL COURTYARD - DUSK"},
        {"id":"action-1","type":"action","text":"River lays a coil of lantern lights beside the gate. Sky checks the outlet."},
        {"id":"area-1","type":"dialogue_area","character":"RIVER","purpose":"Establish the countdown.",
         "complete":True,"speeches":[{"id":"speech-1","character":"RIVER","text":DEMO_LINE}]},
        {"id":"action-2","type":"action","text":"Sky plugs in a spare string. The lanterns glow."},
        {"id":"area-2","type":"dialogue_area","character":"SKY","purpose":"Invite the next volunteer inside.",
         "complete":False,"speeches":[]}
    ]
    document = DocumentStore(projects).save(project.id, scene.id, DocumentSave(expected_version=0, blocks=blocks))
    return project, scene, document

def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    args = parser.parse_args()
    try:
        project, scene, _ = seed_demo(args.data_root)
    except FileExistsError as error:
        parser.error(str(error))
    print(f"Created synthetic demo: {project.title} / {scene.title}")
    print("Start the studio with the same DATA_ROOT and open the Writer tab.")

if __name__ == "__main__":
    main()
