# Custom Evaluators

Custom evaluators let you score agent traces with your own logic. An evaluator is any program that reads `EvalInput` JSON from stdin and writes `EvalResult` JSON to stdout. This simple protocol means you can write evaluators in Python, JavaScript/TypeScript, or any language that can read/write JSON.

## Quick Start

### 1. Scaffold an evaluator

```bash
agentevals evaluator init my_evaluator
```

This creates a directory with boilerplate code and an `evaluator.yaml` manifest:

```
my_evaluator/
├── my_evaluator.py     # scoring logic (implement your checks here)
└── evaluator.yaml      # metadata manifest
```

You can also specify a language:

```bash
agentevals evaluator init my_evaluator --runtime js    # JavaScript
agentevals evaluator init my_evaluator.ts              # TypeScript (inferred from extension)
```

### 2. Install the SDK (Python only)

```bash
pip install agentevals-evaluator-sdk
```

### 3. Write an evaluator

```python
# evaluators/response_quality.py
from agentevals_evaluator_sdk import evaluator, EvalInput, EvalResult


@evaluator
def response_quality(input: EvalInput) -> EvalResult:
    scores = []
    for inv in input.invocations:
        if not inv.final_response:
            scores.append(0.0)
        elif len(inv.final_response.strip()) < input.config.get("min_length", 10):
            scores.append(0.5)
        else:
            scores.append(1.0)

    return EvalResult(
        score=sum(scores) / len(scores) if scores else 0.0,
        per_invocation_scores=scores,
    )


if __name__ == "__main__":
    response_quality.run()
```

The `@evaluator` decorator marks your function as an evaluator. Call `.run()` to execute it as a stdin/stdout script. Your function receives an `EvalInput` and returns an `EvalResult`. The decorated function can still be called directly in tests.

### 4. Add it to your eval config

```yaml
# eval_config.yaml
evaluators:
  - name: tool_trajectory_avg_score   # built-in metric
    type: builtin

  - name: response_quality            # your custom evaluator
    type: code
    path: ./evaluators/response_quality.py
    threshold: 0.7
    config:
      min_length: 20
```

### 5. Run

```bash
agentevals run traces/my_trace.json \
  --config eval_config.yaml \
  --eval-set eval_set.json
```

## Eval Config Reference

Each evaluator entry in the `evaluators` list uses the following fields. The `type` field determines which other fields are valid.

### `type: builtin` (ADK metrics)

| Field | Required | Default | Description |
|---|---|---|---|
| `name` | yes | | The metric, for example `tool_trajectory_avg_score` or `rubric_based_final_response_quality_v1` |
| `type` | yes | | `builtin` |
| `threshold` | no | `0.5` | Score at or above this value means PASSED |
| `judge_model` | no | ADK default | Judge model for LLM-backed metrics. See [Judge model ids](#judge-model-ids) |
| `trajectory_match_type` | no | `EXACT` | `EXACT`, `IN_ORDER` or `ANY_ORDER`, for `tool_trajectory_avg_score` |
| `rubrics` | for `rubric_based_final_response_quality_v1`, `rubric_based_tool_use_quality_v1` and `rubric_based_multi_turn_trajectory_quality_v1` | | A list of `{id, text}` mappings, or plain strings (given positional ids `rubric_0`, `rubric_1`, ...). Ids must be unique. A metric takes at most 20 rubrics, each with an id of at most 128 characters and at most 1000 characters of text. The same limits apply to each judged invocation, counting config, eval case and invocation rubrics together. Config rubrics have no `type` field. Other metrics reject `rubrics` |
| `credential_ref` | no | | Name of a credential the judge key is resolved from (API runs) |
| `judge_base_url` | no | | Base URL of the judge endpoint. Applies only with `credential_ref`. See [Judge endpoint](#judge-endpoint) |
| `judge_api_version` | no | SDK default | API version of the judge endpoint. Applies only with `credential_ref`. See [Judge endpoint](#judge-endpoint) |
| `judge_kind` | no | from `judge_model` | `llm` or `decision`. See [Decision model judges](#decision-model-judges) |
| `explain_failures_with` | no | | LLM judge that explains the rubrics a decision model failed. See [Decision model judges](#decision-model-judges) |

Each of these metrics requires an applicable rubric for each evaluated invocation, from the config, the matched eval case or that invocation. Its result carries `details.per_invocation[].rubric_scores` and `details.overall_rubric_scores`, one entry per rubric id with its text, its score and the judge's rationale. The text comes from the rubrics in effect for that invocation. It is empty when no rubric with text has that id, and in the overall entry when the judged invocations give the id different text. In that case, `details.warnings` names the id. Untyped case/invocation rubrics are listed in `details.warnings`; other types are ignored as in ADK, so response and tool-use properties can share one eval set. Config rubrics are not filtered by type. Invalid or empty effective rubric sets report an error before any judge call. Scores, aggregation and explanations follow ADK.

The informational metrics `tool_call_count_v1`, `inference_call_count_v1`, `token_usage_v1` and `invocation_duration_v1` report a value and never pass or fail, so they reject `threshold`.

#### Judge model ids

With `credential_ref`, the judge calls the provider with the run's key, never a key from the server environment. These `judge_model` forms take a run key:

| Form | Example | Called through |
|---|---|---|
| `gemini-*` | `gemini-2.5-flash` | ADK's Gemini model |
| `gpt-*` or `o<N>-*` | `gpt-4o-mini` | ADK's OpenAI model |
| `claude-*` | `claude-haiku-4-5-20251001` | ADK's Anthropic model, on the Anthropic API |
| `<provider>/<model>` | `openai/gpt-4o-mini`, `azure/my-deployment`, `anthropic/claude-haiku-4-5-20251001` | LiteLLM |

The `<provider>` must be one of `openai`, `azure`, `azure_ai`, `ai21`, `anthropic`, `bedrock`, `cohere`, `deepseek`, `fireworks_ai`, `groq`, `mistral`, `ollama`, `ollama_chat` or `together_ai`. Other providers, such as `vertex_ai` and `databricks`, cannot take a run key, because they can use the server's own credentials. Without `credential_ref`, ADK serves a bare `claude-*` id through Vertex AI. With it, the id must be an Anthropic API model name, not a Vertex one such as `claude-3-5-sonnet-v2@20241022`. A bare `o3` is not a known id. Use `openai/o3`. With `credential_ref`, the config is refused when ADK knows the `judge_model` and it cannot take a run key.

#### Judge endpoint

By default, the judge calls the provider's public API, for example `https://generativelanguage.googleapis.com` for Gemini. Set `judge_base_url` to call another address, such as a company gateway. An Azure OpenAI judge needs it, because each Azure resource has its own address. Set `judge_api_version` when the endpoint needs a specific API version. It applies to Gemini and `<provider>/<model>` judges. ADK's OpenAI and Anthropic models take no version. The Anthropic client sends the key as `Authorization: Bearer`, so a gateway must accept that header. Both fields work only when the judge key comes from `credential_ref`. Without `credential_ref`, the judge uses the provider's default settings and ignores both fields. When `judge_base_url` is unset, a base URL variable in the server environment, such as `OPENAI_BASE_URL` or `ANTHROPIC_BASE_URL`, still sets the address. With `credential_ref`, the judge sends the run's key and no credentials or headers from the server environment, such as `OPENAI_CUSTOM_HEADERS`, `ANTHROPIC_CUSTOM_HEADERS`, `OPENAI_ORG_ID`, `OPENAI_PROJECT_ID` or `OPENAI_ORGANIZATION`. A gateway that needs extra headers on these requests does not get them.

For a Gemini judge, the request URL is the base URL, then the API version, then the model path. Put the version in only one of the two fields:

| `judge_base_url` | `judge_api_version` | Request URL |
|---|---|---|
| `https://gw.example.com` | not set | `https://gw.example.com/v1beta/models/...` |
| `https://gw.example.com` | `v1` | `https://gw.example.com/v1/models/...` |
| `https://gw.example.com/v1` | `""` | `https://gw.example.com/v1/models/...` |
| `https://gw.example.com/v1` | not set | `https://gw.example.com/v1/v1beta/models/...`. The version appears twice, and the call fails |

If your base URL already ends in the version, set `judge_api_version: ""`. The empty string tells the judge to add no version. An empty string needs `judge_base_url`.

For an Azure OpenAI judge, set `judge_base_url` to the Azure endpoint and `judge_api_version` to the `api-version` value, for example `2024-10-21`. If you do not set it, LiteLLM uses the `AZURE_API_VERSION` environment variable, or its own default version.

```yaml
evaluators:
  - name: final_response_match_v2
    type: builtin
    judge_model: azure/my-deployment
    credential_ref: azure-judge
    judge_base_url: https://my-resource.openai.azure.com
    judge_api_version: "2024-10-21"
```

Only a Gemini judge accepts an empty `judge_api_version`. The config is refused if another judge model sets it.

#### Decision model judges

A decision model answers a yes or no question with a probability and writes no text. For the rubric metrics this is much cheaper and faster than an LLM judge, with similar accuracy. `rubric_based_final_response_quality_v1` and `rubric_based_tool_use_quality_v1` accept one. Other metrics refuse it when the config loads.

```yaml
evaluators:
  - name: rubric_based_final_response_quality_v1
    type: builtin
    judge_model: gemini-decision-2
    explain_failures_with: gemini-3.5-flash-lite   # optional
    rubrics:
      - The response names every Helm release the tool returned.
      - The response gives the namespace of every release.
```

| `judge_model` | Provider | Key |
|---|---|---|
| `gemini-decision-2`, `gemini-decision-1` | Gemini Decisions | `GOOGLE_API_KEY` |
| `jev-latest` or `typesafe/<model>` | TypeSafe | `TYPESAFE_API_KEY` |
| `openai/gpt-6-luna` with `judge_kind: decision` | OpenAI Decisions | `OPENAI_API_KEY` |

An OpenAI id reads like a chat model, so it needs `judge_kind: decision`. On the command line, use `--judge-model`, `--judge-kind` and `--explain-failures-with`. A run can mix them with metrics that take no judge, such as `tool_trajectory_avg_score`. With `credential_ref`, the decision model uses the run's key, and `judge_base_url` applies as for an LLM judge.

The decision model sees the same turn an LLM judge does: the user message, tool calls with their results, the tool list and, for the final response metric, the agent's instructions and the final response. As with an LLM judge, each invocation is judged on its own, without the earlier turns (see [Rubrics](eval-set-format.md#rubrics)). Scores combine the same way as with an LLM judge: the metric score is the mean of every rubric score across the scored invocations.

How results differ from an LLM judge:

* Each rubric scores 1 when the probability is 0.5 or more, else 0. Each rubric entry in `details` adds `probability`, and `confidence` when the model reports one.
* `rationale` is empty. With `explain_failures_with`, one LLM call per invocation explains the rubrics that scored 0, and the entry adds `rationale_by`. `explainer_disagrees` is true when that LLM judge found the rubric met. The score stays the decision model's. The explaining judge uses its provider's key from the environment, never `credential_ref`. Rubrics it could not explain are counted in `details.warnings`.
* An invocation is `NOT_EVALUATED` when the model refuses a rubric, which then has `refused: true` and no score, or when its call fails, with the error in that invocation's `error`. The other invocations are still scored, and `details.warnings` names the ones left out. Gemini calls are retried on rate limits, timeouts and server errors. A turn longer than the model's input limit (262,144 tokens for `gemini-decision-2`) fails.
* A rubric the turn cannot answer usually scores 0. Refusals are rare.
* A wrong answer can come with a high probability, so a low probability is not a reliable sign of an error.

### `type: code` (local scripts)

| Field | Required | Default | Description |
|---|---|---|---|
| `name` | yes | | Unique name for the evaluator (used in output) |
| `type` | yes | | `code` for local code files |
| `path` | yes | | Path to the evaluator file (`.py`, `.js`, or `.ts`) |
| `threshold` | no | `0.5` | Score at or above this value means PASSED |
| `timeout` | no | `30` | Subprocess timeout in seconds |
| `config` | no | `{}` | Arbitrary key-value pairs passed to the evaluator |

### Python dependencies

If a `.py` evaluator has a `requirements.txt` next to it, agentevals installs those packages and the evaluator SDK into a venv cached under `~/.cache/agentevals/venvs/` and runs the evaluator with it. The venv is rebuilt when `requirements.txt` changes.

## Protocol

Every evaluator, in any language, uses the same JSON protocol over stdin and stdout.

### Input (`EvalInput`)

```json
{
  "protocol_version": "1.1",
  "metric_name": "response_quality",
  "threshold": 0.7,
  "config": { "min_length": 20 },
  "invocations": [
    {
      "invocation_id": "a1b2c3d4e5f60718",
      "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
      "span_id": "a1b2c3d4e5f60718",
      "user_content": "What is 2+2?",
      "final_response": "The answer is 4.",
      "intermediate_steps": {
        "tool_calls": [
          { "id": "call_1", "name": "calculator", "args": { "expression": "2+2" } }
        ],
        "tool_responses": [
          { "id": "call_1", "name": "calculator", "output": "{\"result\": 4}", "response": { "result": 4 } }
        ]
      }
    }
  ],
  "expected_invocations": null
}
```

| Field | Type | Description |
|---|---|---|
| `protocol_version` | string | Wire format version (`"MAJOR.MINOR"`). Current: `"1.1"` |
| `metric_name` | string | Name of this evaluator |
| `threshold` | float | Pass/fail threshold |
| `config` | object | User-provided config from the YAML |
| `invocations` | array | Agent turns to evaluate |
| `expected_invocations` | array or null | Golden reference turns (from eval set) |

Each invocation contains:

| Field | Type | Description |
|---|---|---|
| `invocation_id` | string | Unique turn id: the span id of the turn's agent span |
| `trace_id`, `span_id` | string or null | Where the turn is in the telemetry (1.1) |
| `user_content` | string | What the user said |
| `final_response` | string or null | The agent's final response |
| `intermediate_steps` | object | Steps between user input and final response |
| `performance_metrics` | object or null | Latency and token usage of the whole conversation (the same on every invocation), when available |

The `intermediate_steps` object contains:

| Field | Type | Description |
|---|---|---|
| `tool_calls` | array | Tools the agent called: `name`, `args`, and `id` when the producer recorded one (1.1) |
| `tool_responses` | array | Tool results: `name`, `output` (the result as JSON text), `response` (the same result as a JSON value, 1.1), `id` of the call it answers (1.1), and `status`, which is `"error"` when the tool failed |

Tool results used to arrive in `output` as Python text in 1.0. Read `response` for structured access.

### Output (`EvalResult`)

```json
{
  "score": 0.85,
  "status": null,
  "per_invocation_scores": [1.0, 0.7],
  "details": { "issues": ["inv-002: response too short"] }
}
```

| Field | Required | Description |
|---|---|---|
| `score` | yes | Overall score between 0.0 and 1.0 |
| `status` | no | `"PASSED"`, `"FAILED"`, or `"NOT_EVALUATED"`. If omitted, derived from score vs threshold. |
| `per_invocation_scores` | no | Per-turn scores (same order as input invocations). Use `null` for a turn you did not score; it is reported as `NOT_EVALUATED` |
| `details` | no | Arbitrary metadata for debugging |

### Protocol Versioning

The `protocol_version` field uses `"MAJOR.MINOR"` format (currently `"1.1"`). This lets the CLI and SDK evolve independently:

* **Additive only.** New fields may be added; existing fields are never removed or renamed within a major version.
* **Defaults required.** Every new field has a default, and older SDKs ignore unknown fields, so an evaluator built against 1.0 keeps working with a 1.1 CLI.
* **Minor bumps** add optional fields. Nothing to do for evaluator authors.
* **Major bumps** are breaking. Check `protocol_version` if your evaluator depends on a major version.

The CLI and SDK are **independent packages**. Install them at whatever versions you need:

```bash
pip install agentevals-cli             # CLI, speaks protocol 1.1
pip install agentevals-evaluator-sdk   # SDK, works with 1.0 and 1.1
```

As long as the major version matches, they are compatible.

## Writing Evaluators in Other Languages

You don't need the Python SDK. Any program that reads JSON from stdin and writes JSON to stdout works.

### JavaScript / TypeScript

```javascript
// evaluators/tool_check.js
const input = JSON.parse(require("fs").readFileSync("/dev/stdin", "utf8"));

let score = 1.0;
for (const inv of input.invocations) {
  if (inv.intermediate_steps.tool_calls.length === 0) {
    score -= 0.5;
  }
}

console.log(JSON.stringify({
  score: Math.max(0, score),
  per_invocation_scores: [],
}));
```

```yaml
evaluators:
  - name: tool_check
    type: code
    path: ./evaluators/tool_check.js
```

### Any language

Write a program that:

1. Reads all of stdin as a UTF-8 string
2. Parses it as JSON (matching the `EvalInput` schema)
3. Writes a JSON object to stdout (matching the `EvalResult` schema)
4. Exits with code 0 on success, non-zero on failure

The file extension determines which interpreter is used:

| Extension | Command |
|---|---|
| `.py` | `python <file>` |
| `.js`, `.ts` | `node <file>` |

## Discovering Evaluators

### List available evaluators

```bash
agentevals evaluator list                    # all sources
agentevals evaluator list --source builtin   # only ADK built-in metrics
agentevals evaluator list --source github    # only community evaluators
```

This shows evaluators from all registered sources: ADK built-in metrics and the community GitHub repository.

## Remote Evaluators

You can reference evaluators from the community repository directly in your eval config. They are downloaded and cached automatically on first use.

```yaml
evaluators:
  - name: tool_trajectory_avg_score
    type: builtin

  - name: response_quality
    type: remote
    source: github
    ref: evaluators/response_quality/response_quality.py
    threshold: 0.7
```

| Field | Required | Default | Description |
|---|---|---|---|
| `name` | yes | | Unique name for the evaluator (used in output) |
| `type` | yes | | `remote` for evaluators fetched from a registry |
| `source` | no | `github` | Evaluator source (`github`, or custom) |
| `ref` | yes | | Path within the source (e.g. path in the GitHub repo) |
| `threshold` | no | `0.5` | Score at or above this value means PASSED |
| `timeout` | no | `30` | Subprocess timeout in seconds |
| `config` | no | `{}` | Arbitrary key-value pairs passed to the evaluator |
| `executor` | no | `local` | Execution environment (`local` or `docker` in the future) |

`ref` must be a relative path made of plain name segments (letters, digits, `_`, `-` and dots between name parts) that ends in a supported extension (`.py`, `.js`, `.ts`).

When `agentevals serve` receives an eval config through its API, a remote `ref` must also be listed in the source's index, the list `agentevals evaluator list` shows. The CLI accepts any ref the source can fetch.

Remote evaluators are cached in `~/.cache/agentevals/evaluators/`. To force a re-download, delete the cached file. A `requirements.txt` next to the evaluator in the source is fetched too and installed as described in [Python dependencies](#python-dependencies). For remote evaluators it may only list packages from the package index, optionally with `--hash`; installer options, URLs and local paths are rejected.

### Configuring the GitHub source

By default, evaluators are fetched from the official community repository. Override with environment variables:

```bash
export AGENTEVALS_EVALUATOR_REPO="your-org/your-evaluators-repo"
export AGENTEVALS_EVALUATOR_BRANCH="main"
export AGENTEVALS_GITHUB_TOKEN="..."   # optional, for a private repository or a higher rate limit; GITHUB_TOKEN also works
```

## Contributing Evaluators to the Community

1. Scaffold a new evaluator:

```bash
agentevals evaluator init my_evaluator
```

2. Implement your scoring logic and update the `evaluator.yaml` manifest with a description, tags, and your name.

3. Copy the `my_evaluator/` directory into the `evaluators/` folder of the community repository and open a PR.

The community repo uses per-evaluator manifests. A CI workflow compiles all `evaluators/*/evaluator.yaml` files into a single `index.yaml` on merge, which is what `agentevals evaluator list` fetches.

## Architecture

Custom evaluators use a layered architecture designed for extensibility.

```
┌─────────────────────────────────┐
│  Eval Config (YAML)             │
│  type: builtin | code | remote  │
└────────────────┬────────────────┘
                 │
                 ▼
┌─────────────────────────────────┐
│  evaluate_custom_evaluator      │
│  builtin → ADK, no subprocess   │
│  remote  → EvaluatorResolver    │
│  turns ↔ EvalInput              │
│  EvalResult → metric            │
└────────────────┬────────────────┘
                 │
                 ▼
┌─────────────────────────────────┐
│  EvaluatorBackend               │
│  .py with requirements.txt      │
│    → Subprocess, cached venv    │
│  otherwise executor "local"     │
│    → Subprocess                 │
└────────────────┬────────────────┘
                 │
                 ▼
┌─────────────────────────────────┐
│  Runtime registry               │
│  PythonRuntime (.py)            │
│  NodeRuntime (.js, .ts)         │
└─────────────────────────────────┘
```

- **`EvaluatorSource`** is the registry abstraction. Implementations (`BuiltinEvaluatorSource`, `GitHubEvaluatorSource`) list and fetch evaluators from different registries.
- **`EvaluatorResolver`** downloads remote evaluators and converts `RemoteEvaluatorDef` to `CodeEvaluatorDef` with a local cached path. `evaluate_custom_evaluator` calls it.
- **`EvaluatorBackend`** is the execution abstraction. The `executor` field in config selects which factory to use (`"local"` → `SubprocessBackend`). New executors (e.g. `DockerBackend`) register via `register_executor()`. A `.py` evaluator with a `requirements.txt` always runs in `SubprocessBackend` with its cached venv, whatever `executor` says.
- **`SubprocessBackend`** runs a local file as a child process, piping JSON over stdin/stdout.
- **`Runtime`** is an internal detail of `SubprocessBackend` that maps file extensions to interpreter commands.
- **`evaluate_custom_evaluator`** is the entry point for every evaluator in a config. Built in metrics go to ADK. For code and remote evaluators it turns the extracted conversation into `EvalInput`, runs the backend and maps `EvalResult` back to a metric result, without ADK.

### Adding a new language runtime

To support a new language (e.g., Go), add a `Runtime` subclass in `custom_evaluators.py`:

```python
class GoRuntime(Runtime):
    @property
    def extensions(self) -> tuple[str, ...]:
        return (".go",)

    def build_command(self, path: Path) -> list[str]:
        go = shutil.which("go")
        if not go:
            raise RuntimeError("Go not found on PATH")
        return [go, "run", str(path)]
```

Then register it:

```python
_RUNTIMES: list[Runtime] = [
    PythonRuntime(),
    NodeRuntime(),
    GoRuntime(),  # new
]
```

No other files need to change: the extension validator and evaluator pick it up automatically.

### Adding a new executor

To support a different execution environment (e.g., Docker), you need two things:

1. Implement the backend in `custom_evaluators.py`:

```python
class DockerBackend(EvaluatorBackend):
    def __init__(self, path: Path, timeout: int = 30):
        self._path = path
        self._timeout = timeout

    async def run(self, eval_input: EvalInput, metric_name: str) -> EvalResult:
        # Build/run container, pipe JSON, return result
        ...
```

2. Register it:

```python
from agentevals.custom_evaluators import register_executor

register_executor("docker", lambda path, timeout: DockerBackend(path, timeout))
```

Users then set `executor: docker` in their config:

```yaml
evaluators:
  - name: untrusted_evaluator
    type: code
    path: ./evaluators/untrusted.py
    executor: docker
```

### Adding a new evaluator source

To support a different evaluator registry (e.g., a custom API), implement `EvaluatorSource`:

```python
from agentevals.evaluator.sources import EvaluatorSource, EvaluatorInfo, register_source


class MyRegistrySource(EvaluatorSource):
    @property
    def source_name(self) -> str:
        return "my-registry"

    async def list_evaluators(self) -> list[EvaluatorInfo]: ...
    async def fetch_evaluator(self, ref: str, dest: Path) -> Path: ...


register_source(MyRegistrySource())
```

Users can then reference evaluators from the new source:

```yaml
evaluators:
  - name: my_evaluator
    type: remote
    source: my-registry
    ref: some/ref/path.py
```
