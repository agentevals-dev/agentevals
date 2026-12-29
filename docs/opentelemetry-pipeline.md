# OpenTelemetry pipelines

How to put agentevals behind an OpenTelemetry Collector, and how to get evaluation results back into your observability backend. Both configs below were checked with `otelcol-contrib validate` (Collector contrib 0.162.0).

## Forward agent telemetry to agentevals

Send traces and logs from your agents to the Collector, and from the Collector to agentevals:

```yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
      http:
        endpoint: 0.0.0.0:4318
exporters:
  otlp_http/agentevals:
    endpoint: http://agentevals:4318
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [otlp_http/agentevals]
    logs:
      receivers: [otlp]
      exporters: [otlp_http/agentevals]
```

The `otlp_http` exporter uses gzip by default, which agentevals accepts. Send logs as well as traces: several instrumentations put message content in log events.

`otlp_http` and `otlp_grpc` are the current exporter names. The older `otlphttp` and `otlp` still work, but the Collector logs them as deprecated.

Send to one agentevals instance. Live sessions are kept in the memory of the process that receives them, so behind a load balancer with several replicas a session is split between them. The Helm chart keeps `replicaCount: 1` for this reason.

## Drop high volume spans that are not GenAI

agentevals keeps the first 10,000 spans of a trace. A producer that writes a span for every streamed chunk or storage call can push a long turn past that, and the turn loses its agent span. Drop those spans in the Collector with a `filter` processor on the agentevals branch. For kagent, whose TaskStore gRPC calls make up most of a turn's spans:

```yaml
processors:
  filter/kagent_taskstore:
    error_mode: ignore
    traces:
      span:
        - IsMatch(span.attributes["rpc.method"], "^kagent\\.api\\.v1alpha1\\.TaskStoreService/")
```

Add it to the `processors` of the traces pipeline that exports to agentevals. Turns, tool calls and tokens come out the same; only the RPC spans go.

## Production: backend and agentevals side by side

One Collector, two branches:

* **To your backend**, with prompt and response text removed, so content is not stored long term.
* **To agentevals**, with content, so it can be evaluated.

Evaluation results come back from agentevals as log events. They go to your backend next to the agent's traces, and a score histogram metric is derived from them.

```yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
      http:
        endpoint: 0.0.0.0:4318
processors:
  memory_limiter:
    check_interval: 1s
    limit_percentage: 80
    spike_limit_percentage: 20
  filter/drop_genai_content_events:
    error_mode: ignore
    traces:
      spanevent:
        - IsMatch(spanevent.name, "^gen_ai\\.(client\\.inference\\.operation\\.details|(system|user|assistant|tool)\\.message|choice|content\\.(prompt|completion))$")
    logs:
      log_record:
        - IsMatch(log.event_name, "^gen_ai\\.(client\\.inference\\.operation\\.details|(system|user|assistant|tool)\\.message|choice|content\\.(prompt|completion))$")
        - IsMatch(log.attributes["event.name"], "^gen_ai\\.(client\\.inference\\.operation\\.details|(system|user|assistant|tool)\\.message|choice|content\\.(prompt|completion))$")
  transform/drop_genai_content:
    error_mode: ignore
    trace_statements:
      - delete_matching_keys(span.attributes, "^gen_ai\\.(input\\.messages|output\\.messages|system_instructions|tool\\.definitions|tool\\.call\\.(arguments|result)|retrieval\\.(query\\.text|documents)|memory\\.(query\\.text|records)|prompt\\.variable\\..+)$")
      - delete_matching_keys(span.attributes, "^(gen_ai\\.(prompt|completion)(\\.[0-9]+\\..+)?|gcp\\.vertex\\.agent\\.(llm_request|llm_response|tool_call_args|tool_response|data)|traceloop\\.entity\\.(input|output))$")
    log_statements:
      - delete_matching_keys(log.attributes, "^gen_ai\\.(input\\.messages|output\\.messages|system_instructions|tool\\.definitions|tool\\.call\\.(arguments|result)|retrieval\\.(query\\.text|documents)|memory\\.(query\\.text|records)|prompt\\.variable\\..+)$")
      - delete_matching_keys(log.attributes, "^(gen_ai\\.(prompt|completion)(\\.[0-9]+\\..+)?|gcp\\.vertex\\.agent\\.(llm_request|llm_response|tool_call_args|tool_response|data)|traceloop\\.entity\\.(input|output))$")
  filter/not_from_agentevals:
    error_mode: ignore
    logs:
      log_record:
        - resource.attributes["service.name"] == "agentevals"
connectors:
  signal_to_metrics:
    logs:
      - name: agentevals.evaluation.score
        description: Scores from gen_ai.evaluation.result events
        unit: "1"
        conditions:
          - log.event_name == "gen_ai.evaluation.result" and log.attributes["gen_ai.evaluation.score.value"] != nil
        attributes:
          - key: gen_ai.evaluation.name
          - key: gen_ai.evaluation.score.label
            optional: true
        histogram:
          buckets: [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
          value: Double(log.attributes["gen_ai.evaluation.score.value"])
exporters:
  otlp_grpc/backend:
    endpoint: ${env:BACKEND_OTLP_ENDPOINT}
    sending_queue:
      enabled: true
  otlp_http/agentevals:
    endpoint: http://agentevals:4318
    sending_queue:
      enabled: true
service:
  pipelines:
    traces/backend:
      receivers: [otlp]
      processors: [memory_limiter, filter/drop_genai_content_events, transform/drop_genai_content]
      exporters: [otlp_grpc/backend]
    traces/agentevals:
      receivers: [otlp]
      processors: [memory_limiter]
      exporters: [otlp_http/agentevals]
    logs/backend:
      receivers: [otlp]
      processors: [memory_limiter, filter/drop_genai_content_events, transform/drop_genai_content]
      exporters: [otlp_grpc/backend, signal_to_metrics]
    logs/agentevals:
      receivers: [otlp]
      processors: [memory_limiter, filter/not_from_agentevals]
      exporters: [otlp_http/agentevals]
    metrics:
      receivers: [signal_to_metrics]
      exporters: [otlp_grpc/backend]
```

Notes:

* `filter/drop_genai_content_events` and `transform/drop_genai_content` remove content from spans, span events and logs: GenAI convention attributes and events, the older message events, and the ADK and OpenLLMetry attributes. Model, token, tool name and error data stay. Other instrumentations (for example OpenInference `input.value` and `output.value`) need their keys added.
* `filter/not_from_agentevals` keeps agentevals' own results out of the agentevals branch. agentevals also drops them itself.
* If you sample, sample whole traces and only on the backend branch. agentevals needs complete traces.
* For producers that use OpenInference or OpenLLMetry attribute names, the contrib `gen_ai_normalizer` processor (alpha) can map them to GenAI conventions on the agentevals branch.
* For Claude Code and Codex, run them as kagent v1.x harnesses, which write GenAI spans for their model and tool calls. See the [Kubernetes example](../examples/kubernetes/README.md).

## Send evaluation results from agentevals

Turn it on with `--emit-otel` (`agentevals run` and `agentevals serve`) or `AGENTEVALS_EVALUATION_EVENTS=true`, and point the standard exporter variables at your Collector:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318
agentevals run traces.json -e eval_set.json -m tool_trajectory_avg_score --emit-otel
```

`OTEL_EXPORTER_OTLP_PROTOCOL=grpc` (with port 4317) switches to gRPC. `OTEL_SDK_DISABLED=true` or `OTEL_LOGS_EXPORTER=none` turns emitting off even when it is enabled. `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` work as usual.

Each result is a `gen_ai.evaluation.result` log event attached to the span it scores (the turn's agent span, or its last model call). Metrics that score each turn give one event per turn; others give one event on the last turn. The evaluation APIs name the same span in each turn reference (`evaluated_trace_id`, `evaluated_span_id`).

| Attribute | Value |
|---|---|
| `gen_ai.evaluation.name` | Evaluator name |
| `gen_ai.evaluation.score.value` | Score, when there is one |
| `gen_ai.evaluation.score.label` | `pass`, `fail`, `not_evaluated` or `informational`, see below |
| `error.type` | Exception class when the evaluator failed (no score or label then) |
| `exception.message` | The evaluator's error, only with `AGENTEVALS_EVALUATION_EVENTS_EXPLANATION=true` |
| `agentevals.evaluation.score.threshold` | The score a result must reach to pass; absent for `informational` metrics |
| `gen_ai.evaluation.explanation` | Only with `AGENTEVALS_EVALUATION_EVENTS_EXPLANATION=true`: the evaluator's explanation, or the judge's rubric rationales for that turn, lowest score first |
| `gen_ai.agent.name`, `gen_ai.conversation.id`, `gen_ai.response.id` | Copied from the evaluated span when present |
| `agentevals.evaluator.type` | `llm_judge`, `decision_model` or `deterministic` for built in metrics |
| `agentevals.eval.run.id` | The run: a queued run, an evaluation recorded in run storage, or the `run_id` of an `EvaluateTraces` call |
| `agentevals.eval.case.id`, `agentevals.eval.set.id` | When known |

| Label | Meaning |
|---|---|
| `pass` | The score met the evaluator's threshold |
| `fail` | The score missed the threshold |
| `not_evaluated` | The evaluator gave no score, for example because the metric needs an eval set, or message content the traces do not carry |
| `informational` | A value to track that never passes or fails, such as `token_usage_v1` |

The GenAI conventions give `pass` and `fail` as example labels and ask each implementation to document its own; `not_evaluated` and `informational` are agentevals values.

The ids have the same names as the resource attributes you set: `agentevals.eval.set.id` (and `agentevals.eval.case.id`) mean the same thing on your telemetry and on these events.

Events never contain prompts, responses or tool arguments. The explanation and the error message can, which is why they are off by default.
