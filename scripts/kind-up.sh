#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/load-config.sh
source "${ROOT_DIR}/scripts/load-config.sh"
load_sreseed_config "${ROOT_DIR}"
CLUSTER_NAME="${SRESEED_CLUSTER_NAME}"
CONTEXT="${SRESEED_CONTEXT}"
DEMO_NAMESPACE="${SRESEED_NAMESPACE}"
MONITORING_NAMESPACE="${SRESEED_MONITORING_NAMESPACE}"
DEMO_DEPLOYMENTS=(catalog inventory shipping payment checkout loadgen)

if command -v colima >/dev/null 2>&1; then
  export DOCKER_HOST="${DOCKER_HOST:-unix://${HOME}/.colima/default/docker.sock}"
  export DOCKER_CONFIG="${DOCKER_CONFIG:-${ROOT_DIR}/${SRESEED_DOCKER_CONFIG}}"
fi

for command in docker kind kubectl; do
  if ! command -v "${command}" >/dev/null 2>&1; then
    echo "missing required command: ${command}" >&2
    exit 1
  fi
done

if ! docker info >/dev/null 2>&1; then
  if command -v colima >/dev/null 2>&1; then
    colima start \
      --cpu "${SRESEED_COLIMA_CPU}" \
      --memory "${SRESEED_COLIMA_MEMORY}" \
      --disk "${SRESEED_COLIMA_DISK}" \
      --vm-type vz \
      --runtime docker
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
kubectl apply -f "${ROOT_DIR}/deploy/monitoring/namespace.yaml" \
  -f "${ROOT_DIR}/deploy/monitoring/kube-state-metrics.yaml" \
  -f "${ROOT_DIR}/deploy/monitoring/metrics-server.yaml" \
  -f "${ROOT_DIR}/deploy/monitoring/prometheus.yaml"
rendered_grafana="$(mktemp)"
cleanup_grafana() { rm -f "${rendered_grafana}"; }
trap cleanup_grafana EXIT
(
  cd "${ROOT_DIR}" && uv run python -m sreseed.settings --render \
    "${ROOT_DIR}/deploy/monitoring/grafana.yaml"
) > "${rendered_grafana}"
kubectl apply -f "${rendered_grafana}"
rm -f "${rendered_grafana}"
kubectl create configmap grafana-dashboard \
  --namespace "${MONITORING_NAMESPACE}" \
  --from-file="sreseed.json=${ROOT_DIR}/deploy/monitoring/grafana-dashboard.json" \
  --dry-run=client \
  --output yaml | kubectl apply -f -
for deployment in "${DEMO_DEPLOYMENTS[@]}"; do
  kubectl rollout restart "deployment/${deployment}" -n "${DEMO_NAMESPACE}"
done
for deployment in "${DEMO_DEPLOYMENTS[@]}"; do
  kubectl rollout status "deployment/${deployment}" \
    -n "${DEMO_NAMESPACE}" --timeout=180s
done
kubectl rollout status deployment/kube-state-metrics \
  -n "${MONITORING_NAMESPACE}" --timeout=600s
kubectl rollout status deployment/metrics-server \
  -n "${MONITORING_NAMESPACE}" --timeout=600s
kubectl wait --for=condition=Available \
  apiservice/v1beta1.metrics.k8s.io \
  --timeout=180s
kubectl rollout restart deployment/prometheus deployment/grafana \
  -n "${MONITORING_NAMESPACE}"
kubectl rollout status deployment/prometheus -n "${MONITORING_NAMESPACE}" --timeout=600s
kubectl rollout status deployment/grafana -n "${MONITORING_NAMESPACE}" --timeout=600s

echo "SRESeed sandbox is ready on context ${CONTEXT}."
echo "Open monitoring with: bash scripts/monitoring-ui.sh"
