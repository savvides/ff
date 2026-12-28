from __future__ import annotations

from datetime import date

import pytest

from ff.analysis.prospects import (
    build_class_strategy,
    build_prospect_board,
    compute_stock_moves,
    simulate_rookie_mock,
    translate_espn_board,
)
from ff.contracts import (
    Asset,
    Format,
    PositionStanding,
    Prospect,
    ProspectSnapshot,
    ProspectTarget,
    Roster,
    RosterValuation,
    SeasonPhase,
    TeamWindow,
)


def _espn_prospect(
    name: str,
    position: str,
    *,
    nfl_overall_rank: int | None = None,
    nfl_draft_pick: int | None = None,
    college: str | None = None,
    height: str | None = None,
    weight: str | None = None,
    espn_id: str | None = None,
) -> Prospect:
    return Prospect(
        prospect_key=name.lower(),
        name=name,
        position=position,  # type: ignore[arg-type]
        draft_year=2027,
        espn_id=espn_id,
        college=college,
        height=height,
        weight=weight,
        nfl_overall_rank=nfl_overall_rank,
        nfl_draft_pick=nfl_draft_pick,
        source="espn",
        source_label="ESPN",
    )


def _market_prospect(
    name: str,
    position: str,
    market_value: int,
    *,
    college: str | None = None,
    nfl_overall_rank: int | None = None,
) -> Prospect:
    return Prospect(
        prospect_key=name.lower(),
        name=name,
        position=position,  # type: ignore[arg-type]
        draft_year=2027,
        college=college,
        nfl_overall_rank=nfl_overall_rank,
        market_value=market_value,
        source="market",
        source_label="Market",
    )


def _import_prospect(
    name: str,
    position: str,
    imported_rank: int | None,
    *,
    college: str | None = None,
    nfl_overall_rank: int | None = None,
    tier: int = 1,
) -> Prospect:
    return Prospect(
        prospect_key=name.lower(),
        name=name,
        position=position,  # type: ignore[arg-type]
        draft_year=2027,
        college=college,
        nfl_overall_rank=nfl_overall_rank,
        imported_rank=imported_rank,
        source="import",
        source_label="Custom",
        tier=tier,
    )


def test_translate_espn_board_sf_vs_1qb_and_tep():
    raw = [
        _espn_prospect("Arch Manning", "QB", nfl_overall_rank=2),
        _espn_prospect("Jeremiah Smith", "WR", nfl_overall_rank=1),
        _espn_prospect("Star RB", "RB", nfl_overall_rank=5),
        _espn_prospect("Elite TE", "TE", nfl_overall_rank=3),
        _espn_prospect("Late WR", "WR", nfl_overall_rank=40),
    ]

    sf_ppr = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0, tep=0.0)
    one_qb_ppr = Format(is_dynasty=True, superflex=False, num_qbs=1, num_teams=12, ppr=1.0, tep=0.0)
    sf_te_pp = Format(
        is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0, tep=1.5, te_slots=2
    )
    sf_te_plus = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0, tep=0.5)

    board_sf = translate_espn_board(raw, sf_ppr, num_teams=12, rounds=3)
    board_1qb = translate_espn_board(raw, one_qb_ppr, num_teams=12, rounds=3)
    board_te_pp = translate_espn_board(raw, sf_te_pp, num_teams=12, rounds=3)
    board_te_plus = translate_espn_board(raw, sf_te_plus, num_teams=12, rounds=3)

    by_key_sf = {p.prospect_key: p for p in board_sf}
    by_key_1qb = {p.prospect_key: p for p in board_1qb}
    by_key_te_pp = {p.prospect_key: p for p in board_te_pp}
    by_key_te_plus = {p.prospect_key: p for p in board_te_plus}

    # Exact score checks for QB (1.30 SF vs 0.62 1QB), WR (1.05 PPR), RB (1.35 PPR), TE (0.75/0.95/1.12)
    assert by_key_sf["arch manning"].class_score == pytest.approx((100.0 / (2**0.55)) * 1.30)
    assert by_key_1qb["arch manning"].class_score == pytest.approx((100.0 / (2**0.55)) * 0.62)
    assert by_key_sf["jeremiah smith"].class_score == pytest.approx((100.0 / (1**0.55)) * 1.05)
    assert by_key_sf["star rb"].class_score == pytest.approx((100.0 / (5**0.55)) * 1.35)
    assert by_key_sf["elite te"].class_score == pytest.approx((100.0 / (3**0.55)) * 0.75)
    assert by_key_te_plus["elite te"].class_score == pytest.approx((100.0 / (3**0.55)) * 0.95)
    assert by_key_te_pp["elite te"].class_score == pytest.approx((100.0 / (3**0.55)) * 1.12)

    # QB ranks higher in Superflex than in 1QB, and TE rises in TE++ vs non-TEP
    assert by_key_sf["arch manning"].class_rank < by_key_1qb["arch manning"].class_rank
    assert by_key_te_pp["elite te"].class_rank < by_key_sf["elite te"].class_rank

    # Contiguous 1..N class_rank, pos_rank, tiers on >12% drop, clamped pick ranges
    assert [p.class_rank for p in board_sf] == list(range(1, len(board_sf) + 1))
    wr_ranks = [p.pos_rank for p in board_sf if p.position == "WR"]
    assert wr_ranks == [1, 2]
    assert all(1 <= p.expected_pick_low <= p.expected_pick_high <= 36 for p in board_sf)

    # Verify tier increments whenever adjacent score drop exceeds 12%
    assert board_sf[0].tier == 1
    for prev, curr in zip(board_sf, board_sf[1:]):
        drop = (prev.class_score - curr.class_score) / prev.class_score
        if drop > 0.12:
            assert curr.tier > prev.tier
        else:
            assert curr.tier == prev.tier

    # Actual nfl_draft_pick takes precedence over nfl_overall_rank
    drafted = [
        _espn_prospect("Drafted WR", "WR", nfl_overall_rank=20, nfl_draft_pick=3),
        _espn_prospect("Undrafted WR", "WR", nfl_overall_rank=10, nfl_draft_pick=None),
    ]
    drafted_board = translate_espn_board(drafted, one_qb_ppr, num_teams=12, rounds=3)
    assert [p.prospect_key for p in drafted_board] == ["drafted wr", "undrafted wr"]

    # RB/WR non-PPR and half-PPR multipliers
    half_ppr = Format(is_dynasty=True, superflex=False, ppr=0.5)
    std_fmt = Format(is_dynasty=True, superflex=False, ppr=0.0)
    rb_wr = [
        _espn_prospect("Back", "RB", nfl_overall_rank=10),
        _espn_prospect("Wideout", "WR", nfl_overall_rank=10),
    ]
    half_board = {p.prospect_key: p for p in translate_espn_board(rb_wr, half_ppr, 12, 3)}
    std_board = {p.prospect_key: p for p in translate_espn_board(rb_wr, std_fmt, 12, 3)}
    assert half_board["back"].class_score == pytest.approx((100.0 / (10**0.55)) * 1.40)
    assert std_board["back"].class_score == pytest.approx((100.0 / (10**0.55)) * 1.45)
    assert half_board["wideout"].class_score == pytest.approx((100.0 / (10**0.55)) * 1.00)

    assert translate_espn_board([], sf_ppr, num_teams=12, rounds=3) == []

    # Unranked ESPN prospects sort strictly below all ranked ones across positions
    with_unranked = [
        _espn_prospect("Ranked WR", "WR", nfl_overall_rank=5),
        _espn_prospect("Unranked WR", "WR", nfl_overall_rank=None),
    ]
    unranked_board = translate_espn_board(with_unranked, one_qb_ppr, num_teams=12, rounds=3)
    assert [p.prospect_key for p in unranked_board] == ["ranked wr", "unranked wr"]
    assert unranked_board[1].class_score > 0.0

    # Cross-position regression: ranked 1QB QB (0.62) & non-TEP TE (0.75) vs unranked Standard RB (1.45)
    cross_pos = [
        _espn_prospect("Unranked RB", "RB", nfl_overall_rank=None),
        _espn_prospect("Unranked WR", "WR", nfl_overall_rank=None),
        _espn_prospect("Ranked QB", "QB", nfl_overall_rank=10),
        _espn_prospect("Ranked TE", "TE", nfl_overall_rank=8),
    ]
    cross_board = translate_espn_board(cross_pos, std_fmt, num_teams=12, rounds=3)
    assert [p.prospect_key for p in cross_board] == [
        "ranked te",
        "ranked qb",
        "unranked rb",
        "unranked wr",
    ]
    assert all(p.class_score > 0.0 for p in cross_board)
    scores = [p.class_score for p in cross_board]
    assert scores == sorted(scores, reverse=True)


def test_build_prospect_board_precedence_and_enrichment():
    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0)
    espn_raw = [
        _espn_prospect(
            "Jeremiah Smith",
            "WR",
            nfl_overall_rank=1,
            college="Ohio State",
            height="6' 3\"",
            weight="215 lbs",
            espn_id="e1",
        ),
        _espn_prospect(
            "Arch Manning",
            "QB",
            nfl_overall_rank=2,
            college="Texas",
            height="6' 4\"",
            weight="225 lbs",
            espn_id="e2",
        ),
    ]
    market_10 = [
        _market_prospect("Arch Manning", "QB", 9500, college=None, nfl_overall_rank=None),
        _market_prospect("Jeremiah Smith", "WR", 9000, college="Custom School", nfl_overall_rank=None),
    ] + [_market_prospect(f"Rookie {i}", "RB", 8000 - i * 100) for i in range(3, 11)]
    market_9 = market_10[:9]
    import_raw = [
        _import_prospect("Jeremiah Smith", "WR", imported_rank=1, college=None, nfl_overall_rank=None),
        _import_prospect("Arch Manning", "QB", imported_rank=5, college="UT", nfl_overall_rank=None),
    ]

    # 1. import > market (>=10) > espn
    board_import = build_prospect_board(
        fmt=fmt,
        num_teams=12,
        rounds=3,
        source="auto",
        espn_raw=espn_raw,
        market_raw=market_10,
        import_raw=import_raw,
        import_label="My Custom Sheet",
    )
    assert [p.source for p in board_import] == ["import", "import"]
    assert all(p.source_label == "My Custom Sheet" for p in board_import)
    assert [p.class_rank for p in board_import] == [1, 2]
    # Rank/source preserved, blank metadata filled from ESPN without overriding non-blank college
    assert board_import[0].imported_rank == 1
    assert board_import[0].college == "Ohio State"
    assert board_import[0].nfl_overall_rank == 1
    assert board_import[0].height == "6' 3\""
    assert board_import[1].imported_rank == 5
    assert board_import[1].college == "UT"
    assert board_import[1].nfl_overall_rank == 2

    # 2. market (>=10) wins over espn when no import
    board_market = build_prospect_board(
        fmt=fmt,
        num_teams=12,
        rounds=3,
        source="auto",
        espn_raw=espn_raw,
        market_raw=market_10,
    )
    assert len(board_market) == 10
    assert all(p.source == "market" for p in board_market)
    assert board_market[0].prospect_key == "arch manning"
    assert board_market[0].college == "Texas"
    assert board_market[0].nfl_overall_rank == 2
    assert board_market[1].prospect_key == "jeremiah smith"
    assert board_market[1].college == "Custom School"
    assert board_market[1].nfl_overall_rank == 1

    # 3. market (<10) falls back to espn in auto mode
    board_fallback = build_prospect_board(
        fmt=fmt,
        num_teams=12,
        rounds=3,
        source="auto",
        espn_raw=espn_raw,
        market_raw=market_9,
    )
    assert len(board_fallback) == 2
    assert all(p.source == "espn" for p in board_fallback)
    assert [p.prospect_key for p in board_fallback] == ["jeremiah smith", "arch manning"]

    # 4. Explicit source overrides auto
    explicit_market = build_prospect_board(
        fmt=fmt,
        num_teams=12,
        rounds=3,
        source="market",
        espn_raw=espn_raw,
        market_raw=market_9,
        import_raw=import_raw,
    )
    assert len(explicit_market) == 9
    assert all(p.source == "market" for p in explicit_market)

    explicit_espn = build_prospect_board(
        fmt=fmt,
        num_teams=12,
        rounds=3,
        source="espn",
        espn_raw=espn_raw,
        market_raw=market_10,
        import_raw=import_raw,
    )
    assert all(p.source == "espn" for p in explicit_espn)

    with pytest.raises(ValueError):
        build_prospect_board(fmt=fmt, num_teams=12, rounds=3, source="bogus")


def test_compute_stock_moves_ignores_other_sources():
    board = [
        Prospect(
            prospect_key="jeremiah smith",
            name="Jeremiah Smith",
            position="WR",
            draft_year=2027,
            nfl_overall_rank=1,
            source="espn",
            source_label="ESPN",
            class_rank=1,
        ),
        Prospect(
            prospect_key="arch manning",
            name="Arch Manning",
            position="QB",
            draft_year=2027,
            nfl_overall_rank=3,
            source="espn",
            source_label="ESPN",
            class_rank=2,
        ),
        Prospect(
            prospect_key="new sleeper",
            name="New Sleeper",
            position="RB",
            draft_year=2027,
            nfl_overall_rank=12,
            source="espn",
            source_label="ESPN",
            class_rank=3,
        ),
    ]

    snapshots = [
        # Different source ("import") that is newer — MUST be ignored when source="espn"
        ProspectSnapshot(
            date="2026-11-30",
            source="import",
            source_label="Custom",
            format_key="sf-ppr",
            ranks={"jeremiah smith": 10, "arch manning": 1, "new sleeper": 5},
            nfl_ranks={"jeremiah smith": 15, "arch manning": 1},
        ),
        # Older ESPN snapshot (14 days before 2026-12-01)
        ProspectSnapshot(
            date="2026-11-17",
            source="espn",
            source_label="ESPN",
            format_key="sf-ppr",
            ranks={"jeremiah smith": 4, "arch manning": 1},
            nfl_ranks={"jeremiah smith": 6, "arch manning": 1},
        ),
        # More recent prior ESPN snapshot (3 days before 2026-12-01)
        ProspectSnapshot(
            date="2026-11-28",
            source="espn",
            source_label="ESPN",
            format_key="sf-ppr",
            ranks={"jeremiah smith": 3, "arch manning": 1},
            nfl_ranks={"jeremiah smith": 5, "arch manning": 2},
        ),
        # Same-day ESPN snapshot (today) should not mask prior snapshots
        ProspectSnapshot(
            date="2026-12-01",
            source="espn",
            source_label="ESPN",
            format_key="sf-ppr",
            ranks={"jeremiah smith": 1, "arch manning": 2, "new sleeper": 3},
            nfl_ranks={"jeremiah smith": 1, "arch manning": 3, "new sleeper": 12},
        ),
    ]

    # Default days=None picks latest prior same-source snapshot (2026-11-28)
    moves_latest = compute_stock_moves(
        board, snapshots, source="espn", today=date(2026, 12, 1)
    )
    by_key = {m.prospect_key: m for m in moves_latest}

    assert by_key["jeremiah smith"].previous_rank == 3
    assert by_key["jeremiah smith"].rank_delta == 2  # 3 - 1 = +2 riser
    assert by_key["jeremiah smith"].nfl_rank_delta == 4  # 5 - 1 = +4
    assert by_key["jeremiah smith"].is_new is False

    assert by_key["arch manning"].previous_rank == 1
    assert by_key["arch manning"].rank_delta == -1  # 1 - 2 = -1 faller
    assert by_key["arch manning"].nfl_rank_delta == -1  # 2 - 3 = -1
    assert by_key["arch manning"].is_new is False

    assert by_key["new sleeper"].previous_rank is None
    assert by_key["new sleeper"].rank_delta is None
    assert by_key["new sleeper"].nfl_rank_delta is None
    assert by_key["new sleeper"].is_new is True

    # days=14 selects the 2026-11-17 ESPN snapshot instead of 2026-11-28
    moves_14d = compute_stock_moves(
        board, snapshots, source="espn", days=14, today=date(2026, 12, 1)
    )
    by_key_14 = {m.prospect_key: m for m in moves_14d}
    assert by_key_14["jeremiah smith"].previous_rank == 4
    assert by_key_14["jeremiah smith"].rank_delta == 3

    # No matching-source snapshot returns []
    assert compute_stock_moves(board, snapshots, source="market", today=date(2026, 12, 1)) == []
    assert compute_stock_moves([], snapshots, source="espn", today=date(2026, 12, 1)) == []


def test_compute_stock_moves_scopes_by_format_key():
    board = [
        _mock_prospect("Arch Manning", "QB", 1, 95.0),
        _mock_prospect("Jeremiah Smith", "WR", 2, 90.0),
    ]
    snaps = [
        ProspectSnapshot(
            date="2026-11-30",
            source="espn",
            source_label="ESPN",
            format_key="1qb-ppr1-tep0-t12",
            ranks={"jeremiah smith": 1, "arch manning": 6},
        ),
        ProspectSnapshot(
            date="2026-11-29",
            source="espn",
            source_label="ESPN",
            format_key="sf-ppr1-tep0.5-t12",
            ranks={"arch manning": 1, "jeremiah smith": 2},
        ),
    ]
    sf_moves = compute_stock_moves(
        board,
        snaps,
        source="espn",
        format_key="sf-ppr1-tep0.5-t12",
        today=date(2026, 12, 1),
    )
    assert [m.rank_delta for m in sf_moves] == [0, 0]

    # Different format key with no matching snapshot produces no fake risers
    assert (
        compute_stock_moves(
            board,
            snaps,
            source="espn",
            format_key="sf-ppr0.5-tep1-t10",
            today=date(2026, 12, 1),
        )
        == []
    )


def _mock_prospect(
    name: str,
    position: str,
    class_rank: int,
    class_score: float,
    *,
    tier: int = 1,
    pos_rank: int = 1,
) -> Prospect:
    return Prospect(
        prospect_key=name.lower(),
        name=name,
        position=position,  # type: ignore[arg-type]
        draft_year=2027,
        source="espn",
        source_label="ESPN->Fantasy",
        class_score=class_score,
        class_rank=class_rank,
        pos_rank=pos_rank,
        tier=tier,
        expected_pick_low=max(1, class_rank - 1),
        expected_pick_high=class_rank + 1,
    )


def _valuation(
    roster_id: int,
    team_name: str,
    assets: list[Asset],
    *,
    power_rank: int | None = None,
) -> RosterValuation:
    total = sum(a.value for a in assets)
    return RosterValuation(
        roster_id=roster_id,
        team_name=team_name,
        total_value=total,
        starters_value=total,
        assets=assets,
        power_rank=power_rank,
    )


def _team_window(roster_id: int, team_name: str, target: str) -> TeamWindow:
    diag = {"contend": "CONTEND", "rebuild": "REBUILD", "middle_trap": "MIDDLE_TRAP"}[target]
    return TeamWindow(
        roster_id=roster_id,
        team_name=team_name,
        diagnosed=diag,  # type: ignore[arg-type]
        effective_target=target,  # type: ignore[arg-type]
        target_source="auto",
        win_now_score=50.0,
        win_now_rank=roster_id,
        future_score=50.0,
        future_rank=roster_id,
        starter_win_now_value=15000,
        season_phase=SeasonPhase(
            phase="in_season_peak",
            label="Peak In-Season",
            liquidity_bias="points_premium",
            summary="In-season test phase",
        ),
    )


def test_simulate_rookie_mock_reproducible_and_traded_picks():
    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=4, ppr=1.0)
    roster_positions = ["QB", "RB", "WR", "TE", "FLEX", "BN"]
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"Team {i}") for i in range(1, 5)]

    # Team 1 (contender) and Team 2 (rebuilder) both have zero RB value (huge RB hole);
    # Teams 3 and 4 have strong RBs so league RB median > 0.
    valuations = [
        _valuation(
            1,
            "Team 1",
            [
                Asset(id="q1", name="QB1", position="QB", value=7000),
                Asset(id="w1", name="WR1", position="WR", value=7000),
                Asset(id="t1", name="TE1", position="TE", value=4000),
            ],
            power_rank=1,
        ),
        _valuation(
            2,
            "Team 2",
            [
                Asset(id="q2", name="QB2", position="QB", value=5000),
                Asset(id="w2", name="WR2", position="WR", value=5000),
                Asset(id="t2", name="TE2", position="TE", value=3000),
            ],
            power_rank=4,
        ),
        _valuation(
            3,
            "Team 3",
            [
                Asset(id="q3", name="QB3", position="QB", value=5000),
                Asset(id="r3", name="RB3", position="RB", value=5000),
                Asset(id="r3b", name="RB3b", position="RB", value=4500),
                Asset(id="w3", name="WR3", position="WR", value=4500),
                Asset(id="t3", name="TE3", position="TE", value=3000),
            ],
            power_rank=2,
        ),
        _valuation(
            4,
            "Team 4",
            [
                Asset(id="q4", name="QB4", position="QB", value=4500),
                Asset(id="r4", name="RB4", position="RB", value=4800),
                Asset(id="r4b", name="RB4b", position="RB", value=4200),
                Asset(id="w4", name="WR4", position="WR", value=4000),
                Asset(id="t4", name="TE4", position="TE", value=2500),
            ],
            power_rank=3,
        ),
    ]

    # Top WR (100.0) vs RB (88.0): +8% rebuild -> 95.04 (< 100), +22% contend -> 107.36 (> 100)
    board = [
        _mock_prospect("Jeremiah Smith", "WR", 1, 100.0, tier=1, pos_rank=1),
        _mock_prospect("Star Back", "RB", 2, 88.0, tier=1, pos_rank=1),
        _mock_prospect("Top QB", "QB", 3, 72.0, tier=2, pos_rank=1),
        _mock_prospect("WR Two", "WR", 4, 65.0, tier=2, pos_rank=2),
        _mock_prospect("RB Two", "RB", 5, 58.0, tier=2, pos_rank=2),
        _mock_prospect("TE One", "TE", 6, 48.0, tier=3, pos_rank=1),
        _mock_prospect("WR Three", "WR", 7, 40.0, tier=3, pos_rank=3),
        _mock_prospect("QB Two", "QB", 8, 34.0, tier=4, pos_rank=2),
    ]

    # Team 4's 2027 1st traded 4 -> 3 -> 1 (last row wins -> owner is Team 1, acquired=True)
    # Earlier season (2026) row must be ignored for 2027 mock
    traded_picks = [
        {"season": "2026", "round": 1, "roster_id": 2, "owner_id": 3},
        {"season": "2027", "round": 1, "roster_id": 4, "owner_id": 3},
        {"season": "2027", "round": 1, "roster_id": 4, "owner_id": 1},
    ]
    targets = [
        ProspectTarget(
            prospect_key="star back",
            name="Star Back",
            position="RB",
            priority="must",
            updated_at="2026-12-01",
        )
    ]

    # Contender Team 1 owns 1.01 via Team 4's traded 1st
    orders_contender_first = [[4, 2, 3, 1]] * 200
    res1 = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        traded_picks,
        orders_contender_first,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=2,
        sims=200,
        seed=42,
        targets=targets,
        playoff_teams=2,
    )
    res2 = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        traded_picks,
        orders_contender_first,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=2,
        sims=200,
        seed=42,
        targets=targets,
        playoff_teams=2,
    )
    assert res1 == res2
    assert res1.truncated is False
    assert res1.prospect_count == 8
    assert len(res1.illustrative) == 8

    # Last-row-wins ownership on Team 4's 2027 1st -> Team 1
    r1_t4 = next(
        po for po in res1.pick_outlooks if po.round == 1 and po.original_roster_id == 4
    )
    assert r1_t4.owner_roster_id == 1
    assert r1_t4.owner_team == "Team 1"
    assert r1_t4.original_team == "Team 4"
    assert r1_t4.acquired is True
    assert res1.illustrative[0].owner_roster_id == 1
    assert res1.illustrative[0].acquired is True
    assert res1.illustrative[0].original_team == "Team 4"

    # Team 4 still owns its 2027 2nd and Team 2 still owns its 2027 1st
    r2_t4 = next(
        po for po in res1.pick_outlooks if po.round == 2 and po.original_roster_id == 4
    )
    assert r2_t4.owner_roster_id == 4
    assert r2_t4.acquired is False
    r1_t2 = next(
        po for po in res1.pick_outlooks if po.round == 1 and po.original_roster_id == 2
    )
    assert r1_t2.owner_roster_id == 2
    assert r1_t2.acquired is False

    # Contender Team 1 tilts toward its RB hole at 1.01
    assert res1.illustrative[0].prospect_key == "star back"
    rb_odds_at_101 = next(p for p in r1_t4.prospects if p.prospect_key == "star back")
    assert rb_odds_at_101.priority == "must"
    assert rb_odds_at_101.avail_pct == 1.0
    assert 0.0 <= rb_odds_at_101.taken_pct <= 1.0

    # Rebuilder Team 2 at 1.01 (with identical RB hole, via explicit TeamWindow) stays BPA (WR)
    windows = {
        1: _team_window(1, "Team 1", "contend"),
        2: _team_window(2, "Team 2", "rebuild"),
        3: _team_window(3, "Team 3", "middle_trap"),
        4: _team_window(4, "Team 4", "middle_trap"),
    }
    res_rebuild_first = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        [],
        [[2, 1, 3, 4]] * 200,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=2,
        sims=200,
        seed=42,
        windows=windows,
        playoff_teams=2,
    )
    assert res_rebuild_first.illustrative[0].owner_roster_id == 2
    assert res_rebuild_first.illustrative[0].prospect_key == "jeremiah smith"
    rebuild_pick1_rb = next(
        p
        for p in next(
            po
            for po in res_rebuild_first.pick_outlooks
            if po.round == 1 and po.original_roster_id == 2
        ).prospects
        if p.prospect_key == "star back"
    )
    assert rb_odds_at_101.taken_pct > rebuild_pick1_rb.taken_pct

    # Landing percentiles are bounded and monotonic
    for landing in res1.landings.values():
        assert 1 <= landing.p10_pick <= landing.median_pick <= landing.p90_pick <= 8
        assert len(landing.top_teams) <= 3


def test_simulate_rookie_mock_empty_and_sparse_boards():
    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=4, ppr=1.0)
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"T{i}") for i in range(1, 5)]
    valuations = [_valuation(i, f"T{i}", [], power_rank=i) for i in range(1, 5)]
    orders = [[4, 3, 2, 1]] * 50

    empty_res = simulate_rookie_mock(
        [],
        rosters,
        valuations,
        [],
        orders,
        ["QB", "RB", "WR", "TE"],
        fmt,
        draft_year=2027,
        rounds=2,
        sims=50,
        seed=0,
        playoff_teams=2,
    )
    assert empty_res.illustrative == []
    assert empty_res.landings == {}
    assert empty_res.prospect_count == 0
    assert empty_res.truncated is True
    assert len(empty_res.pick_outlooks) == 8
    assert all(po.prospects == [] for po in empty_res.pick_outlooks)
    assert all(abs(sum(po.slot_odds.values()) - 1.0) < 1e-6 for po in empty_res.pick_outlooks)

    # Sparse board: 6 prospects for 4-team x 2-round mock (8 picks)
    sparse_board = [
        _mock_prospect(f"Prospect {i}", "WR", i, 100.0 - i * 10.0, tier=1, pos_rank=i)
        for i in range(1, 7)
    ]
    sparse_res = simulate_rookie_mock(
        sparse_board,
        rosters,
        valuations,
        [],
        orders,
        ["QB", "RB", "WR", "TE"],
        fmt,
        draft_year=2027,
        rounds=2,
        sims=50,
        seed=7,
        playoff_teams=2,
    )
    assert sparse_res.prospect_count == 6
    assert sparse_res.truncated is True
    assert len(sparse_res.illustrative) == 6
    assert [mp.overall_pick for mp in sparse_res.illustrative] == [1, 2, 3, 4, 5, 6]
    # Picks 2.03 (orig=2) and 2.04 (orig=1) fall beyond 6 available prospects
    r2_late = [
        po
        for po in sparse_res.pick_outlooks
        if po.round == 2 and po.original_roster_id in (1, 2)
    ]
    assert all(po.prospects == [] for po in r2_late)

    # Empty draft_orders fallback never raises ZeroDivisionError
    no_orders_res = simulate_rookie_mock(
        sparse_board,
        rosters,
        valuations,
        [],
        [],
        ["QB", "RB", "WR", "TE"],
        fmt,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=1,
        playoff_teams=2,
    )
    assert len(no_orders_res.illustrative) == 6


def test_simulate_rookie_mock_bimodal_bubble_note():
    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=8, ppr=1.0)
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"T{i}") for i in range(1, 9)]
    valuations = [_valuation(i, f"T{i}", [], power_rank=9 - i) for i in range(1, 9)]
    board = [
        _mock_prospect(f"Prospect {i}", "WR", i, 100.0 - i * 4.0, pos_rank=i)
        for i in range(1, 17)
    ]

    # 8 teams, playoff_teams=4 -> non-playoff <= 4, playoff > 4
    # Team 4 & 5 split 30% / 70% across slots 4 and 5 (both >= 20%)
    # Team 3 & 6 split 85% / 15% across slots 3 and 6 (one side < 20%, no bubble_note)
    orders: list[list[int]] = []
    for t in range(100):
        if t < 30:
            # Team 4 at slot 4 (non-playoff), Team 5 at slot 5 (playoff)
            row = [1, 2, 3, 4, 5, 6, 7, 8]
        elif t < 85:
            # Team 5 at slot 4 (non-playoff), Team 4 at slot 5 (playoff)
            row = [1, 2, 3, 5, 4, 6, 7, 8]
        else:
            # 15% where Team 3 and Team 6 swap across the cutoff (15% < 20%)
            row = [1, 2, 6, 5, 4, 3, 7, 8]
        orders.append(row)

    res_po4 = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        [],
        orders,
        ["QB", "RB", "WR", "TE"],
        fmt,
        draft_year=2027,
        rounds=1,
        sims=100,
        seed=0,
        playoff_teams=4,
    )
    by_orig = {po.original_roster_id: po for po in res_po4.pick_outlooks}
    assert by_orig[4].bubble_note is not None
    assert by_orig[5].bubble_note is not None
    assert by_orig[3].bubble_note is None
    assert by_orig[6].bubble_note is None
    assert by_orig[1].bubble_note is None

    # With playoff_teams=2 (non-playoff <= 6, playoff > 6), slots 4 and 5 are BOTH non-playoff!
    res_po2 = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        [],
        orders,
        ["QB", "RB", "WR", "TE"],
        fmt,
        draft_year=2027,
        rounds=1,
        sims=100,
        seed=0,
        playoff_teams=2,
    )
    by_orig_po2 = {po.original_roster_id: po for po in res_po2.pick_outlooks}
    assert by_orig_po2[4].bubble_note is None
    assert by_orig_po2[5].bubble_note is None


def test_build_class_strategy_reachability_and_trade_up():
    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0)
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"T{i}") for i in range(1, 7)]
    valuations = [_valuation(i, f"T{i}", [], power_rank=7 - i) for i in range(1, 7)]

    # Clear tier drops:
    # - #3 Alpha WR (Tier 1) -> #5 Beta WR (Tier 2) gives a WR cliff at #3 (within +-2 of owned 1.05!)
    # - #8 Far QB (Tier 3) -> #9 Deep QB (Tier 4) is at #8 (3 picks away from 1.05 & 2.05 -> excluded)
    board = [
        _mock_prospect("Top QB", "QB", 1, 130.0, tier=1, pos_rank=1),
        _mock_prospect("Elite RB", "RB", 2, 110.0, tier=1, pos_rank=1),
        _mock_prospect("Alpha WR", "WR", 3, 95.0, tier=1, pos_rank=1),
        _mock_prospect("Solid RB", "RB", 4, 82.0, tier=2, pos_rank=2),
        _mock_prospect("Beta WR", "WR", 5, 72.0, tier=2, pos_rank=2),
        _mock_prospect("Mid QB", "QB", 6, 60.0, tier=3, pos_rank=2),
        _mock_prospect("Flex WR", "WR", 7, 56.0, tier=3, pos_rank=3),
        _mock_prospect("Far QB", "QB", 8, 52.0, tier=3, pos_rank=3),
        _mock_prospect("Deep QB", "QB", 9, 40.0, tier=4, pos_rank=4),
        _mock_prospect("Deep RB", "RB", 10, 36.0, tier=4, pos_rank=3),
        _mock_prospect("Late TE", "TE", 11, 32.0, tier=4, pos_rank=1),
        _mock_prospect("Last WR", "WR", 12, 28.0, tier=4, pos_rank=4),
    ]
    # Team 5 always drafts at 1.05 and 2.05 (overall 5 and 11)
    orders = [[1, 2, 3, 4, 5, 6]] * 200
    mock = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        [],
        orders,
        ["QB", "RB", "WR", "TE"],
        fmt,
        draft_year=2027,
        rounds=2,
        sims=200,
        seed=12,
        playoff_teams=4,
    )

    my_standings = [
        PositionStanding(position="QB", mine=6000, median=5500),
        PositionStanding(position="RB", mine=2000, median=5000),
        PositionStanding(position="WR", mine=5500, median=5200),
        PositionStanding(position="TE", mine=3000, median=3000),
    ]
    targets = [
        ProspectTarget(
            prospect_key="elite rb",
            name="Elite RB",
            position="RB",
            priority="must",
            updated_at="2026-12-01",
        ),
        ProspectTarget(
            prospect_key="mid qb",
            name="Mid QB",
            position="QB",
            priority="target",
            updated_at="2026-12-01",
        ),
        ProspectTarget(
            prospect_key="top qb",
            name="Top QB",
            position="QB",
            priority="fade",
            updated_at="2026-12-01",
        ),
        ProspectTarget(
            prospect_key="offboard sleeper",
            name="Offboard Sleeper",
            position="RB",
            priority="watch",
            updated_at="2026-12-01",
        ),
    ]

    strategy = build_class_strategy(
        mock,
        my_roster_id=5,
        my_window_label="CONTEND",
        my_standings=my_standings,
        targets=targets,
        board=board,
    )
    assert strategy.draft_year == 2027
    assert strategy.window_label == "CONTEND"
    assert strategy.positional_holes == ["RB"]
    assert [p.round for p in strategy.owned_picks] == [1, 2]
    assert all(p.owner_roster_id == 5 for p in strategy.owned_picks)

    by_key = {tr.target.prospect_key: tr for tr in strategy.target_reachability}

    # "must" target Elite RB (#2) is almost never available at 1.05 -> trade-up recommended
    must_rb = by_key["elite rb"]
    assert must_rb.best_owned_pick == "1.05"
    assert must_rb.avail_at_best_pick < 0.30
    assert must_rb.recommended_slot is not None
    assert 1 <= must_rb.recommended_slot < 5
    assert "trade" in must_rb.action.lower()

    # "target" Mid QB (#6) is realistically available at 1.05 -> no trade-up slot needed
    mid_qb = by_key["mid qb"]
    assert mid_qb.best_owned_pick == "1.05"
    assert mid_qb.avail_at_best_pick >= 0.30
    assert mid_qb.recommended_slot is None

    # "fade" target Top QB (#1) never recommends trading up even with <30% availability
    fade_qb = by_key["top qb"]
    assert fade_qb.recommended_slot is None
    assert "fade" in fade_qb.action.lower()

    # Off-board sleeper has None rank/pick projections and no trade-up recommendation
    sleeper = by_key["offboard sleeper"]
    assert sleeper.class_rank is None
    assert sleeper.p10_pick is None
    assert sleeper.recommended_slot is None

    # Tier cliffs include WR drop near 1.05 (#3) and exclude Far QB drop (#8, >2 picks away)
    assert any("WR" in c for c in strategy.tier_cliffs)
    assert not any("Far QB" in c for c in strategy.tier_cliffs)

    # Team with zero owned picks still gets trade-in guidance for must/target prospects
    no_picks_strategy = build_class_strategy(
        mock,
        my_roster_id=99,
        my_window_label="CONTEND",
        my_standings=my_standings,
        targets=targets,
        board=board,
    )
    assert no_picks_strategy.owned_picks == []
    assert no_picks_strategy.tier_cliffs == []
    no_picks_by_key = {tr.target.prospect_key: tr for tr in no_picks_strategy.target_reachability}
    assert no_picks_by_key["elite rb"].best_owned_pick is None
    assert no_picks_by_key["elite rb"].recommended_slot is not None
    assert no_picks_by_key["top qb"].recommended_slot is None


def test_prospects_enrichment_secondary_fallback_and_bool_traded_pick_guard():
    from ff.analysis.prospects import _traded_owner_map

    # 1. Cross-position by_key fallback is dropped in _enrich_from_espn
    espn_qb = _espn_prospect("Alex Smith", "QB", espn_id="500", college="Utah", nfl_overall_rank=1)
    market_rb = Prospect(
        prospect_key="alex smith",
        name="Alex Smith",
        position="RB",
        draft_year=2027,
        market_value=5000,
        source="market",
        source_label="Market",
    )
    market_other_wr = Prospect(
        prospect_key="sec only",
        name="Sec Only",
        position="WR",
        draft_year=2027,
        market_value=None,
        secondary_value=6100,
        source="market",
        source_label="Market",
    )
    market_third = Prospect(
        prospect_key="fc lower",
        name="FC Lower",
        position="WR",
        draft_year=2027,
        market_value=4000,
        secondary_value=3900,
        source="market",
        source_label="Market",
    )

    board = build_prospect_board(
        fmt=Format(superflex=True),
        num_teams=12,
        rounds=3,
        source="market",
        espn_raw=[espn_qb],
        market_raw=[market_rb, market_other_wr, market_third],
    )
    by_key = {p.prospect_key: p for p in board}
    # Alex Smith RB must NOT get Alex Smith QB's Utah college
    assert by_key["alex smith"].college is None
    # Sec Only falls back to secondary_value (6100) for class_score and ranks #1
    assert by_key["sec only"].class_score == 6100.0
    assert by_key["sec only"].class_rank == 1

    # 2. _traded_owner_map rejects bool values in round/roster_id/owner_id
    owners = _traded_owner_map(
        [
            {"season": "2027", "round": True, "roster_id": 1, "owner_id": 2},
            {"season": "2027", "round": 1, "roster_id": False, "owner_id": 2},
            {"season": "2027", "round": 1, "roster_id": 1, "owner_id": True},
        ],
        2027,
        {0, 1, 2},
    )
    assert owners == {}


def test_simulate_rookie_mock_splits_round1_and_later_round_orders():
    fmt6 = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0)
    rosters6 = [Roster(roster_id=i, owner_id=str(i), team_name=f"T{i}") for i in range(1, 7)]
    vals6 = [_valuation(i, f"T{i}", [], power_rank=7 - i) for i in range(1, 7)]
    board = [
        _mock_prospect(f"Prospect {i}", "WR", i, 120.0 - i * 5.0, tier=1, pos_rank=i)
        for i in range(1, 13)
    ]

    # Team 1 picks 1st in R1 (lottery) and 6th in R2 (reverse standings); Team 6 does the opposite.
    r1_orders = [[1, 2, 3, 4, 5, 6]] * 20
    later_orders = [[6, 5, 4, 3, 2, 1]] * 20
    res = simulate_rookie_mock(
        board,
        rosters6,
        vals6,
        [],
        r1_orders,
        ["QB", "RB", "WR", "TE"],
        fmt6,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=0,
        later_draft_orders=later_orders,
    )
    by_key = {(po.round, po.original_roster_id): po for po in res.pick_outlooks}
    assert by_key[(1, 1)].expected_slot == 1.0 and by_key[(2, 1)].expected_slot == 6.0
    assert by_key[(1, 6)].expected_slot == 6.0 and by_key[(2, 6)].expected_slot == 1.0
    assert by_key[(1, 1)].slot_odds == {1: 1.0} and by_key[(2, 1)].slot_odds == {6: 1.0}
    assert by_key[(1, 6)].slot_odds == {6: 1.0} and by_key[(2, 6)].slot_odds == {1: 1.0}

    # Illustrative mock picks match R1 vs R2 slot ownership.
    ill = {(mp.round, mp.slot): mp.owner_roster_id for mp in res.illustrative}
    assert ill[(1, 1)] == 1 and ill[(2, 1)] == 6
    assert ill[(1, 6)] == 6 and ill[(2, 6)] == 1

    # Deterministic across calls and when expected slots tie in R2 (teams 2 & 3 average slot 2.5).
    tied_later = [[6, 2, 3, 4, 5, 1], [6, 3, 2, 4, 5, 1]] * 10
    tied_res_a = simulate_rookie_mock(
        board,
        rosters6,
        vals6,
        [],
        r1_orders,
        ["QB", "RB", "WR", "TE"],
        fmt6,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=0,
        later_draft_orders=tied_later,
    )
    tied_res_b = simulate_rookie_mock(
        board,
        rosters6,
        vals6,
        [],
        r1_orders,
        ["QB", "RB", "WR", "TE"],
        fmt6,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=0,
        later_draft_orders=tied_later,
    )
    assert tied_res_a == tied_res_b
    tied_ill = {(mp.round, mp.slot): mp.owner_roster_id for mp in tied_res_a.illustrative}
    assert tied_ill[(2, 2)] == 2 and tied_ill[(2, 3)] == 3

    # Backward compatibility: later_draft_orders=None matches passing r1_orders for both.
    default_res = simulate_rookie_mock(
        board,
        rosters6,
        vals6,
        [],
        r1_orders,
        ["QB", "RB", "WR", "TE"],
        fmt6,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=0,
    )
    same_res = simulate_rookie_mock(
        board,
        rosters6,
        vals6,
        [],
        r1_orders,
        ["QB", "RB", "WR", "TE"],
        fmt6,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=0,
        later_draft_orders=r1_orders,
    )
    assert default_res == same_res


def _reference_linear_rookie_mock(
    board,
    rosters,
    valuations,
    traded_picks,
    draft_orders,
    roster_positions,
    fmt,
    *,
    draft_year,
    rounds=2,
    sims=1000,
    seed=0,
    targets=(),
    windows=None,
    playoff_teams=6,
    later_draft_orders=None,
):
    """Reference linear-scan implementation of simulate_rookie_mock for equivalence tests."""
    import math
    import random
    import sys

    from ff.analysis import prospects as pmod
    from ff.contracts import MockDraftResult, ProspectLanding

    del fmt
    rounds_clean = max(0, int(rounds))
    n_sims = max(0, int(sims))
    deduped_board = pmod._dedup_by_key(board)
    prospects = sorted(
        deduped_board,
        key=lambda p: (
            p.class_rank if p.class_rank > 0 else sys.maxsize,
            -p.class_score,
            p.prospect_key,
        ),
    )
    source_label = prospects[0].source_label if prospects else ""
    num_teams = len(rosters)
    roster_ids = [r.roster_id for r in rosters]
    valid_rids = set(roster_ids)
    val_by_id = {v.roster_id: v for v in valuations}
    team_names = {}
    for r in rosters:
        v = val_by_id.get(r.roster_id)
        if r.team_name and r.team_name != "Unknown":
            team_names[r.roster_id] = r.team_name
        elif v is not None and v.team_name:
            team_names[r.roster_id] = v.team_name
        else:
            team_names[r.roster_id] = r.team_name or f"Team {r.roster_id}"

    current_owner = pmod._traded_owner_map(traded_picks, draft_year, valid_rids)
    r1_orders = pmod._normalize_draft_orders(draft_orders, roster_ids, val_by_id)
    later_orders = (
        r1_orders
        if later_draft_orders is None
        else pmod._normalize_draft_orders(later_draft_orders, roster_ids, val_by_id)
    )
    r1_slot_counts, r1_expected_slot, r1_slot_denom = pmod._compute_slot_stats(
        r1_orders, roster_ids, n_sims
    )
    if later_orders is r1_orders:
        later_slot_counts, later_expected_slot, later_slot_denom = (
            r1_slot_counts,
            r1_expected_slot,
            r1_slot_denom,
        )
    else:
        later_slot_counts, later_expected_slot, later_slot_denom = pmod._compute_slot_stats(
            later_orders, roster_ids, n_sims
        )

    max_picks = rounds_clean * num_teams
    total_picks = min(max_picks, len(prospects))
    truncated = max_picks > 0 and len(prospects) < max_picks

    team_modes, team_holes, team_tilts = pmod._team_need_profiles(
        rosters, val_by_id, team_names, roster_positions, windows
    )
    team_mults = {
        rid: {pos: 1.0 + tilt for pos, tilt in pos_tilts.items()}
        for rid, pos_tilts in team_tilts.items()
    }
    priority_by_key = {t.prospect_key: t.priority for t in (targets or ())}

    num_prospects = len(prospects)
    base_scores = [
        p.class_score
        if p.class_score > 0.0
        else 100.0 / ((p.class_rank if p.class_rank > 0 else idx + 1) ** 0.55)
        for idx, p in enumerate(prospects)
    ]
    positions = [p.position for p in prospects]

    avail_counts = {
        (rnd, rid): [0] * num_prospects
        for rnd in range(1, rounds_clean + 1)
        for rid in roster_ids
    }
    taken_counts = {
        (rnd, rid): [0] * num_prospects
        for rnd in range(1, rounds_clean + 1)
        for rid in roster_ids
    }
    landing_picks = [[] for _ in range(num_prospects)]
    landing_team_counts = [{} for _ in range(num_prospects)]

    rng = random.Random(seed)
    for t in range(n_sims):
        r1_order = r1_orders[t % len(r1_orders)]
        later_order = later_orders[t % len(later_orders)]
        trial_scores = [
            base_scores[i] * math.exp(rng.gauss(0.0, pmod._MOCK_SIGMA))
            for i in range(num_prospects)
        ]
        remaining = list(range(num_prospects))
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
                mults = team_mults[owner_rid]

                a_counts = avail_counts[pick_key]
                best_pos_in_rem = 0
                best_idx = remaining[0]
                best_val = -1.0
                for pos_in_rem, p_idx in enumerate(remaining):
                    a_counts[p_idx] += 1
                    score = trial_scores[p_idx] * mults.get(positions[p_idx], 1.0)
                    if score > best_val:
                        best_val = score
                        best_idx = p_idx
                        best_pos_in_rem = pos_in_rem

                remaining.pop(best_pos_in_rem)
                taken_counts[pick_key][best_idx] += 1
                landing_picks[best_idx].append(overall_pick)
                team_counts = landing_team_counts[best_idx]
                team_counts[owner_rid] = team_counts.get(owner_rid, 0) + 1

    pick_outlooks = pmod._build_pick_outlooks(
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
    landings = {}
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
            p10_pick=pmod._percentile(sorted_picks, 0.10),
            median_pick=pmod._percentile(sorted_picks, 0.50),
            p90_pick=pmod._percentile(sorted_picks, 0.90),
            top_teams=[
                (team_names[rid], round(cnt / n_sims, 4)) for rid, cnt in top_team_rows
            ],
        )
    expected_r1_order = sorted(roster_ids, key=lambda rid: (r1_expected_slot[rid], rid))
    expected_later_order = sorted(roster_ids, key=lambda rid: (later_expected_slot[rid], rid))
    illustrative = pmod._build_illustrative_mock(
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


def test_simulate_rookie_mock_matches_reference_linear_scan(monkeypatch):
    from ff.analysis import prospects as pmod

    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0)
    roster_positions = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "SUPER_FLEX", "BN"]
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"Team {i}") for i in range(1, 7)]
    pos_cycle = ["QB", "RB", "WR", "TE"]
    valuations = [
        _valuation(
            i,
            f"Team {i}",
            [
                Asset(
                    id=f"p_{i}_{j}",
                    name=f"P{i}_{j}",
                    position=pos_cycle[(j + i) % 4],
                    value=max(500, 8000 - j * 700 - i * 200),
                )
                for j in range(10)
            ],
            power_rank=i,
        )
        for i in range(1, 7)
    ]
    traded_picks = [
        {"season": "2027", "round": 1, "roster_id": 6, "owner_id": 1},
        {"season": "2027", "round": 2, "roster_id": 2, "owner_id": 5},
    ]
    orders = [
        [6, 5, 4, 3, 2, 1],
        [5, 6, 3, 4, 1, 2],
        [6, 4, 5, 2, 3, 1],
    ]
    later_orders = [
        [6, 5, 4, 3, 2, 1],
        [4, 5, 6, 1, 2, 3],
    ]
    targets = [
        ProspectTarget(
            prospect_key="prospect 1",
            name="Prospect 1",
            position="WR",
            priority="must",
            updated_at="2026-12-01",
        ),
        ProspectTarget(
            prospect_key="prospect 5",
            name="Prospect 5",
            position="QB",
            priority="target",
            updated_at="2026-12-01",
        ),
    ]
    windows = {
        1: _team_window(1, "Team 1", "contend"),
        2: _team_window(2, "Team 2", "contend"),
        3: _team_window(3, "Team 3", "middle_trap"),
        4: _team_window(4, "Team 4", "middle_trap"),
        5: _team_window(5, "Team 5", "rebuild"),
        6: _team_window(6, "Team 6", "rebuild"),
    }

    # 1. Normal draft (30 prospects > 6 * 3 = 18 picks), including an unknown position ("K")
    full_board = [
        _mock_prospect(
            f"Prospect {k}",
            pos_cycle[k % 4],
            k,
            100.0 - k * 2.5,
            tier=(k - 1) // 5 + 1,
            pos_rank=(k - 1) // 4 + 1,
        )
        for k in range(1, 30)
    ]
    # Add a prospect with a position outside _STANDING_POSITIONS via model_construct
    full_board.append(
        Prospect.model_construct(
            prospect_key="kicker prospect",
            name="Kicker Prospect",
            position="K",
            draft_year=2027,
            source="espn",
            source_label="ESPN->Fantasy",
            class_score=85.0,
            class_rank=30,
            pos_rank=1,
            tier=1,
            expected_pick_low=1,
            expected_pick_high=10,
        )
    )
    actual_normal = simulate_rookie_mock(
        full_board,
        rosters,
        valuations,
        traded_picks,
        orders,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=3,
        sims=150,
        seed=123,
        targets=targets,
        windows=windows,
        playoff_teams=2,
        later_draft_orders=later_orders,
    )
    ref_normal = _reference_linear_rookie_mock(
        full_board,
        rosters,
        valuations,
        traded_picks,
        orders,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=3,
        sims=150,
        seed=123,
        targets=targets,
        windows=windows,
        playoff_teams=2,
        later_draft_orders=later_orders,
    )
    assert actual_normal == ref_normal

    # 2. Truncated draft (9 prospects < 6 * 2 = 12 picks) with varying orders so
    #    reached_counts differs across picks (some == n_sims, some partial, some == 0)
    truncated_board = full_board[:9]
    actual_trunc = simulate_rookie_mock(
        truncated_board,
        rosters,
        valuations,
        traded_picks,
        orders,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=2,
        sims=120,
        seed=99,
        targets=targets,
        windows=windows,
        playoff_teams=2,
        later_draft_orders=later_orders,
    )
    ref_trunc = _reference_linear_rookie_mock(
        truncated_board,
        rosters,
        valuations,
        traded_picks,
        orders,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=2,
        sims=120,
        seed=99,
        targets=targets,
        windows=windows,
        playoff_teams=2,
        later_draft_orders=later_orders,
    )
    assert actual_trunc.truncated is True
    assert actual_trunc == ref_trunc

    # 3. Exact score ties within and across position buckets (sigma=0, identical base_scores)
    tied_board = [
        _mock_prospect("Tie WR 1", "WR", 1, 50.0, tier=1, pos_rank=1),
        _mock_prospect("Tie RB 1", "RB", 2, 50.0, tier=1, pos_rank=1),
        _mock_prospect("Tie WR 2", "WR", 3, 50.0, tier=1, pos_rank=2),
        _mock_prospect("Tie QB 1", "QB", 4, 50.0, tier=1, pos_rank=1),
        _mock_prospect("Tie RB 2", "RB", 5, 50.0, tier=1, pos_rank=2),
        _mock_prospect("Tie TE 1", "TE", 6, 50.0, tier=1, pos_rank=1),
    ]
    zero_vals = [_valuation(i, f"Team {i}", [], power_rank=i) for i in range(1, 7)]
    monkeypatch.setattr(pmod, "_MOCK_SIGMA", 0.0)
    actual_ties = simulate_rookie_mock(
        tied_board,
        rosters,
        zero_vals,
        [],
        [[1, 2, 3, 4, 5, 6]],
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=1,
        sims=10,
        seed=7,
    )
    ref_ties = _reference_linear_rookie_mock(
        tied_board,
        rosters,
        zero_vals,
        [],
        [[1, 2, 3, 4, 5, 6]],
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=1,
        sims=10,
        seed=7,
    )
    assert actual_ties == ref_ties


def test_simulate_rookie_mock_batches_startable_value_calls(monkeypatch):
    from ff.analysis import fit as fitmod

    num_teams = 12
    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=num_teams, ppr=1.0)
    roster_positions = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "SUPER_FLEX", "BN"]
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"Team {i}") for i in range(1, num_teams + 1)]
    pos_cycle = ["QB", "RB", "WR", "TE"]
    valuations = [
        _valuation(
            i,
            f"Team {i}",
            [
                Asset(id=f"a_{i}_{j}", name=f"A{i}_{j}", position=pos_cycle[j % 4], value=5000 - j * 200)
                for j in range(12)
            ],
            power_rank=i,
        )
        for i in range(1, num_teams + 1)
    ]
    board = [
        _mock_prospect(f"P{k}", pos_cycle[k % 4], k, 100.0 - k, tier=1, pos_rank=(k - 1) // 4 + 1)
        for k in range(1, 25)
    ]
    orders = [list(range(num_teams, 0, -1))]

    calls = 0
    orig_startable = fitmod.startable_value

    def counting_startable(assets, rp):
        nonlocal calls
        calls += 1
        return orig_startable(assets, rp)

    monkeypatch.setattr(fitmod, "startable_value", counting_startable)
    simulate_rookie_mock(
        board,
        rosters,
        valuations,
        [],
        orders,
        roster_positions,
        fmt,
        draft_year=2027,
        rounds=2,
        sims=20,
        seed=42,
    )
    # Must run once per roster (12), not T * (T + 1) = 156.
    assert calls == num_teams



