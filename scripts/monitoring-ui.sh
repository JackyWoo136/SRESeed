#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/load-config.sh
source "${ROOT_DIR}/scripts/load-config.sh"
load_sreseed_config "${ROOT_DIR}"

echo "Grafana    http://127.0.0.1:${SRESEED_GRAFANA_PORT}  (viewer; admin account is in conf/config.yaml)"
echo "Prometheus http://127.0.0.1:${SRESEED_PROMETHEUS_PORT}"
echo "Press Ctrl-C to stop both port forwards."

kubectl --context "${SRESEED_CONTEXT}" --namespace "${SRESEED_MONITORING_NAMESPACE}" \
  port-forward svc/grafana "${SRESEED_GRAFANA_PORT}:3000" &
grafana_pid=$!
kubectl --context "${SRESEED_CONTEXT}" --namespace "${SRESEED_MONITORING_NAMESPACE}" \
  port-forward svc/prometheus "${SRESEED_PROMETHEUS_PORT}:9090" &
prometheus_pid=$!

cleanup() {
  kill "${grafana_pid}" "${prometheus_pid}" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM
wait
