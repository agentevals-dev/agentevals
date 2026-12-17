"""GenAI semantic convention keys, plus the reading rules no convention states.

Keys, values and event names come from ``_semconv.py``, which Weaver generates from
``telemetry/registry`` (``make telemetry-generate``). The registry pins the upstream conventions
and lists the signals agentevals reads, so a key that upstream renames or removes disappears here
on the next pin bump. Every GenAI key is at stability *development*. Classification never relies
on ``schema_url`` because producers stamp unrelated versions.
"""

from __future__ import annotations

from ._semconv import *  # noqa: F403
from ._semconv import (
    GEN_AI_CLIENT_INFERENCE_EXCEPTION_EVENT,
    GEN_AI_CLIENT_INVOKE_AGENT_EXCEPTION_EVENT,
    GEN_AI_CLIENT_OPERATION_EXCEPTION_EVENT,
    GEN_AI_EXECUTE_TOOL_EXCEPTION_EVENT,
    GEN_AI_INVOKE_AGENT_EXCEPTION_EVENT,
    GEN_AI_PROVIDER_NAME,
    GEN_AI_RESPONSE_FINISH_REASONS,
    GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    GenAiOperationNameValues,
)

INFERENCE_OPERATIONS = frozenset(
    {
        GenAiOperationNameValues.CHAT,
        GenAiOperationNameValues.GENERATE_CONTENT,
        GenAiOperationNameValues.TEXT_COMPLETION,
    }
)

EXCEPTION_EVENTS = frozenset(
    {
        GEN_AI_CLIENT_OPERATION_EXCEPTION_EVENT,
        GEN_AI_CLIENT_INFERENCE_EXCEPTION_EVENT,
        GEN_AI_CLIENT_INVOKE_AGENT_EXCEPTION_EVENT,
        GEN_AI_INVOKE_AGENT_EXCEPTION_EVENT,
        GEN_AI_EXECUTE_TOOL_EXCEPTION_EVENT,
    }
)

# Keys and events that left the conventions but that older producers still send.
LEGACY_WORKFLOW_NAME = "gen_ai.workflow.name"
GEN_AI_SYSTEM_MESSAGE_EVENT = "gen_ai.system.message"
GEN_AI_USER_MESSAGE_EVENT = "gen_ai.user.message"
GEN_AI_ASSISTANT_MESSAGE_EVENT = "gen_ai.assistant.message"
GEN_AI_TOOL_MESSAGE_EVENT = "gen_ai.tool.message"
GEN_AI_CHOICE_EVENT = "gen_ai.choice"
LEGACY_MESSAGE_EVENTS = frozenset(
    {
        GEN_AI_SYSTEM_MESSAGE_EVENT,
        GEN_AI_USER_MESSAGE_EVENT,
        GEN_AI_ASSISTANT_MESSAGE_EVENT,
        GEN_AI_TOOL_MESSAGE_EVENT,
        GEN_AI_CHOICE_EVENT,
    }
)

# Deprecated attribute -> current key. Upstream records these renames only in prose, so they are
# listed here. Values are copied as is unless the overlay applies a shape rule (finish_reason is a
# scalar wrapped in a list).
DEPRECATED_ALIASES: dict[str, str] = {
    "gen_ai.system": GEN_AI_PROVIDER_NAME,
    "gen_ai.usage.prompt_tokens": GEN_AI_USAGE_INPUT_TOKENS,
    "gen_ai.usage.completion_tokens": GEN_AI_USAGE_OUTPUT_TOKENS,
    "gen_ai.usage.cache_creation.input_tokens": GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS,
    "gen_ai.response.finish_reason": GEN_AI_RESPONSE_FINISH_REASONS,
}

# gen_ai.system values that name a framework rather than a model provider.
FRAMEWORK_SYSTEM_VALUES = frozenset({"gcp.vertex.agent"})

# Placeholders producers write when content is not captured or not known.
MESSAGE_PLACEHOLDERS = frozenset({"<REDACTED>", "<elided>", ""})
TOOL_PLACEHOLDERS = frozenset({"<not specified>"})
