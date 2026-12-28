"""Cross-version Typer CliRunner helper for Python 3.9 (Click 8.1) and 3.10+ (Typer 0.27+)."""

from __future__ import annotations

import inspect
from typing import Any

from typer.testing import CliRunner


class _CompatResult:
    """Wrap Click 8.1 Result so .stdout/.stderr stay separate while .output combines both."""

    def __init__(self, result: Any) -> None:
        self._result = result

    @property
    def output(self) -> str:
        return f"{self._result.stdout}{self._result.stderr}"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._result, name)


class _SeparateStderrCliRunner(CliRunner):
    """Click 8.1 CliRunner configured with mix_stderr=False and Typer 0.27-compatible .output."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("mix_stderr", False)
        super().__init__(**kwargs)

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        return _CompatResult(super().invoke(*args, **kwargs))


def make_cli_runner(**kwargs: Any) -> CliRunner:
    """Return a CliRunner that always captures stderr separately on Click 8.1 and Typer 0.27+."""
    if "mix_stderr" in inspect.signature(CliRunner.__init__).parameters:
        return _SeparateStderrCliRunner(**kwargs)
    return CliRunner(**kwargs)
