from datetime import datetime, timedelta, timezone

import pytest

from ff.analysis.compare import compare_players, resolve_player
from ff.contracts import Roster
from ff.contracts.models import NewsImpact, WeeklyContext, WeeklyPlayer

META = {"a": {"full_name": "Nico Collins", "position": "WR"},
        "b": {"full_name": "Cooper Kupp", "position": "WR"},
        "c": {"full_name": "John Collins", "position": "WR"}}


def test_names_require_unique_alias_and_support_full_name_initials_ids():
    assert resolve_player("Nico Collins", META) == "a"
    assert resolve_player("N. Collins", META) == "a"
    assert resolve_player("a", META) == "a"
    with pytest.raises(ValueError, match="ambiguous"):
        resolve_player("Collins", META)
    with pytest.raises(ValueError, match="not found"):
        resolve_player("Cooper Kup", META)


def test_id_lookup_survives_missing_name_metadata():
    assert resolve_player("9001", {"9001": {}}) == "9001"


def compare(slots=None, locked=False):
    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    weekly = WeeklyContext(as_of=now, players={p: WeeklyPlayer(
        game_status="scheduled", kickoff=now + timedelta(hours=1)) for p in META})
    if locked:
        weekly.players["a"] = WeeklyPlayer(game_status="final", actual=-2)
    roster = Roster(roster_id=1, player_ids=list(META), starters=["a"])
    return compare_players(["a", "b"], roster, {"a": {"rec": 10}, "b": {"rec": 8}, "c": {"rec": 6}},
                           {"rec": 1}, slots or ["WR", "BN", "BN"], META, weekly, "2026", 3)


def test_comparison_measures_whole_lineup_difference():
    result = compare()
    assert result.difference == 2
    assert result.options[0].lineup.total == 10
    assert "Start Nico Collins" in result.recommendation


def test_both_can_belong_in_lineup():
    result = compare(["WR", "FLEX", "BN"])
    assert "Both players" in result.recommendation
    assert [o.lineup.total for o in result.options] == [16, 14]
    assert result.baseline.total == 18


def test_locked_choice_cannot_be_removed():
    result = compare(locked=True)
    assert result.options[0].lineup.total == -2
    assert result.options[1].lineup is None
    assert "locked" in result.options[1].reason
    assert result.recommendation.startswith("Keep Nico Collins in the locked slot")


def test_unowned_player_is_not_a_start_sit_option():
    with pytest.raises(ValueError, match="both players"):
        compare_players(["a", "b"], Roster(roster_id=1, player_ids=["a"]), {}, {}, ["WR"], META,
                        WeeklyContext(as_of=datetime.now(timezone.utc)), "2026", 3)


def test_resolve_player_prefers_active_over_inactive_and_keeps_active_ties_ambiguous():
    meta_active_vs_inactive = {
        "4984": {"full_name": "Josh Allen", "position": "QB", "active": True},
        "9991": {"full_name": "Josh Allen", "position": "OL", "active": False},
    }
    assert resolve_player("Josh Allen", meta_active_vs_inactive) == "4984"

    meta_missing_active_flag = {
        "4984": {"full_name": "Josh Allen", "position": "QB"},
        "9991": {"full_name": "Josh Allen", "position": "OL", "active": False},
    }
    assert resolve_player("Josh Allen", meta_missing_active_flag) == "4984"

    meta_two_active = {
        "1": {"full_name": "Josh Allen", "active": True},
        "2": {"full_name": "Josh Allen", "active": True},
        "3": {"full_name": "Josh Allen", "active": False},
    }
    with pytest.raises(ValueError, match="ambiguous"):
        resolve_player("Josh Allen", meta_two_active)

    meta_unique_inactive = {
        "9991": {"full_name": "Andrew Luck", "position": "QB", "active": False},
    }
    assert resolve_player("Andrew Luck", meta_unique_inactive) == "9991"
    assert resolve_player("9991", meta_unique_inactive) == "9991"


def test_compare_players_uses_adjusted_total_and_surfaces_news_block():
    now = datetime(2026, 9, 27, tzinfo=timezone.utc)
    roster = Roster(roster_id=1, player_ids=["a", "b", "c"], starters=["a"])
    projections = {"a": {"rec": 10}, "b": {"rec": 9}, "c": {"rec": 5}}

    # Case 1: Option A blocked by severe negative news
    blocked_weekly = WeeklyContext(
        as_of=now,
        players={
            "a": WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(hours=1),
                news_impact=NewsImpact(
                    sentiment="negative",
                    block_weekly=True,
                    multiplier=0.0,
                    reason="ruled out",
                    headline="Nico Collins ruled out",
                    source="rules",
                ),
            ),
            "b": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=1)),
            "c": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=1)),
        },
    )
    blocked = compare_players(
        ["a", "b"], roster, projections, {"rec": 1}, ["WR", "BN", "BN"], META, blocked_weekly, "2026", 3
    )
    opt_a, opt_b = blocked.options
    assert opt_a.lineup is None
    assert opt_a.reason is not None and "news" in opt_a.reason.lower()
    assert opt_a.projected_points == 10.0
    assert opt_a.adjusted_points == 0.0
    assert opt_a.news_sentiment == "negative"
    assert opt_a.news_note == "ruled out"
    assert opt_b.lineup is not None
    assert "Start Cooper Kupp" in blocked.recommendation

    # Case 2: Close unblocked pair picks higher adjusted_total while preserving raw projected_points
    adj_weekly = WeeklyContext(
        as_of=now,
        players={
            "a": WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(hours=1),
                news_impact=NewsImpact(
                    sentiment="negative",
                    block_weekly=False,
                    multiplier=0.8,
                    reason="limited snaps",
                    headline="Nico Collins limited snaps",
                    source="rules",
                ),
            ),
            "b": WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(hours=1),
                news_impact=NewsImpact(
                    sentiment="positive",
                    block_weekly=False,
                    multiplier=1.1,
                    reason="target boost",
                    headline="Cooper Kupp sees more targets",
                    source="rules",
                ),
            ),
            "c": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(hours=1)),
        },
    )
    adj = compare_players(
        ["a", "b"], roster, projections, {"rec": 1}, ["WR", "BN", "BN"], META, adj_weekly, "2026", 3
    )
    assert adj.options[0].projected_points == 10.0
    assert adj.options[0].adjusted_points == 8.0
    assert adj.options[1].projected_points == 9.0
    assert adj.options[1].adjusted_points == 9.9
    assert adj.difference == 1.9
    assert "Start Cooper Kupp" in adj.recommendation
    assert "+1.90" in adj.recommendation
