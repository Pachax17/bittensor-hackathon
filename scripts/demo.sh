#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if command -v poetry >/dev/null 2>&1; then
  POETRY_BIN="$(command -v poetry)"
elif [[ -x "$HOME/.local/bin/poetry" ]]; then
  POETRY_BIN="$HOME/.local/bin/poetry"
else
  echo "Error: poetry not found in PATH or \$HOME/.local/bin/poetry" >&2
  exit 1
fi

LOG_DIR="${LOG_DIR:-logs/demo}"
mkdir -p "$LOG_DIR"

MODE_FLAG="--offline"
if [[ "${1:-}" == "--live" ]]; then
  MODE_FLAG="--live"
fi

PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" >/dev/null 2>&1; then
      kill "$pid" >/dev/null 2>&1 || true
      wait "$pid" >/dev/null 2>&1 || true
    fi
  done
}
trap cleanup EXIT

MODES=("honest" "weak" "random" "liar")
PORTS=(8001 8002 8003 8004)

echo "Starting 4 miners ($MODE_FLAG: honest, weak, random, liar) on ports 8001..8004..."
for i in "${!MODES[@]}"; do
  mode="${MODES[$i]}"
  port="${PORTS[$i]}"
  "$POETRY_BIN" run python -m subnet.miner \
    --mode "$mode" \
    --host 127.0.0.1 \
    --port "$port" \
    "$MODE_FLAG" \
    >"$LOG_DIR/miner-${mode}-${port}.log" 2>&1 &
  PIDS+=("$!")
done

echo "Waiting for miner /health endpoints..."
for port in "${PORTS[@]}"; do
  ready=0
  for _ in $(seq 1 40); do
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 0.25
  done
  if [[ "$ready" -ne 1 ]]; then
    echo "Error: miner on port ${port} failed healthcheck" >&2
    exit 1
  fi
done
echo "All 4 miners healthy."

echo "Running validator (--once $MODE_FLAG)..."
"$POETRY_BIN" run python -m subnet.validator \
  --once \
  "$MODE_FLAG" \
  --log-dir "$LOG_DIR"

LATEST_LOG="$(ls -1t "$LOG_DIR"/validator-*.jsonl 2>/dev/null | head -n 1 || true)"
if [[ -z "$LATEST_LOG" ]]; then
  echo "Error: no validator-*.jsonl log found in $LOG_DIR" >&2
  exit 1
fi

echo "Auditing log file: $LATEST_LOG"
"$POETRY_BIN" run python -m subnet.rescore "$LATEST_LOG"
