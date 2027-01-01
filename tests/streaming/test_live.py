"""Live manager: session views of running sessions and keeping the event loop free."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from agentevals.api.v1alpha1 import views_pb2
from agentevals.api.views import SessionFacts, session_view
from agentevals.genai.extract import extract_conversation
from agentevals.genai.model import Conversation
from agentevals.otel.decode import decode_json_document
from agentevals.otel.model import build_traces
from agentevals.streaming import manager as manager_module
from agentevals.streaming.manager import LiveManager
from otel.builders import agent, assistant, chat, log_record, log_request, named, request, span, user


def _conversation(*spans: dict) -> tuple[Conversation, dict]:
    decoded = decode_json_document(request(list(spans)), strict=True)
    traces, _ = build_traces(decoded.spans, decoded.logs)
    spans_by_id = {(s.trace_id, s.span_id): s for t in traces for s in t.spans.values()}
    return extract_conversation(traces, "s"), spans_by_id


def _tool_layer(span_id: str, parent: str, start: int, **attrs) -> dict:
    attrs = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search", **attrs}
    return span(span_id=span_id, parent=parent, attrs=attrs, start=start, end=start + 500)


FRAMEWORK = _tool_layer("fw", "a1", 1_000, **{"gen_ai.tool.call.id": "x1"})
CLIENT = _tool_layer("client", "fw", 1_010, **{"gen_ai.tool.call.result": '{"hits": 3}'})
SERVER = _tool_layer("server", "client", 1_020, **{"gen_ai.tool.call.result": '{"hits": 3}'})


class TestToolLayers:
    @pytest.mark.parametrize(
        ("early", "late"),
        [
            pytest.param([FRAMEWORK, CLIENT], [SERVER], id="server-last"),
            pytest.param([CLIENT, SERVER], [FRAMEWORK], id="framework-last"),
        ],
    )
    def test_layers_of_one_call_arriving_apart_are_one_call(self, early, late):
        root = agent(span_id="a1", start=0, end=10_000)
        facts = SessionFacts(
            session_id="s", received_at=datetime.now(UTC), is_complete=False, trace_ids=(), span_count=0
        )
        partial = session_view(facts, *_conversation(root, *early))
        assert sum(len(t.tool_calls) for t in partial.turns) <= 1
        turn = session_view(facts, *_conversation(root, *early, *late)).turns[0]
        assert [t.name for t in turn.tool_calls] == ["search"]
        assert turn.tool_calls[0].HasField("result")


class TestSessionList:
    async def test_a_running_session_lists_its_turns(self):
        mgr = LiveManager()
        mgr.start()
        waiting = chat(
            span_id="c1", parent="not-yet-exported", inputs=[user("still there?")], outputs=[assistant("yes")]
        )
        await mgr.ingest_spans(decode_json_document(request([waiting], named("open")), strict=True))
        for _ in range(100):
            session = mgr.view(mgr.sessions["open"]).with_turns.upsert
            if session.turns:
                break
            await asyncio.sleep(0.02)
        await mgr.shutdown()
        assert session.summary.state == views_pb2.SESSION_STATE_LIVE
        assert [t.user_text for t in session.turns] == ["still there?"]


class TestEventLoop:
    async def test_ingest_hands_the_loop_back_during_a_large_export(self, monkeypatch):
        monkeypatch.setattr(manager_module, "YIELD_INTERVAL_SECONDS", 0.0)
        spans = [chat(trace=f"t{n}", span_id=f"c{n}") for n in range(2_000)]
        decoded = decode_json_document(request(spans), strict=True)
        mgr = LiveManager()
        ticks = 0
        stop = asyncio.Event()

        async def other_work():
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0)

        worker = asyncio.create_task(other_work())
        await asyncio.sleep(0)
        before = ticks
        await mgr.ingest_spans(decoded)
        stop.set()
        await worker
        assert ticks - before > 100

    @pytest.mark.parametrize("units", [1, 50])
    async def test_each_routing_unit_applies_whole(self, units):
        mgr = LiveManager()
        spans = [chat(trace=f"t{n % units}", span_id=f"c{n}") for n in range(200)]
        result = await mgr.ingest_spans(decode_json_document(request(spans, named("all")), strict=True))
        assert result.accepted == 200
        assert mgr.sessions["all"].span_count == 200


def test_bounded_json_stops_at_first_oversized_chunk():
    # Reaching the next value would raise TypeError.
    assert manager_module._bounded_json({"text": "x" * 100, "unreachable": object()}, 20) is None


async def test_capture_switches_encoder_at_four_fifths_of_limit(monkeypatch):
    mgr = LiveManager()
    await mgr.ingest_spans(decode_json_document(request([chat()], named("s")), strict=True))
    session = mgr.sessions["s"]
    bounded = Mock(wraps=manager_module._bounded_json)
    monkeypatch.setattr(manager_module, "_bounded_json", bounded)
    session.nbytes = 7999
    fast = await mgr.capture(session, max_bytes=10_000)
    bounded.assert_not_called()
    session.nbytes = 8000
    assert await mgr.capture(session, max_bytes=10_000) == fast
    bounded.assert_called_once()


async def test_concurrent_queue_checks_share_one_export(monkeypatch):
    mgr = LiveManager(completion_grace_seconds=0, idle_timeout_seconds=0)
    await mgr.ingest_spans(decode_json_document(request([chat()], named("s")), strict=True))
    mgr.tick()
    session = mgr.sessions["s"]
    capture = AsyncMock(wraps=mgr.capture)
    monkeypatch.setattr(mgr, "capture", capture)

    results = await asyncio.gather(*(mgr.capture_fingerprint(session) for _ in range(8)))
    capture.assert_awaited_once_with(session)
    assert results[0] is not None and len(set(results)) == 1


@pytest.mark.parametrize("change", ["reopened", "replaced"])
async def test_waiting_queue_checks_revalidate_the_session(monkeypatch, change):
    mgr = LiveManager(completion_grace_seconds=0, idle_timeout_seconds=0)
    await mgr.ingest_spans(decode_json_document(request([chat()], named("s")), strict=True))
    mgr.tick()
    old = mgr.sessions["s"]
    started = asyncio.Event()
    release = asyncio.Event()
    capture = mgr.capture

    async def delayed(session):
        result = await capture(session)
        if session is old:
            started.set()
            await release.wait()
        return result

    export = AsyncMock(side_effect=delayed)
    monkeypatch.setattr(mgr, "capture", export)
    checks = asyncio.gather(mgr.capture_fingerprint(old), mgr.capture_fingerprint(old))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if change == "replaced":
            mgr.store.remove_session("s")
        await mgr.ingest_spans(decode_json_document(request([chat(trace="new")], named("s")), strict=True))
        if change == "replaced":
            mgr.tick()
            current = await asyncio.wait_for(mgr.capture_fingerprint(mgr.sessions["s"]), timeout=2)
            assert current is not None
        else:
            assert mgr.sessions["s"] is old and not old.is_complete
    finally:
        release.set()
    assert await checks == [None, None]
    assert export.await_count == (2 if change == "replaced" else 1)


async def test_late_log_during_export_does_not_cache_an_old_fingerprint(monkeypatch):
    mgr = LiveManager(completion_grace_seconds=0, idle_timeout_seconds=0)
    await mgr.ingest_spans(decode_json_document(request([chat()], named("s")), strict=True))
    mgr.tick()
    session = mgr.sessions["s"]
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    capture = mgr._capture

    def delayed(facts, snapshots, *args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        return capture(facts, snapshots, *args)

    monkeypatch.setattr(mgr, "_capture", delayed)
    first = asyncio.create_task(mgr.capture_fingerprint(session))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        logs = log_request([log_record(trace="t1", span_id="c1", body="late")], named("s"))
        await mgr.ingest_logs(decode_json_document(logs, strict=True))
        assert session.is_complete
    finally:
        release.set()
    assert await first is None
    current = await mgr.capture_fingerprint(session)
    assert current is not None
    assert current[1] == (await mgr.capture(session)).digest
