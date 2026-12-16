from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Collection = Literal["craft", "screenplays"]


class PassageLabel(BaseModel):
    """One existing taxonomy leaf and its source-specific explanation."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        """Reject whitespace-only explanations."""
        if not value.strip():
            raise ValueError("Label explanation is empty")
        return value


class PassageUnit(BaseModel):
    """Model-proposed range, labels and reason."""

    model_config = ConfigDict(extra="forbid")
    start: int = Field(ge=1, strict=True)
    end_exclusive: int = Field(ge=2, strict=True)
    kind: Literal["passage", "exclude", "needs_review"]
    labels: list[PassageLabel] = Field(max_length=8)
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unit(self) -> "PassageUnit":
        """Reject invalid ranges, duplicate labels and labels on exclusions."""
        if self.start >= self.end_exclusive or not self.reason.strip():
            raise ValueError("Invalid range or explanation")
        ids = [label.id for label in self.labels]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate taxonomy labels")
        if self.kind == "passage":
            if not ids:
                raise ValueError("Retained passage requires labels")
        elif ids:
            raise ValueError("Excluded or review units cannot have labels")
        return self


class ClassificationAnswer(BaseModel):
    """Structured result returned by one frontier model call."""

    model_config = ConfigDict(extra="forbid")
    units: list[PassageUnit]
    review_notes: str
