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
auth_env_file="${SMARTAPI_AUTH_ENV_FILE:?SMARTAPI_AUTH_ENV_FILE must name the neutral SmartAPI authority credential file}"
session_volume="${SMARTAPI_SHARED_SESSION_VOLUME:-smartapi-shared-session}"
test_image="${PANTHER_GIT_IMAGE:-panther-git-bot:dev}"

container_running() {
  [[ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true)" == "true" ]]
}

container_uses_shared_session() {
  docker inspect "$1" | python3 -c '
import json, sys
container = json.load(sys.stdin)[0]
expected_volume = sys.argv[1]
mount_ok = any(
    mount.get("Destination") == "/shared-session"
    and mount.get("Name") == expected_volume
    and mount.get("RW") is False
    for mount in container.get("Mounts", [])
)
environment = set(container.get("Config", {}).get("Env") or [])
env_ok = {
    "MYQUANT_SHARED_SESSION_REQUIRED=1",
    "MYQUANT_SESSION_FILE=/shared-session/session.json",
}.issubset(environment)
raise SystemExit(0 if mount_ok and env_ok else 1)
' "$session_volume"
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

if [[ ! -f "$auth_env_file" ]]; then
  echo "Neutral SmartAPI authority credential file is missing: $auth_env_file" >&2
  exit 1
fi
if [[ "$(readlink -f "$auth_env_file")" == "$(readlink -f "$credential_file")" ]]; then
  echo "The authority credential file must not be a bot consumer env file." >&2
  exit 1
fi

if [[ ! -f "$credential_file" ]]; then
  echo "Panther credential file is missing: $credential_file" >&2
  exit 1
fi
if ! docker image inspect "$test_image" >/dev/null 2>&1; then
  echo "PantherGit image is missing: $test_image" >&2
  exit 1
fi

if [[ "$test_running" != "true" ]]; then
  PANTHER_ENV_FILE="$credential_file" PANTHER_GIT_IMAGE="$test_image" \
    SMARTAPI_SHARED_SESSION_VOLUME="$session_volume" \
    docker compose -f compose.yaml -f compose.panthergit.yaml config --quiet
fi

if [[ "$test_running" == "true" ]] && ! container_uses_shared_session "$test_container"; then
  echo "Running PantherGit container is not a shared-session consumer; redeploy it while idle." >&2
  exit 1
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
  # Stop the legacy session before issuing the shared token.  Its shutdown
  # may call account-wide terminateSession(), so reversing this order would
  # invalidate a newly issued shared token.
  docker stop --time 120 "$production_container" >/dev/null
  production_running=false
fi

reuse_only=()
for runtime in "panther-bot:8000" "panther-git-bot:8000" "janus-cloud-paper:8001"; do
  container="${runtime%%:*}"
  port="${runtime##*:}"
  if container_running "$container"; then
    if ! container_uses_shared_session "$container"; then
      echo "Running container $container is not a shared-session consumer; refusing token issuance." >&2
      exit 1
    fi
    health="$(curl --fail --silent --show-error "http://127.0.0.1:${port}/health")" || {
      echo "Running container $container has no verifiable health endpoint; refusing token issuance." >&2
      exit 1
    }
    if python3 -c 'import json,sys; raise SystemExit(0 if json.load(sys.stdin).get("engine_running") is True else 1)' <<<"$health"; then
      reuse_only=(--reuse-only)
    fi
  fi
done

docker volume create "$session_volume" >/dev/null
docker run --rm --user 0:0 \
  --env-file "$auth_env_file" \
  --mount "type=volume,source=$session_volume,target=/shared-session" \
  "$test_image" \
  python -m myQuant.live.shared_smartapi_session ensure "${reuse_only[@]}"

if [[ "$test_running" != "true" ]]; then
  PANTHER_ENV_FILE="$credential_file" PANTHER_GIT_IMAGE="$test_image" \
    SMARTAPI_SHARED_SESSION_VOLUME="$session_volume" docker compose \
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
