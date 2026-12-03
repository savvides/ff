"""Pure deterministic decision-review checks and posture rollup."""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from ff.analysis.cleanup import audit_roster, designation, ir_eligible_statuses
from ff.analysis.trade import analyze_trade, apply_site_adjustments
from ff.analysis.window import evaluate_trade_filters
from ff.contracts import (
    Asset,
    DecisionReview,
    NewsFlag,
    NewsReview,
    OfferVerdict,
    PlayerNewsBrief,
    ReviewAction,
    ReviewFinding,
    ReviewPosture,
    Roster,
    SeasonPhase,
    StandingProjection,
    TeamWindow,
    TradeEvaluation,
    TradeSide,
)
from ff.values import ValueBook, normalize_pick

TRADE_CHECK_IDS: Tuple[str, ...] = (
    "asset_resolution",
    "value_edge",
    "offer_realism",
    "strategy_window",
    "roster_impact",
    "pick_sensitivity",
    "news_injury",
)

WAIVER_CHECK_IDS: Tuple[str, ...] = (
    "eligibility",
    "free_slot_check",
    "drop_opportunity_cost",
    "window_fit",
    "fab_calibration",
    "news_injury",
)

LINEUP_CHECK_IDS: Tuple[str, ...] = (
    "starter_legality",
    "points_left_on_bench",
    "tossup_margins",
    "kickoff_flex_trap",
    "waiver_upgrade_check",
    "news_and_window_context",
)

EXPECTED_CHECK_IDS: Dict[ReviewAction, Tuple[str, ...]] = {
    "trade": TRADE_CHECK_IDS,
    "waiver": WAIVER_CHECK_IDS,
    "lineup": LINEUP_CHECK_IDS,
}


def compute_posture(findings: Sequence[ReviewFinding]) -> ReviewPosture:
    """Roll up finding severities into a single deterministic decision posture."""
    if any(f.severity == "BLOCKER" for f in findings):
        return "BLOCKED"
    risk_count = sum(1 for f in findings if f.severity == "RISK")
    unknown_count = sum(1 for f in findings if f.severity == "UNKNOWN")
    watch_count = sum(1 for f in findings if f.severity == "WATCH")
    if risk_count >= 2 or (risk_count == 1 and unknown_count >= 1):
        return "RETHINK"
    if risk_count >= 1 or watch_count >= 1 or unknown_count >= 1:
        return "CAUTION"
    return "GO"


_UNHEALTHY_ACTIVE_STATUSES: FrozenSet[str] = frozenset(
    {"ir", "injured reserve", "pup", "physically unable to perform", "sus", "suspended", "out"}
)
_WATCH_INJURY_STATUSES: FrozenSet[str] = frozenset({"questionable", "doubtful"})
_HIGH_RISK_FLAG_CODES: FrozenSet[str] = frozenset({"INJURY", "DISCIPLINE", "ROLE_CHANGE"})
_DEDICATED_POSITIONS: Tuple[str, ...] = ("QB", "RB", "WR", "TE")
_TIER_WORSE: Dict[str, str] = {"early": "mid", "mid": "late", "late": "late"}
_TIER_BETTER: Dict[str, str] = {"late": "mid", "mid": "early", "early": "early"}


def _ordinal_round(rnd: int) -> str:
    if 10 <= rnd % 100 <= 20:
        return f"{rnd}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(rnd % 10, "th")
    return f"{rnd}{suffix}"


def _trade_subject(evaluation: TradeEvaluation, subject: Optional[str]) -> str:
    if subject and subject.strip():
        return subject.strip()
    give_names = [a.name for a in evaluation.side_b.assets]
    get_names = [a.name for a in evaluation.side_a.assets]
    give_str = ", ".join(give_names) if give_names else "(empty)"
    get_str = ", ".join(get_names) if get_names else "(empty)"
    return f"Give: {give_str} -> Get: {get_str}"


def _secondary_missing(evaluation: TradeEvaluation, book: ValueBook) -> bool:
    sec_source = evaluation.effective_secondary_source() or book.secondary_source
    return (
        sec_source in (None, "none")
        or evaluation.secondary_value_a is None
        or evaluation.secondary_value_b is None
        or not evaluation.side_a.secondary_complete
        or not evaluation.side_b.secondary_complete
    )


def _check_trade_asset_resolution(
    evaluation: TradeEvaluation,
    verdict: OfferVerdict,
    book: ValueBook,
    fc_only: bool,
    gaps: List[str],
) -> ReviewFinding:
    sec_missing = _secondary_missing(evaluation, book)
    sec_label = evaluation.secondary_label or book.secondary_label or "Secondary market"

    if evaluation.unresolved or not evaluation.side_a.assets or not evaluation.side_b.assets:
        evidence: List[str] = []
        if evaluation.unresolved:
            evidence.append(f"Unresolved token(s): {', '.join(evaluation.unresolved)}")
        if not evaluation.side_a.assets:
            evidence.append("Receive side (side_a) is empty")
        if not evaluation.side_b.assets:
            evidence.append("Give side (side_b) is empty")
        if not fc_only and sec_missing:
            gaps.append(f"{sec_label} values unavailable or incomplete")
        return ReviewFinding(
            check_id="asset_resolution",
            dimension="Asset & Price Integrity",
            severity="BLOCKER",
            summary="Trade contains unresolved assets or an empty side.",
            evidence=evidence,
        )

    if not fc_only and (verdict.status == "CANNOT_JUDGE" or sec_missing):
        evidence = list(verdict.reasons) or [f"{sec_label} values unavailable or incomplete"]
        gaps.extend(evidence)
        return ReviewFinding(
            check_id="asset_resolution",
            dimension="Asset & Price Integrity",
            severity="UNKNOWN",
            summary=f"Active market coverage incomplete ({sec_label} unjudged).",
            evidence=evidence,
        )

    markets = "FantasyCalc only" if fc_only else f"FantasyCalc + {sec_label}"
    total_assets = len(evaluation.side_a.assets) + len(evaluation.side_b.assets)
    return ReviewFinding(
        check_id="asset_resolution",
        dimension="Asset & Price Integrity",
        severity="CLEAR",
        summary=f"All {total_assets} assets resolved and priced ({markets}).",
        evidence=[],
    )


def _check_trade_value_edge(
    evaluation: TradeEvaluation,
    fc_only: bool,
    gaps: List[str],
) -> ReviewFinding:
    if evaluation.unresolved or not evaluation.side_a.assets or not evaluation.side_b.assets:
        reason = "Net value cannot be judged with unresolved tokens or an empty side"
        gaps.append(reason)
        return ReviewFinding(
            check_id="value_edge",
            dimension="Net Value & Market Consensus",
            severity="UNKNOWN",
            summary="Net value unjudged due to unresolved or empty trade side.",
            evidence=[reason],
        )

    fc_delta = evaluation.delta
    fc_pct = evaluation.pct_diff
    sec_delta = None if fc_only else evaluation.secondary_delta
    sec_pct = None if fc_only else evaluation.secondary_pct_diff
    sec_label = evaluation.secondary_label or "Secondary"
    has_sec = sec_delta is not None and sec_pct is not None
    arb = evaluation.secondary_arbitrage_label() if has_sec else None

    evidence = [f"FantasyCalc: {fc_delta:+,} ({fc_pct:.1f}%)"]
    if has_sec and sec_delta is not None and sec_pct is not None:
        evidence.append(f"{sec_label}: {sec_delta:+,} ({sec_pct:.1f}%)")
    if arb:
        evidence.append(f"Market consensus: {arb}")

    fc_losing = fc_delta < 0
    sec_losing = has_sec and sec_delta is not None and sec_delta < 0

    if (
        (fc_only and fc_losing and fc_pct > 20.0)
        or (
            not fc_only
            and has_sec
            and fc_losing
            and fc_pct > 20.0
            and sec_losing
            and sec_pct is not None
            and sec_pct > 20.0
        )
    ):
        scope = "FantasyCalc" if fc_only else f"consensus (FC & {sec_label})"
        return ReviewFinding(
            check_id="value_edge",
            dimension="Net Value & Market Consensus",
            severity="BLOCKER",
            summary=f"Severe >20% {scope} value loss (FC {fc_delta:+,}, {fc_pct:.1f}%).",
            evidence=evidence,
        )

    if (fc_losing and fc_pct > 10.0) or (sec_losing and sec_pct is not None and sec_pct > 10.0):
        return ReviewFinding(
            check_id="value_edge",
            dimension="Net Value & Market Consensus",
            severity="RISK",
            summary="Value loss exceeds 10% in an active market.",
            evidence=evidence,
        )

    slight_fc_loss = fc_losing and 5.0 < fc_pct <= 10.0
    slight_sec_loss = sec_losing and sec_pct is not None and 5.0 < sec_pct <= 10.0
    if arb in ("Value Arbitrage", "Hype Arbitrage") or slight_fc_loss or slight_sec_loss:
        summary = (
            f"Markets diverge ({arb})."
            if arb in ("Value Arbitrage", "Hype Arbitrage")
            else "Modest 5%-10% value loss in an active market."
        )
        return ReviewFinding(
            check_id="value_edge",
            dimension="Net Value & Market Consensus",
            severity="WATCH",
            summary=summary,
            evidence=evidence,
        )

    if not fc_only and not has_sec:
        reason = f"{sec_label} unavailable; consensus value cannot be verified"
        gaps.append(reason)
        return ReviewFinding(
            check_id="value_edge",
            dimension="Net Value & Market Consensus",
            severity="UNKNOWN",
            summary=f"FantasyCalc is fair/favorable, but {sec_label} consensus is unavailable.",
            evidence=evidence + [reason],
        )

    return ReviewFinding(
        check_id="value_edge",
        dimension="Net Value & Market Consensus",
        severity="CLEAR",
        summary=f"Fair or net gain across active markets (FC {fc_delta:+,}, {fc_pct:.1f}%).",
        evidence=[],
    )


def _check_trade_offer_realism(
    evaluation: TradeEvaluation,
    verdict: OfferVerdict,
    partner_window: Optional[TeamWindow],
    season_phase: SeasonPhase,
    gaps: List[str],
) -> ReviewFinding:
    if verdict.status == "CANNOT_JUDGE":
        evidence = list(verdict.reasons) or ["Offer rule cannot be judged"]
        gaps.extend(evidence)
        return ReviewFinding(
            check_id="offer_realism",
            dimension="Acceptance & Partner Fit",
            severity="UNKNOWN",
            summary="Offer realism unjudged because market totals are incomplete.",
            evidence=evidence,
        )

    partner_bad = []
    if partner_window is not None:
        mirrored = evaluation.model_copy(
            update={
                "side_a": evaluation.side_b,
                "side_b": evaluation.side_a,
                "label_a": evaluation.label_b,
                "label_b": evaluation.label_a,
            }
        )
        partner_filters = evaluate_trade_filters(mirrored, partner_window, season_phase)
        partner_bad = [fl for fl in partner_filters if fl.signal in ("MISMATCH", "HEADWIND")]

    fc_pct = verdict.fc_pct if verdict.fc_pct is not None else evaluation.pct_diff
    fc_win_fail = (
        verdict.status == "FAIL"
        and evaluation.delta > 0
        and fc_pct >= verdict.threshold_pct
    )

    if fc_win_fail or partner_bad:
        evidence = []
        if fc_win_fail:
            evidence.append(
                f"You win FC by {evaluation.delta:+,} ({fc_pct:.1f}% >= {verdict.threshold_pct:.0f}% offer rule)"
            )
        for fl in partner_bad:
            evidence.append(f"Partner {fl.name}: {fl.signal} - {fl.summary}")
        summary = (
            "Offer exceeds 10% parity rule in your favor and/or clashes with partner's window."
            if fc_win_fail and partner_bad
            else (
                "Offer exceeds 10% rule in your favor; partner likely declines."
                if fc_win_fail
                else "Mirrored trade triggers window/timing friction for partner."
            )
        )
        return ReviewFinding(
            check_id="offer_realism",
            dimension="Acceptance & Partner Fit",
            severity="RISK",
            summary=summary,
            evidence=evidence,
        )

    if partner_window is None or verdict.status == "FAIL":
        evidence = []
        fc_loss_fail = False
        if verdict.status == "FAIL":
            sec_label = verdict.secondary_label or "Secondary"
            if evaluation.delta <= 0 and fc_pct >= verdict.threshold_pct:
                fc_loss_fail = True
                evidence.append(
                    f"Offer fails {verdict.threshold_pct:.0f}% rule in partner's favor (FC {evaluation.delta:+,}, {fc_pct:.1f}%)"
                )
            else:
                sec_pct_str = f"{verdict.secondary_pct:.1f}%" if verdict.secondary_pct is not None else "n/a"
                evidence.append(
                    f"{sec_label} failed {verdict.threshold_pct:.0f}% rule while FC stayed within parity "
                    f"(FC {fc_pct:.1f}%, {sec_label} {sec_pct_str})"
                )
        if partner_window is None:
            evidence.append("Partner window omitted (--partner not specified); partner fit unverified")
            if fc_loss_fail:
                summary = (
                    f"Partner omitted; offer fails {verdict.threshold_pct:.0f}% rule in partner's favor."
                )
            elif verdict.status == "FAIL":
                summary = (
                    f"Partner omitted; {verdict.secondary_label or 'Secondary market'} failed "
                    f"{verdict.threshold_pct:.0f}% parity rule while FC is within threshold."
                )
            else:
                summary = "Partner omitted; acceptance realism beyond raw value is unverified."
        elif fc_loss_fail:
            summary = (
                f"Offer fails {verdict.threshold_pct:.0f}% rule in partner's favor "
                "(partner likely accepts, verify overpay)."
            )
        else:
            summary = (
                f"{verdict.secondary_label or 'Secondary market'} failed "
                f"{verdict.threshold_pct:.0f}% parity rule while FC is within threshold."
            )
        return ReviewFinding(
            check_id="offer_realism",
            dimension="Acceptance & Partner Fit",
            severity="WATCH",
            summary=summary,
            evidence=evidence,
        )

    return ReviewFinding(
        check_id="offer_realism",
        dimension="Acceptance & Partner Fit",
        severity="CLEAR",
        summary=f"Passes {verdict.threshold_pct:.0f}% parity rule and fits {partner_window.team_name}'s window.",
        evidence=[],
    )


def _check_trade_strategy_window(
    evaluation: TradeEvaluation,
    my_window: Optional[TeamWindow],
    season_phase: SeasonPhase,
    gaps: List[str],
) -> ReviewFinding:
    filters = evaluate_trade_filters(evaluation, my_window, season_phase)
    if my_window is None:
        reason = "Team window unavailable; configure user/team to evaluate window fit"
        gaps.append(reason)
        evidence = [reason] + [
            f"{fl.name}: {fl.signal} - {fl.summary}"
            for fl in filters
            if fl.signal not in ("NEUTRAL", "N/A")
        ]
        return ReviewFinding(
            check_id="strategy_window",
            dimension="Window, Duration & Seasonal Timing",
            severity="UNKNOWN",
            summary="Team competitive window unavailable.",
            evidence=evidence,
        )

    bad = [fl for fl in filters if fl.signal in ("MISMATCH", "HEADWIND")]
    if bad:
        return ReviewFinding(
            check_id="strategy_window",
            dimension="Window, Duration & Seasonal Timing",
            severity="RISK",
            summary=f"Trade clashes with {my_window.diagnosed} window or seasonal liquidity.",
            evidence=[f"{fl.name}: {fl.signal} - {fl.summary}" for fl in bad],
        )

    caution = [fl for fl in filters if fl.signal == "CAUTION"]
    dur = next((fl for fl in filters if fl.name == "Duration"), None)
    auto_middle_trap = (
        evaluation.is_dynasty
        and my_window.diagnosed == "MIDDLE_TRAP"
        and my_window.target_source == "auto"
        and (dur is None or dur.signal != "ALIGNED" or my_window.pivot_lean is None)
    )
    if caution or auto_middle_trap:
        evidence = [f"{fl.name}: {fl.signal} - {fl.summary}" for fl in caution]
        if auto_middle_trap:
            lean = my_window.pivot_lean or "no pivot lean"
            evidence.append(f"Auto MIDDLE_TRAP ({lean}): trade lacks clear dual-horizon pivot alignment")
        return ReviewFinding(
            check_id="strategy_window",
            dimension="Window, Duration & Seasonal Timing",
            severity="WATCH",
            summary="Window or timing caution flagged for this move.",
            evidence=evidence,
        )

    return ReviewFinding(
        check_id="strategy_window",
        dimension="Window, Duration & Seasonal Timing",
        severity="CLEAR",
        summary=f"Aligned with {my_window.diagnosed} window ({season_phase.label}).",
        evidence=[],
    )


def _is_healthy_active_status(status: Optional[str], injury_status: Optional[str]) -> bool:
    st = (status or "").strip().lower()
    inj = (injury_status or "").strip().lower()
    return st not in _UNHEALTHY_ACTIVE_STATUSES and inj not in _UNHEALTHY_ACTIVE_STATUSES


def _player_position(
    pid: str,
    asset_map: Dict[str, Asset],
    book: ValueBook,
    meta: Dict[str, Any],
) -> Optional[str]:
    if pid in asset_map and asset_map[pid].position:
        return asset_map[pid].position
    valued = book.value_for_sleeper_id(pid)
    if valued and valued.position:
        return valued.position
    row = meta.get(pid)
    return row.get("position") if isinstance(row, dict) else None


def _player_is_healthy(
    pid: str,
    asset_map: Dict[str, Asset],
    meta: Dict[str, Any],
) -> bool:
    a = asset_map.get(pid)
    raw_row = meta.get(pid)
    row: Dict[str, Any] = raw_row if isinstance(raw_row, dict) else {}
    if a is not None and not _is_healthy_active_status(a.status, a.injury_status):
        return False
    return _is_healthy_active_status(row.get("status"), row.get("injury_status"))


def _count_healthy_positions(
    pids: Sequence[str],
    asset_map: Dict[str, Asset],
    book: ValueBook,
    meta: Dict[str, Any],
) -> Dict[str, int]:
    counts: Dict[str, int] = {pos: 0 for pos in _DEDICATED_POSITIONS}
    for pid in pids:
        pos = _player_position(pid, asset_map, book, meta)
        if pos in counts and _player_is_healthy(pid, asset_map, meta):
            counts[pos] += 1
    return counts


def _check_trade_roster_impact(
    evaluation: TradeEvaluation,
    book: ValueBook,
    my_roster: Optional[Roster],
    roster_positions: Sequence[str],
    players_meta: Optional[Dict[str, Any]],
    league_settings: Optional[Dict[str, Any]],
    gaps: List[str],
) -> ReviewFinding:
    if my_roster is None:
        reason = "Target roster unavailable; cannot evaluate roster-spot tax or starter depth"
        gaps.append(reason)
        return ReviewFinding(
            check_id="roster_impact",
            dimension="Roster-Spot Tax & Starter Depth",
            severity="UNKNOWN",
            summary="Roster impact unjudged without target roster.",
            evidence=[reason],
        )

    meta = players_meta or {}
    settings = league_settings or {}
    pos_list = list(roster_positions)
    is_sf = (
        bool(book.format.superflex)
        if book.format is not None
        else ("SUPER_FLEX" in pos_list or pos_list.count("QB") >= 2)
    )
    audit = audit_roster(
        my_roster,
        book,
        meta,
        roster_positions=pos_list,
        taxi_slots=int(settings.get("taxi_slots") or 0),
        reserve_slots=int(settings.get("reserve_slots") or 0),
        taxi_allow_vets=bool(settings.get("taxi_allow_vets")),
        taxi_years=settings.get("taxi_years"),
        is_superflex=is_sf,
        drop_limit=max(16, len(my_roster.player_ids)),
        ir_statuses=ir_eligible_statuses(settings),
    )

    incoming_players = [a for a in evaluation.side_a.assets if not a.is_pick]
    outgoing_players = [a for a in evaluation.side_b.assets if not a.is_pick]
    give_ids: Set[str] = {a.id for a in outgoing_players}
    get_ids: List[str] = [a.id for a in incoming_players]

    net_players = len(incoming_players) - len(outgoing_players)
    free_room = max(0, audit.active_open + len(audit.ir_candidates))
    required_cuts = max(0, net_players - free_room) if net_players > 0 else 0

    active_drops = [
        d for d in audit.drop_candidates if d.is_active and d.player_id not in give_ids
    ]
    if len(active_drops) < required_cuts:
        fallback_starters = sorted(
            (s for s in audit.starters if s.player_id not in give_ids),
            key=lambda s: (s.value, s.name),
        )
        seen_drop_ids = {d.player_id for d in active_drops}
        for s in fallback_starters:
            if s.player_id not in seen_drop_ids:
                active_drops.append(s)
                seen_drop_ids.add(s.player_id)

    forced_drops = active_drops[:required_cuts]
    forced_drop_ids = {d.player_id for d in forced_drops}
    forced_drop_value = sum(d.value for d in forced_drops)
    insufficient_cuts = required_cuts > len(forced_drops)

    # Starter depth check against dedicated starting slots (QB counts SUPER_FLEX as well).
    dedicated_req: Dict[str, int] = {
        "QB": pos_list.count("QB") + pos_list.count("SUPER_FLEX"),
        "RB": pos_list.count("RB"),
        "WR": pos_list.count("WR"),
        "TE": pos_list.count("TE"),
    }
    asset_map: Dict[str, Asset] = {a.id: a for a in outgoing_players + incoming_players}
    excluded_pool = set(my_roster.taxi) | set(my_roster.reserve)
    pre_active = list(dict.fromkeys(pid for pid in my_roster.player_ids if pid not in excluded_pool))
    post_active = [pid for pid in pre_active if pid not in give_ids and pid not in forced_drop_ids]
    for pid in get_ids:
        if pid not in post_active:
            post_active.append(pid)

    pre_healthy = _count_healthy_positions(pre_active, asset_map, book, meta)
    post_healthy = _count_healthy_positions(post_active, asset_map, book, meta)
    incoming_healthy = _count_healthy_positions(get_ids, asset_map, book, meta)
    outgoing_positions = {
        a.position for a in outgoing_players if a.position in dedicated_req
    }
    shortages: List[str] = []
    for pos in _DEDICATED_POSITIONS:
        req = dedicated_req[pos]
        if req <= 0 or pos not in outgoing_positions:
            continue
        if post_healthy[pos] < req and (
            post_healthy[pos] < pre_healthy[pos] or incoming_healthy[pos] == 0
        ):
            shortages.append(
                f"{pos} healthy active depth drops {pre_healthy[pos]} -> {post_healthy[pos]} (need {req})"
            )

    wipes_gain = required_cuts > 0 and evaluation.delta > 0 and forced_drop_value >= evaluation.delta
    if forced_drop_value >= 1000 or wipes_gain or insufficient_cuts or shortages:
        evidence: List[str] = []
        if required_cuts > 0:
            drop_desc = ", ".join(f"{d.name} ({d.value:,} FC)" for d in forced_drops) or "no bench cuts available"
            evidence.append(
                f"Requires {required_cuts} active cut(s) totaling {forced_drop_value:,} FC: {drop_desc}"
            )
            if wipes_gain:
                evidence.append(
                    f"Forced drop cost ({forced_drop_value:,} FC) wipes out trade gain ({evaluation.delta:+,} FC)"
                )
        evidence.extend(shortages)
        return ReviewFinding(
            check_id="roster_impact",
            dimension="Roster-Spot Tax & Starter Depth",
            severity="RISK",
            summary="Trade imposes a severe roster-cut tax or creates a starter depth hole.",
            evidence=evidence,
        )

    if required_cuts > 0 and 300 <= forced_drop_value < 1000:
        drop_desc = ", ".join(f"{d.name} ({d.value:,} FC)" for d in forced_drops)
        return ReviewFinding(
            check_id="roster_impact",
            dimension="Roster-Spot Tax & Starter Depth",
            severity="WATCH",
            summary=f"2-for-1/expansion requires cutting {forced_drop_value:,} FC in active depth.",
            evidence=[f"Forced active cut(s): {drop_desc}"],
        )

    return ReviewFinding(
        check_id="roster_impact",
        dimension="Roster-Spot Tax & Starter Depth",
        severity="CLEAR",
        summary="No material roster-spot tax or new positional starter shortage.",
        evidence=[],
    )


def _normalize_attr_side(side_label: str) -> str:
    low = side_label.strip().lower()
    if low in ("get", "you get", "a", "side_a"):
        return "get"
    if low in ("give", "you give", "b", "side_b"):
        return "give"
    return low


def _canonical_pick_key(asset: Asset) -> str:
    id_key = normalize_pick(asset.id) or ""
    name_key = normalize_pick(asset.name) or ""
    if re.search(r"(pick \d+\.\d+|early|mid|late)$", name_key):
        return name_key
    return id_key or name_key


def _parse_pick_parts(asset: Asset) -> Tuple[Optional[str], Optional[int], Optional[str], bool]:
    key = _canonical_pick_key(asset)
    slot_m = re.match(r"^(20\d{2}) pick (\d+)\.\d+$", key)
    if slot_m:
        return slot_m.group(1), int(slot_m.group(2)), None, True
    m = re.match(r"^(20\d{2}) (\d+)(?: (early|mid|late))?$", key)
    if m:
        return m.group(1), int(m.group(2)), m.group(3), False
    return None, None, None, False


def _match_side_attributions(
    side_assets: Sequence[Asset],
    side_key: str,
    pick_attributions: Optional[Sequence[Tuple[str, int, Optional[str]]]],
) -> Dict[int, Tuple[int, Optional[str]]]:
    entries = [
        (orig_rid, tok_or_tier)
        for sl, orig_rid, tok_or_tier in (pick_attributions or ())
        if _normalize_attr_side(sl) == side_key
    ]
    if not entries:
        return {}

    matched: Dict[int, Tuple[int, Optional[str]]] = {}
    used_attrs: Set[int] = set()
    pick_indices = [idx for idx, a in enumerate(side_assets) if a.is_pick]
    parsed_entries = [
        (orig_rid, tok_or_tier, normalize_pick(tok_or_tier) if tok_or_tier else None)
        for orig_rid, tok_or_tier in entries
    ]

    # Pass 1: exact normalized pick key across all picks before any loose fallback.
    for a_idx in pick_indices:
        a_norm = _canonical_pick_key(side_assets[a_idx])
        if not a_norm:
            continue
        for e_idx, (orig_rid, tok_or_tier, e_norm) in enumerate(parsed_entries):
            if e_idx in used_attrs or not e_norm:
                continue
            if e_norm == a_norm:
                matched[a_idx] = (orig_rid, tok_or_tier)
                used_attrs.add(e_idx)
                break

    # Pass 2: (season, round) fallback for remaining unmatched picks and full pick tokens
    # (preferring tier-compatible matches when an explicit tier differs).
    for a_idx in pick_indices:
        if a_idx in matched:
            continue
        a_season, a_rnd, a_tier, _ = _parse_pick_parts(side_assets[a_idx])
        if a_season is None or a_rnd is None:
            continue
        for e_idx, (orig_rid, tok_or_tier, e_norm) in enumerate(parsed_entries):
            if e_idx in used_attrs or not e_norm:
                continue
            e_m = re.match(r"^(20\d{2}) (\d+)(?: (early|mid|late))?$", e_norm)
            if not e_m:
                continue
            e_season, e_rnd, e_tier = e_m.group(1), int(e_m.group(2)), e_m.group(3)
            if a_season == e_season and a_rnd == e_rnd and (
                e_tier is None or a_tier is None or a_tier == e_tier
            ):
                matched[a_idx] = (orig_rid, tok_or_tier)
                used_attrs.add(e_idx)
                break

    # Pass 3: match bare tiers ("early"/"mid"/"late") or None positionally to remaining picks.
    for e_idx, (orig_rid, tok_or_tier, e_norm) in enumerate(parsed_entries):
        if e_idx in used_attrs or e_norm:
            continue
        tok_low = tok_or_tier.strip().lower() if tok_or_tier else None
        for a_idx in pick_indices:
            if a_idx in matched:
                continue
            _, _, a_tier, _ = _parse_pick_parts(side_assets[a_idx])
            if tok_low in ("early", "mid", "late") and a_tier == tok_low:
                matched[a_idx] = (orig_rid, tok_or_tier)
                used_attrs.add(e_idx)
                break
        else:
            for a_idx in pick_indices:
                if a_idx not in matched:
                    matched[a_idx] = (orig_rid, tok_or_tier)
                    used_attrs.add(e_idx)
                    break

    return matched


def _is_bubble_owner(sp: StandingProjection) -> bool:
    if 0.25 <= sp.playoff_odds <= 0.75:
        return True
    active_slots = [slot for slot, prob in sp.slot_odds.items() if prob > 0]
    return bool(active_slots) and (max(active_slots) - min(active_slots)) >= 4


def _asset_to_token(asset: Asset, book: ValueBook) -> str:
    if asset.is_pick:
        return asset.name
    if asset.id.isdigit() and book.value_for_sleeper_id(asset.id) is not None:
        return asset.id
    return asset.name


def _tier_from_attr(asset_tier: Optional[str], tok_or_tier: Optional[str]) -> Optional[str]:
    if asset_tier in ("early", "mid", "late"):
        return asset_tier
    if tok_or_tier:
        low = tok_or_tier.strip().lower()
        if low in ("early", "mid", "late"):
            return low
        norm = normalize_pick(tok_or_tier)
        if norm:
            m = re.match(r"^20\d{2} \d+ (early|mid|late)$", norm)
            if m:
                return m.group(1)
    return None


def _check_trade_pick_sensitivity(
    evaluation: TradeEvaluation,
    book: ValueBook,
    players_meta: Optional[Dict[str, Any]],
    standings: Optional[Sequence[StandingProjection]],
    pick_attributions: Optional[Sequence[Tuple[str, int, Optional[str]]]],
    fc_only: bool,
) -> ReviewFinding:
    picks_a = [a for a in evaluation.side_a.assets if a.is_pick]
    picks_b = [a for a in evaluation.side_b.assets if a.is_pick]
    if not picks_a and not picks_b:
        return ReviewFinding(
            check_id="pick_sensitivity",
            dimension="Pick Tier & Bubble Stress-Test",
            severity="CLEAR",
            summary="No draft picks in trade.",
            evidence=[],
        )

    attr_a = _match_side_attributions(evaluation.side_a.assets, "get", pick_attributions)
    attr_b = _match_side_attributions(evaluation.side_b.assets, "give", pick_attributions)
    standings_by_rid = {sp.roster_id: sp for sp in (standings or ())}

    generic_evidence: List[str] = []
    shift_notes: List[str] = []
    stressed_tokens_a: List[str] = []
    stressed_tokens_b: List[str] = []
    shifted_assets_a: List[Asset] = []
    shifted_assets_b: List[Asset] = []
    any_shifted = False

    def _process_side(
        side_assets: Sequence[Asset],
        attr_map: Dict[int, Tuple[int, Optional[str]]],
        side_key: str,
        tokens_out: List[str],
        assets_out: List[Asset],
    ) -> None:
        nonlocal any_shifted
        tier_map = _TIER_WORSE if side_key == "get" else _TIER_BETTER
        for idx, asset in enumerate(side_assets):
            orig_tok = _asset_to_token(asset, book)
            if not asset.is_pick:
                tokens_out.append(orig_tok)
                assets_out.append(asset)
                continue

            season, rnd, parsed_tier, is_slot = _parse_pick_parts(asset)
            attr = attr_map.get(idx)
            if attr is None:
                if not is_slot and (parsed_tier is None or asset.secondary_approx):
                    early = (
                        book.picks.get(f"{season} {rnd} early")
                        if season is not None and rnd is not None
                        else None
                    )
                    late = (
                        book.picks.get(f"{season} {rnd} late")
                        if season is not None and rnd is not None
                        else None
                    )
                    if early is not None and late is not None:
                        spread = early.value - late.value
                        generic_evidence.append(
                            f"{asset.name}: unattributed generic pick "
                            f"(Early {early.value:,} to Late {late.value:,} FC, spread {spread:,})"
                        )
                    else:
                        generic_evidence.append(
                            f"{asset.name}: unattributed generic pick without team/tier"
                        )
                tokens_out.append(orig_tok)
                assets_out.append(asset)
                continue

            orig_rid, tok_or_tier = attr
            sp = standings_by_rid.get(orig_rid)
            if sp is None or is_slot or season is None or rnd is None or not _is_bubble_owner(sp):
                tokens_out.append(orig_tok)
                assets_out.append(asset)
                continue

            cur_tier = _tier_from_attr(parsed_tier, tok_or_tier) or "mid"
            next_tier = tier_map[cur_tier]
            if next_tier == cur_tier:
                tokens_out.append(orig_tok)
                assets_out.append(asset)
                continue

            shifted_tok = f"{season} {_ordinal_round(rnd)} ({next_tier.capitalize()})"
            resolved = book.resolve(shifted_tok)
            if resolved is None:
                tokens_out.append(orig_tok)
                assets_out.append(asset)
                continue

            shifted_copy = resolved.model_copy()
            if fc_only and shifted_copy.secondary_value is not None:
                shifted_copy.secondary_value = None
            any_shifted = True
            owner_lbl = sp.team_name or f"Roster {orig_rid}"
            shift_notes.append(
                f"{owner_lbl} ({sp.playoff_odds:.0%} PO): {side_key} {asset.name} {cur_tier} -> {next_tier} "
                f"({asset.value:,} -> {shifted_copy.value:,} FC)"
            )
            tokens_out.append(shifted_tok)
            assets_out.append(shifted_copy)

    _process_side(evaluation.side_a.assets, attr_a, "get", stressed_tokens_a, shifted_assets_a)
    _process_side(evaluation.side_b.assets, attr_b, "give", stressed_tokens_b, shifted_assets_b)

    stressed_eval: Optional[TradeEvaluation] = None
    delta_swing = 0
    flipped_to_loss = False
    if any_shifted:
        recomputed, unres = analyze_trade(
            stressed_tokens_a,
            stressed_tokens_b,
            book,
            labels=(evaluation.label_a, evaluation.label_b),
            include_secondary=not fc_only,
            players_meta=players_meta,
        )
        if unres:
            recomputed = evaluation.model_copy(
                update={
                    "side_a": TradeSide(assets=shifted_assets_a),
                    "side_b": TradeSide(assets=shifted_assets_b),
                }
            )
            apply_site_adjustments(recomputed)
        stressed_eval = recomputed
        delta_swing = abs(evaluation.delta - stressed_eval.delta)
        was_over_10_loss = evaluation.delta < 0 and evaluation.pct_diff > 10.0
        is_over_10_loss = stressed_eval.delta < 0 and stressed_eval.pct_diff > 10.0
        flipped_to_loss = (not was_over_10_loss) and is_over_10_loss
        shift_notes.append(
            f"Stressed FC delta: {evaluation.delta:+,} -> {stressed_eval.delta:+,} "
            f"(swing {delta_swing:,}, {stressed_eval.pct_diff:.1f}% gap)"
        )

    if any_shifted and flipped_to_loss and stressed_eval is not None:
        return ReviewFinding(
            check_id="pick_sensitivity",
            dimension="Pick Tier & Bubble Stress-Test",
            severity="RISK",
            summary=(
                f"Adverse 1-tier bubble shift flips trade to {stressed_eval.pct_diff:.1f}% FC loss "
                f"({stressed_eval.delta:+,} FC)."
            ),
            evidence=shift_notes + generic_evidence,
        )

    if generic_evidence or (any_shifted and delta_swing >= 500):
        if generic_evidence and any_shifted and delta_swing >= 500:
            summary = f"Generic unattributed pick(s) and >= 500 FC bubble swing ({delta_swing:,} FC)."
        elif generic_evidence:
            summary = "Trade includes generic unattributed pick(s) with wide Early-to-Late variance."
        else:
            summary = f"1-tier bubble pick stress swings FC delta by {delta_swing:,} (>= 500 FC)."
        return ReviewFinding(
            check_id="pick_sensitivity",
            dimension="Pick Tier & Bubble Stress-Test",
            severity="WATCH",
            summary=summary,
            evidence=generic_evidence + shift_notes,
        )

    summary = (
        f"1-tier bubble stress moves FC delta by {delta_swing:,} (< 500 FC) without flipping verdict."
        if any_shifted
        else "All picks attributed with low bubble variance."
    )
    return ReviewFinding(
        check_id="pick_sensitivity",
        dimension="Pick Tier & Bubble Stress-Test",
        severity="CLEAR",
        summary=summary,
        evidence=[],
    )


def _asset_statuses(
    asset: Asset,
    meta_row: Dict[str, Any],
    brief: Optional[PlayerNewsBrief],
) -> List[str]:
    raw_values = [
        asset.status,
        asset.injury_status,
        designation(meta_row) if meta_row else None,
        meta_row.get("status") if meta_row else None,
        meta_row.get("injury_status") if meta_row else None,
        brief.injury_status if brief is not None else None,
    ]
    out: List[str] = []
    for val in raw_values:
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
    return out


def _window_injury_context(my_window: Optional[TeamWindow]) -> Optional[str]:
    if my_window is None:
        return None
    if my_window.diagnosed == "REBUILD":
        return "Window context (REBUILD): injury discount may fit timeline if priced below healthy value"
    if my_window.diagnosed == "CONTEND":
        return "Window context (CONTEND): immediate weekly production lost during title push"
    return f"Window context ({my_window.diagnosed}): verify recovery timeline against pivot plan"


def _check_trade_news_injury(
    evaluation: TradeEvaluation,
    my_window: Optional[TeamWindow],
    players_meta: Optional[Dict[str, Any]],
    news_review: Optional[NewsReview],
    gaps: List[str],
) -> ReviewFinding:
    incoming_players = [a for a in evaluation.side_a.assets if not a.is_pick]
    outgoing_players = [a for a in evaluation.side_b.assets if not a.is_pick]
    all_players = incoming_players + outgoing_players

    if not all_players:
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="CLEAR",
            summary="No players in trade; news/injury check N/A.",
            evidence=[],
        )

    meta = players_meta or {}
    degraded_msg: Optional[str] = None
    if news_review is None:
        degraded_msg = "Player news feed unavailable (news_review omitted)"
        gaps.append(degraded_msg)
    elif news_review.degraded_feeds:
        degraded_msg = f"News feed(s) degraded: {', '.join(news_review.degraded_feeds)}"
        gaps.append(degraded_msg)

    brief_by_id: Dict[str, PlayerNewsBrief] = (
        {b.player_id: b for b in news_review.briefs} if news_review is not None else {}
    )
    risk_evidence: List[str] = []
    watch_evidence: List[str] = []

    for is_incoming, group in ((True, incoming_players), (False, outgoing_players)):
        side_lbl = "Incoming" if is_incoming else "Outgoing"
        for asset in group:
            row = meta.get(asset.id)
            meta_row = row if isinstance(row, dict) else {}
            brief = brief_by_id.get(asset.id)
            statuses = _asset_statuses(asset, meta_row, brief)
            flags: Sequence[NewsFlag] = brief.flags if brief is not None else ()

            if is_incoming:
                bad_statuses = [s for s in statuses if s.lower() in _UNHEALTHY_ACTIVE_STATUSES]
                high_flags = [
                    f for f in flags if f.severity == "high" and f.code in _HIGH_RISK_FLAG_CODES
                ]
                if bad_statuses:
                    risk_evidence.append(f"{side_lbl} {asset.name}: Sleeper status {bad_statuses[0]}")
                for fl in high_flags:
                    risk_evidence.append(f"{side_lbl} {asset.name}: {fl.code} ({fl.severity}) - {fl.headline}")

            watch_statuses = [s for s in statuses if s.lower() in _WATCH_INJURY_STATUSES]
            med_flags = [f for f in flags if f.severity == "medium"]
            if watch_statuses:
                watch_evidence.append(f"{side_lbl} {asset.name}: Sleeper status {watch_statuses[0]}")
            for fl in med_flags:
                watch_evidence.append(f"{side_lbl} {asset.name}: {fl.code} ({fl.severity}) - {fl.headline}")

    if risk_evidence:
        ctx_note = _window_injury_context(my_window)
        if ctx_note:
            risk_evidence.append(ctx_note)
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="RISK",
            summary="Incoming player carries high-severity injury, discipline, or role risk.",
            evidence=risk_evidence,
        )

    if watch_evidence:
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="WATCH",
            summary="Trade player carries Questionable/Doubtful tag or medium news alert.",
            evidence=watch_evidence,
        )

    if degraded_msg is not None:
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="UNKNOWN",
            summary="News feeds degraded or unavailable; injury/role status unverified.",
            evidence=[degraded_msg],
        )

    return ReviewFinding(
        check_id="news_injury",
        dimension="Injury, Role & News Risk",
        severity="CLEAR",
        summary=f"All news feeds healthy; no injury or news flags across {len(all_players)} player(s).",
        evidence=[],
    )


def review_trade(
    *,
    evaluation: TradeEvaluation,
    verdict: OfferVerdict,
    book: ValueBook,
    my_roster: Optional[Roster],
    my_window: Optional[TeamWindow],
    season_phase: SeasonPhase,
    roster_positions: Sequence[str],
    players_meta: Optional[Dict[str, Any]],
    news_review: Optional[NewsReview],
    partner_window: Optional[TeamWindow] = None,
    league_settings: Optional[Dict[str, Any]] = None,
    standings: Optional[Sequence[StandingProjection]] = None,
    pick_attributions: Optional[Sequence[Tuple[str, int, Optional[str]]]] = None,
    fc_only: bool = False,
    subject: Optional[str] = None,
) -> DecisionReview:
    """Run all 7 deterministic red-team checks on a proposed trade."""
    gaps: List[str] = []
    findings = [
        _check_trade_asset_resolution(evaluation, verdict, book, fc_only, gaps),
        _check_trade_value_edge(evaluation, fc_only, gaps),
        _check_trade_offer_realism(evaluation, verdict, partner_window, season_phase, gaps),
        _check_trade_strategy_window(evaluation, my_window, season_phase, gaps),
        _check_trade_roster_impact(
            evaluation, book, my_roster, roster_positions, players_meta, league_settings, gaps
        ),
        _check_trade_pick_sensitivity(
            evaluation, book, players_meta, standings, pick_attributions, fc_only
        ),
        _check_trade_news_injury(evaluation, my_window, players_meta, news_review, gaps),
    ]
    deduped_gaps = list(dict.fromkeys(g for g in gaps if g))
    return DecisionReview(
        action="trade",
        subject=_trade_subject(evaluation, subject),
        posture=compute_posture(findings),
        findings=findings,
        data_gaps=deduped_gaps,
    )

