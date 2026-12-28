"""Rubric judging with decision models: one yes/no question per rubric, answered with a probability.

A decision model returns typed answers instead of generated text, so a verdict costs one short call
and comes with no rationale. ``explain_failures_with`` names an LLM judge that explains only the
rubrics the decision model failed.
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

# Wording the evaluation in decision_model_judges_eval_202612.md was run with.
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

        return OpenAIDecisionsClassifier(**kwargs)
    if provider == "typesafe":
        from google.adk.integrations.typesafe import TypesafeClassifier

        return TypesafeClassifier(**kwargs)
    raise ValueError(f"unknown decision model provider '{provider}'")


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


class DecisionRubricEvaluator:
    """Judges a rubric metric's invocations with a decision model.

    Rubric selection (eval config, eval case and invocation rubrics) comes from the ADK evaluator of
    the same metric, so a decision judge sees exactly the rubrics an LLM judge would.
    """

    def __init__(
        self,
        rubric_evaluator: Any,
        classifier: Any,
        *,
        metric_name: str,
        threshold: float,
        explain_with: str | None = None,
    ):
        self._rubrics = rubric_evaluator
        self._classifier = classifier
        self._metric_name = metric_name
        self._kind = DECISION_METRICS[metric_name]
        self._threshold = threshold
        self._explain_with = explain_with
        self.notes: dict[str, Any] = {}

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
        results = await _bounded(self._judge(inv, rubrics) for inv, rubrics in plans)
        if self._explain_with:
            await self._explain(plans, results)
        return self._aggregate(results)

    def _state(self, inv: Invocation) -> dict[str, Any]:
        from google.adk.evaluation.llm_as_judge_utils import (
            get_text_from_content,
            get_tool_calls_and_responses_as_json_str,
            get_tool_declarations_as_json_str,
        )

        state: dict[str, Any] = {"user_request": get_text_from_content(inv.user_content) or ""}
        state["tool_calls"] = _json_or_text(get_tool_calls_and_responses_as_json_str(inv.intermediate_data))
        if self._kind == "tool" and inv.app_details:
            state["tool_declarations"] = _json_or_text(get_tool_declarations_as_json_str(inv.app_details))
        if self._kind == "final":
            state["final_response"] = get_text_from_content(inv) or ""
        return state

    async def _judge(self, inv: Invocation, rubrics: list[Rubric]) -> PerInvocationResult:
        from google.adk.evaluation.evaluator import PerInvocationResult
        from google.adk.evaluation.llm_as_judge_utils import get_eval_status
        from google.adk.labs.classifiers import Binary

        if not rubrics:
            return PerInvocationResult(actual_invocation=inv, eval_status=EvalStatus.NOT_EVALUATED)
        # Positional keys: rubric ids may hold characters a decision API does not take as question names.
        questions = {
            f"q{i}": Binary(instructions=_QUESTION.format(text=r.rubric_content.text_property))
            for i, r in enumerate(rubrics)
        }
        response = await self._classifier.classify(input=self._state(inv), questions=questions)
        scores: list[RubricScore] = []
        for i, rubric in enumerate(rubrics):
            answer = response.answers.get(f"q{i}")
            if answer is None or answer.type == "refusal":
                scores.append(DecisionRubricScore(rubric_id=rubric.rubric_id, refused=True))
                continue
            scores.append(
                DecisionRubricScore(
                    rubric_id=rubric.rubric_id,
                    score=1.0 if answer.probability >= 0.5 else 0.0,
                    probability=answer.probability,
                    confidence=answer.confidence,
                )
            )
        if any(s.score is None for s in scores):
            return PerInvocationResult(
                actual_invocation=inv, rubric_scores=scores, eval_status=EvalStatus.NOT_EVALUATED
            )
        score = sum(s.score for s in scores) / len(scores)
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
            explainer = get_evaluator(EvalMetric(metric_name=self._metric_name, criterion=criterion))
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
        errors = [o for o in outcomes if isinstance(o, BaseException)]
        if errors:
            logger.warning("explaining failed rubrics with %s failed: %s", self._explain_with, errors[0])
            self.notes.setdefault("warnings", []).append(
                f"could not explain failed rubrics with {self._explain_with}: {errors[0]}"
            )

    def _aggregate(self, results: list[PerInvocationResult]) -> EvaluationResult:
        from google.adk.evaluation.evaluator import EvaluationResult
        from google.adk.evaluation.llm_as_judge_utils import get_eval_status

        all_scores = [s for r in results for s in r.rubric_scores or []]
        refused = sum(1 for s in all_scores if getattr(s, "refused", False))
        by_id: dict[str, list[float]] = {}
        for s in all_scores:
            if s.score is not None:
                by_id.setdefault(s.rubric_id, []).append(s.score)
        overall_rubrics = [RubricScore(rubric_id=rid, score=sum(v) / len(v)) for rid, v in by_id.items()]
        if refused:
            self.notes["reason"] = f"decision model refused {refused} of {len(all_scores)} rubrics"
            return EvaluationResult(
                overall_eval_status=EvalStatus.NOT_EVALUATED,
                per_invocation_results=results,
                overall_rubric_scores=overall_rubrics,
            )
        judged = [r.score for r in results if r.score is not None]
        if not judged:
            return EvaluationResult(overall_eval_status=EvalStatus.NOT_EVALUATED, per_invocation_results=results)
        overall = sum(judged) / len(judged)
        return EvaluationResult(
            overall_score=overall,
            overall_eval_status=get_eval_status(overall, self._threshold),
            per_invocation_results=results,
            overall_rubric_scores=overall_rubrics,
        )
