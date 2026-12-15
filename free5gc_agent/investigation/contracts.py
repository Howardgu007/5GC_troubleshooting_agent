"""Contracts shared by the local API, planner and read-only tools."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
Domain = Literal["log", "source", "history"]
ResultStatus = Literal["found", "no_match", "needs_input", "forbidden", "unavailable", "invalid_result"]
RequestId = Annotated[UUID, Field(strict=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Actor(StrictModel):
    tenant: Key
    user: Key


class Material(StrictModel):
    material_id: Key
    domain: Domain
    locator: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    text: Text


class CaseInput(StrictModel):
    description: Text
    source_revision: Key
    label: Key | None = None
    materials: list[Material] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def unique_materials(self):
        ids = {item.material_id for item in self.materials}
        if len(ids) != len(self.materials):
            raise ValueError("duplicate material ID")
        return self


class RevisionInput(StrictModel):
    expected_parent_revision: RequestId
    snapshot: CaseInput


class RunInput(StrictModel):
    case_id: RequestId
    revision_id: RequestId
    profile_id: Literal["local"] = "local"
    prior_run_id: RequestId | None = None


class Objective(StrictModel):
    key: Key
    question: Text
    context_ids: list[Key] = Field(default_factory=list, max_length=8)


class Hypothesis(StrictModel):
    key: Key
    objective: Key
    explanation: Text
    supports: list[Key] = Field(min_length=1, max_length=8)
    contradicts: list[Key] = Field(default_factory=list, max_length=8)


class Search(StrictModel):
    domain: Domain
    term: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    limit: int = Field(default=3, ge=1, le=5)


class ActionBase(StrictModel):
    objective: Key
    reason: Text


class SearchAction(ActionBase):
    kind: Literal["search"]
    search: Search


class ClarifyAction(ActionBase):
    kind: Literal["request_input"]
    question: Text


class FinishAction(ActionBase):
    kind: Literal["finish"]


Action = Annotated[SearchAction | ClarifyAction | FinishAction, Field(discriminator="kind")]


class Plan(StrictModel):
    objectives: list[Objective] = Field(default_factory=list, max_length=6)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=6)
    action: Action


class ToolResult(StrictModel):
    status: ResultStatus
    material_ids: list[Key] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def status_matches_result(self):
        if bool(self.material_ids) != (self.status == "found"):
            raise ValueError("result IDs must match status")
        if len(set(self.material_ids)) != len(self.material_ids):
            raise ValueError("duplicate result IDs")
        return self
