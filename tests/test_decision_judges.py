"""Decision model judges for the rubric metrics.

The evaluator runs against a local server that speaks the Gemini and OpenAI decision APIs, so ADK's
real classifiers build the requests and parse the answers. Rubric text carries the verdict the server
gives: "[yes]" answers 0.9, "[no]" answers 0.1 and "[refuse]" is refused (OpenAI only).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from google.adk.evaluation.app_details import AgentDetails, AppDetails
from google.adk.evaluation.eval_case import IntermediateData, Invocation
from google.adk.evaluation.eval_rubrics import Rubric, RubricContent, RubricScore
from google.adk.evaluation.evaluator import EvalStatus, EvaluationResult, PerInvocationResult
from google.genai import types

from agentevals import builtin_metrics, decision_judges
from agentevals._semconv import AgentevalsEvaluatorTypeValues
from agentevals.builtin_metrics import evaluate_builtin_metric
from agentevals.config import (
    BuiltinMetricDef,
    apply_builtin_overrides,
    decision_model,
    make_builtin_evaluator_entries,
)
from agentevals.custom_evaluators import evaluate_custom_evaluator
from agentevals.eval_config_loader import load_eval_config
from agentevals.evaluation_events import _evaluator_type
from agentevals.genai.extract import extract_conversation
from agentevals.genai.model import ToolCall
from agentevals.resolvers import reset_resolved_credentials, set_resolved_credentials
from test_runner import _make_tool_trace

FINAL = "rubric_based_final_response_quality_v1"
TOOL_USE = "rubric_based_tool_use_quality_v1"
TRAJECTORY = "tool_trajectory_avg_score"
GEMINI = ("gemini", "gemini-decision-2")
OPENAI = ("openai", "gpt-6-luna")
YES, NO = "The agent did it [yes]", "The agent skipped it [no]"


class FakeDecisions:
    """Records each request and answers like the decision APIs, or with a queued error for a turn."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._errors: dict[str, list[tuple[int, dict[str, Any]]]] = {}

    def fail(self, marker: str, *responses: tuple[int, dict[str, Any]]) -> None:
        """Answers the next requests for turns whose input contains *marker* with *responses*, in order."""
        self._errors[marker] = list(responses)

    def respond(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        turn = json.dumps(body["input"])
        for marker, queued in self._errors.items():
            if marker in turn and queued:
                return queued.pop(0)
        questions = body["questions"]
        if isinstance(questions, dict):
            return 200, {
                "answers": {
                    name: {"type": "noul", "noul": _probability(q["instructions"]), "confidence": 0.8}
                    for name, q in questions.items()
                }
            }
        answers = [
            {"name": q["name"], "type": "refusal"}
            if "[refuse]" in json.dumps(q)
            else {"name": q["name"], "type": "predicate", "probability": _probability(json.dumps(q))}
            for q in questions
        ]
        return 200, {"model": "fake", "answers": answers}


def _probability(question: str) -> float:
    return 0.9 if "[yes]" in question else 0.1


def _unavailable() -> tuple[int, dict[str, Any]]:
    return 503, {"error": {"code": 503, "message": "unavailable"}}


def _bad_request() -> tuple[int, dict[str, Any]]:
    return 400, {"error": {"code": 400, "message": "The input token count exceeds the maximum"}}


@pytest.fixture
def decisions() -> Iterator[tuple[FakeDecisions, str]]:
    fake = FakeDecisions()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            fake.requests.append({"headers": self.headers, "body": body})
            status, payload = fake.respond(body)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield fake, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    monkeypatch.setattr(decision_judges, "RETRY_DELAYS", (0.0, 0.0))


def _invocation(
    index: int,
    marker: str = "",
    rubrics: list[str] | None = None,
    instructions: str | None = None,
) -> Invocation:
    agent = AgentDetails(
        name="agent",
        instructions=instructions or "",
        tool_declarations=[
            types.Tool(function_declarations=[types.FunctionDeclaration(name="helm_list", description="List releases")])
        ],
    )
    return Invocation(
        invocation_id=f"t{index}",
        user_content=types.Content(role="user", parts=[types.Part(text=f"turn {index} {marker}")]),
        final_response=types.Content(role="model", parts=[types.Part(text="done")]),
        intermediate_data=IntermediateData(),
        app_details=AppDetails(agent_details={"agent": agent}),
        rubrics=[
            Rubric(
                rubric_id=f"t{index}_r{i}",
                rubric_content=RubricContent(text_property=text),
                type="FINAL_RESPONSE_QUALITY",
            )
            for i, text in enumerate(rubrics)
        ]
        if rubrics
        else None,
    )


async def _evaluate(
    invocations: list[Invocation],
    base_url: str | None,
    *,
    rubrics: list[str] | None = None,
    backend: tuple[str, str] = GEMINI,
    metric: str = FINAL,
    explain: str | None = None,
    credential: str | None = "run-key",
):
    token = set_resolved_credentials({"judge": credential} if credential else {})
    try:
        return await evaluate_builtin_metric(
            metric_name=metric,
            actual_invocations=invocations,
            expected_invocations=None,
            judge_model=backend[1],
            threshold=0.5,
            credential_ref="judge" if credential else None,
            judge_base_url=f"{base_url}/v1" if base_url and backend[0] == "openai" else base_url,
            rubrics=rubrics,
            decision_backend=backend,
            explain_failures_with=explain,
        )
    finally:
        reset_resolved_credentials(token)


def _turns(result) -> list[dict[str, Any]]:
    return result.details["per_invocation"]


class TestTurnResults:
    async def test_a_failed_call_leaves_only_that_turn_unscored(self, decisions):
        fake, url = decisions
        fake.fail("TURN-FAILS", _bad_request())

        result = await _evaluate([_invocation(0), _invocation(1, "TURN-FAILS"), _invocation(2)], url, rubrics=[YES])

        assert result.error is None
        assert (result.score, result.eval_status) == (1.0, "PASSED")
        assert result.per_invocation_statuses == ["PASSED", "NOT_EVALUATED", "PASSED"]
        assert "failed with 400" in _turns(result)[1]["error"]
        assert "error" not in _turns(result)[0]
        assert any("invocations [1]" in w for w in result.details["warnings"])
        assert len(fake.requests) == 3

    async def test_gemini_retries_a_transient_error(self, decisions):
        fake, url = decisions
        fake.fail("TURN-FLAKY", _unavailable())

        result = await _evaluate([_invocation(0, "TURN-FLAKY")], url, rubrics=[YES])

        assert result.per_invocation_statuses == ["PASSED"]
        assert len(fake.requests) == 2
        assert "warnings" not in result.details

    async def test_gemini_gives_up_after_the_last_retry(self, decisions):
        fake, url = decisions
        fake.fail("TURN-DOWN", _unavailable(), _unavailable(), _unavailable(), _unavailable())

        result = await _evaluate([_invocation(0, "TURN-DOWN")], url, rubrics=[YES])

        assert result.per_invocation_statuses == ["NOT_EVALUATED"]
        assert "failed with 503" in _turns(result)[0]["error"]
        assert len(fake.requests) == 1 + len(decision_judges.RETRY_DELAYS)

    async def test_scores_average_every_rubric_like_the_llm_judge(self, decisions):
        _, url = decisions
        turns = [_invocation(0, rubrics=[YES]), _invocation(1, rubrics=[YES, NO, NO, NO])]

        result = await _evaluate(turns, url)

        # ADK's summarizer averages the five rubric scores. A mean of the turn scores would be 0.625 and pass.
        assert result.score == pytest.approx(0.4)
        assert result.eval_status == "FAILED"

    async def test_a_refused_rubric_leaves_only_that_turn_unscored(self, decisions):
        _, url = decisions
        turns = [_invocation(0, rubrics=[YES]), _invocation(1, rubrics=[YES, "Depends [refuse]"])]

        result = await _evaluate(turns, url, backend=OPENAI)

        assert (result.score, result.eval_status) == (1.0, "PASSED")
        assert result.per_invocation_statuses == ["PASSED", "NOT_EVALUATED"]
        answered, refused = _turns(result)[1]["rubric_scores"]
        assert (answered["score"], answered["probability"]) == (1.0, pytest.approx(0.9))
        assert "refused" not in answered
        assert refused["refused"] is True
        assert refused["score"] is None
        assert any("refused" in w and "invocations [1]" in w for w in result.details["warnings"])

    async def test_a_blocked_gemini_call_is_a_refusal(self, decisions):
        fake, url = decisions
        fake.fail("TURN-BLOCKED", (400, {"error": {"code": "safety", "message": "blocked"}}))

        result = await _evaluate([_invocation(0), _invocation(1, "TURN-BLOCKED")], url, rubrics=[YES])

        assert result.per_invocation_statuses == ["PASSED", "NOT_EVALUATED"]
        assert [s["refused"] for s in _turns(result)[1]["rubric_scores"]] == [True]
        assert "error" not in _turns(result)[1]

    async def test_details_name_the_judge_and_carry_the_probability(self, decisions):
        _, url = decisions

        result = await _evaluate([_invocation(0)], url, rubrics=[YES, NO])

        assert result.details["judge"] == {"kind": "decision", "model": "gemini-decision-2"}
        passed, failed = _turns(result)[0]["rubric_scores"]
        assert (passed["score"], passed["probability"], passed["confidence"]) == (1.0, 0.9, 0.8)
        assert (failed["score"], failed["probability"]) == (0.0, 0.1)
        assert failed["rationale"] is None


class TestTurnContent:
    @pytest.mark.parametrize("metric", [FINAL, TOOL_USE])
    async def test_missing_ids_do_not_spread_tool_failures_to_other_calls(self, decisions, metric):
        fake, url = decisions
        conversation = extract_conversation([_make_tool_trace([])])
        (turn,) = conversation.turns
        output = {"items": ["one"]}
        turn.tool_calls = [
            ToolCall(name="lookup", result=output),
            ToolCall(name="lookup", result=output, is_error=True, error_type="timeout"),
            ToolCall(name="lookup", call_id="call0", is_error=True),
        ]
        evaluator = BuiltinMetricDef(
            name=metric, judge_model="gemini-decision-2", judge_base_url=url, credential_ref="judge", rubrics=[YES]
        )
        token = set_resolved_credentials({"judge": "run-key"})
        try:
            await evaluate_custom_evaluator(evaluator, conversation, None)
        finally:
            reset_resolved_credentials(token)

        (request,) = fake.requests
        state = request["body"]["input"]
        state = json.loads(state) if isinstance(state, str) else state
        steps = state["tool_calls"]["tool_calls_and_response"]
        ids = [step["tool_call"]["id"] for step in steps]
        assert len(set(ids)) == 3 and ids[-1] == "call0"
        assert [step["tool_response"]["id"] for step in steps] == ids
        assert [step["tool_response"]["response"] for step in steps] == [
            {"items": ["one"]},
            {"error": "Tool execution failed: timeout", "output": {"items": ["one"]}},
            {"error": "Tool execution failed"},
        ]

    @pytest.mark.parametrize(
        ("metric", "expected"),
        [
            (FINAL, {"agent_instructions", "tool_declarations", "user_request", "tool_calls", "final_response"}),
            (TOOL_USE, {"tool_declarations", "user_request", "tool_calls"}),
        ],
    )
    async def test_sends_what_the_llm_judge_of_the_metric_sees(self, decisions, metric, expected):
        fake, url = decisions

        await _evaluate([_invocation(0, instructions="Answer briefly.")], url, rubrics=[YES], metric=metric)

        (request,) = fake.requests
        state = request["body"]["input"]
        state = json.loads(state) if isinstance(state, str) else state
        assert set(state) == expected
        assert state["user_request"] == "turn 0 "
        assert "helm_list" in json.dumps(state["tool_declarations"])


class TestCredentials:
    async def test_openai_run_key_client_sends_only_the_run_key(self, decisions, monkeypatch):
        fake, url = decisions
        monkeypatch.setenv("OPENAI_ORG_ID", "org-server")
        monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-server")
        monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "Authorization: Bearer server\nX-Secret: server")

        result = await _evaluate([_invocation(0)], url, rubrics=[YES], backend=OPENAI)

        assert result.per_invocation_statuses == ["PASSED"]
        (request,) = fake.requests
        assert request["headers"].get_all("authorization") == ["Bearer run-key"]
        for name in ("openai-organization", "openai-project", "x-secret"):
            assert name not in request["headers"]

    @pytest.mark.parametrize(
        ("credential", "api_key", "base_url"), [("run-key", "run-key", "https://gw"), (None, None, None)]
    )
    async def test_base_url_applies_only_with_the_run_key(self, monkeypatch, credential, api_key, base_url):
        built = {}

        def record(provider, model, api_key=None, base_url=None):
            built.update(api_key=api_key, base_url=base_url)
            raise RuntimeError("stop here")

        monkeypatch.setattr(builtin_metrics, "build_classifier", record)

        await _evaluate([_invocation(0)], "https://gw", rubrics=[YES], credential=credential)

        assert built == {"api_key": api_key, "base_url": base_url}


class _Explainer:
    """Stands in for ADK's LLM judge: answers each rubric it is given with *score* and a rationale."""

    def __init__(self, score: float | None = 0.0, rationale: bool = True, error: Exception | None = None):
        self.score, self.rationale, self.error = score, rationale, error
        self.rubrics: list[list[str]] = []

    def prepare(self, metric, api_key, base_url, api_version):
        self.rubrics.append([r.rubric_id for r in metric.criterion.rubrics])
        self.credentials = (api_key, base_url, api_version)
        explainer = self

        class Evaluator:
            async def evaluate_invocations(self, invocations, *_args):
                if explainer.error:
                    raise explainer.error
                scores = [
                    RubricScore(rubric_id=rubric_id, score=explainer.score, rationale="Left out the dates.")
                    for rubric_id in explainer.rubrics[-1]
                ]
                per = PerInvocationResult(
                    actual_invocation=invocations[0],
                    rubric_scores=scores if explainer.rationale else None,
                    eval_status=EvalStatus.FAILED if explainer.rationale else EvalStatus.NOT_EVALUATED,
                )
                return EvaluationResult(per_invocation_results=[per])

        return Evaluator()


class TestExplainer:
    async def test_explains_only_the_failed_rubrics(self, decisions, monkeypatch):
        _, url = decisions
        explainer = _Explainer()
        monkeypatch.setattr(builtin_metrics, "_prepare_evaluator", explainer.prepare)

        result = await _evaluate([_invocation(0)], url, rubrics=[YES, NO], explain="gemini-3.5-flash-lite")

        assert explainer.rubrics == [["rubric_1"]]
        assert explainer.credentials == (None, None, None)
        passed, failed = _turns(result)[0]["rubric_scores"]
        assert passed["rationale"] is None
        assert "rationale_by" not in passed
        assert failed["rationale"] == "Left out the dates."
        assert failed["rationale_by"] == "gemini-3.5-flash-lite"
        assert failed["explainer_disagrees"] is False
        assert result.details["judge"]["explain_failures_with"] == "gemini-3.5-flash-lite"
        assert "warnings" not in result.details

    async def test_disagreement_is_flagged_and_the_score_kept(self, decisions, monkeypatch):
        _, url = decisions
        monkeypatch.setattr(builtin_metrics, "_prepare_evaluator", _Explainer(score=1.0).prepare)

        result = await _evaluate([_invocation(0)], url, rubrics=[NO], explain="gemini-3.5-flash-lite")

        (failed,) = _turns(result)[0]["rubric_scores"]
        assert failed["explainer_disagrees"] is True
        assert failed["score"] == 0.0
        assert result.score == 0.0

    async def test_no_explainer_call_when_nothing_failed(self, decisions, monkeypatch):
        _, url = decisions
        explainer = _Explainer()
        monkeypatch.setattr(builtin_metrics, "_prepare_evaluator", explainer.prepare)

        await _evaluate([_invocation(0)], url, rubrics=[YES], explain="gemini-3.5-flash-lite")

        assert explainer.rubrics == []

    @pytest.mark.parametrize(
        ("explainer", "cause"),
        [
            (_Explainer(rationale=False), "check that its API key is set"),
            (_Explainer(error=RuntimeError("quota exceeded")), "RuntimeError: quota exceeded"),
        ],
    )
    async def test_a_missing_explanation_is_a_warning(self, decisions, monkeypatch, explainer, cause):
        _, url = decisions
        monkeypatch.setattr(builtin_metrics, "_prepare_evaluator", explainer.prepare)

        result = await _evaluate([_invocation(0)], url, rubrics=[YES, NO], explain="gemini-3.5-flash-lite")

        assert result.eval_status == "PASSED"
        (warning,) = result.details["warnings"]
        assert "explained 0 of 1 failed rubrics" in warning
        assert cause in warning


class TestConfig:
    @pytest.mark.parametrize(
        ("model_id", "kind", "expected"),
        [
            ("gemini-decision-2", None, GEMINI),
            ("gemini/gemini-decision-2", None, GEMINI),
            ("jev-latest", None, ("typesafe", "jev-latest")),
            ("typesafe/any-model", None, ("typesafe", "any-model")),
            ("openai/gpt-6-luna", "decision", OPENAI),
            ("openai/gpt-6-luna", None, None),
            ("gemini-decision-2", "llm", None),
            ("gemini-3.5-flash-lite", None, None),
            (None, None, None),
        ],
    )
    def test_decision_model_ids(self, model_id, kind, expected):
        assert decision_model(model_id, kind) == expected

    def test_a_chat_model_with_judge_kind_decision_is_refused(self):
        with pytest.raises(ValueError, match="not a decision model agentevals can call"):
            BuiltinMetricDef(name=FINAL, judge_model="gpt-4o", judge_kind="decision")

    @pytest.mark.parametrize(
        ("settings", "message"),
        [
            ({"name": "hallucinations_v1", "judge_model": "gemini-decision-2"}, "needs an LLM judge"),
            ({"name": TRAJECTORY, "judge_model": "gemini-decision-2"}, "has no judge"),
            ({"name": TRAJECTORY, "judge_kind": "llm"}, "has no judge"),
            ({"name": TRAJECTORY, "explain_failures_with": "gemini-3.5-flash-lite"}, "has no judge"),
            ({"name": FINAL, "judge_kind": "decision"}, "needs a judge_model"),
            ({"name": FINAL, "explain_failures_with": "gemini-3.5-flash-lite"}, "applies only to a decision"),
            (
                {"name": FINAL, "judge_model": "gemini-decision-2", "explain_failures_with": "jev-latest"},
                "to a decision model",
            ),
            (
                {"name": FINAL, "judge_model": "gemini-decision-2", "judge_api_version": "v1"},
                "which a decision model does not take",
            ),
        ],
    )
    def test_settings_a_metric_cannot_use_are_refused(self, settings, message):
        with pytest.raises(ValueError, match=message):
            BuiltinMetricDef(**settings)

    def test_an_llm_judge_model_on_a_metric_without_a_judge_is_still_accepted(self):
        assert BuiltinMetricDef(name=TRAJECTORY, judge_model="gemini-3.5-flash-lite").decision_backend() is None

    def test_run_level_flags_reach_only_the_judge_metrics(self):
        flags = {"judge_model": "openai/gpt-6-luna", "judge_kind": "decision", "explain_failures_with": "gemini-x"}

        trajectory, final = make_builtin_evaluator_entries([TRAJECTORY, FINAL], **flags)

        assert (trajectory.judge_model, trajectory.judge_kind, trajectory.explain_failures_with) == (None, None, None)
        assert final.decision_backend() == OPENAI
        assert final.explain_failures_with == "gemini-x"

    def test_run_level_flags_keep_a_configured_judge_on_other_metrics(self):
        configured = [
            BuiltinMetricDef(name=TRAJECTORY, judge_model="gemini-3.5-flash-lite"),
            BuiltinMetricDef(name=FINAL),
        ]

        trajectory, final = apply_builtin_overrides(configured, judge_model="gemini-decision-2")

        assert trajectory.judge_model == "gemini-3.5-flash-lite"
        assert final.decision_backend() == GEMINI

    def test_an_llm_judge_flag_still_reaches_every_metric(self):
        trajectory, final = make_builtin_evaluator_entries([TRAJECTORY, FINAL], judge_model="gemini-3.5-flash-lite")

        assert trajectory.judge_model == final.judge_model == "gemini-3.5-flash-lite"

    def test_records_mark_decision_model_results(self):
        decision = BuiltinMetricDef(name=FINAL, judge_model="gemini-decision-2")
        llm = BuiltinMetricDef(name=FINAL, judge_model="gemini-3.5-flash-lite")

        assert _evaluator_type(decision) == AgentevalsEvaluatorTypeValues.DECISION_MODEL
        assert _evaluator_type(llm) == AgentevalsEvaluatorTypeValues.LLM_JUDGE

    def test_validation_imports_no_provider_sdk(self):
        code = (
            "import sys; before = set(sys.modules); from agentevals.config import BuiltinMetricDef; "
            "BuiltinMetricDef(name='rubric_based_final_response_quality_v1', judge_model='gemini-decision-2', "
            "explain_failures_with='gemini-3.5-flash-lite'); "
            "BuiltinMetricDef(name='rubric_based_tool_use_quality_v1', judge_model='openai/gpt-6-luna', "
            "judge_kind='decision'); "
            "loaded = [m for m in set(sys.modules) - before if m.split('.')[0] in ('google', 'openai', 'litellm', 'httpx')]; "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", code], check=True)


async def test_a_config_file_runs_the_decision_judge(decisions, tmp_path):
    fake, url = decisions
    config_path = tmp_path / "eval.yaml"
    config_path.write_text(
        f"evaluators:\n"
        f"  - name: {FINAL}\n"
        f"    type: builtin\n"
        f"    judgeModel: gemini-decision-2\n"
        f"    credentialRef: judge\n"
        f"    judgeBaseUrl: {url}\n"
        f"    rubrics:\n"
        f"      - {YES}\n"
    )
    (metric,) = load_eval_config(config_path).evaluators
    conversation = extract_conversation([_make_tool_trace(["helm_list"])])

    token = set_resolved_credentials({"judge": "run-key"})
    try:
        result = await evaluate_custom_evaluator(metric, conversation, None)
    finally:
        reset_resolved_credentials(token)

    assert (result.score, result.eval_status) == (1.0, "PASSED")
    assert result.details["judge"]["kind"] == "decision"
    assert len(fake.requests) == 1


def test_concurrent_calls_are_bounded():
    active = peak = 0

    async def call():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    asyncio.run(decision_judges._bounded(call() for _ in range(3 * decision_judges.MAX_CONCURRENT_CALLS)))

    assert peak == decision_judges.MAX_CONCURRENT_CALLS
