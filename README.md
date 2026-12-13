# Mekke Resale Intelligence Subnet

**Track 1 — Build a Subnet (2026 Bittensor Global Hackathon)**

Mekke Resale Intelligence is a Bittensor subnet implementing **Option B (Verified Collection + Fair-Price Oracle)** for the Japanese secondhand luxury & designer fashion market (Mercari Japan). It powers [Mekke.co](https://mekke.co) and B2B market-intelligence consumers with verified listings, sell-through liquidity metrics, and fair-price estimates.

---

## Incentive Mechanism (Option B)

Miners are evaluated in real time on two equally weighted tasks (`50%` / `50%`) guarded by deterministic **Hard Gates**:

1. **Task 1 — Verified Fresh Collection (`50%`)**: Given a brand/category query, miners return normalized Mercari listings (`item_id`, `url`, `brand`, `category`, `condition`, `price_jpy`, `status`, `created_timestamp`). The validator live spot-checks a sample of URLs.
2. **Task 2 — Instant Fair-Price Oracle (`50%`)**: The validator selects a real sold Mercari listing, masks its price and direct identifier, and asks miners to predict the final sold price in JPY. Scored via relative absolute error.
3. **Hard Gates (`score = 0.0`)**: Empty responses, invalid Mercari URLs, off-topic brand mismatches, or any spot-check failure (404/not found, status mismatch, or price mismatch) immediately zero the miner's score.

---

## Repository Layout

```text
.
├── GEMINI.md                  # Engineering context & hackathon criteria
├── PROPOSAL.md                # Full subnet specification
├── README.md                  # Documentation & Localnet/Testnet tables
├── pyproject.toml             # Poetry dependencies & pytest config
├── subnet/
│   ├── protocol.py            # ResaleIntelligenceSynapse & Pydantic models
│   ├── mercari.py             # MercariClient (offline catalog + live HTTP + spot-check)
│   ├── miner.py               # FastAPI miner (--mode honest|weak|random|liar)
│   ├── validator.py           # Validation loop, spot-checks, JSONL logs, set_weights
│   ├── scoring.py             # Deterministic Option B scoring & Hard Gates
│   ├── rescore.py             # Independent JSONL audit (0 mismatches)
│   └── gateway.py             # B2B / Mekke.co HTTP API (/health, /resale/search, /resale/estimate)
├── scripts/
│   ├── demo.sh                # Localnet demo (4 miners + 1 validator + rescore)
│   ├── testnet_setup.sh       # Bittensor Testnet wallets & subnet registration
│   └── testnet_run.sh         # On-chain validator execution
└── tests/
    ├── test_scoring.py        # Unit tests for Hard Gates & Option B scoring
    ├── test_adversaries.py    # Adversary ordering proof (honest > weak > random = liar = 0)
    └── test_runtime.py        # ASGITransport integration tests (miners, validator, rescore, gateway)
```

---

## Installation (Poetry)

```bash
poetry install
```

---

## Running Tests

```bash
poetry run pytest -v
```

All 19 tests across `tests/test_scoring.py`, `tests/test_adversaries.py`, and `tests/test_runtime.py` run deterministically without live network access.

---

## Localnet Demo (4 Miners + Validator + Audit)

Run the end-to-end localnet demo:

```bash
./scripts/demo.sh
```

This script:
1. Starts 4 offline miners (`honest`, `weak`, `random`, `liar`) on `127.0.0.1:8001..8004` with an `EXIT` cleanup trap.
2. Waits for all `/health` endpoints to report `ok`.
3. Runs `poetry run python -m subnet.validator --once --offline --log-dir logs/demo`.
4. Audits the generated `validator-*.jsonl` log with `poetry run python -m subnet.rescore` and verifies `0 mismatches`.

---

## B2B / Mekke.co HTTP Gateway

Start the gateway in offline mode (or pass `--miners http://127.0.0.1:8001` to query live/local miners first):

```bash
poetry run python -m subnet.gateway --offline --host 127.0.0.1 --port 8080
```

Endpoints:
- `GET /health` — gateway status and configured miner URLs.
- `POST /resale/search` — verified listings + liquidity metrics (`total_listings`, `on_sale_count`, `sold_count`, `sell_through_ratio`, `median_price_jpy`).
  ```bash
  curl -s -X POST http://127.0.0.1:8080/resale/search \
    -H "Content-Type: application/json" \
    -d '{"brand": "Comme des Garcons", "limit": 5}'
  ```
- `POST /resale/estimate` — fair-price JPY oracle estimate with confidence & comparables.
  ```bash
  curl -s -X POST http://127.0.0.1:8080/resale/estimate \
    -H "Content-Type: application/json" \
    -d '{"title": "Comme des Garcons Homme Plus Jacket", "brand": "Comme des Garcons", "category": "Outerwear", "condition": "good"}'
  ```

---

## Bittensor Testnet Setup & Run

1. Configure wallets, check faucet balances, and register on your target `NETUID`:
   ```bash
   NETWORK=test NETUID=<your_netuid> WALLET_NAME=mekke-validator MINER_WALLET_NAME=mekke-miner ./scripts/testnet_setup.sh
   ```
2. Run the on-chain validator:
   ```bash
   NETWORK=test NETUID=<your_netuid> WALLET_NAME=mekke-validator MINER_URLS="http://127.0.0.1:8001" ./scripts/testnet_run.sh
   ```

---

## Verification Tables

### Localnet Results (Observed)

| UID | Miner Mode | Port | Score | Normalized Weight | Gate Status |
| --- | --- | --- | --- | --- | --- |
| `0` | `honest` | `8001` | `0.936198` | `0.587462` | Passed |
| `1` | `weak` | `8002` | `0.657433` | `0.412538` | Passed |
| `2` | `random` | `8003` | `0.0` | `0.0` | Failed (off-topic brand mismatch) |
| `3` | `liar` | `8004` | `0.0` | `0.0` | Failed (spot-check not found / falsified) |

### Testnet Status

| Parameter | Value |
| --- | --- |
| Network | `test` (Bittensor Testnet) |
| NetUID | `TBD` |
| Validator Wallet | `mekke-validator` (`TBD`) |
| Set-Weights Tx / Block | `TBD` |
| Audit Rescore (`mismatches`) | `0` (verified locally via `subnet.rescore`) |
