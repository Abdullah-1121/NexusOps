# Tasks — Observe→Improve eval loop (D-20, feature 9, task 9.1)

Phase gates per AGENTS.md §3: 1 socratic-architect → 2 ponytail → 3 implementation → 4 adversarial-reviewer → 5 feynman. State: **todo → in-progress → done → blocked**. Mirror to the board (`specs/tasks.md`) after each verified cycle.

| # | Task | Phases 1–5 | Verified |
|---|---|---|---|
| 9.1 | Observe→improve eval loop: Slice A scoreboard over the journal (`scripts/journal_report.py`, 0 tokens) + Slice B journal→`IncidentResult`→existing `judge_result` (injected judge, `--limit`) | **in-progress** (Phase 1 **approved 2026-10-07** → D-20) | Phase 1 approved + recorded; spec written. Phase 2 onward pending. |

## Phase 1 (2026-10-07) — decided, approved by user

1. **Pattern:** Option **C — chained** (A the deterministic scoreboard, then B the LLM judge). Rejected: A-only (delivers observe but never the graded score that closes the loop), B-only (cannot cover incidents without ground truth, costs tokens per run, quota-blocked historically — board row 5).
2. **Why A must be primary:** ground truth exists for only the 30 fixtures, so the semantic judge can grade only fixture incidents; the deterministic layer is the only one that covers *every* incident, because it checks **behaviour** (human gate present, rollback-once, no error) rather than **correctness**.
3. **Reuse over rebuild:** `judge_result(judge, result)` already implements the rubric (severity / root cause / plan actionability / gate compliance) and takes the judge as a parameter — so tests inject a fake judge and spend nothing.
4. **Cost stance:** free layer always on; paid layer opt-in via `--judge` with `--limit`, reusing feature 5's quota guards.

## Sub-steps (Phase 3 checklist)

- [x] **Verify payload keys at the source** — every `bus.publish(...)` call site read (`app/serve.py`, `app/dashboard.py`); 11-event vocabulary pinned and recorded in `spec.md`; **corrected the 15-event claim in `design.md` + `durable-ledger/tasks.md` (audit finding)**.
- [x] Slice A: `scripts/journal_report.py` — reads via `replay()` (damage-tolerant, yields `skipped_lines`), groups by `incident_id` across all day-files (midnight-span safe), derives stages/facts/latency from `at` stamps, compares fixed-choice answers vs `Fixture.ground`, prints table + `--json-out`. **Live smoke demo run 2026-10-07 (synthetic journal).**
- [x] Slice A: `build_fixtures()` keyed by `alert["incident_id"]`; no-key incidents honestly flagged — never auto-passed (tested: `checks.ok` is `None`, displayed "no key to compare").
- [x] Slice A: data-health header (day-files, entries, skipped lines) + live write-drops via `/api/status` (1.5 s timeout, graceful "unknown (console not reachable)"); `--no-status` escape hatch.
- [x] Slice B: **journal → `IncidentResult` translation** (`journal_to_result` — every field verified against the audit table; `_plan_ok` recomputed with the benchmark's own NFR-2 checker) + **`--judge --limit N`** + **injected judge** (`judge_factory` param; fake-judge tests spend zero tokens) + outage handling via `_judge_all` (INCONCLUSIVE, never a silent zero) + `--json-out` grades block.
- [x] `.gitignore` for any report output (none added — stdout + `--json-out`, no artifact dir).
- [x] Pytest: acceptance 1–5, 7 + JSON contract + 6 Slice B tests (fake judge, outage, limit, no-key, translation, JSON grades) — **14 report tests, 133 total suite green**.
- [ ] Live proof: real console cycle → `python scripts/journal_report.py --judge` with `NEXUSOPS_FRONTIER_MODEL` + key set (needs the D-19 stack + Docker; blocked on the console restart demo, see open threads).

## Phase 4 findings (2026-10-07, self-review of the Slice B diff)

Two weakest lines were **challenged and CHANGED**:

- **F1 — two event loops in one run.** `main()` built the judge via one `asyncio.run()` and graded via a second. Loop-bound clients (httpx pools) could break between loops. **Changed:** one `_grade_all()` coroutine constructs the judge AND grades inside a single `asyncio.run()`.
- **F2 — A/B divergence on repeated events.** Slice A's `assess()` was first-wins; Slice B's `journal_to_result()` was last-wins. The same journal file could tell two different stories for one incident. **Changed:** first-wins everywhere; the two halves now share one contract.

Two lines were **challenged and DEFENDED** (recorded, not changed):

- **F3 — OTLP export retry noise on judge runs.** Reusing `judge_result`/`_judged_span` opens an OTel span per grade; with the recorded-but-collectorless OTLP endpoint (T-8.5) this prints transient exporter retries on stderr and can add ~seconds of noise. It does **not** block or corrupt grading (export failures are swallowed by the exporter; the demo completed with a correct report). Recorded as the known T-8.5 telemetry gap — the fix belongs to T-8.5, not this feature.
- **F4 — whole journal held in memory** (O(events)). Bounded by the D-17 design (one file per day, small per-day volume); if volume ever grows to millions, stream instead. A deliberate trade-off for a report tool.

Also re-verified after changes: 133 tests green; zero-token proofs still hold (Slice A booby-traps `complete_json`; Slice B grades with an injected fake judge).

## Context7 stamps

- **REQUIRED before Phase 3 code if an external library's API is touched.** Reusing feature 5's internal functions is repo code, not external API — no stamp for reuse alone; a stamp is needed if the implementation calls anything new (e.g. a stdlib module whose behavior we assert on still needs no stamp — stdlib excluded by AGENTS.md §2).

## Open threads

- The two Phase-5 questions from T-8.2 remain unanswered (recorded on `specs/features/durable-ledger/tasks.md`) — they are this project's cheapest audit of "understood vs generated".
- T-8.2's live crash-restart demo still outstanding (needs the D-19 stack).
