"""Per-evaluation judge credential injection tests.

Exercises the agentevals construction path (build_eval_metric -> get_evaluator ->
_inject_judge_credential) without making any network calls, the fail-closed
behavior on an unresolved credential, the concurrency isolation that motivates the
ContextVar design, and a guard test that fails loudly if the ADK judge seam moves.
"""

from __future__ import annotations

import asyncio
import logging
import os

import pytest

from agentevals.builtin_metrics import (
    _inject_judge_credential,
    build_eval_metric,
    evaluate_builtin_metric,
    get_evaluator,
)
from agentevals.resolvers import (
    get_resolved_credential,
    reset_resolved_credentials,
    set_resolved_credentials,
)


def _judge_evaluator(model_id: str = "openai/gpt-4o"):
    return get_evaluator(build_eval_metric("final_response_match_v2", model_id, 0.5))


class TestInjection:
    def test_litellm_judge_uses_injected_key_not_env(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        evaluator = _judge_evaluator()

        _inject_judge_credential(evaluator, "sk-injected", base_url="https://proxy.local")

        args = evaluator._judge_model._additional_args
        assert args["api_key"] == "sk-injected"
        assert args["base_url"] == "https://proxy.local"

    def test_gemini_judge_client_replaced(self):
        evaluator = get_evaluator(
            build_eval_metric("rubric_based_final_response_quality_v1", "gemini-2.5-flash", 0.5, rubrics=["good?"])
        )
        assert evaluator._judge_model.client is None

        _inject_judge_credential(evaluator, "gem-injected")

        assert evaluator._judge_model.api_client._api_client.api_key == "gem-injected"

    @pytest.mark.parametrize(
        ("base_url", "api_version", "want"),
        [
            # Unset keeps the SDK default version.
            ("https://gw.example.com", None, "https://gw.example.com/v1beta/models/gemini-2.5-flash:generateContent"),
            (
                "https://gw.example.com/team/v1",
                "",
                "https://gw.example.com/team/v1/models/gemini-2.5-flash:generateContent",
            ),
            (
                "https://generativelanguage.googleapis.com/v1beta/",
                "",
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            ),
            ("https://gw.example.com", "v1", "https://gw.example.com/v1/models/gemini-2.5-flash:generateContent"),
            (
                None,
                None,
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            ),
        ],
    )
    def test_gemini_judge_url(self, base_url, api_version, want):
        evaluator = get_evaluator(
            build_eval_metric("rubric_based_final_response_quality_v1", "gemini-2.5-flash", 0.5, rubrics=["good?"])
        )

        _inject_judge_credential(evaluator, "gem-injected", base_url=base_url, api_version=api_version)

        client = evaluator._judge_model.api_client._api_client
        request = client._build_request("post", "models/gemini-2.5-flash:generateContent", {})
        assert request.url == want

    @pytest.mark.parametrize(("api_version", "sent"), [("2024-10-21", True), (None, False)])
    def test_litellm_judge_api_version(self, api_version, sent):
        evaluator = _judge_evaluator("azure/judge-deploy")

        _inject_judge_credential(evaluator, "az-key", base_url="https://az.example.com", api_version=api_version)

        args = evaluator._judge_model._additional_args
        assert ("api_version" in args) is sent
        if sent:
            assert args["api_version"] == api_version

    def test_inject_is_noop_on_non_judge_evaluator(self, caplog):
        evaluator = get_evaluator(build_eval_metric("tool_trajectory_avg_score", None, 0.5))
        with caplog.at_level(logging.WARNING):
            _inject_judge_credential(evaluator, "sk-x")
        assert not hasattr(evaluator, "_judge_model")
        assert any("not judge-backed" in r.getMessage() for r in caplog.records)


class TestFailClosed:
    async def test_unresolved_credential_errors_instead_of_ambient_auth(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        # hallucinations_v1 is judge-backed but not in METRICS_NEEDING_EXPECTED, so the
        # credential check is reached with no golden eval set or sentinel invocations.
        result = await evaluate_builtin_metric(
            metric_name="hallucinations_v1",
            actual_invocations=[],
            expected_invocations=None,
            judge_model="openai/gpt-4o",
            threshold=0.5,
            credential_ref="judge-openai",
        )
        assert result.score is None
        assert "judge-openai" in result.error
        assert "credentialRefs" in result.error


class TestConcurrencyIsolation:
    async def test_concurrent_runs_do_not_cross_talk(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        env_before = dict(os.environ)

        async def run_one(key: str) -> str:
            set_resolved_credentials({"judge": key})
            # Yield after setting so the sibling task sets its own value before we
            # read back. With a shared global instead of a ContextVar, both tasks
            # would observe the last writer's key and this assertion would fail.
            await asyncio.sleep(0)
            resolved = get_resolved_credential("judge")
            assert resolved is not None
            evaluator = _judge_evaluator()
            _inject_judge_credential(evaluator, resolved)
            return evaluator._judge_model._additional_args["api_key"]

        first, second = await asyncio.gather(run_one("sk-AAA"), run_one("sk-BBB"))

        assert first == "sk-AAA"
        assert second == "sk-BBB"
        assert dict(os.environ) == env_before


class TestAdkSeamGuard:
    """Fails loudly if the version-pinned ADK judge seam moves."""

    def test_llm_as_judge_exposes_setup_auto_rater(self):
        from google.adk.evaluation.llm_as_judge import LlmAsJudge

        assert hasattr(LlmAsJudge, "_setup_auto_rater")

    def test_judge_evaluator_exposes_seam_attributes(self):
        evaluator = _judge_evaluator()
        assert hasattr(evaluator, "_judge_model")
        assert hasattr(evaluator, "_judge_model_options")
        assert evaluator._judge_model_options.judge_model == "openai/gpt-4o"

    def test_litellm_forwards_api_key_kwarg(self):
        from google.adk.models.lite_llm import LiteLlm

        assert LiteLlm(model="openai/gpt-4o", api_key="sentinel")._additional_args["api_key"] == "sentinel"


@pytest.mark.parametrize(
    ("base_url", "ok"),
    [("https://gw.example.com/v1beta", True), (None, False), ("", False)],
)
def test_empty_judge_api_version_needs_a_base_url(base_url, ok):
    from agentevals.config import BuiltinMetricDef

    def build():
        return BuiltinMetricDef(name="hallucinations_v1", judge_api_version="", judge_base_url=base_url)

    if ok:
        build()
    else:
        with pytest.raises(ValueError, match="needs a judge_base_url"):
            build()


@pytest.mark.parametrize(
    ("judge_model", "ok"),
    [
        (None, True),
        ("gemini-2.5-flash", True),
        ("azure/judge-deploy", False),
        ("openai/gpt-4o", False),
        ("unknown-model", True),
    ],
)
def test_empty_judge_api_version_is_gemini_only(judge_model, ok):
    from agentevals.config import BuiltinMetricDef

    def build():
        return BuiltinMetricDef(
            name="hallucinations_v1", judge_model=judge_model, judge_api_version="", judge_base_url="https://gw/v1"
        )

    if ok:
        build()
    else:
        with pytest.raises(ValueError, match="applies only to a Gemini judge"):
            build()
