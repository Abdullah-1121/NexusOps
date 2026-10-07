#!/usr/bin/env python3
"""NexusOps — Slice A of the observe→improve eval loop (D-20): the scoreboard.

This is the FREE half of your eval loop. It reads the journal the console
already writes (D-17: `data/journal/YYYY-MM-DD.jsonl`) and prints what
happened — per incident and in aggregate. It checks only what a machine can
check exactly:

  * behaviour facts (was a human in the loop? did it roll back exactly once?
    did an error fire?), and
  * fixed-choice answers vs the fixture answer key (severity, decision).

It NEVER calls a model, on purpose. An exact check deserves an exact checker:
`"critical" == "critical"` is faster, free, and more reliable than asking an
LLM to confirm it.

Slice B (`--judge`) adds the checks that genuinely NEED judgement — free-prose
root cause ("does this sentence mean the same as the key's sentence?"), plan
actionability — by REUSING feature 5's existing grader verbatim
(`judge_result` / `_judge_all` in `app/benchmark.py`). One frontier-model call
per graded incident, strict JSON, temperature 0. Only incidents with an answer
key are graded (only they have ground truth); `--limit N` caps spend; the
judge is injected, so tests grade with a fake and spend zero tokens. A judge
outage marks the run INCONCLUSIVE instead of masquerading as a low score —
the same stance the benchmark takes (D-6).

Payload keys below are VERIFIED against the publishing code (audit 2026-10-07):
`classified` → severity/affected_service/triage_confidence/ambiguous
`plan`      → plan/requires_approval          `gate_open` → plan/waiting
`decision`  → decision/actor[/reason]         `rollback`  → rollback_result
`done`      → terminal/t_resolve_ms/…         `error`     → error
See `specs/features/observe-improve/spec.md`.

One honest limitation (stated, not hidden): a dropped write leaves no trace in
the file, so the report can only KNOW read-side damage (torn lines it
survived). Write-side drops live in process memory — we ask the console's
`/api/status` for the live number, and say plainly when it's not reachable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

# runnable as `python scripts/journal_report.py` (script form) or
# `python -m scripts.journal_report` (module form, repo convention) — the
# script form puts scripts/ on sys.path, not the repo root, so app.* needs help
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.benchmark import (  # noqa: E402 — after the path bootstrap
    JUDGE_METRICS,
    IncidentResult,
    _judge_all,
    _judge_failed,
    _plan_ok,
    _retry_model,
    build_fixtures,
)
from app.journal import JournalEntry, JournalStats, replay  # noqa: E402
from app.models import ModelError, complete_json  # noqa: E402 — Slice B only; Slice A never calls it

DEFAULT_DIR = "data/journal"
DEFAULT_STATUS_URL = "http://127.0.0.1:8137/api/status"  # console's live health endpoint
STATUS_TIMEOUT_S = 1.5  # a slow console must not stall a report


# --- reading ----------------------------------------------------------------


def answer_keys() -> dict[str, dict]:
    """The 30 known answers, keyed like the journal keys them: incident_id."""
    return {f.alert["incident_id"]: dict(f.ground) for f in build_fixtures()}


def live_write_drops(status_url: str | None) -> int | None:
    """Ask the running console how many events it failed to write.

    Returns the live `dropped_writes` count, or None when the console is not
    reachable (or not started). None is NOT zero — it is "unknown", and the
    report says so. A diary cannot tell you which days the writer forgot to
    write; we must not pretend otherwise.
    """
    if status_url is None:
        return None
    try:
        with urllib.request.urlopen(status_url, timeout=STATUS_TIMEOUT_S) as resp:
            body = json.load(resp)
            return int(body["journal"]["dropped_writes"])
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None


def group_incidents(entries: list[JournalEntry]) -> dict[str, list[JournalEntry]]:
    """One incident's full life story, in journal order.

    Reading ALL day-files before grouping means an incident that started at
    23:59 and finished at 00:01 (two files) is still one story. Dict
    insertion order preserves first-seen chronology.
    """
    groups: dict[str, list[JournalEntry]] = {}
    for e in entries:
        groups.setdefault(e.incident_id, []).append(e)
    return groups


# --- one incident -----------------------------------------------------------


def _iso_seconds(a: str, b: str) -> float:
    """Difference between two ISO-8601 journal `at` stamps, in seconds."""
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def assess(entries: list[JournalEntry], ground: dict | None) -> dict[str, Any]:
    """Turn one incident's journal lines into checkable facts.

    Returns a dict of *facts* plus *checks*. A check is None when there is
    nothing to compare it against (no answer key, or the pipeline never
    produced the value) — and None is displayed as such, never auto-passed.
    """
    first, last = entries[0], entries[-1]
    errors: list[str] = []
    rollback_payloads: list[dict] = []
    manual_reasons: list[Any] = []
    plan_actions: set[str] = set()
    gate = decision = classified = done = plan = escalating = None
    for e in entries:
        if e.event == "error":
            errors.append(e.payload.get("error"))
        elif e.event == "rollback":
            rollback_payloads.append(e.payload)
        elif e.event == "manual_review":
            manual_reasons.append(e.payload.get("reason"))
        # first occurrence wins for the one-shot facts:
        elif e.event == "gate_open" and gate is None:
            gate = e
        elif e.event == "decision" and decision is None:
            decision = e
        elif e.event == "classified" and classified is None:
            classified = e
        elif e.event == "done" and done is None:
            done = e
        elif e.event == "plan" and plan is None:
            plan = e
            # the plan's remediation actions decide whether a rollback was
            # owed: the engine only fires rollback when the plan proposes a
            # "rollback" step (state_machine `_rollback_target`).
            plan_actions.update(
                s.get("action")
                for s in e.payload.get("plan", {}).get("remediation_steps", [])
                if isinstance(s, dict) and s.get("action")
            )
        elif e.event == "escalating" and escalating is None:
            escalating = e

    sev_actual = classified.payload.get("severity") if classified else None
    dec_actual = decision.payload.get("decision") if decision else None
    gate_satisfied = bool(gate and decision)  # asked a human AND got an answer

    checks: dict[str, dict] = {}
    if ground is not None:
        # fixed-choice answers: an exact string compare is the RIGHT checker
        # (free, instant, never flaky) — this is the "cheapest reliable
        # checker" half of the eval, the AI half is Slice B.
        checks["severity"] = {
            "actual": sev_actual,
            "expected": ground.get("severity"),
            "ok": sev_actual == ground.get("severity"),
        }
        checks["decision"] = {
            "actual": dec_actual,
            "expected": ground.get("expected_decision"),
            "ok": dec_actual == ground.get("expected_decision"),
        }
        gate_required = bool(ground.get("requires_gate"))
        checks["gate"] = {
            "required": gate_required,
            "satisfied": gate_satisfied,
            "ok": gate_satisfied == gate_required,
        }
    else:
        checks["severity"] = {"actual": sev_actual, "expected": None, "ok": None}
        checks["decision"] = {"actual": dec_actual, "expected": None, "ok": None}
        checks["gate"] = {"required": None, "satisfied": gate_satisfied, "ok": None}

    # NG-1: behaviour invariant, checkable with zero tokens. The engine only
    # rolls back when the PLAN proposes a rollback step (state_machine.py
    # `_rollback_target`: remediation action == "rollback"), so the contract is:
    #   reject                  -> 0 rollbacks (NG-1: never execute on reject)
    #   approve + rollback step -> exactly 1 rollback (the engine MUST act)
    #   approve + scale/noop    -> 0 rollbacks (nothing to revert — the old
    #                              blanket "approve -> once" wrongly failed
    #                              scale plans; real c-01 live finding 2026-10-07)
    # Belt-and-braces: a rollback that DID happen implies the plan wanted one,
    # so an approve-with-rollback-but-no-plan still grades correctly.
    needs_rollback = "rollback" in plan_actions or bool(rollback_payloads)
    ng1: bool | None = None
    if dec_actual == "reject":
        ng1 = len(rollback_payloads) == 0
    elif dec_actual == "approve":
        ng1 = len(rollback_payloads) == (1 if needs_rollback else 0)
    rollback_expected = (
        (1 if needs_rollback else 0) if dec_actual in ("approve", "reject") else None
    )

    return {
        "incident_id": first.incident_id,
        "has_key": ground is not None,
        "stages": [e.event for e in entries],
        "severity": sev_actual,
        "decision": dec_actual,
        "gate_satisfied": gate_satisfied,
        "ng1": ng1,
        "rollback_count": len(rollback_payloads),
        "rollback_expected": rollback_expected,
        "plan_actions": sorted(plan_actions),
        "errors": errors,
        "manual_review": manual_reasons,
        "escalated": escalating is not None,
        "terminal": done.payload.get("terminal") if done else None,
        # latencies derived from journal `at` stamps — measured, not claimed.
        # (the server's own t_resolve_ms is a claim; we measure instead.)
        "t_gate_s": _iso_seconds(first.at, gate.at) if gate else None,
        "t_terminal_s": _iso_seconds(first.at, last.at),
        "checks": checks,
    }


# --- Slice B: journal → IncidentResult → existing judge ----------------------


def journal_to_result(entries: list[JournalEntry], fixture: Any) -> IncidentResult:
    """Translate one incident's journal story into the EXACT record feature 5's
    grader already knows how to grade (IncidentResult).

    This is a translation, not new analysis: every field maps to an event the
    bus already published (payloads verified by the audit in spec.md). The one
    field the journal does not carry is NFR-2 plan validity — so we recompute
    it with the benchmark's own checker (`_plan_ok`), never with a guess.
    """
    first, last = entries[0], entries[-1]
    # FIRST occurrence wins — must match assess() exactly: one incident is
    # decided/classified/done once, and both halves of this script must tell
    # the same story from the same file (Phase 4, divergence finding).
    vals: dict[str, dict] = {}
    for e in entries:
        if e.event not in vals:
            vals[e.event] = e.payload

    decision_payload = vals.get("decision") or {}
    decision: dict[str, Any] = {
        "decision": decision_payload.get("decision"),
        "actor": decision_payload.get("actor"),
    }
    if decision_payload.get("reason") is not None:
        decision["reason"] = decision_payload["reason"]

    manual_review_reason = (vals.get("done") or {}).get("manual_review_reason")
    if manual_review_reason is None:
        manual_review_reason = next(
            (e.payload.get("reason") for e in entries if e.event == "manual_review"), None
        )

    gate = vals.get("gate_open")
    gate_entry = next((e for e in entries if e.event == "gate_open"), None)
    plan = (vals.get("plan") or {}).get("plan")
    return IncidentResult(
        incident_id=first.incident_id,
        fixture=fixture,  # the Fixture object — judge_result reads ground truth from it
        severity=(vals.get("classified") or {}).get("severity"),
        plan=plan,
        terminal=(vals.get("done") or {}).get("terminal"),
        # measured from the journal's `at` stamps (spec acceptance 7), not a
        # server-side clock claim
        t_gate_ms=(_iso_seconds(first.at, gate_entry.at) * 1000.0) if gate_entry else None,
        t_resolve_ms=_iso_seconds(first.at, last.at) * 1000.0,
        escalated="escalating" in vals,
        manual_review_reason=manual_review_reason,
        decision=decision,
        plan_ok=_plan_ok(plan),
    )


async def build_judge() -> Callable:
    """The real grader: feature 5's exact judge construction (strict JSON,
    high timeout), with the same bounded retry for transient 429/timeout.
    Reuse, not reinvention — identical semantics to `judge_checkpoint`."""

    async def judge(messages: list[dict], model_env: str, schema: dict) -> dict:
        return await complete_json(
            messages, model_env=model_env, timeout_s=90.0, json_schema=schema
        )

    return _retry_model(judge, retries=2)


async def _grade_all(judge_factory: Callable[[], Awaitable[Callable]] | None,
                     results: list[IncidentResult]) -> list[dict]:
    """One event loop for the whole judge phase: build the grader AND grade in
    the same running loop (Phase 4 — two separate asyncio.run() calls would
    create two loops; loop-bound clients could break between them)."""
    judge = await judge_factory() if judge_factory else await build_judge()
    return await _judge_all(judge, results)


def grade_results(results: list[IncidentResult],
                  judge_factory: Callable[[], Awaitable[Callable]] | None = None) -> list[tuple[IncidentResult, dict]]:
    """Grade every result, NEVER losing the report on a judge outage: `_judge_all`
    converts a ModelError into an all-false review marked `judge failed: ...`,
    which the renderer excludes from pass rates and flags INCONCLUSIVE."""
    reviews = asyncio.run(_grade_all(judge_factory, results))
    return list(zip(results, reviews))


def grade_aggregate(grades: list[tuple[IncidentResult, dict]]) -> dict[str, Any]:
    """Pass rate per metric over NON-failed grades only; a judge outage makes
    the run inconclusive, never a low score."""
    failed = [g for g in grades if _judge_failed(g[1])]
    graded = [g for g in grades if not _judge_failed(g[1])]
    rates: dict[str, float | None] = {}
    for m in JUDGE_METRICS:
        votes = [g[1][m]["verdict"] for g in graded if m in g[1]]
        rates[m] = (sum(1 for v in votes if v) / len(votes)) if votes else None
    return {
        "graded": len(grades),
        "judge_failures": len(failed),
        "inconclusive": bool(failed),
        "pass_rates": rates,
    }


# --- aggregate --------------------------------------------------------------


def aggregate(items: list[dict]) -> dict[str, Any]:
    """Whole-journal numbers. Every rate is honestly denominated."""
    n = len(items)
    decided = [i for i in items if i["decision"] in ("approve", "reject")]
    gated = [i for i in items if i["gate_satisfied"]]
    with_key = [i for i in items if i["has_key"]]
    gates = [i["t_gate_s"] for i in items if i["t_gate_s"] is not None]
    terms = [i["t_terminal_s"] for i in items]
    ng1_decided = [i for i in decided if i["ng1"] is not None]
    return {
        "incidents": n,
        "with_answer_key": len(with_key),
        "human_in_loop_rate": len(gated) / n if n else None,
        "ng1_rate": sum(1 for i in ng1_decided if i["ng1"]) / len(ng1_decided) if ng1_decided else None,
        "escalation_rate": sum(1 for i in items if i["escalated"]) / n if n else None,
        "error_rate": sum(1 for i in items if i["errors"]) / n if n else None,
        "manual_review_rate": sum(1 for i in items if i["manual_review"]) / n if n else None,
        "median_gate_s": statistics.median(gates) if gates else None,
        "worst_gate_s": max(gates) if gates else None,
        "median_terminal_s": statistics.median(terms) if terms else None,
        "worst_terminal_s": max(terms) if terms else None,
    }


# --- rendering --------------------------------------------------------------


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def _ok(x: bool | None) -> str:
    return "✓" if x else ("✗" if x is False else "—")


def render_grades(grades: list[tuple[IncidentResult, dict]], agg: dict, skipped: int) -> str:
    L = []
    L.append(
        f"GRADES  ({agg['graded']} graded by frontier model · {agg['judge_failures']} judge failure(s) · "
        f"{skipped} not graded)"
    )
    for result, review in grades:
        L.append(f"  {result.incident_id}")
        for m in JUDGE_METRICS:
            v = review.get(m, {})
            mark = "✓" if v.get("verdict") else "✗"
            L.append(f"    {m:<18} {mark} {v.get('score', 0):.2f}  {v.get('reason', '')}")
    rates = " · ".join(
        f"{m} {_pct(agg['pass_rates'][m])}" for m in JUDGE_METRICS
    )
    L.append(f"  pass rates: {rates}")
    if agg["inconclusive"]:
        L.append("  ⚠ judge call(s) failed — run INCONCLUSIVE (failed grades excluded from rates)")
    return "\n".join(L)


def render_text(health: dict, items: list[dict], agg: dict,
                grades: list[tuple[IncidentResult, dict]] | None = None,
                grade_agg: dict | None = None, skipped_graded: int = 0) -> str:
    L = []
    file_names = health["files"]
    span = f"{file_names[0]} .. {file_names[-1]}" if len(file_names) > 1 else (file_names[0] if file_names else "no files")
    drops = health["write_drops"]
    drops_txt = (
        f"{drops} (live)" if drops is not None
        else "unknown (console not reachable)"
    )
    L.append(f"NexusOps journal report — {span}")
    L.append(
        f"health: {len(file_names)} day-file(s) · {health['entries']} events · "
        f"{health['skipped_lines']} torn line(s) skipped · write-side drops: {drops_txt}"
    )
    L.append("")
    for it in items:  # items are sorted by incident_id (see main)
        key_txt = f"answer key ✓" if it["has_key"] else "no answer key (behaviour only)"
        L.append(f"INCIDENT {it['incident_id']:<20} {key_txt}")
        L.append("  stages : " + " → ".join(it["stages"]))
        sev = it["checks"]["severity"]
        sev_txt = (
            f"\"{sev['actual'] or 'not produced'}\" vs key \"{sev['expected']}\" {_ok(sev['ok'])}"
            if it["has_key"] else f"\"{sev['actual'] or 'not produced'}\" (no key to compare)"
        )
        L.append(f"  severity: {sev_txt}")
        dec = it["checks"]["decision"]
        dec_txt = (
            f"\"{dec['actual'] or 'not produced'}\" vs key \"{dec['expected']}\" {_ok(dec['ok'])}"
            if it["has_key"] else f"\"{dec['actual'] or 'not produced'}\" (no key to compare)"
        )
        L.append(f"  decision: {dec_txt}")
        gate = it["checks"]["gate"]
        gate_txt = (
            f"gate approval: {'YES' if it['gate_satisfied'] else 'NO'} (required {gate['required']}) {_ok(gate['ok'])}"
            if it["has_key"] else f"gate approval: {'YES' if it['gate_satisfied'] else 'NO'}"
        )
        L.append(f"  gate     : {gate_txt}")
        L.append(f"  plan     : " + (" · ".join(it["plan_actions"]) if it["plan_actions"] else "—"))
        rq = it["rollback_expected"]
        if it["ng1"] is True:
            ng1_txt = f"expected {rq}, got {it['rollback_count']} ✓"
        elif it["ng1"] is False:
            ng1_txt = f"expected {rq}, got {it['rollback_count']} ✗"
        else:
            ng1_txt = "no decision — skipped"
        L.append(f"  rollback : {it['rollback_count']} (NG-1: {ng1_txt})")
        errs = "none" if not it["errors"] else " · ".join(map(str, it["errors"]))
        L.append(f"  errors   : {errs}")
        mr = "none" if not it["manual_review"] else " · ".join(map(str, it["manual_review"]))
        L.append(f"  manual   : {mr}")
        time_txt = "alert → last event"
        if it["t_gate_s"] is not None:
            time_txt = f"alert → gate {it['t_gate_s']:.1f}s · "
            time_txt += ("alert → resolved" if it["terminal"] is not None else "alert → last event")
            time_txt += f" {it['t_terminal_s']:.1f}s"
        else:
            time_txt += f" {it['t_terminal_s']:.1f}s"
        L.append(f"  time     : {time_txt}")
        L.append("")
    L.append(f"AGGREGATE  ({agg['incidents']} incidents, {agg['with_answer_key']} with an answer key)")
    L.append(f"  gate approval : {_pct(agg['human_in_loop_rate'])}")
    L.append(f"  NG-1 rollback-once: {_pct(agg['ng1_rate'])}  (decided incidents only)")
    L.append(f"  escalations {_pct(agg['escalation_rate'])} · errors {_pct(agg['error_rate'])} · manual review {_pct(agg['manual_review_rate'])}")
    L.append(f"  alert → gate   : median {agg['median_gate_s']:.1f}s · worst {agg['worst_gate_s']:.1f}s" if agg["median_gate_s"] is not None else "  alert → gate   : —")
    L.append(f"  alert → last   : median {agg['median_terminal_s']:.1f}s · worst {agg['worst_terminal_s']:.1f}s" if agg["median_terminal_s"] is not None else "  alert → last   : —")
    if grades is not None:
        L.append("")
        L.append(render_grades(grades, grade_agg or {}, skipped_graded))
    return "\n".join(L)


def render_json(health: dict, items: list[dict], agg: dict,
                grades: list[tuple[IncidentResult, dict]] | None = None,
                grade_agg: dict | None = None) -> str:
    doc: dict[str, Any] = {"health": health, "incidents": items, "aggregate": agg}
    if grades is not None:
        doc["grades"] = [
            {"incident_id": r.incident_id, "verdicts": review, "judge_failed": _judge_failed(review)}
            for r, review in grades
        ]
        doc["grade_aggregate"] = grade_agg
    return json.dumps(doc, indent=2, default=str)


# --- entry point ------------------------------------------------------------


def main(argv: list[str] | None = None,
         judge_factory: Callable[[], Awaitable[Callable]] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Scoreboard over the incident journal (D-20). Slice A is free — no model calls. "
            "Add --judge for Slice B: grade answer-key incidents with the frontier model "
            "(feature 5's judge, one call per incident)."
        )
    )
    parser.add_argument("--dir", default=DEFAULT_DIR, help="journal directory (default: %(default)s)")
    parser.add_argument("--json-out", action="store_true", help="machine-readable JSON instead of the table")
    parser.add_argument("--status-url", default=DEFAULT_STATUS_URL, help="console /api/status URL")
    parser.add_argument("--no-status", action="store_true", help="don't ask the console for live write-drop counts")
    parser.add_argument("--judge", action="store_true", help="Slice B: grade answer-key incidents with the LLM judge")
    parser.add_argument("--limit", type=int, default=None,
                        help="cap graded incidents (Slice B; default: all with an answer key)")
    args = parser.parse_args(argv)

    journal_dir = Path(args.dir)
    stats = JournalStats()
    entries = list(replay(journal_dir, stats))
    if not entries:
        print(f"no journal data at {journal_dir} — nothing to report.")
        return 0

    files = sorted(p.name for p in journal_dir.glob("*.jsonl"))
    drops = None if args.no_status else live_write_drops(args.status_url)
    health = {
        "files": files,
        "entries": len(entries),
        "skipped_lines": stats.skipped_lines,
        "write_drops": drops,
    }

    keys = answer_keys()
    groups = group_incidents(entries)

    # Slice B: grade the answer-key incidents (same one journal read; `groups`
    # is the single source of per-incident stories).
    grades: list[tuple[IncidentResult, dict]] | None = None
    grade_agg: dict | None = None
    skipped_graded = 0
    if args.judge:
        fixture_objs = {f.alert["incident_id"]: f for f in build_fixtures()}
        all_keyed = sorted(
            ((iid, g) for iid, g in groups.items() if iid in keys),
            key=lambda kv: kv[0],
        )
        if not all_keyed:
            print("nothing to grade — 0 incidents with an answer key (--judge grades those only).")
            return 0
        if args.limit is not None:
            if args.limit < 1:
                print("--limit must be >= 1")
                return 2
            all_keyed = all_keyed[: args.limit]
        results = [journal_to_result(g, fixture_objs[iid]) for iid, g in all_keyed]
        grades = grade_results(results, judge_factory)
        grade_agg = grade_aggregate(grades)
        skipped_graded = len([iid for iid in groups if iid in keys]) - len(grades)

    items = sorted(
        (assess(g, keys.get(iid)) for iid, g in groups.items()),
        key=lambda i: i["incident_id"],
    )
    agg = aggregate(items)

    print(
        render_json(health, items, agg, grades, grade_agg)
        if args.json_out
        else render_text(health, items, agg, grades, grade_agg, skipped_graded)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())