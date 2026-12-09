"""Convert legacy Word sources for indexing with original document provenance."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from .amf_index import digest, json_bytes, write_file


def libreoffice_executable() -> str:
    for name in ("soffice.com", "libreoffice", "soffice"):
        executable = shutil.which(name)
        if executable:
            return executable
    if os.name == "nt":
        installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        executable = installed / "LibreOffice/program/soffice.com"
        if executable.is_file():
            return str(executable)
    raise RuntimeError("LibreOffice is required to read legacy .doc archives.")


def convert_doc(path: Path, output: Path, source_sha256: str) -> bytes:
    receipt_path = output.with_name("conversion.json")
    if output.is_file() and receipt_path.is_file():
        content = output.read_bytes()
        receipt = json.loads(receipt_path.read_bytes())
        if receipt["original_sha256"] == source_sha256 and receipt["docx_sha256"] == digest(content):
            return content

    # Use a plain Windows temp path for the isolated LibreOffice user profile.
    temp_root = Path.home() / "AppData/Local/Temp" if os.name == "nt" else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(dir=temp_root.resolve(), prefix="3gpp-doc-") as directory:
        work = Path(directory).resolve()
        profile = (work / "profile").as_uri()
        result = subprocess.run(
            [libreoffice_executable(), f"-env:UserInstallation={profile}", "--headless", "--norestore",
             "--convert-to", "docx", "--outdir", str(work), str(path)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=90, check=False,
        )
        converted = work / output.name
        if result.returncode or not converted.is_file():
            message = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            raise RuntimeError(f"LibreOffice could not convert {path.name}: {message}")
        return converted.read_bytes()


def word_clause_rows(catalog, entry, manifest, extracted, parse_docx):
    rows = []
    for document in manifest["files"]:
        original = extracted / document["path"]
        suffix = original.suffix.lower()
        if suffix not in (".doc", ".docx"):
            continue
        content = original.read_bytes()
        if len(content) != document["bytes"] or digest(content) != document["sha256"]:
            raise ValueError(f"Word source changed after manifest verification: {document['path']}")
        parsed_path = original
        if suffix == ".doc":
            parsed_path = (catalog / "data/derived" / entry.spec_id / entry.version / "legacy-docx" /
                           document["sha256"] / original.with_suffix(".docx").name)
            content = convert_doc(original, parsed_path, document["sha256"])
        clauses = parse_docx(parsed_path, content=content)
        if suffix == ".doc":
            write_file(parsed_path, content)
            write_file(parsed_path.with_name("conversion.json"), json_bytes({
                "converter": "LibreOffice",
                "original_path": document["path"], "original_sha256": document["sha256"],
                "docx_file": parsed_path.name, "docx_sha256": digest(content),
            }) + b"\n")
        rows.extend((clause.title, clause.text, clause.number, entry.spec_id, entry.release, entry.version,
                     entry.source_url, document["path"], document["sha256"]) for clause in clauses)
    if not rows:
        raise ValueError(f"No Word clauses found for {entry.spec_id}@{entry.version}.")
    return rows


def index_legacy_word(source: Path, catalog: Path, spec_id: str, version: str) -> None:
    sys.path.insert(0, str(source))
    try:
        from spec_rag import index
    finally:
        sys.path.pop(0)

    entry, manifest = index.load_source(catalog, spec_id, version)
    index.verify_archive(catalog, entry, manifest)
    extracted = index.verify_extraction(catalog, entry, manifest)
    with closing(index.open_index(catalog)) as conn:
        approval = index.approved_version(conn, entry)
        if approval is not None:
            index.check_approval_hash(entry, approval, manifest["sha256"])
            return

        rows = word_clause_rows(catalog, entry, manifest, extracted, index.parse_docx)

        with conn:
            conn.execute("BEGIN IMMEDIATE")
            approval = index.approved_version(conn, entry)
            if approval is None:
                index.replace_clauses(conn, entry, rows)
            else:
                index.check_approval_hash(entry, approval, manifest["sha256"])
