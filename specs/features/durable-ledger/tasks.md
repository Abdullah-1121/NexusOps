# Tasks — Durable Incident Ledger (D-17, closure item 2 = **T-8.2**)

Page location is its own directory (like every unit of work per AGENTS.md), but the task id stays **T-8.2** because `specs/tasks.md` and the D-18 closure plan already reference that number.

Phase gates per AGENTS.md: 1 socratic-architect → 2 ponytail → 3 implementation → 4 adversarial-reviewer → 5 feynman. Task state: **todo → in-progress → done → blocked**. Update the board (`specs/tasks.md`) after each verified cycle.

| # | Task | Phases 1–5 | Verified |
|---|---|---|---|
| 8.2 | Durable incident ledger: append-only JSONL event journal (`data/journal/YYYY-MM-DD.jsonl`), `app/journal.py` (Pydantic v2 entry + `append` + tolerant `replay` + `JournalRecorder` bus subscriber), dedupe rebuild on boot, `/api/status` journal block, `data/` gitignored; six guarantees pinned by pytest; live restart-durability demo | **in-progress** (Phase 1 **approved** 2026-10-06) | Phase 1 approved; spec written (`specs/features/durable-ledger/spec.md`), D-17 recorded in `specs/design.md`. Implementation + proof pending. |

## Phase 1 (2026-10-06) — decided, approved by user

1. **Storage:** append-only JSONL, one file per day. Rejected: one big JSON (a torn mid-rewrite file destroys the history; human inspection is also worse), SQLite (right tool for queries at scale, wrong tool for human inspection today; premature), Redis-only (dies with the box — that *is* the bug we're fixing).
2. **Granularity:** one line per state change (event log). Rejected: one line per incident rewritten in place (rewriting breaks the append-only crash-safety property and loses intra-incident history), one line per completed incident (throws away the decision sequence — the part the dataset needs).
3. **Write-failure policy:** never crash the console; log loudly, count, expose the counter. Availability of an incident tool > completeness of its audit trail — but the gap must be *visible*, never silent.
4. **Dedupe:** Redis stays the hot path, the journal is the truth; boot replay rebuilds the seen-set.
5. **Hook:** one new `EventBus` subscriber (`seed=False`); no changes to graph/worker/pipeline stages. Discovery: the bus already publishes every lifecycle event type with a per-incident monotonic `seq`. **Post-hoc audit 2026-10-07: the actual vocabulary is 11 types, not the 15 first written** (`ingest, classified, manual_review, escalating, tool_call, plan, gate_open, rollback, done, decision, error` — `done` was missing from the old list; `classify`/`rca` are node names; `evidence`/`rollback_result`/`manual_review_reason` are payload keys). Correction recorded in `spec.md` and `design.md`.

## Sub-steps (Phase 3 checklist)

- [x] Context7 stamp for **Pydantic v2**: `ConfigDict(extra="forbid")`, `model_dump_json`, `model_validate_json`, `ValidationError` — **VERIFIED Pydantic 2.13.5** (installed) via Context7, signatures confirmed as of 2026-10-06.
- [x] `app/journal.py`: `JournalEntry` (v1) + `append()` (append-mode, flush, no fsync, contained failure).
- [x] `replay()`: streaming, ordered across day-files, skip-and-count bad lines, never raises.
- [x] `JournalRecorder`: `bus.subscribe(seed=False)` → entry → append.
- [x] Bus change: `subscribe(seed: bool = True)` (default preserves the WebSocket's catch-up behavior).
- [x] Boot replay → rebuild dedupe seen-set → union into runtime dedupe (batched `SADD`).
- [x] `/api/status` journal block (`dropped_writes`, `skipped_lines`).
- [x] `.gitignore`: add `data/`.
- [x] Pytest: **8 tests for the six acceptance guarantees** (`tests/test_journal.py`), incl. a real `SIGKILL`-mid-stream subprocess proof.
- [ ] Live demo: real incident → `cat` the journal → crash the console → intact after restart + dedupe refuses re-delivery.

## Phase 3 verification (2026-10-06)

- `tests/test_journal.py`: **8 passed** (1.14 s).
- Full suite: **117 passed** (11.62 s) — 109 pre-existing + 8 new, no regression.
- `data/` does not exist after a full run → tests write nothing to the operator's journal (verified by inspection).

## Bugs & mistakes (Phase 3) — postmortem 2026-10-06 #2

**Symptom:** the full suite hung (>10 min, killed). Per-file watchdog pinned it to `tests/test_serve.py`: 13th test failed, 14th hung forever on `ws.receive_json()`.

**Execution lifecycle of the failing path:** `clean_test_db` (autouse) **flushes** db 15 → app boots → the new boot replay read the **real** `data/journal/2026-10-06.jsonl` (written by *earlier* test runs, containing the fixture id `c-01`) → `SADD c-01` back into the just-flushed dedupe set → the test's own POST arrived as a quiet **duplicate** → never enqueued → the worker never ran → **zero** socket events → the receive blocked with no timeout.

**Mental-model error:** treating the journal directory as inert configuration. A durable, append-only, shared store is **global mutable state**; and because the boot path *reads it back into Redis*, test garbage became a **behaviour change** (dedupe), not just disk litter. A test-only leak with a production-shaped blast radius.

**Immediate fix:** `create_serve_app(..., journal_dir=None)` — injectable for the same Ponytail reason `fixtures`/`checkpoint_path` already are. Six `TestClient` call sites now pass `tmp_path / "journal"`; the polluted `data/journal/` was deleted (test-only ids: `c-01`, test UUIDs).

**Guardrails (class, not symptom):**
1. `journal_dir` injection + `data/` gitignored → tests cannot write the operator's ledger.
2. `tests/conftest.py::_socket_reads_have_a_deadline` wraps the single method every socket wait in the suite goes through (`WebSocketTestSession.receive_json`) so any missing event **fails after 10 s** instead of hanging CI forever. A loop counter (`len(events) < 8`) cannot do this: it counts events that *arrived*, and in a hang zero arrive.
3. The live-cycle test asserts `duplicate is False` right after the POST, so a dedupe regression names its own cause instead of surfacing as a mystery timeout.

**Proof the guardrail works:** db 15 was re-poisoned with `c-01` *on purpose* (`SADD nexusops:incidents:seen c-01`), then `tests/test_serve.py` ran → **14 passed in 3.00 s**. The isolation is real, not luck.

## Phase 4 findings (2026-10-06) — adversarial review of the T-8.2 diff

Contract applied per AGENTS.md §3 Phase 4 (edge cases · race conditions · memory leaks · schema hallucinations · challenge the 2 weakest lines). **Note: the referenced `.skills/adversarial-reviewer/SKILL.md` does not exist** — no `SKILL.md` anywhere in the repo (AGENTS.md names four skill files under `.skills/`, none are present). Reviewed against AGENTS.md's own written contract instead; the missing-skills gap is an open thread, not silently ignored.

**Four defects found in my own code, all fixed:**

| # | Class | Finding | Fix |
|---|---|---|---|
| F1 | edge case | `_seed_dedupe_from_journal` caught only `RedisError`, so an `OSError` on journal *read* escaped the lifespan → **the console refused to boot**. This inverted the feature's own headline invariant. | catch `(RedisError, OSError)`; log loudly, boot anyway |
| F2 | silent failure | A dead recorder task still reported `dropped_writes: 0` — **healthy-looking while recording nothing**. | `journal.recorder_alive` in `/api/status`, from `journal_task.done()` |
| F3 | race condition | `bus.subscribe()` ran when the task *first executed*, after the worker task was already created → an event published in that window was **lost forever** (`seed=False` never backfills). Saved by scheduling luck, not design. | subscribe in `JournalRecorder.__init__` (synchronous, before any task exists) → zero-width window |
| F4 | leak/hygiene | `journal_task.cancel()` was never awaited → shutdown returned with cancellation pending. | cancel + await; `CancelledError` swallowed as expected, pre-existing exceptions logged instead of thrown back through the lifespan |

**Weakest line #1 — CHANGED, not defended:** the recorder's per-event `except (KeyError, TypeError, ValueError)` was narrow enough that an unknown bad-input type would kill the loop. Broadened to `except Exception`: the invariant becomes unconditional — *no single event can kill the ledger* — and every skip is counted (`dropped_writes`) and logged at exception level, so containment stays visible rather than silent. `CancelledError` is a `BaseException` (py3.8+), so shutdown still interrupts the loop.

**Weakest line #2 — DEFENDED with a recorded limitation:** the recorder does **synchronous disk I/O on the event loop** (`fh.write()` inside `append`). If a write ever *stalls* — network-attached storage, a kernel stall — the **whole event loop blocks**: every HTTP request, the WebSocket, the worker. Defense: (a) local-disk writes are microseconds; (b) a *full* disk fails fast with `ENOSPC`, which we count rather than hang on; (c) the threat model is local Docker-layer storage. The fix we are NOT taking: a single writer thread + queue — correct for network storage, but it introduces ordering/ownership problems for zero measured need (Ponytail). **Recorded as a known limitation of D-17; revisit if the journal ever moves to network-attached storage.**

**Guardrail proof (revert-and-bite):** F1's fix was temporarily reverted and `test_boot_survives_an_unreadable_journal` was run against it → `IsADirectoryError` escaped the lifespan, **test failed, console would not boot**. Fix restored, test passes. A test that passes either way proves nothing; this one provably bites.

**Phase 4 evidence:** `tests/test_journal.py` 9 passed · `tests/test_serve.py` 15 passed · **full suite 119 passed in 9.84 s** (117 → 119: +F1 boot test, +F3 construction-subscription test; F2 folded into the status test).

## Phase 5 gate — WAIVED BY USER 2026-10-07 (recorded as a waiver, **not** as a pass)

Outcome at waiver: **1 of 3 answered correctly.**

- **Q3** (flush vs fsync — durability scope) — **correct**: `flush` hands the pages to the OS, `fsync` writes them to physical media, and we deliberately claim no power-cut / physical-disaster protection.
- **Q1** (disk fills mid-incident — name the two places to spot the loss + does the console die) — **unanswered after the re-teach.** The original answer inverted the feature's invariant: *"the console will fail loudly"* and *"we don't want to miss any events"*. Re-taught with live evidence (`append()` does not raise; `dropped_writes` went 0→1; the **log** is the loud part). The correct answer remains open: **the console does not die** — the loss is visible only in the log and in `/api/status.journal.dropped_writes`, and the design *does* accept losing the events, provided the gap is counted.
- **Q2** (why `bus.subscribe()` runs at construction instead of on the first line of `run()`) — **unanswered.**

Waived on the developer's explicit request to prioritize AI-engineering depth over process depth (precedent on the board: feature 4, *"Phase 5 skipped-by-user, recorded"*). **Both unanswered questions stay on this page as open artifacts** — they are the cheapest possible audit of whether D-17 was understood or merely generated, and they should be answered before anyone claims this design was reasoned about.

Remaining before T-8.2 can close: the **live crash-restart demo** (R-9 evidence — real incident → `cat` the journal → kill the in-container console → journal intact, `dropped_writes: 0`, re-delivered incident deduped). Needs the D-19 stack. **Enabler landed 2026-10-07:** compose bind-mounts `./data/journal:/data/journal` + sets `NEXUSOPS_JOURNAL_DIR=/data/journal` (D-17's deferred volume — the host must be able to READ the journal for the observe→improve report; `data/` is gitignored and must be world-writable for the container's appuser).

## Context7 stamps

- **REQUIRED before Phase 3 code:** Pydantic v2 (`pydantic` — the one external library this feature calls). Standard library (`json`, `pathlib`, `datetime`) needs no stamp.
- Bus/Redis/FastAPI APIs used here are **existing repo usage**, not new external API surface — no new stamp.

## Setup / demo

- Journal lands in `data/journal/<YYYY-MM-DD>.jsonl` (gitignored). Inspect with `cat`, `jq`, or `grep '<incident_id>' data/journal/*.jsonl`.
- Demo requires the supervised stack (D-19): `open -a Docker` then `docker compose up -d`.