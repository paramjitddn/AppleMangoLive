#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]] || [[ ${#1} -gt 8192 ]] || [[ ! "$1" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "Usage: activate_panthergit.sh SNAPSHOT_BASE64URL" >&2
  exit 2
fi

snapshot_b64="$1"
production_container="${PANTHER_PRODUCTION_CONTAINER:-panther-bot}"
test_container="${PANTHER_GIT_CONTAINER:-panther-git-bot}"
credential_file="${PANTHER_ENV_FILE:-/home/ec2-user/panther-secrets/.env}"
test_image="${PANTHER_GIT_IMAGE:-panther-git-bot:dev}"

container_running() {
  [[ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true)" == "true" ]]
}

engine_running() {
  curl --fail --silent --show-error http://127.0.0.1:8000/health |
    python3 -c 'import json,sys; print("true" if json.load(sys.stdin).get("engine_running") is True else "false")'
}

production_running=false
test_running=false
container_running "$production_container" && production_running=true
container_running "$test_container" && test_running=true

if [[ "$production_running" == "true" && "$test_running" == "true" ]]; then
  echo "Both Panther containers are running; refusing to choose one automatically." >&2
  exit 1
fi

if [[ "$test_running" != "true" ]]; then
  if [[ ! -f "$credential_file" ]]; then
    echo "Panther credential file is missing: $credential_file" >&2
    exit 1
  fi
  if ! docker image inspect "$test_image" >/dev/null 2>&1; then
    echo "PantherGit image is missing: $test_image" >&2
    exit 1
  fi
  PANTHER_ENV_FILE="$credential_file" PANTHER_GIT_IMAGE="$test_image" \
    docker compose -f compose.yaml -f compose.panthergit.yaml config --quiet
fi

if [[ "$production_running" == "true" ]]; then
  current_engine="$(engine_running)" || {
    echo "Production container health could not be verified; refusing to stop it." >&2
    exit 1
  }
  if [[ "$current_engine" == "true" ]]; then
    echo "Production Panther is actively trading; refusing to switch versions." >&2
    exit 1
  fi
  docker stop --time 120 "$production_container" >/dev/null
fi

if [[ "$test_running" != "true" ]]; then
  PANTHER_ENV_FILE="$credential_file" PANTHER_GIT_IMAGE="$test_image" docker compose \
    -f compose.yaml \
    -f compose.panthergit.yaml \
    up -d --no-build
fi

for _ in $(seq 1 60); do
  if curl --fail --silent http://127.0.0.1:8000/health >/dev/null 2>&1; then
    docker exec "$test_container" \
      python -m myQuant.live.github_cloud_paper start \
      --snapshot-b64 "$snapshot_b64"
    exit $?
  fi
  sleep 2
done

echo "PantherGit container did not become healthy within 120 seconds." >&2
exit 1
