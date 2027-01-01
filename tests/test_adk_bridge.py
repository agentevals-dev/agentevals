"""Captured tool declarations reach ADK judges without changing exported eval sets."""

from __future__ import annotations

import pytest

from agentevals.adk_bridge import invocation_to_dict, to_adk_invocation
from agentevals.builtin_metrics import _enrich_app_details
from agentevals.genai.model import LlmCall, ToolCall, Turn
from agentevals.otel.model import SpanRef

REF = SpanRef("trace", "turn")


@pytest.mark.parametrize("result", [{"items": []}, None, [], "failed", 0])
@pytest.mark.parametrize("error_type", [None, "timeout", "_OTHER", "TOOL_ERROR"])
def test_judge_preserves_failed_tool_evidence_without_changing_export(result, error_type):
    tool = ToolCall(name="lookup", result=result, is_error=True, error_type=error_type)
    turn = Turn(ref=REF, tool_calls=[tool])
    events = to_adk_invocation(turn, for_judge=True).intermediate_data.invocation_events
    call = events[0].content.parts[0].function_call
    response = events[1].content.parts[0].function_response
    message = "Tool execution failed: timeout" if error_type == "timeout" else "Tool execution failed"
    assert response.response == ({"error": message} if result is None else {"error": message, "output": result})
    assert call.id and call.id == response.id
    exported = to_adk_invocation(turn).intermediate_data.invocation_events
    assert exported[0].content.parts[0].function_call.id is None
    assert len(exported) == (1 if result is None else 2)
    if result is not None:
        original = result if isinstance(result, dict) else {"result": result}
        assert exported[1].content.parts[0].function_response.response == original
    assert tool.result == result
    assert tool.call_id is None


def test_judge_keeps_existing_error_and_assigns_collision_free_ids():
    payload = {"error": "Already failed", "items": []}
    turn = Turn(ref=REF, tool_calls=[
        ToolCall(name="lookup", call_id="agentevals-tool-1", result=payload, is_error=True),
        ToolCall(name="lookup", result={"items": []}),
        ToolCall(name="lookup", is_error=True),
    ])
    events = to_adk_invocation(turn, for_judge=True).intermediate_data.invocation_events
    calls = [event.content.parts[0].function_call for event in events if event.content.parts[0].function_call]
    responses = [event.content.parts[0].function_response for event in events if event.content.parts[0].function_response]
    assert len({call.id for call in calls}) == 3
    assert [call.id for call in calls] == [response.id for response in responses]
    assert responses[0].response == payload
    assert responses[1].response == {"items": []}


def _call(definitions, agent_name=None):
    return LlmCall(ref=REF, operation="chat", agent_name=agent_name, tool_definitions=definitions)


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
