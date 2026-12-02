"""CSV and JSON rookie board importer producing normalized Prospect models."""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from ff.contracts import Prospect
from ff.values.normalize import normalize_name

SkillPosition = Literal["QB", "RB", "WR", "TE"]

_POSITION_MAP: Dict[str, SkillPosition] = {
    "QB": "QB",
    "RB": "RB",
    "WR": "WR",
    "TE": "TE",
}

_NAME_KEYS = ("name", "player", "playername", "player_name", "full_name")
_POS_KEYS = ("pos", "position")
_RANK_KEYS = ("rank", "overall_rank", "rk", "imported_rank")
_COLLEGE_KEYS = ("college", "school")
_TIER_KEYS = ("tier",)
_VALUE_KEYS = ("value", "market_value")
_SLEEPER_ID_KEYS = ("sleeper_id",)
_ESPN_ID_KEYS = ("espn_id",)


def _first_value(row: Dict[str, Any], aliases: Tuple[str, ...]) -> Any:
    for key in aliases:
        if key in row:
            val = row[key]
            if val is not None and (not isinstance(val, str) or val.strip() != ""):
                return val
    return None


def _clean_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.upper() == "NA":
        return None
    return s


def _parse_int(val: Any, *, allow_zero: bool = False) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        parsed = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            return None
        parsed = int(round(val))
    elif isinstance(val, str):
        s = val.strip()
        if not s or s.upper() == "NA":
            return None
        try:
            num = float(s)
        except ValueError:
            return None
        if not math.isfinite(num):
            return None
        parsed = int(round(num))
    else:
        return None
    if parsed < 0 or (parsed == 0 and not allow_zero):
        return None
    return parsed


def _load_rows(path: Path) -> List[Any]:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                return list(csv.DictReader(handle))
        except (UnicodeDecodeError, csv.Error) as exc:
            raise ValueError(f"Invalid CSV in board file {path}: {exc}") from exc
    if suffix == ".json":
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"Invalid JSON in board file {path}: {exc}") from exc
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ("players", "prospects", "data"):
                items = payload.get(key)
                if isinstance(items, list):
                    return items
            raise ValueError(
                "JSON board object must contain a 'players', 'prospects', or 'data' list."
            )
        raise ValueError("JSON board must be a list or an object containing a list.")
    raise ValueError(f"Unsupported board file format: {path.suffix or '(none)'}")


def parse_board_file(
    path: Path, draft_year: int, label: Optional[str] = None
) -> Tuple[List[Prospect], int]:
    """Parse a CSV or JSON rookie board into normalized skill-position prospects.

    Returns `(prospects, skipped)` where `skipped` counts blank/invalid rows and
    non-fantasy positions (`EDGE`, `OT`, `CB`, etc.). Duplicate normalized player
    names are collapsed keeping the best (lowest) `imported_rank`.
    """
    board_path = Path(path)
    rows = _load_rows(board_path)
    source_label = label.strip() if label and label.strip() else board_path.stem

    skipped = 0
    dedup: Dict[str, Tuple[int, Prospect]] = {}

    for idx, raw_row in enumerate(rows):
        if not isinstance(raw_row, dict):
            skipped += 1
            continue

        row = {
            str(k).strip().lower().replace(" ", "_").replace("-", "_"): v
            for k, v in raw_row.items()
            if k is not None
        }
        name = _clean_str(_first_value(row, _NAME_KEYS)) or ""
        key = normalize_name(name)
        pos_raw = (_clean_str(_first_value(row, _POS_KEYS)) or "").upper()
        position = _POSITION_MAP.get(pos_raw)
        if not key or position is None:
            skipped += 1
            continue

        rank = _parse_int(_first_value(row, _RANK_KEYS))
        tier = _parse_int(_first_value(row, _TIER_KEYS)) or 1
        market_value = _parse_int(_first_value(row, _VALUE_KEYS), allow_zero=True)
        college = _clean_str(_first_value(row, _COLLEGE_KEYS))
        sleeper_id = _clean_str(_first_value(row, _SLEEPER_ID_KEYS))
        espn_id = _clean_str(_first_value(row, _ESPN_ID_KEYS))

        prospect = Prospect(
            prospect_key=key,
            name=name,
            position=position,
            draft_year=int(draft_year),
            espn_id=espn_id,
            sleeper_id=sleeper_id,
            college=college,
            market_value=market_value,
            imported_rank=rank,
            source="import",
            source_label=source_label,
            tier=tier,
        )

        if key not in dedup:
            dedup[key] = (idx, prospect)
        else:
            prev_idx, prev = dedup[key]
            if prospect.imported_rank is not None and (
                prev.imported_rank is None or prospect.imported_rank < prev.imported_rank
            ):
                dedup[key] = (prev_idx, prospect)

    ordered = sorted(
        dedup.values(),
        key=lambda item: (
            item[1].imported_rank if item[1].imported_rank is not None else sys.maxsize,
            item[0],
        ),
    )
    return [prospect for _, prospect in ordered], skipped
