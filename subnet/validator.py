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
import sys
import time
from typing import Any, Optional
from urllib.parse import urlsplit

import bittensor as bt
import httpx
from pydantic import BaseModel

from subnet.baseline import PublicBaseline, default_baseline
from subnet.cohort_store import (
    CohortStore,
    sign_challenge_snapshot,
    sign_outcome_snapshot,
)
from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MercariClient,
    SpotCheckResult,
    to_masked_sold_listing,
)
from subnet.protocol import (
    ForecastChallenge,
    ForecastCommitRequest,
    ForecastCommitResponse,
    ForecastItem,
    ForecastRevealRequest,
    ForecastRevealResponse,
    ItemOutcome,
    ListingStatus,
    MercariListing,
    ResaleIntelligenceSynapse,
    compute_commitment_hash,
    compute_outcome_snapshot_hash,
    compute_snapshot_hash,
)
from subnet.scoring import (
    ForecastScoringConfig,
    ForecastScoringResult,
    MinerForecastSubmission,
    ScoringConfig,
    ScoringResult,
    score_forecast_submissions,
    score_response,
)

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
    """Discover registered miners with valid served axon endpoints from Bittensor 11.3.11 metagraph."""
    if (
        inspect.iscoroutinefunction(bt.metagraph.fetch)
        and hasattr(subtensor, "_call")
        and hasattr(subtensor, "_client")
    ):
        metagraph = subtensor._call(bt.metagraph.fetch(subtensor._client, netuid))
    else:
        metagraph = bt.metagraph.fetch(subtensor, netuid)
        if inspect.isawaitable(metagraph) and hasattr(subtensor, "_call"):
            metagraph = subtensor._call(metagraph)
    if metagraph is None:
        return []

    targets: list[MinerTarget] = []
    for neuron in metagraph.neurons:
        # Subtensor `neuron.active` tracks validator `set_weights` `last_update`, not miner `ServeAxon`,
        # so registered miners become `active=False` >5,000 blocks after registration even while serving axons.
        hotkey = str(neuron.hotkey or "").strip()
        if not hotkey:
            continue
        if exclude_hotkey is not None and hotkey == exclude_hotkey:
            continue
        axon = (neuron.axon or "").strip()
        if not axon or axon in ("0.0.0.0:0", "0:0", "None") or axon.endswith(":0"):
            continue
        url = axon if axon.startswith(("http://", "https://")) else f"http://{axon}"
        targets.append(MinerTarget(uid=int(neuron.uid), hotkey=hotkey, url=url))
    return targets


def apply_local_miner_overrides(
    targets: list[MinerTarget],
    explicit_miners: list[str],
) -> list[MinerTarget]:
    """Override metagraph axon URLs by matching port while preserving on-chain uid and hotkey."""
    by_port: dict[int, str] = {}
    for raw_url in explicit_miners:
        parsed = urlsplit(raw_url.strip())
        if parsed.port is not None:
            by_port[parsed.port] = raw_url.strip().rstrip("/")
    if not by_port:
        return list(targets)
    return [
        MinerTarget(
            uid=target.uid,
            hotkey=target.hotkey,
            url=by_port.get(urlsplit(target.url).port, target.url),
        )
        for target in targets
    ]


def _build_onchain_weights_receipt(
    netuid: int,
    uids: list[int],
    weights: list[float],
    receipt: Any,
) -> dict[str, Any]:
    """Serialize an on-chain SetWeights extrinsic receipt for audit JSONL logs."""
    return {
        "netuid": int(netuid),
        "uids": list(uids),
        "weights": list(weights),
        "success": bool(getattr(receipt, "success", True)),
        "extrinsic_id": getattr(receipt, "extrinsic_id", None),
        "block_hash": getattr(receipt, "block_hash", None),
        "explorer_url": getattr(receipt, "explorer_url", None),
    }


def _submit_and_record_onchain_weights(
    record: dict[str, Any],
    netuid: int,
    round_miner_urls: list[str],
    round_label: str,
    wallet: Optional[Any],
    subtensor: Optional[Any],
) -> None:
    """Publish weights on-chain and embed the receipt directly in the round audit record."""
    if not round_miner_urls:
        raise RuntimeError(
            f"No registered miners with served axons discovered on netuid={netuid}; "
            "start a registered miner with --serve-axon first."
        )
    uids = [m["uid"] for m in record["miners"]]
    receipt = submit_weights_onchain(
        uids=uids,
        weights=record["weights"],
        netuid=netuid,
        wallet=wallet,
        subtensor=subtensor,
    )
    record["netuid"] = netuid
    record["onchain_set_weights"] = _build_onchain_weights_receipt(
        netuid=netuid,
        uids=uids,
        weights=record["weights"],
        receipt=receipt,
    )
    print(
        f"[{round_label}] on-chain SetWeights netuid={netuid} "
        f"extrinsic_id={record['onchain_set_weights']['extrinsic_id']} "
        f"receipt={receipt}"
    )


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
    receipt = active_subtensor.execute(intent, wallet=active_wallet)
    if getattr(receipt, "success", True) is False:
        if hasattr(receipt, "raise_for_failure"):
            receipt.raise_for_failure()
        raise RuntimeError(f"SetWeights failed on netuid={netuid}: {receipt}")
    return receipt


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


# ---------------------------------------------------------------------------
# V2 Prospective 72-Hour Forecast + Commit-Reveal Validator Orchestration
# ---------------------------------------------------------------------------


def _load_validator_baseline(baseline_path: Optional[str | Path] = None) -> PublicBaseline:
    """Load PublicBaseline from disk when available, else return cold-start priors."""
    target = Path(baseline_path) if baseline_path is not None else Path("data/public_baseline.json")
    if target.exists() and target.is_file():
        return PublicBaseline.load_json(target)
    return default_baseline()


def build_forecast_challenge(
    cohort_id: str,
    items: list[ForecastItem],
    created_at: int,
    data_origin: str,
    horizon_hours: float = 72.0,
    wallet: Optional[Any] = None,
) -> ForecastChallenge:
    """Create a snapshot-hashed (and optionally validator-signed) ForecastChallenge."""
    challenge = ForecastChallenge(
        cohort_id=cohort_id,
        created_at=created_at,
        horizon_hours=horizon_hours,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin=data_origin,
    )
    if wallet is not None:
        challenge = sign_challenge_snapshot(challenge, wallet)
    return challenge


def compute_baseline_estimates(
    challenge: ForecastChallenge,
    baseline: PublicBaseline,
) -> dict[str, tuple[float, int]]:
    """Compute PublicBaseline (sale_prob_72h, expected_price_jpy) for every challenge item."""
    estimates: dict[str, tuple[float, int]] = {}
    for item in challenge.items:
        est = baseline.predict_item(
            item.brand,
            item.category,
            listed_price_jpy=item.listed_price_jpy,
        )
        estimates[item.item_id] = (est.sale_prob_72h, est.expected_price_jpy)
    return estimates


async def _post_miner_v2(
    http_client: httpx.AsyncClient,
    miner_url: str,
    path: str,
    payload: BaseModel,
    response_model: type[BaseModel],
    wallet: Optional[Any] = None,
    receiver_ss58: Optional[str] = None,
) -> tuple[Optional[Any], Optional[str], float]:
    """POST a Pydantic V2 payload to a miner endpoint with optional bt.http_auth signing."""
    endpoint = f"{miner_url.rstrip('/')}{path}"
    start = time.perf_counter()
    try:
        if wallet is not None:
            body_bytes = payload.model_dump_json().encode("utf-8")
            headers = bt.http_auth.sign(
                wallet,
                method="POST",
                path=path,
                body=body_bytes,
                receiver_ss58=receiver_ss58,
            )
            headers["Content-Type"] = "application/json"
            resp = await http_client.post(endpoint, content=body_bytes, headers=headers)
        else:
            resp = await http_client.post(endpoint, json=payload.model_dump(mode="json"))
        resp.raise_for_status()
        parsed = response_model.model_validate(resp.json())
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return parsed, None, latency_ms
    except Exception as exc:  # noqa: BLE001
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return None, str(exc), latency_ms


def _select_miner_targets(
    cohort_id: str,
    miner_urls: list[str],
    miner_uids: list[int],
    sample_miners_k: int,
) -> tuple[list[str], list[int]]:
    """Deterministically sample k miner targets when 0 < k < len(targets), else keep all."""
    if sample_miners_k <= 0 or sample_miners_k >= len(miner_urls):
        return list(miner_urls), list(miner_uids)
    chosen = sorted(
        random.Random(f"{cohort_id}:sample").sample(
            range(len(miner_urls)), sample_miners_k
        )
    )
    return [miner_urls[i] for i in chosen], [miner_uids[i] for i in chosen]


async def _collect_commitments(
    challenge: ForecastChallenge,
    miner_urls: list[str],
    miner_uids: list[int],
    http_client: httpx.AsyncClient,
    cohort_store: CohortStore,
    wallet: Optional[Any] = None,
    miner_hotkeys: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """Dispatch ForecastChallenge in randomized per-cohort order and stamp receipt times."""
    indexed_targets = list(enumerate(zip(miner_uids, miner_urls)))
    poll_order = list(indexed_targets)
    random.Random(challenge.cohort_id).shuffle(poll_order)

    last_committed_ms = 0

    async def _poll_one(
        orig_idx: int,
        uid: int,
        miner_url: str,
    ) -> tuple[int, int, str, Optional[str], Optional[ForecastCommitResponse], Optional[str], float, int]:
        nonlocal last_committed_ms
        expected_hotkey = (miner_hotkeys or {}).get(miner_url)
        commit_req = ForecastCommitRequest(
            challenge=challenge,
            miner_hotkey=expected_hotkey,
        )
        parsed, err, latency_ms = await _post_miner_v2(
            http_client=http_client,
            miner_url=miner_url,
            path="/commit",
            payload=commit_req,
            response_model=ForecastCommitResponse,
            wallet=wallet,
            receiver_ss58=expected_hotkey,
        )
        committed_ms = max(last_committed_ms + 1, int(time.time_ns() // 1_000_000))
        last_committed_ms = committed_ms
        return orig_idx, uid, miner_url, expected_hotkey, parsed, err, latency_ms, committed_ms

    polled = await asyncio.gather(
        *[_poll_one(orig_idx, uid, url) for orig_idx, (uid, url) in poll_order]
    )

    records_by_idx: dict[int, dict[str, Any]] = {}
    used_hotkeys: set[str] = set()
    for orig_idx, uid, miner_url, expected_hotkey, parsed, err, latency_ms, committed_ms in sorted(
        polled, key=lambda item: item[7]
    ):
        if parsed is not None and parsed.cohort_id == challenge.cohort_id:
            resp_hk = parsed.miner_hotkey.strip() if parsed.miner_hotkey else ""
            resolved_hk = expected_hotkey or (
                resp_hk
                if resp_hk and resp_hk not in used_hotkeys
                else f"miner-{uid}-{miner_url}"
            )
            used_hotkeys.add(resolved_hk)
            commitment_hash: Optional[str] = parsed.commitment_hash
            cohort_store.save_commitment(
                cohort_id=challenge.cohort_id,
                miner_hotkey=resolved_hk,
                commitment_hash=commitment_hash,
                committed_at=committed_ms,
            )
            records_by_idx[orig_idx] = {
                "uid": uid,
                "miner_url": miner_url,
                "miner_hotkey": resolved_hk,
                "commitment_hash": commitment_hash,
                "committed_at": committed_ms,
                "commit_error": None,
                "commit_latency_ms": latency_ms,
            }
        else:
            fallback_hk = expected_hotkey or f"miner-{uid}-{miner_url}"
            used_hotkeys.add(fallback_hk)
            records_by_idx[orig_idx] = {
                "uid": uid,
                "miner_url": miner_url,
                "miner_hotkey": fallback_hk,
                "commitment_hash": None,
                "committed_at": None,
                "commit_error": err or "cohort_id_mismatch",
                "commit_latency_ms": latency_ms,
            }

    return [records_by_idx[i] for i in range(len(indexed_targets))]


async def _collect_reveals(
    challenge: ForecastChallenge,
    commit_records: list[dict[str, Any]],
    http_client: httpx.AsyncClient,
    cohort_store: CohortStore,
    wallet: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Request Phase 2 reveals from committed miners and persist to CohortStore."""
    reveal_records: list[dict[str, Any]] = []

    for rec in commit_records:
        if not rec["commitment_hash"]:
            reveal_records.append(
                {
                    **rec,
                    "salt": None,
                    "forecasts": [],
                    "reveal_error": rec["commit_error"] or "missing_commit",
                    "reveal_latency_ms": 0.0,
                }
            )
            continue

        reveal_req = ForecastRevealRequest(
            cohort_id=challenge.cohort_id,
            commitment_hash=rec["commitment_hash"],
            snapshot_hash=challenge.snapshot_hash,
        )
        parsed, err, latency_ms = await _post_miner_v2(
            http_client=http_client,
            miner_url=rec["miner_url"],
            path="/reveal",
            payload=reveal_req,
            response_model=ForecastRevealResponse,
            wallet=wallet,
            receiver_ss58=rec["miner_hotkey"],
        )
        if parsed is not None and parsed.cohort_id == challenge.cohort_id:
            revealed_at = int(time.time())
            cohort_store.save_reveal(
                cohort_id=challenge.cohort_id,
                miner_hotkey=rec["miner_hotkey"],
                revealed_at=revealed_at,
                reveal_json=parsed.model_dump_json(),
            )
            reveal_records.append(
                {
                    **rec,
                    "salt": parsed.salt,
                    "forecasts": parsed.forecasts,
                    "reveal_error": None,
                    "reveal_latency_ms": latency_ms,
                }
            )
        else:
            reveal_records.append(
                {
                    **rec,
                    "salt": None,
                    "forecasts": [],
                    "reveal_error": err or "cohort_id_mismatch",
                    "reveal_latency_ms": latency_ms,
                }
            )

    return reveal_records


async def _fetch_prospective_items(
    mercari_client: MercariClient,
    cohort_size: int,
    snapshot_ts: int,
    brand: Optional[str] = None,
) -> list[ForecastItem]:
    """Fetch live ON_SALE Mercari listings to open a T0 prospective cohort."""
    brands = [brand] if brand else list(DEFAULT_BRANDS)
    items: list[ForecastItem] = []
    seen_ids: set[str] = set()
    search_params = inspect.signature(mercari_client.search).parameters

    for b in brands:
        if len(items) >= cohort_size:
            break
        if "status" in search_params:
            listings = await mercari_client.search(
                brand=b,
                limit=max(5, cohort_size),
                status=ListingStatus.ON_SALE,
            )
        else:
            listings = await mercari_client.search(brand=b, limit=max(5, cohort_size))
        for listing in listings:
            if listing.status != ListingStatus.ON_SALE or listing.item_id in seen_ids:
                continue
            seen_ids.add(listing.item_id)
            items.append(
                ForecastItem(
                    item_id=listing.item_id,
                    url=listing.url,
                    title=listing.title,
                    brand=listing.brand,
                    category=listing.category,
                    condition=listing.condition,
                    size=listing.size,
                    listed_price_jpy=listing.price_jpy,
                    snapshot_timestamp=snapshot_ts,
                )
            )
            if len(items) >= cohort_size:
                break
    return items


async def _resolve_prospective_outcomes(
    items: list[ForecastItem],
    mercari_client: MercariClient,
    resolved_at: int,
) -> dict[str, ItemOutcome]:
    """Resolve matured cohort outcomes via live Mercari spot-checks."""
    outcomes: dict[str, ItemOutcome] = {}
    for item in items:
        check = await mercari_client.spot_check_url(item.url)
        if check.check_error:
            outcomes[item.item_id] = ItemOutcome(
                item_id=item.item_id,
                sold_within_horizon=False,
                clearing_price_jpy=item.listed_price_jpy,
                resolved_at=resolved_at,
                resolution_error=True,
            )
            continue

        sold = (not check.exists) or (check.status == ListingStatus.SOLD)
        price = (
            check.price_jpy
            if (check.price_jpy is not None and check.price_jpy > 0)
            else item.listed_price_jpy
        )
        outcomes[item.item_id] = ItemOutcome(
            item_id=item.item_id,
            sold_within_horizon=sold,
            clearing_price_jpy=price,
            resolved_at=resolved_at,
            resolution_error=False,
        )
    return outcomes


def _score_forecast_cohort(
    round_id: int,
    seed: int,
    challenge: ForecastChallenge,
    outcomes_map: dict[str, ItemOutcome],
    baseline_estimates: dict[str, tuple[float, int]],
    miner_records: list[dict[str, Any]],
    scoring_config: ForecastScoringConfig,
    ema_state: Optional[dict[str, float]] = None,
    ema_alpha: float = 0.3,
    wallet: Optional[Any] = None,
) -> dict[str, Any]:
    """Score V2 commit-reveal submissions, update hotkey EMA, and build forecast_v2 JSONL."""
    submissions: list[MinerForecastSubmission] = []
    for rec in miner_records:
        submissions.append(
            MinerForecastSubmission(
                miner_hotkey=rec["miner_hotkey"],
                commitment_hash=rec["commitment_hash"],
                committed_at=rec["committed_at"],
                salt=rec["salt"],
                forecasts=rec["forecasts"],
            )
        )

    results_map: dict[str, ForecastScoringResult] = score_forecast_submissions(
        challenge=challenge,
        submissions=submissions,
        outcomes=outcomes_map,
        baseline_estimates=baseline_estimates,
        config=scoring_config,
        pricing_mode=challenge.pricing_mode,
    )

    miner_hotkeys_list = [sub.miner_hotkey for sub in submissions]
    resolved_uids = [int(rec["uid"]) for rec in miner_records]
    raw_scores = [results_map[hk].score for hk in miner_hotkeys_list]

    ema_scores_before: Optional[dict[str, float]] = None
    ema_scores_after: Optional[dict[str, float]] = None
    if ema_state is not None:
        ema_scores_before = {k: float(v) for k, v in ema_state.items()}
        round_scores = {hk: score for hk, score in zip(miner_hotkeys_list, raw_scores)}
        update_ema_scores(ema_state, round_scores, alpha=ema_alpha)
        ema_scores_after = {hk: ema_state[hk] for hk in miner_hotkeys_list}
        weights = normalize_weights([ema_state[hk] for hk in miner_hotkeys_list])
    else:
        weights = normalize_weights(raw_scores)

    miner_entries: list[dict[str, Any]] = []
    for rec, sub, weight in zip(miner_records, submissions, weights):
        hk = sub.miner_hotkey
        res = results_map[hk]
        commit_verified = bool(
            sub.commitment_hash
            and sub.salt
            and sub.forecasts
            and compute_commitment_hash(challenge.cohort_id, hk, sub.salt, sub.forecasts)
            == sub.commitment_hash
        )
        entry: dict[str, Any] = {
            "uid": int(rec["uid"]),
            "miner_url": rec["miner_url"],
            "miner_hotkey": hk,
            "commitment_verified": commit_verified,
            "commit_error": rec.get("commit_error"),
            "reveal_error": rec.get("reveal_error"),
            "commit_latency_ms": rec.get("commit_latency_ms", 0.0),
            "reveal_latency_ms": rec.get("reveal_latency_ms", 0.0),
            "submission": sub.model_dump(mode="json"),
            "scoring_result": res.model_dump(mode="json"),
            "weight": weight,
        }
        if ema_state is not None:
            entry["ema_score"] = ema_state[hk]
        miner_entries.append(entry)

    ordered_outcomes = [outcomes_map[item_id] for item_id in sorted(outcomes_map)]
    if wallet is not None:
        outcome_snapshot_hash, outcome_validator_hotkey, outcome_validator_signature = (
            sign_outcome_snapshot(challenge.cohort_id, ordered_outcomes, wallet)
        )
    else:
        outcome_snapshot_hash = compute_outcome_snapshot_hash(ordered_outcomes)
        outcome_validator_hotkey = None
        outcome_validator_signature = None

    record: dict[str, Any] = {
        "schema_version": "forecast_v2",
        "round_id": round_id,
        "round_seed": seed,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data_origin": challenge.data_origin,
        "pricing_mode": challenge.pricing_mode.value,
        "challenge": challenge.model_dump(mode="json"),
        "baseline_estimates": {
            item_id: {
                "sale_prob_72h": float(prob),
                "expected_price_jpy": int(price),
            }
            for item_id, (prob, price) in baseline_estimates.items()
        },
        "outcomes": {
            item_id: outcome.model_dump(mode="json")
            for item_id, outcome in outcomes_map.items()
        },
        "outcome_snapshot_hash": outcome_snapshot_hash,
        "outcome_validator_hotkey": outcome_validator_hotkey,
        "outcome_validator_signature": outcome_validator_signature,
        "scoring_config": scoring_config.model_dump(mode="json"),
        "miners": miner_entries,
        "submissions": [sub.model_dump(mode="json") for sub in submissions],
        "scoring_results": {
            hk: results_map[hk].model_dump(mode="json") for hk in miner_hotkeys_list
        },
        "miner_hotkeys": miner_hotkeys_list,
        "miner_uids": resolved_uids,
        "weights": weights,
    }
    if ema_state is not None:
        record["ema_alpha"] = ema_alpha
        record["ema_scores_before"] = ema_scores_before
        record["ema_scores_after"] = ema_scores_after
    return record


async def run_forecast_round(
    round_id: int,
    miner_urls: list[str],
    http_client: httpx.AsyncClient,
    cohort_store: Optional[CohortStore] = None,
    baseline: Optional[PublicBaseline] = None,
    mercari_client: Optional[MercariClient] = None,
    cohort_size: int = 48,
    backtest_cohort: bool = True,
    scoring_config: Optional[ForecastScoringConfig] = None,
    offline_mode: bool = True,
    round_seed: Optional[int] = None,
    wallet: Optional[Any] = None,
    miner_hotkeys: Optional[dict[str, str]] = None,
    miner_uids: Optional[list[int]] = None,
    ema_state: Optional[dict[str, float]] = None,
    ema_alpha: float = 0.3,
    brand: Optional[str] = None,
    now_ts: Optional[int] = None,
    horizon_hours: float = 72.0,
    sample_miners_k: int = 0,
) -> dict[str, Any]:
    """Execute one V2 72-hour Commit-Reveal + Beat-the-Baseline validation round."""
    if miner_uids is not None and len(miner_uids) != len(miner_urls):
        raise ValueError("miner_uids length must match miner_urls length")

    cfg = scoring_config or ForecastScoringConfig.production_v2()
    active_store = cohort_store if cohort_store is not None else CohortStore()
    active_baseline = baseline if baseline is not None else _load_validator_baseline()
    seed = int(time.time_ns()) if round_seed is None else int(round_seed)
    resolved_uids = list(miner_uids) if miner_uids is not None else list(range(len(miner_urls)))
    current_ts = now_ts if now_ts is not None else (MOCK_ANCHOR_TIMESTAMP if offline_mode else int(time.time()))

    if backtest_cohort:
        cohort_id = f"backtest-{round_id}-{seed}"
        sample_kwargs: dict[str, Any] = {
            "cohort_id": cohort_id,
            "size": cohort_size,
            "seed": seed,
        }
        if "horizon_hours" in inspect.signature(active_store.sample_resolved_backtest_cohort).parameters:
            sample_kwargs["horizon_hours"] = horizon_hours
        raw_items, raw_outcomes, data_origin = active_store.sample_resolved_backtest_cohort(
            **sample_kwargs
        )
        items = [ForecastItem.model_validate(item) for item in raw_items]
        outcomes_map = {
            item_id: ItemOutcome.model_validate(outcome)
            for outcome in raw_outcomes
            for item_id in [str(outcome["item_id"])]
        }
        challenge = build_forecast_challenge(
            cohort_id=cohort_id,
            items=items,
            created_at=current_ts,
            horizon_hours=horizon_hours,
            data_origin=data_origin,
            wallet=wallet,
        )
        active_store.save_cohort(
            cohort_id=challenge.cohort_id,
            created_at=challenge.created_at,
            horizon_hours=challenge.horizon_hours,
            snapshot_hash=challenge.snapshot_hash,
            validator_hotkey=challenge.validator_hotkey,
            validator_signature=challenge.validator_signature,
            data_origin=challenge.data_origin,
            payload_json=challenge.model_dump_json(),
            outcomes_json=json.dumps({k: v.model_dump(mode="json") for k, v in outcomes_map.items()}),
            resolved_at=current_ts,
        )
        baseline_estimates = compute_baseline_estimates(challenge, active_baseline)
        round_urls, round_uids = _select_miner_targets(
            cohort_id, miner_urls, resolved_uids, sample_miners_k
        )
        commit_records = await _collect_commitments(
            challenge=challenge,
            miner_urls=round_urls,
            miner_uids=round_uids,
            http_client=http_client,
            cohort_store=active_store,
            wallet=wallet,
            miner_hotkeys=miner_hotkeys,
        )
        reveal_records = await _collect_reveals(
            challenge=challenge,
            commit_records=commit_records,
            http_client=http_client,
            cohort_store=active_store,
            wallet=wallet,
        )
        return _score_forecast_cohort(
            round_id=round_id,
            seed=seed,
            challenge=challenge,
            outcomes_map=outcomes_map,
            baseline_estimates=baseline_estimates,
            miner_records=reveal_records,
            scoring_config=cfg,
            ema_state=ema_state,
            ema_alpha=ema_alpha,
            wallet=wallet,
        )

    # Prospective live mode: open a T0 cohort if mercari_client is provided, then resolve matured cohorts.
    if mercari_client is None:
        raise ValueError("mercari_client is required for prospective live forecast rounds")

    opened_cohort_id: Optional[str] = None
    committed_count = 0
    prospective_items = await _fetch_prospective_items(
        mercari_client=mercari_client,
        cohort_size=cohort_size,
        snapshot_ts=current_ts,
        brand=brand,
    )
    if prospective_items:
        opened_cohort_id = f"prospective-{round_id}-{current_ts}-{seed}"
        prospective_challenge = build_forecast_challenge(
            cohort_id=opened_cohort_id,
            items=prospective_items,
            created_at=current_ts,
            horizon_hours=horizon_hours,
            data_origin="prospective_live",
            wallet=wallet,
        )
        active_store.save_cohort(
            cohort_id=prospective_challenge.cohort_id,
            created_at=prospective_challenge.created_at,
            horizon_hours=prospective_challenge.horizon_hours,
            snapshot_hash=prospective_challenge.snapshot_hash,
            validator_hotkey=prospective_challenge.validator_hotkey,
            validator_signature=prospective_challenge.validator_signature,
            data_origin=prospective_challenge.data_origin,
            payload_json=prospective_challenge.model_dump_json(),
        )
        round_urls, round_uids = _select_miner_targets(
            opened_cohort_id, miner_urls, resolved_uids, sample_miners_k
        )
        commits = await _collect_commitments(
            challenge=prospective_challenge,
            miner_urls=round_urls,
            miner_uids=round_uids,
            http_client=http_client,
            cohort_store=active_store,
            wallet=wallet,
            miner_hotkeys=miner_hotkeys,
        )
        committed_count = sum(1 for c in commits if c["commitment_hash"])

    unresolved = active_store.list_unresolved_cohorts()
    for row in unresolved:
        horizon_secs = int(float(row["horizon_hours"]) * 3600)
        if current_ts - int(row["created_at"]) < horizon_secs:
            continue

        matured_challenge = ForecastChallenge.model_validate_json(row["payload_json"])
        outcomes_map = await _resolve_prospective_outcomes(
            items=matured_challenge.items,
            mercari_client=mercari_client,
            resolved_at=current_ts,
        )
        active_store.save_outcomes(
            cohort_id=matured_challenge.cohort_id,
            outcomes_json=json.dumps({k: v.model_dump(mode="json") for k, v in outcomes_map.items()}),
            resolved_at=current_ts,
        )
        stored_commits = active_store.list_commitments(matured_challenge.cohort_id)
        commit_by_hk = {c["miner_hotkey"]: c for c in stored_commits}

        matured_commit_records: list[dict[str, Any]] = []
        for uid, miner_url in zip(resolved_uids, miner_urls):
            hk = (miner_hotkeys or {}).get(miner_url) or f"miner-{uid}-{miner_url}"
            if hk not in commit_by_hk:
                # Match by miner_hotkey fallback stored during commit if no explicit map was provided
                for stored_hk in commit_by_hk:
                    if stored_hk.startswith(f"miner-{uid}-") or stored_hk.endswith(f"-{miner_url.rsplit(':', 1)[-1]}"):
                        hk = stored_hk
                        break
            stored = commit_by_hk.get(hk)
            matured_commit_records.append(
                {
                    "uid": uid,
                    "miner_url": miner_url,
                    "miner_hotkey": hk,
                    "commitment_hash": stored["commitment_hash"] if stored else None,
                    "committed_at": stored["committed_at"] if stored else None,
                    "commit_error": None if stored else "missing_commit",
                    "commit_latency_ms": 0.0,
                }
            )

        reveal_records = await _collect_reveals(
            challenge=matured_challenge,
            commit_records=matured_commit_records,
            http_client=http_client,
            cohort_store=active_store,
            wallet=wallet,
        )
        baseline_estimates = compute_baseline_estimates(matured_challenge, active_baseline)
        record = _score_forecast_cohort(
            round_id=round_id,
            seed=seed,
            challenge=matured_challenge,
            outcomes_map=outcomes_map,
            baseline_estimates=baseline_estimates,
            miner_records=reveal_records,
            scoring_config=cfg,
            ema_state=ema_state,
            ema_alpha=ema_alpha,
            wallet=wallet,
        )
        if opened_cohort_id:
            record["opened_cohort_id"] = opened_cohort_id
        return record

    return {
        "schema_version": "forecast_v2_pending",
        "round_id": round_id,
        "cohort_id": opened_cohort_id,
        "data_origin": "prospective_live",
        "committed_miners": committed_count,
        "pending_cohorts": len(unresolved),
    }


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
    v2_scoring_config = ForecastScoringConfig.production_v2()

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
    is_v2 = bool(getattr(args, "v2", False))
    cohort_store = CohortStore(db_path=args.db_path) if is_v2 else None
    validator_baseline = _load_validator_baseline(args.baseline_path) if is_v2 else None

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
                if getattr(args, "explicit_miners", False) and args.miners:
                    targets = apply_local_miner_overrides(targets, args.miners)
                round_miner_urls = [t.url for t in targets]
                round_miner_uids: Optional[list[int]] = [t.uid for t in targets]
                round_miner_hotkeys: Optional[dict[str, str]] = {
                    t.url: t.hotkey for t in targets
                }
            else:
                round_miner_urls = args.miners
                round_miner_uids = None
                round_miner_hotkeys = None

            if is_v2:
                record = await run_forecast_round(
                    round_id=round_id,
                    miner_urls=round_miner_urls,
                    http_client=http_client,
                    cohort_store=cohort_store,
                    baseline=validator_baseline,
                    mercari_client=mercari_client,
                    cohort_size=args.cohort_size,
                    backtest_cohort=args.backtest_cohort,
                    scoring_config=v2_scoring_config,
                    offline_mode=offline_mode,
                    round_seed=(
                        (args.round_seed + round_id)
                        if getattr(args, "round_seed", None) is not None
                        else None
                    ),
                    wallet=signing_wallet,
                    miner_hotkeys=round_miner_hotkeys,
                    miner_uids=round_miner_uids,
                    ema_state=ema_state,
                    ema_alpha=args.ema_alpha,
                    brand=args.brand,
                    horizon_hours=getattr(args, "horizon_hours", 72.0),
                    sample_miners_k=getattr(args, "sample_miners_k", 0),
                )
                if args.onchain and record.get("data_origin") == "synthetic_simulation":
                    raise ValueError(
                        "Refusing to submit --onchain weights from synthetic_simulation data."
                    )
                if record.get("schema_version") == "forecast_v2":
                    print(
                        f"[v2 round {round_id}] cohort={record['challenge']['cohort_id']} "
                        f"origin={record['data_origin']} weights={record['weights']} "
                        f"scores={[m['scoring_result']['score'] for m in record['miners']]}"
                    )
                    if args.onchain:
                        _submit_and_record_onchain_weights(
                            record=record,
                            netuid=args.netuid,
                            round_miner_urls=round_miner_urls,
                            round_label=f"v2 round {round_id}",
                            wallet=chain_wallet,
                            subtensor=subtensor,
                        )
                    append_jsonl_record(log_path, record)
                else:
                    print(
                        f"[v2 round {round_id}] prospective cohort={record.get('cohort_id')} "
                        f"committed={record.get('committed_miners')} "
                        f"pending_cohorts={record.get('pending_cohorts')}"
                    )
            else:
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
                    round_seed=(
                        (args.round_seed + round_id)
                        if getattr(args, "round_seed", None) is not None
                        else None
                    ),
                    wallet=signing_wallet,
                    miner_hotkeys=round_miner_hotkeys,
                    miner_uids=round_miner_uids,
                    ema_state=ema_state,
                    ema_alpha=args.ema_alpha,
                )

                brands_used = [m["request_synapse"]["query_brand"] for m in record["miners"]]
                print(
                    f"[round {round_id}] brands={brands_used} weights={record['weights']} "
                    f"scores={[m['scoring_result']['score'] for m in record['miners']]}"
                )

                if args.onchain:
                    _submit_and_record_onchain_weights(
                        record=record,
                        netuid=args.netuid,
                        round_miner_urls=round_miner_urls,
                        round_label=f"round {round_id}",
                        wallet=chain_wallet,
                        subtensor=subtensor,
                    )
                append_jsonl_record(log_path, record)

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
    parser.add_argument(
        "--v2",
        "--forecast-v2",
        dest="v2",
        action="store_true",
        help="Run V2 72-hour Forecast + Commit-Reveal + Beat-the-Baseline validation loop.",
    )
    parser.add_argument(
        "--backtest-cohort",
        action="store_true",
        help="Sample resolved cohorts from CohortStore for immediate V2 scoring.",
    )
    parser.add_argument(
        "--cohort-size",
        type=int,
        default=48,
        help="Number of items per V2 forecast cohort (default: 48).",
    )
    parser.add_argument(
        "--round-seed",
        type=int,
        default=None,
        help="Optional deterministic seed for V2 forecast cohort sampling.",
    )
    parser.add_argument(
        "--horizon-hours",
        type=float,
        default=72.0,
        help="Forecast horizon in hours for V2 cohorts (default: 72.0).",
    )
    parser.add_argument(
        "--sample-miners-k",
        type=int,
        default=0,
        help="Optional number of miners sampled per V2 round (0 queries all).",
    )
    parser.add_argument(
        "--db-path",
        default="data/cohorts.db",
        help="SQLite CohortStore database path (default: data/cohorts.db).",
    )
    parser.add_argument(
        "--baseline-path",
        default="data/public_baseline.json",
        help="PublicBaseline JSON path (default: data/public_baseline.json).",
    )
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    parsed = parser.parse_args(argv)
    parsed.explicit_miners = any(a == "--miners" or a.startswith("--miners=") for a in raw_argv)
    return parsed


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    log_path = asyncio.run(run_validator(args))
    print(f"Audit log written to {log_path}")


if __name__ == "__main__":
    main()
