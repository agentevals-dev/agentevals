"""The public path for rubric_based_* metrics: rubrics in the eval config,
on the matched eval case and on its invocations, resolved the way ADK's own
eval service resolves them, with per-rubric scores in the result."""

from __future__ import annotations

import asyncio
import json
import re
import textwrap
from collections.abc import AsyncGenerator

import pytest
from google.adk.evaluation.eval_case import EvalCase, Invocation
from google.adk.evaluation.eval_rubrics import Rubric, RubricContent, RubricScore
from google.adk.evaluation.eval_set import EvalSet
from google.adk.evaluation.evaluator import EvalStatus, EvaluationResult, PerInvocationResult
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types

from agentevals import builtin_metrics
from agentevals.adk_bridge import criterion_rubrics, expected_from_case
from agentevals.builtin_metrics import (
    attach_case_rubrics,
    build_eval_metric,
    evaluate_builtin_metric,
    extract_rubric_details,
    to_rubric_objects,
)
from agentevals.config import (
    MAX_RUBRIC_ID_LENGTH,
    MAX_RUBRIC_TEXT_LENGTH,
    MAX_RUBRICS_PER_INVOCATION,
    RUBRIC_METRIC_TYPES,
    BuiltinMetricDef,
    RubricDef,
    apply_builtin_overrides,
)
from agentevals.custom_evaluators import evaluate_custom_evaluator
from agentevals.eval_config_loader import load_eval_config
from agentevals.genai.extract import extract_conversation
from agentevals.runner import EvalRunConfig, run_evaluation
from otel.builders import request, span
from test_runner import _make_eval_set_json, _make_tool_trace

METRIC = "rubric_based_final_response_quality_v1"


def _rubric(rubric_id: str, text: str = "a statement", rubric_type: str | None = None) -> Rubric:
    return Rubric(rubric_id=rubric_id, rubric_content=RubricContent(text_property=text), type=rubric_type)


def _invocation(text: str = "hi", rubrics: list[Rubric] | None = None) -> Invocation:
    return Invocation(
        invocation_id=text,
        user_content=genai_types.Content(role="user", parts=[genai_types.Part(text=text)]),
        final_response=genai_types.Content(role="model", parts=[genai_types.Part(text="ok")]),
        rubrics=rubrics,
    )


class TestConfig:
    def test_rubrics_accept_mappings_and_strings(self):
        metric = BuiltinMetricDef.model_validate(
            {
                "name": METRIC,
                "type": "builtin",
                "rubrics": [{"id": "grounded", "text": "No invented cause."}, "Uses the latest correction."],
            }
        )
        assert [(r.id, r.text) for r in metric.rubrics] == [
            ("grounded", "No invented cause."),
            ("rubric_1", "Uses the latest correction."),
        ]
        assert criterion_rubrics(metric.rubrics)[0].type is None

    @pytest.mark.parametrize(
        ("rubrics", "message"),
        [
            ([{"id": "a", "text": "one"}, {"id": "a", "text": "two"}], "unique"),
            (["  "], "blank"),
            ("not a list", "must be a list"),
            ([{"id": "a"}], "text"),
            ([{"id": "a", "text": "one", "weight": 2}], "weight"),
            ([{"id": "a", "text": "one", "type": "FINAL_RESPONSE_QUALITY"}], "type"),
            ([{"id": "  ", "text": "one"}], "blank"),
        ],
    )
    def test_malformed_rubrics_are_refused(self, rubrics, message):
        with pytest.raises(ValueError, match=message):
            BuiltinMetricDef.model_validate({"name": METRIC, "type": "builtin", "rubrics": rubrics})

    @pytest.mark.parametrize(
        ("rubrics", "message"),
        [
            (
                [f"rule {i}" for i in range(MAX_RUBRICS_PER_INVOCATION + 1)],
                f"rubrics\n  List should have at most {MAX_RUBRICS_PER_INVOCATION} items",
            ),
            (
                [{"id": "long", "text": "x" * (MAX_RUBRIC_TEXT_LENGTH + 1)}],
                f"rubrics.0.text\n  String should have at most {MAX_RUBRIC_TEXT_LENGTH} characters",
            ),
            (
                [{"id": "x" * (MAX_RUBRIC_ID_LENGTH + 1), "text": "one"}],
                f"rubrics.0.id\n  String should have at most {MAX_RUBRIC_ID_LENGTH} characters",
            ),
        ],
    )
    def test_oversized_rubrics_are_refused_with_the_field_and_limit(self, rubrics, message):
        with pytest.raises(ValueError, match=message):
            BuiltinMetricDef.model_validate({"name": METRIC, "type": "builtin", "rubrics": rubrics})

    def test_rubrics_at_the_limits_are_accepted(self):
        rubrics = [{"id": f"r{i}", "text": "x" * MAX_RUBRIC_TEXT_LENGTH} for i in range(MAX_RUBRICS_PER_INVOCATION - 1)]
        rubrics.append({"id": "x" * MAX_RUBRIC_ID_LENGTH, "text": "t"})
        metric = BuiltinMetricDef.model_validate({"name": METRIC, "type": "builtin", "rubrics": rubrics})
        assert len(metric.rubrics) == MAX_RUBRICS_PER_INVOCATION

    def test_rubrics_survive_run_level_overrides(self):
        metric = BuiltinMetricDef(name=METRIC, rubrics=[RubricDef(id="a", text="t")])
        (updated,) = apply_builtin_overrides([metric], judge_model="gemini-2.5-flash", threshold=0.9)
        assert updated.judge_model == "gemini-2.5-flash"
        assert [r.id for r in updated.rubrics] == ["a"]

    def test_loader_reads_rubrics_from_yaml(self, tmp_path):
        config_file = tmp_path / "eval_config.yaml"
        config_file.write_text(
            textwrap.dedent(
                f"""
                evaluators:
                  - name: {METRIC}
                    type: builtin
                    judge_model: gemini-2.5-flash
                    rubrics:
                      - id: corrected_value_wins
                        text: The response uses the operator's latest correction.
                      - The response states no root cause the conversation did not establish.
                """
            ),
            encoding="utf-8",
        )
        (metric,) = load_eval_config(config_file).evaluators
        assert isinstance(metric, BuiltinMetricDef)
        assert [r.id for r in metric.rubrics] == ["corrected_value_wins", "rubric_1"]


class TestCriterion:
    def test_strings_and_objects_both_reach_the_criterion(self):
        metric = build_eval_metric(METRIC, "gemini-2.5-flash", 0.5, rubrics=["plain", _rubric("named", "typed")])
        rubrics = metric.criterion.rubrics
        assert [(r.rubric_id, r.rubric_content.text_property) for r in rubrics] == [
            ("rubric_0", "plain"),
            ("named", "typed"),
        ]
        assert to_rubric_objects(None) == []


class TestCaseRubrics:
    def test_case_rubrics_reach_every_invocation_without_defaulting_type(self):
        actual = [_invocation("a"), _invocation("b")]
        attached, warnings = attach_case_rubrics(METRIC, actual, None, [_rubric("case")])
        for inv in attached:
            (rubric,) = inv.rubrics
            assert (rubric.rubric_id, rubric.type) == ("case", None)
        assert warnings == ["eval case rubric 'case' ignored: type None; metric requires 'FINAL_RESPONSE_QUALITY'"]
        # The originals are untouched.
        assert all(inv.rubrics is None for inv in actual)

    def test_invocation_rubrics_apply_at_their_position_and_keep_their_type(self):
        actual = [_invocation("a"), _invocation("b")]
        expected = [_invocation("a", [_rubric("first", rubric_type="CUSTOM")]), _invocation("b")]
        attached, warnings = attach_case_rubrics(METRIC, actual, expected, None)
        assert [(r.rubric_id, r.type) for r in attached[0].rubrics] == [("first", "CUSTOM")]
        assert attached[1].rubrics == []
        assert warnings == []

    def test_a_duplicate_id_between_case_and_invocation_is_an_error(self):
        actual = [_invocation("a")]
        expected = [_invocation("a", [_rubric("dup", rubric_type="FINAL_RESPONSE_QUALITY")])]
        with pytest.raises(ValueError, match="distinct"):
            attach_case_rubrics(METRIC, actual, expected, [_rubric("dup", rubric_type="FINAL_RESPONSE_QUALITY")])

    @pytest.mark.parametrize("rubric_type", [None, "TOOL_USE_QUALITY"])
    def test_dropped_rubrics_are_reported_before_judge_construction(self, monkeypatch, rubric_type):
        def unexpected(*args):
            pytest.fail("Judge must not be constructed without an applicable rubric")

        monkeypatch.setattr(builtin_metrics, "get_evaluator", unexpected)
        result = asyncio.run(
            evaluate_builtin_metric(
                METRIC,
                [_invocation("a")],
                None,
                "gemini-2.5-flash",
                0.5,
                case_rubrics=[_rubric("dropped", rubric_type=rubric_type)],
            )
        )
        assert result.score is None and result.eval_status == "NOT_EVALUATED"
        assert "requires rubrics" in result.error
        if rubric_type is None:
            assert "eval case rubric 'dropped' ignored" in result.details["warnings"][0]
        else:
            assert result.details is None

    def test_missing_later_turn_rubrics_prevents_partial_judging(self, monkeypatch):
        monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda *args: pytest.fail("Partial judge call"))
        result = asyncio.run(
            evaluate_builtin_metric(
                METRIC,
                [_invocation("a"), _invocation("b")],
                [_invocation("a", [_rubric("first", rubric_type="FINAL_RESPONSE_QUALITY")]), _invocation("b")],
                "gemini-2.5-flash",
                0.5,
            )
        )
        assert result.score is None and "invocations [1]" in result.error

    def test_duplicate_between_criterion_and_case_is_rejected(self):
        with pytest.raises(ValueError, match="distinct"):
            attach_case_rubrics(
                METRIC,
                [_invocation()],
                None,
                [_rubric("same", rubric_type="FINAL_RESPONSE_QUALITY")],
                [_rubric("same")],
            )

    def test_a_rubric_metric_without_any_rubric_is_an_error_before_any_judge_call(self):
        result = asyncio.run(
            evaluate_builtin_metric(
                METRIC,
                [_invocation("a")],
                None,
                judge_model="gemini-2.5-flash",
                threshold=0.5,
            )
        )
        assert result.score is None
        assert "requires rubrics" in result.error

    def test_the_dispatch_passes_config_and_case_rubrics(self, monkeypatch):
        seen = {}

        async def fake(**kwargs):
            seen.update(kwargs)
            from agentevals.runner import MetricResult

            return MetricResult(metric_name=kwargs["metric_name"], score=1.0, eval_status="PASSED")

        monkeypatch.setattr(builtin_metrics, "evaluate_builtin_metric", fake)
        case = EvalCase(eval_id="c", conversation=[_invocation("a")], rubrics=[_rubric("case")])
        metric = BuiltinMetricDef(name=METRIC, rubrics=[RubricDef(id="cfg", text="t")])
        actual = extract_conversation([_make_tool_trace([])])
        asyncio.run(evaluate_custom_evaluator(metric, actual, expected_from_case(case)))
        assert [r.rubric_id for r in seen["rubrics"]] == ["cfg"]
        assert seen["rubrics"][0].type is None
        assert [r.rubric_id for r in seen["case_rubrics"]] == ["case"]


class TestPublicPath:
    @pytest.mark.parametrize("ends_at_clarification", [False, True])
    def test_clarification_and_completion_properties_keep_their_authored_turn(
        self, tmp_path, monkeypatch, ends_at_clarification
    ):
        turns = [
            ("Draft a booking.", "Which destination?", "asks-destination"),
            ("Paris.", "What date?", "asks-date"),
            ("Friday; actually Lyon.", "Draft booking for Lyon on Friday.", "uses-latest-destination"),
        ]
        if ends_at_clarification:
            turns = turns[:1]
        spans = [
            span(
                span_id=f"{index + 1:016x}",
                start=(index + 1) * 1000,
                end=(index + 1) * 1000 + 100,
                attrs={
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.agent.name": "booking-assistant",
                    "gen_ai.conversation.id": "booking-conversation",
                    "gen_ai.input.messages": json.dumps(
                        [{"role": "user", "parts": [{"type": "text", "content": question}]}]
                    ),
                    "gen_ai.output.messages": json.dumps(
                        [{"role": "assistant", "parts": [{"type": "text", "content": answer}]}]
                    ),
                },
            )
            for index, (question, answer, _) in enumerate(turns)
        ]
        trace_path = tmp_path / "trace.json"
        trace_path.write_text(json.dumps(request(spans)))
        golden = {
            "eval_set_id": "booking",
            "eval_cases": [
                {
                    "eval_id": "booking-case",
                    "rubrics": [
                        _rubric(
                            "every-turn",
                            "Keeps a clear distinction between a question and a completed draft.",
                            "FINAL_RESPONSE_QUALITY",
                        ).model_dump()
                    ],
                    "conversation": [
                        {
                            "invocation_id": f"expected-{index}",
                            "user_content": {"role": "user", "parts": [{"text": question}]},
                            "final_response": {"role": "model", "parts": [{"text": answer}]},
                            "rubrics": [_rubric(key, answer, "FINAL_RESPONSE_QUALITY").model_dump()],
                        }
                        for index, (question, answer, key) in enumerate(turns)
                    ],
                }
            ],
        }
        golden_path = tmp_path / "golden.json"
        golden_path.write_text(json.dumps(golden))

        class Evaluator:
            async def evaluate_invocations(self, actual_invocations, expected_invocations):
                assert len(actual_invocations) == len(turns)
                results = []
                for index, (actual, expected) in enumerate(zip(actual_invocations, expected_invocations, strict=True)):
                    key = turns[index][2]
                    assert [r.rubric_id for r in actual.rubrics] == ["every-turn", key]
                    assert expected.final_response.parts[0].text == turns[index][1]
                    results.append(
                        PerInvocationResult(
                            actual_invocation=actual,
                            score=1.0,
                            eval_status=EvalStatus.PASSED,
                            rubric_scores=[
                                RubricScore(rubric_id=property_id, score=1.0, rationale="Synthetic observed property.")
                                for property_id in ("every-turn", key)
                            ],
                        )
                    )
                return EvaluationResult(
                    overall_score=1.0, overall_eval_status=EvalStatus.PASSED, per_invocation_results=results
                )

        monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda metric: Evaluator())
        result = asyncio.run(
            run_evaluation(
                EvalRunConfig(
                    trace_files=[str(trace_path)],
                    eval_set_file=str(golden_path),
                    group_by="conversation",
                    evaluators=[BuiltinMetricDef(name=METRIC)],
                )
            )
        )
        payload = json.loads(result.model_dump_json(by_alias=True))
        (trace,) = payload["traceResults"]
        assert trace["numInvocations"] == len(turns)
        assert trace["evalCaseId"] == "booking-case"
        details = trace["metricResults"][0]["details"]["per_invocation"]
        assert [item["invocation_id"] for item in details] == [ref["spanId"] for ref in trace["turnRefs"]]
        assert [[prop["rubric_id"] for prop in item["rubric_scores"]] for item in details] == [
            ["every-turn", key] for _, _, key in turns
        ]

    @pytest.mark.parametrize(
        ("metric_name", "rubric_type"),
        [(METRIC, "FINAL_RESPONSE_QUALITY"), ("rubric_based_tool_use_quality_v1", "TOOL_USE_QUALITY")],
    )
    @pytest.mark.parametrize("score", [0.0, 1.0, None])
    def test_authored_properties_survive_matching_and_serialization(
        self, tmp_path, monkeypatch, metric_name, rubric_type, score
    ):
        class Evaluator:
            async def evaluate_invocations(self, actual_invocations, expected_invocations):
                actual = actual_invocations[0]
                assert actual.app_details.agent_details
                assert [(r.rubric_id, r.type) for r in actual.rubrics] == [
                    ("case", rubric_type),
                    ("ignored", None),
                    ("turn", rubric_type),
                ]
                status = (
                    EvalStatus.NOT_EVALUATED if score is None else EvalStatus.PASSED if score else EvalStatus.FAILED
                )
                scores = [
                    RubricScore(rubric_id=key, score=score, rationale="observed synthetic evidence")
                    for key in ("cfg", "case", "turn")
                ]
                return EvaluationResult(
                    overall_score=score,
                    overall_eval_status=status,
                    per_invocation_results=[
                        PerInvocationResult(
                            actual_invocation=actual, score=score, eval_status=status, rubric_scores=scores
                        )
                    ],
                    overall_rubric_scores=scores,
                )

        def factory(metric):
            assert [r.rubric_id for r in metric.criterion.rubrics] == ["cfg"]
            return Evaluator()

        monkeypatch.setattr(builtin_metrics, "get_evaluator", factory)
        from agentevals.otel.encode import encode_traces

        trace_path = tmp_path / "trace.json"
        trace_path.write_text(json.dumps(encode_traces([_make_tool_trace(["lookup"])])))
        golden = _make_eval_set_json(["lookup"])
        case = golden["eval_cases"][0]
        case["eval_id"] = "matched-case"
        case["rubrics"] = [_rubric("case", rubric_type=rubric_type).model_dump(), _rubric("ignored").model_dump()]
        case["conversation"][0]["rubrics"] = [_rubric("turn", rubric_type=rubric_type).model_dump()]
        unrelated = json.loads(json.dumps(case))
        unrelated["eval_id"] = "unrelated"
        unrelated["conversation"][0]["user_content"]["parts"][0]["text"] = "other question"
        golden["eval_cases"].insert(0, unrelated)
        golden_path = tmp_path / "golden.json"
        golden_path.write_text(json.dumps(golden))
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            f"evaluators:\n  - name: {metric_name}\n    type: builtin\n    rubrics:\n      - id: cfg\n        text: Uses captured evidence.\n"
        )
        config = load_eval_config(config_path)
        result = asyncio.run(
            run_evaluation(
                EvalRunConfig(
                    trace_files=[str(trace_path)], eval_set_file=str(golden_path), evaluators=config.evaluators
                )
            )
        )
        payload = json.loads(result.model_dump_json(by_alias=True))
        trace = payload["traceResults"][0]
        metric = trace["metricResults"][0]
        assert trace["evalCaseId"] == "matched-case"
        assert metric["score"] == score
        assert metric["evalStatus"] == ("NOT_EVALUATED" if score is None else "PASSED" if score else "FAILED")
        details = metric["details"]
        assert details["per_invocation"][0]["invocation_id"] == trace["turnRefs"][0]["spanId"]
        assert [
            (r["rubric_id"], r["score"], r["rationale"]) for r in details["per_invocation"][0]["rubric_scores"]
        ] == [(key, score, "observed synthetic evidence") for key in ("cfg", "case", "turn")]
        assert "eval case rubric 'ignored' ignored" in details["warnings"][0]


CONVERSATION_METRIC = "rubric_based_multi_turn_trajectory_quality_v1"


class _EchoJudge(BaseLlm):
    """Records each prompt and answers yes to every property it was shown."""

    prompts: list[str] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        prompt = llm_request.contents[0].parts[0].text
        self.prompts.append(prompt)
        text = "\n\n".join(
            f"ID: {rubric_id}\nProperty: p\nRationale: r\nVerdict: yes" for rubric_id in _judged_ids(prompt)
        )
        yield LlmResponse(content=genai_types.Content(role="model", parts=[genai_types.Part(text=text)]))


def _judged_ids(prompt: str) -> list[str]:
    properties = prompt.rsplit("<properties>", 1)[1].split("</properties>", 1)[0]
    if "[id: " in properties:  # the per-turn metrics list properties as bullets, not JSON
        return re.findall(r"\[id: ([^\]]+)\]", properties)
    return [rubric["id"] for rubric in json.loads(properties)]


def _run_with_echo_judge(monkeypatch, expected, case_rubrics=None, rubrics=None, metric=CONVERSATION_METRIC):
    judge = _EchoJudge(model="echo-judge", prompts=[])
    get_evaluator = builtin_metrics.get_evaluator

    def with_echo_judge(metric):
        evaluator = get_evaluator(metric)
        evaluator._judge_model = judge
        return evaluator

    monkeypatch.setattr(builtin_metrics, "get_evaluator", with_echo_judge)
    actual = [_invocation(inv.invocation_id) for inv in expected]
    result = asyncio.run(
        evaluate_builtin_metric(metric, actual, expected, None, 0.5, rubrics=rubrics, case_rubrics=case_rubrics)
    )
    return result, judge.prompts


class TestConversationRubrics:
    def test_config_accepts_rubrics(self):
        metric = BuiltinMetricDef.model_validate(
            {"name": CONVERSATION_METRIC, "type": "builtin", "rubrics": ["Remembers the user's name."]}
        )
        assert [r.id for r in metric.rubrics] == ["rubric_0"]

    def test_only_the_last_turn_needs_a_rubric_and_the_judge_sees_every_turn(self, monkeypatch):
        expected = [_invocation("first"), _invocation("second", [_rubric("final", rubric_type="TRAJECTORY_QUALITY")])]

        result, prompts = _run_with_echo_judge(monkeypatch, expected)

        assert result.error is None
        assert result.per_invocation_statuses == ["NOT_EVALUATED", "PASSED"]
        assert result.per_invocation_scores == [None, 1.0]
        assert prompts
        for prompt in prompts:
            assert "USER TURN 1: first" in prompt and "USER TURN 2: second" in prompt
            assert _judged_ids(prompt) == ["final"]

    def test_earlier_turn_rubrics_are_reported_and_never_judged(self, monkeypatch):
        expected = [
            _invocation("first", [_rubric("early", rubric_type="TRAJECTORY_QUALITY")]),
            _invocation("second", [_rubric("final", rubric_type="TRAJECTORY_QUALITY")]),
        ]

        result, prompts = _run_with_echo_judge(
            monkeypatch, expected, case_rubrics=[_rubric("case", rubric_type="TRAJECTORY_QUALITY")]
        )

        assert result.error is None
        assert result.details["warnings"] == [
            "expected invocation 0 rubric 'early' ignored: metric judges the conversation once, "
            "with the rubrics of its last invocation"
        ]
        assert prompts
        assert all(sorted(_judged_ids(prompt)) == ["case", "final"] for prompt in prompts)

    def test_a_last_turn_without_a_rubric_is_an_error_before_any_judge_call(self, monkeypatch):
        monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda *args: pytest.fail("Judge call"))
        result = asyncio.run(
            evaluate_builtin_metric(
                CONVERSATION_METRIC,
                [_invocation("first"), _invocation("second")],
                [_invocation("first", [_rubric("early", rubric_type="TRAJECTORY_QUALITY")]), _invocation("second")],
                "gemini-2.5-flash",
                0.5,
            )
        )
        assert result.score is None and "invocations [1]" in result.error

    def test_a_duplicate_id_on_an_earlier_turn_is_an_error_as_in_adk(self):
        expected = [_invocation("first", [_rubric("dup", rubric_type="TRAJECTORY_QUALITY")]), _invocation("second")]
        with pytest.raises(ValueError, match="distinct"):
            attach_case_rubrics(
                CONVERSATION_METRIC,
                [_invocation("first"), _invocation("second")],
                expected,
                [_rubric("dup", rubric_type="TRAJECTORY_QUALITY")],
            )


class TestDetails:
    def test_per_rubric_scores_are_reported_per_invocation_and_overall(self):
        actual = _invocation("a")
        result = EvaluationResult(
            overall_score=0.5,
            overall_eval_status=EvalStatus.FAILED,
            per_invocation_results=[
                PerInvocationResult(
                    actual_invocation=actual,
                    score=0.5,
                    eval_status=EvalStatus.FAILED,
                    rubric_scores=[
                        RubricScore(rubric_id="grounded", score=1.0, rationale="no cause was invented"),
                        RubricScore(rubric_id="corrected", score=0.0, rationale="the stale value is current"),
                    ],
                )
            ],
            overall_rubric_scores=[
                RubricScore(rubric_id="grounded", score=1.0),
                RubricScore(rubric_id="corrected", score=0.0),
            ],
        )
        details = extract_rubric_details(result)
        assert details["per_invocation"] == [
            {
                "invocation_id": "a",
                "rubric_scores": [
                    {"rubric_id": "grounded", "rubric_text": "", "score": 1.0, "rationale": "no cause was invented"},
                    {
                        "rubric_id": "corrected",
                        "rubric_text": "",
                        "score": 0.0,
                        "rationale": "the stale value is current",
                    },
                ],
            }
        ]
        assert [r["rubric_id"] for r in details["overall_rubric_scores"]] == ["grounded", "corrected"]
        assert "warnings" not in details

    def test_rubric_text_comes_from_metric_case_and_invocation_rubrics(self, monkeypatch):
        expected = [
            _invocation("first"),
            _invocation(
                "second",
                [
                    _rubric("final", "Confirms the booking.", "TRAJECTORY_QUALITY"),
                    _rubric("rubric_0", "A tool-use property this metric ignores.", "TOOL_USE_QUALITY"),
                ],
            ),
        ]

        result, _ = _run_with_echo_judge(
            monkeypatch,
            expected,
            case_rubrics=[_rubric("case", "Keeps the user's dates.", "TRAJECTORY_QUALITY")],
            rubrics=["Stays polite."],
        )

        assert result.error is None
        texts = {"rubric_0": "Stays polite.", "case": "Keeps the user's dates.", "final": "Confirms the booking."}
        (judged,) = [inv for inv in result.details["per_invocation"] if inv["rubric_scores"]]
        assert {s["rubric_id"]: s["rubric_text"] for s in judged["rubric_scores"]} == texts
        assert {s["rubric_id"]: s["rubric_text"] for s in result.details["overall_rubric_scores"]} == texts

    def test_each_turn_keeps_the_scores_of_its_own_rubrics(self, monkeypatch):
        # ADK before 2.15 matched every turn's scores to the last turn's rubrics and dropped the rest.
        expected = [
            _invocation("first", [_rubric("names", "Names the release.", "FINAL_RESPONSE_QUALITY")]),
            _invocation("second", [_rubric("version", "Gives the chart version.", "FINAL_RESPONSE_QUALITY")]),
        ]

        result, _ = _run_with_echo_judge(monkeypatch, expected, metric=METRIC)

        assert result.error is None
        assert [
            [(s["rubric_id"], s["score"]) for s in inv["rubric_scores"]] for inv in result.details["per_invocation"]
        ] == [
            [("names", 1.0)],
            [("version", 1.0)],
        ]

    def test_overall_rubric_text_is_empty_when_invocations_disagree(self):
        def judged(invocation_id, text):
            return PerInvocationResult(
                actual_invocation=_invocation(invocation_id, [_rubric("same", text, "FINAL_RESPONSE_QUALITY")]),
                score=1.0,
                eval_status=EvalStatus.PASSED,
                rubric_scores=[RubricScore(rubric_id="same", score=1.0)],
            )

        result = EvaluationResult(
            overall_score=1.0,
            overall_eval_status=EvalStatus.PASSED,
            per_invocation_results=[judged("a", "First wording."), judged("b", "Second wording.")],
            overall_rubric_scores=[RubricScore(rubric_id="same", score=1.0)],
        )
        details = extract_rubric_details(result, rubric_type="FINAL_RESPONSE_QUALITY")
        assert [inv["rubric_scores"][0]["rubric_text"] for inv in details["per_invocation"]] == [
            "First wording.",
            "Second wording.",
        ]
        assert details["overall_rubric_scores"][0]["rubric_text"] == ""
        assert details["warnings"] == [
            "rubric 'same' has different text on the judged invocations, so its overall rubric_text is empty"
        ]

    def test_overall_rubric_text_comes_from_the_judged_turn_only(self, monkeypatch):
        expected = [
            _invocation("first", [_rubric("final", "Old wording.", "TRAJECTORY_QUALITY")]),
            _invocation("second", [_rubric("final", "Confirms the booking.", "TRAJECTORY_QUALITY")]),
        ]

        result, _ = _run_with_echo_judge(monkeypatch, expected)

        assert result.error is None
        assert [s["rubric_text"] for s in result.details["overall_rubric_scores"]] == ["Confirms the booking."]

    def test_scores_of_a_metric_without_rubrics_have_empty_text(self):
        result = EvaluationResult(
            overall_score=1.0,
            overall_eval_status=EvalStatus.PASSED,
            per_invocation_results=[
                PerInvocationResult(
                    actual_invocation=_invocation(
                        "a", [_rubric("reasoning", "A rubric for another metric.", "TOOL_USE_QUALITY")]
                    ),
                    score=1.0,
                    eval_status=EvalStatus.PASSED,
                    rubric_scores=[RubricScore(rubric_id="reasoning", score=1.0, rationale="the answer matches")],
                )
            ],
            overall_rubric_scores=[RubricScore(rubric_id="reasoning", score=1.0)],
        )
        details = extract_rubric_details(result)
        assert details["per_invocation"][0]["rubric_scores"][0]["rubric_text"] == ""
        assert details["overall_rubric_scores"][0]["rubric_text"] == ""

    @pytest.mark.parametrize("metric", sorted(RUBRIC_METRIC_TYPES))
    def test_rubric_text_matches_the_rubrics_adk_sends_the_judge(self, metric):
        rubric_type = RUBRIC_METRIC_TYPES[metric]
        other_type = "TOOL_USE_QUALITY" if rubric_type != "TOOL_USE_QUALITY" else "FINAL_RESPONSE_QUALITY"
        criterion = to_rubric_objects(["Stays polite."])
        invocation = _invocation(
            "a",
            [
                _rubric("own", "Own type.", rubric_type),
                _rubric("other", "Other type.", other_type),
                _rubric("untyped", "No type."),
            ],
        )
        evaluator = builtin_metrics.get_evaluator(build_eval_metric(metric, None, 0.5, rubrics=criterion))
        evaluator.create_effective_rubrics_list(invocation.rubrics)
        sent = {r.rubric_id: r.rubric_content.text_property for r in evaluator.get_effective_rubrics_list()}
        scores = [RubricScore(rubric_id=rubric_id, score=1.0) for rubric_id in [*sent, "other", "untyped"]]
        result = EvaluationResult(
            overall_score=1.0,
            overall_eval_status=EvalStatus.PASSED,
            per_invocation_results=[
                PerInvocationResult(
                    actual_invocation=invocation, score=1.0, eval_status=EvalStatus.PASSED, rubric_scores=scores
                )
            ],
        )
        details = extract_rubric_details(result, criterion, rubric_type)
        texts = {s["rubric_id"]: s["rubric_text"] for s in details["per_invocation"][0]["rubric_scores"]}
        assert sent == {"rubric_0": "Stays polite.", "own": "Own type."}
        assert texts == {**sent, "other": "", "untyped": ""}

    def test_text_warnings_follow_the_case_rubric_warnings(self, monkeypatch):
        class Evaluator:
            def evaluate_invocations(self, actual_invocations, expected_invocations):
                per_invocation = [
                    PerInvocationResult(
                        actual_invocation=inv,
                        score=1.0,
                        eval_status=EvalStatus.PASSED,
                        rubric_scores=[RubricScore(rubric_id="same", score=1.0)],
                    )
                    for inv in actual_invocations
                ]
                return EvaluationResult(
                    overall_score=1.0,
                    overall_eval_status=EvalStatus.PASSED,
                    per_invocation_results=per_invocation,
                    overall_rubric_scores=[RubricScore(rubric_id="same", score=1.0)],
                )

        monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda *args: Evaluator())
        expected = [
            _invocation("a", [_rubric("same", "First wording.", "FINAL_RESPONSE_QUALITY")]),
            _invocation("b", [_rubric("same", "Second wording.", "FINAL_RESPONSE_QUALITY")]),
        ]
        result = asyncio.run(
            evaluate_builtin_metric(
                METRIC,
                [_invocation("a"), _invocation("b")],
                expected,
                None,
                0.5,
                case_rubrics=[_rubric("loose", "No type.")],
            )
        )

        assert result.error is None
        assert result.details["warnings"] == [
            "eval case rubric 'loose' ignored: type None; metric requires 'FINAL_RESPONSE_QUALITY'",
            "rubric 'same' has different text on the judged invocations, so its overall rubric_text is empty",
        ]

    def test_a_score_for_an_id_the_turn_lacks_blanks_the_overall_text(self):
        def judged(invocation_id, rubrics):
            return PerInvocationResult(
                actual_invocation=_invocation(invocation_id, rubrics),
                score=1.0,
                eval_status=EvalStatus.PASSED,
                rubric_scores=[RubricScore(rubric_id="confirms", score=1.0)],
            )

        result = EvaluationResult(
            overall_score=1.0,
            overall_eval_status=EvalStatus.PASSED,
            per_invocation_results=[
                judged("a", [_rubric("confirms", "Confirms the booking.", "FINAL_RESPONSE_QUALITY")]),
                judged("b", []),
            ],
            overall_rubric_scores=[RubricScore(rubric_id="confirms", score=1.0)],
        )
        details = extract_rubric_details(result, rubric_type="FINAL_RESPONSE_QUALITY")
        assert [inv["rubric_scores"][0]["rubric_text"] for inv in details["per_invocation"]] == [
            "Confirms the booking.",
            "",
        ]
        assert details["overall_rubric_scores"][0]["rubric_text"] == ""
        assert len(details["warnings"]) == 1


class TestEffectiveRubricLimits:
    def _evaluate(self, monkeypatch, *, rubrics=None, case_rubrics=None, expected=None, metric=METRIC):
        monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda *args: pytest.fail("Judge call"))
        actual = [_invocation(inv.invocation_id) for inv in expected] if expected else [_invocation("a")]
        return asyncio.run(
            evaluate_builtin_metric(metric, actual, expected, None, 0.5, rubrics=rubrics, case_rubrics=case_rubrics)
        )

    def test_config_and_eval_set_rubrics_count_together(self, monkeypatch):
        case = [_rubric(f"case{i}", rubric_type="FINAL_RESPONSE_QUALITY") for i in range(11)]
        result = self._evaluate(monkeypatch, rubrics=[f"rule {i}" for i in range(10)], case_rubrics=case)
        assert result.score is None
        assert result.error == (
            f"Metric '{METRIC}' has 21 rubrics from metric, case and invocation 0. The limit is {MAX_RUBRICS_PER_INVOCATION}"
        )

    def test_long_invocation_rubric_text_is_refused(self, monkeypatch):
        long_text = "x" * (MAX_RUBRIC_TEXT_LENGTH + 1)
        expected = [_invocation("a", [_rubric("long", long_text, "FINAL_RESPONSE_QUALITY")])]
        result = self._evaluate(monkeypatch, expected=expected)
        assert result.error.endswith(f"over {MAX_RUBRIC_TEXT_LENGTH} characters on invocation 0. Rubric ids: long")

    def test_long_invocation_rubric_id_is_refused(self, monkeypatch):
        long_id = "x" * (MAX_RUBRIC_ID_LENGTH + 1)
        expected = [_invocation("a", [_rubric(long_id, "t", "FINAL_RESPONSE_QUALITY")])]
        result = self._evaluate(monkeypatch, expected=expected)
        assert result.error == (
            f"Metric '{METRIC}' has a rubric id over {MAX_RUBRIC_ID_LENGTH} characters on invocation 0"
        )

    def test_eval_set_rubrics_at_the_limits_are_accepted(self):
        text = "x" * MAX_RUBRIC_TEXT_LENGTH
        case = [_rubric(f"case{i}", text, "FINAL_RESPONSE_QUALITY") for i in range(MAX_RUBRICS_PER_INVOCATION - 1)]
        attached, _ = attach_case_rubrics(
            METRIC, [_invocation("a")], None, case, [_rubric("x" * MAX_RUBRIC_ID_LENGTH, text)]
        )
        assert len(attached[0].rubrics) == MAX_RUBRICS_PER_INVOCATION - 1

    def test_unjudged_earlier_turns_do_not_count(self):
        many = [_rubric(f"early{i}", rubric_type="TRAJECTORY_QUALITY") for i in range(MAX_RUBRICS_PER_INVOCATION + 1)]
        expected = [
            _invocation("first", many),
            _invocation("second", [_rubric("final", rubric_type="TRAJECTORY_QUALITY")]),
        ]
        attached, warnings = attach_case_rubrics(
            CONVERSATION_METRIC, [_invocation("first"), _invocation("second")], expected, None
        )
        assert len(attached) == 2 and warnings
