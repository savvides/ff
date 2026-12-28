"""Regression tests for audit-2 group A fixes (cli / dispatcher / plan)."""

from __future__ import annotations

import os
import time
from unittest.mock import MagicMock, patch

import responses
from rich.console import Console

from _cli_runner import make_cli_runner
from ff.cli import app
from ff.contracts import Asset, DraftOrderRules, Roster, StandingProjection
from ff.core.config import Config, cache_dir, load_config, save_config
from ff.sleeper import detect_format
from ff.values import ValueBook

runner = make_cli_runner()


@responses.activate
def test_finished_week_refetched_after_live_cache():
    import ff.cli as cli
    from ff.sleeper import SleeperClient

    url = "https://api.sleeper.app/v1/league/LG/matchups/{}"
    row = lambda rid, mid, pts: {"roster_id": rid, "matchup_id": mid, "points": pts}  # noqa: E731
    responses.add(responses.GET, url.format(1), json=[row(1, 1, 100.0), row(2, 1, 90.0)])
    responses.add(responses.GET, url.format(2), json=[row(1, 1, 80.0), row(2, 1, 70.0)])  # live
    responses.add(responses.GET, url.format(2), json=[row(1, 1, 112.4), row(2, 1, 95.0)])  # final
    cfg = Config(league_id="LG", season=2026)
    league = {"settings": {"start_week": 1, "playoff_week_start": 3}}

    def rosters(done: int):
        return [Roster(roster_id=1, wins=done), Roster(roster_id=2, losses=done)]

    cli._season_schedule_data(cfg, SleeperClient(), league, rosters(1))  # week 2 still live
    old = time.time() - 2 * 3600  # the next morning
    for f in cache_dir().glob("*.json"):
        os.utime(f, (old, old))
    scores, _, _, _ = cli._season_schedule_data(cfg, SleeperClient(), league, rosters(2))
    assert scores[1] == [100.0, 112.4]


def _plan_ctx():
    kid = dict(position="WR", age=22, value=4000, redraft_value=2000)
    book = ValueBook([
        Asset(id="vet", name="Vet", position="RB", age=29, value=3000, redraft_value=4500),
        Asset(id="fa", name="Free Agent", **kid),
        Asset(id="sk", name="Seller Kid", **kid),
        Asset(id="ck", name="Contender Kid", **kid),
    ])
    rosters = [
        Roster(roster_id=1, owner_id="me", team_name="Mine", player_ids=["vet"]),
        Roster(roster_id=2, owner_id="s", team_name="Other Seller", player_ids=["sk"]),
        Roster(roster_id=3, owner_id="c", team_name="Contender", player_ids=["ck"]),
    ]
    sim = [StandingProjection(roster_id=rid, team_name=str(rid), exp_wins=1.0,
                              playoff_odds=odds, draft_slot=1.0)
           for rid, odds in ((1, 0.0), (2, 0.0), (3, 0.9))]
    return {"rosters": rosters, "value_book": book, "players_meta": {}, "season_sim": sim}


def test_ask_trade_plan_targets_only_opposite_stance_rosters():
    from ff.services.llm.dispatcher import dispatch_tool

    res = dispatch_tool("get_trade_plan", {"team": "Mine"}, _plan_ctx())
    assert res["stance"] == "seller"
    assert [r["player"] for r in res["target"]] == ["Contender Kid"]


def test_draft_fit_resolves_team_once():
    from ff.services.llm import dispatcher

    book = ValueBook([Asset(id="lo", name="Lo", position="WR", value=100),
                      Asset(id="hi", name="Hi", position="WR", value=9000)])
    rosters = [Roster(roster_id=1, owner_id="o1", team_name="Dynasty Ducks", player_ids=["lo"]),
               Roster(roster_id=2, owner_id="o2", team_name="Dynasty Bears", player_ids=["hi"])]
    seen = {}

    def fake_windows(ctx, **kw):
        seen["window"] = kw["target_roster_id"]
        return []

    def fake_fits(cands, my_val, *a, **k):
        seen["val"] = my_val.roster_id
        return MagicMock(model_dump=lambda: {}), []

    ctx = {"rosters": rosters, "value_book": book, "players_meta": {}}
    with patch.object(dispatcher, "_compute_league_windows", fake_windows), \
            patch.object(dispatcher.fit, "rank_fits", fake_fits):
        dispatcher.dispatch_tool("get_draft_fit", {"team": "dynasty"}, ctx)
        assert seen == {"window": 1, "val": 1}
        dispatcher.dispatch_tool("get_draft_fit", {"team": "o2"}, ctx)
        assert seen == {"window": 2, "val": 2}


def test_plan_fab_budget_only_in_faab_leagues(fake_clients, league):
    save_config(Config(league_id="LG1", season=2026, format=detect_format(league), user_id="userA"))
    league["settings"]["waiver_budget"] = 100
    league["settings"]["waiver_type"] = 0
    res = runner.invoke(app, ["plan"])
    assert res.exit_code == 0, res.output
    assert "waiver budget" not in res.output
    league["settings"]["waiver_type"] = 2
    assert "waiver budget" in runner.invoke(app, ["plan"]).output


def test_set_draft_order_rejects_weights_not_matching_league(monkeypatch):
    save_config(Config(league_id="1", season=2026))
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    league = {"total_rosters": 10, "settings": {"playoff_teams": 6}}  # 4 non-playoff teams
    monkeypatch.setattr("ff.cli.SleeperClient.league", lambda self, lid, **k: league)
    res = runner.invoke(app, ["config", "set-draft-order", "toilet-bowl-lottery"])  # default 6 weights
    assert res.exit_code == 1
    assert "4 non-playoff teams" in res.output
    assert load_config().draft_order.round1_mode == "reverse_standings"


def test_ask_setup_league_keeps_existing_config():
    rules = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[3, 2, 1])
    save_config(Config(league_id="A", season=2026, draft_order=rules))
    with patch("ff.cli.TerminalRunner") as MockRunner, patch("ff.cli.onboard_user") as onboard:
        MockRunner.return_value.run.return_value = '{"tool": "setup_league", "kwargs": {"username": "alice"}}'
        res = runner.invoke(app, ["ask", "how does alice's team look?"])
    assert res.exit_code == 1, res.output
    assert "Already configured" in res.stderr
    assert res.stdout == ""
    onboard.assert_not_called()
    cfg = load_config()
    assert cfg.league_id == "A" and cfg.draft_order == rules


def test_values_secondary_market_hides_fc_rank_columns(fake_clients, league, monkeypatch):
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    save_config(Config(league_id="LG1", season=2026, format=detect_format(league), user_id="userA"))
    res = runner.invoke(app, ["values", "--market", "ktc"])
    assert res.exit_code == 0, res.output
    assert "posrk" not in res.output and "30d" not in res.output
