"""Comprehensive tests for the shared output pipeline (--format rich|plain|json, --no-color, NO_COLOR, FF_FORMAT)."""

from __future__ import annotations

import inspect
import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest
from rich.console import Console
from typer.testing import CliRunner

import ff.class_cli as class_cli_mod
import ff.cli as cli_mod
from ff.cli import app
from ff.contracts import Asset, Prospect, ProspectSnapshot
from ff.core.config import Config, save_config
from ff.output import (
    configure_output,
    emit_error,
    emit_json,
    get_console,
    render_line,
    render_markdown,
    render_panel,
    render_table,
    reset_output,
    resolve_format,
    resolve_no_color,
    sanitize_plain,
    serialize_value,
)
from ff.prospects.client import RawProspectBundle
from ff.prospects.store import ProspectStore
from ff.qa.engine import render_qa_footer, render_qa_full_report
from ff.qa.models import QACheck, QAReport
from ff.sleeper import detect_format

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BOX_DRAWING_RE = re.compile(r"[\u2500-\u257f]")
FORBIDDEN_PLAIN_GLYPHS = ("⚠", "✔", "✖", "•", "—", "±")

def _make_runner() -> CliRunner:
    """Create a CliRunner that separates stderr on both Click 8.1 (Py 3.9) and Click 8.2+."""
    if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


runner = _make_runner()


def _assert_plain_ascii(output: str) -> None:
    """Assert strict screen-reader / plain-mode invariants."""
    assert not ANSI_RE.search(output), f"ANSI escape sequence found in plain output: {output!r}"
    assert not BOX_DRAWING_RE.search(output), f"Unicode box-drawing char found in plain output: {output!r}"
    for glyph in FORBIDDEN_PLAIN_GLYPHS:
        assert glyph not in output, f"Forbidden glyph {glyph!r} found in plain output: {output!r}"
    non_ascii = [c for c in output if ord(c) >= 128]
    assert not non_ascii, f"Non-ASCII characters found in plain output: {non_ascii!r}\n{output}"


def _assert_valid_json(output: str) -> Any:
    """Assert stdout is a single valid JSON document with zero ANSI escapes."""
    assert not ANSI_RE.search(output), f"ANSI escape sequence found in json output: {output!r}"
    assert not BOX_DRAWING_RE.search(output), f"Box-drawing char found in json output: {output!r}"
    stripped = output.strip()
    assert stripped, "Expected non-empty JSON output"
    return json.loads(stripped)


def _write_config(league: Dict[str, Any]) -> None:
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


# ---------------------------------------------------------------------------
# 1. Unit tests for ff.output
# ---------------------------------------------------------------------------


def test_resolve_format_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FF_FORMAT", raising=False)
    assert resolve_format(None) == "rich"
    assert resolve_format("PLAIN") == "plain"
    assert resolve_format("json") == "json"

    monkeypatch.setenv("FF_FORMAT", "plain")
    assert resolve_format(None) == "plain"
    assert resolve_format("json") == "json"  # explicit flag wins over env

    with pytest.raises(ValueError, match="--format must be rich, plain, or json"):
        resolve_format("xml")


def test_resolve_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert resolve_no_color(False) is False
    assert resolve_no_color(True) is True

    monkeypatch.setenv("NO_COLOR", "1")
    assert resolve_no_color(False) is True

    # Empty NO_COLOR should NOT disable color per no-color.org spec
    monkeypatch.setenv("NO_COLOR", "")
    assert resolve_no_color(False) is False


def test_sanitize_plain_replaces_glyphs_and_strips_markup() -> None:
    raw = "[bold red]⚠ Alert[/]: ✔ pass • ✖ fail — ±5% café"
    cleaned = sanitize_plain(raw)
    assert cleaned == "WARNING: Alert: PASS: pass - FAIL: fail -- +/-5% caf?"
    _assert_plain_ascii(cleaned)


def test_render_helpers_plain_mode() -> None:
    configure_output(fmt="plain", no_color=False)
    con = Console(record=True, width=120, no_color=True, color_system=None)
    render_panel("[bold]Summary[/] — ±3%", title="panel title", subtitle="sub • note", console=con)
    render_table(
        "players",
        [("name", "left"), ("value", "right")],
        [("[green]Bijan[/]", "9,500"), ("Gibbs — RB", "9,000")],
        console=con,
    )
    render_line("[yellow]⚠ check line[/]", console=con)
    render_markdown("# Heading\n• item one — done", console=con)
    out = con.export_text()
    _assert_plain_ascii(out)
    assert "== panel title ==" in out
    assert "Summary -- +/-3%" in out
    assert "== players ==" in out
    assert "name | value" in out
    assert "Bijan | 9,500" in out
    assert "WARNING: check line" in out
    assert "- item one -- done" in out


def test_render_helpers_json_mode_suppressed() -> None:
    configure_output(fmt="json", no_color=False)
    con = Console(record=True, width=120)
    render_panel("body", title="title", console=con)
    render_table("tbl", ["a"], [["1"]], console=con)
    render_line("hello", console=con)
    render_markdown("# hi", console=con)
    assert con.export_text() == ""


def test_serialize_value_and_emit_json_with_qa(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    configure_output(fmt="json", no_color=False)
    asset = Asset(id="1", name="Bijan Robinson", position="RB", value=9500)
    data = serialize_value({"asset": asset, "path": Path("/tmp/x"), "when": date(2026, 4, 1), "ts": datetime(2026, 4, 1, 12, 0)})
    assert data["asset"]["name"] == "Bijan Robinson"
    assert data["path"] == "/tmp/x"
    assert data["when"] == "2026-04-01"
    assert data["ts"] == "2026-04-01T12:00:00"

    qa_pass = QAReport.from_checks(
        "roster",
        [QACheck(name="ok", passed=True, message="all good")],
    )
    monkeypatch.setenv("FF_QA", "off")
    emit_json({"team": "Warriors"}, qa_report=qa_pass)
    parsed = _assert_valid_json(capsys.readouterr().out)
    assert "qa" not in parsed

    monkeypatch.setenv("FF_QA", "summary")
    emit_json({"team": "Warriors"}, qa_report=qa_pass)
    parsed = _assert_valid_json(capsys.readouterr().out)
    assert parsed["qa"]["command"] == "roster"
    assert parsed["qa"]["passed"] is True

    # Failed QA report is attached even when FF_QA=off
    qa_fail = QAReport.from_checks(
        "roster",
        [QACheck(name="bad", passed=False, message="broken")],
    )
    monkeypatch.setenv("FF_QA", "off")
    emit_json({"team": "Warriors"}, qa_report=qa_fail)
    parsed = _assert_valid_json(capsys.readouterr().out)
    assert parsed["qa"]["passed"] is False


def test_emit_error_routes_to_stderr_in_json_and_plain(capsys: pytest.CaptureFixture[str]) -> None:
    configure_output(fmt="json", no_color=False)
    emit_error("something went wrong")
    captured = capsys.readouterr()
    assert captured.out == ""
    err_data = json.loads(captured.err)
    assert err_data == {"error": "something went wrong"}

    configure_output(fmt="plain", no_color=False)
    emit_error("bad input — retry")
    captured = capsys.readouterr()
    _assert_plain_ascii(captured.out)
    assert "error: bad input -- retry" in captured.out


def test_get_console_respects_no_color() -> None:
    configure_output(fmt="rich", no_color=True)
    con = get_console()
    assert con.no_color is True
    assert con.color_system is None
    reset_output()


# ---------------------------------------------------------------------------
# 2. QA engine rendering tests (rich, plain, json)
# ---------------------------------------------------------------------------


def test_qa_render_footer_and_full_report_modes() -> None:
    report_fail = QAReport.from_checks(
        "roster",
        [
            QACheck(name="ok_check", passed=True, message="good"),
            QACheck(name="bad_check", passed=False, message="bad — detail"),
        ],
    )
    report_pass = QAReport.from_checks(
        "power",
        [QACheck(name="ranks", passed=True, message="valid")],
    )

    report_warn = QAReport.from_checks(
        "values",
        [QACheck(name="warn_check", passed=False, message="heads up", is_warning=True)],
    )

    # Plain mode: pure ASCII, ASCII alternatives for glyphs
    configure_output(fmt="plain", no_color=False)
    con = Console(record=True, width=120, no_color=True, color_system=None)
    render_qa_footer(report_fail, con, mode="off")
    render_qa_footer(report_fail, con, mode="summary")
    render_qa_footer(report_warn, con, mode="verbose")
    render_qa_footer(report_fail, con, mode="verbose")
    render_qa_full_report([report_fail, report_pass], con)
    plain_out = con.export_text()
    _assert_plain_ascii(plain_out)
    assert "WARNING:" in plain_out
    assert "PASS" in plain_out
    assert "FAIL" in plain_out
    assert "bad -- detail" in plain_out

    # JSON mode: valid JSON with reports and summary
    configure_output(fmt="json", no_color=False)
    con_json = Console(record=True, width=120)
    render_qa_full_report([report_fail, report_pass], con_json)
    data = _assert_valid_json(con_json.export_text())
    assert data["total_checks"] == 3
    assert data["checks_failed"] == 1
    assert data["passed"] is False
    assert len(data["reports"]) == 2


# ---------------------------------------------------------------------------
# 3. CLI command tests across rich, plain, json, --no-color, NO_COLOR, FF_FORMAT
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd_args,expected_json_key",
    [
        (["version"], "version"),
        (["roster"], "valuation"),
        (["power"], "valuations"),
        (["window"], "window"),
        (["plan"], "stance"),
        (["picks"], "ledger"),
        (["picks", "Dynasty Warriors"], "seasons"),
        (["values", "-p", "WR"], "assets"),
        (["trade", "--give", "Jahmyr Gibbs", "--get", "Bijan Robinson,2027 1st"], "evaluation"),
        (["waivers", "--limit", "5"], "targets"),
        (["news"], "injuries"),
        (["cleanup"], "audit"),
        (["movers", "--limit", "5"], "movers"),
        (["movers", "--arbitrage", "--limit", "5"], "movers"),
        (["qa"], "reports"),
        (["qa", "--verbose"], "reports"),
        (["doctor"], "reports"),
    ],
)
def test_cli_commands_plain_and_json(
    fake_clients: Any,
    league: Dict[str, Any],
    cmd_args: List[str],
    expected_json_key: str,
) -> None:
    _write_config(league)

    # Plain mode
    res_plain = runner.invoke(app, ["--format", "plain", *cmd_args])
    assert res_plain.exit_code == 0, f"plain failed for {cmd_args}: {res_plain.output}"
    _assert_plain_ascii(res_plain.output)

    # JSON mode
    res_json = runner.invoke(app, ["--format", "json", *cmd_args])
    assert res_json.exit_code == 0, f"json failed for {cmd_args}: {res_json.output}"
    payload = _assert_valid_json(res_json.stdout)
    assert isinstance(payload, dict)
    assert expected_json_key in payload


def test_offers_command_plain_and_json(
    fake_clients: Any,
    league: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ff.offers as offers_mod

    _write_config(league)
    monkeypatch.setattr(offers_mod, "SleeperClient", cli_mod.SleeperClient)
    res_plain = runner.invoke(
        app,
        ["--format", "plain", "offers", "--sell", "Jahmyr Gibbs", "--fc-only", "--limit", "3"],
    )
    assert res_plain.exit_code == 0, res_plain.output
    _assert_plain_ascii(res_plain.output)

    res_json = runner.invoke(
        app,
        ["--format", "json", "offers", "--sell", "Jahmyr Gibbs", "--fc-only", "--limit", "3"],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = _assert_valid_json(res_json.stdout)
    assert payload["sell"] == ["Jahmyr Gibbs"]
    assert "managers" in payload


def test_fab_command_plain_and_json(
    fake_clients: Any,
    league: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fab_league = dict(league, settings={**league["settings"], "waiver_type": 2, "waiver_budget": 100})
    _write_config(fab_league)
    sc = cli_mod.SleeperClient()
    monkeypatch.setattr(sc, "league", lambda lid, fresh=False: fab_league)
    monkeypatch.setattr(cli_mod, "SleeperClient", lambda: sc)

    res_plain = runner.invoke(app, ["--format", "plain", "fab", "--limit", "5"])
    assert res_plain.exit_code == 0, res_plain.output
    _assert_plain_ascii(res_plain.output)

    res_json = runner.invoke(app, ["--format", "json", "fab", "--limit", "5"])
    assert res_json.exit_code == 0, res_json.output
    payload = _assert_valid_json(res_json.stdout)
    assert "budgets" in payload
    assert payload["budget"] == 100


def test_draft_command_plain_and_json(fake_clients: Any, league: Dict[str, Any]) -> None:
    _write_config(league)
    res_plain = runner.invoke(app, ["--format", "plain", "draft", "--limit", "5"])
    assert res_plain.exit_code == 0, res_plain.output
    _assert_plain_ascii(res_plain.output)

    res_json = runner.invoke(app, ["--format", "json", "draft", "--limit", "5"])
    assert res_json.exit_code == 0, res_json.output
    payload = _assert_valid_json(res_json.stdout)
    assert "draft_id" in payload
    assert "fits" in payload
    assert "owned_picks" in payload


def test_config_commands_plain_and_json(fake_clients: Any, league: Dict[str, Any]) -> None:
    _write_config(league)
    for subcmd, key in [
        (["config", "set-llm", "gemini"], "llm_backend"),
        (["config", "set-decisions", "off"], "decisions_mode"),
        (["config", "set-window", "contend"], "window_mode"),
        (["config", "set-draft-order", "reverse-standings"], "draft_order"),
    ]:
        res_plain = runner.invoke(app, ["--format", "plain", *subcmd])
        assert res_plain.exit_code == 0, res_plain.output
        _assert_plain_ascii(res_plain.output)

        res_json = runner.invoke(app, ["--format", "json", *subcmd])
        assert res_json.exit_code == 0, res_json.output
        payload = _assert_valid_json(res_json.stdout)
        assert key in payload


def test_env_ff_format_and_no_color(
    fake_clients: Any,
    league: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(league)

    monkeypatch.setenv("FF_FORMAT", "plain")
    res = runner.invoke(app, ["roster"])
    assert res.exit_code == 0, res.output
    _assert_plain_ascii(res.output)

    monkeypatch.setenv("FF_FORMAT", "json")
    res = runner.invoke(app, ["roster"])
    assert res.exit_code == 0, res.output
    payload = _assert_valid_json(res.stdout)
    assert "valuation" in payload

    monkeypatch.delenv("FF_FORMAT", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    res = runner.invoke(app, ["roster"])
    assert res.exit_code == 0, res.output
    assert not ANSI_RE.search(res.output)

    monkeypatch.delenv("NO_COLOR", raising=False)
    res = runner.invoke(app, ["--no-color", "roster"])
    assert res.exit_code == 0, res.output
    assert not ANSI_RE.search(res.output)


def test_json_mode_attaches_qa_when_ff_qa_summary(
    fake_clients: Any,
    league: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(league)
    monkeypatch.setenv("FF_QA", "summary")
    res = runner.invoke(app, ["--format", "json", "power"])
    assert res.exit_code == 0, res.output
    payload = _assert_valid_json(res.stdout)
    assert "valuations" in payload
    assert "qa" in payload
    assert payload["qa"]["command"] == "power"


def test_errors_route_to_stderr_in_json_mode(fake_clients: Any, league: Dict[str, Any]) -> None:
    _write_config(league)
    res = runner.invoke(app, ["--format", "json", "roster", "Nonexistent Team Name"])
    assert res.exit_code != 0
    assert res.stdout.strip() == ""
    err_payload = json.loads(res.stderr)
    assert "error" in err_payload
    assert "could not find" in err_payload["error"]


def test_invalid_format_option_fails_cleanly() -> None:
    res = runner.invoke(app, ["--format", "xml", "version"])
    assert res.exit_code != 0
    combined = res.stdout + res.stderr
    assert "--format must be rich, plain, or json" in combined


def test_setup_single_league_json_and_multi_league_guardrail(
    fake_clients: Any,
    league: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Single league succeeds in JSON mode
    res = runner.invoke(app, ["--format", "json", "setup", "alice"])
    assert res.exit_code == 0, res.output
    payload = _assert_valid_json(res.stdout)
    assert payload["config"]["league_id"] == "LG1"

    # Multi-league without --league-id or --league-index fails cleanly in JSON mode without prompting
    sc = cli_mod.SleeperClient()
    second_league = dict(league, league_id="LG2", name="Second Dynasty")
    monkeypatch.setattr(sc, "user_leagues", lambda uid, season: [league, second_league])
    monkeypatch.setattr(cli_mod, "SleeperClient", lambda: sc)

    res_multi = runner.invoke(app, ["--format", "json", "setup", "alice"])
    assert res_multi.exit_code != 0
    assert res_multi.stdout.strip() == ""
    err = json.loads(res_multi.stderr)
    assert "multiple leagues found" in err["error"].lower()
    assert "--league-id" in err["error"]


def test_ask_command_plain_and_json_and_empty_guardrail(
    fake_clients: Any,
    league: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(league)

    class _FakeRunner:
        def __init__(self, backend: str = "auto", ollama_model: str = "llama3.2") -> None:
            pass

        def run(self, prompt: str, system_prompt: str = "") -> str:
            return "# Answer\nStart **Bijan** — ±2 pts upside."

    monkeypatch.setattr(cli_mod, "TerminalRunner", _FakeRunner)

    res_plain = runner.invoke(app, ["--format", "plain", "ask", "who should I start?"])
    assert res_plain.exit_code == 0, res_plain.output
    _assert_plain_ascii(res_plain.output)
    assert "Bijan" in res_plain.output

    res_json = runner.invoke(app, ["--format", "json", "ask", "who should I start?"])
    assert res_json.exit_code == 0, res_json.output
    payload = _assert_valid_json(res_json.stdout)
    assert payload["query"] == "who should I start?"
    assert "Bijan" in payload["response"]

    # Empty query guardrail in JSON mode
    res_empty = runner.invoke(app, ["--format", "json", "ask", "   "])
    assert res_empty.exit_code != 0
    assert res_empty.stdout.strip() == ""
    err = json.loads(res_empty.stderr)
    assert "empty" in err["error"].lower()


# ---------------------------------------------------------------------------
# 4. `ff class` subcommands across plain and json
# ---------------------------------------------------------------------------


def _sample_espn_prospects() -> List[Prospect]:
    rows = [
        ("Jeremiah Smith", "WR", 1, "Ohio State"),
        ("Arch Manning", "QB", 2, "Texas"),
        ("Ryan Williams", "WR", 3, "Alabama"),
        ("Nate Frazier", "RB", 5, "Georgia"),
        ("Bryce Underwood", "QB", 6, "Michigan"),
        ("Cam Coleman", "WR", 8, "Auburn"),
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


def test_class_subcommands_plain_and_json(
    fake_clients: Any,
    league: Dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(league)
    espn_raw = _sample_espn_prospects()

    class _FakeProspectClient:
        def __init__(self, store: Any = None, espn_client: Any = None) -> None:
            self.store = store

        def fetch_raw(
            self,
            draft_year: int,
            *,
            source: str = "auto",
            fresh: bool = False,
            retries: bool = True,
            book: Any = None,
            players_meta: Any = None,
            dp_csv_text: Any = None,
        ) -> RawProspectBundle:
            st = self.store if self.store is not None else ProspectStore(draft_year)
            imp_raw: List[Prospect] = []
            imp_label = None
            if source in ("auto", "import"):
                loaded = st.load_imported_board()
                if loaded is not None:
                    imp_label, imp_raw = loaded
            return RawProspectBundle(
                espn_raw=list(espn_raw) if source in ("auto", "espn") else [],
                market_raw=[],
                import_raw=imp_raw,
                import_label=imp_label,
                warnings=[],
            )

    monkeypatch.setattr(class_cli_mod, "ProspectClient", _FakeProspectClient)

    # Seed an earlier snapshot so `class risers` has movement to compare
    st = ProspectStore(2027)
    st.record_snapshot(
        ProspectSnapshot(
            date="2026-03-01",
            draft_year=2027,
            format_key="sf",
            source="espn",
            source_label="ESPN",
            ranks={"jeremiah smith": 2, "arch manning": 1, "ryan williams": 4, "nate frazier": 3},
        )
    )

    for subcmd, expected_key in [
        (["class", "--year", "2027"], "draft_year"),
        (["class", "board", "--year", "2027"], "prospects"),
        (["class", "mock", "--year", "2027", "--rounds", "1"], "mock"),
        (["class", "pick", "1.01", "--year", "2027"], "outlooks"),
        (["class", "risers", "--year", "2027"], "risers"),
        (["class", "strategy", "--year", "2027"], "strategy"),
    ]:
        res_plain = runner.invoke(app, ["--format", "plain", *subcmd])
        assert res_plain.exit_code == 0, f"plain failed for {subcmd}: {res_plain.output}"
        _assert_plain_ascii(res_plain.output)

        res_json = runner.invoke(app, ["--format", "json", *subcmd])
        assert res_json.exit_code == 0, f"json failed for {subcmd}: {res_json.output}"
        payload = _assert_valid_json(res_json.stdout)
        assert expected_key in payload

    # Target add / list / remove in plain and json
    res_add = runner.invoke(app, ["--format", "json", "class", "target", "add", "Jeremiah Smith", "--year", "2027", "--note", "WR1"])
    assert res_add.exit_code == 0, res_add.output
    assert _assert_valid_json(res_add.stdout)["target"]["name"] == "Jeremiah Smith"

    res_list_plain = runner.invoke(app, ["--format", "plain", "class", "target", "list", "--year", "2027"])
    assert res_list_plain.exit_code == 0, res_list_plain.output
    _assert_plain_ascii(res_list_plain.output)
    assert "Jeremiah Smith" in res_list_plain.output

    res_list_json = runner.invoke(app, ["--format", "json", "class", "target", "list", "--year", "2027"])
    assert res_list_json.exit_code == 0, res_list_json.output
    assert len(_assert_valid_json(res_list_json.stdout)["targets"]) == 1

    res_rm = runner.invoke(app, ["--format", "json", "class", "target", "remove", "Jeremiah Smith", "--year", "2027"])
    assert res_rm.exit_code == 0, res_rm.output
    rm_payload = _assert_valid_json(res_rm.stdout)
    assert rm_payload["removed"] is True
    assert rm_payload["name"] == "Jeremiah Smith"

    # Import command in json and plain
    csv_file = tmp_path / "board.csv"
    csv_file.write_text("rank,name,position,school\n1,Arch Manning,QB,Texas\n2,Jeremiah Smith,WR,Ohio State\n", encoding="utf-8")

    res_imp_json = runner.invoke(app, ["--format", "json", "class", "import", str(csv_file), "--year", "2027"])
    assert res_imp_json.exit_code == 0, res_imp_json.output
    imp_payload = _assert_valid_json(res_imp_json.stdout)
    assert imp_payload["imported_count"] == 2

    res_imp_plain = runner.invoke(app, ["--format", "plain", "class", "import", str(csv_file), "--year", "2027"])
    assert res_imp_plain.exit_code == 0, res_imp_plain.output
    _assert_plain_ascii(res_imp_plain.output)
