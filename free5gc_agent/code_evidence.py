"""Read and verify a scoped AMF source reference from pinned Git objects."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .case_input import CaseRuntime
from .registration import NasCauseEvidence, RegistrationAssessment


AMF_REPOSITORY = "free5gc/amf"
AMF_GITLINK = "NFs/amf"
HANDLER = "internal/gmm/handler.go"
SYNC_CAUSE = "synchronization_failure"
SYNC_BRANCH = "Cause5GMM_SynchFailure"
SYNC_LOG = 'ue.GmmLog.Warn("Authentication Failure 5GMM Cause: Synch Failure")'


@dataclass(frozen=True)
class CodeEvidence:
    repository: str
    commit: str
    path: str
    line: int
    excerpt: str
    branch: str
    log_line: int


@dataclass(frozen=True)
class CodeLookup:
    status: Literal[
        "found", "skipped_missing_runtime", "skipped_missing_anchor", "version_mismatch",
        "unavailable", "anchor_not_found", "invalid_reference",
    ]
    evidence: CodeEvidence | None = None
    error: str | None = None


class GitReadError(RuntimeError):
    pass


def _read_git(repository: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_NAMESPACE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(key, None)
    try:
        result = subprocess.run(
            ["git", "--no-pager", "-C", str(repository), *args],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=8, env=env,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise GitReadError("Git source read failed.") from exc
    if result.returncode == 1 and args[0] == "grep" and not result.stderr.strip():
        return ""
    if result.returncode:
        raise GitReadError("Git source read failed.")
    return result.stdout


def verify_amf_source(
    amf_repo: Path, runtime: CaseRuntime, cause: NasCauseEvidence, evidence: CodeEvidence,
) -> bool:
    if (
        cause.cause != SYNC_CAUSE
        or evidence.repository != AMF_REPOSITORY
        or evidence.commit != runtime.amf_commit
        or evidence.path != HANDLER
        or evidence.branch != SYNC_BRANCH
        or evidence.log_line != cause.line
        or evidence.excerpt != SYNC_LOG
        or type(evidence.line) is not int
        or evidence.line < 2
    ):
        return False
    try:
        lines = _read_git(amf_repo, "cat-file", "blob", f"{runtime.amf_commit}:{HANDLER}").splitlines()
    except GitReadError:
        return False
    return (
        evidence.line <= len(lines)
        and lines[evidence.line - 1].strip() == evidence.excerpt
        and lines[evidence.line - 2].strip().split("//", 1)[0].rstrip() == f"case ie.{SYNC_BRANCH}:"
    )


def lookup_amf_source(
    free5gc_repo: Path, amf_repo: Path, runtime: CaseRuntime | None, assessment: RegistrationAssessment | None,
) -> CodeLookup:
    if runtime is None:
        return CodeLookup("skipped_missing_runtime")
    cause = assessment.nas_5gmm_cause if assessment else None
    if cause is None or cause.cause != SYNC_CAUSE:
        return CodeLookup("skipped_missing_anchor")
    try:
        if _read_git(free5gc_repo, "cat-file", "-t", runtime.free5gc_commit).strip() != "commit":
            return CodeLookup("version_mismatch", error="FREE5GC_OBJECT_NOT_COMMIT")
        gitlink = _read_git(free5gc_repo, "ls-tree", runtime.free5gc_commit, "--", AMF_GITLINK).rstrip("\r\n")
        if gitlink != f"160000 commit {runtime.amf_commit}\t{AMF_GITLINK}":
            return CodeLookup("version_mismatch", error="AMF_GITLINK_MISMATCH")
        if _read_git(amf_repo, "cat-file", "-t", runtime.amf_commit).strip() != "commit":
            return CodeLookup("version_mismatch", error="AMF_OBJECT_NOT_COMMIT")
        matches = _read_git(
            amf_repo, "grep", "-n", "--no-column", "--no-color", "--full-name", "--no-recurse-submodules",
            "-F", "-e", SYNC_LOG, runtime.amf_commit, "--", HANDLER,
        ).splitlines()
    except GitReadError:
        return CodeLookup("unavailable", error="GIT_READ_FAILED")
    if len(matches) != 1:
        return CodeLookup("anchor_not_found", error="AMF_ANCHOR_NOT_UNIQUE")
    prefix = f"{runtime.amf_commit}:{HANDLER}:"
    line, _, excerpt = matches[0].removeprefix(prefix).partition(":")
    if not matches[0].startswith(prefix) or not line.isdecimal():
        return CodeLookup("invalid_reference", error="AMF_REFERENCE_FORMAT")
    evidence = CodeEvidence(
        repository=AMF_REPOSITORY, commit=runtime.amf_commit, path=HANDLER, line=int(line),
        excerpt=excerpt.strip(), branch=SYNC_BRANCH, log_line=cause.line,
    )
    if not verify_amf_source(amf_repo, runtime, cause, evidence):
        return CodeLookup("invalid_reference", error="AMF_REFERENCE_UNVERIFIED")
    return CodeLookup("found", evidence=evidence)
