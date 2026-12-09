# free5GC Troubleshooting Agent

A 5G core-network troubleshooting agent for **UE registration cases**. It takes a case
description with an optional AMF log, retrieves a pinned **3GPP** clause through **MCP**,
and reports observed events, normative evidence, and the next evidence to collect.

## Architecture

```mermaid
flowchart TD
    A["Registration case or AMF log"] --> B{"AMF log supplied?"}
    B -->|Yes| C["Parse events for one UE attempt"]
    B -->|No| D["Identify the missing log"]
    C --> E["JSON report"]
    D --> E
    S["MCP returns the pinned TS 23.502 clause"] --> E
    C --> F["Optional Ollama citation selection"]
    S --> F
    F --> E
```

The 3GPP spec service is a separate repository
([`Howardgu007/3gpp_spec_downloader`](https://github.com/Howardgu007/3gpp_spec_downloader))
and is consumed here only through its **MCP** interface.

> This repository also hosts the retrieval-layer experiments (hybrid BM25 + dense + RRF)
> and their evaluation in [`rag-eval/`](rag-eval/) — see
> [`rag-eval/README.md`](rag-eval/README.md).

## What it does

1. **Accepts** a registration case. With an AMF attachment, it parses a single UE
   attempt and records the observed outcome and its line. A recognized NAS 5GMM
   cause includes the cause line and the matching Authentication Failure line.
2. **Retrieves** TS 23.502 §4.2.2.2.2 (General Registration) from MCP, checks the
   response version, and records the archive URL and document SHA-256.
3. **Reports** the evidence gap. A case description alone yields no observed events.
   If enabled, Ollama selects citations for a summary rendered from the program's assessment.

Selected fields from the synthetic synchronization-failure case:

```json
{
  "assessment": {
    "outcome": "authentication_failure_observed",
    "observed_at": 3,
    "nas_5gmm_cause": {"cause": "synchronization_failure", "line": 4, "failure_line": 3}
  },
  "evidence_gap": {"root_cause": "undetermined"}
}
```

## Why provenance and versioning matter

1. **Specifications evolve across releases** — the same clause number changes meaning
   between versions. Citing the wrong release is worse than not citing at all.
2. **Heavy cross-references** — the answer is often not in the clause you matched, but in
   another spec it points to (e.g. "see TS 24.501").
3. **Auditability** — every claim must trace back to a specific version and source
   document.

So the agent treats *versioned provenance* and *evidence separation* (observed vs spec vs
inferred) as first-class, and degrades gracefully when a dependency is unavailable.

## Repository layout

```
free5gc_agent/   Agent: log parsing, MCP client, Ollama summary, retrieval experiments
rag-eval/        Retrieval-layer evaluation: qrels, harness, ablation scripts, report
examples/        Synthetic registration case and AMF log samples
tests/           Unit tests
specs/           Project specifications and design docs
integrations/    Patches bridging the 3GPP spec service
```

## Getting started

Use Python 3.11+ and install the Agent with `python -m pip install -e .`.
Start the 3GPP spec service with TS 23.502 V17.15.0 indexed for the commands below.
The Agent defaults to `http://127.0.0.1:8765/mcp`. Use `--mcp-url` to select another
endpoint and `--version` to select another indexed TS 23.502 version.
A local Ollama model enables the optional case summary.

### Run a case with or without an AMF attachment

```bash
# Same synthetic case, first with a symptom only and then with an AMF attachment.
python -m free5gc_agent --case examples/amf-registration-case.json
python -m free5gc_agent --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic
```

The case JSON contains `case_id`, `description`, and an optional `time_window`
whose start and end include timezone offsets. The window is supplied context.
Attach one bounded AMF log slice with `--log`. The report records its basename,
SHA-256 and declared origin alongside the original line numbers. The default
origin is `user_supplied`. Use `public_replay`, `synthetic` or `lab_capture` for
known sample provenance. Without an attachment, the observation list is empty
and the report identifies the AMF evidence to collect. A referenced unreadable
or invalid attachment produces an input error on stderr.

Case mode invokes Ollama only when an AMF log and an explicit `--model` are supplied
and MCP returns the requested clause. The CLI emits JSON and exits 2 for valid
partial reports. The local case regression uses a stub for the spec lookup.

```bash
python -m unittest discover -s tests -p test_case_intake.py -v
```

### Run an AMF log directly

```bash
# run the troubleshooting agent against a registration log
python -m free5gc_agent --log examples/amf-registration-auth-failure.log --model qwen3.5:9b
```

For a replay, pass a log slice from one AMF process with one registration request.
The parser correlates events by the AMF UE NGAP ID in both the legacy numeric tag
and the structured `RU:…,AU:…(3GPP)` tag. The report includes an `evidence_gap`
with the next evidence to collect when authentication fails, registration
acceptance is unconfirmed, or the registration outcome is unknown.

## Validation and scope

The CLI is verified with synthetic cases, public free5GC log replays, and a local
MCP backed by a pinned TS 23.502 catalog. The case replays use the structured report
without Ollama. Legacy summary regression uses a local Ollama response stub.
Fresh free5GC and UERANSIM captures, commit-pinned source evidence, and Jira/Confluence
retrieval are separate acceptance steps.

## License

[MIT](LICENSE)
