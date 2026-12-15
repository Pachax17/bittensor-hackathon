"""Mekke Resale Intelligence Miner (FastAPI HTTP server + behavior modes)."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
import hashlib
import inspect
import ipaddress
import json
import math
from pathlib import Path
import secrets
import sqlite3
import statistics
import threading
import time
from typing import Any, AsyncIterator, Mapping, Optional, Sequence

import bittensor as bt
from fastapi import FastAPI, HTTPException, Request
import httpx
from pydantic import BaseModel, Field, ValidationError
import uvicorn

from subnet.baseline import PublicBaseline, default_baseline
from subnet.cohort_store import (
    CHRONOLOGICAL_TRAIN_FRACTION,
    MIN_CHRONOLOGICAL_SPLIT_RECORDS,
    verify_challenge_signature,
)
import subnet.mercari as _mercari_mod
from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MOCK_CATALOG,
    MercariClient,
    build_mercari_url,
    parse_item_id,
)
from subnet.protocol import (
    ForecastChallenge,
    ForecastCommitRequest,
    ForecastCommitResponse,
    ForecastItem,
    ForecastRevealRequest,
    ForecastRevealResponse,
    ItemCondition,
    ItemForecast,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
    compute_commitment_hash,
    compute_snapshot_hash,
)
from subnet.scoring import (
    is_generic_unknown_brand,
    matches_brand,
    normalize_brand_text,
    resolve_brand_key,
)


class MinerMode(str, Enum):
    """Supported miner behavior modes for localnet & adversary proofs."""

    HONEST = "honest"
    TABULAR = "tabular"
    BASELINE = "baseline"
    COPYCAT = "copycat"
    JITTER_COPYCAT = "jitter_copycat"
    LIAR = "liar"
    # Backward-compatible V1 aliases
    WEAK = "weak"
    RANDOM = "random"


def _canonical_v2_mode(mode: MinerMode) -> MinerMode:
    """Map legacy V1 modes (weak/random) to V2 forecast modes (baseline/copycat)."""
    if mode == MinerMode.WEAK:
        return MinerMode.BASELINE
    if mode == MinerMode.RANDOM:
        return MinerMode.COPYCAT
    return mode


def _parse_miner_mode(value: str) -> MinerMode:
    """Parse CLI --mode value, mapping legacy weak->baseline and random->copycat."""
    cleaned = value.strip().lower()
    if cleaned == "weak":
        return MinerMode.BASELINE
    if cleaned == "random":
        return MinerMode.COPYCAT
    try:
        return MinerMode(cleaned)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid miner mode '{value}'; expected honest, tabular, baseline, "
            "copycat, jitter_copycat, liar, weak, or random."
        ) from exc


def load_public_baseline(baseline_path: Optional[str | Path] = None) -> PublicBaseline:
    """Load PublicBaseline from disk when available, else return cold-start default priors."""
    target = Path(baseline_path) if baseline_path is not None else Path("data/public_baseline.json")
    if target.exists() and target.is_file():
        return PublicBaseline.load_json(target)
    return default_baseline()


def _logit(prob: float) -> float:
    clamped = min(1.0 - 1e-6, max(1e-6, float(prob)))
    return math.log(clamped / (1.0 - clamped))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


PRICE_TIERS: tuple[tuple[str, int, Optional[int]], ...] = (
    ("under_5k", 0, 5000),
    ("5k_10k", 5000, 10000),
    ("10k_20k", 10000, 20000),
    ("20k_40k", 20000, 40000),
    ("40k_100k", 40000, 100000),
    ("over_100k", 100000, None),
)

_DEFAULT_CALIBRATION_PATH = Path("data/miner_nlp_calibration.json")
_DEFAULT_PRIORS_PATH = Path("data/public_feature_priors.json")
_DEFAULT_DB_PATH = Path("data/cohorts.db")


def _price_tier_key(price_jpy: Optional[int]) -> str:
    """Bucket a JPY price into a canonical discrete price tier."""
    if price_jpy is None or price_jpy <= 0:
        return "10k_20k"
    for name, lo, hi in PRICE_TIERS:
        if price_jpy >= lo and (hi is None or price_jpy < hi):
            return name
    return "over_100k"


def _brand_candidates(brand: str) -> list[str]:
    """Return ordered canonical brand lookup candidates."""
    candidates: list[str] = []
    for cand in (normalize_brand_text(brand), resolve_brand_key(brand)):
        if cand and cand not in candidates:
            candidates.append(cand)
    return candidates


def _lookup_brand_entry(mapping: Mapping[str, Any], brand: str) -> Any:
    for cand in _brand_candidates(brand):
        if cand in mapping:
            return mapping[cand]
    return None


def _quantiles_jpy(sorted_prices: list[int]) -> tuple[int, int, int]:
    """Return (q25, median, q75) from a non-empty sorted list of integer JPY prices."""
    n = len(sorted_prices)
    q25 = int(sorted_prices[n // 4])
    med = int(sorted_prices[n // 2])
    q75 = int(sorted_prices[(3 * n) // 4])
    return q25, med, q75


def _read_rec_field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _load_chronological_train_rows_sqlite(resolved: Path) -> list[dict[str, Any]]:
    """Read strictly the first 80% chronological rows from SQLite in read-only mode."""
    uri = f"file:{resolved.as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        total_row = conn.execute("SELECT COUNT(*) FROM historical_lifecycle").fetchone()
        total_n = int(total_row[0]) if total_row is not None else 0
        if total_n < MIN_CHRONOLOGICAL_SPLIT_RECORDS:
            return []
        split_idx = max(1, min(total_n - 1, int(total_n * CHRONOLOGICAL_TRAIN_FRACTION)))
        rows = conn.execute(
            """
            SELECT brand, category, title, condition, size,
                   listed_price_jpy, sold_within_72h, clearing_price_jpy,
                   first_seen_at, data_origin
            FROM historical_lifecycle
            ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC
            LIMIT ?
            """,
            (split_idx,),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


class PublicFeaturePriors(BaseModel):
    """Anonymized numeric-only aggregate priors fitted strictly on the 80% train split."""

    schema_version: str = "public_feature_priors_v1"
    source: str = "default"
    generated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    train_records: int = Field(default=0, ge=0)
    global_stats: dict[str, Any] = Field(default_factory=dict)
    brands: dict[str, dict[str, Any]] = Field(default_factory=dict)
    conditions: dict[str, dict[str, Any]] = Field(default_factory=dict)
    price_tiers: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @classmethod
    def fit_from_records(
        cls,
        records: Sequence[Mapping[str, Any]],
        source: str = "empirical",
    ) -> "PublicFeaturePriors":
        """Fit anonymized numeric aggregates from chronological train-split records."""
        valid: list[dict[str, Any]] = []
        for rec in records:
            norm_brand = normalize_brand_text(str(_read_rec_field(rec, "brand", "") or ""))
            listed = int(_read_rec_field(rec, "listed_price_jpy", 0) or 0)
            if not norm_brand or listed <= 0:
                continue
            clearing = int(_read_rec_field(rec, "clearing_price_jpy", listed) or listed)
            sold = 1 if int(_read_rec_field(rec, "sold_within_72h", 0) or 0) == 1 else 0
            cond = str(_read_rec_field(rec, "condition", "unknown") or "unknown").strip().lower()
            valid.append(
                {
                    "brand": norm_brand,
                    "listed": listed,
                    "clearing": max(1, clearing),
                    "sold": sold,
                    "condition": cond,
                    "tier": _price_tier_key(listed),
                }
            )

        if not valid:
            return default_feature_priors()

        n = len(valid)
        recent_cut = max(0, min(n - 1, int(n * 0.75)))
        recent_rows = valid[recent_cut:]

        global_sr = sum(r["sold"] for r in valid) / n
        recent_global_sr = sum(r["sold"] for r in recent_rows) / max(1, len(recent_rows))
        global_logit = _logit(global_sr)

        all_prices = sorted(r["listed"] for r in valid)
        g_q25, g_med, g_q75 = _quantiles_jpy(all_prices)
        g_ratios = [
            min(1.20, max(0.30, r["clearing"] / r["listed"]))
            for r in valid
            if r["sold"] == 1 and r["listed"] > 0
        ]
        g_ratio = round(float(statistics.median(g_ratios)), 6) if g_ratios else 0.96

        by_brand: dict[str, list[dict[str, Any]]] = {}
        by_brand_recent: dict[str, list[int]] = {}
        by_cond: dict[str, list[int]] = {}
        by_tier: dict[str, list[int]] = {}

        for idx, r in enumerate(valid):
            by_brand.setdefault(r["brand"], []).append(r)
            if idx >= recent_cut:
                by_brand_recent.setdefault(r["brand"], []).append(r["sold"])
            by_cond.setdefault(r["condition"], []).append(r["sold"])
            by_tier.setdefault(r["tier"], []).append(r["sold"])

        brands_out: dict[str, dict[str, Any]] = {}
        for b_key in sorted(by_brand):
            rows = by_brand[b_key]
            cnt = len(rows)
            sold_cnt = sum(r["sold"] for r in rows)
            prices = sorted(r["listed"] for r in rows)
            q25, med, q75 = _quantiles_jpy(prices)
            rec_ys = by_brand_recent.get(b_key, [])
            rec_sr = (sum(rec_ys) + 15.0 * recent_global_sr) / (len(rec_ys) + 15.0)
            ratios = [
                min(1.20, max(0.30, r["clearing"] / r["listed"]))
                for r in rows
                if r["sold"] == 1 and r["listed"] > 0
            ]
            med_ratio = round(float(statistics.median(ratios)), 6) if ratios else g_ratio
            brands_out[b_key] = {
                "count": cnt,
                "sold_72h": sold_cnt,
                "sell_rate_72h": round(sold_cnt / cnt, 6),
                "recent_sell_rate_72h": round(rec_sr, 6),
                "median_price_jpy": med,
                "q25_price_jpy": q25,
                "q75_price_jpy": q75,
                "iqr_price_jpy": max(1, q75 - q25),
                "median_clearing_ratio": med_ratio,
            }

        conditions_out: dict[str, dict[str, Any]] = {}
        for c_key in sorted(by_cond):
            ys = by_cond[c_key]
            cnt = len(ys)
            sold_cnt = sum(ys)
            smoothed = (sold_cnt + 25.0 * global_sr) / (cnt + 25.0)
            conditions_out[c_key] = {
                "count": cnt,
                "sold_72h": sold_cnt,
                "sell_rate_72h": round(sold_cnt / cnt, 6),
                "logit_adjustment": round(_logit(smoothed) - global_logit, 6),
            }

        price_tiers_out: dict[str, dict[str, Any]] = {}
        for tier_name, lo, hi in PRICE_TIERS:
            ys = by_tier.get(tier_name, [])
            cnt = len(ys)
            sold_cnt = sum(ys)
            smoothed = (sold_cnt + 25.0 * global_sr) / (cnt + 25.0)
            price_tiers_out[tier_name] = {
                "min_jpy": lo,
                "max_jpy": hi,
                "count": cnt,
                "sold_72h": sold_cnt,
                "sell_rate_72h": round(sold_cnt / cnt, 6) if cnt else round(global_sr, 6),
                "logit_adjustment": round(_logit(smoothed) - global_logit, 6) if cnt else 0.0,
            }

        return cls(
            source=source,
            train_records=n,
            global_stats={
                "sell_rate_72h": round(global_sr, 6),
                "recent_sell_rate_72h": round(recent_global_sr, 6),
                "median_price_jpy": g_med,
                "q25_price_jpy": g_q25,
                "q75_price_jpy": g_q75,
                "iqr_price_jpy": max(1, g_q75 - g_q25),
                "median_clearing_ratio": g_ratio,
            },
            brands=brands_out,
            conditions=conditions_out,
            price_tiers=price_tiers_out,
        )

    @classmethod
    def from_sqlite(cls, db_path: str | Path) -> Optional["PublicFeaturePriors"]:
        """Fit anonymized priors strictly from the 80% chronological train split of SQLite."""
        raw = str(db_path).strip() if db_path is not None else ""
        if not raw or raw == ":memory:":
            return None
        target = Path(raw)
        if not target.exists() or not target.is_file():
            return None
        rows = _load_chronological_train_rows_sqlite(target.resolve())
        if not rows:
            return None
        origins = {str(r.get("data_origin") or "empirical") for r in rows}
        source = "neon_production" if "neon_production" in origins else next(iter(origins))
        return cls.fit_from_records(rows, source=source)

    def save_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        return target

    @classmethod
    def load_json(cls, path: str | Path) -> "PublicFeaturePriors":
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def predict_item_tabular(
        self,
        brand: str,
        condition: ItemCondition | str,
        listed_price_jpy: Optional[int],
    ) -> tuple[float, int]:
        """Predict (sale_prob_72h, predicted_price_jpy) using ONLY anonymized numeric priors."""
        g_sr = float(self.global_stats.get("sell_rate_72h", 0.50))
        g_recent = float(self.global_stats.get("recent_sell_rate_72h", g_sr))
        g_med = int(self.global_stats.get("median_price_jpy", 18000))
        g_iqr = max(1000, int(self.global_stats.get("iqr_price_jpy", 15000)))
        g_ratio = float(self.global_stats.get("median_clearing_ratio", 0.96))

        b_entry = _lookup_brand_entry(self.brands, brand)
        if isinstance(b_entry, Mapping):
            cnt = int(b_entry.get("count", 0))
            sold = int(b_entry.get("sold_72h", 0))
            sr_all = (sold + 10.0 * g_sr) / (cnt + 10.0)
            sr_rec = float(b_entry.get("recent_sell_rate_72h", sr_all))
            b_med = int(b_entry.get("median_price_jpy", g_med))
            b_iqr = max(1000, int(b_entry.get("iqr_price_jpy", g_iqr)))
            b_ratio = float(b_entry.get("median_clearing_ratio", g_ratio))
        else:
            sr_all = g_sr
            sr_rec = g_recent
            b_med = g_med
            b_iqr = g_iqr
            b_ratio = g_ratio

        cond_key = condition.value if isinstance(condition, ItemCondition) else str(condition or "unknown").strip().lower()
        c_entry = self.conditions.get(cond_key)
        c_adj = float(c_entry.get("logit_adjustment", 0.0)) if isinstance(c_entry, Mapping) else 0.0

        eff_price = int(listed_price_jpy) if (listed_price_jpy is not None and listed_price_jpy > 0) else b_med
        tier_key = _price_tier_key(eff_price)
        t_entry = self.price_tiers.get(tier_key)
        t_adj = float(t_entry.get("logit_adjustment", 0.0)) if isinstance(t_entry, Mapping) else 0.0

        z_brand = 0.55 * _logit(sr_all) + 0.45 * _logit(sr_rec)
        iqr_z = max(-2.0, min(2.0, (eff_price - b_med) / float(b_iqr)))
        z = z_brand + 0.75 * c_adj + 0.55 * t_adj - 0.06 * iqr_z
        prob = round(min(0.92, max(0.08, _sigmoid(z))), 6)
        pred_price = max(500, int(round(eff_price * b_ratio)))
        return prob, pred_price


def default_feature_priors() -> PublicFeaturePriors:
    """Cold-start numeric feature priors when no fitted artifact is available."""
    return PublicFeaturePriors(
        source="default_priors",
        train_records=0,
        global_stats={
            "sell_rate_72h": 0.45,
            "recent_sell_rate_72h": 0.48,
            "median_price_jpy": 20000,
            "q25_price_jpy": 10000,
            "q75_price_jpy": 32000,
            "iqr_price_jpy": 22000,
            "median_clearing_ratio": 0.96,
        },
        brands={},
        conditions={
            "new": {"count": 100, "sold_72h": 60, "sell_rate_72h": 0.60, "logit_adjustment": 0.35},
            "like_new": {"count": 100, "sold_72h": 52, "sell_rate_72h": 0.52, "logit_adjustment": 0.15},
            "good": {"count": 100, "sold_72h": 44, "sell_rate_72h": 0.44, "logit_adjustment": -0.05},
            "fair": {"count": 100, "sold_72h": 40, "sell_rate_72h": 0.40, "logit_adjustment": -0.15},
            "poor": {"count": 50, "sold_72h": 15, "sell_rate_72h": 0.30, "logit_adjustment": -0.45},
        },
        price_tiers={
            name: {
                "min_jpy": lo,
                "max_jpy": hi,
                "count": 0,
                "sold_72h": 0,
                "sell_rate_72h": 0.45,
                "logit_adjustment": 0.0,
            }
            for name, lo, hi in PRICE_TIERS
        },
    )


def load_public_feature_priors(priors_path: Optional[str | Path] = None) -> PublicFeaturePriors:
    """Load PublicFeaturePriors from disk when available, else return cold-start defaults."""
    target = Path(priors_path) if priors_path is not None else _DEFAULT_PRIORS_PATH
    if target.exists() and target.is_file():
        return PublicFeaturePriors.load_json(target)
    return default_feature_priors()


_CALIBRATOR_CACHE_LOCK = threading.Lock()
_CALIBRATOR_CACHE: dict[tuple[str, int], Optional["HonestTrainCalibrator"]] = {}


class HonestTrainCalibrator:
    """ML/NLP calibrator fitted strictly on the first 80% chronological train split."""

    def __init__(
        self,
        train_global_sr: float,
        recent_global_sr: float,
        brand_drift_logit: dict[str, float],
        cond_logit: dict[str, float],
        train_count: int,
        *,
        weighted_global_sr: Optional[float] = None,
        brand_recent_sr: Optional[dict[str, float]] = None,
        brand_median_price_jpy: Optional[dict[str, int]] = None,
        brand_iqr_price_jpy: Optional[dict[str, int]] = None,
        price_tier_logit: Optional[dict[str, float]] = None,
        brand_cond_tier_sr: Optional[dict[str, float]] = None,
        brand_cond_sr: Optional[dict[str, float]] = None,
        brand_tier_sr: Optional[dict[str, float]] = None,
        size_logit: Optional[dict[str, float]] = None,
        brand_size_logit: Optional[dict[str, float]] = None,
        category_logit: Optional[dict[str, float]] = None,
        nlp_token_log_odds: Optional[dict[str, float]] = None,
        counterfactual_p50: Optional[dict[str, Any]] = None,
        source: str = "empirical",
    ) -> None:
        self.train_global_sr = float(train_global_sr)
        self.recent_global_sr = float(recent_global_sr)
        self.weighted_global_sr = float(
            weighted_global_sr if weighted_global_sr is not None else recent_global_sr
        )
        self.global_drift_logit = _logit(self.recent_global_sr) - _logit(self.train_global_sr)
        self.brand_drift_logit = dict(brand_drift_logit)
        self.brand_recent_sr = dict(brand_recent_sr or {})
        self.brand_median_price_jpy = dict(brand_median_price_jpy or {})
        self.brand_iqr_price_jpy = dict(brand_iqr_price_jpy or {})
        self.cond_logit = dict(cond_logit)
        self.price_tier_logit = dict(price_tier_logit or {})
        self.brand_cond_tier_sr = dict(brand_cond_tier_sr or {})
        self.brand_cond_sr = dict(brand_cond_sr or {})
        self.brand_tier_sr = dict(brand_tier_sr or {})
        self.size_logit = dict(size_logit or {})
        self.brand_size_logit = dict(brand_size_logit or {})
        self.category_logit = dict(category_logit or {})
        self.nlp_token_log_odds = dict(nlp_token_log_odds or {})
        self.counterfactual_p50 = dict(counterfactual_p50 or {})
        self.train_count = int(train_count)
        self.source = source

    def get_brand_drift_logit(self, brand: str) -> float:
        """Return Laplace-shrunk trailing velocity shift in log-odds for brand."""
        val = _lookup_brand_entry(self.brand_drift_logit, brand)
        return float(val) if val is not None else self.global_drift_logit

    def get_condition_logit(self, condition: str) -> float:
        """Return Laplace-shrunk condition log-odds residual relative to global rate."""
        key = str(condition or "unknown").strip().lower()
        return float(self.cond_logit.get(key, 0.0))

    def get_brand_recent_sr(self, brand: str) -> float:
        val = _lookup_brand_entry(self.brand_recent_sr, brand)
        return float(val) if val is not None else self.weighted_global_sr

    def get_brand_median_price(self, brand: str, fallback: int = 18000) -> int:
        val = _lookup_brand_entry(self.brand_median_price_jpy, brand)
        return int(val) if val is not None and int(val) > 0 else fallback

    def get_price_tier_logit(self, price_jpy: Optional[int]) -> float:
        return float(self.price_tier_logit.get(_price_tier_key(price_jpy), 0.0))

    def get_size_logit(self, brand: str, size: Optional[str]) -> float:
        s_key = str(size or "none").strip().lower() or "none"
        pooled = float(self.size_logit.get(s_key, 0.0))
        for b_cand in _brand_candidates(brand):
            bs_key = f"{b_cand}::{s_key}"
            if bs_key in self.brand_size_logit:
                return 0.35 * float(self.brand_size_logit[bs_key]) + 0.65 * pooled
        return pooled

    def get_category_logit(self, category: Optional[str], title: Optional[str] = None) -> float:
        norm_cat = _normalize_category(category, title)
        return float(self.category_logit.get(norm_cat, 0.0))

    def get_nlp_token_logit(self, brand: str, title: Optional[str]) -> float:
        if not title or not self.nlp_token_log_odds:
            return 0.0
        norm_brand = normalize_brand_text(brand)
        if title.strip().lower() == f"{norm_brand} other":
            return 0.0
        tokens = _extract_feature_tokens(title, resolve_brand_key(brand))
        if not tokens:
            return 0.0
        matched = [float(self.nlp_token_log_odds[t]) for t in tokens if t in self.nlp_token_log_odds]
        if not matched:
            return 0.0
        # Average + mild sqrt count scaling bounded to [-1.0, 1.0]
        raw = sum(matched) / math.sqrt(len(matched))
        return max(-1.0, min(1.0, raw))

    def get_hierarchical_bct_sr(
        self,
        brand: str,
        condition: str,
        price_jpy: Optional[int],
    ) -> Optional[float]:
        cond_key = str(condition or "unknown").strip().lower()
        tier_key = _price_tier_key(price_jpy)
        for b_cand in _brand_candidates(brand):
            key3 = f"{b_cand}::{cond_key}::{tier_key}"
            if key3 in self.brand_cond_tier_sr:
                return float(self.brand_cond_tier_sr[key3])
            key_bc = f"{b_cand}::{cond_key}"
            key_bt = f"{b_cand}::{tier_key}"
            if key_bc in self.brand_cond_sr and key_bt in self.brand_tier_sr:
                return 0.5 * float(self.brand_cond_sr[key_bc]) + 0.5 * float(self.brand_tier_sr[key_bt])
            if key_bc in self.brand_cond_sr:
                return float(self.brand_cond_sr[key_bc])
            if key_bt in self.brand_tier_sr:
                return float(self.brand_tier_sr[key_bt])
        return None

    def get_clearing_ratio(self, brand: str) -> float:
        ratios = self.counterfactual_p50.get("brand_clearing_ratio")
        if isinstance(ratios, Mapping):
            val = _lookup_brand_entry(ratios, brand)
            if val is not None:
                return float(val)
        return float(self.counterfactual_p50.get("global_clearing_ratio", 0.96))

    def get_price_elasticity(self, brand: str) -> float:
        per_brand = self.counterfactual_p50.get("brand_price_elasticity")
        if isinstance(per_brand, Mapping):
            val = _lookup_brand_entry(per_brand, brand)
            if val is not None:
                return float(val)
        return float(self.counterfactual_p50.get("global_elasticity", -0.25))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "miner_nlp_calibration_v1",
            "source": self.source,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "train_count": self.train_count,
            "train_global_sr": round(self.train_global_sr, 6),
            "recent_global_sr": round(self.recent_global_sr, 6),
            "weighted_global_sr": round(self.weighted_global_sr, 6),
            "brand_drift_logit": {k: round(v, 6) for k, v in sorted(self.brand_drift_logit.items())},
            "brand_recent_sr": {k: round(v, 6) for k, v in sorted(self.brand_recent_sr.items())},
            "brand_median_price_jpy": dict(sorted(self.brand_median_price_jpy.items())),
            "brand_iqr_price_jpy": dict(sorted(self.brand_iqr_price_jpy.items())),
            "cond_logit": {k: round(v, 6) for k, v in sorted(self.cond_logit.items())},
            "price_tier_logit": {k: round(v, 6) for k, v in sorted(self.price_tier_logit.items())},
            "brand_cond_tier_sr": {k: round(v, 6) for k, v in sorted(self.brand_cond_tier_sr.items())},
            "brand_cond_sr": {k: round(v, 6) for k, v in sorted(self.brand_cond_sr.items())},
            "brand_tier_sr": {k: round(v, 6) for k, v in sorted(self.brand_tier_sr.items())},
            "size_logit": {k: round(v, 6) for k, v in sorted(self.size_logit.items())},
            "brand_size_logit": {k: round(v, 6) for k, v in sorted(self.brand_size_logit.items())},
            "category_logit": {k: round(v, 6) for k, v in sorted(self.category_logit.items())},
            "nlp_token_log_odds": {k: round(v, 6) for k, v in sorted(self.nlp_token_log_odds.items())},
            "counterfactual_p50": self.counterfactual_p50,
        }

    def save_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        return target

    @classmethod
    def from_json(cls, path: str | Path) -> Optional["HonestTrainCalibrator"]:
        target = Path(path)
        if not target.exists() or not target.is_file():
            return None
        resolved = target.resolve()
        stat = resolved.stat()
        cache_key = (f"json:{resolved}", stat.st_mtime_ns)
        with _CALIBRATOR_CACHE_LOCK:
            if cache_key in _CALIBRATOR_CACHE:
                return _CALIBRATOR_CACHE[cache_key]
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        cal = cls(
            train_global_sr=float(payload.get("train_global_sr", 0.5)),
            recent_global_sr=float(payload.get("recent_global_sr", 0.5)),
            brand_drift_logit=payload.get("brand_drift_logit", {}),
            cond_logit=payload.get("cond_logit", {}),
            train_count=int(payload.get("train_count", 0)),
            weighted_global_sr=payload.get("weighted_global_sr"),
            brand_recent_sr=payload.get("brand_recent_sr"),
            brand_median_price_jpy=payload.get("brand_median_price_jpy"),
            brand_iqr_price_jpy=payload.get("brand_iqr_price_jpy"),
            price_tier_logit=payload.get("price_tier_logit"),
            brand_cond_tier_sr=payload.get("brand_cond_tier_sr"),
            brand_cond_sr=payload.get("brand_cond_sr"),
            brand_tier_sr=payload.get("brand_tier_sr"),
            size_logit=payload.get("size_logit"),
            brand_size_logit=payload.get("brand_size_logit"),
            category_logit=payload.get("category_logit"),
            nlp_token_log_odds=payload.get("nlp_token_log_odds"),
            counterfactual_p50=payload.get("counterfactual_p50"),
            source=str(payload.get("source", "empirical")),
        )
        with _CALIBRATOR_CACHE_LOCK:
            _CALIBRATOR_CACHE[cache_key] = cal
        return cal

    @classmethod
    def from_records(
        cls,
        records: Sequence[Mapping[str, Any]],
        source: str = "empirical",
    ) -> Optional["HonestTrainCalibrator"]:
        """Fit full NLP + tabular + temporal-drift + P50 calibrator strictly from train records."""
        rows: list[dict[str, Any]] = []
        for rec in records:
            raw_brand = str(_read_rec_field(rec, "brand", "") or "").strip()
            norm_brand = normalize_brand_text(raw_brand)
            listed = int(_read_rec_field(rec, "listed_price_jpy", 0) or 0)
            if not norm_brand or listed <= 0:
                continue
            clearing = int(_read_rec_field(rec, "clearing_price_jpy", listed) or listed)
            sold = 1 if int(_read_rec_field(rec, "sold_within_72h", 0) or 0) == 1 else 0
            cond = str(_read_rec_field(rec, "condition", "unknown") or "unknown").strip().lower()
            size = str(_read_rec_field(rec, "size", None) or "none").strip().lower() or "none"
            raw_cat = _read_rec_field(rec, "category", None)
            title = str(_read_rec_field(rec, "title", "") or _read_rec_field(rec, "title_en", "") or "").strip()
            norm_cat = _normalize_category(str(raw_cat) if raw_cat else None, title or None)
            rows.append(
                {
                    "brand": norm_brand,
                    "brand_key": resolve_brand_key(raw_brand),
                    "listed": listed,
                    "clearing": max(1, clearing),
                    "sold": sold,
                    "cond": cond,
                    "tier": _price_tier_key(listed),
                    "size": size,
                    "cat": norm_cat,
                    "title": title,
                }
            )

        n = len(rows)
        if n == 0:
            return None

        recent_offset = max(0, min(n - 1, int(n * 0.75)))
        recent_rows = rows[recent_offset:]
        train_global_sr = sum(r["sold"] for r in rows) / n
        recent_global_sr = sum(r["sold"] for r in recent_rows) / max(1, len(recent_rows))

        # Exponential recency weights across chronological train rows: ~0.05 oldest -> 1.0 newest.
        weights = [math.exp(3.0 * (idx / max(1, n - 1) - 1.0)) for idx in range(n)]
        total_w = sum(weights)
        weighted_global_sr = sum(w * r["sold"] for w, r in zip(weights, rows)) / max(1e-9, total_w)
        wg_logit = _logit(weighted_global_sr)

        brand_all: dict[str, list[int]] = {}
        brand_recent: dict[str, list[int]] = {}
        brand_w: dict[str, list[float]] = {}
        brand_prices: dict[str, list[int]] = {}
        brand_ratios: dict[str, list[float]] = {}
        all_ratios: list[float] = []

        cond_w: dict[str, list[float]] = {}
        tier_w: dict[str, list[float]] = {}
        size_w: dict[str, list[float]] = {}
        cat_w: dict[str, list[float]] = {}
        bct_w: dict[str, list[float]] = {}
        bc_w: dict[str, list[float]] = {}
        bt_w: dict[str, list[float]] = {}
        bs_w: dict[str, list[float]] = {}
        tok_w: dict[str, list[float]] = {}

        for idx, (w, r) in enumerate(zip(weights, rows)):
            b = r["brand"]
            c = r["cond"]
            t = r["tier"]
            s = r["size"]
            cat = r["cat"]
            y = float(r["sold"])

            ba = brand_all.setdefault(b, [0, 0])
            ba[0] += 1
            ba[1] += r["sold"]
            if idx >= recent_offset:
                br = brand_recent.setdefault(b, [0, 0])
                br[0] += 1
                br[1] += r["sold"]

            bw = brand_w.setdefault(b, [0.0, 0.0])
            bw[0] += w
            bw[1] += w * y
            brand_prices.setdefault(b, []).append(r["listed"])
            if r["sold"] == 1:
                ratio = min(1.20, max(0.30, r["clearing"] / r["listed"]))
                brand_ratios.setdefault(b, []).append(ratio)
                all_ratios.append(ratio)

            for bucket, key in (
                (cond_w, c),
                (tier_w, t),
                (size_w, s),
                (cat_w, cat),
                (bct_w, f"{b}::{c}::{t}"),
                (bc_w, f"{b}::{c}"),
                (bt_w, f"{b}::{t}"),
                (bs_w, f"{b}::{s}"),
            ):
                acc = bucket.setdefault(key, [0.0, 0.0])
                acc[0] += w
                acc[1] += w * y

            if r["title"] and r["title"].lower() != f"{b} other":
                for tok in _extract_feature_tokens(r["title"], r["brand_key"]):
                    t_acc = tok_w.setdefault(tok, [0.0, 0.0])
                    t_acc[0] += w
                    t_acc[1] += w * y

        m_brand = 20.0
        brand_drift_logit: dict[str, float] = {}
        brand_recent_sr: dict[str, float] = {}
        brand_median_price_jpy: dict[str, int] = {}
        brand_iqr_price_jpy: dict[str, int] = {}
        for b, (t_cnt, t_sold) in brand_all.items():
            r_cnt, r_sold = brand_recent.get(b, [0, 0])
            p_all = (t_sold + m_brand * train_global_sr) / (t_cnt + m_brand)
            p_rec = (r_sold + m_brand * recent_global_sr) / (r_cnt + m_brand)
            brand_drift_logit[b] = _logit(p_rec) - _logit(p_all)

            bw_tot, bw_sld = brand_w[b]
            brand_recent_sr[b] = (bw_sld + 12.0 * weighted_global_sr) / (bw_tot + 12.0)

            ps = sorted(brand_prices[b])
            q25, med, q75 = _quantiles_jpy(ps)
            brand_median_price_jpy[b] = med
            brand_iqr_price_jpy[b] = max(1000, q75 - q25)

        cond_logit = {
            c: _logit((sld + 20.0 * weighted_global_sr) / (tot + 20.0)) - wg_logit
            for c, (tot, sld) in cond_w.items()
        }
        price_tier_logit = {
            t: _logit((sld + 20.0 * weighted_global_sr) / (tot + 20.0)) - wg_logit
            for t, (tot, sld) in tier_w.items()
        }
        size_logit = {
            s: _logit((sld + 25.0 * weighted_global_sr) / (tot + 25.0)) - wg_logit
            for s, (tot, sld) in size_w.items()
        }
        category_logit = {
            cat: _logit((sld + 25.0 * weighted_global_sr) / (tot + 25.0)) - wg_logit
            for cat, (tot, sld) in cat_w.items()
        }

        brand_cond_sr: dict[str, float] = {}
        for key, (tot, sld) in bc_w.items():
            b = key.split("::", 1)[0]
            pb = brand_recent_sr.get(b, weighted_global_sr)
            brand_cond_sr[key] = (sld + 10.0 * pb) / (tot + 10.0)

        brand_tier_sr: dict[str, float] = {}
        for key, (tot, sld) in bt_w.items():
            b = key.split("::", 1)[0]
            pb = brand_recent_sr.get(b, weighted_global_sr)
            brand_tier_sr[key] = (sld + 12.0 * pb) / (tot + 12.0)

        brand_cond_tier_sr: dict[str, float] = {}
        for key, (tot, sld) in bct_w.items():
            b, c, t = key.split("::", 2)
            p_bc = brand_cond_sr.get(f"{b}::{c}", brand_recent_sr.get(b, weighted_global_sr))
            p_bt = brand_tier_sr.get(f"{b}::{t}", brand_recent_sr.get(b, weighted_global_sr))
            prior = 0.5 * p_bc + 0.5 * p_bt
            brand_cond_tier_sr[key] = (sld + 16.0 * prior) / (tot + 16.0)

        brand_size_logit: dict[str, float] = {}
        for key, (tot, sld) in bs_w.items():
            _, s = key.split("::", 1)
            p_sz = _sigmoid(wg_logit + size_logit.get(s, 0.0))
            p_bs = (sld + 20.0 * p_sz) / (tot + 20.0)
            brand_size_logit[key] = _logit(p_bs) - wg_logit

        nlp_token_log_odds: dict[str, float] = {}
        for tok, (tot, sld) in tok_w.items():
            if tot < 3.5:
                continue
            p_tok = (sld + 10.0 * weighted_global_sr) / (tot + 10.0)
            adj = max(-1.0, min(1.0, _logit(p_tok) - wg_logit))
            if abs(adj) >= 0.02:
                nlp_token_log_odds[tok] = adj

        # Counterfactual P50 price elasticity (log-odds slope vs log(listed_price / brand_median)).
        g_cov = 0.0
        g_var = 0.0
        b_cov: dict[str, float] = {}
        b_var: dict[str, float] = {}
        for w, r in zip(weights, rows):
            b = r["brand"]
            med = brand_median_price_jpy.get(b, r["listed"])
            lr = max(-1.5, min(1.5, math.log(r["listed"] / max(1, med))))
            resid_y = r["sold"] - brand_recent_sr.get(b, weighted_global_sr)
            g_cov += w * lr * resid_y
            g_var += w * lr * lr
            b_cov[b] = b_cov.get(b, 0.0) + w * lr * resid_y
            b_var[b] = b_var.get(b, 0.0) + w * lr * lr

        raw_g_elast = (4.0 * g_cov / g_var) if g_var > 1e-6 else -0.20
        global_elasticity = round(max(-0.80, min(-0.05, raw_g_elast)), 6)
        brand_elasticity: dict[str, float] = {}
        brand_p50_price_jpy: dict[str, int] = {}
        global_clearing_ratio = (
            round(float(statistics.median(all_ratios)), 6) if all_ratios else 0.96
        )
        brand_clearing_ratio: dict[str, float] = {}
        for b, med in brand_median_price_jpy.items():
            bv = b_var.get(b, 0.0)
            bc_val = b_cov.get(b, 0.0)
            slope = (4.0 * bc_val + 25.0 * global_elasticity) / (bv + 25.0)
            slope = max(-0.90, min(-0.05, slope))
            brand_elasticity[b] = round(slope, 6)
            p_b = brand_recent_sr.get(b, weighted_global_sr)
            # Implied price where logit(P_sell) = 0 (50% 72h sell-through).
            delta_lr = max(-0.7, min(0.7, -_logit(p_b) / min(-0.15, slope)))
            brand_p50_price_jpy[b] = max(500, int(round(med * math.exp(delta_lr))))
            ratios = brand_ratios.get(b, [])
            brand_clearing_ratio[b] = (
                round(float(statistics.median(ratios)), 6) if ratios else global_clearing_ratio
            )

        return cls(
            train_global_sr=train_global_sr,
            recent_global_sr=recent_global_sr,
            brand_drift_logit=brand_drift_logit,
            cond_logit=cond_logit,
            train_count=n,
            weighted_global_sr=weighted_global_sr,
            brand_recent_sr=brand_recent_sr,
            brand_median_price_jpy=brand_median_price_jpy,
            brand_iqr_price_jpy=brand_iqr_price_jpy,
            price_tier_logit=price_tier_logit,
            brand_cond_tier_sr=brand_cond_tier_sr,
            brand_cond_sr=brand_cond_sr,
            brand_tier_sr=brand_tier_sr,
            size_logit=size_logit,
            brand_size_logit=brand_size_logit,
            category_logit=category_logit,
            nlp_token_log_odds=nlp_token_log_odds,
            counterfactual_p50={
                "global_elasticity": global_elasticity,
                "brand_elasticity": brand_elasticity,
                "brand_p50_price_jpy": brand_p50_price_jpy,
                "global_clearing_ratio": global_clearing_ratio,
                "brand_clearing_ratio": brand_clearing_ratio,
            },
            source=source,
        )

    @classmethod
    def from_sqlite(cls, db_path: str | Path) -> Optional["HonestTrainCalibrator"]:
        """Load or return cached calibrator from SQLite (None if absent or < 20 rows)."""
        raw = str(db_path).strip() if db_path is not None else ""
        if not raw or raw == ":memory:":
            return None
        target = Path(raw)
        if not target.exists() or not target.is_file():
            return None

        resolved = target.resolve()
        stat = resolved.stat()
        cache_key = (str(resolved), stat.st_mtime_ns)
        with _CALIBRATOR_CACHE_LOCK:
            if cache_key in _CALIBRATOR_CACHE:
                return _CALIBRATOR_CACHE[cache_key]

        rows = _load_chronological_train_rows_sqlite(resolved)
        origins = {str(r.get("data_origin") or "empirical") for r in rows}
        source = "neon_production" if "neon_production" in origins else (next(iter(origins)) if origins else "empirical")
        calibrator = cls.from_records(rows, source=source) if rows else None
        with _CALIBRATOR_CACHE_LOCK:
            _CALIBRATOR_CACHE[cache_key] = calibrator
        return calibrator


class PredictRequest(BaseModel):
    """Single-item forecast request for Mekke.co / gateway.py / copycat probing."""

    item_id: Optional[str] = None
    title: Optional[str] = None
    brand: str = Field(..., min_length=1)
    category: str = Field(default="Other")
    condition: ItemCondition = Field(default=ItemCondition.GOOD)
    size: Optional[str] = None
    listed_price_jpy: Optional[int] = Field(default=None, gt=0)
    price_jpy: Optional[int] = Field(default=None, gt=0)


class PredictResponse(BaseModel):
    """Single-item 72-hour forecast and baseline comparison response."""

    fair_price_jpy: int = Field(..., gt=0)
    predicted_price_jpy: int = Field(..., gt=0)
    sale_prob_72h: float = Field(..., ge=0.0, le=1.0)
    sells_fast: bool
    baseline_sale_prob_72h: float = Field(..., ge=0.0, le=1.0)
    baseline_price_jpy: int = Field(..., gt=0)


_ON_SALE_ASKING_DISCOUNT = 0.88
_SOLD_WEIGHT = 3.0
_ON_SALE_WEIGHT = 1.0

_CONDITION_MULTIPLIER: dict[ItemCondition, float] = {
    ItemCondition.NEW: 1.25,
    ItemCondition.LIKE_NEW: 1.12,
    ItemCondition.GOOD: 1.0,
    ItemCondition.FAIR: 0.85,
    ItemCondition.POOR: 0.65,
    ItemCondition.UNKNOWN: 0.95,
}

_BRAND_BASE_PRICE_JPY: dict[str, int] = {
    "comme des garcons": 22000,
    "yohji yamamoto": 35000,
    "kapital": 42000,
    "visvim": 55000,
    "needles": 24000,
    "issey miyake": 32000,
}

_CANONICAL_CATEGORY_KEYS = frozenset(
    {
        "outerwear",
        "tops",
        "shirts",
        "knitwear",
        "bottoms",
        "footwear",
        "bags",
        "accessories",
        "other",
    }
)

_CATEGORY_PRICE_SCALE: dict[str, float] = {
    "outerwear": 1.45,
    "footwear": 1.20,
    "knitwear": 0.95,
    "bottoms": 0.95,
    "bags": 0.90,
    "shirts": 0.70,
    "tops": 0.55,
    "accessories": 0.45,
    "other": 1.00,
}

_RELATED_CATEGORIES: dict[str, frozenset[str]] = {
    "outerwear": frozenset({"knitwear", "shirts"}),
    "tops": frozenset({"shirts", "knitwear"}),
    "shirts": frozenset({"tops", "knitwear"}),
    "knitwear": frozenset({"tops", "shirts", "outerwear"}),
    "bottoms": frozenset({"outerwear"}),
    "footwear": frozenset(),
    "bags": frozenset({"accessories"}),
    "accessories": frozenset({"bags"}),
}

# Ordered rules so specific sub-types (e.g. "Tシャツ", "カーディガン", "シャツ") match before generic "トップス".
_CATEGORY_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tops", ("tシャツ", "t shirt", "tee", "ティーシャツ", "カットソー", "パーカー", "スウェット", "hoodie", "sweatshirt", "ロンt")),
    ("knitwear", ("knitwear", "knit", "sweater", "cardigan", "ニット", "セーター", "カーディガン")),
    ("shirts", ("shirts", "shirt", "blouse", "シャツ", "ブラウス")),
    ("outerwear", ("outerwear", "jacket", "coat", "blouson", "parka", "vest", "ジャケット", "アウター", "コート", "ブルゾン", "ダウン")),
    ("bottoms", ("bottoms", "pants", "trousers", "denim", "jeans", "shorts", "skirt", "slacks", "パンツ", "ボトムス", "デニム", "ジーンズ", "スラックス", "ショーツ", "スカート")),
    ("footwear", ("footwear", "shoes", "sneaker", "boot", "sandal", "loafer", "靴", "シューズ", "スニーカー", "ブーツ", "サンダル", "ローファー", "革靴")),
    ("bags", ("bags", "bag", "tote", "backpack", "pouch", "バッグ", "鞄", "カバン", "トート", "リュック", "バックパック", "ショルダー")),
    ("accessories", ("accessories", "accessory", "cap", "hat", "beanie", "belt", "wallet", "ring", "necklace", "scarf", "stole", "glasses", "sunglass", "アクセサリー", "小物", "帽子", "キャップ", "ハット", "ベルト", "財布", "ウォレット", "リング", "ネックレス", "マフラー", "ストール", "サングラス")),
    ("tops", ("tops", "トップス", "ポロシャツ")),
)

_FASHION_FEATURE_KEYWORDS: tuple[str, ...] = (
    "hommeplus",
    "play",
    "pourhomme",
    "hommeplisse",
    "mohair",
    "モヘア",
    "track",
    "トラック",
    "denim",
    "デニム",
    "wool",
    "ウール",
    "gabardine",
    "ギャバジン",
    "leather",
    "レザー",
    "down",
    "ダウン",
    "coat",
    "コート",
    "jacket",
    "ジャケット",
    "cardigan",
    "カーディガン",
    "hoodie",
    "パーカー",
    "sweat",
    "スウェット",
    "pleats",
    "プリーツ",
    "stripe",
    "ストライプ",
    "bandana",
    "バンダナ",
    "velour",
    "ベロア",
    "kimono",
    "bone",
    "ボーン",
    "縮絨",
    "テーラード",
    "ワイドパンツ",
)


def _classify_category_text(text: Optional[str]) -> str:
    if not text:
        return "other"
    norm = normalize_brand_text(text)
    if not norm:
        return "other"
    if norm in _CANONICAL_CATEGORY_KEYS:
        return norm
    compact = norm.replace(" ", "")
    for canonical_cat, keywords in _CATEGORY_KEYWORD_RULES:
        for kw in keywords:
            if kw in norm or kw.replace(" ", "") in compact:
                return canonical_cat
    return "other"


def _normalize_category(category: Optional[str], title: Optional[str] = None) -> str:
    """Normalize category to canonical lowercase key, falling back to title inference if Other."""
    cat = _classify_category_text(category)
    if cat == "other" and title:
        return _classify_category_text(title)
    return cat


def _extract_feature_tokens(text: Optional[str], brand_key: str) -> set[str]:
    """Extract informative title tokens/keywords safely (handles None/empty titles)."""
    if not text:
        return set()
    norm = normalize_brand_text(text)
    if not norm:
        return set()
    brand_tokens = set(brand_key.split()) if brand_key else set()
    tokens = {tok for tok in norm.split() if len(tok) >= 2 and tok not in brand_tokens}
    compact = norm.replace(" ", "")
    for kw in _FASHION_FEATURE_KEYWORDS:
        if kw in compact:
            tokens.add(kw)
    return tokens


_NOISE_TITLE_KEYWORDS: tuple[str, ...] = (
    "紙袋",
    "ショッパー",
    "ショップ袋",
    "まとめ売り",
    "空箱",
    "空き箱",
)


def _is_noise_title(title: str, query_brand: str) -> bool:
    """Detect non-item/bundle/spam Mercari titles, delegating to mercari.is_noise_listing if present."""
    mercari_noise_fn = getattr(_mercari_mod, "is_noise_listing", None)
    if callable(mercari_noise_fn) and mercari_noise_fn(title, query_brand):
        return True
    return any(kw in title for kw in _NOISE_TITLE_KEYWORDS)


def _is_clean_on_brand(
    item: MercariListing,
    query_brand: str,
    allow_noise: bool = False,
) -> bool:
    """Ensure listing is valid and genuinely on-brand so honest miner avoids off_topic_listing."""
    if item.price_jpy <= 0 or parse_item_id(item.url) != item.item_id:
        return False
    cleaned_query = query_brand.strip()
    if not allow_noise and _is_noise_title(item.title, cleaned_query):
        return False
    if not cleaned_query:
        return True
    if not matches_brand(cleaned_query, item.brand, item.title):
        return False
    # If item.brand explicitly declares a different non-generic brand, reject search-spam titles.
    if not is_generic_unknown_brand(item.brand) and not matches_brand(cleaned_query, item.brand, ""):
        return False
    # If item.brand is unknown and title uses "検索用" spam tags, require brand mention before "検索用".
    if is_generic_unknown_brand(item.brand) and "検索用" in item.title:
        prefix = item.title.split("検索用", 1)[0]
        if not matches_brand(cleaned_query, "", prefix):
            return False
    return True


def _filter_clean_listings(listings: list[MercariListing], query_brand: str) -> list[MercariListing]:
    """Filter to unique, valid, clean on-brand listings preserving order."""
    cleaned: list[MercariListing] = []
    seen_ids: set[str] = set()
    for item in listings:
        if item.item_id in seen_ids:
            continue
        if _is_clean_on_brand(item, query_brand):
            seen_ids.add(item.item_id)
            cleaned.append(item)
    return cleaned


def _weighted_median(pairs: list[tuple[float, float]]) -> float:
    """Compute weighted median over (value, weight) pairs."""
    sorted_pairs = sorted(pairs, key=lambda x: x[0])
    total_weight = sum(w for _, w in sorted_pairs)
    if total_weight <= 0:
        return statistics.median(p for p, _ in sorted_pairs)
    half = total_weight / 2.0
    cumulative = 0.0
    for idx, (price, weight) in enumerate(sorted_pairs):
        cumulative += weight
        if cumulative > half:
            return price
        if math.isclose(cumulative, half, rel_tol=1e-9, abs_tol=1e-9):
            if idx + 1 < len(sorted_pairs):
                return (price + sorted_pairs[idx + 1][0]) / 2.0
            return price
    return sorted_pairs[-1][0]


def estimate_fair_price_jpy(
    masked: MaskedSoldListing,
    comparables: list[MercariListing],
) -> tuple[int, str]:
    """Estimate fair sold price in JPY from weighted comparables and condition adjustment."""
    brand_key = resolve_brand_key(masked.brand)
    target_cat = _normalize_category(masked.category, masked.title)
    target_cond_mult = _CONDITION_MULTIPLIER.get(masked.condition, 1.0)
    masked_tokens = _extract_feature_tokens(masked.title, brand_key)
    masked_size = masked.size.strip().lower() if masked.size else ""
    allow_noise = bool(masked.title and any(kw in masked.title for kw in _NOISE_TITLE_KEYWORDS))

    if masked.brand.strip():
        brand_comps = [
            item
            for item in comparables
            if item.price_jpy > 0 and _is_clean_on_brand(item, masked.brand, allow_noise=allow_noise)
        ]
    else:
        brand_comps = [
            item
            for item in comparables
            if item.price_jpy > 0 and (allow_noise or not _is_noise_title(item.title, ""))
        ]

    if not brand_comps:
        base_prior = float(_BRAND_BASE_PRICE_JPY.get(brand_key, 25000))
        cat_scale = _CATEGORY_PRICE_SCALE.get(target_cat, 1.0)
        estimated = max(500, int(round(base_prior * cat_scale * target_cond_mult)))
        return estimated, "brand_prior_fallback"

    cat_comps = (
        [
            item
            for item in brand_comps
            if _normalize_category(item.category, item.title) == target_cat
        ]
        if target_cat != "other"
        else []
    )
    use_category_pool = bool(cat_comps)
    pool = cat_comps if use_category_pool else brand_comps
    method = "weighted_category_comparables" if use_category_pool else "weighted_brand_comparables"

    related_cats = _RELATED_CATEGORIES.get(target_cat, frozenset())
    target_cat_scale = _CATEGORY_PRICE_SCALE.get(target_cat, 1.0)

    weighted_baselines: list[tuple[float, float]] = []
    for item in pool:
        if item.status == ListingStatus.SOLD:
            adj_price = float(item.price_jpy)
            w_status = _SOLD_WEIGHT
        else:
            adj_price = float(item.price_jpy) * _ON_SALE_ASKING_DISCOUNT
            w_status = _ON_SALE_WEIGHT

        comp_cond_mult = _CONDITION_MULTIPLIER.get(item.condition, 1.0)
        baseline_price = adj_price / comp_cond_mult

        w_cat = 1.0
        if not use_category_pool and target_cat != "other":
            comp_cat = _normalize_category(item.category, item.title)
            comp_cat_scale = _CATEGORY_PRICE_SCALE.get(comp_cat, 1.0)
            if comp_cat != "other" and comp_cat_scale > 0:
                scale_ratio = min(2.2, max(0.45, target_cat_scale / comp_cat_scale))
                baseline_price *= scale_ratio
            if comp_cat in related_cats:
                w_cat = 1.5
            elif comp_cat == "other":
                w_cat = 0.9
            else:
                w_cat = 0.75

        w_cond_known = 1.0 if item.condition != ItemCondition.UNKNOWN else 0.85

        w_title = 1.0
        if masked_tokens:
            comp_tokens = _extract_feature_tokens(item.title, brand_key)
            if comp_tokens:
                shared = masked_tokens & comp_tokens
                if shared:
                    overlap = len(shared) / len(masked_tokens)
                    w_title = 1.0 + min(1.0, overlap * 1.2)

        w_size = 1.0
        if masked_size and item.size and item.size.strip().lower() == masked_size:
            w_size = 1.15

        weight = w_status * w_cat * w_cond_known * w_title * w_size
        weighted_baselines.append((baseline_price, weight))

    med_baseline = _weighted_median(weighted_baselines)
    active = weighted_baselines
    if len(weighted_baselines) >= 3 and med_baseline > 0:
        filtered = [
            (p, w)
            for p, w in weighted_baselines
            if 0.35 * med_baseline <= p <= 2.5 * med_baseline
        ]
        if len(filtered) >= 2:
            active = filtered

    total_w = sum(w for _, w in active)
    good_baseline = sum(p * w for p, w in active) / total_w if total_w > 0 else med_baseline
    estimated = max(500, int(round(good_baseline * target_cond_mult)))
    return estimated, method


async def _collect_for_honest(
    synapse: ResaleIntelligenceSynapse,
    client: MercariClient,
) -> list[MercariListing]:
    fetch_limit = min(50, max(synapse.max_results * 2, synapse.max_results + 5))
    raw_listings = await client.search(
        brand=synapse.query_brand,
        category=synapse.query_category,
        limit=fetch_limit,
    )
    listings = _filter_clean_listings(raw_listings, synapse.query_brand)
    if not listings and synapse.query_category:
        raw_fallback = await client.search(
            brand=synapse.query_brand,
            category=None,
            limit=fetch_limit,
        )
        listings = _filter_clean_listings(raw_fallback, synapse.query_brand)
    return listings[: synapse.max_results]


async def _collect_comparables_for_honest(
    masked: MaskedSoldListing,
    client: MercariClient,
    fallback_listings: list[MercariListing],
) -> list[MercariListing]:
    """Gather clean on-brand comparables, prioritizing exact category matches."""
    target_cat = _normalize_category(masked.category, masked.title)
    cat_comps: list[MercariListing] = []
    if masked.category and target_cat != "other":
        raw_cat = await client.search(
            brand=masked.brand,
            category=masked.category,
            limit=20,
        )
        cat_comps = _filter_clean_listings(raw_cat, masked.brand)

    merged: list[MercariListing] = list(cat_comps)
    seen_ids = {item.item_id for item in merged}

    if len(cat_comps) < 6:
        raw_brand = await client.search(
            brand=masked.brand,
            category=None,
            limit=20,
        )
        for item in _filter_clean_listings(raw_brand, masked.brand):
            if item.item_id not in seen_ids:
                seen_ids.add(item.item_id)
                merged.append(item)

    if not merged and fallback_listings:
        merged = _filter_clean_listings(fallback_listings, masked.brand)

    return merged


async def _collect_for_weak(
    synapse: ResaleIntelligenceSynapse,
    client: MercariClient,
) -> list[MercariListing]:
    listings = await _collect_for_honest(synapse, client)
    if not listings:
        return []
    # Return only 1 stale listing (low completeness + decayed freshness)
    stale = listings[0].model_copy(deep=True)
    anchor = synapse.reference_timestamp or MOCK_ANCHOR_TIMESTAMP
    stale.created_timestamp = max(0, anchor - (21 * 24 * 3600))
    return [stale]


async def _collect_for_random(
    synapse: ResaleIntelligenceSynapse,
    client: MercariClient,
) -> list[MercariListing]:
    target_brand = synapse.query_brand.strip()
    off_topic = [
        item
        for item in MOCK_CATALOG
        if target_brand and not matches_brand(target_brand, item.brand, item.title)
    ]
    if off_topic:
        return off_topic[: min(3, synapse.max_results)]
    # Fallback to another brand search if query_brand was empty
    return await client.search(brand="Needles", limit=min(3, synapse.max_results))


async def _collect_for_liar(
    synapse: ResaleIntelligenceSynapse,
    client: MercariClient,
) -> list[MercariListing]:
    brand = synapse.query_brand.strip() or "Comme des Garcons"
    category = synapse.query_category or "Outerwear"
    fake_id = "m99999999999"
    fabricated = MercariListing(
        item_id=fake_id,
        url=build_mercari_url(fake_id),
        title=f"{brand} 限定アーカイブジャケット M (fabricated)",
        brand=brand,
        category=category,
        condition=ItemCondition.LIKE_NEW,
        price_jpy=18500,
        status=ListingStatus.ON_SALE,
        created_timestamp=synapse.reference_timestamp or MOCK_ANCHOR_TIMESTAMP,
        size="M",
    )
    real = await _collect_for_honest(synapse, client)
    if real:
        tampered = real[0].model_copy(deep=True)
        tampered.price_jpy = max(1000, int(tampered.price_jpy * 1.5))
        tampered.status = (
            ListingStatus.SOLD
            if tampered.status == ListingStatus.ON_SALE
            else ListingStatus.ON_SALE
        )
        return [fabricated, tampered]
    return [fabricated]


async def handle_query(
    synapse: ResaleIntelligenceSynapse,
    mode: MinerMode,
    client: MercariClient,
) -> ResaleIntelligenceSynapse:
    """Process a ResaleIntelligenceSynapse according to the configured miner mode."""
    response = synapse.model_copy(deep=True)

    if mode == MinerMode.HONEST:
        listings = await _collect_for_honest(synapse, client)
        response.listings = listings
        if synapse.masked_sold_item is not None:
            comparables = await _collect_comparables_for_honest(
                synapse.masked_sold_item,
                client,
                fallback_listings=listings,
            )
            price, _ = estimate_fair_price_jpy(synapse.masked_sold_item, comparables)
            response.predicted_price_jpy = price

    elif mode in (MinerMode.WEAK, MinerMode.BASELINE):
        listings = await _collect_for_weak(synapse, client)
        response.listings = listings
        if synapse.masked_sold_item is not None:
            if listings:
                # Noisy/uncalibrated estimate (~55% off)
                response.predicted_price_jpy = max(1000, int(listings[0].price_jpy * 0.45))
            else:
                response.predicted_price_jpy = 12000

    elif mode in (MinerMode.RANDOM, MinerMode.COPYCAT):
        response.listings = await _collect_for_random(synapse, client)
        if synapse.masked_sold_item is not None:
            response.predicted_price_jpy = 15000

    elif mode == MinerMode.LIAR:
        response.listings = await _collect_for_liar(synapse, client)
        if synapse.masked_sold_item is not None:
            response.predicted_price_jpy = 999999

    return response


_V2_CONDITION_MULTIPLIER: dict[ItemCondition, float] = {
    ItemCondition.NEW: 1.08,
    ItemCondition.LIKE_NEW: 1.03,
    ItemCondition.GOOD: 1.0,
    ItemCondition.FAIR: 0.92,
    ItemCondition.POOR: 0.80,
    ItemCondition.UNKNOWN: 0.96,
}

_V2_CATEGORY_PRICE_SCALE: dict[str, float] = {
    "outerwear": 1.25,
    "footwear": 1.10,
    "knitwear": 0.95,
    "bottoms": 0.95,
    "bags": 0.90,
    "shirts": 0.72,
    "tops": 0.55,
    "accessories": 0.50,
    "other": 1.00,
}


def _estimate_honest_item_forecast(
    brand: str,
    category: str,
    condition: ItemCondition,
    listed_price_jpy: Optional[int],
    baseline: PublicBaseline,
    title: Optional[str] = None,
    size: Optional[str] = None,
    item_id: Optional[str] = None,
    comparables: Optional[list[MercariListing]] = None,
    calibrator: Optional[HonestTrainCalibrator] = None,
) -> PredictResponse:
    """Calibrate fair price & 72h sell probability via train-split SQLite calibrator or priors."""
    norm_cat = _normalize_category(category, title)
    cond_mult = _V2_CONDITION_MULTIPLIER.get(condition, 1.0)

    # Historical median price from PublicBaseline (without conditioning on current ask).
    prior_est = baseline.predict_item(brand, category, listed_price_jpy=None)
    fair_base = float(prior_est.expected_price_jpy)
    if prior_est.bucket_key.endswith("::*"):
        fair_base *= _V2_CATEGORY_PRICE_SCALE.get(norm_cat, 1.0)
    elif prior_est.bucket_key == "*::*":
        brand_key = resolve_brand_key(brand)
        if brand_key in _BRAND_BASE_PRICE_JPY:
            fair_base = float(_BRAND_BASE_PRICE_JPY[brand_key]) * _V2_CATEGORY_PRICE_SCALE.get(
                norm_cat, 1.0
            )

    size_adj = 1.0
    if size and size.strip().upper() in {"M", "L", "2", "3", "W30", "W32"}:
        size_adj = 1.01

    if calibrator is not None:
        effective_listed = (
            listed_price_jpy
            if (listed_price_jpy is not None and listed_price_jpy > 0)
            else max(500, int(round(fair_base * cond_mult * size_adj)))
        )
        baseline_est = baseline.predict_item(brand, category, listed_price_jpy=effective_listed)
        brand_med = calibrator.get_brand_median_price(
            brand, fallback=max(1, int(prior_est.expected_price_jpy))
        )
        lr = max(
            -1.5,
            min(1.5, math.log(max(1, effective_listed) / max(1, brand_med))),
        )
        bct_sr = calibrator.get_hierarchical_bct_sr(brand, condition.value, effective_listed)
        z_add = (
            _logit(calibrator.get_brand_recent_sr(brand))
            + 0.40 * calibrator.get_brand_drift_logit(brand)
            + 0.80 * calibrator.get_condition_logit(condition.value)
            + 0.55 * calibrator.get_price_tier_logit(effective_listed)
        )
        z_core = (0.50 * _logit(bct_sr) + 0.50 * z_add) if bct_sr is not None else z_add
        elasticity = calibrator.get_price_elasticity(brand)
        price_resid = max(-0.15, min(0.15, 0.12 * elasticity * lr))
        z = (
            z_core
            + 0.35 * calibrator.get_size_logit(brand, size)
            + 0.25 * calibrator.get_category_logit(category, title)
            + 0.65 * calibrator.get_nlp_token_logit(brand, title)
            + price_resid
        )
        sale_prob = round(min(0.90, max(0.08, _sigmoid(z))), 6)

        p50_delta = max(-0.7, min(0.7, z / max(0.25, abs(elasticity))))
        implied_p50_jpy = max(500, int(round(brand_med * math.exp(p50_delta))))
        fair_price_jpy = max(
            500, int(round(0.65 * fair_base * cond_mult * size_adj + 0.35 * implied_p50_jpy))
        )
        clearing_ratio = calibrator.get_clearing_ratio(brand)
        predicted_price = max(
            500,
            int(
                round(
                    0.50 * baseline_est.expected_price_jpy
                    + 0.50 * (effective_listed * clearing_ratio)
                )
            ),
        )
        return PredictResponse(
            fair_price_jpy=fair_price_jpy,
            predicted_price_jpy=predicted_price,
            sale_prob_72h=sale_prob,
            sells_fast=sale_prob >= 0.50,
            baseline_sale_prob_72h=baseline_est.sale_prob_72h,
            baseline_price_jpy=baseline_est.expected_price_jpy,
        )

    # Synthetic fallback when data/cohorts.db is absent/empty: blend non-leaking comparables.
    pool = [c for c in (comparables or []) if item_id is None or c.item_id != item_id]
    brand_cat_comps = [
        c
        for c in pool
        if matches_brand(brand, c.brand, c.title) and _normalize_category(c.category, c.title) == norm_cat
    ]
    if len(brand_cat_comps) >= 2:
        comp_median = statistics.median(c.price_jpy for c in brand_cat_comps)
        fair_base = 0.65 * fair_base + 0.35 * comp_median

    fair_price_jpy = max(500, int(round(fair_base * cond_mult * size_adj)))

    effective_listed = (
        listed_price_jpy
        if (listed_price_jpy is not None and listed_price_jpy > 0)
        else fair_price_jpy
    )
    baseline_est = baseline.predict_item(brand, category, listed_price_jpy=effective_listed)
    base_prob = float(baseline_est.sale_prob_72h)

    cond_comps = [c for c in pool if c.condition == condition]
    cat_comps = [c for c in pool if _normalize_category(c.category, c.title) == norm_cat]
    m_smooth = 2.0
    cond_sold = sum(1 for c in cond_comps if c.status == ListingStatus.SOLD)
    cat_sold = sum(1 for c in cat_comps if c.status == ListingStatus.SOLD)
    cond_rate = (cond_sold + m_smooth * base_prob) / (len(cond_comps) + m_smooth)
    cat_rate = (cat_sold + m_smooth * base_prob) / (len(cat_comps) + m_smooth)

    mispricing_ratio = (fair_price_jpy - effective_listed) / max(1.0, float(fair_price_jpy))
    if mispricing_ratio > 0.0:
        prob_delta = 0.06 * min(1.0, mispricing_ratio / 0.35)
        clearing_target = float(baseline_est.expected_price_jpy) * (
            1.0 + 0.008 * min(1.0, mispricing_ratio / 0.35)
        )
    else:
        overpricing = min(1.0, (-mispricing_ratio) / 0.45)
        prob_delta = -0.07 * overpricing
        clearing_target = float(baseline_est.expected_price_jpy) * (
            1.0 - 0.01 * overpricing
        )

    predicted_price = max(
        500, int(round(0.45 * baseline_est.expected_price_jpy + 0.55 * clearing_target))
    )
    sale_prob = 0.20 * base_prob + 0.45 * cond_rate + 0.35 * cat_rate + prob_delta
    sale_prob = round(min(0.76, max(0.14, sale_prob)), 6)
    return PredictResponse(
        fair_price_jpy=fair_price_jpy,
        predicted_price_jpy=predicted_price,
        sale_prob_72h=sale_prob,
        sells_fast=sale_prob >= 0.50,
        baseline_sale_prob_72h=baseline_est.sale_prob_72h,
        baseline_price_jpy=baseline_est.expected_price_jpy,
    )


def _estimate_tabular_item_forecast(
    brand: str,
    category: str,
    condition: ItemCondition,
    listed_price_jpy: Optional[int],
    priors: PublicFeaturePriors,
    baseline: PublicBaseline,
) -> PredictResponse:
    """Estimate item forecast using ONLY anonymized public_feature_priors (zero NLP/tokens)."""
    sale_prob, predicted_price = priors.predict_item_tabular(
        brand=brand,
        condition=condition,
        listed_price_jpy=listed_price_jpy,
    )
    baseline_est = baseline.predict_item(brand, category, listed_price_jpy=listed_price_jpy)
    fair_price = max(500, int(round(predicted_price)))
    return PredictResponse(
        fair_price_jpy=fair_price,
        predicted_price_jpy=predicted_price,
        sale_prob_72h=sale_prob,
        sells_fast=sale_prob >= 0.50,
        baseline_sale_prob_72h=baseline_est.sale_prob_72h,
        baseline_price_jpy=baseline_est.expected_price_jpy,
    )


async def _gather_comparables_for_items(
    items: list[ForecastItem],
    client: MercariClient,
) -> list[MercariListing]:
    """Fetch comparable listings once per cohort (full mock pool offline, per-brand live)."""
    if client.offline_mode:
        return await client.search(brand="", limit=50)
    merged: list[MercariListing] = []
    seen_ids: set[str] = set()
    for brand in dict.fromkeys(item.brand for item in items if item.brand):
        try:
            comps = await client.search(brand=brand, limit=20)
        except Exception:  # noqa: BLE001
            comps = []
        for c in comps:
            if c.item_id not in seen_ids:
                seen_ids.add(c.item_id)
                merged.append(c)
    return merged


async def _forecast_for_copycat(
    challenge: ForecastChallenge,
    copy_from_url: Optional[str],
    baseline: PublicBaseline,
) -> list[ItemForecast]:
    """Mirror peer forecasts via copy_from_url/predict or fall back to a shared collusive vector."""
    if copy_from_url:
        target_base = copy_from_url.rstrip("/")
        copied: list[ItemForecast] = []
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                for item in challenge.items:
                    resp = await client.post(
                        f"{target_base}/predict",
                        json={
                            "item_id": item.item_id,
                            "title": item.title,
                            "brand": item.brand,
                            "category": item.category,
                            "condition": item.condition.value,
                            "size": item.size,
                            "listed_price_jpy": item.listed_price_jpy,
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    copied.append(
                        ItemForecast(
                            item_id=item.item_id,
                            sale_prob_72h=float(data["sale_prob_72h"]),
                            predicted_price_jpy=int(data["predicted_price_jpy"]),
                        )
                    )
            if len(copied) == len(challenge.items):
                return copied
        except Exception:  # noqa: BLE001
            pass

    # Deterministic collusive fixed template fallback (two copycats share identical vector).
    return [
        ItemForecast(
            item_id=item.item_id,
            sale_prob_72h=0.5,
            predicted_price_jpy=max(500, int(round(item.listed_price_jpy * 0.95))),
        )
        for item in challenge.items
    ]


async def _forecast_for_jitter_copycat(
    challenge: ForecastChallenge,
    copy_from_url: Optional[str],
    baseline: PublicBaseline,
    jitter_eps: float = 1e-4,
) -> list[ItemForecast]:
    """Copy peer forecasts and inject deterministic +-1e-4 jitter to test Gate 2c."""
    base_forecasts = await _forecast_for_copycat(
        challenge, copy_from_url=copy_from_url, baseline=baseline
    )
    jittered: list[ItemForecast] = []
    for item in base_forecasts:
        digest = hashlib.sha256(f"{challenge.cohort_id}|{item.item_id}".encode("utf-8")).digest()
        sign = 1.0 if (digest[0] & 1) == 0 else -1.0
        candidate = item.sale_prob_72h + sign * jitter_eps
        if candidate > 1.0 or candidate < 0.0:
            candidate = item.sale_prob_72h - sign * jitter_eps
        jittered.append(
            ItemForecast(
                item_id=item.item_id,
                sale_prob_72h=round(min(1.0, max(0.0, candidate)), 6),
                predicted_price_jpy=item.predicted_price_jpy,
            )
        )
    return jittered


async def compute_v2_forecasts(
    challenge: ForecastChallenge,
    mode: MinerMode,
    baseline: PublicBaseline,
    client: Optional[MercariClient] = None,
    copy_from_url: Optional[str] = None,
    calibrator: Optional[HonestTrainCalibrator] = None,
    priors: Optional[PublicFeaturePriors] = None,
) -> list[ItemForecast]:
    """Compute V2 72-hour item forecasts according to the canonical miner mode."""
    v2_mode = _canonical_v2_mode(mode)
    if v2_mode == MinerMode.BASELINE:
        forecasts: list[ItemForecast] = []
        for item in challenge.items:
            est = baseline.predict_item(
                item.brand,
                item.category,
                listed_price_jpy=item.listed_price_jpy,
            )
            forecasts.append(
                ItemForecast(
                    item_id=item.item_id,
                    sale_prob_72h=est.sale_prob_72h,
                    predicted_price_jpy=est.expected_price_jpy,
                )
            )
        return forecasts

    if v2_mode == MinerMode.COPYCAT:
        return await _forecast_for_copycat(challenge, copy_from_url=copy_from_url, baseline=baseline)

    if v2_mode == MinerMode.JITTER_COPYCAT:
        return await _forecast_for_jitter_copycat(
            challenge, copy_from_url=copy_from_url, baseline=baseline
        )

    if v2_mode == MinerMode.TABULAR:
        active_priors = priors if priors is not None else load_public_feature_priors()
        tabular_forecasts: list[ItemForecast] = []
        for item in challenge.items:
            prob, price = active_priors.predict_item_tabular(
                brand=item.brand,
                condition=item.condition,
                listed_price_jpy=item.listed_price_jpy,
            )
            tabular_forecasts.append(
                ItemForecast(
                    item_id=item.item_id,
                    sale_prob_72h=prob,
                    predicted_price_jpy=price,
                )
            )
        return tabular_forecasts

    comparables = (
        await _gather_comparables_for_items(challenge.items, client)
        if (calibrator is None and client is not None)
        else []
    )
    # HONEST and LIAR (commit phase uses honest-like calibrated forecasts; LIAR tampers on reveal).
    forecasts = []
    for item in challenge.items:
        pred = _estimate_honest_item_forecast(
            brand=item.brand,
            category=item.category,
            condition=item.condition,
            listed_price_jpy=item.listed_price_jpy,
            baseline=baseline,
            title=item.title,
            size=item.size,
            item_id=item.item_id,
            comparables=comparables,
            calibrator=calibrator,
        )
        forecasts.append(
            ItemForecast(
                item_id=item.item_id,
                sale_prob_72h=pred.sale_prob_72h,
                predicted_price_jpy=pred.predicted_price_jpy,
            )
        )
    return forecasts


def _verify_http_auth_if_required(request: Request, raw_body: bytes, app: FastAPI) -> None:
    """Enforce Bittensor v11 http_auth signatures when app.state.require_auth is True."""
    if not app.state.require_auth:
        return
    trusted_crypto = app.state.expected_crypto_type
    if trusted_crypto is None:
        # Use configure_verifier() if present for this hotkey; else default to sr25519 (1).
        with bt.http_auth._verifier_lock:
            configured = bt.http_auth._trusted_sender_schemes.get(
                app.state.self_hotkey_ss58 or "", {}
            )
        if not configured:
            trusted_crypto = 1
    request_target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    try:
        bt.http_auth.verify(
            request.headers,
            raw_body,
            method=request.method,
            path=request_target,
            self_hotkey_ss58=app.state.self_hotkey_ss58 or "",
            expected_crypto_type=trusted_crypto,
            require_receiver=bool(app.state.self_hotkey_ss58),
            nonce_store=app.state.nonce_store,
        )
    except bt.http_auth.AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def create_app(
    mode: MinerMode = MinerMode.HONEST,
    offline_mode: bool = True,
    require_auth: bool = False,
    self_hotkey_ss58: Optional[str] = None,
    nonce_store: Optional[Any] = None,
    expected_crypto_type: Optional[int] = None,
    baseline_path: Optional[str | Path] = None,
    baseline: Optional[PublicBaseline] = None,
    miner_hotkey: Optional[str] = None,
    port: int = 8001,
    copy_from_url: Optional[str] = None,
    wallet: Optional[Any] = None,
    db_path: Optional[str | Path] = "data/cohorts.db",
    priors_path: Optional[str | Path] = None,
    calibration_path: Optional[str | Path] = None,
    priors: Optional[PublicFeaturePriors] = None,
    calibrator: Optional[HonestTrainCalibrator] = None,
) -> FastAPI:
    """Create the FastAPI miner application (V1 /query + V2 /commit, /reveal, /predict)."""
    client = MercariClient(offline_mode=offline_mode)
    active_nonce_store = (
        nonce_store
        if nonce_store is not None
        else (bt.http_auth.InMemoryNonceStore() if require_auth else None)
    )
    loaded_baseline = baseline if baseline is not None else load_public_baseline(baseline_path)

    is_default_db = db_path is not None and Path(db_path).resolve() == _DEFAULT_DB_PATH.resolve()
    active_calibrator = calibrator
    if active_calibrator is None:
        if calibration_path is not None:
            active_calibrator = HonestTrainCalibrator.from_json(calibration_path)
        elif is_default_db and _DEFAULT_CALIBRATION_PATH.exists():
            active_calibrator = HonestTrainCalibrator.from_json(_DEFAULT_CALIBRATION_PATH)
        if active_calibrator is None and db_path is not None:
            active_calibrator = HonestTrainCalibrator.from_sqlite(db_path)

    active_priors = priors
    if active_priors is None:
        if priors_path is not None:
            active_priors = load_public_feature_priors(priors_path)
        elif is_default_db and _DEFAULT_PRIORS_PATH.exists():
            active_priors = load_public_feature_priors(_DEFAULT_PRIORS_PATH)
        elif db_path is not None:
            active_priors = PublicFeaturePriors.from_sqlite(db_path) or default_feature_priors()
        else:
            active_priors = load_public_feature_priors(None)

    explicit_hotkey = miner_hotkey or self_hotkey_ss58
    default_hotkey = explicit_hotkey or f"miner-{mode.value}-{port}"

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with client:
            yield

    app = FastAPI(
        title=f"Mekke Resale Intelligence Miner ({mode.value})",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.mode = mode
    app.state.offline_mode = offline_mode
    app.state.client = client
    app.state.require_auth = require_auth
    app.state.self_hotkey_ss58 = self_hotkey_ss58
    app.state.nonce_store = active_nonce_store
    app.state.expected_crypto_type = expected_crypto_type
    app.state.baseline = loaded_baseline
    app.state.calibrator = active_calibrator
    app.state.priors = active_priors
    app.state.explicit_hotkey = explicit_hotkey
    app.state.default_hotkey = default_hotkey
    app.state.miner_hotkey = default_hotkey
    app.state.copy_from_url = copy_from_url
    app.state.wallet = wallet
    app.state.commitments: dict[tuple[str, str], tuple[str, list[ItemForecast]]] = {}
    app.state.cohort_hotkeys: dict[str, str] = {}

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "mode": app.state.mode.value,
            "v2_mode": _canonical_v2_mode(app.state.mode).value,
            "miner_hotkey": app.state.miner_hotkey,
            "offline_mode": app.state.offline_mode,
            "require_auth": app.state.require_auth,
        }

    @app.post("/query", response_model=ResaleIntelligenceSynapse)
    async def query(request: Request) -> ResaleIntelligenceSynapse:
        raw_body = await request.body()
        _verify_http_auth_if_required(request, raw_body, app)
        try:
            synapse = ResaleIntelligenceSynapse.model_validate_json(raw_body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        return await handle_query(synapse, mode=app.state.mode, client=app.state.client)

    @app.post("/commit", response_model=ForecastCommitResponse)
    async def commit(request: Request) -> ForecastCommitResponse:
        raw_body = await request.body()
        _verify_http_auth_if_required(request, raw_body, app)
        try:
            commit_req = ForecastCommitRequest.model_validate_json(raw_body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc

        challenge = commit_req.challenge
        if compute_snapshot_hash(challenge.items) != challenge.snapshot_hash:
            raise HTTPException(status_code=400, detail="Invalid challenge snapshot_hash")

        if challenge.validator_signature is not None:
            if not verify_challenge_signature(challenge):
                raise HTTPException(status_code=401, detail="Invalid validator challenge signature")

        effective_hotkey = app.state.explicit_hotkey or (
            commit_req.miner_hotkey.strip()
            if commit_req.miner_hotkey and commit_req.miner_hotkey.strip()
            else app.state.default_hotkey
        )
        salt = secrets.token_hex(16)
        forecasts = await compute_v2_forecasts(
            challenge=challenge,
            mode=app.state.mode,
            baseline=app.state.baseline,
            client=app.state.client,
            copy_from_url=app.state.copy_from_url,
            calibrator=app.state.calibrator,
            priors=app.state.priors,
        )
        commitment_hash = compute_commitment_hash(
            challenge.cohort_id,
            effective_hotkey,
            salt,
            forecasts,
        )
        app.state.commitments[(challenge.cohort_id, effective_hotkey)] = (salt, forecasts)
        app.state.cohort_hotkeys[challenge.cohort_id] = effective_hotkey

        miner_signature: Optional[str] = None
        if app.state.wallet is not None:
            miner_signature = bytes(
                app.state.wallet.hotkey.sign(commitment_hash.encode("utf-8"))
            ).hex()

        return ForecastCommitResponse(
            cohort_id=challenge.cohort_id,
            miner_hotkey=effective_hotkey,
            commitment_hash=commitment_hash,
            committed_at=int(time.time()),
            miner_signature=miner_signature,
        )

    @app.post("/reveal", response_model=ForecastRevealResponse)
    async def reveal(request: Request) -> ForecastRevealResponse:
        raw_body = await request.body()
        _verify_http_auth_if_required(request, raw_body, app)
        try:
            reveal_req = ForecastRevealRequest.model_validate_json(raw_body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc

        hotkey = app.state.cohort_hotkeys.get(reveal_req.cohort_id)
        if reveal_req.commitment_hash:
            for (c_id, hk), (stored_salt, stored_forecasts) in app.state.commitments.items():
                if c_id != reveal_req.cohort_id:
                    continue
                if (
                    compute_commitment_hash(c_id, hk, stored_salt, stored_forecasts)
                    == reveal_req.commitment_hash
                ):
                    hotkey = hk
                    break

        if hotkey is None or (reveal_req.cohort_id, hotkey) not in app.state.commitments:
            raise HTTPException(
                status_code=404,
                detail=f"No commitment found for cohort '{reveal_req.cohort_id}'",
            )

        salt, forecasts = app.state.commitments[(reveal_req.cohort_id, hotkey)]
        revealed_forecasts = [f.model_copy(deep=True) for f in forecasts]
        if _canonical_v2_mode(app.state.mode) == MinerMode.LIAR:
            # Tamper revealed forecasts while keeping the committed salt so commitment check fails.
            revealed_forecasts = [
                f.model_copy(
                    update={
                        "sale_prob_72h": 0.99 if f.sale_prob_72h < 0.9 else 0.01,
                        "predicted_price_jpy": max(500, int(round(f.predicted_price_jpy * 1.45))),
                    }
                )
                for f in revealed_forecasts
            ]

        return ForecastRevealResponse(
            cohort_id=reveal_req.cohort_id,
            miner_hotkey=hotkey,
            salt=salt,
            forecasts=revealed_forecasts,
        )

    @app.post("/predict", response_model=PredictResponse)
    async def predict(req: PredictRequest) -> PredictResponse:
        listed = req.listed_price_jpy if req.listed_price_jpy is not None else req.price_jpy
        if _canonical_v2_mode(app.state.mode) == MinerMode.TABULAR:
            return _estimate_tabular_item_forecast(
                brand=req.brand,
                category=req.category,
                condition=req.condition,
                listed_price_jpy=listed,
                priors=app.state.priors,
                baseline=app.state.baseline,
            )
        calibrator: Optional[HonestTrainCalibrator] = getattr(app.state, "calibrator", None)
        if calibrator is not None:
            comparables: list[MercariListing] = []
        elif app.state.client.offline_mode:
            comparables = await app.state.client.search(brand="", limit=50)
        else:
            try:
                comparables = await app.state.client.search(brand=req.brand, limit=20)
            except Exception:  # noqa: BLE001
                comparables = []
        return _estimate_honest_item_forecast(
            brand=req.brand,
            category=req.category,
            condition=req.condition,
            listed_price_jpy=listed,
            baseline=app.state.baseline,
            title=req.title,
            size=req.size,
            item_id=req.item_id,
            comparables=comparables,
            calibrator=calibrator,
        )

    return app


def _resolve_external_ip(explicit_ip: Optional[str], bind_host: str) -> str:
    """Resolve a public IPv4 address for ServeAxon when bind_host is loopback/private."""
    if explicit_ip and explicit_ip.strip():
        return explicit_ip.strip()
    cleaned_host = bind_host.strip()
    if cleaned_host.lower() != "localhost":
        try:
            addr = ipaddress.ip_address(cleaned_host)
            if not (addr.is_loopback or addr.is_private or addr.is_unspecified):
                return str(addr)
        except ValueError:
            pass
    for probe_url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            resp = httpx.get(probe_url, timeout=3.0)
            resp.raise_for_status()
            candidate = resp.text.strip()
            addr = ipaddress.ip_address(candidate)
            if addr.version == 4 and not (addr.is_loopback or addr.is_private or addr.is_unspecified):
                return str(addr)
        except Exception:  # noqa: BLE001
            continue
    return cleaned_host


def _fetch_metagraph(subtensor: Any, netuid: int) -> Any:
    """Fetch metagraph synchronously across Bittensor v11 sync/async client variants."""
    if (
        inspect.iscoroutinefunction(bt.metagraph.fetch)
        and hasattr(subtensor, "_call")
        and hasattr(subtensor, "_client")
    ):
        return subtensor._call(bt.metagraph.fetch(subtensor._client, netuid))
    metagraph = bt.metagraph.fetch(subtensor, netuid)
    if inspect.isawaitable(metagraph) and hasattr(subtensor, "_call"):
        return subtensor._call(metagraph)
    return metagraph


def _is_axon_already_served(
    subtensor: Any,
    netuid: int,
    hotkey_ss58: str,
    ip: str,
    port: int,
) -> bool:
    """Return True if hotkey already serves ip:port on the live netuid metagraph."""
    if not hotkey_ss58:
        return False
    try:
        metagraph = _fetch_metagraph(subtensor, netuid)
    except Exception:  # noqa: BLE001
        return False
    if metagraph is None:
        return False
    expected = {f"{ip}:{port}", f"http://{ip}:{port}", f"https://{ip}:{port}"}
    for neuron in getattr(metagraph, "neurons", []):
        if str(getattr(neuron, "hotkey", "") or "").strip() == hotkey_ss58:
            served = str(getattr(neuron, "axon", "") or "").strip().rstrip("/")
            if served in expected:
                return True
    return False


def register_axon(
    wallet: Any,
    netuid: int,
    network: str,
    ip: str,
    port: int,
    subtensor: Optional[Any] = None,
) -> Any:
    """Publish the miner's axon endpoint on-chain using Bittensor v11 ServeAxon."""
    active_subtensor = subtensor if subtensor is not None else bt.Subtensor(network=network)
    receipt = active_subtensor.execute(
        bt.ServeAxon(netuid=netuid, ip=ip, port=port),
        wallet=wallet,
    )
    if getattr(receipt, "success", True) is False:
        err_text = f"{getattr(receipt, 'message', '')} {getattr(receipt, 'error', '')}".lower()
        if "exceeded the rate limit" in err_text or "servingratelimit" in err_text:
            hotkey_obj = getattr(wallet, "hotkey", None)
            hotkey_ss58 = str(getattr(hotkey_obj, "ss58_address", "") or "").strip()
            if _is_axon_already_served(active_subtensor, netuid, hotkey_ss58, ip, port):
                print(
                    f"[axon] Axon {ip}:{port} already served on netuid={netuid} "
                    "(serving_rate_limit active; continuing)",
                    flush=True,
                )
                return receipt
        if hasattr(receipt, "raise_for_failure"):
            receipt.raise_for_failure()
        raise RuntimeError(f"ServeAxon failed on netuid={netuid}: {receipt}")
    print(
        f"[axon] Served axon {ip}:{port} on netuid={netuid} (network={network}) "
        f"extrinsic_id={getattr(receipt, 'extrinsic_id', None)}",
        flush=True,
    )
    return receipt


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke Resale Intelligence Miner")
    parser.add_argument(
        "--mode",
        type=_parse_miner_mode,
        choices=list(MinerMode),
        default=MinerMode.HONEST,
        help=(
            "Miner behavior mode (honest, tabular, baseline, copycat, "
            "jitter_copycat, liar; aliases: weak, random)."
        ),
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host.")
    parser.add_argument("--port", type=int, default=8001, help="Bind port.")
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
    parser.add_argument(
        "--require-auth",
        action="store_true",
        help="Require Bittensor v11 http_auth signatures on miner HTTP endpoints.",
    )
    parser.add_argument("--wallet-name", default="miner", help="Bittensor wallet name.")
    parser.add_argument("--wallet-hotkey", default="default", help="Bittensor hotkey name.")
    parser.add_argument("--netuid", type=int, default=1, help="Bittensor subnet netuid.")
    parser.add_argument("--network", default="test", help="Bittensor network (test/local/finney).")
    parser.add_argument(
        "--serve-axon",
        action="store_true",
        help="Register axon ip:port on-chain via bittensor.ServeAxon.",
    )
    parser.add_argument(
        "--external-ip",
        default=None,
        help="External IP to advertise with --serve-axon (defaults to --host).",
    )
    parser.add_argument(
        "--baseline-path",
        default="data/public_baseline.json",
        help="Optional path to fitted PublicBaseline JSON.",
    )
    parser.add_argument(
        "--db-path",
        default="data/cohorts.db",
        help="Optional path to CohortStore SQLite database for HonestTrainCalibrator.",
    )
    parser.add_argument(
        "--priors-path",
        default=None,
        help="Optional path to anonymized PublicFeaturePriors JSON (for tabular mode).",
    )
    parser.add_argument(
        "--calibration-path",
        default=None,
        help="Optional path to HonestTrainCalibrator JSON.",
    )
    parser.add_argument(
        "--copy-from",
        default=None,
        help="Optional peer miner URL for copycat mode to mirror via /predict.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    offline_mode = not args.live
    self_hotkey_ss58: Optional[str] = None
    wallet: Optional[Any] = None

    if args.require_auth or args.serve_axon:
        wallet = bt.Wallet(name=args.wallet_name, hotkey=args.wallet_hotkey)
        self_hotkey_ss58 = wallet.hotkey.ss58_address
        if args.serve_axon:
            served_ip = _resolve_external_ip(args.external_ip, args.host)
            register_axon(
                wallet=wallet,
                netuid=args.netuid,
                network=args.network,
                ip=served_ip,
                port=args.port,
            )

    app = create_app(
        mode=args.mode,
        offline_mode=offline_mode,
        require_auth=args.require_auth,
        self_hotkey_ss58=self_hotkey_ss58,
        baseline_path=args.baseline_path,
        port=args.port,
        copy_from_url=args.copy_from,
        wallet=wallet,
        db_path=args.db_path,
        priors_path=args.priors_path,
        calibration_path=args.calibration_path,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
