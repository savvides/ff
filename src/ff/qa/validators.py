"""Domain-specific invariant validators for ff commands."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ff.contracts import (
    ArbitrageMover,
    Asset,
    DecisionFilter,
    DraftFit,
    DraftPickInfo,
    Lineup,
    MockDraftResult,
    NewsImpact,
    NewsReview,
    Prospect,
    Roster,
    RosterAudit,
    RosterSlot,
    RosterValuation,
    StandingProjection,
    TeamPicks,
    TeamWindow,
    TradeEvaluation,
    WaiverTarget,
)
from ff.core.config import Config
from ff.analysis.trade import apply_site_adjustments
from ff.analysis.waivers import waiver_positions
from ff.analysis.lineup import SLOT_ELIGIBILITY, game_locked, unavailable
from ff.contracts.models import PlayerComparison, WeeklyContext, WeeklyPlayer, WeeklyWaivers
from ff.services.llm.tools import ALLOWED_TOOLS
from ff.qa.models import QACheck


def _impact_multiplier_in_bounds(impact: NewsImpact) -> bool:
    """Validate NewsImpact multiplier: 0.0 when blocked, else within [0.80, 1.10]."""
    if impact.block_weekly:
        return abs(impact.multiplier) <= 1e-9
    return 0.80 <= impact.multiplier <= 1.10


def _adjusted_points_consistent(
    raw_points: float,
    adjusted_points: Optional[float],
    impact: Optional[NewsImpact],
) -> bool:
    """Verify optional adjusted_points matches round(raw_points * multiplier, 2) within 0.01."""
    if adjusted_points is None:
        return True
    multiplier = impact.multiplier if impact is not None else 1.0
    expected = round(raw_points * multiplier, 2)
    return abs(adjusted_points - expected) <= 0.01 + 1e-9


def validate_setup(config: Config) -> List[QACheck]:
    """Validate league configuration invariants."""
    checks: List[QACheck] = []

    has_league = bool(config.league_id and config.league_id.strip())
    checks.append(QACheck(
        name="Setup League ID Valid",
        passed=has_league,
        message="" if has_league else "League ID is empty or invalid",
    ))

    season_str = str(config.season).strip() if config.season is not None else ""
    has_season = bool(season_str.isdigit() and len(season_str) == 4)
    checks.append(QACheck(
        name="Setup Season Valid",
        passed=has_season,
        message="" if has_season else f"Season '{config.season}' is not a valid 4-digit year",
    ))

    has_user = bool(config.username and config.user_id)
    checks.append(QACheck(
        name="Setup User Identity Valid",
        passed=has_user,
        message="" if has_user else "Username or user_id missing from config",
    ))

    fmt = config.format
    teams_valid = fmt.num_teams >= 2
    checks.append(QACheck(
        name="Setup Team Count Valid",
        passed=teams_valid,
        message="" if teams_valid else f"Team count {fmt.num_teams} must be at least 2",
    ))

    ppr_valid = fmt.ppr >= 0.0
    checks.append(QACheck(
        name="Setup PPR Valid",
        passed=ppr_valid,
        message="" if ppr_valid else f"PPR value {fmt.ppr} cannot be negative",
    ))

    tep_valid = fmt.tep >= 0.0
    checks.append(QACheck(
        name="Setup TEP Valid",
        passed=tep_valid,
        message="" if tep_valid else f"TEP value {fmt.tep} cannot be negative",
    ))

    return checks


def validate_roster(valuation: RosterValuation, target_roster: Optional[Roster] = None) -> List[QACheck]:
    """Validate roster pricing and asset calculation invariants."""
    checks: List[QACheck] = []

    sum_assets = sum(a.value for a in valuation.assets)
    total_match = valuation.total_value == sum_assets
    checks.append(QACheck(
        name="Roster Total Math Match",
        passed=total_match,
        message="" if total_match else f"total_value ({valuation.total_value}) != sum of asset values ({sum_assets})",
    ))

    starters_bound = valuation.starters_value <= valuation.total_value
    checks.append(QACheck(
        name="Roster Starters Value Bound",
        passed=starters_bound,
        message="" if starters_bound else f"starters_value ({valuation.starters_value}) > total_value ({valuation.total_value})",
    ))

    pos_sum = sum(valuation.by_position.values())
    pos_assets = sum(a.value for a in valuation.assets)
    pos_match = pos_sum == pos_assets
    checks.append(QACheck(
        name="Roster Positional Sum Match",
        passed=pos_match,
        message="" if pos_match else f"by_position sum ({pos_sum}) != asset positions sum ({pos_assets})",
    ))

    rank_valid = valuation.power_rank is None or valuation.power_rank >= 1
    checks.append(QACheck(
        name="Roster Power Rank Valid",
        passed=rank_valid,
        message="" if rank_valid else f"power_rank ({valuation.power_rank}) must be >= 1",
    ))

    assets_valid = all(bool(a.id) and bool(a.name) and a.value >= 0 for a in valuation.assets)
    checks.append(QACheck(
        name="Roster Assets Integrity",
        passed=assets_valid,
        message="" if assets_valid else "One or more assets contain empty ID/name or negative value",
    ))

    if target_roster is not None:
        count_match = len(valuation.assets) == len(target_roster.player_ids)
        checks.append(QACheck(
            name="Roster Player Count Match",
            passed=count_match,
            message="" if count_match else f"Valued assets count ({len(valuation.assets)}) != Sleeper roster count ({len(target_roster.player_ids)})",
        ))
        unvalued_subset = set(valuation.unvalued).issubset(set(target_roster.player_ids))
        checks.append(QACheck(
            name="Roster Unvalued Subset Valid",
            passed=unvalued_subset,
            message="" if unvalued_subset else "unvalued list contains players not on the target roster",
        ))

    return checks


def validate_power(valuations: List[RosterValuation], rosters: List[Roster]) -> List[QACheck]:
    """Validate league power rankings invariants."""
    checks: List[QACheck] = []

    count_match = len(valuations) == len(rosters)
    checks.append(QACheck(
        name="Power Rankings Team Count Match",
        passed=count_match,
        message="" if count_match else f"Valuations count ({len(valuations)}) != rosters count ({len(rosters)})",
    ))

    ranks = [v.power_rank for v in valuations if v.power_rank is not None]
    expected_ranks = list(range(1, len(valuations) + 1))
    ranks_correct = sorted(ranks) == expected_ranks
    checks.append(QACheck(
        name="Power Ranks Sequence Valid",
        passed=ranks_correct,
        message="" if ranks_correct else f"Power ranks {ranks} do not form exact sequence 1..{len(valuations)}",
    ))

    # Check monotonicity of valuation total_value descending
    values = [v.total_value for v in valuations]
    sorted_values = sorted(values, reverse=True)
    mono_desc = values == sorted_values
    checks.append(QACheck(
        name="Power Total Value Monotonic Descending",
        passed=mono_desc,
        message="" if mono_desc else "Power rankings are not sorted strictly descending by total_value",
    ))

    roster_ids = {r.roster_id for r in rosters}
    ids_valid = all(v.roster_id in roster_ids for v in valuations)
    checks.append(QACheck(
        name="Power Roster IDs Valid",
        passed=ids_valid,
        message="" if ids_valid else "Valuation references unknown roster_id",
    ))

    records_valid = all(r.wins >= 0 and r.losses >= 0 and r.ties >= 0 and r.points_for >= 0.0 for r in rosters)
    checks.append(QACheck(
        name="Power Records Non-Negative",
        passed=records_valid,
        message="" if records_valid else "One or more teams have negative record statistics",
    ))

    max_pf_valid = all(r.max_pf >= 0.0 for r in rosters)
    checks.append(QACheck(
        name="Power Max PF Non-Negative",
        passed=max_pf_valid,
        message="" if max_pf_valid else "One or more teams have negative max_pf",
    ))

    return checks


_VALID_DIAGNOSED = {"CONTEND", "MIDDLE_TRAP", "REBUILD"}
_VALID_TARGETS = {"contend", "rebuild", "middle_trap"}
_VALID_TARGET_SOURCES = {"auto", "config", "override"}
_VALID_FILTER_SIGNALS = {"ALIGNED", "TAILWIND", "NEUTRAL", "CAUTION", "HEADWIND", "MISMATCH", "N/A"}


def validate_window(windows: List[TeamWindow], rosters: List[Roster]) -> List[QACheck]:
    """Validate competitive window diagnosis and duration flag invariants."""
    checks: List[QACheck] = []

    count_match = len(windows) == len(rosters)
    checks.append(QACheck(
        name="Window Team Count Match",
        passed=count_match,
        message="" if count_match else f"Windows count ({len(windows)}) != rosters count ({len(rosters)})",
    ))

    expected_ranks = list(range(1, len(windows) + 1))
    win_ranks = [w.win_now_rank for w in windows]
    win_ranks_ok = sorted(win_ranks) == expected_ranks
    checks.append(QACheck(
        name="Window Win-Now Ranks Sequence Valid",
        passed=win_ranks_ok,
        message="" if win_ranks_ok else f"Win-now ranks {win_ranks} do not form exact sequence 1..{len(windows)}",
    ))

    fut_ranks = [w.future_rank for w in windows]
    fut_ranks_ok = sorted(fut_ranks) == expected_ranks
    checks.append(QACheck(
        name="Window Future Ranks Sequence Valid",
        passed=fut_ranks_ok,
        message="" if fut_ranks_ok else f"Future ranks {fut_ranks} do not form exact sequence 1..{len(windows)}",
    ))

    scores_ok = all(0.0 <= w.win_now_score <= 100.0 and 0.0 <= w.future_score <= 100.0 for w in windows)
    checks.append(QACheck(
        name="Window Score Bounds Valid",
        passed=scores_ok,
        message="" if scores_ok else "One or more teams have win_now_score or future_score outside [0.0, 100.0]",
    ))

    enums_ok = all(
        w.diagnosed in _VALID_DIAGNOSED
        and w.effective_target in _VALID_TARGETS
        and w.target_source in _VALID_TARGET_SOURCES
        for w in windows
    )
    checks.append(QACheck(
        name="Window Enum Domains Valid",
        passed=enums_ok,
        message="" if enums_ok else "Invalid diagnosed, effective_target, or target_source value",
    ))

    roster_players = {r.roster_id: set(r.player_ids) for r in rosters}
    flags_owned = all(
        w.roster_id in roster_players and all(f.player_id in roster_players[w.roster_id] for f in w.flags)
        for w in windows
    )
    checks.append(QACheck(
        name="Window Flag Ownership Valid",
        passed=flags_owned,
        message="" if flags_owned else "AssetDurationFlag references player not owned by its roster",
    ))

    pivot_consistent = True
    for w in windows:
        if w.effective_target == "middle_trap":
            kinds = {f.kind for f in w.flags}
            if w.pivot_lean == "PIVOT_CONTEND" and kinds & {"SELL_POINTS", "RB_WINDOW_MISMATCH"}:
                pivot_consistent = False
                break
            if w.pivot_lean == "PIVOT_REBUILD" and kinds & {"TRADEABLE_LIQUIDITY", "RB_CLIFF_WATCH"}:
                pivot_consistent = False
                break
    checks.append(QACheck(
        name="Window Pivot Flag Consistency",
        passed=pivot_consistent,
        message="" if pivot_consistent else "Middle-trap AssetDurationFlag conflicts with team pivot_lean",
    ))

    return checks


def validate_picks(ledger: List[TeamPicks], rosters: List[Roster]) -> List[QACheck]:
    """Validate future draft capital ledger invariants."""
    checks: List[QACheck] = []

    count_match = len(ledger) == len(rosters)
    checks.append(QACheck(
        name="Picks Ledger Team Count Match",
        passed=count_match,
        message="" if count_match else f"Picks ledger count ({len(ledger)}) != rosters count ({len(rosters)})",
    ))

    math_valid = all(tp.total_value == sum(p.value for p in tp.picks) for tp in ledger)
    checks.append(QACheck(
        name="Picks Ledger Total Math Match",
        passed=math_valid,
        message="" if math_valid else "TeamPicks total_value does not match sum of individual pick values",
    ))

    values_valid = all(p.value >= 0 for tp in ledger for p in tp.picks)
    checks.append(QACheck(
        name="Pick Values Non-Negative",
        passed=values_valid,
        message="" if values_valid else "One or more draft picks have negative value",
    ))

    valid_tiers = {"early", "mid", "late", "Early", "Mid", "Late", None}
    tiers_valid = all(p.tier in valid_tiers for tp in ledger for p in tp.picks)
    checks.append(QACheck(
        name="Pick Tiers Valid",
        passed=tiers_valid,
        message="" if tiers_valid else "One or more draft picks have invalid tier designation",
    ))

    return checks


def validate_values(assets: List[Asset], position: Optional[str] = None, market: str = "both") -> List[QACheck]:
    """Validate dynasty rankings assets invariants."""
    checks: List[QACheck] = []

    assets_valid = all(bool(a.id) and bool(a.name) and a.value >= 0 for a in assets)
    checks.append(QACheck(
        name="Values Assets Integrity",
        passed=assets_valid,
        message="" if assets_valid else "Ranked assets contain empty ID/name or negative value",
    ))

    if position:
        pos_upper = position.upper()
        pos_match = all(a.position == pos_upper for a in assets if a.position)
        checks.append(QACheck(
            name=f"Values Position Filter '{pos_upper}'",
            passed=pos_match,
            message="" if pos_match else f"One or more assets do not match filtered position '{pos_upper}'",
        ))

    if market in ("dealer", "ktc", "dp"):
        sec_present = any(a.secondary_value is not None for a in assets)
        sec_valid = all(a.secondary_value is not None and a.secondary_value >= 0 for a in assets)
        checks.append(QACheck(
            name="Values Secondary Prices Present",
            passed=sec_valid,
            is_warning=not sec_present,
            message="" if sec_valid else (
                "Secondary market appears offline or unreachable" if not sec_present
                else "One or more assets missing secondary value in secondary-only view"
            ),
        ))
    elif market == "both":
        sec_valid = all(a.secondary_value is None or a.secondary_value >= 0 for a in assets)
        checks.append(QACheck(
            name="Values Dual Market Integrity",
            passed=sec_valid,
            message="" if sec_valid else "Secondary value is negative on one or more assets",
        ))

    return checks


def validate_trade(
    evaluation: TradeEvaluation,
    give_tokens: Optional[List[str]] = None,
    get_tokens: Optional[List[str]] = None,
    filters: Optional[List[DecisionFilter]] = None,
) -> List[QACheck]:
    """Validate trade analyzer mathematical and arbitrage invariants."""
    checks: List[QACheck] = []

    sum_a = sum(a.value for a in evaluation.side_a.assets)
    sum_b = sum(a.value for a in evaluation.side_b.assets)
    adj_a = evaluation.side_a.adjustment or 0
    adj_b = evaluation.side_b.adjustment or 0
    side_a_match = evaluation.value_a == sum_a + adj_a
    side_b_match = evaluation.value_b == sum_b + adj_b
    checks.append(QACheck(
        name="Trade Side A & B Math Match",
        passed=side_a_match and side_b_match,
        message="" if (side_a_match and side_b_match) else f"Side values ({evaluation.value_a}, {evaluation.value_b}) != sums + adjustments ({sum_a}+{adj_a}, {sum_b}+{adj_b})",
    ))

    if evaluation.adjusted:
        # Recompute both sites' adjustments from the asset values: the totals must be
        # exactly what the calculator sites would show.
        redo = evaluation.model_copy(deep=True)
        for side in (redo.side_a, redo.side_b):
            side.adjustment = side.secondary_adjustment = None
        apply_site_adjustments(redo)
        expected_fc = (redo.side_a.adjustment, redo.side_b.adjustment)
        got_fc = (evaluation.side_a.adjustment, evaluation.side_b.adjustment)
        checks.append(QACheck(
            name="Trade FantasyCalc Adjustment Matches Site",
            passed=got_fc == expected_fc and not (adj_a and adj_b),
            message="" if got_fc == expected_fc else f"FantasyCalc adjustment {got_fc} != site formula {expected_fc}",
        ))
        sec_label = (
            evaluation.secondary_label
            if evaluation.secondary_label and evaluation.secondary_label.lower() != "none"
            else "Secondary"
        )
        expected_k = (redo.side_a.secondary_adjustment, redo.side_b.secondary_adjustment)
        got_k = (evaluation.side_a.secondary_adjustment, evaluation.side_b.secondary_adjustment)
        checks.append(QACheck(
            name=f"Trade {sec_label} Adjustment Matches Site",
            passed=got_k == expected_k,
            message="" if got_k == expected_k else f"{sec_label} adjustment {got_k} != site formula {expected_k}",
        ))

    all_trade_assets = evaluation.side_a.assets + evaluation.side_b.assets
    assets_valid = all(bool(a.id) and bool(a.name) and a.value >= 0 for a in all_trade_assets)
    checks.append(QACheck(
        name="Trade Assets Integrity",
        passed=assets_valid,
        message="" if assets_valid else "One or more trade assets have empty ID/name or negative value",
    ))

    delta_match = evaluation.delta == (evaluation.value_a - evaluation.value_b)
    checks.append(QACheck(
        name="Trade Delta Calculation",
        passed=delta_match,
        message="" if delta_match else f"delta ({evaluation.delta}) != value_a ({evaluation.value_a}) - value_b ({evaluation.value_b})",
    ))

    pct_diff_valid = evaluation.pct_diff >= 0.0
    checks.append(QACheck(
        name="Trade Pct Diff Non-Negative",
        passed=pct_diff_valid,
        message="" if pct_diff_valid else f"pct_diff ({evaluation.pct_diff}) cannot be negative",
    ))

    if evaluation.secondary_value_a is not None and evaluation.secondary_value_b is not None:
        sec_delta_match = evaluation.secondary_delta == (evaluation.secondary_value_a - evaluation.secondary_value_b)
        checks.append(QACheck(
            name="Trade Secondary Delta Calculation",
            passed=sec_delta_match,
            message="" if sec_delta_match else f"secondary_delta ({evaluation.secondary_delta}) != secondary_a ({evaluation.secondary_value_a}) - secondary_b ({evaluation.secondary_value_b})",
        ))

    if filters is not None:
        signals_valid = all(f.signal in _VALID_FILTER_SIGNALS for f in filters)
        checks.append(QACheck(
            name="Trade Strategy Filter Signals Valid",
            passed=signals_valid,
            message="" if signals_valid else "One or more strategy filters have an invalid signal",
        ))
        summaries_valid = all(bool(f.summary and f.summary.strip()) for f in filters)
        checks.append(QACheck(
            name="Trade Strategy Filter Summaries Non-Empty",
            passed=summaries_valid,
            message="" if summaries_valid else "One or more strategy filters have an empty summary",
        ))

    return checks


def validate_movers(movers: Any, mode: str = "gap") -> List[QACheck]:
    """Validate movers and arbitrage detection invariants."""
    checks: List[QACheck] = []

    if mode == "arbitrage":
        arb_items: List[ArbitrageMover] = movers
        diffs_valid = all(m.diff == (m.compared_value - m.fc_value) for m in arb_items)
        checks.append(QACheck(
            name="Arbitrage Diff Calculation",
            passed=diffs_valid,
            message="" if diffs_valid else "One or more arbitrage movers have incorrect diff",
        ))

        pcts_valid = all(m.pct_diff >= 0.0 for m in arb_items)
        checks.append(QACheck(
            name="Arbitrage Pct Diff Non-Negative",
            passed=pcts_valid,
            message="" if pcts_valid else "Arbitrage pct_diff cannot be negative",
        ))

        biases_valid = all(m.market_bias in {"DP", "Dealer", "FC", "EVEN", "KTC"} for m in arb_items)
        checks.append(QACheck(
            name="Arbitrage Market Bias Valid",
            passed=biases_valid,
            message="" if biases_valid else "Invalid market bias label",
        ))

    else:
        gap_items: List[Tuple[Asset, float]] = movers
        assets_valid = all(a.value >= 0 and (a.redraft_value is None or a.redraft_value >= 0) for a, _ in gap_items)
        checks.append(QACheck(
            name="Movers Asset Values Non-Negative",
            passed=assets_valid,
            message="" if assets_valid else "One or more movers have negative dynasty or redraft value",
        ))

    return checks


def validate_lineup(
    lineup: Lineup,
    target_roster: Optional[Roster] = None,
    scoring: Optional[dict] = None,
    weekly: Optional[WeeklyContext] = None,
) -> List[QACheck]:
    """Validate optimal lineup solver invariants."""
    checks: List[QACheck] = []

    slots_sum = round(sum(s.points for s in lineup.slots), 2)
    total_match = abs(lineup.total - slots_sum) <= 0.05
    checks.append(QACheck(
        name="Lineup Total Points Math Match",
        passed=total_match,
        message="" if total_match else f"lineup.total ({lineup.total}) != sum of slot points ({slots_sum})",
    ))

    starter_pids = [s.player_id for s in lineup.slots if s.player_id]
    no_dupes = len(starter_pids) == len(set(starter_pids))
    checks.append(QACheck(
        name="Lineup Unique Starters",
        passed=no_dupes,
        message="" if no_dupes else "Duplicate player placed in multiple starting slots",
    ))

    if weekly is not None and target_roster is not None:
        frozen_ok = True
        eligible_ok = True
        actual_ok = True
        for pid in target_roster.player_ids:
            fact = weekly.players.get(pid, WeeklyPlayer())
            locked = game_locked(fact, weekly)
            unknown = fact.game_status == "unknown" or (fact.game_status == "scheduled" and not fact.kickoff)
            if locked or unknown:
                before = [i for i, p in enumerate(target_roster.starters) if p == pid]
                after = [i for i, s in enumerate(lineup.slots) if s.player_id == pid]
                frozen_ok &= before == after
        for slot in lineup.slots:
            if not slot.player_id:
                continue
            fact = weekly.players.get(slot.player_id, WeeklyPlayer())
            locked = game_locked(fact, weekly)
            eligible_ok &= slot.position in SLOT_ELIGIBILITY.get(slot.slot, set())
            eligible_ok &= locked or fact.game_status == "unknown" or (not unavailable(fact) and fact.game_status != "bye")
            if locked and fact.actual is not None:
                actual_ok &= abs(slot.points - fact.actual) < 0.005
        checks.extend([
            QACheck(name="Lineup Preserves Frozen Slots", passed=frozen_ok, message="" if frozen_ok else "A locked or unverified player moved"),
            QACheck(name="Lineup Weekly Eligibility", passed=eligible_ok, message="" if eligible_ok else "Unavailable or position-ineligible starter"),
            QACheck(name="Lineup Actual Scores", passed=actual_ok, message="" if actual_ok else "Locked score differs from the matchup"),
        ])

    if weekly is not None:
        impact_bounds_ok = True
        adjusted_ok = True
        for slot in lineup.slots + lineup.bench:
            if not slot.player_id:
                continue
            fact = weekly.players.get(slot.player_id, WeeklyPlayer())
            if slot.locked or game_locked(fact, weekly):
                continue
            impact = fact.news_impact
            if impact is not None and not _impact_multiplier_in_bounds(impact):
                impact_bounds_ok = False
            if not _adjusted_points_consistent(slot.points, slot.adjusted_points, impact):
                adjusted_ok = False
        checks.extend([
            QACheck(
                name="Lineup News Impact Bounds",
                passed=impact_bounds_ok,
                message="" if impact_bounds_ok else "Unlocked player has out-of-bounds NewsImpact multiplier",
            ),
            QACheck(
                name="Lineup Adjusted Points Consistency",
                passed=adjusted_ok,
                message="" if adjusted_ok else "Lineup slot adjusted_points does not match round(points * multiplier, 2)",
            ),
        ])

    if target_roster is not None:
        taxi_set = set(str(p) for p in (target_roster.taxi or []))
        reserve_set = set(str(p) for p in (target_roster.reserve or []))
        taxi_in_starters = any(str(pid) in taxi_set for pid in starter_pids)
        reserve_in_starters = any(str(pid) in reserve_set for pid in starter_pids)

        checks.append(QACheck(
            name="Lineup No Taxi Starters",
            passed=not taxi_in_starters,
            message="" if not taxi_in_starters else "Taxi squad player illegally placed in starting lineup",
        ))

        checks.append(QACheck(
            name="Lineup No IR Starters",
            passed=not reserve_in_starters,
            message="" if not reserve_in_starters else "IR/reserve player placed in starting lineup",
        ))

        roster_pids = set(str(p) for p in target_roster.player_ids)
        all_owned = all(str(pid) in roster_pids for pid in starter_pids)
        checks.append(QACheck(
            name="Lineup All Starters Owned",
            passed=all_owned,
            message="" if all_owned else "Starter not present in team roster",
        ))

    return checks


def validate_comparison(result: PlayerComparison, target_roster: Roster,
                        weekly: WeeklyContext) -> List[QACheck]:
    checks = validate_lineup(result.baseline, target_roster, weekly=weekly)
    ids = {o.player_id for o in result.options}
    valid = len(result.options) == len(ids) == 2
    for option in result.options:
        if option.lineup:
            checks.extend(validate_lineup(option.lineup, target_roster, weekly=weekly))
            starters = {s.player_id for s in option.lineup.slots}
            valid &= option.player_id in starters and not ((ids - {option.player_id}) & starters)
    checks.append(QACheck(name="Comparison Exclusive Choices", passed=valid,
                          message="" if valid else "A comparison does not honor the requested start/sit pair"))
    return checks


def validate_weekly_waivers(result: WeeklyWaivers, target_roster: Roster,
                           rosters: List[Roster], weekly: WeeklyContext,
                           roster_positions: List[str]) -> List[QACheck]:
    checks = validate_lineup(result.baseline, target_roster, weekly=weekly)
    owned = {p for r in rosters for p in r.player_ids}
    ids = [t.player_id for t in result.targets]
    allowed = waiver_positions(roster_positions)
    valid = len(ids) == len(set(ids)) and not (set(ids) & owned)
    for target in result.targets:
        fact = weekly.players.get(target.player_id, WeeklyPlayer())
        valid &= (target.position in allowed and fact.game_status == "scheduled"
                  and fact.kickoff is not None and not game_locked(fact, weekly) and not unavailable(fact))
    checks.append(QACheck(name="Weekly Waiver Candidate Eligibility", passed=valid,
                          message="" if valid else "Owned, unavailable, locked or ineligible waiver candidate"))
    gains = [t.lineup_gain for t in result.targets]
    ordered = all(g >= 0 for g in gains) and gains == sorted(gains, reverse=True)
    checks.append(QACheck(name="Weekly Waiver Gain Order", passed=ordered,
                          message="" if ordered else "Negative or incorrectly ordered lineup gains"))

    waiver_impact_ok = True
    for target in result.targets:
        fact = weekly.players.get(target.player_id, WeeklyPlayer())
        if game_locked(fact, weekly):
            continue
        impact = fact.news_impact
        if impact is not None and not _impact_multiplier_in_bounds(impact):
            waiver_impact_ok = False
        if not _adjusted_points_consistent(target.projected_points, target.adjusted_points, impact):
            waiver_impact_ok = False
    checks.append(QACheck(
        name="Weekly Waiver News Impact Bounds",
        passed=waiver_impact_ok,
        message="" if waiver_impact_ok else "Weekly waiver candidate has out-of-bounds NewsImpact multiplier or inconsistent adjusted_points",
    ))
    return checks


def validate_cleanup(audit: RosterAudit) -> List[QACheck]:
    """Validate roster capacity audit invariants."""
    checks: List[QACheck] = []

    active_match = audit.active_count == (len(audit.starters) + len(audit.bench))
    checks.append(QACheck(
        name="Cleanup Active Count Match",
        passed=active_match,
        message="" if active_match else f"active_count ({audit.active_count}) != starters ({len(audit.starters)}) + bench ({len(audit.bench)})",
    ))

    active_open_match = audit.active_open == (audit.active_cap - audit.active_count)
    checks.append(QACheck(
        name="Cleanup Active Open Math Match",
        passed=active_open_match,
        message="" if active_open_match else f"active_open ({audit.active_open}) != cap ({audit.active_cap}) - count ({audit.active_count})",
    ))

    starter_pids = {s.player_id for s in audit.starters}
    no_starters_in_drops = not any(d.player_id in starter_pids for d in audit.drop_candidates)
    checks.append(QACheck(
        name="Cleanup No Starters In Drops",
        passed=no_starters_in_drops,
        message="" if no_starters_in_drops else "Starting player proposed as drop candidate",
    ))

    bench_pids = {s.player_id for s in audit.bench}
    active_drops_are_bench = all(d.player_id in bench_pids for d in audit.drop_candidates if d.is_active)
    checks.append(QACheck(
        name="Cleanup Active Drops Are Bench",
        passed=active_drops_are_bench,
        message="" if active_drops_are_bench else "Active drop candidate is not from bench",
    ))

    taxi_are_bench = all(t.is_active and t.player_id in bench_pids for t in audit.taxi_candidates)
    checks.append(QACheck(
        name="Cleanup Taxi Candidates Are Bench",
        passed=taxi_are_bench,
        message="" if taxi_are_bench else "Taxi stash candidate is not an active bench player",
    ))

    active_pids = {s.player_id for s in audit.starters + audit.bench}
    ir_valid = (
        all(s.is_active and s.player_id in active_pids and s.injury_status for s in audit.ir_candidates)
        and len(audit.ir_candidates) <= max(0, audit.ir_open)
    )
    checks.append(QACheck(
        name="Cleanup IR Candidates Are Designated And Fit",
        passed=ir_valid,
        message="" if ir_valid else "IR candidate is not an active, designated player within the open IR slots",
    ))

    slots_to_check = list(audit.slots)
    seen_ids = {s.player_id for s in slots_to_check}
    for s in (audit.drop_candidates + audit.taxi_candidates + audit.ir_candidates):
        if s.player_id not in seen_ids:
            slots_to_check.append(s)
            seen_ids.add(s.player_id)

    def _is_valid_depth_role(s: RosterSlot) -> bool:
        if not (s.position and s.team):
            return True
        role = s.depth_role
        if not role or not isinstance(role, str):
            return False
        if s.team in ("FA", "None"):
            expected = "FA"
        elif s.depth_chart_order and s.position:
            expected = f"{s.position}{s.depth_chart_order}"
        else:
            expected = s.position
        return role == expected

    invalid_roles = [
        f"{s.name or s.player_id}: role='{s.depth_role}'"
        for s in slots_to_check
        if not _is_valid_depth_role(s)
    ]
    checks.append(QACheck(
        name="Cleanup Depth Role Formatting Valid",
        passed=len(invalid_roles) == 0,
        message="" if not invalid_roles else f"Invalid depth_role for slots: {', '.join(invalid_roles)}",
    ))

    return checks


def validate_news_review(review: NewsReview) -> List[QACheck]:
    """Validate multi-source NewsReview invariants and loud degradation consistency."""
    checks: List[QACheck] = []

    items_valid = all(
        bool(n.title) and bool(n.source) and bool(n.provider)
        for brief in review.briefs
        for n in brief.items
    )
    checks.append(QACheck(
        name="News Items Integrity",
        passed=items_valid,
        message="" if items_valid else "News item missing title, source, or provider",
    ))

    flags_valid = True
    for brief in review.briefs:
        titles = {n.title for n in brief.items}
        if any(f.headline not in titles for f in brief.flags):
            flags_valid = False
            break
    checks.append(QACheck(
        name="News Flags Citations",
        passed=flags_valid,
        message="" if flags_valid else "News flag references a headline not present in brief items",
    ))

    failed_providers = {
        feed.provider
        for brief in review.briefs
        for feed in brief.feeds
        if not feed.ok
    }
    degraded_set = set(review.degraded_feeds)
    degradation_prefix = "news feed(s) degraded or unreachable:"
    warned_providers: Set[str] = set()
    for warning in review.warnings:
        lower_w = warning.lower()
        if lower_w.startswith(degradation_prefix):
            providers_part = lower_w[len(degradation_prefix):].split(".", 1)[0]
            warned_providers.update(
                tok.strip() for tok in providers_part.split(",") if tok.strip()
            )
    required_warned = failed_providers | degraded_set
    degradation_consistent = failed_providers.issubset(degraded_set) and all(
        p.lower() in warned_providers for p in required_warned
    )
    checks.append(QACheck(
        name="News Degradation Consistency",
        passed=degradation_consistent,
        message="" if degradation_consistent else "Failed news feed missing from degraded_feeds or warnings",
    ))

    semantic_valid = all(
        f.confidence is not None and 0.0 <= f.confidence <= 1.0
        for brief in review.briefs
        for f in brief.flags
        if f.source == "decisions"
    )
    checks.append(QACheck(
        name="Semantic Flags Validity",
        passed=semantic_valid,
        message="" if semantic_valid else "Semantic news flag missing valid confidence in [0, 1]",
    ))

    impact_bounds_valid = all(
        _impact_multiplier_in_bounds(brief.impact)
        for brief in review.briefs
    )
    checks.append(QACheck(
        name="News Impact Multiplier Bounds",
        passed=impact_bounds_valid,
        message="" if impact_bounds_valid else "PlayerNewsBrief impact multiplier outside allowed bounds",
    ))

    return checks


def validate_news(
    injured_assets: Optional[List[Tuple[str, Asset]]] = None,
    trending: Optional[List[dict]] = None,
) -> List[QACheck]:
    """Validate news and injury tracking invariants."""
    checks: List[QACheck] = []

    if injured_assets is not None:
        inj_valid = all(bool(tname) and bool(a.name) and a.value >= 0 for tname, a in injured_assets)
        checks.append(QACheck(
            name="Injured Assets Integrity",
            passed=inj_valid,
            message="" if inj_valid else "Injured assets list contains invalid team or asset",
        ))

    if trending is not None:
        trend_valid = all(bool(item.get("player_id")) and int(item.get("count", 0)) >= 0 for item in trending)
        checks.append(QACheck(
            name="Trending Adds/Drops Integrity",
            passed=trend_valid,
            message="" if trend_valid else "Trending item missing player_id or negative count",
        ))

    return checks


def validate_waivers(targets: List[WaiverTarget], rosters: Optional[List[Roster]] = None,
                     roster_positions: Optional[List[str]] = None) -> List[QACheck]:
    """Validate waiver wire targets invariants."""
    checks: List[QACheck] = []

    targets_valid = all(t.add_count >= 0 and bool(t.asset.id) and bool(t.asset.name) and t.asset.value >= 0 for t in targets)
    checks.append(QACheck(
        name="Waivers Targets Integrity",
        passed=targets_valid,
        message="" if targets_valid else "One or more waiver targets have negative count or invalid asset",
    ))

    if rosters is not None:
        all_rostered_pids = {str(pid) for r in rosters for pid in r.player_ids}
        fa_unowned = all((str(t.asset.id) not in all_rostered_pids) for t in targets if not t.is_rostered)
        checks.append(QACheck(
            name="Waivers Free Agent Ownership Integrity",
            passed=fa_unowned,
            message="" if fa_unowned else "Player marked as free agent is currently on a league roster",
        ))

    if roster_positions is not None:
        eligible = waiver_positions(roster_positions)
        checks.append(QACheck(
            name="Waivers League Position Eligibility",
            passed=all(t.asset.position in eligible for t in targets),
            message="Waiver candidates must fit a starting slot in this league.",
        ))
    return checks


def validate_draft(
    my_picks: List[DraftPickInfo],
    taken: Set[str],
    fits: List[DraftFit],
    team_val: Optional[RosterValuation] = None,
) -> List[QACheck]:
    """Validate live draft board and team-relative fit scoring invariants."""
    checks: List[QACheck] = []

    picks_valid = all(p.pick_no >= 1 and p.round >= 1 for p in my_picks)
    checks.append(QACheck(
        name="Draft Picks Range Valid",
        passed=picks_valid,
        message="" if picks_valid else "Pick number or round < 1",
    ))

    fits_valid = all(f.fit_score >= 0.0 and bool(f.asset.id) and bool(f.asset.name) and f.market_rank >= 1 for f in fits)
    checks.append(QACheck(
        name="Draft Fit Scores Valid",
        passed=fits_valid,
        message="" if fits_valid else "Draft fit entry has negative FitScore or invalid asset",
    ))

    taken_strs = {str(t) for t in taken}
    none_taken = not any(str(f.asset.id) in taken_strs for f in fits)
    checks.append(QACheck(
        name="Draft Available Pool Disjoint From Taken",
        passed=none_taken,
        message="" if none_taken else "Taken/rostered player appeared on available draft board",
    ))

    # Fits should be sorted descending by fit_score
    scores = [f.fit_score for f in fits]
    sorted_scores = sorted(scores, reverse=True)
    scores_desc = scores == sorted_scores
    checks.append(QACheck(
        name="Draft FitScores Sorted Descending",
        passed=scores_desc,
        message="" if scores_desc else "Available players not sorted descending by FitScore",
    ))

    return checks


def validate_ask(
    tool_name: Optional[str],
    result: Any,
    query: str,
    tool_names: Optional[List[str]] = None,
) -> List[QACheck]:
    """Validate natural language query tool execution invariants."""
    checks: List[QACheck] = []

    has_query = bool(query and query.strip())
    checks.append(QACheck(
        name="Ask Query Non-Empty",
        passed=has_query,
        message="" if has_query else "Ask query string is empty",
    ))

    if tool_names:
        batch_within_limit = len(tool_names) <= 3
        checks.append(QACheck(
            name="Ask Tool Batch Count Within Limit",
            passed=batch_within_limit,
            message="" if batch_within_limit else f"Batch called {len(tool_names)} tools (max 3)",
        ))

        unknown = [t for t in tool_names if t not in ALLOWED_TOOLS]
        batch_allowed = not unknown
        checks.append(QACheck(
            name="Ask Batch Tools in ALLOWED_TOOLS",
            passed=batch_allowed,
            message="" if batch_allowed else f"Tools {unknown} not permitted in ALLOWED_TOOLS",
        ))

        result_valid = result is not None
        checks.append(QACheck(
            name="Ask Tool Execution Result Present",
            passed=result_valid,
            message="" if result_valid else "Tool execution returned None",
        ))
    elif tool_name is not None:
        tool_allowed = tool_name in ALLOWED_TOOLS
        checks.append(QACheck(
            name=f"Ask Tool '{tool_name}' in ALLOWED_TOOLS",
            passed=tool_allowed,
            message="" if tool_allowed else f"Tool '{tool_name}' not permitted in ALLOWED_TOOLS",
        ))

        result_valid = result is not None
        checks.append(QACheck(
            name="Ask Tool Execution Result Present",
            passed=result_valid,
            message="" if result_valid else "Tool execution returned None",
        ))

    return checks


_VALID_PROSPECT_POSITIONS = {"QB", "RB", "WR", "TE"}


def validate_prospect_board(board: Sequence[Prospect]) -> List[QACheck]:
    """Validate upcoming rookie prospect board invariants."""
    checks: List[QACheck] = []

    ranks = sorted(p.class_rank for p in board)
    expected_ranks = list(range(1, len(board) + 1))
    ranks_ok = ranks == expected_ranks
    checks.append(QACheck(
        name="Prospect Board Contiguous Ranks",
        passed=ranks_ok,
        message="" if ranks_ok else f"class_rank values {ranks} do not form contiguous 1..{len(board)}",
    ))

    keys = [p.prospect_key for p in board]
    keys_ok = len(keys) == len(set(keys)) and all(bool(k and k.strip()) for k in keys)
    checks.append(QACheck(
        name="Prospect Board Unique Keys",
        passed=keys_ok,
        message="" if keys_ok else "Duplicate or empty prospect_key in prospect board",
    ))

    pos_ok = all(p.position in _VALID_PROSPECT_POSITIONS for p in board)
    checks.append(QACheck(
        name="Prospect Board Valid Positions",
        passed=pos_ok,
        message="" if pos_ok else "Prospect board contains invalid skill position",
    ))

    ranges_ok = all(1 <= p.expected_pick_low <= p.expected_pick_high for p in board)
    checks.append(QACheck(
        name="Prospect Board Pick Range Valid",
        passed=ranges_ok,
        message="" if ranges_ok else "Prospect has invalid expected_pick_low/expected_pick_high range",
    ))

    return checks


def validate_rookie_mock(mock: MockDraftResult, rosters: Sequence[Roster]) -> List[QACheck]:
    """Validate rookie mock draft simulation invariants."""
    checks: List[QACheck] = []

    probs_ok = (
        all(0.0 <= prob <= 1.0 for po in mock.pick_outlooks for prob in po.slot_odds.values())
        and all(
            0.0 <= ppo.avail_pct <= 1.0 and 0.0 <= ppo.taken_pct <= 1.0
            for po in mock.pick_outlooks
            for ppo in po.prospects
        )
        and all(
            0.0 <= prob <= 1.0
            for landing in mock.landings.values()
            for _, prob in landing.top_teams
        )
    )
    checks.append(QACheck(
        name="Rookie Mock Probabilities In Range",
        passed=probs_ok,
        message="" if probs_ok else "Mock draft contains probability outside [0.0, 1.0]",
    ))

    ill_keys = [mp.prospect_key for mp in mock.illustrative]
    no_dupes = len(ill_keys) == len(set(ill_keys))
    checks.append(QACheck(
        name="Rookie Mock Unique Illustrative Picks",
        passed=no_dupes,
        message="" if no_dupes else "Duplicate prospect_key in illustrative mock draft",
    ))

    valid_rids = {r.roster_id for r in rosters}
    owners_ok = (
        all(mp.owner_roster_id in valid_rids for mp in mock.illustrative)
        and all(po.owner_roster_id in valid_rids for po in mock.pick_outlooks)
    )
    checks.append(QACheck(
        name="Rookie Mock Owner Roster IDs Valid",
        passed=owners_ok,
        message="" if owners_ok else "Mock draft references unknown owner_roster_id",
    ))

    max_picks = min(mock.rounds * mock.num_teams, mock.prospect_count)
    len_ok = len(mock.illustrative) <= max_picks
    checks.append(QACheck(
        name="Rookie Mock Illustrative Length Bound",
        passed=len_ok,
        message="" if len_ok else f"illustrative length ({len(mock.illustrative)}) exceeds bound ({max_picks})",
    ))

    return checks


def _check_slot_odds_maps(odds_maps: Sequence[Dict[int, float]], label: str) -> List[QACheck]:
    """Validate slot probability bounds and ~1.0 sum for non-empty distributions."""
    probs_ok = all(0.0 <= prob <= 1.0 for m in odds_maps for prob in m.values())
    sums_ok = all(abs(sum(m.values()) - 1.0) <= 0.02 for m in odds_maps if m)
    return [
        QACheck(
            name=f"Standings {label} Odds In Range",
            passed=probs_ok,
            message="" if probs_ok else f"Standings {label.lower()} probability outside [0.0, 1.0]",
        ),
        QACheck(
            name=f"Standings {label} Odds Sum Valid",
            passed=sums_ok,
            message="" if sums_ok else f"Non-empty {label.lower()} odds do not sum within 0.02 of 1.0",
        ),
    ]


def validate_standings(
    projections: Sequence[StandingProjection],
    rosters: Sequence[Roster],
) -> List[QACheck]:
    """Validate simulated standings and draft-slot probability invariants."""
    checks: List[QACheck] = []

    valid_rids = {r.roster_id for r in rosters}
    rids_ok = all(p.roster_id in valid_rids for p in projections)
    checks.append(QACheck(
        name="Standings Roster IDs Valid",
        passed=rids_ok,
        message="" if rids_ok else "StandingProjection references unknown roster_id",
    ))

    playoff_ok = all(0.0 <= p.playoff_odds <= 1.0 for p in projections)
    checks.append(QACheck(
        name="Standings Playoff Odds In Range",
        passed=playoff_ok,
        message="" if playoff_ok else "playoff_odds outside [0.0, 1.0]",
    ))

    # Title odds: each <= playoff odds, and one champion per simulated season.
    titles = [p.title_odds for p in projections if p.title_odds is not None]
    title_ok = all(
        p.title_odds is None or 0.0 <= p.title_odds <= p.playoff_odds + 1e-9 for p in projections
    ) and (sum(titles) == 0 or abs(sum(titles) - 1.0) < 1e-6)
    checks.append(QACheck(
        name="Standings Title Odds Consistent",
        passed=title_ok,
        message="" if title_ok else "title_odds exceed playoff_odds or do not sum to 1",
    ))

    checks.extend(_check_slot_odds_maps([p.slot_odds for p in projections], "Slot"))
    checks.extend(_check_slot_odds_maps([p.later_slot_odds for p in projections], "Later Slot"))

    lotto_101_ok = all(
        abs(p.lottery_odds_101 - p.slot_odds.get(1, 0.0)) <= 1e-4
        for p in projections
        if p.lottery_odds_101 is not None
    )
    checks.append(QACheck(
        name="Standings Lottery 1.01 Odds Consistent",
        passed=lotto_101_ok,
        message="" if lotto_101_ok else "lottery_odds_101 does not match slot_odds.get(1, 0.0)",
    ))

    return checks
