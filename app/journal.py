"""NexusOps — D-17 durable incident ledger: an append-only JSONL event journal.

Why this shape (Phase 1, approved 2026-10-06 — full comparison in `design.md`):

1. **One line per event, append-only.** Writing is `open(path, "a")` + one
   `flush()`; we never rewrite the file, so a crash mid-write can only damage
   the LAST line — every earlier line stays readable. A single JSON document
   would be rewritten whole, so a torn write there costs the entire history.
2. **One file per day** (`data/journal/YYYY-MM-DD.jsonl`): "open today's file"
   is the whole inspection story, per-file growth is naturally bounded, and the
   filename *is* the date, so `sorted(glob(...))` replays chronologically free.
3. **The EventBus is the hook.** `app/bus.py` already publishes every lifecycle
   transition with a per-incident monotonic `seq` and already fans out to many
   listeners — so the journal is ONE subscriber, with no changes to the graph,
   the worker, or any pipeline stage.
4. **A journal failure must never take the console down.** An incident tool that
   dies *during* an incident is worse than one with a gap in its log. Failures
   are contained, counted, and logged loudly — degraded, never silent
   (AGENTS.md §3), and the counters surface in `/api/status`.

Durability scope, stated honestly: we `flush()` per line and do **not** `fsync`.
That survives process and container death — the R-9 class (crash, wedge, host
reboot). It does **not** claim power-loss durability; fsync-per-line costs
milliseconds per event for a threat model this deployment does not have.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger("nexusops.journal")

# ponytail: one fixed location, env-overridable so tests (and a future volume
# mount) don't need code changes. In the container this lives in the writable
# image layer — a real multi-host deployment would mount a volume here
# (recorded, not built: R-9 is about process/container restart, not host loss).
JOURNAL_DIR = Path(os.environ.get("NEXUSOPS_JOURNAL_DIR", "data/journal"))

# Fields the EventBus always sets on every event. Everything else an event
# carries is variable detail, so it becomes the entry's payload bag.
_BUS_CORE_KEYS = ("type", "incident_id", "seq")


@dataclass
class JournalStats:
    """The journal's own health.

    A gap in the log must be *visible* — these counters are published in
    `/api/status` so "we lost 3 records today" is a fact on the dashboard rather
    than a mystery found in an audit six months later.
    """

    dropped_writes: int = 0
    skipped_lines: int = 0


class JournalEntry(BaseModel):
    """One line of the journal = one thing that happened to one incident."""

    # extra="forbid": reject any field we didn't declare. A typo or an
    # accidental contract change fails HERE, at the write, instead of quietly
    # filling six-month-old files with junk nobody notices.
    model_config = ConfigDict(extra="forbid")

    v: int = 1  # on-disk schema version, so future shape changes stay readable
    incident_id: str  # which incident
    seq: int  # its Nth event (1, 2, 3... never goes backwards)
    event: str  # what happened: "ingest", "rca", "gate_open", "decision"...
    at: str  # when, ISO-8601 UTC
    payload: dict[str, Any] = Field(default_factory=dict)  # the variable detail


def journal_path(journal_dir: Path, day: str | None = None) -> Path:
    """Today's journal file, or a specific day's. The filename IS the date,
    which is what makes chronological replay a one-line `sorted()`."""
    stamp = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return journal_dir / f"{stamp}.jsonl"


def append(entry: JournalEntry, journal_dir: Path, stats: JournalStats) -> None:
    """Write ONE entry as ONE line. Never raises.

    D-17's deliberate trade-off: availability of the incident tool beats
    completeness of its audit trail — but the gap is counted and logged, never
    swallowed.
    """
    try:
        journal_dir.mkdir(parents=True, exist_ok=True)
        with journal_path(journal_dir).open("a", encoding="utf-8") as fh:
            # model_dump_json() is COMPACT ({"a":1,"b":2}) — one record per line.
            fh.write(entry.model_dump_json() + "\n")
            # flush, not fsync: hand it to the OS now so a crash can't lose it.
            fh.flush()
    except (OSError, ValueError, TypeError) as exc:
        # OSError = the disk said no (full, permissions, missing mount).
        # ValueError/TypeError = the payload held something JSON cannot encode
        # (pydantic raises PydanticSerializationError, a ValueError subclass).
        stats.dropped_writes += 1
        logger.exception("journal write failed (%s/%s): %s", entry.incident_id, entry.event, exc)


def replay(journal_dir: Path, stats: JournalStats) -> Iterator[JournalEntry]:
    """Yield every journal entry, oldest first, tolerating damage.

    A torn last line (what a crash mid-write looks like) or a line written by an
    older schema is counted and skipped — never raised. A damaged history must
    not stop the console from booting.
    """
    if not journal_dir.exists():
        return
    for path in sorted(journal_dir.glob("*.jsonl")):
        # errors="replace": a torn multi-byte character must not raise either.
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:  # streamed line by line, never slurped whole
                line = line.strip()
                if not line:
                    continue
                try:
                    yield JournalEntry.model_validate_json(line)
                except (ValidationError, ValueError) as exc:
                    # ValidationError IS a ValueError subclass; catching both
                    # also covers malformed JSON (not just schema violations)
                    # across pydantic versions.
                    stats.skipped_lines += 1
                    logger.warning("journal line skipped in %s: %s", path.name, exc)


def seen_incident_ids(journal_dir: Path, stats: JournalStats) -> set[str]:
    """Ids of incidents we already accepted (an `ingest` line exists for them).

    Rebuilding this from the journal at boot is what makes "handled once"
    survive a restart — R-9's second half. Only `ingest` counts: it is the
    moment the system took responsibility for the alert.
    """
    return {e.incident_id for e in replay(journal_dir, stats) if e.event == "ingest"}


class JournalRecorder:
    """One new EventBus subscriber: every published event becomes one line.

    Because the bus already publishes every lifecycle transition with a
    per-incident `seq` and already fans out to multiple listeners, this class
    needs no changes anywhere else in the pipeline.
    """

    def __init__(self, bus: Any, journal_dir: Path, stats: JournalStats) -> None:
        # Subscribe HERE, not in run() (Phase 4, F3 — race condition).
        # `run()` only starts when the event loop schedules the task, and the
        # worker task is created before this one, so an event published in that
        # window would be missed FOREVER: seed=False never backfills. Creating
        # the recorder is synchronous, so the subscription is complete before a
        # single task exists — no window, and no reliance on scheduling luck.
        self._queue: asyncio.Queue = bus.subscribe(seed=False)
        self._dir = journal_dir
        self.stats = stats

    async def run(self) -> None:
        """Listen forever, writing one line per event. Uses no CPU while idle
        (`await` suspends the task instead of blocking)."""
        while True:
            event = await self._queue.get()
            try:
                self._record(event)
            except Exception as exc:  # deliberate broad catch — see below
                # Phase 4, weakest line #1, CHANGED rather than defended.
                # Invariant: no single event may ever kill the ledger. A narrow
                # catch (KeyError, TypeError, ValueError) covers today's known
                # bad inputs but not tomorrow's — so it is broad on purpose:
                # every failure is counted (dropped_writes, visible in
                # /api/status) and logged at exception level, never swallowed.
                # CancelledError is a BaseException in py3.8+, so shutdown still
                # interrupts this loop — containment without losing the brakes.
                self.stats.dropped_writes += 1
                logger.exception("journal recorder skipped an event: %s", exc)

    def _record(self, event: dict[str, Any]) -> None:
        entry = JournalEntry(
            incident_id=event["incident_id"],
            seq=event["seq"],
            event=event["type"],
            at=datetime.now(timezone.utc).isoformat(),
            payload={k: v for k, v in event.items() if k not in _BUS_CORE_KEYS},
        )
        append(entry, self._dir, self.stats)