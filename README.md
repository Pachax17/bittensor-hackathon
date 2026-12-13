# Mekke Resale Intelligence Subnet

**Track 1 — Build a Subnet (2026 Bittensor Global Hackathon)**

Mekke Resale Intelligence is a Bittensor subnet implementing **Option B (Verified Collection + Fair-Price Oracle)** for the Japanese secondhand luxury & designer fashion market (Mercari Japan). It powers [Mekke.co](https://mekke.co) and B2B market-intelligence consumers with verified listings, sell-through liquidity metrics, and fair-price estimates.

---

## Incentive Mechanism (Option B — Hardened)

Miners are evaluated in real time on two equally weighted tasks (`50%` / `50%`) guarded by deterministic **Hard Gates** (`score = 0.0` on any violation), with per-miner randomized anti-copycat challenges (`round_seed`), EMA score smoothing (`--ema-alpha`, default `0.3`), and replayable JSONL audit logs (`0 mismatches` via `subnet.rescore`):

1. **Task 1 — Verified Fresh Collection (`50%`)**:
   - Given a brand/category query, miners return normalized Mercari listings (`item_id`, `url`, `brand`, `category`, `condition`, `price_jpy`, `status`, `created_timestamp`).
   - **Random Spot-Check Sampling (`spot_check_seed`)**: Each round derives a per-miner `spot_check_seed` and samples `k` listings without replacement (`spot_check_listings`), preventing partial-catalog cheaters from hiding fabricated items past a fixed prefix.
   - **2% Price Tolerance & Network-Error Resilience**: Live Mercari checks allow `price_tolerance_ratio = 0.02` (2%) for minor currency/fee rounding. Transient network/HTTP errors (`429`, `5xx`, timeouts) set `check_error = True` and are treated as inconclusive rather than falsely zeroing honest miners, while real `404`s fail with `spot_check_not_found`.
2. **Task 2 — Instant Fair-Price Oracle (`50%`)**:
   - The validator selects a real `SOLD` Mercari listing (in `--live` mode it refuses to fall back to the mock catalog if live search returns no `SOLD` listings), strips its price/ID, and sends a **strictly masked challenge** (`brand`, `category`, `condition`, `size` only — `title=None`, `description=None`, `listed_timestamp=None`).
   - Miners predict the final sold price in JPY; Task 2 scores relative absolute error against the hidden ground-truth `actual_sold_price_jpy`.
3. **Hard Gates (`score = 0.0`)**:
   - Empty responses, invalid Mercari URLs (`^m\d{11}$`), off-topic brand mismatches (EN/JP alias-aware), future timestamps (`future_timestamp` when `created_timestamp > reference_timestamp`), and any conclusive spot-check failure (`spot_check_not_found`, `spot_check_status_mismatch`, `spot_check_price_mismatch`, validator-side `spot_check_brand_mismatch`, or freshness-inflation `spot_check_timestamp_mismatch`) immediately zero the miner's score.
4. **Bittensor v11 Networking, Auth & Chain Safety**:
   - Uses FastAPI + Pydantic v2 over HTTP with Bittensor v11 (`>=11.3.11,<12.0.0`): miners register endpoints via `bt.ServeAxon` (`--serve-axon`) and verify requests via `bittensor.http_auth` (`--require-auth`), while validators discover active UIDs/hotkeys/axons via `bt.metagraph.fetch` (`--discover-metagraph`), sign `/query` requests via `bittensor.http_auth.sign` (`--sign-requests`), and publish EMA-smoothed weights via `bt.SetWeights` (`--onchain`).
   - **On-Chain Guard**: `subnet.validator --onchain` refuses to run in offline mode (`ValueError` unless `--live` is passed) so synthetic catalog scores can never be published on-chain.

---

## Repository Layout

```text
.
├── PROPOSAL.md                # Full subnet specification
├── INDUSTRY_EXPANSION.md      # B2B monetization, TAO demand & multi-industry roadmap
├── README.md                  # Documentation, Localnet & Testnet runbooks
├── pyproject.toml             # Poetry dependencies (bittensor >=11.3.11,<12.0.0) & pytest config
├── poetry.lock                # Locked dependency graph
├── subnet/
│   ├── protocol.py            # ResaleIntelligenceSynapse, CanonicalCategory & Pydantic models
│   ├── mercari.py             # MercariClient (offline catalog + live HTTP + spot-check w/ check_error)
│   ├── miner.py               # FastAPI miner (--mode honest|weak|random|liar, http_auth, ServeAxon)
│   ├── validator.py           # Validation loop, spot-checks, EMA, metagraph discovery, SetWeights
│   ├── scoring.py             # Deterministic Option B scoring & Hard Gates
│   ├── rescore.py             # Independent JSONL audit (0 mismatches)
│   ├── gateway.py             # B2B / Mekke.co HTTP API & CORS gateway
│   └── dashboard.py           # Mekke.co-inspired interactive Resale Intelligence & Audit Console
├── scripts/
│   ├── demo.sh                # Localnet demo (offline default or --live against jp.mercari.com)
│   ├── testnet_setup.sh       # Bittensor Testnet wallets, optional subnet create, register & hparams start
│   └── testnet_run.sh         # Live on-chain validator execution (--live --discover-metagraph --sign-requests)
└── tests/
    ├── test_scoring.py        # Unit tests for Hard Gates, tolerances & Option B scoring
    ├── test_adversaries.py    # Adversary ordering & randomized spot-check catch-rate proofs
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

All **38** unit, adversary, and `ASGITransport` integration tests across `tests/test_scoring.py`, `tests/test_adversaries.py`, and `tests/test_runtime.py` (`38 passed` via `poetry run pytest -v`) run deterministically without live network access.

---

## Localnet Demo: Offline vs. Live

### 1. Offline Localnet (`./scripts/demo.sh`) — Deterministic Synthetic Benchmark

Runs against the deterministic `MOCK_CATALOG` (no external Mercari requests). **Offline scores validate scoring/gate logic only and do not represent real-world market performance.**

```bash
./scripts/demo.sh
```

### 2. Live Localnet (`./scripts/demo.sh --live`) — Real Mercari Japan (`jp.mercari.com`)

Runs the same 4 localnet miners (`honest`, `weak`, `random`, `liar` on `127.0.0.1:8001..8004`) against live `jp.mercari.com` listings and live spot-checks:

```bash
./scripts/demo.sh --live
```

Both modes:
1. Start 4 miners (`honest`, `weak`, `random`, `liar`) on `127.0.0.1:8001..8004` with an `EXIT` cleanup trap.
2. Wait for all `/health` endpoints to report `ok`.
3. Run `poetry run python -m subnet.validator --once (--offline | --live) --log-dir logs/demo`.
4. Audit the generated `validator-*.jsonl` log with `poetry run python -m subnet.rescore` and verify `0 mismatches`.

---

## B2B / Mekke.co HTTP Gateway & Dashboard

Start the gateway in offline mode (or pass `--live` and/or `--miners http://127.0.0.1:8001` to query live miners first):

```bash
poetry run python -m subnet.gateway --offline --host 127.0.0.1 --port 8080
```

Endpoints:
- `GET /` — Interactive Mekke.co-inspired Resale Intelligence & Bittensor Audit Console (`subnet/dashboard.py`).
- `GET /health` — Gateway status, live/offline mode, and configured miner URLs.
- `GET /categories` — Canonical garment categories, item conditions, and supported brands.
- `GET /audit/latest` — Deterministic `rescore.py` summary of the latest `validator-*.jsonl` log (`0 mismatches`).
- `POST /audit/run` — Execute an on-demand 4-miner validation round and return the audited round summary.
- `POST /resale/search` — Verified listings + liquidity metrics (`total_listings`, `on_sale_count`, `sold_count`, `sell_through_ratio`, `median_price_jpy`).
  ```bash
  curl -s -X POST http://127.0.0.1:8080/resale/search \
    -H "Content-Type: application/json" \
    -d '{"brand": "Comme des Garcons", "limit": 5}'
  ```
- `POST /resale/estimate` — Fair-price JPY oracle estimate with confidence & comparables (`title` is optional and auto-synthesized from `brand` + `category`).
  ```bash
  curl -s -X POST http://127.0.0.1:8080/resale/estimate \
    -H "Content-Type: application/json" \
    -d '{"brand": "Comme des Garcons", "category": "Outerwear", "condition": "good"}'
  ```

---

## Bittensor Testnet Setup & Run

`NETUID` must be explicitly provided (there is no default `NETUID=1`).

1. **Create wallets & optionally create a new Testnet subnet** (after funding `mekke-validator` from the Testnet faucet):
   ```bash
   CREATE_SUBNET=1 NETWORK=test WALLET_NAME=mekke-validator MINER_WALLET_NAME=mekke-miner ./scripts/testnet_setup.sh
   ```
2. **Register validator and miner on your assigned `NETUID`** (optionally pass `START_SUBNET=1` to run `btcli hparams start`):
   ```bash
   NETWORK=test NETUID=<your_netuid> START_SUBNET=1 WALLET_NAME=mekke-validator MINER_WALLET_NAME=mekke-miner ./scripts/testnet_setup.sh
   ```
3. **Start your live authenticated miner and publish its axon on-chain**:
   ```bash
   poetry run python -m subnet.miner \
     --mode honest --live --require-auth --serve-axon \
     --network test --netuid <your_netuid> \
     --wallet-name mekke-miner --wallet-hotkey default \
     --host 0.0.0.0 --port 8001 --external-ip <your_public_ip>
   ```
4. **Run the live on-chain validator** (`--live --discover-metagraph --sign-requests`; `MINER_URLS` defaults to empty so active UIDs/hotkeys/axons come from the metagraph):
   ```bash
   NETWORK=test NETUID=<your_netuid> WALLET_NAME=mekke-validator ./scripts/testnet_run.sh
   ```

---

## Verification Tables

### Localnet Benchmarks

> **Note:** Offline Localnet (`./scripts/demo.sh`) uses a deterministic synthetic catalog (`MOCK_CATALOG`) to prove scoring & gate invariants, whereas Live Localnet (`./scripts/demo.sh --live`) queries real `jp.mercari.com` listings.

#### Offline Localnet (`./scripts/demo.sh` — Synthetic Catalog)

| UID | Miner Mode | Port | Score | Normalized Weight | Gate Status |
| --- | --- | --- | --- | --- | --- |
| `0` | `honest` | `8001` | `0.913744` | `0.548982` | Passed |
| `1` | `weak` | `8002` | `0.75069` | `0.451018` | Passed |
| `2` | `random` | `8003` | `0.0` | `0.0` | Failed (off-topic brand mismatch) |
| `3` | `liar` | `8004` | `0.0` | `0.0` | Failed (spot-check not found / falsified) |

#### Live Localnet (`./scripts/demo.sh --live` — Real `jp.mercari.com`)

| UID | Miner Mode | Port | Score | Normalized Weight | Gate Status |
| --- | --- | --- | --- | --- | --- |
| `0` | `honest` | `8001` | `0.629339` | `0.677943` | Passed |
| `1` | `weak` | `8002` | `0.298968` | `0.322057` | Passed |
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
