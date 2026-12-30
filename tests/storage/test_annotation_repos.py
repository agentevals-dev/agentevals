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
    RunSpec,
    RunStatus,
    TraceTarget,
)
from agentevals.storage.repos import AnnotationStorageFull
from agentevals.storage.repos.memory import MemoryAnnotationRepository

SCHEMA = "agentevals_test_annotations"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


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


def _item(queue: AnnotationQueue, session_id: str = "s") -> AnnotationQueueItem:
    return AnnotationQueueItem(item_id=uuid4(), queue_id=queue.queue_id, session_id=session_id, summary="{}")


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

    pages = [await repo.list_items(queue.queue_id, limit=2, offset=offset) for offset in (0, 2, 4)]
    assert [[i.session_id for i in page] for page in pages] == [["a", "b"], ["c"], []]


async def test_last_annotation_wins(repo):
    queue = await _queue(repo)
    item = await repo.add_item(_item(queue), b"view", b"trace")
    await repo.annotate(queue.queue_id, item.item_id, Annotation(label="looks_correct", annotated_at=NOW))
    last = Annotation(label="doesnt_look_correct", comment="wrong city", annotated_at=NOW)
    await repo.annotate(queue.queue_id, item.item_id, last)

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
    assert await repo.annotate(other.queue_id, item.item_id, annotation) is None
    assert not await repo.delete_item(other.queue_id, item.item_id)
    assert await repo.delete_item(queue.queue_id, item.item_id)


async def test_memory_refuses_items_over_its_budget():
    repo = MemoryAnnotationRepository(max_bytes=10)
    queue = await _queue(repo)
    await repo.add_item(_item(queue), b"12", b"3456")
    with pytest.raises(AnnotationStorageFull):
        await repo.add_item(_item(queue, "s2"), b"12345", b"")


async def _run(repo):
    run = Run(
        run_id=uuid4(),
        status=RunStatus.QUEUED,
        spec=RunSpec(approach="trace_replay", target=TraceTarget(kind="uploaded"), eval_config={}),
    )
    if hasattr(repo, "runs"):
        await repo.runs.create(run)
    return run.run_id


async def test_copy_to_run_keeps_annotations_of_evaluated_sessions(repo):
    queue = await _queue(repo)
    items = {}
    for session_id, trace_ids in (("kept", ["t1", "t2"]), ("not-scored", ["t9"]), ("unlabelled", ["t3"])):
        item = _item(queue, session_id).model_copy(
            update={"summary": f'{{"traceIds": {trace_ids!r}}}'.replace("'", '"')}
        )
        items[session_id] = await repo.add_item(item, b"v", b"t")
    for session_id in ("kept", "not-scored"):
        await repo.annotate(
            queue.queue_id,
            items[session_id].item_id,
            Annotation(label="doesnt_look_correct", comment="no", annotated_at=NOW),
        )
    run_id = await _run(repo)

    assert await repo.copy_to_run(run_id, queue.queue_id, ["t1", "t3", "missing"]) == 1
    saved = await repo.list_run_annotations(run_id)
    assert [(a.trace_id, a.session_id, a.label, a.comment, a.annotated_at) for a in saved] == [
        ("t1", "kept", "doesnt_look_correct", "no", NOW)
    ]

    await repo.delete_queue(queue.queue_id)
    assert await repo.list_run_annotations(run_id) == saved
    assert await repo.copy_to_run(run_id, uuid4(), ["t1"]) == 0
