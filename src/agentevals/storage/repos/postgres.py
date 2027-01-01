"""asyncpg-backed repository implementations.

Plain SQL, no ORM. The connection pool is created in
``storage.postgres.pool.create_pool`` and lives on :class:`PostgresRepos`;
each method acquires a connection from the pool for the duration of a single
query or transaction.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from ..captures import SessionCapture, capture_digest, join_document, split_document
from ..models import (
    Annotation,
    AnnotationQueue,
    AnnotationQueueItem,
    Result,
    ResultStatus,
    Run,
    RunAnnotation,
    RunSpec,
    RunStatus,
)
from . import AnnotationConflict, CaptureConflict, Repos

if TYPE_CHECKING:
    import asyncpg

    from ...streaming.session import TraceSession

logger = logging.getLogger(__name__)


def _row_to_session(row: "asyncpg.Record") -> "TraceSession":
    from ...streaming.session import TraceSession

    return TraceSession(
        session_id=row["session_id"],
        trace_id=row["trace_id"],
        eval_set_id=row["eval_set_id"],
        started_at=row["started_at"],
        is_complete=row["is_complete"],
        completed_at=row["completed_at"],
        metadata=json.loads(row["metadata"]) if isinstance(row["metadata"], str) else dict(row["metadata"]),
        source=row["source"],
        has_root_span=row["has_root_span"],
        trace_ids=set(row["trace_ids"] or []),
    )


def _row_to_run(row: "asyncpg.Record") -> Run:
    spec_json = row["spec"]
    spec_dict = json.loads(spec_json) if isinstance(spec_json, str) else spec_json
    summary_json = row["summary"]
    summary = json.loads(summary_json) if isinstance(summary_json, str) else summary_json
    return Run(
        run_id=row["run_id"],
        status=RunStatus(row["status"]),
        spec=RunSpec.model_validate(spec_dict),
        attempt=row["attempt"],
        worker_id=row["worker_id"],
        error=row["error"],
        summary=summary,
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        cancel_requested=row["cancel_requested"],
    )


def _row_to_result(row: "asyncpg.Record") -> Result:
    details_json = row["details"]
    details = json.loads(details_json) if isinstance(details_json, str) else details_json
    tokens_json = row["tokens_used"]
    tokens = json.loads(tokens_json) if isinstance(tokens_json, str) else tokens_json
    return Result(
        result_id=row["result_id"],
        run_id=row["run_id"],
        eval_set_item_id=row["eval_set_item_id"],
        eval_set_item_name=row["eval_set_item_name"],
        evaluator_name=row["evaluator_name"],
        evaluator_type=row["evaluator_type"],
        status=ResultStatus(row["status"]),
        score=row["score"],
        per_invocation_scores=list(row["per_invocation_scores"] or []),
        trace_id=row["trace_id"],
        span_id=row["span_id"],
        details=dict(details) if details else {},
        error_text=row["error_text"],
        tokens_used=dict(tokens) if tokens else None,
        latency_ms=row["latency_ms"],
        created_at=row["created_at"],
    )


class PostgresSessionRepository:
    def __init__(self, pool: "asyncpg.Pool", schema: str) -> None:
        self._pool = pool
        self._schema = schema

    @property
    def _t(self) -> str:
        return f'"{self._schema}".session'

    async def get(self, session_id: str) -> "TraceSession | None":
        row = await self._pool.fetchrow(
            f"SELECT * FROM {self._t} WHERE session_id = $1 AND capture_digest IS NULL", session_id
        )
        return _row_to_session(row) if row else None

    async def upsert(self, session: "TraceSession") -> None:
        await self._pool.execute(
            f"""
            INSERT INTO {self._t}
                (session_id, trace_id, trace_ids, eval_set_id, source, is_complete,
                 has_root_span, metadata, started_at, completed_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, now())
            ON CONFLICT (session_id) WHERE capture_digest IS NULL DO UPDATE SET
                trace_id     = EXCLUDED.trace_id,
                trace_ids    = EXCLUDED.trace_ids,
                eval_set_id  = EXCLUDED.eval_set_id,
                source       = EXCLUDED.source,
                is_complete  = EXCLUDED.is_complete,
                has_root_span= EXCLUDED.has_root_span,
                metadata     = EXCLUDED.metadata,
                started_at   = EXCLUDED.started_at,
                completed_at = EXCLUDED.completed_at,
                updated_at   = now()
            """,
            session.session_id,
            session.trace_id,
            sorted(session.trace_ids),
            session.eval_set_id,
            session.source,
            session.is_complete,
            session.has_root_span,
            json.dumps(session.metadata or {}),
            session.started_at,
            session.completed_at,
        )

    async def delete(self, session_id: str) -> None:
        await self._pool.execute(f"DELETE FROM {self._t} WHERE session_id = $1 AND capture_digest IS NULL", session_id)

    async def list_all(self) -> "list[TraceSession]":
        rows = await self._pool.fetch(f"SELECT * FROM {self._t} WHERE capture_digest IS NULL ORDER BY started_at DESC")
        return [_row_to_session(r) for r in rows]

    async def find_by_trace_id(self, trace_id: str) -> "TraceSession | None":
        row = await self._pool.fetchrow(
            f"SELECT * FROM {self._t} WHERE capture_digest IS NULL "
            "AND ($1 = ANY(trace_ids) OR trace_id = $1) ORDER BY started_at DESC LIMIT 1",
            trace_id,
        )
        return _row_to_session(row) if row else None


class PostgresRunRepository:
    def __init__(self, pool: "asyncpg.Pool", schema: str) -> None:
        self._pool = pool
        self._schema = schema

    @property
    def _t(self) -> str:
        return f'"{self._schema}".run'

    async def create(self, run: Run) -> Run:
        """Insert a run, persisting every Run field the schema supports.

        ``claimed_at`` and ``lease_expires_at`` are executor-internal and
        managed by ``claim_next`` / ``update_status``; they are not part of
        the :class:`Run` model and stay NULL on insert. The
        ``run_running_has_worker`` CHECK is implicitly satisfied because
        every caller of ``create()`` passes a non-running status (``submit``
        passes QUEUED; ``record_eval_run`` passes QUEUED before transitioning
        to terminal via ``update_status``)."""
        spec_json = run.spec.model_dump_json(by_alias=False)
        summary_json = json.dumps(run.summary) if run.summary is not None else None
        row = await self._pool.fetchrow(
            f"""
            INSERT INTO {self._t}
                (run_id, status, approach, spec, attempt,
                 worker_id, cancel_requested, error, summary,
                 created_at, started_at, finished_at)
            VALUES ($1, $2, $3, $4::jsonb, $5,
                    $6, $7, $8, $9::jsonb,
                    $10, $11, $12)
            ON CONFLICT (run_id) DO NOTHING
            RETURNING *
            """,
            run.run_id,
            run.status.value,
            run.spec.approach,
            spec_json,
            run.attempt,
            run.worker_id,
            run.cancel_requested,
            run.error,
            summary_json,
            run.created_at,
            run.started_at,
            run.finished_at,
        )
        if row is not None:
            return _row_to_run(row)
        existing = await self.get(run.run_id)
        if existing is None:
            raise RuntimeError(f"run {run.run_id} disappeared between INSERT ... ON CONFLICT and SELECT")
        return existing

    async def get(self, run_id: UUID) -> Run | None:
        row = await self._pool.fetchrow(f"SELECT * FROM {self._t} WHERE run_id = $1", run_id)
        return _row_to_run(row) if row else None

    async def list(
        self,
        *,
        status: list[RunStatus] | None = None,
        limit: int = 100,
        before: datetime | None = None,
    ) -> list[Run]:
        clauses: list[str] = []
        args: list[object] = []
        if status:
            args.append([s.value for s in status])
            clauses.append(f"status = ANY(${len(args)})")
        if before:
            args.append(before)
            clauses.append(f"created_at < ${len(args)}")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(limit)
        rows = await self._pool.fetch(
            f"SELECT * FROM {self._t} {where} ORDER BY created_at DESC LIMIT ${len(args)}",
            *args,
        )
        return [_row_to_run(r) for r in rows]

    async def claim_next(self, *, worker_id: str, lease: timedelta, max_attempts: int) -> Run | None:
        lease_seconds = int(lease.total_seconds())
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                # A run whose lease expired on its last attempt, or after cancel was requested, is
                # never claimed again; finish it so it does not stay running forever.
                await conn.execute(
                    f"""
                    UPDATE {self._t}
                       SET status = CASE WHEN cancel_requested THEN 'cancelled' ELSE 'failed' END,
                           error = CASE WHEN cancel_requested THEN error
                                        ELSE 'worker lease expired on the last attempt' END,
                           finished_at = now()
                     WHERE status = 'running'
                       AND lease_expires_at < now()
                       AND (attempt >= $1 OR cancel_requested)
                    """,
                    max_attempts,
                )
                row = await conn.fetchrow(
                    f"""
                    UPDATE {self._t}
                       SET status = 'running',
                           worker_id = $1,
                           claimed_at = now(),
                           lease_expires_at = now() + make_interval(secs => $2),
                           started_at = COALESCE(started_at, now()),
                           attempt = attempt + 1
                     WHERE run_id = (
                       SELECT run_id FROM {self._t}
                        WHERE attempt < $3
                          AND cancel_requested = FALSE
                          AND (status = 'queued'
                               OR (status = 'running' AND lease_expires_at < now()))
                        ORDER BY created_at
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                     )
                     RETURNING *
                    """,
                    worker_id,
                    lease_seconds,
                    max_attempts,
                )
        return _row_to_run(row) if row else None

    async def heartbeat(self, run_id: UUID, worker_id: str, lease: timedelta) -> bool:
        lease_seconds = int(lease.total_seconds())
        row = await self._pool.fetchrow(
            f"""
            UPDATE {self._t}
               SET lease_expires_at = now() + make_interval(secs => $1)
             WHERE run_id = $2
               AND worker_id = $3
               AND status = 'running'
               AND cancel_requested = FALSE
            RETURNING run_id
            """,
            lease_seconds,
            run_id,
            worker_id,
        )
        return row is not None

    async def update_status(
        self,
        run_id: UUID,
        status: RunStatus,
        *,
        error: str | None = None,
        summary: dict | None = None,
    ) -> None:
        terminal = status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
        await self._pool.execute(
            f"""
            UPDATE {self._t}
               SET status = $1,
                   error = COALESCE($2, error),
                   summary = COALESCE($3::jsonb, summary),
                   finished_at = CASE WHEN $4 THEN now() ELSE finished_at END,
                   worker_id = CASE WHEN $4 THEN NULL ELSE worker_id END,
                   lease_expires_at = CASE WHEN $4 THEN NULL ELSE lease_expires_at END,
                   claimed_at = CASE WHEN $4 THEN NULL ELSE claimed_at END
             WHERE run_id = $5
            """,
            status.value,
            error,
            json.dumps(summary) if summary is not None else None,
            terminal,
            run_id,
        )

    async def cancel(self, run_id: UUID) -> bool:
        row = await self._pool.fetchrow(
            f"""
            UPDATE {self._t}
               SET cancel_requested = TRUE,
                   status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
                   finished_at = CASE WHEN status = 'queued' THEN now() ELSE finished_at END
             WHERE run_id = $1
               AND status IN ('queued', 'running')
            RETURNING run_id
            """,
            run_id,
        )
        return row is not None


class PostgresResultRepository:
    def __init__(self, pool: "asyncpg.Pool", schema: str) -> None:
        self._pool = pool
        self._schema = schema

    @property
    def _t(self) -> str:
        return f'"{self._schema}".result'

    async def upsert_many(self, run_id: UUID, results: list[Result]) -> None:
        if not results:
            return
        rows = [
            (
                r.result_id,
                r.run_id,
                r.eval_set_item_id,
                r.eval_set_item_name,
                r.evaluator_name,
                r.evaluator_type,
                r.status.value,
                r.score,
                list(r.per_invocation_scores),
                r.trace_id,
                r.span_id,
                json.dumps(r.details or {}),
                r.error_text,
                json.dumps(r.tokens_used) if r.tokens_used is not None else None,
                r.latency_ms,
                r.created_at,
            )
            for r in results
        ]
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(
                    f"""
                    INSERT INTO {self._t}
                        (result_id, run_id, eval_set_item_id, eval_set_item_name,
                         evaluator_name, evaluator_type, status, score,
                         per_invocation_scores, trace_id, span_id, details,
                         error_text, tokens_used, latency_ms, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb,
                            $13, $14::jsonb, $15, $16)
                    ON CONFLICT (result_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        score = EXCLUDED.score,
                        per_invocation_scores = EXCLUDED.per_invocation_scores,
                        details = EXCLUDED.details,
                        error_text = EXCLUDED.error_text,
                        tokens_used = EXCLUDED.tokens_used,
                        latency_ms = EXCLUDED.latency_ms
                    """,
                    rows,
                )

    async def list_by_run(self, run_id: UUID) -> list[Result]:
        rows = await self._pool.fetch(
            f"SELECT * FROM {self._t} WHERE run_id = $1 ORDER BY created_at",
            run_id,
        )
        return [_row_to_result(r) for r in rows]

    async def delete_by_run(self, run_id: UUID) -> None:
        await self._pool.execute(f"DELETE FROM {self._t} WHERE run_id = $1", run_id)


def _document_digest(envelope: str, events: list[asyncpg.Record]) -> bytes:
    return hashlib.sha256(join_document(envelope, events)).digest()


_ITEM_COLUMNS = """
    i.item_id, i.queue_id, s.session_id, s.trace_id AS primary_trace_id, s.summary,
    i.label, i.comment, i.annotated_at, i.created_at
"""


def _row_to_item(row: "asyncpg.Record") -> AnnotationQueueItem:
    annotation = None
    if row["label"] is not None:
        annotation = Annotation(label=row["label"], comment=row["comment"], annotated_at=row["annotated_at"])
    return AnnotationQueueItem(
        item_id=row["item_id"],
        queue_id=row["queue_id"],
        session_id=row["session_id"],
        primary_trace_id=row["primary_trace_id"],
        summary=row["summary"],
        annotation=annotation,
        created_at=row["created_at"],
    )


class PostgresAnnotationRepository:
    def __init__(self, pool: "asyncpg.Pool", schema: str) -> None:
        self._pool = pool
        self._schema = schema
        self._queues = f'"{schema}".annotation_queue'
        self._items = f'"{schema}".annotation_queue_item'
        self._sessions = f'"{schema}".session'
        self._events = f'"{schema}".session_event'
        self._members = f"{self._items} i JOIN {self._sessions} s USING (session_uuid)"
        self._run_annotations = f'"{schema}".run_annotation'

    async def create_queue(self, queue: AnnotationQueue) -> AnnotationQueue:
        await self._pool.execute(
            f"INSERT INTO {self._queues} (queue_id, name, created_at) VALUES ($1, $2, $3)",
            queue.queue_id,
            queue.name,
            queue.created_at,
        )
        return queue

    async def list_queues(self) -> list[AnnotationQueue]:
        rows = await self._pool.fetch(
            f"""
            SELECT q.*, COALESCE(m.session_ids, ARRAY[]::text[]) AS session_ids,
                   COALESCE(m.primary_trace_ids, ARRAY[]::text[]) AS primary_trace_ids
              FROM {self._queues} q
              LEFT JOIN (
                  SELECT i.queue_id,
                         array_agg(s.session_id ORDER BY i.created_at, i.item_id) AS session_ids,
                         array_agg(s.trace_id ORDER BY i.created_at, i.item_id) AS primary_trace_ids
                    FROM {self._members}
                   GROUP BY i.queue_id
              ) m USING (queue_id)
             ORDER BY q.created_at, q.queue_id
            """
        )
        return [AnnotationQueue(**dict(r)) for r in rows]

    async def queue_captures(self, trace_ids: set[str]) -> list[tuple[str, UUID, bytes]]:
        rows = await self._pool.fetch(
            f"""SELECT s.trace_id, i.queue_id, s.capture_digest FROM {self._members}
                WHERE s.trace_id = ANY($1::text[])""",
            list(trace_ids),
        )
        return [(r["trace_id"], r["queue_id"], r["capture_digest"]) for r in rows]

    async def delete_queue(self, queue_id: UUID) -> bool:
        return await self._remove(queue_id, None)

    async def delete_item(self, queue_id: UUID, item_id: UUID) -> bool:
        return await self._remove(queue_id, item_id)

    async def _remove(self, queue_id: UUID, item_id: UUID | None) -> bool:
        async with self._pool.acquire() as conn, conn.transaction():
            if not await conn.fetchval(f"SELECT 1 FROM {self._queues} WHERE queue_id=$1 FOR UPDATE", queue_id):
                return False
            # Lock shared sessions in a stable order. A concurrent attach or last
            # detach must finish before the next statement counts remaining links.
            locked_sessions = await conn.fetch(
                f"""SELECT s.session_uuid FROM {self._members}
                    WHERE i.queue_id=$1 AND ($2::uuid IS NULL OR i.item_id=$2)
                    ORDER BY s.session_uuid FOR UPDATE OF s""",
                queue_id,
                item_id,
            )
            if item_id is None:
                await conn.execute(f"DELETE FROM {self._queues} WHERE queue_id=$1", queue_id)
            elif locked_sessions:
                await conn.execute(f"DELETE FROM {self._items} WHERE queue_id=$1 AND item_id=$2", queue_id, item_id)
            else:
                return False
            await conn.execute(
                f"""DELETE FROM {self._sessions} s
                    WHERE s.session_uuid=ANY($1::uuid[]) AND s.capture_digest IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM {self._items} i WHERE i.session_uuid=s.session_uuid)""",
                [row["session_uuid"] for row in locked_sessions],
            )
            return True

    async def add_item(self, item: AnnotationQueueItem, document: bytes | SessionCapture) -> AnnotationQueueItem | None:
        digest = capture_digest(item, document)
        envelope, events, document_digest = await asyncio.to_thread(split_document, document)
        async with self._pool.acquire() as conn, conn.transaction():
            # Serialize membership checks for this queue, including reused names
            # and traces that have been assigned another session name.
            if not await conn.fetchval(f"SELECT 1 FROM {self._queues} WHERE queue_id=$1 FOR UPDATE", item.queue_id):
                return None
            row = await conn.fetchrow(
                f"""SELECT {_ITEM_COLUMNS}, s.capture_digest FROM {self._members}
                    WHERE i.queue_id = $1 AND (s.session_id = $2 OR s.trace_id = $3)
                    ORDER BY i.created_at, i.item_id LIMIT 1""",
                item.queue_id,
                item.session_id,
                item.primary_trace_id,
            )
            if row:
                if row["capture_digest"] != digest:
                    raise CaptureConflict
                return _row_to_item(row)
            session_uuid = await self._retain(conn, item, digest, envelope, events, document_digest)
            await conn.execute(
                f"""INSERT INTO {self._items} (item_id, queue_id, session_uuid, created_at)
                    VALUES ($1, $2, $3, $4)""",
                item.item_id,
                item.queue_id,
                session_uuid,
                item.created_at,
            )
            return item

    async def _retain(
        self,
        conn: "asyncpg.Connection",
        item: AnnotationQueueItem,
        digest: bytes,
        envelope: str,
        events: list[tuple[str, str]],
        document_digest: bytes,
    ) -> UUID:
        candidate = uuid4()
        summary = json.loads(item.summary)
        started = summary.get("startedAt")
        session_uuid = await conn.fetchval(
            f"""INSERT INTO {self._sessions}
                (session_uuid, session_id, trace_id, trace_ids, eval_set_id, source, is_complete,
                 started_at, capture_digest, summary, otlp_envelope, document_digest)
                VALUES ($1, $2, $3, $4, $5, 'otlp', true, $6, $7, $8, $9, $10)
                ON CONFLICT (capture_digest) DO UPDATE SET capture_digest=EXCLUDED.capture_digest
                RETURNING session_uuid""",
            candidate,
            item.session_id,
            item.primary_trace_id,
            summary.get("traceIds", [item.primary_trace_id]),
            summary.get("evalSetId"),
            datetime.fromisoformat(started.replace("Z", "+00:00")) if started else item.created_at,
            digest,
            item.summary,
            envelope,
            document_digest,
        )
        if session_uuid == candidate:
            await conn.copy_records_to_table(
                "session_event",
                schema_name=self._schema,
                columns=("session_uuid", "kind", "payload"),
                records=((session_uuid, kind, payload) for kind, payload in events),
            )
        return session_uuid

    async def list_items(
        self, queue_id: UUID, *, limit: int, after: tuple[datetime, UUID] | None = None
    ) -> list[AnnotationQueueItem] | None:
        created_at, item_id = after or (None, None)
        rows = await self._pool.fetch(
            f"""
            SELECT {_ITEM_COLUMNS} FROM {self._members}
             WHERE i.queue_id = $1 AND ($3::timestamptz IS NULL OR (i.created_at, i.item_id) > ($3, $4::uuid))
             ORDER BY i.created_at, i.item_id LIMIT $2
            """,
            queue_id,
            limit,
            created_at,
            item_id,
        )
        if not rows and not await self._pool.fetchval(f"SELECT 1 FROM {self._queues} WHERE queue_id = $1", queue_id):
            return None
        return [_row_to_item(r) for r in rows]

    async def get_capture(self, queue_id: UUID, item_id: UUID) -> tuple[str, bytes] | None:
        async with self._pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            row = await conn.fetchrow(
                f"""SELECT s.session_uuid, s.summary, s.otlp_envelope FROM {self._members}
                    WHERE i.queue_id=$1 AND i.item_id=$2""",
                queue_id,
                item_id,
            )
            if row is None:
                return None
            events = await self._session_events(conn, row["session_uuid"])
        return row["summary"], await asyncio.to_thread(join_document, row["otlp_envelope"], events)

    async def _session_events(self, conn: asyncpg.Connection, session_uuid: UUID) -> list[asyncpg.Record]:
        return await conn.fetch(
            f"SELECT kind, payload FROM {self._events} WHERE session_uuid=$1 ORDER BY event_id", session_uuid
        )

    async def annotate(
        self, queue_id: UUID, item_id: UUID, annotation: Annotation, replaces: datetime | None
    ) -> AnnotationQueueItem | None:
        row = await self._pool.fetchrow(
            f"""
            UPDATE {self._items} i SET label = $3, comment = $4, annotated_at = $5
             FROM {self._sessions} s WHERE i.session_uuid=s.session_uuid AND i.queue_id = $1 AND i.item_id = $2
               AND annotated_at IS NOT DISTINCT FROM $6
            RETURNING {_ITEM_COLUMNS}
            """,
            queue_id,
            item_id,
            annotation.label,
            annotation.comment,
            annotation.annotated_at,
            replaces,
        )
        if row:
            return _row_to_item(row)
        current = await self._pool.fetchrow(
            f"SELECT {_ITEM_COLUMNS} FROM {self._members} WHERE i.queue_id = $1 AND i.item_id = $2", queue_id, item_id
        )
        if current is None:
            return None
        raise AnnotationConflict(_row_to_item(current))

    async def snapshot_annotations(self, queue_id: UUID, item_ids: set[UUID]) -> list[tuple[RunAnnotation, bytes]]:
        # For captures without a saved digest, read events and labels from the same snapshot.
        async with self._pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            rows = await conn.fetch(
                f"""
                SELECT s.session_uuid, s.document_digest, s.trace_id, s.session_id, i.label, i.comment, i.annotated_at
                  FROM {self._members}
                 WHERE i.queue_id = $1 AND i.label IS NOT NULL AND i.item_id = ANY($2::uuid[])
                 ORDER BY i.created_at, i.item_id
                """,
                queue_id,
                list(item_ids),
            )
            labels = []
            for row in rows:
                digest = row["document_digest"]
                if digest is None:
                    envelope = await conn.fetchval(
                        f"SELECT otlp_envelope FROM {self._sessions} WHERE session_uuid=$1", row["session_uuid"]
                    )
                    events = await self._session_events(conn, row["session_uuid"])
                    digest = await asyncio.to_thread(_document_digest, envelope, events)
                labels.append((RunAnnotation(**dict(row)), digest))
            return labels

    async def add_run_annotations(self, run_id: UUID, annotations: list[RunAnnotation]) -> int:
        status = await self._pool.execute(
            f"""
            INSERT INTO {self._run_annotations} (run_id, trace_id, session_id, label, comment, annotated_at)
            SELECT $1, * FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::timestamptz[])
            ON CONFLICT (run_id, trace_id, session_id) DO NOTHING
            """,
            run_id,
            [a.trace_id for a in annotations],
            [a.session_id for a in annotations],
            [a.label for a in annotations],
            [a.comment for a in annotations],
            [a.annotated_at for a in annotations],
        )
        return int(status.rsplit(" ", 1)[1])

    async def list_run_annotations(self, run_id: UUID) -> list[RunAnnotation]:
        rows = await self._pool.fetch(
            f"""
            SELECT trace_id, session_id, label, comment, annotated_at FROM {self._run_annotations}
             WHERE run_id = $1 ORDER BY trace_id, session_id
            """,
            run_id,
        )
        return [RunAnnotation(**dict(r)) for r in rows]


class PostgresRepos(Repos):
    """Repos backed by a single asyncpg pool. ``close()`` shuts the pool down."""

    def __init__(self, *, pool: "asyncpg.Pool", schema: str) -> None:
        super().__init__(
            sessions=PostgresSessionRepository(pool, schema),
            runs=PostgresRunRepository(pool, schema),
            results=PostgresResultRepository(pool, schema),
            annotations=PostgresAnnotationRepository(pool, schema),
            backend="postgres",
        )
        self._pool = pool

    @classmethod
    async def create(cls, *, pool: "asyncpg.Pool", schema: str) -> "PostgresRepos":
        return cls(pool=pool, schema=schema)

    async def close(self) -> None:
        await self._pool.close()
