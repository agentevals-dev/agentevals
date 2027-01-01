"""Synchronous control surface used by ``/api/runs`` and ``/api/evaluate``.

Wraps the :class:`agentevals.storage.repos.RunRepository` with submit
idempotency, list pagination, and the 409 spec-mismatch path. Also exposes
:meth:`RunService.record_eval_run` for the ``/api/evaluate`` path, which
executes synchronously and synthesizes a Run row for visibility in run
history rather than queueing work for the worker.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError

from ..config import EvalParams
from ..runner import RunResult
from ..storage.models import Run, RunAnnotation, RunSpec, RunStatus, TraceTarget
from ..storage.repos import AnnotationRepository, ResultRepository, RunRepository
from .fetcher import validate_trace_id
from .result_builder import build_results, summarize_run_result

logger = logging.getLogger(__name__)


class RunSubmitConflict(Exception):
    """Raised when a re-submission's spec differs from the persisted one.

    The caller (HTTP handler) maps this to ``409 Conflict`` and returns the
    persisted run so the client can reconcile.
    """

    def __init__(self, persisted: Run) -> None:
        super().__init__(f"run {persisted.run_id} already exists with a different spec")
        self.persisted = persisted


class RunIdTaken(Exception):
    """Raised when an evaluation is recorded under a run id another run already holds."""

    def __init__(self, persisted: Run) -> None:
        super().__init__(f"run {persisted.run_id} already exists")
        self.persisted = persisted


class RunService:
    def __init__(
        self, runs: RunRepository, results: ResultRepository, annotations: AnnotationRepository | None = None
    ) -> None:
        self._runs = runs
        self._results = results
        self._annotations = annotations

    async def submit(self, *, run_id: UUID | None, spec: RunSpec) -> Run:
        self._validate_spec(spec)
        run = Run(
            run_id=run_id or uuid4(),
            status=RunStatus.QUEUED,
            spec=spec,
        )
        persisted = await self._runs.create(run)
        if persisted.run_id == run.run_id and persisted.spec != spec:
            raise RunSubmitConflict(persisted)
        return persisted

    @staticmethod
    def _validate_spec(spec: RunSpec) -> None:
        try:
            EvalParams.model_validate(spec.eval_config or {})
        except ValidationError as exc:
            raise ValueError(f"Invalid eval_config: {exc}") from exc
        if spec.target.kind == "http":
            validate_trace_id(spec.target.trace_id or "")

    async def get(self, run_id: UUID) -> Run | None:
        return await self._runs.get(run_id)

    async def list(
        self,
        *,
        status: list[RunStatus] | None = None,
        limit: int = 100,
        before: datetime | None = None,
    ) -> list[Run]:
        return await self._runs.list(status=status, limit=limit, before=before)

    async def list_results(self, run_id: UUID):
        return await self._results.list_by_run(run_id)

    async def list_annotations(self, run_id: UUID) -> list[RunAnnotation]:
        return await self._annotations.list_run_annotations(run_id) if self._annotations else []

    async def cancel(self, run_id: UUID) -> bool:
        return await self._runs.cancel(run_id)

    async def record_eval_run(
        self,
        *,
        params: EvalParams,
        eval_set_dict: dict[str, Any] | None,
        trace_format: str | None,
        upload_filenames: list[str] | None,
        run_result: RunResult,
        run_id: UUID | None = None,
        annotations: list[RunAnnotation] | None = None,
        annotation_warning: str | None = None,
    ) -> Run:
        """Persist a synchronously-completed ``/api/evaluate`` call as a Run
        row plus Result rows, under ``run_id`` when given.

        Builds an ``uploaded`` :class:`TraceTarget` from the request metadata,
        creates a queued run, persists results, then transitions the run to
        a terminal status. Two writes (create + update_status), but the
        public :class:`RunRepository` API stays clean of executor-only
        schema knowledge.

        Raises :class:`RunIdTaken`, writing nothing, when another run holds
        ``run_id``.
        """
        filenames = list(upload_filenames or [])
        target = TraceTarget(
            kind="uploaded",
            trace_format=trace_format if trace_format in ("jaeger-json", "otlp-json") else None,
            trace_count=len(filenames),
            trace_files=filenames,
        )
        spec = RunSpec(
            approach="trace_replay",
            target=target,
            eval_config=params.model_dump(by_alias=False, include=set(EvalParams.model_fields)),
            eval_set=eval_set_dict,
        )

        run_id = run_id or uuid4()
        run = Run(
            run_id=run_id,
            status=RunStatus.QUEUED,
            spec=spec,
            attempt=1,
            worker_id="sync:/api/evaluate",
            started_at=datetime.now(timezone.utc),
        )
        # create() inserts only when the id is free and otherwise returns the run holding it, which
        # never shares this start time.
        persisted = await self._runs.create(run)
        if persisted.started_at != run.started_at:
            raise RunIdTaken(persisted)

        results = build_results(run_id, params, run_result)
        await self._results.upsert_many(run_id, results)
        if annotations:
            try:
                if self._annotations is None:
                    raise RuntimeError("Annotation storage is unavailable")
                await self._annotations.add_run_annotations(run_id, annotations)
            except Exception:
                logger.exception("Failed to copy annotations to run %s; the run is still recorded", run_id)
                message = "Queue annotations could not be saved with this run."
                annotation_warning = f"{annotation_warning} {message}" if annotation_warning else message

        summary = summarize_run_result(run_result)
        if annotation_warning:
            summary["annotation_warning"] = annotation_warning
        if run_result.errors:
            error = "; ".join(run_result.errors[:3])
            await self._runs.update_status(run_id, RunStatus.FAILED, error=error, summary=summary)
            run.status = RunStatus.FAILED
            run.error = error
        else:
            await self._runs.update_status(run_id, RunStatus.SUCCEEDED, summary=summary)
            run.status = RunStatus.SUCCEEDED
        run.summary = summary
        return run
