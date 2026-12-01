# agentevals-evaluator-sdk

Lightweight SDK for building custom [agentevals](https://github.com/agentevals-dev/agentevals) evaluators.

An evaluator is a standalone program that scores agent traces. It reads `EvalInput` JSON from stdin and writes `EvalResult` JSON to stdout. This SDK provides the Python types and a `@evaluator` decorator that handles all the plumbing.

## Installation

```bash
pip install agentevals-evaluator-sdk
```

## Usage

```python
from agentevals_evaluator_sdk import evaluator, EvalInput, EvalResult


@evaluator
def my_evaluator(input: EvalInput) -> EvalResult:
    scores = []
    for inv in input.invocations:
        score = 1.0 if inv.final_response else 0.0
        scores.append(score)

    return EvalResult(
        score=sum(scores) / len(scores) if scores else 0.0,
        per_invocation_scores=scores,
    )


if __name__ == "__main__":
    my_evaluator.run()
```

The `@evaluator` decorator marks your function as a runnable evaluator. Call `.run()` to execute it as a stdin/stdout script: it reads JSON from stdin, calls your function, and writes the result to stdout. The function can also be `async def`. The decorated function can still be called directly in tests.

## Types

- **`EvalInput`**: input payload with `protocol_version`, `metric_name`, `threshold`, `config`, `invocations`, and optional `expected_invocations`
- **`EvalResult`**: output payload with `score` (0.0 to 1.0), optional `status`, `per_invocation_scores` (use `None` for a turn you did not score), and `details` (dict)
- **`EvalStatus`**: `PASSED`, `FAILED` or `NOT_EVALUATED`; derived from score and threshold when `status` is omitted
- **`InvocationData`**: a single agent turn with `invocation_id`, `trace_id`, `span_id`, `user_content`, `final_response`, `intermediate_steps` and `performance_metrics`
- **`IntermediateStepData`**: the steps between user input and final response: `tool_calls` and `tool_responses`
- **`ToolCallData`**: `name`, `args` and `id`
- **`ToolResponseData`**: `name`, `id`, `output` (JSON text), `response` (the same result as a JSON value) and `status`

## Documentation

See the [custom evaluators documentation](https://github.com/agentevals-dev/agentevals/blob/main/docs/custom-evaluators.md) for the full protocol reference and examples in other languages.
