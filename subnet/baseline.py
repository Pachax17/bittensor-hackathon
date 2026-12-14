"""Public empirical baseline for 72-hour Mercari resale probability and clearing price."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import statistics
from typing import Any, Iterable, Mapping, Optional

from pydantic import BaseModel, Field

from subnet.mercari import refine_category
from subnet.protocol import CANONICAL_CATEGORIES, DEFAULT_CATEGORY
from subnet.scoring import normalize_brand_text, resolve_brand_key

DEFAULT_LAPLACE_M = 5.0
DEFAULT_GLOBAL_SALE_RATE_72H = 0.28
DEFAULT_GLOBAL_MEDIAN_PRICE_JPY = 24000
DEFAULT_MEDIAN_CLEARING_RATIO = 0.96


class BaselineEstimate(BaseModel):
    """Point estimate from the public historical baseline for a single listing."""

    sale_prob_72h: float = Field(..., ge=0.0, le=1.0)
    expected_price_jpy: int = Field(..., gt=0)
    bucket_key: str
    sample_size: int = Field(..., ge=0)


class BaselineBucketStats(BaseModel):
    """Aggregated empirical stats for one hierarchical bucket."""

    key: str
    total: int = Field(..., ge=0)
    sold_72h: int = Field(..., ge=0)
    sale_rate_72h: float = Field(..., ge=0.0, le=1.0)
    median_price_jpy: int = Field(..., gt=0)
    median_clearing_ratio: float = Field(default=DEFAULT_MEDIAN_CLEARING_RATIO, gt=0.0)


def _clamp_prob(prob: float) -> float:
    return max(0.0, min(1.0, float(prob)))


def _clamp_ratio(ratio: float) -> float:
    return max(0.30, min(1.20, float(ratio)))


def _read_field(record: Mapping[str, Any] | BaseModel, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _normalize_category(category: Optional[str], title: Optional[str] = None) -> str:
    if category and category in CANONICAL_CATEGORIES:
        return category
    return refine_category(category, title) if (category or title) else DEFAULT_CATEGORY


class PublicBaseline(BaseModel):
    """Hierarchical empirical baseline (brand+category -> brand -> category -> global)."""

    source: str = "default"
    fitted_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    laplace_m: float = Field(default=DEFAULT_LAPLACE_M, ge=0.0)
    global_sale_rate_72h: float = Field(default=DEFAULT_GLOBAL_SALE_RATE_72H, ge=0.0, le=1.0)
    global_median_price_jpy: int = Field(default=DEFAULT_GLOBAL_MEDIAN_PRICE_JPY, gt=0)
    global_clearing_ratio: float = Field(default=DEFAULT_MEDIAN_CLEARING_RATIO, gt=0.0)
    total_records: int = Field(default=0, ge=0)
    buckets: dict[str, BaselineBucketStats] = Field(default_factory=dict)

    def _lookup_bucket(self, brand: str, category: str) -> Optional[BaselineBucketStats]:
        norm_brand = normalize_brand_text(brand)
        canon_brand = resolve_brand_key(brand)
        brand_candidates: list[str] = []
        for candidate in (norm_brand, canon_brand):
            if candidate and candidate not in brand_candidates:
                brand_candidates.append(candidate)
        if "number n ine" in brand_candidates and "number nine" not in brand_candidates:
            brand_candidates.append("number nine")
        if "number nine" in brand_candidates and "number n ine" not in brand_candidates:
            brand_candidates.append("number n ine")

        for b_key in brand_candidates:
            specific = self.buckets.get(f"{b_key}::{category}")
            if specific is not None and specific.total > 0:
                return specific

        for b_key in brand_candidates:
            brand_only = self.buckets.get(f"{b_key}::*")
            if brand_only is not None and brand_only.total > 0:
                return brand_only

        cat_only = self.buckets.get(f"*::{category}")
        if cat_only is not None and cat_only.total > 0:
            return cat_only

        return None

    def predict_item(
        self,
        brand: str,
        category: str,
        listed_price_jpy: Optional[int] = None,
    ) -> BaselineEstimate:
        """Predict 72h sale probability (Laplace-smoothed) and expected clearing price."""
        norm_cat = _normalize_category(category)
        bucket = self._lookup_bucket(brand, norm_cat)

        if bucket is None:
            prob = _clamp_prob(self.global_sale_rate_72h)
            if listed_price_jpy is not None and listed_price_jpy > 0:
                price = max(1, int(round(listed_price_jpy * self.global_clearing_ratio)))
            else:
                price = self.global_median_price_jpy
            return BaselineEstimate(
                sale_prob_72h=round(prob, 6),
                expected_price_jpy=price,
                bucket_key="*::*",
                sample_size=0,
            )

        m = self.laplace_m
        smoothed_prob = (bucket.sold_72h + m * self.global_sale_rate_72h) / (bucket.total + m)
        if listed_price_jpy is not None and listed_price_jpy > 0:
            expected_price = max(1, int(round(listed_price_jpy * bucket.median_clearing_ratio)))
        else:
            expected_price = bucket.median_price_jpy

        return BaselineEstimate(
            sale_prob_72h=round(_clamp_prob(smoothed_prob), 6),
            expected_price_jpy=expected_price,
            bucket_key=bucket.key,
            sample_size=bucket.total,
        )

    @classmethod
    def fit_from_records(
        cls,
        records: Iterable[Mapping[str, Any] | BaseModel],
        source: str = "empirical",
        laplace_m: float = DEFAULT_LAPLACE_M,
        global_sale_rate_72h: float = DEFAULT_GLOBAL_SALE_RATE_72H,
        global_median_price_jpy: int = DEFAULT_GLOBAL_MEDIAN_PRICE_JPY,
    ) -> "PublicBaseline":
        """Fit hierarchical buckets from lifecycle records."""
        grouped: dict[str, list[tuple[bool, int, Optional[float]]]] = {}
        valid_count = 0

        for rec in records:
            raw_brand = str(_read_field(rec, "brand", "") or "").strip()
            norm_brand = normalize_brand_text(raw_brand)
            if not norm_brand:
                continue

            raw_cat = _read_field(rec, "category", None)
            title = _read_field(rec, "title", None) or _read_field(rec, "title_en", None)
            norm_cat = _normalize_category(str(raw_cat) if raw_cat else None, str(title) if title else None)

            listed_price = _read_field(rec, "listed_price_jpy", None)
            clearing_price = _read_field(rec, "clearing_price_jpy", None)
            sold_flag = bool(_read_field(rec, "sold_within_72h", False))

            listed_int = int(listed_price) if listed_price is not None and int(listed_price) > 0 else 0
            clearing_int = int(clearing_price) if clearing_price is not None and int(clearing_price) > 0 else 0
            ref_price = clearing_int if (sold_flag and clearing_int > 0) else (listed_int or clearing_int)
            if ref_price <= 0:
                continue

            ratio: Optional[float] = None
            if sold_flag and listed_int > 0 and clearing_int > 0:
                ratio = _clamp_ratio(clearing_int / listed_int)

            valid_count += 1
            entry = (sold_flag, ref_price, ratio)
            for key in (f"{norm_brand}::{norm_cat}", f"{norm_brand}::*", f"*::{norm_cat}"):
                grouped.setdefault(key, []).append(entry)

        buckets: dict[str, BaselineBucketStats] = {}
        for key, items in sorted(grouped.items()):
            total = len(items)
            sold_72h = sum(1 for sold, _, _ in items if sold)
            sold_prices = [price for sold, price, _ in items if sold]
            all_prices = [price for _, price, _ in items]
            ratios = [r for _, _, r in items if r is not None]

            med_price = int(round(statistics.median(sold_prices or all_prices)))
            med_ratio = (
                round(float(statistics.median(ratios)), 6)
                if ratios
                else DEFAULT_MEDIAN_CLEARING_RATIO
            )
            buckets[key] = BaselineBucketStats(
                key=key,
                total=total,
                sold_72h=sold_72h,
                sale_rate_72h=round(sold_72h / total, 6),
                median_price_jpy=max(1, med_price),
                median_clearing_ratio=med_ratio,
            )

        return cls(
            source=source,
            laplace_m=laplace_m,
            global_sale_rate_72h=global_sale_rate_72h,
            global_median_price_jpy=global_median_price_jpy,
            total_records=valid_count,
            buckets=buckets,
        )

    def save_json(self, path: str | Path) -> Path:
        """Persist baseline to JSON on disk."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        return target

    @classmethod
    def load_json(cls, path: str | Path) -> "PublicBaseline":
        """Load baseline from a JSON file."""
        source_path = Path(path)
        return cls.model_validate_json(source_path.read_text(encoding="utf-8"))


_DEFAULT_BRAND_PRIORS: dict[str, tuple[int, int, int, float]] = {
    # brand: (total, sold_72h, median_price_jpy, median_clearing_ratio)
    "Comme des Garcons": (120, 46, 22000, 0.96),
    "Yohji Yamamoto": (100, 34, 35000, 0.95),
    "Junya Watanabe": (70, 22, 30000, 0.95),
    "Issey Miyake": (95, 36, 32000, 0.96),
    "Kapital": (90, 38, 42000, 0.97),
    "Visvim": (80, 26, 55000, 0.94),
    "Needles": (110, 48, 24000, 0.97),
    "Undercover": (85, 29, 28000, 0.95),
    "Number Nine": (75, 24, 26000, 0.95),
}

_DEFAULT_CATEGORY_PRIORS: dict[str, tuple[int, int, int, float]] = {
    "Outerwear": (140, 42, 42000, 0.95),
    "Tops": (160, 58, 14500, 0.96),
    "Shirts": (110, 33, 19500, 0.96),
    "Knitwear": (90, 27, 25000, 0.95),
    "Bottoms": (130, 40, 26000, 0.96),
    "Footwear": (75, 22, 34000, 0.95),
    "Bags": (80, 26, 24000, 0.96),
    "Accessories": (95, 34, 13000, 0.97),
    "Other": (50, 12, 20000, 0.95),
}


def default_baseline() -> PublicBaseline:
    """Return realistic default brand and category priors for cold-start operation."""
    buckets: dict[str, BaselineBucketStats] = {}

    for brand, (total, sold_72h, median_price, ratio) in _DEFAULT_BRAND_PRIORS.items():
        norm_brand = normalize_brand_text(brand)
        key = f"{norm_brand}::*"
        buckets[key] = BaselineBucketStats(
            key=key,
            total=total,
            sold_72h=sold_72h,
            sale_rate_72h=round(sold_72h / total, 6),
            median_price_jpy=median_price,
            median_clearing_ratio=ratio,
        )

    for category, (total, sold_72h, median_price, ratio) in _DEFAULT_CATEGORY_PRIORS.items():
        key = f"*::{category}"
        buckets[key] = BaselineBucketStats(
            key=key,
            total=total,
            sold_72h=sold_72h,
            sale_rate_72h=round(sold_72h / total, 6),
            median_price_jpy=median_price,
            median_clearing_ratio=ratio,
        )

    total_records = sum(v[0] for v in _DEFAULT_BRAND_PRIORS.values())
    return PublicBaseline(
        source="default_priors",
        total_records=total_records,
        buckets=buckets,
    )
