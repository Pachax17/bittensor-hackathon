"""Independent deterministic audit script for validator JSONL logs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Optional

from subnet.mercari import SpotCheckResult
from subnet.protocol import ResaleIntelligenceSynapse
from subnet.scoring import ScoringConfig, ScoringResult, score_response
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


def audit_record(record: dict[str, Any]) -> tuple[int, int]:
    """Replay score_response for every miner in a round record.

    Returns (checked_miners, mismatches).
    """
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
