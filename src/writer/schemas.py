"""Validated inputs and persisted records for the Writer workspace."""
from datetime import datetime
from enum import Enum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
NoteText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50000)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectCreate(InputModel):
    """One project represents one screenplay."""
    title: Title


class ProjectRecord(ProjectCreate):
    id: UUID
    created_at: datetime
    updated_at: datetime


class CharacterCreate(InputModel):
    name: Title


class CharacterRecord(CharacterCreate):
    id: UUID
    project_id: UUID
    created_at: datetime


class NoteScope(str, Enum):
    PROJECT = "project"
    CHARACTER = "character"
    CONTINUITY = "continuity"


class NoteAuthor(str, Enum):
    USER = "user"
    GEMMA = "gemma"


class NoteCreate(InputModel):
    """A human-authored note. Author and provenance are set by the server."""
    scope: NoteScope
    character_id: UUID | None = None
    text: NoteText

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if (self.scope == NoteScope.CHARACTER) != (self.character_id is not None):
            raise ValueError("Character notes require a character; other notes must not specify one.")
        return self


class NoteEdit(InputModel):
    text: NoteText


class NoteRecord(NoteCreate):
    id: UUID
    project_id: UUID
    author: NoteAuthor
    source_scene_id: UUID | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def check_provenance(self) -> Self:
        if (self.author == NoteAuthor.GEMMA) != (self.source_scene_id is not None):
            raise ValueError("Gemma notes require scene provenance; user notes do not.")
        return self


# An empty direction is unspecified, not a claim that nobody knows anything.
DirectionText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=50000)]


class SceneCharacterDirection(InputModel):
    """Scene-specific creative direction, never a change to a character profile."""
    character_id: UUID
    objective: DirectionText = ""
    knowledge: DirectionText = ""
    must_not_know: DirectionText = ""
    discoveries: DirectionText = ""
    additional_direction: DirectionText = ""


class AudienceDirection(InputModel):
    """Viewer knowledge in screenplay order, independent of character knowledge."""
    prior_knowledge: DirectionText = ""
    beliefs_or_suspicions: DirectionText = ""
    revelations: DirectionText = ""
    withheld_information: DirectionText = ""
    emotional_progression: DirectionText = ""


class SceneBrief(InputModel):
    """Human creative direction; the Director will infer technical craft decisions."""
    title: Title
    outline: NoteText
    # Retained for archived runs; the ChatGPT studio does not require or use it.
    target_words: int = Field(default=500, ge=1, le=30000, strict=True)
    character_ids: list[UUID] = Field(default_factory=list, max_length=200)
    goal: DirectionText = ""
    notes: str = Field(default="", max_length=500_000)
    conflict: DirectionText = ""  # optional author override; Director derives tension
    outcome: str = Field(default="", max_length=50000)
    setting: str = Field(default="", max_length=2000)
    creative_instructions: str = Field(default="", max_length=50000)
    character_knowledge: DirectionText = ""
    audience_knowledge: DirectionText = ""
    character_directions: list[SceneCharacterDirection] = Field(default_factory=list, max_length=200)
    audience_direction: AudienceDirection = Field(default_factory=AudienceDirection)
    restrictions: DirectionText = ""

    @model_validator(mode="after")
    def unique_characters(self) -> Self:
        if len(set(self.character_ids)) != len(self.character_ids):
            raise ValueError("Select each character only once.")
        directed = [direction.character_id for direction in self.character_directions]
        if len(set(directed)) != len(directed):
            raise ValueError("Each character may have only one scene direction.")
        if not set(directed).issubset(self.character_ids):
            raise ValueError("Scene direction may only refer to selected characters.")
        return self


class SceneRecord(SceneBrief):
    id: UUID
    project_id: UUID
    position: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime


class SavedSceneContext(InputModel):
    """Latest saved text, with provenance; a draft is not automatically story canon."""
    scene_id: UUID
    source: Literal["human_workspace", "generated_draft"]
    screenplay: str
    document_version: int | None = None
    source_job_id: UUID | None = None
    draft_number: int | None = None
    dialogue_areas: int | None = None
    completed_dialogue_areas: int | None = None


KnowledgeState = Literal["knows", "partial", "suspects", "false_belief", "unaware", "unknown"]


class KnowledgeEntry(InputModel):
    """One author-confirmed epistemic observation; absence means untracked."""
    fact: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    holder: Literal["audience", "character"]
    character_id: UUID | None = None
    # If present, the entry describes the holder's perception of another
    # character's knowledge of the fact, not the holder's own knowledge of it.
    about_character_id: UUID | None = None
    phase: Literal["before", "after"]
    state: KnowledgeState
    # Holder's certainty and the other character's perceived state are distinct.
    perceived_state: KnowledgeState | None = None
    detail: DirectionText = ""

    @model_validator(mode="after")
    def validate_holder(self) -> Self:
        if (self.holder == "character") != (self.character_id is not None):
            raise ValueError("A character holder requires exactly one character ID")
        if self.character_id is not None and self.character_id == self.about_character_id:
            raise ValueError("Use direct knowledge for a character's own knowledge")
        if self.perceived_state is not None and self.about_character_id is None:
            raise ValueError("A perceived state requires another character")
        if (self.state in ("partial", "false_belief") or self.perceived_state in ("partial", "false_belief")) and not self.detail:
            raise ValueError("Describe the partial knowledge or false belief")
        return self


class ApprovedObservation(InputModel):
    id: UUID
    category: Literal["character", "continuity"]
    character_id: UUID | None = None
    text: NoteText
    source_review_id: UUID
    document_version: int = Field(ge=1)
    block_id: str = Field(min_length=1,max_length=100)
    quote: str = Field(min_length=1,max_length=4000)

    @model_validator(mode="after")
    def correct_scope(self) -> Self:
        if (self.category=="character") != (self.character_id is not None):
            raise ValueError("Character observations require a character; continuity observations do not")
        return self


class KnowledgeSave(InputModel):
    expected_revision: int = Field(ge=0, strict=True)
    reviewed: bool = False
    entries: list[KnowledgeEntry] = Field(default_factory=list, max_length=200)
    remove_observation_ids: list[UUID] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def unique_observations(self) -> Self:
        keys = [(e.fact.casefold(), e.holder, e.character_id, e.about_character_id, e.phase)
                for e in self.entries]
        if len(set(keys)) != len(keys):
            raise ValueError("Record only one state per fact, holder, subject and scene phase")
        return self


class KnowledgeSnapshot(InputModel):
    scene_id: UUID
    scene_position: int = Field(ge=1)
    revision: int = Field(ge=1)
    reviewed: bool
    entries: list[KnowledgeEntry]
    observations: list[ApprovedObservation] = Field(default_factory=list,max_length=200)
    source_review_id: UUID | None = None
    source_document_version: int | None = None
    updated_at: datetime


class ProjectWorkspace(BaseModel):
    project: ProjectRecord
    characters: list[CharacterRecord]
    notes: list[NoteRecord]
    scenes: list[SceneRecord]
    current_drafts: list[SavedSceneContext] = Field(default_factory=list)
    knowledge_ledger: list[KnowledgeSnapshot] = Field(default_factory=list)
