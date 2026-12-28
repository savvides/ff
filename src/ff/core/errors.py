"""Typed exception hierarchy and exit-code contract for ff CLI failures."""

from __future__ import annotations

from typing import Optional


class FFError(Exception):
    """Base error for expected ff failures with a deterministic CLI exit code."""

    exit_code: int = 1

    def __init__(self, message: str, *, exit_code: Optional[int] = None) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


class ConfigError(FFError):
    """Missing, corrupt, or invalid local ff configuration."""

    exit_code: int = 1


class ProviderError(FFError):
    """Upstream data provider returned an unreadable or invalid response."""

    exit_code: int = 1


class RunnerError(FFError):
    """Local terminal LLM runner failed, timed out, or was unavailable."""

    exit_code: int = 1

    def __init__(
        self,
        message: str,
        *,
        backend: Optional[str] = None,
        returncode: Optional[int] = None,
        stderr: str = "",
        exit_code: Optional[int] = None,
    ) -> None:
        super().__init__(message, exit_code=exit_code)
        self.backend = backend
        self.returncode = returncode
        self.stderr = stderr


class FilesystemError(FFError):
    """Local state directory or file could not be read or written."""

    exit_code: int = 1


class UsageError(FFError):
    """Invalid user arguments, flags, or missing target assets/managers."""

    exit_code: int = 2
