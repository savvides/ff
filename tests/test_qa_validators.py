"""Unit tests for domain invariant validators."""

import pytest
from ff.contracts import (
    Asset,
    DraftFit,
    DraftPickInfo,
    Format,
    FuturePick,
    Lineup,
    LineupSlot,
    NewsItem,
    Roster,
    RosterAudit,
    RosterSlot,
    RosterValuation,
    StandingProjection,
    TeamContext,
    TeamPicks,
    TradeEvaluation,
    TradeSide,
    WaiverTarget,
    ArbitrageMover,
)
from ff.core.config import Config
from ff.qa.validators import (
    validate_ask,
    validate_cleanup,
    validate_draft,
    validate_lineup,
    validate_movers,
    validate_news,
    validate_picks,
    validate_power,
    validate_roster,
    validate_setup,
    validate_trade,
    validate_values,
    validate_waivers,
)


def test_validate_setup_valid():
    cfg = Config(
        league_id="12345",
        season="2026",
        name="Test Dynasty",
        format=Format(superflex=True, ppr=1.0, num_teams=12, tep=0.5),
        username="alice",
        user_id="u1",
    )
    checks = validate_setup(cfg)
    assert all(c.passed for c in checks)


def test_validate_setup_invalid():
    cfg = Config(
        league_id="",
        season="2026",
        name="Test Dynasty",
        format=Format(superflex=True, ppr=-1.0, num_teams=1, tep=-0.5),
        username="",
        user_id="",
    )
    checks = validate_setup(cfg)
    failed = [c for c in checks if not c.passed]
    assert len(failed) >= 3


def test_validate_roster_valid():
    a1 = Asset(id="1", name="Player 1", value=5000, position="QB")
    a2 = Asset(id="2", name="Player 2", value=3000, position="WR")
    val = RosterValuation(
        roster_id=1,
        team_name="Team A",
        total_value=8000,
        starters_value=5000,
        power_rank=1,
        by_position={"QB": 5000, "WR": 3000},
        assets=[a1, a2],
    )
    roster = Roster(roster_id=1, team_name="Team A", player_ids=["1", "2"])
    checks = validate_roster(val, roster)
    assert all(c.passed for c in checks)


def test_validate_roster_total_mismatch():
    a1 = Asset(id="1", name="Player 1", value=5000, position="QB")
    a2 = Asset(id="2", name="Player 2", value=3000, position="WR")
    val = RosterValuation(
        roster_id=1,
        team_name="Team A",
        total_value=9999,  # Mismatch!
        starters_value=12000,  # Starters > total!
        power_rank=0,  # Invalid rank!
        by_position={"QB": 5000, "WR": 1000},
        assets=[a1, a2],
    )
    checks = validate_roster(val)
    failed = [c for c in checks if not c.passed]
    assert len(failed) >= 2


def test_validate_power_valid():
    v1 = RosterValuation(roster_id=1, team_name="Team A", total_value=10000, power_rank=1)
    v2 = RosterValuation(roster_id=2, team_name="Team B", total_value=8000, power_rank=2)
    r1 = Roster(roster_id=1, team_name="Team A", wins=10, losses=2)
    r2 = Roster(roster_id=2, team_name="Team B", wins=5, losses=7)
    checks = validate_power([v1, v2], [r1, r2])
    assert all(c.passed for c in checks)


def test_validate_power_rank_out_of_order():
    v1 = RosterValuation(roster_id=1, team_name="Team A", total_value=5000, power_rank=1)
    v2 = RosterValuation(roster_id=2, team_name="Team B", total_value=8000, power_rank=2)  # Higher value ranked lower!
    r1 = Roster(roster_id=1, team_name="Team A", wins=10, losses=2)
    r2 = Roster(roster_id=2, team_name="Team B", wins=5, losses=7)
    checks = validate_power([v1, v2], [r1, r2])
    failed = [c for c in checks if not c.passed]
    assert len(failed) >= 1


def test_validate_picks_valid():
    p1 = FuturePick(season="2027", round=1, original_roster_id=1, original_team="Team A", tier="Early", value=4500)
    p2 = FuturePick(season="2027", round=2, original_roster_id=1, original_team="Team A", value=1500)
    tp = TeamPicks(roster_id=1, team_name="Team A", picks=[p1, p2], total_value=6000)
    r1 = Roster(roster_id=1, team_name="Team A")
    checks = validate_picks([tp], [r1])
    assert all(c.passed for c in checks)


def test_validate_picks_invalid_tier():
    p1 = FuturePick(season="2027", round=1, original_roster_id=1, original_team="Team A", tier="INVALID_TIER", value=-100)
    tp = TeamPicks(roster_id=1, team_name="Team A", picks=[p1])
    r1 = Roster(roster_id=1, team_name="Team A")
    checks = validate_picks([tp], [r1])
    failed = [c for c in checks if not c.passed]
    assert len(failed) >= 1


def test_validate_values_valid():
    a1 = Asset(id="1", name="Player 1", value=5000, position="QB", secondary_value=5200)
    a2 = Asset(id="2", name="Player 2", value=4000, position="QB", secondary_value=3900)
    checks = validate_values([a1, a2], position="QB", market="both")
    assert all(c.passed for c in checks)


def test_validate_values_dealer_market():
    a1 = Asset(id="1", name="Player 1", value=5000, position="QB", secondary_value=5200)
    a2 = Asset(id="2", name="Player 2", value=4000, position="QB", secondary_value=3900)
    checks_dealer = validate_values([a1, a2], position="QB", market="dealer")
    assert all(c.passed for c in checks_dealer)

    checks_ktc = validate_values([a1, a2], position="QB", market="ktc")
    assert all(c.passed for c in checks_ktc)


def test_validate_values_invalid_secondary():
    a1 = Asset(id="1", name="Player 1", value=5000, secondary_value=-100)
    checks = validate_values([a1], market="both")
    failed = [c for c in checks if not c.passed]
    assert any("Dual Market" in c.name for c in failed)

    a2 = Asset(id="2", name="Player 2", value=5000, secondary_value=None)
    checks_dealer = validate_values([a2], market="dealer")
    failed_dealer = [c for c in checks_dealer if not c.passed]
    assert any("Secondary Prices Present" in c.name for c in failed_dealer)
    assert any(c.is_warning for c in failed_dealer)


def test_validate_trade_valid():
    a1 = Asset(id="1", name="Player 1", value=5000, secondary_value=5200)
    a2 = Asset(id="2", name="Player 2", value=4000, secondary_value=4100)
    eval = TradeEvaluation(
        side_a=TradeSide(assets=[a1]),
        side_b=TradeSide(assets=[a2]),
        label_a="You get",
        label_b="You give",
    )
    checks = validate_trade(eval)
    assert all(c.passed for c in checks)
    assert any("Trade Secondary Delta Calculation" in c.name for c in checks)


def test_validate_trade_invalid_assets():
    a1 = Asset(id="", name="Player 1", value=-500)
    a2 = Asset(id="2", name="Player 2", value=4000)
    eval = TradeEvaluation(
        side_a=TradeSide(assets=[a1]),
        side_b=TradeSide(assets=[a2]),
        label_a="You get",
        label_b="You give",
    )
    checks = validate_trade(eval)
    failed = [c for c in checks if not c.passed]
    assert any("Integrity" in c.name for c in failed)


def test_validate_movers_arbitrage_valid():
    a1 = Asset(id="1", name="Player 1", value=5000, secondary_value=5500)
    mover = ArbitrageMover(
        asset=a1,
        fc_value=5000,
        secondary_value=5500,
        diff=500,
        pct_diff=9.09,
        market_bias="Dealer",
    )
    checks = validate_movers([mover], mode="arbitrage")
    assert all(c.passed for c in checks)


def test_validate_movers_arbitrage_checks_diff_against_the_scaled_value():
    # KTC's raw 8000 restates as 6000 on FC's scale, so diff must be 6000 - 5000.
    a1 = Asset(id="1", name="Player 1", value=5000, secondary_value=8000)
    good = ArbitrageMover(asset=a1, fc_value=5000, secondary_value=8000,
                          secondary_scaled=6000, diff=1000, market_bias="KTC")
    raw = ArbitrageMover(asset=a1, fc_value=5000, secondary_value=8000,
                         secondary_scaled=6000, diff=3000, market_bias="KTC")
    assert all(c.passed for c in validate_movers([good], mode="arbitrage"))
    failed = [c.name for c in validate_movers([raw], mode="arbitrage") if not c.passed]
    assert failed == ["Arbitrage Diff Calculation"]


def test_validate_movers_arbitrage_invalid_bias():
    a1 = Asset(id="1", name="Player 1", value=5000, secondary_value=5500)
    mover = ArbitrageMover(
        asset=a1,
        fc_value=5000,
        secondary_value=5500,
        diff=500,
        pct_diff=9.09,
        market_bias="INVALID_BIAS",
    )
    checks = validate_movers([mover], mode="arbitrage")
    failed = [c for c in checks if not c.passed]
    assert any("Bias" in c.name for c in failed)


def test_validate_lineup_valid():
    s1 = LineupSlot(slot="QB", player_id="1", name="Player 1", position="QB", points=22.5)
    s2 = LineupSlot(slot="WR", player_id="2", name="Player 2", position="WR", points=15.0)
    lu = Lineup(slots=[s1, s2])
    roster = Roster(roster_id=1, team_name="Team A", player_ids=["1", "2"], starters=["1", "2"])
    checks = validate_lineup(lu, target_roster=roster)
    assert all(c.passed for c in checks)


def test_validate_lineup_taxi_started():
    s1 = LineupSlot(slot="QB", player_id="1", name="Player 1", position="QB", points=22.5)
    lu = Lineup(slots=[s1])
    # Player 1 is on taxi squad - should NEVER be started!
    roster = Roster(roster_id=1, team_name="Team A", player_ids=["1"], taxi=["1"])
    checks = validate_lineup(lu, target_roster=roster)
    failed = [c for c in checks if not c.passed]
    assert any("Taxi" in c.name for c in failed)


def test_validate_cleanup_valid():
    s1 = RosterSlot(player_id="1", name="Player 1", position="WR", slot="BENCH", value=100, is_active=True)
    audit = RosterAudit(
        team_name="Team A",
        starter_cap=9,
        bench_cap=11,
        taxi_cap=4,
        ir_cap=2,
        slots=[s1],
        drop_candidates=[s1],
        taxi_candidates=[],
    )
    checks = validate_cleanup(audit)
    assert all(c.passed for c in checks)


def test_validate_cleanup_checks_ir_candidates_are_designated_and_fit():
    hurt = RosterSlot(player_id="1", name="Hurt", position="WR", slot="BENCH", injury_status="Out")
    healthy = RosterSlot(player_id="2", name="Fine", position="WR", slot="BENCH")
    name = "Cleanup IR Candidates Are Designated And Fit"
    ok = RosterAudit(team_name="T", ir_cap=1, slots=[hurt], ir_candidates=[hurt])
    assert all(c.passed for c in validate_cleanup(ok))
    no_room = RosterAudit(team_name="T", ir_cap=0, slots=[hurt], ir_candidates=[hurt])
    assert [c.name for c in validate_cleanup(no_room) if not c.passed] == [name]
    undesignated = RosterAudit(team_name="T", ir_cap=1, slots=[healthy], ir_candidates=[healthy])
    assert [c.name for c in validate_cleanup(undesignated) if not c.passed] == [name]


def test_validate_waivers_valid():
    a1 = Asset(id="1", name="Free Agent", value=1500, position="RB")
    wt = WaiverTarget(asset=a1, add_count=500, is_rostered=False)
    r1 = Roster(roster_id=1, team_name="Team A", player_ids=["2", "3"])
    checks = validate_waivers([wt], rosters=[r1])
    assert all(c.passed for c in checks)


def test_validate_waivers_rejects_kicker_in_league_without_kickers():
    target = WaiverTarget(asset=Asset(id="k", name="Kicker", position="K", value=0),
                          add_count=100, is_rostered=False)
    checks = validate_waivers([target], rosters=[], roster_positions=["QB", "FLEX"])
    assert [c.name for c in checks if not c.passed] == ["Waivers League Position Eligibility"]
    assert all(c.passed for c in validate_waivers([target], roster_positions=["K"]))


def test_validate_draft_valid():
    p1 = DraftPickInfo(pick_no=1, round=1, slot=1, used=False)
    a1 = Asset(id="10", name="Rookie A", value=6000, position="WR")
    df = DraftFit(asset=a1, fit_score=6200.0, market_rank=1, why="Upgrade")
    checks = validate_draft(my_picks=[p1], taken={"1", "2"}, fits=[df])
    assert all(c.passed for c in checks)


def test_validate_ask_valid():
    checks = validate_ask("evaluate_trade", {"delta": 500}, "Should I trade?")
    assert all(c.passed for c in checks)


def test_validate_ask_unknown_tool():
    checks = validate_ask("unregistered_tool", {}, "Run query")
    failed = [c for c in checks if not c.passed]
    assert len(failed) >= 1


def test_validate_window_valid_and_failures():
    from ff.contracts import AssetDurationFlag, SeasonPhase, TeamWindow
    from ff.qa.engine import VALIDATOR_MAP
    from ff.qa.validators import validate_window

    assert VALIDATOR_MAP["window"] is validate_window

    sp = SeasonPhase(phase="in_season_peak", label="Peak", liquidity_bias="points_premium", summary="Oct-Nov.")
    r1 = Roster(roster_id=1, team_name="A", player_ids=["p1"])
    r2 = Roster(roster_id=2, team_name="B", player_ids=["p2"])
    flag = AssetDurationFlag(player_id="p1", name="P1", kind="RB_CLIFF_WATCH", severity="MODERATE", reason="Age 28")
    w1 = TeamWindow(
        roster_id=1, team_name="A", diagnosed="CONTEND", effective_target="contend", target_source="auto",
        win_now_score=100.0, win_now_rank=1, future_score=0.0, future_rank=2,
        starter_win_now_value=5000, season_phase=sp, flags=[flag],
    )
    w2 = TeamWindow(
        roster_id=2, team_name="B", diagnosed="REBUILD", effective_target="rebuild", target_source="auto",
        win_now_score=0.0, win_now_rank=2, future_score=100.0, future_rank=1,
        starter_win_now_value=1000, season_phase=sp,
    )
    assert all(c.passed for c in validate_window([w1, w2], [r1, r2]))

    bad_flag = flag.model_copy(update={"player_id": "unowned"})
    bad_w1 = w1.model_copy(update={"win_now_rank": 1, "win_now_score": 120.0, "flags": [bad_flag]})
    bad_w2 = w2.model_copy(update={"win_now_rank": 1, "future_rank": 2, "future_score": -1.0})
    failed = [c.name for c in validate_window([bad_w1, bad_w2], [r1, r2]) if not c.passed]
    assert len(failed) >= 4

    bad_enum = TeamWindow.model_construct(**{**w1.__dict__, "diagnosed": "INVALID"})
    enum_failed = [c.name for c in validate_window([bad_enum, w2], [r1, r2]) if not c.passed]
    assert "Window Enum Domains Valid" in enum_failed

    bad_pivot_flag = flag.model_copy(update={"kind": "SELL_POINTS", "severity": "HIGH"})
    w_mid_bad = w1.model_copy(
        update={
            "diagnosed": "MIDDLE_TRAP",
            "effective_target": "middle_trap",
            "pivot_lean": "PIVOT_CONTEND",
            "flags": [bad_pivot_flag],
        }
    )
    pivot_failed = [c.name for c in validate_window([w_mid_bad, w2], [r1, r2]) if not c.passed]
    assert "Window Pivot Flag Consistency" in pivot_failed


def test_validate_power_rejects_negative_max_pf():
    v1 = RosterValuation(roster_id=1, team_name="A", total_value=10000, power_rank=1)
    r1 = Roster(roster_id=1, team_name="A", max_pf=-1.0)
    failed = [c for c in validate_power([v1], [r1]) if not c.passed]
    assert failed


def test_validate_trade_with_filters_and_ask_batch():
    from ff.contracts import DecisionFilter
    a1 = Asset(id="1", name="P1", value=5000)
    a2 = Asset(id="2", name="P2", value=5000)
    ev = TradeEvaluation(side_a=TradeSide(assets=[a1]), side_b=TradeSide(assets=[a2]), label_a="You get", label_b="You give")
    f_ok = DecisionFilter(name="Duration", signal="ALIGNED", summary="Good.")
    assert all(c.passed for c in validate_trade(ev, filters=[f_ok]))

    f_empty = DecisionFilter(name="Duration", signal="ALIGNED", summary="   ")
    f_bad_sig = DecisionFilter.model_construct(name="Duration", signal="BOGUS", summary="Ok.")
    filter_failed = [c.name for c in validate_trade(ev, filters=[f_empty, f_bad_sig]) if not c.passed]
    assert "Trade Strategy Filter Signals Valid" in filter_failed
    assert "Trade Strategy Filter Summaries Non-Empty" in filter_failed

    assert all(c.passed for c in validate_ask(None, None, "What is PPR?"))
    assert all(c.passed for c in validate_ask(None, [{"tool": "get_power_rankings"}], "Analyze", tool_names=["get_power_rankings", "get_movers"]))
    too_many = validate_ask(None, [], "Analyze", tool_names=["get_power_rankings", "get_movers", "get_roster", "get_picks"])
    assert any(not c.passed for c in too_many)
    bad_tool = validate_ask(None, [], "Analyze", tool_names=["get_power_rankings", "bad_tool"])
    assert any(not c.passed for c in bad_tool)
    missing_result = validate_ask(None, None, "Analyze", tool_names=["get_power_rankings"])
    assert any(not c.passed for c in missing_result)


def test_validate_trade_accepts_dp_zero_adjustments():
    from ff.analysis import apply_site_adjustments

    a1 = Asset(id="1", name="Player 1", position="WR", value=2000, secondary_value=1000)
    a2 = Asset(id="2", name="Player 2", position="WR", value=2050, secondary_value=1050)
    ev = TradeEvaluation(
        side_a=TradeSide(assets=[a1]),
        side_b=TradeSide(assets=[a2]),
        label_a="You get",
        label_b="You give",
        secondary_source="dp",
        secondary_label="DynastyProcess",
    )
    apply_site_adjustments(ev)
    assert (ev.side_a.secondary_adjustment, ev.side_b.secondary_adjustment) == (0, 0)
    checks = validate_trade(ev)
    assert all(c.passed for c in checks)

    tampered = ev.model_copy(deep=True)
    tampered.side_a.secondary_adjustment = 250
    failed = [c for c in validate_trade(tampered) if not c.passed]
    assert any("Adjustment Matches Site" in c.name for c in failed)


def test_validate_values_dp_market_and_movers_dp_bias():
    a1 = Asset(id="1", name="Player 1", value=4000, position="WR", secondary_value=6000)
    a2 = Asset(id="2", name="Player 2", value=5000, position="WR", secondary_value=3500)
    assert all(c.passed for c in validate_values([a1, a2], position="WR", market="dp"))

    a_missing = Asset(id="3", name="Player 3", value=3000, position="WR", secondary_value=None)
    missing_checks = [c for c in validate_values([a_missing], market="dp") if not c.passed]
    assert any("Secondary Prices Present" in c.name for c in missing_checks)

    mover = ArbitrageMover(
        asset=a1,
        fc_value=4000,
        secondary_value=6000,
        secondary_scaled=5000,
        diff=1000,
        pct_diff=20.0,
        market_bias="DP",
    )
    assert all(c.passed for c in validate_movers([mover], mode="arbitrage"))


def _sample_prospect(
    prospect_key: str = "p-one",
    name: str = "Player One",
    position: str = "WR",
    class_rank: int = 1,
    expected_pick_low: int = 1,
    expected_pick_high: int = 3,
):
    from ff.contracts import Prospect

    return Prospect.model_construct(
        prospect_key=prospect_key,
        name=name,
        position=position,
        draft_year=2026,
        source="espn",
        source_label="ESPN",
        class_rank=class_rank,
        pos_rank=1,
        tier=1,
        expected_pick_low=expected_pick_low,
        expected_pick_high=expected_pick_high,
    )


def test_validate_prospect_board_valid_and_registered():
    from ff.qa.engine import VALIDATOR_MAP
    from ff.qa.validators import validate_prospect_board

    assert VALIDATOR_MAP["prospect_board"] is validate_prospect_board

    board = [
        _sample_prospect("p-1", "Alpha QB", "QB", class_rank=1, expected_pick_low=1, expected_pick_high=2),
        _sample_prospect("p-2", "Beta RB", "RB", class_rank=2, expected_pick_low=1, expected_pick_high=4),
        _sample_prospect("p-3", "Gamma WR", "WR", class_rank=3, expected_pick_low=2, expected_pick_high=5),
    ]
    assert all(c.passed for c in validate_prospect_board(board))
    assert all(c.passed for c in validate_prospect_board([]))


def test_validate_prospect_board_catches_invalid_invariants():
    from ff.qa.validators import validate_prospect_board

    # Non-contiguous class_rank (1, 3)
    gap_board = [
        _sample_prospect("p-1", "Alpha", "QB", class_rank=1),
        _sample_prospect("p-2", "Beta", "RB", class_rank=3),
    ]
    gap_failed = [c for c in validate_prospect_board(gap_board) if not c.passed]
    assert len(gap_failed) == 1

    # Duplicate prospect_key
    dupe_board = [
        _sample_prospect("p-1", "Alpha", "QB", class_rank=1),
        _sample_prospect("p-1", "Beta", "RB", class_rank=2),
    ]
    dupe_failed = [c for c in validate_prospect_board(dupe_board) if not c.passed]
    assert len(dupe_failed) == 1

    # Invalid position (via model_construct)
    bad_pos_board = [
        _sample_prospect("p-1", "Kicker", "K", class_rank=1),
    ]
    pos_failed = [c for c in validate_prospect_board(bad_pos_board) if not c.passed]
    assert len(pos_failed) == 1

    # Inverted expected_pick_low > expected_pick_high
    bad_range_board = [
        _sample_prospect("p-1", "Alpha", "TE", class_rank=1, expected_pick_low=5, expected_pick_high=2),
    ]
    range_failed = [c for c in validate_prospect_board(bad_range_board) if not c.passed]
    assert len(range_failed) == 1


def _sample_mock_draft():
    from ff.contracts import (
        MockDraftResult,
        MockPick,
        PickOutlook,
        PickProspectOdds,
        ProspectLanding,
    )

    rosters = [
        Roster(roster_id=1, team_name="Team A"),
        Roster(roster_id=2, team_name="Team B"),
    ]
    illustrative = [
        MockPick(
            overall_pick=1,
            round=1,
            slot=1,
            pick_label="1.01",
            owner_roster_id=1,
            owner_team="Team A",
            original_team="Team A",
            acquired=False,
            prospect_key="p-1",
            prospect_name="Alpha QB",
            position="QB",
            class_rank=1,
            rationale="BPA",
        ),
        MockPick(
            overall_pick=2,
            round=1,
            slot=2,
            pick_label="1.02",
            owner_roster_id=2,
            owner_team="Team B",
            original_team="Team B",
            acquired=False,
            prospect_key="p-2",
            prospect_name="Beta RB",
            position="RB",
            class_rank=2,
            rationale="Team need",
        ),
    ]
    pick_outlooks = [
        PickOutlook(
            season="2026",
            round=1,
            owner_roster_id=1,
            owner_team="Team A",
            original_roster_id=1,
            original_team="Team A",
            expected_slot=1.0,
            slot_low=1,
            slot_high=1,
            slot_odds={1: 1.0},
            prospects=[
                PickProspectOdds(
                    prospect_key="p-1",
                    name="Alpha QB",
                    position="QB",
                    class_rank=1,
                    tier=1,
                    avail_pct=1.0,
                    taken_pct=0.85,
                )
            ],
        ),
    ]
    landings = {
        "p-1": ProspectLanding(
            prospect_key="p-1",
            name="Alpha QB",
            position="QB",
            class_rank=1,
            p10_pick=1,
            median_pick=1,
            p90_pick=2,
            top_teams=[("Team A", 0.85), ("Team B", 0.15)],
        )
    }
    mock = MockDraftResult(
        draft_year=2026,
        source_label="ESPN",
        sims=100,
        rounds=2,
        num_teams=2,
        prospect_count=3,
        truncated=True,
        illustrative=illustrative,
        pick_outlooks=pick_outlooks,
        landings=landings,
    )
    return mock, rosters


def test_validate_rookie_mock_valid_and_registered():
    from ff.qa.engine import VALIDATOR_MAP
    from ff.qa.validators import validate_rookie_mock

    assert VALIDATOR_MAP["rookie_mock"] is validate_rookie_mock

    mock, rosters = _sample_mock_draft()
    assert all(c.passed for c in validate_rookie_mock(mock, rosters))


def test_validate_rookie_mock_catches_invalid_invariants():
    from ff.qa.validators import validate_rookie_mock

    mock, rosters = _sample_mock_draft()

    # Out-of-range probabilities (> 1.0 in avail_pct, < 0.0 in top_teams, > 1.0 in slot_odds)
    bad_odds_outlook = mock.pick_outlooks[0].model_copy(
        update={
            "prospects": [
                mock.pick_outlooks[0].prospects[0].model_copy(update={"avail_pct": 1.2}),
            ]
        }
    )
    bad_prob_avail = mock.model_copy(update={"pick_outlooks": [bad_odds_outlook]})
    assert any(not c.passed for c in validate_rookie_mock(bad_prob_avail, rosters))

    bad_slot_outlook = mock.pick_outlooks[0].model_copy(update={"slot_odds": {1: -0.1}})
    bad_prob_slot = mock.model_copy(update={"pick_outlooks": [bad_slot_outlook]})
    assert any(not c.passed for c in validate_rookie_mock(bad_prob_slot, rosters))

    bad_landing = mock.landings["p-1"].model_copy(update={"top_teams": [("Team A", 1.5)]})
    bad_prob_landing = mock.model_copy(update={"landings": {"p-1": bad_landing}})
    assert any(not c.passed for c in validate_rookie_mock(bad_prob_landing, rosters))

    # Duplicate prospect_key in illustrative
    dupe_pick = mock.illustrative[1].model_copy(update={"prospect_key": "p-1"})
    bad_dupe = mock.model_copy(update={"illustrative": [mock.illustrative[0], dupe_pick]})
    assert any(not c.passed for c in validate_rookie_mock(bad_dupe, rosters))

    # Unknown owner_roster_id in illustrative and in pick_outlooks
    bad_ill_owner = mock.illustrative[0].model_copy(update={"owner_roster_id": 999})
    bad_owner_mock = mock.model_copy(update={"illustrative": [bad_ill_owner, mock.illustrative[1]]})
    assert any(not c.passed for c in validate_rookie_mock(bad_owner_mock, rosters))

    bad_po_owner = mock.pick_outlooks[0].model_copy(update={"owner_roster_id": 999})
    bad_po_mock = mock.model_copy(update={"pick_outlooks": [bad_po_owner]})
    assert any(not c.passed for c in validate_rookie_mock(bad_po_mock, rosters))

    # len(illustrative) > min(rounds * num_teams, prospect_count)
    extra_pick = mock.illustrative[1].model_copy(update={"overall_pick": 3, "prospect_key": "p-3"})
    too_many_picks = mock.model_copy(
        update={
            "prospect_count": 2,
            "illustrative": [mock.illustrative[0], mock.illustrative[1], extra_pick],
        }
    )
    assert any(not c.passed for c in validate_rookie_mock(too_many_picks, rosters))


def test_validate_rookie_mock_round_split_outlooks():
    from ff.contracts import PickOutlook, PickProspectOdds
    from ff.qa.validators import validate_rookie_mock

    mock, rosters = _sample_mock_draft()
    r1_outlook = mock.pick_outlooks[0].model_copy(
        update={
            "round": 1,
            "expected_slot": 1.4,
            "slot_low": 1,
            "slot_high": 2,
            "slot_odds": {1: 0.6, 2: 0.4},
        }
    )
    r2_outlook = PickOutlook(
        season="2026",
        round=2,
        owner_roster_id=1,
        owner_team="Team A",
        original_roster_id=1,
        original_team="Team A",
        expected_slot=2.0,
        slot_low=2,
        slot_high=2,
        slot_odds={2: 1.0},
        prospects=[
            PickProspectOdds(
                prospect_key="p-3",
                name="Gamma WR",
                position="WR",
                class_rank=3,
                tier=2,
                avail_pct=0.9,
                taken_pct=0.5,
            )
        ],
    )
    round_split_mock = mock.model_copy(update={"pick_outlooks": [r1_outlook, r2_outlook]})
    assert all(c.passed for c in validate_rookie_mock(round_split_mock, rosters))


def test_validate_standings_checks_lottery_and_later_slot_odds():
    from ff.qa.engine import VALIDATOR_MAP
    from ff.qa.validators import validate_standings

    assert VALIDATOR_MAP["standings"] is validate_standings

    rosters = [Roster(roster_id=i, team_name=f"T{i}") for i in (1, 2)]
    assert all(c.passed for c in validate_standings([], rosters))

    good = [
        StandingProjection(
            roster_id=1, team_name="T1", exp_wins=4.0, playoff_odds=0.0,
            draft_slot=1.4, slot_odds={1: 0.6, 2: 0.4},
            later_draft_slot=2.0, later_slot_odds={2: 1.0}, lottery_odds_101=0.6,
        ),
        StandingProjection(
            roster_id=2, team_name="T2", exp_wins=8.0, playoff_odds=1.0,
            draft_slot=1.6, slot_odds={1: 0.4, 2: 0.6},
            later_draft_slot=1.0, later_slot_odds={1: 1.0}, lottery_odds_101=0.4,
        ),
    ]
    assert all(c.passed for c in validate_standings(good, rosters))

    bad_odds = [good[0].model_copy(update={"later_slot_odds": {1: 0.5, 2: 0.1}}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_odds, rosters))

    bad_101 = [good[0].model_copy(update={"lottery_odds_101": 0.25}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_101, rosters))

    bad_rid = [good[0].model_copy(update={"roster_id": 99}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_rid, rosters))

    bad_playoff = [good[0].model_copy(update={"playoff_odds": 1.2}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_playoff, rosters))

    bad_slot_sum = [good[0].model_copy(update={"slot_odds": {1: 0.5, 2: 0.2}}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_slot_sum, rosters))

    bad_slot_range = [good[0].model_copy(update={"slot_odds": {1: 1.1, 2: -0.1}}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_slot_range, rosters))

    bad_later_range = [good[0].model_copy(update={"later_slot_odds": {1: -0.1, 2: 1.1}}), good[1]]
    assert not all(c.passed for c in validate_standings(bad_later_range, rosters))


def test_validate_lineup_news_impact_bounds_and_adjusted_points():
    from datetime import datetime, timedelta, timezone
    from ff.contracts import NewsImpact, WeeklyContext, WeeklyPlayer

    now = datetime(2026, 11, 22, 17, 0, tzinfo=timezone.utc)
    roster = Roster(
        roster_id=1,
        team_name="Team A",
        player_ids=["qb1", "wr1", "wr2"],
        starters=["qb1", "wr1"],
    )
    weekly = WeeklyContext(
        as_of=now,
        players={
            "qb1": WeeklyPlayer(
                game_status="final",
                kickoff=now - timedelta(hours=4),
                actual=18.0,
                news_impact=NewsImpact(sentiment="negative", block_weekly=False, multiplier=0.5, reason="Locked"),
            ),
            "wr1": WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(hours=2),
                news_impact=NewsImpact(sentiment="positive", block_weekly=False, multiplier=1.08, reason="Cleared"),
            ),
            "wr2": WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(hours=2),
                news_impact=NewsImpact(sentiment="negative", block_weekly=True, multiplier=0.0, reason="Ruled out"),
            ),
        },
    )
    valid_lu = Lineup(
        slots=[
            LineupSlot(slot="QB", player_id="qb1", name="QB1", position="QB", points=18.0, locked=True),
            LineupSlot(
                slot="WR",
                player_id="wr1",
                name="WR1",
                position="WR",
                points=20.0,
                adjusted_points=21.6,
            ),
        ],
        bench=[
            LineupSlot(
                slot="BN",
                player_id="wr2",
                name="WR2",
                position="WR",
                points=12.0,
                adjusted_points=0.0,
            ),
        ],
    )
    checks = validate_lineup(valid_lu, target_roster=roster, weekly=weekly)
    check_names = {c.name for c in checks}
    assert "Lineup News Impact Bounds" in check_names
    assert "Lineup Adjusted Points Consistency" in check_names
    assert all(c.passed for c in checks)

    for bad_mult in (1.5, 0.5):
        bad_weekly = weekly.model_copy(
            update={
                "players": {
                    **weekly.players,
                    "wr1": weekly.players["wr1"].model_copy(
                        update={"news_impact": NewsImpact(sentiment="positive", block_weekly=False, multiplier=bad_mult)}
                    ),
                }
            }
        )
        bad_lu = valid_lu.model_copy(
            update={
                "slots": [
                    valid_lu.slots[0],
                    valid_lu.slots[1].model_copy(update={"adjusted_points": round(20.0 * bad_mult, 2)}),
                ]
            }
        )
        failed = {c.name for c in validate_lineup(bad_lu, target_roster=roster, weekly=bad_weekly) if not c.passed}
        assert "Lineup News Impact Bounds" in failed

    bad_blocked_weekly = weekly.model_copy(
        update={
            "players": {
                **weekly.players,
                "wr2": weekly.players["wr2"].model_copy(
                    update={"news_impact": NewsImpact(sentiment="negative", block_weekly=True, multiplier=0.5)}
                ),
            }
        }
    )
    failed_blocked = {
        c.name for c in validate_lineup(valid_lu, target_roster=roster, weekly=bad_blocked_weekly) if not c.passed
    }
    assert "Lineup News Impact Bounds" in failed_blocked

    bad_adj_lu = valid_lu.model_copy(
        update={
            "slots": [
                valid_lu.slots[0],
                valid_lu.slots[1].model_copy(update={"adjusted_points": 20.0}),
            ]
        }
    )
    failed_adj = {c.name for c in validate_lineup(bad_adj_lu, target_roster=roster, weekly=weekly) if not c.passed}
    assert "Lineup Adjusted Points Consistency" in failed_adj


def test_validate_weekly_waivers_news_impact_bounds_and_adjusted_points():
    from datetime import datetime, timedelta, timezone
    from ff.contracts import NewsImpact, WeeklyContext, WeeklyPlayer, WeeklyWaivers, WeeklyWaiverTarget
    from ff.qa.validators import validate_weekly_waivers

    now = datetime(2026, 11, 22, 17, 0, tzinfo=timezone.utc)
    roster = Roster(roster_id=1, team_name="Team A", player_ids=["wr1"], starters=["wr1"])
    baseline = Lineup(
        slots=[LineupSlot(slot="WR", player_id="wr1", name="WR1", position="WR", points=10.0, adjusted_points=10.0)]
    )
    weekly = WeeklyContext(
        as_of=now,
        players={
            "wr1": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2)),
            "fa1": WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(hours=2),
                news_impact=NewsImpact(sentiment="positive", block_weekly=False, multiplier=1.05, reason="Lead WR"),
            ),
        },
    )
    target = WeeklyWaiverTarget(
        player_id="fa1",
        name="Free Agent WR",
        position="WR",
        projected_points=10.0,
        lineup_gain=0.5,
        displaced=["WR1"],
        availability="no injury designation",
        kickoff=now + timedelta(hours=2),
        adjusted_points=10.5,
        news_sentiment="positive",
        news_note="Lead WR",
    )
    valid = WeeklyWaivers(baseline=baseline, targets=[target], candidates_evaluated=1)
    checks = validate_weekly_waivers(valid, roster, [roster], weekly, ["WR"])
    assert any(c.name == "Weekly Waiver News Impact Bounds" for c in checks)
    assert all(c.passed for c in checks)

    for bad_mult in (1.5, 0.5):
        bad_weekly = weekly.model_copy(
            update={
                "players": {
                    **weekly.players,
                    "fa1": weekly.players["fa1"].model_copy(
                        update={"news_impact": NewsImpact(sentiment="positive", block_weekly=False, multiplier=bad_mult)}
                    ),
                }
            }
        )
        bad_target = target.model_copy(update={"adjusted_points": round(10.0 * bad_mult, 2)})
        bad_res = valid.model_copy(update={"targets": [bad_target]})
        failed = {
            c.name
            for c in validate_weekly_waivers(bad_res, roster, [roster], bad_weekly, ["WR"])
            if not c.passed
        }
        assert "Weekly Waiver News Impact Bounds" in failed

    inconsistent_target = target.model_copy(update={"adjusted_points": 12.0})
    inconsistent_res = valid.model_copy(update={"targets": [inconsistent_target]})
    failed_adj = {
        c.name
        for c in validate_weekly_waivers(inconsistent_res, roster, [roster], weekly, ["WR"])
        if not c.passed
    }
    assert "Weekly Waiver News Impact Bounds" in failed_adj
