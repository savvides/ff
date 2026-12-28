"""End-to-end tests for the typed FFError hierarchy and stderr/exit-code contract."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import responses
import typer

from _cli_runner import make_cli_runner
from ff import cli as ff_cli
from ff import offers as ff_offers
from ff.cli import app
from ff.contracts import Format
from ff.core.config import Config, keep_saved_settings, load_config, save_config
from ff.core.errors import (
    ConfigError,
    FFError,
    FilesystemError,
    ProviderError,
    RunnerError,
    UsageError,
)
from ff.qa.models import QACheck, QAInvariantError, QAReport
from ff.services.llm.runner import TerminalRunner
from ff.sleeper import detect_format

runner = make_cli_runner()


def test_error_hierarchy_and_exit_codes() -> None:
    assert issubclass(ConfigError, FFError)
    assert issubclass(ProviderError, FFError)
    assert issubclass(RunnerError, FFError)
    assert issubclass(FilesystemError, FFError)
    assert issubclass(UsageError, FFError)
    assert issubclass(QAInvariantError, FFError)

    assert FFError("base").exit_code == 1
    assert ConfigError("bad cfg").exit_code == 1
    assert ProviderError("bad json").exit_code == 1
    assert RunnerError("runner failed").exit_code == 1
    assert FilesystemError("read-only").exit_code == 1
    assert QAInvariantError("roster", ["boom"]).exit_code == 1
    assert UsageError("bad arg").exit_code == 2


def test_fail_writes_exclusively_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(typer.Exit) as exc:
        ff_cli._fail("something went wrong")
    assert exc.value.exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error" in captured.err
    assert "something went wrong" in captured.err


def test_load_config_corrupt_raises_config_error_and_keep_saved_settings_recovers(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{ invalid json", encoding="utf-8")

    with pytest.raises(ConfigError, match="corrupt"):
        load_config(cfg_path)

    fresh = Config(league_id="L1", season=2026)
    assert keep_saved_settings(fresh, cfg_path) == fresh


def test_corrupt_config_cli_writes_stderr_and_exits_1(fake_clients) -> None:
    from ff.core import config as cfgmod

    home = cfgmod.home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text("{ broken", encoding="utf-8")

    res = runner.invoke(app, ["power"])
    assert res.exit_code == 1
    assert res.stdout == ""
    assert "corrupt" in res.stderr
    assert "ff setup" in res.stderr


@responses.activate
def test_malformed_upstream_json_reports_provider_error_not_corrupt_config(league) -> None:
    import re

    save_config(
        Config(
            league_id="LG1",
            season=2026,
            name="Test Dynasty",
            format=detect_format(league),
            username="alice",
            user_id="userA",
        )
    )
    responses.add(
        responses.GET,
        "https://api.sleeper.app/v1/league/LG1",
        json=league,
        status=200,
    )
    responses.add(
        responses.GET,
        re.compile(r"https://api\.fantasycalc\.com/values/current.*"),
        body="<html>502 Bad Gateway</html>",
        status=200,
        content_type="text/html",
    )

    res = runner.invoke(app, ["power"])
    assert res.exit_code == 1
    assert res.stdout == ""
    assert "provider" in res.stderr.lower()
    assert "invalid json" in res.stderr.lower()
    assert "corrupt" not in res.stderr.lower()
    assert "ff setup" not in res.stderr.lower()


def test_readonly_ff_home_triggers_single_line_filesystem_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clients, league
) -> None:
    # Simulate an unwritable .ff directory (works even if running as root by patching atomic_write)
    ro_home = tmp_path / "readonly_ff"
    ro_home.mkdir()
    monkeypatch.setenv("FF_HOME", str(ro_home))
    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )
    save_config(cfg)

    def _deny_write(path: Path, text: str) -> Path:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr("ff.core.config.atomic_write", _deny_write)

    res = runner.invoke(app, ["config", "set-window", "contend"])
    assert res.exit_code == 1
    assert res.stdout == ""
    assert "filesystem error" in res.stderr.lower()
    assert "permission denied" in res.stderr.lower()
    assert "Traceback" not in res.stderr
    assert len([line for line in res.stderr.splitlines() if line.strip()]) == 1


def test_terminal_runner_subprocess_errors_hide_prompt_and_show_trimmed_stderr() -> None:
    secret_system = "SECRET_SYSTEM_PROMPT_DO_NOT_LEAK"
    secret_schema = "TOOL_SCHEMAS_PAYLOAD_DO_NOT_LEAK"
    long_stderr = "  fatal:   model quota exceeded\n" + ("x" * 500)

    with patch("shutil.which", return_value="/usr/bin/gemini"):
        tr = TerminalRunner(backend="gemini")

        err = subprocess.CalledProcessError(
            returncode=42,
            cmd=["gemini", "-p", f"{secret_system} {secret_schema}", "--approval-mode", "plan"],
            stderr=long_stderr,
        )
        with patch("subprocess.run", side_effect=err):
            with pytest.raises(RunnerError) as exc_info:
                tr.run("hello", system_prompt=f"{secret_system} {secret_schema}")

        msg = str(exc_info.value)
        assert "gemini" in msg
        assert "42" in msg
        assert "fatal: model quota exceeded" in msg
        assert msg.endswith("...")
        assert secret_system not in msg
        assert secret_schema not in msg
        assert exc_info.value.exit_code == 1

        timeout_err = subprocess.TimeoutExpired(
            cmd=["gemini", "-p", secret_system],
            timeout=120,
            stderr="still loading weights\n",
        )
        with patch("subprocess.run", side_effect=timeout_err):
            with pytest.raises(RunnerError) as timeout_info:
                tr.run("hello", system_prompt=secret_system)

        tmsg = str(timeout_info.value)
        assert "gemini" in tmsg
        assert "120" in tmsg
        assert "still loading weights" in tmsg
        assert secret_system not in tmsg


def test_ask_subprocess_failure_writes_clean_stderr_without_leaking_prompt() -> None:
    with patch("shutil.which", return_value="/usr/bin/claude"):
        err = subprocess.CalledProcessError(
            returncode=2,
            cmd=["claude", "-p", "--bare", "SYSTEM_PROMPT_LEAK TOOL_SCHEMAS"],
            stderr="authentication expired: run claude login\n",
        )
        with patch("subprocess.run", side_effect=err):
            res = runner.invoke(app, ["ask", "how is my team?", "--backend", "claude"])

    assert res.exit_code == 1
    assert res.stdout == ""
    assert "claude" in res.stderr
    assert "status 2" in res.stderr
    assert "authentication expired" in res.stderr
    assert "Available tools:" not in res.stderr
    assert "evaluate_trade" not in res.stderr


def test_ask_all_failure_branches_exit_nonzero() -> None:
    # 1. Missing username during setup_league -> UsageError (exit 2)
    with patch("ff.cli.TerminalRunner") as MockRunner:
        MockRunner.return_value.run.return_value = '{"tool": "setup_league", "kwargs": {}}'
        res = runner.invoke(app, ["ask", "setup my league"])
    assert res.exit_code == 2
    assert res.stdout == ""
    assert "username" in res.stderr.lower()

    # 2. Onboarding failure (onboard_user raises ValueError) -> exit 1
    with (
        patch("ff.cli.TerminalRunner") as MockRunner,
        patch("ff.cli.onboard_user", side_effect=ValueError("No Sleeper user found for 'ghost'")),
    ):
        MockRunner.return_value.run.return_value = '{"tool": "setup_league", "kwargs": {"username": "ghost"}}'
        res = runner.invoke(app, ["ask", "setup ghost"])
    assert res.exit_code == 1
    assert res.stdout == ""
    assert "No Sleeper user found" in res.stderr

    # 3. Unconfigured league when running a data tool -> ConfigError (exit 1)
    with patch("ff.cli.TerminalRunner") as MockRunner:
        MockRunner.return_value.run.return_value = '{"tool": "get_team_window", "kwargs": {}}'
        res = runner.invoke(app, ["ask", "am I contending?"])
    assert res.exit_code == 1
    assert res.stdout == ""
    assert "No league configured" in res.stderr


def test_qa_exits_1_after_rendering_scorecard_when_invariant_fails(
    fake_clients, league, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_config(
        Config(
            league_id="LG1",
            season=2026,
            name="Test Dynasty",
            format=detect_format(league),
            username="alice",
            user_id="userA",
        )
    )
    orig_run_qa = ff_cli.run_qa

    def _failing_run_qa(cmd: str, **kwargs):
        if cmd == "power":
            return QAReport.from_checks(
                "power",
                [QACheck(name="Synthetic Failure", passed=False, message="totals mismatch")],
            )
        return orig_run_qa(cmd, **kwargs)

    monkeypatch.setattr(ff_cli, "run_qa", _failing_run_qa)

    res = runner.invoke(app, ["qa"])
    assert res.exit_code == 1
    assert "QA Health Scorecard" in res.stdout
    assert "INVARIANT FAILURES DETECTED" in res.stdout


def test_qa_strict_mode_handled_cleanly_without_traceback(
    fake_clients, league, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_config(
        Config(
            league_id="LG1",
            season=2026,
            name="Test Dynasty",
            format=detect_format(league),
            username="alice",
            user_id="userA",
        )
    )
    monkeypatch.setenv("FF_QA", "strict")

    def _strict_boom(cmd: str, **kwargs):
        raise QAInvariantError(cmd, ["synthetic strict invariant failure"])

    monkeypatch.setattr(ff_cli, "run_qa", _strict_boom)

    res = runner.invoke(app, ["roster"])
    assert res.exit_code == 1
    assert not isinstance(res.exception, QAInvariantError)
    assert "synthetic strict invariant failure" in res.stderr
    assert "Traceback" not in res.stderr


def test_offers_unknown_to_manager_and_guarded_direct_execution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    league,
    rosters_raw,
    users_raw,
    players_meta,
    traded_picks,
    trending,
    book,
) -> None:
    from ff.values import ValueBook

    cfg = Config(
        league_id="LG1",
        season=2026,
        name="Test Dynasty",
        format=detect_format(league),
        username="alice",
        user_id="userA",
    )

    class _StubSleeper:
        def state(self, sport="nfl", *, fresh=False):
            return {"season": "2026", "previous_season": "2025"}

        def league(self, lid, *, fresh=False):
            return league

        def rosters(self, lid, *, fresh=False):
            return rosters_raw

        def league_users(self, lid):
            return users_raw

        def players(self, sport="nfl", *, fresh=False):
            return players_meta

        def trending(self, sport="nfl", kind="add", lookback_hours=24, limit=25):
            return trending

        def traded_picks(self, lid):
            return traded_picks

        def matchups(self, lid, week, *, ttl=0):
            return []

        def drafts(self, lid):
            return [
                {
                    "draft_id": "DR1",
                    "status": "complete",
                    "type": "linear",
                    "season": "2026",
                    "settings": {"teams": 3, "rounds": 2},
                }
            ]

    dp_map = {"7564": 9000, "8138": 8900}
    assets = [a.model_copy(update={"secondary_value": dp_map.get(a.id)}) for a in book.assets]
    dp_book = ValueBook(
        assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
    )

    class _StubVC:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, fmt, **kwargs):
            return dp_book

    monkeypatch.setattr(ff_offers, "load_config", lambda: cfg)
    monkeypatch.setattr(ff_offers, "SleeperClient", lambda *a, **k: _StubSleeper())
    monkeypatch.setattr(ff_offers, "ValuesClient", _StubVC)
    monkeypatch.setattr(ff_offers, "check_calculators", lambda *a, **k: [])

    # 1. Unknown --to manager via ff.offers.main -> exit 2 on stderr, clean stdout
    rc = ff_offers.main(["--sell", "Ja'Marr Chase", "--to", "Nonexistent Manager"])
    cap = capsys.readouterr()
    assert rc == 2
    assert cap.out == ""
    assert "no manager named Nonexistent Manager" in cap.err

    # 2. Unknown --to manager via `ff offers` CLI -> exit 2 on stderr, clean stdout
    res = runner.invoke(app, ["offers", "--sell", "Ja'Marr Chase", "--to", "Nonexistent Manager"])
    assert res.exit_code == 2
    assert res.stdout == ""
    assert "no manager named Nonexistent Manager" in res.stderr

    # 3. Direct module execution _run_cli catches ProviderError cleanly via _guard
    monkeypatch.setattr(
        ff_offers,
        "main",
        lambda argv=None: (_ for _ in ()).throw(ProviderError("upstream returned HTML")),
    )
    rc_guarded = ff_offers._run_cli(["--sell", "Ja'Marr Chase"])
    cap_guarded = capsys.readouterr()
    assert rc_guarded == 1
    assert cap_guarded.out == ""
    assert "upstream returned HTML" in cap_guarded.err


def test_python_m_ff_offers_invalid_market_stderr_and_exit_2(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["FF_HOME"] = str(tmp_path / ".ff")
    proc = subprocess.run(
        [sys.executable, "-m", "ff.offers", "--sell", "Ja'Marr Chase", "--market", "invalid"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "--market must be dp or ktc" in proc.stderr


def test_class_cli_delegates_fail_to_stderr() -> None:
    res = runner.invoke(app, ["class", "board", "--source", "bogus"])
    assert res.exit_code == 1
    assert res.stdout == ""
    assert "--source must be" in res.stderr
