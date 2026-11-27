#!/usr/bin/env bash
set -euo pipefail

CONTEXT="${SRESEED_CONTEXT:-kind-sreseed}"
NAMESPACE="${SRESEED_MONITORING_NAMESPACE:-sreseed-monitoring}"

echo "Grafana    http://127.0.0.1:3000  (local sandbox viewer, admin/sreseed)"
echo "Prometheus http://127.0.0.1:9090"
echo "Press Ctrl-C to stop both port forwards."

kubectl --context "${CONTEXT}" --namespace "${NAMESPACE}" port-forward svc/grafana 3000:3000 &
grafana_pid=$!
kubectl --context "${CONTEXT}" --namespace "${NAMESPACE}" port-forward svc/prometheus 9090:9090 &
prometheus_pid=$!

cleanup() {
  kill "${grafana_pid}" "${prometheus_pid}" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM
wait
