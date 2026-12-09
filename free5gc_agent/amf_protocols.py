"""Download and index a version-locked Release 17 suite for AMF troubleshooting."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .amf_index import (
    CORPUS_PATH, DEFAULT_ROOT, DIMENSIONS, MANIFEST_PATH, MODEL, RELEASE, SPEC, VERSION,
    digest, index_corpus, json_bytes, split_body, write_file,
)
from .legacy_word import index_legacy_word


SPEC_SOURCE = Path(__file__).resolve().parents[2] / (
    "3GPP Specification Subscription Service/5GC_Agent_3GPP_SpecSync_v0.1"
)
BATCH_DIR = Path("data/manifests/amf-release17")


@dataclass(frozen=True)
class Protocol:
    spec_id: str
    purpose: str
    smoke_query: str
    chapters: tuple[str, ...] = ()


PROTOCOLS = (
    Protocol(SPEC, "5GS procedures and AMF registration", "5GS registration and authentication"),
    Protocol("24.501", "N1 NAS: registration, authentication, 5GMM cause and timers",
             "5GMM Authentication Failure NAS message and cause", ("4", "5", "8", "9")),
    Protocol("23.501", "5GS architecture, AMF functions and NF relationships",
             "AMF registration state and Access and Mobility Management Function", ("4", "5", "6", "7")),
    Protocol("29.518", "Namf services and AMF SBI operations", "Namf Communication UEContextTransfer"),
    Protocol("38.413", "N2 NGAP: NAS transport, UE context and handover",
             "NGAP Initial UE Message and Uplink NAS Transport", ("7", "8", "9")),
    Protocol("33.501", "5GS security: 5G-AKA, NAS security and security contexts",
             "5G AKA primary authentication and NAS security context", ("4", "5", "6", "7", "8")),
    Protocol("29.509", "AMF–AUSF authentication services", "Nausf UEAuthentication"),
    Protocol("29.503", "AMF–UDM registration and subscription data", "Nudm UECM Registration and SDM"),
    Protocol("29.502", "AMF–SMF session management interactions", "Nsmf PDUSession CreateSMContext"),
    Protocol("29.510", "AMF discovery of network functions via NRF", "Nnrf NFDiscovery for AMF"),
    Protocol("29.531", "AMF–NSSF network slice selection", "Nnssf NSSelection and allowed NSSAI"),
    Protocol("29.507", "AMF–PCF access and mobility policy services", "Npcf AMPolicyControl AMF association"),
    Protocol("23.503", "5GS policy and charging framework relevant to AMF",
             "Access and Mobility Policy Control for AMF", ("4", "5", "6", "7")),
    Protocol("29.500", "Common 5GC SBI procedures and error handling", "5G SBI problem details and HTTP errors"),
)


def run_spec_tool(source: Path, module: str, *args: str, timeout: int = 600) -> None:
    completed = subprocess.run(
        [sys.executable, "-B", "-m", module, *args], cwd=source, capture_output=True,
        encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=timeout, check=False,
    )
    if completed.stderr.strip():
        print(completed.stderr.strip(), file=sys.stderr, flush=True)
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip().splitlines()[-1] if completed.stderr.strip()
                           else f"{module} exited with code {completed.returncode}.")


def download_version(source: Path, catalog: Path, spec_id: str) -> str:
    plan = catalog / BATCH_DIR / f"{spec_id}.json"
    module = "ingestion.download_specs"
    base_args = ("--root", str(catalog), "--timeout", "15", "--retries", "1")
    if not plan.is_file():
        run_spec_tool(source, module, *base_args, "plan", "--spec", spec_id,
                      "--release", str(RELEASE), "--output", str(plan), timeout=50)
    entries = json.loads(plan.read_bytes())["versions"]
    if len(entries) != 1 or entries[0]["spec_id"] != spec_id:
        raise ValueError(f"Wrong specification in locked download plan {plan}.")
    version = entries[0]["version"]
    if version.split(".", 1)[0] != str(RELEASE):
        raise ValueError(f"Expected Release {RELEASE} in locked download plan {plan}.")
    run_spec_tool(source, module, *base_args, "download", "--plan", str(plan))
    return version


def prepare_protocol(root: Path, protocol: Protocol, version: str) -> Path:
    catalog = root / "3gpp"
    spec_id = protocol.spec_id
    source = json.loads((catalog / MANIFEST_PATH).read_bytes())["specifications"][f"{spec_id}@{version}"]
    if source["status"] != "complete" or source["release"] != RELEASE:
        raise ValueError(f"No completed Release {RELEASE} archive for {spec_id}@{version}.")
    corpus_path = Path("3gpp/data/derived") / spec_id / version / "amf-text-v1"
    database = catalog / "data/index/spec_clauses.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            """SELECT clause, title, body, source_url, document, document_sha256 FROM clauses
               WHERE spec_id=? AND release=? AND version=? ORDER BY rowid""",
            (spec_id, RELEASE, version),
        ).fetchall()

    chunks = []
    selected = Counter()
    doc_hashes = {file["path"]: file["sha256"] for file in source["files"]}
    for clause, title, body, url, document, document_sha in rows:
        chapter = clause.split(".", 1)[0]
        if not (chapter in protocol.chapters if protocol.chapters else chapter.isdigit() and int(chapter) >= 4):
            continue
        if doc_hashes.get(document) != document_sha or url != source["source_url"]:
            raise ValueError(f"Clause source mismatch for {spec_id}@{version} {clause}.")
        key = (document, clause)
        selected[key] += 1
        occurrence = selected[key]
        for start, end, excerpt in split_body(body):
            chunk_id = digest(json_bytes([spec_id, version, document, document_sha, clause,
                                          occurrence, start, end, excerpt]))
            chunks.append({
                "id": chunk_id, "spec_id": spec_id, "release": RELEASE, "version": version,
                "clause": clause, "title": title, "topic": "amf_related",
                "source_url": url, "document": document, "document_sha256": document_sha,
                "clause_occurrence": occurrence, "body_start": start, "body_end": end, "excerpt": excerpt,
            })
    if not chunks:
        raise ValueError(f"No in-scope DOCX clauses for TS {spec_id} V{version}.")
    payload = b"\n".join(map(json_bytes, chunks)) + b"\n"
    write_file(root / corpus_path / "chunks.jsonl", payload)
    write_file(root / corpus_path / "corpus.json", json_bytes({
        "spec_id": spec_id, "release": RELEASE, "version": version, "profile": "amf-text-v1",
        "archive_sha256": source["sha256"], "source_url": source["source_url"],
        "clauses": sum(selected.values()), "chunks": len(chunks), "chunks_sha256": digest(payload),
    }) + b"\n")
    return corpus_path


def build_clause_index(source: Path, catalog: Path, spec_id: str, version: str) -> None:
    manifest = json.loads((catalog / MANIFEST_PATH).read_bytes())
    files = manifest["specifications"][f"{spec_id}@{version}"]["files"]
    if any(Path(file["path"]).suffix.lower() == ".doc" for file in files):
        index_legacy_word(source, catalog, spec_id, version)
    else:
        run_spec_tool(source, "spec_rag", "--root", str(catalog), "index", "--spec", spec_id,
                      "--version", version)


def verified_receipt(corpus: Path) -> dict | None:
    path = corpus / "milvus-receipt.json"
    if not path.is_file():
        return None
    receipt = json.loads(path.read_bytes())
    meta = json.loads((corpus / "corpus.json").read_bytes())
    if (receipt.get("model") == MODEL and receipt.get("dimensions") == DIMENSIONS
            and receipt.get("verified") == meta["chunks"] > 0
            and all(receipt.get(key) == meta[key] for key in ("spec_id", "version", "chunks_sha256"))
            and digest((corpus / "chunks.jsonl").read_bytes()) == meta["chunks_sha256"]):
        return receipt
    return None


def run_batch(args: argparse.Namespace, protocols: list[Protocol]) -> int:
    root, source = args.root.resolve(), args.spec_source.resolve()
    catalog = root / "3gpp"
    if not (source / "ingestion/download_specs.py").is_file():
        raise ValueError(f"3GPP downloader source not found at {source}. Use --spec-source.")
    baseline = verified_receipt(root / CORPUS_PATH)
    model_identity = baseline["model_digest"] if baseline is not None else None
    status_path = catalog / BATCH_DIR / "status.json"
    previous = json.loads(status_path.read_bytes()) if status_path.is_file() else {}
    by_spec = {item["spec_id"]: item for item in previous.get("items", [])} if previous.get("release") == RELEASE else {}
    for protocol in PROTOCOLS:
        by_spec.setdefault(protocol.spec_id, {
            "spec_id": protocol.spec_id, "purpose": protocol.purpose, "state": "queued",
        })

    def save_status() -> None:
        items = [by_spec[protocol.spec_id] for protocol in PROTOCOLS]
        write_file(status_path, json_bytes({"release": RELEASE, "model": MODEL,
                                           "model_digest": model_identity, "items": items}) + b"\n")

    for protocol in protocols:
        spec_id = protocol.spec_id
        status = {"spec_id": spec_id, "purpose": protocol.purpose, "state": "queued"}
        by_spec[spec_id] = status
        print(f"TS {spec_id} — {protocol.purpose}", flush=True)
        try:
            status["step"] = "download"
            version = VERSION if spec_id == SPEC else download_version(source, catalog, spec_id)
            status.update(version=version, step="prepare")
            print(f"  V{version}: build SQLite and prepare text chunks", flush=True)
            build_clause_index(source, catalog, spec_id, version)
            corpus_path = CORPUS_PATH if spec_id == SPEC else prepare_protocol(root, protocol, version)
            meta = json.loads((root / corpus_path / "corpus.json").read_bytes())
            status.update(clauses=meta["clauses"], chunks=meta["chunks"], state="prepared")
            receipt = verified_receipt(root / corpus_path)
            if receipt is not None and model_identity is not None and receipt["model_digest"] != model_identity:
                receipt = None
            if receipt is None and not args.prepare_only:
                status["step"] = "embedding"
                save_status()
                print(f"  Embed {meta['chunks']} chunks with {MODEL}", flush=True)
                receipt = index_corpus(root, args.ollama_port, args.milvus_port, corpus_path=corpus_path,
                                       smoke_query=protocol.smoke_query, expected_model_digest=model_identity)
            if receipt is not None:
                model_identity = receipt["model_digest"]
                status.update(state="verified", collection=receipt["collection"], verified=receipt["verified"])
            status.pop("step")
            save_status()
            print(f"  {status['state']}: {status['clauses']} clauses, {status['chunks']} text chunks", flush=True)
        except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
            status.update(state="failed", error=str(exc))
            save_status()
            print(f"TS {spec_id} {status.get('step', 'report')} stopped: {exc}", file=sys.stderr, flush=True)
            return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--spec-source", type=Path, default=SPEC_SOURCE)
    parser.add_argument("--spec", action="append", choices=[item.spec_id for item in PROTOCOLS])
    parser.add_argument("--list", action="store_true", help="List specifications in execution order.")
    parser.add_argument("--prepare-only", action="store_true", help="Download and chunk without computing vectors.")
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--milvus-port", type=int, default=19530)
    args = parser.parse_args()
    protocols = [item for item in PROTOCOLS if args.spec is None or item.spec_id in args.spec]
    if args.list:
        for order, protocol in enumerate(protocols, start=1):
            print(f"{order:2}. TS {protocol.spec_id}  {protocol.purpose}")
        return 0
    try:
        return run_batch(args, protocols)
    except (OSError, ValueError) as exc:
        print(f"AMF protocol batch stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
