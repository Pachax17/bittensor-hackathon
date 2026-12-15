"""Independent deterministic audit script for validator JSONL logs."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any, Optional

from subnet.cohort_store import verify_outcome_signature
from subnet.mercari import SpotCheckResult
from subnet.protocol import (
    ForecastChallenge,
    ItemOutcome,
    PricingMode,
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
from subnet.validator import normalize_weights, update_ema_scores

AUDIT_FIELDS = (
    "score",
    "passed_gates",
    "gate_failure_reason",
    "task1_score",
    "task2_score",
    "spot_check_accuracy",
    "freshness_score",
    "completeness_score",
    "task2_relative_error",
)

FORECAST_V2_AUDIT_FIELDS = (
    "miner_hotkey",
    "score",
    "passed_gates",
    "beat_baseline",
    "gate_failure_reason",
    "brier_score",
    "baseline_brier_score",
    "brier_skill",
    "price_mape",
    "baseline_price_mape",
    "price_skill",
    "combined_skill",
)


def _values_differ(expected: Any, replayed: Any) -> bool:
    if isinstance(expected, float) and isinstance(replayed, float):
        return not math.isclose(expected, replayed, rel_tol=0.0, abs_tol=1e-12)
    return expected != replayed


def _audit_forecast_v2_record(record: dict[str, Any]) -> tuple[int, int]:
    """Replay V2 forecast_v2 cohort commit-reveal scoring, EMA, and weights."""
    round_id = record.get("round_id")
    cohort_label = (record.get("challenge") or {}).get("cohort_id")
    mismatches = 0

    challenge = ForecastChallenge.model_validate(record["challenge"])
    recomputed_snapshot_hash = compute_snapshot_hash(challenge.items)
    if recomputed_snapshot_hash != challenge.snapshot_hash:
        mismatches += 1
        print(
            f"[MISMATCH] round={round_id} cohort={cohort_label}: snapshot_hash "
            f"expected={challenge.snapshot_hash!r} replayed={recomputed_snapshot_hash!r}"
        )

    raw_outcomes = record.get("outcomes") or {}
    if isinstance(raw_outcomes, list):
        outcomes = {
            item.item_id: item
            for item in (ItemOutcome.model_validate(o) for o in raw_outcomes)
        }
    else:
        outcomes = {
            str(key): ItemOutcome.model_validate(val)
            for key, val in raw_outcomes.items()
        }

    recomputed_outcome_hash = compute_outcome_snapshot_hash(list(outcomes.values()))
    if "outcome_snapshot_hash" in record and record["outcome_snapshot_hash"] is not None:
        if recomputed_outcome_hash != record["outcome_snapshot_hash"]:
            mismatches += 1
            print(
                f"[MISMATCH] round={round_id} cohort={cohort_label}: outcome_snapshot_hash "
                f"expected={record['outcome_snapshot_hash']!r} replayed={recomputed_outcome_hash!r}"
            )

    if (
        "outcome_validator_signature" in record
        and record["outcome_validator_signature"] is not None
    ):
        outcome_hotkey = (
            record.get("outcome_validator_hotkey")
            or record.get("validator_hotkey")
            or challenge.validator_hotkey
        )
        if outcome_hotkey:
            hash_to_verify = str(
                record.get("outcome_snapshot_hash") or recomputed_outcome_hash
            )
            if not verify_outcome_signature(
                challenge.cohort_id,
                hash_to_verify,
                str(outcome_hotkey),
                str(record["outcome_validator_signature"]),
            ):
                mismatches += 1
                print(
                    f"[MISMATCH] round={round_id} cohort={cohort_label}: "
                    f"invalid outcome_validator_signature"
                )

    baseline_estimates: dict[str, tuple[float, int]] = {}
    for item_id, raw_est in (record.get("baseline_estimates") or {}).items():
        if isinstance(raw_est, dict):
            prob = float(raw_est["sale_prob_72h"])
            price_val = (
                raw_est["expected_price_jpy"]
                if raw_est.get("expected_price_jpy") is not None
                else raw_est["predicted_price_jpy"]
            )
            baseline_estimates[str(item_id)] = (prob, int(price_val))
        else:
            baseline_estimates[str(item_id)] = (float(raw_est[0]), int(raw_est[1]))

    raw_scoring_cfg = record.get("scoring_config")
    cfg = (
        ForecastScoringConfig.model_validate(raw_scoring_cfg)
        if raw_scoring_cfg
        else ForecastScoringConfig()
    )
    raw_pricing_mode = record.get("pricing_mode")
    if raw_pricing_mode is None and isinstance(raw_scoring_cfg, dict):
        raw_pricing_mode = raw_scoring_cfg.get("pricing_mode")
    pricing_mode = (
        PricingMode(raw_pricing_mode) if raw_pricing_mode is not None else None
    )

    submissions: list[MinerForecastSubmission] = []
    expected_results: list[ForecastScoringResult] = []
    miner_entries = record.get("miners", [])

    for entry in miner_entries:
        if isinstance(entry.get("submission"), dict):
            sub = MinerForecastSubmission.model_validate(entry["submission"])
        else:
            sub = MinerForecastSubmission(
                miner_hotkey=entry["miner_hotkey"],
                commitment_hash=entry.get("commitment_hash"),
                committed_at=entry.get("committed_at"),
                salt=entry.get("salt"),
                forecasts=entry.get("forecasts") or [],
            )
        expected = ForecastScoringResult.model_validate(entry["scoring_result"])

        if sub.commitment_hash and sub.salt and sub.forecasts:
            recomputed_commit = compute_commitment_hash(
                challenge.cohort_id,
                sub.miner_hotkey,
                sub.salt,
                sub.forecasts,
            )
            commit_ok = recomputed_commit == sub.commitment_hash
            if "commitment_verified" in entry and bool(entry["commitment_verified"]) != commit_ok:
                mismatches += 1
                print(
                    f"[MISMATCH] round={round_id} hotkey={sub.miner_hotkey}: "
                    f"commitment_verified expected={entry['commitment_verified']!r} replayed={commit_ok!r}"
                )
            elif expected.passed_gates and not commit_ok:
                mismatches += 1
                print(
                    f"[MISMATCH] round={round_id} hotkey={sub.miner_hotkey}: "
                    f"passed_gates=True despite invalid commitment_hash "
                    f"expected={sub.commitment_hash!r} replayed={recomputed_commit!r}"
                )

        submissions.append(sub)
        expected_results.append(expected)

    replayed_map = score_forecast_submissions(
        challenge=challenge,
        submissions=submissions,
        outcomes=outcomes,
        baseline_estimates=baseline_estimates,
        config=cfg,
        pricing_mode=pricing_mode,
    )

    checked = 0
    miner_hotkeys: list[str] = []
    replayed_scores: list[float] = []

    for sub, expected in zip(submissions, expected_results):
        checked += 1
        miner_hotkeys.append(sub.miner_hotkey)
        replayed = replayed_map[sub.miner_hotkey]
        replayed_scores.append(replayed.score)

        diffs: list[str] = []
        for field in FORECAST_V2_AUDIT_FIELDS:
            exp_val = getattr(expected, field)
            rep_val = getattr(replayed, field)
            if _values_differ(exp_val, rep_val):
                diffs.append(f"{field}: expected={exp_val!r} replayed={rep_val!r}")
        if diffs:
            mismatches += 1
            print(
                f"[MISMATCH] round={round_id} hotkey={sub.miner_hotkey}: "
                + "; ".join(diffs)
            )

    if "ema_scores_before" in record and record.get("ema_alpha") is not None:
        ema_before = {
            str(k): float(v) for k, v in (record.get("ema_scores_before") or {}).items()
        }
        round_scores = {hk: score for hk, score in zip(miner_hotkeys, replayed_scores)}
        updated_ema = update_ema_scores(
            ema_before,
            round_scores,
            alpha=float(record["ema_alpha"]),
        )
        replayed_ema_after = {hk: updated_ema[hk] for hk in miner_hotkeys}
        recorded_ema_after = record.get("ema_scores_after")
        if recorded_ema_after is not None and recorded_ema_after != replayed_ema_after:
            mismatches += 1
            print(
                f"[MISMATCH] round={round_id}: ema_scores_after "
                f"expected={recorded_ema_after!r} replayed={replayed_ema_after!r}"
            )
        replayed_weights = normalize_weights(
            [replayed_ema_after[hk] for hk in miner_hotkeys]
        )
    else:
        replayed_weights = normalize_weights(replayed_scores)

    if record.get("weights") is not None and record["weights"] != replayed_weights:
        mismatches += 1
        print(
            f"[MISMATCH] round={round_id}: weights "
            f"expected={record['weights']!r} replayed={replayed_weights!r}"
        )

    return checked, mismatches


def audit_record(record: dict[str, Any]) -> tuple[int, int]:
    """Replay scoring for every miner in a V1 or forecast_v2 round record.

    Returns (checked_miners, mismatches).
    """
    if record.get("schema_version") == "forecast_v2":
        return _audit_forecast_v2_record(record)
    cfg = (
        ScoringConfig.model_validate(record["scoring_config"])
        if record.get("scoring_config")
        else ScoringConfig()
    )
    default_actual_sold_price_jpy = record.get("actual_sold_price_jpy")
    default_reference_timestamp = record.get("reference_timestamp")
    round_id = record.get("round_id")

    checked = 0
    mismatches = 0
    replayed_scores: list[float] = []
    miner_urls: list[str] = []

    for entry in record.get("miners", []):
        uid = entry.get("uid")
        miner_urls.append(str(entry.get("miner_url", "")))
        expected = ScoringResult.model_validate(entry["scoring_result"])
        actual_sold_price_jpy = (
            entry["actual_sold_price_jpy"]
            if "actual_sold_price_jpy" in entry
            else default_actual_sold_price_jpy
        )
        reference_timestamp = (
            entry["reference_timestamp"]
            if "reference_timestamp" in entry
            else default_reference_timestamp
        )

        if entry.get("response_synapse") is None:
            checked += 1
            replayed_scores.append(0.0)
            if expected.score != 0.0 or expected.passed_gates:
                mismatches += 1
                print(
                    f"[MISMATCH] round={round_id} uid={uid}: "
                    f"null response_synapse had non-zero/passing score {expected.model_dump()}"
                )
            continue

        synapse = ResaleIntelligenceSynapse.model_validate(entry["response_synapse"])
        spot_checks = {
            key: SpotCheckResult.model_validate(val)
            for key, val in (entry.get("spot_checks") or {}).items()
        }

        replayed = score_response(
            synapse=synapse,
            spot_checks=spot_checks,
            actual_sold_price_jpy=actual_sold_price_jpy,
            reference_timestamp=reference_timestamp,
            config=cfg,
        )
        checked += 1
        replayed_scores.append(replayed.score)

        diffs: list[str] = []
        for field in AUDIT_FIELDS:
            exp_val = getattr(expected, field)
            rep_val = getattr(replayed, field)
            if exp_val != rep_val:
                diffs.append(f"{field}: expected={exp_val!r} replayed={rep_val!r}")

        if diffs:
            mismatches += 1
            print(f"[MISMATCH] round={round_id} uid={uid}: " + "; ".join(diffs))

    if "ema_scores_before" in record and record.get("ema_alpha") is not None:
        ema_before = {
            str(k): float(v) for k, v in (record.get("ema_scores_before") or {}).items()
        }
        round_scores = {url: score for url, score in zip(miner_urls, replayed_scores)}
        updated_ema = update_ema_scores(
            ema_before,
            round_scores,
            alpha=float(record["ema_alpha"]),
        )
        replayed_ema_after = {url: updated_ema[url] for url in miner_urls}
        recorded_ema_after = record.get("ema_scores_after")
        if recorded_ema_after != replayed_ema_after:
            mismatches += 1
            print(
                f"[MISMATCH] round={round_id}: ema_scores_after "
                f"expected={recorded_ema_after!r} replayed={replayed_ema_after!r}"
            )
        replayed_weights = normalize_weights(
            [replayed_ema_after[url] for url in miner_urls]
        )
    else:
        replayed_weights = normalize_weights(replayed_scores)

    if record.get("weights") is not None and record["weights"] != replayed_weights:
        mismatches += 1
        print(
            f"[MISMATCH] round={round_id}: weights "
            f"expected={record['weights']!r} replayed={replayed_weights!r}"
        )

    return checked, mismatches


def audit_log_file(path: Path) -> tuple[int, int, int]:
    """Audit all JSONL lines in a single validator log file.

    Returns (rounds, checked_miners, mismatches).
    """
    rounds = 0
    checked_total = 0
    mismatches_total = 0

    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            record = json.loads(stripped)
            rounds += 1
            checked, mismatches = audit_record(record)
            checked_total += checked
            mismatches_total += mismatches
            if mismatches:
                print(f"  -> {path}:{line_no} had {mismatches} mismatch(es)")

    return rounds, checked_total, mismatches_total


def resolve_log_files(logfile: Optional[str], log_dir: str) -> list[Path]:
    if logfile:
        return [Path(logfile)]
    directory = Path(log_dir)
    if not directory.exists():
        return []
    return sorted(directory.glob("validator-*.jsonl"))


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Replay validator JSONL logs and verify 0 scoring mismatches."
    )
    parser.add_argument(
        "logfile",
        nargs="?",
        default=None,
        help="Optional path to a specific validator-*.jsonl file.",
    )
    parser.add_argument(
        "--log-dir",
        default="logs",
        help="Directory containing validator-*.jsonl logs (default: logs).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    files = resolve_log_files(args.logfile, args.log_dir)
    if not files:
        print("No validator log files found to audit.", file=sys.stderr)
        return 1

    total_rounds = 0
    total_checked = 0
    total_mismatches = 0

    for path in files:
        if not path.exists():
            print(f"Log file not found: {path}", file=sys.stderr)
            return 1
        rounds, checked, mismatches = audit_log_file(path)
        total_rounds += rounds
        total_checked += checked
        total_mismatches += mismatches

    print(
        f"Audit complete: files={len(files)} rounds={total_rounds} "
        f"miner_evals={total_checked} mismatches={total_mismatches}"
    )
    if total_rounds == 0 or total_mismatches > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
