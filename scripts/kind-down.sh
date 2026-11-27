#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLUSTER_NAME="${SRESEED_CLUSTER_NAME:-sreseed}"

if command -v colima >/dev/null 2>&1; then
  export DOCKER_HOST="${DOCKER_HOST:-unix://${HOME}/.colima/default/docker.sock}"
  export DOCKER_CONFIG="${DOCKER_CONFIG:-${ROOT_DIR}/deploy/kind/docker}"
fi

kind delete cluster --name "${CLUSTER_NAME}"
