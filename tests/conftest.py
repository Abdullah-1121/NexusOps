"""Session-wide OTel provider so tracing assertions work regardless of test order.

`set_tracer_provider` is one-shot in OTel Python: whoever installs first wins
the global for the whole session. Installing here (imported before any test
module) pins the shared in-memory exporter to every complete_json call in the
suite, and the autouse fixture clears it before each test.

Context7 VERIFIED (open-telemetry/opentelemetry-python, 2026-09-16):
TracerProvider + SimpleSpanProcessor(InMemorySpanExporter) capture finished
spans synchronously.
"""

from __future__ import annotations

import queue
import threading

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import WebSocketTestSession

import app.tracing as tracing

SESSION_EXPORTER = InMemorySpanExporter()
_SESSION_PROVIDER = TracerProvider()
_SESSION_PROVIDER.add_span_processor(SimpleSpanProcessor(SESSION_EXPORTER))
trace.set_tracer_provider(_SESSION_PROVIDER)
tracing._configured = True

# A WebSocket read may block at most this long before the test fails (seconds).
SOCKET_DEADLINE = 10.0


@pytest.fixture(autouse=True)
def _otel_shared_exporter():
    SESSION_EXPORTER.clear()
    yield SESSION_EXPORTER


@pytest.fixture(autouse=True)
def _socket_reads_have_a_deadline(monkeypatch):
    """Every WebSocket read in the suite gets a deadline.

    Postmortem 2026-10-06: `TestClient.receive_json()` waits on an internal
    queue with NO timeout, so if no event ever arrives the test hangs forever
    instead of failing — CI spins until someone kills it. A loop guard like
    `while ... and len(events) < 8` cannot save you: it counts events that
    ARRIVED, and in a hang zero arrive. Observed for real when the journal
    replayed a test incident id into the dedupe set, the alert became a quiet
    duplicate, the worker never ran, and the suite wedged.

    Wrapping the one method every socket wait goes through fixes the whole class
    in one place instead of 15 call sites; a daemon thread is the only way to
    put a deadline on a blocking queue read.
    """
    unbounded_read = WebSocketTestSession.receive_json

    def read_with_deadline(self, *args, **kwargs):
        slot: queue.Queue = queue.Queue(maxsize=1)

        def _pull() -> None:
            try:
                slot.put_nowait(unbounded_read(self, *args, **kwargs))
            except BaseException as exc:  # re-raised in the calling thread
                slot.put_nowait(exc)

        threading.Thread(target=_pull, daemon=True).start()
        try:
            item = slot.get(timeout=SOCKET_DEADLINE)
        except queue.Empty:
            raise AssertionError(
                f"no WebSocket event within {SOCKET_DEADLINE}s "
                "(worker stalled, or the alert was deduped and never enqueued?)"
            ) from None
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(WebSocketTestSession, "receive_json", read_with_deadline)