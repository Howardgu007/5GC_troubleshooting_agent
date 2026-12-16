# free5GC Troubleshooting Agent

Use the project to investigate AMF incidents and trace what a report relies on.
The repository ships a local dynamic investigation runtime and two registration
replay entry points. Each has its own input contract and report semantics.

| Entry point | How it runs | Output |
| --- | --- | --- |
| [Dynamic investigation V0](#dynamic-investigation-v0) | JSON case revisions enter a local API. A PostgreSQL-backed Worker runs an observation-driven planning loop over supplied materials. | Candidate report with evidence and gaps, plus a replay of recorded attempts. |
| [Registration CLI](#registration-cli) | One local registration log or case JSON, with optional attachments and evidence lookups. | A JSON report on stdout. The test image runs this CLI by default. |
| [Registration Run API](#persist-a-run-and-collect-evidence-in-the-local-test-api) | A separately registered, versioned input goes through a fixed registration workflow at `/v1/runs`. | PostgreSQL-backed evidence, reference review and versioned reports. |

## Architecture

```mermaid
flowchart TB
    subgraph V0["Dynamic investigation V0"]
        Case["Case snapshot JSON"] --> V0API["Loopback Investigation API"]
        V0API --> V0DB[("PostgreSQL: agent_investigation")]
        V0Worker["Investigation Worker<br/>validates plans and searches sealed materials"] <-->|"tasks, state and reports"| V0DB
    end
    LocalPlanner["Local Ollama"] <-->|"context and plan"| V0Worker

    subgraph Registration["Registration replay"]
        Files["Case JSON or one AMF log slice"] --> CLI["Registration CLI"]
        CLI --> Json["JSON report"]
        Input["Pre-registered case revision"] --> RunAPI["Private Run API"]
        RunAPI --> RunDB[("PostgreSQL: agent_runs")]
        RunWorker["Run Worker<br/>fixed evidence steps and reference review"] <-->|"checkpoints, evidence and report versions"| RunDB
    end
    CLI -->|"pinned clause"| MCP["3GPP spec service via MCP"]
    RunWorker -->|"pinned clause and reference review"| MCP
    CLI -.->|"optional cited summary"| LocalPlanner
    RunWorker -.->|"optional budgeted summary"| LocalPlanner
    CLI --> Sources["Local Git and historical JSONL"]
    RunWorker --> Sources
```

Both PostgreSQL schemas belong to separate runtimes. The registration paths
query the separately maintained [3GPP specification service](https://github.com/Howardgu007/3gpp_spec_downloader)
through MCP. V0 takes case snapshots directly and searches their supplied text.
The [hybrid registration experiment](free5gc_agent/hybrid_registration.py) and
[retrieval evaluations](rag-eval/README.md) have separate entry points.

## Dynamic investigation V0

The planner receives the case description, available material domains and
recorded observations. It can update objectives and evidence-linked hypotheses
and propose one of three actions. It can `search`, `request_input` or `finish`. The Worker validates
the structured plan, objective and evidence references, and applies the run's
step, time and token limits. Its read-only search tries a case-insensitive
substring in the selected domain, then matches narrative keywords within one
material when the literal phrase has no hit. Queries containing digits keep
literal matching. The next plan sees the recorded observation and can choose
a different action. Registration examples exercise
individual capabilities. The V0 action contract applies across procedures.

```mermaid
sequenceDiagram
    actor Operator
    participant API as V0 API
    participant DB as PostgreSQL
    participant Worker as Investigation Worker
    participant Model as Loopback Ollama
    participant Search as Search sealed material
    Operator->>API: Submit case snapshot
    API->>DB: Seal snapshot as a case revision
    API-->>Operator: Return case and revision IDs
    Operator->>API: Start investigation for that revision
    API->>DB: Persist run manifest and initial plan task
    API-->>Operator: Return run ID
    loop While the run can advance
        Worker->>DB: Claim leased task and load state
        Worker->>Model: Send case context and recorded observations
        Model-->>Worker: Propose objectives, hypotheses and one action
        Worker->>Worker: Validate plan, reference scope and limits
        alt Valid search
            Worker->>DB: Commit plan and queue search
            Worker->>DB: Claim leased search task
            Worker->>Search: Search text in the pinned revision
            Search-->>Worker: Matches or an explicit gap
            Worker->>DB: Commit observation and queue next plan
        else Request input, finish or stop
            Worker->>DB: Save report and reason or clarification
        end
    end
    Operator->>API: Read run, report or replay
    API->>DB: Read records scoped to the case owner
    API-->>Operator: Return persisted result
```

The local API uses configured bearer credentials and scopes case access to
the mapped tenant and owner. A run pins the case revision, planner binding,
tool version and limits. PostgreSQL holds the queue and replay state. An
unknown model outcome stops the run and retains its usage reservation.
Reconciliation of those reservations remains open. Reports carry
`candidate`, `undetermined` or `needs_human_review` per objective. An incident
candidate needs a citation to a log from that objective. Source and historical
evidence can guide further investigation. Repeated hits reuse the evidence ID
within the objective and show an empty `new_evidence_ids` list. A repeated
query, exhausted search budget, or further search in a domain with no new
evidence can park the run with a request for additional case material.
Approved-spec MCP, Jira intake, automatic root-cause confirmation and
diagnostic accuracy evaluation remain outside the V0 implementation.

### Run the local investigation API and Worker

Install the runtime in an isolated Python 3.11+ environment.

```bash
python -m pip install ".[investigation]"
```

Use a disposable PostgreSQL database. Set `AMF_INVESTIGATION_DSN` to the
migration role's connection string before `migrate`. For `serve` and `work`,
use a runtime role with schema usage and read/write access to the
`agent_investigation` tables. Both processes require
`AMF_INVESTIGATION_OLLAMA_ORIGIN` (a loopback HTTP origin such as
`http://127.0.0.1:11434`), `AMF_INVESTIGATION_MODEL` (an installed local model
tag) and `AMF_INVESTIGATION_MODEL_DIGEST` (the 64 lowercase hex characters
from Ollama's `/api/tags`). For the API, set `AMF_INVESTIGATION_ACTORS` to a
JSON map from local bearer credentials of 24–256 characters to actor entries
such as `{"tenant":"sandbox","user":"operator"}`.

```bash
python -m free5gc_agent.investigation migrate
# Run these two commands in separate terminals with the runtime settings.
python -m free5gc_agent.investigation serve
python -m free5gc_agent.investigation work
```

The API listens on `127.0.0.1:8790` by default. Assign matching limits to both
processes through `AMF_INVESTIGATION_LIMITS`, which accepts JSON overrides
such as `max_live_runs`, `max_plans` and `run_seconds`.

1. With `Authorization: Bearer <token>`, submit a snapshot to
   `POST /v1/investigation-cases`. Include `description`, `source_revision`,
   and optionally `label` and `materials`. Each material has a `material_id`,
   `domain` (`log`, `source` or `history`), `locator` and `text`. Use synthetic
   or approved, redacted inputs.
2. Submit the returned `case_id` and `revision_id` to
   `POST /v1/investigations` with an `Idempotency-Key` header.
   Poll `GET /v1/investigations/{run_id}` and read its `/report` or `/replay`.
3. While the Run is awaiting input and still live, append a revision at
   `POST /v1/investigation-cases/{case_id}/revisions` with an `Idempotency-Key`,
   the `expected_parent_revision` and the full updated `snapshot`.
   Start a successor with the new `revision_id`, `prior_run_id` and a new
   investigation idempotency key.

For a scripted-planner development check, install `httpx` and point
`AMF_INVESTIGATION_TEST_DSN` at a disposable PostgreSQL database.

```bash
python -B -m unittest discover -s tests_integration -p test_v0_investigation.py -v
```

With the local model settings above, run `python -B -m tests_integration.smoke_local_planner`
to exercise the planner on paired synthetic observations. That smoke runs
outside the PostgreSQL worker loop.

## Registration CLI

The CLI validates its input, parses the supplied AMF log as one registration
attempt, and requests a pinned TS 23.502 clause through MCP. When an installed
Ollama model is selected and both the log and clause are available, it validates
the model's citation selection and renders an explanation. Case mode can
then attach commit-pinned AMF source and historical case evidence. The CLI
writes the report to stdout.

## How evidence enters the report

Each [CLI run](free5gc_agent/__main__.py) builds a fresh JSON report in memory
from the current inputs and lookup results. To include a new attachment,
rerun the case with that log slice. Redirect stdout to keep the report.

| Evidence domain | Input and checks | JSON fields |
| --- | --- | --- |
| AMF observations | Parse one UE registration attempt from the supplied log. A recognized NAS cause is tied to the matching Authentication Failure line. | `observations` carries event and original line, `assessment` carries the observed outcome and linked cause when present. Case mode adds `log_source` with basename, SHA-256 and declared origin. |
| 3GPP specification | Request TS 23.502 §4.2.2.2.2 from MCP with the explicit version. Validate the response schema, clause, release and version before recording the excerpt. | `normative_evidence` carries up to one clause with the archive URL and document SHA-256. `mcp` records the lookup status and error. |
| AMF source | With both local Git repos configured, require the observed synchronization-failure cause. Check the free5GC commit's AMF gitlink, then find and verify the matching source branch in the pinned AMF commit. | `implementation_evidence` carries up to one reference with repo, commit, file, source line, excerpt and corresponding log line. `code` records the lookup status and error. |
| Historical cases | With a corpus configured, filter by free5GC and the observed authentication stage, when available. Rank up to three cards with SQLite BM25, then classify applicability by software version, protocol and NAS cause. | `historical_evidence` carries the case card, JSONL line, original source locator and applicability reasons. `history` records the lookup status, error and corpus SHA-256 when available. |

An omitted log yields empty observations and a request for AMF evidence. A
missing or failed configured lookup leaves its evidence list empty and records
the status or error. The CLI omits the optional code and history fields when
their sources are unconfigured. The report keeps the other evidence that was
collected.

Ollama receives the log observations, assessment and validated clause. Program
code verifies its citation selection and renders `explanation`. The code and
history lookups run after this step. The top-level `status` becomes `complete`
when the optional explanation is rendered. A four-domain report can have
`status: partial` and exit code 2 with the summary disabled. The
`evidence_gap`, when present, records the missing evidence and root-cause status.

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

## Evidence provenance and applicability

Keep the 3GPP release and version, source commit, observed event and
historical case applicability with their references. Registration paths
retrieve the configured TS 23.502 clause directly. Cross-specification
investigation remains a separate capability.

## Repository layout

```text
free5gc_agent/                 Registration CLI, source adapters and report audit
free5gc_agent/investigation/   Dynamic investigation API, planner, worker and migrations
free5gc_agent/run_service/     Persistent registration Run workflow and migrations
deploy/                        Image smoke, Kong test topology and database recovery drills
tests/                         Unit and fixture-based regression tests
tests_integration/             PostgreSQL, official-source B7 and planner checks
rag-eval/                      Retrieval experiments, frozen queries and replay scripts
examples/                      Synthetic registration inputs and public case summaries
specs/                         Requirements and design documents
integrations/                  Patches for integration with the 3GPP spec service
```

## Getting started

Use Python 3.11+ and install the Agent with `python -m pip install -e .`.
Start the 3GPP spec service with TS 23.502 V17.15.0 indexed for the commands below.
The Agent defaults to `http://127.0.0.1:8765/mcp`. Use `--mcp-url` to select another
endpoint and `--version` to select another indexed TS 23.502 version.
A local Ollama model enables the optional case summary. To install both
PostgreSQL runtimes in one environment, use `python -m pip install ".[run,investigation]"`.

### Run the test image

The [image job](.github/workflows/ci.yml) builds the Linux image after the
Python and PostgreSQL checks pass and runs a bundled AMF case with networking
disabled. It checks the NAS event and log digest, historical evidence, and that
missing MCP evidence leaves the root cause undetermined. Pull requests run the
same smoke check. Successful `main` pushes keep the tested image as an Actions
artifact for 14 days.

Download `agent-test-image-<commit>` from the corresponding Actions run,
then load and verify it in a Linux Docker test environment:

```bash
sha256sum -c SHA256SUMS && docker image load -i image.tar.gz
image="5gc-troubleshooting-agent:$(cat commit.txt)"
test "$(docker image inspect --format '{{.Id}}' "$image")" = "$(cat image-id.txt)"
test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" = "$(cat commit.txt)"
```

Run the reproducible smoke from the Agent checkout at that commit:

```bash
bash deploy/smoke.sh "$image"
```

Use a previous verified image artifact and its image ID to rerun an older
Agent build. The container runs one CLI invocation. For a paired test, set
`spec_query` to the running 3GPP query container ID and share its network
namespace so that the MCP connection reaches its loopback listener:

```bash
docker run --rm --pull never --network "container:$spec_query" "$image" \
  --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic
```

With the official V17.15.0 baseline indexed, check `mcp.status=found` and the
fixed clause in `normative_evidence`. Exit 2 is expected for the JSON partial
report without a model.

### Persist a Run and collect evidence in the local test API

The optional Run service registers a fixed case input in PostgreSQL and stores
the submitted Run and its initial task together. The Worker validates the
registered input, parses its pinned AMF log and collects four evidence domains
in separate steps. At `awaiting_audit`, the Worker reads those references back
from their sources and publishes a report version. The API binds to loopback
in this example and uses the tenant and actor from deployment configuration.

Install the optional service dependencies. The Docker commands create a
separate PostgreSQL 17 test database with a named volume and loopback port.
The credentials below are for this local test database.

```bash
python -m pip install '.[run]'
docker run -d --name 5gc-agent-run-db \
  -p 127.0.0.1:15432:5432 \
  -e POSTGRES_DB=agent_runs -e POSTGRES_USER=agent_admin \
  -e POSTGRES_PASSWORD=local-admin -v 5gc-agent-run-data:/var/lib/postgresql/data \
  postgres:17
docker exec 5gc-agent-run-db pg_isready -h 127.0.0.1 -U agent_admin -d agent_runs
docker exec -i 5gc-agent-run-db psql -v ON_ERROR_STOP=1 -U agent_admin -d agent_runs <<'SQL'
CREATE ROLE agent_runtime LOGIN PASSWORD 'local-runtime';
CREATE ROLE agent_worker LOGIN PASSWORD 'local-worker';
CREATE ROLE agent_reviewer LOGIN PASSWORD 'local-reviewer';
SQL

export AGENT_RUN_ADMIN_DSN=postgresql://agent_admin:local-admin@127.0.0.1:15432/agent_runs
python -m free5gc_agent.run_service.admin migrate --runtime-role agent_runtime \
  --worker-role agent_worker --reviewer-role agent_reviewer
python -m free5gc_agent.run_service.admin register-case \
  --tenant demo --actor operator --input-revision demo-v1 \
  --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic

export AGENT_RUN_DSN=postgresql://agent_runtime:local-runtime@127.0.0.1:15432/agent_runs
# Optional for an API instance operated by a reviewer.
export AGENT_RUN_REVIEWER_DSN=postgresql://agent_reviewer:local-reviewer@127.0.0.1:15432/agent_runs
export AGENT_RUN_TENANT_ID=demo AGENT_RUN_ACTOR_ID=operator
python -m uvicorn free5gc_agent.run_service.api:from_environment --factory --host 127.0.0.1 --port 8080
```

Wait for PostgreSQL to accept connections before creating the roles.
For an existing Run database, stop earlier Worker processes, then rerun the
migration command before starting the API and Worker from this checkout.
Migration 003 reopens `registration-v1` Runs previously paused at
`awaiting_evidence`, keeping their committed preparation checkpoints.

```bash
curl -i http://127.0.0.1:8080/v1/runs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: amf-demo-v1' \
  -d '{"case_id":"AMF-DEMO-001","input_revision":"demo-v1","spec_version":"17.15.0"}'
```

The first request returns `202`. Follow its `Location` header with a GET to
read the Run. Repeating the same request and key returns `200` with the
same Run ID. Changing the request with that key returns `409`. The TS 23.502
version is explicitly pinned at submission. For attached logs, register
the fixture from a path that will remain available to the investigation worker.

Run the Worker in another shell with access to that same log path. For a
four-domain replay, start the pinned 3GPP service and use the Git fixtures
from [the source evidence example](#add-commit-pinned-amf-source-evidence):

```bash
export AGENT_RUN_WORKER_DSN=postgresql://agent_worker:local-worker@127.0.0.1:15432/agent_runs
export AGENT_RUN_TENANT_ID=demo
export AGENT_RUN_MCP_URL=http://127.0.0.1:8765/mcp
export AGENT_RUN_FREE5GC_REPO=local_db/code-demo/free5gc.git
export AGENT_RUN_AMF_REPO=local_db/code-demo/amf.git
export AGENT_RUN_HISTORY_CASES=examples/public-fault-cases.jsonl
python -m free5gc_agent.run_service.worker
```

At `checkpoint_step: 6`, the Run is ready for audit. The Worker publishes
a report with `references_verified` when all four domains verify or
`needs_review` when evidence is missing or has changed. GET
`/v1/runs/{run_id}/evidence` returns scoped references, source statuses and
the current case evidence revision. GET
`/v1/runs/{run_id}/evidence/{evidence_id}` reads a single reference by ID.
Evidence records contain structured locators, content hashes and selected
structured details. A missing source or mismatched 3GPP version appears in
`source_status`. An unconfigured optional source is recorded as
`not_configured`.

Use `--once` to process one claimed step. Each successful collection stores
its evidence and checkpoint in one transaction. A Worker that exits before
commit leaves the task recoverable after its lease expires. A committed
checkpoint lets another Worker pick up the next step immediately.

The default lease is 30 seconds, with up to 3 attempts per step and a
5-second retry delay. Set `AGENT_RUN_LEASE_SECONDS`, `AGENT_RUN_MAX_ATTEMPTS`
and `AGENT_RUN_RETRY_SECONDS` in the Worker shell to tune those values. The
API uses `AGENT_RUN_QUEUE_LIMIT` (default 100 active Runs) and
`AGENT_RUN_TIMEOUT_SECONDS` (default 900 seconds). A full queue returns
`503` for new Runs while retries of accepted requests can retrieve their
existing IDs.

GET `/v1/runs/{run_id}/reports` returns report history, newest first. GET
`/v1/runs/{run_id}/reports/{version}` retrieves one immutable version with its
current validity. Each claim carries its evidence ID. The fixed sample's
root cause remains `undetermined`.

A reviewer can POST to `/v1/runs/{run_id}/evidence/{evidence_id}/withdraw` with
`operation_id`, `expected_revision` from the evidence list, and `reason`.
Repeating the same operation returns the saved event. A conflicting revision
or operation returns `409`. The old report is flagged if it cited that
evidence and its affected claim summary is hidden. If the newest report was
affected, the Worker picks up a new audit and saves another version. Continue
the Worker or invoke it once more with `--once`.

GitHub Actions runs the registration Run tests separately from the CLI and
investigation V0 checks. To repeat the Run tests, install `.[run]` and `httpx`,
set `AGENT_RUN_TEST_DSN` to the administrator connection string for a disposable
database, then run the test suite.

```bash
python -B -m unittest discover -s tests_integration -p 'test_run_*.py' -v
```

The [B7 acceptance test](tests_integration/test_run_e2e.py) starts an HTTP API
process, terminates a Worker after its first committed checkpoint, and starts
new Worker processes to complete four-domain collection and report review. It
then withdraws the spec evidence and checks the second report version. It
requires a disposable PostgreSQL 17 database, the official TS 23.502 V17.15.0
MCP index, and Git repositories containing the two commits pinned in the case
JSON. Missing inputs cause an explicit skip. From this repository root, set:

```bash
export AGENT_RUN_TEST_DSN=postgresql://ADMIN:PASSWORD@127.0.0.1:15432/agent_b7_test
export AGENT_RUN_B7_MCP_URL=http://127.0.0.1:8765/mcp
export AGENT_RUN_B7_FREE5GC_REPO=local_db/code-demo/free5gc.git
export AGENT_RUN_B7_AMF_REPO=local_db/code-demo/amf.git
python -B -m unittest discover -s tests_integration -p test_run_e2e.py -v
```

The B7 CI job is configured to repeat this test with separate API and Worker
containers, the same official MCP service and pinned source objects. The image
includes the optional Run API dependencies. The container path uses Linux host
networking in the CI runner and mounts the checkout read-only as `/src`.

### Verify caller identity and grant access to a case

Use the protected API factory for callers that authenticate with a bearer
token. Stop the previous Run API and Worker processes before applying
migration 005, then start them from the upgraded checkout. Use the same
runtime, worker and reviewer roles from the local example above. Grant each
caller the minimum role they need for each case:

| Role | Read the Run, evidence and reports | Submit a Run | Withdraw evidence |
| --- | --- | --- | --- |
| `viewer` | Yes | No | No |
| `operator` | Yes | Yes | No |
| `reviewer` | Yes | No | Yes |

```bash
python -m free5gc_agent.run_service.admin grant-case \
  --tenant demo --case-id AMF-DEMO-001 --actor investigator-1 --role operator
python -m free5gc_agent.run_service.admin grant-case \
  --tenant demo --case-id AMF-DEMO-001 --actor reviewer-1 --role reviewer
```

The actor is the token subject. The issuer must be trusted to assert
`tenant_id`. The API requires a signed RS256 access token with `typ=at+jwt`,
a trusted `kid`, and claims `iss`, `aud`, `exp`, `sub` and `tenant_id`.
It validates `nbf` and `iat` when present. For a fixed key, configure the
issuer, audience, key ID and PEM path together:

```bash
export AGENT_RUN_TOKEN_ISSUER=https://issuer.example.org
export AGENT_RUN_TOKEN_AUDIENCE=5gc-run-api
export AGENT_RUN_TOKEN_KEY_ID=run-key-1
export AGENT_RUN_TOKEN_PUBLIC_KEY=/absolute/path/to/run-api-public-key.pem
python -m uvicorn free5gc_agent.run_service.api:protected_from_environment \
  --factory --host 127.0.0.1 --port 8080 --no-access-log
```

To use an issuer's rotating keys, select JWKS mode with
`AGENT_RUN_TOKEN_JWKS_URL` and the same issuer and audience settings. Leave the
static key ID and PEM path unset. Run the protected Uvicorn factory shown
above with an outbound HTTPS path to that URL. For a private CA, set
`AGENT_RUN_TOKEN_JWKS_CA_FILE` to its trusted CA bundle. The API checks the
server certificate and hostname and uses the configured URL directly.

The API refreshes keys about once per minute with a two-second fetch deadline
and a minimum ten-second interval between attempts per process. When a refresh
fails, a cached matching key remains usable for up to five minutes from the
last successful fetch. The API drops keys absent from the latest successful
refresh. A request the API cannot verify because keys are temporarily
unavailable receives `503` before admission. When the API can establish that
the credential is invalid, it returns `401`. Plan key overlap and test the
issuer's claim format and rotation schedule before deployment.

Send `Authorization: Bearer <access-token>` with each request. Missing or
invalid credentials return `401`. An authenticated caller gets `404` for an
inaccessible case or resource and `403` if they may read the case but cannot
take the requested action. Evidence withdrawal also requires the configured
reviewer database role. Use `revoke-case` with the same arguments to remove
one role. Later requests check the new permissions, including historical
report reads and idempotent retries. The protected API logs the route
template, result and generated `X-Request-ID`.

Run intake keys on the protected API are scoped to the tenant, case and caller.
The existing loopback demo continues to use its previous keys. Reconcile
pending demo requests before switching the client to the protected API, then
use new keys there. Previously stored Run IDs remain valid after a case grant.

To repeat Stage C acceptance, install `.[run]` and `httpx`, and point
`AGENT_RUN_TEST_DSN` at an isolated PostgreSQL 17 instance. The test account
must be able to create disposable databases and roles. The test starts an
independent protected HTTP process using a generated test key.

```bash
python -B -m unittest discover -s tests_integration -p test_run_access.py -v
python -B -m unittest discover -s tests_integration -p test_run_jwks.py -v
```

The JWKS suite also runs a local HTTPS issuer with generated keys to cover
rotation, timeouts, cache expiry, authorization and recovery.

### Summarize a Run under a model budget

Use an existing Run whose latest report passed evidence review. The worker
can explicitly request an optional Ollama summary for that report version.
The API report remains available while the model runs or the summary degrades.

Apply migration 006 with the existing administrator, API, worker and reviewer
roles. Set the tenant's UTC-day budget using `AGENT_RUN_ADMIN_DSN`:

```bash
day=$(date -u +%F)
python -m free5gc_agent.run_service.admin set-model-budget \
  --tenant demo --actor budget-admin --utc-day "$day" --limit-tokens 4480
```

With `AGENT_RUN_WORKER_DSN` configured, use a local model and its installed
digest from Ollama's `/api/tags`. Set limits validated for that model and
deployment. This example reserves 2,240 tokens before sending each attempt.

```bash
export AGENT_RUN_TENANT_ID=demo
export AGENT_RUN_MODEL_URL=http://127.0.0.1:11434
export AGENT_RUN_MODEL_TAG=qwen3.5:9b
export AGENT_RUN_MODEL_DIGEST='<installed-model-digest>'
export AGENT_RUN_MODEL_CONTEXT_TOKENS=2048
export AGENT_RUN_MODEL_OUTPUT_TOKENS=192
export AGENT_RUN_MODEL_TIMEOUT_SECONDS=120
python -m free5gc_agent.run_service.worker --summarize-run "$RUN_ID" --report-version 1
python -m free5gc_agent.run_service.admin model-usage --tenant demo --utc-day "$day"
```

Replace `RUN_ID` and the report version with the audited Run and its current
report version. A worker reserves the configured context and output limits
before generation. The ledger settles Ollama's reported input and output
counts and keeps a separate hold if a dispatched request has unknown usage.
Replaying a settled summary for the same report reuses its recorded result.
A later controlled attempt checks expired reservations before sending. The
administrator's report shows confirmed input and output, active reservations
and unknown holds, with a per-Run and model breakdown. A reported overrun
blocks new attempts in that day's window.

Exercise the budget and crash paths using the isolated PostgreSQL test DSN:

```bash
python -B -m unittest discover -s tests_integration -p test_run_model_usage.py -v
```

The default tests use a local HTTP model fixture. For the real-model test,
set `AGENT_RUN_REAL_OLLAMA_URL`, `AGENT_RUN_REAL_OLLAMA_TAG`, and
`AGENT_RUN_REAL_OLLAMA_DIGEST`, then add `-k C_M08` to the command.

### Exercise the Kong HTTPS gateway

The [Compose test topology](deploy/kong/compose.yaml) publishes only Kong's
HTTPS listener on loopback. Kong uses a pinned OSS 3.9.5 image in DB-less mode.
The [route configuration](deploy/kong/kong.yaml) allows Run submission,
reads and evidence withdrawal under the HTTP Host `run.localhost`. The API
uses its protected factory and verifies signed access tokens and current case
grants. Kong rejects oversize bodies with `413` and route quota excess with
`429`. The API's queue exhaustion response stays `503` with `Retry-After`.

Run the disposable suite on Linux or a WSL distribution with Docker
integration, Docker Compose, Python 3 and OpenSSL:

```bash
bash deploy/kong/smoke.sh
```

The suite allocates a loopback port, generates a test CA and signing key, and
uses an isolated PostgreSQL volume. It verifies TLS, routing, authorization,
quotas, an upstream timeout after commit, and configuration rollback. On
exit it removes the test project and volume. To use an existing Agent image,
set `AGENT_IMAGE`. Without official inputs, this suite publishes a partial Run
report with the bundled log and history fixtures.

Add `--jwks` to exercise the HTTPS issuer through Kong and verify that the
authentication outage and Run queue responses can be distinguished.
GitHub Actions runs `bash deploy/kong/smoke.sh --official --jwks` after B7.
To repeat that mode, supply absolute paths to the same source inputs. The spec catalog
root contains `data/index/spec_clauses.sqlite3`. Use the pinned checkout and
the two bare Git repositories from the [CI B7 job](.github/workflows/ci.yml).

```bash
export KONG_B7_SPEC_CHECKOUT=/path/to/3gpp_spec_downloader
export KONG_B7_SPEC_CATALOG=/path/to/approved-3gpp-data-root
export AGENT_RUN_B7_FREE5GC_REPO=/path/to/free5gc.git
export AGENT_RUN_B7_AMF_REPO=/path/to/amf.git
bash deploy/kong/smoke.sh --official --jwks
```

The lab uses a single gateway with local per-IP counters, a private HTTP
upstream, and a local issuer fixture in JWKS mode. Real issuer integration,
cross-host upstream TLS and shared quotas have their own acceptance requirements.

### Drill a PostgreSQL backup and restore

The recovery drill uses disposable PostgreSQL 17 source and target instances,
synthetic case data, and the same four read-only official-source inputs as the
[Kong official-source test](#exercise-the-kong-https-gateway). Use Linux or WSL
with Docker, Docker Compose, Git, Python 3 and OpenSSL. From the repository root,
set those four absolute input paths and run the drill:

```bash
bash deploy/recovery/smoke.sh
```

The script builds an Agent image unless `AGENT_IMAGE` names an existing image
of this checkout. GitHub Actions reuses the tested B7 image. The recovery
command creates its own Compose projects and volumes and removes them on exit.
It emits the archive checksum, coverage marker, and observed recovery-point
and readiness times. PostgreSQL archives and fixture credentials are held in
temporary storage for the drill.

The drill exercises this recovery order:

1. Fence the source write services, capture the last verified marker, and
   create and hash a PostgreSQL custom-format archive.
2. Verify the archive and the empty destination's distinct PostgreSQL system
   identifier. Restore in one transaction, skipping source ownership and
   grants. Provision destination roles and reapply the matching Agent grants
   after validating recorded migration checksums.
3. Compare the restored records and reconnect read-only evidence sources.
   Check authenticated and revoked reads, retry a known submission, and
   resume a leased task from its last committed checkpoint.
4. For the post-backup gap, use the independent fixture journal to identify
   missing submissions, revocations and model attempts. Keep the write and
   model gates closed for unresolved effects. Reapply the known revocation
   before opening the read probe. If archive verification or restoration
   fails, keep the destination isolated and retry the intact archive on an
   empty target.

Results describe recovery of the synthetic workload on PostgreSQL 17.
Production backup cadence and cutover use separate acceptance.

### Drill PostgreSQL WAL point-in-time recovery

Use the same official-source inputs, tools, and optional `AGENT_IMAGE` as
the logical restore drill. From the repository root, run this in Linux or WSL:

```bash
bash deploy/pitr/smoke.sh
```

The drill accepts a synthetic Run during `pg_basebackup`, verifies the base
with `pg_verifybackup`, and publishes WAL to a disposable archive volume.
It exercises an archiver outage and retries, rejects a corrupt base, and
checks that a target missing required WAL fails before the named point.
Physical recovery copies into separate data volumes with separate containers
and networks. These copies share the source's PostgreSQL system identifier.
The base and archive volumes are read-only in the recovery projects.

The selected target pauses at a named restore point while application
services are fenced. The drill checks the restored Run and report and
confirms that a later Run and model attempt are outside the recovery point.
It ends recovery on a new timeline, reapplies the known revocation, and
opens an HTTPS route for authenticated reads. The route rejects submissions
and the Worker and model gates remain closed for unresolved effects. A
second paused target verifies the latest available recovery point.

Output includes WAL checksums, the selected rollback distance, the observed
archive recovery-point gap, and times to pause and to verify an authorized
read. The retention tests use a dry-run plan for fixture chains. The drill
removes its Compose resources on exit. Production archive storage, retention,
credentials, schedules, and failover remain deployment decisions.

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

```bash
python -m unittest discover -s tests -p test_case_history.py -v
```

### Run all four evidence lookups

Start the 3GPP MCP service and prepare the local Git repositories as described
above. This command runs the synthetic synchronization-failure case with all
four sources and writes the JSON report to a file.

```bash
python -m free5gc_agent --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git \
  --history-cases examples/public-fault-cases.jsonl > four-domain-report.json
```

In this replay, AMF line 3 records Authentication Failure and line 4 records
synchronization failure. The report includes TS 23.502 V17.15.0, the source
reference for the matching AMF branch, and two historical candidates. The
root cause is `undetermined`. The next evidence requested is correlated AUSF
and UDM logs for the same authentication attempt.

### Audit the report's references

Run the independent audit against the saved report. The auditor supplies the
trusted source inputs explicitly. It derives the lookup targets from those
inputs and compares them with the case binding and four structured evidence
domains in the report.

```mermaid
flowchart TD
    R["Saved registration report"] --> A["Compare structured references"]
    S["Trusted case, log, spec version and source paths"] --> V["Read AMF log, 3GPP MCP, Git and JSONL"]
    V --> A
    A --> D{"All reference checks verified?"}
    D -->|Yes| P["References verified"]
    D -->|No| H["Needs review with field paths or source errors"]
```

```bash
python -m free5gc_agent.audit_report --report four-domain-report.json \
  --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic \
  --version 17.15.0 \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git \
  --history-cases examples/public-fault-cases.jsonl
```

The audit JSON binds the result to the input report's SHA-256. A verified
reference set returns `references_verified` and exits 0. A mismatch or
unavailable source returns `needs_review` and exits 1. Invalid input returns
exit 2. Each failed check reports either mismatched field paths, such as
`$.normative_evidence[0].version`, or a source error. Independent checks
continue if a source is unavailable. If the original log cannot be read, the
source-branch binding and historical applicability also require review.

The audit covers source identity and structured evidence. A verified audit of
the synthetic case still has `root_cause: undetermined` in the original report.
Semantic evaluation of diagnostic hypotheses is a separate step.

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

The [CI workflow](.github/workflows/ci.yml) separates checks by runtime. It
runs for pull requests to `main` and pushes to `main` and `test/run-e2e`.

| Check | What it verifies | Inputs |
| --- | --- | --- |
| CLI and retrieval regression | Report contracts, evidence provenance, mismatch controls, and historical recall and applicability. | Python 3.11 and 3.12, repository fixtures and stubs, frozen historical queries. |
| Installed wheel and V0 investigation | Both dependency extras and packaged SQL entry points, plus intake, action validation, missing evidence, leases and budget boundaries. | Wheel installed outside the checkout, disposable PostgreSQL 17, scripted planner. |
| Registration Run and B7 | Persistence and reference review, native and container execution, Kong/JWKS, and isolated database recovery drills. | Disposable PostgreSQL 17. B7 uses a pinned 3GPP MCP catalog and pinned free5GC/AMF Git objects. |
| Agent image smoke | Both installed migration resources and JSON degradation with MCP unavailable. | Bundled synthetic case in a network-isolated container. |

The paired [local planner smoke](tests_integration/smoke_local_planner.py) is a
separate model check. Diagnostic accuracy, confirmed root causes, fresh
free5GC/UERANSIM captures and live Jira intake require their own acceptance
evidence.

```bash
python -m pip install .
python -B -m unittest discover -s tests -v
python -B -m unittest discover -s rag-eval -p test_compare_history_retrieval.py -v
python -B rag-eval/eval_history_cases.py
```

Run the frozen historical search queries and the four-domain replay from the repository root.
The replay uses the local MCP catalog with TS 23.502 V17.15.0 and the two Git
repositories prepared above. Fetch the alternate AMF commit for the
version-mismatch controls.

```bash
git -C local_db/code-demo/amf.git fetch --depth=1 --no-tags \
  https://github.com/free5gc/amf.git e677956010827159394054e4af490ca564dc9ebc
python rag-eval/replay_four_domains.py \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git
python rag-eval/audit_four_domains.py \
  --free5gc-repo local_db/code-demo/free5gc.git --amf-repo local_db/code-demo/amf.git
```

The historical evaluation scores recall and applicability separately. The replay
checks the report with all four sources configured and then withdraws a cause,
changes a code or spec version, or removes the history source. The audit replay
changes saved citations and tests unavailable sources independently. See
[evaluation details](rag-eval/README.md#历史案例检索与四域回放).

The optional [historical retrieval comparison](rag-eval/README.md#历史案例向量对照) uses local
Ollama to measure dense retrieval and RRF against the same frozen BM25 baseline. The
Agent CLI uses SQLite BM25 for historical cases.

## License

[MIT](LICENSE)
