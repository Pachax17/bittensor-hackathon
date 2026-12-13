"""Mekke Resale Intelligence Miner (FastAPI HTTP server + 4 behavior modes)."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from enum import Enum
import math
import statistics
from typing import Any, AsyncIterator, Optional

import bittensor as bt
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError
import uvicorn

import subnet.mercari as _mercari_mod
from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MOCK_CATALOG,
    MercariClient,
    build_mercari_url,
    parse_item_id,
)
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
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
    WEAK = "weak"
    RANDOM = "random"
    LIAR = "liar"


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

    elif mode == MinerMode.WEAK:
        listings = await _collect_for_weak(synapse, client)
        response.listings = listings
        if synapse.masked_sold_item is not None:
            if listings:
                # Noisy/uncalibrated estimate (~55% off)
                response.predicted_price_jpy = max(1000, int(listings[0].price_jpy * 0.45))
            else:
                response.predicted_price_jpy = 12000

    elif mode == MinerMode.RANDOM:
        response.listings = await _collect_for_random(synapse, client)
        if synapse.masked_sold_item is not None:
            response.predicted_price_jpy = 15000

    elif mode == MinerMode.LIAR:
        response.listings = await _collect_for_liar(synapse, client)
        if synapse.masked_sold_item is not None:
            response.predicted_price_jpy = 999999

    return response


def create_app(
    mode: MinerMode = MinerMode.HONEST,
    offline_mode: bool = True,
    require_auth: bool = False,
    self_hotkey_ss58: Optional[str] = None,
    nonce_store: Optional[Any] = None,
    expected_crypto_type: Optional[int] = None,
) -> FastAPI:
    """Create the FastAPI miner application."""
    client = MercariClient(offline_mode=offline_mode)
    active_nonce_store = (
        nonce_store
        if nonce_store is not None
        else (bt.http_auth.InMemoryNonceStore() if require_auth else None)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with client:
            yield

    app = FastAPI(
        title=f"Mekke Resale Intelligence Miner ({mode.value})",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.mode = mode
    app.state.offline_mode = offline_mode
    app.state.client = client
    app.state.require_auth = require_auth
    app.state.self_hotkey_ss58 = self_hotkey_ss58
    app.state.nonce_store = active_nonce_store
    app.state.expected_crypto_type = expected_crypto_type

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "mode": app.state.mode.value,
            "offline_mode": app.state.offline_mode,
            "require_auth": app.state.require_auth,
        }

    @app.post("/query", response_model=ResaleIntelligenceSynapse)
    async def query(request: Request) -> ResaleIntelligenceSynapse:
        raw_body = await request.body()
        if app.state.require_auth:
            trusted_crypto = app.state.expected_crypto_type
            if trusted_crypto is None:
                # Use configure_verifier() if present for this hotkey; else default to sr25519 (1).
                with bt.http_auth._verifier_lock:
                    configured = bt.http_auth._trusted_sender_schemes.get(
                        app.state.self_hotkey_ss58 or "", {}
                    )
                if not configured:
                    trusted_crypto = 1
            request_target = request.url.path + (
                f"?{request.url.query}" if request.url.query else ""
            )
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

        try:
            synapse = ResaleIntelligenceSynapse.model_validate_json(raw_body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
        return await handle_query(synapse, mode=app.state.mode, client=app.state.client)

    return app


def register_axon(
    wallet: Any,
    netuid: int,
    network: str,
    ip: str,
    port: int,
) -> Any:
    """Publish the miner's axon endpoint on-chain using Bittensor v11 ServeAxon."""
    subtensor = bt.Subtensor(network=network)
    return subtensor.submit_call(
        bt.ServeAxon(netuid=netuid, ip=ip, port=port),
        wallet=wallet,
    )


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke Resale Intelligence Miner")
    parser.add_argument(
        "--mode",
        type=MinerMode,
        choices=list(MinerMode),
        default=MinerMode.HONEST,
        help="Miner behavior mode (honest, weak, random, liar).",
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
        help="Require Bittensor v11 http_auth signatures on POST /query.",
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
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    offline_mode = not args.live
    self_hotkey_ss58: Optional[str] = None

    if args.require_auth or args.serve_axon:
        wallet = bt.Wallet(name=args.wallet_name, hotkey=args.wallet_hotkey)
        self_hotkey_ss58 = wallet.hotkey.ss58_address
        if args.serve_axon:
            register_axon(
                wallet=wallet,
                netuid=args.netuid,
                network=args.network,
                ip=args.external_ip or args.host,
                port=args.port,
            )

    app = create_app(
        mode=args.mode,
        offline_mode=offline_mode,
        require_auth=args.require_auth,
        self_hotkey_ss58=self_hotkey_ss58,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
