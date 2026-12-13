"""Mekke Resale Intelligence Miner (FastAPI HTTP server + 4 behavior modes)."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from enum import Enum
import statistics
from typing import Any, AsyncIterator, Optional

import bittensor as bt
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError
import uvicorn

from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, MOCK_CATALOG, MercariClient, build_mercari_url
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
)


class MinerMode(str, Enum):
    """Supported miner behavior modes for localnet & adversary proofs."""

    HONEST = "honest"
    WEAK = "weak"
    RANDOM = "random"
    LIAR = "liar"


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


def estimate_fair_price_jpy(
    masked: MaskedSoldListing,
    comparables: list[MercariListing],
) -> tuple[int, str]:
    """Estimate fair sold price in JPY from comparables and condition heuristic."""
    brand_key = masked.brand.strip().lower()
    cat_key = masked.category.strip().lower()

    cat_matches = [
        item
        for item in comparables
        if brand_key in item.brand.lower() and cat_key in item.category.lower()
    ]
    brand_matches = [item for item in comparables if brand_key in item.brand.lower()]

    if cat_matches:
        base_price = statistics.median(item.price_jpy for item in cat_matches)
        method = "category_comparables_median"
    elif brand_matches:
        base_price = statistics.median(item.price_jpy for item in brand_matches)
        method = "brand_comparables_median"
    else:
        base_price = float(_BRAND_BASE_PRICE_JPY.get(brand_key, 25000))
        method = "brand_prior_fallback"

    # Adjust slightly by condition relative to GOOD (1.0)
    cond_factor = _CONDITION_MULTIPLIER.get(masked.condition, 1.0)
    estimated = max(500, int(round(base_price * cond_factor)))
    return estimated, method


async def _collect_for_honest(
    synapse: ResaleIntelligenceSynapse,
    client: MercariClient,
) -> list[MercariListing]:
    listings = await client.search(
        brand=synapse.query_brand,
        category=synapse.query_category,
        limit=synapse.max_results,
    )
    if not listings and synapse.query_category:
        listings = await client.search(
            brand=synapse.query_brand,
            category=None,
            limit=synapse.max_results,
        )
    return listings[: synapse.max_results]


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
    target_brand = synapse.query_brand.strip().lower()
    off_topic = [
        item for item in MOCK_CATALOG if target_brand and target_brand not in item.brand.lower()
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
            comparables = await client.search(
                brand=synapse.masked_sold_item.brand,
                category=None,
                limit=20,
            )
            if not comparables:
                comparables = listings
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
