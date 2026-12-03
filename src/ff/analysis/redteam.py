"""Pure deterministic decision-review checks and posture rollup."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from ff.analysis.cleanup import audit_roster, designation, ir_eligible_statuses
from ff.analysis.compare import resolve_player
from ff.analysis.depth import depth_chart_multiplier
from ff.analysis.fab import bid_summary
from ff.analysis.lineup import (
    BENCH_SLOTS,
    SLOT_ELIGIBILITY,
    UNAVAILABLE,
    game_locked,
    optimal_lineup,
    project_points,
    unavailable,
)
from ff.analysis.news import (
    _NEGATIVE_ROLE_KWS,
    _POSITIVE_ROLE_KWS,
    _POSITIVE_TX_KWS,
    _flag_keywords,
)
from ff.analysis.trade import analyze_trade, apply_site_adjustments
from ff.analysis.window import evaluate_trade_filters
from ff.contracts import (
    Asset,
    DecisionReview,
    FabClaim,
    Lineup,
    LineupSlot,
    NewsFlag,
    NewsReview,
    OfferVerdict,
    PlayerNewsBrief,
    ReviewAction,
    ReviewFinding,
    ReviewPosture,
    Roster,
    RosterAudit,
    RosterSlot,
    SeasonPhase,
    StandingProjection,
    TeamWindow,
    TradeEvaluation,
    TradeSide,
)
from ff.contracts.models import WeeklyContext, WeeklyPlayer, WeeklyWaivers
from ff.sleeper import player_name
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
_LINEUP_UNAVAILABLE_STATUSES: FrozenSet[str] = frozenset(UNAVAILABLE) | {"na", "cov", "dnr", "bye"}
_WATCH_INJURY_STATUSES: FrozenSet[str] = frozenset({"questionable", "doubtful"})
_HIGH_RISK_FLAG_CODES: FrozenSet[str] = frozenset({"INJURY", "DISCIPLINE", "ROLE_CHANGE"})
_WAIVER_HIGH_FLAG_CODES: FrozenSet[str] = frozenset({"INJURY", "DISCIPLINE"})
_DEDICATED_POSITIONS: Tuple[str, ...] = ("QB", "RB", "WR", "TE")
_TIER_WORSE: Dict[str, str] = {"early": "mid", "mid": "late", "late": "late"}
_TIER_BETTER: Dict[str, str] = {"late": "mid", "mid": "early", "early": "early"}
_DIAGNOSED_TO_TARGET: Dict[str, str] = {
    "CONTEND": "contend",
    "MIDDLE_TRAP": "middle_trap",
    "REBUILD": "rebuild",
}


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


def _display_secondary_label(
    evaluation: TradeEvaluation,
    book: Optional[ValueBook] = None,
    *,
    verdict: Optional[OfferVerdict] = None,
    fallback: str = "Secondary market",
) -> str:
    for raw in (
        verdict.secondary_label if verdict is not None else None,
        evaluation.secondary_label,
        book.secondary_label if book is not None else None,
    ):
        label = (raw or "").strip()
        if label and label.lower() != "none":
            return label
    return fallback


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
    sec_label = _display_secondary_label(evaluation, book)
    sec_mid_label = _display_secondary_label(evaluation, book, fallback="secondary market")
    sec_source = evaluation.effective_secondary_source() or book.secondary_source

    if evaluation.unresolved or not evaluation.side_a.assets or not evaluation.side_b.assets:
        evidence: List[str] = []
        if evaluation.unresolved:
            evidence.append(f"Unresolved token(s): {', '.join(evaluation.unresolved)}")
        if not evaluation.side_a.assets:
            evidence.append("Receive side (side_a) is empty")
        if not evaluation.side_b.assets:
            evidence.append("Give side (side_b) is empty")
        sides_empty = not evaluation.side_a.assets or not evaluation.side_b.assets
        has_unpriced_asset = any(
            a.secondary_value is None
            for a in (*evaluation.side_a.assets, *evaluation.side_b.assets)
        )
        if (
            not fc_only
            and sec_missing
            and (not sides_empty or sec_source in (None, "none") or has_unpriced_asset)
        ):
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
            summary=f"Active market coverage incomplete ({sec_mid_label} unjudged).",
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
    sec_label = _display_secondary_label(evaluation)
    sec_mid_label = _display_secondary_label(evaluation, fallback="secondary market")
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
            summary=f"FantasyCalc is fair/favorable, but {sec_mid_label} consensus is unavailable.",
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
        sec_label = _display_secondary_label(evaluation, verdict=verdict)
        sec_mid_label = _display_secondary_label(
            evaluation, verdict=verdict, fallback="secondary market"
        )
        if verdict.status == "FAIL":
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
                    f"Partner omitted; {sec_mid_label} failed "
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
                f"{sec_label} failed "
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


def _build_roster_audit(
    roster: Roster,
    book: ValueBook,
    meta: Dict[str, Any],
    pos_list: List[str],
    settings: Dict[str, Any],
) -> Tuple[RosterAudit, bool]:
    is_sf = (
        bool(book.format.superflex)
        if book.format is not None
        else ("SUPER_FLEX" in pos_list or pos_list.count("QB") >= 2)
    )
    audit = audit_roster(
        roster,
        book,
        meta,
        roster_positions=pos_list,
        taxi_slots=int(settings.get("taxi_slots") or 0),
        reserve_slots=int(settings.get("reserve_slots") or 0),
        taxi_allow_vets=bool(settings.get("taxi_allow_vets")),
        taxi_years=settings.get("taxi_years"),
        is_superflex=is_sf,
        drop_limit=max(16, len(roster.player_ids)),
        ir_statuses=ir_eligible_statuses(settings),
    )
    return audit, is_sf


def _dedicated_slot_requirements(pos_list: Sequence[str]) -> Dict[str, int]:
    return {
        "QB": pos_list.count("QB") + pos_list.count("SUPER_FLEX"),
        "RB": pos_list.count("RB"),
        "WR": pos_list.count("WR"),
        "TE": pos_list.count("TE"),
    }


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
    audit, _ = _build_roster_audit(my_roster, book, meta, pos_list, settings)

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
    dedicated_req = _dedicated_slot_requirements(pos_list)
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


def _news_degraded_message(
    news_review: Optional[NewsReview],
    gaps: List[str],
) -> Optional[str]:
    if news_review is None:
        msg = "Player news feed unavailable (news_review omitted)"
        gaps.append(msg)
        return msg
    if news_review.degraded_feeds:
        msg = f"News feed(s) degraded: {', '.join(news_review.degraded_feeds)}"
        gaps.append(msg)
        return msg
    return None


def _collect_watch_news_evidence(
    side_lbl: str,
    asset: Asset,
    statuses: Sequence[str],
    flags: Sequence[NewsFlag],
) -> List[str]:
    out: List[str] = []
    watch_statuses = [s for s in statuses if s.lower() in _WATCH_INJURY_STATUSES]
    med_flags = [f for f in flags if f.severity == "medium"]
    if watch_statuses:
        out.append(f"{side_lbl} {asset.name}: Sleeper status {watch_statuses[0]}")
    for fl in med_flags:
        out.append(f"{side_lbl} {asset.name}: {fl.code} ({fl.severity}) - {fl.headline}")
    return out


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
    degraded_msg = _news_degraded_message(news_review, gaps)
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

            watch_evidence.extend(_collect_watch_news_evidence(side_lbl, asset, statuses, flags))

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


def _waiver_subject(
    add_token: str,
    drop_token: Optional[str],
    bid: Optional[int],
    add_asset: Optional[Asset],
    drop_asset: Optional[Asset],
    subject: Optional[str],
) -> str:
    if subject and subject.strip():
        return subject.strip()
    add_lbl = add_asset.name if add_asset is not None else (add_token.strip() or "(empty)")
    drop_part = ""
    if drop_token is not None:
        drop_lbl = drop_asset.name if drop_asset is not None else (drop_token.strip() or "(empty)")
        drop_part = f" / Drop: {drop_lbl}"
    bid_part = f" (${bid})" if bid is not None else ""
    return f"Add: {add_lbl}{drop_part}{bid_part}"


def _enriched_player_asset(
    pid: str,
    book: ValueBook,
    meta: Dict[str, Any],
    slot: Optional[RosterSlot] = None,
) -> Asset:
    valued = book.value_for_sleeper_id(pid)
    raw_row = meta.get(pid)
    row: Dict[str, Any] = raw_row if isinstance(raw_row, dict) else {}
    fallback_pos = (slot.position if slot is not None else None) or row.get("position")
    if valued is not None:
        asset = valued.model_copy()
        asset.fill_from_meta(row)
        if asset.position is None and fallback_pos:
            asset.position = fallback_pos
        return asset
    asset = Asset(
        id=pid,
        name=slot.name if slot is not None else player_name(pid, meta),
        kind="player",
        position=fallback_pos,
        team=slot.team if slot is not None else None,
        age=slot.age if slot is not None else None,
        value=slot.value if slot is not None else 0,
        depth_chart_order=slot.depth_chart_order if slot is not None else None,
        injury_status=slot.injury_status if slot is not None else None,
    )
    asset.fill_from_meta(row)
    return asset


def _resolve_waiver_player(
    token: Optional[str],
    book: ValueBook,
    meta: Dict[str, Any],
) -> Optional[Asset]:
    if token is None:
        return None
    tok = token.strip()
    if not tok:
        return None

    pid: Optional[str] = None
    if tok in meta and isinstance(meta[tok], dict):
        pid = tok
    elif meta:
        try:
            pid = resolve_player(tok, meta)
        except ValueError:
            pid = None
    if pid is None:
        resolved = book.resolve(tok)
        if resolved is not None and not resolved.is_pick:
            pid = resolved.id
    if pid is None:
        return None

    return _enriched_player_asset(pid, book, meta)


def _free_room_evidence(audit: RosterAudit) -> List[str]:
    notes: List[str] = []
    if audit.active_open > 0:
        notes.append(f"Open active roster slot(s): {audit.active_open}")
    if audit.ir_candidates:
        ir_names = ", ".join(f"{c.name} ({c.injury_status or 'IR'})" for c in audit.ir_candidates)
        notes.append(f"Zero-cost IR move(s) available: {ir_names}")
    if audit.taxi_candidates:
        taxi_names = ", ".join(c.name for c in audit.taxi_candidates)
        notes.append(f"Zero-cost taxi stash(es) available: {taxi_names}")
    return notes


def _check_waiver_eligibility(
    *,
    add_token: str,
    add_asset: Optional[Asset],
    drop_token: Optional[str],
    drop_asset: Optional[Asset],
    target_roster: Roster,
    rosters: Sequence[Roster],
    audit: RosterAudit,
) -> ReviewFinding:
    evidence: List[str] = []

    if add_asset is None:
        evidence.append(f"Add token '{add_token}' could not be resolved to an NFL player")
    else:
        owner_team: Optional[str] = None
        for r in rosters:
            if add_asset.id in r.player_ids:
                owner_team = r.team_name
                break
        if owner_team is None and add_asset.id in target_roster.player_ids:
            owner_team = target_roster.team_name
        if owner_team is not None:
            evidence.append(f"{add_asset.name} is already rostered by {owner_team}")

    target_ids = set(target_roster.player_ids)
    taxi_set = set(target_roster.taxi)
    reserve_set = set(target_roster.reserve)

    if drop_token is not None:
        if drop_asset is None:
            evidence.append(f"Drop token '{drop_token}' could not be resolved to an NFL player")
        elif drop_asset.id not in target_ids:
            evidence.append(f"{drop_asset.name} is not on {target_roster.team_name}'s roster")
        elif (drop_asset.id in taxi_set or drop_asset.id in reserve_set) and audit.active_open <= 0:
            pool_name = "taxi" if drop_asset.id in taxi_set else "IR/reserve"
            evidence.append(
                f"{drop_asset.name} sits on {pool_name}; cutting frees 0 active slots "
                f"(active_open={audit.active_open})"
            )
    else:
        net_open = audit.active_open + len(audit.ir_candidates) + len(audit.taxi_candidates)
        if net_open <= 0:
            evidence.append(
                f"Active roster is full (active_open={audit.active_open}) with no open IR/taxi moves; "
                "--drop is required"
            )

    if evidence:
        return ReviewFinding(
            check_id="eligibility",
            dimension="Availability & Roster-Cap Legality",
            severity="BLOCKER",
            summary="Waiver claim fails player availability or roster-cap legality.",
            evidence=evidence,
        )

    return ReviewFinding(
        check_id="eligibility",
        dimension="Availability & Roster-Cap Legality",
        severity="CLEAR",
        summary="Target is an unrostered player and active roster capacity is legally covered.",
        evidence=[],
    )


def _check_waiver_free_slot(
    *,
    drop_token: Optional[str],
    drop_asset: Optional[Asset],
    drop_invalid: bool,
    audit: RosterAudit,
    starter_ids: Set[str],
    gaps: List[str],
) -> ReviewFinding:
    free_notes = _free_room_evidence(audit)
    if drop_token is None:
        summary = (
            "No unnecessary cut; open slot or zero-cost IR/taxi move absorbs the add."
            if free_notes
            else "No open slot or free IR/taxi move available."
        )
        return ReviewFinding(
            check_id="free_slot_check",
            dimension="Zero-Cost IR / Taxi Move First",
            severity="CLEAR",
            summary=summary,
            evidence=[],
        )

    if drop_invalid or drop_asset is None:
        reason = "Invalid or unresolved drop target prevents free-slot check"
        gaps.append(reason)
        return ReviewFinding(
            check_id="free_slot_check",
            dimension="Zero-Cost IR / Taxi Move First",
            severity="UNKNOWN",
            summary="Free-slot check unjudged for invalid drop target.",
            evidence=[reason],
        )

    if not free_notes:
        return ReviewFinding(
            check_id="free_slot_check",
            dimension="Zero-Cost IR / Taxi Move First",
            severity="CLEAR",
            summary="No open active slot or IR/taxi stash exists to avoid a cut.",
            evidence=[],
        )

    is_starter = drop_asset.id in starter_ids
    cut_desc = f"Proposed drop: {drop_asset.name} ({drop_asset.value:,} FC)" + (
        " [active starter]" if is_starter else ""
    )
    if drop_asset.value >= 300 or is_starter:
        return ReviewFinding(
            check_id="free_slot_check",
            dimension="Zero-Cost IR / Taxi Move First",
            severity="RISK",
            summary=(
                f"Cutting {drop_asset.name} ({drop_asset.value:,} FC) unnecessarily when free roster room exists."
            ),
            evidence=[cut_desc] + free_notes,
        )

    return ReviewFinding(
        check_id="free_slot_check",
        dimension="Zero-Cost IR / Taxi Move First",
        severity="WATCH",
        summary=f"Cutting {drop_asset.name} ({drop_asset.value:,} FC) despite available open/IR/taxi room.",
        evidence=[cut_desc] + free_notes,
    )


def _check_waiver_drop_opportunity_cost(
    *,
    add_asset: Optional[Asset],
    effective_drop: Optional[Asset],
    drop_supplied: bool,
    drop_invalid: bool,
    target_roster: Roster,
    book: ValueBook,
    meta: Dict[str, Any],
    pos_list: Sequence[str],
    optimal_starter_ids: Set[str],
    lineup_gain: Optional[float],
    gaps: List[str],
) -> ReviewFinding:
    if add_asset is None or drop_invalid:
        reason = "Unresolved or invalid waiver player prevents add-vs-drop comparison"
        gaps.append(reason)
        return ReviewFinding(
            check_id="drop_opportunity_cost",
            dimension="Add vs. Drop Net Value & Lineup Impact",
            severity="UNKNOWN",
            summary="Opportunity cost unjudged due to unresolved/invalid player.",
            evidence=[reason],
        )

    drop_val = effective_drop.value if effective_drop is not None else 0
    net_dynasty = add_asset.value - drop_val
    dynasty_loss = -net_dynasty
    has_lineup_gain = lineup_gain is not None and lineup_gain > 0.0

    drops_optimal_starter = effective_drop is not None and effective_drop.id in optimal_starter_ids

    shortages: List[str] = []
    dedicated_req = _dedicated_slot_requirements(pos_list)
    excluded_pool = set(target_roster.taxi) | set(target_roster.reserve)
    if (
        effective_drop is not None
        and effective_drop.id not in excluded_pool
        and effective_drop.position in dedicated_req
        and dedicated_req[effective_drop.position] > 0
    ):
        drop_pos = effective_drop.position
        pre_active = list(dict.fromkeys(pid for pid in target_roster.player_ids if pid not in excluded_pool))
        post_active = [pid for pid in pre_active if pid != effective_drop.id]
        if add_asset.id not in post_active:
            post_active.append(add_asset.id)
        asset_map = {add_asset.id: add_asset, effective_drop.id: effective_drop}
        pre_healthy = _count_healthy_positions(pre_active, asset_map, book, meta)
        post_healthy = _count_healthy_positions(post_active, asset_map, book, meta)
        incoming_healthy = _count_healthy_positions([add_asset.id], asset_map, book, meta)
        req = dedicated_req[drop_pos]
        if post_healthy[drop_pos] < req and (
            post_healthy[drop_pos] < pre_healthy[drop_pos] or incoming_healthy[drop_pos] == 0
        ):
            shortages.append(
                f"{drop_pos} healthy active depth drops {pre_healthy[drop_pos]} -> {post_healthy[drop_pos]} (need {req})"
            )

    evidence = [f"Add: {add_asset.name} ({add_asset.value:,} FC)"]
    if effective_drop is not None:
        tag = "" if drop_supplied else " (implied lowest active)"
        evidence.append(f"Drop{tag}: {effective_drop.name} ({drop_val:,} FC)")
    else:
        evidence.append("Drop: none required (open/IR/taxi slot)")
    evidence.append(f"Net dynasty value: {net_dynasty:+,} FC")
    if lineup_gain is not None:
        evidence.append(f"Weekly optimal lineup delta: {lineup_gain:+.2f} pts")
    if drops_optimal_starter and effective_drop is not None:
        evidence.append(f"Cut player {effective_drop.name} is a current optimal weekly starter")
    evidence.extend(shortages)

    if drops_optimal_starter or shortages or (dynasty_loss > 500 and not has_lineup_gain):
        if drops_optimal_starter:
            summary = f"Dropping current optimal starter ({effective_drop.name if effective_drop else ''})."
        elif shortages:
            summary = "Cut leaves a dedicated starting slot below league healthy depth."
        else:
            summary = f"Net dynasty loss of {dynasty_loss:,} FC (> 500) without weekly starter upgrade."
        return ReviewFinding(
            check_id="drop_opportunity_cost",
            dimension="Add vs. Drop Net Value & Lineup Impact",
            severity="RISK",
            summary=summary,
            evidence=evidence,
        )

    if (100 < dynasty_loss <= 500 and not has_lineup_gain) or (
        add_asset.value == 0 and not has_lineup_gain
    ):
        summary = (
            f"Unvalued 0 FC speculative add ({add_asset.name})."
            if add_asset.value == 0 and not (100 < dynasty_loss <= 500)
            else f"Net dynasty loss of {dynasty_loss:,} FC (100-500 FC range) without starter upgrade."
        )
        return ReviewFinding(
            check_id="drop_opportunity_cost",
            dimension="Add vs. Drop Net Value & Lineup Impact",
            severity="WATCH",
            summary=summary,
            evidence=evidence,
        )

    return ReviewFinding(
        check_id="drop_opportunity_cost",
        dimension="Add vs. Drop Net Value & Lineup Impact",
        severity="CLEAR",
        summary=f"Net value {net_dynasty:+,} FC aligns with roster and weekly lineup impact.",
        evidence=[],
    )


def _check_waiver_window_fit(
    *,
    add_asset: Optional[Asset],
    effective_drop: Optional[Asset],
    drop_invalid: bool,
    bid: Optional[int],
    my_window: Optional[TeamWindow],
    target_roster: Roster,
    book: ValueBook,
    meta: Dict[str, Any],
    pos_list: Sequence[str],
    is_sf: bool,
    optimal_starter_ids: Set[str],
    projections: Optional[Dict[str, Dict[str, Any]]],
    scoring: Optional[Dict[str, Any]],
    gaps: List[str],
) -> ReviewFinding:
    if my_window is None:
        reason = "Team window unavailable; configure user/team to evaluate waiver window fit"
        gaps.append(reason)
        return ReviewFinding(
            check_id="window_fit",
            dimension="Competitive Window & Role Alignment",
            severity="UNKNOWN",
            summary="Team competitive window unavailable.",
            evidence=[reason],
        )

    if add_asset is None or drop_invalid:
        reason = "Unresolved or invalid waiver player prevents window fit check"
        gaps.append(reason)
        return ReviewFinding(
            check_id="window_fit",
            dimension="Competitive Window & Role Alignment",
            severity="UNKNOWN",
            summary="Window fit unjudged due to unresolved/invalid player.",
            evidence=[reason],
        )

    target_mode = (
        my_window.effective_target
        if my_window.target_source in ("config", "override")
        else _DIAGNOSED_TO_TARGET[my_window.diagnosed]
    )

    def _rebuild_conflicts() -> List[str]:
        issues: List[str] = []
        if (
            effective_drop is not None
            and effective_drop.age is not None
            and effective_drop.age <= 24
            and (effective_drop.position or "") not in ("K", "DEF")
        ):
            issues.append(
                f"Cuts young age-{effective_drop.age:.0f} asset {effective_drop.name} ({effective_drop.value:,} FC)"
            )
        if (
            bid is not None
            and bid > 0
            and add_asset.age is not None
            and add_asset.age >= 28
            and (add_asset.position or "").upper() != "QB"
            and add_asset.value < 1500
        ):
            issues.append(
                f"Spends ${bid} FAAB on age-{add_asset.age:.0f} short-term rental "
                f"{add_asset.name} ({add_asset.value:,} FC)"
            )
        return issues

    def _contend_conflicts() -> List[str]:
        if effective_drop is None:
            return []
        add_mult = depth_chart_multiplier(
            add_asset.position, add_asset.depth_chart_order, add_asset.team, is_superflex=is_sf
        )
        has_proj = projections is not None and scoring is not None
        if has_proj and projections is not None and scoring is not None:
            add_pts = project_points(projections.get(add_asset.id, {}), scoring)
            add_is_zero_stash = add_pts <= 0.0
        else:
            add_is_zero_stash = (
                (not _is_healthy_active_status(add_asset.status, add_asset.injury_status))
                or add_asset.redraft_value == 0
                or (add_asset.value == 0 and add_asset.redraft_value is None)
                or (add_mult < 0.5 and (add_asset.redraft_value or 0) < 1000)
            )
        if not add_is_zero_stash:
            return []

        drop_pos = effective_drop.position
        dedicated_req = _dedicated_slot_requirements(pos_list)
        excluded_pool = set(target_roster.taxi) | set(target_roster.reserve)
        pre_active = list(dict.fromkeys(pid for pid in target_roster.player_ids if pid not in excluded_pool))
        asset_map = {effective_drop.id: effective_drop, add_asset.id: add_asset}
        pre_healthy = _count_healthy_positions(pre_active, asset_map, book, meta)
        drop_mult = depth_chart_multiplier(
            drop_pos, effective_drop.depth_chart_order, effective_drop.team, is_superflex=is_sf
        )
        drop_healthy = _is_healthy_active_status(effective_drop.status, effective_drop.injury_status)
        is_thin_backup = (
            drop_pos in dedicated_req
            and dedicated_req[drop_pos] > 0
            and pre_healthy.get(drop_pos, 0) <= dedicated_req[drop_pos] + 1
            and drop_mult >= 0.70
            and drop_healthy
        )
        if has_proj and projections is not None and scoring is not None:
            drop_pts = project_points(projections.get(effective_drop.id, {}), scoring)
            drop_usable = (
                (drop_pts > 0.0 and drop_healthy)
                or effective_drop.id in optimal_starter_ids
                or is_thin_backup
            )
        else:
            drop_usable = (
                effective_drop.id in optimal_starter_ids
                or (effective_drop.redraft_value is not None and effective_drop.redraft_value >= 1000 and drop_healthy)
                or is_thin_backup
            )
        if drop_usable:
            return [
                f"Cuts usable contributor {effective_drop.name} "
                f"({effective_drop.depth_role or effective_drop.position or '?'}) "
                f"for zero-point stash {add_asset.name}"
            ]
        return []

    if target_mode == "rebuild":
        issues = _rebuild_conflicts()
        if issues:
            return ReviewFinding(
                check_id="window_fit",
                dimension="Competitive Window & Role Alignment",
                severity="RISK",
                summary="Waiver move conflicts with REBUILD timeline.",
                evidence=issues,
            )
    elif target_mode == "contend":
        issues = _contend_conflicts()
        if issues:
            return ReviewFinding(
                check_id="window_fit",
                dimension="Competitive Window & Role Alignment",
                severity="RISK",
                summary="Contender drops usable weekly depth for a zero-point stash.",
                evidence=issues,
            )
    else:
        lean = my_window.pivot_lean
        if lean == "PIVOT_REBUILD":
            issues = _rebuild_conflicts()
            if (
                not issues
                and effective_drop is not None
                and effective_drop.age is not None
                and add_asset.age is not None
                and add_asset.age >= 27
                and effective_drop.age < add_asset.age
                and add_asset.value < effective_drop.value
            ):
                issues.append(
                    f"Swaps younger {effective_drop.name} (age {effective_drop.age:.0f}, {effective_drop.value:,} FC) "
                    f"for older {add_asset.name} (age {add_asset.age:.0f}, {add_asset.value:,} FC) against {lean}"
                )
            if issues:
                return ReviewFinding(
                    check_id="window_fit",
                    dimension="Competitive Window & Role Alignment",
                    severity="WATCH",
                    summary=f"Move conflicts with MIDDLE_TRAP {lean} direction.",
                    evidence=issues,
                )
        elif lean == "PIVOT_CONTEND":
            issues = _contend_conflicts()
            if issues:
                return ReviewFinding(
                    check_id="window_fit",
                    dimension="Competitive Window & Role Alignment",
                    severity="WATCH",
                    summary=f"Move conflicts with MIDDLE_TRAP {lean} direction.",
                    evidence=issues,
                )

    return ReviewFinding(
        check_id="window_fit",
        dimension="Competitive Window & Role Alignment",
        severity="CLEAR",
        summary=f"Aligned with {my_window.diagnosed} window ({my_window.effective_target}).",
        evidence=[],
    )


def _check_waiver_fab_calibration(
    *,
    bid: Optional[int],
    add_asset: Optional[Asset],
    target_roster: Roster,
    settings: Dict[str, Any],
    meta: Dict[str, Any],
    fab_claims: Sequence[FabClaim],
    trending_ids: Optional[Set[str]],
    lineup_gain: Optional[float],
    gaps: List[str],
) -> ReviewFinding:
    waiver_type = settings.get("waiver_type")
    waiver_budget = int(settings.get("waiver_budget") or 0)
    if waiver_type != 2 or waiver_budget <= 0:
        return ReviewFinding(
            check_id="fab_calibration",
            dimension="FAAB Budget & League Bid History",
            severity="CLEAR",
            summary="Non-FAAB league; FAAB calibration N/A.",
            evidence=[],
        )

    remaining_fab = max(0, waiver_budget - target_roster.fab_used)
    all_summary = bid_summary([c.bid for c in fab_claims])
    contested_claims = [c for c in fab_claims if c.bidders > 1]
    contested_summary = bid_summary([c.bid for c in contested_claims])
    pos = add_asset.position if add_asset is not None else None
    pos_summary = (
        bid_summary([c.bid for c in fab_claims if (meta.get(c.player_id) or {}).get("position") == pos])
        if pos
        else None
    )

    stats_evidence = [f"Remaining FAAB: ${remaining_fab} of ${waiver_budget} (spent ${target_roster.fab_used})"]
    if contested_summary is not None:
        stats_evidence.append(
            f"Contested bids (n={int(contested_summary['n'])}): "
            f"median ${contested_summary['median']:g}, p75 ${contested_summary['p75']:g}, max ${contested_summary['max']:g}"
        )
    if all_summary is not None:
        stats_evidence.append(
            f"All claims (n={int(all_summary['n'])}): "
            f"median ${all_summary['median']:g}, p75 ${all_summary['p75']:g}, max ${all_summary['max']:g}"
        )
    if pos_summary is not None and pos:
        stats_evidence.append(
            f"{pos} claims (n={int(pos_summary['n'])}): "
            f"median ${pos_summary['median']:g}, p75 ${pos_summary['p75']:g}, max ${pos_summary['max']:g}"
        )

    if bid is not None and (bid < 0 or bid > remaining_fab):
        if bid < 0:
            msg = f"Negative FAAB bid (${bid}) is invalid"
            summary = "Proposed FAAB bid is invalid (negative)."
        else:
            msg = f"Bid ${bid} exceeds remaining FAAB budget (${remaining_fab})"
            summary = "Proposed FAAB bid exceeds remaining waiver budget."
        return ReviewFinding(
            check_id="fab_calibration",
            dimension="FAAB Budget & League Bid History",
            severity="BLOCKER",
            summary=summary,
            evidence=[msg] + stats_evidence,
        )

    contested_p75 = contested_summary["p75"] if contested_summary is not None else 0.0
    contested_median = contested_summary["median"] if contested_summary is not None else 0.0
    is_starter_upgrade = lineup_gain is not None and lineup_gain > 0.0

    if bid is None:
        ev = list(stats_evidence)
        if not fab_claims:
            ev.append("Zero recorded league waiver claims to calibrate bid against")
        return ReviewFinding(
            check_id="fab_calibration",
            dimension="FAAB Budget & League Bid History",
            severity="WATCH",
            summary="Bid omitted (--bid); review remaining budget and league bid history.",
            evidence=ev,
        )

    if add_asset is None:
        reason = "Unresolved add player prevents FAAB target valuation check"
        gaps.append(reason)
        return ReviewFinding(
            check_id="fab_calibration",
            dimension="FAAB Budget & League Bid History",
            severity="UNKNOWN",
            summary="FAAB target demand unjudged for unresolved player.",
            evidence=[reason] + stats_evidence,
        )

    risk_reasons: List[str] = []
    if contested_p75 > 0 and bid > 2.0 * contested_p75:
        risk_reasons.append(f"Bid ${bid} exceeds 2x contested 75th percentile (${contested_p75:g})")
    if (
        remaining_fab > 0
        and bid > 0.40 * remaining_fab
        and add_asset.value < 1500
        and not is_starter_upgrade
    ):
        pct = bid / remaining_fab * 100.0
        risk_reasons.append(
            f"Bid ${bid} spends {pct:.0f}% of remaining FAAB (>40%) on <1,500 FC non-starter "
            f"({add_asset.value:,} FC)"
        )
    is_trending = trending_ids is not None and add_asset.id in trending_ids
    if bid == 0 and contested_median > 0 and (add_asset.value >= 1500 or is_trending):
        why = f"{add_asset.value:,} FC value" if add_asset.value >= 1500 else "trending add"
        risk_reasons.append(
            f"$0 bid risks losing high-demand target ({why}) when contested median is ${contested_median:g}"
        )

    if risk_reasons:
        return ReviewFinding(
            check_id="fab_calibration",
            dimension="FAAB Budget & League Bid History",
            severity="RISK",
            summary="FAAB bid is heavily miscalibrated relative to budget and league history.",
            evidence=risk_reasons + stats_evidence,
        )

    watch_reasons: List[str] = []
    if not fab_claims:
        watch_reasons.append("League has zero recorded waiver claims to calibrate bid against")
    if contested_p75 > 0 and bid > contested_p75:
        watch_reasons.append(f"Bid ${bid} exceeds league contested 75th percentile (${contested_p75:g})")

    if watch_reasons:
        return ReviewFinding(
            check_id="fab_calibration",
            dimension="FAAB Budget & League Bid History",
            severity="WATCH",
            summary="FAAB bid needs calibration against league bid history.",
            evidence=watch_reasons + stats_evidence,
        )

    return ReviewFinding(
        check_id="fab_calibration",
        dimension="FAAB Budget & League Bid History",
        severity="CLEAR",
        summary=f"Bid ${bid} fits remaining budget (${remaining_fab}) and league claim pricing.",
        evidence=[],
    )


def _check_waiver_news_injury(
    *,
    add_asset: Optional[Asset],
    effective_drop: Optional[Asset],
    drop_invalid: bool,
    players_meta: Optional[Dict[str, Any]],
    news_review: Optional[NewsReview],
    gaps: List[str],
) -> ReviewFinding:
    meta = players_meta or {}
    degraded_msg = _news_degraded_message(news_review, gaps)
    brief_by_id: Dict[str, PlayerNewsBrief] = (
        {b.player_id: b for b in news_review.briefs} if news_review is not None else {}
    )
    risk_evidence: List[str] = []
    watch_evidence: List[str] = []

    if add_asset is not None:
        row = meta.get(add_asset.id)
        meta_row = row if isinstance(row, dict) else {}
        brief = brief_by_id.get(add_asset.id)
        statuses = _asset_statuses(add_asset, meta_row, brief)
        flags: Sequence[NewsFlag] = brief.flags if brief is not None else ()
        bad_statuses = [s for s in statuses if s.lower() in _UNHEALTHY_ACTIVE_STATUSES]
        high_flags = [
            f for f in flags if f.severity == "high" and f.code in _WAIVER_HIGH_FLAG_CODES
        ]
        if bad_statuses:
            risk_evidence.append(f"Add {add_asset.name}: Sleeper status {bad_statuses[0]}")
        for fl in high_flags:
            risk_evidence.append(f"Add {add_asset.name}: {fl.code} ({fl.severity}) - {fl.headline}")
        watch_evidence.extend(_collect_watch_news_evidence("Add", add_asset, statuses, flags))

    if effective_drop is not None:
        row = meta.get(effective_drop.id)
        meta_row = row if isinstance(row, dict) else {}
        brief = brief_by_id.get(effective_drop.id)
        statuses = _asset_statuses(effective_drop, meta_row, brief)
        flags = brief.flags if brief is not None else ()
        for fl in flags:
            if fl.code == "ROLE_CHANGE":
                kws = _flag_keywords(fl)
                if not (kws and kws.issubset(_NEGATIVE_ROLE_KWS)):
                    risk_evidence.append(
                        f"Drop {effective_drop.name}: {fl.code} ({fl.severity}) - {fl.headline}"
                    )
            elif fl.code == "TRANSACTION" and (_flag_keywords(fl) & _POSITIVE_TX_KWS):
                risk_evidence.append(
                    f"Drop {effective_drop.name}: {fl.code} ({fl.severity}) - {fl.headline}"
                )
        watch_evidence.extend(_collect_watch_news_evidence("Drop", effective_drop, statuses, flags))

    if risk_evidence:
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="RISK",
            summary="Waiver move carries high-severity add injury/discipline or drop role-change risk.",
            evidence=risk_evidence,
        )

    if watch_evidence:
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="WATCH",
            summary="Involved player carries Questionable/Doubtful tag or medium news alert.",
            evidence=watch_evidence,
        )

    if add_asset is None or drop_invalid:
        reason = "Unresolved or invalid waiver player prevents full news/injury verification"
        gaps.append(reason)
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="UNKNOWN",
            summary="News/injury status unverified due to unresolved/invalid player.",
            evidence=[reason],
        )

    if degraded_msg is not None:
        return ReviewFinding(
            check_id="news_injury",
            dimension="Injury, Role & News Risk",
            severity="UNKNOWN",
            summary="News feeds degraded or unavailable; injury/role status unverified.",
            evidence=[degraded_msg],
        )

    count = 1 + (1 if effective_drop is not None else 0)
    return ReviewFinding(
        check_id="news_injury",
        dimension="Injury, Role & News Risk",
        severity="CLEAR",
        summary=f"All news feeds healthy; no active injury or role-change flags across {count} player(s).",
        evidence=[],
    )


def review_waiver(
    *,
    add_token: str,
    drop_token: Optional[str],
    bid: Optional[int],
    target_roster: Roster,
    rosters: Sequence[Roster],
    book: ValueBook,
    players_meta: Optional[Dict[str, Any]],
    roster_positions: Sequence[str],
    league_settings: Optional[Dict[str, Any]],
    my_window: Optional[TeamWindow],
    news_review: Optional[NewsReview],
    fab_claims: Sequence[FabClaim] = (),
    trending_ids: Optional[Set[str]] = None,
    projections: Optional[Dict[str, Dict[str, Any]]] = None,
    scoring: Optional[Dict[str, Any]] = None,
    weekly: Optional[WeeklyContext] = None,
    season: str = "",
    week: int = 0,
    subject: Optional[str] = None,
) -> DecisionReview:
    """Run all 6 deterministic red-team checks on a proposed waiver claim."""
    meta = players_meta or {}
    settings = league_settings or {}
    pos_list = list(roster_positions)
    gaps: List[str] = []

    add_asset = _resolve_waiver_player(add_token, book, meta)
    drop_supplied = drop_token is not None
    drop_asset = _resolve_waiver_player(drop_token, book, meta) if drop_supplied else None
    audit, is_sf = _build_roster_audit(target_roster, book, meta, pos_list, settings)

    target_ids = set(target_roster.player_ids)
    drop_owned = drop_asset is not None and drop_asset.id in target_ids
    drop_invalid = drop_supplied and not drop_owned

    net_open = audit.active_open + len(audit.ir_candidates) + len(audit.taxi_candidates)
    effective_drop: Optional[Asset]
    if drop_supplied:
        effective_drop = drop_asset if drop_owned else None
    elif net_open <= 0:
        active_drops = [d for d in audit.drop_candidates if d.is_active]
        if not active_drops:
            active_drops = sorted(audit.starters, key=lambda s: (s.value, s.name))
        effective_drop = (
            _enriched_player_asset(active_drops[0].player_id, book, meta, active_drops[0])
            if active_drops
            else None
        )
    else:
        effective_drop = None

    baseline: Optional[Lineup] = None
    lineup_gain: Optional[float] = None
    if projections is not None and scoring is not None:
        try:
            baseline = optimal_lineup(
                target_roster,
                projections,
                scoring,
                pos_list,
                meta,
                season=season,
                week=week,
                weekly=weekly,
                contingencies=False,
            )
            if add_asset is not None and not drop_invalid:
                drop_pid = effective_drop.id if effective_drop is not None else None
                post_ids = [
                    pid for pid in target_roster.player_ids if drop_pid is None or pid != drop_pid
                ]
                if add_asset.id not in post_ids:
                    post_ids.append(add_asset.id)
                post_starters = [
                    pid for pid in target_roster.starters if drop_pid is None or pid != drop_pid
                ]
                post_taxi = [
                    pid
                    for pid in target_roster.taxi
                    if (drop_pid is None or pid != drop_pid) and pid != add_asset.id
                ]
                post_reserve = [
                    pid
                    for pid in target_roster.reserve
                    if (drop_pid is None or pid != drop_pid) and pid != add_asset.id
                ]
                post_roster = target_roster.model_copy(
                    update={
                        "player_ids": post_ids,
                        "starters": post_starters,
                        "taxi": post_taxi,
                        "reserve": post_reserve,
                    }
                )
                post_lineup = optimal_lineup(
                    post_roster,
                    projections,
                    scoring,
                    pos_list,
                    meta,
                    season=season,
                    week=week,
                    weekly=weekly,
                    contingencies=False,
                )
                lineup_gain = round(post_lineup.total - baseline.total, 2)
        except ValueError as exc:
            gaps.append(f"Weekly lineup simulation unavailable: {exc}")
            baseline = None
            lineup_gain = None

    optimal_starter_ids: Set[str] = (
        {s.player_id for s in baseline.slots if s.player_id}
        if baseline is not None
        else {s.player_id for s in audit.starters}
    )

    findings = [
        _check_waiver_eligibility(
            add_token=add_token,
            add_asset=add_asset,
            drop_token=drop_token,
            drop_asset=drop_asset,
            target_roster=target_roster,
            rosters=rosters,
            audit=audit,
        ),
        _check_waiver_free_slot(
            drop_token=drop_token,
            drop_asset=drop_asset,
            drop_invalid=drop_invalid,
            audit=audit,
            starter_ids=optimal_starter_ids,
            gaps=gaps,
        ),
        _check_waiver_drop_opportunity_cost(
            add_asset=add_asset,
            effective_drop=effective_drop,
            drop_supplied=drop_supplied,
            drop_invalid=drop_invalid,
            target_roster=target_roster,
            book=book,
            meta=meta,
            pos_list=pos_list,
            optimal_starter_ids=optimal_starter_ids,
            lineup_gain=lineup_gain,
            gaps=gaps,
        ),
        _check_waiver_window_fit(
            add_asset=add_asset,
            effective_drop=effective_drop,
            drop_invalid=drop_invalid,
            bid=bid,
            my_window=my_window,
            target_roster=target_roster,
            book=book,
            meta=meta,
            pos_list=pos_list,
            is_sf=is_sf,
            optimal_starter_ids=optimal_starter_ids,
            projections=projections,
            scoring=scoring,
            gaps=gaps,
        ),
        _check_waiver_fab_calibration(
            bid=bid,
            add_asset=add_asset,
            target_roster=target_roster,
            settings=settings,
            meta=meta,
            fab_claims=fab_claims,
            trending_ids=trending_ids,
            lineup_gain=lineup_gain,
            gaps=gaps,
        ),
        _check_waiver_news_injury(
            add_asset=add_asset,
            effective_drop=effective_drop,
            drop_invalid=drop_invalid,
            players_meta=meta,
            news_review=news_review,
            gaps=gaps,
        ),
    ]
    deduped_gaps = list(dict.fromkeys(g for g in gaps if g))
    return DecisionReview(
        action="waiver",
        subject=_waiver_subject(add_token, drop_token, bid, add_asset, drop_asset, subject),
        posture=compute_posture(findings),
        findings=findings,
        data_gaps=deduped_gaps,
    )


def _lineup_subject(
    target_roster: Roster,
    optimal: Optional[Lineup],
    subject: Optional[str],
) -> str:
    if subject and subject.strip():
        return subject.strip()
    team = target_roster.team_name or f"Roster {target_roster.roster_id}"
    if optimal is not None and optimal.week > 0:
        return f"{team} Wk {optimal.week}"
    return team


def _lineup_player_name(
    pid: str,
    eff_info: Dict[str, Dict[str, Any]],
    slot_by_pid: Dict[str, LineupSlot],
    meta: Dict[str, Any],
) -> str:
    slot_obj = slot_by_pid.get(pid)
    if slot_obj is not None and slot_obj.name and slot_obj.name != "(empty)":
        return slot_obj.name
    info_name = eff_info.get(pid, {}).get("name")
    if isinstance(info_name, str) and info_name.strip():
        return info_name.strip()
    return player_name(pid, meta)


def _lineup_player_pos(
    pid: str,
    eff_info: Dict[str, Dict[str, Any]],
    slot_by_pid: Dict[str, LineupSlot],
    meta: Dict[str, Any],
) -> Optional[str]:
    slot_obj = slot_by_pid.get(pid)
    if slot_obj is not None and slot_obj.position:
        return slot_obj.position
    info_pos = eff_info.get(pid, {}).get("position")
    if isinstance(info_pos, str) and info_pos.strip():
        return info_pos.strip()
    raw_row = meta.get(pid)
    return raw_row.get("position") if isinstance(raw_row, dict) else None


def _effective_availability(
    slot_obj: Optional[LineupSlot],
    fact: Optional[WeeklyPlayer],
) -> str:
    if fact is not None:
        if fact.game_status == "bye":
            return "bye"
        if fact.injury_status:
            return fact.injury_status
        if fact.source or fact.game_status != "unknown":
            return "no injury designation"
        return "unverified"
    if slot_obj is not None and slot_obj.availability:
        return slot_obj.availability.strip()
    return "unverified"


def _unavailable_lineup_reason(
    pid: str,
    slot_obj: Optional[LineupSlot],
    weekly: Optional[WeeklyContext],
    roster: Roster,
) -> Optional[str]:
    if pid in set(roster.reserve):
        return "on IR/reserve"
    if pid in set(roster.taxi):
        return "on taxi squad"
    fact = weekly.players.get(pid) if weekly is not None else None
    if fact is not None and fact.game_status == "bye":
        return "on bye"
    if fact is not None and unavailable(fact):
        return f"status {fact.injury_status}"
    avail = _effective_availability(slot_obj, fact)
    if avail.strip().lower() in _LINEUP_UNAVAILABLE_STATUSES:
        return f"status {avail}"
    return None


def _norm_ko(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _slot_kickoff(slot: LineupSlot, weekly: Optional[WeeklyContext]) -> Optional[datetime]:
    if slot.kickoff is not None:
        return slot.kickoff
    if weekly is not None and slot.player_id and slot.player_id in weekly.players:
        return weekly.players[slot.player_id].kickoff
    return None


def _eligible_bench_slots(
    starter_slot: LineupSlot,
    optimal: Lineup,
    target_roster: Roster,
    weekly: Optional[WeeklyContext],
    *,
    require_fully_healthy: bool = False,
) -> List[LineupSlot]:
    eligible_positions = SLOT_ELIGIBILITY.get(starter_slot.slot, set())
    excluded_pool = set(target_roster.taxi) | set(target_roster.reserve)
    candidates: List[LineupSlot] = []
    for b in optimal.bench:
        if not b.player_id or b.player_id in excluded_pool:
            continue
        if b.position not in eligible_positions:
            continue
        if b.locked:
            continue
        fact = weekly.players.get(b.player_id) if weekly is not None else None
        if weekly is not None and fact is not None and game_locked(fact, weekly):
            continue
        if _unavailable_lineup_reason(b.player_id, b, weekly, target_roster) is not None:
            continue
        if require_fully_healthy:
            avail_low = _effective_availability(b, fact).strip().lower()
            if avail_low in _WATCH_INJURY_STATUSES:
                continue
        candidates.append(b)
    candidates.sort(key=lambda b: (-b.points, b.name, b.player_id or ""))
    return candidates


def _is_negative_start_flag(fl: NewsFlag) -> bool:
    if fl.code in ("INJURY", "DISCIPLINE"):
        return True
    if fl.code == "ROLE_CHANGE":
        kws = _flag_keywords(fl)
        if kws:
            if kws & _NEGATIVE_ROLE_KWS:
                return True
            if kws.issubset(_POSITIVE_ROLE_KWS | {"workhorse", "snap share", "depth chart", "elevated", "lead back"}):
                return False
            return True
        low = f"{fl.headline} {fl.reason}".lower()
        return not any(p in low for p in _POSITIVE_ROLE_KWS)
    if fl.code == "TRANSACTION":
        return bool(_flag_keywords(fl) & {"released", "waived", "cut"})
    return False


def _optimal_unavailable_reason(
    weekly: Optional[WeeklyContext],
    effective_unsupported: Sequence[str],
) -> str:
    if weekly is not None and weekly.blocked_reason:
        return f"Optimal lineup unavailable ({weekly.blocked_reason})"
    if effective_unsupported:
        return f"Optimal lineup unavailable (unsupported slot(s): {', '.join(effective_unsupported)})"
    return "Optimal lineup unavailable"


def _check_lineup_starter_legality(
    *,
    target_roster: Roster,
    eff_info: Dict[str, Dict[str, Any]],
    slot_by_pid: Dict[str, LineupSlot],
    supported_pairs: Sequence[Tuple[str, Optional[str]]],
    meta: Dict[str, Any],
    weekly: Optional[WeeklyContext],
    gaps: List[str],
) -> ReviewFinding:
    blocker_evidence: List[str] = []
    unverified_names: List[str] = []
    empty_without_replacement: List[str] = []

    if weekly is not None and weekly.blocked_reason:
        blocker_evidence.append(f"Weekly lineup blocked: {weekly.blocked_reason}")

    current_starter_pids = list(
        dict.fromkeys(pid for pid in target_roster.starters if pid and pid != "0")
    )
    for pid in current_starter_pids:
        name = _lineup_player_name(pid, eff_info, slot_by_pid, meta)
        slot_obj = slot_by_pid.get(pid)
        bad_reason = _unavailable_lineup_reason(pid, slot_obj, weekly, target_roster)
        if bad_reason is not None:
            blocker_evidence.append(f"Current starter {name}: {bad_reason}")
            continue
        if weekly is not None:
            fact = weekly.players.get(pid)
            avail = _effective_availability(slot_obj, fact)
            if avail.strip().lower() == "unverified":
                unverified_names.append(name)

    excluded_pool = set(target_roster.taxi) | set(target_roster.reserve)
    starter_set = set(current_starter_pids)
    bench_pids = [
        pid for pid in target_roster.player_ids if pid not in excluded_pool and pid not in starter_set
    ]
    for idx, (slot_name, cur_pid) in enumerate(supported_pairs):
        if cur_pid is not None:
            continue
        elig_pos = SLOT_ELIGIBILITY.get(slot_name, set())
        healthy_bench_names: List[str] = []
        for b_pid in bench_pids:
            b_pos = _lineup_player_pos(b_pid, eff_info, slot_by_pid, meta)
            if b_pos not in elig_pos:
                continue
            b_slot = slot_by_pid.get(b_pid)
            b_fact = weekly.players.get(b_pid) if weekly is not None else None
            if weekly is not None and b_fact is not None and game_locked(b_fact, weekly):
                continue
            if _unavailable_lineup_reason(b_pid, b_slot, weekly, target_roster) is not None:
                continue
            healthy_bench_names.append(_lineup_player_name(b_pid, eff_info, slot_by_pid, meta))
        if healthy_bench_names:
            blocker_evidence.append(
                f"Empty {slot_name} slot #{idx + 1} with healthy eligible bench player(s): "
                f"{', '.join(healthy_bench_names)}"
            )
        else:
            empty_without_replacement.append(f"{slot_name} slot #{idx + 1}")

    proj_only_msg: Optional[str] = None
    if weekly is None:
        proj_only_msg = "Projection-only week (weekly context omitted); live injuries, byes, and game locks unverified"
        gaps.append(proj_only_msg)

    unverified_msg: Optional[str] = None
    if unverified_names:
        unverified_msg = f"Unverified starter availability: {', '.join(unverified_names)}"
        gaps.append(unverified_msg)

    if blocker_evidence:
        return ReviewFinding(
            check_id="starter_legality",
            dimension="Inactive, Bye, Empty, or Unverified Starters",
            severity="BLOCKER",
            summary="Starting lineup contains blocked, inactive, bye, or avoidable empty slots.",
            evidence=blocker_evidence,
        )

    if proj_only_msg is not None or unverified_msg is not None:
        ev = [msg for msg in (proj_only_msg, unverified_msg) if msg is not None]
        return ReviewFinding(
            check_id="starter_legality",
            dimension="Inactive, Bye, Empty, or Unverified Starters",
            severity="UNKNOWN",
            summary="Starter legality cannot be fully verified without fresh weekly availability.",
            evidence=ev,
        )

    if empty_without_replacement:
        return ReviewFinding(
            check_id="starter_legality",
            dimension="Inactive, Bye, Empty, or Unverified Starters",
            severity="WATCH",
            summary="Empty supported starting slot(s) remain with no healthy eligible bench replacement.",
            evidence=[f"Empty slot(s): {', '.join(empty_without_replacement)}"],
        )

    return ReviewFinding(
        check_id="starter_legality",
        dimension="Inactive, Bye, Empty, or Unverified Starters",
        severity="CLEAR",
        summary=f"All {len(current_starter_pids)} current starters are verified active with no avoidable empty slots.",
        evidence=[],
    )


def _check_lineup_points_left_on_bench(
    *,
    optimal: Optional[Lineup],
    eff_info: Dict[str, Dict[str, Any]],
    slot_by_pid: Dict[str, LineupSlot],
    supported_pairs: Sequence[Tuple[str, Optional[str]]],
    unsupported_set: Set[str],
    meta: Dict[str, Any],
    weekly: Optional[WeeklyContext],
    effective_unsupported: Sequence[str],
    gaps: List[str],
) -> ReviewFinding:
    if optimal is None:
        reason = _optimal_unavailable_reason(weekly, effective_unsupported)
        gaps.append(reason)
        return ReviewFinding(
            check_id="points_left_on_bench",
            dimension="Current vs. Optimal Delta",
            severity="UNKNOWN",
            summary="Points left on bench unjudged because optimal lineup is unavailable.",
            evidence=[reason],
        )

    opt_supported = [s for s in optimal.slots if s.slot not in unsupported_set]
    opt_total = round(sum(s.points for s in opt_supported), 2)
    current_pids = [pid for _, pid in supported_pairs if pid]
    current_total = round(sum(eff_info.get(pid, {}).get("points", 0.0) for pid in current_pids), 2)
    gain = round(opt_total - current_total, 2)

    current_id_set = set(current_pids)
    optimal_id_set = {s.player_id for s in opt_supported if s.player_id}
    sit = [pid for pid in current_pids if pid not in optimal_id_set]
    start = [s for s in opt_supported if s.player_id and s.player_id not in current_id_set]

    slot_changes: List[str] = []
    if current_id_set == optimal_id_set and len(current_pids) == len(optimal_id_set):
        cur_slot_map = {pid: slot_name for slot_name, pid in supported_pairs if pid}
        opt_slot_map = {s.player_id: s.slot for s in opt_supported if s.player_id}
        for pid in current_pids:
            cur_slot = cur_slot_map.get(pid)
            opt_slot = opt_slot_map.get(pid)
            if cur_slot != opt_slot:
                name = _lineup_player_name(pid, eff_info, slot_by_pid, meta)
                slot_changes.append(f"Move {name}: {cur_slot} -> {opt_slot}")

    evidence: List[str] = []
    if start or sit or gain >= 0.1:
        evidence.append(f"Projected supported total: {current_total:g} -> {opt_total:g} ({gain:+.2f} pts)")
        for s in start:
            evidence.append(f"START {s.name} ({s.points:g} pts) in {s.slot}")
        for pid in sit:
            name = _lineup_player_name(pid, eff_info, slot_by_pid, meta)
            pts = eff_info.get(pid, {}).get("points", 0.0)
            evidence.append(f"SIT {name} ({pts:g} pts)")
    evidence.extend(slot_changes)

    if gain >= 3.0:
        return ReviewFinding(
            check_id="points_left_on_bench",
            dimension="Current vs. Optimal Delta",
            severity="RISK",
            summary=f"Current lineup leaves {gain:.2f} points on the bench (>= 3.0 pts).",
            evidence=evidence,
        )

    if gain >= 0.1 or slot_changes:
        summary = (
            f"Current lineup leaves {gain:.2f} points on the bench (0.1-2.99 pts)."
            if gain >= 0.1
            else "Starters match optimal, but slot assignment wastes flex flexibility."
        )
        return ReviewFinding(
            check_id="points_left_on_bench",
            dimension="Current vs. Optimal Delta",
            severity="WATCH",
            summary=summary,
            evidence=evidence,
        )

    summary = (
        f"No positive points left on bench (current {current_total:g} vs optimal {opt_total:g} pts)."
        if current_total - opt_total >= 0.1
        else f"Current lineup matches optimal projected value ({current_total:g} vs {opt_total:g} pts)."
    )
    return ReviewFinding(
        check_id="points_left_on_bench",
        dimension="Current vs. Optimal Delta",
        severity="CLEAR",
        summary=summary,
        evidence=[],
    )


def _check_lineup_tossup_margins(
    *,
    optimal: Optional[Lineup],
    target_roster: Roster,
    weekly: Optional[WeeklyContext],
    news_review: Optional[NewsReview],
    effective_unsupported: Sequence[str],
    gaps: List[str],
) -> ReviewFinding:
    if optimal is None:
        reason = _optimal_unavailable_reason(weekly, effective_unsupported)
        gaps.append(reason)
        return ReviewFinding(
            check_id="tossup_margins",
            dimension="Razor-Thin Start/Sit Calls",
            severity="UNKNOWN",
            summary="Start/sit tossup margins unjudged because optimal lineup is unavailable.",
            evidence=[reason],
        )

    brief_by_id: Dict[str, PlayerNewsBrief] = (
        {b.player_id: b for b in news_review.briefs} if news_review is not None else {}
    )
    risk_evidence: List[str] = []
    watch_evidence: List[str] = []

    for s in optimal.slots:
        if not s.player_id or s.locked:
            continue
        eligible_bench = _eligible_bench_slots(
            s, optimal, target_roster, weekly, require_fully_healthy=False
        )
        if not eligible_bench:
            continue
        best_alt = eligible_bench[0]
        margin = round(s.points - best_alt.points, 2)
        if not (0.0 <= margin <= 2.0):
            continue

        fact = weekly.players.get(s.player_id) if weekly is not None else None
        avail = _effective_availability(s, fact)
        is_cond = avail.strip().lower() in _WATCH_INJURY_STATUSES
        brief = brief_by_id.get(s.player_id)
        neg_flags = [fl for fl in (brief.flags if brief is not None else ()) if _is_negative_start_flag(fl)]

        healthy_bench = _eligible_bench_slots(
            s, optimal, target_roster, weekly, require_fully_healthy=True
        )
        healthy_alt = next(
            (b for b in healthy_bench if 0.0 <= round(s.points - b.points, 2) <= 2.0),
            None,
        )
        if (is_cond or neg_flags) and healthy_alt is not None:
            alt_margin = round(s.points - healthy_alt.points, 2)
            reasons: List[str] = []
            if is_cond:
                reasons.append(avail)
            for fl in neg_flags:
                reasons.append(f"{fl.code}: {fl.headline}")
            risk_evidence.append(
                f"{s.name} ({s.slot}, {s.points:g} pts; {', '.join(reasons)}) leads healthy "
                f"{healthy_alt.name} ({healthy_alt.points:g} pts) by only {alt_margin:.2f} pts"
            )
        else:
            watch_evidence.append(
                f"{s.name} ({s.slot}, {s.points:g} pts) vs {best_alt.name} ({best_alt.points:g} pts): "
                f"+{margin:.2f} pt margin"
            )

    if risk_evidence:
        return ReviewFinding(
            check_id="tossup_margins",
            dimension="Razor-Thin Start/Sit Calls",
            severity="RISK",
            summary="Thin <= 2.0 pt starter margin involves Questionable/Doubtful tag or negative news over healthy bench.",
            evidence=risk_evidence + watch_evidence,
        )

    if watch_evidence:
        return ReviewFinding(
            check_id="tossup_margins",
            dimension="Razor-Thin Start/Sit Calls",
            severity="WATCH",
            summary="Optimal lineup includes razor-thin (<= 2.0 pt) start/sit calls.",
            evidence=watch_evidence,
        )

    return ReviewFinding(
        check_id="tossup_margins",
        dimension="Razor-Thin Start/Sit Calls",
        severity="CLEAR",
        summary="Every optimal starter clears its best healthy eligible bench alternative by > 2.0 pts.",
        evidence=[],
    )


def _check_lineup_kickoff_flex_trap(
    *,
    optimal: Optional[Lineup],
    target_roster: Roster,
    weekly: Optional[WeeklyContext],
    effective_unsupported: Sequence[str],
    gaps: List[str],
) -> ReviewFinding:
    if weekly is None:
        reason = "Weekly context unavailable (projection-only week); kickoff timestamps unverified"
        gaps.append(reason)
        return ReviewFinding(
            check_id="kickoff_flex_trap",
            dimension="Flex-Lock Waste & Late-Kickoff Injury Traps",
            severity="UNKNOWN",
            summary="Kickoff timing and flex flexibility unjudged in projection-only mode.",
            evidence=[reason],
        )

    if optimal is None:
        reason = _optimal_unavailable_reason(weekly, effective_unsupported)
        gaps.append(reason)
        return ReviewFinding(
            check_id="kickoff_flex_trap",
            dimension="Flex-Lock Waste & Late-Kickoff Injury Traps",
            severity="UNKNOWN",
            summary="Kickoff timing and flex flexibility unjudged because optimal lineup is unavailable.",
            evidence=[reason],
        )

    risk_evidence: List[str] = []
    watch_evidence: List[str] = []
    missing_kickoffs: List[str] = []

    for s in optimal.slots:
        if not s.player_id or s.locked:
            continue
        s_ko = _slot_kickoff(s, weekly)
        if s_ko is None:
            missing_kickoffs.append(f"{s.name} ({s.slot}): missing kickoff timestamp")

        fact = weekly.players.get(s.player_id)
        avail_low = _effective_availability(s, fact).strip().lower()
        if avail_low not in _WATCH_INJURY_STATUSES:
            continue
        if s_ko is None:
            continue

        healthy_backups = _eligible_bench_slots(
            s, optimal, target_roster, weekly, require_fully_healthy=True
        )
        if not healthy_backups:
            risk_evidence.append(
                f"{s.name} ({s.slot}, {avail_low}, kickoff {s_ko.isoformat()}): "
                "zero healthy eligible bench pivots available"
            )
            continue

        backup_kos = [(b, _slot_kickoff(b, weekly)) for b in healthy_backups]
        later_or_same = [
            (b, ko) for b, ko in backup_kos if ko is not None and _norm_ko(ko) >= _norm_ko(s_ko)
        ]
        missing_b = [b for b, ko in backup_kos if ko is None]
        if later_or_same:
            best_b, best_ko = later_or_same[0]
            watch_evidence.append(
                f"{s.name} ({s.slot}, {avail_low}) has healthy same/later pivot {best_b.name} "
                f"({best_b.points:g} pts, kickoff {best_ko.isoformat()}) — monitor inactives"
            )
        elif missing_b:
            missing_kickoffs.append(
                f"Bench alternative(s) for {s.name} missing kickoff timestamp: "
                f"{', '.join(b.name for b in missing_b)}"
            )
        else:
            latest_b, latest_ko = max(
                ((b, ko) for b, ko in backup_kos if ko is not None),
                key=lambda item: _norm_ko(item[1]),
            )
            risk_evidence.append(
                f"{s.name} ({s.slot}, {avail_low}, kickoff {s_ko.isoformat()}) kicks off strictly later "
                f"than all {len(healthy_backups)} healthy eligible bench backup(s) "
                f"(latest: {latest_b.name} at {latest_ko.isoformat()})"
            )

    for s_flex in optimal.slots:
        if not s_flex.player_id or s_flex.locked or s_flex.slot not in ("FLEX", "SUPER_FLEX"):
            continue
        flex_ko = _slot_kickoff(s_flex, weekly)
        if flex_ko is None:
            continue
        flex_elig = SLOT_ELIGIBILITY.get(s_flex.slot, set())
        for s_ded in optimal.slots:
            if not s_ded.player_id or s_ded.locked or s_ded is s_flex:
                continue
            ded_elig = SLOT_ELIGIBILITY.get(s_ded.slot, set())
            if not (ded_elig < flex_elig):
                continue
            if s_flex.position not in ded_elig or s_ded.position not in flex_elig:
                continue
            ded_ko = _slot_kickoff(s_ded, weekly)
            if ded_ko is None:
                continue
            if _norm_ko(ded_ko) > _norm_ko(flex_ko):
                watch_evidence.append(
                    f"Wasted {s_flex.slot} lock: early {s_flex.name} ({flex_ko.isoformat()}) occupies "
                    f"{s_flex.slot} while later {s_ded.name} ({ded_ko.isoformat()}) sits in {s_ded.slot}"
                )

    dedup_missing = list(dict.fromkeys(missing_kickoffs))
    if risk_evidence:
        gaps.extend(dedup_missing)
        return ReviewFinding(
            check_id="kickoff_flex_trap",
            dimension="Flex-Lock Waste & Late-Kickoff Injury Traps",
            severity="RISK",
            summary="Late-kickoff Questionable/Doubtful starter lacks a same/later healthy bench pivot.",
            evidence=risk_evidence + watch_evidence,
        )

    if watch_evidence:
        gaps.extend(dedup_missing)
        return ReviewFinding(
            check_id="kickoff_flex_trap",
            dimension="Flex-Lock Waste & Late-Kickoff Injury Traps",
            severity="WATCH",
            summary="Flex kickoff ordering or conditional starter timing requires pre-kickoff monitoring.",
            evidence=watch_evidence,
        )

    if dedup_missing:
        gaps.extend(dedup_missing)
        return ReviewFinding(
            check_id="kickoff_flex_trap",
            dimension="Flex-Lock Waste & Late-Kickoff Injury Traps",
            severity="UNKNOWN",
            summary="Kickoff timestamps missing for starter(s) or relevant bench alternatives.",
            evidence=dedup_missing,
        )

    return ReviewFinding(
        check_id="kickoff_flex_trap",
        dimension="Flex-Lock Waste & Late-Kickoff Injury Traps",
        severity="CLEAR",
        summary="No wasted flex locks and no unhedged late-kickoff injury traps.",
        evidence=[],
    )


def _check_lineup_waiver_upgrade(
    *,
    weekly: Optional[WeeklyContext],
    optimal: Optional[Lineup],
    weekly_waivers_result: Optional[WeeklyWaivers],
    effective_unsupported: Sequence[str],
    gaps: List[str],
) -> ReviewFinding:
    if weekly is None:
        reason = "Weekly context unavailable (projection-only week); weekly waiver scan skipped"
        gaps.append(reason)
        return ReviewFinding(
            check_id="waiver_upgrade_check",
            dimension="Immediate Free-Agent Upgrade",
            severity="UNKNOWN",
            summary="Immediate free-agent upgrades unjudged in projection-only mode.",
            evidence=[reason],
        )

    if optimal is None or weekly_waivers_result is None:
        reason = (
            _optimal_unavailable_reason(weekly, effective_unsupported)
            if optimal is None
            else "Weekly waiver scan unavailable (weekly_waivers_result omitted)"
        )
        gaps.append(reason)
        return ReviewFinding(
            check_id="waiver_upgrade_check",
            dimension="Immediate Free-Agent Upgrade",
            severity="UNKNOWN",
            summary="Immediate free-agent upgrades unjudged because optimal or waiver scan is unavailable.",
            evidence=[reason],
        )

    upgrades = sorted(
        (t for t in weekly_waivers_result.targets if t.lineup_gain >= 3.0),
        key=lambda t: (-t.lineup_gain, -t.projected_points, t.name, t.player_id),
    )
    if not upgrades:
        return ReviewFinding(
            check_id="waiver_upgrade_check",
            dimension="Immediate Free-Agent Upgrade",
            severity="CLEAR",
            summary="No unrostered free agent upgrades the optimal lineup by >= 3.0 pts.",
            evidence=[],
        )

    evidence = [
        f"{t.name} ({t.position}): +{t.lineup_gain:.2f} lineup pts (proj {t.projected_points:g} pts"
        + (f", displaces {', '.join(t.displaced)}" if t.displaced else "")
        + ")"
        for t in upgrades[:3]
    ]
    top = upgrades[0]
    if top.lineup_gain >= 5.0:
        return ReviewFinding(
            check_id="waiver_upgrade_check",
            dimension="Immediate Free-Agent Upgrade",
            severity="RISK",
            summary=f"Unrostered {top.name} projects +{top.lineup_gain:.2f} pts (>= 5.0) over optimal lineup.",
            evidence=evidence,
        )

    return ReviewFinding(
        check_id="waiver_upgrade_check",
        dimension="Immediate Free-Agent Upgrade",
        severity="WATCH",
        summary=f"Unrostered {top.name} projects +{top.lineup_gain:.2f} pts (3.0-4.99) over optimal lineup.",
        evidence=evidence,
    )


def _check_lineup_news_and_window_context(
    *,
    optimal: Optional[Lineup],
    target_roster: Roster,
    eff_info: Dict[str, Dict[str, Any]],
    slot_by_pid: Dict[str, LineupSlot],
    meta: Dict[str, Any],
    news_review: Optional[NewsReview],
    my_window: Optional[TeamWindow],
    effective_unsupported: Sequence[str],
    gaps: List[str],
) -> ReviewFinding:
    starter_pids = (
        [s.player_id for s in optimal.slots if s.player_id]
        if optimal is not None
        else [pid for pid in target_roster.starters if pid and pid != "0"]
    )
    degraded_msg = _news_degraded_message(news_review, gaps)
    brief_by_id: Dict[str, PlayerNewsBrief] = (
        {b.player_id: b for b in news_review.briefs} if news_review is not None else {}
    )

    risk_evidence: List[str] = []
    watch_evidence: List[str] = []

    for pid in starter_pids:
        name = _lineup_player_name(pid, eff_info, slot_by_pid, meta)
        brief = brief_by_id.get(pid)
        flags: Sequence[NewsFlag] = brief.flags if brief is not None else ()
        for fl in flags:
            if fl.severity == "high" and fl.code in _HIGH_RISK_FLAG_CODES:
                if fl.code == "ROLE_CHANGE" and not _is_negative_start_flag(fl):
                    continue
                risk_evidence.append(f"Starter {name}: {fl.code} ({fl.severity}) - {fl.headline}")
            elif fl.severity == "medium":
                watch_evidence.append(f"Starter {name}: {fl.code} ({fl.severity}) - {fl.headline}")

    if effective_unsupported:
        watch_evidence.append(
            f"Unsupported starting slot(s) excluded from optimization: {', '.join(effective_unsupported)}"
        )

    window_note: Optional[str] = None
    if my_window is not None:
        if my_window.diagnosed == "CONTEND":
            window_note = "Window context (CONTEND): weekly ceiling/floor loss directly impacts contender push"
        elif my_window.diagnosed == "REBUILD":
            window_note = "Window context (REBUILD): Max PF / draft-order implications if optimizing points"
        else:
            window_note = f"Window context ({my_window.diagnosed}): align start/sit risk with pivot plan"

    if risk_evidence:
        if window_note:
            risk_evidence.append(window_note)
        return ReviewFinding(
            check_id="news_and_window_context",
            dimension="Breaking News, Unsupported Slots & Feed Health",
            severity="RISK",
            summary="Optimal starter carries a high-severity injury, discipline, or negative role-change alert.",
            evidence=risk_evidence + watch_evidence,
        )

    if watch_evidence:
        if window_note:
            watch_evidence.append(window_note)
        summary = (
            "League includes unsupported starting slots and/or medium starter news alert(s)."
            if effective_unsupported
            else "Optimal starter carries a medium-severity news alert."
        )
        return ReviewFinding(
            check_id="news_and_window_context",
            dimension="Breaking News, Unsupported Slots & Feed Health",
            severity="WATCH",
            summary=summary,
            evidence=watch_evidence,
        )

    if degraded_msg is not None:
        return ReviewFinding(
            check_id="news_and_window_context",
            dimension="Breaking News, Unsupported Slots & Feed Health",
            severity="UNKNOWN",
            summary="News feeds degraded or unavailable; starter breaking news unverified.",
            evidence=[degraded_msg],
        )

    win_suffix = f" ({my_window.diagnosed})" if my_window is not None else ""
    return ReviewFinding(
        check_id="news_and_window_context",
        dimension="Breaking News, Unsupported Slots & Feed Health",
        severity="CLEAR",
        summary=f"News feeds healthy, no starter alerts across {len(starter_pids)} starter(s), and all slots supported{win_suffix}.",
        evidence=[],
    )


def review_lineup(
    *,
    target_roster: Roster,
    optimal: Optional[Lineup],
    current_info: Dict[str, Dict[str, Any]],
    roster_positions: Sequence[str],
    players_meta: Optional[Dict[str, Any]],
    news_review: Optional[NewsReview],
    weekly: Optional[WeeklyContext] = None,
    weekly_waivers_result: Optional[WeeklyWaivers] = None,
    my_window: Optional[TeamWindow] = None,
    unsupported_slots: Sequence[str] = (),
    subject: Optional[str] = None,
) -> DecisionReview:
    """Run all 6 deterministic red-team checks on a weekly starting lineup."""
    meta = players_meta or {}
    pos_list = list(roster_positions)
    effective_unsupported = list(
        dict.fromkeys(
            list(unsupported_slots)
            + (list(optimal.unsupported_slots) if optimal is not None else [])
            + [s for s in pos_list if s not in SLOT_ELIGIBILITY and s not in BENCH_SLOTS]
        )
    )
    unsupported_set = set(effective_unsupported)

    eff_info: Dict[str, Dict[str, Any]] = {
        pid: dict(row) for pid, row in current_info.items()
    }
    slot_by_pid: Dict[str, LineupSlot] = {}
    if optimal is not None:
        for slot_obj in optimal.slots + optimal.bench:
            if not slot_obj.player_id:
                continue
            slot_by_pid[slot_obj.player_id] = slot_obj
            entry = eff_info.setdefault(
                slot_obj.player_id,
                {
                    "name": slot_obj.name,
                    "position": slot_obj.position,
                    "points": slot_obj.points,
                },
            )
            entry["points"] = slot_obj.points
            if not entry.get("name") and slot_obj.name and slot_obj.name != "(empty)":
                entry["name"] = slot_obj.name
            if not entry.get("position") and slot_obj.position:
                entry["position"] = slot_obj.position

    all_starting = [s for s in pos_list if s not in BENCH_SLOTS]
    supported_pairs: List[Tuple[str, Optional[str]]] = []
    for idx, slot_name in enumerate(all_starting):
        if slot_name not in unsupported_set and slot_name in SLOT_ELIGIBILITY:
            raw_pid = target_roster.starters[idx] if idx < len(target_roster.starters) else None
            pid = raw_pid if raw_pid and raw_pid != "0" else None
            supported_pairs.append((slot_name, pid))

    gaps: List[str] = []
    findings = [
        _check_lineup_starter_legality(
            target_roster=target_roster,
            eff_info=eff_info,
            slot_by_pid=slot_by_pid,
            supported_pairs=supported_pairs,
            meta=meta,
            weekly=weekly,
            gaps=gaps,
        ),
        _check_lineup_points_left_on_bench(
            optimal=optimal,
            eff_info=eff_info,
            slot_by_pid=slot_by_pid,
            supported_pairs=supported_pairs,
            unsupported_set=unsupported_set,
            meta=meta,
            weekly=weekly,
            effective_unsupported=effective_unsupported,
            gaps=gaps,
        ),
        _check_lineup_tossup_margins(
            optimal=optimal,
            target_roster=target_roster,
            weekly=weekly,
            news_review=news_review,
            effective_unsupported=effective_unsupported,
            gaps=gaps,
        ),
        _check_lineup_kickoff_flex_trap(
            optimal=optimal,
            target_roster=target_roster,
            weekly=weekly,
            effective_unsupported=effective_unsupported,
            gaps=gaps,
        ),
        _check_lineup_waiver_upgrade(
            weekly=weekly,
            optimal=optimal,
            weekly_waivers_result=weekly_waivers_result,
            effective_unsupported=effective_unsupported,
            gaps=gaps,
        ),
        _check_lineup_news_and_window_context(
            optimal=optimal,
            target_roster=target_roster,
            eff_info=eff_info,
            slot_by_pid=slot_by_pid,
            meta=meta,
            news_review=news_review,
            my_window=my_window,
            effective_unsupported=effective_unsupported,
            gaps=gaps,
        ),
    ]
    deduped_gaps = list(dict.fromkeys(g for g in gaps if g))
    return DecisionReview(
        action="lineup",
        subject=_lineup_subject(target_roster, optimal, subject),
        posture=compute_posture(findings),
        findings=findings,
        data_gaps=deduped_gaps,
    )


