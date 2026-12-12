"""Regression tests for audit2 group B (weekly, news, cleanup, compare)."""

from datetime import datetime, timedelta, timezone

import pytest
import responses

from ff.analysis import optimal_lineup
from ff.analysis.cleanup import designation, ir_eligible_statuses
from ff.analysis.compare import resolve_player
from ff.analysis.news import build_news_review, build_player_brief
from ff.contracts import FeedStatus, NewsItem, Roster
from ff.services.weekly import SCHEDULE, SCOREBOARD, build_weekly, load_weekly
from ff.sleeper import SleeperClient

NOW = datetime(2026, 9, 27, tzinfo=timezone.utc)


def test_inactive_with_ir_tag_is_ir_eligible_in_plain_ir_league():
    hurts = {"status": "Inactive", "injury_status": "IR"}
    assert designation(hurts) == "IR"
    assert designation(hurts).lower() in ir_eligible_statuses({})
    assert designation({"status": "Inactive", "injury_status": None}) == "Inactive"
    assert designation({"status": "Inactive", "injury_status": "Questionable"}) == "Inactive"  # only IR changes
    roster = Roster(roster_id=1, player_ids=["a"], starters=[], reserve=["a"])
    context = build_weekly(roster, {"a": {"team": "PHI", **hurts}}, {}, {"starters": []}, {}, ["WR"], NOW)
    assert not any(w.startswith("IR lock:") for w in context.warnings)


def test_on_team_namesake_wins_over_teamless_active_one():
    meta = {
        "4881": {"full_name": "Lamar Jackson", "position": "QB", "team": "BAL", "active": True},
        "6994": {"full_name": "Lamar Jackson", "position": "CB", "team": None, "active": True},
    }
    assert resolve_player("Lamar Jackson", meta) == "4881"


def test_teamless_starter_is_benched_for_healthy_bench_player():
    later = NOW + timedelta(hours=3)
    roster = Roster(roster_id=1, player_ids=["fa", "wr"], starters=["fa"])
    meta = {"fa": {"team": None, "injury_status": None}, "wr": {"team": "WAS", "injury_status": None}}
    weekly = build_weekly(roster, meta, {"WAS": ("scheduled", later)}, {"starters": ["fa"]}, {},
                          ["WR", "BN"], NOW)
    assert weekly.players["fa"].game_status == "bye"
    proj = {"fa": {"rec_yd": 100}, "wr": {"rec_yd": 50}}
    pos = {p: {**m, "position": "WR", "full_name": p} for p, m in meta.items()}
    lu = optimal_lineup(roster, proj, {"rec_yd": 0.1}, ["WR", "BN"], pos, weekly=weekly)
    assert [s.player_id for s in lu.slots] == ["wr"]


def _waiver_warnings(title):
    feeds = [FeedStatus(provider="rss", ok=True)]
    item = NewsItem(provider="rss", source="PFT", title=title, published=int((NOW - timedelta(hours=2)).timestamp() * 1000))
    brief = build_player_brief("p", {"full_name": "Joe Smith"}, [item], feeds, NOW)
    return build_news_review("waiver", [brief], NOW).warnings


def test_negative_role_or_transaction_is_waiver_caution_not_opportunity():
    bad = _waiver_warnings("Joe Smith benched after being released")
    assert not any(w.startswith("Waiver opportunity") for w in bad)
    assert any(w.startswith("Waiver caution") for w in bad)
    good = _waiver_warnings("Joe Smith signed and named starter")
    assert any(w.startswith("Waiver opportunity") for w in good)
    neutral = _waiver_warnings("Joe Smith expected to be the workhorse back")
    assert any(w.startswith("Waiver opportunity") for w in neutral)  # neither list: stays an opportunity


@pytest.mark.parametrize("pids,slots,settings,blocked", [
    (["a", "b"], ["WR"], {}, True),            # two active players, one slot
    (["a"], ["WR"], {}, False),                 # full but legal
    (["a"], ["WR", "BN"], {"best_ball": 1}, True),
])
def test_build_weekly_blocking_rules(pids, slots, settings, blocked):
    roster = Roster(roster_id=1, player_ids=pids, starters=[])
    meta = {p: {"team": "WAS", "injury_status": None} for p in pids}
    context = build_weekly(roster, meta, {}, {"starters": []}, settings, slots, NOW)
    assert (context.blocked_reason is not None) is blocked


@responses.activate
def test_load_weekly_keeps_roster_order_and_rejects_bad_row():
    responses.get(f"{SCHEDULE}/2026", json=[{"home": "WAS", "away": "LAR", "week": 3, "status": "pre_game"}])
    responses.get(SCOREBOARD, json={"season": {"year": 2026, "type": 2}, "week": {"number": 3}, "events": [
        {"competitions": [{"date": "2026-09-27T17:00Z", "competitors": [
            {"team": {"abbreviation": "WSH"}}, {"team": {"abbreviation": "LAR"}}],
            "status": {"type": {"name": "STATUS_SCHEDULED", "state": "pre", "completed": False}}}]}]})
    for pid in "abc":
        responses.get(f"https://api.sleeper.com/players/nfl/{pid}",
                      json={"player_id": pid, "team": None, "injury_status": None})
    responses.get("https://api.sleeper.app/v1/league/L/matchups/3", json=[{"roster_id": 1, "starters": []}])
    roster = Roster(roster_id=1, player_ids=["a", "b", "c"], starters=[])
    _, fresh = load_weekly(SleeperClient(), "L", roster, "2026", 3, {"roster_positions": ["WR"] * 3}, {})
    assert list(fresh) == ["a", "b", "c"]
    responses.replace(responses.GET, "https://api.sleeper.com/players/nfl/b", json={"player_id": "x"})
    with pytest.raises(ValueError, match="player b"):
        load_weekly(SleeperClient(), "L", roster, "2026", 3, {"roster_positions": ["WR"] * 3}, {})
