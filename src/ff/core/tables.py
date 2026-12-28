"""Responsive Rich table renderer that adapts to terminal width.

Implements three width tiers so wide tables never truncate cells with ellipses
or silently drop characters (aligned with WCAG 2.2 SC 1.4.10 Reflow / F102):

- ``console.width >= 100``: standard Rich ``Table`` with ``overflow="fold"``.
- ``80 <= console.width < 100``: compact Rich ``Table`` (``collapse_padding=True``,
  ``pad_edge=False``, ``overflow="fold"``) when the minimum column widths fit,
  falling back to stacked key-value record cards otherwise.
- ``console.width < 80``: stacked key-value record cards with a bold primary
  title line and labeled ``header: value`` lines using ``overflow="fold"``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional, Sequence

from rich.console import Console, JustifyMethod
from rich.markup import MarkupError
from rich.table import Table
from rich.text import Text

WIDE_WIDTH = 100
COMPACT_MIN_WIDTH = 80

LayoutMode = Literal["table", "compact_table", "cards"]


@dataclass(frozen=True)
class ColumnDef:
    """Declarative column specification for responsive table rendering."""

    header: str
    justify: JustifyMethod = "left"
    no_wrap: bool = False
    min_width: Optional[int] = None
    primary: bool = False


def _markup_to_text(value: str) -> Text:
    """Parse Rich markup safely, falling back to plain text if markup is invalid."""
    try:
        return Text.from_markup(value)
    except MarkupError:
        return Text(value)


def _plain_cell_len(value: str) -> int:
    """Visible terminal cell width of a string, ignoring Rich markup tags."""
    return _markup_to_text(value).cell_len


def _column_max_cell_len(rows: Sequence[Sequence[str]], col_idx: int) -> int:
    """Longest visible cell length in a given column across all rows."""
    max_len = 0
    for row in rows:
        cell_len = _plain_cell_len(str(row[col_idx]))
        if cell_len > max_len:
            max_len = cell_len
    return max_len


def _compact_required_width(
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
) -> int:
    """Minimum terminal width needed for a compact table without losing digits.

    With ``collapse_padding=True`` and ``pad_edge=False`` on a boxed Rich table,
    borders and collapsed column separators consume ``2 * len(columns)`` cells
    (``N + 1`` vertical borders + ``N - 1`` single-space separators).
    """
    if not columns:
        return 0
    chrome = 2 * len(columns)
    total = chrome
    for idx, col in enumerate(columns):
        base_min = col.min_width if col.min_width is not None else _plain_cell_len(col.header)
        effective = max(1, base_min)
        if col.no_wrap:
            effective = max(effective, _plain_cell_len(col.header), _column_max_cell_len(rows, idx))
        total += effective
    return total


def _can_honor_no_wrap(
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
    width: int,
    *,
    compact: bool,
) -> bool:
    """Return True if honoring ``no_wrap=True`` columns cannot cause Rich to crop cells."""
    chrome = 2 * len(columns) if compact else (3 * len(columns) + 1)
    required = chrome
    for idx, col in enumerate(columns):
        if col.no_wrap:
            required += max(
                col.min_width or 1,
                _plain_cell_len(col.header),
                _column_max_cell_len(rows, idx),
            )
        else:
            required += max(1, col.min_width or 1)
    return required <= width


def select_layout(
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
    width: int,
) -> LayoutMode:
    """Choose the layout tier for the given columns, rows, and console width."""
    if width >= WIDE_WIDTH:
        return "table"
    if width >= COMPACT_MIN_WIDTH and _compact_required_width(columns, rows) <= width:
        return "compact_table"
    return "cards"


def build_rich_table(
    title: Optional[str],
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
    *,
    compact: bool = False,
    width: Optional[int] = None,
) -> Table:
    """Build a Rich ``Table`` configured with ``overflow='fold'`` on all columns."""
    table = Table(
        title=title,
        collapse_padding=compact,
        pad_edge=not compact,
    )
    allow_no_wrap = (
        True
        if width is None
        else _can_honor_no_wrap(columns, rows, width, compact=compact)
    )
    for col in columns:
        table.add_column(
            col.header,
            justify=col.justify,
            no_wrap=col.no_wrap if allow_no_wrap else False,
            min_width=col.min_width,
            overflow="fold",
        )
    for row in rows:
        if len(row) != len(columns):
            raise ValueError(
                f"Row has {len(row)} values but table defines {len(columns)} columns."
            )
        table.add_row(*(str(cell) for cell in row))
    return table


def _primary_column_index(columns: Sequence[ColumnDef]) -> int:
    """Return the index of the primary card title column (defaults to 0)."""
    for idx, col in enumerate(columns):
        if col.primary:
            return idx
    return 0


def _render_cards(
    console: Console,
    title: Optional[str],
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
) -> None:
    """Render rows as borderless stacked key-value record cards."""
    if title:
        title_text = _markup_to_text(title)
        title_text.stylize("bold")
        console.print(title_text, overflow="fold")

    primary_idx = _primary_column_index(columns)
    primary_col = columns[primary_idx]

    for row_idx, row in enumerate(rows):
        if len(row) != len(columns):
            raise ValueError(
                f"Row has {len(row)} values but table defines {len(columns)} columns."
            )
        if row_idx > 0 or title:
            console.print()

        primary_line = Text(f"{primary_col.header}: ", style="bold")
        primary_val = _markup_to_text(str(row[primary_idx]))
        primary_val.stylize("bold")
        primary_line.append_text(primary_val)
        console.print(primary_line, overflow="fold")

        for col_idx, col in enumerate(columns):
            if col_idx == primary_idx:
                continue
            field_line = Text(f"  {col.header}: ")
            field_line.append_text(_markup_to_text(str(row[col_idx])))
            console.print(field_line, overflow="fold")


def render_responsive_table(
    console: Console,
    title: Optional[str],
    columns: Sequence[ColumnDef],
    rows: Sequence[Sequence[str]],
) -> None:
    """Render tabular data using the best layout for ``console.width``."""
    if not columns:
        return
    width = console.width
    layout = select_layout(columns, rows, width)
    if layout == "cards":
        _render_cards(console, title, columns, rows)
        return
    table = build_rich_table(
        title,
        columns,
        rows,
        compact=(layout == "compact_table"),
        width=width,
    )
    console.print(table)
