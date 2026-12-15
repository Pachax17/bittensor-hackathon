#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if command -v poetry >/dev/null 2>&1; then
  POETRY_BIN="$(command -v poetry)"
elif [[ -x "$HOME/.local/bin/poetry" ]]; then
  POETRY_BIN="$HOME/.local/bin/poetry"
else
  echo "Error: poetry not found in PATH or \$HOME/.local/bin/poetry" >&2
  exit 1
fi

LOG_DIR="${LOG_DIR:-logs/demo}"
mkdir -p "$LOG_DIR"

MODE_FLAG="--offline"
if [[ "${1:-}" == "--live" ]]; then
  MODE_FLAG="--live"
fi

PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" >/dev/null 2>&1; then
      kill "$pid" >/dev/null 2>&1 || true
      wait "$pid" >/dev/null 2>&1 || true
    fi
  done
}
trap cleanup EXIT

MODES=("honest" "tabular" "baseline" "jitter_copycat" "liar")
PORTS=(8001 8002 8003 8004 8005)
MINER_URLS=(
  "http://127.0.0.1:8001"
  "http://127.0.0.1:8002"
  "http://127.0.0.1:8003"
  "http://127.0.0.1:8004"
  "http://127.0.0.1:8005"
)

echo "Starting 5 V2.1 miners ($MODE_FLAG: honest, tabular, baseline, jitter_copycat, liar) on ports 8001..8005..."
for i in "${!MODES[@]}"; do
  mode="${MODES[$i]}"
  port="${PORTS[$i]}"
  extra_args=()
  if [[ "$mode" == "copycat" || "$mode" == "jitter_copycat" ]]; then
    extra_args+=(--copy-from "http://127.0.0.1:8001")
  fi
  "$POETRY_BIN" run python -m subnet.miner \
    --mode "$mode" \
    --host 127.0.0.1 \
    --port "$port" \
    "$MODE_FLAG" \
    "${extra_args[@]}" \
    >"$LOG_DIR/miner-${mode}-${port}.log" 2>&1 &
  PIDS+=("$!")
done

echo "Waiting for miner /health endpoints..."
for port in "${PORTS[@]}"; do
  ready=0
  for _ in $(seq 1 40); do
    if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 0.25
  done
  if [[ "$ready" -ne 1 ]]; then
    echo "Error: miner on port ${port} failed healthcheck" >&2
    exit 1
  fi
done
echo "All 5 miners healthy."

DEMO_COHORT_SIZE="${DEMO_COHORT_SIZE:-200}"
VAL_EXTRA_ARGS=()
if [[ -n "${DEMO_ROUND_SEED:-}" ]]; then
  VAL_EXTRA_ARGS+=(--round-seed "$DEMO_ROUND_SEED")
elif [[ ! -f "data/cohorts.db" ]]; then
  VAL_EXTRA_ARGS+=(--round-seed 42)
fi

echo "Running V2.1 Commit-Reveal validator (--v2 --backtest-cohort --cohort-size ${DEMO_COHORT_SIZE} --once $MODE_FLAG ${VAL_EXTRA_ARGS[*]:-})..."
"$POETRY_BIN" run python -m subnet.validator \
  --v2 \
  --backtest-cohort \
  --cohort-size "$DEMO_COHORT_SIZE" \
  --once \
  --timeout 30 \
  --miners "${MINER_URLS[@]}" \
  "$MODE_FLAG" \
  --log-dir "$LOG_DIR" \
  ${VAL_EXTRA_ARGS[@]+"${VAL_EXTRA_ARGS[@]}"}

LATEST_LOG="$(ls -1t "$LOG_DIR"/validator-*.jsonl 2>/dev/null | head -n 1 || true)"
if [[ -z "$LATEST_LOG" ]]; then
  echo "Error: no validator-*.jsonl log found in $LOG_DIR" >&2
  exit 1
fi

ROUND_SEED_USED="$("$POETRY_BIN" run python -c 'import json,sys; print(json.loads(open(sys.argv[1]).read().splitlines()[-1])["round_seed"])' "$LATEST_LOG")"

echo "Running inter-validator agreement check against ports 8001..8005 (round_seed=${ROUND_SEED_USED})..."
"$POETRY_BIN" run python -m scripts.validator_agreement \
  --miner-urls "${MINER_URLS[@]}" \
  --cohort-size "$DEMO_COHORT_SIZE" \
  --round-seed "$ROUND_SEED_USED"

echo "Auditing log file: $LATEST_LOG"
"$POETRY_BIN" run python -m subnet.rescore "$LATEST_LOG"

echo "Verifying V2.1 anti-cheat ordering (honest > tabular > 0.0 == baseline == jitter_copycat == liar)..."
"$POETRY_BIN" run python - "$LATEST_LOG" <<'PY'
import json
import sys
from pathlib import Path

log_path = Path(sys.argv[1])
records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
assert records, f"No records found in {log_path}"
latest = records[-1]
assert latest.get("schema_version") == "forecast_v2", f"Unexpected schema_version: {latest.get('schema_version')}"

miners = latest["miners"]
assert len(miners) == 5, f"Expected 5 miners, got {len(miners)}"

for m in miners:
    sr = m["scoring_result"]
    print(
        f"  uid={m['uid']} hotkey={m['miner_hotkey']} score={sr['score']} "
        f"weight={m['weight']} passed_gates={sr['passed_gates']} "
        f"beat_baseline={sr['beat_baseline']} reason={sr['gate_failure_reason']}"
    )

honest_sr, tabular_sr, baseline_sr, jitter_sr, liar_sr = [m["scoring_result"] for m in miners]
assert honest_sr["score"] > tabular_sr["score"] > 0.0, f"expected honest > tabular > 0.0: honest={honest_sr}, tabular={tabular_sr}"
assert honest_sr["beat_baseline"] is True and tabular_sr["beat_baseline"] is True
assert baseline_sr["score"] == 0.0 and baseline_sr["gate_failure_reason"] == "below_or_equal_public_baseline", f"baseline unexpected: {baseline_sr}"
assert jitter_sr["score"] == 0.0 and jitter_sr["gate_failure_reason"] == "near_duplicate_copy", f"jitter_copycat unexpected: {jitter_sr}"
assert liar_sr["score"] == 0.0 and liar_sr["gate_failure_reason"] == "invalid_commitment_hash", f"liar unexpected: {liar_sr}"
print("V2.1 Demo verification passed: honest > tabular > 0.0 == baseline == jitter_copycat == liar!")
PY
