#!/usr/bin/env bash
# Start the local sandbox. Docker, kind, workloads, monitoring, and port-forwards
# are started only when they are not already running. The console serves both the
# page and the API, and that process is restarted on every invocation.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"
# shellcheck source=scripts/load-config.sh
source "${ROOT_DIR}/scripts/load-config.sh"
load_sreseed_config "${ROOT_DIR}"

CLUSTER_NAME="${SRESEED_CLUSTER_NAME}"
CONTEXT="${SRESEED_CONTEXT}"
DEMO_NAMESPACE="${SRESEED_NAMESPACE}"
MONITORING_NAMESPACE="${SRESEED_MONITORING_NAMESPACE}"
RUN_DIR="${ROOT_DIR}/.sreseed/run"
rendered_grafana=""
DEMO_DEPLOYMENTS=(catalog inventory shipping payment checkout loadgen)
MONITORING_DEPLOYMENTS=(kube-state-metrics metrics-server prometheus grafana)

mkdir -p "${RUN_DIR}"

cleanup() {
  if [[ -n "${rendered_grafana}" ]]; then
    rm -f "${rendered_grafana}"
  fi
}
trap cleanup EXIT

if command -v colima >/dev/null 2>&1; then
  export DOCKER_HOST="${DOCKER_HOST:-unix://${HOME}/.colima/default/docker.sock}"
  export DOCKER_CONFIG="${DOCKER_CONFIG:-${ROOT_DIR}/${SRESEED_DOCKER_CONFIG}}"
fi

spawn_detached() {
  local pidfile="$1"
  local logfile="$2"
  shift 2
  python3 - "${pidfile}" "${logfile}" "$@" <<'PY'
import os
import sys

pidfile, logfile, *command = sys.argv[1:]
if os.fork() > 0:
    raise SystemExit(0)
os.setsid()
if os.fork() > 0:
    raise SystemExit(0)
devnull = os.open(os.devnull, os.O_RDONLY)
log = os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
os.dup2(devnull, 0)
os.dup2(log, 1)
os.dup2(log, 2)
os.close(devnull)
os.close(log)
with open(pidfile, "w", encoding="utf-8") as handle:
    handle.write(str(os.getpid()))
os.execvp(command[0], command)
PY
}

port_listening() {
  lsof -nP -tiTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
}

require_commands() {
  local command
  for command in docker kind kubectl uv curl python3; do
    if ! command -v "${command}" >/dev/null 2>&1; then
      echo "缺少命令: ${command}" >&2
      exit 1
    fi
  done
}

ensure_docker() {
  if docker info >/dev/null 2>&1; then
    echo "Docker 已在运行，跳过。"
    return
  fi
  if ! command -v colima >/dev/null 2>&1; then
    echo "Docker 没有运行，且本机没有 Colima。" >&2
    exit 1
  fi
  echo "正在启动 Colima。"
  colima start \
    --cpu "${SRESEED_COLIMA_CPU}" \
    --memory "${SRESEED_COLIMA_MEMORY}" \
    --disk "${SRESEED_COLIMA_DISK}" \
    --vm-type vz \
    --runtime docker
}

cluster_exists() {
  kind get clusters | awk -v name="${CLUSTER_NAME}" '$0 == name { found=1 } END { exit !found }'
}

cluster_nodes_ready() {
  local line status count=0
  while read -r line; do
    [[ -z "${line}" ]] && continue
    count=$((count + 1))
    status="$(awk '{print $2}' <<<"${line}")"
    [[ "${status}" == "Ready" ]] || return 1
  done < <(kubectl --context "${CONTEXT}" get nodes --no-headers 2>/dev/null || true)
  [[ "${count}" -ge 1 ]]
}

start_stopped_kind_nodes() {
  local id state started=0
  while read -r id; do
    [[ -z "${id}" ]] && continue
    state="$(docker inspect -f '{{.State.Running}}' "${id}")"
    if [[ "${state}" != "true" ]]; then
      docker start "${id}" >/dev/null
      started=1
    fi
  done < <(docker ps -aq --filter "label=io.x-k8s.kind.cluster=${CLUSTER_NAME}")
  [[ "${started}" -eq 1 ]]
}

ensure_cluster() {
  if ! cluster_exists; then
    echo "正在创建 kind 集群 ${CLUSTER_NAME}。"
    kind create cluster \
      --name "${CLUSTER_NAME}" \
      --config "${ROOT_DIR}/deploy/kind/cluster.yaml" \
      --wait 180s
    kubectl config use-context "${CONTEXT}" >/dev/null
    return
  fi
  kubectl config use-context "${CONTEXT}" >/dev/null
  if cluster_nodes_ready; then
    echo "kind 集群 ${CLUSTER_NAME} 已在运行，跳过。"
    return
  fi
  echo "正在拉起已停止的 kind 节点。"
  start_stopped_kind_nodes || true
  kubectl --context "${CONTEXT}" wait --for=condition=Ready node --all --timeout=180s
}

deployment_ready() {
  local namespace="$1"
  local name="$2"
  local desired available
  desired="$(
    kubectl --context "${CONTEXT}" --namespace "${namespace}" \
      get deployment "${name}" -o jsonpath='{.spec.replicas}' 2>/dev/null || true
  )"
  available="$(
    kubectl --context "${CONTEXT}" --namespace "${namespace}" \
      get deployment "${name}" -o jsonpath='{.status.availableReplicas}' 2>/dev/null || true
  )"
  [[ -n "${desired}" && "${desired}" != "0" && "${available}" == "${desired}" ]]
}

metrics_api_ready() {
  local available
  available="$(
    kubectl --context "${CONTEXT}" get apiservice v1beta1.metrics.k8s.io \
      -o jsonpath='{.status.conditions[?(@.type=="Available")].status}' \
      2>/dev/null || true
  )"
  [[ "${available}" == "True" ]]
}

workloads_ready() {
  local name
  for name in "${DEMO_DEPLOYMENTS[@]}"; do
    deployment_ready "${DEMO_NAMESPACE}" "${name}" || return 1
  done
  for name in "${MONITORING_DEPLOYMENTS[@]}"; do
    deployment_ready "${MONITORING_NAMESPACE}" "${name}" || return 1
  done
  metrics_api_ready
}

apply_workloads() {
  echo "正在部署演示服务与监控。"
  kubectl --context "${CONTEXT}" apply -f "${ROOT_DIR}/deploy/demo/shop.yaml"
  kubectl --context "${CONTEXT}" apply \
    -f "${ROOT_DIR}/deploy/monitoring/namespace.yaml" \
    -f "${ROOT_DIR}/deploy/monitoring/kube-state-metrics.yaml" \
    -f "${ROOT_DIR}/deploy/monitoring/metrics-server.yaml" \
    -f "${ROOT_DIR}/deploy/monitoring/prometheus.yaml"
  rendered_grafana="$(mktemp)"
  uv run python -m sreseed.settings --render "${ROOT_DIR}/deploy/monitoring/grafana.yaml" \
    > "${rendered_grafana}"
  kubectl --context "${CONTEXT}" apply -f "${rendered_grafana}"
  rm -f "${rendered_grafana}"
  rendered_grafana=""
  kubectl --context "${CONTEXT}" create configmap grafana-dashboard \
    --namespace "${MONITORING_NAMESPACE}" \
    --from-file="sreseed.json=${ROOT_DIR}/deploy/monitoring/grafana-dashboard.json" \
    --dry-run=client \
    --output yaml | kubectl --context "${CONTEXT}" apply -f -
  kubectl --context "${CONTEXT}" --namespace "${MONITORING_NAMESPACE}" \
    rollout restart deployment/prometheus deployment/grafana
  local name
  for name in "${DEMO_DEPLOYMENTS[@]}"; do
    kubectl --context "${CONTEXT}" --namespace "${DEMO_NAMESPACE}" \
      rollout restart "deployment/${name}"
  done
  for name in "${DEMO_DEPLOYMENTS[@]}"; do
    kubectl --context "${CONTEXT}" --namespace "${DEMO_NAMESPACE}" \
      rollout status "deployment/${name}" --timeout=180s
  done
  for name in "${MONITORING_DEPLOYMENTS[@]}"; do
    kubectl --context "${CONTEXT}" --namespace "${MONITORING_NAMESPACE}" \
      rollout status "deployment/${name}" --timeout=600s
  done
  kubectl --context "${CONTEXT}" wait --for=condition=Available \
    apiservice/v1beta1.metrics.k8s.io \
    --timeout=180s
}

ensure_workloads() {
  if workloads_ready; then
    echo "演示服务与监控已就绪，跳过。"
    return
  fi
  apply_workloads
}

ensure_forward() {
  local title="$1"
  local local_port="$2"
  local service="$3"
  local remote_port="$4"
  local log_name="$5"
  if port_listening "${local_port}"; then
    echo "${title} 端口转发已在 ${local_port} 运行，跳过。"
    return
  fi
  echo "正在转发 ${title} 到本机 ${local_port}。"
  spawn_detached "${RUN_DIR}/${log_name}.pid" "${RUN_DIR}/${log_name}.log" \
    kubectl --context "${CONTEXT}" --namespace "${MONITORING_NAMESPACE}" \
    port-forward "svc/${service}" "${local_port}:${remote_port}"
  local _i
  for _i in $(seq 1 50); do
    if port_listening "${local_port}"; then
      return
    fi
    sleep 0.1
  done
  echo "${title} 端口转发没有监听 ${local_port}。日志: ${RUN_DIR}/${log_name}.log" >&2
  exit 1
}

stop_listeners() {
  local port="$1"
  local pids
  pids="$(lsof -nP -tiTCP:"${port}" -sTCP:LISTEN 2>/dev/null || true)"
  if [[ -z "${pids}" ]]; then
    return
  fi
  # shellcheck disable=SC2086
  kill ${pids} >/dev/null 2>&1 || true
}

wait_port_free() {
  local port="$1"
  local _i
  for _i in $(seq 1 50); do
    if ! port_listening "${port}"; then
      return 0
    fi
    sleep 0.1
  done
  return 1
}

restart_console() {
  local port="${SRESEED_CONSOLE_PORT}"
  local recorded=""
  echo "正在重启控制台 ${SRESEED_CONSOLE_HOST}:${port}。"
  if [[ -f "${RUN_DIR}/console.pid" ]]; then
    recorded="$(cat "${RUN_DIR}/console.pid" 2>/dev/null || true)"
  fi
  if [[ -n "${recorded}" ]]; then
    kill -TERM -"${recorded}" >/dev/null 2>&1 || kill -TERM "${recorded}" >/dev/null 2>&1 || true
  fi
  stop_listeners "${port}"
  if ! wait_port_free "${port}"; then
    local pids
    pids="$(lsof -nP -tiTCP:"${port}" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "${pids}" ]]; then
      # shellcheck disable=SC2086
      kill -9 ${pids} >/dev/null 2>&1 || true
    fi
  fi
  if ! wait_port_free "${port}"; then
    echo "控制台端口 ${port} 仍被占用。" >&2
    exit 1
  fi
  printf '\n---- restart %s ----\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "${RUN_DIR}/console.log"
  PYTHONUNBUFFERED=1 spawn_detached "${RUN_DIR}/console.pid" "${RUN_DIR}/console.log" \
    uv run sreseed console \
    --host "${SRESEED_CONSOLE_HOST}" \
    --port "${port}"
  local _i
  for _i in $(seq 1 50); do
    if curl -fsS "http://${SRESEED_CONSOLE_HOST}:${port}/api/clusters" >/dev/null 2>&1; then
      return
    fi
    sleep 0.2
  done
  echo "控制台没有在 ${port} 就绪。日志: ${RUN_DIR}/console.log" >&2
  exit 1
}

if [[ "${1:-}" == "--console-only" ]]; then
  restart_console
  exit 0
fi

require_commands
ensure_docker
ensure_cluster
ensure_workloads
ensure_forward "Grafana" "${SRESEED_GRAFANA_PORT}" grafana 3000 grafana
ensure_forward "Prometheus" "${SRESEED_PROMETHEUS_PORT}" prometheus 9090 prometheus
restart_console

echo
echo "控制台     http://${SRESEED_CONSOLE_HOST}:${SRESEED_CONSOLE_PORT}"
echo "Grafana    http://127.0.0.1:${SRESEED_GRAFANA_PORT}"
echo "Prometheus http://127.0.0.1:${SRESEED_PROMETHEUS_PORT}"
echo "日志目录   ${RUN_DIR}"
