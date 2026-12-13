"""B2B / Mekke.co HTTP Gateway backed by subnet miners and MercariClient."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import html
import json
import os
from pathlib import Path
import statistics
from typing import Any, AsyncIterator, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
import httpx
from pydantic import BaseModel, Field
import uvicorn

from subnet.dashboard import render_dashboard_html
from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, MercariClient
from subnet.miner import MinerMode, create_app as create_miner_app, estimate_fair_price_jpy
import subnet.protocol as protocol
from subnet.protocol import (
    ItemCondition,
    ListingStatus,
    MaskedSoldListing,
    MercariListing,
    ResaleIntelligenceSynapse,
)
from subnet.rescore import audit_log_file
from subnet.validator import run_validation_round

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
    "Comme des Garcons",
    "Yohji Yamamoto",
    "Kapital",
    "Visvim",
    "Needles",
    "Issey Miyake",
)

CONDITION_OPTIONS: tuple[tuple[str, str], ...] = (
    (ItemCondition.NEW.value, "New (新品、未使用)"),
    (ItemCondition.LIKE_NEW.value, "Like new (未使用に近い)"),
    (ItemCondition.GOOD.value, "Good (目立った傷や汚れなし)"),
    (ItemCondition.FAIR.value, "Fair (やや傷や汚れあり)"),
    (ItemCondition.POOR.value, "Poor (全体的に状態が悪い)"),
)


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
    """Canonical garment categories and item conditions supported by Task 1 & Task 2."""

    categories: list[str]
    conditions: list[str]
    brands: list[str]


class ResaleSearchRequest(BaseModel):
    """B2B search query for verified Mercari Japan resale listings & liquidity metrics."""

    brand: str = Field(..., min_length=1)
    category: Optional[str] = None
    limit: int = Field(default=10, ge=1, le=50)


class ResaleSearchMetrics(BaseModel):
    """Aggregated market intelligence metrics for a brand/category."""

    total_listings: int
    on_sale_count: int
    sold_count: int
    sell_through_ratio: float
    median_price_jpy: Optional[int] = None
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
    """Request payload for POST /resale/estimate (title is optional)."""

    title: Optional[str] = Field(
        default=None,
        description="Optional listing title; auto-synthesized as '<brand> <category>' when omitted.",
    )
    brand: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    condition: ItemCondition = Field(default=ItemCondition.GOOD)
    size: Optional[str] = None
    description: Optional[str] = None


class ResaleEstimateResponse(BaseModel):
    """Response payload for POST /resale/estimate."""

    source: str
    synthesized_title: str
    predicted_price_jpy: int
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

    sold_count = sum(1 for item in listings if item.status == ListingStatus.SOLD)
    on_sale_count = total - sold_count
    prices = [item.price_jpy for item in listings]
    return ResaleSearchMetrics(
        total_listings=total,
        on_sale_count=on_sale_count,
        sold_count=sold_count,
        sell_through_ratio=round(sold_count / total, 4),
        median_price_jpy=int(round(statistics.median(prices))),
        min_price_jpy=min(prices),
        max_price_jpy=max(prices),
    )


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


def _build_audit_summary(log_path: Path) -> dict[str, Any]:
    """Run deterministic rescore audit on log_path and summarize the latest round."""
    rounds, miner_evals, mismatches = audit_log_file(log_path)

    last_record: Optional[dict[str, Any]] = None
    with log_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                last_record = json.loads(stripped)

    latest_round: Optional[dict[str, Any]] = None
    if last_record is not None:
        miners_summary: list[dict[str, Any]] = []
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
            "timestamp": last_record.get("timestamp"),
            "round_index": last_record.get("round_id"),
            "offline_mode": last_record.get("offline_mode"),
            "weights": last_record.get("weights", []),
            "miners": miners_summary,
        }

    return {
        "found": True,
        "file": str(log_path),
        "rounds": rounds,
        "miner_evals": miner_evals,
        "mismatches": mismatches,
        "latest_round": latest_round,
    }


def _render_dashboard_html(
    offline_mode: bool,
    miner_count: int = 0,
    categories: Optional[list[str]] = None,
) -> str:
    """Render editorial Mekke.co-inspired Resale Intelligence Console HTML."""
    return render_dashboard_html(
        offline_mode=offline_mode,
        miner_count=miner_count,
        categories=categories or get_canonical_categories(),
        brands=list(SUPPORTED_BRANDS),
        conditions=list(CONDITION_OPTIONS),
    )


def create_gateway_app(
    miner_urls: Optional[list[str]] = None,
    offline_mode: bool = True,
    log_dirs: Optional[list[Path]] = None,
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
    client = MercariClient(offline_mode=offline_mode)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with client:
            yield

    app = FastAPI(
        title="Mekke.co Resale Intelligence Gateway",
        version="0.1.0",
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
    app.state.client = client

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(
            content=_render_dashboard_html(
                offline_mode=app.state.offline_mode,
                miner_count=len(app.state.miner_urls),
                categories=get_canonical_categories(),
            )
        )

    @app.get("/categories", response_model=CategoriesResponse)
    async def list_categories() -> CategoriesResponse:
        return CategoriesResponse(
            categories=get_canonical_categories(),
            conditions=[val for val, _ in CONDITION_OPTIONS],
            brands=list(SUPPORTED_BRANDS),
        )

    @app.get("/audit/latest")
    async def audit_latest() -> dict[str, Any]:
        latest_path = _find_latest_log_file(app.state.log_dirs)
        if latest_path is None:
            return {
                "found": False,
                "mismatches": 0,
                "message": "No validator logs found yet. Run ./scripts/demo.sh first.",
            }
        return _build_audit_summary(latest_path)

    @app.post("/audit/run")
    async def audit_run() -> dict[str, Any]:
        modes = [MinerMode.HONEST, MinerMode.WEAK, MinerMode.RANDOM, MinerMode.LIAR]
        miner_urls = [f"http://miner-{m.value}" for m in modes]
        miner_apps = {
            url: create_miner_app(mode=mode, offline_mode=app.state.offline_mode)
            for url, mode in zip(miner_urls, modes)
        }
        router_transport = httpx.MockTransport(
            lambda request: httpx.ASGITransport(
                app=miner_apps[f"http://{request.url.host}"]
            ).handle_async_request(request)
        )
        log_dir = app.state.log_dirs[0] if app.state.log_dirs else Path("logs/demo")
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "validator-dashboard.jsonl"
        async with MercariClient(offline_mode=app.state.offline_mode) as val_client:
            async with httpx.AsyncClient(transport=router_transport, timeout=15.0) as http_client:
                record = await run_validation_round(
                    round_id=0,
                    miner_urls=miner_urls,
                    mercari_client=val_client,
                    http_client=http_client,
                    offline_mode=app.state.offline_mode,
                )
        log_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        return _build_audit_summary(log_path)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "offline_mode": app.state.offline_mode,
            "configured_miners": app.state.miner_urls,
        }

    @app.post("/resale/search", response_model=ResaleSearchResponse)
    async def resale_search(req: ResaleSearchRequest) -> ResaleSearchResponse:
        cleaned_category = _normalize_category_input(req.category)
        synapse = ResaleIntelligenceSynapse(
            query_brand=req.brand.strip(),
            query_category=cleaned_category,
            max_results=req.limit,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
        )
        miner_hit = await _query_miners_first(app.state.miner_urls, synapse)
        if miner_hit is not None:
            miner_url, parsed = miner_hit
            listings = parsed.listings[: req.limit]
            source = f"miner:{miner_url}"
        else:
            listings = await app.state.client.search(
                brand=req.brand.strip(),
                category=cleaned_category,
                limit=req.limit,
            )
            source = "mercari_offline" if app.state.offline_mode else "mercari_live"

        return ResaleSearchResponse(
            source=source,
            brand=req.brand.strip(),
            category=cleaned_category,
            listings=listings,
            metrics=compute_search_metrics(listings),
        )

    @app.post("/resale/estimate", response_model=ResaleEstimateResponse)
    async def resale_estimate(req: ResaleEstimateRequest) -> ResaleEstimateResponse:
        resolved_category = _normalize_category_input(req.category) or req.category.strip()
        effective_title = synthesize_item_title(
            title=req.title,
            brand=req.brand,
            category=resolved_category,
            size=req.size,
        )
        masked = MaskedSoldListing(
            title=effective_title,
            brand=req.brand.strip(),
            category=resolved_category,
            condition=req.condition,
            size=req.size.strip() if req.size and req.size.strip() else None,
            description=req.description,
        )
        synapse = ResaleIntelligenceSynapse(
            query_brand=req.brand.strip(),
            query_category=resolved_category,
            max_results=10,
            reference_timestamp=MOCK_ANCHOR_TIMESTAMP,
            masked_sold_item=masked,
        )
        miner_hit = await _query_miners_first(app.state.miner_urls, synapse)
        comparables = await app.state.client.search(
            brand=req.brand.strip(),
            category=None,
            limit=20,
        )

        if miner_hit is not None and miner_hit[1].predicted_price_jpy is not None:
            miner_url, parsed = miner_hit
            predicted = parsed.predicted_price_jpy
            method = "subnet_miner_oracle"
            source = f"miner:{miner_url}"
            if parsed.listings:
                comparables = parsed.listings
        else:
            predicted, method = estimate_fair_price_jpy(masked, comparables)
            source = "mercari_offline" if app.state.offline_mode else "mercari_live"

        confidence = min(0.95, round(0.4 + 0.1 * min(len(comparables), 5), 2))
        return ResaleEstimateResponse(
            source=source,
            synthesized_title=effective_title,
            predicted_price_jpy=predicted,
            confidence=confidence,
            pricing_method=method,
            comparable_count=len(comparables),
            comparables=comparables[:5],
        )

    return app


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke.co B2B Resale Intelligence Gateway")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host.")
    parser.add_argument("--port", type=int, default=8080, help="Bind port.")
    parser.add_argument(
        "--miners",
        nargs="*",
        default=None,
        help="Optional miner URLs to query before falling back to MercariClient.",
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
    app = create_gateway_app(miner_urls=args.miners, offline_mode=offline_mode)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
