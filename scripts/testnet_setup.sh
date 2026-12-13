#!/usr/bin/env bash
set -euo pipefail

# Bittensor Testnet wallet & registration setup for Mekke Resale Intelligence Subnet.
# Override any variable via environment, e.g.:
#   NETUID=42 WALLET_NAME=my-val ./scripts/testnet_setup.sh

NETWORK="${NETWORK:-test}"
NETUID="${NETUID:-1}"
WALLET_NAME="${WALLET_NAME:-mekke-validator}"
MINER_WALLET_NAME="${MINER_WALLET_NAME:-mekke-miner}"
HOTKEY_NAME="${HOTKEY_NAME:-default}"

if command -v btcli >/dev/null 2>&1; then
  BTCLI_BIN="$(command -v btcli)"
elif command -v poetry >/dev/null 2>&1; then
  BTCLI_BIN="poetry run btcli"
elif [[ -x "$HOME/.local/bin/poetry" ]]; then
  BTCLI_BIN="$HOME/.local/bin/poetry run btcli"
else
  echo "Error: btcli or poetry not found." >&2
  exit 1
fi

echo "=== Mekke Subnet Testnet Setup ==="
echo "NETWORK=$NETWORK NETUID=$NETUID WALLET_NAME=$WALLET_NAME MINER_WALLET_NAME=$MINER_WALLET_NAME HOTKEY_NAME=$HOTKEY_NAME"

# 1. Create validator wallet (coldkey + hotkey) if not already present
if [[ ! -d "$HOME/.bittensor/wallets/$WALLET_NAME" ]]; then
  $BTCLI_BIN wallet new_coldkey --wallet "$WALLET_NAME"
  $BTCLI_BIN wallet new_hotkey --wallet "$WALLET_NAME" --wallet-hotkey "$HOTKEY_NAME"
else
  echo "Validator wallet '$WALLET_NAME' already exists."
fi

# 2. Create miner wallet (coldkey + hotkey) if not already present
if [[ ! -d "$HOME/.bittensor/wallets/$MINER_WALLET_NAME" ]]; then
  $BTCLI_BIN wallet new_coldkey --wallet "$MINER_WALLET_NAME"
  $BTCLI_BIN wallet new_hotkey --wallet "$MINER_WALLET_NAME" --wallet-hotkey "$HOTKEY_NAME"
else
  echo "Miner wallet '$MINER_WALLET_NAME' already exists."
fi

# 3. Check balances (fund coldkeys via Bittensor Testnet faucet before registering)
$BTCLI_BIN wallet balance --wallet "$WALLET_NAME" --network "$NETWORK"
$BTCLI_BIN wallet balance --wallet "$MINER_WALLET_NAME" --network "$NETWORK"

# 4. Register validator and miner on target subnet NETUID
$BTCLI_BIN subnet register \
  --netuid "$NETUID" \
  --wallet "$WALLET_NAME" \
  --wallet-hotkey "$HOTKEY_NAME" \
  --network "$NETWORK"

$BTCLI_BIN subnet register \
  --netuid "$NETUID" \
  --wallet "$MINER_WALLET_NAME" \
  --wallet-hotkey "$HOTKEY_NAME" \
  --network "$NETWORK"

echo "Setup complete. Inspect metagraph with:"
echo "  $BTCLI_BIN subnet metagraph --netuid $NETUID --network $NETWORK"
