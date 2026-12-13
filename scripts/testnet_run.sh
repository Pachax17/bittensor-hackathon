#!/usr/bin/env bash
set -euo pipefail

# Run an on-chain validation session against Bittensor Testnet.
# Override defaults via environment variables:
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
NETUID="${NETUID:-1}"
WALLET_NAME="${WALLET_NAME:-mekke-validator}"
HOTKEY_NAME="${HOTKEY_NAME:-default}"
LOG_DIR="${LOG_DIR:-logs/testnet}"
INTERVAL="${INTERVAL:-60}"
MINER_URLS="${MINER_URLS:-http://127.0.0.1:8001}"
EXTRA_ARGS=("$@")

mkdir -p "$LOG_DIR"

# shellcheck disable=SC2206
MINER_ARRAY=($MINER_URLS)

echo "Starting on-chain validator: network=$NETWORK netuid=$NETUID wallet=$WALLET_NAME/$HOTKEY_NAME"
echo "Miners: ${MINER_ARRAY[*]}"

exec "$POETRY_BIN" run python -m subnet.validator \
  --onchain \
  --network "$NETWORK" \
  --netuid "$NETUID" \
  --wallet-name "$WALLET_NAME" \
  --wallet-hotkey "$HOTKEY_NAME" \
  --log-dir "$LOG_DIR" \
  --interval "$INTERVAL" \
  --miners "${MINER_ARRAY[@]}" \
  "${EXTRA_ARGS[@]}"
