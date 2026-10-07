# Spec — Observe→Improve eval loop (D-20, feature 9, task 9.1)

**The gap this closes:** NexusOps can *run* an agent, but it cannot prove the agent *got better*. Any prompt, model, or tool change today is judged by vibes. This feature turns D-17's journal into the measurement loop: **observe (what happened) → grade (was it good) → change → grade again.**

This is D-17's explicitly promised **third win** (`specs/design.md`, D-17: *"becomes the eval dataset of the observe→improve loop"*).

## Scope

Two slices, chained. Slice A is the primary layer; Slice B layers on top.

### Slice A — the scoreboard (deterministic, **0 tokens**)

`scripts/journal_report.py` reads `data/journal/*.jsonl` and prints, per incident and in aggregate:

- **Stages seen**, in order (`ingest → classified → … → decision → rollback`).
- **Facts a human can check without an AI:** did a human gate happen (`gate_open` + `decision`)? did it roll back exactly once (NG-1)? did it escalate? did any `error` fire, and of what kind?
- **Latency:** alert → gate, alert → terminal (computed from event `at` timestamps, not server claims).
- **Ground-truth comparison where an answer key exists:** incidents whose id matches a fixture get severity / expected-decision compared against `Fixture.ground`. Incidents with **no** answer key are reported as such — never silently passed.
- **Aggregates:** counts, rates (escalation, gate, rollback-once, error), latency median/max.
- **Data health, printed first:** days covered, entries read, `skipped_lines` (damage the reader itself tolerated).

### Slice B — the examiner (LLM-as-judge, reuses feature 5)

`journal_report.py --judge [--limit N]` translates each journal incident into feature 5's existing `IncidentResult` and runs it through the existing `judge_result(judge, result)` rubric — **severity match, root-cause match, plan actionability, gate compliance** — against `Fixture.ground`.

- **Only fixture incidents are judged by default** (only they have ground truth).
- `--limit` caps spend; existing quota guards are reused, not reimplemented.
- The `judge` callable is injected, so tests grade with a **fake judge** and spend zero tokens.

## Non-goals (deliberate)

- No new dependency; stdlib + what feature 5 already imports.
- No storage layer: the journal is read, never written, by this feature.
- No dashboard/UI — stdout table + optional `--json`.
- No judge prompt redesign — feature 5's rubric is reused verbatim.
- No grading of incidents lacking ground truth: behaviour facts are reported, correctness is left explicitly unclaimed.

## Known limitation (stated, not hidden)

**A dropped write leaves no trace in the file.** `dropped_writes` is a process-memory counter published live in `/api/status`; the journal cannot record an event it never received. Therefore the report can verify *read-side* damage (torn/foreign lines it tolerated) but can only show *write-side* drops if the console is reachable at run time — and must say so plainly when it isn't.

## Acceptance (provable)

1. Missing/empty journal dir → friendly "no journal data" message, **exit 0** (no traceback).
2. Journal containing a torn line → report renders **and** reports `skipped_lines: 1`.
3. Fixture incident present → severity/decision compared against `Fixture.ground`; non-fixture incident → flagged **no answer key** (never auto-passed).
4. Aggregates on a synthetic journal (built in `tmp_path`) pinned exactly by pytest.
5. **Slice A runs with all model credentials removed** from the environment and still succeeds — the proof it spends zero tokens.
6. Slice B with an injected fake judge → four verdicts, each with a reason, on one fixture incident, zero tokens.
7. Latency numbers derived from event `at` fields, never from a server-side clock claim.

## Phases

| Phase | State |
|---|---|
| 1 Socratic architect | **approved by user 2026-10-07** — Option C (A then B) over A-only and B-only; recorded as **D-20** in `specs/design.md` |
| 2 Ponytail | **done 2026-10-07** — stdlib only; no new packages; reused `replay()`/`JournalStats`/`build_fixtures()`; stripped: report class hierarchy, HTML output, caching, storage layer; `scripts/` path bootstrap to keep script-form + module-form execution working |
| 3 Implementation | **done 2026-10-07** — **Slice A** (`scripts/journal_report.py`): reads via `replay()`, behaviour facts + fixed-choice checks vs `Fixture.ground`, latencies from `at` stamps, health header (live write-drops via `/api/status`, graceful "unknown"); **Slice B (`--judge --limit`): `journal_to_result` translation → existing `judge_result` via `_judge_all`** (reused verbatim), injected judge (fake-judge tests, zero tokens), outage → INCONCLUSIVE, `--json-out` grades. **14 report tests, 133 total green.** |
| 4 Adversarial review | **done 2026-10-07** — 2 weakest lines **changed** (F1 double event loop → single `_grade_all`; F2 A/B first-wins divergence); 2 defended (F3 OTLP retry noise = T-8.5, non-blocking; F4 O(n) memory bounded by per-day files). Recorded in `tasks.md`. |
| 5 Feynman | pending |

## Audit trail — payload keys verified by reading the source (2026-10-07)

Slice A's fact extraction was written against the **actual publishers**, audited by reading every `bus.publish(...)` call in `app/serve.py` + `app/dashboard.py` (never guessed):

| event | verified payload keys |
|---|---|
| `ingest` | occurred_at, source, service, message, severity_hint, status_code, error_type, stack_trace, metadata, summary, context |
| `classified` | severity, affected_service, triage_confidence, ambiguous, model_env [+stamp] |
| `manual_review` | reason, stage ("classify"\|"rca") [+stamp] |
| `escalating` | depth_model [+stamp] |
| `tool_call` | evidence [+stamp] |
| `plan` | plan, requires_approval, model_env [+stamp] |
| `gate_open` | plan, waiting [+stamp] |
| `rollback` | rollback_result [+stamp] |
| `done` | terminal, t_resolve_ms, manual_review_reason |
| `error` | error |
| `decision` | decision, actor[, reason] |

This audit **corrected the record**: design.md previously claimed 15 event types; the true vocabulary is 11 (see correction in `design.md` D-17 and `durable-ledger/tasks.md`).
