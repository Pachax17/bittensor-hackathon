#!/usr/bin/env bash
set -euo pipefail

# Bittensor Testnet wallet, subnet creation, & registration setup for Mekke Resale Intelligence Subnet.
# Override any variable via environment, e.g.:
#   CREATE_SUBNET=1 WALLET_NAME=mekke-validator ./scripts/testnet_setup.sh
#   NETUID=42 WALLET_NAME=mekke-validator MINER_WALLET_NAME=mekke-miner ./scripts/testnet_setup.sh
#   NETUID=42 START_SUBNET=1 WALLET_NAME=mekke-validator ./scripts/testnet_setup.sh

NETWORK="${NETWORK:-test}"
NETUID="${NETUID:-}"
CREATE_SUBNET="${CREATE_SUBNET:-0}"
START_SUBNET="${START_SUBNET:-0}"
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
echo "NETWORK=$NETWORK NETUID=${NETUID:-<unset>} CREATE_SUBNET=$CREATE_SUBNET START_SUBNET=$START_SUBNET WALLET_NAME=$WALLET_NAME MINER_WALLET_NAME=$MINER_WALLET_NAME HOTKEY_NAME=$HOTKEY_NAME"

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

# 3. Check balances (fund coldkeys via Bittensor Testnet faucet before creating/registering)
$BTCLI_BIN wallet balance --wallet "$WALLET_NAME" --network "$NETWORK"
$BTCLI_BIN wallet balance --wallet "$MINER_WALLET_NAME" --network "$NETWORK"

# 4. Optionally create a new subnet on the target network
if [[ "$CREATE_SUBNET" == "1" ]]; then
  echo "Creating new subnet on network=$NETWORK with wallet=$WALLET_NAME/$HOTKEY_NAME..."
  $BTCLI_BIN subnet create --wallet "$WALLET_NAME" --wallet-hotkey "$HOTKEY_NAME" --network "$NETWORK"
  if [[ -z "$NETUID" ]]; then
    echo "Subnet created. Re-run with the assigned NETUID=<your_netuid> to register wallets and optionally start emissions."
    exit 0
  fi
fi

# 5. Require explicit NETUID before subnet register
if [[ -z "$NETUID" ]]; then
  echo "Error: NETUID is required for subnet registration." >&2
  echo "Either pass CREATE_SUBNET=1 to create a subnet first, or re-run with:" >&2
  echo "  NETUID=<your_netuid> NETWORK=$NETWORK WALLET_NAME=$WALLET_NAME MINER_WALLET_NAME=$MINER_WALLET_NAME ./scripts/testnet_setup.sh" >&2
  exit 1
fi

# 6. Register validator and miner on target subnet NETUID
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

# 7. Optionally start subnet emissions schedule
if [[ "$START_SUBNET" == "1" ]]; then
  $BTCLI_BIN hparams start --netuid "$NETUID" --wallet "$WALLET_NAME" --network "$NETWORK"
fi

echo "Setup complete. Next steps:"
echo "  Start subnet (if not already started):"
echo "    $BTCLI_BIN hparams start --netuid $NETUID --wallet $WALLET_NAME --network $NETWORK"
echo "  Inspect metagraph:"
echo "    $BTCLI_BIN subnet metagraph --netuid $NETUID --network $NETWORK"
