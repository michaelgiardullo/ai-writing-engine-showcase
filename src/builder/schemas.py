"""Public contracts for the integrated document Builder."""
from pydantic import BaseModel, ConfigDict, Field

from src.jobs.schemas import JobRecord


class RuntimeCheck(BaseModel):
    name: str
    ok: bool
    message: str


class BuilderRuntimeStatus(BaseModel):
    execution_enabled: bool
    ready: bool
    worker_running: bool
    message: str
    checks: list[RuntimeCheck]


class BuilderDocument(BaseModel):
    filename: str
    collection: str
    content_type: str | None = None
    size_bytes: int = Field(ge=0)
    page_count: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class BuilderSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: BuilderDocument
    job: JobRecord
    reused: bool = False
