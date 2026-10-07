# Feature Spec — Durable Incident Ledger (D-17, closure item 2 of 6)

System context: `specs/design.md` D-18 (audit, closure plan), **D-17** (this feature's approved design), R-9 (restart flushes the console's working set), D-2 (dedupe survives restarts — holds for ingest only), D-19 (supervision: restarts now happen *by design*, which is what makes durability urgent).

## Why now (the coupling that makes this the next task)

D-19 made unattended restarts routine: the console is now restarted automatically on crash, wedge, and host reboot. **Supervision without persistence is automated amnesia** — we just built the machine that forgets on a schedule. The scorecard row *State survives restart ✗* (D-18) is the last ✗ in the availability family.

## Phase 1 decision — **APPROVED** (2026-10-06)

**Append-only JSONL event journal, one file per day, one line per state change, written by a single subscriber on the existing `EventBus`.** Full comparison and reasoning in `specs/design.md` D-17. Summary of the three calls:

1. **JSONL over one big JSON / SQLite / Redis-only** — human-inspectable by construction (requirement), crash-tolerant by construction (a torn last line costs one record, not the file), O(1) appends, stdlib only.
2. **Event log (one line per state change) over one line per incident** — appends only, never rewrites (keeps crash-safety at every level), and preserves the decision *sequence*, which is the part the improve-loop dataset needs.
3. **Redis stays the hot path; the journal is the truth** — dedupe keeps using Redis at runtime; on boot we replay the journal to rebuild the seen-set. Belt and suspenders: fast in-flight, durable across restarts.

## Hook point — why this is nearly free (the discovery that shaped the design)

`app/bus.py` `EventBus` is already **fan-out** (`_readers: set[asyncio.Queue]`) and already publishes **every** lifecycle transition with a per-incident monotonic `seq` (**11 verified event types, audit 2026-10-07 by reading every `publish(...)` call site**: `ingest`, `classified`, `manual_review`, `escalating`, `tool_call`, `plan`, `gate_open`, `rollback`, `done`, `decision`, `error`). Earlier drafts claimed 15 — **corrected**: `classify`/`rca` are graph *node* names, and `evidence`, `rollback_result`, `manual_review_reason` are *payload keys* on `tool_call`/`rollback`/`done`, never event types; `done` was missing from the old list.

So the journal is **one new subscriber**: `bus.subscribe(seed=False)` → validate → append one line. **Zero changes to the graph, the worker, or the pipeline stages.** One small bus change is required (a `seed: bool = True` parameter) so the recorder doesn't journal the WebSocket's catch-up burst as if it were live.

## What this feature does (in scope)

- **`app/journal.py`** (new, stdlib + Pydantic v2 only):
  - `JournalEntry` — `extra="forbid"`, fields: `v: int = 1` (on-disk schema version), `incident_id: str`, `seq: int`, `event: str`, `at: str` (ISO-8601 UTC), `payload: dict` (bus payload verbatim).
  - `append(entry, journal_dir)` — appends one line to `data/journal/YYYY-MM-DD.jsonl`, `flush()` per line. **Never fsync**: we guarantee survival of *process/container death* (the R-9 failure class), not power loss; fsync-per-line costs milliseconds and buys a threat model we don't have.
  - `replay(journal_dir)` — streaming reader over all day-files in order; **skips and counts** any line that fails to parse or validate; never raises on bad data (a torn line must not take the console down).
  - `JournalRecorder` — the bus subscriber; builds entries and appends them.
  - **Failure policy (D2):** a journal write failure is caught, logged loudly (`logger.exception`), counted, and **never propagated** — an incident tool that dies during an incident is worse than one with a gap in its log. The gap is made *visible* (see `/api/status`), never silent (AGENTS.md §3).
  - **Dedupe durability (D3):** on boot, `replay()` rebuilds the seen-set of incident ids that carry an `ingest` entry; that set is unioned into the runtime dedupe path so a restart cannot re-deliver an already-accepted alert (closes R-9's second half).
- **`/api/status`** gains a `journal` block: `{"dropped_writes": n, "skipped_lines": n}` — the honest health of the journal itself. (`/api/status` is not a contract in `requirements.md`; the additive field is recorded here as this feature's spec.)
- **`data/` added to `.gitignore`** — runtime data is never committed.
- Tests pinning each guarantee (torn line, kill-mid-write, write-failure, dedupe-after-restart, no-double-journal of the bus seed burst).

## Out of scope (recorded)

- **Retention/compaction/rotation.** Daily files make retention a delete; no policy until there's a reason.
- **A journal viewer UI.** Human inspection today is `cat`/`jq`/`grep`. The dashboard and `/film` player stay the operator surfaces.
- **The eval harness.** The journal *is* the dataset output; building the improve-loop over it is a later task.
- **Remote durability** (object storage, replicas) and **schema migrations** beyond the `v` field — YAGNI at our volume.
- **Multi-writer safety.** Guaranteed by D-19: exactly one console worker, one recorder. If we ever run two, the journal needs locking — recorded, not built.

## Acceptance

- `pytest` journal suite green, each guarantee pinned:
  1. append → exactly one line, valid JSON, `v == 1`.
  2. torn final line (truncated write) → `replay()` yields every earlier entry, counts the bad line, **raises nothing**.
  3. SIGKILL mid-write in a subprocess → file is never corrupt; at most the last line is lost.
  4. write-failure (unwritable dir) → `append()` does not raise, `dropped_writes` increments, error logged.
  5. dedupe-after-restart → an incident id present in the journal is refused as duplicate by a fresh runtime.
  6. bus integration → a published event is journaled with the same `seq`; the subscribe-seed burst is **not** double-journaled.
- Full existing suite still green (109+ tests).
- **Live proof (the demo):** fire a real incident in the console → `cat data/journal/<today>.jsonl` shows the lifecycle lines in `seq` order. Then `docker compose kill console` (operator-stop class) or kill the in-container process (crash class, per the D-19 finding) → after restart the journal is intact, `/api/status` reports `dropped_writes: 0`, and re-delivering the same incident id is **deduped, not re-run**. R-9 closed.