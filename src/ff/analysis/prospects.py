"""Pure analysis engine for upcoming rookie prospect boards and stock movement."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ff.contracts import Format, Prospect, ProspectSnapshot, StockMove

_VALID_SOURCES = frozenset({"auto", "espn", "market", "import"})
_MARKET_AUTO_MIN_COUNT = 10
_TIER_DROP_THRESHOLD = 0.12
_MAX_TIERS = 8
_PICK_RANGE_PCT = 0.22

_ENRICH_FIELDS = (
    "espn_id",
    "sleeper_id",
    "college",
    "height",
    "weight",
    "nfl_overall_rank",
    "nfl_pos_rank",
    "nfl_grade",
    "nfl_draft_round",
    "nfl_draft_pick",
    "nfl_team",
)


def _format_multiplier(position: str, fmt: Format) -> float:
    if position == "QB":
        return 1.30 if (fmt.superflex or fmt.num_qbs >= 2) else 0.62
    if position == "RB":
        if fmt.ppr >= 1.0:
            return 1.35
        if fmt.ppr >= 0.5:
            return 1.40
        return 1.45
    if position == "WR":
        return 1.05 if fmt.ppr >= 1.0 else 1.00
    if position == "TE":
        tep = fmt.fantasycalc_tep()
        if tep == "te++":
            return 1.12
        if tep == "te+":
            return 0.95
        return 0.75
    return 1.0


def _pick_bounds(class_rank: int, num_teams: int, rounds: int) -> Tuple[int, int]:
    max_pick = max(1, int(num_teams) * int(rounds))
    spread = max(1, round(class_rank * _PICK_RANGE_PCT))
    low = max(1, min(max_pick, class_rank - spread))
    high = max(1, min(max_pick, class_rank + spread))
    return low, high


def _dedup_by_key(prospects: Sequence[Prospect]) -> List[Prospect]:
    seen: set[str] = set()
    unique: List[Prospect] = []
    for p in prospects:
        if p.prospect_key in seen:
            continue
        seen.add(p.prospect_key)
        unique.append(p)
    return unique


def _finalize_board(
    ordered: Sequence[Prospect],
    num_teams: int,
    rounds: int,
    *,
    preserve_tiers: bool = False,
) -> List[Prospect]:
    pos_counts: Dict[str, int] = {}
    result: List[Prospect] = []
    current_tier = 1
    prev_score: Optional[float] = None

    for class_rank, p in enumerate(ordered, start=1):
        pos_rank = pos_counts.get(p.position, 0) + 1
        pos_counts[p.position] = pos_rank

        if preserve_tiers:
            tier = max(1, p.tier)
        else:
            if prev_score is not None and prev_score > 0.0:
                rel_drop = (prev_score - p.class_score) / prev_score
                if rel_drop > _TIER_DROP_THRESHOLD and current_tier < _MAX_TIERS:
                    current_tier += 1
            tier = current_tier
            prev_score = p.class_score

        pick_low, pick_high = _pick_bounds(class_rank, num_teams, rounds)
        result.append(
            p.model_copy(
                update={
                    "class_rank": class_rank,
                    "pos_rank": pos_rank,
                    "tier": tier,
                    "expected_pick_low": pick_low,
                    "expected_pick_high": pick_high,
                }
            )
        )
    return result


def _is_blank(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    return False


def _enrich_from_espn(
    prospects: Sequence[Prospect],
    espn_raw: Sequence[Prospect],
) -> List[Prospect]:
    if not espn_raw:
        return list(prospects)

    by_espn_id: Dict[str, Prospect] = {}
    by_key_pos: Dict[Tuple[str, str], Prospect] = {}
    by_key: Dict[str, Prospect] = {}
    for ep in espn_raw:
        if ep.espn_id and ep.espn_id not in by_espn_id:
            by_espn_id[ep.espn_id] = ep
        by_key_pos.setdefault((ep.prospect_key, ep.position), ep)
        by_key.setdefault(ep.prospect_key, ep)

    enriched: List[Prospect] = []
    for p in prospects:
        match: Optional[Prospect] = None
        if p.espn_id:
            match = by_espn_id.get(p.espn_id)
        if match is None:
            match = by_key_pos.get((p.prospect_key, p.position)) or by_key.get(p.prospect_key)
        if match is None:
            enriched.append(p)
            continue

        updates: Dict[str, Any] = {}
        for field in _ENRICH_FIELDS:
            if _is_blank(getattr(p, field)):
                cand = getattr(match, field)
                if not _is_blank(cand):
                    updates[field] = cand
        enriched.append(p.model_copy(update=updates) if updates else p)
    return enriched


def translate_espn_board(
    raw_prospects: Sequence[Prospect],
    fmt: Format,
    num_teams: int,
    rounds: int,
) -> List[Prospect]:
    """Convert ESPN's NFL draft big board into a league-format dynasty rookie board."""
    if not raw_prospects:
        return []

    ranked_entries: List[Tuple[int, int, float, Prospect]] = []
    unranked_entries: List[Tuple[int, Prospect]] = []
    max_known_rank = 0

    for idx, p in enumerate(raw_prospects):
        if p.nfl_draft_pick is not None and p.nfl_draft_pick > 0:
            nfl_rank = p.nfl_draft_pick
        elif p.nfl_overall_rank is not None and p.nfl_overall_rank > 0:
            nfl_rank = p.nfl_overall_rank
        else:
            unranked_entries.append((idx, p))
            continue

        if nfl_rank > max_known_rank:
            max_known_rank = nfl_rank
        score = (100.0 / (nfl_rank**0.55)) * _format_multiplier(p.position, fmt)
        ranked_entries.append((idx, nfl_rank, score, p))

    ranked_sorted = sorted(
        ranked_entries,
        key=lambda item: (-item[2], item[1], item[3].prospect_key, item[0]),
    )
    ordered_prospects: List[Prospect] = [
        p.model_copy(
            update={
                "class_score": score,
                "source": "espn",
                "source_label": p.source_label or "ESPN",
            }
        )
        for _, _, score, p in ranked_sorted
    ]

    if unranked_entries:
        fallback_rank = max_known_rank + 1
        base_unranked = 100.0 / (fallback_rank**0.55)
        raw_unranked = [
            (idx, base_unranked * _format_multiplier(p.position, fmt), p)
            for idx, p in unranked_entries
        ]
        scale = 1.0
        if ranked_entries:
            min_ranked_score = min(item[2] for item in ranked_entries)
            max_unranked_raw = max(item[1] for item in raw_unranked)
            if max_unranked_raw > 0.0:
                scale = min(1.0, (min_ranked_score * 0.85) / max_unranked_raw)

        unranked_sorted = sorted(
            raw_unranked,
            key=lambda item: (-(item[1] * scale), item[2].prospect_key, item[0]),
        )
        ordered_prospects.extend(
            p.model_copy(
                update={
                    "class_score": raw_score * scale,
                    "source": "espn",
                    "source_label": p.source_label or "ESPN",
                }
            )
            for _, raw_score, p in unranked_sorted
        )

    ordered = _dedup_by_key(ordered_prospects)
    return _finalize_board(ordered, num_teams, rounds)


def build_prospect_board(
    *,
    fmt: Format,
    num_teams: int,
    rounds: int,
    source: str = "auto",
    espn_raw: Sequence[Prospect] = (),
    market_raw: Sequence[Prospect] = (),
    import_raw: Sequence[Prospect] = (),
    import_label: Optional[str] = None,
) -> List[Prospect]:
    """Select the active consensus prospect board by precedence and enrich metadata."""
    mode = (source or "auto").strip().lower()
    if mode not in _VALID_SOURCES:
        raise ValueError(
            f"Unsupported prospect source: {source!r} "
            "(expected 'auto', 'espn', 'market', or 'import')"
        )

    if mode == "auto":
        if import_raw:
            active = "import"
        elif len(market_raw) >= _MARKET_AUTO_MIN_COUNT:
            active = "market"
        else:
            active = "espn"
    else:
        active = mode

    if active == "espn":
        return translate_espn_board(espn_raw, fmt, num_teams, rounds)

    if active == "market":
        if not market_raw:
            return []
        ranked_market = sorted(
            enumerate(market_raw),
            key=lambda item: (
                -(item[1].market_value if item[1].market_value is not None else 0),
                -(item[1].secondary_value if item[1].secondary_value is not None else 0),
                -item[1].class_score,
                item[1].prospect_key,
                item[0],
            ),
        )
        deduped = _dedup_by_key([p for _, p in ranked_market])
        enriched = _enrich_from_espn(deduped, espn_raw)
        scored = [
            p.model_copy(
                update={
                    "class_score": (
                        float(p.market_value) if p.market_value is not None else float(p.class_score)
                    ),
                    "source": "market",
                    "source_label": p.source_label or "Market",
                }
            )
            for p in enriched
        ]
        return _finalize_board(scored, num_teams, rounds)

    # active == "import"
    if not import_raw:
        return []
    ranked_import = sorted(
        enumerate(import_raw),
        key=lambda item: (
            item[1].imported_rank
            if (item[1].imported_rank is not None and item[1].imported_rank > 0)
            else sys.maxsize,
            -(item[1].market_value if item[1].market_value is not None else 0),
            item[0],
        ),
    )
    deduped = _dedup_by_key([p for _, p in ranked_import])
    enriched = _enrich_from_espn(deduped, espn_raw)
    label_override = import_label.strip() if import_label and import_label.strip() else None
    preserve_tiers = any(p.tier > 1 for p in enriched)
    all_have_values = all(p.market_value is not None and p.market_value > 0 for p in enriched)

    scored = [
        p.model_copy(
            update={
                "class_score": (
                    float(p.market_value)
                    if all_have_values and p.market_value is not None
                    else (100.0 / (rank_idx**0.55))
                ),
                "source": "import",
                "source_label": label_override or p.source_label or "import",
            }
        )
        for rank_idx, p in enumerate(enriched, start=1)
    ]
    return _finalize_board(scored, num_teams, rounds, preserve_tiers=preserve_tiers)


def _select_baseline_snapshot(
    snapshots: Sequence[ProspectSnapshot],
    source: str,
    *,
    days: Optional[int],
    ref_today: date,
) -> Optional[ProspectSnapshot]:
    target_source = (source or "").strip().lower()
    dated: List[Tuple[int, date, ProspectSnapshot]] = []
    for idx, snap in enumerate(snapshots):
        if snap.source.strip().lower() != target_source:
            continue
        try:
            snap_date = date.fromisoformat(snap.date.strip())
        except ValueError:
            continue
        dated.append((idx, snap_date, snap))

    if not dated:
        return None

    if days is None:
        prior = [item for item in dated if item[1] < ref_today]
        if not prior:
            return None
        return max(prior, key=lambda item: (item[1], item[0]))[2]

    lookback = max(0, int(days))
    cutoff = ref_today - timedelta(days=lookback)
    eligible = [
        item
        for item in dated
        if (item[1] < ref_today if lookback > 0 else item[1] <= ref_today)
    ]
    if not eligible:
        return None
    return min(
        eligible,
        key=lambda item: (abs((item[1] - cutoff).days), -item[1].toordinal(), -item[0]),
    )[2]


def compute_stock_moves(
    board: Sequence[Prospect],
    snapshots: Sequence[ProspectSnapshot],
    source: str,
    *,
    days: Optional[int] = None,
    today: Optional[date] = None,
) -> List[StockMove]:
    """Compute same-source rank deltas between `board` and a prior snapshot."""
    if not board or not snapshots:
        return []

    ref_today = today if today is not None else date.today()
    baseline = _select_baseline_snapshot(snapshots, source, days=days, ref_today=ref_today)
    if baseline is None:
        return []

    moves: List[StockMove] = []
    for p in board:
        prev_rank = baseline.ranks.get(p.prospect_key)
        if prev_rank is None:
            moves.append(
                StockMove(
                    prospect_key=p.prospect_key,
                    name=p.name,
                    position=p.position,
                    current_rank=p.class_rank,
                    previous_rank=None,
                    rank_delta=None,
                    nfl_rank_delta=None,
                    is_new=True,
                )
            )
            continue

        curr_nfl = p.nfl_draft_pick if p.nfl_draft_pick is not None else p.nfl_overall_rank
        prev_nfl = baseline.nfl_ranks.get(p.prospect_key)
        nfl_delta = (
            prev_nfl - curr_nfl if (prev_nfl is not None and curr_nfl is not None) else None
        )
        moves.append(
            StockMove(
                prospect_key=p.prospect_key,
                name=p.name,
                position=p.position,
                current_rank=p.class_rank,
                previous_rank=prev_rank,
                rank_delta=prev_rank - p.class_rank,
                nfl_rank_delta=nfl_delta,
                is_new=False,
            )
        )
    return moves
