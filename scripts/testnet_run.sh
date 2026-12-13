#!/usr/bin/env bash
set -euo pipefail

# Run an on-chain validation session against Bittensor Testnet.
# NETUID must be explicitly set (no default NETUID=1).
# Examples:
#   NETUID=42 WALLET_NAME=mekke-validator ./scripts/testnet_run.sh
#   NETUID=42 WALLET_NAME=mekke-validator MINER_URLS="http://127.0.0.1:8001" ./scripts/testnet_run.sh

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
  echo "Error: NETUID is required and must not be empty. Set NETUID=<your_netuid> (e.g., NETUID=42 ./scripts/testnet_run.sh)." >&2
  exit 1
fi

WALLET_NAME="${WALLET_NAME:-mekke-validator}"
HOTKEY_NAME="${HOTKEY_NAME:-default}"
LOG_DIR="${LOG_DIR:-logs/testnet}"
INTERVAL="${INTERVAL:-60}"
MINER_URLS="${MINER_URLS:-}"
EXTRA_ARGS=("$@")

mkdir -p "$LOG_DIR"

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

if [[ -n "${MINER_URLS// }" ]]; then
  # shellcheck disable=SC2206
  MINER_ARRAY=($MINER_URLS)
  if [[ ${#MINER_ARRAY[@]} -gt 0 ]]; then
    CMD_ARGS+=(--miners "${MINER_ARRAY[@]}")
    echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME (live, metagraph + explicit miners: ${MINER_ARRAY[*]})"
  else
    echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME (live, discover-metagraph, signed requests)"
  fi
else
  echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME (live, discover-metagraph, signed requests)"
fi

exec "$POETRY_BIN" run python -m subnet.validator "${CMD_ARGS[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
