#!/usr/bin/env bash
set -euo pipefail

# Run an on-chain validation session against Bittensor Testnet.
# NETUID must be explicitly set (no default NETUID=1).
# Examples:
#   NETUID=722 START_MINER=1 ./scripts/testnet_run.sh --once
#   NETUID=722 START_MINER=1 START_MULTI_MINERS=1 ./scripts/testnet_run.sh --once
#   NETUID=722 ./scripts/testnet_run.sh --once
#   NETUID=722 MINER_URLS="http://127.0.0.1:8001" ./scripts/testnet_run.sh --once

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

NETWORK="${NETWORK:-test}"
NETUID="${NETUID:-}"
if [[ -z "$NETUID" ]]; then
  echo "Error: NETUID is required and must not be empty. Set NETUID=<your_netuid> (e.g., NETUID=722 ./scripts/testnet_run.sh)." >&2
  exit 1
fi

WALLET_NAME="${WALLET_NAME:-mekke-validator}"
HOTKEY_NAME="${HOTKEY_NAME:-default}"
LOG_DIR="${LOG_DIR:-logs/testnet}"
INTERVAL="${INTERVAL:-60}"
MINER_URLS="${MINER_URLS:-}"
V2_MODE="${V2_MODE:-1}"
COHORT_SIZE="${COHORT_SIZE:-200}"
START_MINER="${START_MINER:-0}"
START_MULTI_MINERS="${START_MULTI_MINERS:-0}"
MINER_WALLET_NAME="${MINER_WALLET_NAME:-mekke-miner}"
MINER_HOTKEY_NAME="${MINER_HOTKEY_NAME:-default}"
MINER_PORT="${MINER_PORT:-8001}"
MINER_MODE="${MINER_MODE:-honest}"
MULTI_MINER_PORTS=(8091 8092 8093)
MULTI_MINER_MODES=("tabular" "baseline" "liar")
MULTI_MINER_HOTKEYS=("miner-tabular" "miner-baseline" "miner-liar")
EXTRA_ARGS=("$@")

mkdir -p "$LOG_DIR"

USER_SET_MINER_URLS=0
if [[ -n "${MINER_URLS// }" ]]; then
  USER_SET_MINER_URLS=1
fi

MINER_PIDS=()
cleanup() {
  for pid in "${MINER_PIDS[@]:-}"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" >/dev/null 2>&1; then
      kill "$pid" >/dev/null 2>&1 || true
      wait "$pid" >/dev/null 2>&1 || true
    fi
  done
}
trap cleanup EXIT

wait_for_miner_health() {
  local pid="$1"
  local port="$2"
  local log_file="$3"
  local ready=0
  for _ in $(seq 1 150); do
    if ! kill -0 "$pid" >/dev/null 2>&1; then
      echo "Error: Testnet miner on port ${port} exited early. Log ($log_file):" >&2
      cat "$log_file" >&2 || true
      exit 1
    fi
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 0.5
  done
  if [[ "$ready" -ne 1 ]]; then
    echo "Error: Testnet miner on port ${port} failed /health check within 75s. Log ($log_file):" >&2
    cat "$log_file" >&2 || true
    exit 1
  fi
}

if [[ "$START_MINER" == "1" ]]; then
  MINER_LOG="$LOG_DIR/miner-${MINER_MODE}-${MINER_PORT}.log"
  echo "Starting authenticated live Testnet miner ($MINER_WALLET_NAME/$MINER_HOTKEY_NAME, mode=$MINER_MODE, ServeAxon netuid=$NETUID)..."
  "$POETRY_BIN" run python -m subnet.miner \
    --mode "$MINER_MODE" \
    --host 127.0.0.1 \
    --port "$MINER_PORT" \
    --live \
    --require-auth \
    --serve-axon \
    --wallet-name "$MINER_WALLET_NAME" \
    --wallet-hotkey "$MINER_HOTKEY_NAME" \
    --netuid "$NETUID" \
    --network "$NETWORK" \
    >"$MINER_LOG" 2>&1 &
  MINER_PID="$!"
  MINER_PIDS+=("$MINER_PID")

  wait_for_miner_health "$MINER_PID" "$MINER_PORT" "$MINER_LOG"
  echo "Testnet miner healthy (log: $MINER_LOG)."

  if [[ "$USER_SET_MINER_URLS" -eq 0 ]]; then
    MINER_URLS="http://127.0.0.1:${MINER_PORT}"
  fi
fi

if [[ "$START_MULTI_MINERS" == "1" ]]; then
  for i in "${!MULTI_MINER_PORTS[@]}"; do
    m_port="${MULTI_MINER_PORTS[$i]}"
    m_mode="${MULTI_MINER_MODES[$i]}"
    m_hk="${MULTI_MINER_HOTKEYS[$i]}"
    if [[ ! -f "$HOME/.bittensor/wallets/$MINER_WALLET_NAME/hotkeys/$m_hk" ]]; then
      echo "Error: hotkey '$MINER_WALLET_NAME/$m_hk' not found. Run: NETUID=$NETUID MULTI_NEURON=1 ./scripts/testnet_setup.sh" >&2
      exit 1
    fi
    m_log="$LOG_DIR/miner-${m_mode}-${m_port}.log"
    echo "Starting multi-mode Testnet miner ($MINER_WALLET_NAME/$m_hk, mode=$m_mode, port=$m_port, netuid=$NETUID)..."
    "$POETRY_BIN" run python -m subnet.miner \
      --mode "$m_mode" \
      --host 127.0.0.1 \
      --port "$m_port" \
      --live \
      --require-auth \
      --serve-axon \
      --wallet-name "$MINER_WALLET_NAME" \
      --wallet-hotkey "$m_hk" \
      --netuid "$NETUID" \
      --network "$NETWORK" \
      >"$m_log" 2>&1 &
    m_pid="$!"
    MINER_PIDS+=("$m_pid")
    wait_for_miner_health "$m_pid" "$m_port" "$m_log"
    echo "Multi-mode miner '$m_mode' healthy on port $m_port (log: $m_log)."

    if [[ "$USER_SET_MINER_URLS" -eq 0 ]]; then
      if [[ -n "${MINER_URLS// }" ]]; then
        MINER_URLS="${MINER_URLS} http://127.0.0.1:${m_port}"
      else
        MINER_URLS="http://127.0.0.1:${m_port}"
      fi
    fi
  done
fi

CMD_ARGS=(
  --onchain
  --live
  --discover-metagraph
  --sign-requests
  --network "$NETWORK"
  --netuid "$NETUID"
  --wallet-name "$WALLET_NAME"
  --wallet-hotkey "$HOTKEY_NAME"
  --log-dir "$LOG_DIR"
  --interval "$INTERVAL"
)

if [[ "$V2_MODE" == "1" ]]; then
  CMD_ARGS+=(--v2 --backtest-cohort --cohort-size "$COHORT_SIZE")
fi

if [[ -n "${MINER_URLS// }" ]]; then
  # shellcheck disable=SC2206
  MINER_ARRAY=($MINER_URLS)
  if [[ ${#MINER_ARRAY[@]} -gt 0 ]]; then
    CMD_ARGS+=(--miners "${MINER_ARRAY[@]}")
    echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME (V2=$V2_MODE, live, metagraph + local overrides: ${MINER_ARRAY[*]})"
  else
    echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME (V2=$V2_MODE, live, discover-metagraph, signed requests)"
  fi
else
  echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME (V2=$V2_MODE, live, discover-metagraph, signed requests)"
fi

"$POETRY_BIN" run python -m subnet.validator "${CMD_ARGS[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}

LATEST_LOG="$(ls -1t "$LOG_DIR"/validator-*.jsonl 2>/dev/null | head -n 1 || true)"
if [[ -n "$LATEST_LOG" ]]; then
  echo "Auditing Testnet log file: $LATEST_LOG"
  "$POETRY_BIN" run python -m subnet.rescore "$LATEST_LOG"
fi
