"""Tests for the IntermediateData -> InvocationEvents bridge in front of ADK evaluators.

Several ADK evaluators (``hallucinations_v1``, the multi-turn Vertex metrics) only read
tool evidence from ``InvocationEvents``. Trace converters produce ``IntermediateData``, so
without the bridge the hallucinations judge never sees tool outputs and labels grounded
claims as unsupported (agentevals-dev/agentevals#230).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from collections.abc import AsyncGenerator

import pytest
from google.adk.evaluation.eval_case import (
    IntermediateData,
    Invocation,
    InvocationEvents,
    get_all_tool_responses,
)
from google.adk.evaluation.eval_metrics import PrebuiltMetrics
from google.adk.evaluation.evaluator import EvaluationResult
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types as genai_types

from agentevals import builtin_metrics
from agentevals.adk_bridge import to_adk_invocations
from agentevals.builtin_metrics import (
    METRICS_NEEDING_CONTENT,
    NO_CONTENT_REASON,
    _to_invocation_events,
    evaluate_builtin_metric,
)
from agentevals.config import RUBRIC_METRIC_TYPES, UNSUPPORTED_BUILTIN_METRICS, BuiltinMetricDef
from agentevals.custom_evaluators import evaluate_custom_evaluator
from agentevals.genai.extract import extract_conversation
from agentevals.loader import load_traces
from agentevals.otel.decode import decode_json_document
from agentevals.otel.model import build_traces
from agentevals.resolvers import reset_resolved_credentials, set_resolved_credentials
from agentevals.runner import MetricResult
from otel.builders import agent, assistant, chat, request, span


def _invocation(
    calls: list[tuple[str, str | None]],
    responses: list[tuple[str, str | None, str]],
    final_text: str = "done",
) -> Invocation:
    return Invocation(
        invocation_id="inv-1",
        user_content=genai_types.Content(role="user", parts=[genai_types.Part(text="question")]),
        final_response=genai_types.Content(role="model", parts=[genai_types.Part(text=final_text)]),
        intermediate_data=IntermediateData(
            tool_uses=[genai_types.FunctionCall(name=name, id=id_, args={}) for name, id_ in calls],
            tool_responses=[
                genai_types.FunctionResponse(name=name, id=id_, response={"value": value})
                for name, id_, value in responses
            ],
        ),
    )


def _event_sequence(inv: Invocation) -> list[str]:
    seq = []
    for event in inv.intermediate_data.invocation_events:
        part = event.content.parts[0]
        if part.function_call:
            seq.append(f"call:{part.function_call.name}")
        elif part.function_response:
            seq.append(f"resp:{part.function_response.name}={part.function_response.response['value']}")
        else:
            seq.append(f"text:{part.text}")
    return seq


PAIRING_CASES = [
    pytest.param(
        [("a", "1"), ("b", "2")],
        [("b", "2", "B"), ("a", "1", "A")],
        ["call:a", "resp:a=A", "call:b", "resp:b=B"],
        id="ids-match-out-of-order",
    ),
    pytest.param(
        [("get_weather", "get_weather_1")],
        [("get_weather", "adk-0f3c", "sunny")],
        ["call:get_weather", "resp:get_weather=sunny"],
        id="id-mismatch-falls-back-to-name",
    ),
    pytest.param(
        [("a", None), ("b", None)],
        [("b", None, "B")],
        ["call:a", "call:b", "resp:b=B"],
        id="no-ids-response-not-attached-to-wrong-call",
    ),
    pytest.param(
        [("a", None), ("a", None)],
        [("a", None, "first"), ("a", None, "second")],
        ["call:a", "resp:a=first", "call:a", "resp:a=second"],
        id="repeated-tool-keeps-order",
    ),
    pytest.param(
        [("a", "1")],
        [("a", "1", "A"), ("z", None, "Z")],
        ["call:a", "resp:a=A", "resp:z=Z"],
        id="orphan-response-appended",
    ),
    pytest.param(
        [("a", "1"), ("a", "2")],
        [("a", "2", "second")],
        ["call:a", "call:a", "resp:a=second"],
        id="response-owned-by-another-call-not-stolen-by-name",
    ),
    pytest.param(
        [],
        [("a", "1", "A")],
        ["resp:a=A"],
        id="responses-without-any-calls",
    ),
]


class TestToInvocationEvents:
    @pytest.mark.parametrize("calls,responses,expected", PAIRING_CASES)
    def test_pairing(self, calls, responses, expected):
        adapted = _to_invocation_events(_invocation(calls, responses))

        assert isinstance(adapted.intermediate_data, InvocationEvents)
        assert _event_sequence(adapted) == expected

    @pytest.mark.parametrize("calls,responses,expected", PAIRING_CASES)
    def test_never_drops_tool_responses(self, calls, responses, expected):
        inv = _invocation(calls, responses)

        adapted = _to_invocation_events(inv)

        before = get_all_tool_responses(inv.intermediate_data)
        after = get_all_tool_responses(adapted.intermediate_data)
        assert sorted(r.response["value"] for r in after) == sorted(r.response["value"] for r in before)

    def test_events_follow_adk_runtime_roles(self):
        adapted = _to_invocation_events(_invocation([("a", "1")], [("a", "1", "A")]))

        call_event, response_event = adapted.intermediate_data.invocation_events
        assert (call_event.author, call_event.content.role) == ("agent", "model")
        assert (response_event.author, response_event.content.role) == ("agent", "user")

    def test_intermediate_responses_preserved(self):
        inv = _invocation([("a", "1")], [("a", "1", "A")])
        inv.intermediate_data.intermediate_responses = [("planner", [genai_types.Part(text="thinking")])]

        adapted = _to_invocation_events(inv)

        assert _event_sequence(adapted) == ["call:a", "resp:a=A", "text:thinking"]
        assert adapted.intermediate_data.invocation_events[-1].author == "planner"

    def test_does_not_mutate_input(self):
        inv = _invocation([("a", "1")], [("a", "1", "A")])

        _to_invocation_events(inv)

        assert isinstance(inv.intermediate_data, IntermediateData)
        assert len(inv.intermediate_data.tool_responses) == 1

    def test_passthrough_for_invocation_events_and_none(self):
        already = _to_invocation_events(_invocation([("a", "1")], [("a", "1", "A")]))
        empty = _invocation([], []).model_copy(update={"intermediate_data": None})

        assert _to_invocation_events(already) is already
        assert _to_invocation_events(empty) is empty


_SENTENCE_BLOCK = re.compile(r"<sentence>.*?</sentence>", re.DOTALL)


class _GroundedFakeJudge(BaseLlm):
    """Deterministic stand-in for the hallucinations judge.

    Treats the whole response as one sentence and labels it ``supported`` only when
    ``evidence`` occurs in the validator prompt outside the sentence blocks, i.e. in the
    context ADK built from the invocation.
    """

    evidence: str
    validator_contexts: list[str] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        prompt = llm_request.contents[0].parts[0].text
        if "label:" not in prompt:
            text = "<sentence>The response.</sentence>"
        else:
            context = _SENTENCE_BLOCK.sub("", prompt)
            self.validator_contexts.append(context)
            label = "supported" if self.evidence in context else "unsupported"
            text = (
                f"sentence: The response.\nlabel: {label}\nrationale: fake\n"
                "supporting_excerpt: null\ncontradicting_excerpt: null"
            )
        yield LlmResponse(content=genai_types.Content(role="model", parts=[genai_types.Part(text=text)]))


@pytest.fixture
def fake_judge(monkeypatch):
    judges: list[_GroundedFakeJudge] = []
    real_get_evaluator = builtin_metrics.get_evaluator

    def install(evidence: str) -> list[_GroundedFakeJudge]:
        def get_evaluator(eval_metric):
            evaluator = real_get_evaluator(eval_metric)
            judge = _GroundedFakeJudge(model="fake-judge", evidence=evidence)
            evaluator._judge_model = judge
            judges.append(judge)
            return evaluator

        monkeypatch.setattr(builtin_metrics, "get_evaluator", get_evaluator)
        return judges

    return install


class TestHallucinationsSeesToolEvidence:
    async def test_failed_span_without_output_reaches_hallucinations_judge(self, fake_judge):
        fake_judge(evidence="Tool execution failed: timeout")
        conversation = _conversation(
            agent(span_id="a1"), chat(parent="a1"), _tool("lookup", **{"error.type": "timeout"})
        )

        result = await evaluate_custom_evaluator(BuiltinMetricDef(name="hallucinations_v1"), conversation, None)

        assert result.score == 1.0

    async def test_claim_backed_only_by_tool_output_is_supported(self, fake_judge):
        judges = fake_judge(evidence="ROLL-RESULT-17")
        inv = _invocation(
            [("roll_die", "call_1")],
            [("roll_die", "call_1", "ROLL-RESULT-17")],
            final_text="You rolled ROLL-RESULT-17.",
        )

        result = await evaluate_builtin_metric("hallucinations_v1", [inv], None, None, 0.5)

        assert result.error is None
        assert result.score == 1.0
        assert result.eval_status == "PASSED"
        (context,) = judges[0].validator_contexts
        assert "tool_outputs:" in context
        assert "Agent has no tools." not in context

    async def test_claim_missing_from_tool_output_is_unsupported(self, fake_judge):
        fake_judge(evidence="ROLL-RESULT-17")
        inv = _invocation(
            [("roll_die", "call_1")],
            [("roll_die", "call_1", "ROLL-RESULT-4")],
            final_text="You rolled ROLL-RESULT-17.",
        )

        result = await evaluate_builtin_metric("hallucinations_v1", [inv], None, None, 0.5)

        assert result.score == 0.0
        assert result.eval_status == "FAILED"

    async def test_evidence_kept_when_call_and_response_ids_disagree(self, fake_judge):
        fake_judge(evidence="sunny-and-21C")
        inv = _invocation(
            [("get_weather", "get_weather_1")],
            [("get_weather", "adk-0f3c", "sunny-and-21C")],
        )

        result = await evaluate_builtin_metric("hallucinations_v1", [inv], None, None, 0.5)

        assert result.score == 1.0

    async def test_replayed_trace_tool_output_reaches_judge(self, fake_judge):
        judges = fake_judge(evidence="temp_c")
        fixture = os.path.join(os.path.dirname(__file__), "fixtures/otlp/adk_py/v2proj_span_only/S2.json")
        (inv,) = to_adk_invocations(extract_conversation(load_traces(fixture)).turns)
        assert isinstance(inv.intermediate_data, InvocationEvents)
        assert get_all_tool_responses(inv.intermediate_data)[0].response["temp_c"] == 21

        result = await evaluate_builtin_metric("hallucinations_v1", [inv], None, None, 0.5)

        assert result.score == 1.0
        assert "temp_c" in judges[0].validator_contexts[0]


class _RecordingEvaluator:
    def __init__(self):
        self.actual: list[Invocation] | None = None
        self.expected: list[Invocation] | None = None

    async def evaluate_invocations(self, actual_invocations, expected_invocations=None):
        self.actual = actual_invocations
        self.expected = expected_invocations
        return EvaluationResult()


@pytest.mark.parametrize("metric_name", [m.value for m in PrebuiltMetrics])
async def test_every_prebuilt_metric_receives_invocation_events(monkeypatch, metric_name):
    recorder = _RecordingEvaluator()
    monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda _metric: recorder)
    actual = _invocation([("a", "1")], [("a", "1", "A")])
    expected = _invocation([("a", "1")], [])

    result = await evaluate_builtin_metric(
        metric_name,
        [actual],
        [expected],
        None,
        0.5,
        rubrics=["Uses captured evidence."] if metric_name in RUBRIC_METRIC_TYPES else None,
    )

    assert result.error is None
    for inv in [*recorder.actual, *recorder.expected]:
        assert isinstance(inv.intermediate_data, InvocationEvents)
        assert inv.app_details is not None


@pytest.mark.parametrize(
    "metric_name", ["multi_turn_task_success_v1", "multi_turn_trajectory_quality_v1", "multi_turn_tool_use_quality_v1"]
)
async def test_vertex_multi_turn_metrics_receive_failed_tool_output(monkeypatch, metric_name):
    recorder = _RecordingEvaluator()
    monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda _metric: recorder)
    conversation = _conversation(
        agent(span_id="a1"),
        chat(parent="a1"),
        _tool("lookup", **{"error.type": "timeout", "gen_ai.tool.call.result": "partial data"}),
    )

    await evaluate_custom_evaluator(BuiltinMetricDef(name=metric_name), conversation, None)

    (response,) = get_all_tool_responses(recorder.actual[0].intermediate_data)
    assert response.response == {"error": "Tool execution failed: timeout", "output": "partial data"}


async def test_evaluator_is_resolved_off_the_event_loop(monkeypatch):
    threads = []
    recorder = _RecordingEvaluator()
    monkeypatch.setattr(
        builtin_metrics, "get_evaluator", lambda _metric: threads.append(threading.get_ident()) or recorder
    )
    actual = _invocation([("a", "1")], [("a", "1", "A")])

    result = await evaluate_builtin_metric("tool_trajectory_avg_score", [actual], [actual], None, 0.5)

    assert result.error is None
    assert threads and threads[0] != threading.get_ident()


async def test_run_key_judge_and_litellm_are_set_up_off_the_event_loop(monkeypatch):
    from google.adk.models import lite_llm

    threads = {}
    recorder = _RecordingEvaluator()
    recorder._judge_model = lite_llm.LiteLlm(model="openai/gpt-4o")
    monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda _metric: recorder)
    monkeypatch.setattr(
        builtin_metrics, "_inject_judge_credential", lambda *_args: threads.setdefault("inject", threading.get_ident())
    )
    monkeypatch.setattr(
        lite_llm, "_ensure_litellm_imported", lambda: threads.setdefault("litellm", threading.get_ident())
    )
    token = set_resolved_credentials({"judge": "run-key"})
    try:
        result = await evaluate_builtin_metric(
            "hallucinations_v1", [_invocation([("a", "1")], [])], None, "openai/gpt-4o", 0.5, credential_ref="judge"
        )
    finally:
        reset_resolved_credentials(token)

    assert result.error is None
    assert set(threads) == {"inject", "litellm"}
    assert threading.get_ident() not in threads.values()


class _ToolUseFakeJudge(BaseLlm):
    prompts: list[str] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.prompts.append(llm_request.contents[0].parts[0].text)
        text = "ID: rubric_0\nProperty: Uses appropriate tools.\nRationale: fake\nVerdict: yes"
        yield LlmResponse(content=genai_types.Content(role="model", parts=[genai_types.Part(text=text)]))


@pytest.mark.parametrize("metric_name", ["rubric_based_tool_use_quality_v1", "rubric_based_final_response_quality_v1"])
async def test_llm_rubric_sees_failure_and_partial_output(monkeypatch, metric_name):
    conversation = _conversation(
        agent(span_id="a1"),
        chat(parent="a1"),
        _tool("lookup", **{"error.type": "timeout", "gen_ai.tool.call.result": "partial data"}),
    )
    rubrics = ["Uses appropriate tools."]
    evaluator = builtin_metrics.get_evaluator(
        builtin_metrics.build_eval_metric(metric_name, None, 0.5, rubrics=rubrics)
    )
    judge = _ToolUseFakeJudge(model="fake-judge")
    evaluator._judge_model = judge
    monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda _: evaluator)

    await evaluate_custom_evaluator(BuiltinMetricDef(name=metric_name, rubrics=rubrics), conversation, None)

    assert judge.prompts and all("Tool execution failed: timeout" in p and "partial data" in p for p in judge.prompts)


@pytest.mark.parametrize("metric_name", ["rubric_based_tool_use_quality_v1", "rubric_based_final_response_quality_v1"])
@pytest.mark.parametrize("builtin", [False, True], ids=["direct-evaluator", "builtin-metric"])
async def test_replayed_judge_sees_all_available_tools(monkeypatch, builtin, metric_name):
    (turn,) = extract_conversation(
        load_traces(os.path.join(os.path.dirname(__file__), "fixtures/otlp/adk_py/v2proj_span_only/S2.json"))
    ).turns
    invocations = to_adk_invocations([turn])
    definitions = turn.llm_calls[0].tool_definitions
    assert {definition["name"] for definition in definitions} == {"get_weather", "get_time"}
    assert {call.name for call in turn.tool_calls} == {"get_weather", "get_time"}

    rubrics = ["Uses appropriate tools."]
    evaluator = builtin_metrics.get_evaluator(
        builtin_metrics.build_eval_metric(metric_name, None, 0.5, rubrics=rubrics)
    )
    judge = _ToolUseFakeJudge(model="fake-judge")
    evaluator._judge_model = judge
    if builtin:
        monkeypatch.setattr(builtin_metrics, "get_evaluator", lambda _metric: evaluator)
        result = await evaluate_builtin_metric(metric_name, invocations, None, None, 0.5, rubrics=rubrics)
        assert result.error is None
        assert result.score == 1.0
    else:
        result = await evaluator.evaluate_invocations(actual_invocations=invocations)
        assert result.overall_score == 1.0

    available_tools = json.loads(judge.prompts[0].rsplit("<available_tools>\n", 1)[1].split("</available_tools>")[0])
    declarations = {
        declaration["name"]: declaration
        for tool in available_tools["tool_declarations"]["weather_agent"]
        for declaration in tool["function_declarations"]
    }
    assert set(declarations) == {definition["name"] for definition in definitions}
    for definition in definitions:
        declaration = declarations[definition["name"]]
        assert declaration["description"] == definition["description"]
        assert declaration["parameters_json_schema"] == definition["parameters"]


def _conversation(*spans: dict):
    decoded = decode_json_document(request(list(spans)), strict=True)
    traces, _ = build_traces(decoded.spans, decoded.logs)
    return extract_conversation(traces, "s")


def _tool(name: str, **attrs) -> dict:
    attrs = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name, **attrs}
    return span(span_id=f"tool-{name}", parent="a1", name=f"execute_tool {name}", attrs=attrs, start=1_500, end=1_800)


class TestContentlessTraces:
    @pytest.fixture
    def scored(self, monkeypatch):
        called: list[str] = []

        async def fake(metric_name, **_):
            called.append(metric_name)
            return MetricResult(metric_name=metric_name, score=1.0, eval_status="PASSED")

        monkeypatch.setattr(builtin_metrics, "evaluate_builtin_metric", fake)
        return called

    @pytest.mark.parametrize("metric_name", sorted(METRICS_NEEDING_CONTENT - UNSUPPORTED_BUILTIN_METRICS.keys()))
    async def test_text_metrics_are_not_evaluated_without_messages(self, scored, metric_name):
        conversation = _conversation(agent(span_id="a1"), chat(parent="a1", content=False))
        result = await evaluate_custom_evaluator(BuiltinMetricDef(name=metric_name), conversation, None)
        assert (result.eval_status, result.score, result.details) == (
            "NOT_EVALUATED",
            None,
            {"reason": NO_CONTENT_REASON},
        )
        assert scored == []

    async def test_tool_arguments_alone_are_not_message_content(self, scored):
        conversation = _conversation(
            agent(span_id="a1"),
            chat(parent="a1", content=False),
            _tool("search", **{"gen_ai.tool.call.arguments": json.dumps({"q": "otel"})}),
        )
        assert conversation.turns[0].content_captured
        result = await evaluate_custom_evaluator(BuiltinMetricDef(name="hallucinations_v1"), conversation, None)
        assert result.details == {"reason": NO_CONTENT_REASON}
        assert scored == []

    async def test_tool_call_parts_are_not_message_text(self, scored):
        conversation = _conversation(
            agent(span_id="a1"),
            chat(parent="a1", inputs=[], outputs=[assistant(tool_calls=[("call_1", "search", {})])]),
        )
        result = await evaluate_custom_evaluator(BuiltinMetricDef(name="hallucinations_v1"), conversation, None)
        assert result.details == {"reason": NO_CONTENT_REASON}
        assert scored == []

    async def test_tool_use_quality_is_scored_on_tool_calls_alone(self, scored):
        conversation = _conversation(agent(span_id="a1"), chat(parent="a1", content=False), _tool("search"))
        await evaluate_custom_evaluator(BuiltinMetricDef(name="rubric_based_tool_use_quality_v1"), conversation, None)
        assert scored == ["rubric_based_tool_use_quality_v1"]

    async def test_trajectory_is_scored_without_messages(self, scored):
        conversation = _conversation(agent(span_id="a1"), chat(parent="a1", content=False), _tool("search"))
        await evaluate_custom_evaluator(BuiltinMetricDef(name="tool_trajectory_avg_score"), conversation, None)
        assert scored == ["tool_trajectory_avg_score"]

    async def test_text_metrics_are_scored_with_messages(self, scored):
        conversation = _conversation(agent(span_id="a1"), chat(parent="a1"))
        await evaluate_custom_evaluator(BuiltinMetricDef(name="hallucinations_v1"), conversation, None)
        assert scored == ["hallucinations_v1"]


class TestRegistryBypass:
    """The catalog and the direct imports must describe exactly what ADK's registry holds."""

    REGISTRY_ONLY = {
        "response_evaluation_score",
        "response_match_score",
        "safety_v1",
        "multi_turn_task_success_v1",
        "multi_turn_trajectory_quality_v1",
        "multi_turn_tool_use_quality_v1",
        "per_turn_user_simulator_quality_v1",
    }

    @pytest.fixture
    def registry(self):
        from google.adk.evaluation.metric_evaluator_registry import DEFAULT_METRIC_EVALUATOR_REGISTRY

        return DEFAULT_METRIC_EVALUATOR_REGISTRY

    def test_metric_infos_match_the_registry(self, registry):
        assert builtin_metrics.registered_metric_infos() == registry.get_registered_metrics()

    def test_direct_evaluators_are_the_registered_classes(self, registry):
        for name in builtin_metrics.DIRECT_EVALUATORS:
            registered, _ = registry._registry[name]
            direct = builtin_metrics.direct_evaluator_class(name)
            assert direct is not None and issubclass(direct, registered), name

    @pytest.mark.parametrize(
        "entry",
        [("google.adk.evaluation._efficiency_evaluators", ("Renamed",)), ("google.adk.evaluation.moved", ("Any",))],
        ids=["renamed-class", "moved-module"],
    )
    def test_a_class_adk_renamed_or_moved_resolves_through_the_registry(self, registry, monkeypatch, entry):
        monkeypatch.setitem(builtin_metrics.DIRECT_EVALUATORS, "token_usage_v1", entry)
        evaluator = builtin_metrics.get_evaluator(builtin_metrics.build_eval_metric("token_usage_v1", None, None))
        assert type(evaluator) is registry._registry["token_usage_v1"][0]

    def test_a_fallback_is_warned_about_once(self, registry, monkeypatch, caplog):
        monkeypatch.setattr(builtin_metrics, "_registry_fallbacks_warned", set())
        monkeypatch.setitem(
            builtin_metrics.DIRECT_EVALUATORS, "token_usage_v1", ("google.adk.evaluation.moved", ("Any",))
        )
        with caplog.at_level("WARNING", logger=builtin_metrics.logger.name):
            for _ in range(3):
                builtin_metrics.get_evaluator(builtin_metrics.build_eval_metric("token_usage_v1", None, None))
        assert len([r for r in caplog.records if "token_usage_v1" in r.getMessage()]) == 1

    def test_a_provider_adk_renamed_or_moved_reads_the_catalog_from_the_registry(self, registry, monkeypatch):
        from google.adk.evaluation import metric_info_providers

        monkeypatch.setattr(builtin_metrics, "_registry_fallbacks_warned", set())
        monkeypatch.delattr(metric_info_providers, "TokenUsageV1MetricInfoProvider")
        assert builtin_metrics.registered_metric_infos() == registry.get_registered_metrics()
        assert "token_usage_v1" in {m.name for m in builtin_metrics.metric_catalog()}

    def test_every_registered_metric_is_direct_or_known_to_need_the_registry(self, registry):
        assert set(registry._registry) == set(builtin_metrics.DIRECT_EVALUATORS) | self.REGISTRY_ONLY

    def test_direct_evaluators_do_not_import_the_registry(self):
        import subprocess
        import sys

        code = (
            "import sys\n"
            "from agentevals import builtin_metrics as b\n"
            "b.metric_catalog()\n"
            "assert all(b.direct_evaluator_class(name) for name in b.DIRECT_EVALUATORS)\n"
            "heavy = [m for m in ('google.adk.evaluation.metric_evaluator_registry', 'vertexai', 'sklearn') "
            "if m in sys.modules]\n"
            "assert not heavy, heavy\n"
        )
        subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
