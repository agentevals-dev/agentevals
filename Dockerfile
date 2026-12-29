# syntax=docker/dockerfile:1

# Base images are pinned by digest so the layer cache survives upstream tag moves
# and builds stay reproducible. Keep the references literal: Dependabot does not
# resolve ARGs in FROM lines and silently skips images that use them.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv-bin

FROM node:26-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214 AS ui
WORKDIR /build/ui
COPY ui/package.json ui/package-lock.json ./
# Skip lifecycle scripts during ci, then rebuild esbuild in its own layer — avoids ETXTBSY when
# install.js execs the binary while overlayfs still has the file busy (common with BuildKit).
RUN npm ci --ignore-scripts
RUN npm rebuild esbuild
COPY ui/ ./
RUN npm run build

FROM cgr.dev/chainguard/wolfi-base:latest@sha256:046a67617955321254c25dcffa15f1e0d237249e244286edebf0e3a4ea526a22

ARG PYTHON_VERSION=3.14
# Shared libraries the compiled wheels link against, and tzdata for zoneinfo lookups.
# The digest pins exact glibc and openssl versions, so only a digest bump gets their fixes.
RUN apk upgrade --no-cache \
    && apk add --no-cache python-${PYTHON_VERSION} ca-certificates libstdc++ \
        zlib libffi sqlite-libs bzip2 xz tzdata

WORKDIR /app

# Install uv binary only (no pip); same approach as astral-sh/uv's Dockerfile.
# https://github.com/astral-sh/uv/blob/6d889fd53d5c108d304c5a4085eb3140ec6a9cdb/Dockerfile#L21
COPY --from=uv-bin /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md ./
COPY packages ./packages
COPY src ./src

COPY --from=ui /build/ui/dist ./src/agentevals/_static

# hatch-vcs reads the version from .git, which the docker build context omits.
# Pass it in as a build arg. We use the generic SETUPTOOLS_SCM_PRETEND_VERSION
# because hatch-vcs does not forward dist_name to setuptools-scm, so the
# per-package SETUPTOOLS_SCM_PRETEND_VERSION_FOR_<DIST> form is never consulted.
ARG VERSION
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

RUN UV_PYTHON_PREFERENCE=only-system \
    uv sync --frozen --no-dev --extra live --extra postgres --extra kubernetes \
    && addgroup -g 1000 app \
    && adduser -u 1000 -G app -h /app -D -H app \
    && chown -R app:app /app

# The chart mounts the root filesystem read-only, so bytecode not written here is recompiled on
# every pod start. Importing writes it for what the server loads and nothing else: compiling the
# whole venv costs about 370 MB, mostly for modules that are never imported. Evaluators outside
# DIRECT_EVALUATORS (Vertex AI and ROUGE backed) are left out on purpose and compile on first use.
# LiteLLM downloads its model price list when imported; the env var keeps this step off the network.
RUN LITELLM_LOCAL_MODEL_COST_MAP=True /app/.venv/bin/python - <<'EOF'
import importlib
import pkgutil
import sys

import agentevals
from agentevals.builtin_metrics import DIRECT_EVALUATORS, metric_catalog

for module in pkgutil.walk_packages(agentevals.__path__, "agentevals."):
    importlib.import_module(module.name)
metric_catalog()
for name in (
    *(module for module, _ in DIRECT_EVALUATORS.values()),
    "google.adk.models.anthropic_llm",
    "google.adk.models.google_llm",
    "google.adk.models.lite_llm",
    "google.adk.integrations.openai",
    "litellm",
    "httpcore",
    "httpcore._async.http2",
    "httpcore._sync.http2",
    "anyio._backends._asyncio",
    "uvicorn.lifespan.on",
    "uvicorn.loops.uvloop",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
):
    importlib.import_module(name)

heavy = [m for m in ("google.adk.evaluation.metric_evaluator_registry", "vertexai", "sklearn") if m in sys.modules]
if heavy:
    sys.exit(f"bytecode step imported {heavy}; keep them out of the server's import path")
EOF

USER app
ENV PATH="/app/.venv/bin:$PATH"
ENV AGENTEVALS_SERVER_URL=http://127.0.0.1:8001

EXPOSE 8001 4318 4317 8002 8080

CMD ["agentevals", "serve", "--host", "0.0.0.0", "--port", "8001", "--otlp-http-port", "4318", "--otlp-grpc-port", "4317", "--mcp-port", "8080"]
