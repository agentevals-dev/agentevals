"""One contract for both annotation repositories. Postgres runs only with AGENTEVALS_TEST_DATABASE_URL."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from agentevals.storage.models import (
    Annotation,
    AnnotationQueue,
    AnnotationQueueItem,
    Run,
    RunAnnotation,
    RunSpec,
    RunStatus,
    TraceTarget,
)
from agentevals.storage.repos import AnnotationConflict, AnnotationStorageFull
from agentevals.storage.repos.memory import MemoryAnnotationRepository

SCHEMA = "agentevals_test_annotations"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = datetime(2026, 1, 2, tzinfo=timezone.utc)


@pytest.fixture(params=["memory", "postgres"])
async def repo(request):
    if request.param == "memory":
        yield MemoryAnnotationRepository()
        return
    dsn = os.environ.get("AGENTEVALS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires AGENTEVALS_TEST_DATABASE_URL pointing at a disposable Postgres")
    import asyncpg

    from agentevals.storage.postgres.migrator import Migrator
    from agentevals.storage.repos.postgres import PostgresAnnotationRepository, PostgresRunRepository

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
    await pool.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
    await Migrator(dsn=dsn, schema=SCHEMA, lock_timeout_s=10).up()
    try:
        repo = PostgresAnnotationRepository(pool, SCHEMA)
        repo.runs = PostgresRunRepository(pool, SCHEMA)
        yield repo
    finally:
        await pool.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        await pool.close()


async def _queue(repo) -> AnnotationQueue:
    return await repo.create_queue(AnnotationQueue(queue_id=uuid4(), name="q"))


def _item(queue: AnnotationQueue, session_id: str = "s", trace_id: str | None = None) -> AnnotationQueueItem:
    return AnnotationQueueItem(
        item_id=uuid4(),
        queue_id=queue.queue_id,
        session_id=session_id,
        primary_trace_id=trace_id or f"trace-{session_id}",
        summary="{}",
    )


async def test_items_round_trip(repo):
    queue = await _queue(repo)
    item = await repo.add_item(_item(queue), b"view", b"trace")

    assert await repo.list_items(queue.queue_id, limit=50) == [item]
    assert await repo.get_session(queue.queue_id, item.item_id) == b"view"
    assert await repo.get_trace(queue.queue_id, item.item_id) == b"trace"
    assert [(q.name, q.session_ids) for q in await repo.list_queues()] == [("q", ["s"])]


async def test_same_session_id_keeps_the_first_item(repo):
    queue = await _queue(repo)
    first = await repo.add_item(_item(queue), b"view", b"one")

    assert await repo.add_item(_item(queue), b"view", b"two") == first
    assert await repo.get_trace(queue.queue_id, first.item_id) == b"one"


async def test_concurrent_adds_of_one_session_keep_one_item(repo):
    queue = await _queue(repo)
    stored = await asyncio.gather(*(repo.add_item(_item(queue), b"view", b"trace") for _ in range(4)))

    assert len({i.item_id for i in stored}) == 1
    assert await repo.list_items(queue.queue_id, limit=50) == [stored[0]]


async def test_items_are_paged_oldest_first(repo):
    queue = await _queue(repo)
    for name in ("a", "b", "c"):
        await repo.add_item(_item(queue, name), b"view", b"trace")

    first = await repo.list_items(queue.queue_id, limit=2)
    await repo.delete_item(queue.queue_id, first[0].item_id)
    rest = await repo.list_items(queue.queue_id, limit=2, after=(first[-1].created_at, first[-1].item_id))
    assert [i.session_id for i in first] == ["a", "b"]
    assert [i.session_id for i in rest] == ["c"]


async def test_a_save_must_name_the_annotation_it_replaces(repo):
    queue = await _queue(repo)
    item = await repo.add_item(_item(queue), b"view", b"trace")
    first = Annotation(label="looks_correct", annotated_at=NOW)
    await repo.annotate(queue.queue_id, item.item_id, first, None)
    last = Annotation(label="doesnt_look_correct", comment="wrong city", annotated_at=LATER)
    await repo.annotate(queue.queue_id, item.item_id, last, NOW)

    stale = Annotation(label="looks_correct", comment="outdated draft", annotated_at=LATER)
    with pytest.raises(AnnotationConflict) as conflict:
        await repo.annotate(queue.queue_id, item.item_id, stale, NOW)
    assert conflict.value.item.annotation == last
    assert [i.annotation for i in await repo.list_items(queue.queue_id, limit=50)] == [last]


async def test_delete_queue_deletes_its_items(repo):
    queue = await _queue(repo)
    item = await repo.add_item(_item(queue), b"view", b"trace")

    assert await repo.delete_queue(queue.queue_id)
    assert not await repo.delete_queue(queue.queue_id)
    assert await repo.list_items(queue.queue_id, limit=50) is None
    assert await repo.get_trace(queue.queue_id, item.item_id) is None


async def test_unknown_queue_or_wrong_queue(repo):
    queue, other = await _queue(repo), await _queue(repo)
    item = await repo.add_item(_item(queue), b"view", b"trace")
    missing = AnnotationQueue(queue_id=uuid4(), name="gone")

    assert await repo.add_item(_item(missing), b"view", b"trace") is None
    assert await repo.list_items(other.queue_id, limit=50) == []
    assert await repo.get_trace(other.queue_id, item.item_id) is None
    annotation = Annotation(label="looks_correct", annotated_at=NOW)
    assert await repo.annotate(other.queue_id, item.item_id, annotation, None) is None
    assert not await repo.delete_item(other.queue_id, item.item_id)
    assert await repo.delete_item(queue.queue_id, item.item_id)


async def test_memory_refuses_items_over_its_budget():
    repo = MemoryAnnotationRepository(max_bytes=10)
    queue = await _queue(repo)
    await repo.add_item(_item(queue), b"12", b"3456")
    with pytest.raises(AnnotationStorageFull):
        await repo.add_item(_item(queue, "s2"), b"12345", b"")


async def test_memory_counts_comments_in_its_budget():
    repo = MemoryAnnotationRepository(max_bytes=20)
    queue = await _queue(repo)
    item = await repo.add_item(_item(queue), b"12", b"3456")
    short = Annotation(label="looks_correct", comment="ok", annotated_at=NOW)
    await repo.annotate(queue.queue_id, item.item_id, short, None)
    with pytest.raises(AnnotationStorageFull):
        await repo.annotate(queue.queue_id, item.item_id, short.model_copy(update={"comment": "x" * 20}), NOW)
    with pytest.raises(AnnotationStorageFull):
        await repo.annotate(queue.queue_id, item.item_id, short.model_copy(update={"comment": "😀" * 4}), NOW)


async def _run(repo):
    run = Run(
        run_id=uuid4(),
        status=RunStatus.QUEUED,
        spec=RunSpec(approach="trace_replay", target=TraceTarget(kind="uploaded"), eval_config={}),
    )
    if hasattr(repo, "runs"):
        await repo.runs.create(run)
    return run.run_id


async def test_a_run_keeps_the_annotations_read_from_its_queue(repo):
    queue = await _queue(repo)
    items = {}
    for session_id, trace_id in (("kept", "t1"), ("other", "t9"), ("unlabelled", "t3")):
        items[session_id] = await repo.add_item(_item(queue, session_id, trace_id), b"v", b"t")
    for session_id in ("kept", "other"):
        await repo.annotate(
            queue.queue_id,
            items[session_id].item_id,
            Annotation(label="doesnt_look_correct", comment="no", annotated_at=NOW),
            None,
        )
    read = await repo.list_annotations(queue.queue_id)
    assert [(a.trace_id, a.session_id) for a in read] == [("t1", "kept"), ("t9", "other")]
    assert (await repo.list_queues())[0].primary_trace_ids == ["t1", "t9", "t3"]
    only = await repo.list_annotations(queue.queue_id, [items["other"].item_id, items["unlabelled"].item_id])
    assert [a.trace_id for a in only] == ["t9"]
    assert await repo.list_annotations(queue.queue_id, []) == []

    run_id = await _run(repo)
    await repo.delete_queue(queue.queue_id)
    assert await repo.add_run_annotations(run_id, read[:1]) == 1
    assert await repo.add_run_annotations(run_id, read) == 1
    saved = await repo.list_run_annotations(run_id)
    assert [(a.trace_id, a.session_id, a.label, a.comment, a.annotated_at) for a in saved] == [
        ("t1", "kept", "doesnt_look_correct", "no", NOW),
        ("t9", "other", "doesnt_look_correct", "no", NOW),
    ]
    assert await repo.list_annotations(queue.queue_id) == []
    assert await repo.add_run_annotations(run_id, []) == 0


async def test_one_trace_is_queued_once(repo):
    queue = await _queue(repo)
    first = await repo.add_item(_item(queue, "s", "t1"), b"v", b"t")
    renamed = await repo.add_item(_item(queue, "renamed", "t1"), b"v2", b"t2")
    assert renamed.item_id == first.item_id
    assert [i.session_id for i in await repo.list_items(queue.queue_id, limit=10)] == ["s"]


async def test_a_run_result_can_hold_labels_of_several_sessions(repo):
    run_id = await _run(repo)
    labels = [
        RunAnnotation(label="looks_correct", annotated_at=NOW, trace_id="t1", session_id=s) for s in ("a", "b", "a")
    ]
    assert await repo.add_run_annotations(run_id, labels) == 2
    assert [(a.trace_id, a.session_id) for a in await repo.list_run_annotations(run_id)] == [("t1", "a"), ("t1", "b")]
