"""Compare production BM25, local dense search, and RRF on frozen case qrels."""

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

from eval_history_cases import CORPUS, QRELS, SYNC_LOG, TOP_K, evaluate, score_row, summarize
from eval_retrieval import RRF_K, http_json
from free5gc_agent.case_history import (
    HISTORY_IMPLEMENTATION,
    HistoricalCase,
    check_history_applicability,
    history_query_context,
    parse_history_corpus,
)
from free5gc_agent.case_input import CaseInput
from free5gc_agent.registration import read_registration


DEFAULT_MODELS = ("qwen3-embedding:0.6b", "bge-m3:latest")


def local_digest(port: int, model: str) -> str:
    tags = http_json(port, "/api/tags", timeout=10)
    for tag in tags["models"]:
        if tag["name"] != model:
            continue
        if tag.get("remote_host") or tag.get("remote_model") or model.endswith("-cloud"):
            break
        if re.fullmatch(r"[0-9a-f]{64}", tag.get("digest", "")):
            return tag["digest"]
    raise ValueError(f"Expected an installed local Ollama model with a digest: {model}")


def unit_embeddings(port: int, model: str, inputs: list[str]) -> list[list[float]]:
    result = http_json(port, "/api/embed", {"model": model, "input": inputs, "truncate": False}, timeout=120)
    vectors = result["embeddings"]
    if result["model"] != model or len(vectors) != len(inputs):
        raise ValueError("Ollama returned the wrong model or vector count.")
    dimensions = len(vectors[0])
    unit_vectors = []
    for vector in vectors:
        norm = math.hypot(*vector)
        if len(vector) != dimensions or not math.isfinite(norm) or norm == 0:
            raise ValueError("Ollama returned malformed, non-finite or zero embeddings.")
        unit_vectors.append([value / norm for value in vector])
    return unit_vectors


def dense_rank(
    query_vector: list[float],
    cards: list[HistoricalCase],
    card_vectors: list[list[float]],
    stage: str | None,
) -> list[str]:
    scores = {
        card.id: math.fsum(left * right for left, right in zip(query_vector, vector, strict=True))
        for card, vector in zip(cards, card_vectors, strict=True)
        if card.implementation == HISTORY_IMPLEMENTATION and (stage is None or stage == card.stage)
    }
    return sorted(scores, key=lambda key: (-scores[key], key))[:TOP_K]


def fuse(lexical: list[str], dense: list[str]) -> list[str]:
    scores = {}
    for ranking in (lexical, dense):
        for rank, case_id in enumerate(ranking, 1):
            scores[case_id] = scores.get(case_id, 0.0) + 1 / (RRF_K + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))[:TOP_K]


def compare(corpus: Path, qrels: Path, port: int, models: list[str]) -> dict:
    corpus_bytes = corpus.read_bytes()
    raw_qrels = qrels.read_bytes()
    baseline = evaluate(corpus, qrels)
    if (baseline["corpus_sha256"] != hashlib.sha256(corpus_bytes).hexdigest()
            or baseline["qrels_sha256"] != hashlib.sha256(raw_qrels).hexdigest()):
        raise RuntimeError("Corpus or qrels changed during baseline evaluation.")

    queries = json.loads(raw_qrels)["queries"]
    cards = list(parse_history_corpus(corpus_bytes).values())
    cards_by_id = {card.id: card for card in cards}
    sync_log_sha256 = hashlib.sha256(SYNC_LOG.read_bytes()).hexdigest()
    _, assessment = read_registration(SYNC_LOG)
    contexts = [
        history_query_context(
            CaseInput(case_id=query["id"], description=query["text"], software_version=query.get("software_version")),
            assessment if query.get("attach_sync_log", False) else None,
        )
        for query in queries
    ]
    inputs = ["\n".join((card.title, card.observed, " ".join(card.anchors))) for card in cards]
    inputs.extend(search_text for _, _, search_text in contexts)

    comparisons = {}
    for model in models:
        digest = local_digest(port, model)
        vectors = unit_embeddings(port, model, inputs)
        if local_digest(port, model) != digest:
            raise RuntimeError(f"Ollama model digest changed during evaluation: {model}")
        card_vectors, query_vectors = vectors[:len(cards)], vectors[len(cards):]
        dense_rows, rrf_rows = [], []
        for query, (stage, nas_cause, _), query_vector, baseline_row in zip(
            queries, contexts, query_vectors, baseline["results"], strict=True,
        ):
            lexical_ids = [hit["id"] for hit in baseline_row["candidates"]]
            dense_ids = dense_rank(query_vector, cards, card_vectors, stage)
            for output, ranked in ((dense_rows, dense_ids), (rrf_rows, fuse(lexical_ids, dense_ids))):
                candidates = [
                    {"id": key, **check_history_applicability(
                        cards_by_id[key], query.get("software_version"), stage, nas_cause,
                    )}
                    for key in ranked
                ]
                output.append(score_row(query, candidates))
        comparisons[model] = {
            "digest": digest,
            "dimensions": len(vectors[0]),
            "dense": summarize(dense_rows),
            "bm25_dense_rrf": summarize(rrf_rows),
        }
    return {
        "case_count": len(cards),
        "sync_log_sha256": sync_log_sha256,
        "ollama_version": http_json(port, "/api/version", timeout=10)["version"],
        "rrf_k": RRF_K,
        "bm25": baseline,
        "models": comparisons,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--qrels", type=Path, default=QRELS)
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--model", action="append", help="Repeat to compare multiple installed models.")
    parser.add_argument("--out", type=Path, help="Write metrics and ranked candidates as JSON.")
    args = parser.parse_args()
    if not 1 <= args.ollama_port <= 65535:
        parser.error("--ollama-port must be in 1..65535")
    try:
        report = compare(args.corpus, args.qrels, args.ollama_port, args.model or list(DEFAULT_MODELS))
        if args.out:
            args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(f"Historical comparison failed: {exc}", file=sys.stderr)
        return 2
    methods = {"bm25": report["bm25"]}
    for model, details in report["models"].items():
        for method in ("dense", "bm25_dense_rrf"):
            methods[f"{model}/{method}"] = details[method]
    print(json.dumps({key: result["overall"] for key, result in methods.items()}, indent=2))
    return int(any(
        result["overall"]["queries_with_unexpected_applicability"]
        or result["overall"]["queries_with_missed_applicability"]
        for result in methods.values()
    ))


if __name__ == "__main__":
    raise SystemExit(main())
