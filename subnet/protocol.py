"""Pydantic v2 models and Bittensor Synapse for Mekke Resale Intelligence (Option B)."""

from __future__ import annotations

import hashlib
import json
import re
from enum import Enum
from typing import Any, Optional, Sequence

import bittensor as bt
from pydantic import BaseModel, Field, field_validator, model_validator

# Bittensor v11+ removed bt.Synapse in favor of HTTP/Pydantic models + bittensor.http_auth.
SynapseBase: type[BaseModel] = getattr(bt, "Synapse", BaseModel)

ITEM_ID_PATTERN = re.compile(r"^m\d{11}$")
MERCARI_URL_TEMPLATE = "https://jp.mercari.com/item/{item_id}"


class CanonicalCategory(str, Enum):
    """Canonical garment categories shared by miners, validators, scoring and the gateway."""

    OUTERWEAR = "Outerwear"
    TOPS = "Tops"
    SHIRTS = "Shirts"
    KNITWEAR = "Knitwear"
    BOTTOMS = "Bottoms"
    FOOTWEAR = "Footwear"
    BAGS = "Bags"
    ACCESSORIES = "Accessories"
    OTHER = "Other"


CANONICAL_CATEGORIES: tuple[str, ...] = tuple(c.value for c in CanonicalCategory)
DEFAULT_CATEGORY: str = CanonicalCategory.OTHER.value

# English synonyms (lowercase) -> canonical category. Japanese / free-text titles are
# handled by subnet.mercari.refine_category, which falls back to this mapping.
_CATEGORY_SYNONYMS: dict[str, str] = {
    **{c.value.lower(): c.value for c in CanonicalCategory},
    # Outerwear
    "outer": "Outerwear", "jacket": "Outerwear", "jackets": "Outerwear",
    "coat": "Outerwear", "coats": "Outerwear", "blazer": "Outerwear",
    "parka": "Outerwear", "blouson": "Outerwear", "vest": "Outerwear",
    "down jacket": "Outerwear", "suit": "Outerwear",
    # Tops
    "top": "Tops", "t-shirt": "Tops", "t-shirts": "Tops", "tshirt": "Tops",
    "tee": "Tops", "tees": "Tops", "hoodie": "Tops", "hoodies": "Tops",
    "sweatshirt": "Tops", "sweatshirts": "Tops", "cut and sewn": "Tops",
    # Shirts
    "shirt": "Shirts", "blouse": "Shirts", "blouses": "Shirts",
    # Knitwear
    "knit": "Knitwear", "knits": "Knitwear", "sweater": "Knitwear",
    "sweaters": "Knitwear", "cardigan": "Knitwear", "cardigans": "Knitwear",
    # Bottoms
    "bottom": "Bottoms", "pants": "Bottoms", "trousers": "Bottoms",
    "jeans": "Bottoms", "denim": "Bottoms", "shorts": "Bottoms",
    "skirt": "Bottoms", "skirts": "Bottoms", "slacks": "Bottoms",
    # Footwear
    "shoes": "Footwear", "shoe": "Footwear", "sneakers": "Footwear",
    "boots": "Footwear", "sandals": "Footwear",
    # Bags
    "bag": "Bags", "backpack": "Bags", "tote": "Bags",
    # Accessories
    "accessory": "Accessories", "hat": "Accessories", "hats": "Accessories",
    "cap": "Accessories", "caps": "Accessories", "belt": "Accessories",
    "wallet": "Accessories", "jewelry": "Accessories", "scarf": "Accessories",
}


def normalize_category_label(value: Optional[str]) -> Optional[str]:
    """Map an English category label/synonym (case-insensitive) to a canonical category.

    Returns None when the label is unknown; use subnet.mercari.refine_category for
    Japanese category names or free-text titles.
    """
    if not value:
        return None
    key = re.sub(r"\s+", " ", value.strip().lower())
    return _CATEGORY_SYNONYMS.get(key)


class ListingStatus(str, Enum):
    """Normalized Mercari listing availability status."""

    ON_SALE = "on_sale"
    SOLD = "sold"


class ItemCondition(str, Enum):
    """Normalized Mercari Japan item condition."""

    NEW = "new"
    LIKE_NEW = "like_new"
    GOOD = "good"
    FAIR = "fair"
    POOR = "poor"
    UNKNOWN = "unknown"


def _validate_mercari_item_id(value: str) -> str:
    """Ensure item_id matches regular Mercari format (^m\\d{11}$)."""
    cleaned = value.strip()
    if not ITEM_ID_PATTERN.match(cleaned):
        raise ValueError(f"Invalid Mercari item_id '{value}': expected ^m\\d{{11}}$")
    return cleaned


def _validate_non_empty_text(value: str) -> str:
    """Strip and reject whitespace-only strings."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Field must not be empty or whitespace-only.")
    return cleaned


def _normalize_canonical_url(item_id: str, url: str) -> str:
    """Validate and return the canonical Mercari item URL for item_id."""
    expected_url = MERCARI_URL_TEMPLATE.format(item_id=item_id)
    if url.rstrip("/") != expected_url:
        raise ValueError(
            f"URL '{url}' does not match canonical URL '{expected_url}'"
        )
    return expected_url


def _blank_to_none(value: Optional[str]) -> Optional[str]:
    """Strip optional text fields; treat empty/whitespace-only strings as None."""
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return value


class MercariListing(BaseModel):
    """Normalized Mercari Japan listing returned by miners in Task 1."""

    item_id: str = Field(..., description="Regular Mercari item ID matching ^m\\d{11}$.")
    url: str = Field(..., description="Canonical Mercari item URL.")
    title: str = Field(..., min_length=1, description="Listing title.")
    brand: str = Field(..., min_length=1, description="Normalized brand name.")
    category: str = Field(..., min_length=1, description="Normalized category name.")
    condition: ItemCondition = Field(default=ItemCondition.UNKNOWN)
    price_jpy: int = Field(..., gt=0, description="Listing price in JPY.")
    status: ListingStatus = Field(..., description="on_sale or sold.")
    created_timestamp: Optional[int] = Field(
        default=None,
        ge=0,
        description="Unix epoch timestamp (seconds) when the listing was created.",
    )
    size: Optional[str] = Field(default=None, description="Optional extracted size.")

    @field_validator("item_id")
    @classmethod
    def validate_item_id(cls, value: str) -> str:
        """Ensure item_id matches regular Mercari format (^m\\d{11}$)."""
        return _validate_mercari_item_id(value)

    @field_validator("title", "brand", "category")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        """Strip and reject whitespace-only strings."""
        return _validate_non_empty_text(value)

    @model_validator(mode="after")
    def validate_canonical_url(self) -> "MercariListing":
        """Ensure url matches the canonical Mercari item URL for item_id."""
        self.url = _normalize_canonical_url(self.item_id, self.url)
        return self


class MaskedSoldListing(BaseModel):
    """Sold listing metadata sent to miners for Task 2 (price and IDs masked).

    Fair-price estimation works from structured criteria (brand, category, condition,
    size); the free-text title is optional.
    """

    title: Optional[str] = Field(default=None, description="Optional listing title.")
    brand: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    condition: ItemCondition = Field(default=ItemCondition.UNKNOWN)
    size: Optional[str] = Field(default=None)
    description: Optional[str] = Field(default=None)
    listed_timestamp: Optional[int] = Field(default=None, ge=0)

    @field_validator("title", "size", "description", mode="before")
    @classmethod
    def blank_to_none(cls, value: Optional[str]) -> Optional[str]:
        """Strip optional text fields; treat empty/whitespace-only strings as None."""
        return _blank_to_none(value)


class ResaleIntelligenceSynapse(SynapseBase):
    """Bittensor Synapse for Option B: Task 1 (collection) + Task 2 (fair-price oracle)."""

    # Task 1: Verified Fresh Collection (request)
    query_brand: str = Field(default="", description="Target brand to query on Mercari.")
    query_category: Optional[str] = Field(
        default=None, description="Optional category filter."
    )
    max_results: int = Field(
        default=10, ge=1, le=50, description="Maximum number of listings requested."
    )
    reference_timestamp: Optional[int] = Field(
        default=None,
        ge=0,
        description="Deterministic validator reference timestamp (Unix seconds).",
    )

    # Task 2: Instant Fair-Price Oracle (request)
    masked_sold_item: Optional[MaskedSoldListing] = Field(
        default=None,
        description="Masked sold listing metadata for price prediction.",
    )

    # Task 1 & Task 2 responses (populated by miners)
    listings: list[MercariListing] = Field(
        default_factory=list,
        description="Task 1 normalized Mercari listings.",
    )
    predicted_price_jpy: Optional[int] = Field(
        default=None,
        gt=0,
        description="Task 2 predicted sold price in JPY.",
    )

    required_hash_fields: list[str] = [
        "query_brand",
        "query_category",
        "max_results",
        "reference_timestamp",
        "masked_sold_item",
    ]

    def deserialize(self) -> "ResaleIntelligenceSynapse":
        """Return the validated synapse instance for validator consumption."""
        return self


# ---------------------------------------------------------------------------
# V2 Prospective 72-Hour Forecast + Commit-Reveal Protocol
# ---------------------------------------------------------------------------


class PricingMode(str, Enum):
    """Venue pricing mechanism for a cohort or item."""

    FIXED_PRICE = "fixed_price"
    OFFER_NEGOTIATED = "offer_negotiated"
    AUCTION = "auction"


class ForecastItem(BaseModel):
    """Frozen Mercari listing snapshot in a V2 72-hour forecast cohort."""

    item_id: str = Field(..., description="Regular Mercari item ID matching ^m\\d{11}$.")
    url: str = Field(..., description="Canonical Mercari item URL.")
    title: str = Field(..., min_length=1, description="Listing title.")
    brand: str = Field(..., min_length=1, description="Normalized brand name.")
    category: str = Field(..., min_length=1, description="Normalized category name.")
    condition: ItemCondition = Field(default=ItemCondition.UNKNOWN)
    size: Optional[str] = Field(default=None, description="Optional extracted size.")
    listed_price_jpy: int = Field(..., gt=0, description="Listed price at snapshot time in JPY.")
    snapshot_timestamp: int = Field(..., ge=0, description="Snapshot Unix timestamp (seconds).")
    pricing_mode: PricingMode = Field(
        default=PricingMode.FIXED_PRICE,
        description="Venue pricing mechanism for this item.",
    )

    @model_validator(mode="before")
    @classmethod
    def fill_default_canonical_url(cls, data: Any) -> Any:
        """Populate canonical URL only when url is omitted or None."""
        if isinstance(data, dict) and data.get("url") is None and isinstance(data.get("item_id"), str):
            cleaned_id = data["item_id"].strip()
            if ITEM_ID_PATTERN.match(cleaned_id):
                copied = dict(data)
                copied["url"] = MERCARI_URL_TEMPLATE.format(item_id=cleaned_id)
                return copied
        return data

    @field_validator("item_id")
    @classmethod
    def validate_item_id(cls, value: str) -> str:
        """Ensure item_id matches regular Mercari format (^m\\d{11}$)."""
        return _validate_mercari_item_id(value)

    @field_validator("title", "brand", "category")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        """Strip and reject whitespace-only strings."""
        return _validate_non_empty_text(value)

    @field_validator("size", mode="before")
    @classmethod
    def normalize_size(cls, value: Optional[str]) -> Optional[str]:
        """Strip optional size; convert blank strings to None."""
        return _blank_to_none(value)

    @model_validator(mode="after")
    def validate_canonical_url(self) -> "ForecastItem":
        """Ensure url matches the canonical Mercari item URL for item_id."""
        self.url = _normalize_canonical_url(self.item_id, self.url)
        return self


def compute_snapshot_hash(items: Sequence[ForecastItem]) -> str:
    """Compute SHA-256 hex digest over canonical JSON of items sorted by item_id."""
    sorted_items = sorted(items, key=lambda item: item.item_id)
    payload: list[dict[str, Any]] = []
    for item in sorted_items:
        dumped = item.model_dump(mode="json")
        # Omit default fixed_price so legacy V2 snapshot hashes remain identical.
        if dumped.get("pricing_mode") == PricingMode.FIXED_PRICE.value:
            dumped.pop("pricing_mode", None)
        payload.append(dumped)
    canonical_json = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


class ForecastChallenge(BaseModel):
    """Frozen cohort challenge dispatched by a validator for 72-hour forecasting."""

    cohort_id: str = Field(..., min_length=1)
    created_at: int = Field(..., ge=0)
    horizon_hours: float = Field(default=72.0, gt=0.0)
    items: list[ForecastItem] = Field(default_factory=list)
    snapshot_hash: str = Field(..., min_length=1)
    validator_hotkey: Optional[str] = None
    validator_signature: Optional[str] = None
    data_origin: str = Field(default="prospective_live")
    pricing_mode: PricingMode = PricingMode.FIXED_PRICE

    @field_validator("cohort_id", "snapshot_hash", "data_origin")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        """Strip and reject whitespace-only strings."""
        return _validate_non_empty_text(value)


class ItemForecast(BaseModel):
    """Single item 72-hour sale probability and clearing price forecast."""

    item_id: str = Field(..., min_length=1)
    sale_prob_72h: float = Field(..., ge=0.0, le=1.0)
    predicted_price_jpy: int = Field(..., gt=0)

    @field_validator("item_id")
    @classmethod
    def validate_item_id_text(cls, value: str) -> str:
        """Strip and reject whitespace-only item_id."""
        return _validate_non_empty_text(value)


def compute_outcome_snapshot_hash(outcomes: Sequence[ItemOutcome]) -> str:
    """Compute SHA-256 hex digest over canonical JSON of outcomes sorted by item_id."""
    sorted_outcomes = sorted(outcomes, key=lambda outcome: outcome.item_id)
    payload = [
        {
            "item_id": outcome.item_id,
            "sold_within_horizon": bool(outcome.sold_within_horizon),
            "clearing_price_jpy": int(outcome.clearing_price_jpy),
            "resolved_at": int(outcome.resolved_at),
            "resolution_error": bool(outcome.resolution_error),
        }
        for outcome in sorted_outcomes
    ]
    canonical_json = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def compute_commitment_hash(
    cohort_id: str,
    miner_hotkey: str,
    salt: str,
    forecasts: Sequence[ItemForecast],
) -> str:
    """Compute SHA-256 hex commitment over sorted forecasts with normalized probabilities."""
    sorted_forecasts = sorted(forecasts, key=lambda f: f.item_id)
    payload = [
        {
            "item_id": f.item_id,
            "predicted_price_jpy": int(f.predicted_price_jpy),
            "sale_prob_72h": round(float(f.sale_prob_72h), 6) + 0.0,
        }
        for f in sorted_forecasts
    ]
    canonical_sorted_forecasts_json = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    preimage = f"{cohort_id}|{miner_hotkey}|{salt}|{canonical_sorted_forecasts_json}"
    return hashlib.sha256(preimage.encode("utf-8")).hexdigest()


class ForecastCommitRequest(SynapseBase):
    """Commit-phase request containing the frozen cohort challenge."""

    challenge: ForecastChallenge
    miner_hotkey: Optional[str] = None


class ForecastCommitResponse(SynapseBase):
    """Commit-phase response containing the miner's salted commitment hash."""

    cohort_id: str = Field(..., min_length=1)
    miner_hotkey: str = Field(..., min_length=1)
    commitment_hash: str = Field(..., min_length=1)
    committed_at: Optional[int] = Field(default=None, ge=0)
    miner_signature: Optional[str] = None


class ForecastRevealRequest(SynapseBase):
    """Reveal-phase request asking the miner to reveal salt and forecasts."""

    cohort_id: str = Field(..., min_length=1)
    commitment_hash: Optional[str] = None
    snapshot_hash: Optional[str] = None


class ForecastRevealResponse(SynapseBase):
    """Reveal-phase response containing the miner's salt and forecast vector."""

    cohort_id: str = Field(..., min_length=1)
    miner_hotkey: str = Field(..., min_length=1)
    salt: str = Field(..., min_length=1)
    forecasts: list[ItemForecast] = Field(default_factory=list)


class ItemOutcome(BaseModel):
    """Resolved 72-hour market outcome for a cohort item."""

    item_id: str = Field(..., min_length=1)
    sold_within_horizon: bool
    clearing_price_jpy: int = Field(..., gt=0)
    resolved_at: int = Field(..., ge=0)
    resolution_error: bool = False

    @field_validator("item_id")
    @classmethod
    def validate_item_id_text(cls, value: str) -> str:
        """Strip and reject whitespace-only item_id."""
        return _validate_non_empty_text(value)


def compute_outcome_snapshot_hash(outcomes: Sequence[ItemOutcome]) -> str:
    """Compute SHA-256 hex digest over canonical JSON of outcomes sorted by item_id."""
    sorted_outcomes = sorted(outcomes, key=lambda outcome: outcome.item_id)
    payload = [
        {
            "item_id": outcome.item_id,
            "sold_within_horizon": bool(outcome.sold_within_horizon),
            "clearing_price_jpy": int(outcome.clearing_price_jpy),
            "resolved_at": int(outcome.resolved_at),
            "resolution_error": bool(outcome.resolution_error),
        }
        for outcome in sorted_outcomes
    ]
    canonical_json = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
