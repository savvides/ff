"""Local state: where ff keeps its config + cache, and the saved-league config.

State resolves in strict order:
1. ``FF_HOME`` (expanded with ``expanduser()``) when set and non-empty.
2. Legacy ``./.ff`` when the user-scoped directory has no ``config.json`` and
   ``./.ff/config.json`` exists (with a one-time stderr migration hint).
3. ``$XDG_CONFIG_HOME/ff`` when ``XDG_CONFIG_HOME`` is set and non-empty, or
   ``~/.config/ff`` otherwise.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field

from ff.contracts import DraftOrderRules, Format

HomeSource = Literal["FF_HOME", "legacy ./.ff", "XDG_CONFIG_HOME", "default ~/.config/ff"]

_WARNED_LEGACY_PATHS: Set[Tuple[Path, Path]] = set()


def reset_legacy_notice() -> None:
    """Clear process-level deduplication for the legacy ./.ff fallback notice."""
    _WARNED_LEGACY_PATHS.clear()


def _user_scoped_home() -> Tuple[Path, HomeSource]:
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "ff", "XDG_CONFIG_HOME"
    return Path.home() / ".config" / "ff", "default ~/.config/ff"


def resolve_home(*, warn: bool = True) -> Tuple[Path, HomeSource]:
    """Resolve the ff state directory and return ``(path, source_label)``."""
    root = (os.environ.get("FF_HOME") or "").strip()
    if root:
        return Path(root).expanduser(), "FF_HOME"

    user_home, user_source = _user_scoped_home()
    legacy_home = Path.cwd() / ".ff"
    if not (user_home / "config.json").exists() and (legacy_home / "config.json").exists():
        if warn:
            key = (legacy_home.resolve(), user_home)
            if key not in _WARNED_LEGACY_PATHS:
                _WARNED_LEGACY_PATHS.add(key)
                sys.stderr.write(
                    f"note: using legacy state in {legacy_home}. "
                    f"Move it to {user_home} or export FF_HOME={legacy_home}.\n"
                )
                sys.stderr.flush()
        return legacy_home, "legacy ./.ff"

    return user_home, user_source


def home() -> Path:
    """Root for all local ff state. Override with FF_HOME."""
    path, _ = resolve_home()
    return path


def cache_dir() -> Path:
    d = home() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return home() / "config.json"


def missing_config_message(path: Optional[Path] = None) -> str:
    """Build an actionable missing-config error message with path and FF_HOME guidance."""
    if path is not None:
        return (
            f"No league configured yet (checked {path}). "
            "Run `ff setup <sleeper-username>` first, or set FF_HOME to point to an existing state directory."
        )
    checked = _config_path()
    _, source = resolve_home(warn=False)
    return (
        f"No league configured yet (checked {checked}, resolved via {source}). "
        "Run `ff setup <sleeper-username>` first, or set FF_HOME to point to an existing state directory."
    )


class Config(BaseModel):
    """The saved league. Written once by `ff setup`, read by every command."""

    league_id: str
    season: int
    name: str = ""
    format: Format = Format()
    username: Optional[str] = None
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    league_name: Optional[str] = None
    # Ask backend: terminal runners (agy, gemini, claude, ollama) or auto.
    llm_backend: str = "auto"  # "auto" | "agy" | "gemini" | "claude" | "ollama"
    ollama_model: str = "llama3.2"
    window_mode: str = "auto"  # "auto" | "contend" | "rebuild"
    decisions_mode: Literal["auto", "off"] = "auto"
    decisions_model: str = "gemini-decision-1"
    draft_order: DraftOrderRules = Field(default_factory=DraftOrderRules)


def load_config(path: Optional[Path] = None) -> Config:
    p = path or _config_path()
    if not p.exists():
        raise FileNotFoundError(missing_config_message(path))
    return Config.model_validate_json(p.read_text(encoding="utf-8"))


def keep_saved_settings(cfg: Config, path: Optional[Path] = None) -> Config:
    """Carry user preferences (and the same league's draft-order rules) over from
    the saved config, so re-running setup does not reset them."""
    p = path or _config_path()
    if not p.exists():
        return cfg
    try:
        old = load_config(p)
    except (ValueError, OSError):  # corrupt config is what setup is rebuilding
        return cfg
    keep = {k: getattr(old, k) for k in
            ("llm_backend", "ollama_model", "window_mode", "decisions_mode", "decisions_model")}
    if old.league_id == cfg.league_id:
        keep["draft_order"] = old.draft_order
    return cfg.model_copy(update=keep)


def atomic_write(path: Path, text: str) -> Path:
    """Write via a temp file + os.replace so a crash mid-write never leaves a
    truncated file; the pid+thread temp name keeps concurrent writers apart."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def save_config(cfg: Config, path: Optional[Path] = None) -> Path:
    return atomic_write(path or _config_path(), cfg.model_dump_json(indent=2))


def config_exists(path: Optional[Path] = None) -> bool:
    p = path or _config_path()
    return p.exists()

