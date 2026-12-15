"""Explicitly summarize one audited Run under its tenant's model budget."""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from uuid import UUID

import httpx2
import psycopg

from ..ollama_summary import OllamaClient, SummaryContext, SummaryError, SummarySelection
from ..registration import Observation
from ..spec_mcp import endpoint
from .evidence_collection import log_assessment
from .model_usage import ModelUsageStore, Reservation, SummaryTarget
from .models import sha256_json


logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 16 * 1024


@dataclass(frozen=True)
class ModelProfile:
    url: str
    model: str
    digest: str
    context_tokens: int
    output_tokens: int
    timeout: int

    @classmethod
    def from_environment(cls) -> "ModelProfile | None":
        keys = ("AGENT_RUN_MODEL_URL", "AGENT_RUN_MODEL_TAG", "AGENT_RUN_MODEL_DIGEST",
                "AGENT_RUN_MODEL_CONTEXT_TOKENS", "AGENT_RUN_MODEL_OUTPUT_TOKENS")
        values = [os.environ.get(key, "") for key in keys]
        if not any(values):
            return None
        if not all(values):
            raise ValueError("Configure model URL, tag, digest, context tokens and output tokens together.")
        url, model, raw_digest, context, output = values
        digest = raw_digest.removeprefix("sha256:").lower()
        timeout = int(os.environ.get("AGENT_RUN_MODEL_TIMEOUT_SECONDS", "30"))
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Set AGENT_RUN_MODEL_DIGEST to the installed Ollama model's SHA-256 digest.")
        if not 1 <= int(output) <= int(context) <= 65536 or not 1 <= timeout <= 180:
            raise ValueError("Set positive output and context token limits up to 65536 and a 1–180 second timeout.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_:-]{0,127}", model):
            raise ValueError("Configure an installed Ollama model tag for managed summaries.")
        return cls(endpoint(url), model, digest, int(context), int(output), timeout)


def _result(store: ModelUsageStore, target: SummaryTarget, context: SummaryContext, result: dict) -> dict:
    selection = result.pop("selection", None)
    if store.target(target.run_id, target.version) != target:
        return {**result, "status": "report_unavailable"}
    if result["status"] in ("settled", "usage_unknown"):
        result["usage_source"] = "provider_reported" if result["status"] == "settled" else "unknown"
        if selection is not None:
            result["status"] = "generated"
            result["explanation"] = context.render(SummarySelection.model_validate(selection)).model_dump()
        elif result["status"] == "settled":
            result["status"] = "invalid_response"
    return result


async def _submit(
    store: ModelUsageStore, target: SummaryTarget, context: SummaryContext, profile: ModelProfile,
) -> dict:
    async with httpx2.AsyncClient(trust_env=False, follow_redirects=False) as http:
        client = OllamaClient(http, profile.url, profile.model)
        request = context.request(client.model, num_ctx=profile.context_tokens, num_predict=profile.output_tokens)
        size = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > MAX_REQUEST_BYTES:
            return {"status": "model_request_too_large"}
        input_hash = sha256_json(request)
        profile_hash = sha256_json({"digest": profile.digest, "url": profile.url, "request_sha256": input_hash})
        for _ in range(2):
            result = store.reserve(target, input_hash=input_hash, profile_hash=profile_hash,
                                   model=client.model, digest=profile.digest, estimate=(size + 3) // 4,
                                   input_limit=profile.context_tokens, output_limit=profile.output_tokens)
            if not isinstance(result, Reservation):
                return _result(store, target, context, result)
            try:
                async with asyncio.timeout(5):
                    offered = await client.local_model()
                digest = str(offered.get("digest", "")).removeprefix("sha256:").lower()
                if digest != profile.digest:
                    raise SummaryError("unavailable", "MODEL_DIGEST_MISMATCH")
            except (httpx2.HTTPError, OSError, KeyError, TypeError, ValueError) as exc:
                reason = exc.code if isinstance(exc, SummaryError) else "MODEL_PREFLIGHT_FAILED"
                store.release(result, reason)
                return {"status": "model_unavailable", "reason": reason, "attempt_id": str(result.attempt_id)}
            decision = store.dispatch(target, result, profile.timeout)
            if decision == "window_changed":
                continue
            if decision != "dispatched":
                return {"status": decision, "attempt_id": str(result.attempt_id)}
            return await _generate(store, target, context, client, profile, request, result)
    return {"status": "window_changed"}


async def _generate(
    store: ModelUsageStore, target: SummaryTarget, context: SummaryContext, client: OllamaClient,
    profile: ModelProfile, request: dict, reservation: Reservation,
) -> dict:
    counts = None
    selection = None
    try:
        async with asyncio.timeout(profile.timeout):
            answer = await client.chat(request, timeout=profile.timeout)
        values = (answer.get("prompt_eval_count"), answer.get("eval_count"))
        if answer.get("done") is True and all(type(value) is int and 0 <= value <= 2**31 - 1 for value in values):
            counts = values
        selection = context.select(answer).model_dump()
        reason = "MISSING_MODEL_USAGE" if counts is None else None
    except (TimeoutError, httpx2.TimeoutException):
        reason = "MODEL_TIMEOUT"
    except (httpx2.HTTPError, OSError):
        reason = "MODEL_TRANSPORT_FAILED"
    except (KeyError, TypeError, ValueError) as exc:
        reason = exc.code if isinstance(exc, SummaryError) else "INVALID_MODEL_RESPONSE"
    try:
        settled = store.settle(reservation, counts, selection, reason)
    except psycopg.OperationalError:
        # The first transaction may already have committed. Retry only the same settlement.
        settled = store.settle(reservation, counts, selection, reason)
    return _result(store, target, context, {**settled, "attempt_id": str(reservation.attempt_id)})


def summarize_run(store: ModelUsageStore, run_id: UUID, version: int, profile: ModelProfile | None) -> dict:
    identity = {"run_id": str(run_id), "report_version": version}
    if profile is None:
        return {**identity, "status": "model_disabled"}
    try:
        target = store.target(run_id, version)
        if target is None:
            return {**identity, "status": "report_unavailable"}
        assessment = log_assessment(target.log)
        if assessment is None:
            return {**identity, "status": "report_unavailable"}
        observations = [Observation(line=item["line"], event=item["event"]) for item in target.log["observations"]]
        context = SummaryContext(observations, assessment, target.specification)
        return {**identity, **asyncio.run(_submit(store, target, context, profile))}
    except psycopg.Error as exc:
        logger.warning("model_budget_database_unavailable kind=%s", type(exc).__name__)
        return {**identity, "status": "budget_unavailable"}
