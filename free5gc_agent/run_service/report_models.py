"""Immutable report views and evidence withdrawal contracts."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .evidence import Evidence, EvidenceDomain
from .models import IdempotencyKey


AuditStatus = Literal["references_verified", "needs_review"]
DOMAINS: tuple[EvidenceDomain, ...] = ("log", "spec", "source", "history")


class WithdrawalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: IdempotencyKey
    expected_revision: int = Field(ge=0, strict=True)
    reason: Annotated[str, StringConstraints(min_length=1, max_length=512, strip_whitespace=True, pattern=r"^[^\x00]+$")]


class Withdrawal(BaseModel):
    evidence_id: UUID
    operation_id: IdempotencyKey
    evidence_revision: int
    reason: str
    withdrawn_by: str
    withdrawn_at: datetime
    affected_versions: list[int]


@dataclass(frozen=True)
class ReviewSnapshot:
    run_id: UUID
    case_id: str
    input_revision: str
    input_sha256: str
    spec_version: str
    workflow_revision: str
    evidence_revision: int
    payload: dict
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class ClaimDraft:
    evidence_id: UUID
    summary: str


@dataclass(frozen=True)
class ReportDraft:
    source_checks: dict[EvidenceDomain, str]
    claims: tuple[ClaimDraft, ...]

    @property
    def audit_status(self) -> AuditStatus:
        verified = all(self.source_checks.get(domain) == "verified" for domain in DOMAINS)
        return "references_verified" if verified else "needs_review"


class ReportClaim(BaseModel):
    evidence_id: UUID
    domain: EvidenceDomain
    evidence_status: Literal["active", "withdrawn"]
    summary: str | None


class ReportVersion(BaseModel):
    version: int
    evidence_revision: int
    audit_status: AuditStatus
    status: AuditStatus
    source_checks: dict[EvidenceDomain, str]
    claims: list[ReportClaim]
    created_at: datetime
    root_cause: Literal["undetermined"] = "undetermined"
