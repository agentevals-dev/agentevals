"""RunService unit tests against memory repos."""

from __future__ import annotations

from uuid import uuid4

import pytest

from agentevals.config import BuiltinMetricDef, EvalParams
from agentevals.run.service import RunIdTaken, RunService, RunSubmitConflict
from agentevals.runner import MetricResult, RunResult, TraceResult
from agentevals.storage.models import RunSpec, RunStatus, TraceTarget
from agentevals.storage.repos.memory import MemoryRepos


def _spec(*, marker: str = "default") -> RunSpec:
    return RunSpec(
        approach="trace_replay",
        target=TraceTarget(kind="inline", inline={"marker": marker}),
    )


@pytest.fixture
def service():
    repos = MemoryRepos.create()
    return RunService(repos.runs, repos.results), repos


class TestRunServiceSubmit:
    async def test_first_submit_creates_run(self, service):
        svc, _ = service
        run = await svc.submit(run_id=None, spec=_spec())
        assert run.run_id is not None
        assert run.status == RunStatus.QUEUED

    async def test_resubmit_with_same_id_and_spec_idempotent(self, service):
        svc, _ = service
        run = await svc.submit(run_id=None, spec=_spec())
        again = await svc.submit(run_id=run.run_id, spec=_spec())
        assert again.run_id == run.run_id

    async def test_resubmit_with_different_spec_raises_conflict(self, service):
        """409 path: re-submitting an existing run_id with a different spec
        must NOT overwrite the persisted row, and must surface the persisted
        spec to the caller for reconciliation."""
        svc, _ = service
        run = await svc.submit(run_id=None, spec=_spec(marker="A"))
        with pytest.raises(RunSubmitConflict) as excinfo:
            await svc.submit(run_id=run.run_id, spec=_spec(marker="B"))
        # The persisted spec attached to the exception should be the original
        assert excinfo.value.persisted.spec.target.inline == {"marker": "A"}

    async def test_explicit_run_id_honored(self, service):
        svc, _ = service
        run_id = uuid4()
        run = await svc.submit(run_id=run_id, spec=_spec())
        assert run.run_id == run_id


class TestRunServiceQueries:
    async def test_get_returns_none_for_unknown(self, service):
        svc, _ = service
        assert await svc.get(uuid4()) is None

    async def test_list_returns_empty_initially(self, service):
        svc, _ = service
        assert await svc.list() == []

    async def test_list_after_submit(self, service):
        svc, _ = service
        await svc.submit(run_id=None, spec=_spec())
        await svc.submit(run_id=None, spec=_spec())
        runs = await svc.list()
        assert len(runs) == 2

    async def test_cancel_unknown_run_returns_false(self, service):
        svc, _ = service
        assert await svc.cancel(uuid4()) is False


class TestRecordEvalRun:
    """/api/evaluate synchronously persists runs + results."""

    def _params(self) -> EvalParams:
        return EvalParams(evaluators=[BuiltinMetricDef(name="m1")])

    def _run_result(self, *, errors=None, metrics=None) -> RunResult:
        return RunResult(
            trace_results=[
                TraceResult(
                    trace_id="trace-1",
                    num_invocations=1,
                    metric_results=metrics or [MetricResult(metric_name="m1", eval_status="PASSED", score=0.9)],
                )
            ],
            errors=errors or [],
        )

    async def _record(self, svc, **overrides):
        kwargs = dict(
            params=self._params(),
            eval_set_dict=None,
            trace_format=None,
            upload_filenames=["trace-1.json"],
            run_result=self._run_result(),
        )
        kwargs.update(overrides)
        return await svc.record_eval_run(**kwargs)

    async def test_persists_run_as_succeeded_when_no_errors(self, service):
        svc, repos = service
        run = await self._record(svc)
        assert run.status == RunStatus.SUCCEEDED
        listed = await repos.runs.list()
        assert len(listed) == 1
        assert listed[0].status == RunStatus.SUCCEEDED
        assert listed[0].spec.target.kind == "uploaded"
        assert listed[0].spec.target.trace_files == ["trace-1.json"]

    async def test_persists_run_as_failed_when_errors_present(self, service):
        svc, repos = service
        run = await self._record(svc, run_result=self._run_result(errors=["loader failed"]))
        assert run.status == RunStatus.FAILED
        assert run.error and "loader failed" in run.error
        listed = await repos.runs.list()
        assert listed[0].status == RunStatus.FAILED

    async def test_persists_result_rows(self, service):
        svc, repos = service
        run = await self._record(svc)
        results = await repos.results.list_by_run(run.run_id)
        assert len(results) == 1
        assert results[0].evaluator_name == "m1"

    async def test_summary_attached_to_run(self, service):
        svc, _ = service
        run = await self._record(
            svc,
            run_result=self._run_result(
                metrics=[
                    MetricResult(metric_name="m1", eval_status="PASSED"),
                    MetricResult(metric_name="m2", eval_status="FAILED"),
                ]
            ),
        )
        assert run.summary is not None
        assert run.summary["result_counts"]["passed"] == 1
        assert run.summary["result_counts"]["failed"] == 1

    async def test_each_call_creates_distinct_run(self, service):
        svc, repos = service
        a = await self._record(svc)
        b = await self._record(svc)
        assert a.run_id != b.run_id
        assert len(await repos.runs.list()) == 2

    async def test_a_given_run_id_is_used(self, service):
        svc, _ = service
        run_id = uuid4()
        assert (await self._record(svc, run_id=run_id)).run_id == run_id

    @pytest.mark.parametrize("taken_by", ["submitted run", "recorded evaluation"])
    async def test_a_run_id_already_taken_is_refused_and_the_run_left_alone(self, service, taken_by):
        svc, repos = service
        if taken_by == "submitted run":
            existing = await svc.submit(run_id=None, spec=_spec())
        else:
            existing = await self._record(svc)
        before = await repos.results.list_by_run(existing.run_id)
        with pytest.raises(RunIdTaken):
            await self._record(svc, run_id=existing.run_id, run_result=self._run_result(errors=["other"]))
        assert await repos.runs.get(existing.run_id) == existing
        assert await repos.results.list_by_run(existing.run_id) == before

    async def test_persisted_run_has_attempt_and_started_at(self, service):
        """Regression: PostgresRunRepository.create previously hardcoded
        attempt=0 and silently dropped started_at, so the persisted row was
        out of sync with the in-memory Run returned by record_eval_run.
        Re-fetching via the repo must round-trip both fields verbatim."""
        svc, repos = service
        run = await self._record(svc)
        fetched = await repos.runs.get(run.run_id)
        assert fetched is not None
        assert fetched.attempt == 1
        assert fetched.started_at is not None
        assert fetched.finished_at is not None
        assert fetched.summary is not None

    @pytest.mark.parametrize("order", ["control", "worker_first", "worker_last"])
    async def test_worker_never_claims_synchronous_eval_run(self, service, order):
        """Regression for #355: record_eval_run must insert directly in terminal
        status so an async worker polling concurrently cannot claim it and
        corrupt attempt count, status, or error."""
        from datetime import timedelta
        from unittest.mock import patch

        from agentevals.run.worker import AsyncRunWorker
        from agentevals.storage.config import StorageSettings
        from agentevals.storage.models import ResultStatus

        svc, repos = service
        settings = StorageSettings()
        worker = AsyncRunWorker(runs=repos.runs, results=repos.results, settings=settings)
        orig_upsert = repos.results.upsert_many
        claimed_job = None
        seen_during_upsert = None

        async def interleave(run_id, rows):
            nonlocal claimed_job, seen_during_upsert
            seen_during_upsert = await repos.runs.get(run_id)
            if order != "control":
                claimed_job = await repos.runs.claim_next(
                    worker_id="worker-1",
                    lease=timedelta(seconds=settings.lease_s),
                    max_attempts=settings.max_run_attempts,
                )
                if claimed_job and order == "worker_first":
                    await worker._execute(claimed_job, "worker-1")
            await orig_upsert(run_id, rows)

        with patch.object(repos.results, "upsert_many", interleave):
            run = await self._record(svc)

        if claimed_job and order == "worker_last":
            await worker._execute(claimed_job, "worker-1")

        assert seen_during_upsert is not None
        assert seen_during_upsert.status == RunStatus.SUCCEEDED
        assert claimed_job is None

        saved = await svc.get(run.run_id)
        assert saved is not None
        assert saved.attempt == 1
        assert saved.status == RunStatus.SUCCEEDED
        assert saved.error is None
        assert saved.finished_at is not None

        [row] = await svc.list_results(run.run_id)
        assert row.status == ResultStatus.PASSED

    async def test_worker_never_claims_failed_synchronous_eval_run(self, service):
        from datetime import timedelta
        from unittest.mock import patch

        svc, repos = service
        orig_upsert = repos.results.upsert_many
        claimed_job = None

        async def interleave(run_id, rows):
            nonlocal claimed_job
            claimed_job = await repos.runs.claim_next(
                worker_id="worker-1",
                lease=timedelta(seconds=30),
                max_attempts=3,
            )
            await orig_upsert(run_id, rows)

        with patch.object(repos.results, "upsert_many", interleave):
            run = await self._record(svc, run_result=self._run_result(errors=["eval failed"]))

        assert claimed_job is None
        saved = await svc.get(run.run_id)
        assert saved is not None
        assert saved.attempt == 1
        assert saved.status == RunStatus.FAILED
        assert saved.error == "eval failed"
        assert saved.finished_at is not None
