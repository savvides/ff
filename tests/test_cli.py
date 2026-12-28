"""End-to-end CLI tests. The two network clients are faked with fixtures; the
real Typer app, config I/O, valuation, and rendering all run for real."""

import re

import pytest
from typer.testing import CliRunner

from ff.cli import app
from ff.core.config import Config, save_config
from ff.sleeper import detect_format

runner = CliRunner()


def _write_config(league):
    save_config(Config(
        league_id="LG1", season="2026", name="Test Dynasty",
        format=detect_format(league), username="alice", user_id="userA",
    ))


def test_setup_writes_config(fake_clients):
    result = runner.invoke(app, ["setup", "alice"])
    assert result.exit_code == 0, result.output
    from ff.core.config import config_exists, load_config
    assert config_exists()
    assert load_config().format.superflex is True


def test_roster_defaults_to_my_team(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["roster"])
    assert result.exit_code == 0, result.output
    assert "Dynasty Warriors" in result.output
    assert "17,500" in result.output


def test_power_lists_all_teams(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["power"])
    assert result.exit_code == 0, result.output
    assert "Gridiron" in result.output
    assert "22,000" in result.output


def test_picks_league_summary(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["picks"])
    assert result.exit_code == 0, result.output
    assert "draft capital" in result.output
    # Latest draft is season 2026 -> the window is 2027-28, rounds=2 (league
    # draft_rounds unset -> the draft settings). Warriors: own mid 1st 3,100 +
    # acquired late 1st 2,400 + acquired flat 2nd 1,400 + flat 2028 1st 2,200.
    assert "9,100" in result.output
    # The full 2027 cell pins the per-pick acquired marker AND the cell order.
    assert "1st, 1st*, 2nd*" in result.output
    # And rounds derivation: 2 rounds means no 3rd/4th anywhere in the window.
    assert "3rd" not in result.output
    assert "2027" in result.output and "2028" in result.output


def test_picks_years_and_rounds_override(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["picks", "--rounds", "3"])
    assert result.exit_code == 0, result.output
    assert "3rd" in result.output  # overrides the latest draft's 2 rounds
    result = runner.invoke(app, ["picks", "--years", "1"])
    assert result.exit_code == 0, result.output
    assert "2027" in result.output and "2028" not in result.output


def test_picks_team_detail(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["picks", "Dynasty Warriors"])
    assert result.exit_code == 0, result.output
    assert "@alice" in result.output
    assert "9,100" in result.output
    assert "from Gridiron Kings" in result.output  # acquired pick names its origin
    assert "@bob" in result.output
    # The tier COLUMN itself, not the footer text: own 2027 1st row reads
    # own | mid | 3,100. (The footer always contains "early/mid/late".)
    assert re.search(r"own\s+│\s+mid\s+│\s+3,100", result.output)

    by_user = runner.invoke(app, ["picks", "@alice"])
    assert by_user.exit_code == 0, by_user.output
    assert "Dynasty Warriors (@alice)" in by_user.output


def test_waivers_pool_size(fake_clients, league, trending, monkeypatch):
    from unittest.mock import Mock
    import ff.cli as cli
    _write_config(league)
    sc = cli.SleeperClient()
    sc.trending = Mock(return_value=trending)
    orig_players = sc.players
    sc.players = Mock(side_effect=orig_players)
    monkeypatch.setattr(cli, "SleeperClient", lambda: sc)
    result = runner.invoke(app, ["waivers", "--limit", "20"])
    assert result.exit_code == 0, result.output
    sc.trending.assert_called_once_with(kind="add", limit=60)
    sc.players.assert_called_once_with(fresh=True)


def test_values_by_position(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["values", "-p", "WR"])
    assert result.exit_code == 0, result.output
    assert "Odunze" in result.output


def test_trade_command(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs",
                                 "--get", "Bijan Robinson,2027 1st"])
    assert result.exit_code == 0, result.output
    assert "win" in result.output.lower()
    # A tier-less pick in a tiered round is called out with what each tier is worth.
    assert "priced as a generic pick" in result.output
    assert "name the tier" in result.output


def test_cleanup_command(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["cleanup"])
    assert result.exit_code == 0, result.output
    # roster 1: 2 starters + 1 bench kicker, cap 12 -> 9 open
    assert "9 open" in result.output
    assert "taxi 0/2" in result.output
    # the 0-value bench kicker is the drop candidate, and its drop frees an active slot
    assert "Test Kicker" in result.output
    assert "active slot" in result.output


def test_cleanup_offers_ir_for_out_players_when_the_league_allows_it(fake_clients, league,
                                                                     players_meta):
    league["settings"]["reserve_allow_out"] = 1
    players_meta["9999"]["injury_status"] = "Out"  # the bench kicker
    _write_config(league)
    result = runner.invoke(app, ["cleanup"])
    assert result.exit_code == 0, result.output
    assert "move to IR" in result.output
    assert re.search(r"Test Kicker\s.*\sOut\s", result.output)
    assert "or an IR move opens room" in result.output
    assert "Sleeper blocks adds and drops" in result.output


def test_waivers_command(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["waivers"])
    assert result.exit_code == 0, result.output
    assert "Odunze" in result.output


def test_command_without_config_fails_cleanly(fake_clients):
    result = runner.invoke(app, ["roster"])
    assert result.exit_code == 1
    assert "ff setup" in result.output


def test_setup_with_league_id_still_records_user(fake_clients):
    result = runner.invoke(app, ["setup", "alice", "--league-id", "LG1"])
    assert result.exit_code == 0, result.output
    from ff.core.config import load_config
    assert load_config().user_id == "userA"  # not None, so `roster` finds the team


def test_movers_command(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["movers"])
    assert result.exit_code == 0, result.output
    assert "Allen" in result.output  # biggest sell-high in the fixture


def test_network_error_is_a_clean_message(fake_clients, league, monkeypatch):
    _write_config(league)
    import requests

    class Boom:
        def fetch(self, fmt, *args, **kwargs):
            raise requests.exceptions.ConnectionError("no network")

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: Boom())
    result = runner.invoke(app, ["values"])
    assert result.exit_code == 1
    assert "could not reach" in result.output


def test_lineup_command(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["lineup"])
    assert result.exit_code == 0, result.output
    assert "optimal lineup" in result.output
    assert "Chase" in result.output  # WR slot filled by the projected starter


# Sleeper flips `week` and `display_week` at different times, in either order:
# on Tuesday 2026-09-29 it returned week 4 / display_week 3 (week 3 was over),
# while its docs example shows week 2 / display_week 3.
@pytest.mark.parametrize("state", [
    {"season": "2026", "week": 4, "display_week": 3},
    {"season": "2026", "week": 3, "display_week": 4},
])
@pytest.mark.parametrize("args", [[], ["--week", "4"]])
def test_lineup_plans_the_open_week(fake_clients, league, monkeypatch, state, args):
    from unittest.mock import Mock

    import ff.cli as cli
    sleeper = cli.SleeperClient()
    sleeper.state = lambda *a, **k: state
    monkeypatch.setattr(cli, "SleeperClient", lambda *a, **k: sleeper)
    projections = Mock(week=Mock(return_value={"7564": {"rec": 8, "rec_yd": 100, "rec_td": 1}}))
    monkeypatch.setattr(cli, "ProjectionsClient", lambda *a, **k: projections)
    _write_config(league)
    result = runner.invoke(app, ["lineup", *args])
    assert result.exit_code == 0, result.output
    projections.week.assert_called_once_with("2026", 4, fresh=True)
    assert "2026 week 4" in result.output
    # the open week gets current injuries and game locks, not a projection-only scenario
    assert "Projection-only scenario" not in result.output


@pytest.mark.parametrize("state, week", [
    ({}, 1),
    ({"week": 0, "display_week": 0}, 1),
    ({"week": None, "display_week": 5}, 5),
    ({"week": 7}, 7),
])
def test_current_week_falls_back_and_never_drops_below_one(state, week):
    from ff.cli import _current_week
    assert _current_week(state) == week


def test_draft_command_resolves_pick_ownership(fake_clients, league):
    """Regression: pick ownership needs slot_to_roster_id, which only the single
    /draft endpoint returns - not the /drafts list. So 'your picks' must populate."""
    _write_config(league)
    result = runner.invoke(app, ["draft", "--limit", "5"])
    assert result.exit_code == 0, result.output
    assert "your picks" in result.output
    assert "#1" in result.output  # used R1 pick (Chase)
    assert "#4" in result.output  # upcoming R2 pick (slot 1, 3 teams -> pick 4)
    assert "best available" in result.output  # substring kept for back-compat
    # team-aware additions: status header first, standing table, fit board, rec
    assert "status" in result.output
    assert "where you stand" in result.output
    assert "FOR YOU" in result.output
    assert "recommend" in result.output


def test_draft_mode_override_sets_status(fake_clients, league):
    """--mode forces the lens deterministically, independent of auto-detection."""
    _write_config(league)
    reb = runner.invoke(app, ["draft", "--mode", "rebuild", "--limit", "5"])
    assert reb.exit_code == 0, reb.output
    assert "REBUILD" in reb.output
    con = runner.invoke(app, ["draft", "--mode", "contend", "--limit", "5"])
    assert con.exit_code == 0, con.output
    assert "CONTEND" in con.output


def test_draft_rejects_unknown_mode(fake_clients, league):
    """A typo'd --mode must fail loudly, not silently fall back to auto-detect."""
    _write_config(league)
    result = runner.invoke(app, ["draft", "--mode", "contnd", "--limit", "5"])
    assert result.exit_code == 1
    assert "--mode must be" in result.output


def test_corrupt_config_is_a_clean_message(fake_clients):
    from ff.core import config as cfgmod
    home = cfgmod.home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text("{ this is not valid json")
    result = runner.invoke(app, ["power"])
    assert result.exit_code == 1
    assert "corrupt" in result.output


def test_cli_trade_dual_market_output(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson,2027 1st"])
    assert result.exit_code == 0, result.output
    # Must have both FC and KTC columns
    assert "FC" in result.output
    assert ("KTC" in result.output or "Dealer" in result.output)
    # Must display dual-market verdict banner and arbitrage classification
    assert "Consensus Win" in result.output


def test_cli_trade_shows_site_adjustments_rule_and_provenance(fake_clients, league):
    # 1-for-2: FantasyCalc credits the single-asset side (Gibbs, 8000) with the other
    # side's cheapest piece, floor(min(2027 1st * 0.6982, 753)); ff prints that row,
    # the site totals, the offer rule, and where the values came from.
    _write_config(league)
    result = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson,2027 1st"])
    assert result.exit_code == 0, result.output
    assert "+ site package adjustment" in result.output and "= site total" in result.output
    assert "offer rule: FAIL" in result.output
    assert "values: FantasyCalc" in result.output and "KTC" in result.output


def test_cli_trade_ktc_mode_without_ktc_shows_the_fantasycalc_numbers_it_judges(fake_clients, league,
                                                                              book, monkeypatch):
    class FantasyCalcOnly:
        def fetch(self, fmt, include_secondary=True, **kwargs):
            return book

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: FantasyCalcOnly())
    _write_config(league)
    result = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "-m", "ktc"])
    assert result.exit_code == 0, result.output
    assert "verdict (FantasyCalc - KTC cannot price this)" in result.output
    assert "FC" in result.output and "8,000" in result.output  # Gibbs' FantasyCalc value is shown


def test_cli_trade_cannot_judge_when_a_calculator_changed(fake_clients, league, monkeypatch):
    monkeypatch.setattr("ff.cli.check_calculators", lambda *a, **k: ["KTC adjustPackageNew() changed"])
    _write_config(league)
    result = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson"])
    assert result.exit_code == 0, result.output
    assert "offer rule: cannot judge" in result.output
    assert "KTC adjustPackageNew() changed" in result.output


def test_cli_trade_market_flag(fake_clients, league):
    _write_config(league)
    # --market fc should only show single market
    res_fc = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--market", "fc"])
    assert res_fc.exit_code == 0, res_fc.output
    assert "Dealer" not in res_fc.output and "KTC" not in res_fc.output

    # --market dealer should show secondary evaluation
    res_dealer = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--market", "dealer"])
    assert res_dealer.exit_code == 0, res_dealer.output
    assert ("KTC" in res_dealer.output or "Dealer" in res_dealer.output)

    # --market ktc should show secondary evaluation
    res_ktc = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--market", "ktc"])
    assert res_ktc.exit_code == 0, res_ktc.output
    assert ("KTC" in res_ktc.output or "Dealer" in res_ktc.output)

    # Invalid market
    res_inv = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--market", "invalid"])
    assert res_inv.exit_code == 1
    assert "--market must be" in res_inv.output


def test_cli_values_market_flag(fake_clients, league):
    _write_config(league)
    # Default (both) shows FC and KTC columns
    res_both = runner.invoke(app, ["values", "-p", "WR"])
    assert res_both.exit_code == 0, res_both.output
    assert "FC" in res_both.output
    assert ("KTC" in res_both.output or "Dealer" in res_both.output)

    # --market fc
    res_fc = runner.invoke(app, ["values", "-p", "WR", "--market", "fc"])
    assert res_fc.exit_code == 0, res_fc.output
    assert "Dealer" not in res_fc.output and "KTC" not in res_fc.output

    # --market dealer
    res_dealer = runner.invoke(app, ["values", "-p", "WR", "--market", "dealer"])
    assert res_dealer.exit_code == 0, res_dealer.output
    assert ("KTC" in res_dealer.output or "Dealer" in res_dealer.output)

    # --market ktc (alias)
    res_ktc = runner.invoke(app, ["values", "-p", "WR", "--market", "ktc"])
    assert res_ktc.exit_code == 0, res_ktc.output
    assert ("KTC" in res_ktc.output or "Dealer" in res_ktc.output)

    # Invalid market
    res_inv = runner.invoke(app, ["values", "--market", "bad"])
    assert res_inv.exit_code == 1
    assert "--market must be" in res_inv.output


def test_cli_movers_arbitrage(fake_clients, league, multi_market_book, monkeypatch):
    """Header-only empty tables must fail: the dual-market book has Gibbs.

    The fixture's KTC values follow FC's order exactly, which is no disagreement
    once both markets share one scale, so swap two ranks: KTC here puts Gibbs
    (8,400) above Bijan, FC the reverse."""
    from ff.values import ValueBook
    assets = [a.model_copy() for a in multi_market_book.assets]
    for a in assets:
        if a.name == "Bijan Robinson":
            a.secondary_value = 8300

    class SwappedKtc:
        def fetch(self, fmt, **kwargs):
            return ValueBook(assets)

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: SwappedKtc())
    _write_config(league)
    res = runner.invoke(app, ["movers", "--arbitrage"])
    assert res.exit_code == 0, res.output
    assert "Jahmyr Gibbs" in res.output
    assert "8,000" in res.output  # FC
    assert "8,400" in res.output  # Dealer
    assert "No market arbitrage opportunities found" not in res.output

    # --buy = Dealer > FC; --sell = FC > Dealer
    res_buy = runner.invoke(app, ["movers", "--arbitrage", "--buy"])
    assert res_buy.exit_code == 0, res_buy.output
    assert "Jahmyr Gibbs" in res_buy.output

    res_sell = runner.invoke(app, ["movers", "--arbitrage", "--sell"])
    assert res_sell.exit_code == 0, res_sell.output
    assert "Bijan Robinson" in res_sell.output


def test_ktc_outage_is_reported_not_silent(fake_clients, league, book, monkeypatch):
    """With no KTC values at all, the default dual-market views say so instead of
    quietly falling back to FantasyCalc (or claiming there is no arbitrage)."""
    class FantasyCalcOnly:
        def fetch(self, fmt, **kwargs):
            return book

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: FantasyCalcOnly())
    _write_config(league)
    outage = "KeepTradeCut values are unavailable right now"
    for args in (["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson"],
                 ["values"], ["movers", "--arbitrage"]):
        res = runner.invoke(app, args)
        assert res.exit_code == 0, res.output
        assert outage in res.output, args
    assert "No market arbitrage opportunities found" not in res.output


def test_cli_roster_shows_depth_and_injury(fake_clients, league):
    _write_config(league)
    # Roster 3 has Backup Tightend with [Q - Ankle] and TE2
    res = runner.invoke(app, ["roster", "carol"])
    assert res.exit_code == 0, res.output
    assert "Backup Tightend" in res.output
    assert "TE2" in res.output
    assert "[Q - Ankle]" in res.output


def test_cli_trade_shows_depth_and_injury(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "-m", "fc"])
    assert res.exit_code == 0, res.output
    assert "Bijan Robinson [RB1]" in res.output
    assert "Jahmyr Gibbs [RB1] [Q - Hamstring]" in res.output


def test_cli_news_command(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["news"])
    assert res.exit_code == 0, res.output
    assert "Backup Tightend" in res.output
    assert "Questionable" in res.output or "Q - Ankle" in res.output


def test_cli_config_set_llm_case_insensitive(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["config", "set-llm", "CLAUDE"])
    assert res.exit_code == 0, res.output
    assert "Updated LLM backend to claude" in res.output


def test_cli_doctor_alias(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0, res.output
    assert "System Health Scorecard" in res.output or "QA Report" in res.output or "Checks" in res.output


def test_cli_setup_invalid_league_id(fake_clients, monkeypatch):
    from ff.cli import SleeperClient
    fake_inst = SleeperClient()
    fake_inst.league = lambda lid: None
    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: fake_inst)
    res = runner.invoke(app, ["setup", "alice", "--league-id", "nonexistent_id"])
    assert res.exit_code == 1
    assert "could not find Sleeper league" in res.output


def test_cli_trade_dealer_positional_swings(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "-m", "dealer"])
    assert res.exit_code == 0, res.output
    assert "positional swing" in res.output
    assert ("KTC" in res.output or "Dealer" in res.output)


def test_cli_lineup_handles_unsupported_slots(fake_clients, league, monkeypatch):
    # Add an unsupported slot to the league roster positions
    from ff.cli import SleeperClient
    custom_league = dict(league)
    custom_league["roster_positions"] = list(league.get("roster_positions", [])) + ["IDP"]
    _write_config(custom_league)
    fake_inst = SleeperClient()
    fake_inst.league = lambda lid, **kwargs: custom_league
    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: fake_inst)
    res = runner.invoke(app, ["lineup"])
    assert res.exit_code == 1, res.output
    assert "Unsupported lineup slots: IDP" in res.output


def test_cli_lazy_context_pick_window(fake_clients, league):
    from ff.cli import _LazyContext, SleeperClient
    from ff.core.config import Config
    cfg = Config(league_id="LG1", season="2026", format=detect_format(league), user_id="userA")
    sc = SleeperClient()
    drafts = sc.drafts
    calls = []
    sc.drafts = lambda lid: calls.append(lid) or drafts(lid)
    ctx = _LazyContext(cfg, sc)
    # Same window as `ff picks`: after the latest (2026) draft, its 2 rounds.
    assert ctx["seasons"] == ["2027", "2028"]
    assert ctx["rounds"] == 2
    assert calls == ["LG1"]


def test_cli_lazy_context_value_book_scope(fake_clients, league, book, multi_market_book):
    from ff.cli import _LazyContext, SleeperClient
    from ff.core.config import Config
    cfg = Config(league_id="LG1", season="2026", format=detect_format(league), user_id="userA")
    assert _LazyContext(cfg, SleeperClient())["value_book"] is multi_market_book
    assert _LazyContext(cfg, SleeperClient(), include_secondary=False)["value_book"] is book


def test_cli_lazy_context(fake_clients, league):
    from ff.cli import _LazyContext, SleeperClient
    from ff.core.config import Config
    cfg = Config(
        league_id="LG1", season="2026", name="Test Dynasty",
        format=detect_format(league), username="alice", user_id="userA",
    )
    sc = SleeperClient()
    ctx = _LazyContext(cfg, sc)
    assert "config" in ctx
    # rosters should not be in keys until accessed
    assert "rosters" not in dict.keys(ctx)
    rosters = ctx["rosters"]
    assert len(rosters) > 0
    assert "rosters" in dict.keys(ctx)


def test_cleanup_handles_null_league(fake_clients, league, monkeypatch):
    _write_config(league)
    import ff.cli
    fake_sc = ff.cli.SleeperClient()
    fake_sc.league = lambda lid, fresh=False: None
    monkeypatch.setattr("ff.cli.SleeperClient", lambda: fake_sc)
    result = runner.invoke(app, ["cleanup"])
    assert result.exit_code == 0, result.output


def test_setup_historical_league_id_detects_season(fake_clients, league, monkeypatch):
    from ff.core.config import load_config
    import ff.cli
    historical_league = dict(league)
    historical_league["season"] = "2023"
    historical_league["league_id"] = "HIST_123"
    fake_sc = ff.cli.SleeperClient()
    fake_sc.league = lambda lid, fresh=False: historical_league
    monkeypatch.setattr("ff.cli.SleeperClient", lambda: fake_sc)
    result = runner.invoke(app, ["setup", "alice", "--league-id", "HIST_123"])
    assert result.exit_code == 0, result.output
    cfg = load_config()
    assert cfg.season == 2023


def test_cli_compare_command(fake_clients, league, monkeypatch):
    monkeypatch.setenv("FF_QA", "strict")
    _write_config(league)
    direct = runner.invoke(app, ["compare", "Ja'Marr Chase", "Jahmyr Gibbs"])
    assert direct.exit_code == 0, direct.output
    assert "Start/sit comparison" in direct.output
    assert "Both players" in direct.output
    assert direct.output.count("QA:") == 1


def test_cli_waivers_weekly_command(fake_clients, league, monkeypatch):
    _write_config(league)
    import ff.cli as cli
    projections = cli.ProjectionsClient()
    projections.snapshot = lambda *a, **k: (
        {**projections.week("2026", 1), "weekly_free": {"rec": 30}},
        {"weekly_free": {"full_name": "Weekly Free", "position": "WR", "team": "SEA", "injury_status": None}},
    )
    monkeypatch.setattr(cli, "ProjectionsClient", lambda: projections)
    direct = runner.invoke(app, ["waivers", "--weekly", "--position", "WR", "--limit", "5"])
    assert direct.exit_code == 0, direct.output
    assert "Weekly Free" in direct.output and "+30.00" in direct.output
    assert "claim status" in direct.output


def test_cli_rejects_jev_backend(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["config", "set-llm", "jev"])
    assert res.exit_code != 0
    assert "Invalid backend 'jev'" in res.output

    res_ask = runner.invoke(app, ["ask", "who should I start", "--backend", "jev"])
    assert res_ask.exit_code != 0
    assert "Invalid backend 'jev'" in res_ask.output


def test_load_refreshes_league_format_from_sleeper(fake_clients, monkeypatch):
    from ff.cli import _load
    from ff.core.config import Config, save_config, load_config
    from ff.contracts import Format
    # Save a stale 1QB format
    stale_fmt = Format(superflex=False, num_qbs=1, num_teams=12, ppr=1.0)
    save_config(Config(league_id="LG1", season=2026, format=stale_fmt, user_id="userA"))

    cfg, sc = _load()
    # fake_clients returns the fixture league which is Superflex with TEP 0.5
    assert cfg.format.superflex is True
    assert cfg.format.num_qbs == 2
    assert cfg.format.tep == 0.5
    # verify config was updated on disk
    assert load_config().format.superflex is True


def test_window_command_defaults_to_my_team_and_flags_middle_trap(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["window"])
    assert result.exit_code == 0, result.output
    assert "Dynasty Warriors" in result.output
    assert "MIDDLE TRAP" in result.output
    assert "PIVOT_" in result.output
    assert "Seasonal Liquidity" in result.output
    assert ("Duration & RB Exposure" in result.output or "align" in result.output.lower())


def test_window_scouting_rival_ignores_my_config_mode(fake_clients, league):
    save_config(Config(
        league_id="LG1", season=2026, name="Test Dynasty",
        format=detect_format(league), username="alice", user_id="userA",
        window_mode="rebuild",
    ))
    scout = runner.invoke(app, ["window", "Gridiron Kings"])
    assert scout.exit_code == 0, scout.output
    assert "Gridiron Kings" in scout.output
    assert "CONTEND" in scout.output
    assert "contend" in scout.output
    assert "auto" in scout.output
    assert "config" not in scout.output

    override = runner.invoke(app, ["window", "Gridiron Kings", "--mode", "rebuild"])
    assert override.exit_code == 0, override.output
    assert "Gridiron Kings" in override.output
    assert "CONTEND" in override.output
    assert "rebuild" in override.output
    assert "override" in override.output


def test_window_invalid_mode_and_unknown_team_fail(fake_clients, league):
    _write_config(league)
    bad_mode = runner.invoke(app, ["window", "--mode", "invalid"])
    assert bad_mode.exit_code == 1
    assert "--mode must be" in bad_mode.output

    bad_team = runner.invoke(app, ["window", "nonexistent"])
    assert bad_team.exit_code == 1
    assert "could not find that team" in bad_team.output


def test_config_set_window_command(fake_clients, league):
    from ff.core.config import load_config

    _write_config(league)
    res = runner.invoke(app, ["config", "set-window", "rebuild"])
    assert res.exit_code == 0, res.output
    assert load_config().window_mode == "rebuild"

    bad = runner.invoke(app, ["config", "set-window", "bogus"])
    assert bad.exit_code != 0


def test_power_shows_max_pf_and_window_preserving_player_totals(fake_clients, league, rosters_raw):
    _write_config(league)
    result = runner.invoke(app, ["power"])
    assert result.exit_code == 0, result.output
    assert "22,000" in result.output
    assert "max pf" in result.output
    assert "window" in result.output
    assert "CONTEND" in result.output
    assert "MIDDLE" in result.output
    assert "REBUILD" in result.output
    assert "-" in result.output

    # Non-zero Max PF displays numeric value and config override marks *
    rosters_raw[0]["settings"]["ppts"] = 1620
    save_config(Config(
        league_id="LG1", season=2026, name="Test Dynasty",
        format=detect_format(league), username="alice", user_id="userA",
        window_mode="rebuild",
    ))
    result2 = runner.invoke(app, ["power"])
    assert result2.exit_code == 0, result2.output
    assert "1620" in result2.output
    assert "REBUILD*" in result2.output


def test_trade_shows_strategy_filters_and_honors_mode(fake_clients, league):
    _write_config(league)
    res = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson,2027 1st"])
    assert res.exit_code == 0, res.output
    assert "Strategy Filters" in res.output
    assert "Duration" in res.output
    assert "RB Option Risk" in res.output
    assert "Seasonal Liquidity" in res.output
    assert "Net win-now shift:" in res.output
    assert "Net future shift:" in res.output

    # --market fc must never leak Dealer or KTC strings in Strategy Filters
    res_fc = runner.invoke(
        app,
        ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson,2027 1st", "--market", "fc"],
    )
    assert res_fc.exit_code == 0, res_fc.output
    assert "Strategy Filters" in res_fc.output
    assert "Dealer" not in res_fc.output and "KTC" not in res_fc.output

    # --mode changes Duration evaluation deterministically
    res_contend = runner.invoke(
        app,
        ["trade", "--give", "Ja'Marr Chase", "--get", "Rome Odunze,2027 1st", "--mode", "contend"],
    )
    assert res_contend.exit_code == 0, res_contend.output
    assert "MISMATCH" in res_contend.output

    res_rebuild = runner.invoke(
        app,
        ["trade", "--give", "Ja'Marr Chase", "--get", "Rome Odunze,2027 1st", "--mode", "rebuild"],
    )
    assert res_rebuild.exit_code == 0, res_rebuild.output
    assert "ALIGNED" in res_rebuild.output


def test_trade_without_user_id_degrades_duration_to_na(fake_clients, league):
    save_config(Config(
        league_id="LG1", season=2026, name="Test Dynasty",
        format=detect_format(league), username="alice", user_id=None,
    ))
    res = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson"])
    assert res.exit_code == 0, res.output
    assert "Strategy Filters" in res.output
    assert "Duration" in res.output
    assert "N/A" in res.output
    assert "offer rule:" in res.output


def test_draft_honors_config_window_mode(fake_clients, league):
    save_config(Config(
        league_id="LG1", season=2026, name="Test Dynasty",
        format=detect_format(league), username="alice", user_id="userA",
        window_mode="rebuild",
    ))
    res = runner.invoke(app, ["draft", "--draft-id", "DR1"])
    assert res.exit_code == 0, res.output
    assert "REBUILD" in res.output

    res_ovr = runner.invoke(app, ["draft", "--draft-id", "DR1", "--mode", "contend"])
    assert res_ovr.exit_code == 0, res_ovr.output
    assert "CONTEND" in res_ovr.output

    # Explicit --mode auto clears saved config window_mode and uses live window diagnosis
    res_auto = runner.invoke(app, ["draft", "--draft-id", "DR1", "--mode", "auto"])
    assert res_auto.exit_code == 0, res_auto.output
    assert "BALANCED" in res_auto.output


def test_window_renders_duration_and_rb_exposure_table(fake_clients, league, book, monkeypatch):
    import ff.cli as cli

    _write_config(league)
    sc = cli.SleeperClient()
    sc.state = lambda *a, **k: {"season_type": "pre"}
    monkeypatch.setattr(cli, "SleeperClient", lambda *a, **k: sc)
    for asset in book.assets:
        if asset.id == "9221":
            asset.age = 28.0
    result = runner.invoke(app, ["window"])
    assert result.exit_code == 0, result.output
    assert "Duration & RB Exposure" in result.output
    assert "Jahmyr Gibbs" in result.output
    assert "RB_OFFSEASON_DECAY" in result.output
    assert "HIGH" in result.output


def test_fab_command_requires_a_budget_league(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["fab"])
    assert result.exit_code == 1
    assert "waiver budget" in result.output


def test_standings_before_any_game(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["standings"])
    assert result.exit_code == 1
    assert "no games played" in result.output


def test_plan_command(fake_clients, league):
    _write_config(league)
    result = runner.invoke(app, ["plan"])
    assert result.exit_code == 0, result.output
    assert "stance:" in result.output
    assert "trades" in result.output


def test_cli_trade_dp_default_and_fc_only_and_tep_note(fake_clients, league, book, monkeypatch):
    from ff.values import ValueBook

    dp_map = {"7564": 9000, "9221": 8100, "8138": 8600, "4984": 7000}
    dp_assets = [a.model_copy(update={"secondary_value": dp_map.get(a.id)}) for a in book.assets]
    dp_book = ValueBook(
        dp_assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
        secondary_notes=["DynastyProcess values do not adjust for TE premium"],
    )

    class DpValuesClient:
        def fetch(self, fmt, include_secondary=True, **kwargs):
            return dp_book if include_secondary else book

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: DpValuesClient())
    _write_config(league)

    res = runner.invoke(app, ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson"])
    assert res.exit_code == 0, res.output
    assert "DP" in res.output and "DynastyProcess" in res.output
    assert res.output.count("DynastyProcess values do not adjust for TE premium") == 1

    res_fc = runner.invoke(
        app,
        ["trade", "--give", "Ja'Marr Chase", "--get", "Bijan Robinson", "--fc-only"],
    )
    assert res_fc.exit_code == 0, res_fc.output
    assert "FC-only mode" in res_fc.output
    assert "PASS" in res_fc.output
    assert "DynastyProcess values do not adjust for TE premium" not in res_fc.output


def test_cli_trade_ktc_file_loads_ktc_with_no_dp_caveat(
    fake_clients, league, fc_entries, tmp_path, monkeypatch,
):
    import json
    from ff.values import ValuesClient as RealValuesClient

    pool_file = tmp_path / "ktc_pool.json"
    pool_file.write_text(json.dumps([
        {"playerName": "Ja'Marr Chase", "position": "WR", "sleeper_id": "7564",
         "superflexValues": {"value": 9600}},
        {"playerName": "Jahmyr Gibbs", "position": "RB", "sleeper_id": "9221",
         "superflexValues": {"value": 8400}},
        {"playerName": "Bijan Robinson", "position": "RB", "sleeper_id": "8138",
         "superflexValues": {"value": 8900}},
        {"playerName": "Brock Bowers", "position": "TE", "sleeper_id": "6666",
         "superflexValues": {"value": 6100, "tep": {"value": 7200}}},
    ]), encoding="utf-8")

    seen_ktc_files = []

    def _spy_vc(*args, **kwargs):
        seen_ktc_files.append(kwargs.get("ktc_file"))
        return RealValuesClient(*args, **kwargs)

    monkeypatch.setattr("ff.cli.ValuesClient", _spy_vc)
    monkeypatch.setattr("ff.values.client.get_json", lambda *a, **k: fc_entries)
    _write_config(league)  # league has bonus_rec_te = 0.5 -> TE+ tier

    res = runner.invoke(
        app,
        ["trade", "--give", "Jahmyr Gibbs", "--get", "Brock Bowers", "--ktc-file", str(pool_file)],
    )
    assert res.exit_code == 0, res.output
    assert seen_ktc_files[-1] == pool_file
    assert "FC" in res.output
    assert "KTC" in res.output
    assert "7,200" in res.output
    assert "offer rule:" in res.output
    assert "needs both markets" not in res.output
    assert "DynastyProcess values do not adjust for TE premium" not in res.output

    res_ktc = runner.invoke(
        app,
        ["trade", "--give", "Jahmyr Gibbs", "--get", "Brock Bowers",
         "--market", "ktc", "--ktc-file", str(pool_file)],
    )
    assert res_ktc.exit_code == 0, res_ktc.output
    assert "FC" in res_ktc.output
    assert "KTC" in res_ktc.output
    assert "7,200" in res_ktc.output
    assert "offer rule:" in res_ktc.output
    assert "needs both markets" not in res_ktc.output
    assert "DynastyProcess values do not adjust for TE premium" not in res_ktc.output


def test_cli_trade_invalid_or_missing_ktc_file_errors_cleanly(
    fake_clients, league, fc_entries, tmp_path, monkeypatch,
):
    from ff.values import ValuesClient as RealValuesClient

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: RealValuesClient(*a, **k))
    monkeypatch.setattr("ff.values.client.get_json", lambda *a, **k: fc_entries)
    _write_config(league)

    missing = tmp_path / "missing.json"
    res_missing = runner.invoke(
        app,
        ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--ktc-file", str(missing)],
    )
    assert res_missing.exit_code == 1
    assert "KTC pool file" in res_missing.output

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    res_bad = runner.invoke(
        app,
        ["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson", "--ktc-file", str(bad)],
    )
    assert res_bad.exit_code == 1
    assert "KTC pool file" in res_bad.output


def test_cli_movers_arbitrage_dp_label(fake_clients, league, book, monkeypatch):
    from ff.values import ValueBook

    dp_map = {"7564": 9600, "8138": 8300, "9221": 8400, "4984": 7200, "6666": 6000}
    dp_assets = [a.model_copy(update={"secondary_value": dp_map.get(a.id)}) for a in book.assets]
    dp_book = ValueBook(
        dp_assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
        secondary_notes=["DynastyProcess values do not adjust for TE premium"],
    )

    class DpValuesClient:
        def fetch(self, fmt, include_secondary=True, **kwargs):
            return dp_book

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: DpValuesClient())
    _write_config(league)

    res = runner.invoke(app, ["movers", "--arbitrage"])
    assert res.exit_code == 0, res.output
    assert "DP" in res.output
    assert "DP@FC" in res.output
    assert "Jahmyr Gibbs" in res.output
    assert res.output.count("DynastyProcess values do not adjust for TE premium") == 1


def test_cli_values_dp_and_ktc_file(fake_clients, league, fc_entries, tmp_path, monkeypatch):
    import json
    from ff.values import ValueBook, ValuesClient as RealValuesClient
    from ff.values.client import _asset_from_entry

    dp_map = {"7564": 9000, "9221": 8100, "8138": 8600, "4984": 7000, "6666": 5900}
    dp_book = ValueBook(
        [_asset_from_entry(e, secondary_map=dp_map) for e in fc_entries],
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
        secondary_notes=["DynastyProcess values do not adjust for TE premium"],
    )

    class DpValuesClient:
        def fetch(self, fmt, include_secondary=True, **kwargs):
            return dp_book

    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: DpValuesClient())
    _write_config(league)

    res_dp = runner.invoke(app, ["values", "--market", "dp"])
    assert res_dp.exit_code == 0, res_dp.output
    assert "DynastyProcess" in res_dp.output
    assert "DP" in res_dp.output
    assert res_dp.output.count("DynastyProcess values do not adjust for TE premium") == 1

    pool_file = tmp_path / "ktc_pool.json"
    pool_file.write_text(json.dumps([
        {"playerName": "Brock Bowers", "position": "TE", "sleeper_id": "6666",
         "superflexValues": {"value": 6100, "tep": {"value": 7200}}},
    ]), encoding="utf-8")
    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: RealValuesClient(*a, **k))
    monkeypatch.setattr("ff.values.client.get_json", lambda *a, **k: fc_entries)

    res_ktc = runner.invoke(app, ["values", "--market", "ktc", "--ktc-file", str(pool_file), "-p", "TE"])
    assert res_ktc.exit_code == 0, res_ktc.output
    assert "KTC" in res_ktc.output
    assert "7,200" in res_ktc.output
    assert "DynastyProcess values do not adjust for TE premium" not in res_ktc.output


def test_cli_offers_forwards_market_ktc_file_and_fc_only(fake_clients, league, tmp_path, monkeypatch):
    import ff.offers as offers_mod

    _write_config(league)
    seen = []

    def _stub_main(argv=None):
        seen.append(list(argv or []))
        return 0

    monkeypatch.setattr(offers_mod, "main", _stub_main)
    pool_file = tmp_path / "ktc_pool.json"
    pool_file.write_text("[]", encoding="utf-8")

    res = runner.invoke(
        app,
        ["offers", "--sell", "Ja'Marr Chase", "--market", "ktc", "--ktc-file", str(pool_file), "--fc-only"],
    )
    assert res.exit_code == 0, res.output
    assert seen == [[
        "--max-age", "26.0", "--limit", "5", "--market", "ktc",
        "--ktc-file", str(pool_file), "--fc-only", "--sell", "Ja'Marr Chase",
    ]]

    bad = runner.invoke(app, ["offers", "--sell", "Ja'Marr Chase", "--market", "invalid"])
    assert bad.exit_code == 1
    assert "--market must be dp or ktc" in bad.output


def test_config_set_draft_order_preserves_defaults_and_validates(ff_home, monkeypatch):
    from rich.console import Console
    from ff.core.config import Config, load_config, save_config

    save_config(Config(league_id="1", season=2026))
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    league = {"total_rosters": 12, "settings": {"playoff_teams": 6}}
    monkeypatch.setattr("ff.cli.SleeperClient.league", lambda self, lid, **k: league)

    res = runner.invoke(app, ["config", "set-draft-order", "toilet-bowl-lottery"])
    assert res.exit_code == 0, res.output
    cfg = load_config()
    assert cfg.draft_order.round1_mode == "toilet_bowl_lottery"
    assert cfg.draft_order.lottery_weights == [20, 17, 14, 11, 8, 5]

    league["settings"]["playoff_teams"] = 8
    res2 = runner.invoke(
        app,
        ["config", "set-draft-order", "toilet-bowl-lottery", "--weights", "10,8,6,4", "--advances", "loser"],
    )
    assert res2.exit_code == 0, res2.output
    cfg2 = load_config()
    assert cfg2.draft_order.lottery_weights == [10, 8, 6, 4]
    assert cfg2.draft_order.toilet_bowl_advances == "loser"

    bad = runner.invoke(app, ["config", "set-draft-order", "toilet-bowl-lottery", "--weights", "10,0"])
    assert bad.exit_code != 0

    rev = runner.invoke(app, ["config", "set-draft-order", "reverse-standings"])
    assert rev.exit_code == 0 and load_config().draft_order.round1_mode == "reverse_standings"


def test_finish_ranks_by_round_breaks_tied_r1_slots_deterministically():
    from ff.cli import _finish_ranks_by_round
    from ff.contracts import RosterValuation, StandingProjection

    tied_sim = [
        StandingProjection(
            roster_id=1, team_name="T1", exp_wins=11.0, playoff_odds=1.0,
            draft_slot=6.0, later_draft_slot=6.0, lottery_odds_101=0.0,
        ),
        StandingProjection(
            roster_id=5, team_name="T5", exp_wins=8.0, playoff_odds=0.9,
            draft_slot=4.0, later_draft_slot=4.0, lottery_odds_101=0.0,
        ),
        StandingProjection(
            roster_id=6, team_name="T6", exp_wins=8.0, playoff_odds=0.9,
            draft_slot=4.0, later_draft_slot=4.0, lottery_odds_101=0.0,
        ),
        StandingProjection(
            roster_id=3, team_name="T3", exp_wins=4.0, playoff_odds=0.05,
            draft_slot=2.5, later_draft_slot=3.0, lottery_odds_101=0.2,
        ),
        StandingProjection(
            roster_id=4, team_name="T4", exp_wins=2.0, playoff_odds=0.0,
            draft_slot=2.5, later_draft_slot=1.0, lottery_odds_101=0.2,
        ),
        StandingProjection(
            roster_id=2, team_name="T2", exp_wins=5.0, playoff_odds=0.1,
            draft_slot=2.0, later_draft_slot=2.0, lottery_odds_101=0.6,
        ),
    ]
    valuations = [
        RosterValuation(roster_id=i, team_name=f"T{i}", total_value=7000 - i * 500, power_rank=i)
        for i in range(1, 7)
    ]

    later_r, r1_r, basis = _finish_ranks_by_round(tied_sim, valuations)
    assert "toilet-bowl lottery" in basis
    assert r1_r is not None and len(set(r1_r.values())) == len(tied_sim)
    assert len(set(later_r.values())) == len(tied_sim)
    # Tied draft_slot=2.5 breaks deterministically via later_draft_slot (3.0 > 1.0 -> earlier rank = later pick).
    assert r1_r[3] < r1_r[4]
    # Tied draft_slot=4.0 and later_draft_slot=4.0 breaks deterministically via roster_id (6 > 5).
    assert r1_r[6] < r1_r[5]
    assert _finish_ranks_by_round(tied_sim, valuations) == (later_r, r1_r, basis)

    empty_later, empty_r1, empty_basis = _finish_ranks_by_round([], valuations)
    assert empty_later == {i: i for i in range(1, 7)}
    assert empty_r1 is None
    assert empty_basis == "power rank"


def test_live_losers_bracket_gates_on_mode_remaining_errors_and_skeleton():
    import requests
    from ff.cli import _live_losers_bracket
    from ff.contracts import DraftOrderRules
    from ff.core.config import Config

    lotto_cfg = Config(
        league_id="LG_TB",
        season=2026,
        draft_order=DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10]),
    )
    rev_cfg = Config(league_id="LG_TB", season=2026)

    valid_bracket = [
        {"m": 2, "r": 2, "p": 1, "t1": 3, "t2": 4, "w": 3, "l": 4},
    ]

    class _BracketClient:
        def __init__(self, payload=None, exc=None):
            self.payload = payload
            self.exc = exc
            self.calls = 0

        def losers_bracket(self, lid):
            self.calls += 1
            if self.exc is not None:
                raise self.exc
            return self.payload

    class _MinimalClient:
        pass

    c_rev = _BracketClient(valid_bracket)
    assert _live_losers_bracket(rev_cfg, c_rev, []) == (None, False)
    assert c_rev.calls == 0

    c_rem = _BracketClient(valid_bracket)
    assert _live_losers_bracket(lotto_cfg, c_rem, [[(1, 2)]]) == (None, False)
    assert c_rem.calls == 0

    assert _live_losers_bracket(lotto_cfg, _MinimalClient(), []) == (None, False)

    c_err = _BracketClient(exc=requests.exceptions.RequestException("down"))
    assert _live_losers_bracket(lotto_cfg, c_err, []) == (None, False)
    assert c_err.calls == 1

    c_skel = _BracketClient([{"m": 1, "r": 1, "t1": None, "t2": None, "w": None, "l": None}])
    assert _live_losers_bracket(lotto_cfg, c_skel, []) == (None, False)

    c_ok = _BracketClient(valid_bracket)
    rows, ok = _live_losers_bracket(lotto_cfg, c_ok, [])
    assert ok is True and rows == valid_bracket and c_ok.calls == 1


def test_standings_window_plan_picks_and_trade_toilet_bowl_cli(ff_home, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import requests
    from rich.console import Console
    from ff.contracts import Asset, DraftOrderRules, Format
    from ff.contracts.models import WeeklyContext, WeeklyPlayer
    from ff.values import ValueBook

    league = {
        "league_id": "LG_TB",
        "name": "Toilet Bowl League",
        "season": "2026",
        "total_rosters": 12,
        "roster_positions": ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"],
        "scoring_settings": {"rec": 1.0, "bonus_rec_te": 0.5},
        "settings": {
            "type": 2,
            "draft_rounds": 3,
            "playoff_teams": 6,
            "start_week": 1,
            "playoff_week_start": 3,
            "taxi_slots": 2,
            "reserve_slots": 1,
        },
    }
    users_raw = [
        {"user_id": f"u{i}", "display_name": f"user{i}", "metadata": {"team_name": f"Team {i}"}}
        for i in range(1, 13)
    ]

    rosters_raw = []
    players_meta = {
        "p_rud": {"full_name": "Mason Rudolph", "position": "QB", "team": "TEN", "age": 29, "years_exp": 7},
    }
    assets = [
        Asset(id="p_rud", name="Mason Rudolph", position="QB", team="TEN", age=29.0, value=350, secondary_value=350, redraft_value=950),
        Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=6400, secondary_value=6400),
        Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=5300, secondary_value=5300),
        Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=3900, secondary_value=3900),
        Asset(id="2027 2 early", name="2027 2nd (Early)", kind="pick", position="PICK", value=2500, secondary_value=2500),
        Asset(id="2027 2 mid", name="2027 2nd (Mid)", kind="pick", position="PICK", value=2000, secondary_value=2000),
        Asset(id="2027 2 late", name="2027 2nd (Late)", kind="pick", position="PICK", value=1500, secondary_value=1500),
        Asset(id="2027 3 early", name="2027 3rd (Early)", kind="pick", position="PICK", value=900, secondary_value=900),
        Asset(id="2027 3 mid", name="2027 3rd (Mid)", kind="pick", position="PICK", value=600, secondary_value=600),
        Asset(id="2027 3 late", name="2027 3rd (Late)", kind="pick", position="PICK", value=350, secondary_value=350),
        Asset(id="2027 3", name="2027 3rd", kind="pick", position="PICK", value=600, secondary_value=600),
        Asset(id="2028 1", name="2028 1st", kind="pick", position="PICK", value=4500, secondary_value=4500),
        Asset(id="2028 2", name="2028 2nd", kind="pick", position="PICK", value=1800, secondary_value=1800),
        Asset(id="2028 3", name="2028 3rd", kind="pick", position="PICK", value=550, secondary_value=550),
    ]
    for i in range(1, 13):
        qb_id = f"qb_{i}"
        wr_id = f"wr_{i}"
        players_meta[qb_id] = {"full_name": f"QB Player {i}", "position": "QB", "team": "BUF", "age": 25, "years_exp": 3}
        players_meta[wr_id] = {
            "full_name": f"WR Player {i}", "position": "WR", "team": "CIN",
            "age": 29 if i == 10 else 24, "years_exp": 6 if i == 10 else 2,
        }
        qb_val = 9000 - i * 400
        wr_val = 2200 if i == 10 else 6500 - i * 350
        wr_redraft = 3500 if i == 10 else wr_val
        assets.append(Asset(id=qb_id, name=f"QB Player {i}", position="QB", team="BUF", age=25.0, value=qb_val, secondary_value=qb_val, redraft_value=qb_val))
        assets.append(Asset(id=wr_id, name=f"WR Player {i}", position="WR", team="CIN", age=29.0 if i == 10 else 24.0, value=wr_val, secondary_value=wr_val, redraft_value=wr_redraft))
        wins = 2 if i <= 6 else 0
        pf = 300.0 - i * 10.0 if i <= 6 else 120.0 + (i - 7) * 15.0
        rosters_raw.append({
            "roster_id": i,
            "owner_id": f"u{i}",
            "players": [qb_id, wr_id, "p_rud"] if i == 1 else [qb_id, wr_id],
            "starters": [qb_id, wr_id],
            "settings": {
                "wins": wins,
                "losses": 2 - wins,
                "ties": 0,
                "fpts": int(pf),
                "fpts_decimal": 0,
                "ppts": int(pf),
            },
        })

    sec_map = {a.id: a.secondary_value for a in assets if a.secondary_value is not None}
    book = ValueBook(
        assets,
        fmt=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0, tep=0.5),
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_map=sec_map,
    )

    matchup_rows = {
        1: [
            {"roster_id": i, "matchup_id": (i - 1) % 6 + 1, "points": 150.0 - i * 5.0 if i <= 6 else 60.0 + (i - 7) * 8.0}
            for i in range(1, 13)
        ],
        2: [
            {"roster_id": i, "matchup_id": (i - 1) % 6 + 1, "points": 155.0 - i * 5.0 if i <= 6 else 65.0 + (i - 7) * 8.0}
            for i in range(1, 13)
        ],
    }

    # Completed 6-team bracket where Team 10 finishes 1st in toilet bowl (highest 1.01 odds).
    completed_bracket = [
        {"m": 1, "r": 1, "t1": 9, "t2": 10, "w": 10, "l": 9},
        {"m": 2, "r": 1, "t1": 8, "t2": 11, "w": 11, "l": 8},
        {"m": 3, "r": 2, "t1": 12, "t2": 10, "t2_from": {"w": 1}, "w": 10, "l": 12},
        {"m": 4, "r": 2, "t1": 7, "t2": 11, "t2_from": {"w": 2}, "w": 11, "l": 7},
        {"m": 5, "p": 5, "r": 2, "t1": 9, "t2": 8, "t1_from": {"l": 1}, "t2_from": {"l": 2}, "w": 9, "l": 8},
        {"m": 6, "p": 1, "r": 3, "t1": 10, "t2": 11, "t1_from": {"w": 3}, "t2_from": {"w": 4}, "w": 10, "l": 11},
        {"m": 7, "p": 3, "r": 3, "t1": 12, "t2": 7, "t1_from": {"l": 3}, "t2_from": {"l": 4}, "w": 12, "l": 7},
    ]
    bracket_state = {"mode": "live"}

    class _ToiletBowlSleeper:
        def state(self, sport="nfl", *, fresh=False):
            return {"season": "2026", "previous_season": "2025", "season_type": "regular", "week": 15, "display_week": 15}

        def league(self, lid, *, fresh=False):
            return league

        def rosters(self, lid, *, fresh=False):
            return rosters_raw

        def league_users(self, lid):
            return users_raw

        def players(self, sport="nfl", *, fresh=False):
            return players_meta

        def trending(self, sport="nfl", kind="add", lookback_hours=24, limit=25):
            return []

        def traded_picks(self, lid):
            return []

        def matchups(self, lid, week, *, ttl=0):
            return matchup_rows.get(week, [])

        def drafts(self, lid):
            return [{"draft_id": "DR_TB", "status": "complete", "type": "linear", "season": "2026", "settings": {"teams": 12, "rounds": 3}}]

        def losers_bracket(self, lid):
            if bracket_state["mode"] == "error":
                raise requests.exceptions.RequestException("bracket timeout")
            if bracket_state["mode"] == "skeleton":
                return [{"m": 1, "r": 1, "t1": None, "t2": None, "w": None, "l": None}]
            return completed_bracket

    class _Values:
        def fetch(self, fmt, include_secondary=True, **kwargs):
            return book

    class _Projections:
        def week(self, season, week, positions=None, *, fresh=False):
            return {"qb_10": {"pass_yd": 250, "pass_td": 2}, "wr_10": {"rec": 6, "rec_yd": 80}}

    def _fake_weekly(sc, league_id, roster, season, week, league_data, meta, candidate_meta=None):
        now = datetime(2026, 12, 12, tzinfo=timezone.utc)
        ctx = WeeklyContext(as_of=now, players={
            p: WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(days=1), source="fixture")
            for p in set(roster.player_ids) | set(candidate_meta or {})
        })
        return ctx, {**meta, **(candidate_meta or {})}

    save_config(
        Config(
            league_id="LG_TB",
            season=2026,
            name="Toilet Bowl League",
            format=detect_format(league),
            username="user10",
            user_id="u10",
            draft_order=DraftOrderRules(
                round1_mode="toilet_bowl_lottery",
                lottery_weights=[20, 17, 14, 11, 8, 5],
                toilet_bowl_advances="winner",
            ),
        )
    )
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("FF_QA", "summary")
    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: _ToiletBowlSleeper())
    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: _Values())
    monkeypatch.setattr("ff.cli.ProjectionsClient", lambda *a, **k: _Projections())
    monkeypatch.setattr("ff.cli.load_weekly", _fake_weekly)

    res_st = runner.invoke(app, ["standings"])
    assert res_st.exit_code == 0, res_st.output
    assert all(col in res_st.stdout for col in ("r1 slot", "1.01 %", "r2-4 slot"))
    assert "20/17/14/11/8/5" in res_st.stdout
    assert "losers_bracket" in res_st.stdout
    assert "QA:" in res_st.stdout

    # Fallback footer when live bracket is unreachable or skeleton
    bracket_state["mode"] = "error"
    res_st_err = runner.invoke(app, ["standings"])
    assert res_st_err.exit_code == 0, res_st_err.output
    assert "ppg" in res_st_err.stdout.lower()

    bracket_state["mode"] = "live"
    res_pk = runner.invoke(app, ["picks"])
    assert res_pk.exit_code == 0, res_pk.output
    assert "R1 toilet-bowl lottery, R2-4 reverse standings" in res_pk.stdout

    res_pk_team = runner.invoke(app, ["picks", "Team 10"])
    assert res_pk_team.exit_code == 0, res_pk_team.output
    assert "early" in res_pk_team.stdout and "mid" in res_pk_team.stdout

    res_pw = runner.invoke(app, ["power"])
    assert res_pw.exit_code == 0, res_pw.output
    assert "QA:" in res_pw.stdout

    res_wn = runner.invoke(app, ["window"])
    assert res_wn.exit_code == 0, res_wn.output
    assert "Toilet Bowl" in res_wn.stdout
    assert "WIN_TOILET_BOWL" in res_wn.stdout

    res_pl = runner.invoke(app, ["plan"])
    assert res_pl.exit_code == 0, res_pl.output
    assert "toilet_bowl" in res_pl.stdout and "R1 slot" in res_pl.stdout and "R2-4 slot" in res_pl.stdout
    assert "Mason Rudolph" in res_pl.stdout
    assert "on None rosters" not in res_pl.stdout

    res_tr = runner.invoke(app, ["trade", "--give", "2027 late 3rd", "--get", "Mason Rudolph"])
    assert res_tr.exit_code == 0, res_tr.output
    assert "Toilet Bowl" in res_tr.stdout and "TAILWIND" in res_tr.stdout

    res_qa = runner.invoke(app, ["qa", "--verbose"])
    assert res_qa.exit_code == 0, res_qa.output
    assert "standings" in res_qa.stdout
    assert "ALL INVARIANTS PASSED" in res_qa.stdout


def test_ff_waivers_weekly_fetches_news_once_and_excludes_blocked_candidate(fake_clients, league, monkeypatch):
    from rich.console import Console
    import ff.cli as cli
    from ff.contracts import NewsImpact, NewsReview, PlayerNewsBrief

    monkeypatch.setattr(cli, "console", Console(width=200))
    _write_config(league)
    projections = cli.ProjectionsClient()
    projections.snapshot = lambda *a, **k: (
        {
            **projections.week("2026", 1),
            "jordan_id": {"rec": 25},
            "boost_id": {"rec": 15},
        },
        {
            "jordan_id": {"full_name": "Jawhar Jordan", "position": "RB", "team": "HOU", "injury_status": None},
            "boost_id": {"full_name": "Boost Receiver", "position": "WR", "team": "SEA", "injury_status": None},
        },
    )
    monkeypatch.setattr(cli, "ProjectionsClient", lambda: projections)

    calls = []

    def fake_review(player_ids, players_meta, decision, **kwargs):
        from datetime import datetime, timezone
        calls.append((list(player_ids), decision))
        return NewsReview(
            as_of=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
            decision=decision,
            warnings=["Negative news for Jawhar Jordan: ruled out."],
            briefs=[
                PlayerNewsBrief(
                    player_id="jordan_id",
                    player_name="Jawhar Jordan",
                    impact=NewsImpact(
                        sentiment="negative",
                        block_weekly=True,
                        multiplier=0.0,
                        reason="Ruled out (IR)",
                        headline="Jawhar Jordan placed on injured reserve",
                        published_date="2026-09-10",
                        source="rules",
                    ),
                ),
                PlayerNewsBrief(
                    player_id="boost_id",
                    player_name="Boost Receiver",
                    impact=NewsImpact(
                        sentiment="positive",
                        block_weekly=False,
                        multiplier=1.1,
                        reason="Starter role upgrade",
                        headline="Boost Receiver named starting WR",
                        published_date="2026-09-10",
                        source="rules",
                    ),
                ),
            ],
        )

    monkeypatch.setattr(cli, "review_players", fake_review)
    res = runner.invoke(app, ["waivers", "--weekly", "--limit", "5"])
    assert res.exit_code == 0, res.output
    assert len(calls) == 1
    assert "jordan_id" in calls[0][0]
    assert "Excluded by severe negative news: Jawhar Jordan" in res.output
    assert "news-adj" in res.output
    assert "16.50" in res.output
    assert "Boost Receiver" in res.output
    # Jawhar Jordan should NOT appear as a row in the targets table (only in warning/news review).
    targets_section = res.output.split("Gains assume acquisition")[0]
    assert "Jawhar Jordan" not in targets_section


def test_ff_lineup_uses_adjusted_delta_and_fetches_news_once(fake_clients, league, monkeypatch):
    from rich.console import Console
    import ff.cli as cli
    from ff.contracts import NewsImpact, NewsReview, PlayerNewsBrief

    monkeypatch.setattr(cli, "console", Console(width=200))
    _write_config(league)

    calls = []

    def fake_review(player_ids, players_meta, decision, **kwargs):
        from datetime import datetime, timezone
        calls.append((list(player_ids), decision))
        return NewsReview(
            as_of=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
            decision=decision,
            briefs=[
                PlayerNewsBrief(
                    player_id="9221",
                    player_name="Jahmyr Gibbs",
                    impact=NewsImpact(
                        sentiment="negative",
                        block_weekly=True,
                        multiplier=0.0,
                        reason="Ruled out pregame",
                        headline="Jahmyr Gibbs out",
                        published_date="2026-09-10",
                        source="rules",
                    ),
                ),
                PlayerNewsBrief(
                    player_id="7564",
                    player_name="Ja'Marr Chase",
                    impact=NewsImpact(
                        sentiment="positive",
                        block_weekly=False,
                        multiplier=1.1,
                        reason="Target bump",
                        headline="Ja'Marr Chase full go",
                        published_date="2026-09-10",
                        source="rules",
                    ),
                ),
            ],
        )

    monkeypatch.setattr(cli, "review_players", fake_review)
    res = runner.invoke(app, ["lineup"])
    assert res.exit_code == 0, res.output
    assert len(calls) == 1
    assert "9221" in calls[0][0]
    assert "news-adj" in res.output
    assert "BLOCKED" in res.output
    assert "raw" in res.output


def test_cross_directory_xdg_config_and_prospect_store(
    tmp_path, monkeypatch, fake_clients
):
    from ff.prospects import ProspectStore

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    xdg_dir = tmp_path / "xdg"
    dir_a.mkdir()
    dir_b.mkdir()

    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))

    # Run setup in dir A and save a prospect target in dir A
    monkeypatch.chdir(dir_a)
    setup_res = runner.invoke(app, ["setup", "alice"])
    assert setup_res.exit_code == 0, setup_res.output
    assert str(xdg_dir / "ff" / "config.json") in setup_res.output
    assert "XDG_CONFIG_HOME" in setup_res.output

    store_a = ProspectStore(2027)
    store_a.upsert_target("Jeremiah Smith", priority="must", note="WR1")

    # Switch to dir B: ff plan and ProspectStore both read the same XDG state
    monkeypatch.chdir(dir_b)
    plan_res = runner.invoke(app, ["plan"])
    assert plan_res.exit_code == 0, plan_res.output
    assert "Dynasty Warriors" in plan_res.output

    store_b = ProspectStore(2027)
    assert store_b.root == xdg_dir / "ff" / "prospects" / "2027"
    targets = store_b.load_targets()
    assert len(targets) == 1
    assert targets[0].name == "Jeremiah Smith"


def test_cli_legacy_fallback_loads_config_and_warns_stderr(
    tmp_path, monkeypatch, fake_clients, league
):
    work_dir = tmp_path / "legacy_workspace"
    xdg_dir = tmp_path / "xdg"
    legacy_cfg = work_dir / ".ff" / "config.json"
    save_config(
        Config(
            league_id="LG1",
            season=2026,
            name="Legacy Dynasty",
            format=detect_format(league),
            username="alice",
            user_id="userA",
        ),
        path=legacy_cfg,
    )

    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    try:
        separate_runner = CliRunner(mix_stderr=False)
    except TypeError:
        separate_runner = CliRunner()

    res = separate_runner.invoke(app, ["roster"])
    assert res.exit_code == 0, res.output
    assert "Dynasty Warriors" in res.stdout
    assert str(work_dir / ".ff") in res.stderr
    assert str(xdg_dir / "ff") in res.stderr
    assert "FF_HOME" in res.stderr
    assert legacy_cfg.exists()


@pytest.mark.parametrize(
    "args",
    [
        ["roster"],
        ["config", "set-llm", "claude"],
        ["config", "set-decisions", "off"],
        ["config", "set-window", "rebuild"],
        ["config", "set-draft-order", "reverse-standings"],
    ],
)
def test_missing_config_errors_show_checked_path_source_and_ff_home(
    tmp_path, monkeypatch, args
):
    from rich.console import Console
    import ff.cli as cli

    monkeypatch.setattr(cli, "console", Console(width=200))
    xdg_dir = tmp_path / "xdg"
    work_dir = tmp_path / "empty_dir"
    work_dir.mkdir()
    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    res = runner.invoke(app, args)
    assert res.exit_code != 0
    assert str(xdg_dir / "ff" / "config.json") in res.output
    assert "XDG_CONFIG_HOME" in res.output
    assert "FF_HOME" in res.output
    assert "ff setup" in res.output


def test_config_show_unconfigured_human_and_json(tmp_path, monkeypatch):
    import json
    from rich.console import Console
    import ff.cli as cli

    monkeypatch.setattr(cli, "console", Console(width=200))
    xdg_dir = tmp_path / "xdg"
    work_dir = tmp_path / "empty_dir"
    work_dir.mkdir()
    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    human = runner.invoke(app, ["config", "show"])
    assert human.exit_code == 0, human.output
    assert str(xdg_dir / "ff") in human.output
    assert "XDG_CONFIG_HOME" in human.output
    assert str(xdg_dir / "ff" / "config.json") in human.output
    assert str(xdg_dir / "ff" / "cache") in human.output
    assert str(xdg_dir / "ff" / "prospects") in human.output
    assert "Not configured" in human.output
    assert "ff setup" in human.output
    # Read-only inspection should not create cache/ on disk.
    assert not (xdg_dir / "ff" / "cache").exists()

    js_res = runner.invoke(app, ["config", "show", "--json"])
    assert js_res.exit_code == 0, js_res.output
    data = json.loads(js_res.stdout)
    assert data["configured"] is False
    assert data["home"] == str(xdg_dir / "ff")
    assert data["source"] == "XDG_CONFIG_HOME"
    assert data["config_path"] == str(xdg_dir / "ff" / "config.json")
    assert data["cache_path"] == str(xdg_dir / "ff" / "cache")
    assert data["prospects_path"] == str(xdg_dir / "ff" / "prospects")
    assert data["config"] is None


def test_config_show_configured_human_and_json(tmp_path, monkeypatch, league):
    import json
    from rich.console import Console
    import ff.cli as cli

    monkeypatch.setattr(cli, "console", Console(width=200))
    ff_dir = tmp_path / "custom_ff"
    monkeypatch.setenv("FF_HOME", str(ff_dir))
    save_config(
        Config(
            league_id="LG1",
            season=2026,
            name="Test Dynasty",
            league_name="Test Dynasty",
            format=detect_format(league),
            username="alice",
            user_name="alice",
            user_id="userA",
            llm_backend="claude",
            ollama_model="llama3.2",
            window_mode="contend",
            decisions_mode="off",
        )
    )

    human = runner.invoke(app, ["config", "show"])
    assert human.exit_code == 0, human.output
    assert str(ff_dir) in human.output
    assert "FF_HOME" in human.output
    assert "Test Dynasty" in human.output
    assert "LG1" in human.output
    assert "alice" in human.output
    assert "claude" in human.output
    assert "contend" in human.output
    assert "off" in human.output
    assert "reverse_standings" in human.output

    js_res = runner.invoke(app, ["config", "show", "--json"])
    assert js_res.exit_code == 0, js_res.output
    data = json.loads(js_res.stdout)
    assert data["configured"] is True
    assert data["home"] == str(ff_dir)
    assert data["source"] == "FF_HOME"
    assert data["config"]["league_id"] == "LG1"
    assert data["config"]["llm_backend"] == "claude"
    assert data["config"]["window_mode"] == "contend"
    assert data["config"]["decisions_mode"] == "off"
    assert data["config"]["draft_order"]["round1_mode"] == "reverse_standings"



