#!/usr/bin/env python3
"""Sync resolved historical cohorts from Neon Postgres and fit PublicBaseline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Mapping, Optional, Sequence

from subnet.baseline import (
    DEFAULT_GLOBAL_MEDIAN_PRICE_JPY,
    PublicBaseline,
    default_baseline,
)
from subnet.cohort_store import CohortStore, MIN_CHRONOLOGICAL_SPLIT_RECORDS
from subnet.miner import HonestTrainCalibrator, PublicFeaturePriors

_LEAK_ID_RE = re.compile(r"\bm\d{8,}\b")
_LEAK_URL_RE = re.compile(r"https?://", re.IGNORECASE)


def export_public_feature_priors(
    train_records: Sequence[Mapping[str, Any]],
    out_path: Path,
    source: str = "empirical",
) -> PublicFeaturePriors:
    """Export anonymized numeric-only feature priors strictly from the 80% train split."""
    priors = PublicFeaturePriors.fit_from_records(train_records, source=source)
    serialized = priors.model_dump_json(indent=2)
    if _LEAK_ID_RE.search(serialized) or _LEAK_URL_RE.search(serialized):
        raise ValueError("Privacy check failed: public_feature_priors contains item IDs or URLs.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(serialized, encoding="utf-8")
    return priors


def export_miner_nlp_calibration(
    train_records: Sequence[Mapping[str, Any]],
    out_path: Path,
    source: str = "empirical",
) -> Optional[HonestTrainCalibrator]:
    """Export gitignored NLP + tabular + P50 calibration strictly from the 80% train split."""
    calibrator = HonestTrainCalibrator.from_records(train_records, source=source)
    if calibrator is not None:
        calibrator.save_json(out_path)
    return calibrator


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments for cohort sync and baseline fitting."""
    parser = argparse.ArgumentParser(
        description="Sync Mekke.co Neon lifecycle data (read-only) and fit PublicBaseline."
    )
    parser.add_argument(
        "--from-neon",
        action="store_true",
        help="Sync resolved listings (>= min-age-hours) from Neon Postgres in strict read-only mode.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=Path("data/cohorts.db"),
        help="Path to local SQLite CohortStore database (default: data/cohorts.db).",
    )
    parser.add_argument(
        "--baseline-out",
        type=Path,
        default=Path("data/public_baseline.json"),
        help="Output JSON path for fitted PublicBaseline (default: data/public_baseline.json).",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=72.0,
        help="Minimum listing age in hours to avoid right-censoring (default: 72.0).",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print aggregate CohortStore and PublicBaseline statistics.",
    )
    parser.add_argument(
        "--export-priors",
        action="store_true",
        help="Export 80% train-split public_feature_priors.json and miner_nlp_calibration.json.",
    )
    parser.add_argument(
        "--priors-out",
        type=Path,
        default=None,
        help="Output JSON path for anonymized public feature priors (default: alongside --baseline-out).",
    )
    parser.add_argument(
        "--calibration-out",
        type=Path,
        default=None,
        help="Output JSON path for miner NLP calibration (default: alongside --baseline-out).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run cohort sync, fit PublicBaseline, save JSON, and print aggregate stats."""
    args = parse_args(argv)
    store = CohortStore(db_path=args.db_path)

    sync_stats: Optional[dict[str, Any]] = None
    if args.from_neon:
        sync_stats = store.sync_from_neon(min_age_hours=args.min_age_hours)

    all_records = store.load_historical_records()
    train_records = store.load_chronological_split(split="train")
    holdout_records = (
        store.load_chronological_split(split="holdout")
        if len(all_records) >= MIN_CHRONOLOGICAL_SPLIT_RECORDS
        else []
    )
    if train_records:
        origins = {str(r.get("data_origin") or "empirical") for r in train_records}
        source = "neon_production" if "neon_production" in origins else next(iter(origins))
        global_sale_rate_72h = round(
            sum(1 for r in train_records if int(r.get("sold_within_72h") or 0) == 1)
            / len(train_records),
            6,
        )
        listed_prices = [
            int(r["listed_price_jpy"])
            for r in train_records
            if r.get("listed_price_jpy") and int(r["listed_price_jpy"]) > 0
        ]
        global_median_price_jpy = (
            int(round(statistics.median(listed_prices)))
            if listed_prices
            else DEFAULT_GLOBAL_MEDIAN_PRICE_JPY
        )
        baseline = PublicBaseline.fit_from_records(
            train_records,
            source=source,
            global_sale_rate_72h=global_sale_rate_72h,
            global_median_price_jpy=global_median_price_jpy,
        )
    else:
        baseline = default_baseline()

    saved_path = baseline.save_json(args.baseline_out)
    lifecycle_stats = store.get_lifecycle_stats()

    priors_out = args.priors_out or (args.baseline_out.parent / "public_feature_priors.json")
    calibration_out = args.calibration_out or (args.baseline_out.parent / "miner_nlp_calibration.json")

    exported_priors: Optional[PublicFeaturePriors] = None
    exported_calibrator: Optional[HonestTrainCalibrator] = None
    if (args.stats or args.export_priors) and train_records:
        exported_priors = export_public_feature_priors(
            train_records,
            priors_out,
            source=baseline.source,
        )
        exported_calibrator = export_miner_nlp_calibration(
            train_records,
            calibration_out,
            source=baseline.source,
        )

    summary: dict[str, Any] = {
        "db_path": str(args.db_path),
        "baseline_out": str(saved_path),
        "baseline_source": baseline.source,
        "baseline_buckets": len(baseline.buckets),
        "baseline_total_records": baseline.total_records,
        "train_records": len(train_records),
        "holdout_records": len(holdout_records),
        "lifecycle_stats": lifecycle_stats,
    }
    if exported_priors is not None:
        summary["priors_out"] = str(priors_out)
        summary["priors_brands"] = len(exported_priors.brands)
    if exported_calibrator is not None:
        summary["calibration_out"] = str(calibration_out)
        summary["calibration_tokens"] = len(exported_calibrator.nlp_token_log_odds)
    if sync_stats is not None:
        summary["neon_sync"] = sync_stats

    if args.stats:
        top_buckets = sorted(
            baseline.buckets.values(),
            key=lambda b: b.total,
            reverse=True,
        )[:10]
        summary["top_buckets"] = [b.model_dump() for b in top_buckets]

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
