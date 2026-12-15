"""Request and persisted Run contracts shared by the API and data store."""

import hashlib
import json
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints

from ..spec_mcp import VERSION_PATTERN


Name = Annotated[str, StringConstraints(min_length=1, max_length=128, strip_whitespace=True, pattern=r"^[^\x00]+$")]
Revision = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")]
SpecVersion = Annotated[str, StringConstraints(pattern=VERSION_PATTERN, max_length=32)]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")]
WORKFLOW_REVISION = "registration-v1"


class Identity(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: Name
    actor_id: Name


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: Name
    input_revision: Revision
    spec_version: SpecVersion


class Run(BaseModel):
    run_id: UUID
    case_id: Name
    input_revision: Revision
    spec_version: SpecVersion
    workflow_revision: Revision
    status: Literal[
        "queued", "running", "retry_wait", "awaiting_evidence", "awaiting_audit",
        "succeeded", "failed", "needs_review",
    ]
    created_at: datetime
    checkpoint_step: int
    last_error: str | None


def sha256_json(document: dict) -> str:
    content = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()
