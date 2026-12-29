"""Configuration for agentevals runs."""

from __future__ import annotations

import functools
import re
import sys
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel


def _normalize_trajectory_match_type(v: str | None) -> str | None:
    valid = {"EXACT", "IN_ORDER", "ANY_ORDER"}
    if v is not None and v.upper() not in valid:
        raise ValueError(f"Invalid trajectory_match_type '{v}'. Valid values: {sorted(valid)}")
    return v.upper() if v is not None else v


UNSUPPORTED_BUILTIN_METRICS = {
    "per_turn_user_simulator_quality_v1": "it scores a simulated user, and agentevals evaluates recorded traces",
}

# Rubric metrics that take rubrics, with the ADK rubric type each one keeps from eval case and
# invocation rubrics. ADK never filters config rubrics by type.
RUBRIC_METRIC_TYPES = {
    "rubric_based_final_response_quality_v1": "FINAL_RESPONSE_QUALITY",
    "rubric_based_tool_use_quality_v1": "TOOL_USE_QUALITY",
    "rubric_based_multi_turn_trajectory_quality_v1": "TRAJECTORY_QUALITY",
}

# Metrics that report a value to track and never pass or fail, so they take no threshold. ADK
# reports them as INFORMATIONAL and rejects a threshold. Kept as a constant because reading ADK's
# metric registry loads every evaluator; a test holds it equal to ADK's requires_threshold flags.
INFORMATIONAL_METRICS = frozenset(
    {"tool_call_count_v1", "inference_call_count_v1", "token_usage_v1", "invocation_duration_v1"}
)

# Built-in metrics that call an LLM judge.
METRICS_NEEDING_LLM = frozenset(
    {
        "final_response_match_v2",
        "rubric_based_final_response_quality_v1",
        "hallucinations_v1",
        "rubric_based_tool_use_quality_v1",
        "rubric_based_multi_turn_trajectory_quality_v1",
        "per_turn_user_simulator_quality_v1",
    }
)

# Metrics a decision model can judge, with the part of the turn each one scores.
DECISION_METRICS = {
    "rubric_based_final_response_quality_v1": "final",
    "rubric_based_tool_use_quality_v1": "tool",
}
_GEMINI_DECISION = re.compile(r"^gemini-decision[\w.-]*$")
_JEV = re.compile(r"^jev[\w.-]*$")
_DECISION_PREFIXES = {"gemini/": "gemini", "openai/": "openai", "typesafe/": "typesafe"}
_DECISION_FORMS = (
    "gemini-decision-*, jev-*, typesafe/<model>, or gemini/<model> and openai/<model> with judge_kind: decision"
)

# Caps on the rubrics the judge gets per invocation. The config check here runs first.
# builtin_metrics.attach_case_rubrics applies them again after eval set rubrics join.
MAX_RUBRICS_PER_INVOCATION = 20
MAX_RUBRIC_TEXT_LENGTH = 1000
MAX_RUBRIC_ID_LENGTH = 128

GroupBy = Literal["auto", "trace", "conversation"]

# LiteLLM providers checked to use only a judge's run key. A provider is left out until checked.
RUN_KEY_LITELLM_PROVIDERS = frozenset(
    {
        "openai",
        "azure",
        "azure_ai",
        "ai21",
        "anthropic",
        "bedrock",
        "cohere",
        "deepseek",
        "fireworks_ai",
        "groq",
        "mistral",
        "ollama",
        "ollama_chat",
        "together_ai",
    }
)


class RubricDef(BaseModel):
    """A named property for a rubric metric, without ADK-specific configuration."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    id: str = Field(min_length=1, max_length=MAX_RUBRIC_ID_LENGTH)
    text: str = Field(min_length=1, max_length=MAX_RUBRIC_TEXT_LENGTH)

    @field_validator("id", "text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Rubric id and text must not be blank")
        return value


@functools.cache
def keyed_openai_classes() -> dict[type, type]:
    """Maps each ADK OpenAI class to a subclass that leaves the injected client out of saved results."""
    from google.adk.integrations.openai import OpenAILlm, OpenAIResponsesLlm
    from openai import AsyncOpenAI

    class JudgeOpenAILlm(OpenAILlm):
        client: AsyncOpenAI | None = Field(default=None, exclude=True, repr=False)

    class JudgeOpenAIResponsesLlm(OpenAIResponsesLlm):
        client: AsyncOpenAI | None = Field(default=None, exclude=True, repr=False)

    return {OpenAILlm: JudgeOpenAILlm, OpenAIResponsesLlm: JudgeOpenAIResponsesLlm}


def decision_model(model_id: str | None, kind: str | None = None) -> tuple[str, str] | None:
    """The (provider, model) a judge id runs on when it is a decision model, else None.

    Ids that name a decision model run as one unless kind is "llm". Ids that read like a chat model,
    such as openai/gpt-6-luna, need kind "decision". Parses the id only, so validation imports no SDK.
    """
    if kind == "llm" or not model_id:
        return None
    provider, model = next(
        ((p, model_id[len(prefix) :]) for prefix, p in _DECISION_PREFIXES.items() if model_id.startswith(prefix)),
        (None, model_id),
    )
    if provider in (None, "gemini") and _GEMINI_DECISION.match(model):
        return "gemini", model
    if provider == "typesafe" or (provider is None and _JEV.match(model)):
        return "typesafe", model
    if kind == "decision":
        if provider in ("gemini", "openai") and model:
            return provider, model
        raise ValueError(
            f"judge model '{model_id}' is not a decision model agentevals can call. Use {_DECISION_FORMS}."
        )
    return None


def judge_kind(model_id: str | None) -> str | None:
    """How a run key reaches the judge *model_id*: litellm, gemini, anthropic, openai or unsupported.

    None means ADK does not know the id, so it fails later at run time. A None id is ADK's default judge.
    """
    from google.adk.evaluation.eval_metrics import JudgeModelOptions
    from google.adk.models.registry import LLMRegistry

    try:
        cls = LLMRegistry().resolve(model_id or JudgeModelOptions().judge_model)
    except ValueError:
        return None

    def loaded(module: str, *names: str) -> tuple[type, ...]:
        # Runs during request validation, often on the event loop, so it must not import the SDKs.
        # Exact anyway: a class can only subclass these once their module has been imported.
        found = sys.modules.get(module)
        return tuple(c for c in (getattr(found, n, None) for n in names) if c is not None)

    if issubclass(cls, loaded("google.adk.models.lite_llm", "LiteLlm")):
        return "litellm" if (model_id or "").split("/", 1)[0] in RUN_KEY_LITELLM_PROVIDERS else "unsupported"
    if issubclass(cls, loaded("google.adk.models.apigee_llm", "ApigeeLlm")):
        # Apigee calls its proxy with server credentials and ignores an injected client.
        return "unsupported"
    if issubclass(cls, loaded("google.adk.models.google_llm", "Gemini")):
        return "gemini"
    if issubclass(cls, loaded("google.adk.models.anthropic_llm", "AnthropicLlm")):
        return "anthropic"
    if cls in loaded("google.adk.integrations.openai", "OpenAILlm", "OpenAIResponsesLlm"):
        return "openai"
    return "unsupported"


class BuiltinMetricDef(BaseModel):
    """A built-in ADK metric, optionally with threshold/judge overrides."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: str
    type: Literal["builtin"] = "builtin"
    threshold: float | None = Field(default=None, ge=0, le=1)
    judge_model: str | None = None
    trajectory_match_type: str | None = None
    rubrics: list[RubricDef] | None = Field(
        default=None,
        max_length=MAX_RUBRICS_PER_INVOCATION,
        description="Named {id, text} properties, or strings with positional ids, for rubric metrics.",
    )
    credential_ref: str | None = Field(
        default=None,
        description="Logical name of a RunSpec.credential_refs entry whose resolved value is the judge API key.",
    )
    judge_base_url: str | None = Field(
        default=None,
        description="Optional base URL for the judge endpoint. Applies only with credential_ref.",
    )
    judge_api_version: str | None = Field(
        default=None,
        description=(
            "Optional API version the judge sends. Unset uses the SDK default. "
            "An empty string sends none, for a Gemini judge_base_url that already has the version. "
            "Applies only with credential_ref."
        ),
    )
    judge_kind: Literal["llm", "decision"] | None = Field(
        default=None,
        description=(
            "Whether judge_model is an LLM judge or a decision model. Unset: decision for ids that name one "
            "(gemini-decision-*, jev-*, typesafe/<model>), llm otherwise."
        ),
    )
    explain_failures_with: str | None = Field(
        default=None,
        description="LLM judge that explains the rubrics a decision model failed. Uses its provider's environment key.",
    )

    @field_validator("trajectory_match_type")
    @classmethod
    def _validate_trajectory_match_type(cls, v: str | None) -> str | None:
        return _normalize_trajectory_match_type(v)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if v in UNSUPPORTED_BUILTIN_METRICS:
            raise ValueError(f"Built-in metric '{v}' is not supported: {UNSUPPORTED_BUILTIN_METRICS[v]}")
        return v

    @field_validator("rubrics", mode="before")
    @classmethod
    def _normalize_rubrics(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("'rubrics' must be a list of strings or {id, text} mappings")
        return [
            {"id": f"rubric_{index}", "text": entry} if isinstance(entry, str) else entry
            for index, entry in enumerate(value)
        ]

    @field_validator("rubrics")
    @classmethod
    def _unique_rubric_ids(cls, value: list[RubricDef] | None) -> list[RubricDef] | None:
        duplicates = sorted(key for key, count in Counter(r.id for r in value or []).items() if count > 1)
        if duplicates:
            raise ValueError("Rubric ids must be unique within a metric. Duplicate ids: " + ", ".join(duplicates))
        return value

    @model_validator(mode="after")
    def _rubrics_only_on_rubric_metrics(self) -> BuiltinMetricDef:
        if self.rubrics and self.name not in RUBRIC_METRIC_TYPES:
            raise ValueError(
                f"Built-in metric '{self.name}' does not take rubrics. "
                f"Metrics that do: {', '.join(sorted(RUBRIC_METRIC_TYPES))}"
            )
        return self

    def decision_backend(self) -> tuple[str, str] | None:
        """The (provider, model) of a decision model judge, else None."""
        if self.name not in METRICS_NEEDING_LLM:
            return None
        return decision_model(self.judge_model, self.judge_kind)

    @model_validator(mode="after")
    def _decision_judge_fits_metric(self) -> BuiltinMetricDef:
        if self.name not in METRICS_NEEDING_LLM:
            if self.judge_kind or self.explain_failures_with or decision_model(self.judge_model) is not None:
                raise ValueError(
                    f"Built-in metric '{self.name}' has no judge, so it takes no decision model judge_model, "
                    "judge_kind or explain_failures_with"
                )
            return self
        if self.judge_kind == "decision" and not self.judge_model:
            raise ValueError(f"Built-in metric '{self.name}' sets judge_kind: decision, which needs a judge_model")
        backend = decision_model(self.judge_model, self.judge_kind)
        if backend is None:
            if self.explain_failures_with:
                raise ValueError(
                    f"Built-in metric '{self.name}' sets explain_failures_with, which applies only to a decision "
                    "model judge_model"
                )
            return self
        if self.name not in DECISION_METRICS:
            raise ValueError(
                f"Built-in metric '{self.name}' needs an LLM judge, and '{self.judge_model}' is a decision model. "
                f"Decision models work with: {', '.join(sorted(DECISION_METRICS))}"
            )
        if self.judge_api_version is not None:
            raise ValueError(
                f"Built-in metric '{self.name}' sets judge_api_version, which a decision model does not take"
            )
        if self.explain_failures_with and decision_model(self.explain_failures_with) is not None:
            raise ValueError(
                f"Built-in metric '{self.name}' sets explain_failures_with to a decision model; it needs an LLM judge"
            )
        return self

    @model_validator(mode="after")
    def _judge_takes_run_settings(self) -> BuiltinMetricDef:
        if not self.credential_ref and self.judge_api_version is None:
            return self
        if self.decision_backend() is not None:
            return self
        kind = judge_kind(self.judge_model)
        model = self.judge_model or "the default judge"
        if self.credential_ref and kind == "unsupported":
            raise ValueError(
                f"Built-in metric '{self.name}' sets credential_ref, but judge model '{model}' cannot take a run key. "
                "Use a provider-prefixed id that runs through LiteLLM, such as 'anthropic/<model>' or 'openai/<model>'."
            )
        if self.judge_api_version == "":
            if kind not in ("gemini", None):
                raise ValueError(
                    f"Built-in metric '{self.name}' sets an empty judge_api_version, which applies only to a Gemini "
                    "judge. Leave it unset, or set the version the provider needs."
                )
            if not self.judge_base_url:
                raise ValueError(
                    f"Built-in metric '{self.name}' sets an empty judge_api_version, which needs a judge_base_url "
                    "that already has the version"
                )
        elif self.judge_api_version is not None and self.credential_ref and kind in ("openai", "anthropic"):
            raise ValueError(
                f"Built-in metric '{self.name}' sets judge_api_version, but judge model '{model}' takes no API "
                "version. Leave it unset."
            )
        return self

    @model_validator(mode="after")
    def _no_threshold_on_informational_metrics(self) -> BuiltinMetricDef:
        if self.threshold is not None and self.name in INFORMATIONAL_METRICS:
            raise ValueError(
                f"Built-in metric '{self.name}' reports a value and never passes or fails, so it takes no threshold"
            )
        return self


class BaseEvaluatorDef(BaseModel):
    """Shared fields for all executable evaluator definitions."""

    name: str
    threshold: float = Field(default=0.5, ge=0, le=1)
    timeout: int = Field(default=30, description="Subprocess timeout in seconds.")
    config: dict[str, Any] = Field(default_factory=dict)
    executor: str = Field(default="local", description="Execution environment: 'local' or 'docker' (future).")


class CodeEvaluatorDef(BaseEvaluatorDef):
    """An evaluator implemented as an external code file (Python, JavaScript, etc.)."""

    type: Literal["code"] = "code"
    path: str = Field(description="Path to the evaluator file (.py, .js, .ts, etc.).")

    @field_validator("path")
    @classmethod
    def _validate_extension(cls, v: str) -> str:
        from .custom_evaluators import supported_extensions

        suffix = Path(v).suffix.lower()
        allowed = supported_extensions()
        if suffix not in allowed:
            raise ValueError(f"Unsupported evaluator file extension '{suffix}'. Supported: {sorted(allowed)}")
        return v


class RemoteEvaluatorDef(BaseEvaluatorDef):
    """An evaluator fetched from a remote source (GitHub, registry, etc.)."""

    type: Literal["remote"] = "remote"
    source: str = Field(default="github", description="Evaluator source (e.g. 'github').")
    ref: str = Field(description="Source-specific reference (e.g. path within the repo).")

    @field_validator("ref")
    @classmethod
    def _validate_ref(cls, v: str) -> str:
        return validate_remote_ref(v)

    @model_validator(mode="after")
    def _validate_source(self) -> RemoteEvaluatorDef:
        if self.source in _NON_FETCHABLE_SOURCES:
            raise ValueError(f"Evaluator source '{self.source}' cannot be fetched; use a builtin evaluator instead")
        return self


_NON_FETCHABLE_SOURCES = frozenset({"builtin"})
_REF_MAX_LENGTH = 512
_REF_MAX_SEGMENTS = 16
_REF_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$")


def validate_remote_ref(ref: str) -> str:
    """Accept only a plain relative POSIX path to a supported evaluator file.

    The ref is joined into a local cache path and a download URL, so anything
    that could change either base (absolute paths, dot segments, backslashes,
    percent escapes) is rejected rather than normalized.
    """
    from .custom_evaluators import supported_extensions

    if not ref or len(ref) > _REF_MAX_LENGTH:
        raise ValueError(f"Remote evaluator ref must be 1 to {_REF_MAX_LENGTH} characters")
    if "\\" in ref or "%" in ref:
        raise ValueError("Remote evaluator ref must not contain backslashes or percent escapes")
    segments = ref.split("/")
    if len(segments) > _REF_MAX_SEGMENTS:
        raise ValueError(f"Remote evaluator ref must have at most {_REF_MAX_SEGMENTS} path segments")
    if not all(_REF_SEGMENT.fullmatch(seg) for seg in segments):
        raise ValueError(
            "Remote evaluator ref must be a relative path whose segments use only letters, digits, "
            "'_', '-' and single dots between name parts"
        )
    suffix = PurePosixPath(ref).suffix.lower()
    allowed = supported_extensions()
    if suffix not in allowed:
        raise ValueError(f"Unsupported evaluator file extension '{suffix}'. Supported: {sorted(allowed)}")
    return ref


EvaluatorDef = Annotated[
    BuiltinMetricDef | CodeEvaluatorDef | RemoteEvaluatorDef,
    Field(discriminator="type"),
]


def _run_judge_settings(
    name: str, judge_model: str | None, judge_kind: str | None, explain_failures_with: str | None
) -> dict[str, str | None]:
    """The run level judge settings built-in *name* takes.

    A metric without a judge rejects decision settings, so it gets none of them. It still takes an LLM
    judge_model, as it always has.
    """
    if name in METRICS_NEEDING_LLM:
        return {"judge_model": judge_model, "judge_kind": judge_kind, "explain_failures_with": explain_failures_with}
    return {"judge_model": None if decision_model(judge_model, judge_kind) else judge_model}


def make_builtin_evaluator_entries(
    metric_names: list[str] | None,
    *,
    judge_model: str | None = None,
    threshold: float | None = None,
    trajectory_match_type: str | None = None,
    judge_kind: str | None = None,
    explain_failures_with: str | None = None,
) -> list[BuiltinMetricDef]:
    metrics = metric_names if metric_names is not None else ["tool_trajectory_avg_score"]

    evaluators: list[BuiltinMetricDef] = []
    for name in metrics:
        evaluators.append(
            BuiltinMetricDef(
                name=name,
                threshold=None if name in INFORMATIONAL_METRICS else threshold,
                trajectory_match_type=trajectory_match_type,
                **_run_judge_settings(name, judge_model, judge_kind, explain_failures_with),
            )
        )
    return evaluators


def apply_builtin_overrides(
    evaluators: list[EvaluatorDef],
    *,
    judge_model: str | None = None,
    threshold: float | None = None,
    trajectory_match_type: str | None = None,
    judge_kind: str | None = None,
    explain_failures_with: str | None = None,
) -> list[EvaluatorDef]:
    """Return a new evaluator list with run-level overrides applied to built-ins.

    Non-builtin entries pass through unchanged. Each override is only applied
    when the corresponding argument is not None, so callers can pass any subset.
    """
    updated: list[EvaluatorDef] = []
    for evaluator in evaluators:
        if isinstance(evaluator, BuiltinMetricDef):
            payload = evaluator.model_dump(by_alias=False)
            judge = _run_judge_settings(evaluator.name, judge_model, judge_kind, explain_failures_with)
            payload.update({key: value for key, value in judge.items() if value is not None})
            if threshold is not None and evaluator.name not in INFORMATIONAL_METRICS:
                payload["threshold"] = threshold
            if trajectory_match_type is not None:
                payload["trajectory_match_type"] = trajectory_match_type
            updated.append(BuiltinMetricDef.model_validate(payload))
        else:
            updated.append(evaluator)
    return updated


class EvalParams(BaseModel):
    """Evaluation parameters independent of how traces are provided.

    Used by ``run_evaluation_from_traces`` for programmatic / API-driven
    evaluation.  ``EvalRunConfig`` inherits from this and adds file I/O fields.

    Every API checks params by validating this model. Put a new check here, so that save and run agree.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    evaluators: list[EvaluatorDef] = Field(
        default_factory=lambda: [BuiltinMetricDef(name="tool_trajectory_avg_score")],
        description="Evaluator definitions, including built-in evaluators and custom evaluators.",
    )

    @field_validator("evaluators")
    @classmethod
    def _validate_evaluators(cls, v: list[EvaluatorDef]) -> list[EvaluatorDef]:
        if not v:
            raise ValueError("At least one evaluator is required.")
        duplicate_names = sorted(
            name for name, count in Counter(evaluator.name for evaluator in v).items() if count > 1
        )
        if duplicate_names:
            raise ValueError("Evaluator names must be globally unique. Duplicate names: " + ", ".join(duplicate_names))
        return v

    max_concurrent_traces: int = Field(
        default=10,
        ge=1,
        description="Maximum number of traces to evaluate concurrently.",
    )

    max_concurrent_evals: int = Field(
        default=5,
        ge=1,
        description="Maximum number of concurrent evaluator executions (for example LLM API calls).",
    )

    group_by: GroupBy = Field(
        default="auto",
        description=(
            "How traces form evaluation units. 'trace': every trace on its own. 'conversation': traces "
            "sharing agentevals.session_name, gen_ai.conversation.id or session.id are evaluated together. "
            "'auto': conversation when any trace carries agentevals.session_name or the eval set has a "
            "multi turn case, otherwise trace."
        ),
    )


class EvalRunConfig(EvalParams):
    """Full configuration for file-based evaluation runs."""

    trace_files: list[str] = Field(description="Paths to trace files (Jaeger or OTLP JSON, .json or .jsonl).")

    eval_set_file: str | None = Field(
        default=None,
        description="Path to a golden eval set JSON file (ADK EvalSet format).",
    )

    trace_format: str | None = Field(
        default=None,
        description=(
            "Optional explicit trace format override ('jaeger-json' or 'otlp-json'). "
            "Leave unset to auto-detect from file contents."
        ),
    )

    output_format: str = Field(
        default="table",
        description="Output format: 'table', 'json', or 'summary'.",
    )
