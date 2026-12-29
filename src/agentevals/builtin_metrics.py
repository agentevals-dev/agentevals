"""Built-in ADK metric evaluation — criteria construction and evaluator resolution."""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from google.adk.evaluation.eval_case import (
    IntermediateData,
    Invocation,
    InvocationEvent,
    InvocationEvents,
    get_all_tool_calls,
)
from google.adk.evaluation.eval_metrics import (
    BaseCriterion,
    EvalMetric,
    HallucinationsCriterion,
    JudgeModelOptions,
    LlmAsAJudgeCriterion,
    LlmBackedUserSimulatorCriterion,
    MetricInfo,
    RubricsBasedCriterion,
    ToolTrajectoryCriterion,
)
from google.adk.evaluation.eval_rubrics import Rubric, RubricContent
from google.adk.evaluation.evaluator import EvaluationResult, Evaluator

from .config import (
    INFORMATIONAL_METRICS,
    MAX_RUBRIC_ID_LENGTH,
    MAX_RUBRIC_TEXT_LENGTH,
    MAX_RUBRICS_PER_INVOCATION,
    METRICS_NEEDING_LLM,
    RUBRIC_METRIC_TYPES,
    judge_kind,
    keyed_openai_classes,
)
from .decision_judges import DecisionRubricEvaluator, DecisionRubricScore, build_classifier
from .resolvers import get_resolved_credential

logger = logging.getLogger(__name__)

_DECISION_DETAIL_FIELDS = {"probability", "confidence", "refused", "rationale_by", "explainer_disagrees"}

METRICS_NEEDING_EXPECTED = {
    "tool_trajectory_avg_score",
    "response_match_score",
    "response_evaluation_score",
    "final_response_match_v2",
}

# ADK judges these once on the last invocation with the whole conversation as context, using only
# that invocation's rubrics, and reports the earlier invocations as NOT_EVALUATED.
CONVERSATION_RUBRIC_METRICS = frozenset({"rubric_based_multi_turn_trajectory_quality_v1"})

METRICS_NEEDING_GCP = {
    "response_evaluation_score",
    "safety_v1",
    "multi_turn_task_success_v1",
    "multi_turn_trajectory_quality_v1",
    "multi_turn_tool_use_quality_v1",
}

# Scored on the conversation's text: on traces captured without message content they would grade
# an empty answer and fail.
METRICS_NEEDING_CONTENT = frozenset({*METRICS_NEEDING_LLM, *METRICS_NEEDING_GCP, "response_match_score"})

# Their judge also sees the tool calls, and a rubric can be about the calls alone ("calls the
# geocoding tool"), so they are skipped only when a trace has neither message text nor tool calls.
METRICS_GRADED_ON_TOOL_CALLS = frozenset({"rubric_based_tool_use_quality_v1"})

NO_CONTENT_REASON = "the traces carry no message content; capture message content to score this metric"

DEFAULT_THRESHOLD = 0.5


_METRIC_CATEGORIES = {
    "tool_trajectory_avg_score": "trajectory",
    "response_match_score": "response",
    "response_evaluation_score": "response",
    "final_response_match_v2": "response",
    "rubric_based_final_response_quality_v1": "quality",
    "rubric_based_tool_use_quality_v1": "quality",
    "hallucinations_v1": "safety",
    "safety_v1": "safety",
    "per_turn_user_simulator_quality_v1": "simulation",
    "multi_turn_task_success_v1": "multi-turn",
    "multi_turn_trajectory_quality_v1": "multi-turn",
    "multi_turn_tool_use_quality_v1": "multi-turn",
    "rubric_based_multi_turn_trajectory_quality_v1": "multi-turn",
    **dict.fromkeys(INFORMATIONAL_METRICS, "efficiency"),
}


@dataclass(frozen=True, slots=True)
class MetricDescription:
    name: str
    category: str
    description: str
    requires_eval_set: bool
    requires_llm: bool
    requires_gcp: bool
    requires_rubrics: bool
    working: bool
    informational: bool


def registered_metric_infos() -> list[MetricInfo]:
    """ADK's standard metrics, in the order its registry lists them.

    Read from the info providers, not from ``DEFAULT_METRIC_EVALUATOR_REGISTRY``: importing the
    registry imports every evaluator, the Vertex AI and ROUGE ones included, which takes seconds
    and several hundred MiB on a process that only needs names and descriptions. An ADK release
    that moved or renamed a provider is read from the registry instead.
    """
    try:
        return _metric_infos_from_providers()
    except (ImportError, AttributeError) as exc:
        _warn_registry_fallback("the metric catalog", exc)
        from google.adk.evaluation.metric_evaluator_registry import DEFAULT_METRIC_EVALUATOR_REGISTRY

        return DEFAULT_METRIC_EVALUATOR_REGISTRY.get_registered_metrics()


def _metric_infos_from_providers() -> list[MetricInfo]:
    from google.adk.evaluation import metric_info_providers as providers
    from google.adk.evaluation.eval_metrics import PrebuiltMetrics

    return [
        provider.get_metric_info()
        for provider in (
            providers.TrajectoryEvaluatorMetricInfoProvider(),
            providers.ToolParameterMatchEvaluatorMetricInfoProvider(),
            providers.ResponseEvaluatorMetricInfoProvider(PrebuiltMetrics.RESPONSE_EVALUATION_SCORE.value),
            providers.ResponseEvaluatorMetricInfoProvider(PrebuiltMetrics.RESPONSE_MATCH_SCORE.value),
            providers.SafetyEvaluatorV1MetricInfoProvider(),
            providers.MultiTurnTaskSuccessV1MetricInfoProvider(),
            providers.MultiTurnTrajectoryQualityV1MetricInfoProvider(),
            providers.MultiTurnToolUseQualityV1MetricInfoProvider(),
            providers.FinalResponseMatchV2EvaluatorMetricInfoProvider(),
            providers.RubricBasedFinalResponseQualityV1EvaluatorMetricInfoProvider(),
            providers.HallucinationsV1EvaluatorMetricInfoProvider(),
            providers.RubricBasedToolUseV1EvaluatorMetricInfoProvider(),
            providers.PerTurnUserSimulatorQualityV1MetricInfoProvider(),
            providers.RubricBasedMultiTurnTrajectoryMetricInfoProvider(),
            providers.ToolCallCountV1MetricInfoProvider(),
            providers.InferenceCallCountV1MetricInfoProvider(),
            providers.TokenUsageV1MetricInfoProvider(),
            providers.InvocationDurationV1MetricInfoProvider(),
        )
    ]


_registry_fallbacks_warned: set[str] = set()


def _warn_registry_fallback(what: str, reason: object) -> None:
    """Warn once per subject: the fallback works, but its first use costs seconds."""
    if what in _registry_fallbacks_warned:
        return
    _registry_fallbacks_warned.add(what)
    logger.warning(
        "Loading ADK's full metric registry for %s (%s). This is slow on first use; "
        "agentevals may need an update for this google-adk release.",
        what,
        reason,
    )


def metric_catalog() -> list[MetricDescription]:
    """The built-in metrics agentevals can run."""
    from .config import UNSUPPORTED_BUILTIN_METRICS

    out = []
    for metric in registered_metric_infos():
        name = metric.metric_name
        if name in UNSUPPORTED_BUILTIN_METRICS:
            continue
        rubrics = name.startswith("rubric_based_")
        out.append(
            MetricDescription(
                name=name,
                category=_METRIC_CATEGORIES.get(name, "other"),
                description=metric.description or "No description available",
                requires_eval_set=name in METRICS_NEEDING_EXPECTED,
                requires_llm=name in METRICS_NEEDING_LLM,
                requires_gcp=name in METRICS_NEEDING_GCP,
                requires_rubrics=rubrics,
                working=not rubrics or name in RUBRIC_METRIC_TYPES,
                informational=name in INFORMATIONAL_METRICS,
            )
        )
    return out


def _to_invocation_events(inv: Invocation, model_calls: Sequence[InvocationEvent] = ()) -> Invocation:
    """Return a copy of *inv* with ``intermediate_data`` shaped as ``InvocationEvents``.

    ADK's own runtime (``EvaluationGenerator.convert_events_to_eval_invocations``) always
    emits actual invocations as ``InvocationEvents``, and several evaluators read only that
    variant of the ``IntermediateDataType`` union: ``hallucinations_v1`` and the multi-turn
    Vertex metrics treat ``IntermediateData`` as an empty trajectory, so the judge never
    sees tool outputs. The bridge preserves source-owned events; older eval sets may still
    carry flat ``IntermediateData`` and pass through this compatibility adapter.

    Each tool call is followed by its response, matched by ``id`` first, then by tool name
    in order among responses whose ``id`` matches no call (instrumentations disagree on call
    ids, e.g. positional ids in LLM messages vs per-execution ids on tool spans). Responses
    that still have no call are appended rather than dropped, because missing evidence makes
    the hallucinations judge label grounded claims as unsupported. Legacy flat data uses
    its sole captured agent owner, or ``"agent"`` when no ownership metadata is available.
    Multiple captured owners are ambiguous after flattening and cannot be reconstructed.

    *model_calls* are appended as given: content-less model call events that ADK's token and
    inference call counts read, and that every other evaluator skips.
    """
    from google.genai import types as genai_types

    if inv.intermediate_data is None or isinstance(inv.intermediate_data, InvocationEvents):
        if not model_calls:
            return inv
        events = list(inv.intermediate_data.invocation_events) if inv.intermediate_data else []
        if events[-len(model_calls) :] != list(model_calls):
            events.extend(model_calls)
        return inv.model_copy(update={"intermediate_data": InvocationEvents(invocation_events=events)})

    id_: IntermediateData = inv.intermediate_data
    owners = list(inv.app_details.agent_details) if inv.app_details else []
    if len(owners) > 1 and (id_.tool_uses or id_.tool_responses):
        raise ValueError(
            "Legacy flat tool evidence has multiple agent owners; source-owned invocation events are required"
        )
    owner = owners[0] if len(owners) == 1 else "agent"
    call_ids = {tc.id for tc in id_.tool_uses if tc.id}
    responses = list(id_.tool_responses)
    consumed = [False] * len(responses)

    def _claim(tool_call: genai_types.FunctionCall) -> genai_types.FunctionResponse | None:
        for j, tr in enumerate(responses):
            if not consumed[j] and tool_call.id and tr.id == tool_call.id:
                consumed[j] = True
                return tr
        for j, tr in enumerate(responses):
            if not consumed[j] and tr.id not in call_ids and tr.name == tool_call.name:
                consumed[j] = True
                return tr
        return None

    def _response_event(tr: genai_types.FunctionResponse) -> InvocationEvent:
        return InvocationEvent(
            author=owner,
            content=genai_types.Content(role="user", parts=[genai_types.Part(function_response=tr)]),
        )

    events: list[InvocationEvent] = []
    for tool_call in id_.tool_uses:
        events.append(
            InvocationEvent(
                author=owner,
                content=genai_types.Content(role="model", parts=[genai_types.Part(function_call=tool_call)]),
            )
        )
        match = _claim(tool_call)
        if match is not None:
            events.append(_response_event(match))

    events.extend(_response_event(tr) for j, tr in enumerate(responses) if not consumed[j])

    for author, parts in id_.intermediate_responses:
        events.append(
            InvocationEvent(
                author=author or owner,
                content=genai_types.Content(role="model", parts=list(parts)),
            )
        )
    events.extend(model_calls)

    return inv.model_copy(update={"intermediate_data": InvocationEvents(invocation_events=events)})


def _enrich_app_details(invocations: list[Invocation]) -> list[Invocation]:
    """Fill missing event owners with names-only metadata, preserving captured declarations."""
    from google.adk.evaluation.app_details import AgentDetails, AppDetails
    from google.genai import types as genai_types

    enriched = []
    for inv in invocations:
        data = _to_invocation_events(inv).intermediate_data
        captured = inv.app_details.agent_details if inv.app_details else {}
        names_by_owner: dict[str, dict[str, None]] = {}
        for event in data.invocation_events if data else []:
            names = names_by_owner.setdefault(event.author, {})
            for part in event.content.parts or [] if event.content else []:
                if part.function_call and part.function_call.name:
                    names.setdefault(part.function_call.name)
        missing = {
            owner: AgentDetails(
                name=owner,
                tool_declarations=[
                    genai_types.Tool(
                        function_declarations=[genai_types.FunctionDeclaration(name=name) for name in names]
                    )
                ]
                if names
                else [],
            )
            for owner, names in names_by_owner.items()
            if owner not in captured and (names or captured)
        }
        enriched.append(
            inv.model_copy(update={"app_details": AppDetails(agent_details={**captured, **missing})})
            if missing
            else inv
        )
    return enriched


def rubric_strings_to_objects(rubric_texts: list[str]) -> list[Rubric]:
    """Convert plain-text rubric strings into ADK Rubric objects."""
    return [
        Rubric(
            rubric_id=f"rubric_{i}",
            rubric_content=RubricContent(text_property=text),
        )
        for i, text in enumerate(rubric_texts)
    ]


def to_rubric_objects(rubrics: list[str | Rubric] | None) -> list[Rubric]:
    """Plain strings become positional rubrics; ADK ``Rubric`` objects pass through."""
    return [
        Rubric(rubric_id=f"rubric_{index}", rubric_content=RubricContent(text_property=r)) if isinstance(r, str) else r
        for index, r in enumerate(rubrics or [])
    ]


def first_judged_invocation(metric_name: str, actual_invocations: list[Invocation]) -> int:
    if metric_name in CONVERSATION_RUBRIC_METRICS:
        return max(len(actual_invocations) - 1, 0)
    return 0


def attach_case_rubrics(
    metric_name: str,
    actual_invocations: list[Invocation],
    expected_invocations: list[Invocation] | None,
    case_rubrics: list[Rubric] | None,
    criterion_rubrics: list[Rubric] | None = None,
) -> tuple[list[Invocation], list[str]]:
    """Bind case and invocation rubrics without changing ADK types or turn scope.

    Check effective properties before the first judge call, and report dropped
    properties by id and source instead of silently defaulting their type.
    """
    metric_type = RUBRIC_METRIC_TYPES.get(metric_name)
    first_judged = first_judged_invocation(metric_name, actual_invocations)
    attached = []
    warnings = []
    for index, actual in enumerate(actual_invocations):
        expected = expected_invocations[index] if expected_invocations and index < len(expected_invocations) else None
        sources = [
            (f"actual invocation {index}", actual.rubrics or []),
            ("eval case", case_rubrics or []),
            (f"expected invocation {index}", expected.rubrics or [] if expected else []),
        ]
        combined = [r for _, rubrics in sources for r in rubrics]
        for source, rubrics in sources:
            for rubric in rubrics:
                if rubric.type is None:
                    warning = (
                        f"{source} rubric '{rubric.rubric_id}' ignored: type {rubric.type!r}; "
                        f"metric requires {metric_type!r}"
                    )
                elif index < first_judged and rubric.type == metric_type and source != "eval case":
                    warning = (
                        f"{source} rubric '{rubric.rubric_id}' ignored: metric judges the conversation once, "
                        "with the rubrics of its last invocation"
                    )
                else:
                    continue
                if warning not in warnings:
                    warnings.append(warning)
        effective = _effective_rubrics(criterion_rubrics, combined, metric_type)
        ids = [r.rubric_id for r in effective]
        if len(ids) != len(set(ids)):
            raise ValueError(f"Rubric ids must be distinct across metric, case and invocation {index}: {ids}")
        if index >= first_judged:
            _check_rubric_limits(metric_name, index, effective)
        attached.append(actual.model_copy(update={"rubrics": combined}))
    return attached, warnings


def _check_rubric_limits(metric_name: str, index: int, rubrics: list[Rubric]) -> None:
    if len(rubrics) > MAX_RUBRICS_PER_INVOCATION:
        raise ValueError(
            f"Metric '{metric_name}' has {len(rubrics)} rubrics from metric, case and invocation {index}. "
            f"The limit is {MAX_RUBRICS_PER_INVOCATION}"
        )
    if any(len(r.rubric_id) > MAX_RUBRIC_ID_LENGTH for r in rubrics):
        raise ValueError(
            f"Metric '{metric_name}' has a rubric id over {MAX_RUBRIC_ID_LENGTH} characters on invocation {index}"
        )
    too_long = [r.rubric_id for r in rubrics if len(r.rubric_content.text_property or "") > MAX_RUBRIC_TEXT_LENGTH]
    if too_long:
        raise ValueError(
            f"Metric '{metric_name}' has rubric text over {MAX_RUBRIC_TEXT_LENGTH} characters on invocation {index}. "
            "Rubric ids: " + ", ".join(too_long)
        )


def has_rubric_scores(eval_result: EvaluationResult) -> bool:
    return bool(eval_result.overall_rubric_scores) or any(r.rubric_scores for r in eval_result.per_invocation_results)


def _effective_rubrics(
    criterion_rubrics: list[Rubric] | None, invocation_rubrics: list[Rubric] | None, rubric_type: str | None
) -> list[Rubric]:
    """The rubrics the judge sees on one invocation: metric rubrics, then invocation rubrics of the metric's type."""
    return [*(criterion_rubrics or []), *(r for r in invocation_rubrics or [] if rubric_type and r.type == rubric_type)]


def _rubric_texts(rubrics: Iterable[Rubric]) -> dict[str, str]:
    return {r.rubric_id: r.rubric_content.text_property or "" for r in rubrics}


def extract_rubric_details(
    eval_result: EvaluationResult,
    criterion_rubrics: list[Rubric] | None = None,
    rubric_type: str | None = None,
) -> dict[str, Any]:
    """Per-rubric scores, rationale and text, per invocation and overall, from any metric that returns them.

    ``rubric_text`` is empty when no rubric in effect has the id, or overall when scored invocations disagree on it.
    """

    def _score(rubric_score: Any, texts: dict[str, str]) -> dict[str, Any]:
        out = {
            "rubric_id": rubric_score.rubric_id,
            "rubric_text": texts.get(rubric_score.rubric_id, ""),
            "score": rubric_score.score,
            "rationale": rubric_score.rationale,
        }
        if isinstance(rubric_score, DecisionRubricScore):
            out.update(rubric_score.model_dump(include=_DECISION_DETAIL_FIELDS, exclude_none=True))
            if not rubric_score.refused:
                out.pop("refused", None)
        return out

    overall_texts = _rubric_texts(criterion_rubrics or [])
    disagreeing: list[str] = []
    per_invocation = []
    for per_inv_result in eval_result.per_invocation_results:
        actual_inv = per_inv_result.actual_invocation
        texts = _rubric_texts(
            _effective_rubrics(criterion_rubrics, actual_inv.rubrics if actual_inv else None, rubric_type)
        )
        for rubric_id in dict.fromkeys(r.rubric_id for r in per_inv_result.rubric_scores or []):
            if overall_texts.setdefault(rubric_id, texts.get(rubric_id, "")) != texts.get(rubric_id, ""):
                overall_texts[rubric_id] = ""
                if rubric_id not in disagreeing:
                    disagreeing.append(rubric_id)
        per_invocation.append(
            {
                "invocation_id": actual_inv.invocation_id if actual_inv else None,
                "rubric_scores": [_score(r, texts) for r in per_inv_result.rubric_scores or []],
            }
        )
    details: dict[str, Any] = {
        "per_invocation": per_invocation,
        "overall_rubric_scores": [_score(r, overall_texts) for r in eval_result.overall_rubric_scores or []],
    }
    if disagreeing:
        details["warnings"] = [
            f"rubric '{rubric_id}' has different text on the judged invocations, so its overall rubric_text is empty"
            for rubric_id in disagreeing
        ]
    return details


def build_eval_metric(
    metric_name: str,
    judge_model: str | None,
    threshold: float | None,
    rubrics: list[str | Rubric] | None = None,
    match_type: str | None = None,
) -> EvalMetric:
    """Construct an ADK ``EvalMetric`` with the appropriate criterion.

    ``rubrics`` feed the ``rubric_based_*`` metrics' criterion: plain strings
    get positional ids, ADK ``Rubric`` objects are used as given.
    """
    if metric_name in INFORMATIONAL_METRICS:
        return EvalMetric(metric_name=metric_name, threshold=threshold)

    effective_threshold = threshold if threshold is not None else DEFAULT_THRESHOLD

    criterion: BaseCriterion | None = None

    if metric_name == "tool_trajectory_avg_score":
        _match = (
            ToolTrajectoryCriterion.MatchType[match_type] if match_type else ToolTrajectoryCriterion.MatchType.EXACT
        )
        criterion = ToolTrajectoryCriterion(threshold=effective_threshold, match_type=_match)
    elif metric_name == "final_response_match_v2":
        judge_opts = JudgeModelOptions()
        if judge_model:
            judge_opts.judge_model = judge_model
        criterion = LlmAsAJudgeCriterion(
            threshold=effective_threshold,
            judge_model_options=judge_opts,
        )
    elif metric_name == "hallucinations_v1":
        judge_opts = JudgeModelOptions()
        if judge_model:
            judge_opts.judge_model = judge_model
        criterion = HallucinationsCriterion(
            threshold=effective_threshold,
            judge_model_options=judge_opts,
        )
    elif metric_name in RUBRIC_METRIC_TYPES:
        judge_opts = JudgeModelOptions()
        if judge_model:
            judge_opts.judge_model = judge_model
        rubric_objects = to_rubric_objects(rubrics)
        criterion = RubricsBasedCriterion(
            threshold=effective_threshold,
            judge_model_options=judge_opts,
            rubrics=rubric_objects,
        )
    elif metric_name == "per_turn_user_simulator_quality_v1":
        judge_opts = JudgeModelOptions()
        if judge_model:
            judge_opts.judge_model = judge_model
        criterion = LlmBackedUserSimulatorCriterion(
            threshold=effective_threshold,
            judge_model_options=judge_opts,
        )
    elif metric_name in (
        "response_match_score",
        "response_evaluation_score",
        "safety_v1",
        "multi_turn_task_success_v1",
        "multi_turn_trajectory_quality_v1",
        "multi_turn_tool_use_quality_v1",
    ):
        criterion = BaseCriterion(threshold=effective_threshold)

    return EvalMetric(
        metric_name=metric_name,
        threshold=effective_threshold,
        criterion=criterion,
    )


_ADK_EVALUATION = "google.adk.evaluation"
_EFFICIENCY = f"{_ADK_EVALUATION}._efficiency_evaluators"

# Evaluators whose modules import in milliseconds, by metric: the module and the names its class
# has gone by across the supported ADK releases. The rest (Vertex AI and ROUGE backed) resolve
# through ADK's registry, which imports all of them.
DIRECT_EVALUATORS: dict[str, tuple[str, tuple[str, ...]]] = {
    "tool_trajectory_avg_score": (f"{_ADK_EVALUATION}.trajectory_evaluator", ("TrajectoryEvaluator",)),
    "tool_parameter_match": (
        f"{_ADK_EVALUATION}._tool_parameter_match_evaluator",
        ("_ToolParameterMatchEvaluator", "ToolParameterMatchEvaluator"),
    ),
    "final_response_match_v2": ("agentevals.judges", ("FinalResponseMatchV2WithReasoning",)),
    "rubric_based_final_response_quality_v1": (
        f"{_ADK_EVALUATION}.rubric_based_final_response_quality_v1",
        ("RubricBasedFinalResponseQualityV1Evaluator",),
    ),
    "rubric_based_tool_use_quality_v1": (
        f"{_ADK_EVALUATION}.rubric_based_tool_use_quality_v1",
        ("RubricBasedToolUseV1Evaluator",),
    ),
    "rubric_based_multi_turn_trajectory_quality_v1": (
        f"{_ADK_EVALUATION}.rubric_based_multi_turn_trajectory_evaluator",
        ("RubricBasedMultiTurnTrajectoryEvaluator",),
    ),
    "hallucinations_v1": (f"{_ADK_EVALUATION}.hallucinations_v1", ("HallucinationsV1Evaluator",)),
    "tool_call_count_v1": (_EFFICIENCY, ("_ToolCallCountV1Evaluator", "ToolCallCountV1Evaluator")),
    "inference_call_count_v1": (_EFFICIENCY, ("_InferenceCallCountV1Evaluator", "InferenceCallCountV1Evaluator")),
    "token_usage_v1": (_EFFICIENCY, ("_TokenUsageV1Evaluator", "TokenUsageV1Evaluator")),
    "invocation_duration_v1": (_EFFICIENCY, ("_InvocationDurationV1Evaluator", "InvocationDurationV1Evaluator")),
}


def direct_evaluator_class(metric_name: str) -> type[Evaluator] | None:
    """The metric's evaluator class when it can be imported on its own, else ``None``.

    ``None`` also covers an ADK release that moved or renamed the class, so the caller falls back
    to the registry and the metric keeps working, only slower on first use.
    """
    direct = DIRECT_EVALUATORS.get(metric_name)
    if direct is None:
        return None
    import importlib

    module_path, class_names = direct
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        _warn_registry_fallback(f"metric '{metric_name}'", exc)
        return None
    for class_name in class_names:
        evaluator_cls = getattr(module, class_name, None)
        if evaluator_cls is not None:
            return evaluator_cls
    _warn_registry_fallback(f"metric '{metric_name}'", f"no {' or '.join(class_names)} in {module_path}")
    return None


def get_evaluator(eval_metric: EvalMetric) -> Evaluator:
    """A new evaluator for the metric, imported directly when :func:`direct_evaluator_class` has it."""
    evaluator_cls = direct_evaluator_class(eval_metric.metric_name)
    if evaluator_cls is not None:
        return evaluator_cls(eval_metric=eval_metric)  # type: ignore[call-arg]

    from google.adk.evaluation.metric_evaluator_registry import (
        DEFAULT_METRIC_EVALUATOR_REGISTRY,
    )

    return DEFAULT_METRIC_EVALUATOR_REGISTRY.get_evaluator(eval_metric)


def _prepare_evaluator(
    eval_metric: EvalMetric, api_key: str | None, base_url: str | None, api_version: str | None
) -> Evaluator:
    """Build the evaluator and its judge. The first call imports ADK's registry and the judge's SDK,
    which takes seconds, so callers on the event loop run this in a thread."""
    evaluator = get_evaluator(eval_metric)
    if api_key:
        _inject_judge_credential(evaluator, api_key, base_url, api_version)
    _import_litellm_for_judge(evaluator)
    return evaluator


def _import_litellm_for_judge(evaluator: Evaluator) -> None:
    """ADK imports LiteLLM inside the first judge call, on the event loop. Import it here instead."""
    lite_llm = sys.modules.get("google.adk.models.lite_llm")
    if lite_llm is None or not isinstance(getattr(evaluator, "_judge_model", None), lite_llm.LiteLlm):
        return
    # Private ADK function; if a release drops it, the judge still imports LiteLLM on first use.
    ensure_imported = getattr(lite_llm, "_ensure_litellm_imported", None)
    if ensure_imported is not None:
        ensure_imported()


def _without_server_headers(client: Any) -> Any:
    """Drops the headers the SDK read from the server's *_CUSTOM_HEADERS env, which can hold the server's keys.
    A copy() or with_options() reads the env again, also OPENAI_ORG_ID and OPENAI_PROJECT_ID."""
    client._custom_headers = {}
    return client


# LiteLLM serves these providers through an OpenAI SDK client, which agentevals builds itself.
_OPENAI_SDK_LITELLM_PROVIDERS = frozenset({"openai", "azure", "ai21"})

_ALWAYS_UNSET = property(lambda self: None, lambda self, value: None)


@functools.cache
def _run_key_client_class(base: type) -> type:
    """*base* with organization and project always None, because LiteLLM sets OPENAI_ORGANIZATION on a client it gets.
    The name stays, as the SDK sends it in the user agent."""
    return type(base.__name__, (base,), {"organization": _ALWAYS_UNSET, "project": _ALWAYS_UNSET})


def _run_key_openai_client(client_cls: type, **kwargs: Any) -> Any:
    """Builds an OpenAI SDK client of *client_cls* that sends none of the server's custom headers, org or project."""
    return _without_server_headers(_run_key_client_class(client_cls)(**kwargs))


def _litellm_openai_client(model_id: str, api_key: str, base_url: str | None, api_version: str | None) -> Any:
    """The OpenAI SDK client LiteLLM would build for *model_id*, built with only the run key.

    LiteLLM sends to this client's base URL, so it takes the address LiteLLM would use.
    """
    import litellm
    from litellm.litellm_core_utils.url_utils import ensure_api_route
    from litellm.llms.azure.common_utils import BaseAzureLLM, select_azure_base_url_or_endpoint
    from openai import AsyncAzureOpenAI, AsyncOpenAI

    if model_id.split("/", 1)[0] == "azure":
        endpoint = base_url or os.environ.get("AZURE_API_BASE")
        version = api_version or os.environ.get("AZURE_API_VERSION") or litellm.AZURE_DEFAULT_API_VERSION
        if BaseAzureLLM.is_azure_v1_api_version(version):
            v1_base_url = f"{ensure_api_route(endpoint or '', 'openai/v1')}/"
            return _run_key_openai_client(AsyncOpenAI, api_key=api_key, base_url=v1_base_url)
        params = select_azure_base_url_or_endpoint(
            {"api_key": api_key, "azure_endpoint": endpoint, "api_version": version}
        )
        return _run_key_openai_client(AsyncAzureOpenAI, **params)
    default_base_url = litellm.get_llm_provider(model_id)[3]
    return _run_key_openai_client(AsyncOpenAI, api_key=api_key, base_url=base_url or default_base_url)


def _build_judge_model(model_id: str, api_key: str, base_url: str | None = None, api_version: str | None = None):
    """Build the judge model for *model_id* with *api_key* in place of env.

    Raises ValueError for a class that cannot take a run key, so a judge never falls back to Gemini.
    """
    from google.adk.models.lite_llm import LiteLlm
    from google.adk.models.registry import LLMRegistry

    kind = judge_kind(model_id)
    if kind == "litellm":
        kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        if api_version:
            kwargs["api_version"] = api_version
        if model_id.split("/", 1)[0] in _OPENAI_SDK_LITELLM_PROVIDERS:
            kwargs["client"] = _litellm_openai_client(model_id, api_key, base_url, api_version)
        return LiteLlm(model=model_id, **kwargs)
    if kind == "anthropic":
        from anthropic import AsyncAnthropic
        from google.adk.models.anthropic_llm import AnthropicLlm

        # ADK resolves a bare claude-* to Vertex Claude, which takes no key, so call the Anthropic API.
        client = _without_server_headers(AsyncAnthropic(api_key=api_key, base_url=base_url or None))
        return AnthropicLlm(model=model_id, client=client)
    cls = LLMRegistry().resolve(model_id)
    if kind == "openai":
        from openai import AsyncOpenAI

        client = _run_key_openai_client(AsyncOpenAI, api_key=api_key, base_url=base_url or None)
        return keyed_openai_classes()[cls](model=model_id, client=client)
    if kind != "gemini":
        raise ValueError(f"Judge model '{model_id}' cannot take a run key")

    from google.genai import Client
    from google.genai import types as genai_types

    client_kwargs: dict[str, Any] = {"api_key": api_key}
    if base_url or api_version is not None:
        # None keeps the SDK default version (v1beta). An empty string sends none.
        client_kwargs["http_options"] = genai_types.HttpOptions(base_url=base_url, api_version=api_version)
    return cls(model=model_id, client=Client(**client_kwargs))


def _inject_judge_credential(
    evaluator: Evaluator, api_key: str, base_url: str | None = None, api_version: str | None = None
) -> None:
    """Replace a judge evaluator's auto-rater model with one built from *api_key*.

    Keyed on the ADK private seam (``_judge_model_options`` / ``_judge_model``, set by
    ``LlmAsJudge._setup_auto_rater``) rather than on a class, so this single path covers
    ``FinalResponseMatchV2Evaluator``, the ``rubric_based_*_v1`` evaluators, and
    ``HallucinationsV1Evaluator`` (which exposes the same attributes without subclassing
    ``LlmAsJudge``). ``get_evaluator`` returns a fresh instance per evaluation, so mutating
    it here carries no shared state and is safe across concurrent runs.

    TODO(upstream): propose that ADK ``JudgeModelOptions`` carry a credential or a prebuilt
    model instance, so judge auth no longer depends on this private seam or process env.
    """
    opts = getattr(evaluator, "_judge_model_options", None)
    if opts is None or not hasattr(evaluator, "_judge_model"):
        logger.warning("evaluator %s is not judge-backed; cannot inject credential", type(evaluator).__name__)
        return
    model_id = getattr(opts, "judge_model", None)
    if not model_id:
        logger.warning(
            "evaluator %s has no resolved judge_model; skipping credential injection", type(evaluator).__name__
        )
        return
    evaluator._judge_model = _build_judge_model(model_id, api_key, base_url, api_version)


def extract_trajectory_details(eval_result: EvaluationResult) -> dict[str, Any]:
    """Extract expected vs actual tool call details from trajectory evaluation."""
    comparisons = []

    for per_inv_result in eval_result.per_invocation_results:
        actual_inv = per_inv_result.actual_invocation
        expected_inv = per_inv_result.expected_invocation

        actual_tools = []
        expected_tools = []

        if actual_inv and actual_inv.intermediate_data:
            tool_calls = get_all_tool_calls(actual_inv.intermediate_data)
            actual_tools = [{"name": tc.name, "args": tc.args} for tc in tool_calls]

        if expected_inv and expected_inv.intermediate_data:
            tool_calls = get_all_tool_calls(expected_inv.intermediate_data)
            expected_tools = [{"name": tc.name, "args": tc.args} for tc in tool_calls]

        comparisons.append(
            {
                "invocation_id": actual_inv.invocation_id if actual_inv else None,
                "expected": expected_tools,
                "actual": actual_tools,
                "matched": per_inv_result.score == 1.0,
            }
        )

    return {"comparisons": comparisons}


async def evaluate_builtin_metric(
    metric_name: str,
    actual_invocations: list[Invocation],
    expected_invocations: list[Invocation] | None,
    judge_model: str | None,
    threshold: float | None,
    match_type: str | None = None,
    credential_ref: str | None = None,
    judge_base_url: str | None = None,
    judge_api_version: str | None = None,
    expected_reason: str | None = None,
    rubrics: list[str | Rubric] | None = None,
    case_rubrics: list[Rubric] | None = None,
    model_calls: list[list[InvocationEvent]] | None = None,
    decision_backend: tuple[str, str] | None = None,
    explain_failures_with: str | None = None,
):
    """Evaluate a built-in metric. Case rubrics apply to every invocation;
    invocation rubrics apply by position, with their ADK types unchanged.
    Unmatched golden comparisons remain NOT_EVALUATED.
    """
    from .runner import MetricResult

    if metric_name in METRICS_NEEDING_EXPECTED and not expected_invocations:
        return MetricResult(
            metric_name=metric_name,
            eval_status="NOT_EVALUATED",
            details={"reason": expected_reason or "no eval set provided"},
        )

    rubric_warnings: list[str] = []
    rubric_objects = to_rubric_objects(rubrics)
    if metric_name in RUBRIC_METRIC_TYPES:
        try:
            actual_invocations, rubric_warnings = attach_case_rubrics(
                metric_name, actual_invocations, expected_invocations, case_rubrics, rubric_objects
            )
        except ValueError as exc:
            return MetricResult(metric_name=metric_name, error=str(exc), error_type="ValueError")
        first_judged = first_judged_invocation(metric_name, actual_invocations)
        missing = [
            index
            for index, inv in enumerate(actual_invocations)
            if index >= first_judged
            and not rubric_objects
            and not any(r.type == RUBRIC_METRIC_TYPES[metric_name] for r in inv.rubrics or [])
        ]
        if missing or not actual_invocations:
            return MetricResult(
                metric_name=metric_name,
                error=(
                    f"Metric '{metric_name}' requires rubrics applicable to invocations {missing}: "
                    "set 'rubrics' on the evaluator in the eval config, or correctly typed 'rubrics' "
                    "on the matched eval case or its invocations."
                ),
                error_type="ValueError",
                details={"warnings": rubric_warnings} if rubric_warnings else None,
            )

    try:
        api_key = None
        if credential_ref:
            api_key = get_resolved_credential(credential_ref)
            if not api_key:
                return MetricResult(
                    metric_name=metric_name,
                    error=(
                        f"Metric '{metric_name}' references credential '{credential_ref}', "
                        f"which is missing or empty in the run's credentialRefs."
                    ),
                )

        decision_judge: DecisionRubricEvaluator | None = None
        if decision_backend:
            # The ADK evaluator only selects rubrics here, so it gets the default judge, which it never calls.
            eval_metric = build_eval_metric(metric_name, None, threshold, rubrics=rubrics)
            # Both load ADK modules on first use, which takes long enough to stall the event loop.
            rubric_evaluator = await asyncio.to_thread(get_evaluator, eval_metric)
            # A run's base URL is honored only with its key, so an environment key never goes to a configured host.
            classifier = await asyncio.to_thread(
                build_classifier, *decision_backend, api_key=api_key, base_url=judge_base_url if api_key else None
            )
            decision_judge = DecisionRubricEvaluator(
                rubric_evaluator,
                classifier,
                metric_name=metric_name,
                threshold=eval_metric.threshold,
                explain_with=explain_failures_with,
                retry=decision_backend[0] == "gemini",
            )
            evaluator = decision_judge
        else:
            eval_metric = build_eval_metric(metric_name, judge_model, threshold, rubrics=rubrics, match_type=match_type)
            evaluator = await asyncio.to_thread(
                _prepare_evaluator, eval_metric, api_key, judge_base_url, judge_api_version
            )

        calls = model_calls or [[] for _ in actual_invocations]
        actual_invocations = _enrich_app_details(
            [_to_invocation_events(inv, c) for inv, c in zip(actual_invocations, calls, strict=True)]
        )
        if expected_invocations is not None:
            expected_invocations = _enrich_app_details([_to_invocation_events(inv) for inv in expected_invocations])

        if inspect.iscoroutinefunction(evaluator.evaluate_invocations):
            eval_result: EvaluationResult = await evaluator.evaluate_invocations(
                actual_invocations=actual_invocations,
                expected_invocations=expected_invocations,
            )
        else:
            eval_result: EvaluationResult = await asyncio.to_thread(
                evaluator.evaluate_invocations,
                actual_invocations=actual_invocations,
                expected_invocations=expected_invocations,
            )

        per_inv_scores = [r.score for r in eval_result.per_invocation_results]
        per_inv_statuses = [r.eval_status.name for r in eval_result.per_invocation_results]

        details = None
        if metric_name == "tool_trajectory_avg_score":
            details = extract_trajectory_details(eval_result)
        elif metric_name in RUBRIC_METRIC_TYPES or has_rubric_scores(eval_result):
            details = extract_rubric_details(eval_result, rubric_objects, RUBRIC_METRIC_TYPES.get(metric_name))
            if decision_judge is not None:
                details["judge"] = {"kind": "decision", "model": judge_model}
                if explain_failures_with:
                    details["judge"]["explain_failures_with"] = explain_failures_with
                for index, error in decision_judge.errors.items():
                    details["per_invocation"][index]["error"] = error
            judge_warnings = decision_judge.warnings if decision_judge else []
            if rubric_warnings or judge_warnings or "warnings" in details:
                details["warnings"] = [*rubric_warnings, *details.get("warnings", []), *judge_warnings]

        return MetricResult(
            metric_name=metric_name,
            score=eval_result.overall_score,
            eval_status=eval_result.overall_eval_status.name,
            per_invocation_scores=per_inv_scores,
            per_invocation_statuses=per_inv_statuses,
            details=details,
        )

    except Exception as exc:
        logger.exception("Failed to evaluate metric '%s'", metric_name)
        return MetricResult(
            metric_name=metric_name,
            error=str(exc),
            error_type=type(exc).__name__,
        )
