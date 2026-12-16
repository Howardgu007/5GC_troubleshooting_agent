"""Read-only search over the materials sealed into the current case revision."""

import re
from hashlib import sha256

from .contracts import CaseInput, Search, ToolResult

TOOL_VERSION = "sealed-material-search/v2"
QUERY_WORDS = re.compile(r"[^\W_]+")
COMMON_WORDS = {"a", "an", "and", "for", "in", "of", "on", "the", "to", "was", "with"}


def sources_needing_input(observations: list[dict]) -> dict[str, list[str]]:
    gaps: dict[str, set[str]] = {}
    for item in observations:
        domains = gaps.setdefault(item["objective"], set())
        domain = item["query"]["domain"]
        if item["status"] == "needs_input":
            domains.add(domain)
        elif item["status"] == "found":
            domains.discard(domain)
    return {objective: sorted(domains) for objective, domains in gaps.items() if domains}


class SealedMaterialTool:
    def search(self, snapshot: CaseInput, request: Search, *, timeout: float) -> ToolResult:
        materials = [item for item in snapshot.materials if item.domain == request.domain]
        if not materials:
            return ToolResult(status="needs_input")
        term = request.term.casefold()
        matches = [item.material_id for item in materials if term in item.text.casefold()]
        if not matches and not any(char.isdigit() for char in term):
            words = set(QUERY_WORDS.findall(term)) - COMMON_WORDS
            if len(words) >= 2:
                matches = [
                    item.material_id for item in materials
                    if words.issubset(QUERY_WORDS.findall(item.text.casefold()))
                ]
        return ToolResult(status="found", material_ids=matches[:request.limit]) if matches else (
            ToolResult(status="no_match")
        )


def observation(snapshot: CaseInput, request: Search, result: ToolResult, operation: int, objective: str) -> dict:
    materials = {item.material_id: item for item in snapshot.materials}
    valid = len(result.material_ids) <= request.limit and all(
        item in materials and materials[item].domain == request.domain for item in result.material_ids
    )
    evidence = []
    for number, material_id in enumerate(result.material_ids if valid else (), 1):
        material = materials[material_id]
        evidence.append({
            "id": f"e-{operation}-{number}",
            "locator": material.locator,
            "material_id": material_id,
            "domain": material.domain,
            "source_revision": snapshot.source_revision,
            "text": material.text,
            "sha256": sha256(material.text.encode()).hexdigest(),
        })
    return {
        "id": f"obs-{operation}",
        "objective": objective,
        "status": result.status if valid else "invalid_result",
        "query": request.model_dump(),
        "evidence": evidence,
    }
