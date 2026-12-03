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
