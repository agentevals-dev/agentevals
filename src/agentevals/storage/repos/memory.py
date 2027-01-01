"""In-process dict-backed implementations of the repository protocols.

Used as the default for OSS so ``agentevals run trace.json`` and ``helm
install agentevals`` keep working with no external dependencies. Behavior
matches the pre-existing :class:`StreamingTraceManager.sessions` dict that
this code replaces.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from uuid import UUID

from ..captures import SessionCapture
from ..models import Annotation, AnnotationQueue, AnnotationQueueItem, Result, Run, RunAnnotation, RunStatus
from . import AnnotationConflict, AnnotationStorageFull, CaptureConflict, Repos

if TYPE_CHECKING:
    from ...streaming.session import TraceSession


class MemorySessionRepository:
    def __init__(self) -> None:
        self._sessions: dict[str, TraceSession] = {}
        self._lock = asyncio.Lock()

    async def get(self, session_id: str) -> TraceSession | None:
        async with self._lock:
            return self._sessions.get(session_id)

    async def upsert(self, session: TraceSession) -> None:
        async with self._lock:
            self._sessions[session.session_id] = session

    async def delete(self, session_id: str) -> None:
        async with self._lock:
            self._sessions.pop(session_id, None)

    async def list_all(self) -> list[TraceSession]:
        async with self._lock:
            return list(self._sessions.values())

    async def find_by_trace_id(self, trace_id: str) -> TraceSession | None:
        async with self._lock:
            for session in self._sessions.values():
                if trace_id in session.trace_ids:
                    return session
            return None


class MemoryRunRepository:
    def __init__(self) -> None:
        self._runs: dict[UUID, Run] = {}
        self._lock = asyncio.Lock()

    async def create(self, run: Run) -> Run:
        async with self._lock:
            existing = self._runs.get(run.run_id)
            if existing is not None:
                return existing
            self._runs[run.run_id] = run
            return run

    async def get(self, run_id: UUID) -> Run | None:
        async with self._lock:
            return self._runs.get(run_id)

    async def list(
        self,
        *,
        status: list[RunStatus] | None = None,
        limit: int = 100,
        before: datetime | None = None,
    ) -> list[Run]:
        async with self._lock:
            runs = list(self._runs.values())
        runs.sort(key=lambda r: r.created_at, reverse=True)
        if status:
            runs = [r for r in runs if r.status in status]
        if before:
            runs = [r for r in runs if r.created_at < before]
        return runs[:limit]

    async def claim_next(self, *, worker_id: str, lease: timedelta, max_attempts: int) -> Run | None:
        now = datetime.now(timezone.utc)
        async with self._lock:
            candidates = [r for r in self._runs.values() if r.status == RunStatus.QUEUED and r.attempt < max_attempts]
            candidates.sort(key=lambda r: r.created_at)
            if not candidates:
                return None
            run = candidates[0]
            run.status = RunStatus.RUNNING
            run.worker_id = worker_id
            run.attempt += 1
            run.started_at = run.started_at or now
            return run

    async def heartbeat(self, run_id: UUID, worker_id: str, lease: timedelta) -> bool:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.worker_id != worker_id:
                return False
            return not run.cancel_requested

    async def update_status(
        self,
        run_id: UUID,
        status: RunStatus,
        *,
        error: str | None = None,
        summary: dict | None = None,
    ) -> None:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return
            run.status = status
            if error is not None:
                run.error = error
            if summary is not None:
                run.summary = summary
            if status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
                run.finished_at = datetime.now(timezone.utc)

    async def cancel(self, run_id: UUID) -> bool:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
                return False
            run.cancel_requested = True
            if run.status == RunStatus.QUEUED:
                run.status = RunStatus.CANCELLED
                run.finished_at = datetime.now(timezone.utc)
            return True


class MemoryResultRepository:
    def __init__(self) -> None:
        self._results: dict[str, Result] = {}
        self._by_run: dict[UUID, list[str]] = {}
        self._lock = asyncio.Lock()

    async def upsert_many(self, run_id: UUID, results: list[Result]) -> None:
        async with self._lock:
            for r in results:
                self._results[r.result_id] = r
                ids = self._by_run.setdefault(run_id, [])
                if r.result_id not in ids:
                    ids.append(r.result_id)

    async def list_by_run(self, run_id: UUID) -> list[Result]:
        async with self._lock:
            ids = self._by_run.get(run_id, [])
            return [self._results[i] for i in ids if i in self._results]

    async def delete_by_run(self, run_id: UUID) -> None:
        async with self._lock:
            for rid in self._by_run.pop(run_id, []):
                self._results.pop(rid, None)


MAX_ANNOTATION_BYTES = 256 * 1024 * 1024


@dataclass
class _Retained:
    document_gzip: bytes
    document_digest: bytes
    references: int = 0

    @property
    def size(self) -> int:
        return len(self.document_gzip) + len(self.document_digest)


def _retain(document: bytes) -> _Retained:
    return _Retained(gzip.compress(document), hashlib.sha256(document).digest())


class MemoryAnnotationRepository:
    """Holds at most ``max_bytes`` of session copies."""

    def __init__(self, max_bytes: int = MAX_ANNOTATION_BYTES) -> None:
        self._max_bytes = max_bytes
        self._queues: dict[UUID, AnnotationQueue] = {}
        self._items: dict[UUID, dict[UUID, tuple[AnnotationQueueItem, bytes]]] = {}
        self._captures: dict[bytes, _Retained] = {}
        self._runs: dict[UUID, list[RunAnnotation]] = {}
        self._lock = asyncio.Lock()
        # Count each shared capture once, plus the summary and comment on each item.
        self._held = 0

    async def create_queue(self, queue: AnnotationQueue) -> AnnotationQueue:
        async with self._lock:
            self._queues[queue.queue_id] = queue
            self._items[queue.queue_id] = {}
            return queue

    async def list_queues(self) -> list[AnnotationQueue]:
        async with self._lock:
            queues = []
            for queue in sorted(self._queues.values(), key=lambda q: (q.created_at, q.queue_id)):
                items = self._ordered_items(queue.queue_id)
                queues.append(
                    queue.model_copy(
                        update={
                            "session_ids": [item.session_id for item in items],
                            "primary_trace_ids": [item.primary_trace_id for item in items],
                        }
                    )
                )
            return queues

    def _ordered_items(self, queue_id: UUID) -> list[AnnotationQueueItem]:
        items = (item for item, _ in self._items[queue_id].values())
        return sorted(items, key=lambda item: (item.created_at, item.item_id))

    async def queue_captures(self, trace_ids: set[str]) -> list[tuple[str, UUID, bytes]]:
        async with self._lock:
            return [
                (item.primary_trace_id, item.queue_id, key)
                for items in self._items.values()
                for item, key in items.values()
                if item.primary_trace_id in trace_ids
            ]

    async def delete_queue(self, queue_id: UUID) -> bool:
        async with self._lock:
            for entry in self._items.pop(queue_id, {}).values():
                self._release(*entry)
            return self._queues.pop(queue_id, None) is not None

    def _release(self, item: AnnotationQueueItem, key: bytes) -> None:
        capture = self._captures[key]
        self._held -= _size(item)
        capture.references -= 1
        if not capture.references:
            self._held -= capture.size
            del self._captures[key]

    async def add_item(self, item: AnnotationQueueItem, capture: SessionCapture) -> AnnotationQueueItem | None:
        capture.validate_item(item)
        key = capture.digest
        async with self._lock:
            retained = self._captures.get(key)
        if retained is None:
            retained = await asyncio.to_thread(_retain, capture.document)
        async with self._lock:
            items = self._items.get(item.queue_id)
            if items is None:
                return None
            for existing, existing_key in items.values():
                if existing.session_id == item.session_id or existing.primary_trace_id == item.primary_trace_id:
                    if existing_key != key:
                        raise CaptureConflict
                    return existing
            growth = _size(item) + (0 if key in self._captures else retained.size)
            if self._held + growth > self._max_bytes:
                raise AnnotationStorageFull("annotation memory is full, delete a queue or configure Postgres")
            self._captures.setdefault(key, retained).references += 1
            items[item.item_id] = (item, key)
            self._held += growth
            return item

    async def list_items(
        self, queue_id: UUID, *, limit: int, after: tuple[datetime, UUID] | None = None
    ) -> list[AnnotationQueueItem] | None:
        async with self._lock:
            if queue_id not in self._items:
                return None
            ordered = self._ordered_items(queue_id)
            return [i for i in ordered if after is None or (i.created_at, i.item_id) > after][:limit]

    async def get_capture(self, queue_id: UUID, item_id: UUID) -> tuple[str, bytes] | None:
        async with self._lock:
            entry = self._items.get(queue_id, {}).get(item_id)
            if entry is None:
                return None
            item, key = entry
            compressed = self._captures[key].document_gzip
        return item.summary, await asyncio.to_thread(gzip.decompress, compressed)

    async def annotate(
        self, queue_id: UUID, item_id: UUID, annotation: Annotation, replaces: datetime | None
    ) -> AnnotationQueueItem | None:
        async with self._lock:
            entry = self._items.get(queue_id, {}).get(item_id)
            if entry is None:
                return None
            if (entry[0].annotation.annotated_at if entry[0].annotation else None) != replaces:
                raise AnnotationConflict(entry[0])
            item = entry[0].model_copy(update={"annotation": annotation})
            growth = _size(item) - _size(entry[0])
            if self._held + growth > self._max_bytes:
                raise AnnotationStorageFull("annotation memory is full, delete a queue or configure Postgres")
            self._held += growth
            self._items[queue_id][item_id] = (item, entry[1])
            return item

    async def delete_item(self, queue_id: UUID, item_id: UUID) -> bool:
        async with self._lock:
            entry = self._items.get(queue_id, {}).pop(item_id, None)
            if entry is not None:
                self._release(*entry)
            return entry is not None

    async def snapshot_annotations(self, queue_id: UUID, item_ids: set[UUID]) -> list[tuple[RunAnnotation, bytes]]:
        async with self._lock:
            selected = [
                (item, self._captures[key].document_digest)
                for item, key in self._items.get(queue_id, {}).values()
                if item.annotation and item.item_id in item_ids
            ]
        return [
            (
                RunAnnotation(
                    **item.annotation.model_dump(), trace_id=item.primary_trace_id, session_id=item.session_id
                ),
                digest,
            )
            for item, digest in sorted(selected, key=lambda pair: (pair[0].created_at, pair[0].item_id))
        ]

    async def add_run_annotations(self, run_id: UUID, annotations: list[RunAnnotation]) -> int:
        async with self._lock:
            saved = self._runs.setdefault(run_id, [])
            held = {(a.trace_id, a.session_id) for a in saved}
            before = len(saved)
            for a in annotations:
                if (a.trace_id, a.session_id) not in held:
                    held.add((a.trace_id, a.session_id))
                    saved.append(a)
            return len(saved) - before

    async def list_run_annotations(self, run_id: UUID) -> list[RunAnnotation]:
        async with self._lock:
            return sorted(self._runs.get(run_id, []), key=lambda a: (a.trace_id, a.session_id))


def _size(item: AnnotationQueueItem) -> int:
    comment = item.annotation.comment if item.annotation else ""
    return len(item.summary.encode()) + len(comment.encode())


class MemoryRepos(Repos):
    @classmethod
    def create(cls) -> "MemoryRepos":
        return cls(
            sessions=MemorySessionRepository(),
            runs=MemoryRunRepository(),
            results=MemoryResultRepository(),
            annotations=MemoryAnnotationRepository(),
            backend="memory",
        )


__all__ = [
    "MemoryAnnotationRepository",
    "MemoryRepos",
    "MemoryResultRepository",
    "MemoryRunRepository",
    "MemorySessionRepository",
]
