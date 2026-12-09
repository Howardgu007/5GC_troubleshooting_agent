"""Evaluate 3GPP RAG retrieval against the local qrels (3gpp-rag-qrels-v0.1.json).

Runs retrieval modes over the 14-spec Rel-17 corpus and reports, per mode:
  Recall@k / Hit@k / MRR / nDCG@k / Precision@k / version-leak / empty-result-correctness

Retrieval semantics:
  - lexical : production spec_rag.index.query_clauses (bm25 3.0/1.0, title-first) by default;
              --lexical simple uses a lightweight local FTS5 reimplementation.
  - vector  : Ollama /api/embed -> Milvus COSINE search -> map chunk hits to clauses.
  - hybrid  : RRF fusion (RRF_K=60) of lexical + vector, deduplicated by clause.

Scoring is clause-level and uses the COMPOSITE key (spec_id, version, clause): a
wrong-version or wrong-spec hit scores zero and counts as a leak.

Binding checks: the vector path validates that the receipt's dimensions, chunk hash
and model match the query-time --model, so a wrong model/collection combination fails
loudly instead of silently passing a dimension check.

Per-query output (--out): each query records the top-k clauses and per-mode status
(ok / empty / error + reason) so failure sets are auditable.

Usage:
  # production lexical baseline (default):
  python eval_retrieval.py --top-k 5
  # BGE-M3 dense comparison:
  python eval_retrieval.py --model bge-m3:latest --receipt-name bge-m3-receipt.json --top-k 5
  # per-query JSONL:
  python eval_retrieval.py --top-k 5 --out perquery.jsonl
"""

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

MODEL = "qwen3-embedding:0.6b"
DIMENSIONS = 1024
RELEASE = 17
CANDIDATE_LIMIT = 20
RRF_K = 60
PROFILE = {"23.502": "amf-v1"}
PROFILE_DEFAULT = "amf-text-v1"
DATABASE = Path("3gpp/data/index/spec_clauses.sqlite3")
DERIVED = Path("3gpp/data/derived")


# --------------------------------------------------------------------------- #
# local HTTP + embedding
# --------------------------------------------------------------------------- #
def http_json(port: int, path: str, body=None, *, token: str = "", timeout: int = 60):
    headers = {"Content-Type": "application/json", "Accept-Type-Allow-Int64": "false"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"http://127.0.0.1:{port}{path}",
                      data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} {path}: {detail}") from exc


def embed(port: int, inputs: list[str], *, model: str = MODEL, timeout: int = 120) -> list[list[float]]:
    result = http_json(port, "/api/embed", {"model": model, "input": inputs, "truncate": False},
                       timeout=timeout)
    vectors = result["embeddings"]
    if len(vectors) != len(inputs) or any(
        len(v) != DIMENSIONS or not all(map(math.isfinite, v)) or not any(v) for v in vectors
    ):
        raise RuntimeError("Ollama returned malformed, zero or wrong-dimension vectors.")
    return vectors


# --------------------------------------------------------------------------- #
# lexical
# --------------------------------------------------------------------------- #
def lexical_simple(root: Path, spec: str, version: str, query: str, query_type: str,
                   limit: int = CANDIDATE_LIMIT) -> list[dict]:
    """Lightweight local FTS5 path (fallback; not the production baseline)."""
    db = (root / DATABASE).resolve()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        if query_type == "exact_clause":
            rows = conn.execute(
                "SELECT clause, spec_id, version FROM clauses "
                "WHERE spec_id=? AND release=? AND version=? AND clause=? COLLATE NOCASE "
                "ORDER BY document, rowid LIMIT ?",
                (spec, RELEASE, version, query.strip(), limit),
            ).fetchall()
            return [{"clause": r[0], "spec_id": r[1], "version": r[2]} for r in rows]
        tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold())))
        if not tokens:
            return []
        expression = " AND ".join(f'"{t}"' for t in tokens)
        rows = conn.execute(
            "SELECT clause, spec_id, version FROM clauses "
            "WHERE clauses MATCH ? AND spec_id=? AND release=? AND version=? "
            "ORDER BY bm25(clauses, 4.0, 1.0), rowid LIMIT ?",
            (expression, spec, RELEASE, version, limit),
        ).fetchall()
        return [{"clause": r[0], "spec_id": r[1], "version": r[2]} for r in rows]


def lexical_prod(root: Path, spec: str, version: str, query: str, query_type: str,
                 limit: int = CANDIDATE_LIMIT) -> list[dict]:
    """Production lexical path via spec_rag.index.query_clauses (query_type ignored)."""
    service = root / "3gpp" / "service"
    if str(service) not in sys.path:
        sys.path.insert(0, str(service))
    from spec_rag.index import VersionNotIndexed, open_reader, query_clauses
    try:
        with closing(open_reader(root / "3gpp")) as conn:
            hits = query_clauses(conn, spec, version, query, limit)
    except (VersionNotIndexed, ValueError, sqlite3.Error):
        return []
    return [{"spec_id": h["spec_id"], "version": h["version"], "clause": h["clause"]}
            for h in hits]


# --------------------------------------------------------------------------- #
# vector (Ollama + Milvus) with binding checks
# --------------------------------------------------------------------------- #
def corpus_meta(root: Path, spec: str, version: str, receipt_name: str,
                expected_model: str | None) -> tuple[str, dict]:
    profile = PROFILE.get(spec, PROFILE_DEFAULT)
    directory = root / DERIVED / spec / version / profile
    receipt = json.loads((directory / receipt_name).read_bytes())
    chunks_bytes = (directory / "chunks.jsonl").read_bytes()
    # binding checks: corpus hash, dimension, model
    if hashlib.sha256(chunks_bytes).hexdigest() != receipt.get("chunks_sha256"):
        raise RuntimeError(f"chunks hash mismatch for {spec}@{version} ({receipt_name})")
    if "dimensions" in receipt and receipt["dimensions"] != DIMENSIONS:
        raise RuntimeError(f"dimension mismatch for {spec}@{version}: "
                           f"receipt={receipt.get('dimensions')} expected={DIMENSIONS}")
    if expected_model and receipt.get("model", "").split(":")[0] != expected_model.split(":")[0]:
        raise RuntimeError(f"model mismatch for {spec}@{version}: "
                           f"receipt={receipt.get('model')} query={expected_model}")
    chunks = {row["id"]: row for row in (json.loads(line) for line in chunks_bytes.splitlines())}
    if len(chunks) != receipt.get("chunks") or len(chunks) != receipt.get("verified"):
        raise RuntimeError(f"chunk count mismatch for {spec}@{version} ({receipt_name})")
    return receipt["collection"], chunks


def vector_rank(root: Path, spec: str, version: str, query_vector: list[float],
                milvus_port: int, *, token: str = "", limit: int = CANDIDATE_LIMIT,
                receipt_name: str = "milvus-receipt.json", expected_model: str | None = MODEL,
                ) -> list[dict]:
    collection, chunks = corpus_meta(root, spec, version, receipt_name, expected_model)
    response = http_json(milvus_port, "/v2/vectordb/entities/search", {
        "collectionName": collection,
        "data": [query_vector],
        "annsField": "embedding",
        "limit": limit,
        "filter": f'spec_id == "{spec}" and version == "{version}"',
        "outputFields": ["id", "clause", "version"],
        "consistencyLevel": "Strong",
    }, token=token, timeout=30)
    if response.get("code") != 0:
        raise RuntimeError(f"Milvus code={response.get('code')} {response.get('message', '')}")

    hits = []
    for hit in response.get("data", []):
        chunk = chunks.get(hit.get("id"))
        if chunk is None:
            continue
        if chunk["spec_id"] != spec or chunk["version"] != version:
            raise RuntimeError(f"hit metadata mismatch for {spec}@{version}: chunk={chunk['spec_id']}@{chunk['version']}")
        hits.append({"clause": chunk["clause"], "spec_id": chunk["spec_id"], "version": chunk["version"]})
    return hits


# --------------------------------------------------------------------------- #
# fusion
# --------------------------------------------------------------------------- #
def dedup(hits: list[dict]) -> list[dict]:
    seen, out = set(), []
    for h in hits:
        key = (h["spec_id"], h["version"], h["clause"])
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


def rrf_fuse(lexical: list[dict], vector: list[dict], top_k: int) -> list[dict]:
    scores, payload = {}, {}
    for channel, hits in (("lexical", lexical), ("vector", vector)):
        for rank, h in enumerate(hits, 1):
            key = (h["spec_id"], h["version"], h["clause"])
            slot = scores.setdefault(key, {})
            slot[channel] = min(slot.get(channel, rank), rank)  # keep best rank per channel
            payload.setdefault(key, h)
    ranked = sorted(scores, key=lambda key: (-sum(1 / (RRF_K + p) for p in scores[key].values()), key))
    return [payload[key] for key in ranked[:top_k]]


# --------------------------------------------------------------------------- #
# metrics (composite key)
# --------------------------------------------------------------------------- #
def relevant_keys(gold: list[dict]) -> set:
    return {(g["spec_id"], g["version"], g["clause"]) for g in gold if g["relevance"] >= 2}


def metric_accumulator(gold: list[dict], hits: list[dict], k: int) -> dict:
    rel = relevant_keys(gold)
    top = dedup(hits)[:k]
    top_keys = [(h["spec_id"], h["version"], h["clause"]) for h in top]
    gain = {(g["spec_id"], g["version"], g["clause"]): g["relevance"] for g in gold}
    allowed = {(g["spec_id"], g["version"]) for g in gold}

    hit = any(c in rel for c in top_keys)
    recall = len([c for c in top_keys if c in rel]) / len(rel) if rel else None
    mrr = next((1 / (i + 1) for i, c in enumerate(top_keys) if c in rel), 0.0)

    dcg = sum((2 ** gain.get(c, 0) - 1) / math.log2(i + 2) for i, c in enumerate(top_keys))
    ideal = sorted((g["relevance"] for g in gold), reverse=True)[:k]
    idcg = sum((2 ** r - 1) / math.log2(i + 2) for i, r in enumerate(ideal))
    ndcg = dcg / idcg if idcg else 0.0

    precision = sum(1 for c in top_keys if c in rel) / k
    leak = sum(1 for h in top if (h["spec_id"], h["version"]) not in allowed)

    return {"recall": recall, "hit": float(hit), "mrr": mrr, "ndcg": ndcg,
            "precision": precision, "version_leak": leak, "n_returned": len(top)}


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2] / "local_db")
    parser.add_argument("--qrels", type=Path, default=Path(__file__).resolve().parent / "3gpp-rag-qrels-v0.1.json")
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--milvus-port", type=int, default=19530)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--model", default=MODEL, help="Ollama embedding model for the vector path")
    parser.add_argument("--receipt-name", default="milvus-receipt.json",
                        help="receipt filename (bge-m3-receipt.json for a BGE-M3 run)")
    parser.add_argument("--lexical", choices=("prod", "simple"), default="prod",
                        help="prod = spec_rag.query_clauses; simple = local FTS5 reimplementation")
    parser.add_argument("--out", type=Path, help="per-query JSONL output (top-k + status)")
    args = parser.parse_args()

    qrels = json.loads(args.qrels.read_text(encoding="utf-8"))["queries"]
    answerable = [q for q in qrels if q["gold_clauses"]]
    no_answer = [q for q in qrels if not q["gold_clauses"]]
    k = args.top_k

    if args.lexical == "prod":
        service = args.root / "3gpp" / "service"
        if str(service) not in sys.path:
            sys.path.insert(0, str(service))
        try:
            import spec_rag.index  # noqa: F401 - import probe for the production path
            lexical = lexical_prod
            print("lexical: production query_clauses (spec_rag.index)", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - fall back rather than abort
            print(f"prod lexical unavailable ({exc}); falling back to simple", file=sys.stderr)
            lexical = lexical_simple
    else:
        lexical = lexical_simple

    vector_error, vectors = None, {}
    try:
        embeddings = embed(args.ollama_port, [q["query"] for q in answerable], model=args.model)
        vectors = dict(zip((q["qid"] for q in answerable), embeddings, strict=True))
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        vector_error = str(exc)

    modes = ("lexical", "vector", "hybrid")
    summary = {m: defaultdict(list) for m in modes}
    per_query = []
    failed = defaultdict(int)

    for q in answerable:
        spec, version = q["spec_id"], q["version"]
        gold_here = [g for g in q["gold_clauses"] if g["spec_id"] == spec]
        gold_other = [g for g in q["gold_clauses"] if g["spec_id"] != spec]

        lex = lexical(args.root, spec, version, q["query"], q["query_type"])
        row = {"qid": q["qid"], "type": q["query_type"], "spec_id": spec, "version": version,
               "gold_here": [g["clause"] for g in gold_here],
               "gold_other": [(g["spec_id"], g["clause"]) for g in gold_other],
               "lexical_top": [h["clause"] for h in dedup(lex)[:k]],
               "lexical_status": "ok"}

        summary["lexical"]["__all__"].append(metric_accumulator(gold_here, lex, k))
        summary["lexical"][q["query_type"]].append(metric_accumulator(gold_here, lex, k))

        vec, vec_err, vec_status = [], vector_error, "error" if vector_error else "skipped"
        if q["qid"] in vectors:
            try:
                vec = vector_rank(args.root, spec, version, vectors[q["qid"]], args.milvus_port,
                                  receipt_name=args.receipt_name, expected_model=args.model)
                vec_status = "ok" if vec else "empty"
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                vec_err = str(exc)
                vec_status = f"error: {vec_err}"
        if vec_err is None:
            summary["vector"]["__all__"].append(metric_accumulator(gold_here, vec, k))
            summary["vector"][q["query_type"]].append(metric_accumulator(gold_here, vec, k))
            fused = rrf_fuse(lex, vec, k)
            summary["hybrid"]["__all__"].append(metric_accumulator(gold_here, fused, k))
            summary["hybrid"][q["query_type"]].append(metric_accumulator(gold_here, fused, k))
            row["vector_top"] = [h["clause"] for h in dedup(vec)[:k]]
            row["hybrid_top"] = [h["clause"] for h in dedup(fused)[:k]]
            row["vector_status"] = vec_status
            row["hybrid_status"] = "ok"
        else:
            failed["vector"] += 1
            row["vector_top"] = None
            row["hybrid_top"] = None
            row["vector_status"] = vec_status
            row["hybrid_status"] = "skipped"

        per_query.append(row)

    if args.out:
        args.out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in per_query) + "\n",
                            encoding="utf-8")

    def mean(vals):
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    def report(label, acc):
        rows = acc["__all__"]
        if not rows:
            print(f"\n{label}: (no results)")
            return
        print(f"\n== {label}  (n={len(rows)} answerable queries) ==")
        for name in ("recall", "hit", "mrr", "ndcg", "precision"):
            print(f"  {name}@{k:>2}: {mean([r[name] for r in rows]):.4f}")
        print(f"  version_leak_total: {sum(r['version_leak'] for r in rows)}")

    print(f"corpus db: {(args.root / DATABASE).resolve()}")
    print(f"model: {args.model}  receipt: {args.receipt_name}  lexical: {args.lexical}")
    print(f"answerable queries: {len(answerable)}  no_answer queries: {len(no_answer)}")
    if vector_error:
        print(f"VECTOR UNAVAILABLE: {vector_error}")
    if failed:
        print(f"per-mode failures: {dict(failed)}")

    for mode in modes:
        report(mode, summary[mode])

    for mode in modes:
        acc = summary[mode]
        types = sorted({t for t in acc if t != "__all__"})
        if types:
            print(f"\n-- {mode} recall@{k} by query_type --")
            for t in types:
                print(f"  {t:<14}: {mean([r['recall'] for r in acc[t]]):.4f}  (n={len(acc[t])})")

    if no_answer:
        print(f"\n== empty-result correctness (no_answer queries, n={len(no_answer)}) ==")
        correct = 0
        for q in no_answer:
            lex = lexical(args.root, q["spec_id"], q["version"] or "", q["query"], "term")
            if not dedup(lex)[:k]:
                correct += 1
        print(f"  lexical empty-correct: {correct}/{len(no_answer)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
