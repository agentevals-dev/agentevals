VERSION := $(shell uv run --with hatch hatch version 2>/dev/null)
WHEEL := dist/agentevals_cli-$(VERSION)-py3-none-any.whl

DOCKER_REGISTRY ?= soloio
DOCKER_IMAGE ?= agentevals
DOCKER_TAG ?= $(VERSION)
DOCKER_IMAGE_REF := $(if $(DOCKER_REGISTRY),$(DOCKER_REGISTRY:%/=%)/$(DOCKER_IMAGE),$(DOCKER_IMAGE))

# Multi-arch build (requires docker buildx). Manifest lists must be pushed — use build-docker-local for a single-arch --load.
PLATFORMS ?= linux/amd64,linux/arm64

# LOCAL_VERSION falls back to a stub so build-docker-local works without uv or git history.
LOCAL_VERSION ?= $(if $(VERSION),$(VERSION),0.0.0.dev0)
LOCAL_TAG ?= local

HELM_REPO ?= oci://ghcr.io/agentevals-dev/agentevals
HELM_DIST_FOLDER ?= dist/helm
HELM_CHART_DIR ?= charts/agentevals
HELM_CHART_OCI_URL ?= $(HELM_REPO)/helm
HELM_CHART_VERSION ?= $(VERSION)

.PHONY: build build-bundle build-docker build-docker-local build-ui release clean dev-backend dev-backend-pg dev-frontend dev-bundle pg-up pg-down migrate test test-unit test-integration test-e2e helm-lint helm-template helm-test helm-cleanup helm-package helm-publish

PG_CONTAINER ?= agentevals-pg
PG_PORT      ?= 5432
PG_USER      ?= agentevals
PG_PASSWORD  ?= agentevals
PG_DATABASE  ?= agentevals
PG_DSN       ?= postgresql://$(PG_USER):$(PG_PASSWORD)@localhost:$(PG_PORT)/$(PG_DATABASE)

build:
	uv build

build-docker:
	@test -n "$(VERSION)" || { echo "ERROR: VERSION is empty. Pass VERSION=x.y.z explicitly, or install uv so hatch-vcs can resolve it."; exit 1; }
	docker buildx build --platform $(PLATFORMS) --build-arg VERSION=$(VERSION) -t $(DOCKER_IMAGE_REF):$(DOCKER_TAG) --push .

build-docker-local:
	docker buildx build --build-arg VERSION=$(LOCAL_VERSION) -t $(DOCKER_IMAGE_REF):$(LOCAL_TAG) --load .

build-ui:
	cd ui && npm ci && npm run build

build-bundle: build-ui
	rm -rf src/agentevals/_static
	cp -r ui/dist src/agentevals/_static
	uv build
	rm -rf src/agentevals/_static

# The two variants differ by a PEP 440 local version label, so both wheels have valid,
# distinct filenames. A dev VERSION already carries a local label (+g<sha>), which is replaced.
RELEASE_BASE_VERSION := $(firstword $(subst +, ,$(VERSION)))

release: clean build-ui
	@test -n "$(VERSION)" || { echo "ERROR: VERSION is empty. Install uv so hatch-vcs can resolve it."; exit 1; }
	mkdir -p dist/core dist/bundle
	SETUPTOOLS_SCM_PRETEND_VERSION=$(RELEASE_BASE_VERSION)+core uv build --out-dir dist/core
	rm -rf src/agentevals/_static
	cp -r ui/dist src/agentevals/_static
	SETUPTOOLS_SCM_PRETEND_VERSION=$(RELEASE_BASE_VERSION)+bundle uv build --out-dir dist/bundle
	rm -rf src/agentevals/_static
	@echo "Built:"
	@ls dist/core/*.whl dist/bundle/*.whl

dev-backend:
	uv run agentevals serve --dev

pg-up:
	@if [ -z "$$(docker ps -q -f name=^/$(PG_CONTAINER)$$)" ]; then \
		docker run -d --rm --name $(PG_CONTAINER) \
			-e POSTGRES_USER=$(PG_USER) \
			-e POSTGRES_PASSWORD=$(PG_PASSWORD) \
			-e POSTGRES_DB=$(PG_DATABASE) \
			-p $(PG_PORT):5432 postgres:18.3-alpine; \
	else \
		echo "container $(PG_CONTAINER) already running"; \
	fi
	@until docker exec $(PG_CONTAINER) pg_isready -U $(PG_USER) >/dev/null 2>&1; do sleep 1; done
	@echo "Postgres ready at $(PG_DSN)"

pg-down:
	-docker stop $(PG_CONTAINER)

migrate:
	AGENTEVALS_DATABASE_URL=$(PG_DSN) uv run agentevals migrate up

dev-backend-pg: pg-up migrate
	AGENTEVALS_STORAGE_BACKEND=postgres \
	AGENTEVALS_DATABASE_URL=$(PG_DSN) \
	uv run agentevals serve --dev

dev-frontend:
	cd ui && npm run dev

dev-bundle: build-ui
	rm -rf src/agentevals/_static
	cp -r ui/dist src/agentevals/_static
	uv run agentevals serve; rm -rf src/agentevals/_static

test:
	uv run pytest

test-unit:
	uv run pytest tests/ --ignore=tests/integration

test-integration:
	uv run pytest tests/integration/ -m "integration and not e2e" -v

test-e2e:
	uv run pytest tests/integration/ -m "e2e" -v

clean:
	rm -rf dist/ build/ src/agentevals/_static/ ui/dist/
	find . -name '*.egg-info' -type d -exec rm -rf {} + 2>/dev/null || true

.PHONY: helm-lint
helm-lint:
	helm lint "$(HELM_CHART_DIR)"

# Render templates to catch YAML/Helm errors (default values + ephemeralVolume disabled path).
.PHONY: helm-template
helm-template:
	helm template agentevals "$(HELM_CHART_DIR)" --namespace agentevals >/dev/null
	helm template agentevals "$(HELM_CHART_DIR)" --namespace agentevals \
		--set ephemeralVolume.enabled=false >/dev/null

.PHONY: helm-test
helm-test: helm-lint helm-template

.PHONY: helm-cleanup
helm-cleanup:
	rm -f $(HELM_DIST_FOLDER)/agentevals-*.tgz

.PHONY: helm-package
helm-package: helm-cleanup
	mkdir -p $(HELM_DIST_FOLDER)
	helm package "$(HELM_CHART_DIR)" -d "$(HELM_DIST_FOLDER)" \
		--version "$(HELM_CHART_VERSION)" --app-version "$(HELM_CHART_VERSION)"

.PHONY: helm-publish
helm-publish: helm-package
	helm push "$(HELM_DIST_FOLDER)/agentevals-$(HELM_CHART_VERSION).tgz" "$(HELM_CHART_OCI_URL)"

# Telemetry registry. Weaver runs at the version in telemetry/versions.env and fetches the pinned
# upstream semantic conventions, so these targets need Docker (or that exact weaver) and network.
TELEMETRY_GENERATED := src/agentevals/genai/_semconv.py

.PHONY: telemetry-generate
telemetry-generate:
	telemetry/weaver.sh registry generate -r telemetry/registry --v2 --policy telemetry/policies \
		-t telemetry/templates python $(dir $(TELEMETRY_GENERATED))

.PHONY: telemetry-check
telemetry-check: telemetry-generate
	@if test -n "$$(git status --porcelain -- $(TELEMETRY_GENERATED))"; then \
		echo "Generated telemetry constants are out of date, run make telemetry-generate:"; \
		git --no-pager diff --stat -- $(TELEMETRY_GENERATED); \
		exit 1; \
	fi

# Protobuf contract. buf runs through npx so no Go toolchain is needed; regenerating spends
# Buf Schema Registry remote plugin requests, which are rate limited.
BUF ?= npx --yes @bufbuild/buf@1.72.0
PROTO_BREAKING_BRANCH ?= main
PROTO_GENERATED_PATHS := gen/go/agentevals src/agentevals/api/v1alpha1 ui/src/generated

.PHONY: proto-lint
proto-lint:
	cd proto && $(BUF) lint

.PHONY: proto-generate
proto-generate:
	rm -rf $(PROTO_GENERATED_PATHS)
	cd proto && $(BUF) generate

.PHONY: proto-breaking
proto-breaking:
	@if git cat-file -e "$(PROTO_BREAKING_BRANCH):proto/buf.yaml" 2>/dev/null; then \
		$(BUF) breaking proto --against ".git#branch=$(PROTO_BREAKING_BRANCH),subdir=proto"; \
	else \
		echo "No protobuf module on $(PROTO_BREAKING_BRANCH); skipping the breaking check"; \
	fi

.PHONY: proto-check
proto-check: proto-lint proto-generate
	@if test -n "$$(git status --porcelain -- $(PROTO_GENERATED_PATHS))"; then \
		echo "Generated protobuf files are out of date:"; \
		git status --short -- $(PROTO_GENERATED_PATHS); \
		exit 1; \
	fi
	@# git status skips ignored files, so a .gitignore rule could keep a generated file out of the repo unnoticed.
	@ignored="$$(git ls-files --others --ignored --exclude-standard -- $(PROTO_GENERATED_PATHS) | grep -v /__pycache__/)"; \
	if test -n "$$ignored"; then \
		echo "Generated protobuf files are ignored by a .gitignore rule:"; \
		echo "$$ignored"; \
		exit 1; \
	fi
