"""Resource attributes agentevals reads to route telemetry into sessions.

``agentevals.session_name`` names a session (reruns of a finished name become ``name-2``).
``agentevals.session.run_id`` separates runs that reuse a name; only the SDK sets it.
``agentevals.eval.set.id`` and ``agentevals.metadata.*`` are shown with the session.
"""

from __future__ import annotations

from typing import Any

from .._semconv import AGENTEVALS_EVAL_SET_ID, AGENTEVALS_METADATA, AGENTEVALS_SESSION_NAME, AGENTEVALS_SESSION_RUN_ID

SESSION_NAME = AGENTEVALS_SESSION_NAME
SESSION_RUN_ID = AGENTEVALS_SESSION_RUN_ID
EVAL_SET_ID = AGENTEVALS_EVAL_SET_ID
METADATA_PREFIX = AGENTEVALS_METADATA + "."

# Instrumentation scope of the evaluation result records agentevals emits.
EMITTER_SCOPE = "agentevals"
# agentevals' own API server spans: the upstream gRPC instrumentation's scope, and the span name
# prefix of agentevals' methods.
GRPC_INSTRUMENTATION_SCOPE = "opentelemetry.instrumentation.grpc"
API_SPAN_PREFIX = "/agentevals.api."

MAX_KEY_LENGTH = 256


def coerce_key(value: Any) -> str | None:
    """A usable identity value: scalar, printable, at most 256 characters; otherwise ``None``."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    if not text or len(text) > MAX_KEY_LENGTH or not text.isprintable():
        return None
    return text
