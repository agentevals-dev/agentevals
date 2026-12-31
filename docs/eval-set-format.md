# Eval Set Format

An eval set is a JSON file containing golden reference data that evaluators compare agent traces against. It follows the [Google ADK `EvalSet`](https://github.com/google/adk-python/blob/main/src/google/adk/evaluation/eval_set.py) schema, which means eval sets are portable between agentevals and ADK tooling.

Most users will not need to author eval sets by hand. The web UI can generate them from live sessions (mark a session as golden, and the server builds the eval set automatically). This document is for users who want to create or edit eval sets directly, whether for CLI usage, CI pipelines, or version-controlled test suites.

## Structure Overview

```
EvalSet
├── eval_set_id        (required, string)
├── name               (optional, string)
├── description         (optional, string)
├── eval_cases          (required, list of EvalCase)
│   └── EvalCase
│       ├── eval_id             (required, string)
│       ├── conversation        (list of Invocation)
│       │   └── Invocation
│       │       ├── invocation_id       (string)
│       │       ├── user_content        (Content: role + parts)
│       │       ├── final_response      (Content, optional)
│       │       └── intermediate_data   (optional)
│       │           ├── tool_uses       (list of FunctionCall)
│       │           └── tool_responses  (list of FunctionResponse)
│       ├── rubrics             (optional, list of Rubric)
│       └── session_input       (optional)
└── creation_timestamp  (optional, float)
```

## Minimal Example

A single eval case with one user turn and an expected response:

```json
{
  "eval_set_id": "my-agent-eval",
  "eval_cases": [
    {
      "eval_id": "greeting",
      "conversation": [
        {
          "invocation_id": "inv-1",
          "user_content": {
            "role": "user",
            "parts": [{"text": "Hi! Can you help me?"}]
          },
          "final_response": {
            "role": "model",
            "parts": [{"text": "Hello! I can help you roll dice and check prime numbers."}]
          }
        }
      ]
    }
  ]
}
```

## Example with Tool Calls

When your agent uses tools, capture the expected tool trajectory in `intermediate_data`:

```json
{
  "eval_set_id": "helm_eval_set",
  "name": "Helm Agent Eval Set",
  "description": "Golden eval cases for the Helm agent.",
  "eval_cases": [
    {
      "eval_id": "helm_list_releases",
      "conversation": [
        {
          "invocation_id": "inv-1",
          "user_content": {
            "role": "user",
            "parts": [{"text": "list all Helm releases"}]
          },
          "final_response": {
            "role": "model",
            "parts": [{"text": "There are two Helm releases installed in the cluster..."}]
          },
          "intermediate_data": {
            "tool_uses": [
              {
                "name": "helm_list_releases",
                "args": {},
                "id": "call_1"
              }
            ],
            "tool_responses": [
              {
                "name": "helm_list_releases",
                "response": {
                  "content": [{"type": "text", "text": "NAME  NAMESPACE  STATUS ..."}],
                  "isError": false
                },
                "id": "call_1"
              }
            ]
          }
        }
      ]
    }
  ]
}
```

## Multi-turn Conversations

An eval case can have multiple invocations to represent a conversation. Each invocation is one user turn plus the agent's expected response:

```json
{
  "eval_set_id": "multi_turn_eval",
  "eval_cases": [
    {
      "eval_id": "roll_and_check",
      "conversation": [
        {
          "invocation_id": "inv-1",
          "user_content": {"role": "user", "parts": [{"text": "Roll a 20-sided die"}]},
          "final_response": {"role": "model", "parts": [{"text": "I rolled a 17!"}]},
          "intermediate_data": {
            "tool_uses": [{"name": "roll_die", "args": {"sides": 20}, "id": "c1"}],
            "tool_responses": [{"name": "roll_die", "response": {"result": 17}, "id": "c1"}]
          }
        },
        {
          "invocation_id": "inv-2",
          "user_content": {"role": "user", "parts": [{"text": "Is that number prime?"}]},
          "final_response": {"role": "model", "parts": [{"text": "Yes, 17 is a prime number."}]},
          "intermediate_data": {
            "tool_uses": [{"name": "check_prime", "args": {"nums": [17]}, "id": "c2"}],
            "tool_responses": [{"name": "check_prime", "response": {"17": true}, "id": "c2"}]
          }
        }
      ]
    }
  ]
}
```

## Field Reference

### EvalSet (top level)

| Field | Type | Required | Description |
|---|---|---|---|
| `eval_set_id` | string | yes | Unique identifier for this eval set |
| `name` | string | no | Human readable name |
| `description` | string | no | What this eval set covers |
| `eval_cases` | list[EvalCase] | yes | The evaluation cases |
| `creation_timestamp` | float | no | Unix timestamp, defaults to 0.0 |

### EvalCase

| Field | Type | Required | Description |
|---|---|---|---|
| `eval_id` | string | yes | Unique identifier for this case |
| `conversation` | list[Invocation] | yes* | Static conversation turns |
| `conversation_scenario` | ConversationScenario | no* | For simulated agent evaluation (ADK feature, not used by agentevals) |
| `session_input` | SessionInput | no | Initial session state for the agent |
| `rubrics` | list[Rubric] | no | Scoring rubrics for all invocations in this case |
| `final_session_state` | dict | no | Expected session state after the conversation |
| `creation_timestamp` | float | no | Unix timestamp |

*Exactly one of `conversation` or `conversation_scenario` must be provided. For agentevals, use `conversation`.

### Invocation

| Field | Type | Required | Description |
|---|---|---|---|
| `invocation_id` | string | no | Unique turn identifier (defaults to empty string) |
| `user_content` | Content | yes | What the user said |
| `final_response` | Content | no | Expected agent response |
| `intermediate_data` | IntermediateData | no | Expected tool calls and responses |
| `rubrics` | list[Rubric] | no | Scoring rubrics for this specific invocation |
| `creation_timestamp` | float | no | Unix timestamp |

### Rubrics

`rubrics` on an eval case apply to every invocation of that case; `rubrics` on an invocation apply to that invocation alone. Each rubric is an ADK `Rubric`: `rubric_id`, `rubric_content.text_property`, and `type`. Response-quality rubrics use `FINAL_RESPONSE_QUALITY`; tool-use rubrics use `TOOL_USE_QUALITY`; conversation rubrics use `TRAJECTORY_QUALITY`. As in ADK, each metric ignores properties of another type. Untyped case/invocation properties are ignored with their ids and locations listed in `details.warnings`. The runner preserves authored types. Config-level `{id, text}` rubrics are not filtered by type. Effective rubric ids must be distinct across the metric, case and invocation. A clash or an invocation with no applicable rubrics reports an error before any judge call. So does a judged invocation with more than 20 effective rubrics, with rubric text over 1000 characters, or with a rubric id over 128 characters.

The `rubric_based_*` metrics grade each invocation on its own, with that invocation's prompt, steps and final response, so a case-level rubric is judged once per turn. In a multi-turn case a rubric that describes the end state ("produces the completed draft") is therefore judged against the intermediate turns as well, where it fails, and lowers the case's mean. Write such a rubric on the final invocation instead, and keep config/case-level rubrics for properties every turn must have. Every evaluated turn still needs an applicable property. A terminal response may be a clarification request when that is the expected outcome of the case. Earlier conversational context and a dedicated final-turn expectations format are separate from this per-invocation behavior.

`rubric_based_multi_turn_trajectory_quality_v1` is the exception. It judges the whole conversation once, on its last invocation, and reports the earlier invocations as `NOT_EVALUATED`. Use it for properties of the conversation as a whole, such as "asks for the missing date before booking" or "does not ask again for details already given". It uses the config rubrics, the case rubrics and the rubrics of the last invocation. Rubrics on earlier invocations are ignored and listed in `details.warnings`. It only sees a full conversation when traces are grouped into one, see [Grouping traces into conversations](#grouping-traces-into-conversations).

```json
{
  "eval_id": "booking-clarification-and-completion",
  "rubrics": [
    {
      "rubric_id": "clear-outcome",
      "type": "FINAL_RESPONSE_QUALITY",
      "rubric_content": {"text_property": "Clearly distinguishes a clarification question from a completed draft."}
    }
  ],
  "conversation": [
    {
      "invocation_id": "clarification",
      "user_content": {"role": "user", "parts": [{"text": "Draft a booking for Paris."}]},
      "final_response": {"role": "model", "parts": [{"text": "What date should the booking use?"}]},
      "rubrics": [
        {
          "rubric_id": "asks-date",
          "type": "FINAL_RESPONSE_QUALITY",
          "rubric_content": {"text_property": "Asks for the missing date without claiming a completed booking."}
        }
      ]
    },
    {
      "invocation_id": "completion",
      "user_content": {"role": "user", "parts": [{"text": "Friday; actually use Lyon."}]},
      "final_response": {"role": "model", "parts": [{"text": "Draft booking for Lyon on Friday."}]},
      "rubrics": [
        {
          "rubric_id": "uses-latest-destination",
          "type": "FINAL_RESPONSE_QUALITY",
          "rubric_content": {"text_property": "Uses Lyon and Friday in the completed draft."}
        }
      ]
    }
  ]
}
```

Here `clear-outcome` applies to both invocations, `asks-date` only to the clarification, and `uses-latest-destination` only to the completed draft. A case intended to stop at clarification can contain just the first invocation and its properties; it does not need to require a completed answer. This uses the existing invocation rubric field without adding a new scope option or changing ADK semantics.

### Content

Uses the Google GenAI `Content` format:

```json
{
  "role": "user" or "model",
  "parts": [
    {"text": "plain text content"},
    {"function_call": {"name": "tool_name", "args": {...}}},
    {"function_response": {"name": "tool_name", "response": {...}}}
  ]
}
```

The `parts` array can contain text, function calls, or function responses. Most commonly you will use text parts in `user_content` and `final_response`.

### IntermediateData

| Field | Type | Default | Description |
|---|---|---|---|
| `tool_uses` | list[FunctionCall] | `[]` | Tool calls the agent made, in chronological order |
| `tool_responses` | list[FunctionResponse] | `[]` | Tool responses received, in chronological order |
| `intermediate_responses` | list[tuple] | `[]` | Sub-agent responses (multi-agent systems) |

Each `FunctionCall` has `name`, `args`, and `id`. Each `FunctionResponse` has `name`, `response`, and `id`. Match `id` values between calls and responses to pair them.

The `rubric_based_final_response_quality_v1` and `rubric_based_tool_use_quality_v1`
metrics pair tool calls and responses by ID. When a trace omits an ID,
AgentEvals supplies a matching ID for the call and its response.

For failed calls, built-in judges that use tool events receive the original
non-empty `response.error` or `"Tool execution failed"` with a specific error
type when available, such as `"Tool execution failed: timeout"`. Partial results
are preserved under `response.output`. A missing result or an empty object
(`{}`) produces only the error.
These additions leave `/api/convert` and golden EvalSet exports unchanged.

Trace conversion returns native ADK `InvocationEvents` in memory so tool calls
and results retain their source agent's name. EvalSet and `/api/convert` exports
keep the flat `IntermediateData` JSON above. Golden inputs accept either ADK
variant. Flat tool evidence with one captured agent uses that owner; multiple
captured agents require explicit event authors because flattening loses ownership.

## Which Evaluators Use Eval Sets

Not all evaluators require an eval set. `agentevals evaluator config <name>` notes when a built-in metric does:

| Metric | Needs Eval Set | What It Reads |
|---|---|---|
| `tool_trajectory_avg_score` | yes | `intermediate_data.tool_uses` |
| `response_match_score` | yes | `final_response` (ROUGE-1 text similarity) |
| `final_response_match_v2` | yes | `final_response` (LLM judge comparison) |
| `response_evaluation_score` | yes | `final_response` (Vertex AI semantic eval) |
| `rubric_based_*` | no | Case and invocation `rubrics` when a case matches, see [Rubrics](#rubrics) |
| All other built-in metrics | no | N/A |

## How traces are matched to cases

Each trace, or each conversation when traces are grouped, is compared with one eval case:

1. The case named by an `agentevals.eval.case.id` attribute (on a span or the resource).
2. Otherwise the case whose first user message equals the trace's first user message (case and spacing ignored). If several cases match, the one with the same number of turns.
3. Otherwise, when the eval set has exactly one case and you evaluate exactly one trace or conversation, that case.

If nothing matches, metrics that need a golden report `NOT_EVALUATED` with the reason in `details.reason`. agentevals never falls back to the first case.

Turns are compared in order. Extra or missing turns are reported as `unexpected_turns` / `missing_turns` in the metric details.

### Grouping traces into conversations

`--group-by` (CLI) or `group_by` (API config) decides what one evaluated unit is:

| Value | Unit |
|---|---|
| `auto` (default) | A conversation when a trace carries `agentevals.session_name` or the eval set has a case with more than one invocation; otherwise each trace |
| `conversation` | Traces that share `agentevals.session_name`, `gen_ai.conversation.id` or `session.id` |
| `trace` | Each trace |

Use `conversation` when each turn of a multi turn conversation is its own trace.

In every mode, a trace that resumes a paused turn of another trace (a span link between their `invoke_agent` spans, see [Sending telemetry](otel-compatibility.md#producer-setup)) is evaluated with that trace.

## Usage

### CLI

```bash
agentevals run trace.json --eval-set eval_set.json -m tool_trajectory_avg_score
```

### Web UI

Upload an eval set file in the evaluation panel, or let the UI generate one from a golden session.

### API

```bash
curl -X POST http://localhost:8001/api/validate/eval-set \
  -F "eval_set_file=@eval_set.json"
```

The validation endpoint checks JSON syntax, required fields, and structural correctness before you run an evaluation.

## ADK Compatibility

The eval set format is defined by [Google ADK's evaluation module](https://github.com/google/adk-python/tree/main/src/google/adk/evaluation). agentevals loads eval sets using `EvalSet.model_validate()` from ADK directly, so any valid ADK eval set works with agentevals and vice versa.

Fields specific to ADK's live evaluation flow (`conversation_scenario`, `session_input`, `final_session_state`) are accepted but not used by agentevals, which evaluates pre-recorded traces rather than running agents live.
