"""Build a candidate report exclusively from the run's verified records."""


def candidate_report(state: dict, *, status: str, reason: str | None) -> dict:
    by_objective: dict[str, dict] = {}
    for key, objective in state["objectives"].items():
        observations = [item for item in state["observations"] if item["objective"] == key]
        by_id = {item["id"]: item for row in observations for item in row["evidence"]}
        incident_logs = {item["id"] for item in by_id.values() if item["domain"] == "log"}
        claims = []
        gaps = [
            {"observation_id": row["id"], "reason": row["status"]}
            for row in observations if row["status"] != "found"
        ]
        for hypothesis in state["hypotheses"].values():
            if hypothesis["objective"] != key:
                continue
            supports = set(hypothesis["supports"])
            contradicts = set(hypothesis["contradicts"])
            if not supports or not (supports | contradicts) <= by_id.keys():
                continue
            if not supports & incident_logs:
                gaps.append({"hypothesis_id": hypothesis["key"], "reason": "missing_incident_log"})
                continue
            claims.append({
                **hypothesis,
                "status": "needs_human_review" if contradicts else "candidate",
            })
        clarification = state.get("clarification")
        if clarification and clarification["objective"] == key:
            gaps.append({"question": clarification["question"], "reason": clarification["reason"]})
        by_objective[key] = {
            "question": objective["question"],
            "evidence": list(by_id.values()),
            "claims": claims,
            "gaps": gaps,
            "diagnosis": "needs_human_review" if any(
                item["status"] == "needs_human_review" for item in claims
            ) else "candidate" if claims else "undetermined",
        }
    return {
        "status": status,
        "stop_reason": reason,
        "objectives": by_objective,
        "method": "candidate_template/v2",
    }
