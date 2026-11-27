#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLUSTER_NAME="${SRESEED_CLUSTER_NAME:-sreseed}"
CONTEXT="kind-${CLUSTER_NAME}"

if command -v colima >/dev/null 2>&1; then
  export DOCKER_HOST="${DOCKER_HOST:-unix://${HOME}/.colima/default/docker.sock}"
  export DOCKER_CONFIG="${DOCKER_CONFIG:-${ROOT_DIR}/deploy/kind/docker}"
fi

for command in docker kind kubectl; do
  if ! command -v "${command}" >/dev/null 2>&1; then
    echo "missing required command: ${command}" >&2
    exit 1
  fi
done

if ! docker info >/dev/null 2>&1; then
  if command -v colima >/dev/null 2>&1; then
    colima start --cpu 4 --memory 6 --disk 30 --vm-type vz --runtime docker
  else
    echo "Docker is not running and Colima is unavailable." >&2
    exit 1
  fi
fi

if ! kind get clusters | awk -v name="${CLUSTER_NAME}" '$0 == name { found=1 } END { exit !found }'; then
  kind create cluster \
    --name "${CLUSTER_NAME}" \
    --config "${ROOT_DIR}/deploy/kind/cluster.yaml" \
    --wait 180s
fi

kubectl config use-context "${CONTEXT}" >/dev/null
kubectl apply -f "${ROOT_DIR}/deploy/demo/shop.yaml"
kubectl rollout status deployment/payment -n sreseed-demo --timeout=180s
kubectl rollout status deployment/checkout -n sreseed-demo --timeout=180s
kubectl rollout status deployment/loadgen -n sreseed-demo --timeout=180s

echo "SRESeed sandbox is ready on context ${CONTEXT}."
