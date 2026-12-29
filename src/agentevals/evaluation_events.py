"""Evaluation results as OpenTelemetry ``gen_ai.evaluation.result`` log events.

Each record is parented to the GenAI span it judges, so a backend shows the score next to the
operation, and carries no content: no user input, model output or tool arguments. Metrics with
per turn scores give one record per turn; conversation level metrics give one record on the last
turn. An evaluator error gives ``error.type`` and no score or label. Otherwise the label is one of:

* ``pass`` and ``fail``: the score met the threshold, or did not;
* ``not_evaluated``: the evaluator gave no score (no eval set, say);
* ``informational``: a value to track that never passes or fails (the efficiency metrics).

The GenAI conventions give ``pass`` and ``fail`` as examples and ask an implementation to document
its values; ``docs/opentelemetry-pipeline.md`` lists these for users. The ids use one name on the
records and on the resource: ``agentevals.eval.run.id``, ``agentevals.eval.case.id`` and
``agentevals.eval.set.id``.

Off unless turned on, because it sends results to an external backend. Precedence:

1. ``OTEL_SDK_DISABLED=true`` or ``OTEL_LOGS_EXPORTER=none`` turns it off (the standard switches win);
2. otherwise ``--emit-otel`` (``run``, ``serve``) or ``AGENTEVALS_EVALUATION_EVENTS=true`` turns it on;
3. otherwise it stays off.

``AGENTEVALS_EVALUATION_EVENTS`` and ``AGENTEVALS_EVALUATION_EVENTS_EXPLANATION`` accept
true/false/1/0/yes/no/on/off; anything else is an error. The exporter is configured only by the
standard ``OTEL_EXPORTER_OTLP_*`` variables (logs specific ones first).
A dedicated ``LoggerProvider`` is used, never the global one, and this is the only module that
touches ``opentelemetry._logs`` for emitting.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from ._semconv import (
    AGENTEVALS_EVAL_CASE_ID,
    AGENTEVALS_EVAL_RUN_ID,
    AGENTEVALS_EVAL_SET_ID,
    AGENTEVALS_EVALUATION_SCORE_THRESHOLD,
    AGENTEVALS_EVALUATOR_TYPE,
    ERROR_TYPE,
    EXCEPTION_MESSAGE,
    GEN_AI_AGENT_NAME,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_EVALUATION_EXPLANATION,
    GEN_AI_EVALUATION_NAME,
    GEN_AI_EVALUATION_RESULT_EVENT,
    GEN_AI_EVALUATION_SCORE_LABEL,
    GEN_AI_EVALUATION_SCORE_VALUE,
    GEN_AI_RESPONSE_ID,
    SERVICE_INSTANCE_ID,
    AgentevalsEvaluatorTypeValues,
    ErrorTypeValues,
)
from .otel.identity import EMITTER_SCOPE
from .otel.model import Span, attr_str
from .telemetry import PROCESS_INSTANCE_ID, build_resource, otlp_protocol
from .telemetry import env_flag as _env_flag
from .telemetry import env_true as _env_true
from .telemetry import package_version as _package_version

if TYPE_CHECKING:
    from .config import EvaluatorDef
    from .genai.model import Conversation, Turn
    from .runner import MetricResult

logger = logging.getLogger(__name__)

EVENT_NAME = GEN_AI_EVALUATION_RESULT_EVENT
SCOPE_NAME = EMITTER_SCOPE
ENABLE_ENV = "AGENTEVALS_EVALUATION_EVENTS"
EXPLANATION_ENV = "AGENTEVALS_EVALUATION_EVENTS_EXPLANATION"
MAX_EXPLANATION_CHARS = 2048
FAILURE_LOG_INTERVAL_SECONDS = 60.0
FLUSH_TIMEOUT_SECONDS = 5.0

LABEL_PASS = "pass"
LABEL_FAIL = "fail"
LABEL_NOT_EVALUATED = "not_evaluated"
LABEL_INFORMATIONAL = "informational"
_LABELS = {
    "PASSED": LABEL_PASS,
    "FAILED": LABEL_FAIL,
    "NOT_EVALUATED": LABEL_NOT_EVALUATED,
    "INFORMATIONAL": LABEL_INFORMATIONAL,
}


def disabled_by_otel() -> bool:
    """The standard switches that silence telemetry for the whole process."""
    return _env_true("OTEL_SDK_DISABLED") or os.environ.get("OTEL_LOGS_EXPORTER", "").strip().lower() == "none"


def validate_env() -> None:
    """Fail fast on an unrecognized switch value (called when the CLI and the server start)."""
    _env_flag(ENABLE_ENV)
    _env_flag(EXPLANATION_ENV)


def enabled() -> bool:
    if disabled_by_otel():
        return False
    return _requested or bool(_env_flag(ENABLE_ENV))


def instance_id() -> str:
    """The ``service.instance.id`` this process emits with (used by the live feedback guard)."""
    value = build_resource().attributes.get(SERVICE_INSTANCE_ID)
    return str(value) if value else PROCESS_INSTANCE_ID


def _exporter_from_env() -> Any:
    if otlp_protocol("LOGS") == "grpc":
        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
    else:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    return OTLPLogExporter()


def _evaluator_type(evaluator: EvaluatorDef | None) -> str | None:
    if evaluator is None or evaluator.type != "builtin":
        return None
    from .builtin_metrics import METRICS_NEEDING_GCP, METRICS_NEEDING_LLM

    if evaluator.decision_backend() is not None:
        return AgentevalsEvaluatorTypeValues.DECISION_MODEL
    if evaluator.name in METRICS_NEEDING_LLM | METRICS_NEEDING_GCP:
        return AgentevalsEvaluatorTypeValues.LLM_JUDGE
    return AgentevalsEvaluatorTypeValues.DETERMINISTIC


def _threshold(evaluator: EvaluatorDef | None) -> float | None:
    if evaluator is None:
        return None
    if evaluator.type != "builtin":
        return evaluator.threshold
    from .builtin_metrics import DEFAULT_THRESHOLD
    from .config import INFORMATIONAL_METRICS

    if evaluator.name in INFORMATIONAL_METRICS:
        return None
    return evaluator.threshold if evaluator.threshold is not None else DEFAULT_THRESHOLD


def _explanation(metric: MetricResult, index: int | None = None) -> str | None:
    """The metric's own explanation, else the judge's rubric rationales for the turn at ``index``."""
    details = metric.details if isinstance(metric.details, Mapping) else {}
    for key in ("explanation", "rationale", "reason"):
        value = details.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MAX_EXPLANATION_CHARS]
    per_invocation = details.get("per_invocation")
    if index is None or not isinstance(per_invocation, list) or index >= len(per_invocation):
        return None
    turn = per_invocation[index]
    return _rubric_rationales(turn.get("rubric_scores") if isinstance(turn, Mapping) else None)


def _rubric_rationales(scores: Any) -> str | None:
    """One ``rubric_id: rationale`` line per rubric, lowest score first, all within the limit.

    Lowest first so a ``fail`` leads with the rubrics that failed. The limit is shared: short lines
    stay whole, long ones split what is left and end in an ellipsis, so every rubric shows.
    """
    if not isinstance(scores, list):
        return None
    rated = [
        (s.get("score") if isinstance(s.get("score"), (int, float)) else float("inf"), s.get("rubric_id"), text)
        for s in scores
        if isinstance(s, Mapping) and isinstance(s.get("rationale"), str) and (text := s["rationale"].strip())
    ]
    if not rated:
        return None
    lines = [f"{rubric_id}: {text}" for _, rubric_id, text in sorted(rated, key=lambda r: r[0])]
    budget = MAX_EXPLANATION_CHARS - (len(lines) - 1)
    for placed, i in enumerate(sorted(range(len(lines)), key=lambda i: len(lines[i]))):
        share = max(budget // (len(lines) - placed), 1)
        if len(lines[i]) > share:
            lines[i] = lines[i][: share - 1] + "\u2026"
        budget -= len(lines[i])
    return "\n".join(lines)


def evaluated_span(turn: Turn) -> tuple[str, str]:
    """The GenAI span a turn's results attach to: its agent or workflow anchor, else its final call.

    A root anchored turn's anchor can be a non GenAI span (an HTTP server span, say); the event
    should hang off the GenAI operation being evaluated. The API reports the same span in each
    ``TurnRef``, so its clients attach results where these records go.
    """
    calls = turn.llm_calls
    if turn.anchor_kind != "root" or not calls:
        return turn.ref.trace_id, turn.ref.span_id
    call_refs = {(c.ref.trace_id, c.ref.span_id) for c in calls}
    call_refs |= {(c.wrapper_ref.trace_id, c.wrapper_ref.span_id) for c in calls if c.wrapper_ref}
    if (turn.ref.trace_id, turn.ref.span_id) in call_refs:
        return turn.ref.trace_id, turn.ref.span_id
    final = max(calls, key=lambda c: (c.end_ns, c.start_ns))
    return final.ref.trace_id, final.ref.span_id


class EvaluationEmitter:
    def __init__(self, exporter: Any | None = None, *, explanation: bool | None = None):
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        self.resource = build_resource()
        self.explanation = bool(_env_flag(EXPLANATION_ENV)) if explanation is None else explanation
        self._provider = LoggerProvider(resource=self.resource)
        self._provider.add_log_record_processor(BatchLogRecordProcessor(exporter or _exporter_from_env()))
        self._logger = self._provider.get_logger(SCOPE_NAME, _package_version())
        self._last_failure_log: float | None = None
        self._lock = threading.Lock()

    def _record(self, span: tuple[str, str], attributes: Mapping[str, Any]) -> None:
        """Emit one record in the evaluated span's context.

        The record is always marked sampled: the span reached us, and SDK pipelines export only
        sampled spans. The OTLP span ``flags`` cannot tell otherwise, since common encoders write
        only the parent is remote bits there and leave the W3C trace flags at zero.
        """
        from opentelemetry._logs import LogRecord, SeverityNumber
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, set_span_in_context

        trace_flags = TraceFlags(TraceFlags.SAMPLED)
        context = set_span_in_context(
            NonRecordingSpan(
                SpanContext(
                    trace_id=int(span[0], 16), span_id=int(span[1], 16), is_remote=True, trace_flags=trace_flags
                )
            )
        )
        now = time.time_ns()
        self._logger.emit(
            LogRecord(
                timestamp=now,
                observed_timestamp=now,
                context=context,
                severity_text="INFO",
                severity_number=SeverityNumber.INFO,
                body=None,
                attributes=dict(attributes),
                event_name=EVENT_NAME,
            )
        )

    def emit(
        self,
        *,
        conversation: Conversation,
        metrics: Sequence[MetricResult],
        evaluators: Iterable[EvaluatorDef],
        spans: Mapping[tuple[str, str], Span],
        eval_case_id: str | None = None,
        eval_set_id: str | None = None,
        run_id: str | None = None,
    ) -> int:
        """Emit the records for one evaluated group. Returns how many were emitted; never raises."""
        try:
            return self._emit(conversation, metrics, evaluators, spans, eval_case_id, eval_set_id, run_id)
        except Exception:
            self._log_failure("Could not emit evaluation result events")
            return 0

    def _emit(self, conversation, metrics, evaluators, spans, eval_case_id, eval_set_id, run_id) -> int:
        turns = conversation.turns
        if not turns:
            return 0
        by_name = {e.name: e for e in evaluators}
        common: dict[str, Any] = {}
        for key, value in (
            (AGENTEVALS_EVAL_RUN_ID, run_id),
            (AGENTEVALS_EVAL_CASE_ID, eval_case_id),
            (AGENTEVALS_EVAL_SET_ID, eval_set_id),
        ):
            if value:
                common[key] = value

        emitted = 0
        for metric in metrics:
            if metric.metric_name not in by_name:
                continue
            base = {GEN_AI_EVALUATION_NAME: metric.metric_name, **common}
            evaluator_type = _evaluator_type(by_name.get(metric.metric_name))
            if evaluator_type:
                base[AGENTEVALS_EVALUATOR_TYPE] = evaluator_type
            threshold = _threshold(by_name.get(metric.metric_name))
            if threshold is not None:
                base[AGENTEVALS_EVALUATION_SCORE_THRESHOLD] = float(threshold)
            per_turn = metric.per_invocation_scores
            if metric.error:
                items = [(turns[-1], None, None, None)]
            elif per_turn and len(per_turn) <= len(turns):
                statuses = metric.per_invocation_statuses
                items = [
                    (turns[i], score, statuses[i] if i < len(statuses) else None, i) for i, score in enumerate(per_turn)
                ]
            else:
                items = [(turns[-1], metric.score, metric.eval_status, None)]

            for turn, score, status, index in items:
                explanation = _explanation(metric, index) if self.explanation else None
                ref = evaluated_span(turn)
                span = spans.get(ref)
                attrs = dict(base)
                if metric.error:
                    attrs[ERROR_TYPE] = metric.error_type or ErrorTypeValues.OTHER
                    if self.explanation:
                        attrs[EXCEPTION_MESSAGE] = metric.error[:MAX_EXPLANATION_CHARS]
                else:
                    if score is not None:
                        attrs[GEN_AI_EVALUATION_SCORE_VALUE] = float(score)
                    label = LABEL_NOT_EVALUATED if score is None else _LABELS.get(status or "")
                    if label:
                        attrs[GEN_AI_EVALUATION_SCORE_LABEL] = label
                if explanation:
                    attrs[GEN_AI_EVALUATION_EXPLANATION] = explanation
                if span is not None:
                    for key in (GEN_AI_AGENT_NAME, GEN_AI_CONVERSATION_ID):
                        value = attr_str(span.attributes, key)
                        if value:
                            attrs[key] = value
                response_id = next((c.response_id for c in reversed(turn.llm_calls) if c.response_id), None)
                if response_id:
                    attrs[GEN_AI_RESPONSE_ID] = response_id
                self._record(ref, attrs)
                emitted += 1
        return emitted

    def _log_failure(self, message: str, *, exc_info: bool = True) -> None:
        with self._lock:
            now = time.monotonic()
            if self._last_failure_log is not None and now - self._last_failure_log < FAILURE_LOG_INTERVAL_SECONDS:
                return
            self._last_failure_log = now
        logger.warning(message, exc_info=exc_info)

    def flush(self, timeout_millis: int = 10_000) -> None:
        try:
            self._provider.force_flush(timeout_millis)
        except Exception:
            self._log_failure("Could not flush evaluation result events")

    def shutdown(self) -> None:
        try:
            self._provider.shutdown()
        except Exception:
            self._log_failure("Could not shut down the evaluation result exporter")


_emitter: EvaluationEmitter | None = None
_requested = False
_emitter_lock = threading.Lock()


def enable() -> None:
    """Turn emitting on for this process (the ``--emit-otel`` flag)."""
    global _requested
    _requested = True


def get_emitter() -> EvaluationEmitter | None:
    """The process emitter when emitting is on, created on first use; ``None`` otherwise."""
    global _emitter
    if not enabled():
        return None
    with _emitter_lock:
        if _emitter is None:
            _emitter = EvaluationEmitter()
        return _emitter


def flush() -> None:
    if _emitter is not None:
        _emitter.flush()


# One thread for flushes: the SDK's force_flush ignores its timeout and blocks while the exporter
# retries an unreachable collector, and a stuck flush must not hold a thread of the default pool.
_flush_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agentevals-flush")


async def flush_bounded(timeout: float | None = None) -> bool:
    """Flush, waiting at most ``timeout`` seconds (:data:`FLUSH_TIMEOUT_SECONDS` by default).

    Returns whether the flush finished in time. One that did not keeps running in the background.
    """
    emitter = _emitter
    if emitter is None:
        return True
    pending = asyncio.wrap_future(_flush_executor.submit(emitter.flush))
    try:
        await asyncio.wait_for(asyncio.shield(pending), FLUSH_TIMEOUT_SECONDS if timeout is None else timeout)
        return True
    except TimeoutError:
        emitter._log_failure("Evaluation result events are still being exported; not waiting for them", exc_info=False)
        return False


def shutdown() -> None:
    global _emitter
    with _emitter_lock:
        emitter, _emitter = _emitter, None
    if emitter is not None:
        emitter.shutdown()
