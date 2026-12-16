"""Validate and project original classification records; never import summaries."""
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field, model_validator
from src.classification.schemas import Collection, PassageLabel
from src.embedding.passages import explanation_text


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def identity(parts: list) -> str:
    return digest(json.dumps(parts, ensure_ascii=False, separators=(",", ":")))


class KnowledgePassage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    collection: Collection
    source: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    start: int = Field(ge=1)
    end_exclusive: int = Field(ge=2)
    start_page_line: tuple[int, int]
    end_exclusive_page_line: tuple[int, int] | None
    text: str = Field(min_length=1)
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1)
    labels: list[PassageLabel] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def verify_integrity(self):
        if self.start >= self.end_exclusive or not self.text.strip() or not self.reason.strip():
            raise ValueError("Invalid retained passage")
        if digest(self.text) != self.text_sha256:
            raise ValueError("Passage text hash mismatch")
        if len({label.id for label in self.labels}) != len(self.labels):
            raise ValueError("Duplicate taxonomy IDs")
        if min(self.start_page_line) < 1 or (
            self.end_exclusive_page_line is not None and
            (min(self.end_exclusive_page_line) < 1 or self.end_exclusive_page_line <= self.start_page_line)
        ):
            raise ValueError("Invalid page provenance")
        return self

    @property
    def document_id(self):
        return identity([self.collection, self.source, self.source_sha256])

    @property
    def passage_id(self):
        return identity([self.document_id, self.start, self.end_exclusive, self.text_sha256])

    @property
    def embedding_text(self):
        return explanation_text({"kind": "passage", **self.model_dump()})

    @classmethod
    def from_classified(cls, record: dict, taxonomy: dict[str, str]):
        if record["kind"] != "passage":
            raise ValueError("Only retained passages belong in knowledge storage")
        value = cls.model_validate({key: record[key] for key in cls.model_fields})
        if any(label.id not in taxonomy for label in value.labels):
            raise ValueError("Unknown taxonomy ID")
        return value
