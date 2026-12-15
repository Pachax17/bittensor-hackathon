"""Durable SQLite cohort store, cryptographic snapshot signing, and read-only Neon sync."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import random
import sqlite3
from typing import Any, Iterator, Mapping, Optional, Sequence

import bittensor as bt

from subnet.mercari import (
    MOCK_ANCHOR_TIMESTAMP,
    MOCK_CATALOG,
    build_mercari_url,
    normalize_condition,
    refine_category,
)
from subnet.protocol import (
    ITEM_ID_PATTERN,
    ItemOutcome,
    ListingStatus,
    compute_outcome_snapshot_hash,
)
from subnet.scoring import normalize_brand_text

_SOLD_STATUSES = ("ITEM_STATUS_SOLD_OUT", "ITEM_STATUS_TRADING", "sold")

CHRONOLOGICAL_TRAIN_FRACTION = 0.80
MIN_CHRONOLOGICAL_SPLIT_RECORDS = 20

_NOISE_BRANDS = frozenset({"needs_review", "unknown", "unmatched", "none", ""})

_BRAND_SLUG_MAP: dict[str, str] = {
    "cdg_homme_plus": "Comme des Garcons",
    "cdg_homme_deux": "Comme des Garcons",
    "cdg_homme": "Comme des Garcons",
    "cdg_shirt": "Comme des Garcons",
    "tricots_cdg": "Comme des Garcons",
    "noir_keininomiya": "Comme des Garcons",
    "tao_cdg": "Comme des Garcons",
    "play_cdg": "Comme des Garcons",
    "cdg": "Comme des Garcons",
    "comme_des_garcons": "Comme des Garcons",
    "junya_watanabe": "Junya Watanabe",
    "pleats_please": "Issey Miyake",
    "homme_plisse": "Issey Miyake",
    "issey_miyake": "Issey Miyake",
    "bao_bao": "Issey Miyake",
    "yohji_yamamoto": "Yohji Yamamoto",
    "ys": "Yohji Yamamoto",
    "undercover": "Undercover",
    "number_nine": "Number Nine",
    "kapital": "Kapital",
    "visvim": "Visvim",
    "needles": "Needles",
}


def normalize_brand_slug(raw_brand: Optional[str]) -> str:
    """Normalize a Mekke.co brand slug into a canonical display name, or '' if noise."""
    if raw_brand is None:
        return ""
    cleaned = str(raw_brand).strip()
    lowered = cleaned.lower()
    if lowered in _NOISE_BRANDS:
        return ""
    slug = lowered.replace("-", "_").replace(" ", "_")
    if slug in _BRAND_SLUG_MAP:
        return _BRAND_SLUG_MAP[slug]
    if "_" in cleaned:
        return " ".join(part.capitalize() for part in cleaned.split("_") if part)
    if cleaned == lowered:
        return " ".join(part.capitalize() for part in cleaned.split() if part)
    return cleaned


_NEON_LIFECYCLE_QUERY = """
WITH eligible AS (
    SELECT
        ll.source_item_id,
        ll.brand,
        ll.title_en,
        ll.first_seen_at,
        ll.last_seen_at,
        ll.gone_at,
        ll.status_last,
        ll.price_jpy_last
    FROM listing_lifecycle ll
    WHERE ll.first_seen_at IS NOT NULL
      AND ll.first_seen_at <= now() - (%s * interval '1 hour')
      AND ll.source_item_id ~ '^m[0-9]{11}$'
      AND ll.brand IS NOT NULL
      AND lower(trim(ll.brand)) NOT IN ('needs_review', 'unknown', 'unmatched', 'none', '')
      AND NOT (
          ll.status_last = 'ITEM_STATUS_SOLD_OUT'
          AND ll.gone_at IS NULL
          AND ll.first_seen_at = ll.last_seen_at
      )
),
snap_agg AS (
    SELECT
        ls.source_item_id,
        (ARRAY_AGG(ls.status ORDER BY ls.run_at ASC)
            FILTER (WHERE ls.run_at >= e.first_seen_at))[1] AS first_status,
        (ARRAY_AGG(ls.price_jpy ORDER BY ls.run_at ASC)
            FILTER (WHERE ls.run_at >= e.first_seen_at AND ls.price_jpy IS NOT NULL AND ls.price_jpy > 0))[1] AS first_price_jpy,
        BOOL_OR(
            ls.run_at >= e.first_seen_at
            AND ls.run_at <= e.first_seen_at + interval '72 hours'
            AND ls.status IN ('ITEM_STATUS_SOLD_OUT', 'ITEM_STATUS_TRADING', 'sold')
        ) AS sold_in_snap_72h,
        (ARRAY_AGG(ls.price_jpy ORDER BY ls.run_at DESC)
            FILTER (WHERE ls.run_at >= e.first_seen_at AND ls.run_at <= e.first_seen_at + interval '72 hours' AND ls.price_jpy IS NOT NULL AND ls.price_jpy > 0))[1] AS clearing_price_72h,
        (ARRAY_AGG(ls.condition_norm ORDER BY ls.run_at DESC)
            FILTER (WHERE ls.condition_norm IS NOT NULL AND ls.condition_norm <> ''))[1] AS condition_norm,
        (ARRAY_AGG(ls.size_norm ORDER BY ls.run_at DESC)
            FILTER (WHERE ls.size_norm IS NOT NULL AND ls.size_norm <> ''))[1] AS size_norm
    FROM listing_snapshots ls
    JOIN eligible e ON e.source_item_id = ls.source_item_id
    GROUP BY ls.source_item_id
)
SELECT
    e.source_item_id,
    e.brand,
    e.title_en,
    e.first_seen_at,
    e.gone_at,
    e.price_jpy_last,
    COALESCE(sa.first_price_jpy, e.price_jpy_last) AS listed_price_jpy,
    (
        (e.gone_at IS NOT NULL AND e.gone_at <= e.first_seen_at + interval '72 hours')
        OR COALESCE(sa.sold_in_snap_72h, FALSE)
    ) AS sold_within_72h,
    COALESCE(sa.clearing_price_72h, e.price_jpy_last) AS clearing_price_jpy,
    sa.condition_norm,
    sa.size_norm
FROM eligible e
LEFT JOIN snap_agg sa ON sa.source_item_id = e.source_item_id
WHERE COALESCE(sa.first_status, '') <> 'ITEM_STATUS_SOLD_OUT'
ORDER BY e.first_seen_at ASC
""".strip()

_NEON_SELECT_COLUMNS: tuple[str, ...] = (
    "source_item_id",
    "brand",
    "title_en",
    "first_seen_at",
    "gone_at",
    "price_jpy_last",
    "listed_price_jpy",
    "sold_within_72h",
    "clearing_price_jpy",
    "condition_norm",
    "size_norm",
)


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _snapshot_sign_payload(challenge: Any) -> bytes:
    cohort_id = _get_field(challenge, "cohort_id")
    created_at = _get_field(challenge, "created_at")
    horizon_hours = _get_field(challenge, "horizon_hours")
    snapshot_hash = _get_field(challenge, "snapshot_hash")
    if cohort_id is None or created_at is None or horizon_hours is None or snapshot_hash is None:
        raise ValueError("Challenge is missing required snapshot fields for signing.")
    return f"{cohort_id}|{int(created_at)}|{float(horizon_hours)}|{snapshot_hash}".encode("utf-8")


def _keypair_for_ss58(ss58_address: str) -> Any:
    keypair_cls = getattr(bt, "Keypair", None) or bt.sp_core.Keypair
    return keypair_cls(ss58_address=ss58_address)


def sign_challenge_snapshot(challenge: Any, wallet: bt.Wallet) -> Any:
    """Sign a forecast challenge snapshot with the validator's Bittensor hotkey."""
    payload = _snapshot_sign_payload(challenge)
    sig_hex = bytes(wallet.hotkey.sign(payload)).hex()
    hotkey = str(wallet.hotkey.ss58_address)

    if isinstance(challenge, dict):
        challenge["validator_hotkey"] = hotkey
        challenge["validator_signature"] = sig_hex
        return challenge

    try:
        setattr(challenge, "validator_hotkey", hotkey)
        setattr(challenge, "validator_signature", sig_hex)
        return challenge
    except (AttributeError, TypeError, ValueError):
        if hasattr(challenge, "model_copy"):
            return challenge.model_copy(
                update={"validator_hotkey": hotkey, "validator_signature": sig_hex}
            )
        raise


def verify_challenge_signature(challenge: Any) -> bool:
    """Verify the validator hotkey signature over a forecast challenge snapshot."""
    hotkey = _get_field(challenge, "validator_hotkey")
    signature = _get_field(challenge, "validator_signature")
    if not hotkey or not signature:
        return False

    try:
        payload = _snapshot_sign_payload(challenge)
        sig_str = str(signature).strip()
        if sig_str.startswith(("0x", "0X")):
            sig_str = sig_str[2:]
        sig_bytes = bytes.fromhex(sig_str)
        keypair = _keypair_for_ss58(str(hotkey))
        return bool(keypair.verify(payload, sig_bytes))
    except Exception:
        return False


def _outcome_sign_payload(cohort_id: str, outcome_snapshot_hash: str) -> str:
    if not cohort_id or not outcome_snapshot_hash:
        raise ValueError(
            "cohort_id and outcome_snapshot_hash are required for outcome signing."
        )
    return f"{cohort_id}|outcomes|{outcome_snapshot_hash}"


def sign_outcome_snapshot(
    cohort_id: str,
    outcomes: Sequence[ItemOutcome],
    wallet: bt.Wallet,
) -> tuple[str, str, str]:
    """Sign resolved outcomes with the validator's hotkey, returning (hash, hotkey, sig)."""
    outcome_snapshot_hash = compute_outcome_snapshot_hash(outcomes)
    payload = _outcome_sign_payload(cohort_id, outcome_snapshot_hash).encode("utf-8")
    sig_hex = bytes(wallet.hotkey.sign(payload)).hex()
    hotkey = str(wallet.hotkey.ss58_address)
    return outcome_snapshot_hash, hotkey, sig_hex


def verify_outcome_signature(
    cohort_id: str,
    outcome_snapshot_hash: str,
    validator_hotkey: str,
    validator_signature: str,
) -> bool:
    """Verify the validator hotkey signature over a resolved outcome snapshot."""
    if (
        not cohort_id
        or not outcome_snapshot_hash
        or not validator_hotkey
        or not validator_signature
    ):
        return False

    try:
        payload = _outcome_sign_payload(cohort_id, outcome_snapshot_hash).encode(
            "utf-8"
        )
        sig_str = str(validator_signature).strip()
        if sig_str.startswith(("0x", "0X")):
            sig_str = sig_str[2:]
        sig_bytes = bytes.fromhex(sig_str)
        keypair = _keypair_for_ss58(str(validator_hotkey))
        return bool(keypair.verify(payload, sig_bytes))
    except Exception:
        return False


def _to_iso_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(value)


def _compute_resolved_at_iso(first_seen: Any, gone_at: Any) -> Optional[str]:
    if gone_at is not None:
        return _to_iso_str(gone_at)
    if isinstance(first_seen, datetime):
        dt = first_seen if first_seen.tzinfo is not None else first_seen.replace(tzinfo=timezone.utc)
        return (dt + timedelta(hours=72)).isoformat()
    if isinstance(first_seen, str) and first_seen:
        try:
            dt = datetime.fromisoformat(first_seen.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (dt + timedelta(hours=72)).isoformat()
        except ValueError:
            return first_seen
    return None


def _parse_iso_epoch(value: Optional[str], fallback: int) -> int:
    if not value:
        return fallback
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int(dt.timestamp()))
    except ValueError:
        return fallback


def _row_to_mapping(row: Any, description: Any) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    if isinstance(description, (list, tuple)) and description:
        cols = [getattr(col, "name", None) or col[0] for col in description]
        if len(cols) == len(row):
            return dict(zip(cols, row))
    if len(row) == len(_NEON_SELECT_COLUMNS):
        return dict(zip(_NEON_SELECT_COLUMNS, row))
    raise ValueError("Unexpected row width returned from Neon Postgres query.")


class CohortStore:
    """SQLite-backed durable store for historical lifecycles, cohorts, and commit-reveals."""

    def __init__(self, db_path: str | Path = Path("data/cohorts.db")) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")
        self._mem_conn: Optional[sqlite3.Connection] = None

        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            self._mem_conn = sqlite3.connect(":memory:")
            self._mem_conn.row_factory = sqlite3.Row

        self._init_schema()

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            assert self._mem_conn is not None
            conn = self._mem_conn
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        else:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS historical_lifecycle (
                    source_item_id TEXT PRIMARY KEY,
                    brand TEXT,
                    category TEXT,
                    title TEXT,
                    condition TEXT,
                    size TEXT,
                    listed_price_jpy INTEGER,
                    sold_within_72h INTEGER,
                    clearing_price_jpy INTEGER,
                    first_seen_at TEXT,
                    resolved_at TEXT,
                    data_origin TEXT
                );

                CREATE TABLE IF NOT EXISTS cohorts (
                    cohort_id TEXT PRIMARY KEY,
                    created_at INTEGER,
                    horizon_hours REAL,
                    snapshot_hash TEXT,
                    validator_hotkey TEXT,
                    validator_signature TEXT,
                    data_origin TEXT,
                    payload_json TEXT,
                    outcomes_json TEXT,
                    resolved_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS commitments (
                    cohort_id TEXT,
                    miner_hotkey TEXT,
                    commitment_hash TEXT,
                    committed_at INTEGER,
                    revealed_at INTEGER,
                    reveal_json TEXT,
                    PRIMARY KEY (cohort_id, miner_hotkey)
                );

                CREATE INDEX IF NOT EXISTS idx_historical_chronological
                ON historical_lifecycle (first_seen_at, source_item_id);
                """
            )

    def close(self) -> None:
        """Close in-memory SQLite connection if open."""
        if self._mem_conn is not None:
            self._mem_conn.close()
            self._mem_conn = None

    def upsert_historical_records(self, records: Sequence[Mapping[str, Any]]) -> int:
        """Insert or update historical lifecycle rows in SQLite."""
        rows_to_write: list[tuple[Any, ...]] = []
        for rec in records:
            item_id = str(rec.get("source_item_id", "")).strip()
            if not ITEM_ID_PATTERN.match(item_id):
                continue
            listed_price = int(rec.get("listed_price_jpy") or 0)
            clearing_price = int(rec.get("clearing_price_jpy") or 0)
            if listed_price <= 0 or clearing_price <= 0:
                continue
            rows_to_write.append(
                (
                    item_id,
                    str(rec.get("brand") or "").strip(),
                    str(rec.get("category") or "Other").strip(),
                    str(rec.get("title") or "").strip(),
                    str(rec.get("condition") or "unknown").strip(),
                    rec.get("size"),
                    listed_price,
                    1 if rec.get("sold_within_72h") else 0,
                    clearing_price,
                    rec.get("first_seen_at"),
                    rec.get("resolved_at"),
                    str(rec.get("data_origin") or "neon_production"),
                )
            )

        if not rows_to_write:
            return 0

        with self._session() as conn:
            conn.executemany(
                """
                INSERT INTO historical_lifecycle (
                    source_item_id, brand, category, title, condition, size,
                    listed_price_jpy, sold_within_72h, clearing_price_jpy,
                    first_seen_at, resolved_at, data_origin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_item_id) DO UPDATE SET
                    brand = excluded.brand,
                    category = excluded.category,
                    title = excluded.title,
                    condition = excluded.condition,
                    size = excluded.size,
                    listed_price_jpy = excluded.listed_price_jpy,
                    sold_within_72h = excluded.sold_within_72h,
                    clearing_price_jpy = excluded.clearing_price_jpy,
                    first_seen_at = excluded.first_seen_at,
                    resolved_at = excluded.resolved_at,
                    data_origin = excluded.data_origin
                """,
                rows_to_write,
            )
        return len(rows_to_write)

    def load_historical_records(
        self,
        data_origin: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Load historical lifecycle records from SQLite."""
        sql = "SELECT * FROM historical_lifecycle"
        params: list[Any] = []
        if data_origin is not None:
            sql += " WHERE data_origin = ?"
            params.append(data_origin)
        sql += " ORDER BY source_item_id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        with self._session() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def load_chronological_split(
        self,
        split: str = "all",
        data_origin: Optional[str] = None,
        train_fraction: float = CHRONOLOGICAL_TRAIN_FRACTION,
    ) -> list[dict[str, Any]]:
        """Load historical lifecycle rows ordered chronologically, optionally sliced by train/holdout."""
        if split not in {"all", "train", "holdout"}:
            raise ValueError(
                f"Invalid chronological split {split!r}; expected 'all', 'train', or 'holdout'."
            )

        sql = "SELECT * FROM historical_lifecycle"
        params: list[Any] = []
        if data_origin is not None:
            sql += " WHERE data_origin = ?"
            params.append(data_origin)
        sql += " ORDER BY COALESCE(first_seen_at, '') ASC, source_item_id ASC"

        with self._session() as conn:
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]

        if split == "all" or len(rows) < MIN_CHRONOLOGICAL_SPLIT_RECORDS:
            return rows

        split_idx = max(1, min(len(rows) - 1, int(len(rows) * train_fraction)))
        if split == "train":
            return rows[:split_idx]
        return rows[split_idx:]

    def get_lifecycle_stats(self) -> dict[str, Any]:
        """Compute aggregate statistics over SQLite historical_lifecycle rows."""
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT brand, sold_within_72h, first_seen_at
                FROM historical_lifecycle
                """
            ).fetchall()

        total = len(rows)
        sold_72h = sum(1 for r in rows if int(r["sold_within_72h"] or 0) == 1)
        brands: set[str] = set()
        for r in rows:
            if r["brand"]:
                norm_b = normalize_brand_text(str(r["brand"]))
                if norm_b:
                    brands.add(norm_b)
        seen_dates = sorted(str(r["first_seen_at"]) for r in rows if r["first_seen_at"])
        return {
            "total_records": total,
            "sold_72h_count": sold_72h,
            "overall_sale_rate_72h": round(sold_72h / total, 6) if total else 0.0,
            "brands_count": len(brands),
            "earliest_first_seen": seen_dates[0] if seen_dates else None,
            "latest_first_seen": seen_dates[-1] if seen_dates else None,
        }

    def save_cohort(
        self,
        cohort_id: str,
        created_at: int,
        horizon_hours: float,
        snapshot_hash: str,
        validator_hotkey: Optional[str],
        validator_signature: Optional[str],
        data_origin: str,
        payload_json: str,
        outcomes_json: Optional[str] = None,
        resolved_at: Optional[int] = None,
    ) -> None:
        """Persist or update a forecast cohort snapshot."""
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO cohorts (
                    cohort_id, created_at, horizon_hours, snapshot_hash,
                    validator_hotkey, validator_signature, data_origin,
                    payload_json, outcomes_json, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cohort_id) DO UPDATE SET
                    created_at = excluded.created_at,
                    horizon_hours = excluded.horizon_hours,
                    snapshot_hash = excluded.snapshot_hash,
                    validator_hotkey = excluded.validator_hotkey,
                    validator_signature = excluded.validator_signature,
                    data_origin = excluded.data_origin,
                    payload_json = excluded.payload_json,
                    outcomes_json = COALESCE(excluded.outcomes_json, cohorts.outcomes_json),
                    resolved_at = COALESCE(excluded.resolved_at, cohorts.resolved_at)
                """,
                (
                    cohort_id,
                    int(created_at),
                    float(horizon_hours),
                    snapshot_hash,
                    validator_hotkey,
                    validator_signature,
                    data_origin,
                    payload_json,
                    outcomes_json,
                    resolved_at,
                ),
            )

    def get_cohort(self, cohort_id: str) -> Optional[dict[str, Any]]:
        """Fetch a stored cohort by ID."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM cohorts WHERE cohort_id = ?",
                (cohort_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def save_outcomes(self, cohort_id: str, outcomes_json: str, resolved_at: int) -> None:
        """Record ground-truth outcomes for a resolved cohort."""
        with self._session() as conn:
            conn.execute(
                """
                UPDATE cohorts
                SET outcomes_json = ?, resolved_at = ?
                WHERE cohort_id = ?
                """,
                (outcomes_json, int(resolved_at), cohort_id),
            )

    def list_unresolved_cohorts(self) -> list[dict[str, Any]]:
        """List cohorts that do not yet have resolved outcomes."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM cohorts WHERE resolved_at IS NULL ORDER BY created_at ASC"
            ).fetchall()
            return [dict(row) for row in rows]

    def save_commitment(
        self,
        cohort_id: str,
        miner_hotkey: str,
        commitment_hash: str,
        committed_at: int,
    ) -> None:
        """Persist a miner's sealed commitment hash for a cohort."""
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO commitments (
                    cohort_id, miner_hotkey, commitment_hash, committed_at, revealed_at, reveal_json
                ) VALUES (?, ?, ?, ?, NULL, NULL)
                ON CONFLICT(cohort_id, miner_hotkey) DO UPDATE SET
                    commitment_hash = excluded.commitment_hash,
                    committed_at = excluded.committed_at
                """,
                (cohort_id, miner_hotkey, commitment_hash, int(committed_at)),
            )

    def save_reveal(
        self,
        cohort_id: str,
        miner_hotkey: str,
        revealed_at: int,
        reveal_json: str,
    ) -> None:
        """Persist a miner's revealed forecast payload for a cohort."""
        with self._session() as conn:
            conn.execute(
                """
                UPDATE commitments
                SET revealed_at = ?, reveal_json = ?
                WHERE cohort_id = ? AND miner_hotkey = ?
                """,
                (int(revealed_at), reveal_json, cohort_id, miner_hotkey),
            )

    def list_commitments(self, cohort_id: str) -> list[dict[str, Any]]:
        """Return all commitments/reveals for a cohort."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM commitments WHERE cohort_id = ? ORDER BY committed_at ASC",
                (cohort_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def sync_from_neon(
        self,
        database_url: Optional[str] = None,
        min_age_hours: float = 72.0,
    ) -> dict[str, Any]:
        """Strict read-only sync from Mekke.co Neon Postgres into local SQLite.

        Never logs, prints, or includes database URLs, hostnames, or credentials
        in exceptions or returned statistics.
        """
        from dotenv import load_dotenv
        import psycopg

        load_dotenv()
        url = database_url if database_url is not None else os.environ.get("DATABASE_URL")
        if not url or not str(url).strip():
            raise ValueError("DATABASE_URL is not configured.")

        normalized_records: list[dict[str, Any]] = []
        try:
            with psycopg.connect(url) as conn:
                try:
                    conn.read_only = True
                except AttributeError:
                    pass
                conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;")
                conn.execute("SET statement_timeout = '30s';")
                cur = conn.execute(_NEON_LIFECYCLE_QUERY, (float(min_age_hours),))
                raw_rows = cur.fetchall()
                description = getattr(cur, "description", None)
        except Exception as exc:
            raise RuntimeError(f"Neon read-only sync failed ({type(exc).__name__}).") from None

        for raw_row in raw_rows:
            row = _row_to_mapping(raw_row, description)
            item_id = str(row.get("source_item_id") or "").strip()
            if not ITEM_ID_PATTERN.match(item_id):
                continue

            brand = normalize_brand_slug(row.get("brand"))
            if not brand:
                continue

            title_en = str(row.get("title_en") or "").strip()
            listed_raw = row.get("listed_price_jpy") or row.get("price_jpy_last") or 0
            clearing_raw = row.get("clearing_price_jpy") or row.get("price_jpy_last") or listed_raw or 0
            try:
                listed_price = int(listed_raw)
                clearing_price = int(clearing_raw)
            except (TypeError, ValueError):
                continue

            if listed_price <= 0 or clearing_price <= 0:
                continue

            first_seen_raw = row.get("first_seen_at")
            gone_raw = row.get("gone_at")
            sold_within_72h = bool(row.get("sold_within_72h"))
            category = refine_category(None, title_en)
            condition = normalize_condition(row.get("condition_norm")).value
            size = str(row["size_norm"]).strip() if row.get("size_norm") else None

            normalized_records.append(
                {
                    "source_item_id": item_id,
                    "brand": brand,
                    "category": category,
                    "title": title_en or f"{brand} {category}",
                    "condition": condition,
                    "size": size,
                    "listed_price_jpy": listed_price,
                    "sold_within_72h": 1 if sold_within_72h else 0,
                    "clearing_price_jpy": clearing_price,
                    "first_seen_at": _to_iso_str(first_seen_raw),
                    "resolved_at": _compute_resolved_at_iso(first_seen_raw, gone_raw),
                    "data_origin": "neon_production",
                }
            )

        imported_count = self.upsert_historical_records(normalized_records)
        sold_72h_count = sum(1 for r in normalized_records if r["sold_within_72h"] == 1)
        brands: set[str] = set()
        for r in normalized_records:
            norm_b = normalize_brand_text(r["brand"])
            if norm_b:
                brands.add(norm_b)
        seen_dates = sorted(r["first_seen_at"] for r in normalized_records if r["first_seen_at"])

        return {
            "imported_count": imported_count,
            "sold_72h_count": sold_72h_count,
            "overall_sale_rate_72h": round(sold_72h_count / imported_count, 6)
            if imported_count
            else 0.0,
            "brands_count": len(brands),
            "earliest_first_seen": seen_dates[0] if seen_dates else None,
            "latest_first_seen": seen_dates[-1] if seen_dates else None,
        }

    def sample_resolved_backtest_cohort(
        self,
        cohort_id: str,
        size: int = 48,
        seed: int = 42,
        holdout_only: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        """Sample a deterministic resolved cohort from SQLite or synthetic fallback."""
        target_split = "holdout" if holdout_only else "all"
        rows = self.load_chronological_split(split=target_split, data_origin="neon_production")
        if not rows:
            rows = self.load_chronological_split(split=target_split)

        rng = random.Random(f"{cohort_id}:{seed}")
        target_size = max(1, int(size))

        if rows:
            sample_count = min(target_size, len(rows))
            sampled = rng.sample(rows, sample_count) if len(rows) > sample_count else list(rows)
            origin_set = {str(r.get("data_origin") or "neon_production") for r in sampled}
            data_origin = (
                "neon_production"
                if "neon_production" in origin_set
                else next(iter(origin_set))
            )

            items: list[dict[str, Any]] = []
            outcomes: list[dict[str, Any]] = []
            for idx, row in enumerate(sampled):
                item_id = str(row["source_item_id"])
                snap_ts = _parse_iso_epoch(
                    row.get("first_seen_at"), MOCK_ANCHOR_TIMESTAMP - 72 * 3600 + idx
                )
                resolved_ts = _parse_iso_epoch(row.get("resolved_at"), snap_ts + 72 * 3600)
                brand = str(row.get("brand") or "Unknown")
                category = str(row.get("category") or "Other")
                title = str(row.get("title") or f"{brand} {category}")
                listed_price = max(1, int(row["listed_price_jpy"]))
                clearing_price = max(1, int(row["clearing_price_jpy"]))

                items.append(
                    {
                        "item_id": item_id,
                        "url": build_mercari_url(item_id),
                        "title": title,
                        "brand": brand,
                        "category": category,
                        "condition": str(row.get("condition") or "good"),
                        "size": row.get("size"),
                        "listed_price_jpy": listed_price,
                        "snapshot_timestamp": snap_ts,
                    }
                )
                outcomes.append(
                    {
                        "item_id": item_id,
                        "sold_within_horizon": bool(row.get("sold_within_72h")),
                        "clearing_price_jpy": clearing_price,
                        "resolved_at": resolved_ts,
                        "resolution_error": False,
                    }
                )
            return items, outcomes, data_origin

        # Explicit synthetic fallback when SQLite historical_lifecycle is empty.
        catalog = sorted(MOCK_CATALOG, key=lambda listing: listing.item_id)
        sample_count = min(target_size, len(catalog))
        sampled_catalog = (
            rng.sample(catalog, sample_count) if len(catalog) > sample_count else list(catalog)
        )

        items = []
        outcomes = []
        for listing in sampled_catalog:
            snap_ts = listing.created_timestamp or MOCK_ANCHOR_TIMESTAMP
            if listing.status == ListingStatus.SOLD:
                sold_72h = True
                clearing_price = max(1, int(round(listing.price_jpy * rng.uniform(0.92, 0.99))))
            else:
                sold_72h = rng.random() < 0.30
                clearing_price = (
                    max(1, int(round(listing.price_jpy * rng.uniform(0.91, 0.98))))
                    if sold_72h
                    else listing.price_jpy
                )
            items.append(
                {
                    "item_id": listing.item_id,
                    "url": listing.url,
                    "title": listing.title,
                    "brand": listing.brand,
                    "category": listing.category,
                    "condition": listing.condition.value,
                    "size": listing.size,
                    "listed_price_jpy": listing.price_jpy,
                    "snapshot_timestamp": snap_ts,
                }
            )
            outcomes.append(
                {
                    "item_id": listing.item_id,
                    "sold_within_horizon": sold_72h,
                    "clearing_price_jpy": clearing_price,
                    "resolved_at": snap_ts + 72 * 3600,
                    "resolution_error": False,
                }
            )

        return items, outcomes, "synthetic_simulation"
