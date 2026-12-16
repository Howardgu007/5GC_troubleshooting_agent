"""Execute one persisted phase of the generic investigation loop."""

import json
from copy import deepcopy
from time import monotonic

from pydantic import ValidationError

from .contracts import Plan, Search, ToolResult
from .planner import Planner, PlannerUnavailable
from .store import Job, RunStore
from .tools import TOOL_VERSION, SealedMaterialTool, observation, sources_needing_input


def _plan_context(job: Job) -> dict:
    return {
        "case": {
            "description": job.snapshot.description,
            "label": job.snapshot.label,
            "source_revision": job.snapshot.source_revision,
            "available_domains": sorted({item.domain for item in job.snapshot.materials}),
        },
        "objectives": job.state["objectives"],
        "hypotheses": job.state["hypotheses"],
        "observations": job.state["observations"],
        "sources_needing_input": sources_needing_input(job.state["observations"]),
        "context_tokens": job.manifest["limits"]["context_tokens"],
    }


def _apply_plan(state: dict, plan: Plan) -> None:
    observations = {item["id"]: item for item in state["observations"]}
    objectives = state["objectives"]
    updates = {item.key for item in plan.objectives}
    if len(updates) != len(plan.objectives) or len(objectives.keys() | updates) > 6:
        raise ValueError("objective_count")
    for objective in plan.objectives:
        if not set(objective.context_ids) <= observations.keys():
            raise ValueError("unknown_observation")
        objectives[objective.key] = objective.model_dump()
    if plan.action.objective not in objectives:
        raise ValueError("unknown_objective")

    hypotheses = state["hypotheses"]
    updates = {item.key for item in plan.hypotheses}
    if len(updates) != len(plan.hypotheses) or len(hypotheses.keys() | updates) > 6:
        raise ValueError("hypothesis_count")
    for hypothesis in plan.hypotheses:
        evidence = {
            item["id"] for row in observations.values() if row["objective"] == hypothesis.objective
            for item in row["evidence"]
        }
        old = hypotheses.get(hypothesis.key)
        if old and old["objective"] != hypothesis.objective:
            raise ValueError("hypothesis_objective_changed")
        if hypothesis.objective not in objectives or not set(hypothesis.supports + hypothesis.contradicts) <= evidence:
            raise ValueError("unknown_evidence")
        if set(hypothesis.supports) & set(hypothesis.contradicts):
            raise ValueError("ambiguous_evidence")
        hypotheses[hypothesis.key] = hypothesis.model_dump()


def _request_material(state: dict, objective: str, domain: str, reason: str) -> None:
    questions = {
        "log": "Provide an authorized log or trace for this incident, including the attempt identifier and time window.",
        "source": "Provide a relevant source excerpt for this objective, with its commit and path.",
        "history": "Provide an applicable historical case for this objective, with its source and software version.",
    }
    state["clarification"] = {"objective": objective, "reason": reason, "question": questions[domain]}


class Worker:
    def __init__(self, store: RunStore, planner: Planner, tools: SealedMaterialTool | None = None):
        self.store, self.planner = store, planner
        self.tools = tools if tools is not None else SealedMaterialTool()

    @staticmethod
    def _elapsed(start: float) -> int:
        return round((monotonic() - start) * 1000)

    def once(self) -> bool:
        job = self.store.claim(self.planner.binding, TOOL_VERSION)
        if job is None:
            return False
        start = monotonic()
        if not self.store.dispatch(job):
            return True
        if job.kind == "plan":
            self._plan(job, start)
        else:
            self._search(job, start)
        return True

    def _plan(self, job: Job, start: float):
        context = _plan_context(job)
        limits = job.manifest["limits"]
        if len(json.dumps(context, ensure_ascii=False).encode()) > limits["context_tokens"] * 2:
            self.store.complete(job, state=job.state, record={"status": "context_limit"},
                                elapsed_ms=self._elapsed(start), tokens=(0, 0),
                                status="stopped", reason="context_limit")
            return
        try:
            completion = self.planner.propose(context, timeout=job.timeout, output_tokens=limits["output_tokens"])
        except (PlannerUnavailable, TimeoutError, OSError):
            self.store.complete(job, state=job.state, record={"status": "model_usage_unknown"},
                                elapsed_ms=self._elapsed(start), tokens=None, unknown=True,
                                status="stopped", reason="model_usage_unknown")
            return
        tokens = (completion.input_tokens, completion.output_tokens)
        if any(type(n) is not int or n < 0 for n in tokens):
            self.store.complete(job, state=job.state, record={"status": "model_usage_unknown"},
                                elapsed_ms=self._elapsed(start), tokens=None, unknown=True,
                                status="stopped", reason="model_usage_unknown")
            return
        if tokens[0] > limits["context_tokens"] or tokens[1] > limits["output_tokens"]:
            self.store.complete(job, state=job.state, record={"status": "model_budget_overrun"},
                                elapsed_ms=self._elapsed(start), tokens=tokens,
                                status="stopped", reason="model_budget_overrun")
            return

        state = deepcopy(job.state)
        try:
            if len(completion.output) > 16000:
                raise ValueError("response_too_large")
            plan = Plan.model_validate_json(completion.output)
            _apply_plan(state, plan)
        except (ValidationError, ValueError):
            self.store.complete(job, state=job.state, record={"status": "invalid_plan"},
                                elapsed_ms=self._elapsed(start), tokens=tokens,
                                status="stopped", reason="invalid_plan")
            return
        action = plan.action
        record = {"plan": plan.model_dump(), "based_on": [item["id"] for item in job.state["observations"]]}
        next_kind, payload, reason, status = None, None, None, "completed"
        observations = [row for row in state["observations"] if row["objective"] == action.objective]
        has_incident_log = any(item["domain"] == "log" for row in observations for item in row["evidence"])
        if action.kind == "search":
            domain = action.search.domain
            query = action.search.model_dump()
            previous = observations[-1] if observations else None
            if domain in context["sources_needing_input"].get(action.objective, []):
                reason = "source_needs_input"
            elif any(row["query"] == query for row in observations):
                reason = "repeated_search"
            elif (previous and previous["query"]["domain"] == domain and previous["status"] == "found"
                  and previous.get("new_evidence_ids") == []):
                reason = "no_new_evidence"
            elif len(state["observations"]) >= limits["max_searches"]:
                reason = "search_budget"
            if reason:
                requested_domain = domain if has_incident_log or reason == "source_needs_input" else "log"
                _request_material(state, action.objective, requested_domain, reason)
                status = "awaiting_input"
                record["rejected_action"] = reason
            else:
                next_kind = "search"
                payload = {"objective": action.objective, "query": query}
        elif action.kind == "request_input":
            state["clarification"] = {
                "objective": action.objective, "question": action.question, "reason": action.reason,
            }
            status, reason = "awaiting_input", "needs_input"
        elif not has_incident_log:
            status, reason = "awaiting_input", "incident_log_needed"
            _request_material(state, action.objective, "log", reason)
        self.store.complete(job, state=state, record=record, elapsed_ms=self._elapsed(start),
                            tokens=tokens, next_kind=next_kind, payload=payload, status=status, reason=reason)

    def _search(self, job: Job, start: float):
        request = Search.model_validate(job.payload["query"])
        try:
            result = self.tools.search(job.snapshot, request, timeout=job.timeout)
        except (OSError, TimeoutError):
            result = ToolResult(status="unavailable")
        except (ValidationError, ValueError):
            result = ToolResult(status="invalid_result")
        observed = observation(job.snapshot, request, result, job.operation, job.payload["objective"])
        state = deepcopy(job.state)
        prior_evidence = {}
        for row in state["observations"]:
            if row["objective"] == observed["objective"]:
                for item in row["evidence"]:
                    prior_evidence.setdefault(item["material_id"], item)
        observed["new_evidence_ids"] = [
            item["id"] for item in observed["evidence"] if item["material_id"] not in prior_evidence
        ]
        observed["evidence"] = [
            prior_evidence.get(item["material_id"], item) for item in observed["evidence"]
        ]
        state["observations"].append(observed)
        self.store.complete(job, state=state, record=observed, elapsed_ms=self._elapsed(start),
                            tokens=(0, 0), next_kind="plan")
