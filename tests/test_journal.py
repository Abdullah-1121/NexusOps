"""D-17 durable incident ledger — one test per guarantee in the spec.

Pinned here (each is a claim the design makes, not a detail):

1. append writes exactly one valid, versioned line
2. a torn line (what a crash mid-write looks like) is skipped + counted, never raised
3. SIGKILL mid-stream leaves the file parseable — at most the last record lost
4. a write failure is contained and counted: the journal never kills the console
5. the dedupe seen-set is rebuildable from disk (so "handled once" survives restart)
6. the recorder journals LIVE events only, with the bus's own seq
7. days replay in chronological order
8. one unserializable event is contained; the recorder keeps going afterwards

Context7 VERIFIED (pydantic 2.13.5, 2026-10-06): `ConfigDict(extra="forbid")`,
`model_dump_json()` (compact single-line output), `model_validate_json()`,
`ValidationError` semantics.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path

from app.bus import EventBus
from app.journal import (
    JournalEntry,
    JournalRecorder,
    JournalStats,
    append,
    journal_path,
    replay,
    seen_incident_ids,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _entry(incident_id: str = "INC-1", seq: int = 1, event: str = "ingest") -> JournalEntry:
    return JournalEntry(
        incident_id=incident_id, seq=seq, event=event, at="2026-10-06T09:00:00+00:00",
        payload={"note": "hello"},
    )


def test_append_writes_one_valid_versioned_line(tmp_path):
    """Guarantee 1: one append == one line of valid JSON, schema version recorded."""
    stats = JournalStats()
    append(_entry(), tmp_path, stats)

    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1

    record = json.loads(lines[0])
    assert record["v"] == 1
    assert record["incident_id"] == "INC-1"
    assert record["event"] == "ingest"
    assert stats.dropped_writes == 0


def test_replay_skips_a_torn_line_and_counts_it(tmp_path):
    """Guarantee 2: a half-written final line costs ONE record, not the file.

    This is exactly what a crash mid-write leaves behind: the last line cut in
    half. The reader must yield everything before it and never raise.
    """
    stats = JournalStats()
    for seq in (1, 2, 3):
        append(_entry(seq=seq), tmp_path, stats)

    today = journal_path(tmp_path)
    with today.open("a", encoding="utf-8") as fh:
        fh.write('{"v":1,"incident_id":"INC-1","seq":4,"eve')  # torn mid-write

    entries = list(replay(tmp_path, stats))
    assert [e.seq for e in entries] == [1, 2, 3]  # nothing before the tear is lost
    assert stats.skipped_lines == 1  # and the damage is counted, not hidden


def test_sigkill_mid_stream_leaves_a_parseable_file(tmp_path):
    """Guarantee 3: kill the writer mid-stream — the history stays readable.

    The child appends and then SIGKILLs itself (no cleanup, no flush of anything
    in flight), which is the container-crash class D-17 exists for.
    """
    child = f"""
import os, signal, sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from pathlib import Path
from app.journal import JournalEntry, JournalStats, append
stats = JournalStats()
for i in range(1, 501):
    append(JournalEntry(incident_id=f"INC-{{i}}", seq=i, event="ingest",
                        at="2026-10-06T09:00:00+00:00", payload={{"i": i}}),
           Path(sys.argv[1]), stats)
    if i == 500:
        os.kill(os.getpid(), signal.SIGKILL)   # hard death, mid-stream
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(tmp_path)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == -signal.SIGKILL, result.stderr

    stats = JournalStats()
    entries = list(replay(tmp_path, stats))
    assert len(entries) == 500  # every flushed record survived
    assert stats.skipped_lines == 0  # and a flushed line is never mistaken for damage
    assert [e.seq for e in entries] == list(range(1, 501))  # order intact


def test_write_failure_is_contained_and_counted(tmp_path, caplog):
    """Guarantee 4: a journal problem must never take the console down.

    The failure mode chosen is `journal_dir` being a FILE, so creating the
    directory raises — the same class as a full disk or bad permissions.
    """
    not_a_dir = tmp_path / "journal"
    not_a_dir.write_text("i am a file", encoding="utf-8")

    stats = JournalStats()
    with caplog.at_level(logging.ERROR):
        append(_entry(), not_a_dir, stats)  # must NOT raise

    assert stats.dropped_writes == 1  # the gap is counted...
    assert "journal write failed" in caplog.text  # ...and loud (never silent)


def test_seen_incident_ids_rebuilds_dedupe_from_disk(tmp_path):
    """Guarantee 5: after a restart, "already handled" is rebuilt from the file."""
    stats = JournalStats()
    append(_entry("INC-dup", seq=1, event="ingest"), tmp_path, stats)
    append(_entry("INC-dup", seq=2, event="decision"), tmp_path, stats)
    append(_entry("INC-other", seq=1, event="ingest"), tmp_path, stats)

    # A fresh runtime (new stats object) rebuilds only what it needs:
    fresh = JournalStats()
    assert seen_incident_ids(tmp_path, fresh) == {"INC-dup", "INC-other"}
    # Only `ingest` counts — a decision line alone never marks an alert handled.
    append(_entry("INC-decided-only", seq=1, event="decision"), tmp_path, stats)
    assert "INC-decided-only" not in seen_incident_ids(tmp_path, JournalStats())


def test_recorder_journals_live_events_only_with_the_bus_seq(tmp_path):
    """Guarantee 6: live events land with the bus's own seq; no seed replay."""
    async def main() -> None:
        bus = EventBus()
        bus.publish("INC-1", "ingest", message="before the recorder existed")
        stats = JournalStats()
        task = asyncio.create_task(JournalRecorder(bus, tmp_path, stats).run())
        await asyncio.sleep(0)  # let it subscribe before we publish

        bus.publish("INC-1", "rca", verdict="db replica lag")
        bus.publish("INC-1", "decision", choice="approve")
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(main())

    entries = list(replay(tmp_path, JournalStats()))
    # The pre-recorder `ingest` is NOT journaled: the bus seeds listeners with
    # recent history and the recorder must ignore that burst (else the file
    # would claim the past just happened).
    assert [e.event for e in entries] == ["rca", "decision"]
    assert [e.seq for e in entries] == [2, 3]  # the bus's own monotonic seq
    assert entries[0].payload["verdict"] == "db replica lag"
    # The bus's structural fields are lifted into typed fields, not duplicated.
    assert "incident_id" not in entries[0].payload and "seq" not in entries[0].payload


def test_replay_returns_days_in_chronological_order(tmp_path):
    """Guarantee 7: the filename IS the date, so replay order is a sorted()."""
    stats = JournalStats()
    for day, incident in (("2026-10-02", "INC-old"), ("2026-10-06", "INC-new")):
        with journal_path(tmp_path, day).open("a", encoding="utf-8") as fh:
            fh.write(_entry(incident, seq=1).model_dump_json() + "\n")

    assert [e.incident_id for e in replay(tmp_path, stats)] == ["INC-old", "INC-new"]


def test_subscription_happens_at_construction_so_no_event_slips_in(tmp_path):
    """Phase 4, F3 (race): an event published between creating the recorder and
    starting its task must still be journaled.

    Before the fix, `subscribe()` ran inside `run()` — i.e. only once the event
    loop got round to the task — so anything published in that window was lost
    forever (seed=False never backfills). Subscribe-now-not-later makes the
    window zero-width instead of zero-by-luck.
    """
    async def main() -> None:
        bus = EventBus()
        stats = JournalStats()
        recorder = JournalRecorder(bus, tmp_path, stats)  # subscribes HERE
        bus.publish("INC-1", "ingest", message="published before run() started")
        task = asyncio.create_task(recorder.run())  # loop hasn't touched it yet
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(main())
    entries = list(replay(tmp_path, JournalStats()))
    assert [e.event for e in entries] == ["ingest"]  # captured, not lost


def test_recorder_contains_one_bad_event_and_keeps_recording(tmp_path):
    """Guarantee 8: one unsaveable event is skipped, not fatal (postmortem #1).

    The bus payload here holds a plain object, which JSON cannot encode — the
    realistic version of "some tool returned something weird".
    """
    async def main() -> None:
        bus = EventBus()
        stats = JournalStats()
        task = asyncio.create_task(JournalRecorder(bus, tmp_path, stats).run())
        await asyncio.sleep(0)

        bus.publish("INC-2", "tool_call", blob=object())  # cannot be serialized
        bus.publish("INC-2", "decision", choice="reject")  # must still be journaled
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert stats.dropped_writes == 1

    asyncio.run(main())
    entries = list(replay(tmp_path, JournalStats()))
    assert [e.event for e in entries] == ["decision"]  # the bad one is gone, the good one stayed