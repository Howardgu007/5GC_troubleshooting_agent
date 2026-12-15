"""Retrieve version-pinned 3GPP evidence for an AMF authentication-failure log."""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from .amf_index import CORPUS_PATH, DEFAULT_ROOT, DIMENSIONS, INDEX_FIELDS, MODEL, digest, embed, http_json, model_digest
from .registration import read_registration


RELEASE = 17
DATABASE = Path("3gpp/data/index/spec_clauses.sqlite3")
RESULTS_PER_SPEC = 5
CANDIDATE_LIMIT = 20
EXCERPT_CHARS = 720
RRF_K = 60
CLAUSE_FIELDS = ("clause", "title", "spec_id", "release", "version", "source_url", "document", "document_sha256")
CLAUSE_COLUMNS = ", ".join(CLAUSE_FIELDS)


@dataclass(frozen=True)
class Scope:
    spec_id: str
    version: str
    corpus: Path
    keyword: str
    prompt: str
    anchors: tuple[tuple[str, str], ...]

    @property
    def pin(self) -> tuple[str, int, str]:
        return self.spec_id, RELEASE, self.version


SCOPES = (
    Scope("23.502", "17.15.0", CORPUS_PATH, '"general registration"',
          "5GS general registration procedure: when the new AMF initiates UE authentication with the AUSF",
          (("4.2.2.2.2", "8. The AMF may decide to initiate UE authentication"),)),
    Scope("24.501", "17.18.1", Path("3gpp/data/derived/24.501/17.18.1/amf-text-v1"),
          '"authentication failure"',
          "5GS NAS AUTHENTICATION FAILURE from UE to AMF: message definition, 5GMM cause and authentication failure parameter",
          (("8.2.4.1", ""), ("8.2.4.2", ""))),
)


def evidence(row: sqlite3.Row, excerpt: str) -> dict:
    return {**{key: row[key] for key in CLAUSE_FIELDS}, "excerpt": excerpt}


def anchor_evidence(conn: sqlite3.Connection, scope: Scope) -> tuple[list[dict], list[str]]:
    anchors, missing = [], []
    for number, marker in scope.anchors:
        rows = conn.execute(
            f"SELECT {CLAUSE_COLUMNS}, body FROM clauses "
            "WHERE spec_id=? AND release=? AND version=? AND clause=? LIMIT 2",
            (*scope.pin, number),
        ).fetchall()
        if len(rows) != 1:
            missing.append(number)
            continue
        body = rows[0]["body"]
        start = body.find(marker)
        if start < 0 or not body.strip():
            missing.append(number)
            continue
        anchors.append(evidence(rows[0], body[start:start + EXCERPT_CHARS]))
    return anchors, missing


def keyword_hits(conn: sqlite3.Connection, scope: Scope) -> dict[int, dict]:
    rows = conn.execute(
        f"SELECT rowid, {CLAUSE_COLUMNS}, snippet(clauses, 1, '', '', ' … ', 40) AS excerpt "
        "FROM clauses WHERE clauses MATCH ? AND spec_id=? AND release=? AND version=? "
        "ORDER BY bm25(clauses, 4.0, 1.0), rowid LIMIT ?",
        (scope.keyword, *scope.pin, CANDIDATE_LIMIT),
    )
    return {row["rowid"]: evidence(row, row["excerpt"]) for row in rows}


def published_corpus(root: Path, scope: Scope, identity: str) -> tuple[str, dict[str, dict]]:
    corpus = root / scope.corpus
    manifest = json.loads((corpus / "corpus.json").read_bytes())
    receipt = json.loads((corpus / "milvus-receipt.json").read_bytes())
    payload = (corpus / "chunks.jsonl").read_bytes()
    chunks_hash = digest(payload)
    fields = ("spec_id", "release", "version", "chunks_sha256")
    expected = (*scope.pin, chunks_hash)
    if any(tuple(record.get(field) for field in fields) != expected for record in (manifest, receipt)):
        raise ValueError("The manifest and Milvus receipt must match the pinned corpus hash and version.")
    if (receipt["model"], receipt["model_digest"], receipt["dimensions"]) != (MODEL, identity, DIMENSIONS):
        raise ValueError("The installed embedding model does not match the published vectors.")

    rows = [json.loads(line) for line in payload.splitlines()]
    chunks = {row["id"]: row for row in rows}
    if not rows or len(rows) != len(chunks) or not (
        len(chunks) == manifest["chunks"] == receipt["chunks"] == receipt["verified"]
    ):
        raise ValueError("The verified corpus chunk counts differ.")
    if any(tuple(row[field] for field in fields[:3]) != scope.pin for row in rows):
        raise ValueError("The corpus includes chunks from an unpinned specification, release or version.")
    return receipt["collection"], chunks


def search_milvus(root: Path, scope: Scope, identity: str, vector: list[float], port: int) -> list[dict]:
    collection, chunks = published_corpus(root, scope, identity)
    response = http_json(port, "/v2/vectordb/entities/search", {
        "collectionName": collection,
        "data": [vector],
        "annsField": "embedding",
        "limit": CANDIDATE_LIMIT,
        "filter": f'spec_id == "{scope.spec_id}" and version == "{scope.version}"',
        "outputFields": list(INDEX_FIELDS[1:]),
        "consistencyLevel": "Strong",
    }, token=os.environ.get("MILVUS_TOKEN", ""), timeout=15)
    if response.get("code") != 0:
        raise RuntimeError(f"Milvus code={response.get('code')} {response.get('message', '')}")

    matches = []
    for hit in response["data"]:
        chunk = chunks.get(hit.get("id"))
        if chunk is None or any(hit.get(field) != chunk[field] for field in INDEX_FIELDS[1:]):
            raise ValueError("A Milvus hit does not match the verified chunk metadata.")
        matches.append(chunk)
    return matches


def vector_hits(conn: sqlite3.Connection, scope: Scope, matches: list[dict]) -> dict[int, dict]:
    hits = {}
    for chunk in matches:
        matching = conn.execute(
            f"SELECT rowid, {CLAUSE_COLUMNS}, body FROM clauses "
            "WHERE spec_id=? AND release=? AND version=? AND document=? AND clause=? ORDER BY rowid",
            (*scope.pin, chunk["document"], chunk["clause"]),
        ).fetchall()
        occurrence = chunk.get("clause_occurrence", 1)
        if not 1 <= occurrence <= len(matching):
            raise ValueError("A Milvus hit has no corresponding SQLite clause.")
        row = matching[occurrence - 1]
        start, end = chunk["body_start"], chunk["body_end"]
        if (row["document_sha256"], row["source_url"], row["title"]) != (
            chunk["document_sha256"], chunk["source_url"], chunk["title"]
        ) or not 0 <= start < end <= len(row["body"]) or row["body"][start:end] != chunk["excerpt"]:
            raise ValueError("A Milvus hit could not be verified against its original text in SQLite.")
        hits.setdefault(row["rowid"], evidence(row, row["body"][start:min(end, start + EXCERPT_CHARS)]))
    return hits


def fuse(keyword: dict[int, dict], vector: dict[int, dict]) -> list[dict]:
    ranks = {}
    for channel, hits in (("keyword", keyword), ("vector", vector)):
        for rank, identifier in enumerate(hits, 1):
            ranks.setdefault(identifier, {})[channel] = rank
    scores = {identifier: sum(1 / (RRF_K + position) for position in channels.values())
              for identifier, channels in ranks.items()}
    identifiers = sorted(scores, key=lambda identifier: (-scores[identifier], identifier))[:RESULTS_PER_SPEC]
    return [{**(vector.get(identifier) or keyword[identifier]), "ranks": ranks[identifier],
             "rrf_score": round(scores[identifier], 8)} for identifier in identifiers]


def diagnose(root: Path, log: Path, ollama_port: int, milvus_port: int, *, lexical_only: bool = False) -> dict:
    observations, assessment = read_registration(log)
    if assessment.outcome != "authentication_failure_observed" or not any(
        observation.event == "authentication_failure_received" for observation in observations
    ):
        raise ValueError("Provide a failed registration log slice with AMF Handle Authentication Failure.")

    identity, vectors, embedding_error = "", {}, None
    if not lexical_only:
        try:
            identity = model_digest(ollama_port)
            prompts = [scope.prompt for scope in SCOPES]
            embeddings = embed(ollama_port, prompts, timeout=30)
            if model_digest(ollama_port) != identity:
                raise RuntimeError("The Ollama model digest changed during query embedding.")
            vectors = dict(zip(SCOPES, embeddings, strict=True))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            embedding_error = str(exc)

    matches_by_scope, search_errors = {}, {}
    for scope, vector in vectors.items():
        try:
            matches_by_scope[scope] = search_milvus(root, scope, identity, vector, milvus_port)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            search_errors[scope] = str(exc)

    branches = []
    with closing(sqlite3.connect((root / DATABASE).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        # Use one snapshot for rank fusion and evidence resolution across both specifications.
        conn.execute("BEGIN")
        for scope in SCOPES:
            anchors, missing = anchor_evidence(conn, scope)
            keyword = keyword_hits(conn, scope)
            vector, vector_status = {}, "skipped"
            vector_error = embedding_error or search_errors.get(scope)
            if scope in matches_by_scope:
                try:
                    vector = vector_hits(conn, scope, matches_by_scope[scope])
                    vector_status = "ok" if vector else "empty"
                except (KeyError, TypeError, ValueError) as exc:
                    vector_error = str(exc)
            if vector_error is not None:
                vector_status = "unavailable"
            branches.append({"spec_id": scope.spec_id, "version": scope.version,
                             "keyword_hits": len(keyword), "vector_hits": len(vector),
                             "vector_status": vector_status, "vector_error": vector_error,
                             "anchor_evidence": anchors, "missing_anchors": missing,
                             "ranked_clauses": fuse(keyword, vector)})

    complete = all(branch["keyword_hits"] and not branch["missing_anchors"]
                   and (lexical_only or branch["vector_status"] == "ok") for branch in branches)
    return {
        "status": "complete" if complete else "partial",
        "mode": "lexical" if lexical_only else "hybrid",
        "log": str(log),
        "observations": [asdict(observation) for observation in observations],
        "assessment": assessment.to_payload(),
        "evidence_gap": {"root_cause": "undetermined",
                         "detail": "Root-cause analysis requires correlated evidence from the authentication attempt.",
                         "next_evidence": (assessment.next_evidence()
                                           or "Correlated AUSF/UDM logs for the registration attempt.")},
        "branches": branches,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--milvus-port", type=int, default=19530)
    parser.add_argument("--lexical-only", action="store_true", help="Run only SQLite FTS5 and exact clause lookups.")
    args = parser.parse_args()
    try:
        result = diagnose(args.root, args.log, args.ollama_port, args.milvus_port, lexical_only=args.lexical_only)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"AMF hybrid retrieval stopped: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
