"""Conversions between the v1alpha1 messages and the Pydantic models."""

from __future__ import annotations

import math
import typing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import grpc
import pytest
from google.adk.evaluation.eval_metrics import ToolTrajectoryCriterion
from google.adk.evaluation.evaluator import EvalStatus
from pydantic import ValidationError

from agentevals.api.rpc import convert
from agentevals.api.rpc.policy import ApiError
from agentevals.api.v1alpha1 import common_pb2, evaluation_pb2, runs_pb2
from agentevals.config import (
    MAX_RUBRIC_ID_LENGTH,
    MAX_RUBRIC_TEXT_LENGTH,
    MAX_RUBRICS_PER_INVOCATION,
    BuiltinMetricDef,
    CodeEvaluatorDef,
    EvalParams,
    GroupBy,
    RemoteEvaluatorDef,
)
from agentevals.run.result_builder import build_results
from agentevals.runner import MetricResult, RunResult, TraceResult, TurnRef
from agentevals.storage.models import Result, ResultStatus, Run, RunSpec, RunStatus, TraceTarget
from agentevals.storage.models import TurnRef as StoredTurnRef

EVALUATION_PROTO = (
    Path(__file__).resolve().parents[2] / "proto" / "agentevals" / "api" / "v1alpha1" / "evaluation.proto"
)


def _proto_values(enum) -> set[int]:
    return {v.number for v in enum.DESCRIPTOR.values if not v.name.endswith("_UNSPECIFIED")}


class TestEnumMaps:
    def test_run_status(self):
        assert set(convert.RUN_STATUS) == set(RunStatus)
        assert set(convert.RUN_STATUS.values()) == _proto_values(runs_pb2.RunStatus)

    def test_result_status(self):
        assert set(convert.RESULT_STATUS) == set(ResultStatus)
        assert set(convert.RESULT_STATUS.values()) == _proto_values(runs_pb2.ResultStatus)

    def test_evaluator_type(self):
        assert set(convert.EVALUATOR_TYPE) == set(typing.get_args(Result.model_fields["evaluator_type"].annotation))
        assert set(convert.EVALUATOR_TYPE.values()) == _proto_values(runs_pb2.EvaluatorType)

    def test_eval_status(self):
        assert set(convert.EVAL_STATUS) == {s.name for s in EvalStatus}
        assert set(convert.EVAL_STATUS.values()) == _proto_values(evaluation_pb2.EvalStatus)

    def test_group_by(self):
        assert set(convert.GROUP_BY) == set(typing.get_args(GroupBy))
        assert set(convert.GROUP_BY.values()) == _proto_values(common_pb2.GroupBy)

    def test_trajectory_match_type(self):
        assert set(convert.TRAJECTORY_MATCH) == {m.name for m in ToolTrajectoryCriterion.MatchType}
        assert set(convert.TRAJECTORY_MATCH.values()) == _proto_values(evaluation_pb2.TrajectoryMatchType)

    def test_trace_format(self):
        [literal, _none] = typing.get_args(TraceTarget.model_fields["trace_format"].annotation)
        assert set(convert.TRACE_FORMAT) == set(typing.get_args(literal))
        assert set(convert.TRACE_FORMAT_FROM_PB) == {v.number for v in common_pb2.TraceFormat.DESCRIPTOR.values}


class TestStruct:
    def test_whole_numbers_come_back_as_ints(self):
        data = {"count": 3, "ratio": 0.25, "nested": [1, {"n": -2}], "flag": True, "none": None}
        back = convert.from_struct(convert.to_struct(data))
        assert back == data
        assert type(back["count"]) is int and type(back["nested"][1]["n"]) is int
        assert type(back["ratio"]) is float and type(back["flag"]) is bool

    def test_values_a_double_cannot_hold_exactly_become_text(self):
        back = convert.from_struct(convert.to_struct({"big": 2**60, "nan": math.nan, "raw": b"\x00\x01"}))
        assert back == {"big": str(2**60), "nan": None, "raw": "AAE="}


class TestEvalParams:
    def test_round_trip(self):
        params = EvalParams(
            evaluators=[
                BuiltinMetricDef(name="tool_trajectory_avg_score", threshold=0.8, trajectory_match_type="IN_ORDER"),
                BuiltinMetricDef(
                    name="final_response_match_v2",
                    judge_model="gemini-2.5-flash",
                    credential_ref="judge",
                    judge_base_url="https://llm.example.com/v1",
                    judge_api_version="",
                ),
                BuiltinMetricDef(name="hallucinations_v1", judge_model="azure/judge", judge_api_version="2024-10-21"),
                CodeEvaluatorDef(name="length", path="evals/length.py", threshold=0.4, timeout=12, config={"max": 3}),
                RemoteEvaluatorDef(name="tone", source="github", ref="evaluators/tone/tone.py"),
            ],
            max_concurrent_traces=2,
            max_concurrent_evals=3,
            group_by="conversation",
        )
        back = convert.eval_params_from_pb(convert.eval_params_to_pb(params))
        assert back == params
        assert type(back.evaluators[3].config["max"]) is int
        assert back.evaluators[0].judge_api_version is None

    def test_unset_fields_keep_their_defaults(self):
        assert convert.eval_params_from_pb(evaluation_pb2.EvalParams()) == EvalParams()

    def test_stored_parameters_with_unknown_keys_still_convert(self):
        stored = {**EvalParams().model_dump(), "trace_files": ["/tmp/x.json"]}
        assert convert.eval_params_from_pb(convert.eval_params_to_pb(stored)) == EvalParams()

    def test_evaluator_needs_a_kind(self):
        with pytest.raises(ApiError) as error:
            convert.eval_params_from_pb(evaluation_pb2.EvalParams(evaluators=[evaluation_pb2.Evaluator()]))
        assert error.value.code == grpc.StatusCode.INVALID_ARGUMENT

    def test_oversized_rubrics_are_refused(self):
        builtin = evaluation_pb2.BuiltinEvaluator(
            name="rubric_based_final_response_quality_v1",
            rubrics=[evaluation_pb2.Rubric(id=f"r{i}", text="t") for i in range(MAX_RUBRICS_PER_INVOCATION + 1)],
        )
        params = evaluation_pb2.EvalParams(evaluators=[evaluation_pb2.Evaluator(builtin=builtin)])
        with pytest.raises(ValidationError, match=f"at most {MAX_RUBRICS_PER_INVOCATION} items"):
            convert.eval_params_from_pb(params)

    def test_rubric_without_an_id_is_named_by_position(self):
        builtin = evaluation_pb2.BuiltinEvaluator(
            name="rubric_based_final_response_quality_v1",
            rubrics=[evaluation_pb2.Rubric(id="french", text="a"), evaluation_pb2.Rubric(text="b")],
        )
        params = convert.eval_params_from_pb(
            evaluation_pb2.EvalParams(evaluators=[evaluation_pb2.Evaluator(builtin=builtin)])
        )
        assert [(r.id, r.text) for r in params.evaluators[0].rubrics] == [("french", "a"), ("rubric_1", "b")]

    def test_rubric_named_by_position_cannot_take_a_sent_id(self):
        builtin = evaluation_pb2.BuiltinEvaluator(
            name="rubric_based_final_response_quality_v1",
            rubrics=[evaluation_pb2.Rubric(id="rubric_1", text="a"), evaluation_pb2.Rubric(text="b")],
        )
        params = evaluation_pb2.EvalParams(evaluators=[evaluation_pb2.Evaluator(builtin=builtin)])
        with pytest.raises(ValidationError, match="Duplicate ids: rubric_1"):
            convert.eval_params_from_pb(params)

    def test_proto_states_the_rubric_limits(self):
        proto = EVALUATION_PROTO.read_text()
        assert f"At most {MAX_RUBRICS_PER_INVOCATION}. The limit" in proto
        assert f"At most {MAX_RUBRIC_ID_LENGTH} characters" in proto
        assert f"At most {MAX_RUBRIC_TEXT_LENGTH} characters" in proto


def _spec(target: TraceTarget) -> RunSpec:
    return RunSpec(
        target=target,
        eval_set={"eval_set_id": "golden", "eval_cases": [{"eval_id": "c1", "conversation": []}]},
        eval_config=EvalParams(max_concurrent_evals=2).model_dump(by_alias=False),
        sinks=[{"kind": "stdout"}, {"kind": "file", "path": "/var/out.ndjson"}],
        context={"headers": {"X-Tenant": "team-a"}},
        credential_refs={"judge": {"kind": "kubernetes", "name": "judge-key", "key": "api_key"}},
    )


class TestRunSpec:
    @pytest.mark.parametrize(
        "target",
        [
            TraceTarget(kind="inline", inline={"resourceSpans": []}, trace_format="otlp-json"),
            TraceTarget(
                kind="http",
                base_url="https://traces.example.com/api",
                trace_id="1dbd779ff94bf24c7b84678a5dc0346c",
                trace_format="jaeger-json",
            ),
        ],
    )
    def test_round_trip(self, target):
        spec = _spec(target)
        assert convert.run_spec_from_pb(convert.run_spec_to_pb(spec)) == spec

    def test_uploaded_target_is_output_only(self):
        spec = convert.run_spec_to_pb(_spec(TraceTarget(kind="uploaded", trace_count=1, trace_files=["a.json"])))
        assert spec.target.uploaded.trace_files == ["a.json"]
        with pytest.raises(ApiError, match="output only"):
            convert.run_spec_from_pb(spec)

    @pytest.mark.parametrize(("content", "message"), [(b"{", "one JSON document"), (b"[]", "JSON object")])
    def test_inline_target_must_be_a_json_object(self, content, message):
        spec = runs_pb2.RunSpec(target=runs_pb2.TraceTarget(inline=common_pb2.TraceDocument(content=content)))
        with pytest.raises(ApiError, match=message):
            convert.run_spec_from_pb(spec)

    def test_target_is_required(self):
        with pytest.raises(ApiError, match="target needs one of"):
            convert.run_spec_from_pb(runs_pb2.RunSpec())

    def test_run_to_pb_redacts(self):
        spec = _spec(TraceTarget(kind="inline", inline={}))
        spec.context["headers"]["Authorization"] = "Bearer qxmark"
        run = Run(run_id=uuid4(), status=RunStatus.QUEUED, spec=spec)
        out = convert.run_to_pb(run)
        assert out.spec.context.headers["Authorization"] == "REDACTED"
        assert b"qxmark" not in out.SerializeToString()
        assert run.spec.context["headers"]["Authorization"] == "Bearer qxmark"

    def test_naive_times_are_utc(self):
        run = Run(run_id=uuid4(), status=RunStatus.QUEUED, spec=_spec(TraceTarget(kind="inline", inline={})))
        run.created_at = datetime(2026, 3, 1, 12, 30)
        assert convert.run_to_pb(run).created_at.ToDatetime(tzinfo=UTC) == datetime(2026, 3, 1, 12, 30, tzinfo=UTC)


class TestResults:
    def test_unscored_invocations_keep_their_position(self):
        result = Result(
            result_id="r1",
            run_id=uuid4(),
            eval_set_item_id="i",
            eval_set_item_name="n",
            evaluator_name="m",
            evaluator_type="code",
            status=ResultStatus.ERRORED,
            score=math.nan,
            per_invocation_scores=[None, 0.5],
            latency_ms=0,
        )
        out = convert.result_to_pb(result)
        assert [i.HasField("score") for i in out.per_invocation] == [False, True]
        assert out.per_invocation[1].score == 0.5
        assert not out.HasField("score")
        assert out.HasField("latency_ms")
        assert (out.evaluator_type, out.status) == (runs_pb2.EVALUATOR_TYPE_CODE, runs_pb2.RESULT_STATUS_ERRORED)

    def test_metric_result_pairs_scores_with_statuses(self):
        metric = MetricResult(
            metric_name="m",
            score=0.0,
            eval_status="FAILED",
            per_invocation_scores=[1.0, None],
            per_invocation_statuses=["PASSED", "NOT_EVALUATED", "FAILED"],
            duration_ms=math.inf,
        )
        out = convert.metric_result_to_pb(metric)
        assert out.HasField("score") and out.score == 0.0
        assert [(i.HasField("score"), i.status) for i in out.per_invocation] == [
            (True, evaluation_pb2.EVAL_STATUS_PASSED),
            (False, evaluation_pb2.EVAL_STATUS_NOT_EVALUATED),
            (False, evaluation_pb2.EVAL_STATUS_FAILED),
        ]
        assert not out.HasField("duration_ms")

    def test_saved_result_carries_case_identity(self):
        """eval_case_id and eval_case_match round-trip through result_to_pb
        distinctly from eval_set_item_id. Older rows with these fields unset
        serialize as empty strings, matching the proto default."""
        result = Result(
            result_id="r1",
            run_id=uuid4(),
            eval_set_item_id="group-xyz",
            eval_set_item_name="group-xyz",
            evaluator_name="m",
            evaluator_type="code",
            status=ResultStatus.PASSED,
            eval_case_id="east",
            eval_case_match="user_text",
        )
        out = convert.result_to_pb(result)
        assert out.eval_case_id == "east"
        assert out.eval_case_match == "user_text"
        assert out.eval_set_item_id == "group-xyz"

        missing = Result(
            result_id="r2",
            run_id=uuid4(),
            eval_set_item_id="group-xyz",
            eval_set_item_name="group-xyz",
            evaluator_name="m",
            evaluator_type="code",
            status=ResultStatus.PASSED,
        )
        out_missing = convert.result_to_pb(missing)
        assert out_missing.eval_case_id == ""
        assert out_missing.eval_case_match == ""

    def test_saved_result_preserves_per_turn_status_and_turn_refs(self):
        """Live-stream vs. saved-row parity on a two-turn case: both paths
        must produce the same per-invocation statuses and turn refs so a
        reader can verify a saved judgment without keeping the stream. This
        reproduces the maintainer's #248 reproducer."""
        refs = [
            TurnRef(
                trace_id=c * 32,
                span_id=c * 16,
                evaluated_trace_id=c * 32,
                evaluated_span_id=c * 16,
            )
            for c in ("1", "2")
        ]
        metric = MetricResult(
            metric_name="check",
            eval_status="FAILED",
            score=0.0,
            per_invocation_scores=[None, 0.0],
            per_invocation_statuses=["NOT_EVALUATED", "FAILED"],
        )
        group = TraceResult(
            trace_id=refs[0].trace_id,
            trace_ids=[r.trace_id for r in refs],
            num_invocations=2,
            turn_refs=refs,
            metric_results=[metric],
        )
        params = EvalParams(evaluators=[CodeEvaluatorDef(name="check", path="./check.py")])

        stream = convert.trace_result_to_pb(group)
        [row] = build_results(uuid4(), params, RunResult(trace_results=[group]))
        saved = convert.result_to_pb(row)

        for calls in (stream.metric_results[0].per_invocation, saved.per_invocation):
            assert not calls[0].HasField("score")
            assert calls[1].HasField("score") and calls[1].score == 0
            assert [c.status for c in calls] == [
                evaluation_pb2.EVAL_STATUS_NOT_EVALUATED,
                evaluation_pb2.EVAL_STATUS_FAILED,
            ]

        assert [t.trace_id for t in saved.turn_refs] == [r.trace_id for r in refs]
        assert [t.span_id for t in saved.turn_refs] == [r.span_id for r in refs]
        assert saved.trace_id == refs[0].trace_id
        # Multi-turn: no single span anchor, so span_id stays empty and turn_refs
        # carries identity for every graded turn.
        assert saved.span_id == ""

    def test_saved_result_stored_turn_refs_serialize(self):
        """A Result built directly (not via build_results) with StoredTurnRef
        entries also serializes cleanly — verifies the storage-side TurnRef
        model is wire-compatible with the proto's TurnRef."""
        result = Result(
            result_id="r1",
            run_id=uuid4(),
            eval_set_item_id="i",
            eval_set_item_name="n",
            evaluator_name="m",
            evaluator_type="code",
            status=ResultStatus.PASSED,
            turn_refs=[
                StoredTurnRef(
                    trace_id="a" * 32,
                    span_id="a" * 16,
                    evaluated_trace_id="a" * 32,
                    evaluated_span_id="a" * 16,
                )
            ],
        )
        out = convert.result_to_pb(result)
        assert len(out.turn_refs) == 1
        assert out.turn_refs[0].trace_id == "a" * 32
