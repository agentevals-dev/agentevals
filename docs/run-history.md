# Run History

Run history turns each evaluation into a durable record you can revisit, group, and trend over time. When agentevals runs with the Postgres storage backend, every evaluation (whether an uploaded trace file or a live streaming session) is persisted as a **run** with its per case scores, and the UI's **Run History** view lets you explore how an agent or eval set performs across many runs.

Without the Postgres backend, agentevals is stateless: evaluations still work and results show on the dashboard, but nothing is persisted and the run-history endpoints return `503`.

## Enabling durable storage

Run history requires the Postgres storage backend. It is opt in.

### Local development

The quickest path uses the Makefile target, which starts a throwaway Postgres container, applies migrations, and serves the app wired to it:

```bash
make dev-backend-pg
```

That is equivalent to:

```bash
export AGENTEVALS_STORAGE_BACKEND=postgres
export AGENTEVALS_DATABASE_URL=postgresql://agentevals:agentevals@localhost:5432/agentevals
uv run agentevals migrate up          # apply schema migrations
uv run agentevals serve --dev         # serve with the Postgres backend
```

Run the UI in a second terminal (`cd ui && npm run dev`) and open the **Run History** tab.

> The `make pg-up` container runs with `--rm` and no volume, so its data is ephemeral: `make pg-down` (or a reboot) resets your run history. Point `AGENTEVALS_DATABASE_URL` at a persistent Postgres if you want runs to survive across sessions.

### Configuration reference

| Variable | Purpose |
|----------|---------|
| `AGENTEVALS_STORAGE_BACKEND` | `memory` (default) or `postgres`. Any other value is a configuration error: the app logs it and `/api/runs` stays unavailable |
| `AGENTEVALS_DATABASE_URL` | Postgres DSN, e.g. `postgresql://user:pass@host:5432/dbname` |
| `AGENTEVALS_DATABASE_URL_FILE` | Path to a file containing the DSN (preferred over the inline variable; useful for mounted secrets) |
| `AGENTEVALS_DATABASE_SCHEMA` | Schema name to use (default `agentevals`) |
| `AGENTEVALS_AUTO_MIGRATE` | Apply pending migrations on startup (default `true`). With `false`, the app refuses to start when the schema is behind or dirty; run `agentevals migrate up` first |
| `AGENTEVALS_MIGRATE_LOCK_TIMEOUT` | Seconds to wait for the migration lock (default `60`) |
| `AGENTEVALS_DB_CONNECT_TIMEOUT_S` | Seconds to keep retrying the first database connection (default `600`) |

Migrations take an advisory lock, so several replicas can start at once.

Runs submitted with `POST /api/runs` are executed by an in-process worker, tuned with:

| Variable | Default | Purpose |
|----------|---------|---------|
| `AGENTEVALS_MAX_CONCURRENT_RUNS` | `4` | Runs executed at the same time per process |
| `AGENTEVALS_RUN_DEADLINE_S` | `300` | Time limit for one run attempt |
| `AGENTEVALS_HEARTBEAT_S` | `5` | How often a running run renews its lease |
| `AGENTEVALS_LEASE_S` | `30` | How long a lease lasts; after that another replica can take the run over. Must be greater than the heartbeat |
| `AGENTEVALS_MAX_RUN_ATTEMPTS` | `3` | Attempts before a run is marked failed |
| `AGENTEVALS_WORKER_POLL_INTERVAL_S` | `1.0` | How often the worker looks for queued runs |

With Helm, set `storage.backend=postgres` and the `database.postgres.*` values; `database.postgres.autoMigrate` and `database.postgres.connectTimeoutSeconds` map to the variables above. See [`values.yaml`](../charts/agentevals/values.yaml).

## How runs get persisted

A run is created once per evaluation, best effort: if persistence fails the evaluation result is still returned to the caller. Every evaluation path persists:

- **Uploaded traces** (`POST /api/evaluate`, `/api/evaluate/stream`, `/api/evaluate/json` and `/api/evaluate/json/stream`): the run aggregates every uploaded trace as one evaluation.
- **gRPC** (`EvaluationService.EvaluateTraces`): one run per call. Pass `run_id` to choose its id.
- **Live sessions**: scoring sessions from the UI persists one run per "Evaluate" click, aggregating the sessions it scored.

Evaluation results emitted with `--emit-otel` carry the run id as `agentevals.eval.run.id`.

Each run stores a pre-aggregated `summary` plus one `result` row per (eval case, evaluator):

```jsonc
// run.summary
{
  "trace_count": 8,
  "result_counts": { "passed": 6, "failed": 2, "errored": 0, "skipped": 0 },
  "per_metric": {
    "tool_trajectory_avg_score": { "passed": 7, "failed": 1, "errored": 0, "skipped": 0, "avg_score": 0.94 }
  },
  "agents": ["langchain-agent", "openai-agents-agent"],
  "performance_metrics": { "models": ["gpt-4o"], /* tokens, latency, counts */ },
  "errors": []
}
```

## Exploring runs in the UI

Open **Run History** from the sidebar. It reads from `GET /api/runs`, so it shows the same friendly notice if durable storage is not configured.

- **Trends.** A pass-rate line and a per-metric average-score line plot across runs over time, so regressions and improvements are visible at a glance.
- **Group by.** Toggle between grouping by **eval set** or by **agent**, then pick a specific group to isolate its runs and trends. The pass-rate chart draws one line per agent.
- **History table.** Every run with its status, eval set, agent, trace count, pass/fail counts, pass-rate bar, duration, and models. Click a row to open the run detail.
- **Run detail.** For a single run: the evaluator configuration (metrics, thresholds, judge model), the golden eval set it was scored against, and per eval case results. Tool-trajectory results expand to an expected vs actual diff per invocation, showing exactly where the run diverged from the reference.

### What is and is not persisted

Run detail is an *evaluation record*, not a full trace record. It faithfully shows the expected behavior, each metric's pass or fail, and (for trajectory metrics) where the actual tool calls diverged. It does not retain the raw trace spans or timeline, and text-similarity metrics keep only their score, not the actual response text. To replay a full trace, use the live inspector at evaluation time.

### Annotation queues

Adding a completed session to a queue retains its summary and trace, including any recorded prompts, responses and tool arguments. Queues that reference the same version share that data and keep independent labels. The server rebuilds the conversation from the saved spans and logs when you open it. Deleting the last queue item that references a version removes its saved trace. In-memory queues disappear on restart.

Postgres has no automatic expiration or total size limit for saved traces. Storage grows with the number and size of distinct versions still in queues. Remove unused items or queues to release their traces. Runs keep their own copies of the labels.

If Live shows **Updated since queued**, the saved conversation and its label still describe the earlier version. To keep both versions, add the updated session to another queue. To replace the old version in the same queue, remove the old item first. This deletes its queue label.

**Postgres upgrade from 0.20.1.** Back up the database before migration 000003. It creates the queue, capture and run annotation tables without rewriting existing sessions or events.

Each queue item references a saved version by `capture_id`. The `session_capture` table stores the summary, exported trace and two fingerprints. The capture fingerprint identifies a saved version, including its summary. The document fingerprint matches the exported trace to the file used for scoring.

**Downgrade to 000002.** The database must contain no queues (even empty ones), no retained versions and no saved run annotations. Restore the backup if you need to revert after creating annotation data, accounting for any writes since the backup.

When you score a queue, the server reads its annotations at the start of the evaluation. The run keeps a copy of the annotations for the sessions that it scored. If you change or delete the queue later, the run still shows these annotations.

If the server cannot read or save the annotations, scoring continues. The dashboard and the saved run show a warning. If saving annotations fails, the dashboard still shows the labels it read, but Run History has no copy. An unlabelled queue produces no warning.

Editing one trace in the browser keeps the queue linked. Only scored traces that match their saved files byte for byte can carry labels. The server warns when a requested label cannot be matched because a file changed or is missing. If a trace ID appears more than once, the server skips all queue labels and warns because it cannot safely distinguish the copies.

Replacing the entire list of trace files disconnects the evaluation from the queue. Neither operation changes the original queue or its labels.

## Agent identity and grouping

Runs group by **agent** using the OpenTelemetry `service.name` resource attribute, the cross-framework identifier for a service. Set it on your agent with the standard `OTEL_SERVICE_NAME` environment variable:

```bash
OTEL_SERVICE_NAME=my-agent python my_agent.py
```

The zero-code examples set this for you (for example `service.name=langchain-agent`). When `service.name` is absent, agentevals falls back to the framework agent name (`gen_ai.agent.name`); it never falls back to a model or span operation name, so a group is always a real agent identity.

## Golden reference handling

When you score other agents against a golden session, the golden defines the eval set and therefore matches itself trivially. To keep scoring meaningful, the golden is excluded from pass or fail counts, the agent list, and the results table, but its latency and token usage are still plotted in the performance charts (labeled as the reference) so you can compare the scored agents against the baseline.

## API

The gRPC `RunService` on port 8002 offers the same operations plus `WatchRun`, see [gRPC API](grpc-api.md). The gRPC `AnnotationService` manages annotation queues. The REST endpoints below are served on port 8001.

All REST endpoints return `503` (with a hint pointing at `AGENTEVALS_STORAGE_BACKEND=postgres`) when durable storage is not configured.

| Method + path | Description |
|---------------|-------------|
| `GET /api/runs` | List runs, newest first. Filter with `status`, `limit` (1-1000), and `before` (a `created_at` cursor for pagination) |
| `GET /api/runs/{run_id}` | Fetch a single run (spec + summary) |
| `GET /api/runs/{run_id}/results` | List the per (eval case, evaluator) result rows for a run |
| `GET /api/runs/{run_id}/annotations` | List the annotations saved with the scored results |
| `POST /api/runs` | Submit a run for asynchronous execution by the in-process worker; idempotent on `run_id` |
| `POST /api/runs/{run_id}/cancel` | Request cancellation of a queued or running run (idempotent) |

Interactive API docs are available at `/docs` (Swagger) and `/redoc` while the server is running.
