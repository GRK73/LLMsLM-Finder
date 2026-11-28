from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator

Id = Annotated[str, StringConstraints(pattern=r"^[a-z]+_[a-zA-Z0-9_-]{1,64}$")]
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ToolName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")]
ResultStatus = Literal[
    "ok", "empty", "partial", "unavailable", "blocked", "error", "approval_required", "queued"
]
Provenance = Literal["recollection", "user_observation", "tool_observation", "hypothesis"]
ArtifactOrigin = Literal[
    "user_input",
    "archived_original",
    "published_copy",
    "reupload",
    "derived_analysis",
    "reconstructed",
    "synthetic",
    "unknown",
]
Integrity = Literal["not_checked", "invalid", "valid_container", "decode_verified", "hash_verified"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(Model):
    pass


class Budget(Model):
    max_tasks: int = Field(default=180, ge=1, le=600)
    max_attempts: int = Field(default=3, ge=1, le=5)
    max_input_bytes: int = Field(default=200 * 1024**2, ge=1, le=500 * 1024**2)
    max_depth: int = Field(default=5, ge=0, le=8)


class Scope(Model):
    allow_network: bool = True
    allow_archive_download: bool = False


class CaseCreate(Model):
    objective: NonEmpty = Field(max_length=4000)
    media_type: Literal[
        "unknown", "video", "audio", "image", "game", "website", "community", "software", "file"
    ] = "unknown"
    locale: str = Field(default="ko-KR", pattern=r"^[a-zA-Z0-9-]{2,32}$")
    scope: Scope = Field(default_factory=Scope)
    budget: Budget = Field(default_factory=Budget)


class Case(CaseCreate):
    id: Id
    created_at: datetime


class ClueCreate(Model):
    type: Literal["text", "title", "url", "video_id", "package", "filename", "hash"]
    value: str = Field(min_length=1, max_length=8000)
    provenance: Provenance = "recollection"
    evidence_ids: list[Id] = Field(default_factory=list, max_length=50)

    @field_validator("value")
    @classmethod
    def preserve_original(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("단서를 입력하세요.")
        return value


class Clue(ClueCreate):
    id: Id
    case_id: Id
    created_at: datetime


class Artifact(Model):
    id: Id
    case_id: Id
    filename: str
    mime: str
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin: ArtifactOrigin
    parent_id: Id | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    created_at: datetime


class Evidence(Model):
    id: Id
    case_id: Id
    kind: str
    observation: str
    source_url: str | None = None
    artifact_id: Id | None = None
    task_id: Id | None = None
    locator: dict[str, JsonValue] = Field(default_factory=dict)
    origin_group: str | None = None
    retrieved_at: datetime


class Candidate(Model):
    id: Id
    case_id: Id
    label: NonEmpty
    edition: str | None = None
    artifact_id: Id | None = None
    identity_status: Literal["unknown", "hypothesis", "probable", "confirmed", "rejected"] = (
        "hypothesis"
    )
    availability_status: Literal[
        "not_searched",
        "not_found_within_scope",
        "metadata_only",
        "thumbnail_only",
        "partial_media",
        "full_media",
        "blocked",
        "unknown",
    ] = "not_searched"
    integrity_status: Integrity = "not_checked"
    evidence_ids: list[Id] = Field(default_factory=list)
    verification: dict[str, JsonValue] = Field(default_factory=dict)


class ToolRequest(Model):
    schema_version: Literal[1] = 1
    case_id: Id | None = None
    tool: ToolName
    args: dict[str, JsonValue] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    dry_run: bool = False


class ToolError(Model):
    code: str
    message: str
    retryable: bool = False


class ToolResult(Model):
    schema_version: Literal[1] = 1
    task_id: Id | None = None
    status: ResultStatus = "ok"
    provider: str = "local"
    items: list[dict[str, JsonValue]] = Field(default_factory=list)
    artifact_ids: list[Id] = Field(default_factory=list)
    next_cursor: str | None = None
    coverage: dict[str, JsonValue] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    metrics: dict[str, int] = Field(default_factory=dict)
    error: ToolError | None = None


class Run(Model):
    id: Id
    case_id: Id
    mode: Literal["deterministic", "offline"] = "deterministic"
    state: Literal["active", "paused", "cancelled", "complete", "partial"]
    created_at: datetime


class Task(Model):
    id: Id
    run_id: Id
    case_id: Id
    state: Literal[
        "queued", "running", "succeeded", "empty", "retry_wait", "blocked", "failed", "cancelled"
    ]
    request: ToolRequest
    attempts: int
    depth: int
    parent_task_id: Id | None = None
    result: ToolResult | None = None
