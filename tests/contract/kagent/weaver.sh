#!/usr/bin/env bash

# Runs the pinned Weaver image, locked down, with this directory mounted read
# only at /contract. Weaver only ever runs from this pin, never from a version
# named in kagent's own files.

set -o errexit -o nounset -o pipefail

WEAVER_IMAGE="docker.io/otel/weaver:v0.28.0@sha256:5857bb81d8cc7ed608cdcae37c4b459eb020f21dd4acade35f7933cd6762fbcc"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

exec docker run --rm --read-only --tmpfs /tmp:rw,size=1g \
  --memory 1g --pids-limit 256 --cap-drop ALL --security-opt no-new-privileges \
  -u "$(id -u):$(id -g)" -e HOME=/tmp -v "${HERE}:/contract:ro" \
  "${WEAVER_IMAGE}" "$@"
