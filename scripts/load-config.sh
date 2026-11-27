#!/usr/bin/env bash
# Load conf/config.yaml into the current shell. The Grafana password is not exported.

load_sreseed_config() {
  local root="$1"
  if ! command -v uv >/dev/null 2>&1; then
    echo "uv is required to load ${root}/conf/config.yaml" >&2
    exit 1
  fi
  local exports
  exports="$(cd "${root}" && uv run python -m sreseed.settings --shell)"
  # shellcheck disable=SC2086
  eval "${exports}"
}
