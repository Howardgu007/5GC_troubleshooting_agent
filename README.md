# free5GC Troubleshooting Agent

A 5G core-network troubleshooting agent for **UE registration cases**. It takes a case
description with an optional AMF log, retrieves a pinned **3GPP** clause through **MCP**,
and reports observed events, normative evidence, optional commit-pinned AMF code
references, historical case context, and the next evidence to collect.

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
    C --> G["Optional pinned AMF source verification"]
    G --> E
    A --> H["Optional SQLite historical case search"]
    C --> H
    H --> E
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
3. **Verifies** the AMF source reference for a synchronization failure when the case
   specifies both runtime commits and the Git objects are available.
4. **Searches** an optional local historical case corpus and checks software version,
   authentication protocol, and NAS cause before marking a match applicable.
5. **Reports** the evidence gap. A case description alone yields no observed events.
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
examples/        Synthetic registration case, AMF logs, and curated public case summaries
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

### Add commit-pinned AMF source evidence

Install Git and prepare the two exact repository objects used by the synthetic case.
The root free5GC commit is v4.3.0, and its `NFs/amf` gitlink selects the AMF commit.

```bash
mkdir -p local_db/code-demo
git init --bare local_db/code-demo/free5gc.git
git -C local_db/code-demo/free5gc.git fetch --depth=1 --no-tags \
  https://github.com/free5gc/free5gc.git ab1280ed772ad1900a0c6c00ac4f7852eb9d491d
git init --bare local_db/code-demo/amf.git
git -C local_db/code-demo/amf.git fetch --depth=1 --no-tags \
  https://github.com/free5gc/amf.git 9fc0ac3f7f178136266896ab41c2b5206af19943

python -m free5gc_agent --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git
```

The case's optional `runtime` object contains `implementation`, `free5gc_commit`,
and `amf_commit`. Use the commits for the case's running build when integrating
real logs. The current source lookup covers the AMF synchronization-failure branch.
`implementation_evidence` records the repository, AMF commit, path, source line,
excerpt, branch, and associated log line. The implementation reference explains the
observed branch. Root-cause assessment still depends on evidence from the actual attempt.
See `code.status` for missing inputs, mismatched versions or Git read failures.

```bash
python -m unittest discover -s tests -p test_code_evidence.py -v
```

### Search historical cases

Use a Python SQLite build with FTS5 and pass the bundled JSONL corpus to the case CLI.

```bash
python -m free5gc_agent --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic \
  --history-cases examples/public-fault-cases.jsonl
```

The corpus contains 13 public case summaries with source URLs, source locators,
and resolution evidence levels. Search filters on the free5GC implementation and
the authentication stage when observed, then ranks up to three results with BM25.
The case's optional `software_version` is the reported free5GC release. It is
independent of the 3GPP version and the Git commit pins used by the other evidence
domains.

`historical_evidence` includes the JSONL line, original-source reference, and
`applicability` status. Matching known conditions yields `applicable`, incomplete
context yields `reference_only`, and a verified field conflict yields
`not_applicable`. Check the historical `evidence_status` for its resolution record.
The current assessment and root-cause gap continue to derive from current evidence.
Add `--history-cases` to the source-evidence command above to include all four
evidence domains in one report.

```bash
python -m unittest discover -s tests -p test_case_history.py -v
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
Commit-pinned source evidence is exercised with the synthetic AMF synchronization
failure. Local historical case search is exercised with the bundled public case corpus
and controlled applicability tests. Fresh free5GC and UERANSIM captures and live
Jira/Confluence connectors are separate acceptance steps.

Run the frozen historical search queries and the four-domain replay from the repository root.
The replay uses the local MCP catalog with TS 23.502 V17.15.0 and the two Git
repositories prepared above.

```bash
python -m unittest discover -s tests -v
python rag-eval/eval_history_cases.py
python rag-eval/replay_four_domains.py \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git
```

The historical evaluation scores recall and applicability separately. The replay checks the
complete four-domain report and then withdraws an individual cause, code version, spec version,
or history source. See [evaluation details](rag-eval/README.md#历史案例检索与四域回放).

The optional [historical retrieval comparison](rag-eval/README.md#历史案例向量对照) uses local
Ollama to measure dense retrieval and RRF against the same frozen BM25 baseline. The
Agent CLI uses SQLite BM25 for historical cases.

## License

[MIT](LICENSE)
