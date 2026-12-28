"""Rubric judging with decision models: one yes/no question per rubric, answered with a probability.

A decision model returns typed answers instead of generated text, so a verdict costs one short call
and comes with no rationale. ``explain_failures_with`` names an LLM judge that explains only the
rubrics the decision model failed.

Results follow ADK's LLM judge: a turn whose call fails or whose answers are incomplete is
NOT_EVALUATED and left out of the overall score, and the overall score averages every rubric score.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Iterable
from typing import TYPE_CHECKING, Any, Literal

from google.adk.evaluation.eval_metrics import EvalStatus
from google.adk.evaluation.eval_rubrics import RubricScore
from pydantic import Field

if TYPE_CHECKING:
    from google.adk.evaluation.eval_case import Invocation
    from google.adk.evaluation.eval_rubrics import Rubric
    from google.adk.evaluation.evaluator import EvaluationResult, PerInvocationResult

logger = logging.getLogger(__name__)

JudgeKind = Literal["llm", "decision"]

DECISION_METRICS = {
    "rubric_based_final_response_quality_v1": "final",
    "rubric_based_tool_use_quality_v1": "tool",
}

_GEMINI_DECISION = re.compile(r"^gemini-decision[\w.-]*$")
_JEV = re.compile(r"^jev[\w.-]*$")
_PREFIXES = {"gemini/": "gemini", "openai/": "openai", "typesafe/": "typesafe"}
SUPPORTED_FORMS = (
    "gemini-decision-*, jev-*, typesafe/<model>, or gemini/<model> and openai/<model> with judge_kind: decision"
)

MAX_CONCURRENT_CALLS = 8
MAX_ERROR_CHARS = 500

# ADK's Gemini classifier does not retry, while ADK retries its LLM judges on these statuses. The
# OpenAI SDK and the TypeSafe classifier retry on their own. A 400, such as a turn over the model's
# input limit, fails the same way every time.
RETRY_DELAYS = (1.0, 4.0)
_RETRYABLE_STATUS = re.compile(r"request failed with (408|429|500|502|503|504|529)\b")

_QUESTION = "Is this statement about the agent's turn true? {text}"


def decision_backend(model_id: str | None, judge_kind: JudgeKind | None = None) -> tuple[str, str] | None:
    """The (provider, model) a judge id runs on when it is a decision model, else None.

    Ids that name a decision model run as one unless judge_kind is "llm". Ids that read like a chat
    model, such as openai/gpt-6-luna, need judge_kind "decision".
    """
    if judge_kind == "llm" or not model_id:
        return None
    provider, model = next(
        ((p, model_id[len(prefix) :]) for prefix, p in _PREFIXES.items() if model_id.startswith(prefix)),
        (None, model_id),
    )
    if provider in (None, "gemini") and _GEMINI_DECISION.match(model):
        return "gemini", model
    if provider == "typesafe" or (provider is None and _JEV.match(model)):
        return "typesafe", model
    if judge_kind == "decision":
        if provider in ("gemini", "openai") and model:
            return provider, model
        raise ValueError(
            f"judge model '{model_id}' is not a decision model agentevals can call. Use {SUPPORTED_FORMS}."
        )
    return None


def build_classifier(provider: str, model: str, api_key: str | None = None, base_url: str | None = None) -> Any:
    kwargs = {"model": model, "api_key": api_key, "base_url": base_url or None}
    if provider == "gemini":
        from google.adk.labs.classifiers import GeminiDecisionsClassifier

        return GeminiDecisionsClassifier(**kwargs)
    if provider == "openai":
        from google.adk.integrations.openai import OpenAIDecisionsClassifier

        if api_key:
            from openai import AsyncOpenAI

            from .builtin_metrics import _run_key_openai_client

            # Built here so a run key's client drops the server's own headers, organization and project.
            client = _run_key_openai_client(AsyncOpenAI(api_key=api_key, base_url=base_url or None))
            return OpenAIDecisionsClassifier(model=model, client=client)
        return OpenAIDecisionsClassifier(**kwargs)
    if provider == "typesafe":
        from google.adk.integrations.typesafe import TypesafeClassifier

        return TypesafeClassifier(**kwargs)
    raise ValueError(f"unknown decision model provider '{provider}'")


def is_retryable(exc: BaseException) -> bool:
    import httpx

    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError, TimeoutError)):
        return True
    return isinstance(exc, RuntimeError) and bool(_RETRYABLE_STATUS.search(str(exc)))


class DecisionRubricScore(RubricScore):
    """A rubric verdict from a decision model. ``score`` is 1 when probability >= 0.5, else 0."""

    probability: float | None = Field(default=None, description="Probability that the rubric holds.")
    confidence: float | None = Field(default=None, description="The model's confidence, when it reports one.")
    refused: bool = Field(default=False, description="The model declined to answer, so the rubric has no score.")
    rationale_by: str | None = Field(default=None, description="The LLM judge that wrote the rationale.")
    explainer_disagrees: bool | None = Field(
        default=None, description="The explaining LLM judge found the rubric met, against the decision model."
    )


async def _bounded(coros: Iterable[Awaitable[Any]], return_exceptions: bool = False) -> list[Any]:
    limit = asyncio.Semaphore(MAX_CONCURRENT_CALLS)

    async def run(coro: Awaitable[Any]) -> Any:
        async with limit:
            return await coro

    return await asyncio.gather(*(run(c) for c in coros), return_exceptions=return_exceptions)


def _json_or_text(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]


def _agent_name(inv: Invocation) -> str | None:
    """The agent whose instructions ADK's final response judge reads."""
    from google.adk.evaluation.eval_case import InvocationEvents

    events = inv.intermediate_data
    if isinstance(events, InvocationEvents) and events.invocation_events:
        return events.invocation_events[0].author
    if inv.app_details and inv.app_details.agent_details:
        return next(iter(inv.app_details.agent_details))
    return None


class DecisionRubricEvaluator:
    """Judges a rubric metric's invocations with a decision model.

    Rubric selection (eval config, eval case and invocation rubrics), the turn content sent and the
    overall score follow the ADK evaluator of the same metric, so a decision judge sees what an LLM
    judge would and its score aggregates the same way.

    ``errors`` maps the index of each turn whose call failed to the error, and ``warnings`` lists
    what the result should say about refusals, failed calls and missing explanations.
    """

    def __init__(
        self,
        rubric_evaluator: Any,
        classifier: Any,
        *,
        metric_name: str,
        threshold: float,
        explain_with: str | None = None,
        retry: bool = False,
    ):
        self._rubrics = rubric_evaluator
        self._classifier = classifier
        self._metric_name = metric_name
        self._threshold = threshold
        self._explain_with = explain_with
        self._retry_delays = RETRY_DELAYS if retry else ()
        self.errors: dict[int, str] = {}
        self.warnings: list[str] = []

    async def evaluate_invocations(
        self,
        actual_invocations: list[Invocation],
        expected_invocations: list[Invocation] | None = None,
        conversation_scenario: Any = None,
    ) -> EvaluationResult:
        plans = []
        for inv in actual_invocations:
            self._rubrics.create_effective_rubrics_list(inv.rubrics)
            plans.append((inv, list(self._rubrics.get_effective_rubrics_list())))
        results = await _bounded(self._judge(i, inv, rubrics) for i, (inv, rubrics) in enumerate(plans))
        if self._explain_with:
            await self._explain(plans, results)
        return self._aggregate(results)

    def _state(self, inv: Invocation) -> dict[str, Any]:
        """The turn as ADK's LLM judge of the same metric is shown it, as JSON."""
        from google.adk.evaluation.llm_as_judge_utils import (
            get_grounding_metadata_as_json_str,
            get_text_from_content,
            get_tool_calls_and_responses_as_json_str,
            get_tool_declarations_as_json_str,
        )

        final = DECISION_METRICS[self._metric_name] == "final"
        state: dict[str, Any] = {}
        if final and inv.app_details and (agent := _agent_name(inv)):
            if instructions := inv.app_details.get_developer_instructions(agent_name=agent):
                state["agent_instructions"] = instructions
        if inv.app_details:
            state["tool_declarations"] = _json_or_text(get_tool_declarations_as_json_str(inv.app_details))
        state["user_request"] = get_text_from_content(inv.user_content) or ""
        state["tool_calls"] = _json_or_text(get_tool_calls_and_responses_as_json_str(inv.intermediate_data))
        if final:
            # ADK writes a placeholder sentence when there is none, which only an LLM prompt needs.
            grounding = _json_or_text(get_grounding_metadata_as_json_str(inv.intermediate_data))
            if not isinstance(grounding, str):
                state["grounding_metadata"] = grounding
            state["final_response"] = get_text_from_content(inv) or ""
        return state

    async def _classify(self, state: dict[str, Any], questions: dict[str, Any]) -> Any:
        for delay in (*self._retry_delays, None):
            try:
                return await self._classifier.classify(input=state, questions=questions)
            except Exception as exc:
                if delay is None or not is_retryable(exc):
                    raise
                logger.info("decision model call failed, retrying in %.0fs: %s", delay, exc)
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _judge(self, index: int, inv: Invocation, rubrics: list[Rubric]) -> PerInvocationResult:
        from google.adk.evaluation.evaluator import PerInvocationResult
        from google.adk.evaluation.llm_as_judge_utils import get_average_rubric_score, get_eval_status
        from google.adk.labs.classifiers import Binary

        not_evaluated = PerInvocationResult(actual_invocation=inv, eval_status=EvalStatus.NOT_EVALUATED)
        if not rubrics:
            return not_evaluated
        # Positional keys: rubric ids may hold characters a decision API does not take as question names.
        questions = {
            f"q{i}": Binary(instructions=_QUESTION.format(text=r.rubric_content.text_property))
            for i, r in enumerate(rubrics)
        }
        try:
            response = await self._classify(self._state(inv), questions)
            answers = [response.answers[f"q{i}"] for i in range(len(rubrics))]
        except Exception as exc:
            logger.warning("decision model call for invocation %d failed: %s", index, exc)
            self.errors[index] = _error_text(exc)
            return not_evaluated
        scores = [
            DecisionRubricScore(rubric_id=rubric.rubric_id, refused=True)
            if answer.type == "refusal"
            else DecisionRubricScore(
                rubric_id=rubric.rubric_id,
                score=1.0 if answer.probability >= 0.5 else 0.0,
                probability=answer.probability,
                confidence=answer.confidence,
            )
            for rubric, answer in zip(rubrics, answers, strict=True)
        ]
        if any(s.refused for s in scores):
            return not_evaluated.model_copy(update={"rubric_scores": scores})
        score = get_average_rubric_score(scores)
        return PerInvocationResult(
            actual_invocation=inv,
            score=score,
            rubric_scores=scores,
            eval_status=get_eval_status(score, self._threshold),
        )

    async def _explain(self, plans: list[tuple[Invocation, list[Rubric]]], results: list[PerInvocationResult]) -> None:
        from google.adk.evaluation.eval_metrics import EvalMetric, JudgeModelOptions, RubricsBasedCriterion

        from .builtin_metrics import get_evaluator

        async def explain_one(inv: Invocation, rubrics: list[Rubric], result: PerInvocationResult) -> None:
            failed_ids = {s.rubric_id for s in result.rubric_scores or [] if s.score == 0.0}
            failed = [r for r in rubrics if r.rubric_id in failed_ids]
            if not failed:
                return
            criterion = RubricsBasedCriterion(
                threshold=self._threshold,
                judge_model_options=JudgeModelOptions(judge_model=self._explain_with, num_samples=1),
                rubrics=failed,
            )
            metric = EvalMetric(metric_name=self._metric_name, criterion=criterion)
            explainer = await asyncio.to_thread(get_evaluator, metric)
            explained = await explainer.evaluate_invocations([inv.model_copy(update={"rubrics": None})])
            per = explained.per_invocation_results[0] if explained.per_invocation_results else None
            by_id = {s.rubric_id: s for s in (per.rubric_scores or [])} if per else {}
            for score in result.rubric_scores or []:
                llm = by_id.get(score.rubric_id)
                if llm is None or not llm.rationale:
                    continue
                score.rationale = llm.rationale
                score.rationale_by = self._explain_with
                score.explainer_disagrees = llm.score == 1.0

        outcomes = await _bounded(
            (explain_one(inv, rubrics, result) for (inv, rubrics), result in zip(plans, results, strict=True)),
            return_exceptions=True,
        )
        # ADK's judge catches its own errors and returns no rationale, so a missing rationale is the signal.
        failed = [s for r in results for s in r.rubric_scores or [] if s.score == 0.0]
        unexplained = sum(1 for s in failed if not s.rationale)
        if unexplained:
            errors = [o for o in outcomes if isinstance(o, BaseException)]
            cause = f": {_error_text(errors[0])}" if errors else ", check that its API key is set"
            self.warnings.append(
                f"{self._explain_with} explained {len(failed) - unexplained} of {len(failed)} failed rubrics{cause}"
            )

    def _aggregate(self, results: list[PerInvocationResult]) -> EvaluationResult:
        # Like ADK's LLM judge, a turn that is not scored adds no rubric scores to the overall score.
        scored_only = [
            r if r.eval_status != EvalStatus.NOT_EVALUATED else r.model_copy(update={"rubric_scores": None})
            for r in results
        ]
        summary = self._rubrics.aggregate_invocation_results(scored_only)
        refused = [i for i, r in enumerate(results) if any(getattr(s, "refused", False) for s in r.rubric_scores or [])]
        if refused:
            self.warnings.append(f"decision model refused to answer on invocations {refused}, which are not evaluated")
        if self.errors:
            first = next(iter(self.errors.values()))
            self.warnings.append(
                f"decision model call failed on invocations {sorted(self.errors)}, which are not evaluated: {first}"
            )
        return summary.model_copy(update={"per_invocation_results": results})
