#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/load-config.sh
source "${ROOT_DIR}/scripts/load-config.sh"
load_sreseed_config "${ROOT_DIR}"

if command -v colima >/dev/null 2>&1; then
  export DOCKER_HOST="${DOCKER_HOST:-unix://${HOME}/.colima/default/docker.sock}"
  export DOCKER_CONFIG="${DOCKER_CONFIG:-${ROOT_DIR}/${SRESEED_DOCKER_CONFIG}}"
fi

kind delete cluster --name "${SRESEED_CLUSTER_NAME}"
