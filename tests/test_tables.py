"""Unit and CLI reflow tests for `ff.core.tables` across 120, 80, and 60 columns."""

from __future__ import annotations

import io
from typing import List, Sequence, Tuple

import pytest
from rich.console import Console
from typer.testing import CliRunner

from ff.cli import app
from ff.contracts import DraftOrderRules, Prospect
from ff.core.config import Config, save_config
from ff.core.tables import (
    COMPACT_MIN_WIDTH,
    WIDE_WIDTH,
    ColumnDef,
    build_rich_table,
    render_responsive_table,
    select_layout,
)
from ff.prospects.client import RawProspectBundle
from ff.prospects.store import ProspectStore
from ff.sleeper import detect_format

runner = CliRunner()

BOX_CHARS = ("┏", "┃", "┗", "┡", "│", "└")


def _render_to_text(
    title: str | None,
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
    *,
    width: int,
    force_terminal: bool = False,
) -> Tuple[str, Console]:
    buf = io.StringIO()
    con = Console(
        file=buf,
        width=width,
        record=True,
        force_terminal=force_terminal,
        color_system="truecolor" if force_terminal else None,
    )
    render_responsive_table(con, title, columns, rows)
    return con.export_text(clear=False), con


# ---------------------------------------------------------------------------
# Unit tests for ff.core.tables
# ---------------------------------------------------------------------------


def _sample_wide_columns() -> Tuple[ColumnDef, ...]:
    return (
        ColumnDef("#", justify="right", no_wrap=True, min_width=2),
        ColumnDef("player", justify="left", min_width=14, primary=True),
        ColumnDef("pos", justify="left", no_wrap=True, min_width=3),
        ColumnDef("team", justify="left", no_wrap=True, min_width=4),
        ColumnDef("age", justify="right", no_wrap=True, min_width=3),
        ColumnDef("FC", justify="right", no_wrap=True, min_width=6),
        ColumnDef("DP", justify="right", no_wrap=True, min_width=6),
        ColumnDef("30d", justify="right", no_wrap=True, min_width=5),
        ColumnDef("Tag", justify="left", no_wrap=True, min_width=6),
        ColumnDef("Note", justify="left", min_width=12),
    )


def _sample_wide_rows() -> List[Tuple[str, ...]]:
    return [
        (
            "1",
            "[bold]Jaxon Smith-Njigba-Montgomery III[/]",
            "WR",
            "SEA",
            "24",
            "12,450",
            "11,980",
            "+1,250",
            "[bold green]MUST[/]",
            "High target volume with elite route running upside",
        ),
        (
            "2",
            "Amon-Ra St. Brown-Washington",
            "WR",
            "DET",
            "26",
            "10,325",
            "10,110",
            "-420",
            "[cyan]TARGET[/]",
            "Consistent PPR floor across all game scripts",
        ),
    ]


def _sample_compact_fitting_columns() -> Tuple[ColumnDef, ...]:
    return (
        ColumnDef("#", justify="right", no_wrap=True, min_width=2),
        ColumnDef("player", justify="left", min_width=14, primary=True),
        ColumnDef("pos", justify="left", no_wrap=True, min_width=3),
        ColumnDef("team", justify="left", no_wrap=True, min_width=4),
        ColumnDef("age", justify="right", no_wrap=True, min_width=3),
        ColumnDef("FC", justify="right", no_wrap=True, min_width=6),
        ColumnDef("DP", justify="right", no_wrap=True, min_width=6),
        ColumnDef("30d", justify="right", no_wrap=True, min_width=5),
    )


def _sample_compact_fitting_rows() -> List[Tuple[str, ...]]:
    return [
        ("1", "Jaxon Smith-Njigba-Montgomery III", "WR", "SEA", "24", "12,450", "11,980", "+1,250"),
        ("2", "Amon-Ra St. Brown", "WR", "DET", "26", "10,325", "10,110", "-420"),
    ]


def test_select_layout_tiers():
    wide_cols = _sample_wide_columns()
    wide_rows = _sample_wide_rows()
    assert select_layout(wide_cols, wide_rows, WIDE_WIDTH) == "table"
    assert select_layout(wide_cols, wide_rows, 120) == "table"
    # 10-column table does not fit at 80 columns -> switches to cards
    assert select_layout(wide_cols, wide_rows, COMPACT_MIN_WIDTH) == "cards"
    assert select_layout(wide_cols, wide_rows, 60) == "cards"

    fit_cols = _sample_compact_fitting_columns()
    fit_rows = _sample_compact_fitting_rows()
    assert select_layout(fit_cols, fit_rows, 120) == "table"
    # 8-column table with sum(min_widths)=43 + chrome(16)=59 <= 80 -> compact_table
    assert select_layout(fit_cols, fit_rows, 80) == "compact_table"
    assert select_layout(fit_cols, fit_rows, 99) == "compact_table"
    assert select_layout(fit_cols, fit_rows, 79) == "cards"
    assert select_layout(fit_cols, fit_rows, 60) == "cards"


@pytest.mark.parametrize("width", [120, 80, 60])
def test_render_responsive_table_wide_zero_ellipses_and_full_values(width):
    cols = _sample_wide_columns()
    rows = _sample_wide_rows()
    out, _ = _render_to_text("Dynasty Board", cols, rows, width=width)

    assert "…" not in out
    assert "Dynasty Board" in out

    # Strip whitespace/newlines for wrapped-cell verification
    compact_out = " ".join(out.split())
    for col in cols:
        assert col.header in compact_out
    for expected in (
        "12,450",
        "11,980",
        "+1,250",
        "MUST",
        "10,325",
        "10,110",
        "-420",
        "TARGET",
        "SEA",
        "DET",
    ):
        assert expected in compact_out

    if width >= 100:
        assert any(ch in out for ch in BOX_CHARS)
    else:
        # 10-column table falls back to borderless cards at 80 and 60
        assert not any(ch in out for ch in BOX_CHARS)
        assert "player: Jaxon Smith-Njigba-Montgomery III" in out
        assert "  FC: 12,450" in out
        assert "  Tag: MUST" in out


def test_render_responsive_table_compact_mode_at_80_and_cards_at_60():
    cols = _sample_compact_fitting_columns()
    rows = _sample_compact_fitting_rows()

    out_80, _ = _render_to_text("Dual Market", cols, rows, width=80)
    assert "…" not in out_80
    assert any(ch in out_80 for ch in BOX_CHARS)
    for token in ("12,450", "11,980", "+1,250", "10,325", "10,110", "-420", "SEA", "DET"):
        assert token in out_80

    out_60, _ = _render_to_text("Dual Market", cols, rows, width=60)
    assert "…" not in out_60
    assert not any(ch in out_60 for ch in BOX_CHARS)
    assert "player: Jaxon Smith-Njigba-Montgomery III" in out_60
    for col in cols:
        assert f"{col.header}:" in out_60
    for token in ("12,450", "11,980", "+1,250", "10,325", "10,110", "-420"):
        assert token in out_60


def test_render_responsive_table_preserves_rich_markup_styles_in_table_and_cards():
    cols = _sample_wide_columns()
    rows = _sample_wide_rows()

    _, con_120 = _render_to_text("Styled", cols, rows, width=120, force_terminal=True)
    html_120 = con_120.export_html()
    assert "font-weight: bold" in html_120
    assert "MUST" in html_120
    assert "TARGET" in html_120

    _, con_60 = _render_to_text("Styled", cols, rows, width=60, force_terminal=True)
    html_60 = con_60.export_html()
    assert "font-weight: bold" in html_60
    assert "MUST" in html_60
    assert "TARGET" in html_60
    # Verify cyan and green styles were preserved as ANSI/HTML spans
    assert "#008000" in html_60 or "#00ff00" in html_60 or "color:" in html_60


def test_build_rich_table_never_crops_extreme_no_wrap_values():
    cols = tuple(
        ColumnDef(f"c{i}", justify="right", no_wrap=True, min_width=4)
        for i in range(8)
    )
    rows = [tuple(f"999,888,777,{i}" for i in range(8))]
    table = build_rich_table("Extreme", cols, rows, compact=False, width=100)
    buf = io.StringIO()
    con = Console(file=buf, width=100, record=True)
    con.print(table)
    out = con.export_text()
    assert "…" not in out
    # Every digit of every cell must remain present (wrapped across lines, never cropped)
    data_lines = [line for line in out.splitlines() if "│" in line]
    data_digits = "".join(ch for line in data_lines for ch in line if ch.isdigit())
    assert data_digits.count("9") == 24
    assert data_digits.count("8") == 24
    assert data_digits.count("7") == 25  # 3 per col * 8 cols + trailing '7' in col 7
    for i in range(7):
        assert str(i) in data_digits


def test_render_responsive_table_edge_cases():
    cols = (ColumnDef("A"), ColumnDef("B"))
    # Empty rows
    out_empty, _ = _render_to_text("Empty Table", cols, [], width=60)
    assert "Empty Table" in out_empty
    assert "…" not in out_empty

    # Empty columns
    out_no_cols, _ = _render_to_text("Nothing", (), [], width=60)
    assert out_no_cols == ""

    # Mismatched row length raises ValueError
    with pytest.raises(ValueError, match="Row has 1 values"):
        _render_to_text("Bad", cols, [("only-one",)], width=60)
    with pytest.raises(ValueError, match="Row has 1 values"):
        _render_to_text("Bad", cols, [("only-one",)], width=120)


# ---------------------------------------------------------------------------
# End-to-end CLI reflow tests for all 10 wide commands at 120, 80, and 60 cols
# ---------------------------------------------------------------------------


def _setup_cli_league(league, *, lottery: bool = False):
    draft_order = (
        DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[10, 5])
        if lottery
        else DraftOrderRules()
    )
    save_config(
        Config(
            league_id=league["league_id"],
            season=2026,
            name=league["name"],
            format=detect_format(league),
            username="alice",
            user_name="alice",
            user_id="userA",
            draft_order=draft_order,
        )
    )


def _invoke_at_width(monkeypatch, args: List[str], width: int) -> str:
    monkeypatch.setattr("ff.cli.console", Console(width=width))
    res = runner.invoke(app, args)
    assert res.exit_code == 0, f"Command {args} failed at width={width}: {res.output}"
    return res.output


@pytest.mark.parametrize("width", [120, 80, 60])
def test_cli_six_wide_commands_reflow_without_ellipses(fake_clients, league, monkeypatch, width):
    _setup_cli_league(league)

    # 1. ff power
    out_power = _invoke_at_width(monkeypatch, ["power"], width)
    assert "…" not in out_power
    assert "power rankings" in out_power
    if width == 60:
        assert "team:" in out_power
        assert "players:" in out_power

    # 2. ff standings (enable matchups + lottery mode for 10-column standings)
    _setup_cli_league(league, lottery=True)
    orig_sleeper_factory = fake_clients
    _ = orig_sleeper_factory  # fake_clients fixture already patched SleeperClient
    import ff.cli as cli_mod

    base_sc = cli_mod.SleeperClient()

    class StandingsSleeper:
        def __getattr__(self, name):
            return getattr(base_sc, name)

        def league(self, lid, *, fresh=False):
            lg = dict(base_sc.league(lid, fresh=fresh))
            lg["settings"] = {**(lg.get("settings") or {}), "playoff_teams": 1}
            return lg

        def matchups(self, lid, week, *, ttl=0):
            if week == 1:
                return [
                    {"roster_id": 1, "matchup_id": 1, "points": 125.4},
                    {"roster_id": 2, "matchup_id": 1, "points": 110.2},
                    {"roster_id": 3, "matchup_id": 2, "points": 98.5},
                ]
            return []

    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: StandingsSleeper())
    out_standings = _invoke_at_width(monkeypatch, ["standings"], width)
    assert "…" not in out_standings
    assert "standings and outlook" in out_standings
    if width == 60:
        assert "team:" in out_standings
        assert "r1 slot:" in out_standings

    # 3. ff values (dual-market 9 columns)
    out_values = _invoke_at_width(monkeypatch, ["values", "--limit", "5"], width)
    assert "…" not in out_values
    assert "dynasty rankings" in out_values
    if width == 60:
        assert "player:" in out_values
        assert "FC:" in out_values

    # 4. ff cleanup (10 columns)
    out_cleanup = _invoke_at_width(monkeypatch, ["cleanup"], width)
    assert "…" not in out_cleanup
    assert "drop candidates" in out_cleanup
    if width == 60:
        assert "player:" in out_cleanup
        assert "frees:" in out_cleanup

    # 5. ff movers --arb (9 columns)
    out_movers = _invoke_at_width(monkeypatch, ["movers", "--arbitrage", "--min-value", "0"], width)
    assert "…" not in out_movers
    assert "arbitrage movers" in out_movers
    if width == 60:
        assert "player:" in out_movers
        assert "bias:" in out_movers

    # 6. ff draft (9 columns)
    out_draft = _invoke_at_width(monkeypatch, ["draft", "--limit", "5"], width)
    assert "…" not in out_draft
    assert "best available" in out_draft
    if width == 60:
        assert "player:" in out_draft
        assert "FitScore:" in out_draft


@pytest.mark.parametrize("width", [120, 80, 60])
def test_class_cli_four_wide_commands_reflow_without_ellipses(fake_clients, league, monkeypatch, width):
    _setup_cli_league(league)

    espn_raw = [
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
        for idx, (name, pos, ovr, college) in enumerate(
            [
                ("Ashton Jeanty", "RB", 5, "Boise State"),
                ("Tetairoa McMillan-Rodriguez", "WR", 9, "Arizona"),
                ("Cam Ward", "QB", 12, "Miami (FL)"),
                ("Tyler Warren", "TE", 18, "Penn State"),
                ("Omarion Hampton", "RB", 22, "North Carolina"),
                ("Luther Burden III", "WR", 27, "Missouri"),
            ],
            1,
        )
    ]

    class FakeProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            return RawProspectBundle(espn_raw=list(espn_raw), market_raw=[], warnings=[])

    monkeypatch.setattr("ff.class_cli.ProspectClient", FakeProspectClient)

    # Seed a target so target list & strategy render rows
    store = ProspectStore(2027)
    store.upsert_target(
        name="Tetairoa McMillan-Rodriguez",
        position="WR",
        priority="must",
        my_rank=1,
        note="Elite contested catch radius and alpha profile",
    )

    # 7. ff class board
    out_board = _invoke_at_width(monkeypatch, ["class", "board", "--year", "2027"], width)
    assert "…" not in out_board
    assert "2027 Draft Class" in out_board
    if width == 60:
        assert "Prospect:" in out_board
        assert "Proj Pick Range:" in out_board

    # 8. ff class mock
    out_mock = _invoke_at_width(
        monkeypatch,
        ["class", "mock", "--year", "2027", "--rounds", "2", "--sims", "50"],
        width,
    )
    assert "…" not in out_mock
    assert "Illustrative Rookie Mock" in out_mock
    if width == 60:
        assert "Pick:" in out_mock
        assert "Rationale:" in out_mock

    # 9. ff class target list
    out_target = _invoke_at_width(monkeypatch, ["class", "target", "list", "--year", "2027"], width)
    assert "…" not in out_target
    assert "Target Watchlist" in out_target
    if width == 60:
        assert "Prospect:" in out_target
        assert "Note:" in out_target

    # 10. ff class strategy
    out_strategy = _invoke_at_width(
        monkeypatch,
        ["class", "strategy", "--year", "2027", "--sims", "50"],
        width,
    )
    assert "…" not in out_strategy
    assert "Watchlist Reachability" in out_strategy
    if width == 60:
        assert "Prospect:" in out_strategy
        assert "Action:" in out_strategy
