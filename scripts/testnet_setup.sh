#!/usr/bin/env bash
set -euo pipefail

# Bittensor Testnet wallet, subnet creation, & registration setup for Mekke Resale Intelligence Subnet.
# Override any variable via environment, e.g.:
#   NETUID=722 ./scripts/testnet_setup.sh
#   CREATE_SUBNET=1 WALLET_NAME=mekke-validator ./scripts/testnet_setup.sh
#   NETUID=722 START_SUBNET=1 WALLET_NAME=mekke-validator ./scripts/testnet_setup.sh
#   NETUID=722 MULTI_NEURON=1 ./scripts/testnet_setup.sh   # also create/register miner-tabular, miner-baseline, miner-liar

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

NETWORK="${NETWORK:-test}"
NETUID="${NETUID:-}"
CREATE_SUBNET="${CREATE_SUBNET:-0}"
START_SUBNET="${START_SUBNET:-0}"
MULTI_NEURON="${MULTI_NEURON:-0}"
WALLET_NAME="${WALLET_NAME:-mekke-validator}"
MINER_WALLET_NAME="${MINER_WALLET_NAME:-mekke-miner}"
HOTKEY_NAME="${HOTKEY_NAME:-default}"
MINER_FUND_TAO="${MINER_FUND_TAO:-5}"
MULTI_HOTKEYS=("miner-tabular" "miner-baseline" "miner-liar")

if command -v poetry >/dev/null 2>&1; then
  POETRY_BIN="$(command -v poetry)"
elif [[ -x "$HOME/.local/bin/poetry" ]]; then
  POETRY_BIN="$HOME/.local/bin/poetry"
else
  POETRY_BIN=""
fi

if command -v btcli >/dev/null 2>&1; then
  BTCLI_BIN="$(command -v btcli)"
  PYTHON_BIN="${POETRY_BIN:+$POETRY_BIN run python}"
  PYTHON_BIN="${PYTHON_BIN:-python3}"
elif [[ -n "$POETRY_BIN" ]]; then
  BTCLI_BIN="$POETRY_BIN run btcli"
  PYTHON_BIN="$POETRY_BIN run python"
else
  echo "Error: btcli or poetry not found." >&2
  exit 1
fi

if [[ -z "$NETUID" && -f "logs/testnet_subnet_created.json" ]]; then
  NETUID="$($PYTHON_BIN -c 'import json; print(json.load(open("logs/testnet_subnet_created.json")).get("netuid") or "")' 2>/dev/null || true)"
  if [[ -n "$NETUID" ]]; then
    echo "Loaded NETUID=$NETUID from logs/testnet_subnet_created.json"
  fi
fi

echo "=== Mekke Subnet Testnet Setup ==="
echo "NETWORK=$NETWORK NETUID=${NETUID:-<unset>} CREATE_SUBNET=$CREATE_SUBNET START_SUBNET=$START_SUBNET MULTI_NEURON=$MULTI_NEURON WALLET_NAME=$WALLET_NAME MINER_WALLET_NAME=$MINER_WALLET_NAME HOTKEY_NAME=$HOTKEY_NAME"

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

# 6. Inspect live registration status and balances on NETUID before prompting for coldkey unlocks
STATE_LINES="$($PYTHON_BIN - "$NETWORK" "$NETUID" "$WALLET_NAME" "$MINER_WALLET_NAME" "$HOTKEY_NAME" <<'PY'
import sys
import bittensor as bt

network, netuid_s, val_name, miner_name, hotkey_name = sys.argv[1:6]
netuid = int(netuid_s)
val_w = bt.Wallet(name=val_name, hotkey=hotkey_name)
miner_w = bt.Wallet(name=miner_name, hotkey=hotkey_name)
val_ck = val_w.coldkeypub.ss58_address
val_hk = val_w.hotkey.ss58_address
miner_ck = miner_w.coldkeypub.ss58_address
miner_hk = miner_w.hotkey.ss58_address

sub = bt.Subtensor(network=network)
try:
    mg = sub._call(bt.metagraph.fetch(sub._client, netuid))
    hotkeys = [n.hotkey for n in mg.neurons] if mg is not None else []
    val_uid = str(hotkeys.index(val_hk)) if val_hk in hotkeys else ""
    miner_uid = str(hotkeys.index(miner_hk)) if miner_hk in hotkeys else ""
    val_bal = sub.read("balance", coldkey_ss58=val_ck).tao
    miner_bal = sub.read("balance", coldkey_ss58=miner_ck).tao
    subnet_state = str(sub.read("subnet_state", netuid=netuid)).lower()
    print(f"VAL_CK={val_ck}")
    print(f"VAL_HK={val_hk}")
    print(f"VAL_UID={val_uid}")
    print(f"VAL_BAL={val_bal:.9f}")
    print(f"MINER_CK={miner_ck}")
    print(f"MINER_HK={miner_hk}")
    print(f"MINER_UID={miner_uid}")
    print(f"MINER_BAL={miner_bal:.9f}")
    print(f"SUBNET_STATE={subnet_state}")
finally:
    sub.close()
PY
)"

VAL_UID=""
MINER_UID=""
MINER_CK=""
MINER_BAL="0"
SUBNET_STATE=""
while IFS='=' read -r k v; do
  case "$k" in
    VAL_UID) VAL_UID="$v" ;;
    MINER_UID) MINER_UID="$v" ;;
    MINER_CK) MINER_CK="$v" ;;
    MINER_BAL) MINER_BAL="$v" ;;
    SUBNET_STATE) SUBNET_STATE="$v" ;;
  esac
done <<< "$STATE_LINES"

# 7. Register validator only if not already registered on NETUID
if [[ -n "$VAL_UID" ]]; then
  echo "Validator '$WALLET_NAME/$HOTKEY_NAME' already registered on NetUID $NETUID as UID $VAL_UID (skipping register)."
else
  echo "Registering validator '$WALLET_NAME/$HOTKEY_NAME' on NetUID $NETUID..."
  $BTCLI_BIN subnet register \
    --netuid "$NETUID" \
    --wallet "$WALLET_NAME" \
    --wallet-hotkey "$HOTKEY_NAME" \
    --network "$NETWORK"
fi

# 8. Fund miner coldkey if < 2.0 TAO and register miner if not already registered on NETUID
if [[ -n "$MINER_UID" ]]; then
  echo "Miner '$MINER_WALLET_NAME/$HOTKEY_NAME' already registered on NetUID $NETUID as UID $MINER_UID (skipping transfer/register)."
else
  NEEDS_FUND="$($PYTHON_BIN -c "print('1' if float('$MINER_BAL') < 2.0 else '0')")"
  if [[ "$NEEDS_FUND" == "1" ]]; then
    echo "Transferring ${MINER_FUND_TAO} TAO from '$WALLET_NAME' to miner coldkey '$MINER_CK' (current balance: ${MINER_BAL} TAO)..."
    $BTCLI_BIN wallet transfer \
      --wallet "$WALLET_NAME" \
      --dest "$MINER_CK" \
      --amount "$MINER_FUND_TAO" \
      --network "$NETWORK" \
      --no-mev-shield
  fi
  echo "Registering miner '$MINER_WALLET_NAME/$HOTKEY_NAME' on NetUID $NETUID..."
  $BTCLI_BIN subnet register \
    --netuid "$NETUID" \
    --wallet "$MINER_WALLET_NAME" \
    --wallet-hotkey "$HOTKEY_NAME" \
    --network "$NETWORK"
fi

# 8b. Opt-in multi-neuron setup (creates & registers miner-tabular, miner-baseline, miner-liar)
if [[ "$MULTI_NEURON" == "1" ]]; then
  for extra_hk in "${MULTI_HOTKEYS[@]}"; do
    if [[ ! -f "$HOME/.bittensor/wallets/$MINER_WALLET_NAME/hotkeys/$extra_hk" ]]; then
      echo "Creating additional miner hotkey '$MINER_WALLET_NAME/$extra_hk'..."
      $BTCLI_BIN wallet new_hotkey --wallet "$MINER_WALLET_NAME" --wallet-hotkey "$extra_hk"
    else
      echo "Miner hotkey '$MINER_WALLET_NAME/$extra_hk' already exists."
    fi

    EXTRA_STATE="$($PYTHON_BIN - "$NETWORK" "$NETUID" "$MINER_WALLET_NAME" "$extra_hk" <<'PY'
import sys
import bittensor as bt

network, netuid_s, miner_name, hk_name = sys.argv[1:5]
netuid = int(netuid_s)
w = bt.Wallet(name=miner_name, hotkey=hk_name)
ck = w.coldkeypub.ss58_address
hk = w.hotkey.ss58_address
sub = bt.Subtensor(network=network)
try:
    mg = sub._call(bt.metagraph.fetch(sub._client, netuid))
    hotkeys = [n.hotkey for n in mg.neurons] if mg is not None else []
    uid = str(hotkeys.index(hk)) if hk in hotkeys else ""
    bal = sub.read("balance", coldkey_ss58=ck).tao
    print(f"UID={uid}")
    print(f"CK={ck}")
    print(f"BAL={bal:.9f}")
finally:
    sub.close()
PY
)"
    EXTRA_UID=""
    EXTRA_CK=""
    EXTRA_BAL="0"
    while IFS='=' read -r k v; do
      case "$k" in
        UID) EXTRA_UID="$v" ;;
        CK) EXTRA_CK="$v" ;;
        BAL) EXTRA_BAL="$v" ;;
      esac
    done <<< "$EXTRA_STATE"

    if [[ -n "$EXTRA_UID" ]]; then
      echo "Miner '$MINER_WALLET_NAME/$extra_hk' already registered on NetUID $NETUID as UID $EXTRA_UID (skipping register)."
    else
      NEEDS_EXTRA_FUND="$($PYTHON_BIN -c "print('1' if float('$EXTRA_BAL') < 2.0 else '0')")"
      if [[ "$NEEDS_EXTRA_FUND" == "1" ]]; then
        echo "Transferring ${MINER_FUND_TAO} TAO from '$WALLET_NAME' to '$EXTRA_CK' for '$MINER_WALLET_NAME/$extra_hk'..."
        $BTCLI_BIN wallet transfer \
          --wallet "$WALLET_NAME" \
          --dest "$EXTRA_CK" \
          --amount "$MINER_FUND_TAO" \
          --network "$NETWORK" \
          --no-mev-shield
      fi
      echo "Registering miner '$MINER_WALLET_NAME/$extra_hk' on NetUID $NETUID..."
      $BTCLI_BIN subnet register \
        --netuid "$NETUID" \
        --wallet "$MINER_WALLET_NAME" \
        --wallet-hotkey "$extra_hk" \
        --network "$NETWORK"
    fi
  done
fi

# 9. Check subnet start eligibility and optionally start emissions schedule
$BTCLI_BIN hparams check-start --netuid "$NETUID" --network "$NETWORK" || true
if [[ "$START_SUBNET" == "1" ]]; then
  if [[ "$SUBNET_STATE" == *"started"* ]]; then
    echo "Subnet $NETUID is already started (skipping hparams start)."
  else
    $BTCLI_BIN hparams start --netuid "$NETUID" --wallet "$WALLET_NAME" --network "$NETWORK"
  fi
fi

echo "Setup complete. Metagraph for NetUID $NETUID:"
$BTCLI_BIN subnet metagraph "$NETUID" --network "$NETWORK"
echo ""
echo "Next (run V2 on-chain validation + ServeAxon + SetWeights + rescore):"
echo "  NETUID=$NETUID START_MINER=1 ./scripts/testnet_run.sh --once"
if [[ "$MULTI_NEURON" == "1" ]]; then
  echo "Multi-neuron test (ports 8001 + 8091..8093):"
  echo "  NETUID=$NETUID START_MINER=1 START_MULTI_MINERS=1 ./scripts/testnet_run.sh --once"
fi
