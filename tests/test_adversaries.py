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
