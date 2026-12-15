"""Unit tests for Option B scoring engine, hard elimination gates, and protocol validation."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MOCK_CATALOG,
    MercariClient,
    SpotCheckResult,
    build_mercari_url,
    to_masked_sold_listing,
)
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
    brand: str | None = None,
    title: str | None = None,
    created_timestamp: int | None = None,
    check_error: bool = False,
    error: str | None = None,
) -> SpotCheckResult:
    return SpotCheckResult(
        item_id=listing.item_id,
        url=listing.url,
        exists=exists,
        price_jpy=listing.price_jpy if price_jpy is None else price_jpy,
        status=listing.status if status is None else status,
        title=listing.title if title is None else title,
        brand=listing.brand if brand is None else brand,
        created_timestamp=(
            listing.created_timestamp if created_timestamp is None else created_timestamp
        ),
        check_error=check_error,
        error=error,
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

    def test_future_timestamp_gate(self) -> None:
        future_listing = _make_listing(
            item_id="m10000000001",
            created_timestamp=MOCK_ANCHOR_TIMESTAMP + 60,
        )
        synapse = _make_synapse(listings=[future_listing])
        spot_checks = {
            future_listing.item_id: _make_spot_check(
                future_listing, created_timestamp=MOCK_ANCHOR_TIMESTAMP + 60
            )
        }
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "future_timestamp:m10000000001"

    def test_spot_check_brand_mismatch_with_query_brand(self) -> None:
        listing = _make_listing(
            item_id="m10000000001",
            brand="Comme des Garcons",
            title="COMME des GARCONS Jacket",
        )
        synapse = _make_synapse(listings=[listing], query_brand="Comme des Garcons")
        spot_checks = {
            listing.item_id: _make_spot_check(
                listing,
                brand="Yohji Yamamoto",
                title="Yohji Yamamoto Wool Coat",
            )
        }
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "spot_check_brand_mismatch:m10000000001"

    def test_spot_check_brand_mismatch_without_query_brand(self) -> None:
        listing = _make_listing(
            item_id="m10000000001",
            brand="Comme des Garcons",
            title="COMME des GARCONS Jacket",
        )
        synapse = _make_synapse(listings=[listing], query_brand="")
        spot_checks = {
            listing.item_id: _make_spot_check(
                listing,
                brand="Yohji Yamamoto",
                title="Yohji Yamamoto Wool Coat",
            )
        }
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "spot_check_brand_mismatch:m10000000001"

    def test_spot_check_timestamp_mismatch_rejects_inflation_allows_older_cache(self) -> None:
        real_ts = MOCK_ANCHOR_TIMESTAMP - 7200
        # Freshness inflation (> real_ts + 60s) must fail
        inflated = _make_listing(
            item_id="m10000000001",
            created_timestamp=real_ts + 61,
        )
        synapse_inflated = _make_synapse(listings=[inflated], include_task2=False)
        res_inflated = score_response(
            synapse_inflated,
            spot_checks={inflated.item_id: _make_spot_check(inflated, created_timestamp=real_ts)},
        )
        assert res_inflated.score == 0.0
        assert res_inflated.passed_gates is False
        assert res_inflated.gate_failure_reason == "spot_check_timestamp_mismatch:m10000000001"

        # Within tolerance (<= 60s) passes
        within_tol = _make_listing(
            item_id="m10000000001",
            created_timestamp=real_ts + 60,
        )
        res_tol = score_response(
            _make_synapse(listings=[within_tol], include_task2=False),
            spot_checks={within_tol.item_id: _make_spot_check(within_tol, created_timestamp=real_ts)},
        )
        assert res_tol.passed_gates is True
        assert res_tol.score > 0.0

        # Older cached timestamp (weak miner) stays valid
        older_cached = _make_listing(
            item_id="m10000000001",
            created_timestamp=real_ts - 21 * 24 * 3600,
        )
        res_older = score_response(
            _make_synapse(listings=[older_cached], include_task2=False),
            spot_checks={
                older_cached.item_id: _make_spot_check(older_cached, created_timestamp=real_ts)
            },
        )
        assert res_older.passed_gates is True
        assert res_older.score > 0.0

    def test_price_tolerance_two_percent_boundary(self) -> None:
        cfg = ScoringConfig()
        assert cfg.price_tolerance_ratio == 0.02

        # 2.0% difference (9800 vs 10000) -> passes
        listing_ok = _make_listing(item_id="m10000000001", price_jpy=9800)
        res_ok = score_response(
            _make_synapse(listings=[listing_ok], include_task2=False),
            spot_checks={listing_ok.item_id: _make_spot_check(listing_ok, price_jpy=10000)},
            config=cfg,
        )
        assert res_ok.passed_gates is True
        assert res_ok.score > 0.0

        # >2.0% difference (9799 vs 10000 = 2.01%) -> fails
        listing_bad = _make_listing(item_id="m10000000001", price_jpy=9799)
        res_bad = score_response(
            _make_synapse(listings=[listing_bad], include_task2=False),
            spot_checks={listing_bad.item_id: _make_spot_check(listing_bad, price_jpy=10000)},
            config=cfg,
        )
        assert res_bad.passed_gates is False
        assert res_bad.score == 0.0
        assert res_bad.gate_failure_reason == "spot_check_price_mismatch:m10000000001"

    def test_spot_check_network_error_inconclusive_partial_and_all(self) -> None:
        item1 = _make_listing(item_id="m10000000001")
        item2 = _make_listing(item_id="m10000000002")
        synapse = _make_synapse(listings=[item1, item2], max_results=2, include_task2=False)

        # Partial network error: item1 timed out (check_error=True, exists=False), item2 valid
        partial_checks = {
            item1.item_id: SpotCheckResult(
                item_id=item1.item_id,
                url=item1.url,
                exists=False,
                check_error=True,
                error="network_error:TimeoutException",
            ),
            item2.item_id: _make_spot_check(item2),
        }
        partial_res = score_response(synapse, spot_checks=partial_checks)
        assert partial_res.passed_gates is True
        assert partial_res.spot_check_accuracy == 1.0
        assert partial_res.score > 0.0

        # All spot checks matching miner listings failed due to network error -> still passes
        all_error_checks = {
            item1.item_id: SpotCheckResult(
                item_id=item1.item_id,
                url=item1.url,
                exists=False,
                check_error=True,
                error="network_error:TimeoutException",
            ),
            item2.item_id: SpotCheckResult(
                item_id=item2.item_id,
                url=item2.url,
                exists=False,
                check_error=True,
                error="network_error:RuntimeError",
            ),
        }
        all_err_res = score_response(synapse, spot_checks=all_error_checks)
        assert all_err_res.passed_gates is True
        assert all_err_res.spot_check_accuracy == 1.0
        assert all_err_res.score > 0.0

    def test_hybrid_cheater_3_real_7_fabricated_future_timestamps_scores_zero(self) -> None:
        real_listings = [
            item
            for item in MOCK_CATALOG
            if item.brand == "Comme des Garcons"
        ][:3]
        fabricated = [
            _make_listing(
                item_id=f"m9999999990{i}",
                created_timestamp=MOCK_ANCHOR_TIMESTAMP + 3600 * i,
            )
            for i in range(1, 8)
        ]
        hybrid_listings = real_listings + fabricated
        synapse = _make_synapse(
            listings=hybrid_listings,
            max_results=10,
            predicted_price_jpy=14200,
        )
        # Even if validator spot-checks only the 3 real listings, future timestamps trigger 0.0
        spot_checks = {item.item_id: _make_spot_check(item) for item in real_listings}
        result = score_response(synapse, spot_checks=spot_checks, actual_sold_price_jpy=14200)
        assert result.score == 0.0
        assert result.passed_gates is False
        assert result.gate_failure_reason == "future_timestamp:m99999999901"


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


class TestMercariHardening:
    """Verify Task 2 masking, status search filtering, and spot-check error classification."""

    def test_to_masked_sold_listing_omits_title_description_and_timestamp(self) -> None:
        sold_listing = _make_listing(
            item_id="m10000000003",
            title="COMME des GARCONS HOMME Striped Shirt S",
            brand="Comme des Garcons",
            category="Shirts",
            price_jpy=14200,
            status=ListingStatus.SOLD,
            created_timestamp=MOCK_ANCHOR_TIMESTAMP - 14400,
        )
        masked = to_masked_sold_listing(sold_listing)
        assert masked.brand == "Comme des Garcons"
        assert masked.category == "Shirts"
        assert masked.condition == ItemCondition.GOOD
        assert masked.size == "M"
        assert masked.title is None
        assert masked.description is None
        assert masked.listed_timestamp is None

    @pytest.mark.asyncio
    async def test_search_mock_filters_by_status(self) -> None:
        client = MercariClient(offline_mode=True)
        sold = await client.search(
            brand="Comme des Garcons", limit=20, status=ListingStatus.SOLD
        )
        on_sale = await client.search(
            brand="Comme des Garcons", limit=20, status=ListingStatus.ON_SALE
        )
        assert len(sold) >= 1
        assert all(item.status == ListingStatus.SOLD for item in sold)
        assert len(on_sale) >= 1
        assert all(item.status == ListingStatus.ON_SALE for item in on_sale)

    @pytest.mark.asyncio
    async def test_spot_check_url_distinguishes_404_vs_network_or_http_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = MercariClient(offline_mode=False, request_delay_s=0.0)
        item_id = "m10000000001"
        url = build_mercari_url(item_id)

        class _FakeMercapi:
            def __init__(self, behavior: str) -> None:
                self.behavior = behavior
                self._client = None

            async def item(self, _item_id: str) -> None:
                if self.behavior == "timeout":
                    raise TimeoutError("simulated timeout")
                if self.behavior == "http_503":
                    client._last_item_status[_item_id] = 503
                    return None
                if self.behavior == "http_404":
                    client._last_item_status[_item_id] = 404
                    return None
                return None

        monkeypatch.setattr(client, "_get_mercapi", lambda: _FakeMercapi("timeout"))
        timeout_res = await client.spot_check_url(url)
        assert timeout_res.exists is False
        assert timeout_res.check_error is True
        assert timeout_res.error == "network_error:TimeoutError"

        monkeypatch.setattr(client, "_get_mercapi", lambda: _FakeMercapi("http_503"))
        http_err_res = await client.spot_check_url(url)
        assert http_err_res.exists is False
        assert http_err_res.check_error is True
        assert http_err_res.error == "network_error:RuntimeError"

        monkeypatch.setattr(client, "_get_mercapi", lambda: _FakeMercapi("http_404"))
        not_found_res = await client.spot_check_url(url)
        assert not_found_res.exists is False
        assert not_found_res.check_error is False
        assert not_found_res.error == "not_found"


# ---------------------------------------------------------------------------
# V2 Commit-Reveal + Beat-the-Baseline forecast scoring
# ---------------------------------------------------------------------------

from subnet.protocol import (  # noqa: E402
    ForecastChallenge,
    ForecastItem,
    ItemForecast,
    ItemOutcome,
    PricingMode,
    compute_commitment_hash,
    compute_snapshot_hash,
)
from subnet.scoring import (  # noqa: E402
    ForecastScoringConfig,
    MinerForecastSubmission,
    score_forecast_submissions,
)

_V2_ITEM_IDS = [f"m2000000000{i}" for i in range(6)]
_V2_COHORT_ID = "v2-unit-cohort"
_V2_SOLD = {_V2_ITEM_IDS[0]: True, _V2_ITEM_IDS[1]: True, _V2_ITEM_IDS[2]: True}


def _v2_challenge() -> ForecastChallenge:
    items = [
        ForecastItem(
            item_id=item_id,
            url=build_mercari_url(item_id),
            title=f"Needles Track Pants {idx}",
            brand="Needles",
            category="Bottoms",
            condition=ItemCondition.GOOD,
            size="M",
            listed_price_jpy=10000 + idx * 1000,
            snapshot_timestamp=MOCK_ANCHOR_TIMESTAMP - 72 * 3600,
        )
        for idx, item_id in enumerate(_V2_ITEM_IDS)
    ]
    return ForecastChallenge(
        cohort_id=_V2_COHORT_ID,
        created_at=MOCK_ANCHOR_TIMESTAMP,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin="synthetic_simulation",
    )


def _v2_outcomes(challenge: ForecastChallenge) -> dict[str, ItemOutcome]:
    outcomes: dict[str, ItemOutcome] = {}
    for item in challenge.items:
        sold = _V2_SOLD.get(item.item_id, False)
        clearing = int(round(item.listed_price_jpy * 0.9)) if sold else item.listed_price_jpy
        outcomes[item.item_id] = ItemOutcome(
            item_id=item.item_id,
            sold_within_horizon=sold,
            clearing_price_jpy=clearing,
            resolved_at=MOCK_ANCHOR_TIMESTAMP + 1,
        )
    return outcomes


def _v2_baseline(challenge: ForecastChallenge) -> dict[str, tuple[float, int]]:
    """Public baseline: flat 50% sale probability, expected price == listed price."""
    return {item.item_id: (0.5, item.listed_price_jpy) for item in challenge.items}


def _v2_sub(
    hotkey: str,
    forecasts: list[ItemForecast],
    committed_at: int | None = 1000,
    salt: str | None = None,
) -> MinerForecastSubmission:
    use_salt = salt if salt is not None else f"salt-{hotkey}"
    return MinerForecastSubmission(
        miner_hotkey=hotkey,
        commitment_hash=compute_commitment_hash(_V2_COHORT_ID, hotkey, use_salt, forecasts),
        committed_at=committed_at,
        salt=use_salt,
        forecasts=forecasts,
    )


def _v2_informed_forecasts(
    challenge: ForecastChallenge,
    outcomes: dict[str, ItemOutcome],
    prob_hi: float = 0.8,
    prob_lo: float = 0.2,
    price_factor: float = 1.0,
) -> list[ItemForecast]:
    return [
        ItemForecast(
            item_id=item.item_id,
            sale_prob_72h=prob_hi if outcomes[item.item_id].sold_within_horizon else prob_lo,
            predicted_price_jpy=max(
                1, int(round(outcomes[item.item_id].clearing_price_jpy * price_factor))
            ),
        )
        for item in challenge.items
    ]


def _v2_baseline_forecasts(challenge: ForecastChallenge) -> list[ItemForecast]:
    return [
        ItemForecast(
            item_id=item.item_id,
            sale_prob_72h=0.5,
            predicted_price_jpy=item.listed_price_jpy,
        )
        for item in challenge.items
    ]


class TestForecastV2Scoring:
    """score_forecast_submissions: commit-reveal gates and Beat-the-Baseline skill."""

    def test_honest_beats_public_baseline_on_brier_and_mape(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        sub = _v2_sub("honest", _v2_informed_forecasts(challenge, outcomes))
        res = score_forecast_submissions(
            challenge, [sub], outcomes, _v2_baseline(challenge)
        )["honest"]
        assert res.passed_gates is True
        assert res.beat_baseline is True
        assert res.gate_failure_reason is None
        assert res.brier_score is not None and res.baseline_brier_score is not None
        assert res.brier_score < res.baseline_brier_score
        assert res.brier_skill is not None and res.brier_skill > 0.0
        assert res.price_mape is not None and res.baseline_price_mape is not None
        assert res.price_mape < res.baseline_price_mape
        assert res.price_skill is not None and res.price_skill > 0.0
        assert res.combined_skill is not None and res.combined_skill > 0.0
        assert 0.0 < res.score <= 1.0
        expected = min(1.0, res.combined_skill * ForecastScoringConfig().skill_scale)
        assert res.score == pytest.approx(round(expected, 6))

    def test_missing_commit(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        forecasts = _v2_informed_forecasts(challenge, outcomes)
        none_hash = MinerForecastSubmission(
            miner_hotkey="no-commit", commitment_hash=None, salt="s", forecasts=forecasts
        )
        blank_hash = MinerForecastSubmission(
            miner_hotkey="blank-commit", commitment_hash="  ", salt="s", forecasts=forecasts
        )
        results = score_forecast_submissions(
            challenge, [none_hash, blank_hash], outcomes, _v2_baseline(challenge)
        )
        for hotkey in ("no-commit", "blank-commit"):
            assert results[hotkey].score == 0.0
            assert results[hotkey].passed_gates is False
            assert results[hotkey].gate_failure_reason == "missing_commit"

    def test_missing_reveal(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        forecasts = _v2_informed_forecasts(challenge, outcomes)
        committed = _v2_sub("ghost", forecasts)
        no_reveal = committed.model_copy(update={"salt": None, "forecasts": []})
        no_forecasts = _v2_sub("empty", forecasts).model_copy(update={"forecasts": []})
        results = score_forecast_submissions(
            challenge, [no_reveal, no_forecasts], outcomes, _v2_baseline(challenge)
        )
        assert results["ghost"].gate_failure_reason == "missing_reveal"
        assert results["empty"].gate_failure_reason == "missing_reveal"
        assert results["ghost"].score == 0.0
        assert results["empty"].score == 0.0

    def test_invalid_commitment_hash_on_tampered_reveal(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        committed = _v2_informed_forecasts(challenge, outcomes, prob_hi=0.6, prob_lo=0.4)
        sub = _v2_sub("liar", committed)
        tampered = _v2_informed_forecasts(challenge, outcomes, prob_hi=0.99, prob_lo=0.01)
        tampered_sub = sub.model_copy(update={"forecasts": tampered})
        res = score_forecast_submissions(
            challenge, [tampered_sub], outcomes, _v2_baseline(challenge)
        )["liar"]
        assert res.score == 0.0
        assert res.passed_gates is False
        assert res.beat_baseline is False
        assert res.gate_failure_reason == "invalid_commitment_hash"

    def test_incomplete_forecasts(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        partial = _v2_informed_forecasts(challenge, outcomes)[:-2]
        # Hash is valid over the partial vector, but conclusive items are missing.
        sub = _v2_sub("partial", partial)
        res = score_forecast_submissions(
            challenge, [sub], outcomes, _v2_baseline(challenge)
        )["partial"]
        assert res.score == 0.0
        assert res.passed_gates is False
        assert res.gate_failure_reason == "incomplete_forecasts"

    def test_duplicate_commitment_copy_earliest_wins(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        vector = _v2_informed_forecasts(challenge, outcomes)
        original = _v2_sub("original", vector, committed_at=1000)
        clone = _v2_sub("clone", [f.model_copy() for f in vector], committed_at=2000)
        results = score_forecast_submissions(
            challenge, [clone, original], outcomes, _v2_baseline(challenge)
        )
        assert results["original"].beat_baseline is True
        assert results["original"].score > 0.0
        assert results["clone"].score == 0.0
        assert results["clone"].passed_gates is False
        assert results["clone"].gate_failure_reason == "duplicate_commitment_copy"

    def test_duplicate_commitment_copy_tie_and_missing_timestamp_zero_all(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        vector = _v2_informed_forecasts(challenge, outcomes)

        tied = score_forecast_submissions(
            challenge,
            [
                _v2_sub("tie-a", vector, committed_at=1500),
                _v2_sub("tie-b", [f.model_copy() for f in vector], committed_at=1500),
            ],
            outcomes,
            _v2_baseline(challenge),
        )
        for hotkey in ("tie-a", "tie-b"):
            assert tied[hotkey].score == 0.0
            assert tied[hotkey].gate_failure_reason == "duplicate_commitment_copy"

        untimed = score_forecast_submissions(
            challenge,
            [
                _v2_sub("ts-a", vector, committed_at=1000),
                _v2_sub("ts-b", [f.model_copy() for f in vector], committed_at=None),
            ],
            outcomes,
            _v2_baseline(challenge),
        )
        for hotkey in ("ts-a", "ts-b"):
            assert untimed[hotkey].score == 0.0
            assert untimed[hotkey].gate_failure_reason == "duplicate_commitment_copy"

    def test_below_or_equal_public_baseline_scores_zero(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        lazy = _v2_sub("lazy", _v2_baseline_forecasts(challenge))
        # Anti-informed: confidently wrong probabilities and prices.
        wrong = _v2_sub(
            "wrong",
            _v2_informed_forecasts(
                challenge, outcomes, prob_hi=0.1, prob_lo=0.9, price_factor=1.5
            ),
        )
        results = score_forecast_submissions(
            challenge, [lazy, wrong], outcomes, _v2_baseline(challenge)
        )
        lazy_res = results["lazy"]
        assert lazy_res.passed_gates is True
        assert lazy_res.beat_baseline is False
        assert lazy_res.gate_failure_reason == "below_or_equal_public_baseline"
        assert lazy_res.score == 0.0
        assert lazy_res.combined_skill == pytest.approx(0.0, abs=1e-9)
        assert results["wrong"].score == 0.0
        assert results["wrong"].beat_baseline is False
        assert results["wrong"].gate_failure_reason == "below_or_equal_public_baseline"
        assert results["wrong"].combined_skill is not None
        assert results["wrong"].combined_skill < 0.0

    def test_price_mape_denominator_floor_when_baseline_mape_is_zero(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        # Baseline predicts the exact clearing price (MAPE_base == 0.0).
        baseline = {
            item.item_id: (0.5, outcomes[item.item_id].clearing_price_jpy)
            for item in challenge.items
        }
        # Miner: sharp probabilities, but prices 2% above clearing for sold items.
        sub = _v2_sub(
            "floor",
            _v2_informed_forecasts(challenge, outcomes, price_factor=1.02),
        )
        res = score_forecast_submissions(challenge, [sub], outcomes, baseline)["floor"]
        assert res.baseline_price_mape == pytest.approx(0.0, abs=1e-12)
        assert res.price_mape == pytest.approx(0.02, abs=2e-3)
        # Floor 0.05 keeps the penalty bounded instead of dividing by 1e-6.
        assert res.price_skill is not None
        assert res.price_skill == pytest.approx(-res.price_mape / 0.05, abs=1e-9)
        assert res.price_skill > -1.0
        assert res.beat_baseline is True
        assert res.score > 0.0

        tiny_floor = ForecastScoringConfig(price_mape_denominator_floor=1e-6)
        res_tiny = score_forecast_submissions(
            challenge, [sub], outcomes, baseline, config=tiny_floor
        )["floor"]
        assert res_tiny.price_skill is not None and res_tiny.price_skill < -1000.0
        assert res_tiny.beat_baseline is False
        assert res_tiny.score == 0.0

    def test_require_positive_brier_skill_blocks_price_only_edge(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        # Slightly worse-than-baseline probabilities, but perfect clearing prices.
        sub = _v2_sub(
            "price-only",
            _v2_informed_forecasts(challenge, outcomes, prob_hi=0.4, prob_lo=0.6),
        )
        baseline = _v2_baseline(challenge)

        strict = score_forecast_submissions(challenge, [sub], outcomes, baseline)["price-only"]
        assert strict.brier_skill is not None and strict.brier_skill < 0.0
        assert strict.price_skill is not None and strict.price_skill > 0.0
        assert strict.combined_skill is not None and strict.combined_skill > 0.0
        assert strict.beat_baseline is False
        assert strict.score == 0.0
        assert strict.passed_gates is True
        assert strict.gate_failure_reason == "below_or_equal_public_baseline"

        lenient_cfg = ForecastScoringConfig(require_positive_brier_skill=False)
        lenient = score_forecast_submissions(
            challenge, [sub], outcomes, baseline, config=lenient_cfg
        )["price-only"]
        assert lenient.beat_baseline is True
        assert lenient.score > 0.0
        assert lenient.gate_failure_reason is None

    def test_scoring_is_deterministic(self) -> None:
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        subs = [
            _v2_sub("honest", _v2_informed_forecasts(challenge, outcomes)),
            _v2_sub("lazy", _v2_baseline_forecasts(challenge)),
        ]
        first = score_forecast_submissions(challenge, subs, outcomes, _v2_baseline(challenge))
        second = score_forecast_submissions(challenge, subs, outcomes, _v2_baseline(challenge))
        assert {k: v.model_dump() for k, v in first.items()} == {
            k: v.model_dump() for k, v in second.items()
        }


class TestForecastV21Hardening:
    """V2.1 jury hardening: PricingMode, squared-margin scoring, and Gate 2c near-duplicate."""

    def test_pricing_mode_defaults_and_snapshot_hash(self) -> None:
        challenge = _v2_challenge()
        assert challenge.pricing_mode == PricingMode.FIXED_PRICE
        assert all(item.pricing_mode == PricingMode.FIXED_PRICE for item in challenge.items)

        # Auction item mode alters canonical snapshot_hash while fixed_price keeps V2 compatibility.
        auction_items = [
            item.model_copy(update={"pricing_mode": PricingMode.AUCTION})
            for item in challenge.items
        ]
        assert compute_snapshot_hash(auction_items) != challenge.snapshot_hash

    def test_production_v2_config_values(self) -> None:
        cfg = ForecastScoringConfig.production_v2()
        assert cfg.brier_weight == 0.65
        assert cfg.price_weight == 0.35
        assert cfg.max_price_rel_error_cap == 1.0
        assert cfg.skill_scale == 6.25
        assert cfg.score_exponent == 2.0
        assert cfg.price_mape_denominator_floor == 0.05
        assert cfg.require_positive_brier_skill is True
        assert cfg.fixed_price_brier_only is True
        assert cfg.near_duplicate_l1_threshold == 0.005

    def test_fixed_price_vs_auction_weighting(self) -> None:
        cfg = ForecastScoringConfig.production_v2()
        fixed_challenge = _v2_challenge()
        outcomes = _v2_outcomes(fixed_challenge)
        baseline = _v2_baseline(fixed_challenge)

        # Good probabilities, terrible clearing prices (price_factor=1.5 -> negative price_skill).
        forecasts = _v2_informed_forecasts(
            fixed_challenge, outcomes, prob_hi=0.8, prob_lo=0.2, price_factor=1.5
        )
        sub = _v2_sub("miner-a", forecasts)

        # Fixed-price cohort uses 100% Brier skill while still logging price_skill diagnostically.
        fixed_res = score_forecast_submissions(
            fixed_challenge, [sub], outcomes, baseline, config=cfg
        )["miner-a"]
        assert fixed_res.price_skill is not None and fixed_res.price_skill < 0.0
        assert fixed_res.brier_skill is not None and fixed_res.brier_skill > 0.0
        assert fixed_res.combined_skill == pytest.approx(fixed_res.brier_skill)
        assert fixed_res.beat_baseline is True
        assert fixed_res.score > 0.0

        # Auction cohort (via challenge.pricing_mode) combines 0.65 * brier_skill + 0.35 * price_skill.
        auction_challenge = fixed_challenge.model_copy(
            update={"pricing_mode": PricingMode.AUCTION}
        )
        auction_res = score_forecast_submissions(
            auction_challenge, [sub], outcomes, baseline, config=cfg
        )["miner-a"]
        expected_combined = (
            0.65 * auction_res.brier_skill + 0.35 * auction_res.price_skill
        )
        assert auction_res.combined_skill == pytest.approx(expected_combined)
        assert auction_res.combined_skill < fixed_res.combined_skill

        # Explicit pricing_mode override (OFFER_NEGOTIATED) also enables price_skill weighting.
        offer_res = score_forecast_submissions(
            fixed_challenge,
            [sub],
            outcomes,
            baseline,
            config=cfg,
            pricing_mode=PricingMode.OFFER_NEGOTIATED,
        )["miner-a"]
        assert offer_res.combined_skill == pytest.approx(expected_combined)

    def test_squared_margin_separation(self) -> None:
        cfg = ForecastScoringConfig.production_v2()
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        baseline = _v2_baseline(challenge)

        # Modest miner (0.515 / 0.485) vs stronger miner (0.53 / 0.47):
        # both stay under skill cap (0.16), and ~1.97x skill ratio amplifies to ~3.88x score ratio.
        modest_forecasts = _v2_informed_forecasts(
            challenge, outcomes, prob_hi=0.515, prob_lo=0.485
        )
        stronger_forecasts = _v2_informed_forecasts(
            challenge, outcomes, prob_hi=0.530, prob_lo=0.470
        )
        results = score_forecast_submissions(
            challenge,
            [
                _v2_sub("modest", modest_forecasts, committed_at=1000),
                _v2_sub("stronger", stronger_forecasts, committed_at=1100),
            ],
            outcomes,
            baseline,
            config=cfg,
        )
        modest_res = results["modest"]
        stronger_res = results["stronger"]
        assert modest_res.beat_baseline is True
        assert stronger_res.beat_baseline is True
        assert modest_res.score == pytest.approx(
            round(min(1.0, modest_res.combined_skill * 6.25) ** 2.0, 6)
        )
        assert stronger_res.score == pytest.approx(
            round(min(1.0, stronger_res.combined_skill * 6.25) ** 2.0, 6)
        )
        skill_ratio = stronger_res.combined_skill / modest_res.combined_skill
        score_ratio = stronger_res.score / modest_res.score
        assert skill_ratio < 2.0
        assert score_ratio == pytest.approx(skill_ratio ** 2.0, rel=1e-4)
        assert score_ratio > 3.5

    def test_gate_2c_near_duplicate_copy_earliest_wins_and_distinct_survives(self) -> None:
        cfg = ForecastScoringConfig.production_v2()
        challenge = _v2_challenge()
        outcomes = _v2_outcomes(challenge)
        baseline = _v2_baseline(challenge)

        orig_forecasts = _v2_informed_forecasts(
            challenge, outcomes, prob_hi=0.80, prob_lo=0.20
        )
        # Copycat adds +/- 1e-4 probability jitter and perturbs prices by +10 JPY to bypass Gate 2b.
        copycat_forecasts = [
            ItemForecast(
                item_id=f.item_id,
                sale_prob_72h=round(
                    f.sale_prob_72h + (1e-4 if idx % 2 == 0 else -1e-4), 6
                ),
                predicted_price_jpy=f.predicted_price_jpy + 10,
            )
            for idx, f in enumerate(orig_forecasts)
        ]
        # Distinct model stays outside the 0.005 L1 threshold (0.04 apart per item).
        distinct_forecasts = _v2_informed_forecasts(
            challenge, outcomes, prob_hi=0.76, prob_lo=0.24
        )

        # Submit out of chronological order; committed_at=900 must keep credit.
        subs = [
            _v2_sub("copycat", copycat_forecasts, committed_at=1200),
            _v2_sub("distinct", distinct_forecasts, committed_at=1300),
            _v2_sub("original", orig_forecasts, committed_at=900),
        ]
        results = score_forecast_submissions(
            challenge, subs, outcomes, baseline, config=cfg
        )

        assert results["original"].passed_gates is True
        assert results["original"].beat_baseline is True
        assert results["original"].score > 0.0

        assert results["copycat"].passed_gates is False
        assert results["copycat"].beat_baseline is False
        assert results["copycat"].score == 0.0
        assert results["copycat"].gate_failure_reason == "near_duplicate_copy"

        assert results["distinct"].passed_gates is True
        assert results["distinct"].beat_baseline is True
        assert results["distinct"].score > 0.0

        # Untimed submission loses tie to timed submission; threshold=0.0 disables Gate 2c.
        untimed_res = score_forecast_submissions(
            challenge,
            [
                _v2_sub("untimed", copycat_forecasts, committed_at=None),
                _v2_sub("timed", orig_forecasts, committed_at=1000),
            ],
            outcomes,
            baseline,
            config=cfg,
        )
        assert untimed_res["timed"].score > 0.0
        assert untimed_res["untimed"].gate_failure_reason == "near_duplicate_copy"

        disabled_res = score_forecast_submissions(
            challenge,
            subs,
            outcomes,
            baseline,
            config=cfg.model_copy(update={"near_duplicate_l1_threshold": 0.0}),
        )
        assert disabled_res["copycat"].passed_gates is True
        assert disabled_res["copycat"].score > 0.0
