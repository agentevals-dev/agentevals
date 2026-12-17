# Telemetry registry

The [OpenTelemetry Weaver](https://github.com/open-telemetry/weaver) registry of the telemetry agentevals emits, and of the GenAI semantic conventions it reads.

| Path | What |
|---|---|
| `registry/manifest.yaml` | The registry and the upstream releases it depends on. |
| `registry/imports.yaml` | The upstream spans and events agentevals reads or emits. |
| `registry/agentevals.yaml` | The attributes in the `agentevals.` namespace. |
| `registry/signals.yaml` | The evaluation result event, agentevals' own resource and the attributes it reads to form the evaluated conversation. |
| `policies/` | Rego rules Weaver applies after resolution. |
| `templates/registry/python/` | Generates `src/agentevals/_semconv.py`. |
| `versions.env`, `weaver.sh` | The pinned Weaver, run from its image unless that exact version is installed. |

Both commands need Docker and network:

```bash
make telemetry-generate   # regenerate the constants
make telemetry-check      # what CI runs: check, generate, fail on a diff
```

## Update the upstream conventions

1. Change both dependencies in `registry/manifest.yaml`. The semantic conventions version is the one the GenAI release names in its own manifest.
2. Run `make telemetry-generate` and review the diff of `_semconv.py`. A key that upstream renamed or removed is gone from it. Run the tests: code that still reads the key fails there, since most readers look it up at call time.
3. Keys that left the conventions but that producers still send belong in `src/agentevals/genai/semconv.py`.

## Depend on this registry

Another registry can list it as a dependency:

```yaml
dependencies:
  - schema_url: https://aevals.ai/schemas/telemetry/0.1.0
    registry_path: https://github.com/agentevals-dev/agentevals.git@<tag>[telemetry/registry]
```

It stays composable with other registries because it defines only `agentevals.` attributes and depends only on upstream releases. Weaver accepts a local attribute with an upstream key, and that copy would shadow the upstream one for every dependent, so `policies/agentevals.rego` rejects it.
