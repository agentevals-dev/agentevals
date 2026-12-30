"""HTTP router for annotation queues.

Queues live in Postgres when it is configured, otherwise in process memory. An item keeps a copy
of its session, so a queue stays readable and evaluable after the live session is gone.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, Field, StringConstraints

from ..loader.auto import load_traces_from_obj
from ..storage.models import Annotation, AnnotationLabel, AnnotationQueue, AnnotationQueueItem
from ..storage.repos import AnnotationConflict, AnnotationRepository, AnnotationStorageFull
from ..streaming.manager import LiveManager
from .dependencies import require_trace_manager
from .models import CamelModel, CreateEvalSetData, StandardResponse
from .routes import _MAX_UPLOAD_BYTES
from .streaming_routes import eval_set_data

annotation_router = APIRouter(prefix="/annotation-queues", tags=["annotations"])

# Postgres TEXT cannot hold NUL.
_NO_NUL = r"^[^\x00]*$"


class CreateQueueRequest(CamelModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=_NO_NUL)]


class AddItemRequest(CamelModel):
    session_id: str
    # The session the client saw. Session ids are reused after eviction, trace ids are not.
    primary_trace_id: str | None = None


class AnnotateRequest(CamelModel):
    label: AnnotationLabel
    comment: str = Field(default="", max_length=10_000, pattern=_NO_NUL)
    # The ``annotatedAt`` the writer read, ``None`` for an item without an annotation.
    replaces: AwareDatetime | None = None


class ItemEvalSetRequest(CamelModel):
    eval_set_id: str


class QueueItemData(CamelModel):
    """An item with its ``agentevals.api.v1alpha1.SessionSummary`` as protojson."""

    item_id: UUID
    queue_id: UUID
    session_id: str
    primary_trace_id: str
    summary: dict[str, Any]
    annotation: Annotation | None
    created_at: datetime


def _repo(request: Request) -> AnnotationRepository:
    repo = getattr(request.app.state, "annotations", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="annotation storage is not available, check the storage settings")
    return repo


def _not_found(what: str, value: UUID) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{what} {value} not found")


def _item_data(item: AnnotationQueueItem) -> QueueItemData:
    return QueueItemData(**item.model_dump(exclude={"summary"}), summary=json.loads(item.summary))


@annotation_router.post("", response_model=StandardResponse[AnnotationQueue], status_code=201)
async def create_queue(payload: CreateQueueRequest, repo: AnnotationRepository = Depends(_repo)):
    return StandardResponse(data=await repo.create_queue(AnnotationQueue(queue_id=uuid4(), name=payload.name)))


@annotation_router.get("", response_model=StandardResponse[list[AnnotationQueue]])
async def list_queues(repo: AnnotationRepository = Depends(_repo)):
    return StandardResponse(data=await repo.list_queues())


@annotation_router.delete("/{queue_id}", status_code=204)
async def delete_queue(queue_id: UUID, repo: AnnotationRepository = Depends(_repo)):
    if not await repo.delete_queue(queue_id):
        raise _not_found("queue", queue_id)


@annotation_router.post("/{queue_id}/items", response_model=StandardResponse[QueueItemData], status_code=201)
async def add_item(
    queue_id: UUID,
    payload: AddItemRequest,
    response: Response,
    repo: AnnotationRepository = Depends(_repo),
    manager: LiveManager = Depends(require_trace_manager),
):
    """Copy a complete live session into the queue. Adding the same copy again returns the item with 200."""
    session = manager.sessions.get(payload.session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if not session.is_complete:
        raise HTTPException(status_code=409, detail="Session is still running")
    capture = await manager.capture(session)
    if not capture.primary_trace_id:
        raise HTTPException(status_code=409, detail="Session has no trace yet")
    if payload.primary_trace_id and payload.primary_trace_id != capture.primary_trace_id:
        raise HTTPException(
            status_code=409, detail="The session changed since the page loaded it. Reload and try again."
        )
    if len(capture.document) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail=f"Session trace exceeds the {_MAX_UPLOAD_BYTES // 2**20} MB evaluation limit"
        )
    session_gzip = await asyncio.to_thread(gzip.compress, capture.view)
    trace_gzip = await asyncio.to_thread(gzip.compress, capture.document)
    item = AnnotationQueueItem(
        item_id=uuid4(),
        queue_id=queue_id,
        session_id=payload.session_id,
        primary_trace_id=capture.primary_trace_id,
        summary=capture.summary,
    )
    try:
        stored = await repo.add_item(item, session_gzip, trace_gzip)
    except AnnotationStorageFull as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    if stored is None:
        raise _not_found("queue", queue_id)
    if stored.item_id != item.item_id:
        saved_view = await repo.get_session(queue_id, stored.item_id)
        saved_trace = await repo.get_trace(queue_id, stored.item_id)
        if saved_view is None or saved_trace is None:
            raise _not_found("item", stored.item_id)
        # Late logs can change the trace and leave the rendered view the same.
        if await asyncio.to_thread(_differs, saved_view, capture.view, saved_trace, capture.document):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"The queue holds a different copy of session {stored.session_id!r}. "
                    "Remove that item or use another queue."
                ),
            )
        response.status_code = 200
    return StandardResponse(data=_item_data(stored))


def _differs(saved_view: bytes, view: bytes, saved_trace: bytes, trace: bytes) -> bool:
    return gzip.decompress(saved_view) != view or gzip.decompress(saved_trace) != trace


@annotation_router.get("/{queue_id}/items", response_model=StandardResponse[list[QueueItemData]])
async def list_items(
    queue_id: UUID,
    limit: int = Query(default=50, ge=1, le=100),
    after_created_at: AwareDatetime | None = None,
    after_item_id: UUID | None = None,
    repo: AnnotationRepository = Depends(_repo),
):
    """Oldest first, with summaries only. For the next page, pass the last item's ``createdAt`` and
    ``itemId`` as ``after_created_at`` and ``after_item_id``. Deletes between pages skip nothing."""
    if (after_created_at is None) != (after_item_id is None):
        raise HTTPException(status_code=422, detail="Pass both after_created_at and after_item_id, or neither")
    after = (after_created_at, after_item_id) if after_created_at and after_item_id else None
    items = await repo.list_items(queue_id, limit=limit, after=after)
    if items is None:
        raise _not_found("queue", queue_id)
    return StandardResponse(data=[_item_data(i) for i in items])


@annotation_router.delete("/{queue_id}/items/{item_id}", status_code=204)
async def delete_item(queue_id: UUID, item_id: UUID, repo: AnnotationRepository = Depends(_repo)):
    if not await repo.delete_item(queue_id, item_id):
        raise _not_found("item", item_id)


@annotation_router.put("/{queue_id}/items/{item_id}/annotation", response_model=StandardResponse[QueueItemData])
async def annotate_item(
    queue_id: UUID, item_id: UUID, payload: AnnotateRequest, repo: AnnotationRepository = Depends(_repo)
):
    """Set the item's annotation. Answers 409 with the newer item when someone saved after ``replaces``."""
    annotation = Annotation(label=payload.label, comment=payload.comment, annotated_at=datetime.now(timezone.utc))
    try:
        item = await repo.annotate(queue_id, item_id, annotation, payload.replaces)
    except AnnotationStorageFull as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except AnnotationConflict as exc:
        detail = {"message": "Someone else saved this annotation since you opened it.", "item": _item_data(exc.item)}
        raise HTTPException(status_code=409, detail=jsonable_encoder(detail)) from exc
    if item is None:
        raise _not_found("item", item_id)
    return StandardResponse(data=_item_data(item))


async def _trace_document(queue_id: UUID, item_id: UUID, repo: AnnotationRepository) -> bytes:
    trace = await repo.get_trace(queue_id, item_id)
    if trace is None:
        raise _not_found("item", item_id)
    return await asyncio.to_thread(gzip.decompress, trace)


@annotation_router.get("/{queue_id}/items/{item_id}/session")
async def get_item_session(queue_id: UUID, item_id: UUID, repo: AnnotationRepository = Depends(_repo)):
    """The saved session with its turns, as protojson ``agentevals.api.v1alpha1.Session``."""
    session = await repo.get_session(queue_id, item_id)
    if session is None:
        raise _not_found("item", item_id)
    return Response(content=await asyncio.to_thread(gzip.decompress, session), media_type="application/json")


@annotation_router.get("/{queue_id}/items/{item_id}/trace")
async def get_item_trace(queue_id: UUID, item_id: UUID, repo: AnnotationRepository = Depends(_repo)):
    """The saved session as one OTLP/JSON document, ready to upload for evaluation."""
    return Response(content=await _trace_document(queue_id, item_id, repo), media_type="application/json")


@annotation_router.post("/{queue_id}/items/{item_id}/eval-set", response_model=StandardResponse[CreateEvalSetData])
async def create_item_eval_set(
    queue_id: UUID, item_id: UUID, payload: ItemEvalSetRequest, repo: AnnotationRepository = Depends(_repo)
):
    """An eval set that takes the saved session as the golden run."""
    document = await _trace_document(queue_id, item_id, repo)
    data = await asyncio.to_thread(
        lambda: eval_set_data(load_traces_from_obj(json.loads(document)), str(item_id), payload.eval_set_id)
    )
    if data is None:
        raise HTTPException(status_code=400, detail="No turns found in session")
    return StandardResponse(data=data)
