"""Search local historical case summaries and make applicability explicit."""

import hashlib
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator

from .case_input import CaseInput
from .registration import NAS_CAUSES, RegistrationAssessment


MAX_CORPUS_BYTES = 1024 * 1024
QUERY_LIMIT = 96
RESULT_LIMIT = 3
HISTORY_IMPLEMENTATION = "free5gc"
KNOWN_CAUSE_TERMS = {cause: text for text, cause in NAS_CAUSES.items()}
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*|[\u3400-\u9fff]+")


class CaseSource(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    url: AnyHttpUrl
    locator: str = Field(min_length=1, max_length=512)

    @field_validator("url")
    @classmethod
    def validate_public_reference(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        if value.scheme != "https" or value.username is not None or value.password is not None:
            raise ValueError("Historical sources need an HTTPS URL without credentials.")
        return value


class HistoricalCase(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=64)
    implementation: Literal["free5gc", "open5gs"]
    version: str | None = None
    stage: Literal["registration", "authentication", "session_establishment", "session_release",
                   "user_plane", "management"]
    authentication_protocol: Literal["5gs_nas", "wlan_eap"] | None = None
    nas_cause: str | None = None
    evidence_date: date
    title: str = Field(min_length=1, max_length=512)
    observed: str = Field(min_length=1, max_length=4096)
    anchors: list[str] = Field(max_length=32)
    resolution: str | None = None
    evidence_status: Literal["unresolved", "reported_recovery", "partial_recovery", "hypothesis_only",
                             "patch_retested", "released_fix"]
    fixed_version: str | None = None
    limit: str = Field(min_length=1, max_length=2048)
    source: list[CaseSource] = Field(min_length=1, max_length=8)


@dataclass(frozen=True)
class HistoryLookup:
    status: Literal["found", "empty", "unavailable", "invalid_corpus"]
    error: str | None = None
    corpus_sha256: str | None = None
    evidence: list[dict[str, object]] = field(default_factory=list)


def _tokens(text: str) -> list[str]:
    terms = []
    for token in TOKEN.findall(unicodedata.normalize("NFKC", text)):
        if token.isascii() or len(token) == 1:
            terms.append(token.casefold())
        else:
            terms.extend(token[index:index + 2] for index in range(len(token) - 1))
    return list(dict.fromkeys(terms))


def parse_history_corpus(raw: bytes) -> dict[int, HistoricalCase]:
    rows = {}
    ids = set()
    for line, entry in enumerate(raw.decode("utf-8-sig").splitlines(), 1):
        if not entry.strip():
            continue
        card = HistoricalCase.model_validate_json(entry)
        if card.id in ids:
            raise ValueError("Duplicate historical case ID.")
        rows[line] = card
        ids.add(card.id)
    return rows


def _rank(rows: dict[int, HistoricalCase], terms: list[str], stage: str | None) -> list[int]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE VIRTUAL TABLE history USING fts5("
            "implementation UNINDEXED, stage UNINDEXED, title, observed, anchors, tokenize='unicode61')"
        )
        db.executemany(
            "INSERT INTO history(rowid, implementation, stage, title, observed, anchors) VALUES (?, ?, ?, ?, ?, ?)",
            (
                (line, card.implementation, card.stage, " ".join(_tokens(card.title)),
                 " ".join(_tokens(card.observed)), " ".join(_tokens(" ".join(card.anchors))))
                for line, card in rows.items()
            ),
        )
        expression = " OR ".join(f'"{term}"' for term in terms)
        return [
            row[0] for row in db.execute(
                "SELECT rowid FROM history WHERE history MATCH ? AND implementation = ? "
                "AND (? IS NULL OR stage = ?) ORDER BY bm25(history, 0, 0, 2.0, 1.0, 3.0), rowid LIMIT ?",
                (expression, HISTORY_IMPLEMENTATION, stage, stage, RESULT_LIMIT),
            )
        ]


def check_history_applicability(
    card: HistoricalCase, version: str | None, stage: str | None, nas_cause: str | None,
) -> dict[str, object]:
    conflicts = []
    gaps = []
    if version is None:
        gaps.append("current_version_unknown")
    if card.version is None:
        gaps.append("historical_version_unknown")
    elif version is not None and card.version.removeprefix("v") != version.removeprefix("v"):
        conflicts.append("software_version_mismatch")

    if stage is None:
        gaps.append("current_authentication_not_observed")
    elif card.authentication_protocol is None:
        gaps.append("historical_authentication_protocol_unknown")
    elif card.authentication_protocol != "5gs_nas":
        conflicts.append("authentication_protocol_mismatch")

    if nas_cause is None:
        gaps.append("current_nas_cause_unknown")
    elif card.nas_cause is None:
        gaps.append("historical_nas_cause_unknown")
    elif card.nas_cause != nas_cause:
        conflicts.append("nas_cause_mismatch")

    if conflicts:
        return {"status": "not_applicable", "reasons": conflicts}
    if gaps:
        return {"status": "reference_only", "reasons": gaps}
    return {"status": "applicable", "reasons": []}


def history_query_context(
    case: CaseInput, assessment: RegistrationAssessment | None,
) -> tuple[str | None, str | None, str]:
    stage = "authentication" if assessment and assessment.outcome == "authentication_failure_observed" else None
    cause = assessment.nas_5gmm_cause if assessment else None
    nas_cause = cause.cause if cause else None
    observed_terms = KNOWN_CAUSE_TERMS.get(nas_cause or "", "")
    return stage, nas_cause, f"{observed_terms} {case.description}".strip()


def lookup_history(path: Path, case: CaseInput, assessment: RegistrationAssessment | None) -> HistoryLookup:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CORPUS_BYTES + 1)
    except OSError:
        return HistoryLookup("unavailable", error="HISTORY_FILE_UNREADABLE")
    if len(raw) > MAX_CORPUS_BYTES:
        return HistoryLookup("invalid_corpus", error="HISTORY_FILE_TOO_LARGE")
    try:
        rows = parse_history_corpus(raw)
    except ValueError:
        return HistoryLookup("invalid_corpus", error="HISTORY_RECORD_INVALID")

    corpus_sha256 = hashlib.sha256(raw).hexdigest()
    stage, nas_cause, query_text = history_query_context(case, assessment)
    terms = _tokens(query_text)[:QUERY_LIMIT]
    if not terms or not rows:
        return HistoryLookup("empty", corpus_sha256=corpus_sha256)
    try:
        ranked = _rank(rows, terms, stage)
    except sqlite3.Error:
        return HistoryLookup("unavailable", error="HISTORY_SEARCH_UNAVAILABLE", corpus_sha256=corpus_sha256)
    evidence = [
        {
            "corpus_line": line,
            "case": rows[line].model_dump(mode="json", exclude_none=True),
            "applicability": check_history_applicability(rows[line], case.software_version, stage, nas_cause),
        }
        for line in ranked
    ]
    return HistoryLookup("found" if evidence else "empty", corpus_sha256=corpus_sha256, evidence=evidence)
