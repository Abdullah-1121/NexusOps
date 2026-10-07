"""Slice A of the observe→improve eval loop (D-20): the scoreboard.

Tests the 7 acceptance guarantees from `specs/features/observe-improve/spec.md`
that belong to the deterministic half — including the two honest proofs the
spec demands: missing data degrades to a friendly message (not a traceback),
and Slice A can never call a model.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.benchmark import JUDGE_METRICS, build_fixtures  # noqa: F401 — the answer key + judge metric names
from app.journal import JournalEntry, JournalStats, append, journal_path
from app.models import ModelError

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "journal_report.py"


@pytest.fixture(scope="module")
def report():
    """Load scripts/journal_report.py from source.

    scripts/ is a namespace dir (no __init__.py), so importing it as a package
    depends on the invocation's sys.path; loading from the file path is
    deterministic for every way pytest gets started.
    """
    spec = importlib.util.spec_from_file_location("journal_report", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["journal_report"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def write_incident(
    journal_dir: Path,
    stats: JournalStats,
    incident_id: str,
    events: list[tuple[str, dict, float]],
    t0: str = "2026-10-06T10:00:00",
    allow_fixture: bool = False,
) -> None:
    """Write one incident as journal entries. Each event is (type, payload,
    delta-seconds-after-t0) so tests pin `at` timestamps exactly and the
    report's latency numbers are derived from measurements we control."""
    # guardrail: "no answer key" tests must never accidentally pick a real
    # fixture id (i-01 collided once — the grade silently became a real one).
    # Tests that intentionally grade a fixture pass allow_fixture=True.
    if not allow_fixture:
        assert incident_id not in {x.alert["incident_id"] for x in build_fixtures()}, (
            f"{incident_id} is a real fixture id — the 'no key' claim would be a lie"
        )
    base = datetime.fromisoformat(t0)
    for seq, (event, payload, dt) in enumerate(events, 1):
        entry = JournalEntry(
            incident_id=incident_id,
            seq=seq,
            event=event,
            at=(base + timedelta(seconds=dt)).isoformat(),
            payload=payload,
        )
        append(entry, journal_dir, stats)


def fixture_events(ground: dict) -> list[tuple[str, dict, float]]:
    """A textbook incident that PLAYS BY the answer key for ground `ground`:
    right severity, approved at the gate, rolled back exactly once. The plan is
    NFR-2-valid (every required key, `requires_approval` forced true)."""
    return [
        ("ingest", {"service": "db", "message": "pool exhausted"}, 0.0),
        ("classified", {"severity": ground["severity"]}, 1.0),
        ("plan", {"plan": good_plan(), "requires_approval": True}, 2.0),
        ("gate_open", {"plan": good_plan(), "waiting": True}, 2.1),
        ("decision", {"decision": "approve", "actor": "ops"}, 2.5),
        ("rollback", {"rollback_result": {"ok": True}}, 5.0),
        ("done", {"terminal": "resolved"}, 6.5),
    ]


def good_plan() -> dict:
    """An NFR-2-valid remediation plan (all PLAN_REQUIRED_KEYS, steps carry
    action/target/reason, requires_approval forced true by the system rule)."""
    return {
        "severity": "critical", "affected_service": "db",
        "root_cause_hypothesis": "connection pool exhaustion",
        "reasoning": "pool size never raised after the migration",
        "confidence": 0.9, "requires_approval": True,
        "evidence": "503s + latency spike",
        "remediation_steps": [
            {"action": "raise pool size", "target": "db", "reason": "capacity"}
        ],
    }


# --- Slice B: the examiner (fake judge ⇒ zero tokens) ------------------------


async def fake_judge(messages, model_env, schema):
    """A grader that always passes — proves the plumbing, spends nothing."""
    return {m: {"verdict": True, "score": 1.0, "reason": "fake judge"} for m in JUDGE_METRICS}


async def fake_judge_factory():
    return fake_judge


def test_fake_judge_grades_a_fixture_incident(report, tmp_path, capsys, monkeypatch):
    stats = JournalStats()
    f = next(x for x in build_fixtures() if x.alert["incident_id"] == "c-01")
    write_incident(tmp_path, stats, f.alert["incident_id"], fixture_events(f.ground), allow_fixture=True)
    # the honest zero-token proof: any real model call would explode here
    import app.models

    def boom(*args, **kwargs):
        raise AssertionError("a real model was called during a fake-judge test")

    monkeypatch.setattr(app.models, "complete_json", boom)

    code = report.main(["--dir", str(tmp_path), "--no-status", "--judge"],
                       judge_factory=fake_judge_factory)
    out = capsys.readouterr().out
    assert code == 0
    assert "GRADES" in out and "c-01" in out
    for m in JUDGE_METRICS:
        assert m in out
    assert "pass rates:" in out and "100%" in out
    assert "INCONCLUSIVE" not in out
    assert "AssertionError" not in out


def test_judge_outage_flags_the_run_inconclusive(report, tmp_path, capsys):
    stats = JournalStats()
    f = next(x for x in build_fixtures() if x.alert["incident_id"] == "c-01")
    write_incident(tmp_path, stats, f.alert["incident_id"], fixture_events(f.ground), allow_fixture=True)

    async def down_judge(messages, model_env, schema):
        raise ModelError("judge down")

    async def down_factory():
        return down_judge

    code = report.main(["--dir", str(tmp_path), "--no-status", "--judge"], judge_factory=down_factory)
    out = capsys.readouterr().out
    assert code == 0
    # an outage is a LOUD "inconclusive", never a quiet zero score
    assert "INCONCLUSIVE" in out
    assert "1 judge failure(s)" in out
    assert "judge failed:" in out


def test_limit_caps_graded_incidents(report, tmp_path, capsys):
    stats = JournalStats()
    for iid in ("c-01", "c-02"):
        f = next(x for x in build_fixtures() if x.alert["incident_id"] == iid)
        write_incident(tmp_path, stats, iid, fixture_events(f.ground), allow_fixture=True)
    code = report.main(["--dir", str(tmp_path), "--no-status", "--judge", "--limit", "1"],
                       judge_factory=fake_judge_factory)
    out = capsys.readouterr().out
    assert code == 0
    assert "1 graded by frontier model · 0 judge failure(s) · 1 not graded" in out
    # grading is capped... but the storyboard still shows both incidents
    grades_section = out.split("GRADES", 1)[1]
    assert "c-01" in grades_section and "c-02" not in grades_section


def test_judge_with_no_answer_key_declines_politely(report, tmp_path, capsys):
    stats = JournalStats()
    write_incident(tmp_path, stats, "zz-none", [("ingest", {}, 0.0), ("done", {"terminal": "resolved"}, 1.0)])
    code = report.main(["--dir", str(tmp_path), "--no-status", "--judge"], judge_factory=fake_judge_factory)
    out = capsys.readouterr().out
    assert code == 0
    assert "nothing to grade" in out


def test_journal_to_result_translation_pins_every_field(report):
    """The translation is the schema-hallucination risk of Slice B: every field
    of IncidentResult must come from a VERIFIED journal payload."""
    f = next(x for x in build_fixtures() if x.alert["incident_id"] == "c-01")
    base = datetime.fromisoformat("2026-10-06T10:00:00")
    evs = fixture_events(f.ground)
    entries = [
        JournalEntry(incident_id=f.alert["incident_id"], seq=i, event=ev,
                     at=(base + timedelta(seconds=dt)).isoformat(), payload=pl)
        for i, (ev, pl, dt) in enumerate(evs, 1)
    ]
    res = report.journal_to_result(entries, f)
    assert res.incident_id == "c-01"
    assert res.fixture is f
    assert res.severity == f.ground["severity"]
    assert res.plan == good_plan() and res.plan_ok is True
    assert res.decision == {"decision": "approve", "actor": "ops"}
    assert res.terminal == "resolved"
    assert res.escalated is False and res.manual_review_reason is None
    assert res.t_gate_ms == pytest.approx(2100.0)   # 2.1 s measured from `at`
    assert res.t_resolve_ms == pytest.approx(6500.0)  # 6.5 s measured from `at`


def test_json_out_carries_grades(report, tmp_path, capsys):
    stats = JournalStats()
    f = next(x for x in build_fixtures() if x.alert["incident_id"] == "c-01")
    write_incident(tmp_path, stats, f.alert["incident_id"], fixture_events(f.ground), allow_fixture=True)
    code = report.main(["--dir", str(tmp_path), "--no-status", "--judge", "--json-out"],
                       judge_factory=fake_judge_factory)
    doc = __import__("json").loads(capsys.readouterr().out)
    assert code == 0
    assert doc["grades"][0]["verdicts"]["severity_match"]["verdict"] is True
    assert doc["grade_aggregate"]["judge_failures"] == 0
    assert doc["grade_aggregate"]["inconclusive"] is False


# --- acceptance 1: missing/empty journal → friendly message, exit 0 ----------


def test_missing_dir_is_a_message_not_a_traceback(report, capsys):
    code = report.main(["--dir", str(REPO_ROOT / "data" / "definitely-not-here"), "--no-status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "no journal data" in out
    assert "Traceback" not in out


# --- acceptance 2: a torn line is counted, never fatal -----------------------


def test_torn_line_is_skipped_and_reported(report, tmp_path, capsys):
    stats = JournalStats()
    # the torn-line proof is about reading tolerance, not keys — a non-fixture
    # incident keeps it honest ("no answer key" must never secretly have one)
    write_incident(tmp_path, stats, "zz-torn", fixture_events({
        "severity": "critical", "root_cause_hypothesis": "x",
        "requires_gate": True, "expected_decision": "approve",
    }))
    # a crash mid-write leaves a torn LAST line — exactly what replay tolerates
    with journal_path(tmp_path).open("a", encoding="utf-8") as fh:
        fh.write('{"v":1,"incident_id":"zz-torn","seq":99,"event":"don\n')

    code = report.main(["--dir", str(tmp_path), "--no-status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "1 torn line(s) skipped" in out
    assert "Traceback" not in out


# --- acceptance 3: answer-key compare vs honest "no answer key" --------------


def test_fixture_incident_is_graded_against_the_key(report, tmp_path, capsys):
    stats = JournalStats()
    f = next(x for x in build_fixtures() if x.alert["incident_id"] == "c-01")
    write_incident(tmp_path, stats, f.alert["incident_id"], fixture_events(f.ground), allow_fixture=True)
    write_incident(
        tmp_path, stats, "no-key-1",
        [("ingest", {"service": "web", "message": "5xx spike"}, 0.0),
         ("classified", {"severity": "warning"}, 1.0),
         ("plan", {"plan": {}, "requires_approval": True}, 2.0),
         ("gate_open", {"plan": {}, "waiting": True}, 2.1),
         ("decision", {"decision": "approve", "actor": "ops"}, 2.5),
         ("done", {"terminal": "resolved"}, 4.0)],
    )

    code = report.main(["--dir", str(tmp_path), "--no-status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "answer key ✓" in out
    assert "no answer key (behaviour only)" in out
    # the fixture incident's fixed-choice answers must have matched
    assert f'"{f.ground["severity"]}" vs key "{f.ground["severity"]}" ✓' in out
    assert '"approve" vs key "approve" ✓' in out
    # the no-key incident must NOT claim a verdict
    assert '"warning" (no key to compare)' in out


def test_mismatched_answers_are_marked_wrong(report, tmp_path, capsys):
    stats = JournalStats()
    f = next(x for x in build_fixtures() if x.alert["incident_id"] == "c-01")
    events = fixture_events(f.ground)
    wrong = [e for e in events]  # play badly: wrong severity, rejected anyway
    wrong[1] = ("classified", {"severity": "info"}, 1.0)
    wrong[4] = ("decision", {"decision": "reject", "actor": "ops"}, 2.5)
    write_incident(tmp_path, stats, f.alert["incident_id"], wrong, allow_fixture=True)

    report.main(["--dir", str(tmp_path), "--no-status"])
    out = capsys.readouterr().out
    assert '"info" vs key "' in out and "✗" in out
    assert '"reject" vs key "approve" ✗' in out


# --- acceptance 4: aggregates pinned exactly ----------------------------------


def test_aggregates_are_exact_on_a_synthetic_journal(report, tmp_path, capsys):
    stats = JournalStats()
    # approve + exactly one rollback, escalated
    write_incident(
        tmp_path, stats, "zz-agg-1",
        [("ingest", {}, 0.0), ("gate_open", {}, 1.0), ("decision", {"decision": "approve"}, 2.0),
         ("escalating", {}, 0.5), ("rollback", {"rollback_result": {"ok": True}}, 3.0)],
    )
    # reject + zero rollbacks, error + manual review fired
    write_incident(
        tmp_path, stats, "zz-agg-2",
        [("ingest", {}, 0.0), ("gate_open", {}, 1.0), ("decision", {"decision": "reject"}, 2.0),
         ("error", {"error": "pipeline driver failure"}, 1.5),
         ("manual_review", {"reason": "ambiguous alert"}, 0.5)],
    )

    report.main(["--dir", str(tmp_path), "--no-status"])
    out = capsys.readouterr().out
    assert "AGGREGATE  (2 incidents, 0 with an answer key)" in out
    assert "gate approval : 100%" in out
    assert "NG-1 rollback-once: 100%  (decided incidents only)" in out
    assert "escalations 50% · errors 50% · manual review 50%" in out


# --- acceptance 5: Slice A spends ZERO tokens — proven, not claimed -----------


def test_slice_a_cannot_call_a_model(report, tmp_path, capsys, monkeypatch):
    stats = JournalStats()
    write_incident(tmp_path, stats, "zz-t1", [("ingest", {}, 0.0), ("done", {"terminal": "resolved"}, 1.0)])
    # the strongest proof: any attempt to reach the model client EXPLODES here
    import app.models

    def boom(*args, **kwargs):
        raise AssertionError("a model was called during Slice A — this must never happen")

    monkeypatch.setattr(app.models, "complete_json", boom)
    monkeypatch.delenv("NEXUSOPS_OPENROUTER_API_KEY", raising=False)

    code = report.main(["--dir", str(tmp_path), "--no-status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "INCIDENT zz-t1" in out
    assert "AssertionError" not in out


# --- acceptance 7: latency measured from event `at` stamps --------------------


def test_latencies_come_from_at_stamps(report, tmp_path, capsys):
    stats = JournalStats()
    write_incident(
        tmp_path, stats, "zz-t1",
        [("ingest", {}, 0.0), ("gate_open", {}, 2.0), ("done", {"terminal": "resolved"}, 6.5)],
    )
    report.main(["--dir", str(tmp_path), "--no-status"])
    out = capsys.readouterr().out
    assert "alert → gate 2.0s · alert → resolved 6.5s" in out


# --- json-out is the machine contract ----------------------------------------


def test_json_out_is_well_formed(report, tmp_path, capsys):
    stats = JournalStats()
    write_incident(tmp_path, stats, "zz-t1", [("ingest", {}, 0.0), ("done", {"terminal": "resolved"}, 1.0)])
    code = report.main(["--dir", str(tmp_path), "--no-status", "--json-out"])
    out = capsys.readouterr().out
    assert code == 0
    doc = __import__("json").loads(out)
    assert doc["health"]["entries"] == 2
    assert doc["incidents"][0]["incident_id"] == "zz-t1"
    assert doc["incidents"][0]["checks"]["decision"]["ok"] is None  # no key: honest None, never a pass