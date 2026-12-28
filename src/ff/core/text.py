"""Terminal text sanitization helpers for untrusted remote and imported strings."""

from __future__ import annotations

import re

# Match ANSI/VT escape sequences in priority order so multi-byte string-terminated
# sequences (OSC, DCS, SOS, PM, APC) are consumed completely before CSI or
# single-byte ESC sequences.
_ESCAPE_SEQ_RE = re.compile(
    r"(?:"
    r"\x1b\][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"  # 7-bit OSC (BEL / ST / C1 ST)
    r"|\x9d[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"   # 8-bit C1 OSC
    r"|\x1b[PX^_].*?(?:\x1b\\|\x9c)"               # 7-bit DCS / SOS / PM / APC
    r"|[\x90\x98\x9e\x9f].*?(?:\x1b\\|\x9c)"       # 8-bit C1 DCS / SOS / PM / APC
    r"|\x1b\[[0-?]*[ -/]*[@-~]"                    # 7-bit CSI
    r"|\x9b[0-?]*[ -/]*[@-~]"                      # 8-bit C1 CSI
    r"|\x1b[ -/]*[0-~]"                            # Single-byte / nF ESC sequences
    r")",
    re.DOTALL,
)

# Remaining C0 (0x00-0x1F), DEL (0x7F), and C1 (0x80-0x9F) control characters.
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CTRL_KEEP_NEWLINES_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize_terminal_text(value: str, *, allow_newlines: bool = False) -> str:
    """Strip ANSI/OSC/DCS/APC/PM/SOS escape sequences and unsafe control characters.

    Pure and idempotent. Preserves printable ASCII and UTF-8 Unicode characters.
    When ``allow_newlines`` is True, ``\\n`` and ``\\t`` are preserved while all
    other C0/C1 control characters and escape sequences are removed.
    """
    if not value:
        return value
    cleaned = _ESCAPE_SEQ_RE.sub("", value)
    ctrl_re = _CTRL_KEEP_NEWLINES_RE if allow_newlines else _CTRL_ALL_RE
    return ctrl_re.sub("", cleaned)
