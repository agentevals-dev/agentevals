"""Fingerprints and exported bytes for queued sessions."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .models import AnnotationQueueItem


@dataclass(frozen=True, slots=True)
class SessionCapture:
    """One live snapshot, with its encoded OTLP export."""

    session_id: str
    primary_trace_id: str
    summary: str
    document: bytes
    digest: bytes = field(init=False)

    def __post_init__(self) -> None:
        digest = session_digest(self.session_id, self.primary_trace_id, self.summary, self.document)
        object.__setattr__(self, "digest", digest)

    def validate_item(self, item: AnnotationQueueItem) -> None:
        if item.annotation is not None:
            raise ValueError("New queue items must be unannotated")
        if (item.session_id, item.primary_trace_id, item.summary) != (
            self.session_id,
            self.primary_trace_id,
            self.summary,
        ):
            raise ValueError("Queue item does not match the live capture")


def session_digest(session_id: str, primary_trace_id: str, summary: str, document: bytes) -> bytes:
    digest = hashlib.sha256()
    for value in (session_id, primary_trace_id, summary):
        digest.update(value.encode())
        digest.update(b"\x00")
    digest.update(document)
    return digest.digest()
