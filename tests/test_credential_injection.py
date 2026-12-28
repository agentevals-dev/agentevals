"""Per-evaluation judge credential injection tests.

Exercises the agentevals construction path (build_eval_metric -> get_evaluator ->
_inject_judge_credential) without making any network calls, the fail-closed
behavior on an unresolved credential, the concurrency isolation that motivates the
ContextVar design, and a guard test that fails loudly if the ADK judge seam moves.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from google.adk.models.base_llm import BaseLlm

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


@contextlib.contextmanager
def _fake_provider() -> Iterator[tuple[str, list[Message]]]:
    """A local server that records each request's headers and answers 400, so the SDK does not retry."""
    seen: list[Message] = []

    class Fake(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            seen.append(self.headers)
            self.send_response(400)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Fake) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()


async def _run_judge(model: BaseLlm) -> None:
    """Calls the judge the way ADK does. The fake answers 400, so the error is expected."""
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types

    request = LlmRequest(model=model.model, contents=[types.Content(role="user", parts=[types.Part(text="hi")])])
    with contextlib.suppress(Exception):
        async for _ in model.generate_content_async(request):
            pass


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

    @pytest.mark.parametrize("judge_model", ["gpt-4o-mini", "claude-sonnet-4-5"])
    async def test_empty_run_key_fails_like_a_missing_one(self, monkeypatch, judge_model):
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "env-key")
        token = set_resolved_credentials({"judge": ""})
        try:
            result = await evaluate_builtin_metric(
                metric_name="hallucinations_v1",
                actual_invocations=[],
                expected_invocations=None,
                judge_model=judge_model,
                threshold=0.5,
                credential_ref="judge",
            )
        finally:
            reset_resolved_credentials(token)
        assert result.score is None
        assert "references credential 'judge', which is missing or empty" in result.error


def _injected_key(model) -> str:
    if hasattr(model, "_additional_args"):
        return model._additional_args["api_key"]
    return model.client.api_key


class TestConcurrencyIsolation:
    @pytest.mark.parametrize("judge_model", ["openai/gpt-4o", "gpt-4o-mini", "claude-haiku-4-5-20251001"])
    async def test_concurrent_runs_do_not_cross_talk(self, monkeypatch, judge_model):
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
            evaluator = _judge_evaluator(judge_model)
            _inject_judge_credential(evaluator, resolved)
            return _injected_key(evaluator._judge_model)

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

    def test_lite_llm_exposes_ensure_litellm_imported(self):
        from google.adk.models import lite_llm

        assert callable(lite_llm._ensure_litellm_imported)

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
        ("gpt-4o", False),
        ("claude-sonnet-4-5", False),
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


class TestBareOpenAIJudge:
    def test_uses_run_key_and_base_url_not_env(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        evaluator = _judge_evaluator("gpt-4o-mini")

        _inject_judge_credential(evaluator, "run-key", base_url="https://gw.example.com/v1")

        model = evaluator._judge_model
        client = model.client
        assert client.api_key == "run-key"
        assert str(client.base_url).startswith("https://gw.example.com/v1")
        assert "run-key" not in model.model_dump_json()

    def test_runs_with_different_keys_do_not_share_a_client(self):
        first, second = _judge_evaluator("gpt-4o-mini"), _judge_evaluator("gpt-4o-mini")

        _inject_judge_credential(first, "key-a")
        _inject_judge_credential(second, "key-b")

        assert first._judge_model.client.api_key == "key-a"
        assert second._judge_model.client.api_key == "key-b"

    @pytest.mark.parametrize("cls_name", ["OpenAILlm", "OpenAIResponsesLlm"])
    async def test_adk_call_sends_only_the_run_key(self, monkeypatch, cls_name):
        import google.adk.integrations.openai as adk_openai
        from google.adk.models.registry import LLMRegistry

        cls = getattr(adk_openai, cls_name)
        monkeypatch.setattr(LLMRegistry, "resolve", lambda _self, _model: cls)
        monkeypatch.setenv("OPENAI_ORG_ID", "org-server")
        monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-server")
        monkeypatch.setenv(
            "OPENAI_CUSTOM_HEADERS", "Authorization: Bearer srv-1\nauthorization: Bearer srv-2\nX-Secret: srv"
        )
        with _fake_provider() as (url, seen):
            evaluator = _judge_evaluator("gpt-4o-mini")
            _inject_judge_credential(evaluator, "run-key", base_url=f"{url}/v1")
            assert isinstance(evaluator._judge_model, cls)
            assert "run-key" not in evaluator._judge_model.model_dump_json()
            await _run_judge(evaluator._judge_model)

        assert len(seen) == 1
        headers = seen[0]
        assert headers.get_all("authorization") == ["Bearer run-key"]
        for name in ("openai-organization", "openai-project", "x-secret"):
            assert name not in headers

    def test_empty_base_url_keeps_the_default_endpoint(self, monkeypatch):
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        evaluator = _judge_evaluator("gpt-4o-mini")

        _inject_judge_credential(evaluator, "run-key", base_url="")

        assert str(evaluator._judge_model.client.base_url).startswith("https://api.openai.com/v1")


class TestBareClaudeJudge:
    def test_uses_run_key_and_base_url_not_env(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "env-key")
        evaluator = _judge_evaluator("claude-sonnet-4-5")

        _inject_judge_credential(evaluator, "run-key", base_url="https://gw.example.com")

        model = evaluator._judge_model
        assert type(model).__name__ == "AnthropicLlm"
        assert model.client.api_key == "run-key"
        assert str(model.client.base_url).startswith("https://gw.example.com")
        assert "run-key" not in model.model_dump_json()

    def test_runs_with_different_keys_do_not_share_a_client(self):
        first, second = _judge_evaluator("claude-sonnet-4-5"), _judge_evaluator("claude-sonnet-4-5")

        _inject_judge_credential(first, "key-a")
        _inject_judge_credential(second, "key-b")

        assert first._judge_model.client.api_key == "key-a"
        assert second._judge_model.client.api_key == "key-b"

    def test_sends_only_the_run_key(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "server-token")
        evaluator = _judge_evaluator("claude-sonnet-4-5")

        _inject_judge_credential(evaluator, "run-key")

        assert evaluator._judge_model.client.auth_headers == {"Authorization": "Bearer run-key"}

    async def test_adk_call_sends_only_the_run_key(self, monkeypatch):
        monkeypatch.setenv(
            "ANTHROPIC_CUSTOM_HEADERS",
            "Authorization: Bearer srv-1\nauthorization: Bearer srv-2\nX-Api-Key: srv\nX-Team: ops\n"
            "anthropic-version: 1999-01-01",
        )
        with _fake_provider() as (url, seen):
            evaluator = _judge_evaluator("claude-haiku-4-5-20251001")
            _inject_judge_credential(evaluator, "run-key", base_url=url)
            await _run_judge(evaluator._judge_model)

        assert len(seen) == 1
        headers = seen[0]
        assert headers.get_all("authorization") == ["Bearer run-key"]
        for name in ("x-api-key", "x-team"):
            assert name not in headers
        # The API needs this header, so the SDK's own value stays.
        assert headers.get_all("anthropic-version") not in (None, ["1999-01-01"])

    def test_api_version_is_refused(self):
        from agentevals.config import BuiltinMetricDef

        with pytest.raises(ValueError, match="takes no API version"):
            BuiltinMetricDef(
                name="hallucinations_v1",
                judge_model="claude-sonnet-4-5",
                judge_api_version="2023-06-01",
                credential_ref="judge",
            )


def test_openai_like_class_outside_the_map_is_refused(monkeypatch):
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.registry import LLMRegistry

    from agentevals.config import BuiltinMetricDef

    class SavesKey(BaseLlm):
        api_key: str | None = None
        base_url: str | None = None

    monkeypatch.setattr(LLMRegistry, "resolve", lambda _self, _model: SavesKey)
    with pytest.raises(ValueError, match="cannot take a run key"):
        BuiltinMetricDef(name="hallucinations_v1", judge_model="gpt-4o-mini", credential_ref="judge")


def test_resolved_class_without_api_key_is_refused(monkeypatch):
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.registry import LLMRegistry

    from agentevals.config import BuiltinMetricDef

    class VertexOnly(BaseLlm):
        base_url: str | None = None

    monkeypatch.setattr(LLMRegistry, "resolve", lambda _self, _model: VertexOnly)
    with pytest.raises(ValueError, match="cannot take a run key"):
        BuiltinMetricDef(name="hallucinations_v1", judge_model="claude-sonnet-4-5", credential_ref="judge")


def test_judge_that_cannot_take_a_key_is_refused(monkeypatch):
    from agentevals import builtin_metrics, config
    from agentevals.config import BuiltinMetricDef

    monkeypatch.setattr(config, "judge_kind", lambda _model: "unsupported")
    monkeypatch.setattr(builtin_metrics, "judge_kind", lambda _model: "unsupported")
    with pytest.raises(ValueError, match="cannot take a run key"):
        BuiltinMetricDef(name="hallucinations_v1", judge_model="claude-sonnet-4-5", credential_ref="judge")
    with pytest.raises(ValueError, match="cannot take a run key"):
        _inject_judge_credential(_judge_evaluator(), "run-key")


def test_judge_kind_imports_no_provider_sdk():
    code = (
        "import sys; from agentevals.config import judge_kind; "
        "assert judge_kind('openai/gpt-4o') == 'litellm'; "
        "print(sorted(m for m in ('anthropic', 'litellm', 'openai') if m in sys.modules))"
    )
    result = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"


def test_apigee_judge_cannot_take_a_run_key():
    from agentevals.config import BuiltinMetricDef

    with pytest.raises(ValueError, match="cannot take a run key"):
        BuiltinMetricDef(name="hallucinations_v1", judge_model="apigee/gemini/gemini-2.5-flash", credential_ref="judge")


def test_api_version_on_a_bare_openai_judge_is_refused():
    from agentevals.config import BuiltinMetricDef

    with pytest.raises(ValueError, match="takes no API version"):
        BuiltinMetricDef(
            name="hallucinations_v1", judge_model="gpt-4o", judge_api_version="2024-10-21", credential_ref="judge"
        )
