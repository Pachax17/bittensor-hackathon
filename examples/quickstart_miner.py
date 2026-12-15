#!/usr/bin/env python3
"""30-second external miner kit using anonymized data/public_feature_priors.json.

Run as an HTTP miner server:
    poetry run python examples/quickstart_miner.py --host 127.0.0.1 --port 8099

Verify end-to-end protocol compliance in-process:
    poetry run python examples/quickstart_miner.py --self-test
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Mapping, Optional

from fastapi import FastAPI, HTTPException
import httpx
import uvicorn

from subnet.protocol import (
    ForecastChallenge,
    ForecastCommitRequest,
    ForecastCommitResponse,
    ForecastItem,
    ForecastRevealRequest,
    ForecastRevealResponse,
    ItemCondition,
    ItemForecast,
    compute_commitment_hash,
    compute_snapshot_hash,
)
from subnet.scoring import normalize_brand_text, resolve_brand_key

DEFAULT_PRIORS_PATH = Path("data/public_feature_priors.json")

_PRICE_TIERS: tuple[tuple[str, int, Optional[int]], ...] = (
    ("under_5k", 0, 5000),
    ("5k_10k", 5000, 10000),
    ("10k_20k", 10000, 20000),
    ("20k_40k", 20000, 40000),
    ("40k_100k", 40000, 100000),
    ("over_100k", 100000, None),
)


def _logit(prob: float) -> float:
    clamped = min(1.0 - 1e-6, max(1e-6, float(prob)))
    return math.log(clamped / (1.0 - clamped))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _price_tier(price_jpy: int) -> str:
    for name, lo, hi in _PRICE_TIERS:
        if price_jpy >= lo and (hi is None or price_jpy < hi):
            return name
    return "over_100k"


def load_priors(priors_path: Path = DEFAULT_PRIORS_PATH) -> dict[str, Any]:
    """Load anonymized numeric priors from disk, falling back to neutral defaults."""
    if priors_path.exists() and priors_path.is_file():
        return json.loads(priors_path.read_text(encoding="utf-8"))
    return {
        "schema_version": "public_feature_priors_v1",
        "global_stats": {
            "sell_rate_72h": 0.50,
            "recent_sell_rate_72h": 0.52,
            "median_price_jpy": 18000,
            "iqr_price_jpy": 15000,
            "median_clearing_ratio": 0.96,
        },
        "brands": {},
        "conditions": {},
        "price_tiers": {},
    }


def predict_from_priors(item: ForecastItem, priors: Mapping[str, Any]) -> ItemForecast:
    """Predict 72h sell probability and clearing price using only public_feature_priors.json."""
    g = priors.get("global_stats", {})
    g_sr = float(g.get("sell_rate_72h", 0.50))
    g_recent = float(g.get("recent_sell_rate_72h", g_sr))
    g_med = int(g.get("median_price_jpy", 18000))
    g_iqr = max(1000, int(g.get("iqr_price_jpy", 15000)))
    g_ratio = float(g.get("median_clearing_ratio", 0.96))

    brands = priors.get("brands", {})
    brand_entry = None
    for cand in (normalize_brand_text(item.brand), resolve_brand_key(item.brand)):
        if cand and cand in brands:
            brand_entry = brands[cand]
            break

    if isinstance(brand_entry, Mapping):
        cnt = int(brand_entry.get("count", 0))
        sold = int(brand_entry.get("sold_72h", 0))
        sr_all = (sold + 10.0 * g_sr) / (cnt + 10.0)
        sr_rec = float(brand_entry.get("recent_sell_rate_72h", sr_all))
        b_med = int(brand_entry.get("median_price_jpy", g_med))
        b_iqr = max(1000, int(brand_entry.get("iqr_price_jpy", g_iqr)))
        b_ratio = float(brand_entry.get("median_clearing_ratio", g_ratio))
    else:
        sr_all, sr_rec, b_med, b_iqr, b_ratio = g_sr, g_recent, g_med, g_iqr, g_ratio

    c_entry = priors.get("conditions", {}).get(item.condition.value, {})
    c_adj = float(c_entry.get("logit_adjustment", 0.0)) if isinstance(c_entry, Mapping) else 0.0

    t_entry = priors.get("price_tiers", {}).get(_price_tier(item.listed_price_jpy), {})
    t_adj = float(t_entry.get("logit_adjustment", 0.0)) if isinstance(t_entry, Mapping) else 0.0

    iqr_z = max(-2.0, min(2.0, (item.listed_price_jpy - b_med) / float(b_iqr)))
    z = 0.55 * _logit(sr_all) + 0.45 * _logit(sr_rec) + 0.75 * c_adj + 0.55 * t_adj - 0.06 * iqr_z
    prob = round(min(0.92, max(0.08, _sigmoid(z))), 6)
    price = max(500, int(round(item.listed_price_jpy * b_ratio)))
    return ItemForecast(item_id=item.item_id, sale_prob_72h=prob, predicted_price_jpy=price)


def create_quickstart_app(
    priors_path: Path = DEFAULT_PRIORS_PATH,
    miner_hotkey: str = "quickstart-external-miner",
) -> FastAPI:
    """Create a minimal FastAPI miner implementing /health, /commit, /reveal (+ /v2/* aliases)."""
    priors = load_priors(priors_path)
    app = FastAPI(title="Mekke Quickstart External Miner", version="0.2.1")
    app.state.priors = priors
    app.state.miner_hotkey = miner_hotkey
    app.state.commitments: dict[tuple[str, str], tuple[str, list[ItemForecast]]] = {}
    app.state.cohort_hotkeys: dict[str, str] = {}

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "mode": "quickstart_tabular",
            "miner_hotkey": app.state.miner_hotkey,
            "priors_loaded": bool(app.state.priors.get("brands")),
        }

    async def _handle_commit(req: ForecastCommitRequest) -> ForecastCommitResponse:
        challenge = req.challenge
        if compute_snapshot_hash(challenge.items) != challenge.snapshot_hash:
            raise HTTPException(status_code=400, detail="Invalid challenge snapshot_hash")

        hotkey = (req.miner_hotkey or "").strip() or app.state.miner_hotkey
        salt = secrets.token_hex(16)
        forecasts = [predict_from_priors(item, app.state.priors) for item in challenge.items]
        commitment_hash = compute_commitment_hash(challenge.cohort_id, hotkey, salt, forecasts)
        app.state.commitments[(challenge.cohort_id, hotkey)] = (salt, forecasts)
        app.state.cohort_hotkeys[challenge.cohort_id] = hotkey

        return ForecastCommitResponse(
            cohort_id=challenge.cohort_id,
            miner_hotkey=hotkey,
            commitment_hash=commitment_hash,
            committed_at=int(time.time()),
        )

    async def _handle_reveal(req: ForecastRevealRequest) -> ForecastRevealResponse:
        hotkey = app.state.cohort_hotkeys.get(req.cohort_id)
        if hotkey is None or (req.cohort_id, hotkey) not in app.state.commitments:
            raise HTTPException(status_code=404, detail=f"Unknown cohort '{req.cohort_id}'")
        salt, forecasts = app.state.commitments[(req.cohort_id, hotkey)]
        return ForecastRevealResponse(
            cohort_id=req.cohort_id,
            miner_hotkey=hotkey,
            salt=salt,
            forecasts=forecasts,
        )

    app.post("/commit", response_model=ForecastCommitResponse)(_handle_commit)
    app.post("/v2/commit", response_model=ForecastCommitResponse)(_handle_commit)
    app.post("/reveal", response_model=ForecastRevealResponse)(_handle_reveal)
    app.post("/v2/reveal", response_model=ForecastRevealResponse)(_handle_reveal)
    return app


async def run_self_test(priors_path: Path = DEFAULT_PRIORS_PATH) -> int:
    """Exercise /health, /v2/commit, and /v2/reveal in-process and verify commitment hash."""
    app = create_quickstart_app(priors_path=priors_path)
    items = [
        ForecastItem(
            item_id="m10000000001",
            title="Undercover Jacket",
            brand="Undercover",
            category="Outerwear",
            condition=ItemCondition.LIKE_NEW,
            listed_price_jpy=14000,
            snapshot_timestamp=1_800_000_000,
        ),
        ForecastItem(
            item_id="m10000000002",
            title="Comme des Garcons Shirt",
            brand="Comme des Garcons",
            category="Shirts",
            condition=ItemCondition.GOOD,
            listed_price_jpy=18000,
            snapshot_timestamp=1_800_000_000,
        ),
    ]
    challenge = ForecastChallenge(
        cohort_id="quickstart-self-test-001",
        created_at=1_800_000_000,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin="self_test",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://quickstart-miner") as client:
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200, health_resp.text
        assert health_resp.json()["status"] == "ok"

        commit_req = ForecastCommitRequest(challenge=challenge)
        commit_resp = await client.post("/v2/commit", json=commit_req.model_dump(mode="json"))
        assert commit_resp.status_code == 200, commit_resp.text
        commit_data = ForecastCommitResponse.model_validate(commit_resp.json())

        reveal_req = ForecastRevealRequest(
            cohort_id=challenge.cohort_id,
            commitment_hash=commit_data.commitment_hash,
            snapshot_hash=challenge.snapshot_hash,
        )
        reveal_resp = await client.post("/v2/reveal", json=reveal_req.model_dump(mode="json"))
        assert reveal_resp.status_code == 200, reveal_resp.text
        reveal_data = ForecastRevealResponse.model_validate(reveal_resp.json())

        recomputed = compute_commitment_hash(
            challenge.cohort_id,
            reveal_data.miner_hotkey,
            reveal_data.salt,
            reveal_data.forecasts,
        )
        assert recomputed == commit_data.commitment_hash, (
            f"Commitment mismatch: {recomputed} != {commit_data.commitment_hash}"
        )
        assert len(reveal_data.forecasts) == len(items)

    print("[self-test] OK")
    return 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke Quickstart External Miner")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host.")
    parser.add_argument("--port", type=int, default=8099, help="Bind port.")
    parser.add_argument(
        "--priors-path",
        type=Path,
        default=DEFAULT_PRIORS_PATH,
        help="Path to anonymized public_feature_priors.json.",
    )
    parser.add_argument(
        "--hotkey",
        default="quickstart-external-miner",
        help="Miner hotkey identifier.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run in-process FastAPI protocol verification and exit 0.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return asyncio.run(run_self_test(priors_path=args.priors_path))
    app = create_quickstart_app(priors_path=args.priors_path, miner_hotkey=args.hotkey)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
