"""Repository protocols and the bundle holder used by ``/api/runs``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from ..captures import SessionCapture
from ..models import Annotation, AnnotationQueue, AnnotationQueueItem, Result, Run, RunAnnotation, RunStatus

if False:  # for type checking only — avoids circular import at runtime
    from ...streaming.session import TraceSession


class SessionRepository(Protocol):
    """Tracks streaming TraceSession metadata.

    Only mutable lifecycle rows are visible here. The annotation repository
    owns retained versions and their events, which may share a live name.
    """

    async def get(self, session_id: str) -> "TraceSession | None": ...
    async def upsert(self, session: "TraceSession") -> None: ...
    async def delete(self, session_id: str) -> None: ...
    async def list_all(self) -> "list[TraceSession]": ...
    async def find_by_trace_id(self, trace_id: str) -> "TraceSession | None": ...


class RunRepository(Protocol):
    async def create(self, run: Run) -> Run:
        """Insert a new run. Idempotent on ``run_id`` — if a row exists with
        the same id, returns the persisted row unchanged.
        """

    async def get(self, run_id: UUID) -> Run | None: ...
    async def list(
        self,
        *,
        status: list[RunStatus] | None = None,
        limit: int = 100,
        before: datetime | None = None,
    ) -> list[Run]: ...
    async def claim_next(self, *, worker_id: str, lease: timedelta, max_attempts: int) -> Run | None:
        """Atomically claim a queued or lease-expired run via SELECT FOR UPDATE
        SKIP LOCKED. Returns ``None`` if no work is available.
        """

    async def heartbeat(self, run_id: UUID, worker_id: str, lease: timedelta) -> bool:
        """Extend the lease. Returns False if the run was cancelled or lost."""

    async def update_status(
        self,
        run_id: UUID,
        status: RunStatus,
        *,
        error: str | None = None,
        summary: dict | None = None,
    ) -> None: ...
    async def cancel(self, run_id: UUID) -> bool:
        """Mark cancel_requested=True; the worker observes on next heartbeat."""


class ResultRepository(Protocol):
    async def upsert_many(self, run_id: UUID, results: list[Result]) -> None:
        """Idempotent bulk insert/update on ``result_id``."""

    async def list_by_run(self, run_id: UUID) -> list[Result]: ...
    async def delete_by_run(self, run_id: UUID) -> None: ...


class AnnotationStorageFull(RuntimeError):
    """The in-memory backend has no room for another session copy."""


class CaptureConflict(RuntimeError):
    """The queue already holds a different version of the session or trace."""


class AnnotationConflict(RuntimeError):
    """Someone saved the item's annotation after the version the writer read. ``item`` is the newer one."""

    def __init__(self, item: AnnotationQueueItem):
        super().__init__("the annotation changed since it was read")
        self.item = item


class AnnotationRepository(Protocol):
    async def create_queue(self, queue: AnnotationQueue) -> AnnotationQueue: ...
    async def list_queues(self) -> list[AnnotationQueue]:
        """Oldest first, with the session and primary trace ids each queue holds, in item order."""

    async def queue_captures(self, trace_ids: set[str]) -> list[tuple[str, UUID, bytes]]:
        """Primary trace, queue and saved digest for matching memberships."""

    async def delete_queue(self, queue_id: UUID) -> bool: ...
    async def add_item(self, item: AnnotationQueueItem, document: bytes | SessionCapture) -> AnnotationQueueItem | None:
        """Insert the item. Return the existing item for an identical capture. Raise CaptureConflict if the
        session id or primary trace id belongs to a different capture.
        ``None`` when the queue does not exist."""

    async def list_items(
        self, queue_id: UUID, *, limit: int, after: tuple[datetime, UUID] | None = None
    ) -> list[AnnotationQueueItem] | None:
        """Ordered by ``(created_at, item_id)``, starting after the ``after`` key. ``None`` when the queue
        does not exist."""

    async def get_capture(self, queue_id: UUID, item_id: UUID) -> tuple[str, bytes] | None:
        """Saved protojson summary and OTLP document, scoped to a queue membership."""

    async def annotate(
        self, queue_id: UUID, item_id: UUID, annotation: Annotation, replaces: datetime | None
    ) -> AnnotationQueueItem | None:
        """Save when the stored ``annotated_at`` equals ``replaces`` (``None``: no annotation yet), else raise
        :class:`AnnotationConflict`. ``None`` when the item does not exist."""

    async def delete_item(self, queue_id: UUID, item_id: UUID) -> bool: ...
    async def snapshot_annotations(self, queue_id: UUID, item_ids: set[UUID]) -> list[tuple[RunAnnotation, bytes]]:
        """Selected labels in queue order and their exported documents' SHA-256 digests, from one snapshot."""

    async def add_run_annotations(self, run_id: UUID, annotations: list[RunAnnotation]) -> int:
        """Save annotations for the run, skipping (trace id, session id) pairs it already holds. Returns how many were saved."""

    async def list_run_annotations(self, run_id: UUID) -> list[RunAnnotation]: ...


@dataclass
class Repos:
    """Bundle of the repos plus a close hook for the underlying pool."""

    sessions: SessionRepository
    runs: RunRepository
    results: ResultRepository
    annotations: AnnotationRepository
    backend: str

    async def close(self) -> None:
        pass


__all__ = [
    "AnnotationRepository",
    "AnnotationStorageFull",
    "Repos",
    "ResultRepository",
    "RunRepository",
    "SessionRepository",
]
