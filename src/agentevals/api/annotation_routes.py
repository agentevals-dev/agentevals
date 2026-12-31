"""HTTP router for annotation queues.

Queues live in Postgres when it is configured, otherwise in process memory. Items reference retained
sessions, so a queue stays readable and evaluable after the live session is gone.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from google.protobuf import json_format
from pydantic import AwareDatetime, Field, StringConstraints

from ..genai.extract import extract_conversation
from ..loader.auto import load_traces_from_obj
from ..storage.models import Annotation, AnnotationLabel, AnnotationQueue, AnnotationQueueItem
from ..storage.repos import AnnotationConflict, AnnotationRepository, AnnotationStorageFull
from ..streaming.manager import LiveManager
from .dependencies import require_trace_manager
from .models import CamelModel, CreateEvalSetData, StandardResponse
from .queue_items import ItemRefused, Refusal, add_session
from .streaming_routes import eval_set_data
from .v1alpha1 import views_pb2
from .views import turn_view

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
    try:
        item, created = await add_session(repo, manager, queue_id, payload.session_id, payload.primary_trace_id)
    except AnnotationStorageFull as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except ItemRefused as exc:
        raise HTTPException(status_code=_REFUSAL_STATUS[exc.reason], detail=exc.message) from exc
    if not created:
        response.status_code = 200
    return StandardResponse(data=_item_data(item))


_REFUSAL_STATUS = {
    Refusal.SESSION_NOT_FOUND: 404,
    Refusal.SESSION_RUNNING: 409,
    Refusal.SESSION_HAS_NO_TRACE: 409,
    Refusal.SESSION_CHANGED: 409,
    Refusal.SESSION_TOO_LARGE: 413,
    Refusal.QUEUE_NOT_FOUND: 404,
    Refusal.ITEM_NOT_FOUND: 404,
    Refusal.DIFFERENT_COPY: 409,
}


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


async def _capture(queue_id: UUID, item_id: UUID, repo: AnnotationRepository) -> tuple[str, bytes]:
    capture = await repo.get_capture(queue_id, item_id)
    if capture is None:
        raise _not_found("item", item_id)
    return capture


def _render_session(summary: str, document: bytes) -> str:
    view = views_pb2.Session()
    json_format.Parse(summary, view.summary)
    traces = load_traces_from_obj(json.loads(document))
    spans = {(s.trace_id, s.span_id): s for trace in traces for s in trace.spans.values()}
    conversation = extract_conversation(traces, view.summary.id)
    view.turns.extend(turn_view(turn, spans) for turn in conversation.turns)
    return json_format.MessageToJson(view, indent=None)


@annotation_router.get("/{queue_id}/items/{item_id}/session")
async def get_item_session(queue_id: UUID, item_id: UUID, repo: AnnotationRepository = Depends(_repo)):
    """Render the saved turns using the same view builder as live sessions."""
    capture = await _capture(queue_id, item_id, repo)
    return Response(content=await asyncio.to_thread(_render_session, *capture), media_type="application/json")


@annotation_router.get("/{queue_id}/items/{item_id}/trace")
async def get_item_trace(queue_id: UUID, item_id: UUID, repo: AnnotationRepository = Depends(_repo)):
    """The saved session as one OTLP/JSON document, ready to upload for evaluation."""
    _, document = await _capture(queue_id, item_id, repo)
    return Response(content=document, media_type="application/json")


@annotation_router.post("/{queue_id}/items/{item_id}/eval-set", response_model=StandardResponse[CreateEvalSetData])
async def create_item_eval_set(
    queue_id: UUID, item_id: UUID, payload: ItemEvalSetRequest, repo: AnnotationRepository = Depends(_repo)
):
    """An eval set that takes the saved session as the golden run."""
    _, document = await _capture(queue_id, item_id, repo)
    data = await asyncio.to_thread(
        lambda: eval_set_data(load_traces_from_obj(json.loads(document)), str(item_id), payload.eval_set_id)
    )
    if data is None:
        raise HTTPException(status_code=400, detail="No turns found in session")
    return StandardResponse(data=data)
