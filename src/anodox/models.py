"""Wire schemas. Everything an agent sends is untrusted input: unknown fields are
rejected, types are strict, and sizes are capped."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
)

from anodox.config import NAME_RE

MAX_BODY_BYTES = 128 * 1024
MAX_INSTRUCTION_CHARS = 8_000
MAX_PAYLOAD_BYTES = 32 * 1024
MAX_RESULT_BYTES = 64 * 1024
MAX_CONTEXT_BYTES = 64 * 1024
HARD_MAX_DEPTH = 10

Name = Annotated[str, StringConstraints(strict=True, pattern=NAME_RE.pattern)]


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _capped_json(value: Any, limit: int, what: str) -> Any:
    if len(json.dumps(value, separators=(",", ":")).encode()) > limit:
        raise ValueError(f"{what} exceeds {limit} bytes")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DispatchRequest(_Strict):
    capability: Name
    instruction: StrictStr = Field(min_length=1, max_length=MAX_INSTRUCTION_CHARS)
    payload: dict[str, Any] = Field(default_factory=dict)
    requires_approval: StrictBool = False
    depth: StrictInt = Field(0, ge=0, le=HARD_MAX_DEPTH)
    max_depth: StrictInt = Field(3, ge=1, le=HARD_MAX_DEPTH)
    deadline: AwareDatetime | None = None
    parent_task_id: UUID | None = None

    @field_validator("payload")
    @classmethod
    def _payload_size(cls, v: dict[str, Any]) -> dict[str, Any]:
        return _capped_json(v, MAX_PAYLOAD_BYTES, "payload")


class Task(_Strict):
    """The task document published on anodox.tasks.<capability>."""

    task_id: str
    capability: str
    instruction: str
    payload: dict[str, Any]
    requires_approval: bool
    depth: int
    max_depth: int
    created_by: str
    created_at: str
    deadline: str | None
    parent_task_id: str | None = None


class ClaimRequest(_Strict):
    capability: Name
    wait_seconds: float = Field(0, ge=0, le=20)


class ReportRequest(_Strict):
    status: Literal["running", "done", "failed"]
    result: dict[str, Any] | None = None
    error: StrictStr | None = Field(None, max_length=2_000)

    @field_validator("result")
    @classmethod
    def _result_size(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if v is None else _capped_json(v, MAX_RESULT_BYTES, "result")


class ReasonRequest(_Strict):
    reason: StrictStr = Field("", max_length=1_000)


class HeartbeatRequest(_Strict):
    host: StrictStr = Field("", max_length=255)


class ContextPut(_Strict):
    value: StrictStr = Field(max_length=MAX_CONTEXT_BYTES)
    ttl_seconds: StrictInt = Field(86_400, ge=1, le=7 * 86_400)
