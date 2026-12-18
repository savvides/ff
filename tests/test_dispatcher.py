from unittest.mock import MagicMock, patch
import pytest

def test_tool_schemas_registered() -> None:
    from ff.services.llm.tools import TOOL_SCHEMAS
    tool_names = [t["name"] for t in TOOL_SCHEMAS]
    expected_tools = [
        "setup_league",
        "evaluate_trade",
        "get_lineup",
        "get_waivers",
        "get_roster",
        "get_power_rankings",
        "get_picks",
        "get_roster_cleanup",
        "get_movers",
        "get_draft_fit",
        "get_dynasty_values",
    ]
    for tool in expected_tools:
        assert tool in tool_names, f"Tool {tool} not found in TOOL_SCHEMAS"

def test_dispatch_evaluate_trade() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_eval = MagicMock()
    mock_eval.model_dump.return_value = {"give_total": 5000, "get_total": 5500}
    with patch("ff.analysis.trade.evaluate_trade", return_value=mock_eval):
        res = dispatch_tool("evaluate_trade", {"give": ["Gibbs"], "get": ["Bijan"]}, ctx={})
        assert res == {"give_total": 5000, "get_total": 5500}

def _named_roster(name: str = "Team A"):
    r = MagicMock()
    r.team_name = name
    r.owner_id = "u1"
    r.roster_id = 1
    r.player_ids = []
    return r


def test_dispatch_get_lineup() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_lineup = MagicMock()
    mock_lineup.model_dump.return_value = {"slots": [], "bench": []}
    mock_roster = _named_roster("Team A")
    with patch("ff.analysis.lineup.optimal_lineup", return_value=mock_lineup):
        res = dispatch_tool("get_lineup", {"team": "Team A", "week": 1}, ctx={"rosters": [mock_roster]})
        assert res["slots"] == []
        assert res["bench"] == []
        assert "news_review" in res

def test_dispatch_get_waivers() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_target = MagicMock()
    mock_target.asset.is_pick = False
    mock_target.asset.id = "p1"
    mock_target.model_dump.return_value = {"asset": {"name": "Player A"}, "add_count": 10}
    with patch("ff.analysis.waivers.waiver_targets", return_value=[mock_target]) as calculate:
        res = dispatch_tool("get_waivers", {"position": "RB", "limit": 5}, ctx={})
        assert res["targets"] == [{"asset": {"name": "Player A"}, "add_count": 10}]
        assert "news_review" in res
    assert calculate.call_args.kwargs["position"] == "RB"
    assert calculate.call_args.kwargs["limit"] == 5


def test_waivers_filter_before_limit_and_use_league_format():
    from ff.contracts import Asset, Format
    from ff.core.config import Config
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook

    book = ValueBook([
        Asset(id="wr", name="Receiver", position="WR", value=5000),
        Asset(id="rb", name="Runner", position="RB", value=1000),
    ])
    ctx = {"value_book": book, "trending": [{"player_id": p, "count": 1} for p in ("wr", "rb")],
           "config": Config(league_id="x", season=2026, format=Format(superflex=False))}
    result = dispatch_tool("get_waivers", {"position": "RB", "limit": 1}, ctx)
    assert [t["asset"]["id"] for t in result["targets"]] == ["rb"]
    with patch("ff.analysis.waivers.waiver_targets", return_value=[]) as calculate:
        dispatch_tool("get_waivers", {}, ctx)
    assert calculate.call_args.kwargs["is_superflex"] is False


def test_cleanup_dispatch_uses_league_format_and_drop_limit():
    from ff.contracts import Format, Roster
    from ff.core.config import Config
    from ff.services.llm.dispatcher import dispatch_tool

    cfg = Config(league_id="x", season=2026, user_id="me", format=Format(superflex=False))
    with patch("ff.analysis.cleanup.audit_roster") as calculate:
        dispatch_tool("get_roster_cleanup", {"limit": 3}, {
            "config": cfg, "rosters": [Roster(roster_id=1, owner_id="me")],
        })
    assert calculate.call_args.kwargs["is_superflex"] is False
    assert calculate.call_args.kwargs["drop_limit"] == 3

def test_dispatch_get_roster() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_val = MagicMock()
    mock_val.model_dump.return_value = {"total_value": 50000}
    mock_roster = _named_roster("Team A")
    with patch("ff.analysis.roster.value_roster", return_value=mock_val):
        res = dispatch_tool("get_roster", {"team": "Team A"}, ctx={"rosters": [mock_roster]})
        assert res == {"total_value": 50000}

def test_dispatch_get_power_rankings() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_val = MagicMock()
    mock_val.model_dump.return_value = {"power_rank": 1, "total_value": 60000}
    with patch("ff.analysis.roster.value_all_rosters", return_value=[mock_val]):
        res = dispatch_tool("get_power_rankings", {}, ctx={"rosters": [MagicMock()]})
        assert res == [{"power_rank": 1, "total_value": 60000}]

def test_dispatch_get_picks() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_tp = MagicMock()
    mock_tp.model_dump.return_value = {"roster_id": 1, "total_value": 15000}
    with patch("ff.analysis.picks.pick_ledger", return_value=[mock_tp]):
        res = dispatch_tool("get_picks", {}, ctx={})
        assert res == [{"roster_id": 1, "total_value": 15000}]

def test_dispatch_get_roster_cleanup() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_audit = MagicMock()
    mock_audit.model_dump.return_value = {"drop_candidates": []}
    roster = _named_roster("Mine")
    cfg = MagicMock(user_id="u1", user_name="")
    with patch("ff.analysis.cleanup.audit_roster", return_value=mock_audit):
        res = dispatch_tool("get_roster_cleanup", {}, ctx={"rosters": [roster], "config": cfg})
        assert res["drop_candidates"] == []
        assert "news_review" in res

def test_dispatch_get_movers() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_asset = MagicMock()
    mock_asset.model_dump.return_value = {"name": "Player X"}
    with patch("ff.analysis.movers.top_movers", return_value=[(mock_asset, 25.0)]):
        res = dispatch_tool("get_movers", {"buy": True}, ctx={})
        assert res == [{"asset": {"name": "Player X"}, "gap_pct": 25.0}]

def test_dispatch_get_draft_fit() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_team_ctx = MagicMock()
    mock_team_ctx.model_dump.return_value = {"status": "contend"}
    mock_fit = MagicMock()
    mock_fit.model_dump.return_value = {"fit_score": 9000}
    with patch("ff.analysis.fit.rank_fits", return_value=(mock_team_ctx, [mock_fit])):
        res = dispatch_tool("get_draft_fit", {}, ctx={"rosters": [MagicMock()]})
        assert res == {
            "context": {"status": "contend"},
            "fits": [{"fit_score": 9000}]
        }

def test_dispatch_get_dynasty_values() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_book = MagicMock()
    mock_asset = MagicMock()
    mock_asset.model_dump.return_value = {"name": "Bijan Robinson", "value": 9000}
    mock_book.top.return_value = [mock_asset]
    res = dispatch_tool("get_dynasty_values", {"position": "RB", "limit": 1}, ctx={"value_book": mock_book})
    assert res == [{"name": "Bijan Robinson", "value": 9000}]
    mock_book.top.assert_called_once_with(position="RB", limit=1)

def test_dispatch_unknown_tool() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    with pytest.raises(ValueError, match="Unknown tool"):
        dispatch_tool("nonexistent_tool", {}, ctx={})


def test_dispatch_unknown_team_does_not_fallback() -> None:
    from ff.contracts import Roster
    from ff.services.llm.dispatcher import dispatch_tool
    a = Roster(roster_id=1, team_name="Gridiron Kings", owner_id="u1")
    b = Roster(roster_id=2, team_name="Dynasty Warriors", owner_id="u2")
    cfg = MagicMock(user_id="u1", user_name="")
    with pytest.raises(ValueError, match="could not find that team"):
        dispatch_tool("get_roster", {"team": "zzzz-not-a-team"}, ctx={"rosters": [a, b], "config": cfg})


def test_dispatch_get_draft_fit_excludes_rostered_players() -> None:
    from ff.contracts import Asset, Roster
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook

    taken = Asset(id="7564", name="Ja'Marr Chase", position="WR", value=9000)
    free = Asset(id="9221", name="Jahmyr Gibbs", position="RB", value=8000)
    book = ValueBook([taken, free])
    r = Roster(roster_id=1, team_name="Mine", owner_id="u1", player_ids=["7564"])
    cfg = MagicMock(user_id="u1", user_name="")
    captured = {}

    def fake_rank(candidates, my_val, all_vals, roster_positions, status, limit):
        captured["ids"] = [c.id for c in candidates]
        ctx = MagicMock()
        ctx.model_dump.return_value = {"status": "contend"}
        fit = MagicMock()
        fit.model_dump.return_value = {"fit_score": 1}
        return ctx, [fit]

    with patch("ff.analysis.fit.rank_fits", side_effect=fake_rank):
        dispatch_tool("get_draft_fit", {}, ctx={
            "rosters": [r],
            "value_book": book,
            "config": cfg,
        })
    assert "7564" not in captured["ids"]
    assert "9221" in captured["ids"]


def test_dispatch_evaluate_trade_coerces_string_inputs() -> None:
    from ff.services.llm.dispatcher import dispatch_tool
    mock_eval = MagicMock()
    mock_eval.model_dump.return_value = {"give_total": 5000, "get_total": 5500}
    with patch("ff.analysis.trade.evaluate_trade", return_value=mock_eval) as mock_trade:
        res = dispatch_tool("evaluate_trade", {"give": "Gibbs, 2026 2nd", "get": "Bijan"}, ctx={})
        assert res == {"give_total": 5000, "get_total": 5500}
        mock_trade.assert_called_once()
        _, kwargs = mock_trade.call_args
        assert kwargs["give_inputs"] == ["Gibbs", "2026 2nd"]
        assert kwargs["get_inputs"] == ["Bijan"]


def test_dispatcher_find_roster_owner_id_priority() -> None:
    from ff.contracts import Roster
    from ff.services.llm.dispatcher import _find_roster
    # Dan's owner id is "u1". Another team's name is "Dan's Rivals" owned by "u2".
    user_team = Roster(roster_id=1, team_name="Champion Squad", owner_id="u1")
    other_team = Roster(roster_id=2, team_name="Dan's Rivals", owner_id="u2")
    cfg = MagicMock(user_id="u1", user_name="dan")
    matched = _find_roster([other_team, user_team], None, {"config": cfg})
    assert matched.roster_id == 1


def test_roster_id_takes_priority_over_numeric_team_name():
    from ff.contracts import Roster
    from ff.services.llm.dispatcher import _find_roster
    wrong = Roster(roster_id=2, team_name="1")
    intended = Roster(roster_id=1, team_name="My Team")
    assert _find_roster([wrong, intended], "1", {}) is intended


def test_lineup_cannot_label_current_week_facts_as_another_week():
    from ff.services.llm.dispatcher import dispatch_tool
    import pytest
    from ff.contracts import Roster
    with pytest.raises(ValueError, match="current week"):
        dispatch_tool("get_lineup", {"team": "1", "week": 8}, {
            "rosters": [Roster(roster_id=1)], "weekly": object(), "week": 3})


def test_tool_schemas_includes_get_team_window() -> None:
    from ff.services.llm.tools import ALLOWED_TOOLS, TOOL_SCHEMAS
    assert "get_team_window" in ALLOWED_TOOLS
    assert any(t["name"] == "get_team_window" for t in TOOL_SCHEMAS)


def test_dispatch_get_team_window_and_trade_filters() -> None:
    from ff.contracts import Asset, Format, Roster
    from ff.core.config import Config
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook

    cfg = Config(league_id="LG1", season=2026, format=Format(), user_id="u1", window_mode="rebuild")
    r1 = Roster(roster_id=1, owner_id="u1", team_name="Mine", player_ids=["p1"], wins=4, losses=6, max_pf=1100.0)
    r2 = Roster(roster_id=2, owner_id="u2", team_name="Rival", player_ids=["p2"], wins=8, losses=2, max_pf=1500.0)
    a1 = Asset(id="p1", name="Vet RB", position="RB", age=27.0, value=3000, redraft_value=3500)
    a2 = Asset(id="p2", name="Young WR", position="WR", age=22.0, value=6000, redraft_value=5000)
    book = ValueBook([a1, a2])
    ctx = {
        "config": cfg,
        "rosters": [r1, r2],
        "value_book": book,
        "players_meta": {},
        "roster_positions": ["QB", "RB", "WR", "FLEX"],
        "state": {"season_type": "regular", "week": 8},
    }
    win = dispatch_tool("get_team_window", {}, ctx=ctx)
    assert win["effective_target"] == "rebuild"
    assert win["target_source"] == "config"

    rival_win = dispatch_tool("get_team_window", {"team": "Rival"}, ctx=ctx)
    assert rival_win["team_name"] == "Rival"
    assert rival_win["target_source"] == "auto"

    override_win = dispatch_tool("get_team_window", {"mode": "contend"}, ctx=ctx)
    assert override_win["effective_target"] == "contend"
    assert override_win["target_source"] == "override"

    with pytest.raises(ValueError, match="mode"):
        dispatch_tool("get_team_window", {"mode": "invalid"}, ctx=ctx)

    trade_res = dispatch_tool("evaluate_trade", {"give": ["Vet RB"], "get": ["Young WR"]}, ctx=ctx)
    assert "strategy_filters" in trade_res
    assert [f["name"] for f in trade_res["strategy_filters"]] == ["Duration", "RB Option Risk", "Seasonal Liquidity"]


def test_dispatch_get_draft_fit_honors_config_window_mode() -> None:
    from ff.contracts import Asset, Format, Roster
    from ff.core.config import Config
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook

    cfg = Config(league_id="LG1", season=2026, format=Format(), user_id="u1", window_mode="rebuild")
    # r1 has higher value so auto status would be "contend", r2 has lower value so auto would be "rebuild"
    r1 = Roster(roster_id=1, owner_id="u1", team_name="Mine", player_ids=["p1"])
    r2 = Roster(roster_id=2, owner_id="u2", team_name="Rival", player_ids=["p2"])
    r3 = Roster(roster_id=3, owner_id="u3", team_name="Mid", player_ids=["p3"])
    book = ValueBook([
        Asset(id="p1", name="Star A", position="WR", value=9000),
        Asset(id="p2", name="Bench B", position="WR", value=2000),
        Asset(id="p3", name="Mid C", position="WR", value=5000),
        Asset(id="p4", name="Rookie D", position="WR", value=4000),
    ])
    captured = []

    def fake_rank(candidates, my_val, all_vals, roster_positions, status, limit):
        captured.append(status)
        team_ctx = MagicMock()
        team_ctx.model_dump.return_value = {"status": status}
        return team_ctx, []

    ctx = {"config": cfg, "rosters": [r1, r2, r3], "value_book": book, "players_meta": {}, "roster_positions": []}
    with patch("ff.analysis.fit.rank_fits", side_effect=fake_rank):
        dispatch_tool("get_draft_fit", {}, ctx=ctx)
        dispatch_tool("get_draft_fit", {"team": "Rival"}, ctx=ctx)
    assert captured == ["rebuild", "rebuild"]

    # When cfg.window_mode="contend", Mine becomes "contend" while Rival remains auto-detected ("rebuild")
    cfg.window_mode = "contend"
    captured.clear()
    with patch("ff.analysis.fit.rank_fits", side_effect=fake_rank):
        dispatch_tool("get_draft_fit", {}, ctx=ctx)
        dispatch_tool("get_draft_fit", {"team": "Rival"}, ctx=ctx)
    assert captured == ["contend", "rebuild"]

    # Explicit mode="auto" clears saved cfg.window_mode and uses live window diagnosis; mode="rebuild" overrides
    cfg.window_mode = "rebuild"
    captured.clear()
    with patch("ff.analysis.fit.rank_fits", side_effect=fake_rank):
        dispatch_tool("get_draft_fit", {"mode": "auto"}, ctx=ctx)
        dispatch_tool("get_draft_fit", {"team": "Mid", "mode": "contend"}, ctx=ctx)
    assert captured == ["contend", "contend"]


def test_dispatch_window_and_draft_fit_without_user_id_uses_fallback_and_never_leaks_to_rival() -> None:
    from ff.contracts import Asset, Format, Roster
    from ff.core.config import Config
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook

    # Rank 1 = Rival ("contend" auto), Rank 2 = Mine ("balanced" / middle_trap auto), Rank 3 = Other ("rebuild" auto)
    r_rival = Roster(roster_id=2, owner_id="u2", team_name="Rival", player_ids=["p2"], wins=8, losses=2, max_pf=1500.0)
    r_mine = Roster(roster_id=1, owner_id="u1", team_name="Mine", player_ids=["p1"], wins=5, losses=5, max_pf=1200.0)
    r_other = Roster(roster_id=3, owner_id="u3", team_name="Other", player_ids=["p3"], wins=2, losses=8, max_pf=900.0)
    book = ValueBook([
        Asset(id="p2", name="Star WR", position="WR", age=24.0, value=9000, redraft_value=8500),
        Asset(id="p1", name="Mid RB", position="RB", age=25.0, value=5000, redraft_value=5000),
        Asset(id="p3", name="Bench TE", position="TE", age=23.0, value=2000, redraft_value=2000),
        Asset(id="p4", name="Rookie WR", position="WR", age=21.0, value=4000, redraft_value=3000),
    ])

    captured: list[str] = []

    def fake_rank(candidates, my_val, all_vals, roster_positions, status, limit):
        captured.append(status)
        team_ctx = MagicMock()
        team_ctx.model_dump.return_value = {"status": status}
        return team_ctx, []

    for cfg in (
        Config(league_id="LG1", season=2026, format=Format(), user_id=None, user_name="Mine", window_mode="rebuild"),
        Config(league_id="LG1", season=2026, format=Format(), user_id=None, username="mine", window_mode="rebuild"),
    ):
        ctx = {
            "config": cfg,
            "rosters": [r_rival, r_mine, r_other],
            "value_book": book,
            "players_meta": {},
            "roster_positions": ["QB", "RB", "WR", "FLEX"],
            "state": {"season_type": "regular", "week": 8},
        }

        my_win = dispatch_tool("get_team_window", {}, ctx=ctx)
        assert my_win["team_name"] == "Mine"
        assert my_win["effective_target"] == "rebuild"
        assert my_win["target_source"] == "config"

        my_named_win = dispatch_tool("get_team_window", {"team": "Mine"}, ctx=ctx)
        assert my_named_win["effective_target"] == "rebuild"
        assert my_named_win["target_source"] == "config"

        rival_win = dispatch_tool("get_team_window", {"team": "Rival"}, ctx=ctx)
        assert rival_win["team_name"] == "Rival"
        assert rival_win["effective_target"] == "contend"
        assert rival_win["target_source"] == "auto"

        captured.clear()
        with patch("ff.analysis.fit.rank_fits", side_effect=fake_rank):
            dispatch_tool("get_draft_fit", {}, ctx=ctx)
            dispatch_tool("get_draft_fit", {"team": "Mine"}, ctx=ctx)
            dispatch_tool("get_draft_fit", {"team": "Rival"}, ctx=ctx)
        assert captured == ["rebuild", "rebuild", "contend"]

    # Also verify no identity in config never leaks cfg.window_mode onto a rival
    anon_cfg = Config(league_id="LG1", season=2026, format=Format(), user_id=None, username=None, user_name=None, window_mode="rebuild")
    anon_ctx = {
        "config": anon_cfg,
        "rosters": [r_rival, r_mine, r_other],
        "value_book": book,
        "players_meta": {},
        "roster_positions": ["QB", "RB", "WR", "FLEX"],
        "state": {"season_type": "regular", "week": 8},
    }
    captured.clear()
    with patch("ff.analysis.fit.rank_fits", side_effect=fake_rank):
        dispatch_tool("get_draft_fit", {"team": "Rival"}, ctx=anon_ctx)
    assert captured == ["contend"]


def test_dispatch_standings_and_trade_plan() -> None:
    from ff.contracts import Asset, Roster, StandingProjection
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook

    vet = Asset(id="vet", name="Vet", position="RB", age=29, value=3000, redraft_value=4500)
    kid = Asset(id="kid", name="Kid", position="WR", age=22, value=4000, redraft_value=2000)
    ctx = {
        "rosters": [Roster(roster_id=1, owner_id="me", team_name="Mine", player_ids=["vet"]),
                    Roster(roster_id=2, owner_id="x", team_name="Other", player_ids=["kid"])],
        "value_book": ValueBook([vet, kid]),
        "players_meta": {},
        "season_sim": [StandingProjection(roster_id=1, team_name="Mine", exp_wins=2.0,
                                          playoff_odds=0.0, draft_slot=1.0)],
    }
    assert dispatch_tool("get_standings", {}, ctx)[0]["draft_slot"] == 1.0
    res = dispatch_tool("get_trade_plan", {"team": "Mine"}, ctx)
    assert res["stance"] == "seller"
    assert [r["player"] for r in res["shop"]] == ["Vet"]
    assert [r["player"] for r in res["target"]] == ["Kid"]


def test_dispatch_draft_class_tools(monkeypatch) -> None:
    from ff.contracts import Asset, Format, Prospect, Roster
    from ff.core.config import Config
    from ff.prospects.client import RawProspectBundle
    from ff.prospects.store import ProspectStore
    from ff.qa.validators import validate_ask
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.services.llm.tools import ALLOWED_TOOLS, TOOL_SCHEMAS
    from ff.values import ValueBook

    for tool_name in ("draft_class_board", "draft_class_pick", "draft_class_strategy"):
        assert tool_name in ALLOWED_TOOLS
        assert any(t["name"] == tool_name for t in TOOL_SCHEMAS)

    cfg = Config(
        league_id="LG1",
        season=2026,
        format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=4, ppr=1.0, tep=0.5),
        user_id="u1",
        user_name="alice",
    )
    rosters = [
        Roster(roster_id=1, owner_id="u1", team_name="Dynasty Warriors", player_ids=["p1"], wins=2, losses=1, max_pf=320.0),
        Roster(roster_id=2, owner_id="u2", team_name="Troy Harris", player_ids=["p2"], wins=1, losses=2, max_pf=280.0),
        Roster(roster_id=3, owner_id="u3", team_name="Mid Pack", player_ids=["p3"], wins=0, losses=3, max_pf=220.0),
        Roster(roster_id=4, owner_id="u4", team_name="Title Chasers", player_ids=["p4"], wins=3, losses=0, max_pf=390.0),
    ]
    book = ValueBook(
        [
            Asset(id="p1", name="Caleb Williams", position="QB", age=24, value=6200),
            Asset(id="p2", name="Josh Allen", position="QB", age=30, value=9500),
            Asset(id="p3", name="Bench WR", position="WR", age=23, value=1800),
            Asset(id="p4", name="Ja'Marr Chase", position="WR", age=26, value=9200),
            Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=4500),
            Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=3200),
            Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=2300),
        ],
        fmt=cfg.format,
    )
    traded_picks = [
        {"season": "2027", "round": 1, "roster_id": 2, "previous_owner_id": 2, "owner_id": 3},
        {"season": "2027", "round": 1, "roster_id": 3, "previous_owner_id": 3, "owner_id": 2},
    ]
    espn_prospects = [
        Prospect(prospect_key=name.lower(), name=name, position=pos, draft_year=2027,
                 espn_id=str(100 + i), college=college, nfl_overall_rank=rk,
                 source="espn", source_label="ESPN")
        for i, (name, pos, rk, college) in enumerate([
            ("Jeremiah Smith", "WR", 1, "Ohio State"),
            ("Arch Manning", "QB", 2, "Texas"),
            ("Ryan Williams", "WR", 3, "Alabama"),
            ("Jadan Baugh", "RB", 5, "Florida"),
            ("Bryce Underwood", "QB", 6, "Michigan"),
            ("Cam Coleman", "WR", 8, "Auburn"),
            ("Nate Frazier", "RB", 11, "Georgia"),
            ("Luke Hasz", "TE", 18, "Ole Miss"),
        ], 1)
    ]

    class StubProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            return RawProspectBundle(espn_raw=list(espn_prospects))

    ProspectStore(2027).upsert_target("Jeremiah Smith", priority="must", position="WR")
    monkeypatch.setattr("ff.services.llm.dispatcher.ProspectClient", StubProspectClient)

    ctx = {
        "config": cfg,
        "rosters": rosters,
        "value_book": book,
        "players_meta": {},
        "traded_picks": traded_picks,
        "roster_positions": ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX"],
        "seasons": ["2027"],
        "rounds": 2,
        "state": {"season": "2026", "season_type": "regular", "week": 4},
    }

    board_res = dispatch_tool("draft_class_board", {"position": "WR", "limit": 2}, ctx)
    assert board_res["draft_year"] == 2027
    assert len(board_res["prospects"]) == 2
    assert all(p["position"] == "WR" for p in board_res["prospects"])
    assert board_res["prospects"][0]["tag"] == "must"
    assert all(c.passed for c in validate_ask("draft_class_board", board_res, "Top 2027 rookie WRs?"))

    pick_res = dispatch_tool("draft_class_pick", {"query": "Troy's 2027 1st", "sims": 80}, ctx)
    assert pick_res["draft_year"] == 2027
    assert len(pick_res["picks"]) == 1
    troy_pick = pick_res["picks"][0]
    assert troy_pick["owner_team"] == "Troy Harris"
    assert troy_pick["original_team"] == "Mid Pack"
    assert len(troy_pick["prospects"]) > 0
    assert all(c.passed for c in validate_ask("draft_class_pick", pick_res, "Who is at Troy's pick?"))

    strat_res = dispatch_tool("draft_class_strategy", {"sims": 80}, ctx)
    assert strat_res["draft_year"] == 2027
    assert strat_res["team"] == "Dynasty Warriors"
    assert len(strat_res["owned_picks"]) >= 1
    assert len(strat_res["target_reachability"]) == 1
    assert all(c.passed for c in validate_ask("draft_class_strategy", strat_res, "Draft class strategy?"))

    with pytest.raises(ValueError, match="query"):
        dispatch_tool("draft_class_pick", {"query": ""}, ctx)
    with pytest.raises(ValueError, match="source"):
        dispatch_tool("draft_class_board", {"source": "bogus"}, ctx)
    with pytest.raises(ValueError, match="position"):
        dispatch_tool("draft_class_board", {"position": "EDGE"}, ctx)

    # Deeper-round query beyond ctx["rounds"] (=2) still resolves via expanded ledger
    for deep_q in ("2027 4th", "Troy's 2027 4th"):
        deep_res = dispatch_tool("draft_class_pick", {"query": deep_q, "sims": 20}, ctx)
        assert deep_res["picks"], f"expected matches for {deep_q}"
        assert all(p["round"] == 4 for p in deep_res["picks"])


def test_dispatch_draft_class_reads_lazy_state_context(monkeypatch) -> None:
    from ff.cli import _analysis_ctx
    from ff.contracts import Asset, Format, Prospect
    from ff.core.config import Config
    from ff.prospects.client import RawProspectBundle
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.values import ValueBook
    import ff.analysis.window as window_mod

    cfg = Config(
        league_id="LG1",
        season=2026,
        format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=2, ppr=1.0, tep=0.5),
        user_id="u1",
        user_name="alice",
    )
    book = ValueBook(
        [
            Asset(id="p1", name="Caleb Williams", position="QB", age=24, value=6200),
            Asset(id="p2", name="Josh Allen", position="QB", age=30, value=9500),
            Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=3200),
        ],
        fmt=cfg.format,
    )
    espn_prospects = [
        Prospect(prospect_key="jeremiah smith", name="Jeremiah Smith", position="WR", draft_year=2027,
                 espn_id="101", college="Ohio State", nfl_overall_rank=1, source="espn", source_label="ESPN"),
        Prospect(prospect_key="arch manning", name="Arch Manning", position="QB", draft_year=2027,
                 espn_id="102", college="Texas", nfl_overall_rank=2, source="espn", source_label="ESPN"),
    ]

    class StubProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            return RawProspectBundle(espn_raw=list(espn_prospects))

    state_calls: list[int] = []
    seen_states: list[object] = []
    orig_detect = window_mod.detect_season_phase

    def spy_detect(state=None, today=None):
        seen_states.append(state)
        return orig_detect(state, today=today)

    class LazySleeper:
        def state(self):
            state_calls.append(1)
            return {"season": "2026", "season_type": "regular", "week": 8}

        def league(self, lid):
            return {
                "league_id": lid,
                "season": "2026",
                "roster_positions": ["QB", "RB", "WR", "TE", "FLEX"],
                "settings": {"draft_rounds": 1, "playoff_teams": 1},
            }

        def rosters(self, lid):
            return [
                {"roster_id": 1, "owner_id": "u1", "players": ["p1"], "settings": {"wins": 1, "losses": 1}},
                {"roster_id": 2, "owner_id": "u2", "players": ["p2"], "settings": {"wins": 2, "losses": 0}},
            ]

        def league_users(self, lid):
            return [
                {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Dynasty Warriors"}},
                {"user_id": "u2", "display_name": "troy", "metadata": {"team_name": "Troy Harris"}},
            ]

        def players(self):
            return {}

        def traded_picks(self, lid):
            return []

        def drafts(self, lid):
            return [{"draft_id": "D1", "season": "2026", "status": "complete", "settings": {"rounds": 1}}]

        def matchups(self, lid, week, *, ttl=0):
            return []

    monkeypatch.setattr("ff.services.llm.dispatcher.ProspectClient", StubProspectClient)
    monkeypatch.setattr("ff.services.llm.dispatcher.window.detect_season_phase", spy_detect)

    for tool_name, kw in (
        ("draft_class_strategy", {"sims": 20}),
        ("draft_class_pick", {"query": "Troy Harris 2027 1st", "sims": 20}),
    ):
        state_calls.clear()
        seen_states.clear()
        lazy_ctx = _analysis_ctx(cfg, LazySleeper())
        lazy_ctx["value_book"] = book
        assert "state" not in lazy_ctx
        dispatch_tool(tool_name, kw, lazy_ctx)
        assert len(state_calls) == 1
        assert seen_states == [{"season": "2026", "season_type": "regular", "week": 8}]

    # Minimal SleeperClient lacking `state` degrades safely to detect_season_phase(None)
    class NoStateSleeper:
        def league(self, lid):
            return {
                "league_id": lid,
                "season": "2026",
                "roster_positions": ["QB", "WR"],
                "settings": {"draft_rounds": 1, "playoff_teams": 1},
            }

        def rosters(self, lid):
            return [{"roster_id": 1, "owner_id": "u1", "players": ["p1"]}]

        def league_users(self, lid):
            return [{"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Dynasty Warriors"}}]

        def players(self):
            return {}

    seen_states.clear()
    minimal_ctx = _analysis_ctx(cfg, NoStateSleeper())
    minimal_ctx["value_book"] = book
    res_min = dispatch_tool("draft_class_strategy", {"sims": 20}, minimal_ctx)
    assert res_min["draft_year"] == 2027
    assert seen_states == [None]


def test_dispatch_draft_class_infers_year_degrades_and_decouples_from_class_cli(
    ff_home, monkeypatch
) -> None:
    import ast
    from pathlib import Path
    import requests
    from ff.contracts import Asset, Format, Prospect
    from ff.core.config import Config
    from ff.prospects.client import RawProspectBundle
    from ff.services.llm.dispatcher import dispatch_tool
    from ff.sleeper import build_rosters
    from ff.values import ValueBook
    import ff.services.llm.dispatcher as dispatcher_mod

    # 1. dispatcher must not import ff.class_cli
    tree = ast.parse(Path(dispatcher_mod.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "ff.class_cli" not in imported

    cfg = Config(
        league_id="LG1",
        season=2026,
        format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=2, ppr=1.0, tep=0.5),
        user_id="u1",
        user_name="alice",
    )
    rosters = build_rosters(
        [
            {"roster_id": 1, "owner_id": "u1", "players": ["p1"]},
            {"roster_id": 2, "owner_id": "u2", "players": ["p2"]},
        ],
        [
            {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Team A"}},
            {"user_id": "u2", "display_name": "bob", "metadata": {"team_name": "Team B"}},
        ],
    )
    espn_2028 = [
        Prospect(prospect_key="p2028a", name="Future QB", position="QB", draft_year=2028,
                 nfl_overall_rank=1, source="espn", source_label="ESPN"),
        Prospect(prospect_key="p2028b", name="Future WR", position="WR", draft_year=2028,
                 nfl_overall_rank=2, source="espn", source_label="ESPN"),
    ]

    class StubProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            return RawProspectBundle(espn_raw=list(espn_2028) if draft_year == 2028 else [])

    monkeypatch.setattr("ff.services.llm.dispatcher.ProspectClient", StubProspectClient)

    # 2. Year inferred from query when omitted; explicit conflicting year returns []
    ctx = {
        "config": cfg,
        "rosters": rosters,
        "value_book": ValueBook([], fmt=cfg.format),
        "players_meta": {},
        "traded_picks": [],
        "roster_positions": ["QB", "WR"],
        "seasons": ["2027"],
        "rounds": 2,
    }
    inferred = dispatch_tool("draft_class_pick", {"query": "2028 1st mid", "sims": 20}, ctx)
    assert inferred["draft_year"] == 2028
    assert len(inferred["picks"]) == 2

    conflict = dispatch_tool("draft_class_pick", {"query": "2028 1st mid", "year": 2027, "sims": 20}, ctx)
    assert conflict["draft_year"] == 2027
    assert conflict["picks"] == []

    # 3. RequestException in lazy ctx keys degrades cleanly
    class FailingCtx(dict):
        def get(self, key, default=None):
            if key in ("value_book", "season_sim", "season_schedule"):
                raise requests.ConnectionError("provider down")
            return super().get(key, default)

    failing_ctx = FailingCtx(ctx)
    board_res = dispatch_tool("draft_class_board", {"limit": 5}, failing_ctx)
    assert board_res["draft_year"] == 2027
    assert any("market values unavailable" in w.lower() for w in board_res["warnings"])
    pick_res = dispatch_tool("draft_class_pick", {"query": "2028 1st mid", "sims": 20}, failing_ctx)
    assert pick_res["draft_year"] == 2028
    assert len(pick_res["picks"]) == 2


def _make_lottery_test_bundle(
    ff_home,
    monkeypatch,
    *,
    advances: str = "winner",
):
    from ff.contracts import (
        Asset,
        DraftOrderRules,
        Format,
        Prospect,
        Roster,
        StandingProjection,
    )
    from ff.core.config import Config
    from ff.prospects.client import RawProspectBundle
    from ff.values import ValueBook

    cfg = Config(
        league_id="LG_LOT",
        season=2026,
        format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0, tep=0.5),
        user_id="u3",
        user_name="t3",
        draft_order=DraftOrderRules(
            round1_mode="toilet_bowl_lottery",
            toilet_bowl_advances=advances,
            lottery_weights=[50, 30, 15, 5],
        ),
    )
    rosters = [
        Roster(roster_id=1, owner_id="u1", team_name="T1", player_ids=["p1", "p3b"], wins=11, losses=3, max_pf=1700.0),
        Roster(roster_id=2, owner_id="u2", team_name="T2", player_ids=["p2"], wins=10, losses=4, max_pf=1600.0),
        Roster(roster_id=3, owner_id="u3", team_name="T3", player_ids=["p3"], wins=6, losses=8, max_pf=1250.0),
        Roster(roster_id=4, owner_id="u4", team_name="T4", player_ids=["p4"], wins=5, losses=9, max_pf=1150.0),
        Roster(roster_id=5, owner_id="u5", team_name="T5", player_ids=["p5"], wins=3, losses=11, max_pf=1000.0),
        Roster(roster_id=6, owner_id="u6", team_name="T6", player_ids=["p6"], wins=2, losses=12, max_pf=900.0),
    ]
    book = ValueBook(
        [
            Asset(id="p1", name="Josh Allen", position="QB", age=30, value=9500, redraft_value=9200),
            Asset(id="p2", name="Ja'Marr Chase", position="WR", age=26, value=9000, redraft_value=8800),
            Asset(id="p3", name="Derrick Henry", position="RB", age=32, value=2400, redraft_value=4200),
            Asset(id="p3b", name="Mason Rudolph", position="QB", age=30, value=900, redraft_value=1800),
            Asset(id="p4", name="Mid WR", position="WR", age=25, value=4500, redraft_value=4400),
            Asset(id="p5", name="Young RB", position="RB", age=22, value=4200, redraft_value=2400),
            Asset(id="p6", name="Backup TE", position="TE", age=24, value=2000, redraft_value=1800),
            Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=5200),
            Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=3600),
            Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=2600),
            Asset(id="2027 2 early", name="2027 2nd (Early)", kind="pick", position="PICK", value=1900),
            Asset(id="2027 2 mid", name="2027 2nd (Mid)", kind="pick", position="PICK", value=1400),
            Asset(id="2027 2 late", name="2027 2nd (Late)", kind="pick", position="PICK", value=1000),
            Asset(id="2027 3 late", name="2027 3rd (Late)", kind="pick", position="PICK", value=500),
        ],
        fmt=cfg.format,
    )
    # T3 projects to R1 slot 1.4 (rank 6 -> early) vs R2-4 reverse-standings slot 4.0 (rank 3 -> mid).
    season_sim = [
        StandingProjection(roster_id=1, team_name="T1", exp_wins=11.0, playoff_odds=1.0, draft_slot=6.0, later_draft_slot=6.0),
        StandingProjection(roster_id=2, team_name="T2", exp_wins=10.0, playoff_odds=1.0, draft_slot=5.0, later_draft_slot=5.0),
        StandingProjection(roster_id=3, team_name="T3", exp_wins=6.0, playoff_odds=0.0, draft_slot=1.4, later_draft_slot=4.0, lottery_odds_101=0.50),
        StandingProjection(roster_id=4, team_name="T4", exp_wins=5.0, playoff_odds=0.0, draft_slot=2.2, later_draft_slot=3.0, lottery_odds_101=0.30),
        StandingProjection(roster_id=5, team_name="T5", exp_wins=3.0, playoff_odds=0.0, draft_slot=3.0, later_draft_slot=2.0, lottery_odds_101=0.15),
        StandingProjection(roster_id=6, team_name="T6", exp_wins=2.0, playoff_odds=0.0, draft_slot=3.4, later_draft_slot=1.0, lottery_odds_101=0.05),
    ]
    espn_prospects = [
        Prospect(prospect_key="jeremiah smith", name="Jeremiah Smith", position="WR", draft_year=2027,
                 espn_id="101", college="Ohio State", nfl_overall_rank=1, source="espn", source_label="ESPN"),
        Prospect(prospect_key="arch manning", name="Arch Manning", position="QB", draft_year=2027,
                 espn_id="102", college="Texas", nfl_overall_rank=2, source="espn", source_label="ESPN"),
        Prospect(prospect_key="ryan williams", name="Ryan Williams", position="WR", draft_year=2027,
                 espn_id="103", college="Alabama", nfl_overall_rank=3, source="espn", source_label="ESPN"),
        Prospect(prospect_key="dylan raiola", name="Dylan Raiola", position="QB", draft_year=2027,
                 espn_id="104", college="Nebraska", nfl_overall_rank=4, source="espn", source_label="ESPN"),
    ]

    class StubProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            return RawProspectBundle(espn_raw=list(espn_prospects))

    monkeypatch.setattr("ff.services.llm.dispatcher.ProspectClient", StubProspectClient)
    monkeypatch.setattr(
        "ff.services.llm.dispatcher.review_players",
        lambda pids, meta, kind: MagicMock(decision="clear", degraded_feeds=[], warnings=[], briefs=[]),
    )

    lottery_ctx = {
        "config": cfg,
        "rosters": rosters,
        "value_book": book,
        "players_meta": {},
        "traded_picks": [],
        "roster_positions": ["QB", "RB", "WR", "TE", "FLEX"],
        "seasons": ["2027"],
        "rounds": 3,
        "playoff_teams": 2,
        "season_sim": season_sim,
        "season_schedule": (
            {1: [130.0], 2: [120.0], 3: [105.0], 4: [95.0], 5: [80.0], 6: [70.0]},
            [],
            2,
            False,
        ),
        "losers_bracket": [
            {"r": 1, "m": 1, "t1": 3, "t2": 6, "w": 3, "l": 6},
            {"r": 1, "m": 2, "t1": 4, "t2": 5, "w": 4, "l": 5},
            {"r": 2, "m": 3, "p": 1, "t1": 3, "t2": 4, "t1_from": {"w": 1}, "t2_from": {"w": 2}, "w": 3, "l": 4},
            {"r": 2, "m": 4, "p": 3, "t1": 6, "t2": 5, "t1_from": {"l": 1}, "t2_from": {"l": 2}, "w": 5, "l": 6},
        ],
        "state": {"season": "2026", "season_type": "post", "week": 15},
    }
    return cfg, lottery_ctx


def test_dispatcher_threads_toilet_bowl_lottery_across_tools(ff_home, monkeypatch) -> None:
    from ff.services.llm.dispatcher import dispatch_tool

    _, lottery_ctx = _make_lottery_test_bundle(ff_home, monkeypatch)

    picks_out = dispatch_tool("get_picks", {"team": "T3"}, lottery_ctx)
    r1_tier = next(p["tier"] for p in picks_out[0]["picks"] if p["round"] == 1)
    r2_tier = next(p["tier"] for p in picks_out[0]["picks"] if p["round"] == 2)
    assert r1_tier != r2_tier

    plan_out = dispatch_tool("get_trade_plan", {"team": "T3"}, lottery_ctx)
    assert plan_out["stance"] == "toilet_bowl" and "r1_slot" in plan_out
    assert plan_out["lottery_odds_101"] == 0.50
    assert plan_out["later_slot"] == 4.0
    assert "Mason Rudolph" in [t["player"] for t in plan_out["target"]]

    trade_out = dispatch_tool("evaluate_trade", {"give": ["2027 late 3rd"], "get": ["Mason Rudolph"]}, lottery_ctx)
    assert any(f["name"] == "Toilet Bowl" and f["signal"] == "TAILWIND" for f in trade_out["strategy_filters"])

    class_out = dispatch_tool("draft_class_pick", {"query": "2027 T3 1st", "sims": 20}, lottery_ctx)
    assert class_out["picks"][0]["round"] == 1


def test_dispatcher_toilet_bowl_team_prefixed_pick_and_loser_advances(ff_home, monkeypatch) -> None:
    from ff.services.llm.dispatcher import dispatch_tool

    _, lottery_ctx = _make_lottery_test_bundle(ff_home, monkeypatch)

    win_out = dispatch_tool("get_team_window", {"team": "T3"}, lottery_ctx)
    assert win_out["toilet_bowl"] is not None
    assert win_out["toilet_bowl"]["signal"] == "WIN_TOILET_BOWL"

    # Giving away own 2027 1st triggers HEADWIND via resolved give_first_origins
    give_own = dispatch_tool("evaluate_trade", {"give": ["T3 2027 1st"], "get": ["Mason Rudolph"]}, lottery_ctx)
    tb_f = next(f for f in give_own["strategy_filters"] if f["name"] == "Toilet Bowl")
    assert tb_f["signal"] == "HEADWIND"

    # When loser advances, toilet_bowl_signal is not WIN_TOILET_BOWL so stance reverts to seller
    _, loser_ctx = _make_lottery_test_bundle(ff_home, monkeypatch, advances="loser")
    loser_plan = dispatch_tool("get_trade_plan", {"team": "T3"}, loser_ctx)
    assert loser_plan["stance"] == "seller"


def test_dispatcher_class_strategy_uses_round_split_mock_and_lazy_context_losers_bracket(
    ff_home, monkeypatch
) -> None:
    import requests
    from ff.cli import _LazyContext
    from ff.contracts import DraftOrderRules, Format
    from ff.core.config import Config
    from ff.services.llm.dispatcher import dispatch_tool

    _, lottery_ctx = _make_lottery_test_bundle(ff_home, monkeypatch)
    captured_later: list[object] = []
    from ff.analysis import prospects as prospects_mod

    orig_mock = prospects_mod.simulate_rookie_mock

    def spy_mock(*args, **kwargs):
        captured_later.append(kwargs.get("later_draft_orders"))
        return orig_mock(*args, **kwargs)

    monkeypatch.setattr("ff.services.llm.dispatcher.simulate_rookie_mock", spy_mock)
    strat_out = dispatch_tool("draft_class_strategy", {"team": "T3", "sims": 20}, lottery_ctx)
    assert strat_out["team"] == "T3"
    assert captured_later and captured_later[0] is not None

    cfg = Config(
        league_id="LG_LOT",
        season=2026,
        format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0, tep=0.5),
        user_id="u3",
        draft_order=DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[50, 30, 15, 5]),
    )

    class DoneSleeper:
        def league(self, lid):
            return {"league_id": lid, "settings": {"playoff_teams": 2, "start_week": 1, "playoff_week_start": 2}}

        def rosters(self, lid):
            return [
                {"roster_id": i, "owner_id": f"u{i}", "players": [], "settings": {"wins": 1 if i <= 2 else 0, "losses": 0 if i <= 2 else 1}}
                for i in range(1, 7)
            ]

        def league_users(self, lid):
            return [{"user_id": f"u{i}", "display_name": f"t{i}"} for i in range(1, 7)]

        def matchups(self, lid, week, *, ttl=0):
            return [
                {"roster_id": 1, "matchup_id": 1, "points": 120},
                {"roster_id": 2, "matchup_id": 1, "points": 110},
                {"roster_id": 3, "matchup_id": 2, "points": 100},
                {"roster_id": 4, "matchup_id": 2, "points": 90},
                {"roster_id": 5, "matchup_id": 3, "points": 80},
                {"roster_id": 6, "matchup_id": 3, "points": 70},
            ]

        def losers_bracket(self, lid):
            return [
                {"r": 1, "m": 1, "t1": 3, "t2": 6, "w": 3, "l": 6},
                {"r": 1, "m": 2, "t1": 4, "t2": 5, "w": 4, "l": 5},
                {"r": 2, "m": 3, "p": 1, "t1": 3, "t2": 4, "t1_from": {"w": 1}, "t2_from": {"w": 2}, "w": 3, "l": 4},
                {"r": 2, "m": 4, "p": 3, "t1": 6, "t2": 5, "t1_from": {"l": 1}, "t2_from": {"l": 2}, "w": 5, "l": 6},
            ]

    lazy = _LazyContext(cfg, DoneSleeper())
    bracket = lazy.get("losers_bracket")
    assert isinstance(bracket, list) and len(bracket) == 4

    class FailingBracketSleeper(DoneSleeper):
        def losers_bracket(self, lid):
            raise requests.ConnectionError("down")

    assert _LazyContext(cfg, FailingBracketSleeper()).get("losers_bracket") is None

    std_cfg = Config(league_id="LG_STD", season=2026, format=cfg.format, user_id="u3")
    assert _LazyContext(std_cfg, DoneSleeper()).get("losers_bracket") is None

    week0_calls = 0

    class Week0Sleeper(DoneSleeper):
        def rosters(self, lid):
            return [
                {"roster_id": i, "owner_id": f"u{i}", "players": [], "settings": {"wins": 0, "losses": 0}}
                for i in range(1, 7)
            ]

        def losers_bracket(self, lid):
            nonlocal week0_calls
            week0_calls += 1
            return super().losers_bracket(lid)

    assert _LazyContext(cfg, Week0Sleeper()).get("losers_bracket") is None
    assert week0_calls == 0


def test_dispatcher_get_picks_degrades_gracefully_on_missing_or_failing_matchups(
    ff_home, monkeypatch
) -> None:
    import requests
    from ff.cli import _LazyContext
    from ff.services.llm.dispatcher import dispatch_tool

    cfg, lottery_ctx = _make_lottery_test_bundle(ff_home, monkeypatch)
    book = lottery_ctx["value_book"]
    rosters = lottery_ctx["rosters"]

    class BasePicksSleeper:
        def league(self, lid):
            return {"league_id": lid, "settings": {"playoff_teams": 2, "draft_rounds": 2}}

        def rosters(self, lid):
            return [
                {
                    "roster_id": r.roster_id,
                    "owner_id": r.owner_id,
                    "players": list(r.player_ids),
                    "settings": {"wins": r.wins, "losses": r.losses, "fpts": 0},
                }
                for r in rosters
            ]

        def league_users(self, lid):
            return [
                {"user_id": r.owner_id, "display_name": r.team_name, "metadata": {"team_name": r.team_name}}
                for r in rosters
            ]

        def players(self):
            return {}

        def traded_picks(self, lid):
            return []

        def drafts(self, lid):
            return [{"draft_id": "D1", "season": "2026", "status": "complete", "settings": {"rounds": 2}}]

    class FailingMatchupsSleeper(BasePicksSleeper):
        def matchups(self, lid, week, *, ttl=0):
            raise requests.ConnectionError("matchups down")

    for client in (BasePicksSleeper(), FailingMatchupsSleeper()):
        lazy = _LazyContext(cfg, client)
        lazy["value_book"] = book
        picks_out = dispatch_tool("get_picks", {"team": "T1"}, lazy)
        assert picks_out[0]["roster_id"] == 1
        assert all(p["tier"] == "late" for p in picks_out[0]["picks"] if p["season"] == "2027")


def test_dispatcher_weekly_tools_fetch_news_once_before_decisions(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from ff.contracts import NewsImpact, NewsReview, PlayerNewsBrief, Roster, WeeklyContext, WeeklyPlayer
    import ff.services.llm.dispatcher as dispatcher

    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    kickoff = now + timedelta(days=3)
    weekly = WeeklyContext(
        as_of=now,
        players={
            "p1": WeeklyPlayer(kickoff=kickoff, game_status="scheduled", injury_status=None, source="sleeper"),
            "p2": WeeklyPlayer(kickoff=kickoff, game_status="scheduled", injury_status=None, source="sleeper"),
            "fa1": WeeklyPlayer(kickoff=kickoff, game_status="scheduled", injury_status=None, source="sleeper"),
        },
    )
    meta = {
        "p1": {"full_name": "Starter One", "position": "WR", "team": "KC", "active": True},
        "p2": {"full_name": "Bench Two", "position": "WR", "team": "BUF", "active": True},
        "fa1": {"full_name": "Waiver Blocked", "position": "WR", "team": "SEA", "active": True},
    }
    projections = {"p1": {"rec": 10}, "p2": {"rec": 12}, "fa1": {"rec": 25}}
    scoring = {"rec": 1.0}
    roster = Roster(roster_id=1, owner_id="u1", team_name="Mine", player_ids=["p1", "p2"], starters=["p1"])

    calls = []

    def fake_review(player_ids, players_meta, decision, **kwargs):
        calls.append((list(player_ids), decision))
        return NewsReview(
            as_of=now,
            decision=decision,
            briefs=[
                PlayerNewsBrief(
                    player_id="p1",
                    player_name="Starter One",
                    impact=NewsImpact(sentiment="positive", block_weekly=False, multiplier=1.1, reason="Role up", source="rules"),
                ),
                PlayerNewsBrief(
                    player_id="p2",
                    player_name="Bench Two",
                    impact=NewsImpact(sentiment="negative", block_weekly=True, multiplier=0.0, reason="Ruled out", source="rules"),
                ),
                PlayerNewsBrief(
                    player_id="fa1",
                    player_name="Waiver Blocked",
                    impact=NewsImpact(sentiment="negative", block_weekly=True, multiplier=0.0, reason="IR", source="rules"),
                ),
            ],
        )

    monkeypatch.setattr(dispatcher, "review_players", fake_review)

    def make_ctx():
        return {
            "rosters": [roster],
            "players_meta": meta,
            "projections": projections,
            "scoring": scoring,
            "roster_positions": ["WR"],
            "weekly": weekly,
            "season": "2026",
            "week": 1,
        }

    # 1. get_lineup
    calls.clear()
    lu_out = dispatcher.dispatch_tool("get_lineup", {"team": "Mine"}, make_ctx())
    assert len(calls) == 1
    assert lu_out["slots"][0]["player_id"] == "p1"
    assert lu_out["slots"][0]["adjusted_points"] == 11.0
    assert "news_review" in lu_out

    # 2. get_weekly_waivers
    calls.clear()
    wv_out = dispatcher.dispatch_tool("get_weekly_waivers", {"team": "Mine"}, make_ctx())
    assert len(calls) == 1
    assert "fa1" in calls[0][0]
    assert all(t["player_id"] != "fa1" for t in wv_out["targets"])
    assert "news_review" in wv_out

    # 3. get_player_comparison
    calls.clear()
    cmp_out = dispatcher.dispatch_tool("get_player_comparison", {"team": "Mine", "player_ids": ["p1", "p2"]}, make_ctx())
    assert len(calls) == 1
    assert cmp_out["options"][0]["adjusted_points"] == 11.0
    assert "Excluded by severe negative news" in (cmp_out["options"][1]["reason"] or "")
    assert "news_review" in cmp_out

