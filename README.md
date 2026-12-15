# Mekke Resale Intelligence Subnet

**Track 1 — Build a Subnet (2026 Bittensor Global Hackathon)**

> *"The first Bittensor subnet predicting what will sell on the secondhand market within 72 hours, and at what clearing price."*

Mekke Resale Intelligence powers [Mekke.co](https://mekke.co) and B2B market-intelligence consumers with **72-hour sell-through probability forecasts** (*"Sells Fast"*) and **expected clearing-price estimates** (*"Fair Price"*), benchmarked openly against an empirical `PublicBaseline` via **SHA-256 Commit-Reveal**.

---

## Core Principle: Paid to Predict, Not to Scrape

**We do not pay miners to scrape.** Centralized scripts can fetch public listings; Bittensor is used where open model competition genuinely adds value—predicting **whether an item will sell within 72 hours** and **at what clearing price** across multilingual (Japanese/English) secondhand fashion data.

### V2 Incentive Mechanism (6-Step Commit-Reveal + Beat-the-Baseline)

1. **Frozen Cohort Snapshot ($T_0$):** The validator samples a cohort of listings (`ForecastItem`), computes a canonical `snapshot_hash` (`compute_snapshot_hash`), and signs the `ForecastChallenge` with its Bittensor hotkey (`sign_challenge_snapshot`). Every miner receives the **exact same cohort**.
2. **Sealed Commit (`POST /commit`):** Each miner forecasts `(sale_prob_72h, predicted_price_jpy)` per item and returns only a salted SHA-256 commitment (`compute_commitment_hash(cohort_id, miner_hotkey, salt, forecasts)` with `sale_prob_72h` rounded to 6 decimals).
3. **Market Resolution ($T_0 + 72\text{h}$):** Ground-truth `ItemOutcome` records (`sold_within_horizon`, `clearing_price_jpy`) are collected after the 72-hour horizon (`prospective_live`), or sampled from matured historical records aged $\ge 72\text{h}$ (`neon_production` backtest / `synthetic_simulation` offline demo). Items with `resolution_error=True` are excluded without penalizing miners.
4. **Reveal & Integrity Check (`POST /reveal`):** Miners reveal `(salt, forecasts)`. Any mismatch with the committed hash immediately zeroes the miner.
5. **Beat-the-Baseline Scoring (`score_forecast_submissions`):** Each miner is scored against `PublicBaseline` (hierarchical Laplace-smoothed empirical rates $m = 5.0$ across `brand::category -> brand::* -> *::category -> *::*`):
   - **Brier Skill (65%):** Relative improvement over `PublicBaseline` Brier score on 72-hour sale outcomes.
   - **Price MAPE Skill (35%):** `PriceSkill = (MAPE_base - MAPE_miner) / max(MAPE_base, 0.05)` on sold items (the `0.05` floor, `price_mape_denominator_floor`, stops a near-perfect price baseline from blowing up the ratio).
   - **Dual Beat-the-Baseline Gate:** `CombinedSkill = 0.65 * BrierSkill + 0.35 * PriceSkill` must be `> 1e-9` **and** `BrierSkill > 1e-9` (`require_positive_brier_skill`). Otherwise the score is strictly **`0.0`** (`below_or_equal_public_baseline`). When both hold, `score = min(1.0, round(combined_skill * 2.0, 6))`.
6. **Hard Gates (`score = 0.0`):**
   - `missing_commit`, `missing_reveal`, `invalid_commitment_hash`, `incomplete_forecasts`
   - `duplicate_commitment_copy`: if two distinct `miner_hotkey`s submit identical `commitment_hash` or identical canonical forecast vectors, only the strictly earliest `committed_at` survives (ties or missing timestamps zero out all duplicates).
   - **Deterministic Audit & EMA:** Validator updates EMA weights **keyed by `miner_hotkey`**, logs `schema_version: "forecast_v2"` JSONL records, and `python -m subnet.rescore` replays every score and weight with **`0 mismatches`**.

---

## Transparency: Pre-Existing Assets vs. Hackathon Work

| Component | Origin | Scope |
| :--- | :--- | :--- |
| **Mekke.co & Neon Postgres (`listing_lifecycle`, `listing_snapshots`)** | **Pre-existing** *(prior to hackathon)* | Production Japanese secondhand fashion aggregator and historical listing lifecycle database. |
| **Brand/Category Taxonomy Normalization** | **Adapted from Mekke.co** | EN/JP brand alias resolution and Japanese title category refinement (`subnet/mercari.py`, `subnet/scoring.py`). |
| **V2 Protocol & Commit-Reveal Hashing** | **Built during hackathon** | `ForecastItem`, `ForecastChallenge`, `ForecastCommitRequest/Response`, `ForecastRevealRequest/Response`, `compute_snapshot_hash`, `compute_commitment_hash` (`subnet/protocol.py`). |
| **Public Empirical Baseline** | **Built during hackathon** | `PublicBaseline` with Laplace smoothing ($m=5.0$) and hierarchical fallback (`subnet/baseline.py`). |
| **Cohort Store & Read-Only Neon Sync** | **Built during hackathon** | SQLite `CohortStore`, Bittensor hotkey snapshot signing/verification, and strict read-only `sync_from_neon` (`subnet/cohort_store.py`, `scripts/sync_cohorts.py`). |
| **Beat-the-Baseline Scoring & Audit** | **Built during hackathon** | `score_forecast_submissions` (Brier + MAPE skill, copycat/tamper gates) and deterministic `forecast_v2` replay (`subnet/scoring.py`, `subnet/rescore.py`). |
| **Bittensor v11 Runtime, Gateway & Console** | **Built during hackathon** | FastAPI + `bittensor.http_auth` + `bt.ServeAxon` + `bt.metagraph.fetch` + `bt.SetWeights`, adversary modes (`honest`, `baseline`, `copycat`, `liar`), B2B gateway & Mekke.co dashboard (`subnet/miner.py`, `subnet/validator.py`, `subnet/gateway.py`, `subnet/dashboard.py`). |

---

## Honest Data Origin Disclosure (`data_origin`)

Every cohort, validator log, API response, and dashboard badge explicitly labels its provenance:

- **`prospective_live`**: Live $T_0$ Mercari cohort resolved prospectively after 72 hours.
- **`neon_production`**: Historical backtest cohort sampled from resolved Mekke.co Neon Postgres rows aged at least 72 hours (no right-censoring).
- **`synthetic_simulation`**: Deterministic offline fallback generated from `MOCK_CATALOG` when local SQLite history is empty. **Used solely for offline unit tests and scoring/gate demos—never misrepresented as live market performance.**

---

## Observed Neon Backtest Results (2026-12-14)

> Out-of-sample **backtest on real Mekke.co production history**, explicitly tagged `data_origin = "neon_production"`; this is **not** a prospective live round.

- **History (strict read-only Neon sync):** `84,189` resolved listings aged >= 72 h, first seen from `2026-08-04` to `2026-12-11`, across `12` brands; `48,876` sold within 72 h (**58.06%**).
- **Chronological 80/20 split:** `67,351` train rows / `16,838` unseen future holdout rows. `PublicBaseline` is fitted on the train split only (`68` buckets); `./scripts/demo.sh` samples `200`-item cohorts from the unseen holdout (`DEMO_COHORT_SIZE=200`, optional `--round-seed` / `DEMO_ROUND_SEED`).
- **`./scripts/demo.sh` (3 consecutive unseeded draws + `DEMO_ROUND_SEED=42`):** `honest = 0.120969 / 0.117279 / 0.121934` (`0.175653` with `DEMO_ROUND_SEED=42`, `beat_baseline=True`, weight `1.0`); `baseline = copycat = liar = 0.0` (`below_or_equal_public_baseline` / `duplicate_commitment_copy` / `invalid_commitment_hash`); `Audit complete: files=1 rounds=1 miner_evals=4 mismatches=0`.
- **Out-of-sample stability:** across 300 random 200-item Neon holdout cohorts, the `honest` miner beat `PublicBaseline` on **300 / 300 (100.00%)** draws (minimum score `0.049038`) with zero fixed seed required.
- **Tests:** `poetry run pytest -v` -> **66 passed**.

---

## Repository Layout

```text
.
├── PROPOSAL.md                  # Full V2 French specification aligned with the 6 jury criteria
├── INDUSTRY_EXPANSION.md        # B2B monetization, TAO demand & multi-industry roadmap
├── README.md                    # Setup, architecture, Localnet & Testnet runbooks
├── pyproject.toml               # Poetry dependencies (Python >=3.10,<3.13, bittensor >=11.3.11)
├── poetry.lock                  # Locked dependency graph
├── subnet/
│   ├── protocol.py              # V2 Forecast + Commit-Reveal Pydantic models & SHA-256 helpers
│   ├── baseline.py              # PublicBaseline (Laplace smoothing, hierarchical brand/category priors)
│   ├── cohort_store.py          # SQLite CohortStore, hotkey snapshot signing, read-only Neon sync
│   ├── scoring.py               # Brier + MAPE skill scoring & anti-cheat Hard Gates
│   ├── rescore.py               # Independent deterministic JSONL audit (V1 & forecast_v2, 0 mismatches)
│   ├── mercari.py               # Async Mercari Japan client & normalization
│   ├── miner.py                 # FastAPI miner (/commit, /reveal, /predict, /query, http_auth, ServeAxon)
│   ├── validator.py             # V2 Commit-Reveal validator loop, hotkey EMA, metagraph & SetWeights
│   ├── gateway.py               # B2B / Mekke.co HTTP API (/resale/estimate, /predict, /baseline/stats, /audit/*)
│   └── dashboard.py             # Mekke.co editorial Forecast, Baseline & Bittensor Audit Console
├── scripts/
│   ├── sync_cohorts.py          # Strict read-only Neon sync & PublicBaseline calibration CLI
│   ├── demo.sh                  # Localnet 4-miner Commit-Reveal demo & rescore verification
│   ├── testnet_setup.sh         # Bittensor Testnet wallets, subnet create & registration
│   └── testnet_run.sh           # On-chain Testnet validator execution
└── tests/
    ├── test_scoring.py          # Unit tests for scoring formulas, Commit-Reveal & Hard Gates
    ├── test_adversaries.py      # Adversary ordering proofs
    ├── test_cohort_baseline.py  # PublicBaseline, CohortStore, snapshot signatures & read-only Neon sync
    └── test_runtime.py          # ASGITransport integration tests (miners, validator, rescore, gateway)
```

---

## Installation & Baseline Calibration

```bash
poetry install
```

### Calibrate `PublicBaseline` from Neon Postgres (Strict Read-Only)

Requires `DATABASE_URL` in `.env` or environment (connection immediately sets `conn.read_only = True` and `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;` before reading `listing_lifecycle` items $\ge 72\text{h}$ old; credentials are never logged or exposed):

```bash
poetry run python scripts/sync_cohorts.py --from-neon --stats
```

Without `DATABASE_URL`, inspect local SQLite stats or generate cold-start priors (`data/public_baseline.json`):

```bash
poetry run python scripts/sync_cohorts.py --stats
```

---

## Running Tests

```bash
poetry run pytest -v
```

**69 passed** at the time of writing. All unit, adversary, cohort/baseline, and `ASGITransport` integration tests (including V2 commit-reveal, hotkey-EMA `forecast_v2` rescore, Testnet `ServeAxon`/metagraph NAT override, and gateway tests) run hermetically on temporary SQLite databases, without live network access or external database connections.

---

## Localnet Demo

Run the 4-miner Commit-Reveal demonstration (`honest`, `baseline`, `copycat`, `liar`) and verify deterministic audit replay (`0 mismatches`):

```bash
./scripts/demo.sh
```

Audit any validator JSONL log independently:

```bash
poetry run python -m subnet.rescore logs/demo/validator-*.jsonl
```

---

## B2B / Mekke.co HTTP Gateway & Dashboard

Start the gateway (offline deterministic mode by default, or pass `--live` and/or `--miners http://127.0.0.1:8001`):

```bash
poetry run python -m subnet.gateway --offline --host 127.0.0.1 --port 8080
```

Endpoints:
- `GET /` — Interactive Mekke.co Forecast, Baseline & Bittensor Audit Console (`subnet/dashboard.py`).
- `GET /health` — Gateway status, live/offline mode, configured miners, and loaded `data_origin`.
- `GET /categories` — Canonical garment categories, item conditions, and supported brands.
- `GET /baseline/stats` — `PublicBaseline` summary + `CohortStore` lifecycle counts (Neon historical vs. synthetic items, top brand 72h sell-through rates & median prices — zero secrets).
- `POST /resale/estimate` & `POST /resale/predict` — Returns `fair_price_jpy` (and `predicted_price_jpy`), `sale_prob_72h`, `sells_fast` (`sale_prob_72h >= 0.45`), `baseline_sale_prob_72h`, `baseline_price_jpy`, `data_origin`, and comparables.
  ```bash
  curl -s -X POST http://127.0.0.1:8080/resale/predict \
    -H "Content-Type: application/json" \
    -d '{"brand": "Comme des Garcons", "category": "Outerwear", "condition": "good"}'
  ```
- `POST /resale/search` — Normalized Mercari listings + liquidity metrics (`total_listings`, `on_sale_count`, `sold_count`, `sell_through_ratio`, `median_price_jpy`).
- `GET /audit/latest` — Deterministic `rescore.py` summary of the latest `validator-*.jsonl` log (`schema_version: "forecast_v2"` or V1, `0 mismatches`).
- `POST /audit/run` — Execute an on-demand 4-miner V2 Commit-Reveal validation round (`honest`, `baseline`, `copycat`, `liar`) and return the audited round summary.

---

## Bittensor Testnet Setup & Run (`NetUID = 722`)

`NETUID` must be explicitly provided (no default `NETUID=1`). Subnet **`NetUID = 722`** is registered on Bittensor Testnet (`test`) at block `8661469`.

1. **Register miner (`mekke-miner`) and inspect metagraph on `NetUID 722`** (`mekke-validator` is already registered as creator `UID 0`):
   ```bash
   NETUID=722 ./scripts/testnet_setup.sh
   ```
   *(Automatically transfers `MINER_FUND_TAO=5` TAO if `mekke-miner` has `< 2.0 TAO` free, registers `mekke-miner`, checks start eligibility, and optionally starts emissions with `START_SUBNET=1`.)*
2. **Run a full V2 on-chain Testnet validation round in one command** (`ServeAxon` + `require-auth` + `--discover-metagraph` + `--sign-requests` + `SetWeights` + `rescore.py`):
   ```bash
   NETUID=722 START_MINER=1 ./scripts/testnet_run.sh --once
   ```
   *(Or run the live authenticated miner and validator in separate terminals: `poetry run python -m subnet.miner --mode honest --live --require-auth --serve-axon --network test --netuid 722 --wallet-name mekke-miner --wallet-hotkey default --host 127.0.0.1 --port 8001` then `NETUID=722 MINER_URLS="http://127.0.0.1:8001" ./scripts/testnet_run.sh --once`.)*

> **Assumed Limits:** (1) If validator cohorts are served from a shared snapshot feed, snapshots carry `snapshot_hash` + `validator_signature` and this centralization is explicitly disclosed; (2) market-manipulation via self-buying is mitigated by randomizing large multi-brand cohorts; (3) full Mercari Japan Terms of Service and direct reseller data partnerships are under active review—until live partner feeds are active, backtest/offline demonstrations clearly report `neon_production` or `synthetic_simulation`.

---

## Testnet Status

| Parameter | Value |
| --- | --- |
| Network | `test` (Bittensor Testnet) |
| NetUID | `722` (registered at block `8661469`; activated via `hparams start` extrinsic `8662540-0006`, block `0x7ec0a7223672f50af76d4d8519aabd02740e3595d99f9ef8b979315e21c251a0`; `commit_reveal_weights_enabled=True`, `min_allowed_weights=1`) |
| Validator Coldkey / UID 0 Hotkey | `mekke-validator` (`5HbABCy4JokQaCaGwVGaMNfBMviJkpY2gvaRJw5nWughC8AZ` / `5FhQAUu9hVdf1U8ZyC4S8kYJzWtBvwwBJMwueadhcyPAHyFj`) |
| Miner Coldkey / UID 1 Hotkey | `mekke-miner` (`5F1Ad9LAQrtUx4qcyMvbM7QEcLZTr1Rs1ajJ2nKdLNjZLNnp` / `5CMZXvP9UJKKLP6VqvKzyh5jk42bSmEL58rdVnRnnyy9dYQT`, `ServeAxon` extrinsic `8662559-0007`) |
| V2 On-Chain Round (`SetWeights` Tx / Block) | Extrinsic `8662562-0008` (`TimelockedWeightsCommitted`, `reveal_round=34831910`), block `0x84bdaf5c8a32daa73369e0513426cb131c440001efaa58f1b1b342127519bc39` (`UID 1` score `0.151894`, `beat_baseline=True`, weight `1.0`) |
| Audit Rescore (`mismatches`) | `0` (`Audit complete: files=1 rounds=1 miner_evals=1 mismatches=0` on Testnet log `logs/testnet/validator-20261215T003507Z.jsonl`) |
