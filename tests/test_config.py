from __future__ import annotations

from pathlib import Path

import pytest

from ff.core.config import (
    Config,
    cache_dir,
    config_exists,
    home,
    load_config,
    reset_legacy_notice,
    resolve_home,
    save_config,
)


def test_home_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "user_home"
    work_dir = tmp_path / "work"
    fake_home.mkdir()
    work_dir.mkdir()
    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.chdir(work_dir)

    resolved_path, source = resolve_home()
    assert resolved_path == fake_home / ".config" / "ff"
    assert source == "default ~/.config/ff"
    assert home() == fake_home / ".config" / "ff"


def test_home_xdg_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xdg_dir = tmp_path / "xdg"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    resolved_path, source = resolve_home()
    assert resolved_path == xdg_dir / "ff"
    assert source == "XDG_CONFIG_HOME"
    assert home() == xdg_dir / "ff"


def test_home_xdg_empty_falls_back_to_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "user_home"
    work_dir = tmp_path / "work"
    fake_home.mkdir()
    work_dir.mkdir()
    monkeypatch.setenv("FF_HOME", "   ")
    monkeypatch.setenv("XDG_CONFIG_HOME", "  ")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.chdir(work_dir)

    resolved_path, source = resolve_home()
    assert resolved_path == fake_home / ".config" / "ff"
    assert source == "default ~/.config/ff"


def test_home_custom_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FF_HOME", "/tmp/custom_ff_home")
    resolved_path, source = resolve_home()
    assert resolved_path == Path("/tmp/custom_ff_home")
    assert source == "FF_HOME"
    assert home() == Path("/tmp/custom_ff_home")


def test_home_expanduser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FF_HOME", "~/custom_ff_home")
    assert home() == Path("~/custom_ff_home").expanduser()


def test_home_ff_home_overrides_xdg_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work_dir = tmp_path / "work"
    legacy_cfg = work_dir / ".ff" / "config.json"
    save_config(Config(league_id="LEG", season=2026), path=legacy_cfg)

    custom_home = tmp_path / "custom"
    monkeypatch.setenv("FF_HOME", str(custom_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(work_dir)

    resolved_path, source = resolve_home()
    assert resolved_path == custom_home
    assert source == "FF_HOME"
    assert capsys.readouterr().err == ""


def test_home_legacy_fallback_and_stderr_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work_dir = tmp_path / "work"
    xdg_dir = tmp_path / "xdg"
    legacy_dir = work_dir / ".ff"
    legacy_cfg = legacy_dir / "config.json"
    save_config(Config(league_id="LEG1", season=2026), path=legacy_cfg)
    sentinel = legacy_dir / "keep_me.txt"
    sentinel.write_text("untouched", encoding="utf-8")

    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)
    reset_legacy_notice()

    resolved_path, source = resolve_home()
    assert resolved_path == legacy_dir
    assert source == "legacy ./.ff"
    err = capsys.readouterr().err
    assert str(legacy_dir) in err
    assert str(xdg_dir / "ff") in err
    assert "FF_HOME" in err

    # Second call in the same process should not spam stderr again.
    assert home() == legacy_dir
    assert capsys.readouterr().err == ""

    # Legacy files must remain untouched.
    assert legacy_cfg.exists()
    assert sentinel.read_text(encoding="utf-8") == "untouched"


def test_home_user_scoped_config_takes_precedence_over_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work_dir = tmp_path / "work"
    xdg_dir = tmp_path / "xdg"
    save_config(Config(league_id="LEG1", season=2026), path=work_dir / ".ff" / "config.json")
    save_config(Config(league_id="XDG1", season=2026), path=xdg_dir / "ff" / "config.json")

    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    resolved_path, source = resolve_home()
    assert resolved_path == xdg_dir / "ff"
    assert source == "XDG_CONFIG_HOME"
    assert load_config().league_id == "XDG1"
    assert capsys.readouterr().err == ""


def test_home_legacy_dir_without_config_does_not_activate_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "work"
    xdg_dir = tmp_path / "xdg"
    (work_dir / ".ff").mkdir(parents=True)

    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    resolved_path, source = resolve_home()
    assert resolved_path == xdg_dir / "ff"
    assert source == "XDG_CONFIG_HOME"


def test_load_config_missing_error_includes_path_source_and_ff_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg_dir = tmp_path / "xdg"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.delenv("FF_HOME", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.chdir(work_dir)

    with pytest.raises(FileNotFoundError) as exc_info:
        load_config()
    msg = str(exc_info.value)
    assert str(xdg_dir / "ff" / "config.json") in msg
    assert "XDG_CONFIG_HOME" in msg
    assert "ff setup" in msg
    assert "FF_HOME" in msg


def test_cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ff_home = tmp_path / ".ff"
    monkeypatch.setenv("FF_HOME", str(ff_home))

    d = cache_dir()
    assert d == ff_home / "cache"
    assert d.exists()
    assert d.is_dir()

    d2 = cache_dir()
    assert d2 == d
    assert d2.exists()


def test_config_exists(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    assert not config_exists(path=cfg_file)

    cfg = Config(league_id="123456", season=2026, llm_backend="gemini")
    save_config(cfg, path=cfg_file)

    assert config_exists(path=cfg_file)


def test_llm_config_defaults(tmp_path: Path) -> None:
    cfg = Config(league_id="123456", season=2026, llm_backend="gemini")
    assert cfg.llm_backend == "gemini"
    assert cfg.ollama_model == "llama3.2"

    cfg_file = tmp_path / "config.json"
    save_config(cfg, path=cfg_file)
    loaded = load_config(path=cfg_file)
    assert loaded.llm_backend == "gemini"


def test_save_config_atomic_and_utf8(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    cfg = Config(league_id="123456", season=2026, name="Dîckerson's Téam")
    saved_path = save_config(cfg, path=cfg_file)
    assert saved_path == cfg_file
    assert cfg_file.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    loaded = load_config(path=cfg_file)
    assert loaded.name == "Dîckerson's Téam"


def test_window_mode_config_default_round_trip_and_legacy(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    cfg = Config(league_id="123456", season=2026)
    assert cfg.window_mode == "auto"

    cfg.window_mode = "rebuild"
    save_config(cfg, path=cfg_file)
    assert load_config(path=cfg_file).window_mode == "rebuild"

    cfg_file.write_text('{"league_id": "123456", "season": 2026}', encoding="utf-8")
    assert load_config(path=cfg_file).window_mode == "auto"


def test_legacy_config_without_draft_order_defaults_cleanly(tmp_path: Path) -> None:
    p = tmp_path / "config.json"
    p.write_text('{"league_id": "123", "season": 2026}', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.draft_order.round1_mode == "reverse_standings"
    assert cfg.draft_order.lottery_weights == [20, 17, 14, 11, 8, 5]

