# NexusOps

**An incident-triage agent that classifies an alert, gathers evidence, and drafts a remediation plan. Every rollback waits at a human approval gate, and every model failure ends in a loud `manual_review` state instead of a guess.**

![Python](https://img.shields.io/badge/python-3.12-blue) ![tests](https://img.shields.io/badge/tests-134%20passed%20(local)-brightgreen)

## The problem

An LLM agent wired straight to production fails in three quiet ways. It decides on its own when to escalate. It hides provider errors behind a plausible half-plan. And it takes destructive actions with nobody watching. NexusOps makes each of these impossible by construction:

- **Escalation is a plain function, not a model judgment.** The incident goes to the frontier model when the severity hint is `critical`, confidence is below 0.6, or the classification is ambiguous.
- **Any model or tool failure becomes a typed `manual_review` state.**
- **Rollback cannot run until a human approves it.** The LangGraph `interrupt()` gate enforces this; the system never remediates unattended.

## Architecture

```mermaid
flowchart LR
    A[Alert POST /webhook/incident] --> V[FastAPI + Pydantic v2<br/>extra=forbid → 422]
    V --> R[(Redis<br/>Lua SADD+LPUSH<br/>atomic dedupe)]
    R --> W[Worker]
    W --> C[SLM classify<br/>severity, confidence, ambiguous]
    C --> E{Escalate?<br/>rule D-4}
    E -->|no| P[RCA + plan · SLM]
    E -->|yes| F[RCA + plan · frontier]
    C -. MCP stdio .-> T[fetch_service_logs<br/>query_prometheus_metrics]
    T -.-> P & F
    P & F --> G[[Human gate<br/>LangGraph interrupt]]
    G -->|approve| RB[trigger_github_rollback<br/>scoped tag via GitHub REST]
    G -->|reject| X[rejected · nothing fires]
    C & P & F -->|model error| M[manual_review]
    W -.events.-> B[EventBus] --> WS[WebSocket → React console]
    B --> J[(JSONL journal)] --> S[eval scoreboard + LLM judge]
```

| Deterministic (code) | Probabilistic (LLM) |
|---|---|
| Validation, dedupe, queue — `app/ingest.py` | Severity classification — `app/state_machine.py` |
| Escalation rule, gate, state transitions — `app/state_machine.py` | Root-cause hypothesis + plan, schema-pinned — `app/models.py` |
| Evidence tools over real MCP — `app/mcp_server.py`, `app/evidence.py` | LLM-as-judge grading — `app/benchmark.py` |
| Rollback (stdlib `urllib`) — `app/rollback.py` | |
| Journal + boot replay — `app/journal.py`; serving + worker — `app/serve.py` | |

All model calls go through one function, `complete_json`. It talks to any OpenAI-compatible endpoint and opens an OpenTelemetry `gen_ai.*` span for every call.

## Key engineering decisions

Each decision has a full comparison of the options in [`specs/design.md`](specs/design.md).

- **A quota error is not retryable (D-9).** An early retry wrapper allowed 3 tries with backoff. On a free tier capped at 20 frontier requests per day, it burned the whole day's quota retrying `429`s. `_quota_exhausted()` now classifies daily-cap responses as terminal, and in-process retries are capped at 2. *Trade-off:* one real transient blip can still reach `manual_review`.
- **Dedupe and enqueue run as one Lua script (D-2).** With separate calls, a crash between `SADD` and `LPUSH` would mark an alert as seen without ever queuing it, so the alert would be lost silently. *Trade-off:* Redis is a hard dependency. Without it, the webhook returns `503` and offers no degraded mode.
- **Golden replay separates "the machine works" from "the model is smart" (D-8).** Free-tier outages made live runs unusable for judging the state machine. `--golden` runs the real graph with deterministic fakes standing in for a perfect model. *Trade-off:* it proves routing, gating and rollback, not answer quality.
- **The journal is append-only JSONL, not SQLite (D-17).** A torn final line costs one record, a person can `cat` the file, and it needs only the standard library. A failed write is counted in `/api/status` (`dropped_writes`) and never takes the console down. *Trade-off:* there is no fsync, so the journal survives a process or container crash but not power loss.
- **Supervision checks whether the app is serving, not just alive (D-19).** Docker's `restart:` policy misses a process that is running but stuck. `scripts/run_guard.py` probes `/api/status` and kills the console after 3 timeouts so Docker restarts it. This was verified with a live `kill -9`.

**A real failure story:** the first live eval run graded 3 approved rollbacks as failures. The cause was a GitHub `403 Resource not accessible by personal access token`. The gate and the attempt were correct, and the error was raised and journaled. It was a token-scope problem, and the report surfaced it instead of hiding it ([`observe-improve/tasks.md`](specs/features/observe-improve/tasks.md), F6).

## Verification & benchmarks

There are 30 synthetic incidents with ground truth (`build_fixtures()` in `app/benchmark.py`). One is a deliberate duplicate that the webhook dedupes, so 29 are delivered.

| What | Result | Setup & source |
|---|---|---|
| Machinery audit (golden replay) | **29/29 pass** on all 5 checks: parked at the gate, decision matches, rollback executed exactly when approved, plan valid, severity correct | `python -m app.benchmark --golden`; re-run 2026-12-01, ~11 s, 0 tokens, no network |
| Live behaviour scoreboard | **87.4% (76/87)**: gate 100%, decision 82.8%, severity 79.3%; NG-1 rollback contract 89.7% | 29 live incidents on the Gemini free tier, 2026-10-07; recorded in [`specs/features/observe-improve/tasks.md`](specs/features/observe-improve/tasks.md). The journal (`data/`) is gitignored, so this run can't be reproduced from the repo |
| Live semantic judge (root cause, plan quality) | **Not yet measured** | Every attempt was quota-blocked. [`judge_report.json`](judge_report.json) (OpenRouter free tier) records `429`s and 13/29 `manual_review` outcomes: proof of loud degradation, not of model quality |

The tests cover ingest and dedupe, the escalation rule, the gate and rollback invariants, MCP tools, WebSocket ordering, the journal (including torn lines), the supervision guard, tracing, and the eval report. Fake judges keep all of them at zero tokens.

```bash
.venv/bin/python -m pytest -q              # 134 passed
.venv/bin/python -m app.benchmark --golden # machinery audit, 0 tokens
.venv/bin/python -m app.benchmark --smoke  # fast CI-style smoke
python scripts/journal_report.py [--judge --limit N]   # scoreboard over the journal
```

## Quickstart

You need Python 3.12 and a Redis server on `localhost:6379`. The built frontend is committed, so Node isn't needed to run the console.

```bash
git clone https://github.com/Abdullah-1121/NexusOps.git && cd NexusOps
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
redis-server --daemonize yes
.venv/bin/python -m scripts.run_console --smoke   # 0 tokens → http://localhost:8137
```

`--smoke` runs the real pipeline with deterministic model fakes. Drop the flag and set a key to make live calls. Add `--slm-rca` to run the root-cause stage on the small model.

**Fire an alert** (unknown fields are rejected with `422`):

```bash
curl -X POST localhost:8137/webhook/incident -H 'content-type: application/json' -d '{
  "incident_id": "inc-01", "occurred_at": "2026-12-01T10:00:00Z",
  "source": "prometheus", "service": "checkout-api",
  "message": "p99 latency 4.2s, 5xx rate 18%", "severity_hint": "critical"}'
# 202 {"incident_id":"inc-01","duplicate":false}
```

A few seconds later, `GET /api/status` shows the incident parked and waiting for you: `"gates_waiting": ["inc-01"]`. Approve or reject it in the console.

**Supervised stack (Docker).** `cp .env.example .env && mkdir -p data/journal && chmod a+w data/journal && docker compose up --build`. This runs Redis plus the guarded console on `:8137`, in live mode with `--slm-rca`.

| Variable | Required | Purpose |
|---|---|---|
| `NEXUSOPS_LLM_API_KEY` | live mode | Provider key |
| `NEXUSOPS_LLM_API_URL` | no | OpenAI-compatible base URL (default OpenRouter; live runs used Gemini's `v1beta/openai`) |
| `NEXUSOPS_SLM_MODEL` / `NEXUSOPS_FRONTIER_MODEL` | live mode | Small classifier model / escalation and judge model |
| `NEXUSOPS_RCA_MODEL` | no | `frontier` (default) or `slm` |
| `NEXUSOPS_REDIS_URL` | no | Default `redis://localhost:6379/0` |
| `NEXUSOPS_GITHUB_REPO` / `NEXUSOPS_GITHUB_TOKEN` | for real rollback | Fine-grained token scoped to one throwaway repo |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | no | OTLP/HTTP collector (`scripts/start-jaeger.sh`). If unset, spans go to stderr |

## Repository structure

```
app/serve.py          console: webhook + worker + /api/status + /ws + static frontend
app/state_machine.py  LangGraph graph: classify → escalate → evidence → RCA → gate
app/models.py         complete_json: OpenAI-compatible client, strict JSON, traced
app/ingest.py         webhook contract + atomic Lua dedupe
app/mcp_server.py     3 MCP tools (logs, metrics, rollback)
app/journal.py        append-only JSONL journal + damage-tolerant replay
app/benchmark.py      fixtures, golden/smoke/live runs, LLM judge
scripts/              run_console, run_guard (supervisor), journal_report (eval)
frontend/             React 19 + Vite + Tailwind v4 operator console
specs/                requirements, design decisions D-1…D-20, per-feature tasks
tests/                pytest suite (134)
```

## Known limitations & next milestones

| Limitation | Next step |
|---|---|
| No auth: anyone on the network can press "approve" (R-6) | Auth on the console and API before any real user ([D-18 plan](specs/design.md) item 3) |
| No CI, so the test count is a claim, not a gate (R-7) | GitHub Actions: pytest + `tsc -b` + Vite build + `--smoke` |
| Evidence tool backends are synthetic; the MCP protocol is real (NG-2) | Swap in real log and metrics backends behind the same tool signatures |
| Semantic quality has never been measured on a funded model | One funded `journal_report.py --judge` run |
| Severity misses at the info↔warning↔critical boundaries (6/29 live) | Anchored severity rubric, measured against the same 29 |
| Incidents run one at a time; the in-memory checkpointer loses a parked gate on restart (D-3) | SQLite checkpointer once parked gates must survive restarts |
| When no collector is running, the OTLP exporter prints retry noise (R-8) | Run the collector or drop the exporter |

---

No license file yet, so all rights are reserved by default. Specs are the source of truth: [`requirements.md`](specs/requirements.md) (what), [`design.md`](specs/design.md) (how, with decisions D-1…D-20), [`tasks.md`](specs/tasks.md) (board).
