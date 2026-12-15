"""Score the production historical search on a frozen, offline query set."""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from free5gc_agent.case_history import RESULT_LIMIT, lookup_history
from free5gc_agent.case_input import CaseInput
from free5gc_agent.registration import read_registration


ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "examples/public-fault-cases.jsonl"
SYNC_LOG = ROOT / "examples/amf-registration-sync-failure.log"
QRELS = Path(__file__).with_name("history-case-qrels-v1.json")
TOP_K = RESULT_LIMIT


def group_scores(rows: list[dict]) -> dict:
    answerable = [row for row in rows if row["relevant"]]
    no_relevant = [row for row in rows if not row["relevant"]]
    recall = [row["recall_at_3"] for row in answerable]
    return {
        "queries": len(rows),
        "answerable": len(answerable),
        "hit_at_3": sum(value > 0 for value in recall),
        "macro_recall_at_3": round(sum(recall) / len(recall), 4) if recall else None,
        "no_relevant_case": len(no_relevant),
        "no_relevant_case_with_candidates": sum(bool(row["candidates"]) for row in no_relevant),
        "queries_with_unexpected_applicability": sum(bool(row["unexpected_applicable"]) for row in rows),
        "queries_with_missed_applicability": sum(bool(row["missed_applicable"]) for row in rows),
    }


def score_row(query: dict, candidates: list[dict]) -> dict:
    relevant = set(query["relevant"])
    expected_applicable = set(query.get("applicable", []))
    applicable = {hit["id"] for hit in candidates if hit["status"] == "applicable"}
    found = relevant.intersection(hit["id"] for hit in candidates)
    return {
        "id": query["id"],
        "group": query["group"],
        "relevant": query["relevant"],
        "expected_applicable": sorted(expected_applicable),
        "candidates": candidates,
        "recall_at_3": len(found) / len(relevant) if relevant else None,
        "unexpected_applicable": sorted(applicable - expected_applicable),
        "missed_applicable": sorted(expected_applicable - applicable),
    }


def summarize(rows: list[dict]) -> dict:
    return {
        "overall": group_scores(rows),
        "groups": {group: group_scores([row for row in rows if row["group"] == group])
                   for group in sorted({row["group"] for row in rows})},
        "results": rows,
    }


def evaluate(corpus: Path, qrels: Path) -> dict:
    raw_qrels = qrels.read_bytes()
    dataset = json.loads(raw_qrels)
    queries = dataset["queries"]
    if dataset["schema_version"] != 1 or not queries or len({q["id"] for q in queries}) != len(queries):
        raise ValueError("Expected a non-empty schema-v1 query set with unique IDs.")
    corpus_bytes = corpus.read_bytes()
    corpus_sha = hashlib.sha256(corpus_bytes).hexdigest()
    known_ids = {
        json.loads(line)["id"] for line in corpus_bytes.decode("utf-8-sig").splitlines() if line.strip()
    }
    _, assessment = read_registration(SYNC_LOG)
    rows = []
    for query in queries:
        relevant = set(query["relevant"])
        expected_applicable = set(query.get("applicable", []))
        if not expected_applicable <= relevant <= known_ids:
            raise ValueError(f"{query['id']}: expected applicable ⊆ relevant ⊆ corpus IDs.")
        case = CaseInput(
            case_id=query["id"], description=query["text"], software_version=query.get("software_version"),
        )
        result = lookup_history(corpus, case, assessment if query.get("attach_sync_log", False) else None)
        if result.status not in {"found", "empty"} or result.corpus_sha256 != corpus_sha:
            raise RuntimeError(f"{query['id']}: history status {result.status}, error {result.error}")
        candidates = [
            {"id": hit["case"]["id"], **hit["applicability"]}
            for hit in result.evidence[:TOP_K]
        ]
        rows.append(score_row(query, candidates))
    return {
        "corpus_sha256": corpus_sha,
        "qrels_sha256": hashlib.sha256(raw_qrels).hexdigest(),
        "sqlite": sqlite3.sqlite_version,
        "top_k": TOP_K,
        **summarize(rows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--qrels", type=Path, default=QRELS)
    parser.add_argument("--out", type=Path, help="Write scores and per-query results as JSON.")
    args = parser.parse_args()
    result = evaluate(args.corpus, args.qrels)
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {key: result[key] for key in ("overall", "groups")}
    print(json.dumps(summary, indent=2))
    overall = result["overall"]
    return int(bool(overall["queries_with_unexpected_applicability"] or overall["queries_with_missed_applicability"]))


if __name__ == "__main__":
    raise SystemExit(main())
