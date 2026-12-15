"""Unit tests for PublicBaseline, CohortStore, snapshot signing, and read-only Neon sync."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import bittensor as bt
import pytest

from scripts.sync_cohorts import main as sync_cohorts_main
from subnet.baseline import (
    DEFAULT_GLOBAL_MEDIAN_PRICE_JPY,
    DEFAULT_GLOBAL_SALE_RATE_72H,
    PublicBaseline,
    default_baseline,
)
from subnet.cohort_store import (
    _NEON_LIFECYCLE_QUERY,
    CohortStore,
    normalize_brand_slug,
    sign_challenge_snapshot,
    sign_outcome_snapshot,
    verify_challenge_signature,
    verify_outcome_signature,
)
from subnet.mercari import MOCK_ANCHOR_TIMESTAMP, build_mercari_url
from subnet.protocol import (
    ForecastChallenge,
    ForecastItem,
    ItemCondition,
    ItemForecast,
    ItemOutcome,
    PricingMode,
    compute_commitment_hash,
    compute_outcome_snapshot_hash,
    compute_snapshot_hash,
)
from subnet.rescore import audit_record
from subnet.scoring import (
    ForecastScoringConfig,
    MinerForecastSubmission,
    score_forecast_submissions,
)


def test_public_baseline_laplace_smoothing() -> None:
    """Small buckets are shrunk toward global prior (m=5.0); large buckets approach empirical rate."""
    small_records = [
        {
            "brand": "Kapital",
            "category": "Outerwear",
            "listed_price_jpy": 40000,
            "sold_within_72h": True,
            "clearing_price_jpy": 38000,
        }
    ]
    small_bl = PublicBaseline.fit_from_records(small_records)
    est_small = small_bl.predict_item("Kapital", "Outerwear")
    expected_small = (1 + 5.0 * DEFAULT_GLOBAL_SALE_RATE_72H) / (1 + 5.0)
    assert est_small.bucket_key == "kapital::Outerwear"
    assert est_small.sample_size == 1
    assert est_small.sale_prob_72h == pytest.approx(expected_small, abs=1e-6)
    assert est_small.sale_prob_72h < 0.5

    large_records = [
        {
            "brand": "Kapital",
            "category": "Outerwear",
            "listed_price_jpy": 40000,
            "sold_within_72h": True,
            "clearing_price_jpy": 38400,
        }
        for _ in range(50)
    ]
    large_bl = PublicBaseline.fit_from_records(large_records)
    est_large = large_bl.predict_item("Kapital", "Outerwear")
    expected_large = (50 + 5.0 * DEFAULT_GLOBAL_SALE_RATE_72H) / (50 + 5.0)
    assert est_large.sample_size == 50
    assert est_large.sale_prob_72h == pytest.approx(expected_large, abs=1e-6)
    assert est_large.sale_prob_72h > est_small.sale_prob_72h


def test_public_baseline_hierarchical_fallback_and_clearing_ratio() -> None:
    """Verify brand::category -> brand::* -> *::category -> *::* fallback chain."""
    records = [
        {
            "brand": "Comme des Garcons",
            "category": "Outerwear",
            "listed_price_jpy": 50000,
            "sold_within_72h": True,
            "clearing_price_jpy": 45000,
        },
        {
            "brand": "Comme des Garcons",
            "category": "Outerwear",
            "listed_price_jpy": 40000,
            "sold_within_72h": False,
            "clearing_price_jpy": 40000,
        },
        {
            "brand": "Yohji Yamamoto",
            "category": "Tops",
            "listed_price_jpy": 20000,
            "sold_within_72h": True,
            "clearing_price_jpy": 19000,
        },
    ]
    bl = PublicBaseline.fit_from_records(records, source="unit_test")

    # 1. Exact brand::category match + listed_price clearing ratio (45000 / 50000 = 0.90)
    exact = bl.predict_item("COMME des GARÇONS", "Outerwear", listed_price_jpy=30000)
    assert exact.bucket_key == "comme des garcons::Outerwear"
    assert exact.sample_size == 2
    assert exact.expected_price_jpy == 27000

    # 2. Brand fallback: brand::* when category is unseen for Comme des Garcons
    brand_fb = bl.predict_item("Comme des Garcons", "Footwear")
    assert brand_fb.bucket_key == "comme des garcons::*"
    assert brand_fb.sample_size == 2
    assert brand_fb.expected_price_jpy == 45000

    # 3. Category fallback: *::Outerwear when brand is completely unseen
    cat_fb = bl.predict_item("Unknown Atelier", "Outerwear")
    assert cat_fb.bucket_key == "*::Outerwear"
    assert cat_fb.sample_size == 2

    # 4. Global fallback: *::* when neither brand nor category exists
    global_fb = bl.predict_item("Unknown Atelier", "Footwear")
    assert global_fb.bucket_key == "*::*"
    assert global_fb.sample_size == 0
    assert global_fb.sale_prob_72h == pytest.approx(DEFAULT_GLOBAL_SALE_RATE_72H)
    assert global_fb.expected_price_jpy == DEFAULT_GLOBAL_MEDIAN_PRICE_JPY


def test_public_baseline_json_roundtrip_and_default_priors(tmp_path: Path) -> None:
    """default_baseline covers all 9 target brands and survives JSON save/load."""
    baseline = default_baseline()
    target_brands = [
        "Comme des Garcons",
        "Yohji Yamamoto",
        "Junya Watanabe",
        "Issey Miyake",
        "Kapital",
        "Visvim",
        "Needles",
        "Undercover",
        "Number Nine",
    ]
    for brand in target_brands:
        est = baseline.predict_item(brand, "Other")
        assert est.sample_size > 0
        assert est.bucket_key.endswith("::*")
        assert 0.0 < est.sale_prob_72h < 1.0
        assert est.expected_price_jpy > 0

    # Alias lookup for Number (N)ine and Japanese brand name
    assert baseline.predict_item("Number (N)ine", "Other").sample_size > 0
    assert baseline.predict_item("コムデギャルソン", "Other").bucket_key == "comme des garcons::*"

    out_path = tmp_path / "public_baseline.json"
    baseline.save_json(out_path)
    loaded = PublicBaseline.load_json(out_path)

    assert loaded.source == baseline.source
    assert loaded.buckets.keys() == baseline.buckets.keys()
    assert loaded.predict_item("Visvim", "Outerwear") == baseline.predict_item("Visvim", "Outerwear")


def test_cohort_store_sqlite_tables_and_backtest_sampling(tmp_path: Path) -> None:
    """CohortStore persists tables, supports synthetic fallback, and samples neon_production cohorts."""
    db_path = tmp_path / "cohorts.db"
    store = CohortStore(db_path=db_path)

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert {"historical_lifecycle", "cohorts", "commitments"}.issubset(tables)

    # Empty store -> explicit synthetic_simulation fallback (deterministic for same seed)
    items_a, outcomes_a, origin_a = store.sample_resolved_backtest_cohort(
        "cohort-empty-1", size=6, seed=42
    )
    items_b, outcomes_b, origin_b = store.sample_resolved_backtest_cohort(
        "cohort-empty-1", size=6, seed=42
    )
    assert origin_a == "synthetic_simulation"
    assert origin_b == "synthetic_simulation"
    assert len(items_a) == 6
    assert len(outcomes_a) == 6
    assert items_a == items_b
    assert outcomes_a == outcomes_b

    # Cohort + commit-reveal persistence
    store.save_cohort(
        cohort_id="cohort-1",
        created_at=1765630000,
        horizon_hours=72.0,
        snapshot_hash="deadbeef",
        validator_hotkey="5ValHotkey",
        validator_signature="abcd",
        data_origin="synthetic_simulation",
        payload_json="[]",
    )
    store.save_commitment("cohort-1", "5MinerA", "hashA", 1765630010)
    store.save_reveal("cohort-1", "5MinerA", 1765630050, '{"forecasts": []}')
    store.save_outcomes("cohort-1", '[{"item_id": "m10000000001"}]', 1765889200)

    cohort_row = store.get_cohort("cohort-1")
    assert cohort_row is not None
    assert cohort_row["resolved_at"] == 1765889200
    commits = store.list_commitments("cohort-1")
    assert len(commits) == 1
    assert commits[0]["commitment_hash"] == "hashA"
    assert commits[0]["revealed_at"] == 1765630050

    # Insert neon_production records -> backtest sampling uses neon_production
    neon_rows = [
        {
            "source_item_id": f"m9000000000{i}",
            "brand": "Needles",
            "category": "Bottoms",
            "title": f"Needles トラックパンツ {i}",
            "condition": "good",
            "size": "M",
            "listed_price_jpy": 20000 + i * 1000,
            "sold_within_72h": i % 2 == 0,
            "clearing_price_jpy": 19000 + i * 1000,
            "first_seen_at": "2026-12-01T10:00:00+00:00",
            "resolved_at": "2026-12-04T10:00:00+00:00",
            "data_origin": "neon_production",
        }
        for i in range(1, 5)
    ]
    assert store.upsert_historical_records(neon_rows) == 4

    sampled_items, sampled_outcomes, origin = store.sample_resolved_backtest_cohort(
        "cohort-neon-1", size=3, seed=7
    )
    assert origin == "neon_production"
    assert len(sampled_items) == 3
    assert len(sampled_outcomes) == 3
    assert {o["item_id"] for o in sampled_outcomes} == {it["item_id"] for it in sampled_items}


def test_challenge_snapshot_signing_and_verification(tmp_path: Path) -> None:
    """Ephemeral bt.Wallet signs challenge snapshots and detects any tampering."""
    val_wallet = bt.Wallet(path=str(tmp_path), name="validator", hotkey="val_hk")
    val_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    val_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    other_wallet = bt.Wallet(path=str(tmp_path), name="other", hotkey="other_hk")
    other_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    other_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    challenge = SimpleNamespace(
        cohort_id="cohort-2026-12-14-01",
        created_at=1765630000,
        horizon_hours=72.0,
        snapshot_hash="a" * 64,
        validator_hotkey=None,
        validator_signature=None,
    )
    assert verify_challenge_signature(challenge) is False

    signed = sign_challenge_snapshot(challenge, val_wallet)
    assert signed.validator_hotkey == val_wallet.hotkey.ss58_address
    assert signed.validator_signature
    assert verify_challenge_signature(signed) is True

    # Dict representation also supported
    challenge_dict = {
        "cohort_id": "cohort-dict-1",
        "created_at": 1765630100,
        "horizon_hours": 72.0,
        "snapshot_hash": "b" * 64,
        "validator_hotkey": None,
        "validator_signature": None,
    }
    sign_challenge_snapshot(challenge_dict, val_wallet)
    assert verify_challenge_signature(challenge_dict) is True

    # Tamper tests
    tampered_hash = SimpleNamespace(**{**vars(signed), "snapshot_hash": "c" * 64})
    assert verify_challenge_signature(tampered_hash) is False

    tampered_time = SimpleNamespace(**{**vars(signed), "created_at": 1765630001})
    assert verify_challenge_signature(tampered_time) is False

    wrong_hotkey = SimpleNamespace(
        **{**vars(signed), "validator_hotkey": other_wallet.hotkey.ss58_address}
    )
    assert verify_challenge_signature(wrong_hotkey) is False

    bad_sig = SimpleNamespace(**{**vars(signed), "validator_signature": "not_hex"})
    assert verify_challenge_signature(bad_sig) is False


def test_sync_from_neon_read_only_and_no_credential_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """sync_from_neon enforces READ ONLY before SELECT, filters IDs, and never leaks secrets."""
    import psycopg

    secret_host = "ep-super-secret-host.neon.tech"
    secret_pass = "SuperSecretNeonPass999"
    secret_dsn = f"postgresql://mekke_ro:{secret_pass}@{secret_host}/mekkedb?sslmode=require"

    executed_sql: list[str] = []
    mock_rows = [
        (
            "m12345678901",
            "Yohji Yamamoto",
            "ヨウジヤマモト ウールロングコート",
            datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc),
            62000,
            65000,
            True,
            62000,
            "目立った傷や汚れなし",
            "3",
        ),
        (
            "m12345678902",
            "Needles",
            "ニードルス トラックパンツ ナロー",
            datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
            None,
            21000,
            21000,
            False,
            21000,
            "未使用に近い",
            "M",
        ),
        # Invalid item ID and zero-price row should be skipped
        (
            "invalid-id-99",
            "Kapital",
            "キャピタル デニムジャケット",
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
            None,
            30000,
            30000,
            False,
            30000,
            "good",
            "L",
        ),
        (
            "m12345678903",
            "Kapital",
            "キャピタル デニムジャケット",
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
            None,
            0,
            0,
            False,
            0,
            "good",
            "L",
        ),
        # Noise brand rows should be skipped
        (
            "m12345678904",
            "needs_review",
            "Unknown Brand Item",
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
            None,
            15000,
            15000,
            False,
            15000,
            "good",
            "M",
        ),
        (
            "m12345678905",
            "unknown",
            "Unknown Brand Item 2",
            datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
            None,
            15000,
            15000,
            False,
            15000,
            "good",
            "M",
        ),
        # Slug brand should be normalized cleanly
        (
            "m12345678906",
            "cdg_shirt",
            "CDG Shirt Striped Shirt",
            datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            None,
            18000,
            18000,
            False,
            18000,
            "good",
            "M",
        ),
    ]

    class _FakeConn:
        def __init__(self) -> None:
            self.read_only = False

        def __enter__(self) -> "_FakeConn":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def execute(self, sql: str, params: object = None) -> MagicMock:
            executed_sql.append(sql.strip())
            cur = MagicMock()
            cur.description = None
            if "SELECT" in sql.upper():
                cur.fetchall.return_value = mock_rows
            return cur

    fake_conn = _FakeConn()
    monkeypatch.setattr(psycopg, "connect", lambda url: fake_conn)

    store = CohortStore(db_path=tmp_path / "neon.db")
    stats = store.sync_from_neon(database_url=secret_dsn, min_age_hours=72.0)

    assert fake_conn.read_only is True
    assert len(executed_sql) >= 3
    assert executed_sql[0] == "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;"
    assert any("statement_timeout" in sql for sql in executed_sql[1:])
    select_indices = [i for i, sql in enumerate(executed_sql) if "SELECT" in sql.upper()]
    assert select_indices and select_indices[0] > 0

    assert stats["imported_count"] == 3
    assert stats["sold_72h_count"] == 1
    assert stats["overall_sale_rate_72h"] == pytest.approx(1 / 3, abs=1e-6)
    assert stats["brands_count"] == 3
    assert stats["earliest_first_seen"] == "2026-12-01T09:00:00+00:00"
    assert stats["latest_first_seen"] == "2026-12-02T12:00:00+00:00"

    saved = store.load_historical_records(data_origin="neon_production")
    assert len(saved) == 3
    by_id = {row["source_item_id"]: row for row in saved}
    assert by_id["m12345678901"]["category"] == "Outerwear"
    assert by_id["m12345678901"]["sold_within_72h"] == 1
    assert by_id["m12345678901"]["clearing_price_jpy"] == 62000
    assert by_id["m12345678902"]["category"] == "Bottoms"
    assert by_id["m12345678902"]["sold_within_72h"] == 0
    assert by_id["m12345678906"]["brand"] == "Comme des Garcons"
    assert by_id["m12345678906"]["category"] == "Shirts"

    # Ensure zero credential leakage in output or return payload
    captured = capsys.readouterr()
    combined_text = captured.out + captured.err + json.dumps(stats)
    assert secret_pass not in combined_text
    assert secret_host not in combined_text
    assert secret_dsn not in combined_text

    # Error path must also scrub DSN/secrets from raised exception
    def _boom(url: str) -> None:
        raise RuntimeError(f"connection failed for {url}")

    monkeypatch.setattr(psycopg, "connect", _boom)
    with pytest.raises(RuntimeError) as exc_info:
        store.sync_from_neon(database_url=secret_dsn)
    err_msg = str(exc_info.value)
    assert secret_pass not in err_msg
    assert secret_host not in err_msg
    assert secret_dsn not in err_msg


def test_sync_cohorts_cli_fits_and_saves_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """scripts/sync_cohorts.py fits PublicBaseline from SQLite and prints aggregate stats."""
    db_path = tmp_path / "cli_cohorts.db"
    baseline_out = tmp_path / "public_baseline.json"

    store = CohortStore(db_path=db_path)
    store.upsert_historical_records(
        [
            {
                "source_item_id": "m50000000001",
                "brand": "Visvim",
                "category": "Footwear",
                "title": "Visvim FBT ブーツ",
                "condition": "good",
                "size": "9",
                "listed_price_jpy": 58000,
                "sold_within_72h": True,
                "clearing_price_jpy": 55000,
                "first_seen_at": "2026-12-01T00:00:00+00:00",
                "resolved_at": "2026-12-03T00:00:00+00:00",
                "data_origin": "neon_production",
            }
        ]
    )

    rc = sync_cohorts_main(
        [
            "--db-path",
            str(db_path),
            "--baseline-out",
            str(baseline_out),
            "--stats",
        ]
    )
    assert rc == 0
    assert baseline_out.exists()

    loaded = PublicBaseline.load_json(baseline_out)
    assert loaded.source == "neon_production"
    assert loaded.total_records == 1
    assert loaded.predict_item("Visvim", "Footwear").bucket_key == "visvim::Footwear"

    out = json.loads(capsys.readouterr().out)
    assert out["baseline_total_records"] == 1
    assert out["lifecycle_stats"]["total_records"] == 1


def test_normalize_brand_slug_and_neon_query_structure() -> None:
    """Brand slug normalizer maps Mekke slugs/noise and SQL query uses single-pass CTE."""
    for cdg_slug in (
        "cdg_homme_plus",
        "cdg_homme_deux",
        "cdg_shirt",
        "tricots_cdg",
        "noir_keininomiya",
        "tao_cdg",
        "play_cdg",
    ):
        assert normalize_brand_slug(cdg_slug) == "Comme des Garcons"

    assert normalize_brand_slug("junya_watanabe") == "Junya Watanabe"
    for im_slug in ("pleats_please", "homme_plisse", "issey_miyake", "bao_bao"):
        assert normalize_brand_slug(im_slug) == "Issey Miyake"

    assert normalize_brand_slug("yohji_yamamoto") == "Yohji Yamamoto"
    assert normalize_brand_slug("ys") == "Yohji Yamamoto"
    assert normalize_brand_slug("undercover") == "Undercover"
    assert normalize_brand_slug("number_nine") == "Number Nine"
    assert normalize_brand_slug("kapital") == "Kapital"
    assert normalize_brand_slug("visvim") == "Visvim"
    assert normalize_brand_slug("needles") == "Needles"
    assert normalize_brand_slug("foo_bar") == "Foo Bar"

    for noise in (None, "", "  ", "needs_review", "NEEDS_REVIEW", "unknown", "unmatched", "none"):
        assert normalize_brand_slug(noise) == ""

    assert "WITH eligible AS" in _NEON_LIFECYCLE_QUERY
    assert "snap_agg AS" in _NEON_LIFECYCLE_QUERY
    assert "LEFT JOIN snap_agg" in _NEON_LIFECYCLE_QUERY
    assert "needs_review" in _NEON_LIFECYCLE_QUERY
    assert "ITEM_STATUS_SOLD_OUT" in _NEON_LIFECYCLE_QUERY


def _chronological_rows(n: int, origin: str = "neon_production") -> list[dict]:
    rows = []
    for i in range(n):
        first_seen = datetime(2026, 8, 1, tzinfo=timezone.utc).timestamp() + i * 3600
        first_seen_iso = datetime.fromtimestamp(first_seen, tz=timezone.utc).isoformat()
        rows.append(
            {
                "source_item_id": f"m4{i:010d}",
                "brand": "Visvim",
                "category": "Outerwear",
                "title": f"Visvim jacket {i}",
                "condition": "good",
                "size": "L",
                "listed_price_jpy": 30000 + i * 100,
                "sold_within_72h": i % 3 == 0,
                "clearing_price_jpy": 29000 + i * 100,
                "first_seen_at": first_seen_iso,
                "resolved_at": first_seen_iso,
                "data_origin": origin,
            }
        )
    return rows


def test_load_chronological_split_is_disjoint_80_20(tmp_path: Path) -> None:
    """>=20 rows split 80/20 chronologically; train strictly precedes holdout, no overlap."""
    store = CohortStore(db_path=tmp_path / "cohorts.db")
    # Insert out of order to prove ordering comes from first_seen_at, not insertion.
    rows = _chronological_rows(50)
    assert store.upsert_historical_records(list(reversed(rows))) == 50

    all_rows = store.load_chronological_split(split="all")
    train = store.load_chronological_split(split="train")
    holdout = store.load_chronological_split(split="holdout")

    assert len(all_rows) == 50
    assert len(train) == 40
    assert len(holdout) == 10
    train_ids = {r["source_item_id"] for r in train}
    holdout_ids = {r["source_item_id"] for r in holdout}
    assert train_ids.isdisjoint(holdout_ids)
    assert train_ids | holdout_ids == {r["source_item_id"] for r in all_rows}
    assert max(r["first_seen_at"] for r in train) < min(r["first_seen_at"] for r in holdout)
    assert [r["source_item_id"] for r in train + holdout] == [
        r["source_item_id"] for r in all_rows
    ]

    # data_origin filter and invalid split name
    assert store.load_chronological_split(split="train", data_origin="synthetic_simulation") == []
    with pytest.raises(ValueError):
        store.load_chronological_split(split="validation")


def test_load_chronological_split_small_tables_are_not_split(tmp_path: Path) -> None:
    store = CohortStore(db_path=tmp_path / "small.db")
    store.upsert_historical_records(_chronological_rows(10))
    assert len(store.load_chronological_split(split="train")) == 10
    assert len(store.load_chronological_split(split="holdout")) == 10


def test_sample_resolved_backtest_cohort_holdout_only(tmp_path: Path) -> None:
    """holdout_only=True samples exclusively from the unseen 20% chronological holdout."""
    store = CohortStore(db_path=tmp_path / "cohorts.db")
    store.upsert_historical_records(_chronological_rows(50))
    holdout_ids = {r["source_item_id"] for r in store.load_chronological_split(split="holdout")}
    train_ids = {r["source_item_id"] for r in store.load_chronological_split(split="train")}

    items, outcomes, origin = store.sample_resolved_backtest_cohort(
        "holdout-cohort", size=8, seed=5
    )
    assert origin == "neon_production"
    assert len(items) == 8 and len(outcomes) == 8
    assert {it["item_id"] for it in items} <= holdout_ids

    # Requesting more than the holdout holds returns the whole holdout, never train rows.
    big_items, _, _ = store.sample_resolved_backtest_cohort("holdout-big", size=48, seed=5)
    assert {it["item_id"] for it in big_items} == holdout_ids

    all_items, _, _ = store.sample_resolved_backtest_cohort(
        "all-cohort", size=48, seed=5, holdout_only=False
    )
    assert len(all_items) == 48
    assert {it["item_id"] for it in all_items} & train_ids


def test_outcome_snapshot_hash_signature_and_rescore_tamper_detection(tmp_path: Path) -> None:
    """Outcome hash/signature detect tampering and rescore.py replays V2.1 records cleanly."""
    val_wallet = bt.Wallet(path=str(tmp_path), name="val_out", hotkey="val_hk")
    val_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    val_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    other_wallet = bt.Wallet(path=str(tmp_path), name="other_out", hotkey="other_hk")
    other_wallet.create_new_coldkey(n_words=12, use_password=False, overwrite=True)
    other_wallet.create_new_hotkey(n_words=12, use_password=False, overwrite=True)

    cohort_id = "cohort-v21-outcome-01"
    item_ids = [f"m7000000000{i}" for i in range(4)]
    outcomes_list = [
        ItemOutcome(
            item_id=item_id,
            sold_within_horizon=(idx < 2),
            clearing_price_jpy=18000 if idx < 2 else 20000,
            resolved_at=MOCK_ANCHOR_TIMESTAMP + 72 * 3600,
            resolution_error=False,
        )
        for idx, item_id in enumerate(item_ids)
    ]

    # Canonical hash is order-independent and changes on any outcome mutation.
    hash_a = compute_outcome_snapshot_hash(outcomes_list)
    hash_b = compute_outcome_snapshot_hash(list(reversed(outcomes_list)))
    assert hash_a == hash_b
    tampered_outcomes = [
        outcomes_list[0].model_copy(update={"clearing_price_jpy": 18001}),
        *outcomes_list[1:],
    ]
    assert compute_outcome_snapshot_hash(tampered_outcomes) != hash_a

    out_hash, out_hotkey, out_sig = sign_outcome_snapshot(
        cohort_id, outcomes_list, val_wallet
    )
    assert out_hash == hash_a
    assert out_hotkey == val_wallet.hotkey.ss58_address
    assert verify_outcome_signature(cohort_id, out_hash, out_hotkey, out_sig) is True
    assert verify_outcome_signature("wrong-cohort", out_hash, out_hotkey, out_sig) is False
    assert (
        verify_outcome_signature(
            cohort_id, out_hash, other_wallet.hotkey.ss58_address, out_sig
        )
        is False
    )
    assert verify_outcome_signature(cohort_id, "0" * 64, out_hotkey, out_sig) is False
    assert verify_outcome_signature(cohort_id, out_hash, out_hotkey, "bad_sig") is False

    # End-to-end rescore.py V2.1 replay and tamper detection.
    items = [
        ForecastItem(
            item_id=item_id,
            url=build_mercari_url(item_id),
            title=f"Kapital Jacket {idx}",
            brand="Kapital",
            category="Outerwear",
            condition=ItemCondition.GOOD,
            size="M",
            listed_price_jpy=20000,
            snapshot_timestamp=MOCK_ANCHOR_TIMESTAMP,
            pricing_mode=PricingMode.FIXED_PRICE,
        )
        for idx, item_id in enumerate(item_ids)
    ]
    challenge = ForecastChallenge(
        cohort_id=cohort_id,
        created_at=MOCK_ANCHOR_TIMESTAMP,
        items=items,
        snapshot_hash=compute_snapshot_hash(items),
        data_origin="synthetic_simulation",
        pricing_mode=PricingMode.FIXED_PRICE,
    )
    challenge = sign_challenge_snapshot(challenge, val_wallet)

    outcomes_map = {o.item_id: o for o in outcomes_list}
    baseline = {item.item_id: (0.5, 20000) for item in items}
    forecasts = [
        ItemForecast(
            item_id=o.item_id,
            sale_prob_72h=0.85 if o.sold_within_horizon else 0.15,
            predicted_price_jpy=o.clearing_price_jpy,
        )
        for o in outcomes_list
    ]
    hk = "5MinerHonestV21"
    salt = "salt-v21"
    sub = MinerForecastSubmission(
        miner_hotkey=hk,
        commitment_hash=compute_commitment_hash(cohort_id, hk, salt, forecasts),
        committed_at=MOCK_ANCHOR_TIMESTAMP + 10,
        salt=salt,
        forecasts=forecasts,
    )
    cfg = ForecastScoringConfig.production_v2()
    res = score_forecast_submissions(challenge, [sub], outcomes_map, baseline, config=cfg)

    record = {
        "schema_version": "forecast_v2",
        "round_id": 1,
        "challenge": challenge.model_dump(mode="json"),
        "outcomes": {k: v.model_dump(mode="json") for k, v in outcomes_map.items()},
        "outcome_snapshot_hash": out_hash,
        "outcome_validator_hotkey": out_hotkey,
        "outcome_validator_signature": out_sig,
        "baseline_estimates": {k: list(v) for k, v in baseline.items()},
        "scoring_config": cfg.model_dump(mode="json"),
        "pricing_mode": PricingMode.FIXED_PRICE.value,
        "miners": [
            {
                "miner_hotkey": hk,
                "submission": sub.model_dump(mode="json"),
                "commitment_verified": True,
                "scoring_result": res[hk].model_dump(mode="json"),
            }
        ],
        "weights": [1.0],
    }

    checked, mismatches = audit_record(record)
    assert (checked, mismatches) == (1, 0)

    # Tampering outcome_snapshot_hash triggers mismatch.
    bad_hash_record = {**record, "outcome_snapshot_hash": "f" * 64}
    assert audit_record(bad_hash_record)[1] >= 1

    # Tampering outcome_validator_signature triggers mismatch.
    bad_sig_record = {**record, "outcome_validator_signature": "00" * 64}
    assert audit_record(bad_sig_record)[1] >= 1

    # Tampering resolved clearing_price_jpy triggers outcome_snapshot_hash mismatch.
    tampered_outcomes_dict = {
        k: v.model_dump(mode="json") for k, v in outcomes_map.items()
    }
    tampered_outcomes_dict[item_ids[0]]["clearing_price_jpy"] = 19999
    bad_outcome_record = {**record, "outcomes": tampered_outcomes_dict}
    assert audit_record(bad_outcome_record)[1] >= 1
