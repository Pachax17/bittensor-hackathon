# Mekke Resale Intelligence Subnet (V2.1)

**Track 1 — Build a Subnet (2026 Bittensor Global Hackathon)**

> *"The first Bittensor subnet predicting what will sell on the secondhand market within 72 hours, and at what clearing price."*

Mekke Resale Intelligence powers [Mekke.co](https://mekke.co) and B2B market-intelligence consumers with **72-hour sell-through probability forecasts** (*"Sells Fast"*) and **implied fair-price / clearing-price estimates** (*"Fair Price"*), benchmarked openly against an empirical `PublicBaseline` via **SHA-256 Commit-Reveal** on **Bittensor Testnet `NetUID 722`**.

---

## Jury Rubric Quick-Navigation Table

| Jury Criterion | Weight | Mechanism & Implementation | Verifiable Proof / Command |
| :--- | :---: | :--- | :--- |
| **1. Incentive Mechanism Design** | **30%** | V2.1 Commit-Reveal on signed $T_0$ cohorts, `ForecastScoringConfig.production_v2()` (squared margin `skill_scale=6.25`, `score_exponent=2.0`), venue-aware `PricingMode`, Gate 2c `near_duplicate_copy` ($\text{L1} \le 0.005$), signed `outcome_snapshot_hash`, deterministic replay ([`subnet/scoring.py`](subnet/scoring.py), [`subnet/protocol.py`](subnet/protocol.py), [`subnet/rescore.py`](subnet/rescore.py)) | `./scripts/demo.sh` (`honest=0.36032 > tabular=0.138413 > 0.0 == baseline == jitter_copycat == liar`, `mismatches=0`) |
| **2. Technical Execution** | **25%** | Python 3.12 / Poetry, Bittensor SDK v11 (`http_auth`, `ServeAxon`, `bt.metagraph.fetch`, `SetWeights`), `NetUID 722`, SQLite `CohortStore`, strict READ-ONLY Neon sync, `--sample-miners-k`, systemd units ([`subnet/validator.py`](subnet/validator.py), [`subnet/miner.py`](subnet/miner.py), [`deploy/`](deploy/)) | `poetry run pytest -v` (**82 passed**); `poetry run python -m subnet.rescore logs/testnet/validator-20261215T003507Z.jsonl` (`0 mismatches`, `SetWeights` `8662562-0008`) |
| **3. Market Relevance & Commercial Potential** | **15%** | Actionable 72h liquidity (*"Part vite"*) & fair-price (*"Prix juste"*) signals, 84,189-item Neon brand explorer (`limit` up to 500), live `NetUID 722` audit & status console ([`subnet/gateway.py`](subnet/gateway.py), [`subnet/dashboard.py`](subnet/dashboard.py)) | `POST /resale/predict`, `POST /resale/search`, `GET /baseline/stats`, `GET /network/status` |
| **4. Suitability for Bittensor** | **10%** | Open competition of heterogeneous multilingual NLP + tabular models beating `PublicBaseline`, 30-second external miner onboarding via anonymized [`data/public_feature_priors.json`](data/public_feature_priors.json), inter-validator rank consensus ([`examples/quickstart_miner.py`](examples/quickstart_miner.py), [`scripts/validator_agreement.py`](scripts/validator_agreement.py)) | `poetry run python examples/quickstart_miner.py --self-test` (`[self-test] OK`); `poetry run python -m scripts.validator_agreement` (`Spearman rho=1.000000`) |
| **5. Scalability & Economic Sustainability** | **10%** | Venue-agnostic `ForecastChallenge` / `ItemOutcome` (`fixed_price`, `offer_negotiated`, `auction`), `$O(K)$` deterministic miner polling (`--sample-miners-k`), B2B SaaS + API monetization ([`INDUSTRY_EXPANSION.md`](INDUSTRY_EXPANSION.md)) | Multi-vertical schema + honest Data Rights & eTAO emission caveats below |
| **6. Go-to-Market Strategy** | **10%** | **Mekke.co** as Day-1 consumer (`gateway.py` + `dashboard.py`), followed by luxury brands, resellers & financial analysts ([`PROPOSAL.md`](PROPOSAL.md)) | Live `GET /` console + `POST /resale/predict` + `POST /audit/run` |

---

## Core Principle: Paid to Predict, Not to Scrape

**We do not pay miners to scrape.** Centralized scripts can fetch public listings; Bittensor is used where open model competition genuinely adds value—predicting **whether an item will sell within 72 hours** and **at what clearing price** across multilingual (Japanese/English) secondhand fashion data.

### V2.1 Incentive Mechanism (6-Step Commit-Reveal + Venue-Aware Beat-the-Baseline)

1. **Frozen Cohort Snapshot ($T_0$):** The validator samples a cohort of listings (`ForecastItem`), computes a canonical `snapshot_hash` (`compute_snapshot_hash`), and signs the `ForecastChallenge` with its Bittensor hotkey (`sign_challenge_snapshot`). Every evaluated miner receives the **exact same cohort** (with optional deterministic `$O(K)$` miner subsampling via `--sample-miners-k`).
2. **Sealed Commit (`POST /commit`):** Each miner forecasts `(sale_prob_72h, predicted_price_jpy)` per item and returns only a salted SHA-256 commitment (`compute_commitment_hash(cohort_id, miner_hotkey, salt, forecasts)` with `sale_prob_72h` rounded to 6 decimals).
3. **Signed Market Resolution ($T_0 + 72\text{h}$):** Ground-truth `ItemOutcome` records (`sold_within_horizon`, `clearing_price_jpy`) are collected after the 72-hour horizon (`prospective_live`), or sampled from matured historical records aged $\ge 72\text{h}$ (`neon_production` backtest / `synthetic_simulation` offline demo). Validators compute and sign `outcome_snapshot_hash` (`compute_outcome_snapshot_hash`, `sign_outcome_snapshot`). Items with `resolution_error=True` are excluded without penalizing miners.
4. **Reveal & Integrity Check (`POST /reveal`):** Miners reveal `(salt, forecasts)`. Any mismatch with the committed hash immediately zeroes the miner.
5. **Venue-Aware Beat-the-Baseline Scoring (`ForecastScoringConfig.production_v2()`):** Each miner is scored against `PublicBaseline` (hierarchical Laplace-smoothed empirical rates $m = 5.0$ across `brand::category -> brand::* -> *::category -> *::*`):
   - **Fixed-Price Venues (`PricingMode.FIXED_PRICE`, Mercari Japan):** ~90.4% of 72h Mercari sales clear at the initial `listed_price_jpy`, making clearing-price deltas near-degenerate. With `fixed_price_brier_only=True`, fixed-price cohorts score **100% on `BrierSkill`** (`CombinedSkill = BrierSkill`), while the gateway derives Mekke.co's **« Prix juste (¥) »** from the item's clearing elasticity curve.
   - **Offer-Negotiated & Auction Venues (`PricingMode.OFFER_NEGOTIATED`, `PricingMode.AUCTION`, e.g., Yahoo! Auctions / Grailed / Vinted):** Combines **Brier Skill (65%)** + **Price MAPE Skill (35%)**, where `PriceSkill = (MAPE_base - MAPE_miner) / max(MAPE_base, 0.05)` (`price_mape_denominator_floor=0.05`).
   - **Dual Beat-the-Baseline Gate & Squared Margin Separation:** Both `CombinedSkill > 1e-9` **and** `BrierSkill > 1e-9` must hold; otherwise the score is strictly **`0.0`** (`below_or_equal_public_baseline`). Passing miners are scored via a convex squared margin:
     $$\text{score} = \min\!\left(1.0,\; \text{round}\big((\text{CombinedSkill} \times 6.25)^{2.0},\; 6\big)\right)$$
     (`skill_scale=6.25`, `score_exponent=2.0`), rewarding genuine signal differentiation (`honest` NLP+Tabular vs `tabular` public-priors-only).
6. **Hard Gates (`score = 0.0`) & Inter-Validator Agreement:**
   - `missing_commit`, `missing_reveal`, `invalid_commitment_hash`, `incomplete_forecasts`
   - `duplicate_commitment_copy`: identical `commitment_hash` or identical canonical forecast vectors across distinct `miner_hotkey`s (earliest `committed_at` survives; ties or missing timestamps zero all).
   - `near_duplicate_copy` (**Gate 2c**): catches jittered copycats whose mean $\text{L1}$ distance over `sale_prob_72h` against an earlier eligible miner is $\le 0.005$ (`near_duplicate_l1_threshold=0.005`).
   - **Deterministic Audit & EMA:** Validator updates EMA weights **keyed by `miner_hotkey`**, logs `schema_version: "forecast_v2"` JSONL records (including `outcome_snapshot_hash` and signature), and `python -m subnet.rescore` replays every score and weight with **`0 mismatches`**. Independent validators evaluating a shared cohort achieve **`Spearman rho = 1.000000`** ($\ge 0.99$ threshold).

---

## 5-Miner V2.1 Competition & 30-Second External Miner Onboarding

The localnet benchmark and dashboard pit **5 distinct miner architectures** on 200-item cohorts:

| Mode | Strategy | Expected V2.1 Outcome |
| :--- | :--- | :--- |
| **`honest`** | Multilingual Japanese/English title-token log-odds (`HonestTrainCalibrator` trained strictly on 80% Neon train split) + tabular condition/price-tier/velocity signals | **Top rank (`score > tabular > 0`)**, `beat_baseline=True` |
| **`tabular`** | Competitor baseline using only anonymized numeric priors (`data/public_feature_priors.json`, no private DB or title NLP) | **2nd place (`score > 0`)**, `beat_baseline=True` |
| **`baseline`** | Echoes `PublicBaseline` verbatim | **`0.0`** (`below_or_equal_public_baseline`) |
| **`jitter_copycat`** | Copies `honest` `/predict` outputs and injects small probability jitter | **`0.0`** (`near_duplicate_copy`, Gate 2c) |
| **`liar`** | Alters revealed predictions after `/commit` | **`0.0`** (`invalid_commitment_hash`) |

### 30-Second External Miner Kit (`examples/quickstart_miner.py`)

External contributors do **not** need `DATABASE_URL` or `data/cohorts.db`. The tracked, anonymized [`data/public_feature_priors.json`](data/public_feature_priors.json) gives any developer a working `/commit` + `/reveal` miner immediately:

```bash
# Verify protocol compliance & priors loading in-process
poetry run python examples/quickstart_miner.py --self-test
# -> [self-test] OK

# Run as an external HTTP miner
poetry run python examples/quickstart_miner.py --host 127.0.0.1 --port 8099
```

---

## Transparency: Pre-Existing Assets vs. Hackathon Work

| Component | Origin | Scope |
| :--- | :--- | :--- |
| **Mekke.co & Neon Postgres (`listing_lifecycle`, `listing_snapshots`)** | **Pre-existing** *(prior to hackathon)* | Production Japanese secondhand fashion aggregator and historical listing lifecycle database. |
| **Brand/Category Taxonomy Normalization** | **Adapted from Mekke.co** | EN/JP brand alias resolution and Japanese title category refinement (`subnet/mercari.py`, `subnet/scoring.py`). |
| **V2/V2.1 Protocol & Commit-Reveal Hashing** | **Built during hackathon** | `ForecastItem`, `ForecastChallenge`, `PricingMode`, `compute_snapshot_hash`, `compute_commitment_hash`, `compute_outcome_snapshot_hash` (`subnet/protocol.py`). |
| **Public Empirical Baseline & Anonymized Priors** | **Built during hackathon** | `PublicBaseline` with Laplace smoothing ($m=5.0$) + hierarchical fallback (`subnet/baseline.py`) and privacy-preserving `data/public_feature_priors.json`. |
| **Cohort Store & Read-Only Neon Sync** | **Built during hackathon** | SQLite `CohortStore`, Bittensor hotkey snapshot & outcome signing/verification, chronological 80/20 split, and strict read-only `sync_from_neon` (`subnet/cohort_store.py`, `scripts/sync_cohorts.py`). |
| **V2.1 Scoring, Gate 2c & Audit** | **Built during hackathon** | `ForecastScoringConfig.production_v2()`, `score_forecast_submissions` (squared margin, `PricingMode`, `near_duplicate_copy`), `validator_agreement.py`, and deterministic `forecast_v2` replay (`subnet/scoring.py`, `subnet/rescore.py`). |
| **Bittensor v11 Runtime, Gateway & Console** | **Built during hackathon** | FastAPI + `bittensor.http_auth` + `bt.ServeAxon` + `bt.metagraph.fetch` + `bt.SetWeights`, 5-miner benchmark + quickstart kit, systemd services, B2B gateway & Mekke.co dashboard (`subnet/miner.py`, `subnet/validator.py`, `subnet/gateway.py`, `subnet/dashboard.py`). |

---

## Honest Data Origin Disclosure (`data_origin`)

Every cohort, validator log, API response, and dashboard badge explicitly labels its provenance:

- **`prospective_live`**: Live $T_0$ Mercari cohort resolved prospectively after 72 hours.
- **`neon_production`**: Historical backtest cohort sampled from resolved Mekke.co Neon Postgres rows aged at least 72 hours (no right-censoring).
- **`synthetic_simulation`**: Deterministic offline fallback generated from `MOCK_CATALOG` when local SQLite history is empty. **Used solely for offline unit tests and scoring/gate demos—never misrepresented as live market performance.**

---

## Observed Neon Backtest & V2.1 Verification Results (2026-12-15)

> Out-of-sample **backtest on real Mekke.co production history**, explicitly tagged `data_origin = "neon_production"`; this is **not** a prospective live round.

- **History (strict read-only Neon sync):** `84,189` resolved listings aged $\ge 72\text{ h}$, first seen from `2026-08-04` to `2026-12-11`, across `12` brands; `48,876` sold within 72 h (**58.06%**).
- **Chronological 80/20 split:** `67,351` train rows / `16,838` unseen future holdout rows. `PublicBaseline` (`68` buckets) and `HonestTrainCalibrator` are fitted strictly on the train split; `./scripts/demo.sh` samples `200`-item cohorts from the unseen holdout.
- **`./scripts/demo.sh` (V2.1 5-miner benchmark, 200 Neon holdout items):**
  - `honest` (`miner-honest-8001`): `score = 0.36032`, `weight = 0.722471`, `beat_baseline = True`
  - `tabular` (`miner-tabular-8002`): `score = 0.138413`, `weight = 0.277529`, `beat_baseline = True`
  - `baseline` (`miner-baseline-8003`): `score = 0.0`, `reason = below_or_equal_public_baseline`
  - `jitter_copycat` (`miner-jitter_copycat-8004`): `score = 0.0`, `reason = near_duplicate_copy`
  - `liar` (`miner-liar-8005`): `score = 0.0`, `reason = invalid_commitment_hash`
  - **Inter-validator agreement:** `Spearman rho = 1.000000` (`rescore_mismatches=(0, 0)`), `Audit complete: files=1 rounds=1 miner_evals=5 mismatches=0`.
- **Standalone inter-validator agreement (`poetry run python -m scripts.validator_agreement`):** `cohort=backtest-0-42`, `origin=neon_production`, `scores_a = scores_b = [0.527328, 0.199039, 0.0, 0.0, 0.0]`, **`Spearman rho = 1.000000`**, `rescore_mismatches = (0, 0)`.
- **Quickstart external miner self-test (`poetry run python examples/quickstart_miner.py --self-test`):** `[self-test] OK`.
- **Tests (`poetry run pytest -v`):** **82 passed** (`test_scoring`: 41, `test_runtime`: 21, `test_cohort_baseline`: 12, `test_adversaries`: 8).

---

## Repository Layout

```text
.
├── PROPOSAL.md                      # Full V2.1 French specification aligned with the 6 jury criteria
├── INDUSTRY_EXPANSION.md            # B2B monetization, TAO demand & multi-industry roadmap
├── LICENSE                          # MIT License
├── README.md                        # Setup, architecture, Localnet & Testnet runbooks
├── pyproject.toml                   # Poetry dependencies (Python >=3.10,<3.13, bittensor >=11.3.11)
├── poetry.lock                      # Locked dependency graph
├── data/
│   └── public_feature_priors.json   # Tracked anonymized numeric priors for external quickstart miners
├── deploy/
│   ├── mekke-miner.service          # Systemd unit for live NetUID 722 miner
│   └── mekke-validator.service      # Systemd unit for live NetUID 722 validator
├── examples/
│   └── quickstart_miner.py          # 30-second external miner kit (--self-test + HTTP server)
├── subnet/
│   ├── protocol.py                  # V2/V2.1 Forecast + Commit-Reveal Pydantic models & SHA-256 helpers
│   ├── baseline.py                  # PublicBaseline (Laplace smoothing, hierarchical brand/category priors)
│   ├── cohort_store.py              # SQLite CohortStore, hotkey snapshot/outcome signing, read-only Neon sync
│   ├── scoring.py                   # V2.1 venue-aware squared-margin scoring & Gate 2c anti-cheat
│   ├── rescore.py                   # Independent deterministic JSONL audit (V1 & forecast_v2, 0 mismatches)
│   ├── mercari.py                   # Async Mercari Japan client & normalization
│   ├── miner.py                     # FastAPI miner (honest, tabular, baseline, jitter_copycat, liar, ServeAxon)
│   ├── validator.py                 # V2.1 Commit-Reveal validator, --sample-miners-k, hotkey EMA & SetWeights
│   ├── gateway.py                   # B2B / Mekke.co HTTP API (/resale/*, /baseline/stats, /audit/*, /network/status)
│   └── dashboard.py                 # Mekke.co editorial Forecast, Baseline & NetUID 722 Audit Console
├── scripts/
│   ├── sync_cohorts.py              # Strict read-only Neon sync & PublicBaseline calibration CLI
│   ├── validator_agreement.py       # Independent dual-validator Spearman rho (>= 0.99) verifier
│   ├── demo.sh                      # Localnet 5-miner V2.1 Commit-Reveal demo, agreement & rescore check
│   ├── testnet_setup.sh             # Bittensor Testnet wallets, subnet create & MULTI_NEURON=1 setup
│   └── testnet_run.sh               # On-chain Testnet validator execution (single or START_MULTI_MINERS=1)
└── tests/
    ├── test_scoring.py              # 41 unit tests for scoring formulas, V2.1 gates & Commit-Reveal
    ├── test_adversaries.py          # 8 adversary & quickstart ordering proofs
    ├── test_cohort_baseline.py      # 12 PublicBaseline, CohortStore, signatures & read-only Neon sync tests
    └── test_runtime.py              # 21 ASGITransport integration tests (prospective lifecycle, agreement, gateway)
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

## Running Tests & Verification

```bash
poetry run pytest -v
poetry run python examples/quickstart_miner.py --self-test
poetry run python -m scripts.validator_agreement
./scripts/demo.sh
```

**82 passed** (`test_scoring`: 41, `test_runtime`: 21, `test_cohort_baseline`: 12, `test_adversaries`: 8). All unit, adversary, cohort/baseline, prospective lifecycle, agreement, and `ASGITransport` integration tests run hermetically on temporary SQLite databases, without live network access or external database connections.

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
- `GET /` — Interactive Mekke.co Forecast, Baseline & NetUID 722 Audit Console (`subnet/dashboard.py`).
- `GET /health` — Gateway status, live/offline mode, configured miners, and loaded `data_origin`.
- `GET /categories` — Canonical garment categories, item conditions, and supported brands.
- `GET /baseline/stats` — `PublicBaseline` summary + `CohortStore` lifecycle counts (84,189 Neon historical vs. synthetic items, top brand 72h sell-through rates & median prices — zero secrets).
- `GET /network/status` — Sanitized Testnet `NetUID 722` registration summary, `corpus` 80/20 split counts, `latest_testnet_round`, and `latest_demo_round` (`0 mismatches` verified via `rescore`).
- `POST /resale/estimate` & `POST /resale/predict` — Returns `fair_price_jpy` (and `predicted_price_jpy`), `sale_prob_72h`, `sells_fast` (`sale_prob_72h >= 0.45`), `baseline_sale_prob_72h`, `baseline_price_jpy`, `data_origin`, and comparables.
  ```bash
  curl -s -X POST http://127.0.0.1:8080/resale/predict \
    -H "Content-Type: application/json" \
    -d '{"brand": "Comme des Garcons", "category": "Outerwear", "condition": "good"}'
  ```
- `POST /resale/search` — Queries live miners/Mercari or the `84,189`-row Neon `CohortStore` SQLite corpus (`limit` default `50`, up to `500`), returning listings + corpus-wide liquidity metrics (`total_listings`, `on_sale_count`, `sold_count`, `sell_through_ratio`, `median_price_jpy`).
- `GET /audit/latest` — Deterministic `rescore.py` summary of the latest `validator-*.jsonl` log (`schema_version: "forecast_v2"` or V1, `0 mismatches`).
- `POST /audit/run` — Execute an on-demand 5-miner 200-item V2.1 Commit-Reveal validation round (`honest`, `tabular`, `baseline`, `jitter_copycat`, `liar`) and return the audited round summary.

---

## Bittensor Testnet Operations & Production Deployment (`NetUID = 722`)

`NETUID` must be explicitly provided (no default `NETUID=1`). Subnet **`NetUID = 722`** is registered on Bittensor Testnet (`test`) at block `8661469`.

1. **Register miner (`mekke-miner`) or multi-neuron Testnet pool (`MULTI_NEURON=1`)**:
   ```bash
   NETUID=722 ./scripts/testnet_setup.sh
   # Optional: also create & register miner-tabular, miner-baseline, miner-liar hotkeys:
   NETUID=722 MULTI_NEURON=1 ./scripts/testnet_setup.sh
   ```
2. **Run a full V2.1 on-chain Testnet validation round** (`ServeAxon` + `require-auth` + `--discover-metagraph` + `--sign-requests` + `SetWeights` + `rescore.py`):
   ```bash
   NETUID=722 START_MINER=1 ./scripts/testnet_run.sh --once
   # Optional multi-miner Testnet round (honest + tabular + baseline + liar):
   NETUID=722 START_MINER=1 START_MULTI_MINERS=1 ./scripts/testnet_run.sh --once
   ```
   Optional `--sample-miners-k K` deterministically subsamples $K$ miners per `cohort_id` for $O(K)$ scaling.
3. **Production systemd services:** Ready-to-deploy unit files are provided in [`deploy/mekke-miner.service`](deploy/mekke-miner.service) and [`deploy/mekke-validator.service`](deploy/mekke-validator.service).

> **Data Rights, Mercari ToS & eTAO Emission Economics Caveats:**
> 1. **Snapshot Centralization:** If validator cohorts are served from a shared snapshot feed, snapshots carry `snapshot_hash` + `validator_signature` and `outcome_snapshot_hash` + `outcome_validator_signature`, and this centralization is explicitly disclosed.
> 2. **Self-Buying Manipulation:** Mitigated by sampling randomized 200-item multi-brand cohorts so self-buying costs exceed marginal emission rewards.
> 3. **Data Rights & Mercari ToS:** Mercari US Terms of Service prohibit automated scraping; the legal scope of Mercari Japan Terms of Service and direct reseller/marketplace data partnerships are under active review. Until direct partner feeds are contracted, backtest and offline demonstrations explicitly label `neon_production` or `synthetic_simulation` provenance.
> 4. **eTAO / dTAO Emission Economics:** Under Bittensor Dynamic TAO (eTAO / dTAO), subnet emissions are not fixed guaranteed payouts—they depend on root/alpha staking inflows, pool liquidity, validator weight consensus, and TAO market price. External B2B API revenue via `gateway.py` is designed to complement, not assume, token emissions.

---

## Testnet Status

| Parameter | Value |
| --- | --- |
| Network | `test` (Bittensor Testnet) |
| NetUID | `722` (registered at block `8661469`; activated via `hparams start` extrinsic `8662540-0006`, block `0x7ec0a7223672f50af76d4d8519aabd02740e3595d99f9ef8b979315e21c251a0`; `commit_reveal_weights_enabled=True`, `min_allowed_weights=1`) |
| Validator Coldkey / UID 0 Hotkey | `mekke-validator` (`5HbABCy4JokQaCaGwVGaMNfBMviJkpY2gvaRJw5nWughC8AZ` / `5FhQAUu9hVdf1U8ZyC4S8kYJzWtBvwwBJMwueadhcyPAHyFj`) |
| Miner Coldkey / Registered UIDs (1–4) | `mekke-miner` (`5F1Ad9LAQrtUx4qcyMvbM7QEcLZTr1Rs1ajJ2nKdLNjZLNnp`):<br>• `UID 1` `default` (`honest`, `:8001`): `5CMZXvP9UJKKLP6VqvKzyh5jk42bSmEL58rdVnRnnyy9dYQT` (`ServeAxon` `8669276-0006`)<br>• `UID 2` `miner-tabular` (`tabular`, `:8091`): `5E7VX12pbnNFzfFgsNaqSHRWyh2mus49TbCRWcAPjcegTBsE` (reg `8669250-0007`, `ServeAxon` `8669279-0006`)<br>• `UID 3` `miner-baseline` (`baseline`, `:8092`): `5FNnwaCosPCGM2q4FJm2hgCecvWcntWSupEcf5G7HwpPUUUT` (reg `8669258-0007`, `ServeAxon` `8669282-0006`)<br>• `UID 4` `miner-liar` (`liar`, `:8093`): `5D5NJ89qcBSVkPSjAJaPv6ansTFhnd58uzBMNeaRUU19UmBE` (reg `8669262-0008`, `ServeAxon` `8669285-0006`) |
| Verified 4-Miner V2.1 On-Chain `SetWeights` (2026-12-15) | Extrinsic `8669288-0006` (`TimelockedWeightsCommitted`, `reveal_round=34857849`), block `0x8f746fa5a0b28f037e3a4da9207eba5d3514cdddfe694fec011cd4be200d67be` (`cohort=backtest-0-1797375678039413919`, `origin=neon_production`; `UID 1..4` scores `[0.166346, 0.05102, 0.0, 0.0]`, weights `[0.765281, 0.234719, 0.0, 0.0]` (`honest > tabular > baseline == liar == 0.0`); `logs/testnet/validator-20261215T230117Z.jsonl`) |
| Prior Single-Miner `SetWeights` Proofs | `8669098-0006` (`logs/testnet/validator-20261215T222311Z.jsonl`, `UID 1` score `0.457124`, weight `1.0`) and `8662562-0008` (`logs/testnet/validator-20261215T003507Z.jsonl`, `UID 1` score `0.151894`, weight `1.0`) |
| Audit Rescore (`mismatches`) | `0` (`Audit complete: files=1 rounds=1 miner_evals=4 mismatches=0` on `logs/testnet/validator-20261215T230117Z.jsonl`; `0 mismatches` on prior logs too) |
