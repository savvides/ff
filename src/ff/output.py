"""Shared output pipeline supporting rich, plain (ASCII), and json modes.

Controls output format (`--format rich|plain|json` or `FF_FORMAT`), color
stripping (`--no-color` or `NO_COLOR`), accessible plain-text rendering
(WCAG 2.2 SC 1.3.1 / SC 1.1.1), and Pydantic v2 JSON serialization.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Literal, Optional, Sequence, TextIO, Tuple, Union

from pydantic import BaseModel
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import render as render_markup
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

OutputFormat = Literal["rich", "plain", "json"]
VALID_FORMATS: Tuple[OutputFormat, ...] = ("rich", "plain", "json")

_GLYPH_MAP: Tuple[Tuple[str, str], ...] = (
    ("\u26a0", "WARNING:"),  # ⚠
    ("\u2714", "PASS:"),     # ✔
    ("\u2716", "FAIL:"),     # ✖
    ("\u2022", "-"),         # •
    ("\u2014", "--"),        # —
    ("\u2013", "-"),         # –
    ("\u00b1", "+/-"),       # ±
    ("\u2019", "'"),         # ’
    ("\u2018", "'"),         # ‘
    ("\u201c", '"'),         # “
    ("\u201d", '"'),         # ”
    ("\u2026", "..."),       # …
)


@dataclass
class OutputContext:
    """Active output configuration for the current CLI invocation."""

    format: OutputFormat = "rich"
    no_color: bool = False


_configured_context: Optional[OutputContext] = None


def resolve_format(fmt: Optional[str] = None) -> OutputFormat:
    """Resolve and validate the output format from argument or FF_FORMAT."""
    raw = fmt if fmt is not None else os.getenv("FF_FORMAT")
    if raw is None or not str(raw).strip():
        return "rich"
    clean = str(raw).strip().lower()
    if clean == "rich":
        return "rich"
    if clean == "plain":
        return "plain"
    if clean == "json":
        return "json"
    raise ValueError(f"--format must be rich, plain, or json (got '{raw}').")


def resolve_no_color(no_color: bool = False) -> bool:
    """Honor --no-color flag and NO_COLOR environment variable (no-color.org)."""
    if no_color:
        return True
    env_val = os.getenv("NO_COLOR")
    return bool(env_val is not None and env_val != "")


def configure_output(
    fmt: Optional[str] = None,
    no_color: bool = False,
) -> OutputContext:
    """Configure the active output context for the current CLI invocation."""
    global _configured_context
    resolved_fmt = resolve_format(fmt)
    resolved_no_color = resolve_no_color(no_color) or (resolved_fmt in ("plain", "json"))
    _configured_context = OutputContext(format=resolved_fmt, no_color=resolved_no_color)
    return _configured_context


def reset_output() -> None:
    """Clear explicit output configuration so env vars / defaults apply fresh."""
    global _configured_context
    _configured_context = None


def get_output_context() -> OutputContext:
    """Return the active OutputContext, falling back to env vars if unconfigured."""
    if _configured_context is not None:
        return _configured_context
    try:
        resolved_fmt = resolve_format(None)
    except ValueError:
        resolved_fmt = "rich"
    resolved_no_color = resolve_no_color(False) or (resolved_fmt in ("plain", "json"))
    return OutputContext(format=resolved_fmt, no_color=resolved_no_color)


def get_output_format() -> OutputFormat:
    return get_output_context().format


def is_json() -> bool:
    return get_output_format() == "json"


def is_plain() -> bool:
    return get_output_format() == "plain"


def is_rich() -> bool:
    return get_output_format() == "rich"


def is_no_color() -> bool:
    return get_output_context().no_color


def get_console(console: Optional[Console] = None) -> Console:
    """Return a Rich Console configured for the active output context.

    Preserves recording/custom consoles passed by tests while ensuring
    `no_color` and `plain` modes never emit ANSI escape sequences.
    """
    ctx = get_output_context()
    if console is None:
        try:
            import ff.cli as cli_mod

            console = cli_mod.console
        except Exception:
            console = Console()

    if not ctx.no_color and ctx.format == "rich":
        return console

    if console.record:
        # Preserve the test's recording buffer while disabling color/highlighting.
        console.no_color = True
        console._color_system = None
        console._highlight = False
        return console

    width = console._width  # preserve explicit width if set (e.g. monkeypatched width=200)
    return Console(
        no_color=True,
        color_system=None,
        highlight=False,
        soft_wrap=(ctx.format == "plain"),
        width=width,
    )


def get_error_console() -> Console:
    """Return a stderr Console respecting the active output context."""
    ctx = get_output_context()
    if ctx.no_color or ctx.format != "rich":
        return Console(
            stderr=True,
            no_color=True,
            color_system=None,
            highlight=False,
            soft_wrap=(ctx.format == "plain"),
        )
    return Console(stderr=True)


def sanitize_plain(text: Any, *, markup: bool = True) -> str:
    """Convert Rich Text/markup to pure ASCII with accessible text alternatives."""
    if isinstance(text, Text):
        raw = text.plain
    else:
        s = str(text)
        if markup:
            try:
                raw = render_markup(s).plain
            except Exception:
                raw = s
        else:
            raw = s

    for glyph, replacement in _GLYPH_MAP:
        if glyph in raw:
            raw = raw.replace(glyph, replacement)

    # Guarantee pure ASCII output in plain mode (no Unicode box-drawing or stray symbols).
    return raw.encode("ascii", "replace").decode("ascii")


def render_line(
    text: Any,
    *,
    style: Optional[str] = None,
    markup: bool = True,
    console: Optional[Console] = None,
) -> None:
    """Render a single text line (or multi-line string) respecting output mode."""
    if is_json():
        return
    con = get_console(console)
    if is_plain():
        plain = sanitize_plain(text, markup=markup)
        con.print(plain, markup=False, highlight=False)
        return
    if style is not None:
        con.print(text, style=style, markup=markup)
    else:
        con.print(text, markup=markup)


def render_panel(
    body: Any,
    *,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    border_style: Optional[str] = None,
    fit: bool = True,
    console: Optional[Console] = None,
) -> None:
    """Render a summary panel in rich mode or a borderless linear section in plain mode."""
    if is_json():
        return
    con = get_console(console)
    if is_plain():
        if title:
            clean_title = sanitize_plain(title)
            con.print(f"== {clean_title} ==", markup=False, highlight=False)
        clean_body = sanitize_plain(body)
        for line in clean_body.splitlines():
            con.print(line, markup=False, highlight=False)
        if subtitle:
            con.print(f"({sanitize_plain(subtitle)})", markup=False, highlight=False)
        return

    kwargs: Dict[str, Any] = {}
    if title is not None:
        kwargs["title"] = title
    if subtitle is not None:
        kwargs["subtitle"] = subtitle
    if border_style is not None:
        kwargs["border_style"] = border_style
    panel = Panel.fit(body, **kwargs) if fit else Panel(body, **kwargs)
    con.print(panel)


ColumnSpec = Union[str, Tuple[str, str], Dict[str, Any]]


def _col_header(col: ColumnSpec) -> str:
    if isinstance(col, str):
        return col
    if isinstance(col, tuple):
        return col[0]
    return str(col.get("header", ""))


def render_table(
    title: Optional[str],
    columns: Sequence[ColumnSpec],
    rows: Iterable[Sequence[Any]],
    *,
    show_edge: bool = True,
    title_justify: Optional[Literal["default", "left", "center", "right", "full"]] = None,
    markup_cells: bool = True,
    console: Optional[Console] = None,
) -> None:
    """Render tabular data as a Rich Table in rich mode or delimited rows in plain mode."""
    if is_json():
        return
    con = get_console(console)
    row_list = list(rows)
    if is_plain():
        if title:
            con.print(f"== {sanitize_plain(title)} ==", markup=False, highlight=False)
        headers = [sanitize_plain(_col_header(c)) for c in columns]
        con.print(" | ".join(headers), markup=False, highlight=False)
        for row in row_list:
            cells = [
                " ".join(sanitize_plain(cell, markup=markup_cells).splitlines())
                for cell in row
            ]
            con.print(" | ".join(cells), markup=False, highlight=False)
        return

    tbl_kwargs: Dict[str, Any] = {"show_edge": show_edge}
    if title is not None:
        tbl_kwargs["title"] = title if markup_cells else Text(title)
    if title_justify is not None:
        tbl_kwargs["title_justify"] = title_justify
    table = Table(**tbl_kwargs)
    for col in columns:
        if isinstance(col, str):
            table.add_column(col)
        elif isinstance(col, tuple):
            header, justify = col
            table.add_column(header, justify=justify)  # type: ignore[arg-type]
        else:
            header = str(col["header"])
            col_kwargs = {k: v for k, v in col.items() if k != "header"}
            table.add_column(header, **col_kwargs)
    for row in row_list:
        if markup_cells:
            table.add_row(*row)
        else:
            table.add_row(*(cell if isinstance(cell, Text) else Text(str(cell)) for cell in row))
    con.print(table)


def render_markdown(text: str, *, console: Optional[Console] = None) -> None:
    """Render Markdown text in rich mode or pure ASCII lines in plain mode."""
    if is_json():
        return
    con = get_console(console)
    if is_plain():
        con.print(sanitize_plain(text, markup=False), markup=False, highlight=False)
        return
    con.print(Markdown(text))


def serialize_value(obj: Any) -> Any:
    """Recursively convert Pydantic models, dataclasses, Paths, and dates to JSON-safe primitives."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: serialize_value(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): serialize_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [serialize_value(v) for v in obj]
    return str(obj)


def emit_json(
    data: Any,
    *,
    qa_report: Optional[Any] = None,
    stream: Optional[TextIO] = None,
) -> None:
    """Emit a single valid JSON document to stdout (or `stream`).

    When `qa_report` is provided and QA reporting is active (`FF_QA != off`) or
    the report failed, attaches `"qa"` to top-level dict payloads.
    """
    payload = serialize_value(data)
    if qa_report is not None:
        from ff.qa.engine import get_qa_mode

        qa_mode = get_qa_mode()
        passed = getattr(qa_report, "passed", True)
        if qa_mode != "off" or not passed:
            serialized_qa = serialize_value(qa_report)
            if isinstance(payload, dict):
                payload["qa"] = serialized_qa
            else:
                payload = {"data": payload, "qa": serialized_qa}
    target = stream if stream is not None else sys.stdout
    target.write(json.dumps(payload, indent=2) + "\n")
    target.flush()


def emit_error(msg: str, *, console: Optional[Console] = None) -> None:
    """Emit an error message respecting the active output format.

    In `json` mode, writes a structured JSON error object to stderr so stdout
    remains valid/clean JSON.
    """
    if is_json():
        sys.stderr.write(json.dumps({"error": msg}) + "\n")
        sys.stderr.flush()
        return
    if is_plain():
        con = get_console(console)
        con.print(f"error: {sanitize_plain(msg, markup=False)}", markup=False, highlight=False)
        return
    con = get_console(console)
    con.print(f"[bold red]error[/] {msg}")
