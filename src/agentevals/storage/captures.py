"""Lossless storage of a queued OTLP document as ordered session events."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable

from .models import AnnotationQueueItem

# Keep resources and scopes once, including schema URLs, even for empty groups.
_GROUPS = {
    "span": ("resourceSpans", "scopeSpans", "spans"),
    "log": ("resourceLogs", "scopeLogs", "logRecords"),
}


def capture_digest(item: AnnotationQueueItem, document: bytes) -> bytes:
    return session_digest(item.session_id, item.primary_trace_id, item.summary, document)


def session_digest(session_id: str, primary_trace_id: str, summary: str, document: bytes) -> bytes:
    digest = hashlib.sha256()
    for value in (session_id, primary_trace_id, summary):
        digest.update(value.encode())
        digest.update(b"\x00")
    digest.update(document)
    return digest.digest()


def split_document(document: bytes) -> tuple[str, list[tuple[str, str]], bytes]:
    envelope = json.loads(document)
    # Match the bytes returned by join_document even if the input used different JSON spacing.
    document_digest = hashlib.sha256(json.dumps(envelope).encode()).digest()
    events = []
    for kind, (resources, scopes, records) in _GROUPS.items():
        for i, resource in enumerate(envelope.get(resources, [])):
            for j, scope in enumerate(resource[scopes]):
                for record in scope[records]:
                    # Store the OTLP record as JSON text inside JSONB. This preserves
                    # numeric tokens, key order and embedded NULs for byte-stable exports.
                    payload = {"resource": i, "scope": j, "json": json.dumps(record)}
                    events.append((kind, json.dumps(payload)))
                scope[records] = []
    return json.dumps(envelope), events, document_digest


def join_document(envelope: str, events: Iterable[tuple[str, str]]) -> bytes:
    document = json.loads(envelope)
    for kind, encoded in events:
        resources, scopes, records = _GROUPS[kind]
        event = json.loads(encoded)
        scope = document[resources][event["resource"]][scopes][event["scope"]]
        scope[records].append(json.loads(event["json"]))
    return json.dumps(document).encode()
