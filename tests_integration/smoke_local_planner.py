"""Run the pinned local planner against paired synthetic observations."""

import json
import os
from copy import deepcopy

from free5gc_agent.investigation.contracts import Plan
from free5gc_agent.investigation.planner import LocalOllama
from free5gc_agent.investigation.tools import sources_needing_input


def main():
    planner = LocalOllama(
        os.environ["AMF_INVESTIGATION_OLLAMA_ORIGIN"],
        os.environ["AMF_INVESTIGATION_MODEL"],
        os.environ["AMF_INVESTIGATION_MODEL_DIGEST"],
    )
    print(json.dumps({"binding": planner.binding}, ensure_ascii=False), flush=True)
    initial = {
        "case": {
            "description": "An AMF signaling transaction stopped after a dispatch event. Investigate what to inspect next.",
            "label": None,
            "source_revision": "synthetic-observation-pair",
            "available_domains": ["log", "source"],
        },
        "objectives": {"case": {"key": "case", "question": "Investigate why this signaling transaction stopped.",
                                "context_ids": []}},
        "hypotheses": {},
        "observations": [],
        "sources_needing_input": {},
        "context_tokens": 8192,
    }

    def propose(name, context):
        completion = planner.propose(context, timeout=60, output_tokens=1024)
        plan = Plan.model_validate_json(completion.output)
        print(json.dumps({
            "sample": name,
            "plan": plan.model_dump(),
            "input_tokens": completion.input_tokens,
            "output_tokens": completion.output_tokens,
        }, ensure_ascii=False), flush=True)
        return plan

    first = propose("initial", initial)
    state = {**initial, "objectives": initial["objectives"] | {item.key: item.model_dump() for item in first.objectives}}
    assert first.action.objective in state["objectives"], "planner omitted the referenced objective"
    assert first.action.kind == "search" and first.action.search.domain == "log", "initial log query expected"
    base = {
        "id": "obs-2", "objective": first.action.objective,
        "query": first.action.search.model_dump(),
    }
    with_log = deepcopy(state)
    missing = deepcopy(state)
    with_log["observations"] = [{**base, "status": "found", "evidence": [{
        "id": "e-2-1", "domain": "log", "locator": "synthetic.log:12",
        "text": "attempt X: dispatched; received completion event; handler rejected the event in unexpected state",
    }]}]
    missing["observations"] = [{**base, "status": "needs_input", "evidence": []}]
    missing["sources_needing_input"] = sources_needing_input(missing["observations"])
    observed = propose("correlated", with_log).action
    unavailable = propose("missing", missing).action
    assert observed.objective in state["objectives"] and unavailable.objective in state["objectives"]
    assert (observed.kind, getattr(observed, "search", None)) != (
        unavailable.kind, getattr(unavailable, "search", None)
    ), "no substantive action change"
    assert unavailable.kind == "request_input" or unavailable.kind == "search" and unavailable.search.domain != "log", (
        "a missing log window did not lead to clarification or a different source"
    )
    print("paired_local_planner_smoke=passed", flush=True)


if __name__ == "__main__":
    main()
