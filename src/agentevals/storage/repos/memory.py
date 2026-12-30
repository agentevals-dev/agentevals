"""In-process dict-backed implementations of the repository protocols.

Used as the default for OSS so ``agentevals run trace.json`` and ``helm
install agentevals`` keep working with no external dependencies. Behavior
matches the pre-existing :class:`StreamingTraceManager.sessions` dict that
this code replaces.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from uuid import UUID

from ..models import Annotation, AnnotationQueue, AnnotationQueueItem, Result, Run, RunAnnotation, RunStatus
from . import AnnotationStorageFull, Repos, ResultRepository, RunRepository, SessionRepository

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


class MemoryAnnotationRepository:
    """Holds at most ``max_bytes`` of session copies."""

    def __init__(self, max_bytes: int = MAX_ANNOTATION_BYTES) -> None:
        self._max_bytes = max_bytes
        self._queues: dict[UUID, AnnotationQueue] = {}
        self._items: dict[UUID, dict[UUID, tuple[AnnotationQueueItem, bytes, bytes]]] = {}
        self._runs: dict[UUID, list[RunAnnotation]] = {}
        self._lock = asyncio.Lock()

    async def create_queue(self, queue: AnnotationQueue) -> AnnotationQueue:
        async with self._lock:
            self._queues[queue.queue_id] = queue
            self._items[queue.queue_id] = {}
            return queue

    async def list_queues(self) -> list[AnnotationQueue]:
        async with self._lock:
            return [
                q.model_copy(update={"session_ids": [item.session_id for item, _, _ in self._items[i].values()]})
                for i, q in self._queues.items()
            ]

    async def delete_queue(self, queue_id: UUID) -> bool:
        async with self._lock:
            self._items.pop(queue_id, None)
            return self._queues.pop(queue_id, None) is not None

    async def add_item(
        self, item: AnnotationQueueItem, session_gzip: bytes, trace_gzip: bytes
    ) -> AnnotationQueueItem | None:
        async with self._lock:
            items = self._items.get(item.queue_id)
            if items is None:
                return None
            for existing, _, _ in items.values():
                if existing.session_id == item.session_id:
                    return existing
            held = sum(len(i.summary) + len(s) + len(t) for q in self._items.values() for i, s, t in q.values())
            if held + len(item.summary) + len(session_gzip) + len(trace_gzip) > self._max_bytes:
                raise AnnotationStorageFull("annotation memory is full, delete a queue or configure Postgres")
            items[item.item_id] = (item, session_gzip, trace_gzip)
            return item

    async def list_items(self, queue_id: UUID, *, limit: int, offset: int = 0) -> list[AnnotationQueueItem] | None:
        async with self._lock:
            items = self._items.get(queue_id)
            return None if items is None else [i for i, _, _ in items.values()][offset : offset + limit]

    async def get_session(self, queue_id: UUID, item_id: UUID) -> bytes | None:
        async with self._lock:
            entry = self._items.get(queue_id, {}).get(item_id)
            return entry[1] if entry else None

    async def get_trace(self, queue_id: UUID, item_id: UUID) -> bytes | None:
        async with self._lock:
            entry = self._items.get(queue_id, {}).get(item_id)
            return entry[2] if entry else None

    async def annotate(self, queue_id: UUID, item_id: UUID, annotation: Annotation) -> AnnotationQueueItem | None:
        async with self._lock:
            entry = self._items.get(queue_id, {}).get(item_id)
            if entry is None:
                return None
            item = entry[0].model_copy(update={"annotation": annotation})
            self._items[queue_id][item_id] = (item, *entry[1:])
            return item

    async def delete_item(self, queue_id: UUID, item_id: UUID) -> bool:
        async with self._lock:
            return self._items.get(queue_id, {}).pop(item_id, None) is not None

    async def copy_to_run(self, run_id: UUID, queue_id: UUID, trace_ids: list[str]) -> int:
        async with self._lock:
            saved = self._runs.setdefault(run_id, [])
            held = {a.trace_id for a in saved}
            before = len(saved)
            for item, _, _ in self._items.get(queue_id, {}).values():
                first = (json.loads(item.summary).get("traceIds") or [None])[0]
                if item.annotation and first in trace_ids and first not in held:
                    held.add(first)
                    saved.append(
                        RunAnnotation(**item.annotation.model_dump(), trace_id=first, session_id=item.session_id)
                    )
            return len(saved) - before

    async def list_run_annotations(self, run_id: UUID) -> list[RunAnnotation]:
        async with self._lock:
            return sorted(self._runs.get(run_id, []), key=lambda a: a.trace_id)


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
