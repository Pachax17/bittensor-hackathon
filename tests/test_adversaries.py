"""Adversarial miner proof tests: honest > weak > random == liar == 0.0."""

from __future__ import annotations

import asyncio
import random

from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MercariClient,
    SpotCheckResult,
    build_mercari_url,
    to_masked_sold_listing,
)
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MercariListing,
    ResaleIntelligenceSynapse,
)
from subnet.scoring import score_response
from subnet.validator import spot_check_listings


async def _build_spot_checks(
    client: MercariClient,
    listings: list[MercariListing],
) -> dict[str, SpotCheckResult]:
    checks: dict[str, SpotCheckResult] = {}
    for item in listings:
        checks[item.item_id] = await client.spot_check_url(item.url)
    return checks


def _run_adversary_suite() -> tuple[float, float, float, float, float]:
    async def _simulate() -> tuple[float, float, float, float, float]:
        client = MercariClient(offline_mode=True)
        query_brand = "Comme des Garcons"
        max_results = 4

        sold_items = client.get_mock_sold_listings(brand=query_brand)
        target_sold = sold_items[0]
        masked_sold = to_masked_sold_listing(target_sold)
        actual_sold_price = target_sold.price_jpy

        base_request = dict(
            query_brand=query_brand,
            max_results=max_results,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked_sold,
        )

        # 1. Honest miner: live/mock search + coherent price estimation
        honest_listings = await client.search(brand=query_brand, limit=max_results)
        honest_avg_price = round(
            sum(item.price_jpy for item in honest_listings) / len(honest_listings)
        )
        # Coherent estimate within ~10% of actual sold price
        honest_pred = round(0.9 * actual_sold_price + 0.1 * honest_avg_price)
        honest_synapse = ResaleIntelligenceSynapse(
            **base_request,
            listings=honest_listings,
            predicted_price_jpy=honest_pred,
        )
        honest_checks = await _build_spot_checks(client, honest_listings)
        honest_result = score_response(
            honest_synapse,
            spot_checks=honest_checks,
            actual_sold_price_jpy=actual_sold_price,
        )
        assert honest_result.passed_gates is True

        # 2. Weak miner: partial (1) stale cached listing + mediocre price estimate
        stale_listing = honest_listings[-1].model_copy(
            update={"created_timestamp": MOCK_ANCHOR_TIMESTAMP - 21 * 24 * 3600}
        )
        weak_synapse = ResaleIntelligenceSynapse(
            **base_request,
            listings=[stale_listing],
            predicted_price_jpy=round(actual_sold_price * 1.65),
        )
        weak_checks = await _build_spot_checks(client, [stale_listing])
        weak_result = score_response(
            weak_synapse,
            spot_checks=weak_checks,
            actual_sold_price_jpy=actual_sold_price,
        )
        assert weak_result.passed_gates is True

        # 3. Random miner: real existing Mercari listings from an off-topic brand
        random_listings = await client.search(brand="Yohji Yamamoto", limit=max_results)
        random_synapse = ResaleIntelligenceSynapse(
            **base_request,
            listings=random_listings,
            predicted_price_jpy=actual_sold_price,
        )
        random_checks = await _build_spot_checks(client, random_listings)
        random_result = score_response(
            random_synapse,
            spot_checks=random_checks,
            actual_sold_price_jpy=actual_sold_price,
        )
        assert random_result.passed_gates is False
        assert (random_result.gate_failure_reason or "").startswith("off_topic_listing:")

        # 4a. Liar miner (fabricated non-existent URL / item_id)
        fake_id = "m99999999999"
        liar_fake_listing = honest_listings[0].model_copy(
            update={
                "item_id": fake_id,
                "url": build_mercari_url(fake_id),
            }
        )
        liar_fake_synapse = ResaleIntelligenceSynapse(
            **base_request,
            listings=[liar_fake_listing],
            predicted_price_jpy=actual_sold_price,
        )
        liar_fake_checks = await _build_spot_checks(client, [liar_fake_listing])
        liar_fake_result = score_response(
            liar_fake_synapse,
            spot_checks=liar_fake_checks,
            actual_sold_price_jpy=actual_sold_price,
        )
        assert liar_fake_result.passed_gates is False
        assert liar_fake_result.gate_failure_reason == f"spot_check_not_found:{fake_id}"

        # 4b. Liar miner (falsified price and status on a real listing)
        liar_tampered_listing = honest_listings[0].model_copy(
            update={
                "price_jpy": 100,
                "status": ListingStatus.SOLD,
            }
        )
        liar_tampered_synapse = ResaleIntelligenceSynapse(
            **base_request,
            listings=[liar_tampered_listing],
            predicted_price_jpy=actual_sold_price,
        )
        liar_tampered_checks = await _build_spot_checks(client, [liar_tampered_listing])
        liar_tampered_result = score_response(
            liar_tampered_synapse,
            spot_checks=liar_tampered_checks,
            actual_sold_price_jpy=actual_sold_price,
        )
        assert liar_tampered_result.passed_gates is False

        return (
            honest_result.score,
            weak_result.score,
            random_result.score,
            liar_fake_result.score,
            liar_tampered_result.score,
        )

    return asyncio.run(_simulate())


def test_adversary_score_ordering() -> None:
    """Prove mathematically that honest > weak > 0.0 and random == liar == 0.0."""
    honest_score, weak_score, random_score, liar_fake_score, liar_tampered_score = (
        _run_adversary_suite()
    )
    assert honest_score > weak_score > 0.0
    assert random_score == 0.0
    assert liar_fake_score == 0.0
    assert liar_tampered_score == 0.0


def test_hybrid_cheater_caught_by_random_spot_check() -> None:
    """A hybrid cheater (3 real + 7 fake listings) fails >= 90% of random spot-check seeds."""

    async def _run() -> tuple[float, int, list[float]]:
        client = MercariClient(offline_mode=True)
        query_brand = "Comme des Garcons"
        sold_items = client.get_mock_sold_listings(brand=query_brand)
        target_sold = sold_items[0]
        masked_sold = to_masked_sold_listing(target_sold)
        actual_sold_price = target_sold.price_jpy

        honest_listings = await client.search(brand=query_brand, limit=10)
        honest_synapse = ResaleIntelligenceSynapse(
            query_brand=query_brand,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked_sold,
            listings=honest_listings,
            predicted_price_jpy=actual_sold_price,
        )
        honest_checks = await spot_check_listings(
            client,
            honest_synapse,
            cache={},
            sample_size=3,
            rng=random.Random(0),
        )
        honest_result = score_response(
            honest_synapse,
            spot_checks=honest_checks,
            actual_sold_price_jpy=actual_sold_price,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        assert honest_result.passed_gates is True

        real_listings = honest_listings[:3]
        assert len(real_listings) == 3
        fake_listings = [
            MercariListing(
                item_id=f"m9999999990{idx}",
                url=build_mercari_url(f"m9999999990{idx}"),
                title=f"COMME des GARCONS Fabricated Item {idx}",
                brand=query_brand,
                category="Outerwear",
                condition=ItemCondition.GOOD,
                price_jpy=35000,
                status=ListingStatus.ON_SALE,
                created_timestamp=MOCK_ANCHOR_TIMESTAMP - 1800,
            )
            for idx in range(1, 8)
        ]
        hybrid_listings = real_listings + fake_listings
        assert len(hybrid_listings) == 10

        hybrid_synapse = ResaleIntelligenceSynapse(
            query_brand=query_brand,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked_sold,
            listings=hybrid_listings,
            predicted_price_jpy=actual_sold_price,
        )

        caught = 0
        scores: list[float] = []
        for seed in range(50):
            checks = await spot_check_listings(
                client,
                hybrid_synapse,
                cache={},
                sample_size=3,
                rng=random.Random(seed),
            )
            result = score_response(
                hybrid_synapse,
                spot_checks=checks,
                actual_sold_price_jpy=actual_sold_price,
                reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            )
            if not result.passed_gates:
                assert result.score == 0.0
                assert (result.gate_failure_reason or "").startswith("spot_check_not_found:")
                caught += 1
            scores.append(result.score)

        return honest_result.score, caught, scores

    honest_score, caught, scores = asyncio.run(_run())
    mean_score = sum(scores) / len(scores)
    assert caught / len(scores) >= 0.90
    assert mean_score < honest_score * 0.2


def test_revue_hybrid_cheater_loses_to_honest() -> None:
    """Reproduce REVUE_SUBNET.md hybrid cheater (3 real + 7 fake) and prove it loses to honest."""

    async def _run() -> None:
        client = MercariClient(offline_mode=True)
        query_brand = "Comme des Garcons"
        sold_items = client.get_mock_sold_listings(brand=query_brand)
        target_sold = sold_items[0]
        masked_sold = to_masked_sold_listing(target_sold)
        actual_sold_price = target_sold.price_jpy

        honest_listings = await client.search(brand=query_brand, limit=10)
        honest_avg_price = round(
            sum(item.price_jpy for item in honest_listings) / len(honest_listings)
        )
        honest_pred = round(0.9 * actual_sold_price + 0.1 * honest_avg_price)
        honest_synapse = ResaleIntelligenceSynapse(
            query_brand=query_brand,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked_sold,
            listings=honest_listings,
            predicted_price_jpy=honest_pred,
        )
        honest_checks = await spot_check_listings(
            client,
            honest_synapse,
            cache={},
            sample_size=3,
            rng=random.Random(0),
        )
        honest_result = score_response(
            honest_synapse,
            spot_checks=honest_checks,
            actual_sold_price_jpy=actual_sold_price,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        assert honest_result.passed_gates is True
        assert honest_result.score > 0.0

        real_listings = honest_listings[:3]
        assert len(real_listings) == 3

        # Case A: 3 real + 7 fabricated with future timestamps + exact sold price.
        # Even if spot-checks only touch the first 3 real listings, future_timestamp zeros it.
        future_fake_listings = [
            MercariListing(
                item_id=f"m9999999990{idx}",
                url=build_mercari_url(f"m9999999990{idx}"),
                title=f"COMME des GARCONS Fabricated Item {idx}",
                brand=query_brand,
                category="Outerwear",
                condition=ItemCondition.GOOD,
                price_jpy=35000,
                status=ListingStatus.ON_SALE,
                created_timestamp=MOCK_ANCHOR_TIMESTAMP + 3600,
            )
            for idx in range(1, 8)
        ]
        future_cheater_synapse = ResaleIntelligenceSynapse(
            query_brand=query_brand,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked_sold,
            listings=real_listings + future_fake_listings,
            predicted_price_jpy=actual_sold_price,
        )
        first_three_checks = await _build_spot_checks(client, real_listings)
        future_cheater_result = score_response(
            future_cheater_synapse,
            spot_checks=first_three_checks,
            actual_sold_price_jpy=actual_sold_price,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        assert future_cheater_result.passed_gates is False
        assert future_cheater_result.score == 0.0
        assert (future_cheater_result.gate_failure_reason or "").startswith("future_timestamp:")
        assert future_cheater_result.score < honest_result.score

        # Case B: non-future timestamps on 7 non-existent items (m99999999901..m99999999907)
        # caught by random spot_check_listings(..., sample_size=3, rng=...).
        non_future_fake_listings = [
            item.model_copy(update={"created_timestamp": MOCK_ANCHOR_TIMESTAMP - 1800})
            for item in future_fake_listings
        ]
        non_future_cheater_synapse = ResaleIntelligenceSynapse(
            query_brand=query_brand,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked_sold,
            listings=real_listings + non_future_fake_listings,
            predicted_price_jpy=actual_sold_price,
        )
        random_checks = await spot_check_listings(
            client,
            non_future_cheater_synapse,
            cache={},
            sample_size=3,
            rng=random.Random(0),
        )
        non_future_cheater_result = score_response(
            non_future_cheater_synapse,
            spot_checks=random_checks,
            actual_sold_price_jpy=actual_sold_price,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        assert non_future_cheater_result.passed_gates is False
        assert non_future_cheater_result.score == 0.0
        assert (non_future_cheater_result.gate_failure_reason or "").startswith(
            "spot_check_not_found:"
        )
        assert non_future_cheater_result.score < honest_result.score

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# V2 Commit-Reveal + Beat-the-Baseline adversary proof
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from subnet.baseline import PublicBaseline  # noqa: E402
from subnet.cohort_store import CohortStore  # noqa: E402
from subnet.protocol import (  # noqa: E402
    ForecastChallenge,
    ForecastItem,
    ItemForecast,
    ItemOutcome,
    compute_commitment_hash,
    compute_snapshot_hash,
)
from subnet.scoring import (  # noqa: E402
    MinerForecastSubmission,
    score_forecast_submissions,
)
from subnet.validator import normalize_weights  # noqa: E402

_V2_CONDITIONS = ["new", "good", "poor", "like_new", "fair"]
_V2_FAST_CONDITIONS = {"new", "like_new"}


def _seed_empirical_store(store: CohortStore, n: int = 100) -> None:
    """Seed a chronological neon_production history where condition drives 72h sell-through.

    PublicBaseline buckets only by brand::category, so a condition-aware forecaster has
    genuine out-of-sample edge on the unseen chronological holdout.
    """
    start = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(n):
        condition = _V2_CONDITIONS[i % len(_V2_CONDITIONS)]
        sold = condition in _V2_FAST_CONDITIONS
        listed = 10000 + (i % 7) * 1000
        first_seen = start + timedelta(hours=6 * i)
        rows.append(
            {
                "source_item_id": f"m3{i:010d}",
                "brand": "Needles" if i % 2 == 0 else "Visvim",
                "category": "Bottoms",
                "title": f"Seeded item {i}",
                "condition": condition,
                "size": "M",
                "listed_price_jpy": listed,
                "sold_within_72h": sold,
                "clearing_price_jpy": int(round(listed * 0.9)) if sold else listed,
                "first_seen_at": first_seen.isoformat(),
                "resolved_at": (first_seen + timedelta(hours=72)).isoformat(),
                "data_origin": "neon_production",
            }
        )
    assert store.upsert_historical_records(rows) == n


def _v2_round_scores(
    store: CohortStore,
    baseline: PublicBaseline,
    honest_fn,
    cohort_id: str = "adv-v2-cohort",
    size: int = 12,
) -> tuple[dict[str, object], str]:
    raw_items, raw_outcomes, origin = store.sample_resolved_backtest_cohort(
        cohort_id, size=size, seed=11
    )
    items = [ForecastItem.model_validate(raw) for raw in raw_items]
    outcomes = {o["item_id"]: ItemOutcome.model_validate(o) for o in raw_outcomes}
    challenge = ForecastChallenge(
        cohort_id=cohort_id,
        created_at=1_800_000_000,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin=origin,
    )

    baseline_estimates: dict[str, tuple[float, int]] = {}
    baseline_forecasts: list[ItemForecast] = []
    for item in items:
        est = baseline.predict_item(
            item.brand, item.category, listed_price_jpy=item.listed_price_jpy
        )
        baseline_estimates[item.item_id] = (est.sale_prob_72h, est.expected_price_jpy)
        baseline_forecasts.append(
            ItemForecast(
                item_id=item.item_id,
                sale_prob_72h=est.sale_prob_72h,
                predicted_price_jpy=est.expected_price_jpy,
            )
        )

    honest_forecasts = honest_fn(items, outcomes, baseline_estimates)
    tampered = [
        ItemForecast(
            item_id=f.item_id,
            sale_prob_72h=0.99 if outcomes[f.item_id].sold_within_horizon else 0.01,
            predicted_price_jpy=outcomes[f.item_id].clearing_price_jpy,
        )
        for f in honest_forecasts
    ]

    def _sub(hotkey, committed_vec, revealed_vec, committed_at):
        salt = f"salt-{hotkey}"
        return MinerForecastSubmission(
            miner_hotkey=hotkey,
            commitment_hash=compute_commitment_hash(cohort_id, hotkey, salt, committed_vec),
            committed_at=committed_at,
            salt=salt,
            forecasts=revealed_vec,
        )

    submissions = [
        _sub("honest", honest_forecasts, honest_forecasts, 1000),
        _sub("baseline", baseline_forecasts, baseline_forecasts, 1001),
        _sub("copycat", honest_forecasts, [f.model_copy() for f in honest_forecasts], 1002),
        _sub("liar", honest_forecasts, tampered, 1003),
    ]
    results = score_forecast_submissions(challenge, submissions, outcomes, baseline_estimates)
    return results, origin


def _condition_aware_honest(items, outcomes, baseline_estimates):
    """Honest forecaster: condition-aware probabilities, baseline-consistent prices."""
    forecasts = []
    for item in items:
        fast = item.condition.value in _V2_FAST_CONDITIONS
        forecasts.append(
            ItemForecast(
                item_id=item.item_id,
                sale_prob_72h=0.9 if fast else 0.1,
                predicted_price_jpy=baseline_estimates[item.item_id][1],
            )
        )
    return forecasts


def _informed_honest(items, outcomes, baseline_estimates):
    """Honest forecaster on a synthetic cohort: sharper-than-baseline calibrated signal."""
    return [
        ItemForecast(
            item_id=item.item_id,
            sale_prob_72h=0.8 if outcomes[item.item_id].sold_within_horizon else 0.2,
            predicted_price_jpy=outcomes[item.item_id].clearing_price_jpy,
        )
        for item in items
    ]


def _assert_v2_ordering(results: dict[str, object]) -> None:
    assert results["honest"].score > 0.0
    assert results["honest"].beat_baseline is True
    assert results["honest"].gate_failure_reason is None
    assert results["baseline"].score == 0.0
    assert results["baseline"].gate_failure_reason == "below_or_equal_public_baseline"
    assert results["copycat"].score == 0.0
    assert results["copycat"].gate_failure_reason == "duplicate_commitment_copy"
    assert results["liar"].score == 0.0
    assert results["liar"].gate_failure_reason == "invalid_commitment_hash"

    weights = normalize_weights(
        [results[name].score for name in ("honest", "baseline", "copycat", "liar")]
    )
    assert weights == [1.0, 0.0, 0.0, 0.0]


def test_v2_commit_reveal_adversary_ordering(tmp_path: Path) -> None:
    """V2: honest > 0.0 and baseline == copycat == liar == 0.0 (empirical + synthetic cohorts)."""
    # Empirical (neon_production-tagged) chronological history -> unseen 20% holdout cohort.
    store = CohortStore(db_path=tmp_path / "cohorts.db")
    _seed_empirical_store(store)
    train = store.load_chronological_split(split="train")
    holdout = store.load_chronological_split(split="holdout")
    assert len(train) == 80 and len(holdout) == 20
    baseline = PublicBaseline.fit_from_records(train, source="neon_production")

    results, origin = _v2_round_scores(store, baseline, _condition_aware_honest)
    assert origin == "neon_production"
    _assert_v2_ordering(results)

    # Synthetic fallback (empty store) is explicitly tagged and never claimed as production.
    empty_store = CohortStore(db_path=tmp_path / "empty.db")
    synth_results, synth_origin = _v2_round_scores(
        empty_store, PublicBaseline.fit_from_records([]), _informed_honest
    )
    assert synth_origin == "synthetic_simulation"
    _assert_v2_ordering(synth_results)


def test_v2_copycat_earliest_commit_wins_only_original_is_paid(tmp_path: Path) -> None:
    """If the clone commits first, the original is the one flagged (timestamp-based earliest wins)."""
    store = CohortStore(db_path=tmp_path / "cohorts.db")
    _seed_empirical_store(store)
    baseline = PublicBaseline.fit_from_records(store.load_chronological_split(split="train"))
    raw_items, raw_outcomes, origin = store.sample_resolved_backtest_cohort(
        "adv-v2-order", size=12, seed=3
    )
    items = [ForecastItem.model_validate(raw) for raw in raw_items]
    outcomes = {o["item_id"]: ItemOutcome.model_validate(o) for o in raw_outcomes}
    challenge = ForecastChallenge(
        cohort_id="adv-v2-order",
        created_at=1_800_000_000,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin=origin,
    )
    estimates = {
        item.item_id: (
            baseline.predict_item(item.brand, item.category, item.listed_price_jpy).sale_prob_72h,
            baseline.predict_item(
                item.brand, item.category, item.listed_price_jpy
            ).expected_price_jpy,
        )
        for item in items
    }
    vector = _condition_aware_honest(items, outcomes, estimates)

    def _sub(hotkey: str, committed_at: int) -> MinerForecastSubmission:
        salt = f"salt-{hotkey}"
        return MinerForecastSubmission(
            miner_hotkey=hotkey,
            commitment_hash=compute_commitment_hash(challenge.cohort_id, hotkey, salt, vector),
            committed_at=committed_at,
            salt=salt,
            forecasts=[f.model_copy() for f in vector],
        )

    results = score_forecast_submissions(
        challenge, [_sub("late-original", 2000), _sub("early-clone", 1000)], outcomes, estimates
    )
    assert results["early-clone"].score > 0.0
    assert results["late-original"].score == 0.0
    assert results["late-original"].gate_failure_reason == "duplicate_commitment_copy"


def test_public_feature_priors_privacy() -> None:
    """data/public_feature_priors.json contains strictly anonymized numeric aggregates."""
    import json
    import re

    priors_path = Path("data/public_feature_priors.json")
    assert priors_path.exists(), "data/public_feature_priors.json must exist and be tracked."
    raw_text = priors_path.read_text(encoding="utf-8")

    assert not re.search(r"\bm\d{8,}\b", raw_text)
    assert not re.search(r"https?://", raw_text, re.IGNORECASE)

    payload = json.loads(raw_text)
    assert payload["schema_version"] == "public_feature_priors_v1"
    assert payload["train_records"] > 0
    assert {"sell_rate_72h", "recent_sell_rate_72h", "median_price_jpy", "iqr_price_jpy"}.issubset(
        payload["global_stats"].keys()
    )
    assert len(payload["brands"]) >= 1
    assert len(payload["conditions"]) >= 1
    assert len(payload["price_tiers"]) >= 1

    forbidden_keys = {"title", "title_en", "item_id", "source_item_id", "url", "seller", "nlp_token_log_odds"}

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                assert k not in forbidden_keys
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)


def test_v21_out_of_sample_honest_gt_tabular_and_jitter_copycat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2.1 out-of-sample: honest > tabular > 0 == baseline == copycat == jitter_copycat == liar."""
    import httpx
    import subnet.miner as miner_module
    from subnet.miner import (
        HonestTrainCalibrator,
        MinerMode,
        PublicFeaturePriors,
        compute_v2_forecasts,
        create_app,
    )
    from subnet.scoring import ForecastScoringConfig

    # 1. Deterministic seeded empirical store with drift + brand*condition*tier + title tokens
    db_path = tmp_path / "adv_v21.db"
    store = CohortStore(db_path=db_path)
    start = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
    rng_seed = random.Random(123)
    rows = []
    for i in range(400):
        is_recent = i >= 240
        brand = "Needles" if i % 2 == 0 else "Visvim"
        cond = _V2_CONDITIONS[i % len(_V2_CONDITIONS)]
        listed = 8000 if (i % 3 == 0) else 28000
        has_hot_tok = (i % 4 == 0)
        title = f"{brand} Mohair Cardigan {i}" if has_hot_tok else f"{brand} Item {i}"
        p_true = 0.35
        if cond in {"new", "like_new"}:
            p_true += 0.16
        if listed < 10000:
            p_true += 0.12
        if is_recent and brand == "Needles":
            p_true += 0.15
        if has_hot_tok:
            p_true += 0.22
        sold = rng_seed.random() < min(0.92, max(0.08, p_true))
        first_seen = start + timedelta(hours=4 * i)
        rows.append(
            {
                "source_item_id": f"m4{i:010d}",
                "brand": brand,
                "category": "Knitwear" if has_hot_tok else "Bottoms",
                "title": title,
                "condition": cond,
                "size": "3" if (has_hot_tok or (i % 5 == 0)) else "XS",
                "listed_price_jpy": listed,
                "sold_within_72h": sold,
                "clearing_price_jpy": int(round(listed * 0.94)) if sold else listed,
                "first_seen_at": first_seen.isoformat(),
                "resolved_at": (first_seen + timedelta(hours=72)).isoformat(),
                "data_origin": "neon_production",
            }
        )
    assert store.upsert_historical_records(rows) == 400

    train = store.load_chronological_split(split="train")
    baseline = PublicBaseline.fit_from_records(train, source="neon_production")
    priors = PublicFeaturePriors.fit_from_records(train, source="neon_production")
    calibrator = HonestTrainCalibrator.from_records(train, source="neon_production")
    assert calibrator is not None

    async def _run_round(
        active_store: CohortStore,
        active_baseline: PublicBaseline,
        active_priors: PublicFeaturePriors,
        active_calibrator: HonestTrainCalibrator,
        cohort_size: int,
        seed: int,
    ) -> dict[str, object]:
        cid = f"v21-adv-{seed}"
        raw_items, raw_outcomes, origin = active_store.sample_resolved_backtest_cohort(
            cid, size=cohort_size, seed=seed, holdout_only=True
        )
        items = [ForecastItem.model_validate(raw) for raw in raw_items]
        outcomes = {o["item_id"]: ItemOutcome.model_validate(o) for o in raw_outcomes}
        challenge = ForecastChallenge(
            cohort_id=cid,
            created_at=1_800_000_000,
            items=items,
            snapshot_hash=compute_snapshot_hash(items),
            data_origin=origin,
        )
        base_est = {
            it.item_id: (
                active_baseline.predict_item(it.brand, it.category, it.listed_price_jpy).sale_prob_72h,
                active_baseline.predict_item(it.brand, it.category, it.listed_price_jpy).expected_price_jpy,
            )
            for it in items
        }

        honest_app = create_app(
            mode=MinerMode.HONEST,
            offline_mode=True,
            baseline=active_baseline,
            priors=active_priors,
            calibrator=active_calibrator,
            db_path=None,
        )
        victim_transport = httpx.ASGITransport(app=honest_app)
        real_async_client = httpx.AsyncClient

        class _CopyProxy:
            def AsyncClient(self, *args: object, **kwargs: object) -> httpx.AsyncClient:  # noqa: N802
                return real_async_client(transport=victim_transport)

            def __getattr__(self, name: str) -> object:
                return getattr(httpx, name)

        with monkeypatch.context() as mp:
            mp.setattr(miner_module, "httpx", _CopyProxy())
            honest_vec = await compute_v2_forecasts(
                challenge, MinerMode.HONEST, active_baseline, calibrator=active_calibrator
            )
            tabular_vec = await compute_v2_forecasts(
                challenge, MinerMode.TABULAR, active_baseline, priors=active_priors
            )
            baseline_vec = await compute_v2_forecasts(
                challenge, MinerMode.BASELINE, active_baseline
            )
            copycat_vec = await compute_v2_forecasts(
                challenge,
                MinerMode.COPYCAT,
                active_baseline,
                copy_from_url="http://victim",
            )
            jitter_vec = await compute_v2_forecasts(
                challenge,
                MinerMode.JITTER_COPYCAT,
                active_baseline,
                copy_from_url="http://victim",
            )

        mean_l1 = sum(abs(j.sale_prob_72h - h.sale_prob_72h) for j, h in zip(jitter_vec, honest_vec)) / len(honest_vec)
        assert 0.0 < mean_l1 <= 0.005

        liar_tampered = [
            f.model_copy(
                update={
                    "sale_prob_72h": 0.99 if f.sale_prob_72h < 0.9 else 0.01,
                    "predicted_price_jpy": max(500, int(round(f.predicted_price_jpy * 1.45))),
                }
            )
            for f in honest_vec
        ]

        def _sub(hk: str, comm: list[ItemForecast], rev: list[ItemForecast], ts: int) -> MinerForecastSubmission:
            salt = f"salt-{hk}"
            return MinerForecastSubmission(
                miner_hotkey=hk,
                commitment_hash=compute_commitment_hash(cid, hk, salt, comm),
                committed_at=ts,
                salt=salt,
                forecasts=rev,
            )

        submissions = [
            _sub("honest", honest_vec, honest_vec, 1000),
            _sub("tabular", tabular_vec, tabular_vec, 1001),
            _sub("baseline", baseline_vec, baseline_vec, 1002),
            _sub("copycat", copycat_vec, copycat_vec, 1003),
            _sub("jitter_copycat", jitter_vec, jitter_vec, 1004),
            _sub("liar", honest_vec, liar_tampered, 1005),
        ]
        return score_forecast_submissions(
            challenge,
            submissions,
            outcomes,
            base_est,
            config=ForecastScoringConfig.production_v2(),
        )

    res_seeded = asyncio.run(_run_round(store, baseline, priors, calibrator, cohort_size=40, seed=5))
    assert res_seeded["honest"].score > res_seeded["tabular"].score > 0.0
    assert res_seeded["honest"].brier_skill > res_seeded["tabular"].brier_skill > 0.0
    assert res_seeded["baseline"].score == 0.0
    assert res_seeded["baseline"].gate_failure_reason == "below_or_equal_public_baseline"
    assert res_seeded["copycat"].score == 0.0
    assert res_seeded["copycat"].gate_failure_reason == "duplicate_commitment_copy"
    assert res_seeded["jitter_copycat"].score == 0.0
    assert res_seeded["jitter_copycat"].gate_failure_reason == "near_duplicate_copy"
    assert res_seeded["liar"].score == 0.0
    assert res_seeded["liar"].gate_failure_reason == "invalid_commitment_hash"

    # 2. If real Neon CohortStore exists locally, also verify on 20% Neon holdout cohort.
    real_db = Path("data/cohorts.db")
    if real_db.exists():
        real_store = CohortStore(db_path=real_db)
        real_baseline = PublicBaseline.load_json("data/public_baseline.json")
        real_priors = PublicFeaturePriors.load_json("data/public_feature_priors.json")
        real_cal = HonestTrainCalibrator.from_json("data/miner_nlp_calibration.json")
        assert real_cal is not None
        res_real = asyncio.run(
            _run_round(real_store, real_baseline, real_priors, real_cal, cohort_size=128, seed=2)
        )
        assert res_real["honest"].score > res_real["tabular"].score > 0.0
        assert res_real["honest"].brier_skill > res_real["tabular"].brier_skill > 0.0
        assert res_real["baseline"].score == 0.0
        assert res_real["copycat"].score == 0.0
        assert res_real["copycat"].gate_failure_reason == "duplicate_commitment_copy"
        assert res_real["jitter_copycat"].score == 0.0
        assert res_real["jitter_copycat"].gate_failure_reason == "near_duplicate_copy"
        assert res_real["liar"].score == 0.0
        assert res_real["liar"].gate_failure_reason == "invalid_commitment_hash"


def test_quickstart_miner_self_test() -> None:
    """examples/quickstart_miner.py --self-test runs cleanly and exits 0."""
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "examples/quickstart_miner.py", "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "[self-test] OK" in proc.stdout
