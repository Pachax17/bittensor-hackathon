"""Async Mercari Japan client with live HTTP verification and deterministic offline mode."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Optional

import httpx
from pydantic import BaseModel

from subnet.protocol import (
    ITEM_ID_PATTERN,
    MERCARI_URL_TEMPLATE,
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
)

MERCARI_URL_RE = re.compile(r"^https?://jp\.mercari\.com/item/(m\d{11})/?$")
MERCARI_API_SEARCH_URL = "https://api.mercari.jp/v2/entities:search"
MERCARI_API_ITEM_URL = "https://api.mercari.jp/items/get"

# Exact 6 Japanese condition strings from Mercari Japan (_reference/mercari_notes.md)
CONDITION_MAP: dict[str, ItemCondition] = {
    "新品、未使用": ItemCondition.NEW,
    "未使用に近い": ItemCondition.LIKE_NEW,
    "目立った傷や汚れなし": ItemCondition.GOOD,
    "やや傷や汚れあり": ItemCondition.FAIR,
    "傷や汚れあり": ItemCondition.FAIR,
    "全体的に状態が悪い": ItemCondition.POOR,
}

_WAIST_RE = re.compile(r"[WwＷ]\s?([0-9]{2,3})")
_LETTER_SIZE_RE = re.compile(r"(?<![A-Za-z0-9])(XXS|XS|S|M|L|XL|XXL|XXXL)(?![A-Za-z0-9])")
_JP_NUMERIC_SIZE_RE = re.compile(r"サイズ\s*[:：]?\s*([0-9]{1,2})")

MOCK_ANCHOR_TIMESTAMP = 1765630000


def parse_item_id(value: str) -> Optional[str]:
    """Extract a valid ^m\\d{11}$ Mercari item ID from an ID or jp.mercari.com URL."""
    cleaned = value.strip()
    if ITEM_ID_PATTERN.match(cleaned):
        return cleaned
    match = MERCARI_URL_RE.match(cleaned)
    return match.group(1) if match else None


def build_mercari_url(item_id: str) -> str:
    """Build canonical Mercari Japan item URL from a validated item_id."""
    if not ITEM_ID_PATTERN.match(item_id):
        raise ValueError(f"Invalid Mercari item_id: {item_id}")
    return MERCARI_URL_TEMPLATE.format(item_id=item_id)


def normalize_condition(raw: Optional[str]) -> ItemCondition:
    """Map Japanese Mercari condition strings or English enum names to ItemCondition."""
    if not raw:
        return ItemCondition.UNKNOWN
    cleaned = raw.strip()
    if cleaned in CONDITION_MAP:
        return CONDITION_MAP[cleaned]
    try:
        return ItemCondition(cleaned.lower())
    except ValueError:
        return ItemCondition.UNKNOWN


def normalize_status(raw: Optional[str]) -> ListingStatus:
    """Map Mercari status strings to ListingStatus (ITEM_STATUS_ON_SALE -> on_sale)."""
    if raw in ("ITEM_STATUS_ON_SALE", "on_sale", "active"):
        return ListingStatus.ON_SALE
    return ListingStatus.SOLD


def extract_size(text: str) -> Optional[str]:
    """Best-effort size extraction from Japanese/English title or description."""
    if not text:
        return None
    if match := _WAIST_RE.search(text):
        return f"W{match.group(1)}"
    if match := _LETTER_SIZE_RE.search(text):
        return match.group(1)
    if match := _JP_NUMERIC_SIZE_RE.search(text):
        return match.group(1)
    return None


class SpotCheckResult(BaseModel):
    """Result of verifying a single Mercari listing URL/ID."""

    item_id: str
    url: str
    exists: bool
    price_jpy: Optional[int] = None
    status: Optional[ListingStatus] = None
    title: Optional[str] = None
    brand: Optional[str] = None
    error: Optional[str] = None


def _build_mock_catalog() -> list[MercariListing]:
    """Deterministic Mercari Japan catalog for offline tests and localnet demos."""
    t0 = MOCK_ANCHOR_TIMESTAMP
    raw_entries: list[dict[str, Any]] = [
        # Comme des Garcons
        {
            "item_id": "m10000000001",
            "title": "COMME des GARCONS HOMME PLUS ウールテーラードジャケット M",
            "brand": "Comme des Garcons",
            "category": "Outerwear",
            "condition": ItemCondition.GOOD,
            "price_jpy": 38500,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 1800,
            "size": "M",
        },
        {
            "item_id": "m10000000002",
            "title": "COMME des GARCONS PLAY ハートロゴ Tシャツ L ブラック",
            "brand": "Comme des Garcons",
            "category": "Tops",
            "condition": ItemCondition.LIKE_NEW,
            "price_jpy": 9800,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 3600,
            "size": "L",
        },
        {
            "item_id": "m10000000003",
            "title": "COMME des GARCONS HOMME ストライプシャツ サイズS",
            "brand": "Comme des Garcons",
            "category": "Shirts",
            "condition": ItemCondition.GOOD,
            "price_jpy": 14200,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 14400,
            "size": "S",
        },
        {
            "item_id": "m10000000004",
            "title": "COMME des GARCONS 縮絨ポリワイドパンツ M",
            "brand": "Comme des Garcons",
            "category": "Bottoms",
            "condition": ItemCondition.FAIR,
            "price_jpy": 21000,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 43200,
            "size": "M",
        },
        # Yohji Yamamoto
        {
            "item_id": "m20000000001",
            "title": "Yohji Yamamoto POUR HOMME ウールギャバジンコート サイズ3",
            "brand": "Yohji Yamamoto",
            "category": "Outerwear",
            "condition": ItemCondition.LIKE_NEW,
            "price_jpy": 78000,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 2400,
            "size": "3",
        },
        {
            "item_id": "m20000000002",
            "title": "Yohji Yamamoto POUR HOMME 紐パン ワイドパンツ M",
            "brand": "Yohji Yamamoto",
            "category": "Bottoms",
            "condition": ItemCondition.GOOD,
            "price_jpy": 32000,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 28800,
            "size": "M",
        },
        {
            "item_id": "m20000000003",
            "title": "Yohji Yamamoto オーバーサイズ ブロードシャツ L",
            "brand": "Yohji Yamamoto",
            "category": "Shirts",
            "condition": ItemCondition.GOOD,
            "price_jpy": 19500,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 7200,
            "size": "L",
        },
        # Kapital
        {
            "item_id": "m30000000001",
            "title": "KAPITAL ボーン刺繍 スーベニアジャケット サイズ2",
            "brand": "Kapital",
            "category": "Outerwear",
            "condition": ItemCondition.LIKE_NEW,
            "price_jpy": 64000,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 1200,
            "size": "2",
        },
        {
            "item_id": "m30000000002",
            "title": "KAPITAL センチュリーデニム 5P モンキーCISCO W32",
            "brand": "Kapital",
            "category": "Bottoms",
            "condition": ItemCondition.GOOD,
            "price_jpy": 29800,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 21600,
            "size": "W32",
        },
        {
            "item_id": "m30000000003",
            "title": "KAPITAL バンダナ柄 フリースジャケット L",
            "brand": "Kapital",
            "category": "Outerwear",
            "condition": ItemCondition.NEW,
            "price_jpy": 45000,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 5400,
            "size": "L",
        },
        # Visvim
        {
            "item_id": "m40000000001",
            "title": "visvim SANJURO KIMONO DOWN JACKET サイズ2",
            "brand": "Visvim",
            "category": "Outerwear",
            "condition": ItemCondition.GOOD,
            "price_jpy": 92000,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 900,
            "size": "2",
        },
        {
            "item_id": "m40000000002",
            "title": "visvim SOCIAL SCULPTURE 01 SLIM DENIM W30",
            "brand": "Visvim",
            "category": "Bottoms",
            "condition": ItemCondition.FAIR,
            "price_jpy": 34000,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 36000,
            "size": "W30",
        },
        # Needles
        {
            "item_id": "m50000000001",
            "title": "Needles ナロートラックパンツ ベロア M ブラック",
            "brand": "Needles",
            "category": "Bottoms",
            "condition": ItemCondition.LIKE_NEW,
            "price_jpy": 21500,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 1500,
            "size": "M",
        },
        {
            "item_id": "m50000000002",
            "title": "Needles モヘアカーディガン パピヨン柄 L",
            "brand": "Needles",
            "category": "Knitwear",
            "condition": ItemCondition.GOOD,
            "price_jpy": 28500,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 18000,
            "size": "L",
        },
        # Issey Miyake
        {
            "item_id": "m60000000001",
            "title": "HOMME PLISSE ISSEY MIYAKE プリーツパンツ サイズ2",
            "brand": "Issey Miyake",
            "category": "Bottoms",
            "condition": ItemCondition.LIKE_NEW,
            "price_jpy": 27000,
            "status": ListingStatus.ON_SALE,
            "created_timestamp": t0 - 2100,
            "size": "2",
        },
        {
            "item_id": "m60000000002",
            "title": "ISSEY MIYAKE MEN プリーツジャケット M",
            "brand": "Issey Miyake",
            "category": "Outerwear",
            "condition": ItemCondition.GOOD,
            "price_jpy": 41000,
            "status": ListingStatus.SOLD,
            "created_timestamp": t0 - 50400,
            "size": "M",
        },
    ]
    return [
        MercariListing(
            url=build_mercari_url(entry["item_id"]),
            **entry,
        )
        for entry in raw_entries
    ]


MOCK_CATALOG: list[MercariListing] = _build_mock_catalog()
_MOCK_BY_ID: dict[str, MercariListing] = {item.item_id: item for item in MOCK_CATALOG}


def to_masked_sold_listing(listing: MercariListing) -> MaskedSoldListing:
    """Strip price, item_id, and URL from a sold MercariListing for Task 2."""
    return MaskedSoldListing(
        title=listing.title,
        brand=listing.brand,
        category=listing.category,
        condition=listing.condition,
        size=listing.size,
        listed_timestamp=listing.created_timestamp,
    )


class MercariClient:
    """Async Mercari Japan client supporting live HTTP checks and deterministic mock mode."""

    def __init__(
        self,
        offline_mode: bool = False,
        timeout_s: float = 10.0,
        request_delay_s: float = 0.6,
    ) -> None:
        self.offline_mode = offline_mode
        self.timeout_s = timeout_s
        self.request_delay_s = request_delay_s
        self._client: Optional[httpx.AsyncClient] = None
        self._mercapi: Any = None

    async def __aenter__(self) -> "MercariClient":
        if not self.offline_mode and self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_s,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) MekkeResaleIntel/0.1",
                    "Accept": "application/json",
                    "X-Platform": "web",
                },
            )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx.AsyncClient if open."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_s,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) MekkeResaleIntel/0.1",
                    "Accept": "application/json",
                    "X-Platform": "web",
                },
            )
        return self._client

    async def search(
        self,
        brand: str,
        category: Optional[str] = None,
        limit: int = 10,
    ) -> list[MercariListing]:
        """Search Mercari Japan listings by brand (and optional category), newest first."""
        if self.offline_mode:
            return self._search_mock(brand=brand, category=category, limit=limit)
        return await self._search_live(brand=brand, category=category, limit=limit)

    def _search_mock(
        self,
        brand: str,
        category: Optional[str] = None,
        limit: int = 10,
    ) -> list[MercariListing]:
        brand_q = brand.strip().lower()
        cat_q = category.strip().lower() if category else None

        matches = [
            item
            for item in MOCK_CATALOG
            if (not brand_q or brand_q in item.brand.lower() or brand_q in item.title.lower())
            and (not cat_q or cat_q in item.category.lower())
        ]
        matches.sort(key=lambda x: x.created_timestamp or 0, reverse=True)
        return matches[:limit]

    def _get_mercapi(self) -> Any:
        if self._mercapi is None:
            from mercapi import Mercapi

            self._mercapi = Mercapi()
        return self._mercapi

    async def _search_live(
        self,
        brand: str,
        category: Optional[str] = None,
        limit: int = 10,
    ) -> list[MercariListing]:
        from mercapi.requests.search import SearchRequestData

        m = self._get_mercapi()
        keyword = f"{brand} {category}".strip() if category else brand.strip()
        try:
            results = await m.search(
                keyword,
                sort_by=SearchRequestData.SortBy.SORT_CREATED_TIME,
                sort_order=SearchRequestData.SortOrder.ORDER_DESC,
            )
        except Exception:
            return []

        items: list[MercariListing] = []
        for raw in results.items:
            item_id = str(getattr(raw, "id_", None) or getattr(raw, "id", "") or "").strip()
            if not ITEM_ID_PATTERN.match(item_id):
                continue
            price = int(getattr(raw, "price", 0) or 0)
            title = str(getattr(raw, "name", "") or "").strip()
            if price <= 0 or not title:
                continue
            created = getattr(raw, "created", None)
            created_ts = int(created.timestamp()) if hasattr(created, "timestamp") else None
            cond_obj = getattr(raw, "item_condition", None)
            cond_name = getattr(cond_obj, "name", None) if cond_obj else None
            items.append(
                MercariListing(
                    item_id=item_id,
                    url=build_mercari_url(item_id),
                    title=title,
                    brand=brand,
                    category=category or "Other",
                    condition=normalize_condition(cond_name),
                    price_jpy=price,
                    status=normalize_status(getattr(raw, "status", None)),
                    created_timestamp=created_ts,
                    size=extract_size(title),
                )
            )
            if len(items) >= limit:
                break
        return items

    async def fetch_item(self, item_id: str) -> Optional[MercariListing]:
        """Fetch and normalize a single Mercari listing by item_id (^m\\d{11}$)."""
        if not ITEM_ID_PATTERN.match(item_id):
            return None
        if self.offline_mode:
            return _MOCK_BY_ID.get(item_id)

        m = self._get_mercapi()
        try:
            item = await m.item(item_id)
        except Exception:
            return None
        finally:
            if self.request_delay_s > 0:
                await asyncio.sleep(self.request_delay_s)

        if item is None:
            return None

        price = int(getattr(item, "price", 0) or 0)
        title = str(getattr(item, "name", "") or "").strip()
        if price <= 0 or not title:
            return None

        brand_obj = getattr(item, "item_brand", None)
        cat_obj = getattr(item, "item_category", None)
        cond_obj = getattr(item, "item_condition", None)
        created = getattr(item, "created", None)
        created_ts = int(created.timestamp()) if hasattr(created, "timestamp") else None

        return MercariListing(
            item_id=item_id,
            url=build_mercari_url(item_id),
            title=title,
            brand=getattr(brand_obj, "name", None) or "Unknown",
            category=getattr(cat_obj, "name", None) or "Other",
            condition=normalize_condition(getattr(cond_obj, "name", None) if cond_obj else None),
            price_jpy=price,
            status=normalize_status(getattr(item, "status", None)),
            created_timestamp=created_ts,
            size=extract_size(title),
        )

    async def spot_check_url(self, url: str) -> SpotCheckResult:
        """Verify a Mercari listing URL for existence, price_jpy, and status."""
        item_id = parse_item_id(url)
        if not item_id:
            return SpotCheckResult(
                item_id="",
                url=url,
                exists=False,
                error="invalid_url",
            )

        canonical_url = build_mercari_url(item_id)
        item = await self.fetch_item(item_id)
        if item is None:
            return SpotCheckResult(
                item_id=item_id,
                url=canonical_url,
                exists=False,
                error="not_found",
            )

        return SpotCheckResult(
            item_id=item.item_id,
            url=canonical_url,
            exists=True,
            price_jpy=item.price_jpy,
            status=item.status,
            title=item.title,
            brand=item.brand,
        )

    def get_mock_sold_listings(self, brand: Optional[str] = None) -> list[MercariListing]:
        """Return deterministic sold listings from the mock catalog for Task 2."""
        brand_q = brand.strip().lower() if brand else None
        return [
            item
            for item in MOCK_CATALOG
            if item.status == ListingStatus.SOLD
            and (not brand_q or brand_q in item.brand.lower())
        ]


if __name__ == "__main__":
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description="Quick MercariClient live/offline check.")
    parser.add_argument("--brand", default="Comme des Garcons")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()

    async def _cli() -> None:
        async with MercariClient(offline_mode=args.offline) as client:
            items = await client.search(args.brand, limit=args.limit)
            print(f"Found {len(items)} items (offline={args.offline})")
            for item in items:
                print(f" - {item.item_id} | {item.price_jpy} JPY | {item.status.value} | {item.title[:50]}")
            if items:
                spot = await client.spot_check_url(items[0].url)
                print(f"Spot check: exists={spot.exists} price={spot.price_jpy} status={spot.status} error={spot.error}")

    asyncio.run(_cli())
