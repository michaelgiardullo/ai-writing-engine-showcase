"""Versioned author screenplay documents, separate from immutable model drafts.

Author saves and successful, explicitly requested scene generations create new
document versions. Action proposals use the narrower ``apply_action_edits``
boundary, which cannot touch dialogue areas, change block order, or delete
anything. Historical documents and writing runs stay untouched.
"""
from datetime import datetime
import json
import re
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from src.writer.store import ProjectStore, WorkspaceConflict, WorkspaceNotFound


DIALOGUE_MARKER = "******\nINSERT DIALOGUE HERE\n******"
MAX_DOCUMENT_CHARACTERS = 1_000_000
BlockId = Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
ExactText = Annotated[str, StringConstraints(min_length=1, max_length=100_000)]
CharacterName = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class DocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Speech(DocumentInput):
    """Words entered by the author, with no whitespace normalization."""

    id: BlockId
    character: CharacterName
    text: ExactText
    parenthetical: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def meaningful(self) -> Self:
        if not self.character.strip() or not self.text.strip():
            raise ValueError("A speech requires a character and nonblank dialogue.")
        if "\n" in self.character or "\r" in self.character:
            raise ValueError("A character cue must be one line.")
        return self


class TextBlock(DocumentInput):
    id: BlockId
    type: Literal["scene_heading", "action", "transition"]
    text: ExactText

    @model_validator(mode="after")
    def meaningful(self) -> Self:
        if not self.text.strip():
            raise ValueError("A text block cannot be blank.")
        if self.type != "action" and ("\n" in self.text or "\r" in self.text):
            raise ValueError("Scene headings and transitions must be one line.")
        return self


class DialogueArea(DocumentInput):
    id: BlockId
    type: Literal["dialogue_area"] = "dialogue_area"
    character: str = Field(default="", max_length=200)
    purpose: str = Field(default="", max_length=20_000)
    complete: bool = False
    speeches: list[Speech] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def completion_requires_words(self) -> Self:
        if "\n" in self.character or "\r" in self.character:
            raise ValueError("A placeholder character cue must be one line.")
        if self.complete and not self.speeches:
            raise ValueError("Write dialogue before marking an area complete.")
        return self


ScreenplayBlock = Annotated[TextBlock | DialogueArea, Field(discriminator="type")]


def _validate_blocks(blocks: list[ScreenplayBlock]) -> None:
    if len(blocks) > 2000:
        raise ValueError("The scene document exceeds the supported block count.")
    identifiers: list[str] = []
    characters = 0
    for block in blocks:
        identifiers.append(block.id)
        if isinstance(block, TextBlock):
            characters += len(block.text)
        else:
            characters += len(block.purpose) + len(block.character)
            for speech in block.speeches:
                identifiers.append(speech.id)
                characters += len(speech.character) + len(speech.text) + len(speech.parenthetical)
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Every block and speech needs a unique ID within the document.")
    if characters > MAX_DOCUMENT_CHARACTERS:
        raise ValueError("The scene document exceeds the supported text size.")


class DocumentSave(DocumentInput):
    expected_version: int = Field(ge=0, strict=True)
    blocks: list[ScreenplayBlock] = Field(default_factory=list, max_length=2000)
    label: str = Field(default="Author save", max_length=200)

    @model_validator(mode="after")
    def valid_blocks(self) -> Self:
        _validate_blocks(self.blocks)
        return self


class DocumentImport(DocumentInput):
    job_id: UUID
    draft_number: int = Field(ge=0, strict=True)
    expected_version: int = Field(default=0, ge=0, le=0, strict=True)


class ActionEdit(DocumentInput):
    block_id: BlockId
    text: ExactText

    @model_validator(mode="after")
    def nonblank(self) -> Self:
        if not self.text.strip():
            raise ValueError("An action edit cannot be blank or remove its block.")
        return self


class ActionEdits(DocumentInput):
    expected_version: int = Field(ge=1, strict=True)
    edits: list[ActionEdit] = Field(min_length=1, max_length=2000)
    label: str = Field(default="Accepted action revision", max_length=200)

    @model_validator(mode="after")
    def unique_targets(self) -> Self:
        ids = [edit.block_id for edit in self.edits]
        if len(ids) != len(set(ids)):
            raise ValueError("An action block may only be edited once per revision.")
        return self


class DocumentRecord(DocumentInput):
    project_id: UUID
    scene_id: UUID
    version: int = Field(ge=1)
    blocks: list[ScreenplayBlock]
    screenplay: str
    dialogue_areas: int = Field(ge=0)
    completed_dialogue_areas: int = Field(ge=0)
    source_job_id: UUID | None = None
    source_draft_number: int | None = None
    source_model: str | None = None
    created_at: datetime
    updated_at: datetime
    label: str


class DocumentVersion(DocumentInput):
    project_id: UUID
    scene_id: UUID
    version: int
    label: str
    updated_at: datetime
    dialogue_areas: int
    completed_dialogue_areas: int
    speech_count: int
    source_job_id: UUID | None = None
    source_draft_number: int | None = None


class DraftSource(DocumentInput):
    job_id: UUID
    draft_number: int
    model: str
    screenplay: str
    created_at: datetime
    importable: bool
    reason: str | None = None
    writer_contract_version: int = Field(default=1, ge=1)


def render_screenplay(blocks: list[ScreenplayBlock]) -> str:
    """Render plain screenplay text; private conversation purposes stay outside it.

    Dialogue body strings are appended verbatim. The editor and eventual paginated
    exporter own visual indentation, so no spaces are inserted into authored
    dialogue or stripped from it by this storage representation.
    """
    paragraphs: list[str] = []
    for block in blocks:
        if isinstance(block, TextBlock):
            paragraphs.append(block.text)
            continue
        for speech in block.speeches:
            parts = [speech.character.upper()]
            if speech.parenthetical:
                parenthetical = speech.parenthetical
                already_wrapped = parenthetical.strip().startswith("(") and parenthetical.strip().endswith(")")
                parts.append(parenthetical if already_wrapped else "(" + parenthetical + ")")
            parts.append(speech.text)
            paragraphs.append("\n".join(parts))
        if not block.complete:
            cue = block.character.upper() + "\n" if block.character else ""
            paragraphs.append(cue + DIALOGUE_MARKER)
    return "\n\n".join(paragraphs)


_HEADING = re.compile(r"^(?:INT\.?|EXT\.?|INT\.?/EXT\.?|EXT\.?/INT\.?|I/E\.?)\s", re.I)
_TRANSITION = re.compile(r"^(?:FADE (?:IN|OUT)|CUT TO|DISSOLVE TO|MATCH CUT TO|SMASH CUT TO|FADE TO BLACK|THE END)[:.]?$", re.I)
_CUE = re.compile(r"^[A-Z][A-Z0-9 .'’\-()]{0,99}$")
_MARKER = re.compile(r"(?m)^[ \t]*(?:\*{6}[ \t]*\n[ \t]*INSERT DIALOGUE HERE[ \t]*\n[ \t]*\*{6}|\[INSERT DIALOGUE HERE\])[ \t]*$")
_OBJECTIVE = re.compile(r"\A[ \t\n]*Conversation objective:[ \t]*([^\n]*)", re.I)


def contains_formatted_dialogue(text: str) -> bool:
    """Conservative import guard, not a claim to recognize all spoken language."""
    # These are conventional alternate renderings of a spoken line. Checking
    # them here also protects action proposals and legacy draft imports.
    if re.search(r"(?m)^\s*[A-Z][A-Z0-9 .'’()\-]{0,99}:\s+\S", text):
        return True
    if re.search(r'(?m)^\s*["“][^\n]+["”]\s*$', text):
        return True
    lines = text.splitlines()
    for number, line in enumerate(lines):
        cue = line.strip()
        # Uppercase sound/action sentences are not character cues.
        if cue.endswith((".", "!", "?", ",", ";")):
            continue
        if not _CUE.fullmatch(cue) or _HEADING.match(cue) or _TRANSITION.fullmatch(cue):
            continue
        if cue in {"INSERT DIALOGUE HERE"}:
            continue
        following = next((item.strip() for item in lines[number + 1:] if item.strip()), "")
        if following and following != "******":
            return True
    return False


def parse_skeleton(screenplay: str, *, allow_silent: bool = False) -> list[ScreenplayBlock]:
    """Import supported action skeletons without inventing or adopting dialogue.

    Source drafts remain archived verbatim. Only generated action is split into
    editable blocks. Ambiguous historical dialogue stays in the read-only source.
    """
    text = screenplay.replace("\r\n", "\n").replace("\r", "\n")
    if text.lstrip().startswith("```"):
        raise WorkspaceConflict("This saved draft contains Markdown fences rather than a plain screenplay. It remains available as a read-only source.")
    markers = list(_MARKER.finditer(text))
    if not markers and not allow_silent:
        raise WorkspaceConflict("This saved draft has no supported dialogue areas. Keep it as a read-only source or generate a new action draft.")
    if not _HEADING.match(text.lstrip().splitlines()[0] if text.strip() else ""):
        raise WorkspaceConflict("An action draft must begin with a screenplay scene heading. This source remains read-only.")
    blocks: list[ScreenplayBlock] = []
    position = 0

    def append_action(value: str) -> None:
        if (re.search(r"INSERT\s+DIALOGUE\s+HERE", value, re.I)
                or re.search(r"(?m)^\s*\*{3,}\s*$", value)):
            raise WorkspaceConflict("This saved draft contains an incomplete dialogue placeholder. It remains available as a read-only source.")
        if contains_formatted_dialogue(value):
            raise WorkspaceConflict("This saved draft contains formatted dialogue outside its placeholders. It remains a read-only source; its words will not be relabeled as human dialogue.")
        for paragraph in re.split(r"\n[ \t]*\n", value.strip()):
            if not paragraph.strip():
                continue
            # Some model drafts put a heading and first action on adjacent lines.
            lines = paragraph.splitlines()
            if _HEADING.match(lines[0].strip()):
                blocks.append(TextBlock(id=str(uuid4()), type="scene_heading", text=lines[0].strip()))
                paragraph = "\n".join(lines[1:]).strip()
                if not paragraph:
                    continue
            kind = "transition" if _TRANSITION.fullmatch(paragraph.strip()) else "action"
            blocks.append(TextBlock(id=str(uuid4()), type=kind, text=paragraph))

    for marker in markers:
        before = text[position:marker.start()]
        if blocks and isinstance(blocks[-1], DialogueArea):
            objective = _OBJECTIVE.match(before)
            if objective:
                blocks[-1].purpose = objective.group(1).strip()
                before = before[objective.end():]
        append_action(before)
        blocks.append(DialogueArea(id=str(uuid4())))
        position = marker.end()
    tail = text[position:]
    objective = _OBJECTIVE.match(tail)
    if objective and blocks and isinstance(blocks[-1], DialogueArea):
        blocks[-1].purpose = objective.group(1).strip()
        tail = tail[objective.end():]
    append_action(tail)
    _validate_blocks(blocks)
    return blocks


class GeneratedSourceSummary(DocumentInput):
    job_id: UUID
    draft_number: int
    model: str
    created_at: datetime


class DocumentStore:
    """Additive storage in writer.sqlite3, sharing the project's transaction seam."""

    def __init__(self, projects: ProjectStore):
        self.projects = projects
        with projects._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS writer_scene_documents (
                    scene_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK(version >= 1),
                    record_json TEXT NOT NULL,
                    FOREIGN KEY(project_id,scene_id) REFERENCES writer_scenes(project_id,id)
                );
                CREATE TABLE IF NOT EXISTS writer_scene_document_versions (
                    scene_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK(version >= 1),
                    record_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
                    PRIMARY KEY(scene_id,version),
                    FOREIGN KEY(project_id,scene_id) REFERENCES writer_scenes(project_id,id)
                );
                CREATE INDEX IF NOT EXISTS writer_scene_documents_project
                    ON writer_scene_documents(project_id);
            """)

    @staticmethod
    def _read(row) -> DocumentRecord | None:
        return DocumentRecord.model_validate_json(row["record_json"]) if row else None

    def _get(self, db, project_id, scene_id) -> DocumentRecord | None:
        self.projects._require_scene(db, project_id, scene_id)
        return self._read(db.execute("SELECT record_json FROM writer_scene_documents WHERE project_id=? AND scene_id=?",
                                    (str(project_id), str(scene_id))).fetchone())

    def get(self, project_id: UUID, scene_id: UUID) -> DocumentRecord | None:
        with self.projects._connect() as db:
            return self._get(db, project_id, scene_id)

    def snapshot(self, project_id: UUID, scene_id: UUID, version: int | None = None) -> DocumentRecord | None:
        return self.version(project_id, scene_id, version) if version is not None else self.get(project_id, scene_id)

    def list_current(self, project_id: UUID) -> list[DocumentRecord]:
        """Return ordered current document snapshots in one read transaction."""
        with self.projects._connect() as db:
            db.execute("BEGIN")
            self.projects._require_project(db, project_id)
            rows = db.execute("""SELECT d.record_json FROM writer_scene_documents d
                JOIN writer_scenes s ON s.id=d.scene_id AND s.project_id=d.project_id
                WHERE d.project_id=? ORDER BY s.position""", (str(project_id),)).fetchall()
            return [self._read(row) for row in rows]

    @staticmethod
    def _check_version(current: DocumentRecord | None, expected_version: int) -> None:
        actual = current.version if current else 0
        if actual != expected_version:
            raise WorkspaceConflict(f"The screenplay changed since you opened it (expected version {expected_version}, current version {actual}). Reload before saving; your unsaved words have not replaced the current draft.")

    def _save(self, db, project_id, scene_id, blocks, label, current=None, source=None) -> DocumentRecord:
        _validate_blocks(blocks)
        now = datetime.fromisoformat(ProjectStore._now())
        areas = [block for block in blocks if isinstance(block, DialogueArea)]
        record = DocumentRecord(
            project_id=project_id, scene_id=scene_id, version=current.version + 1 if current else 1,
            blocks=blocks, screenplay=render_screenplay(blocks), dialogue_areas=len(areas),
            completed_dialogue_areas=sum(area.complete for area in areas),
            source_job_id=source.job_id if source else (current.source_job_id if current else None),
            source_draft_number=source.draft_number if source else (current.source_draft_number if current else None),
            source_model=source.model if source else (current.source_model if current else None),
            created_at=current.created_at if current else now, updated_at=now, label=label,
        )
        summary = DocumentVersion(
            project_id=record.project_id, scene_id=record.scene_id, version=record.version,
            label=record.label, updated_at=record.updated_at, dialogue_areas=len(areas),
            completed_dialogue_areas=record.completed_dialogue_areas,
            speech_count=sum(len(area.speeches) for area in areas),
            source_job_id=record.source_job_id, source_draft_number=record.source_draft_number,
        )
        encoded = record.model_dump_json()
        db.execute("""INSERT INTO writer_scene_documents(scene_id,project_id,version,record_json)
            VALUES (?,?,?,?) ON CONFLICT(scene_id) DO UPDATE SET
            version=excluded.version,record_json=excluded.record_json""",
            (str(scene_id), str(project_id), record.version, encoded))
        db.execute("INSERT INTO writer_scene_document_versions VALUES (?,?,?,?,?)",
            (str(scene_id), str(project_id), record.version, encoded, summary.model_dump_json()))
        self.projects._touch(db, project_id, now.isoformat())
        return record

    def activate_generated(self, db, project_id: UUID, scene_id: UUID, source: DraftSource) -> DocumentRecord:
        """Promote a validated new action draft in the writing job's transaction."""
        if not source.importable:
            raise WorkspaceConflict(source.reason or "The generated draft is not an editable action skeleton.")
        current = self._get(db, project_id, scene_id)
        if current and current.source_job_id == source.job_id and current.source_draft_number == source.draft_number:
            return current
        blocks = parse_skeleton(source.screenplay, allow_silent=source.writer_contract_version >= 2)
        return self._save(db, project_id, scene_id, blocks, "Generated action draft",
                          current=current, source=source)

    def save(self, project_id: UUID, scene_id: UUID, request: DocumentSave) -> DocumentRecord:
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._get(db, project_id, scene_id)
            self._check_version(current, request.expected_version)
            return self._save(db, project_id, scene_id, request.blocks, request.label, current)

    def apply_action_edits(self, project_id: UUID, scene_id: UUID, request: ActionEdits) -> DocumentRecord:
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._get(db, project_id, scene_id)
            self._check_version(current, request.expected_version)
            targets = {edit.block_id: edit for edit in request.edits}
            known = {block.id: block for block in current.blocks}
            for block_id, edit in targets.items():
                if block_id not in known:
                    raise WorkspaceConflict("The action proposal targets a block that is no longer in this draft.")
                if not isinstance(known[block_id], TextBlock):
                    raise WorkspaceConflict("Action revisions cannot alter dialogue areas or your spoken words.")
                if known[block_id].type != "action" and ("\n" in edit.text or "\r" in edit.text):
                    raise WorkspaceConflict("A heading or transition proposal must remain one line.")
                if (contains_formatted_dialogue(edit.text)
                        or re.search(r"INSERT\s+DIALOGUE\s+HERE", edit.text, re.I)
                        or re.search(r"(?m)^\s*\*{3,}\s*$", edit.text)):
                    raise WorkspaceConflict("Action revisions cannot insert dialogue or relocate dialogue placeholders.")
            # Rebuild text blocks in the original order. Dialogue objects are copied
            # unchanged, never reconstructed from a model's response.
            blocks = [
                TextBlock(id=block.id, type=block.type, text=targets[block.id].text)
                if block.id in targets else block.model_copy(deep=True)
                for block in current.blocks
            ]
            try:
                return self._save(db, project_id, scene_id, blocks, request.label, current)
            except ValueError as error:
                raise WorkspaceConflict(str(error)) from error

    def list_versions(self, project_id: UUID, scene_id: UUID) -> list[DocumentVersion]:
        with self.projects._connect() as db:
            self.projects._require_scene(db, project_id, scene_id)
            rows = db.execute("SELECT metadata_json FROM writer_scene_document_versions WHERE project_id=? AND scene_id=? ORDER BY version DESC",
                              (str(project_id), str(scene_id))).fetchall()
            return [DocumentVersion.model_validate_json(row["metadata_json"]) for row in rows]

    def version(self, project_id: UUID, scene_id: UUID, version: int) -> DocumentRecord:
        with self.projects._connect() as db:
            self.projects._require_scene(db, project_id, scene_id)
            record = self._read(db.execute("SELECT record_json FROM writer_scene_document_versions WHERE project_id=? AND scene_id=? AND version=?",
                               (str(project_id), str(scene_id), version)).fetchone())
            if record is None:
                raise WorkspaceNotFound("Screenplay version not found in this scene")
            return record

    def _source(self, db, project_id, scene_id, job_id=None, draft_number=None) -> DraftSource | None:
        self.projects._require_scene(db, project_id, scene_id)
        names = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('writer_draft_versions','writer_writing_jobs')")}
        if len(names) != 2:
            if job_id is not None:
                raise WorkspaceNotFound("Saved draft not found in this scene")
            return None
        params = [str(project_id), str(scene_id)]
        selection = ""
        if job_id is not None:
            selection = " AND j.id=? AND d.number=?"
            params.extend([str(job_id), draft_number])
        row = db.execute("""SELECT j.id AS job_id,d.number,d.record_json FROM writer_writing_jobs j
            JOIN writer_draft_versions d ON d.job_id=j.id
            WHERE j.project_id=? AND j.scene_id=?""" + selection +
            " ORDER BY j.created_at DESC,j.rowid DESC,d.number DESC LIMIT 1", params).fetchone()
        if row is None:
            if job_id is not None:
                raise WorkspaceNotFound("Saved draft not found in this scene")
            return None
        draft = json.loads(row["record_json"])
        contract_version = 1
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='writer_input_snapshots'").fetchone():
            captured = db.execute("SELECT record_json FROM writer_input_snapshots WHERE job_id=? AND attempt=?",
                                  (row["job_id"], draft.get("attempt", 1))).fetchone()
            if captured:
                contract_version = json.loads(captured["record_json"]).get("writer_contract_version", 1)
        reason = None
        try:
            parse_skeleton(draft["screenplay"], allow_silent=contract_version >= 2)
        except (WorkspaceConflict, ValueError) as error:
            reason = str(error)
        return DraftSource(job_id=row["job_id"], draft_number=row["number"], model=draft["model"],
                           screenplay=draft["screenplay"], created_at=draft["created_at"],
                           importable=reason is None, reason=reason, writer_contract_version=contract_version)

    def source(self, project_id: UUID, scene_id: UUID, job_id=None, draft_number=None) -> DraftSource | None:
        with self.projects._connect() as db:
            return self._source(db, project_id, scene_id, job_id, draft_number)

    def generated_sources(self,project_id,scene_id):
        with self.projects._connect() as db:
            self.projects._require_scene(db,project_id,scene_id)
            names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"writer_writing_jobs","writer_draft_versions"}.issubset(names):
                return []
            rows=db.execute("""SELECT j.id AS job_id,d.number AS draft_number,
                json_extract(d.record_json,'$.model') AS model,
                json_extract(d.record_json,'$.created_at') AS created_at
                FROM writer_draft_versions d JOIN writer_writing_jobs j ON j.id=d.job_id
                WHERE j.project_id=? AND j.scene_id=? ORDER BY j.created_at DESC,j.rowid DESC,d.number DESC""",
                (str(project_id),str(scene_id)))
            return [GeneratedSourceSummary.model_validate(dict(r)) for r in rows]

    def revision_view(self,project_id,scene_id):
        from src.writer.revision_text import RevisionView,revision_text
        with self.projects._connect() as db:
            current=self._get(db,project_id,scene_id)
            if current is None:
                raise WorkspaceConflict("Open or save an author document before revising")
            return RevisionView(version=current.version,text=revision_text(current.blocks))

    def save_revision(self,project_id,scene_id,request):
        from src.writer.revision_text import RevisionSaved,parse_revision,revision_text
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current=self._get(db,project_id,scene_id)
            self._check_version(current,request.expected_version)
            cast=[r[0] for r in db.execute("SELECT name FROM writer_characters WHERE project_id=?",(str(project_id),))]
            try:
                blocks=parse_revision(request.text,current.blocks,cast,
                    allow_remove_noted_areas=request.allow_remove_noted_areas)
            except ValueError as error:
                # Pydantic errors can contain the actual private text. Only
                # return safe, stage-specific information to the browser.
                if isinstance(error,WorkspaceConflict):
                    raise
                raise WorkspaceConflict("The revision contains an invalid screenplay element. Your text has not been saved.") from error
            if blocks==current.blocks:
                return RevisionSaved(document=current,text=revision_text(current.blocks))
            saved=self._save(db,project_id,scene_id,blocks,"Author side-by-side revision",current)
            return RevisionSaved(document=saved,text=revision_text(saved.blocks))

    def import_draft(self, project_id: UUID, scene_id: UUID, request: DocumentImport) -> DocumentRecord:
        with self.projects._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._get(db, project_id, scene_id)
            self._check_version(current, request.expected_version)
            source = self._source(db, project_id, scene_id, request.job_id, request.draft_number)
            if not source.importable:
                raise WorkspaceConflict(source.reason)
            return self._save(db, project_id, scene_id, parse_skeleton(source.screenplay, allow_silent=source.writer_contract_version >= 2),
                              "Imported action draft", source=source)
