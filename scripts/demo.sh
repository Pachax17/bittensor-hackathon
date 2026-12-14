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

MODES=("honest" "baseline" "copycat" "liar")
PORTS=(8001 8002 8003 8004)

echo "Starting 4 V2 miners ($MODE_FLAG: honest, baseline, copycat, liar) on ports 8001..8004..."
for i in "${!MODES[@]}"; do
  mode="${MODES[$i]}"
  port="${PORTS[$i]}"
  extra_args=()
  if [[ "$mode" == "copycat" ]]; then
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
echo "All 4 miners healthy."

DEMO_COHORT_SIZE="${DEMO_COHORT_SIZE:-200}"
VAL_EXTRA_ARGS=()
if [[ -n "${DEMO_ROUND_SEED:-}" ]]; then
  VAL_EXTRA_ARGS+=(--round-seed "$DEMO_ROUND_SEED")
elif [[ ! -f "data/cohorts.db" ]]; then
  VAL_EXTRA_ARGS+=(--round-seed 42)
fi

echo "Running V2 Commit-Reveal validator (--v2 --backtest-cohort --cohort-size ${DEMO_COHORT_SIZE} --once $MODE_FLAG ${VAL_EXTRA_ARGS[*]:-})..."
"$POETRY_BIN" run python -m subnet.validator \
  --v2 \
  --backtest-cohort \
  --cohort-size "$DEMO_COHORT_SIZE" \
  --once \
  "$MODE_FLAG" \
  --log-dir "$LOG_DIR" \
  ${VAL_EXTRA_ARGS[@]+"${VAL_EXTRA_ARGS[@]}"}

LATEST_LOG="$(ls -1t "$LOG_DIR"/validator-*.jsonl 2>/dev/null | head -n 1 || true)"
if [[ -z "$LATEST_LOG" ]]; then
  echo "Error: no validator-*.jsonl log found in $LOG_DIR" >&2
  exit 1
fi

echo "Auditing log file: $LATEST_LOG"
"$POETRY_BIN" run python -m subnet.rescore "$LATEST_LOG"

echo "Verifying V2 anti-cheat ordering (honest > 0, baseline == copycat == liar == 0.0)..."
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
assert len(miners) == 4, f"Expected 4 miners, got {len(miners)}"

for m in miners:
    sr = m["scoring_result"]
    print(
        f"  uid={m['uid']} hotkey={m['miner_hotkey']} score={sr['score']} "
        f"weight={m['weight']} passed_gates={sr['passed_gates']} "
        f"beat_baseline={sr['beat_baseline']} reason={sr['gate_failure_reason']}"
    )

honest_sr, baseline_sr, copycat_sr, liar_sr = [m["scoring_result"] for m in miners]
assert honest_sr["score"] > 0.0 and honest_sr["beat_baseline"] is True, f"honest failed: {honest_sr}"
assert baseline_sr["score"] == 0.0 and baseline_sr["gate_failure_reason"] == "below_or_equal_public_baseline", f"baseline unexpected: {baseline_sr}"
assert copycat_sr["score"] == 0.0 and copycat_sr["gate_failure_reason"] == "duplicate_commitment_copy", f"copycat unexpected: {copycat_sr}"
assert liar_sr["score"] == 0.0 and liar_sr["gate_failure_reason"] == "invalid_commitment_hash", f"liar unexpected: {liar_sr}"
print("V2 Demo verification passed: honest > 0.0 == baseline == copycat == liar (0.0)!")
PY
