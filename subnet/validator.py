"""Mekke Resale Intelligence Validator (HTTP querying, spot-checking, JSONL audit, weights)."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
import random
import time
from typing import Any, Optional

import bittensor as bt
import httpx

from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MercariClient,
    SpotCheckResult,
    to_masked_sold_listing,
)
from subnet.protocol import ListingStatus, ResaleIntelligenceSynapse
from subnet.scoring import ScoringConfig, ScoringResult, score_response

DEFAULT_MINERS = [
    "http://127.0.0.1:8001",
    "http://127.0.0.1:8002",
    "http://127.0.0.1:8003",
    "http://127.0.0.1:8004",
]

DEFAULT_BRANDS = [
    "Comme des Garcons",
    "Yohji Yamamoto",
    "Kapital",
    "Visvim",
    "Needles",
    "Issey Miyake",
]


@dataclass(frozen=True)
class MinerTarget:
    """Discovered miner endpoint from Bittensor metagraph."""

    uid: int
    hotkey: str
    url: str


def normalize_weights(scores: list[float]) -> list[float]:
    """Normalize non-negative miner scores to sum to 1.0 (or all 0.0 if total == 0)."""
    cleaned = [max(0.0, float(s)) for s in scores]
    total = sum(cleaned)
    if total <= 0.0:
        return [0.0 for _ in cleaned]
    weights = [round(s / total, 6) for s in cleaned]
    # Adjust largest weight by rounding residual so sum == 1.0 exactly
    residual = round(1.0 - sum(weights), 6)
    if residual != 0.0 and weights:
        max_idx = max(range(len(weights)), key=lambda i: weights[i])
        weights[max_idx] = round(weights[max_idx] + residual, 6)
    return weights


def update_ema_scores(
    ema_state: dict[str, float],
    round_scores: dict[str, float],
    alpha: float = 0.3,
) -> dict[str, float]:
    """Update EMA scores in-place: unseen miners start at round score, others blend with alpha."""
    if not (0.0 < alpha <= 1.0):
        raise ValueError(f"ema_alpha must be in (0.0, 1.0], got {alpha}")
    for key, raw_score in round_scores.items():
        score = float(raw_score)
        if key not in ema_state:
            ema_state[key] = round(score, 6)
        else:
            prev = float(ema_state[key])
            ema_state[key] = round(alpha * score + (1.0 - alpha) * prev, 6)
    return ema_state


def detect_duplicate_submissions(miner_entries: list[dict[str, Any]]) -> set[int]:
    """Flag distinct UIDs returning identical non-empty item_id sequences for the same brand."""
    seen: dict[tuple[str, tuple[str, ...]], list[int]] = {}
    for entry in miner_entries:
        resp = entry.get("response_synapse")
        req = entry.get("request_synapse") or {}
        if not resp:
            continue
        listings = resp.get("listings") or []
        if not listings:
            continue
        brand = str(req.get("query_brand") or "").strip().lower()
        item_ids = tuple(str(item.get("item_id") or "") for item in listings)
        if not any(item_ids):
            continue
        seen.setdefault((brand, item_ids), []).append(int(entry["uid"]))

    flagged: set[int] = set()
    for uids in seen.values():
        if len(uids) > 1:
            flagged.update(uids)
    return flagged


def _strict_masked_sold_listing(target: Any) -> Any:
    """Build a Task 2 MaskedSoldListing with title, description, and timestamp stripped."""
    return to_masked_sold_listing(target).model_copy(
        update={"title": None, "description": None, "listed_timestamp": None}
    )


async def _fetch_sold_candidates(
    mercari_client: MercariClient,
    brand: str,
    category: Optional[str],
    offline_mode: bool,
) -> list[Any]:
    """Fetch sold listings for Task 2 without falling back to mock in live mode."""
    if offline_mode:
        candidates = list(mercari_client.get_mock_sold_listings(brand=brand))
        if not candidates:
            candidates = list(mercari_client.get_mock_sold_listings(brand=None))
        return candidates

    search_params = inspect.signature(mercari_client.search).parameters
    if "status" in search_params:
        live_results = await mercari_client.search(
            brand=brand,
            category=category,
            limit=20,
            status=ListingStatus.SOLD,
        )
    else:
        live_results = await mercari_client.search(
            brand=brand,
            category=category,
            limit=20,
        )
    candidates = [item for item in live_results if item.status == ListingStatus.SOLD]
    if not candidates:
        raise RuntimeError(
            f"Live Mercari search returned no sold listings for brand '{brand}'; "
            "refusing to fall back to mock catalog in --live mode."
        )
    return candidates


async def build_challenge_synapse(
    client: MercariClient,
    brand: str,
    category: Optional[str] = None,
    max_results: int = 10,
    offline_mode: bool = True,
    sold_index: int = 0,
    rng: Optional[random.Random] = None,
) -> tuple[ResaleIntelligenceSynapse, Optional[int]]:
    """Construct a deterministic challenge synapse and private actual_sold_price_jpy."""
    ref_ts = MOCK_ANCHOR_TIMESTAMP if offline_mode else int(time.time())

    sold_candidates = await _fetch_sold_candidates(
        mercari_client=client,
        brand=brand,
        category=category,
        offline_mode=offline_mode,
    )

    masked_item = None
    actual_sold_price_jpy: Optional[int] = None
    if sold_candidates:
        if rng is not None and len(sold_candidates) > 1:
            sold_candidates = list(sold_candidates)
            rng.shuffle(sold_candidates)
        target = sold_candidates[sold_index % len(sold_candidates)]
        masked_item = _strict_masked_sold_listing(target)
        actual_sold_price_jpy = target.price_jpy

    synapse = ResaleIntelligenceSynapse(
        query_brand=brand,
        query_category=category,
        max_results=max_results,
        reference_timestamp=ref_ts,
        masked_sold_item=masked_item,
    )
    return synapse, actual_sold_price_jpy


async def query_miner_with_latency(
    http_client: httpx.AsyncClient,
    miner_url: str,
    synapse: ResaleIntelligenceSynapse,
    wallet: Optional[Any] = None,
    receiver_ss58: Optional[str] = None,
) -> tuple[Optional[ResaleIntelligenceSynapse], Optional[str], float]:
    """POST a ResaleIntelligenceSynapse to a miner's /query endpoint and measure latency_ms."""
    endpoint = f"{miner_url.rstrip('/')}/query"
    start = time.perf_counter()
    try:
        if wallet is not None:
            body_bytes = synapse.model_dump_json().encode("utf-8")
            headers = bt.http_auth.sign(
                wallet,
                method="POST",
                path="/query",
                body=body_bytes,
                receiver_ss58=receiver_ss58,
            )
            headers["Content-Type"] = "application/json"
            resp = await http_client.post(endpoint, content=body_bytes, headers=headers)
        else:
            resp = await http_client.post(endpoint, json=synapse.model_dump(mode="json"))
        resp.raise_for_status()
        parsed = ResaleIntelligenceSynapse.model_validate(resp.json())
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return parsed, None, latency_ms
    except Exception as exc:  # noqa: BLE001
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return None, str(exc), latency_ms


async def query_miner(
    http_client: httpx.AsyncClient,
    miner_url: str,
    synapse: ResaleIntelligenceSynapse,
    wallet: Optional[Any] = None,
    receiver_ss58: Optional[str] = None,
) -> tuple[Optional[ResaleIntelligenceSynapse], Optional[str]]:
    """POST a ResaleIntelligenceSynapse to a miner's /query endpoint."""
    parsed, err, _ = await query_miner_with_latency(
        http_client,
        miner_url,
        synapse,
        wallet=wallet,
        receiver_ss58=receiver_ss58,
    )
    return parsed, err


async def spot_check_listings(
    mercari_client: MercariClient,
    synapse: ResaleIntelligenceSynapse,
    cache: dict[str, SpotCheckResult],
    sample_size: int = 3,
    rng: Optional[random.Random] = None,
) -> dict[str, SpotCheckResult]:
    """Spot-check up to sample_size Task 1 listings sampled without replacement."""
    k = min(max(0, sample_size), len(synapse.listings))
    sampled = (
        rng.sample(synapse.listings, k)
        if (rng is not None and len(synapse.listings) > k)
        else synapse.listings[:k]
    )
    results: dict[str, SpotCheckResult] = {}
    for listing in sampled:
        if listing.item_id in cache:
            results[listing.item_id] = cache[listing.item_id]
            continue
        check = await mercari_client.spot_check_url(listing.url)
        cache[listing.item_id] = check
        results[listing.item_id] = check
    return results


def discover_miners_from_metagraph(
    subtensor: Any,
    netuid: int,
    exclude_hotkey: Optional[str] = None,
) -> list[MinerTarget]:
    """Discover active miners with valid axon endpoints from Bittensor 11.3.11 metagraph."""
    metagraph = bt.metagraph.fetch(subtensor, netuid)
    if metagraph is None:
        return []

    targets: list[MinerTarget] = []
    for neuron in metagraph.neurons:
        if not neuron.active:
            continue
        if exclude_hotkey is not None and neuron.hotkey == exclude_hotkey:
            continue
        axon = (neuron.axon or "").strip()
        if not axon or axon in ("0.0.0.0:0", "None"):
            continue
        url = axon if axon.startswith(("http://", "https://")) else f"http://{axon}"
        targets.append(MinerTarget(uid=int(neuron.uid), hotkey=str(neuron.hotkey), url=url))
    return targets


def submit_weights_onchain(
    uids: list[int],
    weights: list[float],
    netuid: int,
    wallet: Optional[Any] = None,
    subtensor: Optional[Any] = None,
    wallet_name: str = "validator",
    wallet_hotkey: str = "default",
    network: str = "test",
) -> Any:
    """Submit normalized weights on-chain via Bittensor 11.3.11 subtensor.execute(bt.SetWeights(...))."""
    active_wallet = (
        wallet if wallet is not None else bt.Wallet(name=wallet_name, hotkey=wallet_hotkey)
    )
    active_subtensor = subtensor if subtensor is not None else bt.Subtensor(network=network)
    intent = bt.SetWeights(netuid=netuid, uids=uids, weights=weights)
    return active_subtensor.execute(intent, wallet=active_wallet)


async def run_validation_round(
    round_id: int,
    miner_urls: list[str],
    mercari_client: MercariClient,
    http_client: httpx.AsyncClient,
    brand: Optional[str] = None,
    category: Optional[str] = None,
    max_results: int = 10,
    spot_check_sample_size: int = 3,
    scoring_config: Optional[ScoringConfig] = None,
    offline_mode: bool = True,
    round_seed: Optional[int] = None,
    wallet: Optional[Any] = None,
    miner_hotkeys: Optional[dict[str, str]] = None,
    miner_uids: Optional[list[int]] = None,
    ema_state: Optional[dict[str, float]] = None,
    ema_alpha: float = 0.3,
) -> dict[str, Any]:
    """Execute one full Option B validation round with per-miner randomized challenges."""
    if miner_uids is not None and len(miner_uids) != len(miner_urls):
        raise ValueError("miner_uids length must match miner_urls length")

    cfg = scoring_config or ScoringConfig()
    seed = int(time.time_ns()) if round_seed is None else int(round_seed)
    rng = random.Random(seed)

    if brand is None:
        brand_pool = list(DEFAULT_BRANDS)
        rng.shuffle(brand_pool)
        miner_brands = [brand_pool[idx % len(brand_pool)] for idx in range(len(miner_urls))]
    else:
        miner_brands = [brand for _ in range(len(miner_urls))]

    # Pre-build shuffled sold pools per brand so each miner gets a distinct sold item when available
    sold_pools: dict[str, list[Any]] = {}
    brand_offsets: dict[str, int] = {}
    for b in dict.fromkeys(miner_brands):
        candidates = await _fetch_sold_candidates(
            mercari_client=mercari_client,
            brand=b,
            category=category,
            offline_mode=offline_mode,
        )
        rng.shuffle(candidates)
        sold_pools[b] = candidates
        brand_offsets[b] = 0

    spot_cache: dict[str, SpotCheckResult] = {}
    miner_entries: list[dict[str, Any]] = []
    raw_scores: list[float] = []
    first_request: Optional[ResaleIntelligenceSynapse] = None
    first_actual_price: Optional[int] = None

    for idx, miner_url in enumerate(miner_urls):
        uid = miner_uids[idx] if miner_uids is not None else idx
        miner_brand = miner_brands[idx]
        ref_ts = MOCK_ANCHOR_TIMESTAMP if offline_mode else int(time.time())
        candidates = sold_pools[miner_brand]
        masked_item = None
        actual_sold_price_jpy: Optional[int] = None
        if candidates:
            pool_idx = brand_offsets[miner_brand]
            brand_offsets[miner_brand] = pool_idx + 1
            target = candidates[pool_idx % len(candidates)]
            masked_item = _strict_masked_sold_listing(target)
            actual_sold_price_jpy = target.price_jpy

        spot_check_seed = rng.randrange(0, 2**63)

        request_synapse = ResaleIntelligenceSynapse(
            query_brand=miner_brand,
            query_category=category,
            max_results=max_results,
            reference_timestamp=ref_ts,
            masked_sold_item=masked_item,
        )
        if first_request is None:
            first_request = request_synapse
            first_actual_price = actual_sold_price_jpy

        receiver_ss58 = (miner_hotkeys or {}).get(miner_url)
        response_synapse, err, latency_ms = await query_miner_with_latency(
            http_client,
            miner_url,
            request_synapse,
            wallet=wallet,
            receiver_ss58=receiver_ss58,
        )
        if response_synapse is None:
            miner_spot_checks: dict[str, SpotCheckResult] = {}
            scoring_result = ScoringResult(
                score=0.0,
                passed_gates=False,
                gate_failure_reason=f"miner_request_error:{err}",
            )
            serialized_response = None
        else:
            miner_spot_checks = await spot_check_listings(
                mercari_client=mercari_client,
                synapse=response_synapse,
                cache=spot_cache,
                sample_size=spot_check_sample_size,
                rng=random.Random(spot_check_seed),
            )
            scoring_result = score_response(
                synapse=response_synapse,
                spot_checks=miner_spot_checks,
                actual_sold_price_jpy=actual_sold_price_jpy,
                reference_timestamp=request_synapse.reference_timestamp,
                config=cfg,
            )
            serialized_response = response_synapse.model_dump(mode="json")

        raw_scores.append(scoring_result.score)
        miner_entries.append(
            {
                "uid": uid,
                "miner_url": miner_url,
                "error": err,
                "latency_ms": latency_ms,
                "request_synapse": request_synapse.model_dump(mode="json"),
                "reference_timestamp": request_synapse.reference_timestamp,
                "actual_sold_price_jpy": actual_sold_price_jpy,
                "spot_check_seed": spot_check_seed,
                "response_synapse": serialized_response,
                "spot_checks": {
                    k: v.model_dump(mode="json") for k, v in miner_spot_checks.items()
                },
                "scoring_result": scoring_result.model_dump(mode="json"),
            }
        )

    flagged_uids = detect_duplicate_submissions(miner_entries)
    for entry in miner_entries:
        entry["collusion_flagged"] = entry["uid"] in flagged_uids

    ema_scores_before: Optional[dict[str, float]] = None
    ema_scores_after: Optional[dict[str, float]] = None
    if ema_state is not None:
        ema_scores_before = {k: float(v) for k, v in ema_state.items()}
        round_scores = {url: score for url, score in zip(miner_urls, raw_scores)}
        update_ema_scores(ema_state, round_scores, alpha=ema_alpha)
        ema_scores_after = {url: ema_state[url] for url in miner_urls}
        weights = normalize_weights([ema_state[url] for url in miner_urls])
        for entry, url in zip(miner_entries, miner_urls):
            entry["ema_score"] = ema_state[url]
    else:
        weights = normalize_weights(raw_scores)

    for entry, weight in zip(miner_entries, weights):
        entry["weight"] = weight

    record: dict[str, Any] = {
        "round_id": round_id,
        "round_seed": seed,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "offline_mode": offline_mode,
        "query_brand": first_request.query_brand if first_request else brand,
        "query_category": category,
        "reference_timestamp": first_request.reference_timestamp if first_request else None,
        "actual_sold_price_jpy": first_actual_price,
        "scoring_config": cfg.model_dump(mode="json"),
        "request_synapse": first_request.model_dump(mode="json") if first_request else None,
        "miners": miner_entries,
        "weights": weights,
    }
    if ema_state is not None:
        record["ema_alpha"] = ema_alpha
        record["ema_scores_before"] = ema_scores_before
        record["ema_scores_after"] = ema_scores_after
    return record


def append_jsonl_record(log_path: Path, record: dict[str, Any]) -> None:
    """Append a single deterministic JSONL round record to disk."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


async def run_validator(args: argparse.Namespace) -> Path:
    """Run the validator loop (single round or continuous) and return log file path."""
    offline_mode = not args.live
    if args.onchain and offline_mode:
        raise ValueError(
            "Refusing to run --onchain in offline mode; "
            "pass --live to publish weights from real Mercari data."
        )
    log_dir = Path(args.log_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = log_dir / f"validator-{stamp}.jsonl"
    scoring_config = ScoringConfig()

    signing_wallet = (
        bt.Wallet(name=args.wallet_name, hotkey=args.wallet_hotkey)
        if args.sign_requests
        else None
    )
    chain_wallet = (
        signing_wallet
        if signing_wallet is not None
        else (
            bt.Wallet(name=args.wallet_name, hotkey=args.wallet_hotkey)
            if (args.onchain or args.discover_metagraph)
            else None
        )
    )
    subtensor = (
        bt.Subtensor(network=args.network)
        if (args.onchain or args.discover_metagraph)
        else None
    )

    ema_state: dict[str, float] = {}
    round_id = 0
    async with (
        MercariClient(offline_mode=offline_mode) as mercari_client,
        httpx.AsyncClient(timeout=args.timeout) as http_client,
    ):
        while True:
            if args.discover_metagraph and subtensor is not None:
                exclude_hotkey: Optional[str] = None
                if chain_wallet is not None:
                    try:
                        exclude_hotkey = chain_wallet.hotkey.ss58_address
                    except Exception:  # noqa: BLE001
                        exclude_hotkey = None
                targets = discover_miners_from_metagraph(
                    subtensor,
                    args.netuid,
                    exclude_hotkey=exclude_hotkey,
                )
                round_miner_urls = [t.url for t in targets]
                round_miner_uids: Optional[list[int]] = [t.uid for t in targets]
                round_miner_hotkeys: Optional[dict[str, str]] = {
                    t.url: t.hotkey for t in targets
                }
            else:
                round_miner_urls = args.miners
                round_miner_uids = None
                round_miner_hotkeys = None

            record = await run_validation_round(
                round_id=round_id,
                miner_urls=round_miner_urls,
                mercari_client=mercari_client,
                http_client=http_client,
                brand=args.brand,
                category=args.category,
                max_results=args.max_results,
                spot_check_sample_size=args.spot_check_k,
                scoring_config=scoring_config,
                offline_mode=offline_mode,
                wallet=signing_wallet,
                miner_hotkeys=round_miner_hotkeys,
                miner_uids=round_miner_uids,
                ema_state=ema_state,
                ema_alpha=args.ema_alpha,
            )
            append_jsonl_record(log_path, record)

            brands_used = [m["request_synapse"]["query_brand"] for m in record["miners"]]
            print(
                f"[round {round_id}] brands={brands_used} weights={record['weights']} "
                f"scores={[m['scoring_result']['score'] for m in record['miners']]}"
            )

            if args.onchain and round_miner_urls:
                uids = [m["uid"] for m in record["miners"]]
                receipt = submit_weights_onchain(
                    uids=uids,
                    weights=record["weights"],
                    netuid=args.netuid,
                    wallet=chain_wallet,
                    subtensor=subtensor,
                )
                print(
                    f"[round {round_id}] on-chain SetWeights netuid={args.netuid} "
                    f"receipt={receipt}"
                )

            round_id += 1
            if args.once:
                break
            await asyncio.sleep(args.interval)

    return log_path


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mekke Resale Intelligence Validator")
    parser.add_argument(
        "--miners",
        nargs="+",
        default=DEFAULT_MINERS,
        help="List of miner HTTP base URLs.",
    )
    parser.add_argument("--brand", default=None, help="Fixed brand to query (optional).")
    parser.add_argument("--category", default=None, help="Optional category filter.")
    parser.add_argument("--max-results", type=int, default=10, help="Max Task 1 listings.")
    parser.add_argument("--spot-check-k", type=int, default=3, help="Spot-check sample size.")
    parser.add_argument("--interval", type=float, default=10.0, help="Seconds between rounds.")
    parser.add_argument("--timeout", type=float, default=10.0, help="Miner HTTP timeout (s).")
    parser.add_argument("--once", action="store_true", help="Run a single validation round.")
    parser.add_argument("--log-dir", default="logs", help="Directory for validator JSONL logs.")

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

    chain_group = parser.add_mutually_exclusive_group()
    chain_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not submit on-chain weights (default).",
    )
    chain_group.add_argument(
        "--onchain",
        action="store_true",
        help="Submit weights on-chain via subtensor.set_weights.",
    )
    parser.add_argument(
        "--sign-requests",
        action="store_true",
        help="Sign HTTP /query requests with bittensor.http_auth using --wallet-name/--wallet-hotkey.",
    )
    parser.add_argument(
        "--discover-metagraph",
        action="store_true",
        help="Auto-discover active miners from the Bittensor metagraph.",
    )
    parser.add_argument(
        "--ema-alpha",
        type=float,
        default=0.3,
        help="EMA smoothing factor alpha in (0.0, 1.0].",
    )
    parser.add_argument("--netuid", type=int, default=1, help="Bittensor subnet netuid.")
    parser.add_argument("--wallet-name", default="validator", help="Bittensor wallet name.")
    parser.add_argument("--wallet-hotkey", default="default", help="Bittensor hotkey name.")
    parser.add_argument("--network", default="test", help="Bittensor network (test/local/finney).")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    log_path = asyncio.run(run_validator(args))
    print(f"Audit log written to {log_path}")


if __name__ == "__main__":
    main()
