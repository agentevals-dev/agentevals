"""One contract for both annotation repositories. Postgres runs only with AGENTEVALS_TEST_DATABASE_URL."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from agentevals.api import run_labels
from agentevals.storage import captures
from agentevals.storage.captures import SessionCapture, session_digest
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
from agentevals.storage.repos import AnnotationConflict, AnnotationStorageFull, CaptureConflict
from agentevals.storage.repos.memory import MemoryAnnotationRepository

SCHEMA = "agentevals_test_annotations"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = datetime(2026, 1, 2, tzinfo=timezone.utc)


@pytest.fixture(params=["memory", "postgres"])
async def repo(request):
    if request.param == "memory":
        yield MemoryAnnotationRepository()
        return
    async with _postgres() as pg:
        yield pg


@asynccontextmanager
async def _postgres():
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


def _document(name: str = "one") -> bytes:
    record = {"name": name}
    return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [record]}]}]}).encode()


async def _add(repo, item: AnnotationQueueItem, document: bytes):
    capture = SessionCapture(item.session_id, item.primary_trace_id, item.summary, document)
    return await repo.add_item(item, capture)


async def test_items_round_trip(repo):
    queue = await _queue(repo)
    item = await _add(repo, _item(queue), _document())

    expected = session_digest(item.session_id, item.primary_trace_id, item.summary, _document())
    assert await repo.queue_captures({item.primary_trace_id}) == [(item.primary_trace_id, queue.queue_id, expected)]
    assert await repo.queue_captures({"other"}) == []
    assert await repo.list_items(queue.queue_id, limit=50) == [item]
    assert await repo.get_capture(queue.queue_id, item.item_id) == ("{}", _document())
    assert [(q.name, q.session_ids) for q in await repo.list_queues()] == [("q", ["s"])]


async def test_live_capture_reuses_the_digest_and_matches_a_retry(repo, monkeypatch):
    queue = await _queue(repo)
    item = _item(queue)
    document = _document("hello 界")
    capture = SessionCapture(item.session_id, item.primary_trace_id, item.summary, document)
    expected = session_digest(item.session_id, item.primary_trace_id, item.summary, document)
    with monkeypatch.context() as patch:
        patch.delattr(captures, "session_digest")
        stored = await repo.add_item(item, capture)
    assert await repo.queue_captures({item.primary_trace_id}) == [(item.primary_trace_id, queue.queue_id, expected)]
    assert await _add(repo, _item(queue), document) == stored
    assert await repo.get_capture(queue.queue_id, item.item_id) == (item.summary, document)
    await repo.annotate(queue.queue_id, item.item_id, Annotation(label="looks_correct", annotated_at=NOW), None)
    [(_, digest)] = await repo.snapshot_annotations(queue.queue_id, {item.item_id})
    assert digest == hashlib.sha256(document).digest()
    with pytest.raises(ValueError, match="does not match"):
        await repo.add_item(item.model_copy(update={"summary": '{"evalSetId":"other"}'}), capture)


async def test_same_session_id_keeps_the_first_item(repo):
    queue = await _queue(repo)
    first = await _add(repo, _item(queue), _document())

    with pytest.raises(CaptureConflict):
        await _add(repo, _item(queue), _document("two"))
    assert await repo.get_capture(queue.queue_id, first.item_id) == ("{}", _document())


async def test_concurrent_adds_of_one_session_keep_one_item(repo):
    queue = await _queue(repo)
    stored = await asyncio.gather(*(_add(repo, _item(queue), _document()) for _ in range(4)))

    assert len({i.item_id for i in stored}) == 1
    assert await repo.list_items(queue.queue_id, limit=50) == [stored[0]]


async def test_items_are_paged_oldest_first(repo):
    queue = await _queue(repo)
    for name in ("a", "b", "c"):
        await _add(repo, _item(queue, name), _document())

    first = await repo.list_items(queue.queue_id, limit=2)
    await repo.delete_item(queue.queue_id, first[0].item_id)
    rest = await repo.list_items(queue.queue_id, limit=2, after=(first[-1].created_at, first[-1].item_id))
    assert [i.session_id for i in first] == ["a", "b"]
    assert [i.session_id for i in rest] == ["c"]


async def test_a_save_must_name_the_annotation_it_replaces(repo):
    queue = await _queue(repo)
    item = await _add(repo, _item(queue), _document())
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
    item = await _add(repo, _item(queue), _document())

    assert await repo.delete_queue(queue.queue_id)
    assert not await repo.delete_queue(queue.queue_id)
    assert await repo.list_items(queue.queue_id, limit=50) is None
    assert await repo.get_capture(queue.queue_id, item.item_id) is None


async def test_unknown_queue_or_wrong_queue(repo):
    queue, other = await _queue(repo), await _queue(repo)
    item = await _add(repo, _item(queue), _document())
    missing = AnnotationQueue(queue_id=uuid4(), name="gone")

    assert await _add(repo, _item(missing), _document()) is None
    assert await repo.list_items(other.queue_id, limit=50) == []
    assert await repo.get_capture(other.queue_id, item.item_id) is None
    annotation = Annotation(label="looks_correct", annotated_at=NOW)
    assert await repo.annotate(other.queue_id, item.item_id, annotation, None) is None
    assert not await repo.delete_item(other.queue_id, item.item_id)
    assert await repo.delete_item(queue.queue_id, item.item_id)


async def test_memory_refuses_items_over_its_budget():
    repo = MemoryAnnotationRepository(max_bytes=len(gzip.compress(_document())) + hashlib.sha256().digest_size + 2)
    queue = await _queue(repo)
    await _add(repo, _item(queue), _document())
    with pytest.raises(AnnotationStorageFull):
        await _add(repo, _item(queue, "s2"), _document("two"))


async def test_memory_charges_the_digest_once_per_shared_capture(monkeypatch):
    document = _document()
    size = len(gzip.compress(document)) + hashlib.sha256().digest_size
    repo = MemoryAnnotationRepository(max_bytes=size + 2 * len(b"{}"))
    first, second, third = [await _queue(repo) for _ in range(3)]
    saved = await _add(repo, _item(first), document)
    monkeypatch.delattr(gzip, "compress")
    assert await _add(repo, _item(first), document) == saved
    await _add(repo, _item(second), document)
    with pytest.raises(AnnotationStorageFull):
        await _add(repo, _item(third), document)
    await repo.delete_queue(first.queue_id)
    await _add(repo, _item(third), document)


async def test_memory_counts_comments_in_its_budget():
    repo = MemoryAnnotationRepository(max_bytes=len(gzip.compress(_document())) + hashlib.sha256().digest_size + 10)
    queue = await _queue(repo)
    item = await _add(repo, _item(queue), _document())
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
        items[session_id] = await _add(repo, _item(queue, session_id, trace_id), _document(session_id))
    for session_id in ("kept", "other"):
        await repo.annotate(
            queue.queue_id,
            items[session_id].item_id,
            Annotation(label="doesnt_look_correct", comment="no", annotated_at=NOW),
            None,
        )
    ids = {item.item_id for item in items.values()}
    labels = await repo.snapshot_annotations(queue.queue_id, ids)
    assert [digest for _, digest in labels] == [hashlib.sha256(_document(name)).digest() for name in ("kept", "other")]
    read = [label for label, _ in labels]
    assert [(a.trace_id, a.session_id) for a in read] == [("t1", "kept"), ("t9", "other")]
    assert (await repo.list_queues())[0].primary_trace_ids == ["t1", "t9", "t3"]
    only = await repo.snapshot_annotations(queue.queue_id, {items["other"].item_id, items["unlabelled"].item_id})
    assert only == labels[1:]
    assert await repo.snapshot_annotations(queue.queue_id, set()) == []
    assert await repo.snapshot_annotations((await _queue(repo)).queue_id, ids) == []

    run_id = await _run(repo)
    await repo.delete_queue(queue.queue_id)
    assert await repo.add_run_annotations(run_id, read[:1]) == 1
    assert await repo.add_run_annotations(run_id, read) == 1
    saved = await repo.list_run_annotations(run_id)
    assert [(a.trace_id, a.session_id, a.label, a.comment, a.annotated_at) for a in saved] == [
        ("t1", "kept", "doesnt_look_correct", "no", NOW),
        ("t9", "other", "doesnt_look_correct", "no", NOW),
    ]
    assert await repo.snapshot_annotations(queue.queue_id, ids) == []
    assert await repo.add_run_annotations(run_id, []) == 0


async def test_deleting_the_queue_during_upload_verification_keeps_all_labels(repo, tmp_path, monkeypatch):
    queue = await _queue(repo)
    ids, paths = [], []
    for session in ("a", "b"):
        document = _document(session)
        item = await _add(repo, _item(queue, session), document)
        await repo.annotate(queue.queue_id, item.item_id, Annotation(label="looks_correct", annotated_at=NOW), None)
        path = tmp_path / session
        path.write_bytes(document)
        ids.append(item.item_id)
        paths.append(str(path))

    loop = asyncio.get_running_loop()
    digest = run_labels._file_digest

    def delete_before_hashing(path):
        if path == paths[0]:
            asyncio.run_coroutine_threadsafe(repo.delete_queue(queue.queue_id), loop).result(timeout=5)
        return digest(path)

    monkeypatch.setattr(run_labels, "_file_digest", delete_before_hashing)
    labels, warning = await run_labels.snapshot_labels(repo, run_labels.LabelSource(queue.queue_id, ids), paths, [])
    assert await repo.list_queues() == []
    assert warning is None
    assert [label.session_id for label in labels] == ["a", "b"]


async def test_one_trace_is_queued_once(repo):
    queue = await _queue(repo)
    await _add(repo, _item(queue, "s", "t1"), _document())
    with pytest.raises(CaptureConflict):
        await _add(repo, _item(queue, "renamed", "t1"), _document())
    assert [i.session_id for i in await repo.list_items(queue.queue_id, limit=10)] == ["s"]


async def test_a_run_result_can_hold_labels_of_several_sessions(repo):
    run_id = await _run(repo)
    labels = [
        RunAnnotation(label="looks_correct", annotated_at=NOW, trace_id="t1", session_id=s) for s in ("a", "b", "a")
    ]
    assert await repo.add_run_annotations(run_id, labels) == 2
    assert [(a.trace_id, a.session_id) for a in await repo.list_run_annotations(run_id)] == [("t1", "a"), ("t1", "b")]


async def test_shared_capture_lives_until_last_reference(repo):
    a, b, c = [await _queue(repo) for _ in range(3)]
    left, right = await asyncio.gather(*(_add(repo, _item(q), _document()) for q in (a, b)))
    changed = await _add(repo, _item(c), _document("changed"))
    assert left.item_id != right.item_id
    if isinstance(repo, MemoryAnnotationRepository):
        assert len(repo._captures) == 2
    else:
        assert await repo._pool.fetchval(f"SELECT count(*) FROM {SCHEMA}.session_capture") == 2
        assert await repo._pool.fetchval(f"SELECT count(*) FROM {SCHEMA}.session_event") == 0
        assert await repo._pool.fetchval(f"SELECT count(*) FROM {SCHEMA}.session") == 0
        rows = await repo._pool.fetch(f"""
            SELECT item_id, capture_id FROM {SCHEMA}.annotation_queue_item
            JOIN {SCHEMA}.session_capture USING (capture_id)
        """)
        versions = {row["item_id"]: row["capture_id"] for row in rows}
        assert versions[left.item_id] == versions[right.item_id] != versions[changed.item_id]
    await repo.delete_queue(a.queue_id)
    assert await repo.get_capture(b.queue_id, right.item_id) == ("{}", _document())
    await repo.delete_item(b.queue_id, right.item_id)
    assert await repo.get_capture(c.queue_id, changed.item_id) == ("{}", _document("changed"))
    await repo.delete_queue(c.queue_id)
    if isinstance(repo, MemoryAnnotationRepository):
        assert not repo._captures
        assert repo._held == 0
    else:
        assert await repo._pool.fetchval(f"SELECT count(*) FROM {SCHEMA}.session_capture") == 0
        assert await repo._pool.fetchval(f"SELECT count(*) FROM {SCHEMA}.session_event") == 0


async def test_capture_retains_order_resources_scopes_and_log_only_groups(repo):
    queue = await _queue(repo)
    doc = {
        "resourceSpans": [
            {
                "resource": {"name": "a"},
                "scopeSpans": [{"scope": {"name": "a"}, "spans": [{"name": "z", "doubleValue": 1e23}, {"name": "a"}]}],
            },
            {"resource": {"name": "b"}, "scopeSpans": [{"spans": []}, {"spans": [{"name": "c"}]}]},
        ],
        "resourceLogs": [{"scopeLogs": [{"logRecords": [{"body": "a\x00b"}, {"body": "after"}]}]}],
    }
    item = await _add(repo, _item(queue), json.dumps(doc).encode())
    _, stored = await repo.get_capture(queue.queue_id, item.item_id)
    assert stored == json.dumps(doc).encode()


async def test_concurrent_last_removals_and_new_membership(repo):
    a, b, c = [await _queue(repo) for _ in range(3)]
    first = await _add(repo, _item(a), _document())
    await _add(repo, _item(b), _document())
    _, _, kept = await asyncio.gather(
        repo.delete_item(a.queue_id, first.item_id),
        repo.delete_queue(b.queue_id),
        _add(repo, _item(c), _document()),
    )
    assert await repo.get_capture(c.queue_id, kept.item_id) == ("{}", _document())
    await repo.delete_queue(c.queue_id)
    if isinstance(repo, MemoryAnnotationRepository):
        assert repo._held == 0
    else:
        assert await repo._pool.fetchval(f"SELECT count(*) FROM {SCHEMA}.session_capture") == 0


@pytest.fixture
async def postgres():
    async with _postgres() as repo:
        yield repo


async def test_queue_list_keeps_empty_queues_and_pairs_tied_items(repo):
    queue = await repo.create_queue(AnnotationQueue(queue_id=UUID(int=2), name="full", created_at=NOW))
    empty = await repo.create_queue(AnnotationQueue(queue_id=UUID(int=1), name="empty", created_at=NOW))
    items = [_item(queue, "a", "z"), _item(queue, "b", "y")]
    items.sort(key=lambda item: item.item_id)
    for item in reversed(items):
        item.created_at = NOW
        await _add(repo, item, _document(item.session_id))
        await repo.annotate(queue.queue_id, item.item_id, Annotation(label="looks_correct", annotated_at=NOW), None)
    first, listing = await repo.list_queues()
    assert first == empty
    assert listing.queue_id == queue.queue_id
    assert list(zip(listing.session_ids, listing.primary_trace_ids, strict=True)) == [
        (item.session_id, item.primary_trace_id) for item in items
    ]
    labels = await repo.snapshot_annotations(queue.queue_id, {item.item_id for item in items})
    assert [label.session_id for label, _ in labels] == listing.session_ids


async def test_snapshot_uses_the_saved_export_digest(repo, monkeypatch):
    queue = await _queue(repo)
    compact = json.dumps(json.loads(_document()), separators=(",", ":")).encode()
    item = await _add(repo, _item(queue), compact)
    await repo.annotate(queue.queue_id, item.item_id, Annotation(label="looks_correct", annotated_at=NOW), None)
    _, exported = await repo.get_capture(queue.queue_id, item.item_id)
    assert exported == compact
    with monkeypatch.context() as patch:
        patch.delattr(repo.__class__, "get_capture")
        patch.delattr(gzip, "decompress")
        labels = await repo.snapshot_annotations(queue.queue_id, {item.item_id})
    assert labels[0][1] == hashlib.sha256(exported).digest()


async def test_annotation_sql_can_be_replayed_with_existing_items(postgres):
    from agentevals.storage.postgres.migrator import _apply_schema, discover_migrations

    queue = await _queue(postgres)
    item = await _add(postgres, _item(queue), _document())
    migration = next(m for m in discover_migrations() if m.version == 3)
    await postgres._pool.execute(_apply_schema(migration.up_sql, SCHEMA))
    assert await postgres.list_items(queue.queue_id, limit=1) == [item]
    assert await postgres.get_capture(queue.queue_id, item.item_id) == (item.summary, _document())


async def test_retained_session_requires_a_document_digest(postgres):
    import asyncpg

    queue = await _queue(postgres)
    await _add(postgres, _item(queue), _document())
    with pytest.raises(asyncpg.NotNullViolationError) as exc:
        await postgres._pool.execute(f"UPDATE {SCHEMA}.session_capture SET document_digest = NULL")
    assert exc.value.column_name == "document_digest"


async def test_downgrade_refuses_new_queue_without_marking_schema_dirty(postgres):
    repo = postgres
    import asyncpg

    from agentevals.storage.postgres.migrator import Migrator

    migrator = Migrator(dsn=os.environ["AGENTEVALS_TEST_DATABASE_URL"], schema=SCHEMA, lock_timeout_s=10)
    async with repo._pool.acquire() as conn, conn.transaction():
        await conn.execute(f"INSERT INTO {SCHEMA}.annotation_queue(queue_id,name) VALUES(gen_random_uuid(),'keep')")
        rollback = asyncio.create_task(migrator.down(steps=1))
        async with asyncio.timeout(5):
            # PostgreSQL lock waits are observable only through the server.
            while not rollback.done():
                if await conn.fetchval(f"""SELECT EXISTS(SELECT 1 FROM pg_locks
                WHERE relation='{SCHEMA}.annotation_queue'::regclass AND NOT granted)"""):
                    break
                await asyncio.sleep(0.01)
    with pytest.raises(asyncpg.PostgresError, match="Cannot downgrade"):
        await rollback
    assert [q.name for q in await repo.list_queues()] == ["keep"]
    assert not (await migrator.status()).dirty
    assert await migrator.up() == []


async def test_live_updates_cannot_replace_a_retained_session(postgres):
    from agentevals.storage.repos.postgres import PostgresSessionRepository
    from agentevals.streaming.session import TraceSession

    sessions = PostgresSessionRepository(postgres._pool, SCHEMA)
    await sessions.upsert(TraceSession(session_id="demo", trace_id="before", eval_set_id=None))
    queue = await _queue(postgres)
    item = await _add(postgres, _item(queue, "demo"), _document())
    await sessions.upsert(TraceSession(session_id="demo", trace_id="after", eval_set_id=None))
    assert (await sessions.get("demo")).trace_id == "after"
    assert [s.trace_id for s in await sessions.list_all()] == ["after"]
    await sessions.delete("demo")
    assert await sessions.get("demo") is None
    assert await postgres.get_capture(queue.queue_id, item.item_id) == ("{}", _document())


async def test_add_item_rejects_an_initial_annotation(repo):
    queue = await _queue(repo)
    item = _item(queue)
    item.annotation = Annotation(label="looks_correct", annotated_at=NOW)
    with pytest.raises(ValueError, match="unannotated"):
        await _add(repo, item, _document())
    assert await repo.list_items(queue.queue_id, limit=1) == []
