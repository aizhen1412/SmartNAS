#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export SMARTNAS_CONFIG="${SMARTNAS_CONFIG:-$ROOT_DIR/config/config.json}"
mapfile -t CONFIG_VALUES < <(
    python3 - <<'PYCONFIG'
import json, os
with open(os.environ["SMARTNAS_CONFIG"]) as config:
    c = json.load(config)
provider = c.get("llm_provider", "deepseek")
prefix = "qwen" if provider == "qwen-local" else "deepseek"
for key in ("core_port", "agent_port", prefix+"_api_base", prefix+"_model", "data_dir", "database_path"):
    print(c[key])
print(provider)
print("configured" if c.get("deepseek_api_key") else "missing")
PYCONFIG
)
CORE_PORT="${CONFIG_VALUES[0]}"
AGENT_PORT="${CONFIG_VALUES[1]}"
LLM_API="${CONFIG_VALUES[2]}"
LLM_MODEL="${CONFIG_VALUES[3]}"
DATA_DIR="${CONFIG_VALUES[4]}"
DATABASE_PATH="${CONFIG_VALUES[5]}"
LLM_PROVIDER="${CONFIG_VALUES[6]}"
KEY_STATUS="${CONFIG_VALUES[7]}"
[[ "$DATA_DIR" = /* ]] || DATA_DIR="$ROOT_DIR/$DATA_DIR"
[[ "$DATABASE_PATH" = /* ]] || DATABASE_PATH="$ROOT_DIR/$DATABASE_PATH"

mkdir -p "$DATA_DIR" "$(dirname "$DATABASE_PATH")"
if [[ ! -w "$DATA_DIR" || ! -w "$(dirname "$DATABASE_PATH")" ]]; then
    echo "SmartNAS data directories are not writable: $DATA_DIR or $(dirname "$DATABASE_PATH")" >&2
    exit 1
fi

if [[ ! -f "$ROOT_DIR/build/Makefile" ]]; then
    cmake -S "$ROOT_DIR" -B "$ROOT_DIR/build"
fi

cmake --build "$ROOT_DIR/build"

SERVICE_PIDS=()
cleanup() {
    trap '' INT TERM
    if ((${#SERVICE_PIDS[@]})); then
        kill "${SERVICE_PIDS[@]}" 2>/dev/null || true
        wait "${SERVICE_PIDS[@]}" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"$ROOT_DIR/build/bin/SmartNAS" "$SMARTNAS_CONFIG" &
CORE_PID=$!
SERVICE_PIDS+=("$CORE_PID")

env -u SMARTNAS_OWNER_PASSWORD python3 "$ROOT_DIR/scripts/agent_service.py" &
AGENT_PID=$!
SERVICE_PIDS+=("$AGENT_PID")

sleep 1
if ! kill -0 "$CORE_PID" 2>/dev/null; then
    echo "SmartNAS Core failed to start."
    exit 1
fi

if ! kill -0 "$AGENT_PID" 2>/dev/null; then
    echo "SmartNAS Agent failed to start."
    exit 1
fi

echo "SmartNAS Core:  http://127.0.0.1:$CORE_PORT"
echo "SmartNAS Agent: http://127.0.0.1:$AGENT_PORT"
echo "LLM provider:   $LLM_PROVIDER"
echo "LLM API:        $LLM_API"
echo "LLM model:      $LLM_MODEL"
if [[ "$LLM_PROVIDER" == deepseek ]]; then
    if [[ -n "${SMARTNAS_DEEPSEEK_API_KEY:-${DEEPSEEK_API_KEY:-}}" ]]; then KEY_STATUS=configured; fi
    echo "DeepSeek key:   $KEY_STATUS"
fi
echo "Press Ctrl+C to stop both services."

# A successful child exit is also unexpected while serving. EXIT cleans up
# and reaps the remaining child, including its graceful shutdown work.
SERVICE_STATUS=0
wait -n "$CORE_PID" "$AGENT_PID" || SERVICE_STATUS=$?
echo "SmartNAS service exited unexpectedly (status $SERVICE_STATUS); stopping both services." >&2
if ((SERVICE_STATUS == 0)); then SERVICE_STATUS=1; fi
exit "$SERVICE_STATUS"
