"""Local state: where ff keeps its config + cache, and the saved-league config.

Everything lives under FF_HOME (default `./.ff`, gitignored). Nothing here is
machine-shared, so two checkouts never collide.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from ff.contracts import DraftOrderRules, Format
from ff.core.errors import ConfigError


def home() -> Path:
    """Root for all local ff state. Override with FF_HOME."""
    root = os.environ.get("FF_HOME")
    return Path(root).expanduser() if root else Path.cwd() / ".ff"


def cache_dir() -> Path:
    d = home() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return home() / "config.json"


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
        raise FileNotFoundError(
            "No league configured yet. Run `ff setup <sleeper-username>` first."
        )
    raw = p.read_text(encoding="utf-8")
    try:
        return Config.model_validate_json(raw)
    except (ValidationError, ValueError) as e:
        raise ConfigError(
            "config is corrupt or out of date. Run `ff setup <sleeper-username>` to rebuild it."
        ) from e


def keep_saved_settings(cfg: Config, path: Optional[Path] = None) -> Config:
    """Carry user preferences (and the same league's draft-order rules) over from
    the saved config, so re-running setup does not reset them."""
    p = path or _config_path()
    if not p.exists():
        return cfg
    try:
        old = load_config(p)
    except (ConfigError, ValueError, OSError):  # corrupt config is what setup is rebuilding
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

