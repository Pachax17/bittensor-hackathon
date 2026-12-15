"""B2B / Mekke.co HTTP Gateway backed by subnet miners, PublicBaseline, and CohortStore."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3
import statistics
import time
from typing import Any, AsyncIterator, Optional

from fastapi import Body, FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
import httpx
from pydantic import BaseModel, Field
import uvicorn

from subnet.baseline import BaselineBucketStats, PublicBaseline, default_baseline
from subnet.cohort_store import (
    CHRONOLOGICAL_TRAIN_FRACTION,
    MIN_CHRONOLOGICAL_SPLIT_RECORDS,
    CohortStore,
    _parse_iso_epoch,
    normalize_brand_slug,
)
from subnet.dashboard import render_dashboard_html
from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MercariClient,
    build_mercari_url,
    normalize_condition,
)
from subnet.miner import (
    HonestTrainCalibrator,
    MinerMode,
    PublicFeaturePriors,
    _estimate_honest_item_forecast,
    compute_v2_forecasts,
    default_feature_priors,
    estimate_fair_price_jpy,
    load_public_feature_priors,
)
import subnet.protocol as protocol
from subnet.protocol import (
    ForecastChallenge,
    ForecastItem,
    ItemCondition,
    ItemForecast,
    ItemOutcome,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
    compute_commitment_hash,
    compute_outcome_snapshot_hash,
    compute_snapshot_hash,
)
from subnet.rescore import audit_log_file
from subnet.scoring import (
    ForecastScoringConfig,
    MinerForecastSubmission,
    matches_brand,
    normalize_brand_text,
    resolve_brand_key,
    score_forecast_submissions,
)
from subnet.validator import normalize_weights

DEFAULT_CANONICAL_CATEGORIES: tuple[str, ...] = (
    "Outerwear",
    "Tops",
    "Shirts",
    "Knitwear",
    "Bottoms",
    "Footwear",
    "Bags",
    "Accessories",
    "Other",
)

SUPPORTED_BRANDS: tuple[str, ...] = (
    "Undercover",
    "Issey Miyake",
    "Comme des Garcons",
    "Yohji Yamamoto",
    "Tornado Mart",
    "Number Nine",
    "Kapital",
    "Junya Watanabe",
    "Lgb",
    "Miu Miu",
    "Mastermind",
    "Ann Demeulemeester",
)

_DEFAULT_DB_PATH = Path("data/cohorts.db")
_DEFAULT_CALIBRATION_PATH = Path("data/miner_nlp_calibration.json")
_DEFAULT_PRIORS_PATH = Path("data/public_feature_priors.json")

CONDITION_OPTIONS: tuple[tuple[str, str], ...] = (
    (ItemCondition.NEW.value, "New (新品、未使用)"),
    (ItemCondition.LIKE_NEW.value, "Like new (未使用に近い)"),
    (ItemCondition.GOOD.value, "Good (目立った傷や汚れなし)"),
    (ItemCondition.FAIR.value, "Fair (やや傷や汚れあり)"),
    (ItemCondition.POOR.value, "Poor (全体的に状態が悪い)"),
)

SELLS_FAST_THRESHOLD = 0.45

_CONDITION_PROB_ADJUSTMENT: dict[ItemCondition, float] = {
    ItemCondition.NEW: 0.06,
    ItemCondition.LIKE_NEW: 0.03,
    ItemCondition.GOOD: 0.0,
    ItemCondition.FAIR: -0.04,
    ItemCondition.POOR: -0.08,
    ItemCondition.UNKNOWN: -0.01,
}


def get_canonical_categories() -> list[str]:
    """Return canonical Mekke categories from protocol (or standard 9-category fallback)."""
    raw = getattr(protocol, "CANONICAL_CATEGORIES", DEFAULT_CANONICAL_CATEGORIES)
    return [getattr(item, "value", str(item)) for item in raw]


def _normalize_category_input(raw: Optional[str]) -> Optional[str]:
    """Normalize a category string using protocol.normalize_category_label when available."""
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    normalizer = getattr(protocol, "normalize_category_label", None)
    if callable(normalizer):
        normalized = normalizer(cleaned)
        if normalized:
            return str(normalized)
    for cat in get_canonical_categories():
        if cat.lower() == cleaned.lower():
            return cat
    return cleaned


def synthesize_item_title(
    title: Optional[str],
    brand: str,
    category: str,
    size: Optional[str] = None,
) -> str:
    """Return cleaned title or auto-synthesize '<brand> <category>' when omitted."""
    if title and title.strip():
        return title.strip()
    base = f"{brand.strip()} {category.strip()}".strip()
    if size and size.strip():
        return f"{base} ({size.strip()})"
    return base


class CategoriesResponse(BaseModel):
    """Canonical garment categories and item conditions supported by the gateway."""

    categories: list[str]
    conditions: list[str]
    brands: list[str]


class ResaleSearchRequest(BaseModel):
    """B2B search query for Mercari Japan resale listings & liquidity metrics."""

    brand: str = Field(..., min_length=1)
    category: Optional[str] = None
    limit: int = Field(default=50, ge=1, le=500)


class AuditRunRequest(BaseModel):
    """Optional parameters for POST /audit/run."""

    cohort_size: Optional[int] = Field(default=None, ge=1, le=500)
    seed: Optional[int] = None


class ResaleSearchMetrics(BaseModel):
    """Aggregated market intelligence metrics for a brand/category."""

    total_listings: int
    on_sale_count: int
    sold_count: int
    sell_through_ratio: float
    median_price_jpy: Optional[int] = None
    median_sold_price_jpy: Optional[int] = None
    median_listed_price_jpy: Optional[int] = None
    min_price_jpy: Optional[int] = None
    max_price_jpy: Optional[int] = None


class ResaleSearchResponse(BaseModel):
    """Response payload for POST /resale/search."""

    source: str
    brand: str
    category: Optional[str] = None
    listings: list[MercariListing]
    metrics: ResaleSearchMetrics


class ResaleEstimateRequest(BaseModel):
    """Request payload for POST /resale/estimate and POST /resale/predict."""

    title: Optional[str] = Field(
        default=None,
        description="Optional listing title; auto-synthesized as '<brand> <category>' when omitted.",
    )
    brand: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    condition: ItemCondition = Field(default=ItemCondition.GOOD)
    size: Optional[str] = None
    description: Optional[str] = None
    listed_price_jpy: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional asking price in JPY used to compute mispricing & 72h sell probability.",
    )


class ResaleEstimateResponse(BaseModel):
    """Response payload for POST /resale/estimate and POST /resale/predict."""

    source: str
    synthesized_title: str
    predicted_price_jpy: int
    fair_price_jpy: int
    sale_prob_72h: float = Field(..., ge=0.0, le=1.0)
    sells_fast: bool
    baseline_sale_prob_72h: float = Field(..., ge=0.0, le=1.0)
    baseline_price_jpy: int
    data_origin: str
    confidence: float = Field(..., ge=0.0, le=1.0)
    pricing_method: str
    comparable_count: int
    comparables: list[MercariListing]


def compute_search_metrics(listings: list[MercariListing]) -> ResaleSearchMetrics:
    """Compute median/min/max JPY prices and sell-through ratio for listings."""
    total = len(listings)
    if total == 0:
        return ResaleSearchMetrics(
            total_listings=0,
            on_sale_count=0,
            sold_count=0,
            sell_through_ratio=0.0,
        )

    sold_prices = [item.price_jpy for item in listings if item.status == ListingStatus.SOLD]
    on_sale_prices = [item.price_jpy for item in listings if item.status != ListingStatus.SOLD]
    sold_count = len(sold_prices)
    on_sale_count = total - sold_count
    prices = [item.price_jpy for item in listings]
    return ResaleSearchMetrics(
        total_listings=total,
        on_sale_count=on_sale_count,
        sold_count=sold_count,
        sell_through_ratio=round(sold_count / total, 4),
        median_price_jpy=int(round(statistics.median(prices))),
        median_sold_price_jpy=int(round(statistics.median(sold_prices))) if sold_prices else None,
        median_listed_price_jpy=int(round(statistics.median(on_sale_prices))) if on_sale_prices else None,
        min_price_jpy=min(prices),
        max_price_jpy=max(prices),
    )


def _open_sqlite_readonly(db_path: Path) -> Optional[sqlite3.Connection]:
    """Open an existing SQLite DB strictly in read-only URI mode."""
    if not db_path.exists() or not db_path.is_file():
        return None
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _brand_matches_sqlite_value(query_brand: str, db_brand: str) -> bool:
    """Case-insensitive and underscore/space-insensitive brand match against SQLite values."""
    q_norm = normalize_brand_text(query_brand)
    d_norm = normalize_brand_text(db_brand)
    if not q_norm or not d_norm:
        return False
    if q_norm == d_norm:
        return True
    q_slug = normalize_brand_slug(query_brand)
    d_slug = normalize_brand_slug(db_brand)
    if q_slug and d_slug and q_slug.lower() == d_slug.lower():
        return True
    q_key = resolve_brand_key(query_brand)
    d_key = resolve_brand_key(db_brand)
    if q_key and d_key and q_key == d_key:
        return True
    return matches_brand(query_brand, db_brand)


def _search_sqlite_cohorts(
    db_path: Path,
    brand: str,
    category: Optional[str],
    limit: int,
) -> Optional[tuple[str, list[MercariListing], ResaleSearchMetrics]]:
    """Query historical_lifecycle read-only for matching brand rows and corpus-wide liquidity metrics."""
    conn = _open_sqlite_readonly(db_path)
    if conn is None:
        return None
    try:
        distinct_rows = conn.execute(
            "SELECT DISTINCT brand FROM historical_lifecycle WHERE brand IS NOT NULL"
        ).fetchall()
        matching_brands = [
            str(r["brand"])
            for r in distinct_rows
            if _brand_matches_sqlite_value(brand, str(r["brand"]))
        ]
        if not matching_brands:
            return None

        placeholders = ", ".join("?" for _ in matching_brands)
        where_parts = [f"brand IN ({placeholders})"]
        params: list[Any] = list(matching_brands)
        if category:
            where_parts.append("LOWER(category) = LOWER(?)")
            params.append(category)
        where_sql = " AND ".join(where_parts)

        agg_rows = conn.execute(
            f"""
            SELECT sold_within_72h, listed_price_jpy, clearing_price_jpy, data_origin
            FROM historical_lifecycle
            WHERE {where_sql}
            """,
            params,
        ).fetchall()
        if not agg_rows:
            return None

        all_prices: list[int] = []
        sold_prices: list[int] = []
        listed_prices: list[int] = []
        sold_count = 0
        origins: set[str] = set()
        for row in agg_rows:
            is_sold = int(row["sold_within_72h"] or 0) == 1
            listed_p = int(row["listed_price_jpy"] or 0)
            clearing_p = int(row["clearing_price_jpy"] or listed_p)
            effective_p = clearing_p if (is_sold and clearing_p > 0) else listed_p
            if effective_p > 0:
                all_prices.append(effective_p)
            if listed_p > 0:
                listed_prices.append(listed_p)
            if is_sold:
                sold_count += 1
                if clearing_p > 0:
                    sold_prices.append(clearing_p)
            if row["data_origin"]:
                origins.add(str(row["data_origin"]))

        total = len(agg_rows)
        on_sale_count = total - sold_count
        metrics = ResaleSearchMetrics(
            total_listings=total,
            on_sale_count=on_sale_count,
            sold_count=sold_count,
            sell_through_ratio=round(sold_count / total, 4) if total else 0.0,
            median_price_jpy=int(round(statistics.median(all_prices))) if all_prices else None,
            median_sold_price_jpy=int(round(statistics.median(sold_prices))) if sold_prices else None,
            median_listed_price_jpy=int(round(statistics.median(listed_prices))) if listed_prices else None,
            min_price_jpy=min(all_prices) if all_prices else None,
            max_price_jpy=max(all_prices) if all_prices else None,
        )

        item_rows = conn.execute(
            f"""
            SELECT source_item_id, brand, category, title, condition, size,
                   listed_price_jpy, sold_within_72h, clearing_price_jpy, first_seen_at
            FROM historical_lifecycle
            WHERE {where_sql}
            ORDER BY COALESCE(first_seen_at, '') DESC, source_item_id DESC
            LIMIT ?
            """,
            [*params, int(limit)],
        ).fetchall()

        listings: list[MercariListing] = []
        for row in item_rows:
            item_id = str(row["source_item_id"])
            is_sold = int(row["sold_within_72h"] or 0) == 1
            status = ListingStatus.SOLD if is_sold else ListingStatus.ON_SALE
            listed_p = int(row["listed_price_jpy"] or 0)
            clearing_p = int(row["clearing_price_jpy"] or listed_p)
            price_jpy = clearing_p if (is_sold and clearing_p > 0) else listed_p
            if price_jpy <= 0:
                continue
            item_brand = str(row["brand"] or brand)
            item_cat = str(row["category"] or "Other")
            listings.append(
                MercariListing(
                    item_id=item_id,
                    url=build_mercari_url(item_id),
                    title=str(row["title"] or f"{item_brand} {item_cat}"),
                    brand=item_brand,
                    category=item_cat,
                    condition=normalize_condition(row["condition"]),
                    price_jpy=price_jpy,
                    status=status,
                    created_timestamp=_parse_iso_epoch(
                        row["first_seen_at"], MOCK_ANCHOR_TIMESTAMP
                    ),
                    size=row["size"],
                )
            )

        source = "neon_production" if "neon_production" in origins else "cohort_store"
        return source, listings, metrics
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _load_baseline_context(
    db_path: Path,
    baseline_path: Path,
    offline_mode: bool,
) -> tuple[PublicBaseline, dict[str, Any], str]:
    """Load PublicBaseline + CohortStore aggregate history counts (never exposes secrets)."""
    store = CohortStore(db_path=db_path)
    try:
        records = store.load_historical_records()
        lifecycle_stats = store.get_lifecycle_stats()
    finally:
        store.close()

    neon_count = sum(1 for r in records if str(r.get("data_origin") or "") == "neon_production")
    synthetic_count = sum(
        1 for r in records if str(r.get("data_origin") or "") == "synthetic_simulation"
    )
    other_count = len(records) - neon_count - synthetic_count

    baseline: Optional[PublicBaseline] = None
    if baseline_path.exists() and baseline_path.is_file():
        try:
            baseline = PublicBaseline.load_json(baseline_path)
        except Exception:  # noqa: BLE001
            baseline = None

    if baseline is None:
        if records:
            src = "neon_production" if neon_count > 0 else "empirical_sqlite"
            baseline = PublicBaseline.fit_from_records(records, source=src)
        else:
            baseline = default_baseline()

    if neon_count > 0 or baseline.source == "neon_production":
        data_origin = "neon_production"
    elif not offline_mode:
        data_origin = "live_mercari"
    else:
        data_origin = "synthetic_simulation"

    history_summary = {
        "total_historical_records": len(records),
        "neon_production_items": neon_count,
        "synthetic_items": synthetic_count,
        "other_items": other_count,
        "sold_72h_count": lifecycle_stats["sold_72h_count"],
        "overall_sale_rate_72h": lifecycle_stats["overall_sale_rate_72h"],
        "brands_count": lifecycle_stats["brands_count"],
        "earliest_first_seen": lifecycle_stats["earliest_first_seen"],
        "latest_first_seen": lifecycle_stats["latest_first_seen"],
    }
    return baseline, history_summary, data_origin


def _build_baseline_stats_payload(
    db_path: Path,
    baseline_path: Path,
    offline_mode: bool,
) -> dict[str, Any]:
    """Build sanitized GET /baseline/stats summary payload."""
    baseline, history_summary, data_origin = _load_baseline_context(
        db_path=db_path,
        baseline_path=baseline_path,
        offline_mode=offline_mode,
    )

    brand_buckets: list[BaselineBucketStats] = [
        bucket
        for key, bucket in baseline.buckets.items()
        if key.endswith("::*") and key != "*::*"
    ]
    brand_buckets.sort(key=lambda b: (b.total, b.sold_72h), reverse=True)

    category_buckets: list[BaselineBucketStats] = [
        bucket
        for key, bucket in baseline.buckets.items()
        if key.startswith("*::") and key != "*::*"
    ]
    category_buckets.sort(key=lambda b: (b.total, b.sold_72h), reverse=True)

    return {
        "baseline_source": baseline.source,
        "fitted_at": baseline.fitted_at,
        "laplace_m": baseline.laplace_m,
        "global_sale_rate_72h": baseline.global_sale_rate_72h,
        "global_median_price_jpy": baseline.global_median_price_jpy,
        "total_records": baseline.total_records,
        "buckets_count": len(baseline.buckets),
        "data_origin": data_origin,
        "history": history_summary,
        "top_brands": [
            {
                "brand": b.key.split("::", 1)[0].title(),
                "bucket_key": b.key,
                "total": b.total,
                "sold_72h": b.sold_72h,
                "sale_rate_72h": b.sale_rate_72h,
                "median_price_jpy": b.median_price_jpy,
                "median_clearing_ratio": b.median_clearing_ratio,
            }
            for b in brand_buckets[:10]
        ],
        "top_categories": [
            {
                "category": b.key.split("::", 1)[1],
                "bucket_key": b.key,
                "total": b.total,
                "sold_72h": b.sold_72h,
                "sale_rate_72h": b.sale_rate_72h,
                "median_price_jpy": b.median_price_jpy,
                "median_clearing_ratio": b.median_clearing_ratio,
            }
            for b in category_buckets[:10]
        ],
    }


def _estimate_72h_sale_prob(
    baseline_prob: float,
    fair_price_jpy: int,
    baseline_price_jpy: int,
    listed_price_jpy: Optional[int],
    condition: ItemCondition,
) -> float:
    """Estimate 72h sale probability from mispricing ratio and condition tier."""
    ref_asking = listed_price_jpy if listed_price_jpy and listed_price_jpy > 0 else baseline_price_jpy
    mispricing = (fair_price_jpy - ref_asking) / max(fair_price_jpy, 1)
    bounded_mispricing = max(-0.6, min(0.6, mispricing))
    cond_adj = _CONDITION_PROB_ADJUSTMENT.get(condition, 0.0)
    prob = baseline_prob + 0.45 * bounded_mispricing + cond_adj
    return round(max(0.05, min(0.95, prob)), 4)


async def _query_miners_predict_first(
    miner_urls: list[str],
    payload: dict[str, Any],
    timeout_s: float = 5.0,
) -> Optional[tuple[str, dict[str, Any]]]:
    """Try V2 POST /predict on configured miners before falling back to V1 /query."""
    if not miner_urls:
        return None
    async with httpx.AsyncClient(timeout=timeout_s) as http_client:
        for url in miner_urls:
            try:
                resp = await http_client.post(
                    f"{url.rstrip('/')}/predict",
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict) and (
                    data.get("fair_price_jpy") is not None
                    or data.get("predicted_price_jpy") is not None
                ):
                    return url, data
            except Exception:  # noqa: BLE001
                continue
    return None


async def _query_miners_first(
    miner_urls: list[str],
    synapse: ResaleIntelligenceSynapse,
    timeout_s: float = 5.0,
) -> Optional[tuple[str, ResaleIntelligenceSynapse]]:
    if not miner_urls:
        return None
    async with httpx.AsyncClient(timeout=timeout_s) as http_client:
        for url in miner_urls:
            try:
                resp = await http_client.post(
                    f"{url.rstrip('/')}/query",
                    json=synapse.model_dump(mode="json"),
                )
                resp.raise_for_status()
                parsed = ResaleIntelligenceSynapse.model_validate(resp.json())
                if parsed.listings or parsed.predicted_price_jpy is not None:
                    return url, parsed
            except Exception:  # noqa: BLE001
                continue
    return None


def _find_latest_log_file(log_dirs: list[Path]) -> Optional[Path]:
    """Return the most recently modified validator-*.jsonl across configured directories."""
    candidates: list[Path] = []
    for directory in log_dirs:
        if directory.exists() and directory.is_dir():
            candidates.extend(directory.glob("validator-*.jsonl"))
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime, p.name))


def _infer_v2_mode_label(entry: dict[str, Any]) -> str:
    """Infer a concise role label (honest/tabular/baseline/jitter_copycat/liar) from a forecast_v2 log entry."""
    explicit = entry.get("mode")
    if explicit:
        return str(explicit)
    hotkey = str(entry.get("miner_hotkey") or "").lower()
    url = str(entry.get("miner_url") or "").lower()
    for candidate in ("honest", "tabular", "baseline", "jitter_copycat", "copycat", "liar"):
        if candidate in hotkey or candidate in url:
            return candidate
    sr = entry.get("scoring_result") or {}
    reason = str(sr.get("gate_failure_reason") or "")
    if sr.get("beat_baseline"):
        return "honest"
    if reason == "below_or_equal_public_baseline":
        return "baseline"
    if reason == "near_duplicate_copy":
        return "jitter_copycat"
    if reason == "duplicate_commitment_copy":
        return "copycat"
    if reason in ("invalid_commitment_hash", "missing_reveal", "incomplete_forecasts"):
        return "liar"
    return "miner"


def _build_audit_summary(log_path: Path) -> dict[str, Any]:
    """Run deterministic rescore audit on log_path and summarize the latest round (V1 or forecast_v2)."""
    rounds, miner_evals, mismatches = audit_log_file(log_path)

    last_record: Optional[dict[str, Any]] = None
    with log_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                last_record = json.loads(stripped)

    latest_round: Optional[dict[str, Any]] = None
    schema_version = "v1"
    data_origin: Optional[str] = None

    if last_record is not None:
        schema_version = str(last_record.get("schema_version") or "v1")
        weights = last_record.get("weights", []) or []

        if schema_version == "forecast_v2":
            challenge = last_record.get("challenge") or {}
            data_origin = str(
                last_record.get("data_origin")
                or challenge.get("data_origin")
                or "synthetic_simulation"
            )
            miners_summary: list[dict[str, Any]] = []
            for idx, entry in enumerate(last_record.get("miners", [])):
                sr = entry.get("scoring_result") or {}
                hotkey = entry.get("miner_hotkey") or sr.get("miner_hotkey") or f"miner-{idx}"
                weight_val = entry.get("weight")
                if weight_val is None and idx < len(weights):
                    weight_val = weights[idx]
                miners_summary.append(
                    {
                        "uid": entry.get("uid", idx),
                        "miner_hotkey": hotkey,
                        "mode": _infer_v2_mode_label(entry),
                        "url": entry.get("miner_url") or f"hotkey:{hotkey}",
                        "score": sr.get("score", 0.0),
                        "passed_gates": sr.get("passed_gates", False),
                        "beat_baseline": sr.get("beat_baseline", False),
                        "gate_failure_reason": sr.get("gate_failure_reason"),
                        "brier_score": sr.get("brier_score"),
                        "baseline_brier_score": sr.get("baseline_brier_score"),
                        "brier_skill": sr.get("brier_skill"),
                        "price_mape": sr.get("price_mape"),
                        "baseline_price_mape": sr.get("baseline_price_mape"),
                        "price_skill": sr.get("price_skill"),
                        "combined_skill": sr.get("combined_skill"),
                        "commitment_verified": entry.get("commitment_verified"),
                        "latency_ms": entry.get("latency_ms"),
                        "weight": weight_val,
                    }
                )
            latest_round = {
                "schema_version": "forecast_v2",
                "timestamp": last_record.get("timestamp"),
                "round_index": last_record.get("round_id"),
                "netuid": last_record.get("netuid"),
                "cohort_id": challenge.get("cohort_id"),
                "snapshot_hash": challenge.get("snapshot_hash"),
                "cohort_size": len(challenge.get("items") or []),
                "data_origin": data_origin,
                "pricing_mode": last_record.get("pricing_mode") or challenge.get("pricing_mode"),
                "onchain_set_weights": last_record.get("onchain_set_weights"),
                "offline_mode": data_origin == "synthetic_simulation",
                "weights": weights,
                "miners": miners_summary,
            }
        else:
            offline_flag = bool(last_record.get("offline_mode", True))
            data_origin = "synthetic_simulation" if offline_flag else "live_mercari"
            miners_summary = []
            for entry in last_record.get("miners", []):
                sr = entry.get("scoring_result") or {}
                req = entry.get("request_synapse") or {}
                miners_summary.append(
                    {
                        "uid": entry.get("uid"),
                        "url": entry.get("miner_url"),
                        "query_brand": req.get("query_brand") or last_record.get("query_brand"),
                        "score": sr.get("score", 0.0),
                        "task1_score": sr.get("task1_score", 0.0),
                        "task2_score": sr.get("task2_score", 0.0),
                        "passed_gates": sr.get("passed_gates", False),
                        "gate_failure_reason": sr.get("gate_failure_reason"),
                        "latency_ms": entry.get("latency_ms"),
                        "collusion_flagged": bool(entry.get("collusion_flagged", False)),
                        "weight": entry.get("weight"),
                    }
                )
            latest_round = {
                "schema_version": "v1",
                "timestamp": last_record.get("timestamp"),
                "round_index": last_record.get("round_id"),
                "data_origin": data_origin,
                "offline_mode": offline_flag,
                "weights": weights,
                "miners": miners_summary,
            }

    return {
        "found": True,
        "schema_version": schema_version,
        "data_origin": data_origin,
        "file": str(log_path),
        "rounds": rounds,
        "miner_evals": miner_evals,
        "mismatches": mismatches,
        "latest_round": latest_round,
    }


async def _run_v2_dashboard_round(
    db_path: Path,
    baseline_path: Path,
    offline_mode: bool,
    cohort_size_override: Optional[int] = None,
    seed_override: Optional[int] = None,
) -> dict[str, Any]:
    """Execute a V2.1 Commit-Reveal + Beat-the-Baseline round across 5 competing miner modes."""
    baseline, _, _ = _load_baseline_context(
        db_path=db_path,
        baseline_path=baseline_path,
        offline_mode=offline_mode,
    )
    now_ts = int(time.time())
    cohort_id = f"dashboard-{now_ts}"
    seed = int(seed_override) if seed_override is not None else (now_ts % 100000)

    store = CohortStore(db_path=db_path)
    try:
        holdout_rows = store.load_chronological_split(
            split="holdout", data_origin="neon_production"
        )
        if not holdout_rows:
            holdout_rows = store.load_chronological_split(split="holdout")
        holdout_count = len(holdout_rows)
        if cohort_size_override is not None:
            target_size = (
                min(int(cohort_size_override), max(1, holdout_count))
                if holdout_count > 0
                else int(cohort_size_override)
            )
        else:
            target_size = min(200, max(1, holdout_count)) if holdout_count > 0 else 48
        items_raw, outcomes_raw, data_origin = store.sample_resolved_backtest_cohort(
            cohort_id=cohort_id,
            size=target_size,
            seed=seed,
        )
    finally:
        store.close()

    items = [ForecastItem.model_validate(raw) for raw in items_raw]
    challenge = ForecastChallenge(
        cohort_id=cohort_id,
        created_at=now_ts,
        horizon_hours=72.0,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin=data_origin,
    )
    outcomes = {raw["item_id"]: ItemOutcome.model_validate(raw) for raw in outcomes_raw}

    baseline_estimates: dict[str, tuple[float, int]] = {}
    for item in items:
        est = baseline.predict_item(
            item.brand,
            item.category,
            listed_price_jpy=item.listed_price_jpy,
        )
        baseline_estimates[item.item_id] = (est.sale_prob_72h, est.expected_price_jpy)

    is_default_db = db_path.resolve() == _DEFAULT_DB_PATH.resolve()
    calibrator = (
        HonestTrainCalibrator.from_json(_DEFAULT_CALIBRATION_PATH)
        if is_default_db and _DEFAULT_CALIBRATION_PATH.exists()
        else None
    )
    if calibrator is None:
        calibrator = HonestTrainCalibrator.from_sqlite(db_path)
    priors = (
        load_public_feature_priors(_DEFAULT_PRIORS_PATH)
        if is_default_db and _DEFAULT_PRIORS_PATH.exists()
        else (PublicFeaturePriors.from_sqlite(db_path) or default_feature_priors())
    )

    async with MercariClient(offline_mode=offline_mode) as val_client:
        honest_forecasts = await compute_v2_forecasts(
            challenge=challenge,
            mode=MinerMode.HONEST,
            baseline=baseline,
            client=val_client,
            calibrator=calibrator,
        )

    tabular_forecasts = await compute_v2_forecasts(
        challenge=challenge,
        mode=MinerMode.TABULAR,
        baseline=baseline,
        priors=priors,
    )

    baseline_forecasts = await compute_v2_forecasts(
        challenge=challenge,
        mode=MinerMode.BASELINE,
        baseline=baseline,
    )

    # Jitter-copycat copies honest probabilities with +-1e-4 jitter at a later committed_at -> 0.0 (near_duplicate_copy).
    jitter_copycat_forecasts: list[ItemForecast] = []
    for f in honest_forecasts:
        digest = hashlib.sha256(f"{challenge.cohort_id}|{f.item_id}".encode("utf-8")).digest()
        sign = 1.0 if (digest[0] & 1) == 0 else -1.0
        candidate = f.sale_prob_72h + sign * 1e-4
        if candidate > 1.0 or candidate < 0.0:
            candidate = f.sale_prob_72h - sign * 1e-4
        jitter_copycat_forecasts.append(
            ItemForecast(
                item_id=f.item_id,
                sale_prob_72h=round(min(1.0, max(0.0, candidate)), 6),
                predicted_price_jpy=f.predicted_price_jpy,
            )
        )

    # Liar miner commits honest forecasts under one hash then tampers revealed values -> 0.0 (invalid_commitment_hash).
    liar_committed_forecasts = [f.model_copy(deep=True) for f in honest_forecasts]
    liar_revealed_forecasts = [
        ItemForecast(
            item_id=f.item_id,
            sale_prob_72h=0.95,
            predicted_price_jpy=max(1000, int(round(f.predicted_price_jpy * 1.4))),
        )
        for f in honest_forecasts
    ]

    # Honest commits strictly earlier than jitter_copycat so Gate 2c preserves honest and zeros the copycat.
    specs = [
        ("honest", "5HonestMinerForecastV2Hotkey111111111111111", "salt-honest", now_ts + 1, honest_forecasts, honest_forecasts),
        ("tabular", "5TabularMinerPublicPriorsV2Hotkey2222222222", "salt-tab", now_ts + 2, tabular_forecasts, tabular_forecasts),
        ("baseline", "5BaselineMinerLazyCopyV2Hotkey33333333333333", "salt-base", now_ts + 3, baseline_forecasts, baseline_forecasts),
        ("jitter_copycat", "5JitterCopycatMinerV2Hotkey4444444444444444", "salt-jcopy", now_ts + 4, jitter_copycat_forecasts, jitter_copycat_forecasts),
        ("liar", "5LiarMinerTamperedRevealV2Hotkey555555555555", "salt-liar", now_ts + 5, liar_committed_forecasts, liar_revealed_forecasts),
    ]

    rng = random.Random(seed)
    submissions: list[MinerForecastSubmission] = []
    miner_meta: list[tuple[int, str, str, float]] = []
    for idx, (mode_name, hotkey, salt, committed_at, commit_vec, reveal_vec) in enumerate(specs):
        commit_hash = compute_commitment_hash(
            challenge.cohort_id,
            hotkey,
            salt,
            commit_vec,
        )
        submissions.append(
            MinerForecastSubmission(
                miner_hotkey=hotkey,
                commitment_hash=commit_hash,
                committed_at=committed_at,
                salt=salt,
                forecasts=reveal_vec,
            )
        )
        miner_meta.append((idx, mode_name, hotkey, round(rng.uniform(4.2, 24.5), 2)))

    cfg = ForecastScoringConfig.production_v2()
    results_by_hotkey = score_forecast_submissions(
        challenge=challenge,
        submissions=submissions,
        outcomes=outcomes,
        baseline_estimates=baseline_estimates,
        config=cfg,
        pricing_mode=challenge.pricing_mode,
    )
    scores = [results_by_hotkey[sub.miner_hotkey].score for sub in submissions]
    weights = normalize_weights(scores)

    miner_entries: list[dict[str, Any]] = []
    for (uid, mode_name, hotkey, latency_ms), sub, weight in zip(
        miner_meta, submissions, weights
    ):
        recomputed = compute_commitment_hash(
            challenge.cohort_id,
            hotkey,
            sub.salt or "",
            sub.forecasts,
        )
        miner_entries.append(
            {
                "uid": uid,
                "mode": mode_name,
                "miner_hotkey": hotkey,
                "miner_url": f"http://miner-{mode_name}",
                "latency_ms": latency_ms,
                "submission": sub.model_dump(mode="json"),
                "commitment_verified": recomputed == sub.commitment_hash,
                "scoring_result": results_by_hotkey[hotkey].model_dump(mode="json"),
                "weight": weight,
            }
        )

    outcome_snapshot_hash = compute_outcome_snapshot_hash(list(outcomes.values()))
    return {
        "schema_version": "forecast_v2",
        "round_id": 0,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data_origin": data_origin,
        "pricing_mode": challenge.pricing_mode.value,
        "outcome_snapshot_hash": outcome_snapshot_hash,
        "challenge": challenge.model_dump(mode="json"),
        "baseline_estimates": {
            item_id: {
                "sale_prob_72h": est[0],
                "expected_price_jpy": est[1],
            }
            for item_id, est in baseline_estimates.items()
        },
        "outcomes": {
            item_id: outcome.model_dump(mode="json")
            for item_id, outcome in outcomes.items()
        },
        "scoring_config": cfg.model_dump(mode="json"),
        "miners": miner_entries,
        "weights": weights,
    }


_SAFE_SUBNET_META_KEYS: tuple[str, ...] = (
    "netuid",
    "my_nets",
    "created_at",
    "block",
    "block_hash",
    "extrinsic",
    "extrinsic_id",
    "explorer_url",
    "network",
)


def _read_corpus_summary(db_path: Path, offline_mode: bool) -> dict[str, Any]:
    """Read 80/20 split and brand counts from SQLite strictly read-only."""
    conn = _open_sqlite_readonly(db_path)
    if conn is None:
        return {
            "total_records": 0,
            "train_records": 0,
            "holdout_records": 0,
            "brands_count": 0,
            "data_origin": "synthetic_simulation" if offline_mode else "live_mercari",
        }
    try:
        total_row = conn.execute("SELECT COUNT(*) FROM historical_lifecycle").fetchone()
        total_records = int(total_row[0]) if total_row is not None else 0
        brand_rows = conn.execute(
            "SELECT DISTINCT brand FROM historical_lifecycle WHERE brand IS NOT NULL"
        ).fetchall()
        brands = {
            normalize_brand_text(str(r["brand"]))
            for r in brand_rows
            if normalize_brand_text(str(r["brand"]))
        }
        origin_rows = conn.execute(
            "SELECT DISTINCT data_origin FROM historical_lifecycle WHERE data_origin IS NOT NULL"
        ).fetchall()
        origins = {str(r["data_origin"]) for r in origin_rows}
        if "neon_production" in origins:
            data_origin = "neon_production"
        elif origins:
            data_origin = next(iter(sorted(origins)))
        else:
            data_origin = "synthetic_simulation" if offline_mode else "live_mercari"

        if total_records < MIN_CHRONOLOGICAL_SPLIT_RECORDS:
            train_records = total_records
            holdout_records = 0
        else:
            split_idx = max(
                1,
                min(total_records - 1, int(total_records * CHRONOLOGICAL_TRAIN_FRACTION)),
            )
            train_records = split_idx
            holdout_records = total_records - split_idx

        return {
            "total_records": total_records,
            "train_records": train_records,
            "holdout_records": holdout_records,
            "brands_count": len(brands),
            "data_origin": data_origin,
        }
    except sqlite3.Error:
        return {
            "total_records": 0,
            "train_records": 0,
            "holdout_records": 0,
            "brands_count": 0,
            "data_origin": "synthetic_simulation" if offline_mode else "live_mercari",
        }
    finally:
        conn.close()


def _summarize_log_dir(log_dir: Path) -> dict[str, Any]:
    """Summarize the newest validator-*.jsonl log file in log_dir via deterministic rescore."""
    latest_path = _find_latest_log_file([log_dir])
    if latest_path is None:
        return {"found": False, "mismatches": 0}
    summary = _build_audit_summary(latest_path)
    latest_round = summary.get("latest_round") or {}
    return {
        "found": True,
        "file": summary.get("file"),
        "schema_version": summary.get("schema_version"),
        "rounds": summary.get("rounds", 0),
        "miner_evals": summary.get("miner_evals", 0),
        "mismatches": summary.get("mismatches", 0),
        "timestamp": latest_round.get("timestamp"),
        "netuid": latest_round.get("netuid"),
        "cohort_id": latest_round.get("cohort_id"),
        "cohort_size": latest_round.get("cohort_size"),
        "data_origin": latest_round.get("data_origin") or summary.get("data_origin"),
        "pricing_mode": latest_round.get("pricing_mode"),
        "onchain_set_weights": latest_round.get("onchain_set_weights"),
        "weights": latest_round.get("weights", []),
        "miners": latest_round.get("miners", []),
    }


def _build_network_status_payload(
    db_path: Path,
    offline_mode: bool,
    configured_miners: list[str],
    subnet_created_path: Path = Path("logs/testnet_subnet_created.json"),
    testnet_log_dir: Path = Path("logs/testnet"),
    demo_log_dir: Path = Path("logs/demo"),
) -> dict[str, Any]:
    """Build sanitized offline GET /network/status summary (never runs RPC or reads secrets)."""
    creation_record: dict[str, Any] = {}
    if subnet_created_path.exists() and subnet_created_path.is_file():
        try:
            raw_meta = json.loads(subnet_created_path.read_text(encoding="utf-8"))
            if isinstance(raw_meta, dict):
                creation_record = {
                    key: raw_meta[key]
                    for key in _SAFE_SUBNET_META_KEYS
                    if key in raw_meta
                }
        except (OSError, ValueError):
            creation_record = {}

    latest_testnet_round = _summarize_log_dir(testnet_log_dir)
    latest_demo_round = _summarize_log_dir(demo_log_dir)
    corpus = _read_corpus_summary(db_path=db_path, offline_mode=offline_mode)

    netuid = creation_record.get("netuid")
    if netuid is None and latest_testnet_round.get("found"):
        netuid = latest_testnet_round.get("netuid")
    if netuid is None and subnet_created_path.exists():
        netuid = 722

    return {
        "netuid": netuid,
        "network": creation_record.get("network") or ("testnet" if netuid is not None else None),
        "subnet_registration": creation_record or None,
        "latest_testnet_round": latest_testnet_round,
        "latest_demo_round": latest_demo_round,
        "corpus": corpus,
        "offline_mode": offline_mode,
        "configured_miners_count": len(configured_miners),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _render_dashboard_html(
    offline_mode: bool,
    miner_count: int = 0,
    categories: Optional[list[str]] = None,
    data_origin: str = "synthetic_simulation",
) -> str:
    """Render editorial Mekke.co-inspired Resale Intelligence Console HTML."""
    return render_dashboard_html(
        offline_mode=offline_mode,
        miner_count=miner_count,
        categories=categories or get_canonical_categories(),
        brands=list(SUPPORTED_BRANDS),
        conditions=list(CONDITION_OPTIONS),
        data_origin=data_origin,
    )


def create_gateway_app(
    miner_urls: Optional[list[str]] = None,
    offline_mode: bool = True,
    log_dirs: Optional[list[Path]] = None,
    db_path: Optional[Path] = None,
    baseline_path: Optional[Path] = None,
) -> FastAPI:
    """Create the FastAPI B2B / Mekke.co gateway application."""
    env_miners = [
        item.strip()
        for item in os.getenv("SUBNET_MINER_URLS", "").split(",")
        if item.strip()
    ]
    configured_miners = miner_urls if miner_urls is not None else env_miners
    configured_log_dirs = (
        list(log_dirs) if log_dirs is not None else [Path("logs"), Path("logs/demo")]
    )
    configured_db_path = db_path if db_path is not None else Path("data/cohorts.db")
    configured_baseline_path = (
        baseline_path if baseline_path is not None else Path("data/public_baseline.json")
    )
    client = MercariClient(offline_mode=offline_mode)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with client:
            yield

    app = FastAPI(
        title="Mekke.co Resale Intelligence Gateway",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.miner_urls = configured_miners
    app.state.offline_mode = offline_mode
    app.state.log_dirs = configured_log_dirs
    app.state.db_path = configured_db_path
    app.state.baseline_path = configured_baseline_path
    app.state.client = client

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        _, _, data_origin = _load_baseline_context(
            db_path=app.state.db_path,
            baseline_path=app.state.baseline_path,
            offline_mode=app.state.offline_mode,
        )
        return HTMLResponse(
            content=_render_dashboard_html(
                offline_mode=app.state.offline_mode,
                miner_count=len(app.state.miner_urls),
                categories=get_canonical_categories(),
                data_origin=data_origin,
            )
        )

    @app.get("/categories", response_model=CategoriesResponse)
    async def list_categories() -> CategoriesResponse:
        return CategoriesResponse(
            categories=get_canonical_categories(),
            conditions=[val for val, _ in CONDITION_OPTIONS],
            brands=list(SUPPORTED_BRANDS),
        )

    @app.get("/baseline/stats")
    async def baseline_stats() -> dict[str, Any]:
        return _build_baseline_stats_payload(
            db_path=app.state.db_path,
            baseline_path=app.state.baseline_path,
            offline_mode=app.state.offline_mode,
        )

    @app.get("/audit/latest")
    async def audit_latest() -> dict[str, Any]:
        latest_path = _find_latest_log_file(app.state.log_dirs)
        if latest_path is None:
            return {
                "found": False,
                "mismatches": 0,
                "message": "No validator logs found yet. Run ./scripts/demo.sh or trigger a V2 round below.",
            }
        return _build_audit_summary(latest_path)

    @app.post("/audit/run")
    async def audit_run(
        req: Optional[AuditRunRequest] = Body(default=None),
        cohort_size: Optional[int] = Query(default=None, ge=1, le=500),
    ) -> dict[str, Any]:
        log_dir = app.state.log_dirs[0] if app.state.log_dirs else Path("logs/demo")
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "validator-dashboard.jsonl"
        effective_size = cohort_size if cohort_size is not None else (req.cohort_size if req else None)
        effective_seed = req.seed if req else None
        record = await _run_v2_dashboard_round(
            db_path=app.state.db_path,
            baseline_path=app.state.baseline_path,
            offline_mode=app.state.offline_mode,
            cohort_size_override=effective_size,
            seed_override=effective_seed,
        )
        log_path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        return _build_audit_summary(log_path)

    @app.get("/network/status")
    async def network_status() -> dict[str, Any]:
        return _build_network_status_payload(
            db_path=app.state.db_path,
            offline_mode=app.state.offline_mode,
            configured_miners=app.state.miner_urls,
        )

    @app.get("/health")
    async def health() -> dict[str, object]:
        _, _, data_origin = _load_baseline_context(
            db_path=app.state.db_path,
            baseline_path=app.state.baseline_path,
            offline_mode=app.state.offline_mode,
        )
        return {
            "status": "ok",
            "offline_mode": app.state.offline_mode,
            "configured_miners": app.state.miner_urls,
            "data_origin": data_origin,
        }

    @app.post("/resale/search", response_model=ResaleSearchResponse)
    async def resale_search(req: ResaleSearchRequest) -> ResaleSearchResponse:
        cleaned_brand = req.brand.strip()
        cleaned_category = _normalize_category_input(req.category)
        if app.state.miner_urls:
            synapse = ResaleIntelligenceSynapse(
                query_brand=cleaned_brand,
                query_category=cleaned_category,
                max_results=min(50, req.limit),
                reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            )
            miner_hit = await _query_miners_first(app.state.miner_urls, synapse)
            if miner_hit is not None:
                miner_url, parsed = miner_hit
                listings = parsed.listings[: req.limit]
                return ResaleSearchResponse(
                    source=f"miner:{miner_url}",
                    brand=cleaned_brand,
                    category=cleaned_category,
                    listings=listings,
                    metrics=compute_search_metrics(listings),
                )

        if not app.state.offline_mode:
            try:
                live_listings = await app.state.client.search(
                    brand=cleaned_brand,
                    category=cleaned_category,
                    limit=req.limit,
                )
                if live_listings:
                    return ResaleSearchResponse(
                        source="mercari_live",
                        brand=cleaned_brand,
                        category=cleaned_category,
                        listings=live_listings,
                        metrics=compute_search_metrics(live_listings),
                    )
            except Exception:  # noqa: BLE001
                pass

        sqlite_hit = _search_sqlite_cohorts(
            db_path=app.state.db_path,
            brand=cleaned_brand,
            category=cleaned_category,
            limit=req.limit,
        )
        if sqlite_hit is not None:
            sqlite_source, listings, metrics = sqlite_hit
            return ResaleSearchResponse(
                source=sqlite_source,
                brand=cleaned_brand,
                category=cleaned_category,
                listings=listings,
                metrics=metrics,
            )

        listings = await app.state.client.search(
            brand=cleaned_brand,
            category=cleaned_category,
            limit=req.limit,
        )
        return ResaleSearchResponse(
            source="mercari_offline" if app.state.offline_mode else "mercari_live",
            brand=cleaned_brand,
            category=cleaned_category,
            listings=listings,
            metrics=compute_search_metrics(listings),
        )

    async def _run_prediction(req: ResaleEstimateRequest) -> ResaleEstimateResponse:
        resolved_category = _normalize_category_input(req.category) or req.category.strip()
        effective_title = synthesize_item_title(
            title=req.title,
            brand=req.brand,
            category=resolved_category,
            size=req.size,
        )
        baseline, _, default_origin = _load_baseline_context(
            db_path=app.state.db_path,
            baseline_path=app.state.baseline_path,
            offline_mode=app.state.offline_mode,
        )
        baseline_est = baseline.predict_item(
            req.brand.strip(),
            resolved_category,
            listed_price_jpy=req.listed_price_jpy,
        )
        baseline_prob = baseline_est.sale_prob_72h
        baseline_price = baseline_est.expected_price_jpy

        masked = MaskedSoldListing(
            title=effective_title,
            brand=req.brand.strip(),
            category=resolved_category,
            condition=req.condition,
            size=req.size.strip() if req.size and req.size.strip() else None,
            description=req.description,
        )
        comparables = await app.state.client.search(
            brand=req.brand.strip(),
            category=None,
            limit=20,
        )

        predict_hit = await _query_miners_predict_first(
            app.state.miner_urls,
            {
                "title": effective_title,
                "brand": req.brand.strip(),
                "category": resolved_category,
                "condition": req.condition.value,
                "size": masked.size,
                "listed_price_jpy": req.listed_price_jpy or baseline_price,
            },
        )

        sale_prob_72h: Optional[float] = None
        data_origin = default_origin

        if predict_hit is not None:
            miner_url, p_data = predict_hit
            fair_price = int(
                p_data.get("fair_price_jpy") or p_data.get("predicted_price_jpy")
            )
            if p_data.get("sale_prob_72h") is not None:
                sale_prob_72h = round(
                    max(0.0, min(1.0, float(p_data["sale_prob_72h"]))),
                    4,
                )
            if p_data.get("baseline_sale_prob_72h") is not None:
                baseline_prob = round(
                    max(0.0, min(1.0, float(p_data["baseline_sale_prob_72h"]))),
                    4,
                )
            if p_data.get("baseline_price_jpy") is not None:
                baseline_price = int(p_data["baseline_price_jpy"])
            if p_data.get("data_origin"):
                data_origin = str(p_data["data_origin"])
            method = "subnet_miner_predict_v2"
            source = f"miner:{miner_url}"
        else:
            synapse = ResaleIntelligenceSynapse(
                query_brand=req.brand.strip(),
                query_category=resolved_category,
                max_results=10,
                reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
                masked_sold_item=masked,
            )
            miner_hit = await _query_miners_first(app.state.miner_urls, synapse)
            if miner_hit is not None and miner_hit[1].predicted_price_jpy is not None:
                miner_url, parsed = miner_hit
                fair_price = parsed.predicted_price_jpy
                method = "subnet_miner_oracle"
                source = f"miner:{miner_url}"
                if parsed.listings:
                    comparables = parsed.listings
            else:
                fair_price, method = estimate_fair_price_jpy(masked, comparables)
                source = "mercari_offline" if app.state.offline_mode else "mercari_live"

        if sale_prob_72h is None:
            sale_prob_72h = _estimate_72h_sale_prob(
                baseline_prob=baseline_prob,
                fair_price_jpy=fair_price,
                baseline_price_jpy=baseline_price,
                listed_price_jpy=req.listed_price_jpy,
                condition=req.condition,
            )

        confidence = min(0.95, round(0.4 + 0.1 * min(len(comparables), 5), 2))
        return ResaleEstimateResponse(
            source=source,
            synthesized_title=effective_title,
            predicted_price_jpy=fair_price,
            fair_price_jpy=fair_price,
            sale_prob_72h=sale_prob_72h,
            sells_fast=sale_prob_72h >= SELLS_FAST_THRESHOLD,
            baseline_sale_prob_72h=baseline_prob,
            baseline_price_jpy=baseline_price,
            data_origin=data_origin,
            confidence=confidence,
            pricing_method=method,
            comparable_count=len(comparables),
            comparables=comparables[:5],
        )

    @app.post("/resale/estimate", response_model=ResaleEstimateResponse)
    async def resale_estimate(req: ResaleEstimateRequest) -> ResaleEstimateResponse:
        return await _run_prediction(req)

    @app.post("/resale/predict", response_model=ResaleEstimateResponse)
    async def resale_predict(req: ResaleEstimateRequest) -> ResaleEstimateResponse:
        return await _run_prediction(req)

    return app


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke.co B2B Resale Intelligence Gateway")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host.")
    parser.add_argument("--port", type=int, default=8080, help="Bind port.")
    parser.add_argument(
        "--miners",
        nargs="*",
        default=None,
        help="Optional miner URLs to query before falling back to local calibration.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=Path("data/cohorts.db"),
        help="Path to SQLite CohortStore database.",
    )
    parser.add_argument(
        "--baseline-path",
        type=Path,
        default=Path("data/public_baseline.json"),
        help="Path to fitted PublicBaseline JSON.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic offline Mercari catalog (default).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Use live Mercari HTTP API.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    offline_mode = not args.live
    app = create_gateway_app(
        miner_urls=args.miners,
        offline_mode=offline_mode,
        db_path=args.db_path,
        baseline_path=args.baseline_path,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
