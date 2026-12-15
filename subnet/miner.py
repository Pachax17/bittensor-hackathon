"""Mekke Resale Intelligence Miner (FastAPI HTTP server + 4 behavior modes)."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from enum import Enum
import ipaddress
import math
from pathlib import Path
import secrets
import sqlite3
import statistics
import threading
import time
from typing import Any, AsyncIterator, Optional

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
    BASELINE = "baseline"
    COPYCAT = "copycat"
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
            f"Invalid miner mode '{value}'; expected honest, baseline, copycat, liar, weak, or random."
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


_CALIBRATOR_CACHE_LOCK = threading.Lock()
_CALIBRATOR_CACHE: dict[tuple[str, int], Optional["HonestTrainCalibrator"]] = {}


class HonestTrainCalibrator:
    """Read-only SQLite empirical calibrator fitted strictly on the first 80% chronological rows."""

    def __init__(
        self,
        train_global_sr: float,
        recent_global_sr: float,
        brand_drift_logit: dict[str, float],
        cond_logit: dict[str, float],
        train_count: int,
    ) -> None:
        self.train_global_sr = train_global_sr
        self.recent_global_sr = recent_global_sr
        self.global_drift_logit = _logit(recent_global_sr) - _logit(train_global_sr)
        self.brand_drift_logit = brand_drift_logit
        self.cond_logit = cond_logit
        self.train_count = train_count

    def get_brand_drift_logit(self, brand: str) -> float:
        """Return Laplace-shrunk trailing velocity shift in log-odds for brand."""
        for candidate in (normalize_brand_text(brand), resolve_brand_key(brand)):
            if candidate and candidate in self.brand_drift_logit:
                return self.brand_drift_logit[candidate]
        return self.global_drift_logit

    def get_condition_logit(self, condition: str) -> float:
        """Return Laplace-shrunk condition log-odds residual relative to train global rate."""
        key = str(condition or "unknown").strip().lower()
        return self.cond_logit.get(key, 0.0)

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

        calibrator = cls._fit_from_resolved_sqlite(resolved)
        with _CALIBRATOR_CACHE_LOCK:
            _CALIBRATOR_CACHE[cache_key] = calibrator
        return calibrator

    @classmethod
    def _fit_from_resolved_sqlite(cls, resolved: Path) -> Optional["HonestTrainCalibrator"]:
        uri = f"file:{resolved.as_posix()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        except sqlite3.Error:
            return None

        try:
            total_row = conn.execute("SELECT COUNT(*) FROM historical_lifecycle").fetchone()
            total_n = int(total_row[0]) if total_row is not None else 0
            if total_n < MIN_CHRONOLOGICAL_SPLIT_RECORDS:
                return None

            split_idx = max(1, min(total_n - 1, int(total_n * CHRONOLOGICAL_TRAIN_FRACTION)))
            recent_offset = max(0, min(split_idx - 1, int(split_idx * 0.75)))
            recent_limit = split_idx - recent_offset

            global_row = conn.execute(
                """
                WITH train_rows AS (
                    SELECT sold_within_72h
                    FROM historical_lifecycle
                    ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC
                    LIMIT ?
                )
                SELECT COUNT(*), COALESCE(SUM(COALESCE(sold_within_72h, 0)), 0)
                FROM train_rows
                """,
                (split_idx,),
            ).fetchone()
            train_total = int(global_row[0]) if global_row else 0
            train_sold = int(global_row[1]) if global_row else 0
            if train_total <= 0:
                return None
            train_global_sr = train_sold / train_total

            recent_row = conn.execute(
                """
                WITH recent_rows AS (
                    SELECT sold_within_72h
                    FROM historical_lifecycle
                    ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC
                    LIMIT ? OFFSET ?
                )
                SELECT COUNT(*), COALESCE(SUM(COALESCE(sold_within_72h, 0)), 0)
                FROM recent_rows
                """,
                (recent_limit, recent_offset),
            ).fetchone()
            recent_total = int(recent_row[0]) if recent_row else 0
            recent_sold = int(recent_row[1]) if recent_row else 0
            recent_global_sr = (recent_sold / recent_total) if recent_total > 0 else train_global_sr

            brand_train_rows = conn.execute(
                """
                WITH train_rows AS (
                    SELECT brand, sold_within_72h
                    FROM historical_lifecycle
                    ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC
                    LIMIT ?
                )
                SELECT brand, COUNT(*), COALESCE(SUM(COALESCE(sold_within_72h, 0)), 0)
                FROM train_rows
                GROUP BY brand
                """,
                (split_idx,),
            ).fetchall()

            brand_recent_rows = conn.execute(
                """
                WITH recent_rows AS (
                    SELECT brand, sold_within_72h
                    FROM historical_lifecycle
                    ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC
                    LIMIT ? OFFSET ?
                )
                SELECT brand, COUNT(*), COALESCE(SUM(COALESCE(sold_within_72h, 0)), 0)
                FROM recent_rows
                GROUP BY brand
                """,
                (recent_limit, recent_offset),
            ).fetchall()

            cond_rows = conn.execute(
                """
                WITH train_rows AS (
                    SELECT condition, sold_within_72h
                    FROM historical_lifecycle
                    ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC
                    LIMIT ?
                )
                SELECT condition, COUNT(*), COALESCE(SUM(COALESCE(sold_within_72h, 0)), 0)
                FROM train_rows
                GROUP BY condition
                """,
                (split_idx,),
            ).fetchall()
        except sqlite3.Error:
            return None
        finally:
            conn.close()

        train_by_brand: dict[str, list[int]] = {}
        for raw_brand, cnt, sold in brand_train_rows:
            norm = normalize_brand_text(str(raw_brand or ""))
            if not norm:
                continue
            acc = train_by_brand.setdefault(norm, [0, 0])
            acc[0] += int(cnt)
            acc[1] += int(sold)

        recent_by_brand: dict[str, list[int]] = {}
        for raw_brand, cnt, sold in brand_recent_rows:
            norm = normalize_brand_text(str(raw_brand or ""))
            if not norm:
                continue
            acc = recent_by_brand.setdefault(norm, [0, 0])
            acc[0] += int(cnt)
            acc[1] += int(sold)

        m_brand = 20.0
        brand_drift_logit: dict[str, float] = {}
        for norm_brand, (t_cnt, t_sold) in train_by_brand.items():
            r_cnt, r_sold = recent_by_brand.get(norm_brand, [0, 0])
            p_all_train = (t_sold + m_brand * train_global_sr) / (t_cnt + m_brand)
            p_recent = (r_sold + m_brand * recent_global_sr) / (r_cnt + m_brand)
            brand_drift_logit[norm_brand] = _logit(p_recent) - _logit(p_all_train)

        cond_counts: dict[str, list[int]] = {}
        for raw_cond, cnt, sold in cond_rows:
            norm_cond = str(raw_cond or "unknown").strip().lower()
            acc = cond_counts.setdefault(norm_cond, [0, 0])
            acc[0] += int(cnt)
            acc[1] += int(sold)

        m_cond = 30.0
        global_train_logit = _logit(train_global_sr)
        cond_logit: dict[str, float] = {}
        for cond_key, (c_cnt, c_sold) in cond_counts.items():
            p_cond = (c_sold + m_cond * train_global_sr) / (c_cnt + m_cond)
            cond_logit[cond_key] = _logit(p_cond) - global_train_logit

        return cls(
            train_global_sr=train_global_sr,
            recent_global_sr=recent_global_sr,
            brand_drift_logit=brand_drift_logit,
            cond_logit=cond_logit,
            train_count=train_total,
        )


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
        fair_price_jpy = max(500, int(round(fair_base * cond_mult * size_adj)))
        effective_listed = (
            listed_price_jpy
            if (listed_price_jpy is not None and listed_price_jpy > 0)
            else fair_price_jpy
        )
        baseline_est = baseline.predict_item(brand, category, listed_price_jpy=effective_listed)
        lr = max(
            -1.5,
            min(1.5, math.log(max(1, effective_listed) / max(1, prior_est.expected_price_jpy))),
        )
        z = (
            _logit(baseline_est.sale_prob_72h)
            + 1.25 * calibrator.get_brand_drift_logit(brand)
            + 0.80 * calibrator.get_condition_logit(condition.value)
            + (0.38 * (-lr) if lr < 0.0 else (-0.08 - 0.04 * lr))
        )
        sale_prob = round(min(0.92, max(0.08, _sigmoid(z))), 6)
        base_ratio = baseline_est.expected_price_jpy / max(1, effective_listed)
        if base_ratio >= 0.995:
            predicted_price = baseline_est.expected_price_jpy
        else:
            predicted_price = max(
                500,
                int(
                    round(
                        baseline_est.expected_price_jpy
                        * (1.0 + 0.008 * max(-1.0, min(1.0, -lr)))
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


async def compute_v2_forecasts(
    challenge: ForecastChallenge,
    mode: MinerMode,
    baseline: PublicBaseline,
    client: Optional[MercariClient] = None,
    copy_from_url: Optional[str] = None,
    calibrator: Optional[HonestTrainCalibrator] = None,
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
) -> FastAPI:
    """Create the FastAPI miner application (V1 /query + V2 /commit, /reveal, /predict)."""
    client = MercariClient(offline_mode=offline_mode)
    active_nonce_store = (
        nonce_store
        if nonce_store is not None
        else (bt.http_auth.InMemoryNonceStore() if require_auth else None)
    )
    loaded_baseline = baseline if baseline is not None else load_public_baseline(baseline_path)
    calibrator = HonestTrainCalibrator.from_sqlite(db_path) if db_path is not None else None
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
    app.state.calibrator = calibrator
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
        help="Miner behavior mode (honest, baseline, copycat, liar; aliases: weak, random).",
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
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
