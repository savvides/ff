"""Concurrency, overlap, waiver delta-fetch, fail-closed, and pooling regression tests."""
from __future__ import annotations

import re
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest
import responses
from rich.console import Console
from typer.testing import CliRunner

import ff.cli as cli
import ff.news
from ff.contracts import Format, Roster
from ff.core import http
from ff.core.config import Config, save_config
from ff.news import NewsClient, review_players
from ff.services.llm.dispatcher import dispatch_tool
from ff.services.weekly import (
    SCHEDULE,
    SCOREBOARD,
    fetch_weekly_wave1,
    load_weekly,
    load_weekly_snapshot,
)
from ff.sleeper import SleeperClient


def _sample_schedule_and_board(season: str = "2026", week: int = 5):
    schedule = [{"home": "BUF", "away": "MIA", "week": week, "status": "pre_game"}]
    board = {
        "season": {"year": int(season), "type": 2},
        "week": {"number": week},
        "events": [
            {
                "competitions": [
                    {
                        "date": "2027-10-11T17:00Z",
                        "competitors": [
                            {"team": {"abbreviation": "BUF"}},
                            {"team": {"abbreviation": "MIA"}},
                        ],
                        "status": {
                            "type": {
                                "name": "STATUS_SCHEDULED",
                                "state": "pre",
                                "completed": False,
                            }
                        },
                    }
                ]
            }
        ],
    }
    return schedule, board


def test_http_sessions_thread_safe_and_pooled(monkeypatch):
    monkeypatch.setattr(http, "_SESSION", None)
    monkeypatch.setattr(http, "_NO_RETRY_SESSION", None)

    barrier = threading.Barrier(8, timeout=2.0)
    retry_sessions = []
    no_retry_sessions = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait()
        s = http._session() if idx % 2 == 0 else http._no_retry_session()
        with lock:
            if idx % 2 == 0:
                retry_sessions.append(s)
            else:
                no_retry_sessions.append(s)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len({id(s) for s in retry_sessions}) == 1
    assert len({id(s) for s in no_retry_sessions}) == 1
    assert retry_sessions[0] is not no_retry_sessions[0]

    for sess in (retry_sessions[0], no_retry_sessions[0]):
        for prefix in ("https://", "http://"):
            adapter = sess.get_adapter(prefix)
            assert adapter._pool_connections == 16
            assert adapter._pool_maxsize == 16

    assert retry_sessions[0].get_adapter("https://").max_retries.total == 4
    assert no_retry_sessions[0].get_adapter("https://").max_retries.total == 0


def test_wave1_fetches_overlap_concurrently():
    barrier = threading.Barrier(4, timeout=2.0)

    class _BarrierSleeper(SleeperClient):
        def state(self, sport: str = "nfl", *, fresh: bool = False) -> Dict[str, Any]:
            assert fresh is True
            barrier.wait()
            return {"season": "2026", "week": 5, "display_week": 5, "season_type": "regular"}

        def league(self, league_id: str, *, fresh: bool = False) -> Dict[str, Any]:
            assert fresh is True
            barrier.wait()
            return {"league_id": league_id, "season": "2026", "season_type": "regular"}

        def rosters(self, league_id: str, *, fresh: bool = False) -> List[Dict[str, Any]]:
            assert fresh is True
            barrier.wait()
            return [{"roster_id": 1, "owner_id": "u1", "players": ["p1"], "starters": ["p1"]}]

        def league_users(self, league_id: str) -> List[Dict[str, Any]]:
            barrier.wait()
            return [{"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Team A"}}]

    wave1 = fetch_weekly_wave1(_BarrierSleeper(), "L1")
    assert wave1.week == 5
    assert wave1.league["league_id"] == "L1"
    assert len(wave1.rosters) == 1
    assert wave1.rosters[0].team_name == "Team A (@alice)"


def test_load_weekly_and_wave2_overlap_snapshot_and_news_concurrently(monkeypatch):
    schedule, board = _sample_schedule_and_board("2026", 5)

    # 1. Direct load_weekly overlaps schedule, scoreboard, matchups, and player fetches
    lw_barrier = threading.Barrier(4, timeout=2.0)

    def _lw_get_json(url: str, params: Any = None, **kwargs: Any) -> Any:
        assert kwargs.get("ttl") == 0
        lw_barrier.wait()
        if url.startswith(SCHEDULE):
            return schedule
        if url == SCOREBOARD:
            return board
        raise AssertionError(f"Unexpected URL: {url}")

    class _LwSleeper(SleeperClient):
        def matchups(self, league_id: str, week: int, *, ttl: float = 0) -> List[Dict[str, Any]]:
            lw_barrier.wait()
            return [{"roster_id": 1, "starters": ["p1"], "players_points": {"p1": 0.0}}]

        def player(self, player_id: str) -> Dict[str, Any]:
            lw_barrier.wait()
            return {"player_id": player_id, "team": "BUF", "injury_status": None}

    monkeypatch.setattr("ff.services.weekly.get_json", _lw_get_json)
    roster = Roster(roster_id=1, owner_id="u1", team_name="Team A", player_ids=["p1"], starters=["p1"])
    wctx, fresh = load_weekly(
        _LwSleeper(), "L1", roster, "2026", 5,
        {"roster_positions": ["WR", "BN"], "settings": {}},
        {"p1": {"full_name": "Player One", "position": "WR", "team": "BUF"}},
    )
    assert wctx.players["p1"].game_status == "scheduled"
    assert fresh["p1"]["team"] == "BUF"

    # 2. Full load_weekly_snapshot overlaps projections, schedule, scoreboard, matchups, player, AND news prefetch
    w2_barrier = threading.Barrier(6, timeout=2.0)

    def _w2_get_json(url: str, params: Any = None, **kwargs: Any) -> Any:
        assert kwargs.get("ttl") == 0
        w2_barrier.wait()
        if url.startswith(SCHEDULE):
            return schedule
        if url == SCOREBOARD:
            return board
        raise AssertionError(f"Unexpected URL: {url}")

    class _W2Sleeper(SleeperClient):
        def state(self, sport: str = "nfl", *, fresh: bool = False) -> Dict[str, Any]:
            return {"season": "2026", "week": 5, "display_week": 5, "season_type": "regular"}

        def league(self, league_id: str, *, fresh: bool = False) -> Dict[str, Any]:
            return {"league_id": league_id, "season": "2026", "season_type": "regular",
                    "roster_positions": ["WR", "BN"], "settings": {}}

        def rosters(self, league_id: str, *, fresh: bool = False) -> List[Dict[str, Any]]:
            return [{"roster_id": 1, "owner_id": "u1", "players": ["p1"], "starters": ["p1"]}]

        def league_users(self, league_id: str) -> List[Dict[str, Any]]:
            return [{"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Team A"}}]

        def matchups(self, league_id: str, week: int, *, ttl: float = 0) -> List[Dict[str, Any]]:
            w2_barrier.wait()
            return [{"roster_id": 1, "starters": ["p1"], "players_points": {"p1": 0.0}}]

        def player(self, player_id: str) -> Dict[str, Any]:
            w2_barrier.wait()
            return {"player_id": player_id, "team": "BUF", "injury_status": None}

    class _W2Projections:
        def week(self, season: str, week: int, *, fresh: bool = False) -> Dict[str, Dict[str, Any]]:
            assert fresh is True
            w2_barrier.wait()
            return {"p1": {"rec": 5.0, "rec_yd": 60.0}}

    class _W2NewsClient(NewsClient):
        def prefetch(self, player_ids, players_meta, *, prefetched=None):
            w2_barrier.wait()
            return ff.news.PrefetchedNews(players={"p1": ([], [])})

    monkeypatch.setattr("ff.services.weekly.get_json", _w2_get_json)
    snap = load_weekly_snapshot(
        _W2Sleeper(),
        "L1",
        "2026",
        resolve_roster=lambda rs: rs[0],
        players_meta_fn=lambda: {"p1": {"full_name": "Player One", "position": "WR", "team": "BUF"}},
        projections_client=_W2Projections(),  # type: ignore[arg-type]
        prefetch_news=True,
        news_client=_W2NewsClient(),
    )
    assert snap.weekly is not None
    assert snap.prefetched_news is not None
    assert "p1" in snap.prefetched_news.players


def test_news_client_fetches_rss_league_espn_sleeper_and_espn_concurrently(monkeypatch):
    # 2 RSS feeds + 1 league ESPN + 2 Sleeper + 1 direct ESPN = 6 concurrent tasks in one wave
    barrier = threading.Barrier(6, timeout=2.0)

    def _fake_get_text(url: str, **kwargs: Any) -> str:
        barrier.wait()
        return "<rss><channel></channel></rss>"

    def _fake_get_json(url: str, params: Any = None, **kwargs: Any) -> Any:
        assert kwargs.get("retries") is False
        barrier.wait()
        if "nfl/news" in url:
            return {"articles": []}
        if url.endswith("/news"):
            return []
        if "news/players" in url:
            return {"feed": []}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("ff.news.client.get_text", _fake_get_text)
    monkeypatch.setattr("ff.news.client.get_json", _fake_get_json)

    players_meta = {
        "100": {"full_name": "Player With ESPN", "position": "WR", "team": "BUF", "espn_id": "12345"},
        "200": {"full_name": "Player No ESPN", "position": "RB", "team": "MIA"},
    }
    res = NewsClient().fetch_for_players(["100", "200"], players_meta)
    assert set(res.keys()) == {"100", "200"}
    for pid in ("100", "200"):
        _, statuses = res[pid]
        assert all(s.ok for s in statuses)


@responses.activate
def test_prefetched_news_produces_identical_review_output():
    players_meta = {
        "100": {"full_name": "A.J. Brown", "position": "WR", "team": "PHI", "espn_id": "4047646"},
        "200": {"full_name": "Josh Allen", "position": "QB", "team": "BUF"},
    }

    def _register():
        responses.add(
            responses.GET,
            "https://api.sleeper.com/players/nfl/100/news",
            json=[{"source": "RotoWire", "published": 1795400000000, "metadata": {"title": "A.J. Brown full participant"}}],
        )
        responses.add(responses.GET, "https://api.sleeper.com/players/nfl/200/news", json=[])
        responses.add(
            responses.GET,
            "https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players",
            json={"feed": [{"headline": "A.J. Brown ready for Sunday", "published": "2026-11-23T15:00:00Z"}]},
        )
        responses.add(
            responses.GET,
            "https://site.api.espn.com/apis/site/v2/sports/football/nfl/news",
            json={"articles": [{"headline": "Josh Allen practices in full", "published": "2026-11-23T16:00:00Z"}]},
        )
        responses.add(
            responses.GET,
            "https://www.espn.com/espn/rss/nfl/news",
            body=(
                "<rss><channel><item><title>A.J. Brown shines</title>"
                "<pubDate>Mon, 23 Nov 2026 17:00:00 GMT</pubDate></item></channel></rss>"
            ),
        )
        responses.add(
            responses.GET,
            "https://www.nbcsports.com/nfl/profootballtalk.rss",
            body="<rss><channel></channel></rss>",
        )

    _register()
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    cold = review_players(["100", "200"], players_meta, "start", as_of=as_of)

    client = NewsClient()
    prefetched = client.prefetch(["100"], players_meta)
    warm = review_players(["100", "200"], players_meta, "start", as_of=as_of, prefetched_news=prefetched)

    assert warm.model_dump() == cold.model_dump()


@responses.activate
def test_waivers_weekly_and_dispatcher_reuse_rss_and_active_news(monkeypatch):
    monkeypatch.setattr("ff.cli.review_players", ff.news.review_players)
    monkeypatch.setattr("ff.services.llm.dispatcher.review_players", ff.news.review_players)
    monkeypatch.setattr("ff.cli.console", Console(width=200))

    schedule, board = _sample_schedule_and_board("2026", 5)
    players_meta = {
        "p1": {"player_id": "p1", "first_name": "Active", "last_name": "WR", "full_name": "Active WR",
               "position": "WR", "team": "BUF", "espn_id": "1001", "injury_status": None},
        "w1": {"player_id": "w1", "first_name": "Waiver", "last_name": "Star", "full_name": "Waiver Star",
               "position": "WR", "team": "BUF", "espn_id": "2001", "injury_status": None},
    }
    league = {
        "league_id": "L1",
        "season": "2026",
        "season_type": "regular",
        "total_rosters": 2,
        "roster_positions": ["WR", "BN"],
        "scoring_settings": {"rec": 1.0, "rec_yd": 0.1},
        "settings": {},
    }
    rosters_raw = [
        {"roster_id": 1, "owner_id": "u1", "players": ["p1"], "starters": ["p1"]},
        {"roster_id": 2, "owner_id": "u2", "players": [], "starters": []},
    ]
    users_raw = [
        {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Team A"}},
        {"user_id": "u2", "display_name": "bob", "metadata": {"team_name": "Team B"}},
    ]
    proj_payload = [
        {
            "player_id": "p1", "season": "2026", "week": 5,
            "stats": {"rec": 3.0, "rec_yd": 30.0},
            "player": {"position": "WR", "team": "BUF", "injury_status": None, "espn_id": "1001"},
        },
        {
            "player_id": "w1", "season": "2026", "week": 5,
            "stats": {"rec": 8.0, "rec_yd": 100.0},
            "player": {"position": "WR", "team": "BUF", "injury_status": None, "espn_id": "2001"},
        },
    ]

    cfg = Config(
        league_id="L1",
        user_id="u1",
        user_name="alice",
        season=2026,
        format=Format(superflex=False, ppr=1.0, num_teams=2, is_dynasty=True),
    )
    save_config(cfg)

    def _register_endpoints():
        responses.reset()
        responses.add(responses.GET, "https://api.sleeper.app/v1/state/nfl",
                      json={"season": "2026", "week": 5, "display_week": 5, "season_type": "regular"})
        responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1", json=league)
        responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/rosters", json=rosters_raw)
        responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/users", json=users_raw)
        responses.add(responses.GET, "https://api.sleeper.app/v1/players/nfl", json=players_meta)
        responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/matchups/5",
                      json=[{"roster_id": 1, "starters": ["p1"], "players_points": {"p1": 0.0}}])
        responses.add(responses.GET, re.compile(r"https://api\.sleeper\.com/projections/nfl/2026/5.*"),
                      json=proj_payload)
        responses.add(responses.GET, f"{SCHEDULE}/2026", json=schedule)
        responses.add(responses.GET, SCOREBOARD, json=board)
        responses.add(responses.GET, "https://api.sleeper.com/players/nfl/p1", json=players_meta["p1"])
        responses.add(responses.GET, "https://api.sleeper.com/players/nfl/p1/news", json=[])
        responses.add(responses.GET, "https://api.sleeper.com/players/nfl/w1/news", json=[])
        responses.add(responses.GET, "https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players",
                      json={"feed": []})
        responses.add(responses.GET, "https://www.espn.com/espn/rss/nfl/news",
                      body="<rss><channel></channel></rss>")
        responses.add(responses.GET, "https://www.nbcsports.com/nfl/profootballtalk.rss",
                      body="<rss><channel></channel></rss>")

    # 1. CLI: ff waivers --weekly
    _register_endpoints()
    res = CliRunner().invoke(cli.app, ["waivers", "--weekly", "--limit", "5"])
    assert res.exit_code == 0, res.output
    counts = Counter(c.request.url for c in responses.calls)
    assert counts["https://www.espn.com/espn/rss/nfl/news"] == 1
    assert counts["https://www.nbcsports.com/nfl/profootballtalk.rss"] == 1
    assert counts["https://api.sleeper.com/players/nfl/p1/news"] == 1
    assert counts["https://api.sleeper.com/players/nfl/w1/news"] == 1
    assert counts["https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players?playerId=1001&limit=10"] == 1
    assert counts["https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players?playerId=2001&limit=10"] == 1

    # 2. Dispatcher: get_weekly_waivers (clear disk cache so HTTP calls are counted fresh)
    for cache_file in http.cache_dir().glob("*.json"):
        cache_file.unlink()
    _register_endpoints()
    ctx = cli._analysis_ctx(cfg, SleeperClient(), include_secondary=False)
    out = dispatch_tool("get_weekly_waivers", {"limit": 5}, ctx)
    assert out["targets"]
    d_counts = Counter(c.request.url for c in responses.calls)
    assert d_counts["https://www.espn.com/espn/rss/nfl/news"] == 1
    assert d_counts["https://www.nbcsports.com/nfl/profootballtalk.rss"] == 1
    assert d_counts["https://api.sleeper.com/players/nfl/p1/news"] == 1
    assert d_counts["https://api.sleeper.com/players/nfl/w1/news"] == 1
    assert d_counts["https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players?playerId=1001&limit=10"] == 1
    assert d_counts["https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players?playerId=2001&limit=10"] == 1


@responses.activate
def test_wave2_fail_closed_discards_overlapped_news_and_skips_decisions(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    decisions_called = False

    def _fail_classify(*args, **kwargs):
        nonlocal decisions_called
        decisions_called = True
        raise AssertionError("DecisionsClient.classify_news must not run when Wave 2 fails closed")

    monkeypatch.setattr("ff.services.decisions.DecisionsClient.classify_news", _fail_classify)

    schedule, bad_board = _sample_schedule_and_board("2026", 5)
    bad_board["week"]["number"] = 4  # mismatched week -> fail closed in game_facts

    responses.add(responses.GET, "https://api.sleeper.app/v1/state/nfl",
                  json={"season": "2026", "week": 5, "display_week": 5, "season_type": "regular"})
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1",
                  json={"league_id": "L1", "season": "2026", "season_type": "regular",
                        "roster_positions": ["WR", "BN"], "settings": {}})
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/rosters",
                  json=[{"roster_id": 1, "owner_id": "u1", "players": ["p1"], "starters": ["p1"]}])
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/users",
                  json=[{"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Team A"}}])
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/matchups/5",
                  json=[{"roster_id": 1, "starters": ["p1"], "players_points": {}}])
    responses.add(responses.GET, re.compile(r"https://api\.sleeper\.com/projections/nfl/2026/5.*"),
                  json=[{"player_id": "p1", "season": "2026", "week": 5, "stats": {"rec": 5.0}}])
    responses.add(responses.GET, f"{SCHEDULE}/2026", json=schedule)
    responses.add(responses.GET, SCOREBOARD, json=bad_board)
    responses.add(responses.GET, "https://api.sleeper.com/players/nfl/p1",
                  json={"player_id": "p1", "team": "BUF", "injury_status": None})
    responses.add(responses.GET, "https://api.sleeper.com/players/nfl/p1/news", json=[])
    responses.add(responses.GET, "https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players", json={"feed": []})
    responses.add(responses.GET, "https://www.espn.com/espn/rss/nfl/news", body="<rss><channel></channel></rss>")
    responses.add(responses.GET, "https://www.nbcsports.com/nfl/profootballtalk.rss", body="<rss><channel></channel></rss>")

    with pytest.raises(ValueError, match="Scoreboard season/week does not match"):
        load_weekly_snapshot(
            SleeperClient(),
            "L1",
            "2026",
            resolve_roster=lambda rs: rs[0],
            players_meta_fn=lambda: {"p1": {"full_name": "Player One", "position": "WR", "team": "BUF", "espn_id": "1001"}},
            prefetch_news=True,
        )
    assert not decisions_called


@responses.activate
def test_lineup_projection_only_skips_live_snapshot(monkeypatch):
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    cfg = Config(
        league_id="L1",
        user_id="u1",
        user_name="alice",
        season=2026,
        format=Format(superflex=False, ppr=1.0, num_teams=2, is_dynasty=True),
    )
    save_config(cfg)

    players_meta = {
        "p1": {"player_id": "p1", "first_name": "Active", "last_name": "WR", "full_name": "Active WR",
               "position": "WR", "team": "BUF", "injury_status": None},
    }
    responses.add(responses.GET, "https://api.sleeper.app/v1/state/nfl",
                  json={"season": "2026", "week": 5, "display_week": 5, "season_type": "regular"})
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1",
                  json={"league_id": "L1", "season": "2026", "season_type": "regular",
                        "roster_positions": ["WR", "BN"], "scoring_settings": {"rec": 1.0}, "settings": {}})
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/rosters",
                  json=[{"roster_id": 1, "owner_id": "u1", "players": ["p1"], "starters": ["p1"]}])
    responses.add(responses.GET, "https://api.sleeper.app/v1/league/L1/users",
                  json=[{"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Team A"}}])
    responses.add(responses.GET, "https://api.sleeper.app/v1/players/nfl", json=players_meta)
    responses.add(responses.GET, re.compile(r"https://api\.sleeper\.com/projections/nfl/2026/2.*"),
                  json=[{"player_id": "p1", "season": "2026", "week": 2, "stats": {"rec": 7.0}}])

    # Do NOT register schedule, scoreboard, matchups, or sc.player: any call would fail responses!
    res = CliRunner().invoke(cli.app, ["lineup", "--week", "2"])
    assert res.exit_code == 0, res.output
    assert "Projection-only scenario" in res.output
    called_urls = [c.request.url for c in responses.calls]
    assert not any("/schedule/" in u or "/scoreboard" in u or "/matchups/" in u for u in called_urls)


def test_plan_calls_drafts_once_and_keeps_three_season_window(fake_clients, league, monkeypatch):
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    cfg = Config(
        league_id=league["league_id"],
        user_id="userA",
        user_name="alice",
        season=2026,
        format=Format(superflex=True, ppr=1.0, num_teams=12, is_dynasty=True),
    )
    save_config(cfg)

    drafts_calls = 0
    captured_seasons: List[List[str]] = []
    orig_pick_ledger = cli.pick_ledger

    def _spy_pick_ledger(*args, **kwargs):
        captured_seasons.append(list(kwargs.get("seasons") or []))
        return orig_pick_ledger(*args, **kwargs)

    orig_sc_factory = cli.SleeperClient

    def _wrapped_sc(*args, **kwargs):
        sc = orig_sc_factory(*args, **kwargs)
        orig_drafts = sc.drafts

        def _counting_drafts(lid):
            nonlocal drafts_calls
            drafts_calls += 1
            return orig_drafts(lid)

        sc.drafts = _counting_drafts
        return sc

    monkeypatch.setattr("ff.cli.SleeperClient", _wrapped_sc)
    monkeypatch.setattr("ff.cli.pick_ledger", _spy_pick_ledger)

    res = CliRunner().invoke(cli.app, ["plan"])
    assert res.exit_code == 0, res.output
    assert drafts_calls == 1
    assert captured_seasons and len(captured_seasons[0]) == 3
