"""SQLite storage for private screenplay projects; no inference or cloud I/O."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import json
from uuid import UUID, uuid4

from src.writer.schemas import (
    CharacterCreate, CharacterRecord, NoteAuthor, NoteCreate, NoteEdit,
    NoteRecord, ProjectCreate, ProjectRecord, ProjectWorkspace, SceneBrief, SceneRecord, SavedSceneContext, KnowledgeSave, KnowledgeSnapshot,
)


class WorkspaceNotFound(LookupError):
    """Requested record is absent from this project."""


class WorkspaceConflict(ValueError):
    """A write would violate a workspace invariant."""


class ProjectStore:
    """Persist project context separately from the ingestion queue and knowledge DBs."""

    def __init__(self, database: Path):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS writer_projects (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS writer_characters (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    name TEXT NOT NULL COLLATE NOCASE, created_at TEXT NOT NULL,
                    UNIQUE(project_id, name), UNIQUE(project_id, id),
                    FOREIGN KEY(project_id) REFERENCES writer_projects(id)
                );
                CREATE TABLE IF NOT EXISTS writer_notes (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK(scope IN ('project','character','continuity')),
                    character_id TEXT, text TEXT NOT NULL,
                    author TEXT NOT NULL CHECK(author IN ('user','gemma')),
                    source_scene_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    CHECK((scope = 'character') = (character_id IS NOT NULL)),
                    CHECK((author = 'gemma') = (source_scene_id IS NOT NULL)),
                    FOREIGN KEY(project_id) REFERENCES writer_projects(id),
                    FOREIGN KEY(project_id, character_id) REFERENCES writer_characters(project_id,id)
                );
                CREATE INDEX IF NOT EXISTS writer_notes_project ON writer_notes(project_id);
                CREATE TABLE IF NOT EXISTS writer_scenes (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    position INTEGER NOT NULL CHECK(position >= 1),
                    title TEXT NOT NULL, outline TEXT NOT NULL, target_words INTEGER NOT NULL
                        CHECK(target_words BETWEEN 1 AND 30000),
                    goal TEXT NOT NULL, conflict TEXT NOT NULL, outcome TEXT NOT NULL,
                    setting TEXT NOT NULL, creative_instructions TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(project_id, position), UNIQUE(project_id, id),
                    FOREIGN KEY(project_id) REFERENCES writer_projects(id)
                );
                CREATE TABLE IF NOT EXISTS writer_scene_directions (
                    project_id TEXT NOT NULL, scene_id TEXT PRIMARY KEY,
                    direction_json TEXT NOT NULL,
                    FOREIGN KEY(project_id, scene_id) REFERENCES writer_scenes(project_id, id)
                );
                CREATE TABLE IF NOT EXISTS writer_knowledge_revisions (
                    project_id TEXT NOT NULL, scene_id TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK(revision>=1), record_json TEXT NOT NULL,
                    PRIMARY KEY(scene_id,revision),
                    FOREIGN KEY(project_id,scene_id) REFERENCES writer_scenes(project_id,id)
                );
                CREATE INDEX IF NOT EXISTS writer_knowledge_project ON writer_knowledge_revisions(project_id,scene_id,revision);
                CREATE TABLE IF NOT EXISTS writer_scene_characters (
                    project_id TEXT NOT NULL, scene_id TEXT NOT NULL, character_id TEXT NOT NULL,
                    PRIMARY KEY(scene_id, character_id),
                    FOREIGN KEY(project_id, scene_id) REFERENCES writer_scenes(project_id, id),
                    FOREIGN KEY(project_id, character_id) REFERENCES writer_characters(project_id, id)
                );
            """)

    @contextmanager
    def _connect(self):
        """Use one transaction per operation; always close the connection."""
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _require_project(db, project_id: UUID):
        row = db.execute("SELECT * FROM writer_projects WHERE id = ?", (str(project_id),)).fetchone()
        if row is None:
            raise WorkspaceNotFound("Project not found")
        return row

    @staticmethod
    def _touch(db, project_id: UUID, now: str):
        db.execute("UPDATE writer_projects SET updated_at = ? WHERE id = ?", (now, str(project_id)))

    def create_project(self, request: ProjectCreate) -> ProjectRecord:
        now, project_id = self._now(), uuid4()
        with self._connect() as db:
            db.execute("INSERT INTO writer_projects VALUES (?, ?, ?, ?)",
                       (str(project_id), request.title, now, now))
            return ProjectRecord.model_validate(dict(self._require_project(db, project_id)))

    def list_projects(self) -> list[ProjectRecord]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM writer_projects ORDER BY updated_at DESC, id").fetchall()
            return [ProjectRecord.model_validate(dict(row)) for row in rows]

    def workspace(self, project_id: UUID) -> ProjectWorkspace:
        with self._connect() as db:
            # Explicit read transaction keeps the three collections consistent.
            db.execute("BEGIN")
            return self._workspace(db, project_id)

    def _workspace(self, db, project_id: UUID) -> ProjectWorkspace:
        project = self._require_project(db, project_id)
        characters = db.execute(
            "SELECT * FROM writer_characters WHERE project_id = ? ORDER BY created_at, id",
            (str(project_id),)).fetchall()
        notes = db.execute(
            "SELECT * FROM writer_notes WHERE project_id = ? ORDER BY created_at, id",
            (str(project_id),)).fetchall()
        return ProjectWorkspace(
            project=ProjectRecord.model_validate(dict(project)),
            characters=[CharacterRecord.model_validate(dict(row)) for row in characters],
            notes=[NoteRecord.model_validate(dict(row)) for row in notes],
            scenes=self._list_scenes(db, project_id),
            current_drafts=self._draft_context(db, project_id),
            knowledge_ledger=self._knowledge_ledger(db, project_id),
        )

    @staticmethod
    def _draft_context(db, project_id):
        """Read one current version per scene within the workspace's transaction.

        New human workspaces take precedence over archived generated drafts.
        Legacy records are kept verbatim and explicitly retain their provenance.
        """
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        drafts={}
        if "writer_scene_documents" in tables:
            for row in db.execute("SELECT record_json FROM writer_scene_documents WHERE project_id=?",(str(project_id),)):
                record=json.loads(row[0])
                drafts[record["scene_id"]]=SavedSceneContext(
                    scene_id=record["scene_id"],source="human_workspace",screenplay=record["screenplay"],
                    document_version=record["version"],source_job_id=record.get("source_job_id"),
                    draft_number=record.get("source_draft_number"),dialogue_areas=record["dialogue_areas"],
                    completed_dialogue_areas=record["completed_dialogue_areas"])
        if {"writer_writing_jobs","writer_draft_versions"}.issubset(tables):
            rows=db.execute("""SELECT j.scene_id,d.record_json,j.id FROM writer_draft_versions d
                JOIN writer_writing_jobs j ON j.id=d.job_id WHERE j.project_id=?
                ORDER BY j.created_at DESC,j.rowid DESC,d.number DESC""",(str(project_id),))
            for row in rows:
                if row[0] in drafts:
                    continue
                record=json.loads(row[1])
                drafts[row[0]]=SavedSceneContext(scene_id=row[0],source="generated_draft",
                    screenplay=record["screenplay"],source_job_id=row[2],draft_number=record["number"])
        order=[r[0] for r in db.execute("SELECT id FROM writer_scenes WHERE project_id=? ORDER BY position",(str(project_id),))]
        return [drafts[sid] for sid in order if sid in drafts]

    def add_character(self, project_id: UUID, request: CharacterCreate) -> CharacterRecord:
        character_id, now = uuid4(), self._now()
        with self._connect() as db:
            self._require_project(db, project_id)
            try:
                db.execute("INSERT INTO writer_characters VALUES (?, ?, ?, ?)",
                           (str(character_id), str(project_id), request.name, now))
            except sqlite3.IntegrityError as error:
                raise WorkspaceConflict("Character name already exists in this project") from error
            self._touch(db, project_id, now)
        return CharacterRecord(id=character_id, project_id=project_id, name=request.name, created_at=now)

    def add_user_note(self, project_id: UUID, request: NoteCreate) -> NoteRecord:
        return self._add_note(project_id, request, NoteAuthor.USER)

    def add_gemma_note(self, project_id: UUID, request: NoteCreate, source_scene_id: UUID) -> NoteRecord:
        """Internal seam for a future finalized-scene service.

        That service must verify the scene belongs to the project and is finalized.
        No public API exposes this method yet; scene persistence is a later milestone.
        """
        return self._add_note(project_id, request, NoteAuthor.GEMMA, source_scene_id)

    def _add_note(self, project_id, request, author, source_scene_id=None) -> NoteRecord:
        now = self._now()
        note = NoteRecord(id=uuid4(), project_id=project_id, author=author,
                          source_scene_id=source_scene_id, created_at=now, updated_at=now,
                          **request.model_dump())
        with self._connect() as db:
            self._require_project(db, project_id)
            if note.character_id is not None:
                row = db.execute("SELECT 1 FROM writer_characters WHERE project_id = ? AND id = ?",
                                 (str(project_id), str(note.character_id))).fetchone()
                if row is None:
                    raise WorkspaceNotFound("Character not found in this project")
            db.execute("""INSERT INTO writer_notes
                (id,project_id,scope,character_id,text,author,source_scene_id,created_at,updated_at)
                VALUES (:id,:project_id,:scope,:character_id,:text,:author,:source_scene_id,:created_at,:updated_at)
                """, note.model_dump(mode="json"))
            self._touch(db, project_id, now)
        return note

    def edit_user_note(self, project_id: UUID, note_id: UUID, request: NoteEdit) -> NoteRecord:
        now = self._now()
        with self._connect() as db:
            self._require_project(db, project_id)
            row = db.execute("SELECT * FROM writer_notes WHERE project_id = ? AND id = ?",
                             (str(project_id), str(note_id))).fetchone()
            if row is None:
                raise WorkspaceNotFound("Note not found in this project")
            if row["author"] != "user":
                raise WorkspaceConflict("Gemma notes are read-only; add a user correction instead")
            db.execute("UPDATE writer_notes SET text = ?, updated_at = ? WHERE id = ?",
                       (request.text, now, str(note_id)))
            self._touch(db, project_id, now)
            updated = db.execute("SELECT * FROM writer_notes WHERE id = ?", (str(note_id),)).fetchone()
            return NoteRecord.model_validate(dict(updated))

    def delete_note(self, project_id: UUID, note_id: UUID) -> NoteRecord:
        """Explicit author action: remove one human or generated note."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_project(db, project_id)
            row = db.execute("SELECT * FROM writer_notes WHERE project_id = ? AND id = ?",
                             (str(project_id), str(note_id))).fetchone()
            if row is None:
                raise WorkspaceNotFound("Note not found in this project")
            deleted = NoteRecord.model_validate(dict(row))
            db.execute("DELETE FROM writer_notes WHERE project_id = ? AND id = ?",
                       (str(project_id), str(note_id)))
            self._touch(db, project_id, self._now())
            return deleted

    @staticmethod
    def _scene_record(db, row) -> SceneRecord:
        character_ids = [item["character_id"] for item in db.execute(
            """SELECT character_id FROM writer_scene_characters
               WHERE scene_id = ? ORDER BY character_id""", (row["id"],))]
        direction = db.execute(
            "SELECT direction_json FROM writer_scene_directions WHERE project_id = ? AND scene_id = ?",
            (row["project_id"], row["id"])).fetchone()
        # Projects saved by earlier versions have no direction row yet.
        extra = json.loads(direction["direction_json"]) if direction else {}
        if "notes" not in extra:
            # Surface earlier author directions as editable plain notes once.
            # Saving a studio scene records notes explicitly, including an empty
            # string, so removed directions cannot silently return to prompts.
            labels = [("setting", "Setting"), ("goal", "Scene purpose"),
                      ("conflict", "Conflict"), ("outcome", "Ending"),
                      ("creative_instructions", "Direction"),
                      ("character_knowledge", "Character knowledge"),
                      ("audience_knowledge", "Audience knowledge"),
                      ("restrictions", "Boundaries")]
            old = dict(row) | extra
            notes = [label + ": " + str(old[key]) for key, label in labels if old.get(key)]
            for item in old.get("character_directions", []):
                detail = {key: value for key, value in item.items()
                          if key != "character_id" and value}
                if detail:
                    name = db.execute("SELECT name FROM writer_characters WHERE id=? AND project_id=?",
                                      (str(item.get("character_id")), row["project_id"])).fetchone()
                    notes.append((name[0] if name else "Character") + ": " +
                                 "; ".join(key.replace("_", " ") + ": " + value for key, value in detail.items()))
            audience = {key: value for key, value in old.get("audience_direction", {}).items() if value}
            if audience:
                notes.append("Audience: " + "; ".join(key.replace("_", " ") + ": " + value for key, value in audience.items()))
            extra["notes"] = "\n\n".join(notes)
        return SceneRecord.model_validate(dict(row) | extra | {"character_ids": character_ids})

    @staticmethod
    def _save_scene_direction(db, project_id: UUID, scene_id: UUID, request: SceneBrief):
        """Save validated scene direction atomically with the brief and cast."""
        payload = request.model_dump_json(include={"character_directions", "audience_direction", "restrictions", "character_knowledge", "audience_knowledge", "notes"})
        db.execute("""INSERT INTO writer_scene_directions(project_id, scene_id, direction_json)
                   VALUES (?, ?, ?) ON CONFLICT(scene_id) DO UPDATE SET direction_json=excluded.direction_json""",
                   (str(project_id), str(scene_id), payload))

    def _list_scenes(self, db, project_id: UUID) -> list[SceneRecord]:
        rows = db.execute("SELECT * FROM writer_scenes WHERE project_id = ? ORDER BY position",
                          (str(project_id),)).fetchall()
        return [self._scene_record(db, row) for row in rows]

    def _require_scene(self, db, project_id: UUID, scene_id: UUID):
        row = db.execute("SELECT * FROM writer_scenes WHERE project_id = ? AND id = ?",
                         (str(project_id), str(scene_id))).fetchone()
        if row is None:
            raise WorkspaceNotFound("Scene not found in this project")
        return row

    @staticmethod
    def _set_scene_characters(db, project_id: UUID, scene_id: UUID, character_ids):
        """Check every character before changing the scene's cast."""
        for character_id in character_ids:
            row = db.execute("SELECT 1 FROM writer_characters WHERE project_id = ? AND id = ?",
                             (str(project_id), str(character_id))).fetchone()
            if row is None:
                raise WorkspaceNotFound("Character not found in this project")
        db.execute("DELETE FROM writer_scene_characters WHERE scene_id = ?", (str(scene_id),))
        db.executemany("INSERT INTO writer_scene_characters VALUES (?, ?, ?)",
                       [(str(project_id), str(scene_id), str(cid)) for cid in character_ids])

    def create_scene(self, project_id: UUID, request: SceneBrief) -> SceneRecord:
        now, scene_id = self._now(), uuid4()
        with self._connect() as db:
            # Serialize position assignment, including simultaneous requests.
            db.execute("BEGIN IMMEDIATE")
            self._require_project(db, project_id)
            position = db.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM writer_scenes WHERE project_id = ?",
                (str(project_id),)).fetchone()[0]
            values = request.model_dump(exclude={"character_ids", "character_directions", "audience_direction", "restrictions", "character_knowledge", "audience_knowledge"}) | {
                "id": str(scene_id), "project_id": str(project_id), "position": position,
                "created_at": now, "updated_at": now,
            }
            db.execute("""INSERT INTO writer_scenes
                (id,project_id,position,title,outline,target_words,goal,conflict,outcome,setting,
                 creative_instructions,created_at,updated_at)
                VALUES (:id,:project_id,:position,:title,:outline,:target_words,:goal,:conflict,
                 :outcome,:setting,:creative_instructions,:created_at,:updated_at)""", values)
            self._set_scene_characters(db, project_id, scene_id, request.character_ids)
            self._save_scene_direction(db, project_id, scene_id, request)
            self._touch(db, project_id, now)
            return self._scene_record(db, self._require_scene(db, project_id, scene_id))

    def update_scene(self, project_id: UUID, scene_id: UUID, request: SceneBrief) -> SceneRecord:
        now = self._now()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_scene(db, project_id, scene_id)
            values = request.model_dump(exclude={"character_ids", "character_directions", "audience_direction", "restrictions", "character_knowledge", "audience_knowledge"}) | {
                "id": str(scene_id), "project_id": str(project_id), "updated_at": now,
            }
            db.execute("""UPDATE writer_scenes SET title=:title, outline=:outline,
                target_words=:target_words, goal=:goal, conflict=:conflict, outcome=:outcome,
                setting=:setting, creative_instructions=:creative_instructions, updated_at=:updated_at
                WHERE id=:id AND project_id=:project_id""", values)
            self._set_scene_characters(db, project_id, scene_id, request.character_ids)
            self._save_scene_direction(db, project_id, scene_id, request)
            self._touch(db, project_id, now)
            return self._scene_record(db, self._require_scene(db, project_id, scene_id))


    @staticmethod
    def _knowledge_ledger(db, project_id):
        rows=db.execute("""SELECT k.record_json,s.position FROM writer_knowledge_revisions k
            JOIN writer_scenes s ON s.id=k.scene_id AND s.project_id=k.project_id
            WHERE k.project_id=? AND k.revision=(SELECT max(r.revision)
                FROM writer_knowledge_revisions r WHERE r.scene_id=k.scene_id)
            ORDER BY s.position""",(str(project_id),))
        return [KnowledgeSnapshot.model_validate(json.loads(r["record_json"]) | {"scene_position":r["position"]})
                for r in rows]

    def knowledge_history(self, project_id, scene_id):
        with self._connect() as db:
            self._require_scene(db,project_id,scene_id)
            return [KnowledgeSnapshot.model_validate_json(row[0]) for row in db.execute(
                "SELECT record_json FROM writer_knowledge_revisions WHERE project_id=? AND scene_id=? ORDER BY revision DESC",
                (str(project_id),str(scene_id)))]

    def save_knowledge(self, project_id, scene_id, request: KnowledgeSave):
        """Append an author-confirmed snapshot; no model may silently write canon."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._save_knowledge(db,project_id,scene_id,request)

    def _save_knowledge(self, db, project_id, scene_id, request, *,
                        add_observations=(), source_review_id=None, source_document_version=None):
        scene=self._require_scene(db,project_id,scene_id)
        prior=db.execute("SELECT record_json FROM writer_knowledge_revisions WHERE project_id=? AND scene_id=? ORDER BY revision DESC LIMIT 1",
                         (str(project_id),str(scene_id))).fetchone()
        previous=KnowledgeSnapshot.model_validate_json(prior[0]) if prior else None
        actual=previous.revision if previous else 0
        if request.expected_revision!=actual:
            raise WorkspaceConflict("Knowledge ledger changed. Reload before saving; your edits were not applied.")
        old=list(previous.observations) if previous else []
        removed=set(request.remove_observation_ids)
        if not removed.issubset({o.id for o in old}):
            raise WorkspaceConflict("An observation no longer exists in this knowledge revision")
        observations=[o for o in old if o.id not in removed]+list(add_observations)
        ids={str(c) for e in request.entries for c in (e.character_id,e.about_character_id) if c is not None}
        ids.update(str(o.character_id) for o in observations if o.character_id is not None)
        for ident in ids:
            if not db.execute("SELECT 1 FROM writer_characters WHERE project_id=? AND id=?",(str(project_id),ident)).fetchone():
                raise WorkspaceNotFound("Knowledge entry refers to a character outside this project")
        if previous and previous.reviewed==request.reviewed and previous.entries==request.entries and previous.observations==observations:
            return previous
        if len(observations)>200:
            raise WorkspaceConflict("This scene has reached the observation limit. Remove obsolete observations first.")
        record=KnowledgeSnapshot(scene_id=scene_id,scene_position=scene["position"],revision=actual+1,
            reviewed=request.reviewed,entries=request.entries,observations=observations,
            source_review_id=source_review_id,source_document_version=source_document_version,updated_at=self._now())
        db.execute("INSERT INTO writer_knowledge_revisions VALUES(?,?,?,?)",
                   (str(project_id),str(scene_id),record.revision,record.model_dump_json()))
        self._touch(db,project_id,self._now())
        return record
