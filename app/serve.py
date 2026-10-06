"""NexusOps — Feature 7 (D-11): serve mode — one process that IS the live system.

The thesis demo becomes a real running machine: this FastAPI app hosts the
ingest webhook, the background pipeline worker (real models), the WebSocket
stream, the fixture catalog + status APIs, the feature-6 film (history tab),
and the React build when present. Incidents process sequentially — one complete
cycle at a time (the demo ask); a parked gate blocks later work by design, and
D-3 already accepts losing it on restart.

Two pieces the dashboard-era system never had, built here:

1. The pipeline's VOICE (producer side of the FR-6 EventBus, wired 2026-09-23):
   `LiveDriver` runs the real graph via `astream(stream_mode="updates")` and
   maps each node chunk onto the stage vocabulary (classified, escalating,
   tool_call, plan, gate_open, rollback, done, manual_review) — zero changes
   to `state_machine.py` (D-11, empirically probed on LangGraph 1.2.11).

2. The operator's WHEEL: `GateAwaiter` is an asyncio "waiting room". The driver
   publishes gate_open and awaits `wait(iid)`; the §5.4 socket handler (the
   same validation as `app/dashboard._route_decision`) resolves the future. The
   driver remains the single writer on the incident's checkpoint — it alone
   resumes with `Command(resume=...)` — so no two tasks can race a resume.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable

import redis.asyncio as aioredis
from redis.exceptions import TimeoutError as RedisTimeoutError
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.types import Command

from app.benchmark import build_fixtures
from app.bus import EventBus
from app.dashboard import _route_decision
from app.ingest import (
    DEDUPE_AND_ENQUEUE,
    DEDUPE_KEY,
    DEFAULT_REDIS_URL,
    QUEUE_KEY,
    IncidentAlert,
    enqueue_alert,
)
from app.journal import JOURNAL_DIR, JournalRecorder, JournalStats, seen_incident_ids
from app.player import create_player_app
from app.state_machine import build_graph
from app.tracing import get_tracer

logger = logging.getLogger("nexusops.serve")

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
CHECKPOINT_DEFAULT = Path(__file__).resolve().parent.parent / "outG1.json"


async def _seed_dedupe_from_journal(
    redis: aioredis.Redis, journal_dir: Path, stats: JournalStats
) -> None:
    """D-17: re-arm the ingest dedupe set from the journal at boot.

    Redis holds the hot dedupe path and normally survives a console restart,
    but if that set is ever lost (flushed, or a fresh Redis), the journal is the
    durable record of what we already accepted — so we add those ids back and a
    re-delivered alert cannot re-run an incident we already handled (R-9).
    """
    try:
        # ponytail: one sorted list, batched SADD. A history large enough to need
        # real chunking is not built until the history is actually large.
        ids = sorted(seen_incident_ids(journal_dir, stats))
        for start in range(0, len(ids), 1000):
            await redis.sadd(DEDUPE_KEY, *ids[start : start + 1000])
        if ids:
            logger.info("journal: re-armed dedupe for %d incident(s) from disk", len(ids))
    except (aioredis.RedisError, OSError) as exc:
        # Phase 4, F1 (edge case): this used to catch RedisError only, so a
        # journal READ error — permissions, a missing mount, the directory
        # being a file — escaped the lifespan and the console refused to BOOT.
        # That inverted the feature's headline invariant (a journal problem must
        # never take the console down). Redis is degraded-but-serving (the
        # webhook already answers 503, NFR-6); a journal we cannot read means
        # we start with a cold dedupe set, which is loud, not fatal.
        logger.exception("journal: dedupe re-arm skipped (%s) — booting anyway", exc)


class GateAwaiter:
    """asyncio 'waiting room' for parked gates (D-11).

    The driver awaits `wait(iid)` after streaming `gate_open`; the §5.4 handler
    resolves it with the validated decision body. First decision wins; a second
    or an unknown incident resolves to False so the caller surfaces a loud
    `already_decided` (requirements §5.4) instead of a silent ignore.
    """

    def __init__(self) -> None:
        self._futures: dict[str, asyncio.Future] = {}

    def reset(self, incident_id: str) -> None:
        """Clear the previous run's gate so THIS run parks at a fresh one
        (postmortem 2026-09-23). Without it, a forced re-run of the same
        incident would `await` the previous run's already-resolved future and
        silently resume with the stale decision — rollback with no human
        decision that run (NG-1). Called by the driver at RUN START; `wait`
        then hands the new run a brand-new pending future. The sequential
        worker model (D-11) guarantees the old gate is done at this point: a
        parked incident blocks later work until it is decided."""
        self._futures.pop(incident_id, None)

    def wait(self, incident_id: str) -> Awaitable[dict]:
        # Intentionally idempotent: hand back whichever future exists,
        # including a DONE one. The §5.4 decision can legitimately resolve the
        # gate before the driver's `await wait(...)` resumes (the tests do this
        # deterministically; a fast click can too), and awaiting a done future
        # returns instantly. Freshness across RUNS is `reset`'s job at run
        # start — never a done-check here.
        fut = self._futures.get(incident_id)
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            self._futures[incident_id] = fut
        return fut

    def resolve(self, incident_id: str, body: dict) -> bool:
        fut = self._futures.get(incident_id)
        if fut is None or fut.done():
            return False  # unknown or already_decided — first wins (§5.4)
        fut.set_result(body)
        return True

    def pending(self) -> list[str]:
        return [iid for iid, fut in self._futures.items() if not fut.done()]


def _make_resume(awaiter: GateAwaiter) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    """§5.4 seam injected into `_route_decision`: resolve the waiting room. On
    already-decided/unknown, raise so `_route_decision` turns it into a loud
    socket error and publishes NO misleading `decision` event."""

    async def resume(incident_id: str, body: dict[str, Any]) -> None:
        if not awaiter.resolve(incident_id, body):
            raise ValueError(f"already_decided or not awaiting: {incident_id}")

    return resume


class LiveDriver:
    """Runs one incident through a fresh graph, streaming every stage to the bus.

    Phase 1 `astream(updates)` streams each node's state delta. When the gate
    node calls `interrupt()`, LangGraph emits an `__interrupt__` chunk carrying
    the plan -> we publish `gate_open` and await the human. Phase 2 resumes the
    same thread with `Command(resume=body)` and streams the tail. The driver is
    the ONLY actor touching this graph (single-writer, D-11) — the socket only
    resolves the awaiter.
    """

    def __init__(self, bus: EventBus, awaiter: GateAwaiter, make_graph: Callable = build_graph,
                 mode: str | None = None):
        self.bus = bus
        self.awaiter = awaiter
        self.make_graph = make_graph
        # B1 (2026-09-28): honest provenance on every milestone. `mode` names
        # the runtime (smoke fakes vs real Gemini quota) — surfaced in the
        # operator header and per-event; `_t_chunk` is the wall-clock of the
        # previous chunk arrival, so each event carries the driver-observed
        # duration of the stage that produced it (never fabricated — it is the
        # actual elapsed time between astream chunks).
        self.mode = mode or os.environ.get("NEXUSOPS_MODE", "real")
        self._t_chunk: float | None = None
        self._slm = os.environ.get("NEXUSOPS_SLM_MODEL") or "slm"
        self._ff = os.environ.get("NEXUSOPS_FRONTIER_MODEL") or "frontier"
        # T-7.11 (2026-09-28): the RCA stage's model is operator-chosen.
        # Default honors D-4 (frontier deep-dives escalated incidents); setting
        # NEXUSOPS_RCA_MODEL=slm runs the whole pipeline on the SLM — faster,
        # cheaper, no free-tier frontier 503 flapping, at the cost of shallower
        # root-cause prose. Both sides (the graph AND the stamp, below) read the
        # same env, so the plan event always names the model that actually wrote
        # the plan — same provenance contract as classify (B1).
        self._rca_slm = (os.environ.get("NEXUSOPS_RCA_MODEL") or "frontier") == "slm"
        self._rca_label = self._slm if self._rca_slm else self._ff

    async def run_once(self, alert: dict) -> dict:
        iid = alert["incident_id"]
        # Fresh gate for THIS run (postmortem 2026-09-23): a forced re-run must
        # not inherit the previous run's resolved decision. The sequential
        # worker guarantees any old gate is `done` here, so this only ever drops
        # a completed future — never a parked one.
        self.awaiter.reset(iid)
        graph = self.make_graph()
        cfg = {"configurable": {"thread_id": iid}}
        t0 = time.monotonic()
        self._t_chunk = t0  # first stage's duration counts from run start (B1)
        parked = False
        with get_tracer().start_as_current_span(
            "nexusops.incident", attributes={"app.incident.id": iid}
        ):  # D-7: same parent span the benchmark opens around an incident
            async for chunk in graph.astream(
                {"incident_id": iid, "alert": alert}, cfg, stream_mode="updates"
            ):
                parked |= self._inspect(iid, chunk)
            if parked:
                body = await self.awaiter.wait(iid)  # human §5.4 click lands here
                # B1 timing honesty: do NOT let the rollback stage inherit the
                # operator's decision wait — restart the stage clock at resume
                # so post-gate durations are measured from the human's answer.
                self._t_chunk = time.monotonic()
                async for chunk in graph.astream(Command(resume=body), cfg, stream_mode="updates"):
                    self._inspect(iid, chunk)
            final = graph.get_state(cfg).values
        t_resolve_ms = (time.monotonic() - t0) * 1000.0
        self.bus.publish(
            iid,
            "done",
            terminal=final.get("terminal"),
            t_resolve_ms=round(t_resolve_ms, 1),
            manual_review_reason=final.get("manual_review_reason"),
        )
        return final

    def _inspect(self, incident_id: str, chunk: dict[str, Any]) -> bool:
        """Map one astream chunk onto bus events. Returns True for the interrupt
        (signals the driver to park and await the human)."""
        parked = False
        # B1: the stage's real wall-clock, observed by the driver — elapsed
        # since the previous chunk arrived. Honest by construction: it is not
        # a fake "model took X ms" claim, it is the measured step boundary.
        now = time.monotonic()
        dur = (now - self._t_chunk) * 1000.0 if self._t_chunk is not None else None
        self._t_chunk = now
        stamp = (
            {"stage_duration_ms": round(dur, 1), "mode": self.mode}
            if dur is not None
            else {"mode": self.mode}
        )
        for node, update in chunk.items():
            if node == "__interrupt__":
                parked = True
                value = update[0].value if update else {}
                self.bus.publish(
                    incident_id, "gate_open",
                    plan=value.get("plan"), waiting=True, **stamp,
                )
                continue
            if not isinstance(update, dict):
                continue
            if node == "classify":
                if "manual_review_reason" in update:
                    self.bus.publish(incident_id, "manual_review",
                                     reason=update["manual_review_reason"], stage="classify",
                                     **stamp)
                else:
                    self.bus.publish(
                        incident_id, "classified",
                        severity=update.get("severity"),
                        affected_service=update.get("affected_service"),
                        triage_confidence=update.get("triage_confidence"),
                        ambiguous=update.get("ambiguous"),
                        model_env=self._slm, **stamp,
                    )
            elif node == "escalate":
                self.bus.publish(incident_id, "escalating",
                                 depth_model=self._rca_label, **stamp)
            elif node == "evidence":
                self.bus.publish(incident_id, "tool_call", evidence=update.get("evidence"), **stamp)
            elif node == "rca":
                if "manual_review_reason" in update:
                    self.bus.publish(incident_id, "manual_review",
                                     reason=update["manual_review_reason"], stage="rca",
                                     **stamp)
                elif update.get("plan"):
                    self.bus.publish(
                        incident_id, "plan",
                        plan=update["plan"],
                        requires_approval=bool(update["plan"].get("requires_approval")),
                        model_env=self._rca_label, **stamp,
                    )
            elif node == "rollback":
                self.bus.publish(incident_id, "rollback",
                                 rollback_result=update.get("rollback_result"), **stamp)
            # gate resume chunk: the `decision` event is already published by
            # the §5.4 handler (`_route_decision`); terminal chunk: `done` is
            # published by run_once with the resolve metric — both skipped here.
        return parked


async def consume_loop(
    redis_client,
    driver: LiveDriver,
    shutdown_event: asyncio.Event | None = None,
) -> None:
    """Serve worker: BRPOP the real queue, drive one incident at a time.

    Sequential by design (D-11): the demo is one complete cycle at a time and a
    parked gate blocks later work (D-3 accepts losing it on restart). EVERY
    iteration is exception-contained (postmortem 2026-09-23): one malformed
    queue item used to raise inside the loop, `asyncio.create_task` never
    retrieves the result, and the worker died with no traceback and no log —
    the queue silently stopped draining. A bad item now costs one loud failed
    attempt, never the worker. Only CancelledError (shutdown) propagates.

    `shutdown_event` is the graceful-stop guardrail (postmortem 2026-09-23,
    shutdown log): while a brpop's async_timeout is expiring, redis-py can
    CONSUME uvicorn's injected CancelledError and convert it to a redis
    TimeoutError (asyncio/timeouts.py uncancel+re-raise). TimeoutError is
    handled as the silent idle wakeup (async brpop raises instead of returning
    None), and any other failure re-loops too — so the lifespan's `await task`
    ALWAYS sees the loop come back to the `shutdown_event` check and exit. The
    measured `await task` hangs on two earlier servers happened because the
    generic except swallowed that TimeoutError and looped without re-checking.
    """
    shutdown_event = shutdown_event or asyncio.Event()
    while not shutdown_event.is_set():
        iid = "?"
        try:
            item = await redis_client.brpop([QUEUE_KEY], timeout=5)
            if item is None:
                continue
            _, raw = item
            alert = json.loads(raw)
            iid = alert.get("incident_id", "?")
            await driver.run_once(alert)
        except asyncio.CancelledError:
            raise
        except RedisTimeoutError:
            # NATURAL IDLE, not a failure: async redis-py's brpop(timeout=5)
            # never returns None — the read's async_timeout RAISES TimeoutError
            # on every quiet boundary (the "if item is None" branch is dead in
            # practice). This is the worker's steady-state heartbeat: re-check
            # shutdown_event and loop, silently. Also covers redis-py converting
            # uvicorn's injected CancelledError (postmortem 2026-09-23) — the
            # loop then exits promptly via the event, exactly as graceful stop
            # requires. Real failures (connection refused, redis down) raise
            # ConnectionError/OSError, NOT TimeoutError, so they stay loud.
            continue
        except Exception:
            # Abnormal fetch or pipeline failure (postmortem 2026-09-23): the
            # natural brpop idle TimeoutError is handled ABOVE as silent
            # continue, so what lands here is genuinely wrong. With `iid == "?"`
            # the exception happened while FETCHING the next item (e.g. redis
            # down → ConnectionError) — no incident was in flight, so no
            # incident-level `error` event and no phantom "?" incident in WS
            # catch-up history; just a warning. Only a real incident id is a
            # pipeline failure worth a loud error event.
            if iid == "?":
                logger.warning("worker fetch failed (redis)", exc_info=True)
                continue
            logger.exception("live incident failed: %s", iid)
            driver.bus.publish(iid, "error", error="pipeline driver failure")


def create_serve_app(
    bus: EventBus | None = None,
    awaiter: GateAwaiter | None = None,
    run_worker: bool = True,
    make_graph: Callable = build_graph,
    fixtures: list | None = None,
    checkpoint_path: str | None = None,
    mode: str | None = None,
    journal_dir: Path | None = None,
) -> FastAPI:
    """Build the serve app. `run_worker=False` + injected fakes support the
    zero-quota test suite; fixtures/checkpoint are injectable for the same
    reason (Ponytail: tests never need network or Redis state to assert shape).
    `mode` labels the runtime (smoke fakes vs real quota) for honest operator
    provenance (B1); defaults to the `NEXUSOPS_MODE` env var / "real".
    `journal_dir` (D-17) is injectable for the same reason: a test app must
    never write to — or replay from — the operator's real journal, or a later
    run would see yesterday's test incident and refuse it as a duplicate.
    """
    bus = bus or EventBus()
    awaiter = awaiter or GateAwaiter()
    driver = LiveDriver(bus, awaiter, make_graph, mode=mode)
    catalog = fixtures if fixtures is not None else [f for f in build_fixtures() if f.delivered]

    @asynccontextmanager
    async def _lifespan(a: FastAPI):
        redis_client = aioredis.from_url(
            os.environ.get("NEXUSOPS_REDIS_URL", DEFAULT_REDIS_URL), decode_responses=True
        )
        dedupe_script = redis_client.register_script(DEDUPE_AND_ENQUEUE)
        a.state.redis = redis_client
        a.state.dedupe_script = dedupe_script
        task: asyncio.Task | None = None
        shutdown_event = asyncio.Event()
        if run_worker:
            task = asyncio.create_task(consume_loop(redis_client, driver, shutdown_event))

            def _log_worker_death(t: asyncio.Task) -> None:
                # Postmortem 2026-09-23: an unretrieved create_task exception
                # leaves NO log and the queue silently stops draining. If the
                # loop dies despite the contained iteration, the done-callback
                # makes it loud the instant it happens.
                if not t.cancelled() and t.exception() is not None:
                    logger.critical("consume_loop died: %s", t.exception())

            task.add_done_callback(_log_worker_death)

        # D-17 durable incident ledger. Two jobs at boot, in this order:
        #   1. rebuild the dedupe seen-set from the journal on disk, so a restart
        #      cannot re-run an incident we already accepted (R-9);
        #   2. start the recorder, a second EventBus subscriber that writes one
        #      journal line per published event.
        journal_root = journal_dir or JOURNAL_DIR
        a.state.journal_dir = journal_root
        journal_stats = JournalStats()
        a.state.journal_stats = journal_stats
        journal_task = asyncio.create_task(
            JournalRecorder(a.state.bus, journal_root, journal_stats).run()
        )
        # Phase 4, F2: keep the task reachable so /api/status can report whether
        # the recorder is ALIVE. Counters alone lie — a dead recorder reports
        # "0 dropped writes" forever, a perfect disguise for recording nothing.
        a.state.journal_task = journal_task

        def _log_journal_death(t: asyncio.Task) -> None:
            # The postmortem-2026-09-23 #1 guard again: an unretrieved
            # create_task exception leaves NO log and the journal would silently
            # stop recording. The done-callback makes it loud the instant it dies.
            if not t.cancelled() and t.exception() is not None:
                logger.critical("journal recorder died: %s", t.exception())

        journal_task.add_done_callback(_log_journal_death)
        await _seed_dedupe_from_journal(redis_client, journal_root, journal_stats)

        try:
            yield
        finally:
            # Phase 4, F4: cancel() only REQUESTS the stop; awaiting it means the
            # task is verifiably finished before shutdown returns. Skipping the
            # await hands FastAPI a still-pending task, and asyncio then tears it
            # down under us ("Task was destroyed but it is pending").
            journal_task.cancel()
            try:
                await journal_task
            except asyncio.CancelledError:
                pass  # expected: we are the ones who cancelled it
            except Exception as exc:  # already dead before shutdown began
                # The done-callback logged it the instant it died; this second
                # mention exists so awaiting a corpse can't throw the exception
                # back through the lifespan and turn shutdown into a crash.
                logger.critical("journal recorder ended abnormally: %s", exc)
            if task is not None:
                # Graceful stop (postmortem 2026-09-23, shutdown log): signal
                # the loop FIRST so it exits cleanly at its next boundary; the
                # cancel below is the backstop for a brpop that redis-py may
                # convert into a swallowed TimeoutError. Await with a hard
                # deadline so a stuck worker can never wedge the stop.
                shutdown_event.set()
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=10.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
            await redis_client.aclose()

    app = FastAPI(title="NexusOps — Live Operations Console", lifespan=_lifespan)
    app.state.bus = bus
    app.state.awaiter = awaiter

    @app.post("/webhook/incident", status_code=202)
    async def ingest_live(alert: IncidentAlert, force: bool = False):
        # `force=1` is the operator-initiated rehearsal path (D-11 console's
        # "fire live / fire again"): the dedupe seen-set is BYPASSED so a
        # fixture can re-run in one session. The Feature-1 contract
        # (app/ingest.py) stays dedupe-by-default — an alert sender never
        # passes force; only the console surface opens this door (postmortem
        # 2026-09-23: earlier benchmark/retry runs had pre-seeded every fixture
        # id, so demo fires returned duplicate:true, enqueued NOTHING and the
        # demo silently never ran; force is the loud fix).
        try:
            if force:
                await app.state.redis.lpush(QUEUE_KEY, alert.model_dump_json())
                added = 1
            else:
                added = await enqueue_alert(app.state.redis, app.state.dedupe_script, alert)
        except aioredis.RedisError:
            # NFR-6: loud 503, never a degraded mode — same contract as Feature 1.
            logger.exception("webhook rejected: redis unavailable")
            return JSONResponse(status_code=503, content={"error": "redis unavailable"})
        if added == 1:
            # D-16: publish the FULL alert envelope the sender shipped — the old
            # four-field event dropped occurred_at/status_code/error_type/
            # metadata/summary/context, which is exactly why the incident phase
            # looked thin. The operator sees what was received, nothing more.
            bus.publish(
                alert.incident_id, "ingest",
                occurred_at=alert.occurred_at,
                source=alert.source, service=alert.service,
                message=alert.message, severity_hint=alert.severity_hint,
                status_code=alert.status_code,
                error_type=alert.error_type,
                stack_trace=alert.stack_trace,
                metadata=alert.metadata,
                summary=alert.summary,
                context=alert.context,
            )
        return {"incident_id": alert.incident_id, "duplicate": added != 1}

    @app.get("/api/fixtures")
    async def fixtures_api() -> list[dict]:
        # Alert fields only — ground truth never reaches the operator (NG-1:
        # the human decides, the demo cannot be "read" from the UI).
        return [
            {
                "incident_id": f.alert["incident_id"],
                "occurred_at": f.alert["occurred_at"],
                "source": f.alert["source"],
                "service": f.alert["service"],
                "message": f.alert["message"],
                "severity_hint": f.alert.get("severity_hint"),
                "status_code": f.alert.get("status_code", 0),
                # D-16: the problem envelope rides the picker so the operator
                # chooses WHICH incident to fire from the same detail they'll
                # see in the incident phase. Ground truth still never leaves.
                "summary": f.alert.get("summary"),
                "context": f.alert.get("context"),
            }
            for f in catalog
        ]

    @app.get("/api/status")
    async def status_api() -> dict:
        redis_ok, depth = False, None
        try:
            depth = await app.state.redis.llen(QUEUE_KEY)
            redis_ok = True
        except aioredis.RedisError:
            logger.exception("status: redis unreachable")
        # D-17: the journal reports on itself. A dropped write or a skipped line
        # is a hole in the audit trail, so it is visible here rather than
        # discovered in an audit months later.
        jstats: JournalStats = getattr(app.state, "journal_stats", JournalStats())
        jtask: asyncio.Task | None = getattr(app.state, "journal_task", None)
        return {
            "redis": "ok" if redis_ok else "unreachable",
            "queue_depth": depth,
            "gates_waiting": awaiter.pending(),
            "mode": driver.mode,
            "rca_model": driver._rca_label,
            "journal": {
                "dir": str(getattr(app.state, "journal_dir", JOURNAL_DIR)),
                "recorder_alive": bool(jtask and not jtask.done()),  # Phase 4, F2
                "dropped_writes": jstats.dropped_writes,
                "skipped_lines": jstats.skipped_lines,
            },
        }

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        reader = bus.subscribe()
        resume = _make_resume(awaiter)

        async def stream() -> None:
            try:
                while True:
                    await ws.send_json(await reader.get())
            except WebSocketDisconnect:
                pass

        async def listen() -> None:
            try:
                while True:
                    await _route_decision(ws, bus, resume, await ws.receive_json())
            except WebSocketDisconnect:
                pass

        await asyncio.gather(stream(), listen())
        bus.unsubscribe(reader)

    # Feature 6: the film stays reachable as the history tab. If no recording
    # is available, mount a stub that says so — serve must never crash on a
    # missing consumable (honest, loud).
    cp_path = checkpoint_path or os.environ.get("NEXUSOPS_CHECKPOINT")
    film_available = bool(cp_path) or Path(cp_path or CHECKPOINT_DEFAULT).exists()
    if film_available:
        try:
            film_app = create_player_app(checkpoint=_load_checkpoint_data(cp_path))
            app.mount("/film", film_app)
        except Exception:
            logger.exception("film mount failed — history tab disabled")
    else:
        app.mount("/film", _film_unavailable_app())

    # React build, served last so API/webhook/ws routes win (Starlette matches
    # in registration order).
    if FRONTEND_DIST.exists():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="static")

    return app


def _load_checkpoint_data(path: str | None) -> dict | None:
    from app.player import load_checkpoint

    return load_checkpoint(path)


def _film_unavailable_app() -> FastAPI:
    from fastapi.responses import HTMLResponse

    stub = FastAPI(title="NexusOps — Film (unavailable)")

    @stub.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return (
            "<!DOCTYPE html><html><head><meta charset='utf-8'><title>No recording</title>"
            "<style>body{font-family:system-ui;background:#0f1115;color:#e8eaf0;"
            "display:grid;place-items:center;height:100vh;margin:0}"
            "div{max-width:34rem;text-align:center;line-height:1.7}"
            "code{color:#8ab4f8}</style></head><body><div>"
            "<h1>No recorded checkpoint yet</h1>"
            "<p>The history tab plays recorded benchmark runs from "
            "<code>outG1.json</code> (or <code>NEXUSOPS_CHECKPOINT</code>). "
            "Record a run first, then come back.</p></div></body></html>"
        )

    return stub


app = create_serve_app()