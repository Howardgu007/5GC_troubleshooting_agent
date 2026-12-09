"""Recognize registration events in a single, bounded AMF log slice."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


MAX_LOG_BYTES = 2 * 1024 * 1024
GMM_LINE = re.compile(
    r"\[(?:INFO|WARN|ERRO|ERROR|DEBU|TRAC)\]\[AMF\]\[GMM\]"
    r"(?P<tags>(?:\[[^\]\r\n]*\])*)\s+(?P<message>.+)$",
    re.IGNORECASE,
)
UE_ID = re.compile(
    r"\[AMF_UE_NGAP_ID:\s*(?:([0-9]+)|RU:[0-9]+,AU:([0-9]+)\([^()\[\]]+\))\]",
    re.IGNORECASE,
)
EVENTS = {
    "handle registration request": "registration_request",
    "send authentication request": "authentication_request_sent",
    "handle authentication failure": "authentication_failure_received",
    "send authentication reject": "authentication_reject_sent",
    "send registration accept": "registration_accept_sent",
    "handle registration complete": "registration_complete_received",
}
RegistrationOutcome = Literal[
    "authentication_failure_observed", "registration_complete_observed",
    "registration_accept_sent", "registration_outcome_unknown",
]
OUTCOME_BY_EVENT: dict[str, RegistrationOutcome] = {
    "authentication_failure_received": "authentication_failure_observed",
    "authentication_reject_sent": "authentication_failure_observed",
    "registration_complete_received": "registration_complete_observed",
    "registration_accept_sent": "registration_accept_sent",
}
NAS_CAUSE_LINE = re.compile(r"authentication failure (?:5gmm )?cause:\s*(.+)")
NAS_CAUSES = {
    "mac failure": "mac_failure",
    "non-5g authentication unacceptable": "non_5g_authentication_unacceptable",
    "ngksi already in use": "ngksi_already_in_use",
    "synch failure": "synchronization_failure",
}
NEXT_EVIDENCE = {
    "authentication_failure_observed": "NAS 5GMM cause and correlated AUSF/UDM logs for the same AMF UE.",
    "registration_accept_sent": "Registration Complete or UE-side registration status for the same AMF UE.",
    "registration_outcome_unknown": "Later AMF events or UE-side registration status for the same AMF UE.",
}


@dataclass(frozen=True)
class Observation:
    line: int
    event: str


@dataclass(frozen=True)
class NasCauseEvidence:
    cause: str
    line: int
    failure_line: int


@dataclass(frozen=True)
class RegistrationAssessment:
    outcome: RegistrationOutcome
    observed_at: int
    nas_5gmm_cause: NasCauseEvidence | None = None

    def to_payload(self) -> dict[str, object]:
        result: dict[str, object] = {"outcome": self.outcome, "observed_at": self.observed_at}
        if cause := self.nas_5gmm_cause:
            result["nas_5gmm_cause"] = {
                "cause": cause.cause, "line": cause.line, "failure_line": cause.failure_line,
            }
        return result

    def next_evidence(self) -> str | None:
        if self.nas_5gmm_cause:
            return "Correlated AUSF/UDM logs for the same AMF UE and authentication attempt."
        return NEXT_EVIDENCE.get(self.outcome)


@dataclass(frozen=True)
class RegistrationTrace:
    observations: list[Observation]
    assessment: RegistrationAssessment
    sha256: str


def read_registration(log_path: Path) -> tuple[list[Observation], RegistrationAssessment]:
    trace = load_registration_trace(log_path)
    return trace.observations, trace.assessment


def load_registration_trace(log_path: Path) -> RegistrationTrace:
    with log_path.open("rb") as stream:
        raw_log = stream.read(MAX_LOG_BYTES + 1)
    if len(raw_log) > MAX_LOG_BYTES:
        raise ValueError("Provide an AMF log slice no larger than 2 MiB.")
    observations, assessment = _parse_registration(raw_log)
    return RegistrationTrace(observations, assessment, hashlib.sha256(raw_log).hexdigest())


def _parse_registration(raw_log: bytes) -> tuple[list[Observation], RegistrationAssessment]:
    trace = []
    nas_causes = []
    for line_number, line in enumerate(raw_log.decode("utf-8-sig").splitlines(), 1):
        match = GMM_LINE.search(line)
        if not match:
            continue
        message = match["message"].strip().casefold()
        event = EVENTS.get(message)
        cause_match = NAS_CAUSE_LINE.fullmatch(message)
        if not (event or cause_match):
            continue
        ue = UE_ID.search(match["tags"])
        amf_ue_id = (ue[1] or ue[2]) if ue else None
        if event:
            trace.append((amf_ue_id, Observation(line_number, event)))
        elif amf_ue_id is not None and cause_match and (cause := NAS_CAUSES.get(cause_match[1])):
            nas_causes.append((amf_ue_id, line_number, cause))

    requests = [entry for entry in trace if entry[1].event == "registration_request"]
    if len(requests) != 1:
        raise ValueError("Provide a log slice with exactly one AMF Handle Registration Request.")
    ue_id, request = requests[0]
    observations = [obs for ue, obs in trace if ue == ue_id and obs.line >= request.line]
    if ue_id is None and len(observations) != sum(obs.line >= request.line for _, obs in trace):
        raise ValueError("Registration Request has no UE ID in a trace with mixed UE IDs.")

    terminal = observations[-1]
    outcome = OUTCOME_BY_EVENT.get(terminal.event, "registration_outcome_unknown")
    if outcome == "registration_outcome_unknown":
        return observations, RegistrationAssessment(outcome, request.line)
    cause_evidence = None
    if outcome == "authentication_failure_observed" and ue_id is not None:
        failure = observations[-2] if terminal.event == "authentication_reject_sent" else terminal
        if failure.event == "authentication_failure_received":
            # Match only the final failed challenge, before an explicit reject if present.
            candidates = [
                (line, cause) for peer, line, cause in nas_causes
                if peer == ue_id and line > failure.line
                and (failure == terminal or line < terminal.line)
            ]
            if candidates and len({cause for _, cause in candidates}) == 1:
                line, cause = candidates[0]
                cause_evidence = NasCauseEvidence(cause, line, failure.line)
    return observations, RegistrationAssessment(outcome, terminal.line, cause_evidence)
