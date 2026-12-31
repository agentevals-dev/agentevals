"""The queue labels a run keeps: read when its evaluation starts, then moved onto its results."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
from dataclasses import dataclass
from uuid import UUID

from ..otel.model import Trace
from ..runner import RunResult
from ..storage.models import RunAnnotation
from ..storage.repos import AnnotationRepository

logger = logging.getLogger(__name__)

# One item per uploaded file, and an upload holds at most 1,000 files.
MAX_ITEMS = 1000


@dataclass(frozen=True)
class LabelSource:
    queue_id: UUID
    item_ids: list[UUID]


def parse_label_source(queue_id: str | None, item_ids: str | None) -> LabelSource | None:
    """The form fields as a source, or None when both are empty. Raises ValueError when they are invalid."""
    if not queue_id and not item_ids:
        return None
    if not queue_id or not item_ids:
        raise ValueError("pass both or neither")
    values = json.loads(item_ids)
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError("not a JSON list of strings")
    ids = [UUID(v) for v in values]
    if len(set(ids)) > MAX_ITEMS:
        raise ValueError("too many item ids")
    return LabelSource(UUID(queue_id), ids)


async def snapshot_labels(
    repo: AnnotationRepository | None, source: LabelSource, trace_paths: list[str], traces: list[Trace]
) -> list[RunAnnotation]:
    """The labels of the items whose saved trace was uploaded unchanged, as they are now.
    Empty when they cannot be read, so the evaluation still runs."""
    if len({t.trace_id for t in traces}) < len(traces):
        # A trace id in two files merges an unchanged copy with an edited one; no label is safe then.
        logger.warning("Not keeping queue labels: a trace id appears in more than one uploaded file")
        return []
    if repo is None:
        return []
    try:
        uploaded = {await asyncio.to_thread(_file_digest, p) for p in trace_paths}
        unchanged = []
        for item_id in dict.fromkeys(source.item_ids):
            saved = await repo.get_trace(source.queue_id, item_id)
            if saved is not None and await asyncio.to_thread(_gzip_digest, saved) in uploaded:
                unchanged.append(item_id)
        return await repo.list_annotations(source.queue_id, unchanged)
    except Exception:
        logger.exception("Failed to read the annotations of queue %s; the evaluation keeps none", source.queue_id)
        return []


def labels_of_results(annotations: list[RunAnnotation], result: RunResult) -> list[RunAnnotation]:
    """The labels of scored sessions, each moved to the result its trace was grouped into."""
    result_of = {member: t.trace_id for t in result.trace_results for member in (t.trace_ids or [t.trace_id])}
    return [a.model_copy(update={"trace_id": result_of[a.trace_id]}) for a in annotations if a.trace_id in result_of]


def _file_digest(path: str) -> bytes:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.digest()


def _gzip_digest(data: bytes) -> bytes:
    return hashlib.sha256(gzip.decompress(data)).digest()
