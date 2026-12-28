from datetime import datetime, timedelta, timezone

import pytest

from ff.analysis.weekly_waivers import weekly_waivers
from ff.contracts import Roster
from ff.contracts.models import NewsImpact, WeeklyContext, WeeklyPlayer


def run(position=None, limit=20, updates=None, trending=None):
    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {"own": {"position": "WR", "full_name": "Own"},
            "rival": {"position": "WR", "full_name": "Rival"},
            "new": {"position": "WR", "full_name": "New"},
            "depth": {"position": "WR", "full_name": "Depth"},
            "rb": {"position": "RB", "full_name": "Runner"},
            "k": {"position": "K", "full_name": "Kicker"}}
    projections = {p: {"rec": n} for p, n in zip(meta, [5, 40, 10, 2, 20, 50])}
    facts = {p: WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2)) for p in meta}
    facts.update(updates or {})
    roster = Roster(roster_id=1, player_ids=["own"], starters=["own", "0"])
    return weekly_waivers(roster, [roster, Roster(roster_id=2, player_ids=["rival"])], projections,
                          {"rec": 1}, ["WR", "RB", "BN"], meta, WeeklyContext(as_of=now, players=facts),
                          "2026", 3, position=position, limit=limit, trending_ids=trending)


def test_full_pool_ranked_by_team_gain_filters_before_limit():
    result = run(position="WR", limit=1)
    assert result.candidates_evaluated == 2
    assert [t.player_id for t in result.targets] == ["new"]
    assert result.targets[0].lineup_gain == 5
    assert result.targets[0].displaced == ["Own"]
    assert result.baseline.total == 5


def test_owned_and_unusable_positions_never_included_and_depth_zero():
    result = run()
    assert [t.player_id for t in result.targets] == ["rb", "new", "depth"]
    assert [t.lineup_gain for t in result.targets] == [20, 5, 0]


@pytest.mark.parametrize("fact", [WeeklyPlayer(), WeeklyPlayer(game_status="final", actual=40),
                                   WeeklyPlayer(game_status="bye"),
                                   WeeklyPlayer(game_status="scheduled", injury_status="Out")])
def test_unverified_started_bye_or_out_candidate_is_excluded(fact):
    assert "new" not in [t.player_id for t in run(updates={"new": fact}).targets]


def test_trending_is_only_a_filter_when_explicit():
    assert [t.player_id for t in run(trending={"depth"}).targets] == ["depth"]
    assert "new" in [t.player_id for t in run().targets]


def test_locked_existing_starter_cannot_be_displaced():
    result = run(position="WR", updates={"own": WeeklyPlayer(game_status="final", actual=0)})
    assert all(t.lineup_gain == 0 for t in result.targets)
    assert result.baseline.slots[0].player_id == "own"


def test_weekly_waivers_excludes_blocked_news_and_warns():
    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {
        "own": {"position": "RB", "full_name": "Own RB"},
        "jordan": {"position": "RB", "full_name": "Jawhar Jordan"},
        "healthy": {"position": "RB", "full_name": "Healthy RB"},
    }
    projections = {
        "own": {"rec": 5},
        "jordan": {"rec": 12},
        "healthy": {"rec": 8},
    }
    facts = {
        "own": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2)),
        "jordan": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="negative",
                block_weekly=True,
                multiplier=0.0,
                reason="ruled out",
                headline="Jawhar Jordan ruled out for Week 3",
                source="rules",
            ),
        ),
        "healthy": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="positive",
                block_weekly=False,
                multiplier=1.1,
                reason="expanded role",
                headline="Healthy RB expected to lead backfield",
                source="rules",
            ),
        ),
    }
    roster = Roster(roster_id=1, player_ids=["own"], starters=["own"])
    result = weekly_waivers(
        roster,
        [roster],
        projections,
        {"rec": 1},
        ["RB", "BN"],
        meta,
        WeeklyContext(as_of=now, players=facts),
        "2026",
        3,
    )
    assert [t.player_id for t in result.targets] == ["healthy"]
    target = result.targets[0]
    assert target.projected_points == 8.0
    assert target.adjusted_points == 8.8
    assert target.lineup_gain == 3.8
    assert target.news_sentiment == "positive"
    assert target.news_note == "expanded role"
    assert any(
        w.startswith("Excluded by severe negative news: Jawhar Jordan (ruled out).")
        for w in result.warnings
    )


def test_weekly_waivers_ranks_by_news_adjusted_gain():
    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {
        "own": {"position": "WR", "full_name": "Own WR"},
        "raw_hi": {"position": "WR", "full_name": "Raw High"},
        "adj_hi": {"position": "WR", "full_name": "Adjusted High"},
    }
    projections = {
        "own": {"rec": 5},
        "raw_hi": {"rec": 12},
        "adj_hi": {"rec": 10},
    }
    facts = {
        "own": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2)),
        "raw_hi": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="negative",
                multiplier=0.75,
                reason="snap count limit",
                headline="Raw High on pitch count",
                source="rules",
            ),
        ),
        "adj_hi": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="positive",
                multiplier=1.1,
                reason="WR1 injured",
                headline="Adjusted High promoted to WR1",
                source="rules",
            ),
        ),
    }
    roster = Roster(roster_id=1, player_ids=["own"], starters=["own"])
    result = weekly_waivers(
        roster,
        [roster],
        projections,
        {"rec": 1},
        ["WR", "BN"],
        meta,
        WeeklyContext(as_of=now, players=facts),
        "2026",
        3,
    )
    assert [t.player_id for t in result.targets] == ["adj_hi", "raw_hi"]
    assert result.targets[0].projected_points == 10.0
    assert result.targets[0].adjusted_points == 11.0
    assert result.targets[0].lineup_gain == 6.0
    assert result.targets[1].projected_points == 12.0
    assert result.targets[1].adjusted_points == 9.0
    assert result.targets[1].lineup_gain == 4.0


def test_weekly_waiver_shortlist_prioritizes_lineup_gain_over_raw_qb_points():
    from ff.analysis import weekly_waiver_shortlist

    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {
        "own_qb": {"position": "QB", "full_name": "Starter QB"},
        "own_te": {"position": "TE", "full_name": "Starter TE"},
        "waiver_qb": {"position": "QB", "full_name": "Backup QB"},
        "waiver_te": {"position": "TE", "full_name": "Upgrade TE"},
        "rival_te": {"position": "TE", "full_name": "Rival TE"},
        "out_te": {"position": "TE", "full_name": "Out TE"},
    }
    projections = {
        "own_qb": {"rec": 25},
        "own_te": {"rec": 3},
        "waiver_qb": {"rec": 20},  # 0 lineup gain
        "waiver_te": {"rec": 10},  # +7 lineup gain
        "rival_te": {"rec": 30},   # rostered
        "out_te": {"rec": 15},     # unavailable
    }
    facts = {
        p: WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2))
        for p in meta
    }
    facts["out_te"] = WeeklyPlayer(
        game_status="scheduled",
        kickoff=now + timedelta(hours=2),
        injury_status="Out",
    )
    roster = Roster(roster_id=1, player_ids=["own_qb", "own_te"], starters=["own_qb", "own_te"])
    rival = Roster(roster_id=2, player_ids=["rival_te"])
    shortlist = weekly_waiver_shortlist(
        roster,
        [roster, rival],
        projections,
        {"rec": 1},
        ["QB", "TE", "BN"],
        meta,
        WeeklyContext(as_of=now, players=facts),
        "2026",
        3,
        limit=1,
    )
    assert shortlist == ["waiver_te", "waiver_qb"]


def test_weekly_waiver_shortlist_strips_news_for_ranking_but_excludes_blocked():
    from ff.analysis import weekly_waiver_shortlist

    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {
        "own": {"position": "WR", "full_name": "Own WR"},
        "raw_hi": {"position": "WR", "full_name": "Raw High"},
        "adj_hi": {"position": "WR", "full_name": "Adjusted High"},
        "blocked": {"position": "WR", "full_name": "Blocked WR"},
    }
    projections = {
        "own": {"rec": 5},
        "raw_hi": {"rec": 12},
        "adj_hi": {"rec": 10},
        "blocked": {"rec": 20},
    }
    facts = {
        "own": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2)),
        "raw_hi": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="negative",
                multiplier=0.5,
                reason="snap count limit",
                headline="Raw High on pitch count",
                source="rules",
            ),
        ),
        "adj_hi": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="positive",
                multiplier=1.5,
                reason="WR1 injured",
                headline="Adjusted High promoted to WR1",
                source="rules",
            ),
        ),
        "blocked": WeeklyPlayer(
            game_status="scheduled",
            kickoff=now + timedelta(hours=2),
            news_impact=NewsImpact(
                sentiment="negative",
                block_weekly=True,
                multiplier=0.0,
                reason="ruled out",
                headline="Blocked WR ruled out",
                source="rules",
            ),
        ),
    }
    roster = Roster(roster_id=1, player_ids=["own"], starters=["own"])
    shortlist = weekly_waiver_shortlist(
        roster,
        [roster],
        projections,
        {"rec": 1},
        ["WR", "BN"],
        meta,
        WeeklyContext(as_of=now, players=facts),
        "2026",
        3,
    )
    assert shortlist == ["raw_hi", "adj_hi"]


def test_weekly_waiver_shortlist_rejects_invalid_position():
    from ff.analysis import weekly_waiver_shortlist

    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {"own": {"position": "WR", "full_name": "Own WR"}}
    projections = {"own": {"rec": 5}}
    facts = {"own": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2))}
    roster = Roster(roster_id=1, player_ids=["own"], starters=["own"])
    with pytest.raises(ValueError, match="Requested position is not a starting position"):
        weekly_waiver_shortlist(
            roster,
            [roster],
            projections,
            {"rec": 1},
            ["WR", "BN"],
            meta,
            WeeklyContext(as_of=now, players=facts),
            "2026",
            3,
            position="K",
        )


def test_weekly_waiver_shortlist_respects_max_limit_cap():
    from ff.analysis import weekly_waiver_shortlist

    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    meta = {"own": {"position": "WR", "full_name": "Own WR"}}
    projections = {"own": {"rec": 5}}
    facts = {"own": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2))}
    for i in range(45):
        pid = f"wr_{i:02d}"
        meta[pid] = {"position": "WR", "full_name": f"WR {i:02d}"}
        projections[pid] = {"rec": 100 - i}
        facts[pid] = WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=2))
    roster = Roster(roster_id=1, player_ids=["own"], starters=["own"])
    weekly = WeeklyContext(as_of=now, players=facts)

    default_floor = weekly_waiver_shortlist(
        roster, [roster], projections, {"rec": 1}, ["WR", "BN"], meta, weekly, "2026", 3, limit=5
    )
    assert len(default_floor) == 30
    assert default_floor[0] == "wr_00"
    assert default_floor[-1] == "wr_29"

    expanded = weekly_waiver_shortlist(
        roster, [roster], projections, {"rec": 1}, ["WR", "BN"], meta, weekly, "2026", 3, limit=20
    )
    assert len(expanded) == 40
    assert expanded[0] == "wr_00"
    assert expanded[-1] == "wr_39"

