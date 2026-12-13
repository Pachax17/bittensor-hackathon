"""Adversarial miner proof tests: honest > weak > random == liar == 0.0."""

from __future__ import annotations

import asyncio

from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MercariClient,
    SpotCheckResult,
    build_mercari_url,
    to_masked_sold_listing,
)
from subnet.protocol import (
    ListingStatus,
    MercariListing,
    ResaleIntelligenceSynapse,
)
from subnet.scoring import score_response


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
