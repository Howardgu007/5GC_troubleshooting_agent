"""Build a candidate report exclusively from the run's verified records."""


def candidate_report(state: dict, *, status: str, reason: str | None) -> dict:
    by_objective: dict[str, dict] = {}
    for key, objective in state["objectives"].items():
        observations = [item for item in state["observations"] if item["objective"] == key]
        evidence = [item for row in observations for item in row["evidence"]]
        evidence_ids = {item["id"] for item in evidence}
        claims = []
        for hypothesis in state["hypotheses"].values():
            if hypothesis["objective"] != key:
                continue
            supports = set(hypothesis["supports"])
            contradicts = set(hypothesis["contradicts"])
            if not supports or not (supports | contradicts) <= evidence_ids:
                continue
            claims.append({
                **hypothesis,
                "status": "needs_human_review" if contradicts else "candidate",
            })
        gaps = [
            {"observation_id": row["id"], "reason": row["status"]}
            for row in observations if row["status"] != "found"
        ]
        clarification = state.get("clarification")
        if clarification and clarification["objective"] == key:
            gaps.append({"question": clarification["question"], "reason": clarification["reason"]})
        by_objective[key] = {
            "question": objective["question"],
            "evidence": evidence,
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
        "method": "candidate_template/v1",
    }
