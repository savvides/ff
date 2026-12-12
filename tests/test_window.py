from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

import pytest

from ff.analysis.picks import pick_ledger
from ff.analysis.roster import value_all_rosters
from ff.analysis.window import (
    analyze_league_windows,
    assess_toilet_bowl_incentive,
    detect_season_phase,
    evaluate_trade_filters,
)
from ff.contracts import (
    Asset,
    DraftOrderRules,
    FuturePick,
    Roster,
    SeasonPhase,
    StandingProjection,
    TeamPicks,
    TeamWindow,
    ToiletBowlIncentive,
    TradeEvaluation,
    TradeSide,
)
from ff.values import ValueBook


def test_detect_season_phase_all_regimes() -> None:
    early = detect_season_phase({"season_type": "regular", "week": 2}, today=date(2026, 9, 15))
    assert early.phase == "in_season_early"
    assert early.label == "Early Season (Wk 1-4)"
    assert early.liquidity_bias == "caution"
    assert early.week == 2
    assert early.season_type == "regular"
    assert early.summary

    peak = detect_season_phase({"season_type": "regular", "week": 8}, today=date(2026, 10, 28))
    assert peak.phase == "in_season_peak"
    assert peak.label == "Peak In-Season (Oct-Nov)"
    assert peak.liquidity_bias == "points_premium"
    assert peak.week == 8

    playoffs_wk15 = detect_season_phase({"season_type": "regular", "week": 15}, today=date(2026, 12, 18))
    assert playoffs_wk15.phase == "playoffs"
    assert playoffs_wk15.label == "Playoff Push / Playoffs"
    assert playoffs_wk15.liquidity_bias == "win_now_lock"

    post = detect_season_phase({"season_type": "post", "week": 1}, today=date(2027, 1, 12))
    assert post.phase == "playoffs"
    assert post.liquidity_bias == "win_now_lock"

    draft_off = detect_season_phase({"season_type": "off", "week": 18}, today=date(2026, 4, 15))
    assert draft_off.phase == "offseason_draft"
    assert draft_off.label == "Offseason Rookie Hype (Mar-May)"
    assert draft_off.liquidity_bias == "picks_premium"

    quiet_off = detect_season_phase({"season_type": "off", "week": 0}, today=date(2026, 7, 10))
    assert quiet_off.phase == "offseason_quiet"
    assert quiet_off.label == "Offseason Liquidity Window"
    assert quiet_off.liquidity_bias == "vet_discount"
    assert quiet_off.week is None

    pre = detect_season_phase({"season_type": "pre", "week": 2}, today=date(2026, 8, 12))
    assert pre.phase == "offseason_quiet"
    assert pre.liquidity_bias == "vet_discount"


def test_detect_season_phase_fallbacks() -> None:
    # Missing season_type with positive week treats as regular season
    inferred = detect_season_phase({"season": "2026", "week": 2, "display_week": 2}, today=date(2026, 4, 1))
    assert inferred.phase == "in_season_early"
    assert inferred.season_type == "regular"

    # Empty/partial state (like conftest FakeSleeper.state) falls back to today.month
    assert detect_season_phase({"season": "2026"}, today=date(2026, 4, 1)).phase == "offseason_draft"
    assert detect_season_phase(None, today=date(2026, 9, 10)).phase == "in_season_early"
    assert detect_season_phase({}, today=date(2026, 11, 1)).phase == "in_season_peak"
    assert detect_season_phase({}, today=date(2026, 12, 15)).phase == "playoffs"
    assert detect_season_phase({}, today=date(2026, 7, 1)).phase == "offseason_quiet"


def test_detect_season_phase_boundaries() -> None:
    assert detect_season_phase({"season_type": "regular", "week": 4}).phase == "in_season_early"
    assert detect_season_phase({"season_type": "regular", "week": 5}).phase == "in_season_peak"
    assert detect_season_phase({"season_type": "regular", "week": 13}).phase == "in_season_peak"
    assert detect_season_phase({"season_type": "regular", "week": 14}).phase == "playoffs"
    assert detect_season_phase({"season_type": "off"}, today=date(2026, 3, 1)).phase == "offseason_draft"
    assert detect_season_phase({"season_type": "off"}, today=date(2026, 5, 31)).phase == "offseason_draft"
    assert detect_season_phase({"season_type": "off"}, today=date(2026, 2, 15)).phase == "offseason_quiet"
    assert detect_season_phase({"season_type": "off"}, today=date(2026, 6, 1)).phase == "offseason_quiet"
    assert detect_season_phase({}, today=date(2026, 1, 15)).phase == "offseason_quiet"
    assert detect_season_phase({}, today=date(2026, 5, 10)).phase == "offseason_draft"
    assert detect_season_phase({}, today=date(2026, 8, 20)).phase == "offseason_quiet"
    assert detect_season_phase({}, today=date(2026, 10, 5)).phase == "in_season_peak"


STANDARD_SLOTS = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "IR", "TAXI"]


def _player(
    pid: str,
    name: str,
    pos: str,
    value: int,
    *,
    redraft: Optional[int] = None,
    age: Optional[float] = 24.0,
    depth_chart_order: Optional[int] = 1,
    status: Optional[str] = "Active",
    injury_status: Optional[str] = None,
) -> Asset:
    return Asset(
        id=pid,
        name=name,
        position=pos,
        value=value,
        redraft_value=value if redraft is None else redraft,
        age=age,
        depth_chart_order=depth_chart_order,
        status=status,
        injury_status=injury_status,
    )


def _core_lineup(prefix: str, base_redraft: int, base_dynasty: Optional[int] = None) -> List[Asset]:
    dyn = base_redraft if base_dynasty is None else base_dynasty
    specs = [
        ("qb1", "QB", 1.0),
        ("qb2", "QB", 0.7),
        ("rb1", "RB", 0.9),
        ("rb2", "RB", 0.8),
        ("wr1", "WR", 1.0),
        ("wr2", "WR", 0.85),
        ("wr3", "WR", 0.75),
        ("te1", "TE", 0.65),
    ]
    return [
        _player(
            f"{prefix}_{suffix}",
            f"{prefix.upper()} {suffix}",
            pos,
            max(100, int(dyn * mult)),
            redraft=max(100, int(base_redraft * mult)),
            age=25.0,
        )
        for suffix, pos, mult in specs
    ]


def _pick_capital(roster_id: int, team_name: str, total_value: int) -> TeamPicks:
    if total_value <= 0:
        return TeamPicks(roster_id=roster_id, team_name=team_name, picks=[])
    return TeamPicks(
        roster_id=roster_id,
        team_name=team_name,
        picks=[
            FuturePick(
                season="2027",
                round=1,
                original_roster_id=roster_id,
                original_team=team_name,
                value=total_value,
            )
        ],
    )


def test_analyze_league_windows_12_team_cutoffs_and_middle_trap() -> None:
    assets: List[Asset] = []
    rosters: List[Roster] = []
    ledger: List[TeamPicks] = []
    for i in range(1, 13):
        team_assets = _core_lineup(
            f"t{i}",
            base_redraft=(13 - i) * 1000,
            base_dynasty=i * 800,
        )
        assets.extend(team_assets)
        rosters.append(
            Roster(
                roster_id=i,
                team_name=f"Team {i}",
                player_ids=[a.id for a in team_assets],
                wins=13 - i,
                losses=i - 1,
                max_pf=float((13 - i) * 150 + 1000),
            )
        )
        # Rank 4 gets above-median picks (8000); ranks 5 and 8 get below-median picks (1000).
        pick_val = 8000 if i == 4 else (1000 if i in (5, 8) else 3000)
        ledger.append(_pick_capital(i, f"Team {i}", pick_val))

    book = ValueBook(assets)
    valuations = value_all_rosters(rosters, book)
    phase = SeasonPhase(
        phase="in_season_peak",
        label="Peak In-Season (Oct-Nov)",
        liquidity_bias="points_premium",
        week=8,
        season_type="regular",
        summary="Peak season",
    )

    windows = analyze_league_windows(
        rosters,
        valuations,
        book,
        STANDARD_SLOTS,
        season_phase=phase,
        pick_ledger=ledger,
    )

    assert len(windows) == 12
    counts = {"CONTEND": 0, "MIDDLE_TRAP": 0, "REBUILD": 0}
    for w in windows:
        counts[w.diagnosed] += 1
        assert 0.0 <= w.win_now_score <= 100.0
        assert 0.0 <= w.future_score <= 100.0

    assert counts == {"CONTEND": 3, "MIDDLE_TRAP": 6, "REBUILD": 3}
    assert sorted(w.win_now_rank for w in windows) == list(range(1, 13))
    assert sorted(w.future_rank for w in windows) == list(range(1, 13))

    by_id = {w.roster_id: w for w in windows}
    assert by_id[4].diagnosed == "MIDDLE_TRAP"
    assert by_id[4].win_now_rank == 4
    assert by_id[4].pivot_lean == "PIVOT_CONTEND"
    assert by_id[4].pivot_reason

    assert by_id[5].diagnosed == "MIDDLE_TRAP"
    assert by_id[5].win_now_rank == 5
    assert by_id[5].pivot_lean == "PIVOT_REBUILD"
    assert by_id[5].pivot_reason

    assert by_id[8].diagnosed == "MIDDLE_TRAP"
    assert by_id[8].win_now_rank == 8
    assert by_id[8].pivot_lean == "PIVOT_REBUILD"
    assert by_id[8].pivot_reason

    for rid in (1, 2, 3, 10, 11, 12):
        assert by_id[rid].pivot_lean is None
        assert by_id[rid].pivot_reason is None

    # Verify N = 2 returns 1 CONTEND and 1 REBUILD with zero MIDDLE_TRAP
    two_rosters = rosters[:2]
    two_vals = value_all_rosters(two_rosters, book)
    two_windows = analyze_league_windows(
        two_rosters,
        two_vals,
        book,
        STANDARD_SLOTS,
        season_phase=phase,
    )
    assert [w.diagnosed for w in sorted(two_windows, key=lambda x: x.win_now_rank)] == [
        "CONTEND",
        "REBUILD",
    ]

    # Verify N = 1 single-team league uses 50.0 percentiles and CONTEND
    one_window = analyze_league_windows(
        rosters[:1],
        valuations[:1],
        book,
        STANDARD_SLOTS,
        season_phase=phase,
    )
    assert len(one_window) == 1
    assert one_window[0].diagnosed == "CONTEND"
    assert one_window[0].win_now_score == 50.0
    assert one_window[0].future_score == 50.0


def test_analyze_windows_weighting_and_taxi_ir_exclusion() -> None:
    # 3 teams to isolate percentile weights cleanly:
    # Team 1: highest starters (100%), lowest max_pf (0%), lowest win_pct (0%)
    # Team 2: middle starters (50%), highest max_pf (100%), middle win_pct (50%)
    # Team 3: lowest starters (0%), middle max_pf (50%), highest win_pct (100%)
    t1_active = _core_lineup("a", base_redraft=4000)
    t1_ir = _player("a_ir", "Injured Ace", "WR", 9000, redraft=9000, status="Injured Reserve")
    t1_taxi = _player("a_taxi", "Taxi Stud", "RB", 8000, redraft=8000, age=21.0)
    t1_assets = [*t1_active, t1_ir, t1_taxi]

    t2_assets = _core_lineup("b", base_redraft=2500)
    t3_assets = _core_lineup("c", base_redraft=1000)

    all_assets = [*t1_assets, *t2_assets, *t3_assets]
    book = ValueBook(all_assets)
    rosters = [
        Roster(
            roster_id=1,
            team_name="Team 1",
            player_ids=[a.id for a in t1_assets],
            reserve=[t1_ir.id],
            taxi=[t1_taxi.id],
            wins=0,
            losses=8,
            max_pf=800.0,
        ),
        Roster(
            roster_id=2,
            team_name="Team 2",
            player_ids=[a.id for a in t2_assets],
            wins=4,
            losses=4,
            max_pf=1600.0,
        ),
        Roster(
            roster_id=3,
            team_name="Team 3",
            player_ids=[a.id for a in t3_assets],
            wins=8,
            losses=0,
            max_pf=1200.0,
        ),
    ]
    valuations = value_all_rosters(rosters, book)

    offseason = detect_season_phase({"season_type": "off", "week": 0}, today=date(2026, 7, 1))
    off_win = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, valuations, book, STANDARD_SLOTS, season_phase=offseason)
    }
    # Taxi + IR excluded from starter_win_now_value
    expected_t1_starters = sum(a.redraft_value or 0 for a in t1_active)
    assert off_win[1].starter_win_now_value == expected_t1_starters
    # Offseason weights 100% starter_win_now_value even with nonzero max_pf
    assert off_win[1].win_now_score == pytest.approx(100.0)
    assert off_win[2].win_now_score == pytest.approx(50.0)
    assert off_win[3].win_now_score == pytest.approx(0.0)

    wk2 = detect_season_phase({"season_type": "regular", "week": 2})
    early_win = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, valuations, book, STANDARD_SLOTS, season_phase=wk2)
    }
    assert early_win[1].win_now_score == pytest.approx(0.65 * 100.0 + 0.25 * 0.0 + 0.10 * 0.0)
    assert early_win[2].win_now_score == pytest.approx(0.65 * 50.0 + 0.25 * 100.0 + 0.10 * 50.0)
    assert early_win[3].win_now_score == pytest.approx(0.65 * 0.0 + 0.25 * 50.0 + 0.10 * 100.0)

    wk4 = detect_season_phase({"season_type": "regular", "week": 4})
    wk4_win = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, valuations, book, STANDARD_SLOTS, season_phase=wk4)
    }
    assert wk4_win[1].win_now_score == pytest.approx(0.35 * 100.0 + 0.45 * 0.0 + 0.20 * 0.0)

    wk8 = detect_season_phase({"season_type": "regular", "week": 8})
    peak_win = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, valuations, book, STANDARD_SLOTS, season_phase=wk8)
    }
    assert peak_win[1].win_now_score == pytest.approx(0.35 * 100.0 + 0.45 * 0.0 + 0.20 * 0.0)
    assert peak_win[2].win_now_score == pytest.approx(0.35 * 50.0 + 0.45 * 100.0 + 0.20 * 50.0)
    assert peak_win[3].win_now_score == pytest.approx(0.35 * 0.0 + 0.45 * 50.0 + 0.20 * 100.0)

    # All-zero max_pf in-season degrades to 100% starter_win_now_value
    zero_pf_rosters = [r.model_copy(update={"max_pf": 0.0}) for r in rosters]
    zero_pf_win = {
        w.roster_id: w
        for w in analyze_league_windows(zero_pf_rosters, valuations, book, STANDARD_SLOTS, season_phase=wk8)
    }
    assert zero_pf_win[1].win_now_score == pytest.approx(100.0)
    assert zero_pf_win[3].win_now_score == pytest.approx(0.0)

    # Empty roster_positions falls back to top 9 active assets (still excluding taxi/IR)
    extra_active = [
        _player("a_b1", "Bench 1", "WR", 1500, redraft=1500),
        _player("a_b2", "Bench 2", "RB", 1200, redraft=1200),
        _player("a_b3", "Bench 3", "WR", 500, redraft=500),
    ]
    r1_big_assets = [*t1_active, *extra_active, t1_ir, t1_taxi]
    big_book = ValueBook([*r1_big_assets, *t2_assets, *t3_assets])
    rosters_big = [
        Roster(
            roster_id=1,
            team_name="Team 1",
            player_ids=[a.id for a in r1_big_assets],
            reserve=[t1_ir.id],
            taxi=[t1_taxi.id],
        ),
        rosters[1],
        rosters[2],
    ]
    vals_big = value_all_rosters(rosters_big, big_book)
    fallback_win = {
        w.roster_id: w
        for w in analyze_league_windows(rosters_big, vals_big, big_book, [], season_phase=offseason)
    }
    top9_sum = sum(sorted((a.redraft_value or 0 for a in [*t1_active, *extra_active]), reverse=True)[:9])
    assert fallback_win[1].starter_win_now_value == top9_sum


def test_analyze_windows_target_scoping() -> None:
    assets: List[Asset] = []
    rosters: List[Roster] = []
    for i in range(1, 13):
        team_assets = _core_lineup(f"s{i}", base_redraft=(13 - i) * 1000)
        assets.extend(team_assets)
        rosters.append(
            Roster(
                roster_id=i,
                team_name=f"Team {i}",
                player_ids=[a.id for a in team_assets],
                wins=13 - i,
                losses=i - 1,
                max_pf=float((13 - i) * 100 + 500),
            )
        )
    book = ValueBook(assets)
    valuations = value_all_rosters(rosters, book)
    phase = detect_season_phase({"season_type": "regular", "week": 8})

    # Config override scoped only to target_roster_id=5
    cfg_windows = {
        w.roster_id: w
        for w in analyze_league_windows(
            rosters,
            valuations,
            book,
            STANDARD_SLOTS,
            season_phase=phase,
            window_mode="rebuild",
            mode_override=None,
            target_roster_id=5,
        )
    }
    assert cfg_windows[5].diagnosed == "MIDDLE_TRAP"
    assert cfg_windows[5].effective_target == "rebuild"
    assert cfg_windows[5].target_source == "config"
    for rid, w in cfg_windows.items():
        if rid != 5:
            assert w.target_source == "auto"
            assert w.effective_target == w.diagnosed.lower()

    # Explicit override beats config for target_roster_id=5
    ovr_windows = {
        w.roster_id: w
        for w in analyze_league_windows(
            rosters,
            valuations,
            book,
            STANDARD_SLOTS,
            season_phase=phase,
            window_mode="rebuild",
            mode_override="contend",
            target_roster_id=5,
        )
    }
    assert ovr_windows[5].diagnosed == "MIDDLE_TRAP"
    assert ovr_windows[5].effective_target == "contend"
    assert ovr_windows[5].target_source == "override"
    for rid, w in ovr_windows.items():
        if rid != 5:
            assert w.target_source == "auto"

    # Explicit mode_override="auto" reverts target_roster_id=5 to live diagnosed
    auto_windows = {
        w.roster_id: w
        for w in analyze_league_windows(
            rosters,
            valuations,
            book,
            STANDARD_SLOTS,
            season_phase=phase,
            window_mode="rebuild",
            mode_override="auto",
            target_roster_id=5,
        )
    }
    assert auto_windows[5].diagnosed == "MIDDLE_TRAP"
    assert auto_windows[5].effective_target == "middle_trap"
    assert auto_windows[5].target_source == "auto"
    for rid, w in auto_windows.items():
        if rid != 5:
            assert w.target_source == "auto"


def test_analyze_windows_roster_duration_and_rb_flags() -> None:
    # Two-team league: Team 1 = CONTEND (high starters/max_pf), Team 2 = REBUILD (low starters/max_pf)
    contend_assets = [
        _player("c_qb1", "Contend QB", "QB", 6000, redraft=6000, age=26.0),
        _player("c_rb1", "Aging Contender RB", "RB", 3000, redraft=3600, age=28.0),
        _player("c_rb2", "Young RB1", "RB", 5000, redraft=5000, age=23.0),
        _player("c_wr1", "Contend WR1", "WR", 7000, redraft=7000, age=25.0),
        _player("c_wr2", "Contend WR2", "WR", 5500, redraft=5500, age=25.0),
        _player("c_te1", "Contend TE", "TE", 4000, redraft=4000, age=26.0),
        _player("c_flex", "Contend Flex", "WR", 4500, redraft=4500, age=25.0),
        _player("c_sflex", "Contend SF", "QB", 5000, redraft=5000, age=27.0),
        # Bench / IR young non-starter with +60% gap -> TRADEABLE_LIQUIDITY (INFO)
        _player("c_stash", "Young Stash WR", "WR", 3200, redraft=2000, age=22.0),
        # IR-designated valuable asset -> TRADEABLE_LIQUIDITY (INFO)
        _player("c_ir_star", "Injured Star WR", "WR", 4000, redraft=4000, age=24.0, status="Injured Reserve"),
    ]
    rebuild_assets = [
        # Non-QB starter vet with <= -20% gap -> SELL_POINTS (HIGH)
        _player("r_wr1", "Vet Starter WR", "WR", 2000, redraft=3000, age=29.0),
        # Non-QB bench vet with <= -20% gap -> SELL_POINTS (MODERATE)
        _player("r_wr_bench", "Vet Bench WR", "WR", 1500, redraft=2200, age=28.0),
        # QB vet with <= -20% gap must NOT get SELL_POINTS
        _player("r_qb1", "Vet QB", "QB", 2000, redraft=3200, age=34.0),
        # Age-27 RB worth 3000 -> RB_OFFSEASON_DECAY (offseason) / RB_WINDOW_MISMATCH (in-season)
        _player("r_rb1", "Aging Rebuilder RB", "RB", 3000, redraft=3500, age=27.0),
        # Active bench RB2 backup -> RB_CALL_OPTION (INFO)
        _player("r_rb_bkp", "Backup RB2", "RB", 900, redraft=900, age=23.0, depth_chart_order=2),
        # Taxi RB2 backup must NOT get RB_CALL_OPTION
        _player("r_rb_taxi", "Taxi RB2", "RB", 800, redraft=800, age=21.0, depth_chart_order=2),
        # Filler starters so r_wr_bench and r_rb_bkp stay on the bench
        _player("r_qb2", "Mid QB2", "QB", 2300, redraft=2300, age=25.0),
        _player("r_rb2", "Mid RB2", "RB", 1800, redraft=1800, age=24.0),
        _player("r_wr2", "Mid WR2", "WR", 2600, redraft=2600, age=23.0),
        _player("r_wr3", "Mid WR3", "WR", 2400, redraft=2400, age=23.0),
        _player("r_te1", "Mid TE", "TE", 1200, redraft=1200, age=24.0),
    ]

    all_assets = [*contend_assets, *rebuild_assets]
    book = ValueBook(all_assets)
    rosters = [
        Roster(
            roster_id=1,
            team_name="Contender",
            player_ids=[a.id for a in contend_assets],
            reserve=["c_ir_star"],
            wins=8,
            losses=0,
            max_pf=1500.0,
        ),
        Roster(
            roster_id=2,
            team_name="Rebuilder",
            player_ids=[a.id for a in rebuild_assets],
            taxi=["r_rb_taxi"],
            wins=1,
            losses=7,
            max_pf=900.0,
        ),
    ]
    valuations = value_all_rosters(rosters, book)

    # 1. Offseason check: aging RB triggers RB_OFFSEASON_DECAY (HIGH), not SELL_POINTS
    offseason = detect_season_phase({"season_type": "off"}, today=date(2026, 7, 15))
    off_by_id = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, valuations, book, STANDARD_SLOTS, season_phase=offseason)
    }
    reb_off_flags = {(f.player_id, f.kind): f for f in off_by_id[2].flags}
    assert ("r_rb1", "RB_OFFSEASON_DECAY") in reb_off_flags
    assert reb_off_flags[("r_rb1", "RB_OFFSEASON_DECAY")].severity == "HIGH"
    assert ("r_rb1", "SELL_POINTS") not in reb_off_flags

    # 2. In-season check: all expected flags, severities, exclusions, and sorting
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    peak_by_id = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, valuations, book, STANDARD_SLOTS, season_phase=peak)
    }

    contend_flags = {(f.player_id, f.kind): f for f in peak_by_id[1].flags}
    assert ("c_rb1", "RB_CLIFF_WATCH") in contend_flags
    assert contend_flags[("c_rb1", "RB_CLIFF_WATCH")].severity == "MODERATE"
    assert ("c_stash", "TRADEABLE_LIQUIDITY") in contend_flags
    assert contend_flags[("c_stash", "TRADEABLE_LIQUIDITY")].severity == "INFO"
    assert ("c_ir_star", "TRADEABLE_LIQUIDITY") in contend_flags
    assert contend_flags[("c_ir_star", "TRADEABLE_LIQUIDITY")].severity == "INFO"

    reb_flags = {(f.player_id, f.kind): f for f in peak_by_id[2].flags}
    assert ("r_rb1", "RB_WINDOW_MISMATCH") in reb_flags
    assert reb_flags[("r_rb1", "RB_WINDOW_MISMATCH")].severity == "HIGH"
    assert ("r_rb1", "SELL_POINTS") not in reb_flags
    assert ("r_rb_bkp", "RB_CALL_OPTION") in reb_flags
    assert reb_flags[("r_rb_bkp", "RB_CALL_OPTION")].severity == "INFO"
    assert ("r_rb_taxi", "RB_CALL_OPTION") not in reb_flags
    assert ("r_wr1", "SELL_POINTS") in reb_flags
    assert reb_flags[("r_wr1", "SELL_POINTS")].severity == "HIGH"
    assert ("r_wr_bench", "SELL_POINTS") in reb_flags
    assert reb_flags[("r_wr_bench", "SELL_POINTS")].severity == "MODERATE"
    assert ("r_qb1", "SELL_POINTS") not in reb_flags

    # Sorting: HIGH -> MODERATE -> INFO (and -value, name within severity)
    sev_order = {"HIGH": 0, "MODERATE": 1, "INFO": 2}
    for w in peak_by_id.values():
        keys = [(sev_order[f.severity], -f.value, f.name) for f in w.flags]
        assert keys == sorted(keys)

    # 3. Redraft league yields empty flags
    redraft_windows = analyze_league_windows(
        rosters,
        valuations,
        book,
        STANDARD_SLOTS,
        season_phase=peak,
        is_dynasty=False,
    )
    assert all(w.flags == [] for w in redraft_windows)

    # 4. players_meta enriches missing age/depth_chart_order on assets
    meta_asset = Asset(id="r_rb_meta", name="Meta RB2", position="RB", value=900, redraft_value=0)
    meta_book = ValueBook([*contend_assets, *rebuild_assets, meta_asset])
    meta_rosters = [
        rosters[0],
        rosters[1].model_copy(update={"player_ids": [*rosters[1].player_ids, "r_rb_meta"]}),
    ]
    meta_vals = value_all_rosters(meta_rosters, meta_book)
    players_meta: Dict[str, Any] = {
        "r_rb_meta": {"age": 24.0, "depth_chart_order": 2, "status": "Active"},
    }
    meta_windows = {
        w.roster_id: w
        for w in analyze_league_windows(
            meta_rosters,
            meta_vals,
            meta_book,
            STANDARD_SLOTS,
            season_phase=peak,
            players_meta=players_meta,
        )
    }
    meta_flags = {(f.player_id, f.kind): f for f in meta_windows[2].flags}
    assert ("r_rb_meta", "RB_CALL_OPTION") in meta_flags


def _pick(name: str, value: int, *, redraft_value: Optional[int] = 0) -> Asset:
    return Asset(
        id=name.lower(),
        name=name,
        kind="pick",
        position="PICK",
        value=value,
        redraft_value=redraft_value,
    )


def _window(
    effective_target: str,
    season_phase: SeasonPhase,
    *,
    diagnosed: Optional[str] = None,
    pivot_lean: Optional[str] = None,
) -> TeamWindow:
    diag = diagnosed or {"contend": "CONTEND", "rebuild": "REBUILD", "middle_trap": "MIDDLE_TRAP"}[effective_target]
    return TeamWindow(
        roster_id=1,
        team_name="My Team",
        diagnosed=diag,  # type: ignore[arg-type]
        effective_target=effective_target,  # type: ignore[arg-type]
        target_source="auto",
        pivot_lean=pivot_lean,  # type: ignore[arg-type]
        win_now_score=50.0,
        win_now_rank=5,
        future_score=50.0,
        future_rank=5,
        starter_win_now_value=20000,
        season_phase=season_phase,
    )


def _trade(
    get_assets: List[Asset],
    give_assets: List[Asset],
    *,
    is_dynasty: bool = True,
) -> TradeEvaluation:
    return TradeEvaluation(
        side_a=TradeSide(assets=get_assets, adjustment=100, secondary_adjustment=50),
        side_b=TradeSide(assets=give_assets, adjustment=0, secondary_adjustment=0),
        label_a="You get",
        label_b="You give",
        adjusted=True,
        is_dynasty=is_dynasty,
    )


def test_trade_filters_non_mutating_and_redraft_guard() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    draft_phase = detect_season_phase({"season_type": "off"}, today=date(2026, 4, 10))
    rb27 = _player("rb27", "Aging RB", "RB", 3000, redraft=3400, age=27.0)
    pick27 = _pick("2027 1st", 3500)
    vet = _player("vet", "Steady WR", "WR", 3500, redraft=3600, age=27.0)

    ev_dyn = _trade([rb27, pick27], [vet], is_dynasty=True)
    win = _window("contend", peak)
    snapshot = ev_dyn.model_dump()
    res_dyn = evaluate_trade_filters(ev_dyn, win, peak)
    assert ev_dyn.model_dump() == snapshot
    assert [f.name for f in res_dyn] == ["Duration", "RB Option Risk", "Seasonal Liquidity"]
    assert all(f.summary for f in res_dyn)

    # Redraft guard: all three filters return N/A
    ev_redraft = _trade([rb27, pick27], [vet], is_dynasty=False)
    res_redraft = evaluate_trade_filters(ev_redraft, win, peak)
    assert [f.name for f in res_redraft] == ["Duration", "RB Option Risk", "Seasonal Liquidity"]
    assert all(f.signal == "N/A" and f.summary for f in res_redraft)

    # team_window=None in dynasty: Duration -> N/A, RB & Seasonal still evaluate
    vet2 = _player("vet2", "Steady WR 2", "WR", 3000, redraft=3200, age=28.0)
    res_no_win_off = evaluate_trade_filters(_trade([pick27, rb27], [vet, vet2]), None, draft_phase)
    by_name_off = {f.name: f for f in res_no_win_off}
    assert by_name_off["Duration"].signal == "N/A"
    assert by_name_off["RB Option Risk"].signal == "MISMATCH"
    assert by_name_off["Seasonal Liquidity"].signal == "HEADWIND"

    # team_window=None in-season: age >= 28 RB -> CAUTION, age 26-27 RB -> NEUTRAL
    rb28 = _player("rb28", "Cliff RB", "RB", 3000, redraft=3400, age=28.0)
    by_name_28 = {f.name: f for f in evaluate_trade_filters(_trade([rb28], [vet]), None, peak)}
    assert by_name_28["Duration"].signal == "N/A"
    assert by_name_28["RB Option Risk"].signal == "CAUTION"

    by_name_27 = {f.name: f for f in evaluate_trade_filters(_trade([rb27], [vet]), None, peak)}
    assert by_name_27["Duration"].signal == "N/A"
    assert by_name_27["RB Option Risk"].signal == "NEUTRAL"


def test_trade_filters_duration_by_window_and_missing_redraft() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    contend_win = _window("contend", peak)
    rebuild_win = _window("rebuild", peak)
    mid_win = _window("middle_trap", peak, pivot_lean="PIVOT_CONTEND")

    win_now_vet = _player("v1", "Win Now WR", "WR", 3000, redraft=4200, age=29.0)
    young_wr = _player("y1", "Young WR", "WR", 4500, redraft=2500, age=22.0)
    pick27 = _pick("2027 1st", 3500)
    small_vet_a = _player("sa", "Small A", "WR", 2200, redraft=2400, age=26.0)
    small_vet_b = _player("sb", "Small B", "WR", 2000, redraft=2000, age=26.0)

    # Contender: buying win-now points >= 1000 -> ALIGNED
    f_c_buy = evaluate_trade_filters(_trade([win_now_vet], [young_wr]), contend_win, peak)[0]
    assert f_c_buy.signal == "ALIGNED"

    # Contender: selling points <= -1000 for picks (net_future > 0) -> MISMATCH
    f_c_sell = evaluate_trade_filters(_trade([pick27], [win_now_vet]), contend_win, peak)[0]
    assert f_c_sell.signal == "MISMATCH"

    # Contender: shift < 1000 -> NEUTRAL
    f_c_small = evaluate_trade_filters(_trade([small_vet_a], [small_vet_b]), contend_win, peak)[0]
    assert f_c_small.signal == "NEUTRAL"

    # Rebuilder: buying future >= 1000 with net_win_now <= 0 -> ALIGNED
    f_r_buy_fut = evaluate_trade_filters(_trade([pick27], [win_now_vet]), rebuild_win, peak)[0]
    assert f_r_buy_fut.signal == "ALIGNED"

    # Rebuilder: buying points >= 1000 while losing future (< 0) -> MISMATCH
    f_r_buy_pts = evaluate_trade_filters(_trade([win_now_vet], [pick27]), rebuild_win, peak)[0]
    assert f_r_buy_pts.signal == "MISMATCH"

    # Rebuilder: buying points >= 1000 with net_future >= 0 -> CAUTION
    vet_high_dyn = _player("vhd", "Prime Vet WR", "WR", 5000, redraft=4500, age=26.0)
    cheap_vet = _player("cv", "Cheap Vet WR", "WR", 1500, redraft=1500, age=29.0)
    f_r_caution = evaluate_trade_filters(_trade([vet_high_dyn], [cheap_vet]), rebuild_win, peak)[0]
    assert f_r_caution.signal == "CAUTION"

    # Rebuilder: small shift -> NEUTRAL
    f_r_small = evaluate_trade_filters(_trade([small_vet_a], [small_vet_b]), rebuild_win, peak)[0]
    assert f_r_small.signal == "NEUTRAL"

    # Contender losing >= 1000 win-now with net_future <= 0 -> MISMATCH (not NEUTRAL)
    big_redraft_vet = _player("brv", "Big Redraft Vet", "WR", 4000, redraft=4200, age=28.0)
    mid_redraft_vet = _player("mrv", "Mid Redraft Vet", "WR", 2000, redraft=2000, age=25.0)
    f_c_loss_only = evaluate_trade_filters(_trade([mid_redraft_vet], [big_redraft_vet]), contend_win, peak)[0]
    assert f_c_loss_only.signal == "MISMATCH"
    assert "minimal" not in f_c_loss_only.summary.lower()

    # Rebuilder losing >= 1000 future equity with net_win_now < 1000 -> MISMATCH (not NEUTRAL)
    scrub = _player("scb", "Scrub Vet", "WR", 500, redraft=800, age=30.0)
    f_r_fut_loss = evaluate_trade_filters(_trade([scrub], [pick27]), rebuild_win, peak)[0]
    assert f_r_fut_loss.signal == "MISMATCH"
    assert "minimal" not in f_r_fut_loss.summary.lower()

    # Middle trap: meaningful shift -> ALIGNED / CAUTION / MISMATCH respecting pivot_lean
    mid_rebuild_win = _window("middle_trap", peak, pivot_lean="PIVOT_REBUILD")
    # Adding both win-now and future (young starter) -> ALIGNED
    young_starter = _player("ys", "Young Starter", "WR", 6000, redraft=4800, age=23.0)
    f_m_both = evaluate_trade_filters(_trade([young_starter], [cheap_vet]), mid_win, peak)[0]
    assert f_m_both.signal == "ALIGNED"

    # Pushing toward contend: CAUTION on PIVOT_CONTEND, MISMATCH on PIVOT_REBUILD
    f_m_contend = evaluate_trade_filters(_trade([win_now_vet], [pick27]), mid_win, peak)[0]
    assert f_m_contend.signal == "CAUTION"
    assert "contend" in f_m_contend.summary.lower()
    assert evaluate_trade_filters(_trade([win_now_vet], [pick27]), mid_rebuild_win, peak)[0].signal == "MISMATCH"

    # Pushing toward rebuild: MISMATCH on PIVOT_CONTEND, CAUTION on PIVOT_REBUILD
    f_m_rebuild = evaluate_trade_filters(_trade([pick27], [win_now_vet]), mid_win, peak)[0]
    assert f_m_rebuild.signal == "MISMATCH"
    f_m_reb_aligned = evaluate_trade_filters(_trade([pick27], [win_now_vet]), mid_rebuild_win, peak)[0]
    assert f_m_reb_aligned.signal == "CAUTION"
    assert "rebuild" in f_m_reb_aligned.summary.lower()

    # Pure loss without offsetting gain -> MISMATCH
    assert evaluate_trade_filters(_trade([mid_redraft_vet], [big_redraft_vet]), mid_win, peak)[0].signal == "MISMATCH"

    f_m_small = evaluate_trade_filters(_trade([small_vet_a], [small_vet_b]), mid_win, peak)[0]
    assert f_m_small.signal == "NEUTRAL"


def test_trade_filters_missing_redraft_rookie_vs_pick() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    contend_win = _window("contend", peak)
    rebuild_win = _window("rebuild", peak)

    rookie = Asset(
        id="rk1",
        name="Unredrafted Rookie",
        kind="player",
        position="WR",
        value=4000,
        redraft_value=None,
        age=21.0,
    )
    pick27 = _pick("2027 1st", 3000, redraft_value=0)
    depth = Asset(
        id="dp1",
        name="Depth Vet",
        kind="player",
        position="WR",
        value=500,
        redraft_value=500,
        age=27.0,
    )

    # Buying rookie (redraft=None, val=4000) + 2027 1st (3000) for depth (redraft=500):
    # - rookie excluded from win-now (not treated as 4000 fallback) -> net_win_now == -500
    # - rookie name recorded in details
    # - both rookie and pick (+7000) counted in net_future
    ev = _trade([rookie, pick27], [depth])
    dur_contend = evaluate_trade_filters(ev, contend_win, peak)[0]
    assert dur_contend.signal == "NEUTRAL"
    joined_details = " ".join(dur_contend.details)
    assert "Unredrafted Rookie" in joined_details
    assert "+7,000" in joined_details or "+7000" in joined_details
    assert "-500" in joined_details

    dur_rebuild = evaluate_trade_filters(ev, rebuild_win, peak)[0]
    assert dur_rebuild.signal == "ALIGNED"
    assert "Unredrafted Rookie" in " ".join(dur_rebuild.details)

    # Checked against a starter vet (redraft_value=2000): still lists rookie in details and counts +4000 future
    vet = _player("vet2k", "Starter Vet", "WR", 2000, redraft=2000, age=28.0)
    ev_vs_vet = _trade([rookie], [vet])
    dur_vs_vet_reb = evaluate_trade_filters(ev_vs_vet, rebuild_win, peak)[0]
    assert dur_vs_vet_reb.signal == "ALIGNED"
    assert "Unredrafted Rookie" in " ".join(dur_vs_vet_reb.details)
    assert "+4,000" in " ".join(dur_vs_vet_reb.details) or "+4000" in " ".join(dur_vs_vet_reb.details)


def test_trade_filters_rb_option_risk() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    off_draft = detect_season_phase({"season_type": "off"}, today=date(2026, 4, 10))
    off_quiet = detect_season_phase({"season_type": "off"}, today=date(2026, 7, 10))

    contend_peak = _window("contend", peak)
    rebuild_peak = _window("rebuild", peak)
    middle_peak = _window("middle_trap", peak, pivot_lean="PIVOT_CONTEND")
    contend_off_draft = _window("contend", off_draft)
    contend_off_quiet = _window("contend", off_quiet)

    rb26 = _player("rb26", "Prime RB26", "RB", 3000, redraft=3300, age=26.0)
    rb27 = _player("rb27", "Aging RB27", "RB", 3000, redraft=3400, age=27.0)
    rb28 = _player("rb28", "Cliff RB28", "RB", 3000, redraft=3500, age=28.0)
    rb2_bkp = _player("rb_bkp", "Backup RB2", "RB", 900, redraft=900, age=23.0, depth_chart_order=2)
    wr = _player("wr1", "Comparable WR", "WR", 3000, redraft=3000, age=24.0)
    wr_other = _player("wr2", "Other WR", "WR", 3000, redraft=3000, age=25.0)

    # Acquiring age-27 RB in offseason_draft -> MISMATCH
    assert evaluate_trade_filters(_trade([rb27], [wr]), contend_off_draft, off_draft)[1].signal == "MISMATCH"
    # Acquiring age-27 RB in-season while rebuilding -> MISMATCH
    assert evaluate_trade_filters(_trade([rb27], [wr]), rebuild_peak, peak)[1].signal == "MISMATCH"
    # Acquiring age-26 RB in-season while contending -> ALIGNED; age-28 -> CAUTION
    assert evaluate_trade_filters(_trade([rb26], [wr]), contend_peak, peak)[1].signal == "ALIGNED"
    assert evaluate_trade_filters(_trade([rb28], [wr]), contend_peak, peak)[1].signal == "CAUTION"
    # Middle trap in-season follows pivot_lean for RB option risk
    middle_rebuild_peak = _window("middle_trap", peak, pivot_lean="PIVOT_REBUILD")
    assert evaluate_trade_filters(_trade([rb26], [wr]), middle_peak, peak)[1].signal == "ALIGNED"
    assert evaluate_trade_filters(_trade([rb28], [wr]), middle_peak, peak)[1].signal == "CAUTION"
    assert evaluate_trade_filters(_trade([rb27], [wr]), middle_rebuild_peak, peak)[1].signal == "MISMATCH"
    assert evaluate_trade_filters(_trade([wr], [rb27]), middle_rebuild_peak, peak)[1].signal == "TAILWIND"
    # Selling age-27 RB in offseason_quiet or while rebuilding -> TAILWIND
    assert evaluate_trade_filters(_trade([wr], [rb27]), contend_off_quiet, off_quiet)[1].signal == "TAILWIND"
    assert evaluate_trade_filters(_trade([wr], [rb27]), rebuild_peak, peak)[1].signal == "TAILWIND"
    # Acquiring only cheap RB2 backup -> ALIGNED
    assert evaluate_trade_filters(_trade([rb2_bkp], [wr]), rebuild_peak, peak)[1].signal == "ALIGNED"
    # Pure WR swap -> NEUTRAL
    assert evaluate_trade_filters(_trade([wr], [wr_other]), contend_peak, peak)[1].signal == "NEUTRAL"


def test_trade_filters_seasonal_liquidity() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    off_draft = detect_season_phase({"season_type": "off"}, today=date(2026, 4, 10))
    early = detect_season_phase({"season_type": "regular", "week": 2})
    playoffs = detect_season_phase({"season_type": "regular", "week": 15})
    off_quiet = detect_season_phase({"season_type": "off"}, today=date(2026, 7, 10))

    healthy_vet = _player("hvet", "Healthy Vet", "WR", 3500, redraft=3800, age=28.0)
    proven_vet = _player("pvet", "Proven Vet", "WR", 3500, redraft=3600, age=27.0)
    ir_star = _player("irstar", "Injured Star", "WR", 5000, redraft=1200, age=25.0, injury_status="IR")
    pick27 = _pick("2027 1st", 3500)
    pick_small = _pick("2027 3rd", 1000)
    small_vet = _player("svet", "Small Vet", "WR", 1200, redraft=1300, age=28.0)

    # in_season_peak (Oct-Nov): sell healthy vet for 2027 1st + IR star -> TAILWIND; reverse -> CAUTION
    assert (
        evaluate_trade_filters(_trade([pick27, ir_star], [healthy_vet]), _window("rebuild", peak), peak)[2].signal
        == "TAILWIND"
    )
    assert (
        evaluate_trade_filters(_trade([healthy_vet], [pick27, ir_star]), _window("contend", peak), peak)[2].signal
        == "CAUTION"
    )
    # Below 1500 threshold -> NEUTRAL
    assert (
        evaluate_trade_filters(_trade([pick_small], [small_vet]), _window("contend", peak), peak)[2].signal
        == "NEUTRAL"
    )

    # offseason_draft (Mar-May): sell 2027 1st for proven vet -> TAILWIND; reverse -> HEADWIND
    assert (
        evaluate_trade_filters(_trade([proven_vet], [pick27]), _window("contend", off_draft), off_draft)[2].signal
        == "TAILWIND"
    )
    assert (
        evaluate_trade_filters(_trade([pick27], [proven_vet]), _window("rebuild", off_draft), off_draft)[2].signal
        == "HEADWIND"
    )
    assert (
        evaluate_trade_filters(_trade([pick_small], [small_vet]), _window("rebuild", off_draft), off_draft)[2].signal
        == "NEUTRAL"
    )

    # Other phases always NEUTRAL
    for phase in (early, playoffs, off_quiet):
        assert (
            evaluate_trade_filters(_trade([pick27], [proven_vet]), _window("contend", phase), phase)[2].signal
            == "NEUTRAL"
        )
        assert (
            evaluate_trade_filters(_trade([proven_vet], [pick27]), _window("contend", phase), phase)[2].signal
            == "NEUTRAL"
        )


def test_trade_filters_seasonal_questionable_and_suspended_players() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    healthy_vet = _player("hvet", "Healthy Vet", "WR", 3500, redraft=3800, age=28.0)
    q_star = _player("qstar", "Questionable Star", "WR", 5000, redraft=5000, age=26.0, injury_status="Questionable")
    q_vet = _player("qvet", "Questionable Vet", "WR", 3500, redraft=3800, age=28.0, injury_status="Questionable")
    sus_star = _player("sstar", "Suspended Star", "WR", 4000, redraft=4000, age=25.0, injury_status="Suspended")
    out_star = _player("ostar", "Out Star", "WR", 3500, redraft=2500, age=25.0, injury_status="Out")
    pick27 = _pick("2027 1st", 3500)

    # Questionable star is NOT a discounted injured star (must be NEUTRAL, not TAILWIND)
    assert (
        evaluate_trade_filters(_trade([q_star], [healthy_vet]), _window("rebuild", peak), peak)[2].signal
        == "NEUTRAL"
    )
    # Suspended player is NOT a discounted injured star
    assert (
        evaluate_trade_filters(_trade([sus_star], [healthy_vet]), _window("rebuild", peak), peak)[2].signal
        == "NEUTRAL"
    )
    # Mid-week Questionable vet still counts as active vet points when sold for a 1st (and vice versa)
    assert (
        evaluate_trade_filters(_trade([pick27], [q_vet]), _window("rebuild", peak), peak)[2].signal
        == "TAILWIND"
    )
    assert (
        evaluate_trade_filters(_trade([q_vet], [pick27]), _window("contend", peak), peak)[2].signal
        == "CAUTION"
    )
    # Out star DOES count as a serious injury absence
    assert (
        evaluate_trade_filters(_trade([out_star], [healthy_vet]), _window("rebuild", peak), peak)[2].signal
        == "TAILWIND"
    )


def test_analyze_windows_middle_trap_flags_follow_pivot_lean() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    positions = ["QB", "WR"]
    assets: List[Asset] = []
    rosters: List[Roster] = []
    ledger: List[TeamPicks] = []

    vet_cont = _player("vet_c", "Middle Vet C", "WR", 1800, redraft=3200, age=29.0)
    stash_cont = _player("sth_c", "Middle Stash C", "WR", 3500, redraft=1200, age=21.0)
    vet_reb = _player("vet_r", "Middle Vet R", "WR", 1800, redraft=3200, age=29.0)
    stash_reb = _player("sth_r", "Middle Stash R", "WR", 3500, redraft=1200, age=21.0)
    assets.extend([vet_cont, stash_cont, vet_reb, stash_reb])

    for i in range(1, 13):
        qb_val = 10000 - i * 500
        qb = _player(f"qb{i}", f"QB {i}", "QB", qb_val, redraft=qb_val, age=26.0)
        assets.append(qb)
        if i == 4:
            pids = [qb.id, vet_cont.id, stash_cont.id]
            pick_val = 7000
        elif i == 8:
            pids = [qb.id, vet_reb.id, stash_reb.id]
            pick_val = 1000
        else:
            wr = _player(f"wr{i}", f"WR {i}", "WR", 4000, redraft=4000 - i * 100, age=25.0)
            assets.append(wr)
            pids = [qb.id, wr.id]
            pick_val = 3000
        rosters.append(Roster(roster_id=i, team_name=f"Team {i}", player_ids=pids, max_pf=2000.0 - i * 80))
        ledger.append(
            TeamPicks(
                roster_id=i,
                team_name=f"Team {i}",
                picks=[FuturePick(season="2027", round=1, original_roster_id=i, value=pick_val)],
            )
        )

    book = ValueBook(assets)
    vals = value_all_rosters(rosters, book)
    windows = analyze_league_windows(
        rosters, vals, book, positions, season_phase=peak, pick_ledger=ledger, is_dynasty=True
    )
    by_id = {w.roster_id: w for w in windows}

    w4 = by_id[4]
    assert w4.diagnosed == "MIDDLE_TRAP"
    assert w4.pivot_lean == "PIVOT_CONTEND"
    assert {f.kind for f in w4.flags} == {"TRADEABLE_LIQUIDITY"}

    w8 = by_id[8]
    assert w8.diagnosed == "MIDDLE_TRAP"
    assert w8.pivot_lean == "PIVOT_REBUILD"
    kinds8 = {f.kind for f in w8.flags}
    assert "SELL_POINTS" in kinds8
    assert "TRADEABLE_LIQUIDITY" not in kinds8


def test_analyze_windows_ignores_unredrafted_rookie_when_book_has_redraft() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    positions = ["WR"]

    rookie = Asset(id="rk", name="Unredrafted Rookie", kind="player", position="WR", value=6000, redraft_value=None, age=21.0)
    vet_low = _player("vl", "Low Vet", "WR", 500, redraft=500, age=28.0)
    starter_a = _player("sa", "Starter A", "WR", 4000, redraft=4000, age=26.0)
    starter_b = _player("sb", "Starter B", "WR", 2000, redraft=2000, age=27.0)

    book = ValueBook([rookie, vet_low, starter_a, starter_b])
    r1 = Roster(roster_id=1, team_name="Rebuilder", player_ids=["rk", "vl"])
    r2 = Roster(roster_id=2, team_name="Contender", player_ids=["sa"])
    r3 = Roster(roster_id=3, team_name="Middle", player_ids=["sb"])
    rosters = [r1, r2, r3]
    vals = value_all_rosters(rosters, book)

    windows = analyze_league_windows(rosters, vals, book, positions, season_phase=peak)
    by_id = {w.roster_id: w for w in windows}
    assert by_id[1].starter_win_now_value == 500
    assert by_id[1].diagnosed == "REBUILD"

    # All-dynasty book (no redraft_value anywhere) still falls back to asset.value
    dyn_only_book = ValueBook([
        _player("d1", "Dyn 1", "WR", 6000, redraft=None),
        _player("d2", "Dyn 2", "WR", 2000, redraft=None),
    ])
    dr1 = Roster(roster_id=1, team_name="D1", player_ids=["d1"])
    dr2 = Roster(roster_id=2, team_name="D2", player_ids=["d2"])
    d_wins = analyze_league_windows([dr1, dr2], value_all_rosters([dr1, dr2], dyn_only_book), dyn_only_book, positions, season_phase=peak)
    assert {w.roster_id: w.starter_win_now_value for w in d_wins} == {1: 6000, 2: 2000}


def test_trade_filters_seasonal_mixed_two_sided_net_vet_shift() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 8})
    off_draft = detect_season_phase({"season_type": "off"}, today=date(2026, 4, 10))

    vet_big = _player("vbig", "Big Vet", "WR", 4500, redraft=4800, age=28.0)
    vet_mid = _player("vmid", "Mid Vet", "WR", 3500, redraft=3600, age=27.0)
    vet_small = _player("vsm", "Small Vet", "WR", 2500, redraft=2800, age=27.0)
    vet_tiny = _player("vtiny", "Tiny Vet", "WR", 2000, redraft=2500, age=27.0)
    pick_1st = _pick("2027 1st", 3500)
    pick_2nd = _pick("2027 2nd", 1500)

    # in_season_peak mixed trade: gaining discounted net +2000 AND gaining net vets +2000 -> NEUTRAL
    # (gross vets_give=2500 >= 1500, but net vets_give - vets_get = -2000)
    ev_peak_mixed_neutral = _trade([vet_big, pick_1st], [vet_small, pick_2nd])
    assert evaluate_trade_filters(ev_peak_mixed_neutral, _window("rebuild", peak), peak)[2].signal == "NEUTRAL"

    # in_season_peak mixed trade with >= 1500 net shift on both discounted and vets -> TAILWIND / CAUTION
    ev_peak_mixed_tailwind = _trade([vet_small, pick_1st], [vet_big, pick_2nd])
    assert evaluate_trade_filters(ev_peak_mixed_tailwind, _window("rebuild", peak), peak)[2].signal == "TAILWIND"
    ev_peak_mixed_caution = _trade([vet_big, pick_2nd], [vet_small, pick_1st])
    assert evaluate_trade_filters(ev_peak_mixed_caution, _window("contend", peak), peak)[2].signal == "CAUTION"

    # offseason_draft mixed trade: net picks_give - picks_get = +2000, gross vets_get=3500 >= 1500,
    # but net vets_get - vets_give = -1000 -> NEUTRAL (not TAILWIND)
    ev_off_mixed_neutral = _trade([vet_mid, pick_2nd], [vet_big, pick_1st])
    assert evaluate_trade_filters(ev_off_mixed_neutral, _window("contend", off_draft), off_draft)[2].signal == "NEUTRAL"

    # offseason_draft mixed trade with >= 1500 net shift on both picks and vets -> TAILWIND / HEADWIND
    ev_off_mixed_tailwind = _trade([vet_big, pick_2nd], [vet_tiny, pick_1st])
    assert evaluate_trade_filters(ev_off_mixed_tailwind, _window("contend", off_draft), off_draft)[2].signal == "TAILWIND"
    ev_off_mixed_headwind = _trade([vet_tiny, pick_1st], [vet_big, pick_2nd])
    assert evaluate_trade_filters(ev_off_mixed_headwind, _window("rebuild", off_draft), off_draft)[2].signal == "HEADWIND"


def _tb_filter(
    evaluation: TradeEvaluation,
    team_window: Optional[TeamWindow],
    season_phase: SeasonPhase,
    draft_order: Optional[DraftOrderRules],
    non_playoff_roster_ids: Optional[set[int]],
    next_season: Optional[str],
    *,
    give_first_origins: Optional[set[int]] = None,
    get_first_origins: Optional[set[int]] = None,
):
    filters = evaluate_trade_filters(
        evaluation,
        team_window,
        season_phase,
        draft_order=draft_order,
        non_playoff_roster_ids=non_playoff_roster_ids,
        next_season=next_season,
        give_first_origins=give_first_origins,
        get_first_origins=get_first_origins,
    )
    return next((f for f in filters if f.name == "Toilet Bowl"), None)


def test_assess_toilet_bowl_incentive_signals_and_reacquired_first() -> None:
    rosters = [
        Roster(roster_id=1, team_name="Alpha"),
        Roster(roster_id=2, team_name="Beta"),
        Roster(roster_id=3, team_name="Gamma"),
        Roster(roster_id=4, team_name="Delta"),
    ]
    sim = [
        StandingProjection(
            roster_id=1, team_name="Alpha", exp_wins=10.0, playoff_odds=0.95,
            draft_slot=4.0, later_draft_slot=4.0, lottery_odds_101=0.0,
        ),
        StandingProjection(
            roster_id=2, team_name="Beta", exp_wins=8.0, playoff_odds=0.75,
            draft_slot=3.0, later_draft_slot=3.0, lottery_odds_101=0.0,
        ),
        StandingProjection(
            roster_id=3, team_name="Gamma", exp_wins=5.0, playoff_odds=0.05,
            draft_slot=1.4, later_draft_slot=2.0, lottery_odds_101=0.60,
        ),
        StandingProjection(
            roster_id=4, team_name="Delta", exp_wins=3.0, playoff_odds=0.01,
            draft_slot=1.6, later_draft_slot=1.0, lottery_odds_101=0.40,
        ),
    ]
    lottery_rules = DraftOrderRules(
        round1_mode="toilet_bowl_lottery",
        lottery_weights=[20, 10],
        toilet_bowl_advances="winner",
    )
    book = ValueBook([_pick("2027 1st", 3500)])
    ranks = {1: 1, 2: 2, 3: 3, 4: 4}

    # Team 3 traded away 2027 1st to Team 2 and later re-acquired it; Team 4 traded 2027 1st to Team 1.
    traded = [
        {"season": "2027", "round": 1, "roster_id": 3, "owner_id": 2},
        {"season": "2027", "round": 1, "roster_id": 4, "owner_id": 1},
        {"season": "2027", "round": 1, "roster_id": 3, "owner_id": 3},
    ]
    ledger = pick_ledger(rosters, traded, book, ranks, seasons=["2027"], rounds=1)

    # 1. reverse_standings / None -> None
    assert assess_toilet_bowl_incentive(1, rosters, sim, ledger, DraftOrderRules(), next_season="2027") is None
    assert assess_toilet_bowl_incentive(1, rosters, sim, ledger, None, next_season="2027") is None

    # 2. Pre-Week-1 empty sim -> clean inactive ToiletBowlIncentive without crashing
    pre_inc = assess_toilet_bowl_incentive(3, rosters, [], ledger, lottery_rules, next_season="2027")
    assert pre_inc is not None and not pre_inc.active and pre_inc.owns_own_first
    # Pre-week-1 records are all zero, so no held 1st (Alpha holds Delta's) is called non-playoff.
    pre_po = assess_toilet_bowl_incentive(1, rosters, [], ledger, lottery_rules, next_season="2027")
    assert pre_po is not None and pre_po.other_non_playoff_firsts == []

    # 3. WIN_TOILET_BOWL when playoff_odds < 0.50 and owns own 1st (even after re-acquiring via last trade row)
    inc = assess_toilet_bowl_incentive(3, rosters, sim, ledger, lottery_rules, next_season="2027")
    assert inc is not None
    assert inc.active and inc.owns_own_first and inc.signal == "WIN_TOILET_BOWL"
    assert inc.own_first_owner is None
    assert inc.expected_r1_slot == 1.4 and inc.odds_101 == 0.60 and inc.expected_later_slot == 2.0

    # 4. NO_OWN_FIRST names own_first_owner when traded away
    inc_no = assess_toilet_bowl_incentive(4, rosters, sim, ledger, lottery_rules, next_season="2027")
    assert inc_no is not None
    assert inc_no.active and not inc_no.owns_own_first and inc_no.signal == "NO_OWN_FIRST"
    assert inc_no.own_first_owner == "Alpha"

    # 5. PLAYOFF_BOUND lists other_non_playoff_firsts owned
    inc_po = assess_toilet_bowl_incentive(1, rosters, sim, ledger, lottery_rules, next_season="2027")
    assert inc_po is not None
    assert not inc_po.active and inc_po.signal == "PLAYOFF_BOUND"
    assert inc_po.other_non_playoff_firsts == ["Delta"]

    # 6. Loser-advances rule mentions losing advancing in summary
    loser_rules = DraftOrderRules(
        round1_mode="toilet_bowl_lottery",
        lottery_weights=[20, 10],
        toilet_bowl_advances="loser",
    )
    inc_loser = assess_toilet_bowl_incentive(3, rosters, sim, ledger, loser_rules, next_season="2027")
    assert inc_loser is not None and "los" in inc_loser.summary.lower()


def test_analyze_league_windows_toilet_bowl_and_sell_points_copy() -> None:
    peak = detect_season_phase({"season_type": "regular", "week": 13})
    off_draft = detect_season_phase({"season_type": "off"}, today=date(2026, 4, 10))
    positions = ["QB", "WR"]

    # Team 4 is REBUILD with a win-now WR (high redraft vs dynasty -> SELL_POINTS)
    assets: List[Asset] = []
    rosters: List[Roster] = []
    for i in range(1, 5):
        qb = _player(f"qb{i}", f"QB {i}", "QB", 9000 - i * 1500, redraft=9000 - i * 1500, age=26.0)
        wr_val = 2000 if i == 4 else 6000 - i * 500
        wr_redraft = 4200 if i == 4 else 6000 - i * 500
        wr = _player(f"wr{i}", f"WR {i}", "WR", wr_val, redraft=wr_redraft, age=29.0)
        assets.extend([qb, wr])
        rosters.append(Roster(roster_id=i, team_name=f"Team {i}", player_ids=[qb.id, wr.id], max_pf=1500.0 - i * 100))

    book = ValueBook(assets + [_pick("2027 1st", 3500)])
    vals = value_all_rosters(rosters, book)
    sim = [
        StandingProjection(roster_id=1, team_name="Team 1", exp_wins=11.0, playoff_odds=0.98, draft_slot=4.0, later_draft_slot=4.0, lottery_odds_101=0.0),
        StandingProjection(roster_id=2, team_name="Team 2", exp_wins=9.0, playoff_odds=0.80, draft_slot=3.0, later_draft_slot=3.0, lottery_odds_101=0.0),
        StandingProjection(roster_id=3, team_name="Team 3", exp_wins=5.0, playoff_odds=0.05, draft_slot=1.4, later_draft_slot=2.0, lottery_odds_101=0.60),
        StandingProjection(roster_id=4, team_name="Team 4", exp_wins=3.0, playoff_odds=0.01, draft_slot=1.6, later_draft_slot=1.0, lottery_odds_101=0.40),
    ]
    lottery_rules = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10])
    ledger = pick_ledger(rosters, [], book, {1: 1, 2: 2, 3: 3, 4: 4}, seasons=["2027"], rounds=1)

    baseline = {
        w.roster_id: w
        for w in analyze_league_windows(rosters, vals, book, positions, season_phase=peak, pick_ledger=ledger)
    }
    tb_wins = {
        w.roster_id: w
        for w in analyze_league_windows(
            rosters, vals, book, positions,
            season_phase=peak, pick_ledger=ledger,
            draft_order=lottery_rules, season_sim=sim, next_season="2027",
        )
    }
    assert tb_wins[4].diagnosed == baseline[4].diagnosed == "REBUILD"
    assert tb_wins[4].toilet_bowl is not None and tb_wins[4].toilet_bowl.signal == "WIN_TOILET_BOWL"
    sell_flags = [f for f in tb_wins[4].flags if f.kind == "SELL_POINTS"]
    assert sell_flags and "toilet bowl" in sell_flags[0].reason.lower()

    off_wins = {
        w.roster_id: w
        for w in analyze_league_windows(
            rosters, vals, book, positions,
            season_phase=off_draft, pick_ledger=ledger,
            draft_order=lottery_rules, season_sim=sim, next_season="2027",
        )
    }
    off_sell_flags = [f for f in off_wins[4].flags if f.kind == "SELL_POINTS"]
    assert off_sell_flags and "toilet bowl" not in off_sell_flags[0].reason.lower()


def test_evaluate_trade_filters_toilet_bowl_scenarios() -> None:
    phase_wk13 = detect_season_phase({"season_type": "regular", "week": 13})
    lottery_rules = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10])
    loser_rules = DraftOrderRules(
        round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10], toilet_bowl_advances="loser"
    )

    win_tb_window = TeamWindow(
        roster_id=3,
        team_name="Gamma",
        diagnosed="REBUILD",
        effective_target="rebuild",
        target_source="auto",
        win_now_score=25.0,
        win_now_rank=9,
        future_score=50.0,
        future_rank=6,
        starter_win_now_value=12000,
        season_phase=phase_wk13,
        toilet_bowl=ToiletBowlIncentive(
            active=True, owns_own_first=True, signal="WIN_TOILET_BOWL",
            expected_r1_slot=1.4, odds_101=0.60, expected_later_slot=2.0,
            summary="Win toilet bowl for 1.01 odds.",
        ),
    )
    no_first_window = win_tb_window.model_copy(
        update={
            "roster_id": 4,
            "team_name": "Delta",
            "toilet_bowl": ToiletBowlIncentive(
                active=True, owns_own_first=False, own_first_owner="Alpha", signal="NO_OWN_FIRST",
                expected_r1_slot=1.6, odds_101=0.40, expected_later_slot=1.0,
                summary="Own 1st belongs to Alpha.",
            ),
        }
    )
    playoff_window = TeamWindow(
        roster_id=1,
        team_name="Alpha",
        diagnosed="CONTEND",
        effective_target="contend",
        target_source="auto",
        win_now_score=90.0,
        win_now_rank=1,
        future_score=80.0,
        future_rank=2,
        starter_win_now_value=35000,
        season_phase=phase_wk13,
        toilet_bowl=ToiletBowlIncentive(
            active=False, owns_own_first=True, signal="PLAYOFF_BOUND",
            expected_r1_slot=4.0, odds_101=0.0, expected_later_slot=4.0,
            summary="Playoff-bound.",
        ),
    )

    rudolph = _player("rud", "Mason Rudolph", "QB", 300, redraft=700, age=29.0)
    vet_pts = _player("vpts", "Veteran Scorer", "WR", 2200, redraft=3200, age=28.0)
    pick_312 = Asset(id="2027 pick 3.12", name="2027 Pick 3.12", kind="pick", position="PICK", value=350, redraft_value=0)
    pick_2nd = Asset(id="2027 2", name="2027 2nd", kind="pick", position="PICK", value=1800, redraft_value=0)
    pick_1st_early = Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=4500, redraft_value=0)
    pick_1st_late = Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=3000, redraft_value=0)
    young_wr = _player("ywr", "Young WR", "WR", 4500, redraft=2500, age=22.0)

    # Default / reverse_standings omits Toilet Bowl filter
    assert _tb_filter(_trade([rudolph], [pick_312]), win_tb_window, phase_wk13, DraftOrderRules(), {3, 4}, "2027") is None

    # Rental QB (win-now > 0) for late 3rd while WIN_TOILET_BOWL -> TAILWIND
    f_tail = _tb_filter(_trade([rudolph], [pick_312]), win_tb_window, phase_wk13, lottery_rules, {3, 4}, "2027")
    assert f_tail is not None and f_tail.name == "Toilet Bowl" and f_tail.signal == "TAILWIND"

    # Giving up 2nd for points while WIN_TOILET_BOWL -> CAUTION
    f_caut = _tb_filter(_trade([vet_pts], [pick_2nd]), win_tb_window, phase_wk13, lottery_rules, {3, 4}, "2027")
    assert f_caut is not None and f_caut.signal == "CAUTION"

    # Giving up expensive non-pick dynasty core player (value >= 2000, no picks) for short-term points -> CAUTION
    core_wr = _player("cwr", "Core Young WR", "WR", 6000, redraft=2000, age=22.0)
    win_now_qb = _player("wnqb", "Win-Now QB", "QB", 4500, redraft=5500, age=31.0)
    f_core = _tb_filter(_trade([win_now_qb], [core_wr]), win_tb_window, phase_wk13, lottery_rules, {3, 4}, "2027")
    assert f_core is not None and f_core.signal == "CAUTION"
    assert "equity" in f_core.summary.lower() and "1st/2nd" not in f_core.summary

    # Giving up combined non-pick players >= 2500 (no single >= 2000) for points -> CAUTION
    mid_a = _player("ma", "Mid Stash A", "WR", 1300, redraft=800, age=23.0)
    mid_b = _player("mb", "Mid Stash B", "RB", 1300, redraft=800, age=23.0)
    f_sum = _tb_filter(_trade([vet_pts], [mid_a, mid_b]), win_tb_window, phase_wk13, lottery_rules, {3, 4}, "2027")
    assert f_sum is not None and f_sum.signal == "CAUTION"

    # Giving up cheap non-pick stash (< 2000, < 2500 total) + 3rd for points still -> TAILWIND
    cheap_stash = _player("cst", "Deep Stash", "WR", 800, redraft=200, age=22.0)
    f_cheap_swap = _tb_filter(
        _trade([rudolph], [cheap_stash, pick_312]), win_tb_window, phase_wk13, lottery_rules, {3, 4}, "2027"
    )
    assert f_cheap_swap is not None and f_cheap_swap.signal == "TAILWIND"

    # Trading away own 1st while WIN_TOILET_BOWL -> HEADWIND
    f_sell_own = _tb_filter(
        _trade([young_wr], [pick_1st_early]),
        win_tb_window,
        phase_wk13,
        lottery_rules,
        {3, 4},
        "2027",
        give_first_origins={3},
    )
    assert f_sell_own is not None and f_sell_own.signal == "HEADWIND"

    # Giving someone else's 1st for points while WIN_TOILET_BOWL -> CAUTION (not HEADWIND)
    f_sell_other = _tb_filter(
        _trade([vet_pts], [pick_1st_early]),
        win_tb_window,
        phase_wk13,
        lottery_rules,
        {3, 4},
        "2027",
        give_first_origins={4},
    )
    assert f_sell_other is not None and f_sell_other.signal == "CAUTION"

    # NO_OWN_FIRST buying points -> HEADWIND naming Alpha
    f_no_first = _tb_filter(_trade([rudolph], [pick_312]), no_first_window, phase_wk13, lottery_rules, {3, 4}, "2027")
    assert f_no_first is not None and f_no_first.signal == "HEADWIND" and "Alpha" in f_no_first.summary

    # Playoff team trading a non-playoff 1st still receives Toilet Bowl context filter.
    f_po = _tb_filter(
        _trade([pick_1st_early], [young_wr]),
        playoff_window,
        phase_wk13,
        lottery_rules,
        {3, 4},
        "2027",
        get_first_origins={4},
    )
    assert f_po is not None and "toilet-bowl" in f_po.summary.lower()

    # Playoff team trading only a playoff 1st does NOT emit Toilet Bowl filter.
    assert (
        _tb_filter(
            _trade([pick_1st_late], [young_wr]),
            playoff_window,
            phase_wk13,
            lottery_rules,
            {3, 4},
            "2027",
            get_first_origins={2},
        )
        is None
    )

    # Loser-advances toilet bowl acquiring points -> HEADWIND
    f_loser = _tb_filter(_trade([rudolph], [pick_312]), win_tb_window, phase_wk13, loser_rules, {3, 4}, "2027")
    assert f_loser is not None and f_loser.signal == "HEADWIND"
