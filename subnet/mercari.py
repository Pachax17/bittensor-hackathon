"""Async Mercari Japan client with live HTTP verification and deterministic offline mode."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import Any, Iterable, Optional, Sequence

import httpx
from pydantic import BaseModel

from subnet.protocol import (
    CANONICAL_CATEGORIES,
    DEFAULT_CATEGORY,
    ITEM_ID_PATTERN,
    MERCARI_URL_TEMPLATE,
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    normalize_category_label,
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

# Search results only carry item_condition_id (1..6, same order as the strings above).
CONDITION_ID_MAP: dict[int, ItemCondition] = {
    1: ItemCondition.NEW,
    2: ItemCondition.LIKE_NEW,
    3: ItemCondition.GOOD,
    4: ItemCondition.FAIR,
    5: ItemCondition.FAIR,
    6: ItemCondition.POOR,
}

MAX_SEARCH_PAGES = 2  # Mercari returns 120 items/page; 2 pages leaves room for filtering.
# Sent server-side as Mercari's 除外キーワード and re-checked client-side.
SEARCH_EXCLUDE_KEYWORDS: tuple[str, ...] = ("まとめ売り", "紙袋", "ショッパー")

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


# --- Brand matching (ported from Mekke.co match.py) --------------------------
#   Titles are normalized (NFKC, accents folded, lowercase, spaces/punctuation
#   stripped) and matched against per-brand aliases. Mercari's seller-picked
#   structured brand tag (item_brand) is a positive confirmation; a tag naming a
#   DIFFERENT known brand disqualifies the listing (name-dropping spam).

KNOWN_BRAND_ALIASES: dict[str, tuple[str, ...]] = {
    "Comme des Garcons": (
        "comme des garcons", "コムデギャルソン", "コム デ ギャルソン", "ギャルソン", "cdg",
    ),
    "Junya Watanabe": ("junya watanabe", "jyunya watanabe", "ジュンヤワタナベ", "ジュンヤ"),
    "Yohji Yamamoto": ("yohji yamamoto", "yohji", "ヨウジヤマモト", "ヨウジ ヤマモト"),
    "Issey Miyake": (
        "issey miyake", "イッセイミヤケ", "pleats please", "プリーツプリーズ",
        "homme plisse", "オムプリッセ", "bao bao", "バオバオ",
    ),
    "Kapital": ("kapital", "キャピタル"),
    "Visvim": ("visvim", "ビズビム", "ヴィズヴィム"),
    "Needles": ("needles", "ニードルス", "ニードルズ"),
    "Undercover": ("undercover", "アンダーカバー"),
    "Number (N)ine": ("number (n)ine", "number nine", "ナンバーナイン"),
    "Sacai": ("sacai", "サカイ"),
    "Neighborhood": ("neighborhood", "ネイバーフッド"),
    "WTAPS": ("wtaps", "ダブルタップス"),
    "Kolor": ("kolor",),
    "Auralee": ("auralee", "オーラリー"),
    "Mastermind": ("mastermind", "マスターマインド"),
    "Hysteric Glamour": ("hysteric glamour", "ヒステリックグラマー"),
    "A Bathing Ape": ("a bathing ape", "bape", "アベイシングエイプ"),
    "Engineered Garments": ("engineered garments", "エンジニアードガーメンツ"),
    "Ann Demeulemeester": ("ann demeulemeester", "アンドゥムルメステール"),
}

# Title phrases that mark a listing as noise even when it name-drops the brand:
# "for fans of", no-brand, homage/inspired, bundles, paper shopping bags.
NOISE_TOKENS: tuple[str, ...] = (
    "好きな方", "好きの方", "好きさん", "好きにも", "好きに", "系好き",
    "ノーブランド", "nobrand", "ではありません", "オマージュ", "インスパイア", "inspired",
    "まとめ売り", "紙袋", "ショッパー",
)

_NORM_STRIP_RE = re.compile(r"[\s\u3000・･,.\-_/×*()\[\]【】「」『』!！?？:：;；'’`\"&+＆]+")


def _fold_latin(text: str) -> str:
    """Fold accented Latin letters (ç -> c) without touching kana dakuten."""
    out = []
    for ch in text:
        if ord(ch) > 127 and unicodedata.name(ch, "").startswith("LATIN"):
            ch = unicodedata.normalize("NFKD", ch)[0]
        out.append(ch)
    return "".join(out)


def normalize_text(text: Optional[str]) -> str:
    """NFKC + Latin accent folding + lowercase, with spaces/punctuation removed."""
    if not text:
        return ""
    folded = _fold_latin(unicodedata.normalize("NFKC", text)).lower()
    return _NORM_STRIP_RE.sub("", folded)


_ALIAS_INDEX: dict[str, tuple[str, ...]] = {
    brand: tuple(dict.fromkeys(normalize_text(a) for a in (brand, *aliases) if normalize_text(a)))
    for brand, aliases in KNOWN_BRAND_ALIASES.items()
}
_ALIAS_TO_BRAND: dict[str, str] = {
    alias: brand for brand, aliases in _ALIAS_INDEX.items() for alias in aliases
}


def resolve_brand(name: Optional[str]) -> Optional[str]:
    """Resolve a brand name / alias / Mercari item_brand tag to a known canonical brand.

    Exact alias match first, then the longest known alias contained in the name
    (so 'COMME des GARCONS HOMME PLUS' -> 'Comme des Garcons').
    """
    norm = normalize_text(name)
    if not norm:
        return None
    if norm in _ALIAS_TO_BRAND:
        return _ALIAS_TO_BRAND[norm]
    best: Optional[tuple[int, str]] = None
    for alias, brand in _ALIAS_TO_BRAND.items():
        if len(alias) >= 4 and alias in norm and (best is None or len(alias) > best[0]):
            best = (len(alias), brand)
    return best[1] if best else None


def _brand_aliases(requested: str) -> tuple[str, ...]:
    """Aliases to look for when the user requested `requested`.

    A query that IS a known brand/alias expands to that brand's full alias set;
    anything more specific (e.g. a sub-line) is matched literally.
    """
    norm = normalize_text(requested)
    if not norm:
        return ()
    brand = _ALIAS_TO_BRAND.get(norm)
    return _ALIAS_INDEX[brand] if brand else (norm,)


def match_brand(title: Optional[str], item_brand_names: Iterable[Optional[str]] = ()) -> Optional[str]:
    """Best-effort canonical brand for a listing (structured tag first, then title)."""
    for name in item_brand_names:
        if brand := resolve_brand(name):
            return brand
    norm_title = normalize_text(title)
    if not norm_title:
        return None
    best: Optional[tuple[int, str]] = None
    for alias, brand in _ALIAS_TO_BRAND.items():
        if alias in norm_title and (best is None or len(alias) > best[0]):
            best = (len(alias), brand)
    return best[1] if best else None


def is_noise_listing(title: Optional[str], requested_brand: Optional[str] = None) -> bool:
    """True for name-dropping / bundle / packaging noise (e.g. 'ギャルソン風', '好きな方')."""
    norm = normalize_text(title)
    if not norm:
        return True
    if any(normalize_text(tok) in norm for tok in NOISE_TOKENS):
        return True
    if requested_brand:
        for alias in _brand_aliases(requested_brand):
            if f"{alias}風" in norm or f"{alias}系" in norm:
                return True
    return False


def brand_matches(
    requested_brand: str,
    title: Optional[str],
    item_brand_names: Iterable[Optional[str]] = (),
) -> bool:
    """True if a listing genuinely belongs to `requested_brand`.

    1. Mercari's structured item_brand tag confirms the brand -> match.
    2. Tag names a DIFFERENT known brand -> reject (name-dropping).
    3. Otherwise the title must contain one of the brand's aliases.
    """
    aliases = _brand_aliases(requested_brand)
    if not aliases:
        return True
    requested_canonical = _ALIAS_TO_BRAND.get(normalize_text(requested_brand))
    tag_names = [n for n in item_brand_names if n and n.strip()]
    for name in tag_names:
        norm = normalize_text(name)
        if any(alias in norm for alias in aliases):
            return True
    for name in tag_names:
        tagged = resolve_brand(name)
        if tagged and tagged != requested_canonical:
            return False
    norm_title = normalize_text(title)
    return any(alias in norm_title for alias in aliases)


def display_brand(requested_brand: str, canonical: Optional[str] = None) -> str:
    """Brand string for a listing returned by search(requested_brand).

    Uses the canonical name when it still contains the requested text (keeps the
    validator's `query_brand in listing.brand` gate passing); otherwise echoes the
    query (e.g. katakana or sub-line queries).
    """
    requested = requested_brand.strip()
    canonical = canonical or _ALIAS_TO_BRAND.get(normalize_text(requested))
    if canonical and requested.lower() in canonical.lower():
        return canonical
    return requested or canonical or "Unknown"


# --- Category refinement (ported from Mekke.co parse.py) ---------------------
#   Ordered, first match wins. Compound markers come first (Tシャツ before シャツ,
#   ニット帽 before ニット, デニムシャツ before デニム), then garment families, then
#   footwear / bags / accessories so 'バンダナ柄ジャケット' stays Outerwear.
_CATEGORY_MARKERS: list[tuple[str, str]] = [
    # compounds
    ("ニット帽", "Accessories"), ("ニットキャップ", "Accessories"), ("靴下", "Accessories"),
    ("ソックス", "Accessories"), ("スーツケース", "Bags"), ("ボタンダウン", "Shirts"),
    ("button down", "Shirts"), ("button-down", "Shirts"), ("シャツジャケット", "Outerwear"),
    ("シャツコート", "Outerwear"), ("マウンテンパーカー", "Outerwear"), ("デニムシャツ", "Shirts"),
    ("denim shirt", "Shirts"), ("ニットベスト", "Knitwear"), ("ブーツカット", "Bottoms"),
    ("tシャツ", "Tops"), ("ポロシャツ", "Tops"), ("スウェットシャツ", "Tops"),
    # Outerwear
    ("ジャケット", "Outerwear"), ("コート", "Outerwear"), ("ブルゾン", "Outerwear"),
    ("ジャンパー", "Outerwear"), ("ダウン", "Outerwear"), ("ライダース", "Outerwear"),
    ("gジャン", "Outerwear"), ("アウター", "Outerwear"), ("カバーオール", "Outerwear"),
    ("セットアップ", "Outerwear"), ("スーツ", "Outerwear"), ("jacket", "Outerwear"),
    ("coat", "Outerwear"), ("blouson", "Outerwear"), ("parka", "Outerwear"),
    ("blazer", "Outerwear"), ("anorak", "Outerwear"),
    # Bottoms
    ("パンツ", "Bottoms"), ("スラックス", "Bottoms"), ("デニム", "Bottoms"),
    ("ジーンズ", "Bottoms"), ("ジーパン", "Bottoms"), ("ズボン", "Bottoms"),
    ("ショーツ", "Bottoms"), ("短パン", "Bottoms"), ("スカート", "Bottoms"),
    ("トラウザー", "Bottoms"), ("チノ", "Bottoms"), ("pants", "Bottoms"),
    ("trousers", "Bottoms"), ("jeans", "Bottoms"), ("denim", "Bottoms"),
    ("shorts", "Bottoms"), ("slacks", "Bottoms"), ("skirt", "Bottoms"), ("chino", "Bottoms"),
    # Knitwear
    ("ニット", "Knitwear"), ("セーター", "Knitwear"), ("カーディガン", "Knitwear"),
    ("knit", "Knitwear"), ("sweater", "Knitwear"), ("cardigan", "Knitwear"),
    # Tops
    ("パーカー", "Tops"), ("フーディ", "Tops"), ("スウェット", "Tops"), ("トレーナー", "Tops"),
    ("カットソー", "Tops"), ("ロンt", "Tops"), ("タンクトップ", "Tops"), ("トップス", "Tops"),
    ("t-shirt", "Tops"), ("tee", "Tops"), ("hoodie", "Tops"), ("sweatshirt", "Tops"),
    ("sweat", "Tops"), ("top", "Tops"),
    # Shirts
    ("シャツ", "Shirts"), ("ブラウス", "Shirts"), ("shirt", "Shirts"), ("blouse", "Shirts"),
    # Vests (low priority: ベスト is occasionally marketing copy)
    ("ベスト", "Outerwear"), ("ジレ", "Outerwear"), ("vest", "Outerwear"),
    # Footwear
    ("スニーカー", "Footwear"), ("ブーツ", "Footwear"), ("シューズ", "Footwear"),
    ("サンダル", "Footwear"), ("ローファー", "Footwear"), ("スリッポン", "Footwear"),
    ("革靴", "Footwear"), ("靴", "Footwear"), ("sneaker", "Footwear"), ("boot", "Footwear"),
    ("shoe", "Footwear"), ("sandal", "Footwear"), ("loafer", "Footwear"),
    # Bags
    ("バッグ", "Bags"), ("バックパック", "Bags"), ("リュック", "Bags"), ("トート", "Bags"),
    ("ポーチ", "Bags"), ("bag", "Bags"), ("tote", "Bags"), ("backpack", "Bags"),
    ("rucksack", "Bags"), ("pouch", "Bags"),
    # Accessories
    ("財布", "Accessories"), ("ウォレット", "Accessories"), ("帽子", "Accessories"),
    ("キャップ", "Accessories"), ("ハット", "Accessories"), ("ビーニー", "Accessories"),
    ("マフラー", "Accessories"), ("ストール", "Accessories"), ("スカーフ", "Accessories"),
    ("ネクタイ", "Accessories"), ("ベルト", "Accessories"), ("手袋", "Accessories"),
    ("ネックレス", "Accessories"), ("ペンダント", "Accessories"), ("指輪", "Accessories"),
    ("リング", "Accessories"), ("ブレスレット", "Accessories"), ("バングル", "Accessories"),
    ("ピアス", "Accessories"), ("サングラス", "Accessories"), ("メガネ", "Accessories"),
    ("眼鏡", "Accessories"), ("時計", "Accessories"), ("キーケース", "Accessories"),
    ("キーホルダー", "Accessories"), ("カードケース", "Accessories"), ("名刺入れ", "Accessories"),
    ("小物", "Accessories"), ("アクセサリー", "Accessories"), ("wallet", "Accessories"),
    ("cap", "Accessories"), ("hat", "Accessories"), ("beanie", "Accessories"),
    ("scarf", "Accessories"), ("belt", "Accessories"), ("necklace", "Accessories"),
    ("ring", "Accessories"), ("bracelet", "Accessories"), ("sunglasses", "Accessories"),
    ("watch", "Accessories"),
]


def _compile_marker(marker: str) -> re.Pattern[str]:
    # ASCII markers need word boundaries ('cap' must not hit 'capital'); optional plural.
    if marker.isascii():
        return re.compile(rf"(?<![a-z]){re.escape(marker)}(?:s|es)?(?![a-z])")
    return re.compile(re.escape(marker))


_CATEGORY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (_compile_marker(marker), category) for marker, category in _CATEGORY_MARKERS
]
# Mercari files vests/light jackets under the generic トップス parent, so a coarse
# "Tops" may be refined by the title into any upper-body garment.
_TOP_FAMILY = frozenset({"Tops", "Shirts", "Knitwear", "Outerwear"})


def _match_category(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    folded = _fold_latin(unicodedata.normalize("NFKC", text)).lower()
    for pattern, category in _CATEGORY_PATTERNS:
        if pattern.search(folded):
            return category
    return None


def canonical_category(value: Optional[str]) -> Optional[str]:
    """Canonical category for a label in English, Japanese, or a Mercari category name."""
    if not value:
        return None
    return normalize_category_label(value) or _match_category(value)


def refine_category(
    category_raw: Optional[str | Sequence[Optional[str]]] = None,
    title: Optional[str] = None,
) -> str:
    """Map a Mercari category (leaf/parent names) and/or title to a canonical category.

    Mercari's category is often only the parent ('トップス'), so coarse results are
    refined from the title, where sellers almost always name the garment. Always
    returns a member of CANONICAL_CATEGORIES.
    """
    raw_names: list[str] = (
        [category_raw] if isinstance(category_raw, str) else [c for c in (category_raw or []) if c]
    )
    coarse: Optional[str] = None
    for name in raw_names:
        coarse = canonical_category(name)
        if coarse and coarse != DEFAULT_CATEGORY:
            break
    if coarse in (None, DEFAULT_CATEGORY, "Tops"):
        from_title = _match_category(title)
        if from_title and (coarse != "Tops" or from_title in _TOP_FAMILY):
            return from_title
    return coarse if coarse in CANONICAL_CATEGORIES else DEFAULT_CATEGORY


class SpotCheckResult(BaseModel):
    """Result of verifying a single Mercari listing URL/ID."""

    item_id: str
    url: str
    exists: bool
    price_jpy: Optional[int] = None
    status: Optional[ListingStatus] = None
    title: Optional[str] = None
    brand: Optional[str] = None
    category: Optional[str] = None
    created_timestamp: Optional[int] = None
    check_error: bool = False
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
    """Strip price, item_id, URL, title, description, and timestamp for Task 2."""
    return MaskedSoldListing(
        title=None,
        brand=listing.brand,
        category=listing.category,
        condition=listing.condition,
        size=listing.size,
        description=None,
        listed_timestamp=None,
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
        # Raw Mercari JSON keyed by item id. mercapi's models drop `item_brand`
        # (search: itemBrand), so we keep the raw payload like Mekke's scraper.
        self._raw_items: dict[str, dict[str, Any]] = {}
        self._last_item_status: dict[str, int] = {}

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
        status: Optional[ListingStatus] = None,
    ) -> list[MercariListing]:
        """Search Mercari Japan listings by brand (and optional category/status), newest first."""
        if self.offline_mode:
            return self._search_mock(brand=brand, category=category, limit=limit, status=status)
        return await self._search_live(brand=brand, category=category, limit=limit, status=status)

    def _search_mock(
        self,
        brand: str,
        category: Optional[str] = None,
        limit: int = 10,
        status: Optional[ListingStatus] = None,
    ) -> list[MercariListing]:
        brand_q = brand.strip().lower()
        cat_q = category.strip().lower() if category else None
        cat_canonical = canonical_category(category) if category else None

        matches = [
            item
            for item in MOCK_CATALOG
            if (
                not brand_q
                or brand_q in item.brand.lower()
                or brand_q in item.title.lower()
                or brand_matches(brand, item.title, [item.brand])
            )
            and (
                not cat_q
                or cat_q in item.category.lower()
                or (cat_canonical is not None and cat_canonical == item.category)
            )
            and (status is None or item.status == status)
        ]
        matches.sort(key=lambda x: x.created_timestamp or 0, reverse=True)
        return matches[:limit]

    def _get_mercapi(self) -> Any:
        if self._mercapi is None:
            from mercapi import Mercapi

            self._mercapi = Mercapi()
            self._install_raw_capture(self._mercapi)
        return self._mercapi

    def _install_raw_capture(self, m: Any) -> None:
        """Wrap mercapi's own httpx client to keep raw item JSON (incl. item_brand)."""
        client = getattr(m, "_client", None)
        orig_send = getattr(client, "send", None)
        if orig_send is None:
            return

        async def _capturing_send(request: Any, **kwargs: Any) -> Any:
            req_item_id: Optional[str] = None
            url_obj = getattr(request, "url", None)
            params = getattr(url_obj, "params", None)
            if params is not None and hasattr(params, "get"):
                raw_id = params.get("id")
                if isinstance(raw_id, str) and raw_id:
                    req_item_id = raw_id

            response = await orig_send(request, **kwargs)
            status_code = getattr(response, "status_code", None)
            if req_item_id and isinstance(status_code, int):
                if len(self._last_item_status) > 5000:
                    self._last_item_status.clear()
                self._last_item_status[req_item_id] = status_code

            try:
                body = response.json()
            except Exception:  # noqa: BLE001 - non-JSON responses are fine
                return response
            if isinstance(body, dict):
                if len(self._raw_items) > 5000:
                    self._raw_items.clear()
                data = body.get("data")
                if isinstance(data, dict) and data.get("id"):
                    self._raw_items.setdefault(str(data["id"]), {}).update(data)
                for entry in body.get("items") or []:
                    if isinstance(entry, dict) and entry.get("id"):
                        self._raw_items.setdefault(str(entry["id"]), {}).update(entry)
            return response

        client.send = _capturing_send

    def _raw_brand_names(self, item_id: str, model: Any = None) -> list[str]:
        """Seller-picked structured brand names (item_brand / itemBrand) for an item."""
        candidates: list[Any] = [getattr(model, "item_brand", None)] if model is not None else []
        raw = self._raw_items.get(item_id) or {}
        candidates += [raw.get("item_brand"), raw.get("itemBrand")]
        names: list[str] = []
        for obj in candidates:
            if not obj:
                continue
            for key in ("sub_name", "subName", "name"):
                value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
                if isinstance(value, str) and value.strip() and value.strip() not in names:
                    names.append(value.strip())
        return names

    def _listing_from_search_item(
        self,
        raw: Any,
        brand: str,
        target_category: Optional[str],
        category_text: Optional[str],
    ) -> Optional[MercariListing]:
        """Normalize one search hit, or None if it is malformed, off-brand, noise, or off-category."""
        item_id = str(getattr(raw, "id_", None) or getattr(raw, "id", "") or "").strip()
        if not ITEM_ID_PATTERN.match(item_id):  # drops Mercari Shops (22-char ids)
            return None
        if getattr(raw, "is_no_price", False):
            return None
        price = int(getattr(raw, "price", 0) or 0)
        title = str(getattr(raw, "name", "") or "").strip()
        if price <= 0 or not title:
            return None

        brand_names = self._raw_brand_names(item_id)
        if not brand_matches(brand, title, brand_names):
            return None
        if is_noise_listing(title, brand):
            return None

        category = refine_category(None, title)
        if target_category and category != target_category:
            return None
        if category_text and category_text not in title.lower() and category_text != category.lower():
            return None

        cond_id = getattr(raw, "item_condition_id", None)
        cond_obj = getattr(raw, "item_condition", None)
        condition = CONDITION_ID_MAP.get(cond_id) if isinstance(cond_id, int) else None
        if condition is None:
            condition = normalize_condition(getattr(cond_obj, "name", None) if cond_obj else None)

        created = getattr(raw, "created", None)
        created_ts = int(created.timestamp()) if hasattr(created, "timestamp") else None
        return MercariListing(
            item_id=item_id,
            url=build_mercari_url(item_id),
            title=title,
            brand=display_brand(brand),
            category=category,
            condition=condition,
            price_jpy=price,
            status=normalize_status(getattr(raw, "status", None)),
            created_timestamp=created_ts,
            size=extract_size(title),
        )

    async def _search_live(
        self,
        brand: str,
        category: Optional[str] = None,
        limit: int = 10,
        status: Optional[ListingStatus] = None,
    ) -> list[MercariListing]:
        """Live newest-first Mercari search with brand/noise/category/status filtering.

        Searches by brand only (English category words hurt Japanese search recall),
        then keeps listings whose item_brand tag or title genuinely matches the brand
        and whose title-refined category matches the requested canonical category.
        """
        try:
            from mercapi.requests.search import SearchRequestData
        except ImportError:
            return []

        requested = brand.strip()
        target_category = canonical_category(category) if category else None
        category_text = category.strip().lower() if category and not target_category else None

        search_status: list[Any] = []
        if status == ListingStatus.SOLD:
            search_status = [SearchRequestData.Status.STATUS_SOLD_OUT]
        elif status == ListingStatus.ON_SALE:
            search_status = [SearchRequestData.Status.STATUS_ON_SALE]

        m = self._get_mercapi()
        try:
            results = await m.search(
                requested,
                sort_by=SearchRequestData.SortBy.SORT_CREATED_TIME,
                sort_order=SearchRequestData.SortOrder.ORDER_DESC,
                status=search_status,
                exclude=" ".join(SEARCH_EXCLUDE_KEYWORDS),
            )
        except Exception:
            return []

        items: list[MercariListing] = []
        seen: set[str] = set()
        for page in range(MAX_SEARCH_PAGES):
            for raw in getattr(results, "items", None) or []:
                try:
                    listing = self._listing_from_search_item(
                        raw, requested, target_category, category_text
                    )
                except Exception:  # noqa: BLE001 - one malformed hit must not kill the page
                    listing = None
                if listing is None or listing.item_id in seen:
                    continue
                if status is not None and listing.status != status:
                    continue
                seen.add(listing.item_id)
                items.append(listing)
                if len(items) >= limit:
                    return items

            meta = getattr(results, "meta", None)
            if page + 1 >= MAX_SEARCH_PAGES or not getattr(meta, "next_page_token", ""):
                break
            if self.request_delay_s > 0:
                await asyncio.sleep(self.request_delay_s)
            try:
                results = await results.next_page()
            except Exception:
                break
        return items

    async def fetch_item(
        self,
        item_id: str,
        *,
        raise_on_error: bool = False,
    ) -> Optional[MercariListing]:
        """Fetch and normalize a single Mercari listing by item_id (^m\\d{11}$)."""
        if not ITEM_ID_PATTERN.match(item_id):
            return None
        if self.offline_mode:
            return _MOCK_BY_ID.get(item_id)

        m = self._get_mercapi()
        self._last_item_status.pop(item_id, None)
        try:
            item = await m.item(item_id)
        except Exception:
            if raise_on_error:
                raise
            return None
        finally:
            if self.request_delay_s > 0:
                await asyncio.sleep(self.request_delay_s)

        status_code = self._last_item_status.get(item_id)
        if status_code == 404:
            return None
        if status_code is not None and status_code >= 400:
            if raise_on_error:
                raise RuntimeError(f"Mercari item {item_id} returned HTTP {status_code}")
            return None

        if item is None:
            return None

        price = int(getattr(item, "price", 0) or 0)
        title = str(getattr(item, "name", "") or "").strip()
        if price <= 0 or not title:
            return None

        brand_names = self._raw_brand_names(item_id, item)
        cat_obj = getattr(item, "item_category", None)
        cond_obj = getattr(item, "item_condition", None)
        created = getattr(item, "created", None)
        created_ts = int(created.timestamp()) if hasattr(created, "timestamp") else None
        category_names = [
            getattr(cat_obj, attr, None)
            for attr in ("name", "parent_category_name", "root_category_name")
        ] if cat_obj is not None else []

        return MercariListing(
            item_id=item_id,
            url=build_mercari_url(item_id),
            title=title,
            brand=match_brand(title, brand_names) or (brand_names[0] if brand_names else "Unknown"),
            category=refine_category(category_names, title),
            condition=normalize_condition(getattr(cond_obj, "name", None) if cond_obj else None),
            price_jpy=price,
            status=normalize_status(getattr(item, "status", None)),
            created_timestamp=created_ts,
            size=extract_size(title),
        )

    async def spot_check_url(self, url: str) -> SpotCheckResult:
        """Verify a Mercari listing URL for existence, price_jpy, status, and timestamp."""
        item_id = parse_item_id(url)
        if not item_id:
            return SpotCheckResult(
                item_id="",
                url=url,
                exists=False,
                check_error=False,
                error="invalid_url",
            )

        canonical_url = build_mercari_url(item_id)
        try:
            item = await self.fetch_item(item_id, raise_on_error=True)
        except Exception as exc:  # noqa: BLE001 - distinguish network/HTTP errors from 404
            return SpotCheckResult(
                item_id=item_id,
                url=canonical_url,
                exists=False,
                check_error=True,
                error=f"network_error:{type(exc).__name__}",
            )

        if item is None:
            return SpotCheckResult(
                item_id=item_id,
                url=canonical_url,
                exists=False,
                check_error=False,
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
            category=item.category,
            created_timestamp=item.created_timestamp,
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
    parser.add_argument("--category", default=None)
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()

    async def _cli() -> None:
        async with MercariClient(offline_mode=args.offline) as client:
            items = await client.search(args.brand, category=args.category, limit=args.limit)
            print(f"Found {len(items)} items (offline={args.offline})")
            for item in items:
                print(
                    f" - {item.item_id} | {item.price_jpy} JPY | {item.status.value} | "
                    f"{item.brand} | {item.category} | {item.condition.value} | {item.title[:50]}"
                )
            if items:
                spot = await client.spot_check_url(items[0].url)
                print(
                    f"Spot check: exists={spot.exists} price={spot.price_jpy} status={spot.status} "
                    f"brand={spot.brand} category={spot.category} error={spot.error}"
                )

    asyncio.run(_cli())
