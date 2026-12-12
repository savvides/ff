"""Tests for `ff class` CLI subcommands, `resolve_pick_query`, and `_season_schedule_data`."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from rich.console import Console
from typer.testing import CliRunner

import ff.cli as cli_mod
from ff.analysis.picks import pick_ledger
from ff.cli import app
from ff.contracts import Asset, Format, Prospect, ProspectSnapshot
from ff.core.config import Config, save_config
from ff.prospects.client import RawProspectBundle
from ff.prospects.store import ProspectStore
from ff.sleeper import build_rosters, detect_format
from ff.values import ValueBook

runner = CliRunner()


def _sample_league(playoff_teams: int = 4) -> dict:
    return {
        "league_id": "LG_CLASS",
        "name": "Class Test Dynasty",
        "season": "2026",
        "total_rosters": 6,
        "roster_positions": ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"],
        "scoring_settings": {"rec": 1.0, "bonus_rec_te": 0.5},
        "settings": {
            "type": 2,
            "draft_rounds": 2,
            "playoff_teams": playoff_teams,
            "start_week": 1,
            "playoff_week_start": 4,
            "taxi_slots": 2,
            "reserve_slots": 1,
        },
    }


def _sample_users() -> list:
    return [
        {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Dynasty Warriors"}},
        {"user_id": "u2", "display_name": "troyharris", "metadata": {"team_name": "Troy Harris"}},
        {"user_id": "u3", "display_name": "bob", "metadata": {"team_name": "Gridiron Kings"}},
        {"user_id": "u4", "display_name": "carol", "metadata": {"team_name": "Rebuild Crew"}},
        {"user_id": "u5", "display_name": "dave", "metadata": {"team_name": "Mid Pack"}},
        {"user_id": "u6", "display_name": "eve", "metadata": {"team_name": "Title Chasers"}},
    ]


def _sample_rosters_raw() -> list:
    return [
        {
            "roster_id": 1,
            "owner_id": "u1",
            "players": ["p1", "p2"],
            "starters": ["p1", "p2"],
            "settings": {"wins": 1, "losses": 1, "ties": 0, "fpts": 230, "fpts_decimal": 0},
        },
        {
            "roster_id": 2,
            "owner_id": "u2",
            "players": ["p3", "p4"],
            "starters": ["p3", "p4"],
            "settings": {"wins": 1, "losses": 1, "ties": 0, "fpts": 215, "fpts_decimal": 0},
        },
        {
            "roster_id": 3,
            "owner_id": "u3",
            "players": ["p5", "p6"],
            "starters": ["p5", "p6"],
            "settings": {"wins": 2, "losses": 0, "ties": 0, "fpts": 280, "fpts_decimal": 0},
        },
        {
            "roster_id": 4,
            "owner_id": "u4",
            "players": ["p7"],
            "starters": ["p7"],
            "settings": {"wins": 0, "losses": 2, "ties": 0, "fpts": 160, "fpts_decimal": 0},
        },
        {
            "roster_id": 5,
            "owner_id": "u5",
            "players": ["p8", "p9"],
            "starters": ["p8", "p9"],
            "settings": {"wins": 0, "losses": 2, "ties": 0, "fpts": 180, "fpts_decimal": 0},
        },
        {
            "roster_id": 6,
            "owner_id": "u6",
            "players": ["p10", "p11"],
            "starters": ["p10", "p11"],
            "settings": {"wins": 2, "losses": 0, "ties": 0, "fpts": 265, "fpts_decimal": 0},
        },
    ]


def _sample_players_meta() -> dict:
    return {
        "p1": {"full_name": "Caleb Williams", "position": "QB", "team": "CHI", "age": 24, "years_exp": 2},
        "p2": {"full_name": "Rome Odunze", "position": "WR", "team": "CHI", "age": 24, "years_exp": 2},
        "p3": {"full_name": "Josh Allen", "position": "QB", "team": "BUF", "age": 30, "years_exp": 8},
        "p4": {"full_name": "James Cook", "position": "RB", "team": "BUF", "age": 26, "years_exp": 4},
        "p5": {"full_name": "Ja'Marr Chase", "position": "WR", "team": "CIN", "age": 26, "years_exp": 5},
        "p6": {"full_name": "Bijan Robinson", "position": "RB", "team": "ATL", "age": 24, "years_exp": 3},
        "p7": {"full_name": "Bench WR", "position": "WR", "team": "NYJ", "age": 23, "years_exp": 1},
        "p8": {"full_name": "Jayden Daniels", "position": "QB", "team": "WAS", "age": 25, "years_exp": 2},
        "p9": {"full_name": "Sam LaPorta", "position": "TE", "team": "DET", "age": 25, "years_exp": 3},
        "p10": {"full_name": "Jahmyr Gibbs", "position": "RB", "team": "DET", "age": 24, "years_exp": 3},
        "p11": {"full_name": "Garrett Wilson", "position": "WR", "team": "NYJ", "age": 26, "years_exp": 4},
    }


def _sample_traded_picks() -> list:
    # Troy Harris (roster_id=2) traded away his own 2027 1st to Rebuild Crew (4),
    # and acquired Mid Pack's (roster_id=5) 2027 1st.
    return [
        {"season": "2027", "round": 1, "roster_id": 2, "previous_owner_id": 2, "owner_id": 4},
        {"season": "2027", "round": 1, "roster_id": 5, "previous_owner_id": 5, "owner_id": 2},
    ]


def _sample_book() -> ValueBook:
    assets = [
        Asset(id="p1", name="Caleb Williams", position="QB", team="CHI", age=24, value=6200),
        Asset(id="p2", name="Rome Odunze", position="WR", team="CHI", age=24, value=5400),
        Asset(id="p3", name="Josh Allen", position="QB", team="BUF", age=30, value=9500),
        Asset(id="p4", name="James Cook", position="RB", team="BUF", age=26, value=4800),
        Asset(id="p5", name="Ja'Marr Chase", position="WR", team="CIN", age=26, value=9200),
        Asset(id="p6", name="Bijan Robinson", position="RB", team="ATL", age=24, value=8700),
        Asset(id="p7", name="Bench WR", position="WR", team="NYJ", age=23, value=1800),
        Asset(id="p8", name="Jayden Daniels", position="QB", team="WAS", age=25, value=7600),
        Asset(id="p9", name="Sam LaPorta", position="TE", team="DET", age=25, value=5200),
        Asset(id="p10", name="Jahmyr Gibbs", position="RB", team="DET", age=24, value=8400),
        Asset(id="p11", name="Garrett Wilson", position="WR", team="NYJ", age=26, value=6500),
        Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=4500),
        Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=3200),
        Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=2300),
        Asset(id="2027 1", name="2027 1st", kind="pick", position="PICK", value=3200),
        Asset(id="2027 2", name="2027 2nd", kind="pick", position="PICK", value=1400),
    ]
    return ValueBook(assets, fmt=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0, tep=0.5))


def _sample_espn_prospects() -> list[Prospect]:
    rows = [
        ("Jeremiah Smith", "WR", 1, "Ohio State"),
        ("Arch Manning", "QB", 2, "Texas"),
        ("Ryan Williams", "WR", 3, "Alabama"),
        ("Jadan Baugh", "RB", 5, "Florida"),
        ("Bryce Underwood", "QB", 6, "Michigan"),
        ("Cam Coleman", "WR", 8, "Auburn"),
        ("Nate Frazier", "RB", 11, "Georgia"),
        ("Dakorien Moore", "WR", 14, "Oregon"),
        ("Luke Hasz", "TE", 18, "Ole Miss"),
        ("Dylan Raiola", "QB", 22, "Nebraska"),
        ("Isaac Brown", "RB", 26, "Louisville"),
        ("TJ Moore", "WR", 30, "Clemson"),
        ("Kenyon Sadiq", "TE", 35, "Oregon"),
        ("Ahmad Hardy", "RB", 42, "Missouri"),
    ]
    return [
        Prospect(
            prospect_key=name.lower(),
            name=name,
            position=pos,  # type: ignore[arg-type]
            draft_year=2027,
            espn_id=str(100 + idx),
            college=college,
            nfl_overall_rank=ovr,
            source="espn",
            source_label="ESPN",
        )
        for idx, (name, pos, ovr, college) in enumerate(rows, 1)
    ]


@pytest.fixture
def class_env(monkeypatch, ff_home):
    league = _sample_league(playoff_teams=4)
    rosters_raw = _sample_rosters_raw()
    users_raw = _sample_users()
    players_meta = _sample_players_meta()
    traded = _sample_traded_picks()
    book = _sample_book()
    espn_raw = _sample_espn_prospects()

    state_data = {"season": "2026", "previous_season": "2025", "week": 3, "display_week": 3}
    matchup_weeks = {
        1: [
            {"roster_id": 1, "matchup_id": 1, "points": 120.0},
            {"roster_id": 2, "matchup_id": 1, "points": 110.0},
            {"roster_id": 3, "matchup_id": 2, "points": 145.0},
            {"roster_id": 4, "matchup_id": 2, "points": 80.0},
            {"roster_id": 5, "matchup_id": 3, "points": 90.0},
            {"roster_id": 6, "matchup_id": 3, "points": 135.0},
        ],
        2: [
            {"roster_id": 1, "matchup_id": 1, "points": 110.0},
            {"roster_id": 4, "matchup_id": 1, "points": 80.0},
            {"roster_id": 2, "matchup_id": 2, "points": 105.0},
            {"roster_id": 6, "matchup_id": 2, "points": 130.0},
            {"roster_id": 3, "matchup_id": 3, "points": 135.0},
            {"roster_id": 5, "matchup_id": 3, "points": 90.0},
        ],
        3: [
            {"roster_id": 1, "matchup_id": 1},
            {"roster_id": 2, "matchup_id": 1},
            {"roster_id": 3, "matchup_id": 2},
            {"roster_id": 6, "matchup_id": 2},
            {"roster_id": 4, "matchup_id": 3},
            {"roster_id": 5, "matchup_id": 3},
        ],
    }

    class FakeSleeper:
        def state(self, sport="nfl", *, fresh=False):
            return state_data

        def league(self, lid, *, fresh=False):
            return league

        def rosters(self, lid, *, fresh=False):
            return rosters_raw

        def league_users(self, lid):
            return users_raw

        def players(self, sport="nfl", *, fresh=False):
            return players_meta

        def traded_picks(self, lid):
            return traded

        def matchups(self, lid, week, *, ttl=0):
            return matchup_weeks.get(week, [])

        def drafts(self, lid):
            return [
                {
                    "draft_id": "D2026",
                    "status": "complete",
                    "type": "linear",
                    "season": "2026",
                    "settings": {"teams": 6, "rounds": 2},
                }
            ]

    class FakeValues:
        def fetch(self, fmt, include_secondary=True, include_ktc=True, **kwargs):
            return book

    bundle_state = {"espn": espn_raw, "warnings": []}

    class FakeProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(
            self,
            draft_year,
            *,
            source="auto",
            fresh=False,
            retries=True,
            book=None,
            players_meta=None,
            dp_csv_text=None,
        ):
            st = self.store if self.store is not None else ProspectStore(draft_year)
            imp_raw = []
            imp_label = None
            warnings = list(bundle_state["warnings"])
            if source in ("auto", "import"):
                loaded = st.load_imported_board()
                if loaded is not None:
                    imp_label, imp_raw = loaded
                elif source == "import":
                    warnings.append(f"No imported prospect board found for {draft_year}.")
            return RawProspectBundle(
                espn_raw=list(bundle_state["espn"]) if source in ("auto", "espn") else [],
                market_raw=[],
                import_raw=imp_raw,
                import_label=imp_label,
                warnings=warnings,
            )

    save_config(
        Config(
            league_id="LG_CLASS",
            season=2026,
            name="Class Test Dynasty",
            format=detect_format(league),
            username="alice",
            user_name="alice",
            user_id="u1",
        )
    )

    monkeypatch.setattr("ff.cli.console", Console(width=200))
    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: FakeSleeper())
    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: FakeValues())
    monkeypatch.setattr("ff.class_cli.ProspectClient", FakeProspectClient)
    return {
        "league": league,
        "rosters": build_rosters(rosters_raw, users_raw),
        "book": book,
        "traded": traded,
        "bundle_state": bundle_state,
    }


def test_resolve_pick_query_slots_tiers_and_troy_owned():
    from ff.analysis.picks import resolve_pick_query

    rosters = build_rosters(_sample_rosters_raw(), _sample_users())
    book = _sample_book()
    ranks = {3: 1, 6: 2, 1: 3, 2: 4, 5: 5, 4: 6}
    ledger = pick_ledger(rosters, _sample_traded_picks(), book, ranks, seasons=["2027"], rounds=2)

    # Slot query resolves against round picks ordered early -> mid -> late
    slot1 = resolve_pick_query("1.01", ledger, rosters, draft_year=2027)
    slot6 = resolve_pick_query("1.06", ledger, rosters, draft_year=2027)
    assert len(slot1) == 1 and slot1[0][0] == 1
    assert len(slot6) == 1 and slot6[0][0] == 1
    assert slot1[0] != slot6[0]
    assert resolve_pick_query("1.99", ledger, rosters, draft_year=2027) == []
    assert resolve_pick_query("2028 1.01", ledger, rosters, draft_year=2027) == []

    # Tier query returns matching round picks with that tier
    mids = resolve_pick_query("2027 1st mid", ledger, rosters, draft_year=2027)
    assert len(mids) == 2
    assert all(rnd == 1 for rnd, _ in mids)
    assert {orig for _, orig in mids} == {1, 2}

    # Review Focus #5: Troy Harris (roster_id=2) traded away his own 1st (to 4) and acquired 5's 1st
    troy_all = resolve_pick_query("Troy Harris", ledger, rosters, draft_year=2027)
    assert (1, 5) in troy_all
    assert (2, 2) in troy_all
    assert (1, 2) not in troy_all

    troy_first_poss = resolve_pick_query("Troy's 2027 1st", ledger, rosters, draft_year=2027)
    assert troy_first_poss == [(1, 5)]
    troy_first_plain = resolve_pick_query("Troy Harris 1st", ledger, rosters, draft_year=2027)
    assert troy_first_plain == [(1, 5)]


def test_class_board_and_empty_offline_graceful(class_env):
    # Default `ff class` renders board and records snapshot for risers
    res_default = runner.invoke(app, ["class"])
    assert res_default.exit_code == 0, res_default.output
    assert "Jeremiah Smith" in res_default.output
    assert "Arch Manning" in res_default.output
    assert "Ohio State" in res_default.output
    snaps = ProspectStore(2027).load_snapshots()
    assert len(snaps) == 1
    assert snaps[0].source == "espn"

    # Explicit `ff class board --pos WR --limit 2`
    res_wr = runner.invoke(app, ["class", "board", "--pos", "WR", "--limit", "2"])
    assert res_wr.exit_code == 0, res_wr.output
    assert "Jeremiah Smith" in res_wr.output
    assert "Arch Manning" not in res_wr.output

    # Review Focus #4: empty / offline board degrades gracefully without crashing
    class_env["bundle_state"]["espn"] = []
    class_env["bundle_state"]["warnings"] = ["ESPN draft feed unavailable for 2027: connection refused"]
    res_empty = runner.invoke(app, ["class"])
    assert res_empty.exit_code == 0, res_empty.output
    assert "unavailable" in res_empty.output.lower()
    assert "no prospects" in res_empty.output.lower()


def test_class_mock_and_pick_troy_owned(class_env, monkeypatch):
    # Verify _season_schedule_data exists and playoff_teams flows to simulate_rookie_mock
    assert hasattr(cli_mod, "_season_schedule_data")
    import ff.class_cli as class_cli_mod

    captured_playoff_teams: list[int] = []
    orig_sim = class_cli_mod.simulate_rookie_mock

    def spy_sim(*args, **kwargs):
        captured_playoff_teams.append(kwargs.get("playoff_teams"))
        return orig_sim(*args, **kwargs)

    monkeypatch.setattr(class_cli_mod, "simulate_rookie_mock", spy_sim)

    res_mock = runner.invoke(app, ["class", "mock", "--rounds", "2", "--sims", "80"])
    assert res_mock.exit_code == 0, res_mock.output
    assert captured_playoff_teams == [4]
    assert "Illustrative Rookie Mock" in res_mock.output
    assert "via Mid Pack" in res_mock.output
    assert "Your Owned Picks" in res_mock.output

    # Review Focus #5: Troy Harris's currently owned 1st (via Mid Pack), NOT his traded-away own 1st
    for query in ("Troy Harris", "Troy's 2027 1st"):
        res_troy = runner.invoke(app, ["class", "pick", query])
        assert res_troy.exit_code == 0, res_troy.output
        assert "Mid Pack" in res_troy.output
        assert "Troy Harris" in res_troy.output
        assert "from Troy Harris" not in res_troy.output
        assert "%" in res_troy.output

    # Slot and tier pick queries
    res_slot = runner.invoke(app, ["class", "pick", "1.06"])
    assert res_slot.exit_code == 0, res_slot.output
    assert "%" in res_slot.output

    res_mid = runner.invoke(app, ["class", "pick", "2027 1st mid"])
    assert res_mid.exit_code == 0, res_mid.output
    assert "Dynasty Warriors" in res_mid.output


def test_class_target_add_list_remove_and_risers(class_env):
    res_add = runner.invoke(
        app,
        ["class", "target", "add", "Jeremiah", "--tag", "must", "--rank", "1", "--note", "top WR"],
    )
    assert res_add.exit_code == 0, res_add.output
    assert "Jeremiah Smith" in res_add.output
    assert "must" in res_add.output.lower()

    res_list = runner.invoke(app, ["class", "target", "list"])
    assert res_list.exit_code == 0, res_list.output
    assert "Jeremiah Smith" in res_list.output
    assert "MUST" in res_list.output
    assert "top WR" in res_list.output
    assert "%" in res_list.output

    res_rm = runner.invoke(app, ["class", "target", "remove", "Jeremiah Smith"])
    assert res_rm.exit_code == 0, res_rm.output
    assert "Removed" in res_rm.output

    res_list_empty = runner.invoke(app, ["class", "target", "list"])
    assert res_list_empty.exit_code == 0, res_list_empty.output
    assert "No targets" in res_list_empty.output

    # Seed a prior snapshot so risers/fallers/new entrants show up
    from ff.analysis.prospects import prospect_format_key
    from ff.core.config import load_config

    yesterday = (date.today() - timedelta(days=3)).isoformat()
    store = ProspectStore(2027)
    store.record_snapshot(
        ProspectSnapshot(
            date=yesterday,
            source="espn",
            source_label="ESPN",
            format_key=prospect_format_key(load_config().format),
            ranks={
                "jeremiah smith": 2,
                "arch manning": 1,
                "ryan williams": 6,
                "jadan baugh": 4,
            },
            nfl_ranks={
                "jeremiah smith": 3,
                "arch manning": 1,
                "ryan williams": 8,
                "jadan baugh": 4,
            },
        )
    )
    res_risers = runner.invoke(app, ["class", "risers"])
    assert res_risers.exit_code == 0, res_risers.output
    assert "Risers" in res_risers.output
    assert "Fallers" in res_risers.output
    assert "New" in res_risers.output
    assert "Ryan Williams" in res_risers.output
    assert "Arch Manning" in res_risers.output


def test_class_import_and_strategy(class_env, tmp_path):
    csv_path = tmp_path / "custom_2027.csv"
    csv_path.write_text(
        "Rank,Player,Pos,College,Tier\n"
        "1,Jeremiah Smith,WR,Ohio State,1\n"
        "2,Arch Manning,QB,Texas,1\n"
        "3,Abdul Carter,EDGE,Penn State,1\n"
        "4,Jadan Baugh,RB,Florida,2\n"
        "5,Ryan Williams,WR,Alabama,2\n"
        "6,Luke Hasz,TE,Ole Miss,3\n",
        encoding="utf-8",
    )

    res_imp = runner.invoke(app, ["class", "import", str(csv_path), "--label", "MyBoard"])
    assert res_imp.exit_code == 0, res_imp.output
    assert "5 prospects" in res_imp.output
    assert "MyBoard" in res_imp.output
    assert "1 row(s) skipped" in res_imp.output

    runner.invoke(app, ["class", "target", "add", "Jeremiah Smith", "--tag", "must"])
    res_strat = runner.invoke(app, ["class", "strategy"])
    assert res_strat.exit_code == 0, res_strat.output
    assert "MyBoard" in res_strat.output
    assert "Jeremiah Smith" in res_strat.output
    assert "Owned Picks" in res_strat.output

    res_clear = runner.invoke(app, ["class", "import", "--clear"])
    assert res_clear.exit_code == 0, res_clear.output
    assert "Cleared" in res_clear.output
    assert ProspectStore(2027).load_imported_board() is None


def test_class_strict_qa_targets_only_and_personal_rank(class_env, monkeypatch):
    monkeypatch.setenv("FF_QA", "strict")

    # Give a lower-ranked prospect MyRk=1 so personal board reorders it first
    res_add = runner.invoke(
        app,
        ["class", "target", "add", "Luke Hasz", "--tag", "target", "--rank", "1", "--note", "TE1"],
    )
    assert res_add.exit_code == 0, res_add.output

    res_board = runner.invoke(app, ["class", "--targets-only"])
    assert res_board.exit_code == 0, res_board.output
    assert "Luke Hasz" in res_board.output
    assert "TARGET" in res_board.output
    assert "QA:" in res_board.output

    res_full = runner.invoke(app, ["class"])
    assert res_full.exit_code == 0, res_full.output
    assert res_full.output.index("Luke Hasz") < res_full.output.index("Jeremiah Smith")

    for subcmd in (
        ["class", "mock", "--rounds", "3", "--sims", "50"],
        ["class", "pick", "Troy's 2027 1st", "--sims", "50"],
        ["class", "strategy", "--sims", "50"],
    ):
        res = runner.invoke(app, subcmd)
        assert res.exit_code == 0, f"{subcmd} failed: {res.output}"
        assert "QA:" in res.output


def test_class_empty_board_and_zero_owned_picks_graceful(class_env, monkeypatch):
    # Pre-week-1 fallback (zero completed games) + sparse-board truncation on mock
    class PreWeek1Sleeper(type(cli_mod.SleeperClient())):
        def rosters(self, lid, *, fresh=False):
            rows = super().rosters(lid, fresh=fresh)
            return [
                {**r, "settings": {"wins": 0, "losses": 0, "ties": 0, "fpts": 0, "fpts_decimal": 0}}
                for r in rows
            ]

    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: PreWeek1Sleeper())
    res_pre = runner.invoke(app, ["class", "mock", "--rounds", "3", "--sims", "40"])
    assert res_pre.exit_code == 0, res_pre.output
    assert "power rank (pre-week-1)" in res_pre.output
    assert "smaller than 18 mock slots" in res_pre.output

    # Troy owns zero 1sts (traded away own 1st and never acquired another)
    class_env["traded"][:] = [
        {"season": "2027", "round": 1, "roster_id": 2, "previous_owner_id": 2, "owner_id": 4},
    ]
    res_zero = runner.invoke(app, ["class", "pick", "Troy's 2027 1st"])
    assert res_zero.exit_code == 0, res_zero.output
    assert "no matching 2027 picks" in res_zero.output.lower()

    # Empty board across mock / pick / risers / strategy degrades cleanly
    class_env["bundle_state"]["espn"] = []
    class_env["bundle_state"]["warnings"] = ["ESPN draft feed unavailable for 2027: timeout"]
    for subcmd in (
        ["class", "mock"],
        ["class", "pick", "1.01"],
        ["class", "risers"],
        ["class", "strategy"],
    ):
        res_empty = runner.invoke(app, subcmd)
        assert res_empty.exit_code == 0, f"{subcmd} crashed: {res_empty.output}"
        assert "no prospects available" in res_empty.output.lower()


def test_class_import_validation_and_standalone_year(ff_home, monkeypatch, tmp_path):
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    bad_csv = tmp_path / "edge_only.csv"
    bad_csv.write_text("Rank,Player,Pos\n1,Abdul Carter,EDGE\n", encoding="utf-8")

    # Works even without ff setup config when --year is provided
    res_missing = runner.invoke(app, ["class", "import", str(tmp_path / "missing.csv"), "--year", "2027"])
    assert res_missing.exit_code == 1
    assert "file not found" in res_missing.output.lower()

    res_bad = runner.invoke(app, ["class", "import", str(bad_csv), "--year", "2027"])
    assert res_bad.exit_code == 1
    assert "no valid" in res_bad.output.lower()

    res_combo = runner.invoke(app, ["class", "import", str(bad_csv), "--clear", "--year", "2027"])
    assert res_combo.exit_code == 1
    assert "cannot combine" in res_combo.output.lower()


def test_resolve_pick_query_preserves_team_modifier_words_and_rejects_one_char():
    from ff.analysis.picks import resolve_pick_query
    from ff.contracts import FuturePick, TeamPicks

    rosters = build_rosters(_sample_rosters_raw(), _sample_users())
    rosters[5] = rosters[5].model_copy(update={"team_name": "First Class (@eve)"})
    book = _sample_book()
    ranks = {3: 1, 6: 2, 1: 3, 2: 4, 5: 5, 4: 6}
    ledger = pick_ledger(rosters, _sample_traded_picks(), book, ranks, seasons=["2027"], rounds=2)

    # Mid Pack (roster_id=5) traded away its own 1st and owns only a 2027 2nd (tier=None, not mid).
    # Give Mid Pack's 2nd an explicit "early" tier to ensure "Mid" is not stripped as a tier filter.
    updated_ledger = []
    for tp in ledger:
        if tp.roster_id == 5:
            updated_ledger.append(
                TeamPicks(
                    roster_id=5,
                    team_name=tp.team_name,
                    picks=[
                        FuturePick(
                            season="2027",
                            round=2,
                            original_roster_id=5,
                            original_team=tp.team_name,
                            acquired=False,
                            tier="early",
                            value=1500,
                        )
                    ],
                )
            )
        else:
            updated_ledger.append(tp)

    assert resolve_pick_query("Mid Pack", updated_ledger, rosters, draft_year=2027) == [(2, 5)]
    assert resolve_pick_query("Mid Pack 2nd", updated_ledger, rosters, draft_year=2027) == [(2, 5)]
    assert resolve_pick_query("Mid Pack's 2027 2nd", updated_ledger, rosters, draft_year=2027) == [(2, 5)]

    # Team named "First Class" keeps "First" as part of the team name rather than round=1.
    assert resolve_pick_query("First Class", updated_ledger, rosters, draft_year=2027) == [(1, 6), (2, 6)]
    assert resolve_pick_query("First Class 2nd", updated_ledger, rosters, draft_year=2027) == [(2, 6)]

    # 1-character tokens must never vacuously match rosters[0]
    assert resolve_pick_query("x", updated_ledger, rosters, draft_year=2027) == []
    assert resolve_pick_query("z 1st", updated_ledger, rosters, draft_year=2027) == []
    assert resolve_pick_query("a", updated_ledger, rosters, draft_year=2027) == []


def test_class_pick_mid_pack_one_char_and_window_mode_propagation(class_env, monkeypatch):
    # CLI `ff class pick "Mid Pack"` finds Mid Pack's owned 2nd (does not filter by tier == "mid").
    res_mid_team = runner.invoke(app, ["class", "pick", "Mid Pack"])
    assert res_mid_team.exit_code == 0, res_mid_team.output
    assert "Mid Pack" in res_mid_team.output
    assert "Round 2" in res_mid_team.output

    # CLI 1-char unknown queries fail cleanly rather than matching rosters[0]
    for bad_q in ("x", "z 1st"):
        res_bad = runner.invoke(app, ["class", "pick", bad_q])
        assert res_bad.exit_code == 1
        assert "no matching" in res_bad.output.lower()

    # Saved `cfg.window_mode` propagates into `_run_league_mock` / `_league_windows`
    res_set = runner.invoke(app, ["config", "set-window", "rebuild"])
    assert res_set.exit_code == 0, res_set.output

    captured: list[tuple[int | None, str | None]] = []
    orig_windows = cli_mod._league_windows

    def spy_windows(*args, **kwargs):
        captured.append((kwargs.get("target_roster_id"), kwargs.get("window_mode")))
        return orig_windows(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "_league_windows", spy_windows)
    res_mock = runner.invoke(app, ["class", "mock", "--rounds", "2", "--sims", "50"])
    assert res_mock.exit_code == 0, res_mock.output
    assert captured == [(1, "rebuild")]

    res_strat = runner.invoke(app, ["class", "strategy", "--sims", "50"])
    assert res_strat.exit_code == 0, res_strat.output
    assert "target: rebuild" in res_strat.output


def test_class_pick_deep_round_possessive_team_playoff_reuse_and_import_dir(
    class_env, monkeypatch, tmp_path
):
    import ff.class_cli as class_cli_mod

    # 1. Deep-round pick query (round 4 in a 3-round league) resolves in ledger + mock
    class_env["league"]["settings"]["draft_rounds"] = 3
    for q in ("2027 4th", "Troy's 2027 4th"):
        res_deep = runner.invoke(app, ["class", "pick", q, "--sims", "20"])
        assert res_deep.exit_code == 0, f"{q} failed: {res_deep.output}"
        assert "Round 4" in res_deep.output

    # 2. extract_roster_from_query matches possessive inside multi-word team name ("Bob's Ballers")
    from ff.analysis.picks import extract_roster_from_query

    bob_rosters = build_rosters(
        [{"roster_id": 7, "owner_id": "u7", "players": []}],
        [{"user_id": "u7", "display_name": "bob", "metadata": {"team_name": "Bob's Ballers"}}],
    )
    matched_r, rem = extract_roster_from_query("Bob's Ballers 2027 1st", bob_rosters)
    assert matched_r is not None and matched_r.roster_id == 7
    assert "2027 1st" in rem

    # 3. _run_league_mock reuses playoff_teams from _season_schedule_data
    seen_playoff_teams: list[int] = []
    orig_sim_mock = class_cli_mod.simulate_rookie_mock

    def spy_sim_mock(*args, **kwargs):
        seen_playoff_teams.append(kwargs["playoff_teams"])
        return orig_sim_mock(*args, **kwargs)

    monkeypatch.setattr(class_cli_mod, "simulate_rookie_mock", spy_sim_mock)
    monkeypatch.setattr(
        cli_mod,
        "_season_schedule_data",
        lambda cfg, sc, league, rosters: ({}, [], 2, False),
    )
    res_po = runner.invoke(app, ["class", "mock", "--rounds", "2", "--sims", "20"])
    assert res_po.exit_code == 0, res_po.output
    assert seen_playoff_teams == [2]

    # 4. ff class import rejects a directory cleanly
    dir_path = tmp_path / "board_dir"
    dir_path.mkdir()
    res_dir = runner.invoke(app, ["class", "import", str(dir_path), "--year", "2027"])
    assert res_dir.exit_code == 1
    assert "file not found" in res_dir.output.lower()


def test_class_import_malformed_json_pick_year_inference_and_single_sim(
    class_env, monkeypatch, tmp_path
):
    from ff.contracts import ProspectSnapshot
    from ff.prospects import ProspectStore

    # 1. Malformed JSON import reports import error, not corrupt config.json
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{bad json", encoding="utf-8")
    res_bad = runner.invoke(app, ["class", "import", str(bad_json), "--year", "2027"])
    assert res_bad.exit_code == 1
    assert "invalid json" in res_bad.output.lower()
    assert "config is corrupt" not in res_bad.output.lower()

    # 2. `ff class pick "2028 1st mid"` infers year 2028 when --year is omitted,
    #    and runs _season_schedule_data only once.
    board_2028 = tmp_path / "board_2028.csv"
    board_2028.write_text(
        "rank,name,pos,college\n"
        "1,Future QB,QB,Texas\n"
        "2,Future WR,WR,Ohio State\n"
        "3,Future RB,RB,Georgia\n"
        "4,Future TE,TE,Notre Dame\n"
        "5,Future WR2,WR,Alabama\n"
        "6,Future RB2,RB,Oregon\n",
        encoding="utf-8",
    )
    res_imp = runner.invoke(app, ["class", "import", str(board_2028), "--year", "2028"])
    assert res_imp.exit_code == 0, res_imp.output

    sched_calls = 0
    orig_sched = cli_mod._season_schedule_data

    def spy_sched(*args, **kwargs):
        nonlocal sched_calls
        sched_calls += 1
        return orig_sched(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "_season_schedule_data", spy_sched)
    res_2028 = runner.invoke(app, ["class", "pick", "2028 1st mid", "--sims", "20"])
    assert res_2028.exit_code == 0, res_2028.output
    assert "2028 Round 1" in res_2028.output
    assert sched_calls == 2  # one for the draft-order mock, one for windows' pick tiers

    res_conflict = runner.invoke(
        app, ["class", "pick", "2028 1st mid", "--year", "2027", "--sims", "20"]
    )
    assert res_conflict.exit_code == 1
    assert "no matching 2027 picks" in res_conflict.output.lower()

    # 3. `ff class risers` ignores prior snapshots from a different format_key
    store_2027 = ProspectStore(2027)
    store_2027.record_snapshot(
        ProspectSnapshot(
            date="2026-11-30",
            source="espn",
            source_label="ESPN",
            format_key="1qb-ppr1-tep0-t6",
            ranks={"arch manning": 5, "jeremiah smith": 1},
        )
    )
    res_risers = runner.invoke(app, ["class", "risers", "--year", "2027"])
    assert res_risers.exit_code == 0, res_risers.output
    assert "no prior 'espn' snapshots" in res_risers.output.lower()


def test_league_draft_orders_threads_round_split_into_mock(class_env, monkeypatch):
    import ff.class_cli as class_cli_mod
    from ff.contracts import DraftOrderRules, ProspectTarget
    from ff.core.config import load_config, save_config

    cfg = load_config()
    # class_env has 6 rosters with playoff_teams=4 -> 2 non-playoff teams -> 2 lottery weights.
    cfg.draft_order = DraftOrderRules(
        round1_mode="toilet_bowl_lottery",
        lottery_weights=[20, 10],
        toilet_bowl_advances="winner",
    )
    save_config(cfg)

    seen_mock_kwargs = []
    orig_sim_mock = class_cli_mod.simulate_rookie_mock

    def _spy_sim_mock(*args, **kwargs):
        seen_mock_kwargs.append(kwargs)
        return orig_sim_mock(*args, **kwargs)

    monkeypatch.setattr(class_cli_mod, "simulate_rookie_mock", _spy_sim_mock)

    sc = cli_mod.SleeperClient()
    league = sc.league(cfg.league_id)
    rosters = class_env["rosters"]
    book = class_env["book"]
    players_meta = sc.players()
    valuations = class_cli_mod.value_all_rosters(rosters, book, players_meta)
    board = class_cli_mod.build_prospect_board(
        fmt=cfg.format,
        num_teams=len(rosters),
        rounds=2,
        source="espn",
        espn_raw=class_env["bundle_state"]["espn"],
    )
    targets: list[ProspectTarget] = []

    mock_res, _, basis = class_cli_mod._run_league_mock(
        cfg=cfg,
        sc=sc,
        league=league,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        valuations=valuations,
        traded_picks=class_env["traded"],
        board=board,
        targets=targets,
        draft_year=2027,
        rounds_n=2,
        sims=60,
    )
    assert seen_mock_kwargs
    assert seen_mock_kwargs[0].get("later_draft_orders") is not None
    assert seen_mock_kwargs[0]["later_draft_orders"] != (
        seen_mock_kwargs[0].get("draft_orders") if "draft_orders" in seen_mock_kwargs[0] else []
    )
    assert "toilet-bowl lottery" in basis
    r1_slots = {po.original_roster_id: po.expected_slot for po in mock_res.pick_outlooks if po.round == 1}
    r2_slots = {po.original_roster_id: po.expected_slot for po in mock_res.pick_outlooks if po.round == 2}
    assert r1_slots != r2_slots

    # ff class pick threads round1_ranks into pick_ledger when toilet_bowl_lottery is active
    captured_ledger_calls = []
    orig_ledger = class_cli_mod.pick_ledger

    def _spy_ledger(*args, **kwargs):
        captured_ledger_calls.append(kwargs.get("round1_ranks"))
        return orig_ledger(*args, **kwargs)

    monkeypatch.setattr(class_cli_mod, "pick_ledger", _spy_ledger)
    res_pick = runner.invoke(app, ["class", "pick", "2027 1st", "--sims", "40"])
    assert res_pick.exit_code == 0, res_pick.output
    assert captured_ledger_calls and captured_ledger_calls[-1] is not None


