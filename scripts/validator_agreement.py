#!/usr/bin/env python3
"""Evaluate inter-validator scoring agreement (Spearman rho) over a shared V2 cohort."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import math
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Optional, Sequence

import httpx

import subnet.miner as miner_module
from subnet.baseline import PublicBaseline, default_baseline
from subnet.cohort_store import CohortStore
from subnet.miner import MinerMode, create_app
from subnet.rescore import audit_record
from subnet.scoring import ForecastScoringConfig
from subnet.validator import run_forecast_round

DEFAULT_AGREEMENT_MODES: tuple[MinerMode, ...] = (
    MinerMode.HONEST,
    MinerMode.TABULAR,
    MinerMode.BASELINE,
    MinerMode.JITTER_COPYCAT,
    MinerMode.LIAR,
)
DEFAULT_AGREEMENT_URLS: tuple[str, ...] = tuple(
    f"http://127.0.0.1:{8001 + idx}" for idx in range(len(DEFAULT_AGREEMENT_MODES))
)


def _average_ranks(values: Sequence[float]) -> list[float]:
    """Compute 1-based tie-aware average ranks in pure Python."""
    n = len(values)
    indexed = sorted(enumerate(values), key=lambda pair: float(pair[1]))
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        val_i = float(indexed[i][1])
        while j < n and float(indexed[j][1]) == val_i:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_rank
        i = j
    return ranks


def compute_spearman_rho(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Compute Spearman rank correlation with exact tie-aware average ranks."""
    if len(xs) != len(ys):
        raise ValueError(f"Length mismatch: len(xs)={len(xs)} != len(ys)={len(ys)}")
    n = len(xs)
    if n < 2:
        raise ValueError(f"At least 2 observations are required, got {n}")

    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mean_x = sum(rx) / n
    mean_y = sum(ry) / n
    dx = [a - mean_x for a in rx]
    dy = [b - mean_y for b in ry]
    sum_xx = sum(a * a for a in dx)
    sum_yy = sum(b * b for b in dy)
    if sum_xx == 0.0 and sum_yy == 0.0:
        return 1.0
    if sum_xx == 0.0 or sum_yy == 0.0:
        return 0.0
    rho = sum(a * b for a, b in zip(dx, dy)) / math.sqrt(sum_xx * sum_yy)
    return max(-1.0, min(1.0, rho))


class _MultiAppASGITransport(httpx.AsyncBaseTransport):
    """Route httpx requests by scheme+authority to in-process ASGI transports."""

    def __init__(self, routes: dict[str, httpx.ASGITransport]) -> None:
        self._routes = {url.rstrip("/"): transport for url, transport in routes.items()}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        base = f"{request.url.scheme}://{request.url.netloc.decode('ascii')}".rstrip("/")
        transport = self._routes.get(base)
        if transport is None:
            raise httpx.ConnectError(f"No in-process miner registered for {base}")
        return await transport.handle_async_request(request)


_REAL_ASYNC_CLIENT = httpx.AsyncClient


class _InProcessMinerHttpxProxy:
    """Route copycat /predict probes inside subnet.miner to in-process ASGI apps."""

    def __init__(self, routes: dict[str, httpx.ASGITransport]) -> None:
        self._routes = routes

    def AsyncClient(self, *args: object, **kwargs: object) -> httpx.AsyncClient:  # noqa: N802
        return _REAL_ASYNC_CLIENT(transport=_MultiAppASGITransport(self._routes))

    def __getattr__(self, name: str) -> object:
        return getattr(httpx, name)


def _load_baseline(baseline_path: Path) -> PublicBaseline:
    if baseline_path.exists() and baseline_path.is_file():
        return PublicBaseline.load_json(baseline_path)
    return default_baseline()


def _make_isolated_store(db_path: Path, tmp_dir: Path, label: str) -> CohortStore:
    if db_path.exists() and db_path.is_file():
        dst = tmp_dir / f"{label}.db"
        shutil.copy2(db_path, dst)
        return CohortStore(db_path=dst)
    return CohortStore(db_path=":memory:")


async def evaluate_validator_agreement(
    miner_urls: Optional[Sequence[str]] = None,
    cohort_size: int = 200,
    round_seed: int = 42,
    horizon_hours: float = 72.0,
    db_path: Path = Path("data/cohorts.db"),
    baseline_path: Path = Path("data/public_baseline.json"),
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run two independent validators over the same cohort and return score vectors + rho."""
    cfg = ForecastScoringConfig.production_v2()
    use_in_process = not miner_urls

    with tempfile.TemporaryDirectory(prefix="mekke_agree_") as tmp_name:
        tmp_dir = Path(tmp_name)
        store_a = _make_isolated_store(db_path, tmp_dir, "validator_a")
        store_b = _make_isolated_store(db_path, tmp_dir, "validator_b")
        baseline_a = _load_baseline(baseline_path)
        baseline_b = _load_baseline(baseline_path)

        try:
            if use_in_process:
                target_urls = list(DEFAULT_AGREEMENT_URLS)
                apps = {
                    url: create_app(
                        mode=mode,
                        offline_mode=True,
                        baseline_path=baseline_path if baseline_path.exists() else None,
                        baseline=None if baseline_path.exists() else baseline_a,
                        port=8001 + idx,
                        copy_from_url=(
                            target_urls[0] if mode == MinerMode.JITTER_COPYCAT else None
                        ),
                        db_path=db_path if db_path.exists() else None,
                    )
                    for idx, (url, mode) in enumerate(zip(target_urls, DEFAULT_AGREEMENT_MODES))
                }
                routes = {url: httpx.ASGITransport(app=app) for url, app in apps.items()}
                orig_httpx = miner_module.httpx
                miner_module.httpx = _InProcessMinerHttpxProxy(routes)  # type: ignore[assignment]
                try:
                    async with AsyncExitStack() as stack:
                        for app in apps.values():
                            await stack.enter_async_context(app.router.lifespan_context(app))
                        async with (
                            httpx.AsyncClient(
                                transport=_MultiAppASGITransport(routes),
                                timeout=timeout,
                            ) as client_a,
                            httpx.AsyncClient(
                                transport=_MultiAppASGITransport(routes),
                                timeout=timeout,
                            ) as client_b,
                        ):
                            record_a = await run_forecast_round(
                                round_id=0,
                                miner_urls=target_urls,
                                http_client=client_a,
                                cohort_store=store_a,
                                baseline=baseline_a,
                                cohort_size=cohort_size,
                                backtest_cohort=True,
                                scoring_config=cfg,
                                offline_mode=True,
                                round_seed=round_seed,
                                horizon_hours=horizon_hours,
                            )
                            record_b = await run_forecast_round(
                                round_id=0,
                                miner_urls=target_urls,
                                http_client=client_b,
                                cohort_store=store_b,
                                baseline=baseline_b,
                                cohort_size=cohort_size,
                                backtest_cohort=True,
                                scoring_config=cfg,
                                offline_mode=True,
                                round_seed=round_seed,
                                horizon_hours=horizon_hours,
                            )
                finally:
                    miner_module.httpx = orig_httpx
            else:
                target_urls = list(miner_urls or [])
                async with (
                    httpx.AsyncClient(timeout=timeout) as client_a,
                    httpx.AsyncClient(timeout=timeout) as client_b,
                ):
                    record_a = await run_forecast_round(
                        round_id=0,
                        miner_urls=target_urls,
                        http_client=client_a,
                        cohort_store=store_a,
                        baseline=baseline_a,
                        cohort_size=cohort_size,
                        backtest_cohort=True,
                        scoring_config=cfg,
                        offline_mode=True,
                        round_seed=round_seed,
                        horizon_hours=horizon_hours,
                    )
                    record_b = await run_forecast_round(
                        round_id=0,
                        miner_urls=target_urls,
                        http_client=client_b,
                        cohort_store=store_b,
                        baseline=baseline_b,
                        cohort_size=cohort_size,
                        backtest_cohort=True,
                        scoring_config=cfg,
                        offline_mode=True,
                        round_seed=round_seed,
                        horizon_hours=horizon_hours,
                    )
        finally:
            store_a.close()
            store_b.close()

    scores_a = [float(m["scoring_result"]["score"]) for m in record_a["miners"]]
    scores_b = [float(m["scoring_result"]["score"]) for m in record_b["miners"]]
    rho = compute_spearman_rho(scores_a, scores_b)
    _, mismatches_a = audit_record(record_a)
    _, mismatches_b = audit_record(record_b)

    return {
        "cohort_id": record_a["challenge"]["cohort_id"],
        "snapshot_hash_a": record_a["challenge"]["snapshot_hash"],
        "snapshot_hash_b": record_b["challenge"]["snapshot_hash"],
        "data_origin": record_a["data_origin"],
        "miner_urls": target_urls,
        "scores_a": scores_a,
        "scores_b": scores_b,
        "spearman_rho": rho,
        "rescore_mismatches_a": mismatches_a,
        "rescore_mismatches_b": mismatches_b,
    }


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify inter-validator Spearman rank agreement (>= 0.99) on a V2.1 cohort."
    )
    parser.add_argument(
        "--miner-urls",
        nargs="+",
        default=None,
        help="Optional live miner HTTP URLs (defaults to in-process 5-mode ASGI miners).",
    )
    parser.add_argument(
        "--cohort-size",
        type=int,
        default=200,
        help="Cohort size for agreement evaluation (default: 200).",
    )
    parser.add_argument(
        "--round-seed",
        type=int,
        default=42,
        help="Shared deterministic round seed for both validators (default: 42).",
    )
    parser.add_argument(
        "--horizon-hours",
        type=float,
        default=72.0,
        help="Forecast horizon in hours (default: 72.0).",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=Path("data/cohorts.db"),
        help="Path to CohortStore SQLite DB (default: data/cohorts.db).",
    )
    parser.add_argument(
        "--baseline-path",
        type=Path,
        default=Path("data/public_baseline.json"),
        help="Path to PublicBaseline JSON (default: data/public_baseline.json).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP client timeout in seconds (default: 30.0).",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.99,
        help="Minimum acceptable Spearman rho (default: 0.99).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    summary = asyncio.run(
        evaluate_validator_agreement(
            miner_urls=args.miner_urls,
            cohort_size=args.cohort_size,
            round_seed=args.round_seed,
            horizon_hours=args.horizon_hours,
            db_path=args.db_path,
            baseline_path=args.baseline_path,
            timeout=args.timeout,
        )
    )
    print(
        f"Validator agreement check: cohort={summary['cohort_id']} "
        f"origin={summary['data_origin']} miners={len(summary['miner_urls'])}"
    )
    print(f"  Validator A scores: {summary['scores_a']}")
    print(f"  Validator B scores: {summary['scores_b']}")
    print(
        f"  Spearman rho={summary['spearman_rho']:.6f} "
        f"(threshold={args.threshold:.2f}, "
        f"rescore_mismatches=({summary['rescore_mismatches_a']}, {summary['rescore_mismatches_b']}))"
    )
    if (
        summary["snapshot_hash_a"] != summary["snapshot_hash_b"]
        or summary["rescore_mismatches_a"] != 0
        or summary["rescore_mismatches_b"] != 0
        or summary["spearman_rho"] < args.threshold
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
