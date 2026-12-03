"""End-to-end CLI tests for `ff review` (`trade`, `waiver`, `lineup`) and `--json`."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests
from rich.console import Console
from typer.testing import CliRunner

import ff.cli as cli_mod
import ff.review_cli as review_cli_mod
from ff.analysis.redteam import (
    LINEUP_CHECK_IDS,
    TRADE_CHECK_IDS,
    WAIVER_CHECK_IDS,
)
from ff.cli import app
from ff.contracts import DecisionReview, NewsReview, ReviewFinding
from ff.contracts.models import WeeklyContext, WeeklyPlayer
from ff.core.config import Config, save_config
from ff.news import review_players as real_review_players
from ff.qa import QAInvariantError
from ff.sleeper import detect_format

runner = CliRunner()


def _setup_cli(league: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    save_config(
        Config(
            league_id="LG1",
            season="2026",
            name="Test Dynasty",
            format=detect_format(league),
            username="alice",
            user_id="userA",
        )
    )
    monkeypatch.setattr(cli_mod, "console", Console(width=200))


def test_review_trade_cli_rich_and_json(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    res_json = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs, Test Kicker",
            "--give",
            "2027 1st (Mid)",
            "--get",
            "Bijan Robinson",
            "--get",
            "Brock Bowers",
            "--partner",
            "Gridiron Kings",
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    review = DecisionReview.model_validate(payload)
    assert review.action == "trade"
    assert [f.check_id for f in review.findings] == list(TRADE_CHECK_IDS)
    assert len(review.findings) == 7

    res_rich = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs",
            "--get",
            "Bijan Robinson",
            "--partner",
            "Gridiron Kings",
        ],
    )
    assert res_rich.exit_code == 0, res_rich.output
    assert review.posture in res_rich.output or any(
        p in res_rich.output for p in ("BLOCKED", "RETHINK", "CAUTION", "GO")
    )
    for dim in (
        "Asset & Price Integrity",
        "Net Value & Market Consensus",
        "Acceptance & Partner Fit",
        "Window, Duration & Seasonal Timing",
        "Roster-Spot Tax & Starter Depth",
        "Pick Tier & Bubble Stress-Test",
        "Injury, Role & News Risk",
    ):
        assert dim in res_rich.output


def test_review_trade_cli_unresolved_token_blocked(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    res = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Nonexistent Player",
            "--get",
            "Bijan Robinson",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    review = DecisionReview.model_validate(json.loads(res.stdout))
    assert review.posture == "BLOCKED"
    assert review.findings[0].check_id == "asset_resolution"
    assert review.findings[0].severity == "BLOCKER"
    assert "Nonexistent Player" in " ".join(review.findings[0].evidence)


def test_review_trade_cli_partner_pick_json_remains_clean(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    res = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs",
            "--get",
            "2027 1st",
            "--partner",
            "Gridiron Kings",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    review = DecisionReview.model_validate(json.loads(res.stdout))
    assert review.action == "trade"
    assert len(review.findings) == 7


def test_review_waiver_cli_rich_and_json(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    res_json = runner.invoke(
        app,
        [
            "review",
            "waiver",
            "--add",
            "Rome Odunze",
            "--drop",
            "Test Kicker",
            "--bid",
            "15",
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    review = DecisionReview.model_validate(json.loads(res_json.stdout))
    assert review.action == "waiver"
    assert [f.check_id for f in review.findings] == list(WAIVER_CHECK_IDS)
    assert len(review.findings) == 6
    assert "Rome Odunze" in review.subject

    res_rich = runner.invoke(
        app,
        [
            "review",
            "waiver",
            "--add",
            "Rome Odunze",
            "--drop",
            "Test Kicker",
            "--bid",
            "15",
        ],
    )
    assert res_rich.exit_code == 0, res_rich.output
    assert review.posture in res_rich.output
    for dim in (
        "Availability & Roster-Cap Legality",
        "Zero-Cost IR / Taxi Move First",
        "Add vs. Drop Net Value & Lineup Impact",
        "Competitive Window & Role Alignment",
        "FAAB Budget & League Bid History",
        "Injury, Role & News Risk",
    ):
        assert dim in res_rich.output


def test_review_lineup_cli_rich_and_json(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    res_json = runner.invoke(app, ["review", "lineup", "--json"])
    assert res_json.exit_code == 0, res_json.output
    review = DecisionReview.model_validate(json.loads(res_json.stdout))
    assert review.action == "lineup"
    assert [f.check_id for f in review.findings] == list(LINEUP_CHECK_IDS)
    assert len(review.findings) == 6
    assert "Dynasty Warriors" in review.subject

    res_rich = runner.invoke(app, ["review", "lineup"])
    assert res_rich.exit_code == 0, res_rich.output
    assert review.posture in res_rich.output
    for dim in (
        "Inactive, Bye, Empty, or Unverified Starters",
        "Current vs. Optimal Delta",
        "Razor-Thin Start/Sit Calls",
        "Flex-Lock Waste & Late-Kickoff Injury Traps",
        "Immediate Free-Agent Upgrade",
        "Breaking News, Unsupported Slots & Feed Health",
    ):
        assert dim in res_rich.output


def test_review_lineup_blocked_or_unsupported_still_renders(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)
    orig_load_weekly = cli_mod.load_weekly

    def blocked_weekly(sc, league_id, roster, season, week, league_data, meta, candidate_meta=None):
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        ctx = WeeklyContext(
            as_of=now,
            blocked_reason="Best-ball leagues do not use manual start/sit decisions",
            players={
                p: WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(days=1), source="fixture")
                for p in roster.player_ids
            },
        )
        return ctx, meta

    monkeypatch.setattr(cli_mod, "load_weekly", blocked_weekly)
    res_blocked = runner.invoke(app, ["review", "lineup", "--json"])
    assert res_blocked.exit_code == 0, res_blocked.output
    blocked_review = DecisionReview.model_validate(json.loads(res_blocked.stdout))
    assert blocked_review.posture == "BLOCKED"
    assert blocked_review.findings[0].severity == "BLOCKER"
    assert blocked_review.findings[1].severity == "UNKNOWN"
    assert blocked_review.data_gaps

    # Restore normal weekly context and test unsupported starting slots (e.g. WRRB_FLEX).
    monkeypatch.setattr(cli_mod, "load_weekly", orig_load_weekly)
    league["roster_positions"] = [*league["roster_positions"], "WRRB_FLEX"]
    res_unsup = runner.invoke(app, ["review", "lineup", "--json"])
    assert res_unsup.exit_code == 0, res_unsup.output
    unsup_review = DecisionReview.model_validate(json.loads(res_unsup.stdout))
    assert unsup_review.findings[1].severity == "UNKNOWN"
    assert any("WRRB_FLEX" in g for g in unsup_review.data_gaps)
    assert any("WRRB_FLEX" in ev for ev in unsup_review.findings[5].evidence)

    # Unrelated ValueError from optimal_lineup is NOT swallowed.
    monkeypatch.setattr(
        review_cli_mod,
        "optimal_lineup",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("unexpected optimizer bug")),
    )
    res_err = runner.invoke(app, ["review", "lineup"])
    assert res_err.exit_code == 1
    assert "unexpected optimizer bug" in res_err.output


def test_review_cli_degraded_secondary_and_projection_only_week(fake_clients, league, book, monkeypatch):
    _setup_cli(league, monkeypatch)

    class FcOnlyBookValues:
        def fetch(self, *args, **kwargs):
            return book

    monkeypatch.setattr(cli_mod, "ValuesClient", lambda *a, **k: FcOnlyBookValues())
    res_trade = runner.invoke(
        app,
        ["review", "trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--json"],
    )
    assert res_trade.exit_code == 0, res_trade.output
    trade_rev = DecisionReview.model_validate(json.loads(res_trade.stdout))
    assert trade_rev.findings[0].severity == "UNKNOWN"
    assert trade_rev.data_gaps

    # Future projection-only week on lineup emits UNKNOWN + data_gaps cleanly without failing.
    res_lineup = runner.invoke(app, ["review", "lineup", "--week", "5", "--json"])
    assert res_lineup.exit_code == 0, res_lineup.output
    lineup_rev = DecisionReview.model_validate(json.loads(res_lineup.stdout))
    assert lineup_rev.findings[0].severity == "UNKNOWN"
    assert lineup_rev.data_gaps


def test_review_waiver_cli_minimal_options(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    res = runner.invoke(app, ["review", "waiver", "--add", "Rome Odunze", "--json"])
    assert res.exit_code == 0, res.output
    review = DecisionReview.model_validate(json.loads(res.stdout))
    assert review.action == "waiver"
    assert len(review.findings) == 6
    assert review.findings[0].severity == "CLEAR"


def test_review_json_clean_under_qa_summary_and_strict_raises(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    monkeypatch.setenv("FF_QA", "summary")
    res_summary = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs",
            "--get",
            "Bijan Robinson",
            "--json",
        ],
    )
    assert res_summary.exit_code == 0, res_summary.output
    assert "QA:" not in res_summary.stdout
    parsed = json.loads(res_summary.stdout)
    DecisionReview.model_validate(parsed)

    monkeypatch.setenv("FF_QA", "strict")
    bad_review = DecisionReview(
        action="trade",
        subject="Corrupted",
        posture="GO",
        findings=[
            ReviewFinding(
                check_id=cid,
                dimension=cid,
                severity="WATCH",
                summary="broken",
                evidence=[],
            )
            for cid in TRADE_CHECK_IDS
        ],
        data_gaps=[],
    )
    monkeypatch.setattr(review_cli_mod, "review_trade", lambda **kwargs: bad_review)
    res_strict = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs",
            "--get",
            "Bijan Robinson",
            "--json",
        ],
    )
    assert res_strict.exit_code != 0
    assert isinstance(res_strict.exception, QAInvariantError)


def test_review_cli_degraded_news_surfaces_data_gaps(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    # Restore real news review and inject a failing ESPN client via `review_players` wrapper
    # that mirrors degraded_feeds=["espn"] output from `ff.news.review_players`.
    def degraded_news(player_ids, players_meta, decision, **kwargs):
        class _FailingNewsClient:
            def fetch_for_players(self, pids, meta):
                from ff.contracts import FeedStatus

                return {
                    str(pid): (
                        [],
                        [
                            FeedStatus(provider="sleeper", ok=True, item_count=0),
                            FeedStatus(provider="espn", ok=False, item_count=0, error="timeout"),
                            FeedStatus(provider="nfl_rss", ok=True, item_count=0),
                        ],
                    )
                    for pid in pids
                }

        return real_review_players(
            player_ids,
            players_meta,
            decision,
            news_client=_FailingNewsClient(),
            as_of=datetime(2026, 11, 24, tzinfo=timezone.utc),
        )

    monkeypatch.setattr(review_cli_mod, "review_players", degraded_news)

    res_json = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs",
            "--get",
            "Bijan Robinson",
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    review = DecisionReview.model_validate(json.loads(res_json.stdout))
    assert any("espn" in gap.lower() for gap in review.data_gaps)

    res_rich = runner.invoke(
        app,
        [
            "review",
            "trade",
            "--give",
            "Jahmyr Gibbs",
            "--get",
            "Bijan Robinson",
        ],
    )
    assert res_rich.exit_code == 0, res_rich.output
    assert "Data Gaps" in res_rich.output
    assert "espn" in res_rich.output.lower()


def test_review_cli_network_error_handled_by_guard(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    class BoomValues:
        def fetch(self, *args, **kwargs):
            raise requests.exceptions.ConnectionError("offline")

    monkeypatch.setattr(cli_mod, "ValuesClient", lambda *a, **k: BoomValues())
    res = runner.invoke(
        app,
        ["review", "trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson"],
    )
    assert res.exit_code == 1
    assert "could not reach" in res.output


def test_review_tools_in_allowed_tools():
    from ff.services.llm.tools import ALLOWED_TOOLS, TOOL_SCHEMAS

    expected = {"review_trade", "review_waiver", "review_lineup"}
    assert expected.issubset(set(ALLOWED_TOOLS))

    by_name = {schema["name"]: schema for schema in TOOL_SCHEMAS}
    trade_props = by_name["review_trade"]["parameters"]["properties"]
    assert {"give", "get", "partner", "market", "fc_only", "mode"}.issubset(trade_props)
    assert by_name["review_trade"]["parameters"]["required"] == ["give", "get"]

    waiver_props = by_name["review_waiver"]["parameters"]["properties"]
    assert {"add", "drop", "bid", "team", "mode"}.issubset(waiver_props)
    assert by_name["review_waiver"]["parameters"]["required"] == ["add"]

    lineup_props = by_name["review_lineup"]["parameters"]["properties"]
    assert {"team", "week", "season"}.issubset(lineup_props)


def test_dispatch_review_trade_waiver_lineup(
    fake_clients,
    league,
    rosters_raw,
    users_raw,
    players_meta,
    multi_market_book,
    trending,
    traded_picks,
):
    from ff.qa import run_qa
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.sleeper import build_rosters

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    rosters = build_rosters(rosters_raw, users_raw)
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    weekly = WeeklyContext(
        as_of=now,
        players={
            pid: WeeklyPlayer(
                game_status="scheduled",
                kickoff=now + timedelta(days=1),
                source="fixture",
            )
            for pid in rosters[0].player_ids
        },
    )
    ctx = {
        "config": cfg,
        "value_book": multi_market_book,
        "rosters": rosters,
        "players_meta": players_meta,
        "roster_positions": league["roster_positions"],
        "scoring": league["scoring_settings"],
        "projections": {
            "7564": {"rec": 8, "rec_yd": 100, "rec_td": 1},
            "9221": {"rush_yd": 90, "rush_td": 1},
        },
        "weekly": weekly,
        "season": "2026",
        "week": 1,
        "state": {"season": "2026", "season_type": "regular", "week": 1},
        "trending": trending,
        "league": league,
        "fab_claims": [],
        "traded_picks": traded_picks,
        "standings": [],
    }

    trade_res = dispatch_tool(
        "review_trade",
        {
            "give": ["Jahmyr Gibbs"],
            "get": ["Bijan Robinson"],
            "partner": "Gridiron Kings",
        },
        ctx,
    )
    trade_review = DecisionReview.model_validate(trade_res)
    assert trade_review.action == "trade"
    assert [f.check_id for f in trade_review.findings] == list(TRADE_CHECK_IDS)
    assert run_qa("review", review=trade_review).passed

    fc_trade_res = dispatch_tool(
        "review_trade",
        {
            "give": ["Jahmyr Gibbs"],
            "get": ["Bijan Robinson"],
            "fc_only": True,
            "mode": "contend",
        },
        ctx,
    )
    fc_trade_review = DecisionReview.model_validate(fc_trade_res)
    assert fc_trade_review.action == "trade"
    assert run_qa("review", review=fc_trade_review).passed

    waiver_res = dispatch_tool(
        "review_waiver",
        {"add": "Rome Odunze", "drop": "Test Kicker", "bid": 15},
        ctx,
    )
    waiver_review = DecisionReview.model_validate(waiver_res)
    assert waiver_review.action == "waiver"
    assert [f.check_id for f in waiver_review.findings] == list(WAIVER_CHECK_IDS)
    assert run_qa("review", review=waiver_review).passed

    lineup_res = dispatch_tool("review_lineup", {}, ctx)
    lineup_review = DecisionReview.model_validate(lineup_res)
    assert lineup_review.action == "lineup"
    assert [f.check_id for f in lineup_review.findings] == list(LINEUP_CHECK_IDS)
    assert run_qa("review", review=lineup_review).passed


def test_dispatch_review_with_lazy_analysis_ctx(fake_clients, league):
    from ff.cli import SleeperClient, _analysis_ctx
    from ff.qa import run_qa
    from ff.services.llm.dispatcher import dispatch_tool

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    ctx = _analysis_ctx(cfg, SleeperClient())

    for tool_name, kw in (
        ("review_trade", {"give": ["Jahmyr Gibbs"], "get": ["Bijan Robinson"], "market": "ktc"}),
        ("review_waiver", {"add": "Rome Odunze", "bid": 15, "team": "Gridiron Kings"}),
        ("review_lineup", {}),
        ("review_lineup", {"week": 5}),
    ):
        res = dispatch_tool(tool_name, kw, ctx)
        parsed = DecisionReview.model_validate(res)
        assert run_qa("review", review=parsed).passed
        assert run_qa("ask", tool_name=tool_name, result=res, query="review check").passed


def test_dispatch_review_trade_ktc_fallback_never_uses_dp_book(
    league,
    rosters_raw,
    users_raw,
    players_meta,
    multi_market_book,
):
    from ff.qa import run_qa
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.sleeper import build_rosters
    from ff.values import ValueBook

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    dp_book = ValueBook(
        list(multi_market_book.assets),
        fmt=cfg.format,
        secondary_source="dp",
        secondary_label="DynastyProcess",
    )

    def failing_fetcher(_market: str):
        raise requests.exceptions.ConnectionError("ktc offline")

    ctx = {
        "config": cfg,
        "value_book": dp_book,
        "value_book_for_market": failing_fetcher,
        "rosters": build_rosters(rosters_raw, users_raw),
        "players_meta": players_meta,
        "roster_positions": league["roster_positions"],
        "league": league,
        "state": {"season": "2026", "season_type": "regular", "week": 1},
    }

    res = dispatch_tool(
        "review_trade",
        {"give": ["Jahmyr Gibbs"], "get": ["Bijan Robinson"], "market": "ktc"},
        ctx,
    )
    parsed = DecisionReview.model_validate(res)
    assert run_qa("review", review=parsed).passed
    assert parsed.findings[0].check_id == "asset_resolution"
    assert parsed.findings[0].severity == "UNKNOWN"
    assert parsed.findings[2].check_id == "offer_realism"
    assert parsed.findings[2].severity == "UNKNOWN"
    assert any("KTC" in gap for gap in parsed.data_gaps)
    joined = " ".join(
        f.summary + " " + " ".join(f.evidence) for f in parsed.findings
    )
    assert "DynastyProcess" not in joined
    assert dp_book.secondary_source == "dp"

    with pytest.raises(requests.exceptions.RequestException):
        dispatch_tool(
            "review_trade",
            {"give": ["Jahmyr Gibbs"], "get": ["Bijan Robinson"], "market": "ktc"},
            {"config": cfg, "value_book": None, "value_book_for_market": failing_fetcher},
        )


def test_dispatch_review_handles_unreachable_state_week(
    league,
    rosters_raw,
    users_raw,
    players_meta,
    multi_market_book,
):
    from ff.cli import _analysis_ctx
    from ff.qa import run_qa
    from ff.services.llm.dispatcher import dispatch_tool

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )

    class StateDownSleeper:
        def state(self, sport="nfl", *, fresh=False):
            raise requests.exceptions.ConnectionError("state down")

        def league(self, lid, *, fresh=False):
            return league

        def rosters(self, lid, *, fresh=False):
            return rosters_raw

        def league_users(self, lid):
            return users_raw

        def players(self, sport="nfl", *, fresh=False):
            return players_meta

    ctx = _analysis_ctx(cfg, StateDownSleeper())
    ctx["value_book"] = multi_market_book

    lineup_res = dispatch_tool("review_lineup", {"week": 5}, ctx)
    lineup_parsed = DecisionReview.model_validate(lineup_res)
    assert run_qa("review", review=lineup_parsed).passed
    assert lineup_parsed.findings[0].severity == "UNKNOWN"
    assert lineup_parsed.data_gaps

    waiver_res = dispatch_tool("review_waiver", {"add": "Rome Odunze"}, ctx)
    waiver_parsed = DecisionReview.model_validate(waiver_res)
    assert run_qa("review", review=waiver_parsed).passed
    assert any("Weekly schedule/availability feed unavailable" in g for g in waiver_parsed.data_gaps)


def test_review_waiver_cli_load_weekly_failure_records_data_gap(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    def broken_weekly(*args, **kwargs):
        raise requests.exceptions.ConnectionError("schedule down")

    monkeypatch.setattr(cli_mod, "load_weekly", broken_weekly)
    res = runner.invoke(
        app,
        ["review", "waiver", "--add", "Rome Odunze", "--drop", "Test Kicker", "--json"],
    )
    assert res.exit_code == 0, res.output
    review = DecisionReview.model_validate(json.loads(res.stdout))
    assert any(
        "Weekly schedule/availability feed unavailable" in g and "schedule down" in g
        for g in review.data_gaps
    )


def test_review_waiver_cli_offseason_empty_projections_suppressed(fake_clients, league, monkeypatch):
    _setup_cli(league, monkeypatch)

    class EmptyProj:
        def week(self, season, week, positions=None, *, fresh=False):
            return {}

    monkeypatch.setattr(cli_mod, "ProjectionsClient", lambda *a, **k: EmptyProj())
    orig_sc_cls = cli_mod.SleeperClient

    def offseason_sleeper(*a, **k):
        inst = orig_sc_cls(*a, **k)
        inst.state = lambda sport="nfl", *, fresh=False: {"season": "2026", "season_type": "off"}
        return inst

    monkeypatch.setattr(cli_mod, "SleeperClient", offseason_sleeper)
    res_off = runner.invoke(app, ["review", "waiver", "--add", "Rome Odunze", "--json"])
    assert res_off.exit_code == 0, res_off.output
    rev_off = DecisionReview.model_validate(json.loads(res_off.stdout))
    assert not any("No projections published" in g for g in rev_off.data_gaps)

    def regular_sleeper(*a, **k):
        inst = orig_sc_cls(*a, **k)
        inst.state = lambda sport="nfl", *, fresh=False: {
            "season": "2026",
            "season_type": "regular",
            "week": 1,
        }
        return inst

    monkeypatch.setattr(cli_mod, "SleeperClient", regular_sleeper)
    res_reg = runner.invoke(app, ["review", "waiver", "--add", "Rome Odunze", "--json"])
    assert res_reg.exit_code == 0, res_reg.output
    rev_reg = DecisionReview.model_validate(json.loads(res_reg.stdout))
    assert any("No projections published" in g for g in rev_reg.data_gaps)


def test_review_lineup_window_request_exception_records_data_gap(
    fake_clients,
    league,
    rosters_raw,
    users_raw,
    players_meta,
    multi_market_book,
    monkeypatch,
):
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.sleeper import build_rosters

    _setup_cli(league, monkeypatch)

    def boom_windows(*args, **kwargs):
        raise requests.exceptions.ConnectionError("windows down")

    monkeypatch.setattr(cli_mod, "_league_windows", boom_windows)
    res = runner.invoke(app, ["review", "lineup", "--json"])
    assert res.exit_code == 0, res.output
    cli_rev = DecisionReview.model_validate(json.loads(res.stdout))
    assert any("Team competitive window unavailable" in g and "windows down" in g for g in cli_rev.data_gaps)

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    rosters = build_rosters(rosters_raw, users_raw)
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    weekly = WeeklyContext(
        as_of=now,
        players={
            pid: WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(days=1), source="fixture")
            for pid in rosters[0].player_ids
        },
    )

    class BoomWindowCtx(dict):
        pass

    ctx = BoomWindowCtx(
        {
            "config": cfg,
            "value_book": multi_market_book,
            "rosters": rosters,
            "players_meta": players_meta,
            "roster_positions": league["roster_positions"],
            "scoring": league["scoring_settings"],
            "projections": {"7564": {"rec": 8, "rec_yd": 100, "rec_td": 1}},
            "weekly": weekly,
            "season": "2026",
            "week": 1,
            "state": {"season": "2026", "season_type": "regular", "week": 1},
            "league": league,
        }
    )
    monkeypatch.setattr(
        "ff.services.llm.dispatcher._target_window_for_roster",
        lambda *a, **k: (_ for _ in ()).throw(requests.exceptions.ConnectionError("windows down")),
    )
    disp_rev = DecisionReview.model_validate(dispatch_tool("review_lineup", {}, ctx))
    assert any("Team competitive window unavailable" in g and "windows down" in g for g in disp_rev.data_gaps)


def test_dispatch_review_lineup_then_waiver_same_team_refreshes_candidates(
    fake_clients,
    league,
    players_meta,
    monkeypatch,
):
    from ff.cli import SleeperClient, _analysis_ctx
    from ff.qa import run_qa
    from ff.services.llm.dispatcher import dispatch_tool

    snapshot_calls = []

    class SnapshotProjections:
        def week(self, season, week, positions=None, *, fresh=False):
            return {
                "7564": {"rec": 8},
                "9221": {"rec": 4},
            }

        def snapshot(self, season, week, positions=None, *, fresh=False):
            snapshot_calls.append((season, week))
            return (
                {
                    "7564": {"rec": 8},
                    "9221": {"rec": 4},
                    "5555": {"rec": 10},
                },
                {"5555": players_meta["5555"]},
            )

    monkeypatch.setattr(cli_mod, "ProjectionsClient", lambda *a, **k: SnapshotProjections())
    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    ctx = _analysis_ctx(cfg, SleeperClient())

    lineup_res = dispatch_tool("review_lineup", {}, ctx)
    lineup_parsed = DecisionReview.model_validate(lineup_res)
    assert run_qa("review", review=lineup_parsed).passed
    assert ctx["weekly_has_candidates"] is False
    assert "5555" not in ctx["weekly"].players
    assert snapshot_calls == []

    waiver_res = dispatch_tool(
        "review_waiver",
        {"add": "Rome Odunze", "drop": "Jahmyr Gibbs", "bid": 15},
        ctx,
    )
    waiver_parsed = DecisionReview.model_validate(waiver_res)
    assert run_qa("review", review=waiver_parsed).passed
    assert ctx["weekly_has_candidates"] is True
    assert len(snapshot_calls) == 1
    assert "5555" in ctx["weekly"].players
    assert ctx["weekly"].players["5555"].game_status != "unknown"
    drop_cost = next(f for f in waiver_parsed.findings if f.check_id == "drop_opportunity_cost")
    assert any("Weekly optimal lineup delta: +6.00 pts" in ev for ev in drop_cost.evidence)


def test_dispatch_review_trade_ktc_fallback_has_no_none_leakage(
    league,
    rosters_raw,
    users_raw,
    players_meta,
    multi_market_book,
):
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.sleeper import build_rosters
    from ff.values import ValueBook

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    dp_book = ValueBook(
        list(multi_market_book.assets),
        fmt=cfg.format,
        secondary_source="dp",
        secondary_label="DynastyProcess",
    )

    def failing_fetcher(_market: str):
        raise requests.exceptions.ConnectionError("ktc offline")

    ctx = {
        "config": cfg,
        "value_book": dp_book,
        "value_book_for_market": failing_fetcher,
        "rosters": build_rosters(rosters_raw, users_raw),
        "players_meta": players_meta,
        "roster_positions": league["roster_positions"],
        "league": league,
        "state": {"season": "2026", "season_type": "regular", "week": 1},
    }
    res = dispatch_tool(
        "review_trade",
        {"give": ["Jahmyr Gibbs"], "get": ["Bijan Robinson"], "market": "ktc"},
        ctx,
    )
    parsed = DecisionReview.model_validate(res)
    joined = " ".join(
        f.summary + " " + " ".join(f.evidence) for f in parsed.findings
    ).lower()
    assert "none unjudged" not in joined
    assert "none consensus" not in joined
    assert "none values" not in joined
    assert "none unavailable" not in joined


