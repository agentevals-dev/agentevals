"""Annotation queue writes shared by REST and gRPC."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, StringConstraints

from ..storage.models import Annotation, AnnotationLabel, AnnotationQueue, AnnotationQueueItem
from ..storage.repos import AnnotationRepository, CaptureConflict
from ..streaming.manager import CaptureTooLarge, LiveManager
from .models import MAX_DOCUMENT_BYTES, CamelModel

# Postgres TEXT cannot hold NUL.
_NO_NUL = r"^[^\x00]*$"


class CreateQueueRequest(CamelModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=_NO_NUL)]

    def to_queue(self) -> AnnotationQueue:
        return AnnotationQueue(queue_id=uuid4(), name=self.name)


class AddItemRequest(CamelModel):
    session_id: str
    primary_trace_id: str = Field(pattern=r"\S", description="Primary trace ID shown when the session was selected.")


class AnnotateRequest(CamelModel):
    label: AnnotationLabel
    comment: str = Field(default="", max_length=10_000, pattern=_NO_NUL)
    # The ``annotatedAt`` the writer read, ``None`` for an item without an annotation.
    replaces: AwareDatetime | None = None

    def to_annotation(self) -> Annotation:
        return Annotation(label=self.label, comment=self.comment, annotated_at=datetime.now(UTC))


class Refusal(str, Enum):
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    SESSION_RUNNING = "SESSION_RUNNING"
    SESSION_HAS_NO_TRACE = "SESSION_HAS_NO_TRACE"
    SESSION_CHANGED = "SESSION_CHANGED"
    SESSION_TOO_LARGE = "SESSION_TOO_LARGE"
    QUEUE_NOT_FOUND = "QUEUE_NOT_FOUND"
    ITEM_NOT_FOUND = "ITEM_NOT_FOUND"
    DIFFERENT_COPY = "DIFFERENT_COPY"


class ItemRefused(Exception):
    def __init__(self, reason: Refusal, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _check_trace(primary_trace_id: str, expected: str) -> None:
    if not primary_trace_id:
        raise ItemRefused(Refusal.SESSION_HAS_NO_TRACE, "Session has no trace yet")
    if expected != primary_trace_id:
        raise ItemRefused(
            Refusal.SESSION_CHANGED, "The session changed since the page loaded it. Reload and try again."
        )


async def add_session(
    repo: AnnotationRepository,
    manager: LiveManager,
    queue_id: UUID,
    payload: AddItemRequest,
) -> tuple[AnnotationQueueItem, bool]:
    """Copy a complete live session into the queue. Returns the item and whether it is new: adding the
    same copy again returns the existing item. Raises :class:`ItemRefused` and ``AnnotationStorageFull``."""
    session = manager.sessions.get(payload.session_id)
    if session is None:
        raise ItemRefused(Refusal.SESSION_NOT_FOUND, "Session not found")
    if not session.is_complete:
        raise ItemRefused(Refusal.SESSION_RUNNING, "Session is still running")
    # Live can display a log-only trace. Only traces with spans can be evaluated.
    primary = manager.store.primary_trace_id(session) if session.span_count else ""
    _check_trace(primary, payload.primary_trace_id)
    try:
        capture = await manager.capture(session, max_bytes=MAX_DOCUMENT_BYTES)
    except CaptureTooLarge as exc:
        raise ItemRefused(
            Refusal.SESSION_TOO_LARGE,
            f"Session trace exceeds the {MAX_DOCUMENT_BYTES // 2**20} MB evaluation limit",
        ) from exc
    item = AnnotationQueueItem(
        item_id=uuid4(),
        queue_id=queue_id,
        session_id=payload.session_id,
        primary_trace_id=capture.primary_trace_id,
        summary=capture.summary,
    )
    try:
        stored = await repo.add_item(item, capture)
    except CaptureConflict as exc:
        raise ItemRefused(
            Refusal.DIFFERENT_COPY,
            "The queue holds a different copy of this session or trace. Remove that item or use another queue.",
        ) from exc
    if stored is None:
        raise ItemRefused(Refusal.QUEUE_NOT_FOUND, f"queue {queue_id} not found")
    # An identical capture returns the existing item with its original ID.
    created = stored.item_id == item.item_id
    return stored, created
