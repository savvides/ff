from __future__ import annotations

from datetime import date

import pytest

from ff.analysis.prospects import (
    build_prospect_board,
    compute_stock_moves,
    translate_espn_board,
)
from ff.contracts import Format, Prospect, ProspectSnapshot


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
