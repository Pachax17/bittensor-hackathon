"""Pydantic v2 models and Bittensor Synapse for Mekke Resale Intelligence (Option B)."""

from __future__ import annotations

import re
from enum import Enum
from typing import Optional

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
        cleaned = value.strip()
        if not ITEM_ID_PATTERN.match(cleaned):
            raise ValueError(f"Invalid Mercari item_id '{value}': expected ^m\\d{{11}}$")
        return cleaned

    @field_validator("title", "brand", "category")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        """Strip and reject whitespace-only strings."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be empty or whitespace-only.")
        return cleaned

    @model_validator(mode="after")
    def validate_canonical_url(self) -> "MercariListing":
        """Ensure url matches the canonical Mercari item URL for item_id."""
        expected_url = MERCARI_URL_TEMPLATE.format(item_id=self.item_id)
        if self.url.rstrip("/") != expected_url:
            raise ValueError(
                f"URL '{self.url}' does not match canonical URL '{expected_url}'"
            )
        self.url = expected_url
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
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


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
