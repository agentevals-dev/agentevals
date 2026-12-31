"""Annotation queues over HTTP, including after the live session is gone."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from agentevals.api import evaluation as evaluation_module
from agentevals.api import queue_items, run_labels
from agentevals.api.app import create_app
from agentevals.api.otlp_app import create_otlp_app
from agentevals.otel.decode import decode_json_document
from agentevals.storage.models import Annotation
from agentevals.storage.repos.memory import MemoryAnnotationRepository
from agentevals.streaming.manager import LiveManager
from otel.builders import chat, log_record, log_request, named, request, tid, user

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
    assert first.json()["data"]["primaryTraceId"] == tid("t1")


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


def test_a_session_the_page_no_longer_shows_is_refused(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    mgr.store.remove_session("s")
    _ingest(mgr, "s", "t2")
    stale = client.post(f"{queue}/items", json={"sessionId": "s", "primaryTraceId": tid("t1")})
    assert stale.status_code == 409
    fresh = client.post(f"{queue}/items", json={"sessionId": "s", "primaryTraceId": tid("t2")})
    assert fresh.status_code == 201


def test_a_session_that_grew_is_refused(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    _add(client, queue)
    _ingest(mgr, "s", "t2")
    assert list(mgr.sessions) == ["s"]
    assert _add(client, queue).status_code == 409


def test_a_late_log_that_changes_only_the_trace_is_refused(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    first = _add(client, queue).json()["data"]
    view = client.get(f"{queue}/items/{first['itemId']}/session").json()
    log = log_request([log_record(trace="t1", span_id="c1", body="late")], named("s"))
    asyncio.run(mgr.ingest_logs(decode_json_document(log, strict=True)))
    mgr.tick()
    response = _add(client, queue)
    assert response.status_code == 409
    assert client.get(f"{queue}/items/{first['itemId']}/session").json() == view


def test_running_missing_and_large_sessions_are_refused(client, mgr, queue, monkeypatch):
    _ingest(mgr, "live", "t1", complete=False)
    assert _add(client, queue, "live").status_code == 409
    assert _add(client, queue, "nope").status_code == 404
    _ingest(mgr, "s", "t2")
    assert _add(client, f"{BASE}/{uuid4()}").status_code == 404
    monkeypatch.setattr(queue_items, "_MAX_UPLOAD_BYTES", 10)
    assert _add(client, queue).status_code == 413


def test_a_session_without_a_trace_is_refused(client, mgr, queue):
    logs = log_request([log_record(trace="only-logs")], named("s"))
    asyncio.run(mgr.ingest_logs(decode_json_document(logs, strict=True)))
    asyncio.run(_tick(mgr))
    assert mgr.sessions["s"].is_complete
    assert _add(client, queue).status_code == 409
    assert client.get(f"{queue}/items").json()["data"] == []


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
            assert saved[1] == mgr.session_document("s")
            assert saved[0]["turns"][0]["answerText"] == "hi"
            contents = client.get(f"{path}/trace").content
        with TestClient(create_app()) as client:
            assert client.get(f"{queue}/items").json()["data"] == [annotated]
            assert [client.get(f"{path}/{part}").json() for part in ("session", "trace")] == saved
            assert client.get(f"{path}/trace").content == contents
            response = client.post(
                "/api/evaluate/stream",
                files={"trace_files": ("s.json", contents, "application/json")},
                data={
                    "config": json.dumps({"evaluators": [{"name": "tool_trajectory_avg_score", "type": "builtin"}]}),
                    "annotation_queue_id": queue.rsplit("/", 1)[1],
                    "annotation_item_ids": json.dumps([annotated["itemId"]]),
                },
            )
            done = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")][-1]
            [label] = client.get(f"/api/runs/{done['result']['runId']}/annotations").json()["data"]
            assert label["label"] == "looks_correct"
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
    _ingest(mgr, "unscored", "t2")
    other = f"{queue}/items/{_add(client, queue, 'unscored').json()['data']['itemId']}"
    client.put(f"{other}/annotation", json={"label": "looks_correct"}).raise_for_status()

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

    original = evaluation_module.persist_evaluation
    queue_id = UUID(queue.rsplit("/", 1)[1])
    item_id = UUID(path.rsplit("/", 1)[1])

    async def edit_while_scoring(*args, **kwargs):
        edit = Annotation(label="looks_correct", comment="changed", annotated_at=datetime.now(timezone.utc))
        [current] = await app.state.annotations.list_items(queue_id, limit=1)
        await app.state.annotations.annotate(queue_id, item_id, edit, current.annotation.annotated_at)
        await app.state.annotations.delete_queue(queue_id)
        return await original(*args, **kwargs)

    monkeypatch.setattr(evaluation_module, "persist_evaluation", edit_while_scoring)
    both = json.dumps([str(item_id), other.rsplit("/", 1)[1]])
    done = evaluate(annotation_queue_id=str(queue_id), annotation_item_ids=both)
    monkeypatch.setattr(evaluation_module, "persist_evaluation", original)
    assert [(a["sessionId"], a["comment"]) for a in done["annotations"]] == [("s", "wrong tool")]
    [saved] = client.get(f"/api/runs/{done['result']['runId']}/annotations").json()["data"]
    assert (saved["traceId"], saved["sessionId"], saved["label"], saved["comment"]) == (
        tid("t1"),
        "s",
        "doesnt_look_correct",
        "wrong tool",
    )

    assert "error" in evaluate(annotation_queue_id="nope", annotation_item_ids="[]")
    assert "error" in evaluate(annotation_queue_id=str(uuid4()))
    plain = evaluate()
    assert client.get(f"/api/runs/{plain['result']['runId']}/annotations").json()["data"] == []
    assert client.get(f"/api/runs/{uuid4()}/annotations").status_code == 404


def test_memory_mode_returns_the_labels_read_at_the_start(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    _ingest(mgr, "other", "t2")
    items = {name: _add(client, queue, name).json()["data"]["itemId"] for name in ("s", "other")}
    for name, item_id in items.items():
        client.put(f"{queue}/items/{item_id}/annotation", json={"label": "looks_correct", "comment": name})
    traces = [
        ("trace_files", (f"{n}.json", client.get(f"{queue}/items/{i}/trace").content, "application/json"))
        for n, i in items.items()
    ]

    def evaluate(**form):
        with client.stream(
            "POST",
            "/api/evaluate/stream",
            files=traces,
            data={
                "config": json.dumps({"evaluators": [{"name": "tool_trajectory_avg_score", "type": "builtin"}]}),
                **form,
            },
        ) as response:
            return [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")][-1]

    queue_id = queue.rsplit("/", 1)[1]
    done = evaluate(annotation_queue_id=queue_id, annotation_item_ids=json.dumps(list(items.values())))
    assert done["result"].get("runId") is None
    assert sorted(a["comment"] for a in done["annotations"]) == ["other", "s"]
    only_s = evaluate(annotation_queue_id=queue_id, annotation_item_ids=json.dumps([items["s"]]))
    assert [a["comment"] for a in only_s["annotations"]] == ["s"]
    assert "annotations" not in evaluate() or evaluate()["annotations"] is None
    too_many = json.dumps([str(uuid4()) for _ in range(1001)])
    for bad in ('["nope"]', "[123]", '{"a": 1}', "not json", too_many):
        assert "error" in evaluate(annotation_queue_id=queue_id, annotation_item_ids=bad), bad

    unchanged = traces[0]
    traces.append(("trace_files", ("copy.json", unchanged[1][1] + b"\n", "application/json")))
    both_copies = evaluate(annotation_queue_id=queue_id, annotation_item_ids=json.dumps(list(items.values())))
    assert both_copies["annotations"] == []
    traces.pop()

    traces[0] = ("trace_files", ("s.json", unchanged[1][1] + b"\n", "application/json"))
    edited = evaluate(annotation_queue_id=queue_id, annotation_item_ids=json.dumps(list(items.values())))
    assert [a["comment"] for a in edited["annotations"]] == ["other"]


async def test_unreadable_queue_labels_do_not_stop_the_evaluation():
    class Counting:
        reads = 0

        async def get_capture(self, *args):
            Counting.reads += 1

        async def list_annotations(self, *args):
            return []

    source = run_labels.LabelSource(uuid4(), [uuid4()] * 500)
    await run_labels.snapshot_labels(Counting(), source, [], [])
    assert Counting.reads == 1

    class Broken:
        async def get_capture(self, *args):
            raise RuntimeError("database gone")

    assert await run_labels.snapshot_labels(Broken(), run_labels.LabelSource(uuid4(), [uuid4()]), [], []) == []


def test_item_pages_continue_after_the_last_item(client, mgr, queue):
    for name, trace in (("a", "t1"), ("b", "t2")):
        _ingest(mgr, name, trace)
        _add(client, queue, name)
    [first] = client.get(f"{queue}/items?limit=1").json()["data"]
    after = {"after_created_at": first["createdAt"], "after_item_id": first["itemId"]}
    [second] = client.get(f"{queue}/items", params={"limit": 1, **after}).json()["data"]
    assert (first["sessionId"], second["sessionId"]) == ("a", "b")
    assert client.get(f"{queue}/items", params={"after_item_id": first["itemId"]}).status_code == 422


def test_labels_of_sessions_merged_into_one_result_are_all_kept():
    from agentevals.runner import RunResult, TraceResult
    from agentevals.storage.models import RunAnnotation

    now = datetime.now(timezone.utc)
    labels = [
        RunAnnotation(label="looks_correct", annotated_at=now, trace_id=t, session_id=s)
        for t, s in (("t1", "paused"), ("t2", "resumed"), ("t9", "not-scored"))
    ]
    result = RunResult(trace_results=[TraceResult(trace_id="t1", trace_ids=["t1", "t2"])])
    kept = run_labels.labels_of_results(labels, result)
    assert [(a.trace_id, a.session_id) for a in kept] == [("t1", "paused"), ("t1", "resumed")]


def test_a_page_date_needs_a_time_zone(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    item = _add(client, queue).json()["data"]
    params = {"after_created_at": "2026-12-30T12:00:00", "after_item_id": item["itemId"]}
    assert client.get(f"{queue}/items", params=params).status_code == 422


def test_a_stale_save_answers_409_with_the_newer_annotation(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    path = f"{queue}/items/{_add(client, queue).json()['data']['itemId']}/annotation"
    alice = client.put(path, json={"label": "looks_correct", "comment": "alice"}).json()["data"]
    bob = client.put(path, json={"label": "doesnt_look_correct", "replaces": alice["annotation"]["annotatedAt"]})
    assert bob.status_code == 200
    stale = client.put(path, json={"label": "looks_correct", "replaces": alice["annotation"]["annotatedAt"]})
    assert stale.status_code == 409
    assert stale.json()["detail"]["item"]["annotation"]["label"] == "doesnt_look_correct"
    assert client.put(path, json={"label": "looks_correct"}).status_code == 409


def test_convert_names_a_saved_session_by_its_session_name(client, mgr, queue):
    _ingest(mgr, "s", "t1")
    item_id = _add(client, queue).json()["data"]["itemId"]
    trace = client.get(f"{queue}/items/{item_id}/trace").content
    converted = client.post("/api/convert", files={"trace_files": (f"trace_{item_id}.jsonl", trace)})
    [entry] = converted.json()["data"]["traces"]
    assert entry["metadata"]["sessionName"] == "s"


def test_nonfinite_otlp_values_are_valid_in_saved_json(client, mgr, queue):
    span = chat()
    span["attributes"].append({"key": "nan", "value": {"doubleValue": "NaN"}})
    body = request([span], named("s"))
    body["resourceSpans"][0]["resource"]["attributes"].append({"key": "inf", "value": {"doubleValue": "Infinity"}})
    asyncio.run(mgr.ingest_spans(decode_json_document(body, strict=True)))
    asyncio.run(_tick(mgr))
    item = _add(client, queue).json()["data"]
    trace = client.get(f"{queue}/items/{item['itemId']}/trace").json()
    json.dumps(trace, allow_nan=False)
    assert _add(client, queue).status_code == 200


def test_rebuilt_multitrace_conversation_matches_live_turns_after_eviction(client, mgr, queue):
    from google.protobuf import json_format

    from agentevals.streaming.manager import session_facts

    _ingest(mgr, "s", "t1", inputs=[user("first")])
    _ingest(mgr, "s", "t2", inputs=[user("next")], start=3000, end=4000)
    facts = session_facts(mgr.sessions["s"])
    live, _ = mgr._view("s", facts, mgr.store.snapshot("s"))
    expected = json_format.MessageToDict(live.with_turns.upsert)
    assert len(expected["turns"]) == 2
    item = _add(client, queue).json()["data"]
    mgr.store.remove_session("s")
    assert client.get(f"{queue}/items/{item['itemId']}/session").json() == expected


async def test_late_capture_cannot_supply_summary_for_reused_trace_id(mgr):
    from agentevals.streaming.manager import session_facts

    async def ingest(prompt):
        body = request([chat(inputs=[user(prompt)])], named("s"))
        await mgr.ingest_spans(decode_json_document(body, strict=True))
        mgr.tick()

    await ingest("old prompt")
    facts = session_facts(mgr.sessions["s"])
    snapshots = mgr.store.snapshot("s")
    mgr.store.remove_session("s")
    mgr._drain()
    mgr._capture(facts, snapshots)
    await ingest("new prompt")
    captured = await mgr.capture(mgr.sessions["s"])
    assert json.loads(captured.summary)["firstUserText"] == "new prompt"


def test_listed_primary_trace_can_be_queued_when_start_times_tie(client, mgr, queue):
    first, second = sorted(("t1", "t2"), key=tid, reverse=True)
    _ingest(mgr, "s", first)
    _ingest(mgr, "s", second)
    [session] = client.get("/api/streaming/sessions").json()["data"]
    added = client.post(f"{queue}/items", json={"sessionId": "s", "primaryTraceId": session["traceId"]})
    assert added.status_code == 201
    assert added.json()["data"]["primaryTraceId"] == session["traceId"] == tid(first)
