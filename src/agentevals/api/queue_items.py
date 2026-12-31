"""Adding a live session to an annotation queue, for the REST and gRPC APIs."""

from __future__ import annotations

from enum import Enum
from uuid import UUID, uuid4

from ..storage.models import AnnotationQueueItem
from ..storage.repos import AnnotationRepository
from ..streaming.manager import LiveManager
from .routes import _MAX_UPLOAD_BYTES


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


async def add_session(
    repo: AnnotationRepository,
    manager: LiveManager,
    queue_id: UUID,
    session_id: str,
    primary_trace_id: str | None,
) -> tuple[AnnotationQueueItem, bool]:
    """Copy a complete live session into the queue. Returns the item and whether it is new: adding the
    same copy again returns the existing item. Raises :class:`ItemRefused` and ``AnnotationStorageFull``."""
    session = manager.sessions.get(session_id)
    if session is None:
        raise ItemRefused(Refusal.SESSION_NOT_FOUND, "Session not found")
    if not session.is_complete:
        raise ItemRefused(Refusal.SESSION_RUNNING, "Session is still running")
    capture = await manager.capture(session)
    if not capture.primary_trace_id:
        raise ItemRefused(Refusal.SESSION_HAS_NO_TRACE, "Session has no trace yet")
    if primary_trace_id and primary_trace_id != capture.primary_trace_id:
        raise ItemRefused(
            Refusal.SESSION_CHANGED, "The session changed since the page loaded it. Reload and try again."
        )
    if len(capture.document) > _MAX_UPLOAD_BYTES:
        raise ItemRefused(
            Refusal.SESSION_TOO_LARGE,
            f"Session trace exceeds the {_MAX_UPLOAD_BYTES // 2**20} MB evaluation limit",
        )
    item = AnnotationQueueItem(
        item_id=uuid4(),
        queue_id=queue_id,
        session_id=session_id,
        primary_trace_id=capture.primary_trace_id,
        summary=capture.summary,
    )
    stored = await repo.add_item(item, capture.document)
    if stored is None:
        raise ItemRefused(Refusal.QUEUE_NOT_FOUND, f"queue {queue_id} not found")
    if stored.item_id == item.item_id:
        return stored, True
    saved = await repo.get_capture(queue_id, stored.item_id)
    if saved is None:
        raise ItemRefused(Refusal.ITEM_NOT_FOUND, "Session no longer queued")
    # A late log can change the exported trace without changing its summary.
    if saved != (capture.summary, capture.document):
        raise ItemRefused(
            Refusal.DIFFERENT_COPY,
            f"The queue holds a different copy of session {stored.session_id!r}. "
            "Remove that item or use another queue.",
        )
    return stored, False
