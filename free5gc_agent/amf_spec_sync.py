"""Align the AMF Milvus corpus, subscription worker and MCP clause index."""

import argparse
import asyncio
import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from functools import partial
from inspect import signature
from pathlib import Path
from subprocess import SubprocessError

from .amf_index import CORPUS_PATH, DEFAULT_ROOT, DIMENSIONS, MODEL, RELEASE, SPEC, VERSION, digest, json_bytes, write_file
from .amf_protocols import BATCH_DIR, PROTOCOLS, SPEC_SOURCE
from .legacy_word import word_clause_rows


SPEC_IDS = tuple(protocol.spec_id for protocol in PROTOCOLS)
ANCHORS = {
    "23.501": ("6.2.1", "AMF"),
    "23.502": ("4.2.2.2.2", "General Registration"),
    "23.503": ("6.1.2.1", "Access and mobility related policy control"),
    "24.501": ("8.2.4.2", "Authentication failure parameter"),
    "29.500": ("5.2.4", "HTTP error handling"),
    "29.502": ("6.1.6.2.2", "Type: SmContextCreateData"),
    "29.503": ("5.3.2.2.2", "AMF registration for 3GPP access"),
    "29.507": ("4.2.4.3", "Request for termination of the policy association"),
    "29.509": ("5.2.2.2.2", "5G AKA"),
    "29.510": ("5.3.2.2.2", "Service Discovery in the same PLMN"),
    "29.518": ("6.1.6.2.23", "Type: UeContextTransferReqData"),
    "29.531": ("5.2.2.2.2", "Get service operation of Nnssf_NSSelection service"),
    "33.501": ("6.1.3.2.2", "RES* verification failure in SEAF or AUSF or both"),
    "38.413": ("9.2.5.1", "INITIAL UE MESSAGE"),
}
EMPTY_QUERY = "zz3gppunmatchableevidence999"


def suite_for(spec_id: str) -> dict:
    clause, title = ANCHORS[spec_id]
    expected = {"clause": clause, "title": title}
    return {"id": f"amf-{spec_id}-rel{RELEASE}-v1", "cases": [
        {"id": "exact", "query": clause, "top_k": 1, **expected},
        {"id": "keyword", "query": title, "top_k": 5, **expected},
        {"id": "empty", "query": EMPTY_QUERY, "top_k": 1, "empty": True},
    ]}


def corpus_for(catalog: Path, spec_id: str, version: str) -> Path:
    if (spec_id, version) == (SPEC, VERSION):
        return catalog.parent / CORPUS_PATH
    return catalog / "data/derived" / spec_id / version / "amf-text-v1"


def verified_chunks(catalog: Path, entry, source: dict, model_digest: str) -> tuple[dict, list[dict]]:
    directory = corpus_for(catalog, entry.spec_id, entry.version)
    if not (directory / "milvus-receipt.json").is_file():
        raise ValueError(f"No verified Milvus receipt for {entry.spec_id}@{entry.version}.")
    receipt = json.loads((directory / "milvus-receipt.json").read_bytes())
    metadata = json.loads((directory / "corpus.json").read_bytes())
    payload = (directory / "chunks.jsonl").read_bytes()
    expected = {"spec_id": entry.spec_id, "release": entry.release, "version": entry.version,
                "archive_sha256": source["sha256"], "chunks_sha256": digest(payload)}
    if any(record.get(key) != value for record in (metadata, receipt) for key, value in expected.items()):
        raise ValueError(f"Corpus version, archive or chunk hash mismatch for {entry.spec_id}@{entry.version}.")
    if (receipt.get("model"), receipt.get("dimensions"), receipt.get("model_digest")) != (
        MODEL, DIMENSIONS, model_digest
    ) or not receipt.get("collection"):
        raise ValueError(f"Milvus model or collection mismatch for {entry.spec_id}@{entry.version}.")
    chunks = [json.loads(line) for line in payload.splitlines()]
    if not chunks or len({chunk["id"] for chunk in chunks}) != len(chunks) or not (
        len(chunks) == metadata.get("chunks") == receipt.get("chunks") == receipt.get("verified")
    ):
        raise ValueError(f"Milvus readback count mismatch for {entry.spec_id}@{entry.version}.")
    return receipt, chunks


def verify_chunk_sources(rows: list[tuple], chunks: list[dict]) -> None:
    by_clause = defaultdict(list)
    for title, body, clause, spec, release, version, url, document, sha256 in rows:
        by_clause[spec, release, version, document, clause].append((title, body, url, sha256))

    for chunk in chunks:
        key = tuple(chunk[field] for field in ("spec_id", "release", "version", "document", "clause"))
        matches = by_clause.get(key, [])
        occurrence = chunk.get("clause_occurrence", 1)
        if not 1 <= occurrence <= len(matches):
            raise ValueError(f"No matching clause for Milvus chunk {chunk['id']}.")
        title, body, url, sha256 = matches[occurrence - 1]
        start, end = chunk["body_start"], chunk["body_end"]
        if (title, url, sha256) != (chunk["title"], chunk["source_url"], chunk["document_sha256"]) or not (
            0 <= start < end <= len(body) and body[start:end] == chunk["excerpt"]
        ):
            raise ValueError(f"Original text does not match Milvus chunk {chunk['id']}.")


def aligned_rows(catalog: Path, entry, source: dict, *, model_digest: str) -> list[tuple]:
    from spec_rag import index

    if entry.spec_id not in ANCHORS or entry.release != RELEASE:
        raise ValueError(f"{entry.spec_id} Release {entry.release} is outside the AMF subscription.")
    _, chunks = verified_chunks(catalog, entry, source, model_digest)
    if any(Path(doc["path"]).suffix.lower() == ".doc" for doc in source["files"]):
        extracted = index.verify_extraction(catalog, entry, source)
        rows = word_clause_rows(catalog, entry, source, extracted, index.parse_docx)
    else:
        rows = index.clause_rows(catalog, entry, source)
    verify_chunk_sources(rows, chunks)
    return rows


def baseline(catalog: Path) -> tuple[str, dict[str, str]]:
    status = json.loads((catalog / BATCH_DIR / "status.json").read_bytes())
    versions = {item["spec_id"]: item["version"] for item in status["items"] if item["state"] == "verified"}
    if status["release"] != RELEASE or set(versions) != set(SPEC_IDS) or not status.get("model_digest"):
        raise ValueError("The AMF batch does not contain all 14 verified Release 17 specification versions.")
    return status["model_digest"], versions


def activate(catalog: Path, versions: dict[str, str] | None, model_digest: str, retry_event: str | None) -> dict:
    from ingestion.spec_subscriber import enqueue, inbox_path
    from ingestion.spec_watcher import event_for, open_outbox
    from spec_rag.index import load_source
    from spec_rag.worker import run_worker

    if "load_rows" not in signature(run_worker).parameters:
        raise ValueError("Apply integrations/3gpp/worker-row-loader.patch to the selected 3GPP service first.")

    golden = catalog / BATCH_DIR / "golden"
    for spec_id in SPEC_IDS:
        write_file(golden / f"{spec_id}-rel{RELEASE}.json", json_bytes(suite_for(spec_id)) + b"\n")
    load_rows = partial(aligned_rows, model_digest=model_digest)
    if versions is None:
        return run_worker(catalog, golden, retry_event, load_rows=load_rows)

    # Seed both queues from completed local downloads so polling can resume at the accepted baseline.
    events = []
    for spec_id in SPEC_IDS:
        entry, source = load_source(catalog, spec_id, versions[spec_id])
        verified_chunks(catalog, entry, source, model_digest)
        event = event_for(source)
        events.append((event, json.dumps(event, ensure_ascii=False)))
    with closing(open_outbox(catalog)) as outbox, outbox:
        outbox.executemany(
            "INSERT INTO events(event_id,spec_id,release,version,payload) VALUES(?,?,?,?,?) "
            "ON CONFLICT(event_id) DO NOTHING",
            [(event["event_id"], event["spec_id"], event["release"], event["version"], payload)
             for event, payload in events],
        )
    reports = []
    for event, payload in events:
        enqueue(inbox_path(catalog), payload)
        reports.append(run_worker(catalog, golden, event["event_id"], load_rows=load_rows))
    items = [item for report in reports for item in report["items"]]
    return {"processed": len(items), "failed": sum(report["failed"] for report in reports), "items": items}


def read_subscription_state(catalog: Path) -> tuple[set[str], dict[str, str]]:
    from ingestion.spec_subscriber import inbox_path

    manifest_dir = catalog / "data/manifests"
    states = []
    for path, query in ((manifest_dir / "spec_events.sqlite3", "SELECT event_id FROM events"),
                        (inbox_path(catalog), "SELECT event_id, state FROM inbox")):
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                states.append(conn.execute(query).fetchall())
        else:
            states.append([])
    return {row[0] for row in states[0]}, dict(states[1])


def audit(catalog: Path, versions: dict[str, str], model_digest: str) -> list[dict]:
    from ingestion.spec_watcher import event_for
    from spec_rag.gate import verify_regressions
    from spec_rag.index import active_version, approved_version, load_source, open_reader

    outbox, inbox = read_subscription_state(catalog)
    items = []
    with closing(open_reader(catalog)) as conn:
        conn.execute("BEGIN")
        for spec_id in SPEC_IDS:
            entry, source = load_source(catalog, spec_id, versions[spec_id])
            receipt, chunks = verified_chunks(catalog, entry, source, model_digest)
            rows = conn.execute("SELECT * FROM clauses WHERE spec_id=? AND release=? AND version=? ORDER BY rowid",
                                (spec_id, entry.release, entry.version)).fetchall()
            verify_chunk_sources(rows, chunks)
            verify_regressions(conn, entry, source, suite_for(spec_id))
            approval = approved_version(conn, entry)
            active = active_version(conn, spec_id, entry.release)
            approved = bool(approval and approval["archive_sha256"] == source["sha256"]
                            and approval["clause_count"] == len(rows))
            event_id = event_for(source)["event_id"]
            in_outbox, inbox_state = event_id in outbox, inbox.get(event_id)
            items.append({"spec_id": spec_id, "version": entry.version, "active_version": active,
                          "clauses": len(rows), "collection": receipt["collection"], "vectors": len(chunks),
                          "regressions": 3, "outbox": in_outbox, "inbox_state": inbox_state,
                          "aligned": approved and active == entry.version and in_outbox and inbox_state == "indexed"})
    return items


async def check_mcp(catalog: Path, endpoint: str, items: list[dict]) -> None:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from spec_rag.index import load_source

    async with httpx2.AsyncClient(timeout=8, trust_env=False) as http:
        transport = streamable_http_client(endpoint, http_client=http)
        async with Client(transport, mode="2026-07-28", read_timeout_seconds=8) as client:
            for item in items:
                spec_id, version = item["spec_id"], item["version"]
                _, source = load_source(catalog, spec_id, version)
                clause, title = ANCHORS[spec_id]
                documents = {doc["path"]: doc["sha256"] for doc in source["files"]}
                for scope in ({"mode": "version", "version": version}, {"mode": "active", "release": RELEASE}):
                    result = await client.call_tool("search_3gpp_clauses", {
                        "spec_id": spec_id, "scope": scope, "query": clause, "limit": 1,
                    })
                    data = result.structured_content or {}
                    if result.is_error or (data.get("spec_id"), data.get("release"), data.get("resolved_version")) != (
                        spec_id, RELEASE, version
                    ) or data.get("schema_version") != 1 or len(data.get("hits", [])) != 1:
                        raise ValueError(f"MCP lookup failed for {spec_id}@{version} in {scope['mode']} mode.")
                    hit = data["hits"][0]
                    if ((hit["spec_id"], hit["release"], hit["version"], hit["clause"], hit["title"])
                            != (spec_id, RELEASE, version, clause, title)
                            or not hit["excerpt"].strip() or hit["source_url"] != source["source_url"]
                            or documents.get(hit["document"]) != hit["document_sha256"]):
                        raise ValueError(f"MCP returned mismatched evidence for {spec_id}@{version}.")
                    await asyncio.sleep(0.5)  # Allow the existing MCP request budget to refill.
                item["mcp"] = "verified"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--spec-source", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("bootstrap", help="Activate the versions already verified in the local vector batch.")
    check = commands.add_parser("check", help="Audit SQLite, the Milvus receipts and optionally live MCP.")
    check.add_argument("--mcp-url")
    worker = commands.add_parser("worker", help="Process subscribed versions with the Milvus receipt gate.")
    worker.add_argument("--retry-event")
    watch = commands.add_parser("watch", help="Poll the 14 AMF specifications through the existing watcher.")
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--interval", type=int, default=21600)
    watch.add_argument("--webhook")
    watch.add_argument("--subscriber", default="rag-indexer")
    args = parser.parse_args()
    catalog = args.root.resolve() / "3gpp"
    runtime = catalog / "service"
    source = args.spec_source or (runtime if runtime.is_dir() else SPEC_SOURCE)
    if not (source / "spec_rag/worker.py").is_file():
        parser.error(f"3GPP service source not found at {source}.")
    sys.path.insert(0, str(source.resolve()))
    try:
        if args.command == "watch":
            from ingestion.spec_watcher import main as watcher

            options = ["--root", str(catalog), "watch", "--spec", *SPEC_IDS, "--release", str(RELEASE),
                       "--interval", str(args.interval), "--subscriber", args.subscriber]
            if args.once:
                options.append("--once")
            if args.webhook:
                options.extend(("--webhook", args.webhook))
            return watcher(options)

        model_digest, versions = baseline(catalog)
        if args.command in ("bootstrap", "worker"):
            report = activate(catalog, versions if args.command == "bootstrap" else None, model_digest,
                              getattr(args, "retry_event", None))
            if args.command == "worker" or report["failed"]:
                print(json.dumps(report, indent=2))
                return int(bool(report["failed"]))

        items = audit(catalog, versions, model_digest)
        aligned = sum(item["aligned"] for item in items)
        if args.command == "check" and args.mcp_url:
            asyncio.run(check_mcp(catalog, args.mcp_url, items))
        print(json.dumps({"aligned": aligned, "specifications": len(items),
                          "clauses": sum(item["clauses"] for item in items),
                          "vectors": sum(item["vectors"] for item in items), "items": items}, indent=2))
        return int(aligned != len(items))
    except (ImportError, OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, SubprocessError) as exc:
        print(f"AMF specification alignment stopped: {exc}", file=sys.stderr)
        return 1
    finally:
        sys.path.pop(0)


if __name__ == "__main__":
    raise SystemExit(main())
