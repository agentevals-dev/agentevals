# Development Guide

## Distribution tiers

agentevals ships as two distribution variants from a single codebase:

| Tier | Install | What you get |
|------|---------|--------------|
| **Bundle** | `pip install agentevals-cli` (PyPI) | CLI, REST and gRPC APIs, OTLP receivers, live sessions, embedded React UI |
| **Core** | wheel attached to the GitHub Release | Everything in Bundle except the UI |

Live sessions are always enabled when running `agentevals serve`. Agents send spans and logs to the OTLP receivers, and the UI follows them over SSE. The `--dev` flag only makes the console output more verbose and prints the receiver endpoints; it does not change what features are active.

Optional extras:

| Extra | Adds | Needed for |
|-------|------|------------|
| `live` | `mcp`, `pyjwt`, `pydantic-settings` | The MCP server (`agentevals mcp`, `serve --mcp-port`) |
| `postgres` | `asyncpg` | `AGENTEVALS_STORAGE_BACKEND=postgres` |
| `kubernetes` | `kubernetes` | The Kubernetes secret resolver and `--api-grpc-auth kubernetes` |

For example `pip install "agentevals-cli[live]"`. The bundled wheel is built with `make build-bundle` and includes compiled UI assets baked into the package.

## Makefile

### Development

```bash
make dev-backend       # serve --dev from the source tree (API on 8001, OTLP on 4317/4318, gRPC API on 8002)
make dev-frontend      # start Vite dev server (port 5173) with HMR
make dev-bundle        # build UI, serve full bundled experience at port 8001 via uv run
```

Standard development uses `dev-backend` + `dev-frontend` in separate terminals. The Vite dev server proxies nothing; the frontend calls the backend at `http://localhost:8001` directly via CORS.

`dev-bundle` is useful for testing the bundled UI experience without building a wheel. It copies `ui/dist` into the source tree temporarily and cleans up when the server exits.

### Postgres backend (optional, for `/api/runs`)

> **Preview.** The schema, the CLI surface, and `/api/runs` shape are still
> stabilizing. Recreate the agentevals schema between minor version upgrades
> until further notice; do not depend on persisted data surviving a
> `git pull` of agentevals itself.

The default in-memory backend keeps `make dev-backend` zero-config. To exercise the async run pipeline locally, bring up a Postgres alongside the app:

```bash
make pg-up             # start postgres:18.3-alpine in a docker container (port 5432, ephemeral via --rm)
make migrate           # apply the agentevals schema
make dev-backend-pg    # pg-up + migrate + serve --dev with backend=postgres wired up
make pg-down           # stop the container; data is discarded with --rm
```

Override the defaults via `PG_PORT=5433 make pg-up` etc. The `migrate` target is idempotent (a second invocation is a no-op).

Once running, submit a run with:

```bash
curl -X POST http://localhost:8001/api/runs \
    -H 'content-type: application/json' \
    -d '{"spec": {"approach": "trace_replay", "target": {"kind": "inline", "inline": {...}}, "evalConfig": {"evaluators": [{"name": "tool_trajectory_avg_score", "type": "builtin"}]}}}'
```

Then poll `GET /api/runs/{runId}` and `GET /api/runs/{runId}/results`. Without `AGENTEVALS_STORAGE_BACKEND=postgres`, the `/api/runs` endpoints return 503 with a hint pointing at that env var. See [Run history](docs/run-history.md) for all settings.

### Building

```bash
make build             # build core wheel → dist/agentevals_cli-*.whl
make build-bundle      # build UI, embed into wheel, clean up → dist/agentevals_cli-*.whl
make build-ui          # build React app only → ui/dist/
```

Both `build` and `build-bundle` produce `dist/agentevals_cli-*.whl` with the same package name and version. The difference is that `build-bundle` embeds `ui/dist/` as `agentevals/_static/` inside the wheel. The hatchling `artifacts` config ensures the gitignored `_static/` directory is included.

### API contract

The gRPC API is defined in `proto/`. The generated Go, Python and TypeScript code is committed, so only changes to `.proto` files need these:

```bash
make proto-lint        # buf lint
make proto-generate    # regenerate gen/go, src/agentevals/api/v1alpha1 and ui/src/generated
make proto-check       # lint, regenerate and fail when committed code is out of date (CI)
make proto-breaking    # compare with main for breaking changes (CI)
```

`buf` runs through `npx`, so Node is enough. Building the Go module (`cd gen/go && go build ./...`) needs Go, which the Nix dev shell provides.

### Testing

```bash
make test              # run every test; e2e tests skip themselves without API keys or SDKs
make test-unit         # unit tests only (fast, no server startup)
make test-integration  # integration tests: OTLP pipeline, session grouping, timing (no API keys)
make test-e2e          # E2E tests: real agents as subprocesses (requires OPENAI_API_KEY and/or GOOGLE_API_KEY)
```

### Cleanup

```bash
make clean             # remove dist/, build/, ui/dist/, src/agentevals/_static/
```

## Testing

### Test tiers

Tests are organized into three tiers with different trade-offs:

| Tier | Location | Transport | API keys | What it verifies |
|------|----------|-----------|----------|------------------|
| **Unit** | `tests/` (excl. integration) | `TestClient` / mocks | None | Business logic, route handlers, converters |
| **Integration** | `tests/integration/` | ASGI in-process | None | OTLP session grouping, timing, concurrent batches, eval pipeline |
| **E2E** | `tests/integration/test_live_agents.py` | Real uvicorn servers | `OPENAI_API_KEY`, `GOOGLE_API_KEY` | Full pipeline: real agent → OTLP export → session creation → invocation extraction → API visibility |

Most integration tests use `httpx.ASGITransport` to hit the OTLP and streaming API routes in process, without real HTTP. The OTLP gRPC receiver tests bind a free local port. Timers are configured fast (0.1s grace, 0.5s idle) for quick deterministic tests.

E2E tests start real uvicorn servers on ephemeral ports in a background thread, then run example agent scripts as subprocesses that emit real OTLP traces with `BatchSpanProcessor`/`BatchLogRecordProcessor` flush timing.

### Running E2E tests

E2E tests require `OPENAI_API_KEY` (LangChain, Strands, OpenAI Agents, Pydantic AI and the rerun test) and/or `GOOGLE_API_KEY` (ADK agents). The framework SDKs come from the `e2e` dependency group; Pydantic AI is not in it and must be installed separately. Each test class is skipped automatically when its key or SDK is missing.

```bash
uv sync --all-extras --group e2e
# Source your .env and run
set -a && source .env && set +a && make test-e2e
```

### Adding tests for new examples

When adding a new example agent to `examples/`, add corresponding E2E tests to ensure the full OTLP pipeline works:

1. Add a test class in `tests/integration/test_live_agents.py` following the existing pattern (`TestLangchainZeroCode`, `TestStrandsZeroCode`, `TestAdkZeroCode`)
2. Each agent should have at minimum three tests:
   - **Session creation**: agent runs successfully, session is created with spans (and logs if applicable)
   - **Invocation extraction**: invocations are extracted with user/agent content
   - **API visibility**: session appears in `GET /api/streaming/sessions`
3. Use `_run_agent()` to run the example as a subprocess with the test OTLP endpoint
4. Use `wait_for_session_complete_sync()` to poll until the session finalizes
5. Mark the test class with the appropriate skip condition (e.g., `_skip_no_openai`)
6. Use unique `session_name` values per test to avoid collisions within the session-scoped server fixture

## Runtime behavior

The serve command always enables live sessions. The flags control UI serving and console output:

- `agentevals serve`: live sessions, REST and gRPC APIs; UI served if bundled `_static/` is present
- `agentevals serve --dev`: same as above, with INFO logging and the receiver endpoints printed at startup
- `agentevals serve --headless`: same as `serve`, but the UI is not served even if bundled
- `agentevals serve --api-grpc-only`: only the gRPC API listens on `--host`; everything else binds `127.0.0.1`, see [gRPC API](docs/grpc-api.md)

`--headless` sets `AGENTEVALS_HEADLESS=1`, which the app checks before mounting the UI.

## NixOS / Nix devshell

The project provides a `flake.nix` devshell. Inside the Nix environment, `agentevals` in PATH points to the Nix store derivation (immutable). Use `uv run` to run from the live source tree:

```bash
uv run agentevals serve --dev    # live source, dev mode
make dev-bundle                   # live source, bundled UI test
```

The Nix package takes its version from the workspace, so `flake.nix` needs no change on release.

## Releasing

The version comes from the git tag (hatch-vcs), so there is nothing to bump in `pyproject.toml`.

1. Tag the release commit and push the tag. This triggers the release workflow automatically:
   ```bash
   git tag v0.1.0
   git push origin v0.1.0
   ```
2. Alternatively, trigger manually from **GitHub → Actions → Release → Run workflow** and enter the tag

The workflow publishes the bundled wheel and sdist to PyPI as `agentevals-cli`, pushes the container image and the Helm chart to GHCR, and tags the same commit `gen/go/vX.Y.Z`, the version Go clients get with `go get github.com/agentevals-dev/agentevals/gen/go@vX.Y.Z`.

The workflow (`.github/workflows/release.yml`) runs `make release`, which builds the wheel twice (once without UI, once with embedded UI) into separate subdirectories:

```
dist/core/agentevals-<version>-py3-none-any.whl    # CLI + REST API
dist/bundle/agentevals-<version>-py3-none-any.whl  # CLI + REST API + streaming + embedded UI
```

Both wheels use the same standard filename (valid per PEP 427). They are attached as separate release assets to the GitHub Release. Users download the appropriate wheel:

```bash
pip install agentevals-<version>-py3-none-any.whl
```

To also use the MCP server (`agentevals mcp`), install with the `[live]` extra:

```bash
pip install "agentevals-<version>-py3-none-any.whl[live]"
```
