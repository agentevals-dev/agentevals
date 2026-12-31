"""Conversion of captured tools and their responses for ADK judges and eval sets."""

from __future__ import annotations

import pytest

from agentevals.adk_bridge import eval_set_from_turns, invocation_to_dict, to_adk_invocation, to_adk_invocations
from agentevals.builtin_metrics import _enrich_app_details
from agentevals.genai.model import LlmCall, ToolCall, Turn
from agentevals.otel.model import SpanRef

REF = SpanRef("trace", "turn")


def _call(definitions, agent_name=None):
    return LlmCall(ref=REF, operation="chat", agent_name=agent_name, tool_definitions=definitions)


@pytest.mark.parametrize(
    "result,expected",
    [
        (None, {"error": "Tool execution failed"}),
        ({}, {"error": "Tool execution failed"}),
        (False, {"error": "Tool execution failed", "output": False}),
        ([], {"error": "Tool execution failed", "output": []}),
        ({"items": []}, {"error": "Tool execution failed", "output": {"items": []}}),
        ({"output": "partial"}, {"error": "Tool execution failed", "output": "partial"}),
        ({"error": {"code": "timeout"}, "output": 0}, {"error": {"code": "timeout"}, "output": 0}),
        ({"error": None}, {"error": "Tool execution failed", "output": {"error": None}}),
    ],
)
def test_judge_preserves_failed_tool_output_without_mutating_trace(result, expected):
    call = ToolCall(name="lookup", call_id="one", result=result, is_error=True)
    turn = Turn(ref=REF, tool_calls=[call])
    before = turn.model_dump()

    data = invocation_to_dict(to_adk_invocation(turn, for_judge=True))["intermediate_data"]

    assert data["tool_responses"] == [{"name": "lookup", "id": "one", "response": expected}]
    assert turn.model_dump() == before


@pytest.mark.parametrize("generic", ["_OTHER", "TOOL_ERROR", "MCP_TOOL_ERROR"])
def test_only_specific_error_types_reach_judges(generic):
    turn = Turn(
        ref=REF,
        tool_calls=[
            ToolCall(name="lookup", is_error=True, error_type=generic),
            ToolCall(name="lookup", is_error=True, error_type="timeout"),
            ToolCall(name="lookup", is_error=True, error_type="timeout", result={"error": "original"}),
        ],
    )

    data = invocation_to_dict(to_adk_invocation(turn, for_judge=True))["intermediate_data"]

    assert [r["response"] for r in data["tool_responses"]] == [
        {"error": "Tool execution failed"},
        {"error": "Tool execution failed: timeout"},
        {"error": "original"},
    ]


def test_conversion_and_golden_export_keep_original_ids_and_results_after_judging():
    turn = Turn(
        ref=REF,
        tool_calls=[
            ToolCall(name="lookup", is_error=True, result={"items": []}),
            ToolCall(name="lookup", call_id="existing", is_error=True),
            ToolCall(name="lookup"),
        ],
    )
    judged = invocation_to_dict(to_adk_invocation(turn, for_judge=True))["intermediate_data"]
    assert len({call["id"] for call in judged["tool_uses"]}) == 3
    assert len(judged["tool_responses"]) == 2

    (converted,) = to_adk_invocations([turn])
    (golden,) = eval_set_from_turns("example", [turn])["eval_cases"][0]["conversation"]
    assert invocation_to_dict(converted) == golden
    data = golden["intermediate_data"]
    assert [call.get("id") for call in data["tool_uses"]] == [None, "existing", None]
    assert data["tool_responses"] == [{"name": "lookup", "response": {"items": []}}]


def test_captured_tools_include_uncalled_tools_and_keep_first_definition():
    schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    definitions = [
        {"type": "function", "name": "search", "description": "Search the available evidence.", "parameters": schema},
        {"type": "function", "name": "lookup", "description": "Look up an item.", "parameters": {}},
    ]
    turn = Turn(
        ref=REF,
        agent_name="researcher",
        llm_calls=[
            _call(definitions),
            _call(
                [
                    {"type": "function", "name": "search", "description": "Changed", "parameters": {}},
                    {"type": "function", "name": "finish"},
                ]
            ),
        ],
        tool_calls=[ToolCall(name="search")],
    )

    invocation = to_adk_invocation(turn)

    declarations = invocation.app_details.agent_details["researcher"].tool_declarations[0].function_declarations
    assert [declaration.name for declaration in declarations] == ["search", "lookup", "finish"]
    assert declarations[0].description == definitions[0]["description"]
    assert declarations[0].parameters_json_schema == schema
    assert declarations[0].parameters is None
    assert declarations[1].description == definitions[1]["description"]
    assert declarations[1].parameters_json_schema == {}
    assert declarations[2].description is None
    assert declarations[2].parameters_json_schema is None
    assert _enrich_app_details([invocation])[0] is invocation


@pytest.mark.parametrize(
    "call_agent,turn_agent,expected", [("worker", "root", "worker"), (None, "root", "root"), (None, None, "agent")]
)
def test_tool_agent_name_falls_back_to_turn_then_agent(call_agent, turn_agent, expected):
    turn = Turn(ref=REF, agent_name=turn_agent, llm_calls=[_call([{"type": "function", "name": "search"}], call_agent)])

    assert list(to_adk_invocation(turn).app_details.agent_details) == [expected]


def test_agents_keep_separate_tools_and_do_not_include_system_instructions():
    first = _call([{"type": "function", "name": "lookup", "description": "Search documents."}], "researcher")
    first.system_instructions = [{"type": "text", "content": "Private instructions."}]
    second = _call([{"type": "function", "name": "lookup", "description": "Search billing records."}], "billing")

    invocation = to_adk_invocation(Turn(ref=REF, llm_calls=[first, second]))

    agents = invocation.app_details.agent_details
    assert list(agents) == ["researcher", "billing"]
    assert agents["researcher"].tool_declarations[0].function_declarations[0].description == "Search documents."
    assert agents["billing"].tool_declarations[0].function_declarations[0].description == "Search billing records."
    assert all(details.instructions == "" for details in agents.values())
    assert "app_details" not in invocation_to_dict(invocation)


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [_call([])],
        [
            _call(
                [
                    {},
                    {"type": "function", "name": ""},
                    {"type": "function", "name": None},
                    {"type": "function", "name": 7},
                ]
            )
        ],
    ],
)
def test_missing_or_unusable_definitions_leave_names_only_fallback(calls):
    turn = Turn(ref=REF, llm_calls=calls, tool_calls=[ToolCall(name="search")])
    invocation = to_adk_invocation(turn)

    assert invocation.app_details is None
    (enriched,) = _enrich_app_details([invocation])
    (declaration,) = enriched.app_details.agent_details["agent"].tool_declarations[0].function_declarations
    assert declaration.name == "search"
    assert declaration.description is None
    assert declaration.parameters_json_schema is None
    assert invocation.app_details is None


def test_malformed_description_does_not_break_trace_conversion():
    turn = Turn(
        ref=REF, llm_calls=[_call([{"type": "function", "name": "search", "description": {"unexpected": "object"}}])]
    )

    (declaration,) = (
        to_adk_invocation(turn).app_details.agent_details["agent"].tool_declarations[0].function_declarations
    )

    assert declaration.name == "search"
    assert declaration.description is None


@pytest.mark.parametrize(
    "definition",
    [
        {"type": "google_search", "name": "web"},
        {"type": "custom", "name": "custom"},
        {"name": "missing_type"},
    ],
)
def test_only_function_definitions_are_converted(definition):
    turn = Turn(ref=REF, llm_calls=[_call([definition, {"type": "function", "name": "lookup"}])])

    (declaration,) = (
        to_adk_invocation(turn).app_details.agent_details["agent"].tool_declarations[0].function_declarations
    )

    assert declaration.name == "lookup"
