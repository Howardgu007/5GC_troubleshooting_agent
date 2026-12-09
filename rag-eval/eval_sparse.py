"""Evaluate BGE-M3 SPARSE retrieval against the qrels, and compare lexical paths.

Modes compared (all clause-level, same qrels, same chunks):
  fts5            : production spec_rag.index.query_clauses (the real lexical path)
  sparse          : BGE-M3 native sparse weights -> Milvus SparseFloatVector
  dense           : BGE-M3 dense (Ollama) -> the bge3_* collections
  dense+sparse    : RRF fusion of BGE-M3 dense + BGE-M3 sparse
  dense+fts5      : RRF fusion of BGE-M3 dense + FTS5   (== the BGE-M3 hybrid from before)

Binding checks: dense and sparse paths validate the receipt's chunk hash, dimension
and model against the query-time model, so a wrong collection/model combo fails loudly.

Prerequisites:
  pip install FlagEmbedding  (BAAI/bge-m3 downloaded)
  python build_bge_m3_sparse.py   (build the sparse collections first)
  Ollama must have bge-m3 for the dense path.

Usage:
  python eval_sparse.py --top-k 5 [--ollama-port 11434] [--milvus-port 19530]
"""

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from FlagEmbedding import BGEM3FlagModel

from eval_retrieval import (
    http_json, embed, lexical_simple, lexical_prod, corpus_meta, vector_rank,
    dedup, rrf_fuse, metric_accumulator, DATABASE, CANDIDATE_LIMIT, DIMENSIONS,
)

SPARSE_MODEL = "BAAI/bge-m3"


def sparse_rank(root: Path, spec: str, version: str, query_sparse: dict,
                milvus_port: int, limit: int = CANDIDATE_LIMIT) -> list[dict]:
    collection, chunks = corpus_meta(root, spec, version, "bge-m3-sparse-receipt.json",
                                     expected_model=SPARSE_MODEL)
    response = http_json(milvus_port, "/v2/vectordb/entities/search", {
        "collectionName": collection,
        "data": [query_sparse],
        "annsField": "sparse",
        "limit": limit,
        "filter": f'spec_id == "{spec}" and version == "{version}"',
        "outputFields": ["id", "clause", "version"],
        "consistencyLevel": "Strong",
    }, timeout=30)
    if response.get("code") != 0:
        raise RuntimeError(f"Milvus sparse code={response.get('code')} {response.get('message', '')}")
    hits = []
    for hit in response.get("data", []):
        chunk = chunks.get(hit.get("id"))
        if chunk is None:
            continue
        if chunk["spec_id"] != spec or chunk["version"] != version:
            raise RuntimeError(f"sparse hit metadata mismatch for {spec}@{version}")
        hits.append({"clause": chunk["clause"], "spec_id": chunk["spec_id"], "version": chunk["version"]})
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2] / "local_db")
    parser.add_argument("--qrels", type=Path, default=Path(__file__).resolve().parent / "3gpp-rag-qrels-v0.1.json")
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--milvus-port", type=int, default=19530)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--dense-model", default="bge-m3:latest")
    parser.add_argument("--out", type=Path, help="per-query JSONL output")
    args = parser.parse_args()

    qrels = json.loads(args.qrels.read_text(encoding="utf-8"))["queries"]
    answerable = [q for q in qrels if q["gold_clauses"]]
    k = args.top_k

    service = args.root / "3gpp" / "service"
    if str(service) not in sys.path:
        sys.path.insert(0, str(service))
    try:
        import spec_rag.index  # noqa: F401 - import probe
        lexical = lexical_prod
        print("lexical: production query_clauses", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"prod lexical unavailable ({exc}); falling back to simple", file=sys.stderr)
        lexical = lexical_simple

    print(f"Loading {SPARSE_MODEL} (use_fp16=True) ...", file=sys.stderr, flush=True)
    model = BGEM3FlagModel(SPARSE_MODEL, use_fp16=True)

    dense_vecs, sparse_vecs, errors = {}, {}, {}
    try:
        dense_vecs = dict(zip((q["qid"] for q in answerable),
                              embed(args.ollama_port, [q["query"] for q in answerable],
                                    model=args.dense_model), strict=True))
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        errors["dense"] = str(exc)
    try:
        out = model.encode([q["query"] for q in answerable], batch_size=8, max_length=8192,
                           return_dense=False, return_sparse=True, return_colbert_vecs=False)
        for q, w in zip(answerable, out["lexical_weights"], strict=True):
            sparse_vecs[q["qid"]] = {int(tok): float(wt) for tok, wt in w.items()}
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        errors["sparse"] = str(exc)

    modes = ("fts5", "sparse", "dense", "dense+sparse", "dense+fts5")
    summary = {m: defaultdict(list) for m in modes}
    per_query = []
    failed = defaultdict(int)

    db = (args.root / DATABASE).resolve()
    for q in answerable:
        spec, version = q["spec_id"], q["version"]
        gold_here = [g for g in q["gold_clauses"] if g["spec_id"] == spec]

        fts5 = lexical(args.root, spec, version, q["query"], q["query_type"])
        summary["fts5"]["__all__"].append(metric_accumulator(gold_here, fts5, k))
        summary["fts5"][q["query_type"]].append(metric_accumulator(gold_here, fts5, k))

        dense, dense_err = [], errors.get("dense")
        if q["qid"] in dense_vecs:
            try:
                dense = vector_rank(args.root, spec, version, dense_vecs[q["qid"]],
                                    args.milvus_port, receipt_name="bge-m3-receipt.json",
                                    expected_model=args.dense_model)
            except (OSError, RuntimeError, KeyError, ValueError) as exc:
                dense_err = str(exc)
        sparse, sparse_err = [], errors.get("sparse")
        if q["qid"] in sparse_vecs:
            try:
                sparse = sparse_rank(args.root, spec, version, sparse_vecs[q["qid"]], args.milvus_port)
            except (OSError, RuntimeError, KeyError, ValueError) as exc:
                sparse_err = str(exc)

        row = {"qid": q["qid"], "type": q["query_type"], "spec_id": spec,
               "fts5_top": [h["clause"] for h in dedup(fts5)[:k]],
               "sparse_top": [h["clause"] for h in dedup(sparse)[:k]] if sparse_err is None else None,
               "dense_top": [h["clause"] for h in dedup(dense)[:k]] if dense_err is None else None,
               "sparse_status": ("ok" if sparse else "empty") if sparse_err is None else f"error: {sparse_err}",
               "dense_status": ("ok" if dense else "empty") if dense_err is None else f"error: {dense_err}"}

        if dense_err is None:
            summary["dense"]["__all__"].append(metric_accumulator(gold_here, dense, k))
            summary["dense"][q["query_type"]].append(metric_accumulator(gold_here, dense, k))
            summary["dense+fts5"]["__all__"].append(metric_accumulator(gold_here, rrf_fuse(dense, fts5, k), k))
            summary["dense+fts5"][q["query_type"]].append(metric_accumulator(gold_here, rrf_fuse(dense, fts5, k), k))
        else:
            failed["dense"] += 1
        if sparse_err is None:
            summary["sparse"]["__all__"].append(metric_accumulator(gold_here, sparse, k))
            summary["sparse"][q["query_type"]].append(metric_accumulator(gold_here, sparse, k))
        else:
            failed["sparse"] += 1
        if dense_err is None and sparse_err is None:
            fused = rrf_fuse(dense, sparse, k)
            summary["dense+sparse"]["__all__"].append(metric_accumulator(gold_here, fused, k))
            summary["dense+sparse"][q["query_type"]].append(metric_accumulator(gold_here, fused, k))
            row["dense_sparse_top"] = [h["clause"] for h in dedup(fused)[:k]]

        per_query.append(row)

    if args.out:
        args.out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in per_query) + "\n",
                            encoding="utf-8")

    def mean(vals):
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    if errors:
        print("ERRORS:", errors, file=sys.stderr)
    if failed:
        print("per-mode failures:", dict(failed), file=sys.stderr)

    print(f"corpus db: {db}")
    print(f"answerable queries: {len(answerable)}")
    for mode in modes:
        rows = summary[mode]["__all__"]
        if not rows:
            print(f"\n== {mode} : (no results) ==")
            continue
        print(f"\n== {mode}  (n={len(rows)}) ==")
        for name in ("recall", "hit", "mrr", "ndcg", "precision"):
            print(f"  {name}@{k:>2}: {mean([r[name] for r in rows]):.4f}")

    print("\n-- recall@5 by query_type --")
    types = sorted({t for m in modes for t in summary[m] if t != "__all__"})
    for t in types:
        row = []
        for m in modes:
            v = mean([r["recall"] for r in summary[m].get(t, [])])
            row.append(f"{v:.4f}" if v is not None else "   -")
        print(f"  {t:<14} " + "  ".join(f"{m}={row[i]}" for i, m in enumerate(modes)))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
