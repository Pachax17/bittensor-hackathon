"""Deterministic Option B scoring engine with hard anti-cheat elimination gates."""

from __future__ import annotations

import math
from typing import Mapping, Optional

from pydantic import BaseModel, Field

from subnet.mercari import SpotCheckResult, parse_item_id
from subnet.protocol import MercariListing, ResaleIntelligenceSynapse


class ScoringConfig(BaseModel):
    """Serializable scoring parameters for deterministic validator & rescore.py replay."""

    task1_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    task2_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    freshness_half_life_seconds: float = Field(default=7 * 24 * 3600, gt=0.0)
    price_tolerance_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    task2_max_relative_error: float = Field(default=1.0, gt=0.0)
    missing_timestamp_freshness: float = Field(default=0.25, ge=0.0, le=1.0)


class ScoringResult(BaseModel):
    """Auditable breakdown of a miner's Option B score."""

    score: float = Field(..., ge=0.0, le=1.0)
    passed_gates: bool
    gate_failure_reason: Optional[str] = None
    task1_score: float = Field(default=0.0, ge=0.0, le=1.0)
    task2_score: float = Field(default=0.0, ge=0.0, le=1.0)
    spot_check_accuracy: float = Field(default=0.0, ge=0.0, le=1.0)
    freshness_score: float = Field(default=0.0, ge=0.0, le=1.0)
    completeness_score: float = Field(default=0.0, ge=0.0, le=1.0)
    task2_relative_error: Optional[float] = None


def _zero_result(reason: str) -> ScoringResult:
    return ScoringResult(
        score=0.0,
        passed_gates=False,
        gate_failure_reason=reason,
    )


def _lookup_spot_check(
    listing: MercariListing,
    spot_checks: Mapping[str, SpotCheckResult],
) -> Optional[SpotCheckResult]:
    return spot_checks.get(listing.item_id) or spot_checks.get(listing.url)


def _check_hard_gates(
    synapse: ResaleIntelligenceSynapse,
    spot_checks: Mapping[str, SpotCheckResult],
    config: ScoringConfig,
) -> Optional[str]:
    """Return a failure reason string if any hard gate is violated, else None."""
    if not synapse.listings:
        return "empty_listings"

    query_brand = synapse.query_brand.strip().lower()
    checked_count = 0

    for listing in synapse.listings:
        parsed_id = parse_item_id(listing.url)
        if parsed_id != listing.item_id:
            return f"invalid_listing_url:{listing.item_id}"

        if query_brand:
            in_brand = query_brand in listing.brand.lower()
            in_title = query_brand in listing.title.lower()
            if not (in_brand or in_title):
                return f"off_topic_listing:{listing.item_id}"

        check = _lookup_spot_check(listing, spot_checks)
        if check is None:
            continue

        checked_count += 1
        if not check.exists:
            return f"spot_check_not_found:{listing.item_id}"
        if check.status != listing.status:
            return f"spot_check_status_mismatch:{listing.item_id}"
        if check.price_jpy is None or check.price_jpy <= 0:
            return f"spot_check_price_missing:{listing.item_id}"

        rel_diff = abs(check.price_jpy - listing.price_jpy) / check.price_jpy
        if rel_diff > config.price_tolerance_ratio:
            return f"spot_check_price_mismatch:{listing.item_id}"

    if spot_checks and checked_count == 0:
        return "no_spot_checked_listings_matched"

    return None


def _compute_freshness(
    listings: list[MercariListing],
    reference_timestamp: Optional[int],
    config: ScoringConfig,
) -> float:
    if not listings:
        return 0.0
    if reference_timestamp is None:
        return config.missing_timestamp_freshness

    scores: list[float] = []
    for item in listings:
        if item.created_timestamp is None:
            scores.append(config.missing_timestamp_freshness)
            continue
        age_seconds = max(0, reference_timestamp - item.created_timestamp)
        decay = math.exp(-age_seconds / config.freshness_half_life_seconds)
        scores.append(min(1.0, max(0.0, decay)))
    return sum(scores) / len(scores)


def _compute_task2_score(
    predicted_price_jpy: Optional[int],
    actual_sold_price_jpy: int,
    config: ScoringConfig,
) -> tuple[float, Optional[float]]:
    if predicted_price_jpy is None or predicted_price_jpy <= 0 or actual_sold_price_jpy <= 0:
        return 0.0, None
    rel_error = abs(predicted_price_jpy - actual_sold_price_jpy) / actual_sold_price_jpy
    score = max(0.0, 1.0 - (rel_error / config.task2_max_relative_error))
    return round(score, 6), round(rel_error, 6)


def score_response(
    synapse: ResaleIntelligenceSynapse,
    spot_checks: Mapping[str, SpotCheckResult],
    actual_sold_price_jpy: Optional[int] = None,
    reference_timestamp: Optional[int] = None,
    config: Optional[ScoringConfig] = None,
) -> ScoringResult:
    """Deterministically score a miner's Option B synapse response in [0.0, 1.0]."""
    cfg = config or ScoringConfig()
    ref_ts = reference_timestamp if reference_timestamp is not None else synapse.reference_timestamp

    gate_failure = _check_hard_gates(synapse, spot_checks, cfg)
    if gate_failure is not None:
        return _zero_result(gate_failure)

    # Deduplicate by item_id while preserving order for completeness & freshness.
    unique_listings: list[MercariListing] = []
    seen_ids: set[str] = set()
    for item in synapse.listings:
        if item.item_id not in seen_ids:
            seen_ids.add(item.item_id)
            unique_listings.append(item)

    checked_matches = sum(
        1 for item in unique_listings if _lookup_spot_check(item, spot_checks) is not None
    )
    spot_check_accuracy = 1.0 if checked_matches > 0 else 0.0
    freshness = _compute_freshness(unique_listings, ref_ts, cfg)
    completeness = min(1.0, len(unique_listings) / max(1, synapse.max_results))

    task1_score = round(
        0.5 * spot_check_accuracy + 0.3 * freshness + 0.2 * completeness,
        6,
    )

    has_task2 = synapse.masked_sold_item is not None and actual_sold_price_jpy is not None
    if has_task2 and actual_sold_price_jpy is not None:
        task2_score, rel_error = _compute_task2_score(
            synapse.predicted_price_jpy,
            actual_sold_price_jpy,
            cfg,
        )
        total_weight = cfg.task1_weight + cfg.task2_weight
        if total_weight <= 0:
            final_score = 0.0
        else:
            final_score = (
                cfg.task1_weight * task1_score + cfg.task2_weight * task2_score
            ) / total_weight
    else:
        task2_score = 0.0
        rel_error = None
        final_score = task1_score

    return ScoringResult(
        score=round(min(1.0, max(0.0, final_score)), 6),
        passed_gates=True,
        task1_score=task1_score,
        task2_score=task2_score,
        spot_check_accuracy=round(spot_check_accuracy, 6),
        freshness_score=round(freshness, 6),
        completeness_score=round(completeness, 6),
        task2_relative_error=rel_error,
    )
