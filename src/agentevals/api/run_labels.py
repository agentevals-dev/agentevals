"""The queue labels a run keeps: read when its evaluation starts, then moved onto its results."""

from __future__ import annotations

import asyncio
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
) -> tuple[list[RunAnnotation], str | None]:
    """Return labels for unchanged files and a warning if any labels could not be matched."""
    unavailable = "Queue annotations could not be read. This evaluation has no labels."
    if repo is None:
        return [], unavailable
    try:
        labels = await repo.snapshot_annotations(source.queue_id, set(source.item_ids))
        if not labels:
            return [], None
        if len({t.trace_id for t in traces}) < len(traces):
            # A repeated trace ID can merge an unchanged copy with an edited one.
            return [], "Queue labels were skipped because multiple uploaded traces have the same ID."
        uploaded = {await asyncio.to_thread(_file_digest, p) for p in trace_paths}
        matched = [label for label, digest in labels if digest in uploaded]
        if len(matched) < len(labels):
            return matched, "Queue labels were skipped for traces that were changed or missing from the upload."
        return matched, None
    except Exception:
        logger.exception("Failed to read the annotations of queue %s; the evaluation keeps none", source.queue_id)
        return [], unavailable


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
