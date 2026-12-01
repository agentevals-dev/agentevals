---
name: eval
description: >
  Evaluate and score agent behavior against a golden reference. Use this skill
  whenever the user wants to run evaluation, check pass/fail status, understand
  metric scores, compare sessions for regressions, validate agent behavior, or
  score a trace from a file or a live session. Trigger on phrases like "eval this
  trace", "check my agent output", "did my agent do the right thing", "compare runs",
  "did my agent regress", "score session X", "evaluate against golden", "run evals".
  Works with both local trace files and live streaming sessions.
---

Evaluate agent behavior and explain what the scores mean.

## Determine the input type

First, figure out what to evaluate:
- **Trace file(s)**: user mentions a `.json` or `.jsonl` file path → use `evaluate_traces`
- **Sessions vs golden**: user has multiple live sessions and wants regression testing → use `evaluate_sessions`
- **Single live session**: user wants to score one session against a golden eval set → guide them to use `evaluate_sessions` with one session as golden

## Evaluating trace files

1. Get the file path(s). The format (Jaeger JSON or OTLP JSON/JSONL) is detected
   from the file contents, so leave `trace_format` unset unless detection fails.

2. Ask if they have a golden eval set JSON. For `tool_trajectory_avg_score` (the
   default metric), an eval set is required: it provides the expected tool call
   sequence to compare against. If they don't have one yet, explain this and suggest
   starting with `hallucinations_v1`, or ask if they want to create a golden set from
   a reference run first.

3. Call `evaluate_traces` with the file(s) and eval set. If the user has an eval
   config YAML (custom evaluators, rubrics, thresholds), pass it as `eval_config_file`.

4. Present results as a score table (see Score interpretation below) and explain failures.

## Evaluating sessions (regression testing)

This workflow requires a running agentevals server that the agent sends its traces
to over OTLP. If you get a connection error from any tool below, tell the user:

```bash
uv run agentevals serve --dev
```

1. Call `list_sessions` to show available sessions.

2. Help the user identify the "golden" session: the reference run that represents
   correct behavior. The server derives the eval set from it automatically.

3. Call `evaluate_sessions(golden_session_id=...)`. This scores every completed
   session against the golden, the golden itself included (it should match itself).

4. Present a comparison table:
   ```
   Session             | Score | Status  | Delta
   session-abc (golden)| 1.00  | PASSED  | baseline
   session-def         | 0.85  | PASSED  | -0.15
   session-ghi         | 0.40  | FAILED  | -0.60 ⚠️
   ```

5. Explain regressions specifically: which tools the golden called that a failing
   session skipped, or unexpected extra calls. Concrete tool names are more useful
   than just quoting the score.

## Score interpretation

`tool_trajectory_avg_score` scores each turn 1 if its tool calls match the golden
(by default exactly: same tools, same args, same order) and 0 otherwise, then
averages over the turns:

| Score | Meaning |
|-------|---------|
| 1.0 | Every turn matched the golden |
| between 0 and 1 | The share of turns that matched; look at the per-invocation scores to find the turns that did not |
| 0.0 | No turn matched |

`evalStatus` only says whether the score met the threshold. Built-in metrics default
to 0.5, so a session where half the turns diverged still shows PASSED. Report the
numeric score and the failing turns, not only the status label.

## After results

If the user wants to understand *what the agent did* step by step (not just the score),
suggest `/inspect` to get a readable narrative of a session.
