"""Deterministic Option B scoring engine with hard anti-cheat elimination gates."""

from __future__ import annotations

import math
import re
from typing import Mapping, Optional
import unicodedata

from pydantic import BaseModel, Field

from subnet.mercari import SpotCheckResult, parse_item_id
from subnet.protocol import MercariListing, ResaleIntelligenceSynapse

_GENERIC_UNKNOWN_BRANDS = frozenset(
    {
        "",
        "unknown",
        "none",
        "other",
        "n/a",
        "na",
        "不明",
        "なし",
        "その他",
        "ノーブランド",
        "no brand",
    }
)

# Canonical brand alias groups (each tuple shares symmetric equivalence across EN/JP spellings).
_BRAND_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("comme des garcons", "コムデギャルソン", "cdg", "シーディージー"),
    ("yohji yamamoto", "ヨウジヤマモト"),
    ("y's", "ワイズ"),
    ("needles", "ニードルス", "ニードルズ"),
    ("kapital", "キャピタル"),
    ("visvim", "ビズビム", "ヴィズヴィム", "ビズヴィム"),
    ("issey miyake", "イッセイミヤケ"),
    ("homme plisse", "オムプリッセ"),
    ("pleats please", "プリーツプリーズ"),
    ("bao bao", "バオバオ"),
    ("undercover", "アンダーカバー", "undercoverism", "アンダーカバイズム"),
    ("sacai", "サカイ"),
    ("junya watanabe", "ジュンヤワタナベ"),
    ("number (n)ine", "number nine", "ナンバーナイン"),
    ("auralee", "オーラリー"),
    ("comoli", "コモリ"),
    ("engineered garments", "エンジニアードガーメンツ", "エンジニアドガーメンツ"),
    ("south2 west8", "サウスツーウエストエイト"),
    ("neighborhood", "ネイバーフッド"),
    ("wtaps", "ダブルタップス"),
    ("a bathing ape", "bape", "アベイシングエイプ"),
    ("supreme", "シュプリーム"),
    ("maison margiela", "martin margiela", "メゾンマルジェラ", "マルタンマルジェラ", "マルジェラ"),
    ("rick owens", "リックオウエンス"),
    ("raf simons", "ラフシモンズ"),
    ("acne studios", "アクネストゥディオズ"),
    ("stone island", "ストーンアイランド"),
    ("chrome hearts", "クロムハーツ"),
    ("hysteric glamour", "ヒステリックグラマー"),
    ("stussy", "ステューシー"),
    ("porter", "ポーター", "yoshida & co", "吉田カバン"),
    ("nonnative", "ノンネイティブ"),
    ("sophnet", "ソフネット"),
    ("uniform experiment", "ユニフォームエクスペリメント"),
    ("wacko maria", "ワコマリア"),
    ("human made", "ヒューマンメイド"),
    ("fragment design", "フラグメントデザイン", "フラグメント"),
    ("mihara yasuhiro", "maison mihara yasuhiro", "ミハラヤスヒロ"),
    ("doublet", "ダブレット"),
    ("takahiromiyashita thesoloist", "thesoloist", "タカヒロミヤシタザソロイスト", "ソロイスト"),
    ("kenzo", "ケンゾー"),
    ("beams", "ビームス"),
    ("united arrows", "ユナイテッドアローズ"),
    ("graphpaper", "グラフペーパー"),
    ("daiwa pier39", "ダイワピア39"),
    ("arc'teryx", "arcteryx", "アークテリクス"),
    ("patagonia", "パタゴニア"),
    ("the north face", "ノースフェイス", "ザノースフェイス"),
)

# Parent brand -> dedicated sub-line aliases (asymmetric: querying parent accepts sub-lines).
_BRAND_SUBLINE_MAP: dict[str, tuple[str, ...]] = {
    "issey miyake": (
        "homme plisse",
        "オムプリッセ",
        "pleats please",
        "プリーツプリーズ",
        "bao bao",
        "バオバオ",
    ),
}

_INTRA_WORD_PUNCT_RE = re.compile(r"['’`\.()]")
_SEPARATOR_RE = re.compile(r"[^\w]+|_")
_MULTI_SPACE_RE = re.compile(r"\s+")


def _strip_latin_diacritics(text: str) -> str:
    """Apply NFKC and strip Latin accents while keeping Japanese dakuten intact."""
    normalized = unicodedata.normalize("NFKC", text)
    out: list[str] = []
    for ch in normalized:
        code = ord(ch)
        if 0x0300 <= code <= 0x036F:
            continue
        if code < 0x02B0 or "LATIN" in unicodedata.name(ch, ""):
            for sub in unicodedata.normalize("NFD", ch):
                if unicodedata.category(sub) != "Mn":
                    out.append(sub)
        else:
            out.append(ch)
    return "".join(out)


def _brand_forms(text: str) -> tuple[str, str, str]:
    """Return (spaced, tight_words, compact) normalized brand forms."""
    base = _strip_latin_diacritics(text).lower()
    spaced = _MULTI_SPACE_RE.sub(" ", _SEPARATOR_RE.sub(" ", base)).strip()
    tight_base = _INTRA_WORD_PUNCT_RE.sub("", base)
    tight = _MULTI_SPACE_RE.sub(" ", _SEPARATOR_RE.sub(" ", tight_base)).strip()
    compact = spaced.replace(" ", "")
    return spaced, tight, compact


def normalize_brand_text(text: str) -> str:
    """Normalize a brand string (NFKC, Latin diacritics stripped, punctuation collapsed)."""
    return _brand_forms(text)[0]


def _build_brand_index() -> tuple[dict[str, str], dict[str, tuple[str, ...]], list[tuple[str, tuple[str, str, str]]]]:
    alias_to_canonical: dict[str, str] = {}
    canonical_aliases: dict[str, tuple[str, ...]] = {}
    ordered_patterns: list[tuple[str, tuple[str, str, str]]] = []

    for group in _BRAND_ALIAS_GROUPS:
        canonical = normalize_brand_text(group[0])
        expanded: list[str] = []
        seen: set[str] = set()
        for raw_alias in group:
            spaced, tight, compact = _brand_forms(raw_alias)
            for key in (spaced, tight, compact):
                if key:
                    alias_to_canonical[key] = canonical
            if spaced and spaced not in seen:
                seen.add(spaced)
                expanded.append(spaced)
            ordered_patterns.append((canonical, (spaced, tight, compact)))
        canonical_aliases[canonical] = tuple(expanded)

    ordered_patterns.sort(key=lambda pair: len(pair[1][2]), reverse=True)
    return alias_to_canonical, canonical_aliases, ordered_patterns


_ALIAS_TO_CANONICAL, _CANONICAL_TO_ALIASES, _ORDERED_BRAND_PATTERNS = _build_brand_index()


def _text_contains_brand_term(
    haystack_spaced: str,
    haystack_tight: str,
    haystack_compact: str,
    term_spaced: str,
    term_tight: str,
    term_compact: str,
) -> bool:
    if not term_compact:
        return False
    if term_compact.isascii():
        for hay, trm in ((haystack_spaced, term_spaced), (haystack_tight, term_tight)):
            if trm and re.search(rf"(?<![a-z0-9]){re.escape(trm)}(?![a-z0-9])", hay):
                return True
        if len(term_compact) >= 8 and term_compact in haystack_compact:
            return True
        return False
    return term_compact in haystack_compact


def resolve_brand_key(brand: str) -> str:
    """Resolve a brand string to its canonical lowercase ASCII key when known."""
    spaced, tight, compact = _brand_forms(brand)
    if not compact:
        return ""
    for key in (spaced, tight, compact):
        if key in _ALIAS_TO_CANONICAL:
            return _ALIAS_TO_CANONICAL[key]
    for canonical, (t_spaced, t_tight, t_compact) in _ORDERED_BRAND_PATTERNS:
        if _text_contains_brand_term(spaced, tight, compact, t_spaced, t_tight, t_compact):
            return canonical
    return spaced


def _expand_query_brand_terms(query_brand: str) -> list[tuple[str, str, str]]:
    spaced, tight, compact = _brand_forms(query_brand)
    if not compact:
        return []

    terms: list[tuple[str, str, str]] = [(spaced, tight, compact)]
    seen = {compact}

    canonical = _ALIAS_TO_CANONICAL.get(spaced) or _ALIAS_TO_CANONICAL.get(tight) or _ALIAS_TO_CANONICAL.get(compact)
    if canonical is not None:
        candidates = list(_CANONICAL_TO_ALIASES.get(canonical, ()))
        candidates.extend(_BRAND_SUBLINE_MAP.get(canonical, ()))
        for alias in candidates:
            forms = _brand_forms(alias)
            if forms[2] and forms[2] not in seen:
                seen.add(forms[2])
                terms.append(forms)
    return terms


def is_generic_unknown_brand(brand: str) -> bool:
    """Return True if brand is empty or a generic placeholder like 'Unknown'."""
    return normalize_brand_text(brand) in _GENERIC_UNKNOWN_BRANDS


def matches_brand(
    query_brand: str,
    listing_brand: str,
    listing_title: str = "",
) -> bool:
    """Check whether listing_brand or listing_title matches query_brand (EN/JP aliases & punctuation)."""
    terms = _expand_query_brand_terms(query_brand)
    if not terms:
        return True

    brand_forms = _brand_forms(listing_brand)
    title_forms = _brand_forms(listing_title) if listing_title else ("", "", "")

    for t_spaced, t_tight, t_compact in terms:
        if brand_forms[2] and _text_contains_brand_term(
            brand_forms[0], brand_forms[1], brand_forms[2], t_spaced, t_tight, t_compact
        ):
            return True
        if title_forms[2] and _text_contains_brand_term(
            title_forms[0], title_forms[1], title_forms[2], t_spaced, t_tight, t_compact
        ):
            return True
    return False


class ScoringConfig(BaseModel):
    """Serializable scoring parameters for deterministic validator & rescore.py replay."""

    task1_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    task2_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    freshness_half_life_seconds: float = Field(default=7 * 24 * 3600, gt=0.0)
    price_tolerance_ratio: float = Field(default=0.02, ge=0.0, le=1.0)
    timestamp_tolerance_seconds: int = Field(default=60, ge=0)
    task2_max_relative_error: float = Field(default=1.0, gt=0.0)
    missing_timestamp_freshness: float = Field(default=0.25, ge=0.0, le=1.0)


class ScoringResult(BaseModel):
    """Auditable breakdown of a miner's Option B score."""

    score: float = Field(..., ge=0.0, le=1.0)
    passed_gates: bool
    gate_failure_reason: Optional[str] = None
    task1_score: float = Field(default=0.0, ge=0.0, le=1.0)
    task2_score: float = Field(default=0.0, ge=0.0, le=1.0)
    spot_check_accuracy: float = Field(default=0.0, ge=0.0, le=1.0)
    freshness_score: float = Field(default=0.0, ge=0.0, le=1.0)
    completeness_score: float = Field(default=0.0, ge=0.0, le=1.0)
    task2_relative_error: Optional[float] = None


def _zero_result(reason: str) -> ScoringResult:
    return ScoringResult(
        score=0.0,
        passed_gates=False,
        gate_failure_reason=reason,
    )


def _lookup_spot_check(
    listing: MercariListing,
    spot_checks: Mapping[str, SpotCheckResult],
) -> Optional[SpotCheckResult]:
    return spot_checks.get(listing.item_id) or spot_checks.get(listing.url)


def _is_check_error(check: SpotCheckResult) -> bool:
    """Return True when a spot check failed due to transient network/HTTP error."""
    return bool(check.check_error or (check.error or "").startswith("network_error"))


def _check_hard_gates(
    synapse: ResaleIntelligenceSynapse,
    spot_checks: Mapping[str, SpotCheckResult],
    config: ScoringConfig,
    ref_ts: Optional[int] = None,
) -> Optional[str]:
    """Return a failure reason string if any hard gate is violated, else None."""
    if not synapse.listings:
        return "empty_listings"

    query_brand = synapse.query_brand.strip()
    matched_count = 0

    for listing in synapse.listings:
        parsed_id = parse_item_id(listing.url)
        if parsed_id != listing.item_id:
            return f"invalid_listing_url:{listing.item_id}"

        if query_brand and not matches_brand(query_brand, listing.brand, listing.title):
            return f"off_topic_listing:{listing.item_id}"

        if (
            ref_ts is not None
            and listing.created_timestamp is not None
            and listing.created_timestamp > ref_ts
        ):
            return f"future_timestamp:{listing.item_id}"

        check = _lookup_spot_check(listing, spot_checks)
        if check is None:
            continue

        matched_count += 1
        if _is_check_error(check):
            # Inconclusive network/HTTP check error: never penalize an honest miner.
            continue

        if not check.exists:
            return f"spot_check_not_found:{listing.item_id}"
        if check.status != listing.status:
            return f"spot_check_status_mismatch:{listing.item_id}"
        if check.price_jpy is None or check.price_jpy <= 0:
            return f"spot_check_price_missing:{listing.item_id}"

        rel_diff = abs(check.price_jpy - listing.price_jpy) / check.price_jpy
        if rel_diff > config.price_tolerance_ratio:
            return f"spot_check_price_mismatch:{listing.item_id}"

        if query_brand:
            if check.brand is not None or check.title is not None:
                if not matches_brand(query_brand, check.brand or "", check.title or ""):
                    return f"spot_check_brand_mismatch:{listing.item_id}"
        elif check.brand and not is_generic_unknown_brand(check.brand):
            if not matches_brand(check.brand, listing.brand, listing.title):
                return f"spot_check_brand_mismatch:{listing.item_id}"

        if (
            check.created_timestamp is not None
            and listing.created_timestamp is not None
            and listing.created_timestamp
            > check.created_timestamp + config.timestamp_tolerance_seconds
        ):
            return f"spot_check_timestamp_mismatch:{listing.item_id}"

    if spot_checks and matched_count == 0:
        return "no_spot_checked_listings_matched"

    return None


def _compute_freshness(
    listings: list[MercariListing],
    reference_timestamp: Optional[int],
    config: ScoringConfig,
) -> float:
    if not listings:
        return 0.0
    if reference_timestamp is None:
        return config.missing_timestamp_freshness

    scores: list[float] = []
    for item in listings:
        if item.created_timestamp is None:
            scores.append(config.missing_timestamp_freshness)
            continue
        age_seconds = max(0, reference_timestamp - item.created_timestamp)
        decay = math.exp(-age_seconds / config.freshness_half_life_seconds)
        scores.append(min(1.0, max(0.0, decay)))
    return sum(scores) / len(scores)


def _compute_task2_score(
    predicted_price_jpy: Optional[int],
    actual_sold_price_jpy: int,
    config: ScoringConfig,
) -> tuple[float, Optional[float]]:
    if predicted_price_jpy is None or predicted_price_jpy <= 0 or actual_sold_price_jpy <= 0:
        return 0.0, None
    rel_error = abs(predicted_price_jpy - actual_sold_price_jpy) / actual_sold_price_jpy
    score = max(0.0, 1.0 - (rel_error / config.task2_max_relative_error))
    return round(score, 6), round(rel_error, 6)


def score_response(
    synapse: ResaleIntelligenceSynapse,
    spot_checks: Mapping[str, SpotCheckResult],
    actual_sold_price_jpy: Optional[int] = None,
    reference_timestamp: Optional[int] = None,
    config: Optional[ScoringConfig] = None,
) -> ScoringResult:
    """Deterministically score a miner's Option B synapse response in [0.0, 1.0]."""
    cfg = config or ScoringConfig()
    ref_ts = reference_timestamp if reference_timestamp is not None else synapse.reference_timestamp

    gate_failure = _check_hard_gates(synapse, spot_checks, cfg, ref_ts)
    if gate_failure is not None:
        return _zero_result(gate_failure)

    # Deduplicate by item_id while preserving order for completeness & freshness.
    unique_listings: list[MercariListing] = []
    seen_ids: set[str] = set()
    for item in synapse.listings:
        if item.item_id not in seen_ids:
            seen_ids.add(item.item_id)
            unique_listings.append(item)

    # Include inconclusive check_error matches so validator timeouts never zero honest miners.
    checked_matches = sum(
        1 for item in unique_listings if _lookup_spot_check(item, spot_checks) is not None
    )
    spot_check_accuracy = 1.0 if checked_matches > 0 else 0.0
    freshness = _compute_freshness(unique_listings, ref_ts, cfg)
    completeness = min(1.0, len(unique_listings) / max(1, synapse.max_results))

    task1_score = round(
        0.5 * spot_check_accuracy + 0.3 * freshness + 0.2 * completeness,
        6,
    )

    has_task2 = synapse.masked_sold_item is not None and actual_sold_price_jpy is not None
    if has_task2 and actual_sold_price_jpy is not None:
        task2_score, rel_error = _compute_task2_score(
            synapse.predicted_price_jpy,
            actual_sold_price_jpy,
            cfg,
        )
        total_weight = cfg.task1_weight + cfg.task2_weight
        if total_weight <= 0:
            final_score = 0.0
        else:
            final_score = (
                cfg.task1_weight * task1_score + cfg.task2_weight * task2_score
            ) / total_weight
    else:
        task2_score = 0.0
        rel_error = None
        final_score = task1_score

    return ScoringResult(
        score=round(min(1.0, max(0.0, final_score)), 6),
        passed_gates=True,
        task1_score=task1_score,
        task2_score=task2_score,
        spot_check_accuracy=round(spot_check_accuracy, 6),
        freshness_score=round(freshness, 6),
        completeness_score=round(completeness, 6),
        task2_relative_error=rel_error,
    )
