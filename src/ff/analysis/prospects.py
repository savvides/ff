"""Pure analysis engine for upcoming rookie prospect boards and stock movement."""

from __future__ import annotations

import math
import random
import sys
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ff.analysis.fit import detect_status, league_positional_standings
from ff.contracts import (
    DraftClassStrategy,
    Format,
    MockDraftResult,
    MockPick,
    PickOutlook,
    PickProspectOdds,
    PositionStanding,
    Prospect,
    ProspectLanding,
    ProspectSnapshot,
    ProspectTarget,
    Roster,
    RosterValuation,
    StockMove,
    TargetReachability,
    TeamWindow,
)

_VALID_SOURCES = frozenset({"auto", "espn", "market", "import"})
_MARKET_AUTO_MIN_COUNT = 10
_TIER_DROP_THRESHOLD = 0.12
_MAX_TIERS = 8
_PICK_RANGE_PCT = 0.22
_MOCK_SIGMA = 0.14
_NEED_MAX_TILT: Dict[str, float] = {"rebuild": 0.08, "balanced": 0.14, "contend": 0.20}
_CONTEND_WR_RB_BONUS = 0.02
_CONTEND_TILT_CAP = 0.22
_WINDOW_TO_STATUS: Dict[str, str] = {
    "contend": "contend",
    "rebuild": "rebuild",
    "middle_trap": "balanced",
}
_STANDING_POSITIONS = ("QB", "RB", "WR", "TE")
_PRIORITY_ORDER: Dict[str, int] = {"must": 0, "target": 1, "watch": 2, "fade": 3}
_BUBBLE_MIN_PROB = 0.20
_TRADE_UP_AVAIL_CUTOFF = 0.30
_TRADE_UP_TARGET_AVAIL = 0.70
_TIER_CLIFF_WINDOW = 2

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
    seen: Set[str] = set()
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
    for ep in espn_raw:
        if ep.espn_id and ep.espn_id not in by_espn_id:
            by_espn_id[ep.espn_id] = ep
        by_key_pos.setdefault((ep.prospect_key, ep.position), ep)

    enriched: List[Prospect] = []
    for p in prospects:
        match: Optional[Prospect] = None
        if p.espn_id:
            match = by_espn_id.get(p.espn_id)
        if match is None:
            match = by_key_pos.get((p.prospect_key, p.position))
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

        def _market_score(p: Prospect) -> float:
            if p.market_value is not None:
                return float(p.market_value)
            if p.secondary_value is not None:
                return float(p.secondary_value)
            return float(p.class_score)

        ranked_market = sorted(
            enumerate(market_raw),
            key=lambda item: (
                -_market_score(item[1]),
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
                    "class_score": _market_score(p),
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


def prospect_format_key(fmt: Format) -> str:
    """Canonical format key scoping saved prospect snapshots to one league format."""
    qb = "sf" if (fmt.superflex or fmt.num_qbs >= 2) else "1qb"
    return f"{qb}-ppr{fmt.ppr:g}-tep{fmt.tep:g}-t{fmt.num_teams}"


def _select_baseline_snapshot(
    snapshots: Sequence[ProspectSnapshot],
    source: str,
    *,
    format_key: Optional[str] = None,
    days: Optional[int],
    ref_today: date,
) -> Optional[ProspectSnapshot]:
    target_source = (source or "").strip().lower()
    target_fmt = format_key.strip() if format_key is not None and format_key.strip() else None
    dated: List[Tuple[int, date, ProspectSnapshot]] = []
    for idx, snap in enumerate(snapshots):
        if snap.source.strip().lower() != target_source:
            continue
        if target_fmt is not None and snap.format_key.strip() != target_fmt:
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
    format_key: Optional[str] = None,
    days: Optional[int] = None,
    today: Optional[date] = None,
) -> List[StockMove]:
    """Compute same-source rank deltas between `board` and a prior snapshot."""
    if not board or not snapshots:
        return []

    ref_today = today if today is not None else date.today()
    baseline = _select_baseline_snapshot(
        snapshots, source, format_key=format_key, days=days, ref_today=ref_today
    )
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


def _target_sort_key(t: ProspectTarget, board_by_key: Dict[str, Prospect]) -> Tuple[int, int, int, str]:
    """Watchlist order shared by `ff class target list` and `ff class strategy`."""
    p = board_by_key.get(t.prospect_key)
    return (
        _PRIORITY_ORDER.get(t.priority, 99),
        t.my_rank if t.my_rank is not None else sys.maxsize,
        p.class_rank if p is not None and p.class_rank > 0 else sys.maxsize,
        t.name.lower(),
    )


def _format_pick_label(overall_pick: int, num_teams: int) -> str:
    n = max(1, num_teams)
    rnd = ((overall_pick - 1) // n) + 1
    slot = ((overall_pick - 1) % n) + 1
    return f"{rnd}.{slot:02d}"


def _format_round_slot(round_num: int, slot_float: float, num_teams: int) -> Tuple[int, str]:
    n = max(1, num_teams)
    slot_int = max(1, min(n, round(slot_float)))
    return slot_int, f"{round_num}.{slot_int:02d}"


def _pick_overall(po: PickOutlook, num_teams: int) -> int:
    n = max(1, num_teams)
    slot_int, _ = _format_round_slot(po.round, po.expected_slot, n)
    return (po.round - 1) * n + slot_int


def _percentile(sorted_vals: Sequence[int], q: float) -> int:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = round(q * (len(sorted_vals) - 1))
    return sorted_vals[max(0, min(len(sorted_vals) - 1, idx))]


def _traded_owner_map(
    traded_picks: Sequence[Dict[str, Any]],
    draft_year: int,
    valid_rids: Set[int],
) -> Dict[Tuple[int, int], int]:
    """Reconcile Sleeper `traded_picks` for `draft_year` (last row wins per pick)."""
    season_str = str(draft_year)
    current: Dict[Tuple[int, int], int] = {}
    for t in traded_picks:
        if str(t.get("season", "")) != season_str:
            continue
        rnd = t.get("round")
        orig = t.get("roster_id")
        owner = t.get("owner_id")
        if (
            isinstance(rnd, int)
            and not isinstance(rnd, bool)
            and isinstance(orig, int)
            and not isinstance(orig, bool)
            and isinstance(owner, int)
            and not isinstance(owner, bool)
            and owner in valid_rids
        ):
            current[(rnd, orig)] = owner
    return current


def _normalize_draft_orders(
    draft_orders: Sequence[Sequence[int]],
    roster_ids: Sequence[int],
    val_by_id: Dict[int, RosterValuation],
) -> List[List[int]]:
    valid_set = set(roster_ids)
    normalized: List[List[int]] = []
    for raw_order in draft_orders:
        seen: Set[int] = set()
        clean: List[int] = []
        for rid in raw_order:
            if rid in valid_set and rid not in seen:
                seen.add(rid)
                clean.append(rid)
        if not clean:
            continue
        for rid in roster_ids:
            if rid not in seen:
                seen.add(rid)
                clean.append(rid)
        normalized.append(clean)

    if normalized:
        return normalized

    mid = (len(roster_ids) + 1) / 2.0

    def _fallback_key(rid: int) -> Tuple[float, int, int]:
        v = val_by_id.get(rid)
        pr = float(v.power_rank) if (v is not None and v.power_rank is not None) else mid
        tv = v.total_value if v is not None else 0
        return (pr, -tv, -rid)

    fallback = sorted(roster_ids, key=_fallback_key, reverse=True)
    return [fallback]


def _team_need_profiles(
    rosters: Sequence[Roster],
    val_by_id: Dict[int, RosterValuation],
    team_names: Dict[int, str],
    roster_positions: Sequence[str],
    windows: Optional[Dict[int, TeamWindow]],
) -> Tuple[Dict[int, str], Dict[int, Dict[str, float]], Dict[int, Dict[str, float]]]:
    """Compute per-team competitive mode, positional hole severity, and need tilt."""
    all_vals: List[RosterValuation] = [
        val_by_id.get(r.roster_id) or RosterValuation(roster_id=r.roster_id, team_name=team_names[r.roster_id])
        for r in rosters
    ]

    inferred_ranks: Dict[int, Optional[int]] = {}
    has_values = any(v.total_value > 0 for v in all_vals)
    if has_values:
        ranked = sorted(all_vals, key=lambda v: (-v.total_value, v.roster_id))
        for idx, v in enumerate(ranked, start=1):
            inferred_ranks[v.roster_id] = v.power_rank if v.power_rank is not None else idx
    else:
        for v in all_vals:
            inferred_ranks[v.roster_id] = v.power_rank

    pos_slots = list(roster_positions)
    standings_by_rid = league_positional_standings(all_vals, pos_slots)
    num_teams = len(rosters)
    modes: Dict[int, str] = {}
    holes: Dict[int, Dict[str, float]] = {}
    tilts: Dict[int, Dict[str, float]] = {}

    for r in rosters:
        rid = r.roster_id
        tw = windows.get(rid) if windows else None
        if tw is not None:
            mode = _WINDOW_TO_STATUS.get(tw.effective_target, "balanced")
        else:
            mode = detect_status(inferred_ranks.get(rid), num_teams)
        modes[rid] = mode

        standings = standings_by_rid[rid]
        pos_holes: Dict[str, float] = {p: 0.0 for p in _STANDING_POSITIONS}
        for st in standings:
            if st.is_hole and st.median > 0:
                pos_holes[st.position] = max(0.0, min(1.0, (st.median - st.mine) / st.median))
        holes[rid] = pos_holes

        max_tilt = _NEED_MAX_TILT.get(mode, 0.14)
        pos_tilts: Dict[str, float] = {}
        for pos in _STANDING_POSITIONS:
            tilt = max_tilt * pos_holes.get(pos, 0.0)
            if mode == "contend" and pos in ("RB", "WR"):
                tilt = min(_CONTEND_TILT_CAP, tilt + _CONTEND_WR_RB_BONUS)
            pos_tilts[pos] = tilt
        tilts[rid] = pos_tilts

    return modes, holes, tilts


def _compute_bubble_note(
    slot_counts: Dict[int, int],
    n_sims: int,
    num_teams: int,
    playoff_teams: int,
) -> Optional[str]:
    if n_sims <= 0 or num_teams <= 1:
        return None
    clamped_po = max(0, min(num_teams, playoff_teams))
    cutoff = num_teams - clamped_po
    if cutoff <= 0 or cutoff >= num_teams:
        return None

    non_po_slots = sorted(s for s in slot_counts if s <= cutoff)
    po_slots = sorted(s for s in slot_counts if s > cutoff)
    if not non_po_slots or not po_slots:
        return None

    non_po_cnt = sum(slot_counts[s] for s in non_po_slots)
    po_cnt = sum(slot_counts[s] for s in po_slots)
    # Require >= 20% probability on each side of the playoff boundary
    if (non_po_cnt / n_sims) < (_BUBBLE_MIN_PROB - 1e-12) or (po_cnt / n_sims) < (
        _BUBBLE_MIN_PROB - 1e-12
    ):
        return None

    non_po_pct = round((non_po_cnt / n_sims) * 100)
    po_pct = round((po_cnt / n_sims) * 100)
    non_po_range = (
        f"slot {non_po_slots[0]}"
        if non_po_slots[0] == non_po_slots[-1]
        else f"slots {non_po_slots[0]}-{non_po_slots[-1]}"
    )
    po_range = (
        f"slot {po_slots[0]}"
        if po_slots[0] == po_slots[-1]
        else f"slots {po_slots[0]}-{po_slots[-1]}"
    )
    return f"Playoff bubble: {non_po_pct}% miss ({non_po_range}), {po_pct}% make ({po_range})"


def _pick_rationale(mode: str, pos: str, hole: float, bpa_flipped: bool) -> str:
    if mode == "contend":
        if hole > 0.0:
            return f"Contender need: {pos}"
        if pos in ("RB", "WR") and bpa_flipped:
            return f"Contender win-now: {pos}"
        return "Contender BPA"
    if mode == "rebuild":
        if bpa_flipped and hole > 0.0:
            return f"Rebuild need: {pos}"
        return "Rebuild BPA"
    if hole > 0.0:
        return f"Balanced need: {pos}"
    return "Balanced BPA"


def _compute_slot_stats(
    orders: Sequence[Sequence[int]],
    roster_ids: Sequence[int],
    n_sims: int,
) -> Tuple[Dict[int, Dict[int, int]], Dict[int, float], int]:
    """Count per-roster slot appearances across `orders` and compute expected slots."""
    slot_denom = n_sims if n_sims > 0 else len(orders)
    slot_counts: Dict[int, Dict[int, int]] = {rid: {} for rid in roster_ids}
    for t in range(slot_denom):
        order = orders[t % len(orders)]
        for slot, orig_rid in enumerate(order, start=1):
            counts = slot_counts[orig_rid]
            counts[slot] = counts.get(slot, 0) + 1
    expected_slot_by_orig: Dict[int, float] = {
        orig_rid: round(sum(s * c for s, c in slot_counts[orig_rid].items()) / slot_denom, 2)
        for orig_rid in roster_ids
    }
    return slot_counts, expected_slot_by_orig, slot_denom


def _build_orig_meta(
    roster_ids: Sequence[int],
    slot_counts: Dict[int, Dict[int, int]],
    slot_denom: int,
    num_teams: int,
    playoff_teams: int,
) -> Dict[int, Tuple[int, int, Dict[int, float], Optional[str]]]:
    """Summarize min/max slot, slot odds, and bubble note per original roster."""
    return {
        orig_rid: (
            min(sc),
            max(sc),
            {s: round(c / slot_denom, 4) for s, c in sorted(sc.items())},
            _compute_bubble_note(sc, slot_denom, num_teams, playoff_teams),
        )
        for orig_rid in roster_ids
        for sc in (slot_counts[orig_rid],)
    }


def _build_pick_outlooks(
    *,
    draft_year: int,
    rounds: int,
    num_teams: int,
    roster_ids: Sequence[int],
    team_names: Dict[int, str],
    current_owner: Dict[Tuple[int, int], int],
    r1_slot_counts: Dict[int, Dict[int, int]],
    r1_expected_slot: Dict[int, float],
    r1_slot_denom: int,
    later_slot_counts: Dict[int, Dict[int, int]],
    later_expected_slot: Dict[int, float],
    later_slot_denom: int,
    playoff_teams: int,
    prospects: Sequence[Prospect],
    avail_counts: Optional[Dict[Tuple[int, int], List[int]]] = None,
    taken_counts: Optional[Dict[Tuple[int, int], List[int]]] = None,
    priority_by_key: Optional[Dict[str, str]] = None,
    n_sims: int = 0,
) -> List[PickOutlook]:
    r1_meta = _build_orig_meta(roster_ids, r1_slot_counts, r1_slot_denom, num_teams, playoff_teams)
    later_meta = (
        r1_meta
        if later_slot_counts is r1_slot_counts and later_slot_denom == r1_slot_denom
        else _build_orig_meta(
            roster_ids, later_slot_counts, later_slot_denom, num_teams, playoff_teams
        )
    )

    prio = priority_by_key or {}
    outlooks: List[PickOutlook] = []
    for rnd in range(1, rounds + 1):
        orig_meta = r1_meta if rnd == 1 else later_meta
        expected_slot_by_orig = r1_expected_slot if rnd == 1 else later_expected_slot
        for orig_rid in roster_ids:
            slot_low, slot_high, slot_odds, bubble_note = orig_meta[orig_rid]
            owner_rid = current_owner.get((rnd, orig_rid), orig_rid)
            prospect_odds: List[PickProspectOdds] = []
            if avail_counts is not None and taken_counts is not None and n_sims > 0:
                a_list = avail_counts[(rnd, orig_rid)]
                t_list = taken_counts[(rnd, orig_rid)]
                ranked_odds = sorted(
                    (
                        (t_list[i], a_list[i], i)
                        for i in range(len(prospects))
                        if a_list[i] > 0 or t_list[i] > 0
                    ),
                    key=lambda item: (
                        -item[0],
                        -item[1],
                        prospects[item[2]].class_rank
                        if prospects[item[2]].class_rank > 0
                        else item[2] + 1,
                        item[2],
                    ),
                )
                prospect_odds = [
                    PickProspectOdds(
                        prospect_key=prospects[i].prospect_key,
                        name=prospects[i].name,
                        position=prospects[i].position,
                        class_rank=(
                            prospects[i].class_rank if prospects[i].class_rank > 0 else i + 1
                        ),
                        tier=prospects[i].tier,
                        avail_pct=round(a_cnt / n_sims, 4),
                        taken_pct=round(t_cnt / n_sims, 4),
                        priority=prio.get(prospects[i].prospect_key),
                    )
                    for t_cnt, a_cnt, i in ranked_odds
                ]

            outlooks.append(
                PickOutlook(
                    season=str(draft_year),
                    round=rnd,
                    owner_roster_id=owner_rid,
                    owner_team=team_names[owner_rid],
                    original_roster_id=orig_rid,
                    original_team=team_names[orig_rid],
                    acquired=owner_rid != orig_rid,
                    expected_slot=expected_slot_by_orig[orig_rid],
                    slot_low=slot_low,
                    slot_high=slot_high,
                    slot_odds=slot_odds,
                    bubble_note=bubble_note,
                    prospects=prospect_odds,
                )
            )
    outlooks.sort(key=lambda po: (po.round, po.expected_slot, po.original_roster_id))
    return outlooks


def _build_illustrative_mock(
    *,
    prospects: Sequence[Prospect],
    base_scores: Sequence[float],
    positions: Sequence[str],
    expected_r1_order: Sequence[int],
    expected_later_order: Sequence[int],
    rounds: int,
    total_picks: int,
    current_owner: Dict[Tuple[int, int], int],
    team_names: Dict[int, str],
    team_mults: Dict[int, Dict[str, float]],
    team_modes: Dict[int, str],
    team_holes: Dict[int, Dict[str, float]],
) -> List[MockPick]:
    remaining_ill = sorted(
        range(len(prospects)),
        key=lambda i: (
            -base_scores[i],
            prospects[i].class_rank if prospects[i].class_rank > 0 else i + 1,
            prospects[i].prospect_key,
        ),
    )
    illustrative: List[MockPick] = []
    overall_ill = 0
    for rnd in range(1, rounds + 1):
        if overall_ill >= total_picks:
            break
        expected_order = expected_r1_order if rnd == 1 else expected_later_order
        for slot, orig_rid in enumerate(expected_order, start=1):
            if overall_ill >= total_picks:
                break
            overall_ill += 1
            owner_rid = current_owner.get((rnd, orig_rid), orig_rid)
            mults = team_mults[owner_rid]
            bpa_idx = remaining_ill[0]
            best_pos_in_rem = 0
            best_idx = bpa_idx
            best_val = -1.0
            for pos_in_rem, p_idx in enumerate(remaining_ill):
                score = base_scores[p_idx] * mults.get(positions[p_idx], 1.0)
                if score > best_val:
                    best_val = score
                    best_idx = p_idx
                    best_pos_in_rem = pos_in_rem
            remaining_ill.pop(best_pos_in_rem)
            chosen = prospects[best_idx]
            hole = team_holes[owner_rid].get(chosen.position, 0.0)
            illustrative.append(
                MockPick(
                    overall_pick=overall_ill,
                    round=rnd,
                    slot=slot,
                    pick_label=f"{rnd}.{slot:02d}",
                    owner_roster_id=owner_rid,
                    owner_team=team_names[owner_rid],
                    original_team=team_names[orig_rid],
                    acquired=owner_rid != orig_rid,
                    prospect_key=chosen.prospect_key,
                    prospect_name=chosen.name,
                    position=chosen.position,
                    class_rank=chosen.class_rank if chosen.class_rank > 0 else best_idx + 1,
                    rationale=_pick_rationale(
                        team_modes[owner_rid],
                        chosen.position,
                        hole,
                        best_idx != bpa_idx,
                    ),
                )
            )
    return illustrative


def simulate_rookie_mock(
    board: Sequence[Prospect],
    rosters: Sequence[Roster],
    valuations: Sequence[RosterValuation],
    traded_picks: Sequence[Dict[str, Any]],
    draft_orders: Sequence[Sequence[int]],
    roster_positions: Sequence[str],
    fmt: Format,
    *,
    draft_year: int,
    rounds: int = 2,
    sims: int = 1000,
    seed: int = 0,
    targets: Optional[Sequence[ProspectTarget]] = (),
    windows: Optional[Dict[int, TeamWindow]] = None,
    playoff_teams: int = 6,
    later_draft_orders: Optional[Sequence[Sequence[int]]] = None,
) -> MockDraftResult:
    """Run a seeded league-aware Monte Carlo rookie mock draft simulation."""
    del fmt  # format is already encoded in `board` scores and `roster_positions`
    rounds_clean = max(0, int(rounds))
    n_sims = max(0, int(sims))
    deduped_board = _dedup_by_key(board)
    prospects = sorted(
        deduped_board,
        key=lambda p: (
            p.class_rank if p.class_rank > 0 else sys.maxsize,
            -p.class_score,
            p.prospect_key,
        ),
    )
    source_label = prospects[0].source_label if prospects else ""

    if not rosters:
        return MockDraftResult(
            draft_year=draft_year,
            source_label=source_label,
            sims=n_sims,
            rounds=rounds_clean,
            num_teams=0,
            prospect_count=len(prospects),
            truncated=False,
            illustrative=[],
            pick_outlooks=[],
            landings={},
        )

    num_teams = len(rosters)
    roster_ids = [r.roster_id for r in rosters]
    valid_rids = set(roster_ids)
    val_by_id = {v.roster_id: v for v in valuations}
    team_names: Dict[int, str] = {}
    for r in rosters:
        v = val_by_id.get(r.roster_id)
        if r.team_name and r.team_name != "Unknown":
            team_names[r.roster_id] = r.team_name
        elif v is not None and v.team_name:
            team_names[r.roster_id] = v.team_name
        else:
            team_names[r.roster_id] = r.team_name or f"Team {r.roster_id}"

    current_owner = _traded_owner_map(traded_picks, draft_year, valid_rids)
    r1_orders = _normalize_draft_orders(draft_orders, roster_ids, val_by_id)
    later_orders = (
        r1_orders
        if later_draft_orders is None
        else _normalize_draft_orders(later_draft_orders, roster_ids, val_by_id)
    )
    r1_slot_counts, r1_expected_slot, r1_slot_denom = _compute_slot_stats(
        r1_orders, roster_ids, n_sims
    )
    if later_orders is r1_orders:
        later_slot_counts, later_expected_slot, later_slot_denom = (
            r1_slot_counts,
            r1_expected_slot,
            r1_slot_denom,
        )
    else:
        later_slot_counts, later_expected_slot, later_slot_denom = _compute_slot_stats(
            later_orders, roster_ids, n_sims
        )

    max_picks = rounds_clean * num_teams
    total_picks = min(max_picks, len(prospects))
    truncated = max_picks > 0 and len(prospects) < max_picks

    if not prospects or total_picks == 0 or n_sims == 0:
        outlooks_empty = _build_pick_outlooks(
            draft_year=draft_year,
            rounds=rounds_clean,
            num_teams=num_teams,
            roster_ids=roster_ids,
            team_names=team_names,
            current_owner=current_owner,
            r1_slot_counts=r1_slot_counts,
            r1_expected_slot=r1_expected_slot,
            r1_slot_denom=r1_slot_denom,
            later_slot_counts=later_slot_counts,
            later_expected_slot=later_expected_slot,
            later_slot_denom=later_slot_denom,
            playoff_teams=playoff_teams,
            prospects=prospects,
        )
        return MockDraftResult(
            draft_year=draft_year,
            source_label=source_label,
            sims=n_sims,
            rounds=rounds_clean,
            num_teams=num_teams,
            prospect_count=len(prospects),
            truncated=truncated,
            illustrative=[],
            pick_outlooks=outlooks_empty,
            landings={},
        )

    team_modes, team_holes, team_tilts = _team_need_profiles(
        rosters, val_by_id, team_names, roster_positions, windows
    )
    team_mults: Dict[int, Dict[str, float]] = {
        rid: {pos: 1.0 + tilt for pos, tilt in pos_tilts.items()}
        for rid, pos_tilts in team_tilts.items()
    }
    priority_by_key: Dict[str, str] = {t.prospect_key: t.priority for t in (targets or ())}

    num_prospects = len(prospects)
    base_scores = [
        p.class_score
        if p.class_score > 0.0
        else 100.0 / ((p.class_rank if p.class_rank > 0 else idx + 1) ** 0.55)
        for idx, p in enumerate(prospects)
    ]
    positions = [p.position for p in prospects]

    distinct_positions: List[str] = []
    pos_to_bucket: Dict[str, int] = {}
    base_buckets: List[List[int]] = []
    for idx, pos in enumerate(positions):
        b_idx = pos_to_bucket.get(pos)
        if b_idx is None:
            b_idx = len(distinct_positions)
            pos_to_bucket[pos] = b_idx
            distinct_positions.append(pos)
            base_buckets.append([idx])
        else:
            base_buckets[b_idx].append(idx)
    num_buckets = len(distinct_positions)
    team_mult_tuples: Dict[int, Tuple[float, ...]] = {
        rid: tuple(team_mults[rid].get(pos, 1.0) for pos in distinct_positions)
        for rid in roster_ids
    }

    reached_counts: Dict[Tuple[int, int], int] = {
        (rnd, rid): 0
        for rnd in range(1, rounds_clean + 1)
        for rid in roster_ids
    }
    unavail_counts: Dict[Tuple[int, int], List[int]] = {
        (rnd, rid): [0] * num_prospects
        for rnd in range(1, rounds_clean + 1)
        for rid in roster_ids
    }
    taken_counts: Dict[Tuple[int, int], List[int]] = {
        (rnd, rid): [0] * num_prospects
        for rnd in range(1, rounds_clean + 1)
        for rid in roster_ids
    }
    landing_picks: List[List[int]] = [[] for _ in range(num_prospects)]
    landing_team_counts: List[Dict[int, int]] = [{} for _ in range(num_prospects)]

    rng = random.Random(seed)
    for t in range(n_sims):
        r1_order = r1_orders[t % len(r1_orders)]
        later_order = later_orders[t % len(later_orders)]
        trial_scores = [
            base_scores[i] * math.exp(rng.gauss(0.0, _MOCK_SIGMA))
            for i in range(num_prospects)
        ]
        # base_buckets[b] is ascending in prospect index and Timsort is stable,
        # so sorting descending by trial_scores breaks ties by lowest index.
        buckets = [
            sorted(b, key=trial_scores.__getitem__, reverse=True)
            for b in base_buckets
        ]
        heads = [0] * num_buckets
        taken_in_trial: List[int] = []
        overall_pick = 0
        for rnd in range(1, rounds_clean + 1):
            if overall_pick >= total_picks:
                break
            order = r1_order if rnd == 1 else later_order
            for orig_rid in order:
                if overall_pick >= total_picks:
                    break
                overall_pick += 1
                pick_key = (rnd, orig_rid)
                owner_rid = current_owner.get(pick_key, orig_rid)
                mults = team_mult_tuples[owner_rid]

                reached_counts[pick_key] += 1
                u_counts = unavail_counts[pick_key]
                for taken_idx in taken_in_trial:
                    u_counts[taken_idx] += 1

                best_bucket = 0
                best_idx = -1
                best_val = -1.0
                for b in range(num_buckets):
                    head = heads[b]
                    bucket = buckets[b]
                    if head < len(bucket):
                        p_idx = bucket[head]
                        score = trial_scores[p_idx] * mults[b]
                        if score > best_val or (score == best_val and p_idx < best_idx):
                            best_val = score
                            best_idx = p_idx
                            best_bucket = b

                heads[best_bucket] += 1
                taken_in_trial.append(best_idx)
                taken_counts[pick_key][best_idx] += 1
                landing_picks[best_idx].append(overall_pick)
                team_counts = landing_team_counts[best_idx]
                team_counts[owner_rid] = team_counts.get(owner_rid, 0) + 1

    avail_counts: Dict[Tuple[int, int], List[int]] = {
        pick_key: [reached_counts[pick_key] - u for u in unavail_counts[pick_key]]
        for pick_key in unavail_counts
    }

    pick_outlooks = _build_pick_outlooks(
        draft_year=draft_year,
        rounds=rounds_clean,
        num_teams=num_teams,
        roster_ids=roster_ids,
        team_names=team_names,
        current_owner=current_owner,
        r1_slot_counts=r1_slot_counts,
        r1_expected_slot=r1_expected_slot,
        r1_slot_denom=r1_slot_denom,
        later_slot_counts=later_slot_counts,
        later_expected_slot=later_expected_slot,
        later_slot_denom=later_slot_denom,
        playoff_teams=playoff_teams,
        prospects=prospects,
        avail_counts=avail_counts,
        taken_counts=taken_counts,
        priority_by_key=priority_by_key,
        n_sims=n_sims,
    )

    landings: Dict[str, ProspectLanding] = {}
    for i, p in enumerate(prospects):
        picks_list = landing_picks[i]
        if not picks_list:
            continue
        sorted_picks = sorted(picks_list)
        top_team_rows = sorted(
            landing_team_counts[i].items(),
            key=lambda item: (-item[1], team_names[item[0]], item[0]),
        )[:3]
        landings[p.prospect_key] = ProspectLanding(
            prospect_key=p.prospect_key,
            name=p.name,
            position=p.position,
            class_rank=p.class_rank if p.class_rank > 0 else i + 1,
            p10_pick=_percentile(sorted_picks, 0.10),
            median_pick=_percentile(sorted_picks, 0.50),
            p90_pick=_percentile(sorted_picks, 0.90),
            top_teams=[
                (team_names[rid], round(cnt / n_sims, 4)) for rid, cnt in top_team_rows
            ],
        )

    expected_r1_order = sorted(roster_ids, key=lambda rid: (r1_expected_slot[rid], rid))
    expected_later_order = sorted(roster_ids, key=lambda rid: (later_expected_slot[rid], rid))
    illustrative = _build_illustrative_mock(
        prospects=prospects,
        base_scores=base_scores,
        positions=positions,
        expected_r1_order=expected_r1_order,
        expected_later_order=expected_later_order,
        rounds=rounds_clean,
        total_picks=total_picks,
        current_owner=current_owner,
        team_names=team_names,
        team_mults=team_mults,
        team_modes=team_modes,
        team_holes=team_holes,
    )

    return MockDraftResult(
        draft_year=draft_year,
        source_label=source_label,
        sims=n_sims,
        rounds=rounds_clean,
        num_teams=num_teams,
        prospect_count=len(prospects),
        truncated=truncated,
        illustrative=illustrative,
        pick_outlooks=pick_outlooks,
        landings=landings,
    )


def _find_tier_cliffs(
    board: Sequence[Prospect],
    mock: MockDraftResult,
    owned_picks: Sequence[PickOutlook],
) -> List[str]:
    if not board or not owned_picks:
        return []
    num_teams = max(1, mock.num_teams)
    ordered = sorted(
        board,
        key=lambda p: (
            p.class_rank if p.class_rank > 0 else sys.maxsize,
            -p.class_score,
            p.prospect_key,
        ),
    )
    fallback_ranks = {p.prospect_key: idx for idx, p in enumerate(ordered, start=1)}
    all_tier_one = all(p.tier <= 1 for p in ordered)
    owned_overalls = [
        (_pick_overall(po, num_teams), _format_round_slot(po.round, po.expected_slot, num_teams)[1])
        for po in owned_picks
    ]

    by_pos: Dict[str, List[Prospect]] = {}
    for p in ordered:
        by_pos.setdefault(p.position, []).append(p)

    cliffs: List[Tuple[int, str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for pos in _STANDING_POSITIONS:
        pos_list = by_pos.get(pos, [])
        for prev_p, curr_p in zip(pos_list, pos_list[1:]):
            tier_drop = curr_p.tier > prev_p.tier
            score_drop = (
                all_tier_one
                and prev_p.class_score > 0.0
                and ((prev_p.class_score - curr_p.class_score) / prev_p.class_score)
                > _TIER_DROP_THRESHOLD
            )
            if not (tier_drop or score_drop):
                continue

            landing = mock.landings.get(prev_p.prospect_key)
            cliff_pick = (
                landing.median_pick
                if landing is not None
                else (
                    prev_p.class_rank
                    if prev_p.class_rank > 0
                    else fallback_ranks[prev_p.prospect_key]
                )
            )
            near_owned = [
                (abs(cliff_pick - owned_ov), owned_lbl)
                for owned_ov, owned_lbl in owned_overalls
                if abs(cliff_pick - owned_ov) <= _TIER_CLIFF_WINDOW
            ]
            if not near_owned:
                continue

            cliff_key = (pos, prev_p.prospect_key)
            if cliff_key in seen:
                continue
            seen.add(cliff_key)
            _, nearest_label = min(near_owned, key=lambda item: item[0])
            cliff_label = _format_pick_label(cliff_pick, num_teams)
            if tier_drop:
                msg = (
                    f"{pos} Tier {prev_p.tier}->{curr_p.tier} drop after {prev_p.name} "
                    f"(~{cliff_label}, near {nearest_label})"
                )
            else:
                msg = (
                    f"{pos} tier drop after {prev_p.name} (~{cliff_label}, near {nearest_label})"
                )
            cliffs.append((cliff_pick, pos, msg))

    cliffs.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in cliffs]


def build_class_strategy(
    mock: MockDraftResult,
    my_roster_id: int,
    my_window_label: str,
    my_standings: Sequence[PositionStanding],
    targets: Sequence[ProspectTarget],
    board: Sequence[Prospect],
) -> DraftClassStrategy:
    """Summarize team-specific target reachability, trade-up slots, and tier cliffs."""
    num_teams = max(1, mock.num_teams)
    source_label = mock.source_label or (board[0].source_label if board else "")
    positional_holes = [
        st.position
        for st in sorted(my_standings, key=lambda s: (s.mine - s.median, s.position))
        if st.is_hole
    ]

    owned_picks = sorted(
        (po for po in mock.pick_outlooks if po.owner_roster_id == my_roster_id),
        key=lambda po: (po.round, po.expected_slot, po.original_roster_id),
    )

    board_by_key: Dict[str, Prospect] = {p.prospect_key: p for p in board}
    avail_by_pick: Dict[Tuple[int, int], Dict[str, float]] = {
        (po.round, po.original_roster_id): {
            ppo.prospect_key: ppo.avail_pct for ppo in po.prospects
        }
        for po in mock.pick_outlooks
    }
    overall_by_pick: List[Tuple[int, PickOutlook]] = [
        (_pick_overall(po, num_teams), po) for po in mock.pick_outlooks
    ]

    ordered_targets = sorted(targets, key=lambda t: _target_sort_key(t, board_by_key))

    reachability: List[TargetReachability] = []
    for target in ordered_targets:
        key = target.prospect_key
        prospect = board_by_key.get(key)
        landing = mock.landings.get(key)
        class_rank = (
            prospect.class_rank
            if (prospect is not None and prospect.class_rank > 0)
            else (landing.class_rank if landing is not None else None)
        )
        p10_pick = landing.p10_pick if landing is not None else None
        median_pick = landing.median_pick if landing is not None else None
        p90_pick = landing.p90_pick if landing is not None else None

        if not owned_picks:
            best_label = None
            avail_best = 0.0
            best_overall: Optional[int] = None
        else:
            best_po = max(
                owned_picks,
                key=lambda po: (
                    avail_by_pick[(po.round, po.original_roster_id)].get(key, 0.0),
                    -_pick_overall(po, num_teams),
                ),
            )
            _, best_label = _format_round_slot(best_po.round, best_po.expected_slot, num_teams)
            best_overall = _pick_overall(best_po, num_teams)
            avail_best = avail_by_pick[(best_po.round, best_po.original_roster_id)].get(key, 0.0)

        rec_slot: Optional[int] = None
        if target.priority == "fade":
            action = "Fade / pass"
        elif prospect is None and landing is None:
            action = "Off-board sleeper (unranked in consensus)"
        elif landing is None:
            action = "Likely available (late/UDFA)"
        elif not owned_picks:
            if target.priority in ("must", "target"):
                rec_slot = landing.p10_pick
                rec_label = _format_pick_label(rec_slot, num_teams)
                action = f"No owned picks; trade into ~{rec_label}"
            else:
                action = "No owned picks; monitor"
        elif (
            target.priority in ("must", "target")
            and avail_best < _TRADE_UP_AVAIL_CUTOFF
            and best_overall is not None
            and best_overall > 1
        ):
            candidates = [
                (ov_slot, avail_by_pick[(po.round, po.original_roster_id)].get(key, 0.0))
                for ov_slot, po in overall_by_pick
                if ov_slot < best_overall
                and avail_by_pick[(po.round, po.original_roster_id)].get(key, 0.0)
                >= _TRADE_UP_TARGET_AVAIL
            ]
            if candidates:
                rec_slot = max(candidates, key=lambda item: (item[0], item[1]))[0]
            else:
                rec_slot = max(1, min(best_overall - 1, landing.p10_pick))
            rec_label = _format_pick_label(rec_slot, num_teams)
            action = f"Trade up to ~{rec_label} ({avail_best:.0%} at {best_label})"
        elif avail_best >= 0.75:
            action = f"Hold / likely available at {best_label} ({avail_best:.0%})"
        elif avail_best >= _TRADE_UP_AVAIL_CUTOFF:
            if target.priority in ("must", "target"):
                action = f"Coin-flip at {best_label} ({avail_best:.0%}); watch trade-up"
            else:
                action = f"Watch at {best_label} ({avail_best:.0%})"
        else:
            action = f"Unlikely at {best_label} ({avail_best:.0%}); monitor"

        reachability.append(
            TargetReachability(
                target=target,
                class_rank=class_rank,
                p10_pick=p10_pick,
                median_pick=median_pick,
                p90_pick=p90_pick,
                best_owned_pick=best_label,
                avail_at_best_pick=avail_best,
                recommended_slot=rec_slot,
                action=action,
            )
        )

    tier_cliffs = _find_tier_cliffs(board, mock, owned_picks)
    return DraftClassStrategy(
        draft_year=mock.draft_year,
        source_label=source_label,
        window_label=my_window_label,
        positional_holes=positional_holes,
        owned_picks=owned_picks,
        target_reachability=reachability,
        tier_cliffs=tier_cliffs,
    )
