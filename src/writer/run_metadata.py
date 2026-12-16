"""Human annotations identify writing experiments without changing model input."""
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from src.writer.scene_writing import Effort, WritingOptions


RunLabel = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
RunNotes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class RunAnnotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_label: RunLabel = ""
    run_notes: RunNotes = ""


class WritingSubmission(WritingOptions):
    """Keep annotations out of the reusable inference schedule and prompts."""
    assignment_effort: Effort = "high"
    run_label: RunLabel = ""
    run_notes: RunNotes = ""
