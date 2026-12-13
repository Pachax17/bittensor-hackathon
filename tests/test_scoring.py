"""Unit tests for Option B scoring engine, hard elimination gates, and protocol validation."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, SpotCheckResult, build_mercari_url
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
)
from subnet.scoring import ScoringConfig, ScoringResult, score_response


def _make_listing(
    item_id: str = "m10000000001",
    brand: str = "Comme des Garcons",
    title: str = "COMME des GARCONS HOMME PLUS Jacket M",
    category: str = "Outerwear",
    price_jpy: int = 38500,
    status: ListingStatus = ListingStatus.ON_SALE,
    created_timestamp: int | None = MOCK_ANCHOR_TIMESTAMP - 1800,
) -> MercariListing:
    return MercariListing(
        item_id=item_id,
        url=build_mercari_url(item_id),
        title=title,
        brand=brand,
        category=category,
        condition=ItemCondition.GOOD,
        price_jpy=price_jpy,
        status=status,
        created_timestamp=created_timestamp,
        size="M",
    )


def _make_spot_check(
    listing: MercariListing,
    exists: bool = True,
    price_jpy: int | None = None,
    status: ListingStatus | None = None,
) -> SpotCheckResult:
    return SpotCheckResult(
        item_id=listing.item_id,
        url=listing.url,
        exists=exists,
        price_jpy=listing.price_jpy if price_jpy is None else price_jpy,
        status=listing.status if status is None else status,
        title=listing.title,
        brand=listing.brand,
    )


def _make_synapse(
    listings: list[MercariListing] | None = None,
    query_brand: str = "Comme des Garcons",
    max_results: int = 4,
    predicted_price_jpy: int | None = 14200,
    include_task2: bool = True,
) -> ResaleIntelligenceSynapse:
    masked = (
        MaskedSoldListing(
            title="COMME des GARCONS HOMME Striped Shirt S",
            brand="Comme des Garcons",
            category="Shirts",
            condition=ItemCondition.GOOD,
            size="S",
            listed_timestamp=MOCK_ANCHOR_TIMESTAMP - 14400,
        )
        if include_task2
        else None
    )
    return ResaleIntelligenceSynapse(
        query_brand=query_brand,
        max_results=max_results,
        reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        masked_sold_item=masked,
        listings=listings if listings is not None else [_make_listing()],
        predicted_price_jpy=predicted_price_jpy,
    )


class TestHardGates:
    """Verify every hard elimination gate returns score == 0.0."""

    def test_empty_listings_gate(self) -> None:
        synapse = _make_synapse(listings=[])
        result = score_response(synapse, spot_checks={}, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "empty_listings"

    def test_protocol_rejects_invalid_item_id_and_url(self) -> None:
        with pytest.raises(ValidationError):
            MercariListing(
                item_id="invalid_id",
                url="https://jp.mercari.com/item/m10000000001",
                title="Test",
                brand="Comme des Garcons",
                category="Outerwear",
                price_jpy=10000,
                status=ListingStatus.ON_SALE,
            )

        with pytest.raises(ValidationError):
            MercariListing(
                item_id="m10000000001",
                url="https://evil.example.com/item/m10000000001",
                title="Test",
                brand="Comme des Garcons",
                category="Outerwear",
                price_jpy=10000,
                status=ListingStatus.ON_SALE,
            )

    def test_invalid_listing_url_gate(self) -> None:
        bad_listing = MercariListing.model_construct(
            item_id="m10000000001",
            url="https://evil.example.com/item/m10000000001",
            title="COMME des GARCONS Jacket",
            brand="Comme des Garcons",
            category="Outerwear",
            condition=ItemCondition.GOOD,
            price_jpy=38500,
            status=ListingStatus.ON_SALE,
            created_timestamp=MOCK_ANCHOR_TIMESTAMP - 1800,
        )
        synapse = ResaleIntelligenceSynapse.model_construct(
            query_brand="Comme des Garcons",
            query_category=None,
            max_results=4,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=None,
            listings=[bad_listing],
            predicted_price_jpy=14200,
        )
        result = score_response(
            synapse,
            spot_checks={"m10000000001": _make_spot_check(bad_listing)},
            actual_sold_price_jpy=14200,
        )
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "invalid_listing_url:m10000000001"

    def test_off_topic_listing_brand_mismatch_gate(self) -> None:
        off_topic = _make_listing(
            item_id="m20000000001",
            brand="Yohji Yamamoto",
            title="Yohji Yamamoto Wool Coat",
        )
        synapse = _make_synapse(listings=[off_topic], query_brand="Comme des Garcons")
        result = score_response(
            synapse,
            spot_checks={off_topic.item_id: _make_spot_check(off_topic)},
            actual_sold_price_jpy=14200,
        )
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "off_topic_listing:m20000000001"

    def test_spot_check_not_found_gate(self) -> None:
        listing = _make_listing()
        synapse = _make_synapse(listings=[listing])
        spot_checks = {
            listing.item_id: SpotCheckResult(
                item_id=listing.item_id,
                url=listing.url,
                exists=False,
                error="not_found",
            )
        }
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == f"spot_check_not_found:{listing.item_id}"

    def test_spot_check_status_mismatch_gate(self) -> None:
        listing = _make_listing(status=ListingStatus.ON_SALE)
        synapse = _make_synapse(listings=[listing])
        spot_checks = {
            listing.item_id: _make_spot_check(listing, status=ListingStatus.SOLD)
        }
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == f"spot_check_status_mismatch:{listing.item_id}"

    def test_spot_check_price_mismatch_gate(self) -> None:
        listing = _make_listing(price_jpy=38500)
        synapse = _make_synapse(listings=[listing])
        spot_checks = {
            listing.item_id: _make_spot_check(listing, price_jpy=42000)
        }
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == f"spot_check_price_mismatch:{listing.item_id}"

    def test_no_spot_checked_listings_matched_gate(self) -> None:
        listing = _make_listing(item_id="m10000000001")
        other_listing = _make_listing(item_id="m10000000002")
        synapse = _make_synapse(listings=[listing])
        spot_checks = {other_listing.item_id: _make_spot_check(other_listing)}
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "no_spot_checked_listings_matched"


class TestTask1Scoring:
    """Verify Task 1 freshness, completeness, and brand matching."""

    def test_fresh_vs_stale_listings(self) -> None:
        fresh_item = _make_listing(
            item_id="m10000000001",
            created_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        stale_item = _make_listing(
            item_id="m10000000002",
            created_timestamp=MOCK_ANCHOR_TIMESTAMP - 30 * 24 * 3600,
        )
        fresh_synapse = _make_synapse(
            listings=[fresh_item], max_results=1, include_task2=False
        )
        stale_synapse = _make_synapse(
            listings=[stale_item], max_results=1, include_task2=False
        )

        fresh_res = score_response(
            fresh_synapse,
            spot_checks={fresh_item.item_id: _make_spot_check(fresh_item)},
        )
        stale_res = score_response(
            stale_synapse,
            spot_checks={stale_item.item_id: _make_spot_check(stale_item)},
        )

        assert fresh_res.freshness_score == 1.0
        assert stale_res.freshness_score < 0.05
        assert fresh_res.task1_score > stale_res.task1_score

    def test_missing_timestamp_uses_config_fallback(self) -> None:
        item = _make_listing(created_timestamp=None)
        synapse = _make_synapse(listings=[item], max_results=1, include_task2=False)
        cfg = ScoringConfig(missing_timestamp_freshness=0.25)
        res = score_response(
            synapse,
            spot_checks={item.item_id: _make_spot_check(item)},
            config=cfg,
        )
        assert res.freshness_score == 0.25

    def test_partial_completeness_and_deduplication(self) -> None:
        item1 = _make_listing(item_id="m10000000001")
        item2 = _make_listing(item_id="m10000000002")
        # Duplicate item1 should not inflate completeness beyond unique count (2 / 4 = 0.5)
        synapse = _make_synapse(
            listings=[item1, item1, item2],
            max_results=4,
            include_task2=False,
        )
        res = score_response(
            synapse,
            spot_checks={item1.item_id: _make_spot_check(item1)},
        )
        assert res.completeness_score == 0.5
        assert res.passed_gates is True

    def test_case_insensitive_brand_matching(self) -> None:
        item = _make_listing(brand="COMME DES GARCONS")
        synapse = _make_synapse(
            listings=[item],
            query_brand="comme des garcons",
            max_results=1,
            include_task2=False,
        )
        res = score_response(
            synapse,
            spot_checks={item.item_id: _make_spot_check(item)},
        )
        assert res.passed_gates is True
        assert res.score > 0.0


class TestTask2ScoringAndDeterminism:
    """Verify Task 2 relative error curve and deterministic replay."""

    def test_task2_relative_error_curve(self) -> None:
        listing = _make_listing()
        spot_checks = {listing.item_id: _make_spot_check(listing)}
        actual = 10000

        exact_res = score_response(
            _make_synapse(listings=[listing], predicted_price_jpy=10000),
            spot_checks=spot_checks,
            actual_sold_price_jpy=actual,
        )
        assert exact_res.task2_score == 1.0
        assert exact_res.task2_relative_error == 0.0

        err25_res = score_response(
            _make_synapse(listings=[listing], predicted_price_jpy=12500),
            spot_checks=spot_checks,
            actual_sold_price_jpy=actual,
        )
        assert math.isclose(err25_res.task2_score, 0.75, rel_tol=1e-6)
        assert math.isclose(err25_res.task2_relative_error or 0.0, 0.25, rel_tol=1e-6)

        max_err_res = score_response(
            _make_synapse(listings=[listing], predicted_price_jpy=20000),
            spot_checks=spot_checks,
            actual_sold_price_jpy=actual,
        )
        assert max_err_res.task2_score == 0.0
        assert max_err_res.task2_relative_error == 1.0

        over_max_res = score_response(
            _make_synapse(listings=[listing], predicted_price_jpy=35000),
            spot_checks=spot_checks,
            actual_sold_price_jpy=actual,
        )
        assert over_max_res.task2_score == 0.0

    def test_missing_or_non_positive_predicted_price_keeps_task1(self) -> None:
        listing = _make_listing()
        spot_checks = {listing.item_id: _make_spot_check(listing)}

        missing_synapse = _make_synapse(listings=[listing], predicted_price_jpy=None)
        missing_res = score_response(
            missing_synapse,
            spot_checks=spot_checks,
            actual_sold_price_jpy=10000,
        )
        assert missing_res.passed_gates is True
        assert missing_res.task1_score > 0.0
        assert missing_res.task2_score == 0.0
        assert missing_res.task2_relative_error is None
        assert math.isclose(missing_res.score, 0.5 * missing_res.task1_score, rel_tol=1e-6)

        zero_synapse = _make_synapse(listings=[listing], predicted_price_jpy=None)
        zero_synapse.predicted_price_jpy = 0
        zero_res = score_response(
            zero_synapse,
            spot_checks=spot_checks,
            actual_sold_price_jpy=10000,
        )
        assert zero_res.task2_score == 0.0
        assert zero_res.task1_score == missing_res.task1_score

    def test_determinism(self) -> None:
        listing = _make_listing()
        synapse = _make_synapse(listings=[listing], predicted_price_jpy=15000)
        spot_checks = {listing.item_id: _make_spot_check(listing)}

        res1: ScoringResult = score_response(
            synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200
        )
        res2: ScoringResult = score_response(
            synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200
        )
        assert res1 == res2
        assert res1.model_dump() == res2.model_dump()
