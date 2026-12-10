"""Execute one deterministic case or log step per leased Run task."""

import argparse
import json
import os
import time
from pathlib import Path
from typing import Literal

import psycopg
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ..case_input import CaseInput
from ..registration import load_registration_trace
from .models import WORKFLOW_REVISION, Name, sha256_json
from .worker_store import Claim, LostLeaseError, WorkerStore


class InputError(Exception):
    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class LogInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: Path
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    origin: Literal["user_supplied", "synthetic", "public_replay", "lab_capture"]


class RegisteredInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case: CaseInput
    log: LogInput | None


def inspect_step(claim: Claim) -> dict:
    if claim.workflow_revision != WORKFLOW_REVISION:
        raise InputError("unsupported_workflow_revision")
    if sha256_json(claim.payload) != claim.input_sha256:
        raise InputError("case_input_changed")
    try:
        registered = RegisteredInput.model_validate_json(json.dumps(claim.payload))
    except ValidationError as exc:
        raise InputError("invalid_case_input") from exc
    if registered.case.case_id != claim.case_id or (registered.log and not registered.log.path.is_absolute()):
        raise InputError("invalid_case_input")
    if claim.step_index == 0:
        return {"case_id": claim.case_id, "input_sha256": claim.input_sha256,
                "input_revision": claim.input_revision, "spec_version": claim.spec_version,
                "log_attached": registered.log is not None}

    if registered.log is None:
        return {"log_status": "not_attached"}
    try:
        trace = load_registration_trace(registered.log.path)
    except OSError as exc:
        raise InputError("registered_log_unavailable", retryable=True) from exc
    except ValueError as exc:
        raise InputError("invalid_registered_log") from exc
    if trace.sha256 != registered.log.sha256:
        raise InputError("registered_log_changed")
    return {
        "log_status": "parsed",
        "log_sha256": trace.sha256,
        "log_origin": registered.log.origin,
        "assessment": trace.assessment.to_payload(),
        "observation_lines": [observation.line for observation in trace.observations],
    }


def run_once(store: WorkerStore) -> dict | None:
    claim = store.claim()
    if claim is None:
        return None
    try:
        try:
            output = inspect_step(claim)
        except InputError as exc:
            store.fail(claim, exc.code, retryable=exc.retryable)
            outcome = exc.code
        else:
            store.complete(claim, output)
            outcome = "completed"
    except LostLeaseError:
        outcome = "lease_lost"
    return {"run_id": str(claim.run_id), "step": claim.step_name, "outcome": outcome}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process at most one queued step.")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args()
    if not 0.1 <= args.poll_seconds <= 60:
        parser.error("--poll-seconds must be between 0.1 and 60.")
    try:
        store = WorkerStore(
            os.environ["AGENT_RUN_WORKER_DSN"],
            TypeAdapter(Name).validate_python(os.environ["AGENT_RUN_TENANT_ID"]),
            lease_seconds=int(os.environ.get("AGENT_RUN_LEASE_SECONDS", "30")),
            max_attempts=int(os.environ.get("AGENT_RUN_MAX_ATTEMPTS", "3")),
            retry_seconds=int(os.environ.get("AGENT_RUN_RETRY_SECONDS", "5")),
        )
    except KeyError as exc:
        parser.error(f"Set {exc.args[0]} for the Worker.")
    except ValueError as exc:
        parser.error(str(exc))

    try:
        while True:
            result = run_once(store)
            if result is not None:
                print(json.dumps(result), flush=True)
            if args.once:
                return 0
            if result is None:
                time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        return 0
    except psycopg.Error as exc:
        parser.exit(1, f"Worker database command failed ({type(exc).__name__}).\n")


if __name__ == "__main__":
    raise SystemExit(main())
