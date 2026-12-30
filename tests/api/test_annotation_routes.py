"""Annotation queues over HTTP, including after the live session is gone."""

from __future__ import annotations

import asyncio
import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agentevals.api import annotation_routes
from agentevals.api.app import create_app
from agentevals.api.otlp_app import create_otlp_app
from agentevals.otel.decode import decode_json_document
from agentevals.storage.repos.memory import MemoryAnnotationRepository
from agentevals.streaming.manager import LiveManager
from otel.builders import chat, named, request, tid, user

BASE = "/api/annotation-queues"


def _ingest(mgr: LiveManager, name: str, trace: str, *, complete: bool = True, **chat_args) -> None:
    async def run():
        body = request([chat(trace=trace, **chat_args)], named(name))
        await mgr.ingest_spans(decode_json_document(body, strict=True))
        if complete:
            mgr.tick()

    asyncio.run(run())


@pytest.fixture
def mgr():
    return LiveManager(completion_grace_seconds=0, idle_timeout_seconds=0)


@pytest.fixture
def client(mgr):
    return TestClient(create_app(trace_manager=mgr, enable_streaming=True))


@pytest.fixture
def queue(client):
    response = client.post(BASE, json={"name": "review"})
    assert response.status_code == 201
    return f"{BASE}/{response.json()['data']['queueId']}"


def _add(client, queue, session_id="s"):
    return client.post(f"{queue}/items", json={"sessionId": session_id})


def test_queue_outlives_its_live_session(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    live_export = client.post("/api/streaming/get-trace", json={"session_id": "s"}).json()["data"]["traceContent"]
    live_golden = client.post("/api/streaming/create-eval-set", json={"session_id": "s", "eval_set_id": "g"}).json()
    item = _add(client, queue).json()["data"]
    mgr.store.remove_session("s")

    path = f"{queue}/items/{item['itemId']}"
    client.put(f"{path}/annotation", json={"label": "looks_correct", "comment": "ok"}).raise_for_status()
    [listed] = client.get(f"{queue}/items").json()["data"]
    assert listed["annotation"]["label"] == "looks_correct"
    assert listed["summary"]["traceIds"] == [tid("t1")]
    assert listed["summary"]["totals"]["turns"] == 1
    assert client.get(f"{path}/session").json()["turns"][0]["answerText"] == "hi"
    assert client.get(f"{path}/trace").json() == json.loads(live_export)
    assert client.post(f"{path}/eval-set", json={"evalSetId": "g"}).json() == live_golden


def test_adding_a_session_again_returns_the_same_item(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    first, again = _add(client, queue), _add(client, queue)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json() == again.json()


def test_half_an_emoji_does_not_block_a_session(client, mgr, queue):
    _ingest(mgr, "s", "t1", inputs=[user("cut \ud83d here")])
    added = _add(client, queue)
    assert added.status_code == 201
    assert added.json()["data"]["summary"]["firstUserText"] == "cut \ufffd here"
    golden = client.post(f"{queue}/items/{added.json()['data']['itemId']}/eval-set", json={"evalSetId": "g"})
    assert golden.status_code == 200


RAW = json.dumps([user("cut \ud83d here")], ensure_ascii=False)


@pytest.mark.parametrize("extra", [{"gen_ai.input.messages": RAW}, {"gen_ai.request.model": "gpt \ud83d"}])
def test_half_an_emoji_in_an_otlp_json_export(client, mgr, queue, extra):
    receiver = TestClient(create_otlp_app(trace_manager=mgr))
    body = json.dumps(request([chat(extra=extra)], named("s \ud83d")))
    exported = receiver.post("/v1/traces", content=body, headers={"Content-Type": "application/json"})
    assert exported.status_code == 200
    [session_id] = mgr.sessions
    asyncio.run(_tick(mgr))
    assert _add(client, queue, session_id).status_code == 201


async def _tick(mgr):
    mgr.tick()


async def test_a_capture_survives_eviction_while_it_runs(mgr):
    await mgr.ingest_spans(decode_json_document(request([chat()], named("s")), strict=True))
    capture = asyncio.create_task(mgr.capture(mgr.sessions["s"]))
    await asyncio.sleep(0)
    mgr.store.remove_session("s")
    assert json.loads((await capture).document)["resourceSpans"]


def test_a_reused_session_id_is_refused(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    _add(client, queue)
    mgr.store.remove_session("s")
    _ingest(mgr, "s", "t2")
    assert _add(client, queue).status_code == 409


def test_a_session_that_grew_is_refused(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    _add(client, queue)
    _ingest(mgr, "s", "t2")
    assert list(mgr.sessions) == ["s"]
    assert _add(client, queue).status_code == 409


def test_running_missing_and_large_sessions_are_refused(client, mgr, queue, monkeypatch):
    _ingest(mgr, "live", "t1", complete=False)
    assert _add(client, queue, "live").status_code == 409
    assert _add(client, queue, "nope").status_code == 404
    _ingest(mgr, "s", "t2")
    assert _add(client, f"{BASE}/{uuid4()}").status_code == 404
    monkeypatch.setattr(annotation_routes, "_MAX_UPLOAD_BYTES", 10)
    assert _add(client, queue).status_code == 413


@pytest.mark.parametrize(
    "body",
    [
        {"label": "maybe"},
        {"label": "looks_correct", "comment": "a\x00b"},
        {"label": "looks_correct", "comment": "\ud83d"},
    ],
)
def test_bad_annotations_are_rejected(client, mgr, queue, body):
    _ingest(mgr, "s", "t1")
    item = _add(client, queue).json()["data"]
    url, headers = f"{queue}/items/{item['itemId']}/annotation", {"Content-Type": "application/json"}
    assert client.put(url, content=json.dumps(body), headers=headers).status_code == 422


def test_bad_storage_settings_disable_queues(monkeypatch):
    monkeypatch.setenv("AGENTEVALS_STORAGE_BACKEND", "postgres")
    monkeypatch.delenv("AGENTEVALS_DATABASE_URL", raising=False)
    with TestClient(create_app()) as client:
        assert client.get(BASE).status_code == 503


@pytest.mark.parametrize("name", ["  ", "\ud83d", "a\x00b"])
def test_bad_queue_names_are_rejected(client, name):
    content = json.dumps({"name": name})
    assert client.post(BASE, content=content, headers={"Content-Type": "application/json"}).status_code == 422


def test_deletes_and_unknown_ids(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    path = f"{queue}/items/{_add(client, queue).json()['data']['itemId']}"
    assert client.get(BASE).json()["data"][0]["sessionIds"] == ["s"]
    assert [client.delete(path).status_code for _ in range(2)] == [204, 404]
    assert [client.delete(queue).status_code for _ in range(2)] == [204, 404]
    assert client.get(f"{queue}/items").status_code == 404
    assert client.get(f"{path}/trace").status_code == 404


def test_full_memory_answers_507(client, mgr):
    client.app.state.annotations = MemoryAnnotationRepository(max_bytes=10)
    queue = f"{BASE}/{client.post(BASE, json={'name': 'q'}).json()['data']['queueId']}"
    _ingest(mgr, "s", "t1")
    assert _add(client, queue).status_code == 507


def test_adding_needs_live_mode():
    client = TestClient(create_app())
    assert _add(client, f"{BASE}/{uuid4()}").status_code == 503


@pytest.mark.skipif(
    not os.environ.get("AGENTEVALS_TEST_DATABASE_URL"),
    reason="requires AGENTEVALS_TEST_DATABASE_URL pointing at a disposable Postgres",
)
def test_postgres_backend_keeps_items_across_app_restarts(monkeypatch, mgr):
    schema = "agentevals_test_annotation_app"
    dsn = os.environ["AGENTEVALS_TEST_DATABASE_URL"]
    monkeypatch.setenv("AGENTEVALS_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("AGENTEVALS_DATABASE_URL", dsn)
    monkeypatch.setenv("AGENTEVALS_DATABASE_SCHEMA", schema)

    async def drop_schema():
        import asyncpg

        conn = await asyncpg.connect(dsn)
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()

    asyncio.run(drop_schema())
    try:
        _ingest(mgr, "s", "t1")
        with TestClient(create_app(trace_manager=mgr, enable_streaming=True)) as client:
            queue = f"{BASE}/{client.post(BASE, json={'name': 'kept'}).json()['data']['queueId']}"
            path = f"{queue}/items/{_add(client, queue).json()['data']['itemId']}"
            assert _add(client, queue).status_code == 200
            annotated = client.put(f"{path}/annotation", json={"label": "looks_correct"}).json()["data"]
            saved = [client.get(f"{path}/{part}").json() for part in ("session", "trace")]
        with TestClient(create_app()) as client:
            assert client.get(f"{queue}/items").json()["data"] == [annotated]
            assert [client.get(f"{path}/{part}").json() for part in ("session", "trace")] == saved
    finally:
        asyncio.run(drop_schema())


def test_a_run_keeps_the_annotations_of_its_sessions(mgr, monkeypatch):
    from agentevals.run.service import RunService
    from agentevals.storage.repos.memory import MemoryRepos

    app = create_app(trace_manager=mgr, enable_streaming=True)
    repos = MemoryRepos.create()
    app.state.run_service = RunService(repos.runs, repos.results, app.state.annotations)
    client = TestClient(app)
    queue = f"{BASE}/{client.post(BASE, json={'name': 'review'}).json()['data']['queueId']}"
    _ingest(mgr, "s", "t1")
    path = f"{queue}/items/{_add(client, queue).json()['data']['itemId']}"
    client.put(f"{path}/annotation", json={"label": "doesnt_look_correct", "comment": "wrong tool"}).raise_for_status()

    def evaluate(**form):
        with client.stream(
            "POST",
            "/api/evaluate/stream",
            files={"trace_files": ("s.json", client.get(f"{path}/trace").content, "application/json")},
            data={
                "config": json.dumps({"evaluators": [{"name": "tool_trajectory_avg_score", "type": "builtin"}]}),
                **form,
            },
        ) as response:
            frames = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")]
        return frames[-1]

    done = evaluate(annotation_queue_id=queue.rsplit("/", 1)[1])
    client.delete(queue).raise_for_status()
    [saved] = client.get(f"/api/runs/{done['result']['runId']}/annotations").json()["data"]
    assert (saved["traceId"], saved["sessionId"], saved["label"], saved["comment"]) == (
        tid("t1"),
        "s",
        "doesnt_look_correct",
        "wrong tool",
    )

    assert evaluate(annotation_queue_id="nope") == {"error": "annotation_queue_id must be a UUID"}
    plain = evaluate()
    assert client.get(f"/api/runs/{plain['result']['runId']}/annotations").json()["data"] == []
    assert client.get(f"/api/runs/{uuid4()}/annotations").status_code == 404
