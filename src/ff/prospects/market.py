"""Spring market rookie detection from ValueBook, Sleeper metadata, and DynastyProcess CSV."""

from __future__ import annotations

import csv
import io
import math
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from ff.contracts import Asset, Format, Prospect
from ff.prospects.espn import clean_str, format_height_value, format_weight_value
from ff.values import ValueBook
from ff.values.normalize import normalize_name

SkillPosition = Literal["QB", "RB", "WR", "TE"]

_POSITION_MAP: Dict[str, SkillPosition] = {
    "QB": "QB",
    "RB": "RB",
    "WR": "WR",
    "TE": "TE",
}


def _parse_year(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        yr = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            return None
        yr = int(round(val))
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
        yr = int(round(num))
    else:
        return None
    return yr if 1900 <= yr <= 2100 else None


def _clean_team(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip().upper()
    if not s or s in ("NA", "NONE", "FA"):
        return None
    return s


def _sleeper_year(meta: Dict[str, Any]) -> Optional[int]:
    inner = meta.get("metadata")
    candidates = [
        meta.get("draft_year"),
        meta.get("rookie_year"),
        inner.get("rookie_year") if isinstance(inner, dict) else None,
        inner.get("draft_year") if isinstance(inner, dict) else None,
    ]
    for raw in candidates:
        yr = _parse_year(raw)
        if yr is not None:
            return yr
    return None


def _sleeper_name(meta: Dict[str, Any]) -> str:
    full = clean_str(meta.get("full_name"))
    if full:
        return full
    first = clean_str(meta.get("first_name")) or ""
    last = clean_str(meta.get("last_name")) or ""
    return f"{first} {last}".strip()


def _parse_dp_rows(
    dp_csv_text: Optional[str],
    draft_year: int,
    *,
    is_superflex: bool,
) -> Tuple[Dict[str, Set[int]], Dict[str, Dict[str, Any]]]:
    """Return `(all_dp_years_by_key, matching_year_rows_by_key)` from DynastyProcess CSV."""
    dp_years: Dict[str, Set[int]] = {}
    matching: Dict[str, Dict[str, Any]] = {}
    if not dp_csv_text or not dp_csv_text.strip():
        return dp_years, matching

    val_col = "value_2qb" if is_superflex else "value_1qb"
    for row in csv.DictReader(io.StringIO(dp_csv_text)):
        pos_raw = (row.get("pos") or "").strip().upper()
        position = _POSITION_MAP.get(pos_raw)
        if position is None:
            continue
        name = clean_str(row.get("player")) or ""
        key = normalize_name(name)
        if not key:
            continue

        yr = _parse_year(row.get("draft_year"))
        if yr is not None:
            dp_years.setdefault(key, set()).add(yr)
        if yr != int(draft_year):
            continue

        raw_val = (row.get(val_col) or "").strip()
        dp_val: Optional[int] = None
        if raw_val and raw_val.upper() != "NA":
            try:
                num = float(raw_val)
                if math.isfinite(num):
                    dp_val = max(0, int(round(num)))
            except (ValueError, TypeError):
                dp_val = None

        team = _clean_team(row.get("team"))
        prev = matching.get(key)
        if prev is None or (dp_val is not None and (prev["dp_val"] is None or dp_val > prev["dp_val"])):
            matching[key] = {
                "name": name,
                "position": position,
                "dp_val": dp_val,
                "team": team,
            }

    return dp_years, matching


def _index_players_meta(
    players_meta: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[str, Dict[str, Any]]]]:
    by_id: Dict[str, Dict[str, Any]] = {}
    by_key: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    if not players_meta:
        return by_id, by_key

    ambiguous: set[str] = set()
    for pid, meta in players_meta.items():
        if not isinstance(meta, dict):
            continue
        pid_str = str(pid)
        by_id[pid_str] = meta
        pos = (meta.get("position") or "").strip().upper()
        if pos not in _POSITION_MAP:
            continue
        key = normalize_name(_sleeper_name(meta))
        if not key:
            continue
        if key in ambiguous:
            continue
        if key in by_key:
            ambiguous.add(key)
            by_key.pop(key, None)
        else:
            by_key[key] = (pid_str, meta)
    return by_id, by_key


def _meta_matches(
    meta: Dict[str, Any],
    key: str,
    *,
    expected_pos: Optional[str] = None,
) -> bool:
    if normalize_name(_sleeper_name(meta)) != key:
        return False
    meta_pos = (meta.get("position") or "").strip().upper()
    if expected_pos and meta_pos and meta_pos != expected_pos.upper():
        return False
    return True


def _meta_contradicts_draft_year(meta: Dict[str, Any], draft_year: int) -> bool:
    years_exp = meta.get("years_exp")
    if years_exp is not None and years_exp != 0:
        return True
    meta_year = _sleeper_year(meta)
    return meta_year is not None and meta_year != int(draft_year)


def _lookup_meta(
    asset: Optional[Asset],
    key: str,
    meta_by_id: Dict[str, Dict[str, Any]],
    meta_by_key: Dict[str, Tuple[str, Dict[str, Any]]],
    *,
    expected_pos: Optional[str] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    if asset is not None:
        aid = str(asset.id)
        candidate = meta_by_id.get(aid)
        if candidate is not None and _meta_matches(
            candidate, key, expected_pos=expected_pos
        ):
            return aid, candidate
    hit = meta_by_key.get(key)
    if hit is not None and _meta_matches(hit[1], key, expected_pos=expected_pos):
        return hit
    return None, None


def _build_market_prospect(
    *,
    key: str,
    name: str,
    position: SkillPosition,
    draft_year: int,
    asset: Optional[Asset],
    sleeper_id: Optional[str],
    meta: Optional[Dict[str, Any]],
    dp_entry: Optional[Dict[str, Any]],
) -> Optional[Prospect]:
    dp_val = dp_entry["dp_val"] if dp_entry is not None else None
    fc_val = asset.value if asset is not None and asset.value > 0 else None
    sec_val = (
        asset.secondary_value
        if asset is not None and asset.secondary_value is not None
        else dp_val
    )

    market_value = fc_val if fc_val is not None else (dp_val if dp_val is not None else sec_val)
    if market_value is None or market_value <= 0:
        return None

    team = (
        _clean_team(asset.team if asset is not None else None)
        or (dp_entry["team"] if dp_entry is not None else None)
        or _clean_team(meta.get("team") if meta is not None else None)
    )
    college = clean_str(meta.get("college")) if meta is not None else None
    height = format_height_value(meta.get("height")) if meta is not None else None
    weight = format_weight_value(meta.get("weight")) if meta is not None else None

    return Prospect(
        prospect_key=key,
        name=name,
        position=position,
        draft_year=int(draft_year),
        sleeper_id=sleeper_id,
        college=college,
        height=height,
        weight=weight,
        nfl_team=team,
        market_value=market_value,
        secondary_value=sec_val,
        source="market",
        source_label="Market",
    )


def extract_market_rookies(
    draft_year: int,
    book: Optional[ValueBook],
    players_meta: Optional[Dict[str, Any]],
    dp_csv_text: Optional[str] = None,
    *,
    fmt: Optional[Format] = None,
) -> List[Prospect]:
    """Extract incoming rookies for `draft_year` from market sources.

    Combines FantasyCalc `ValueBook` + Sleeper metadata (`years_exp == 0` matching
    `draft_year`) and DynastyProcess `values.csv` (`draft_year == str(draft_year)`).
    Always returns the matched list; callers check the `>= 10` activation threshold.
    """
    eff_fmt = fmt if fmt is not None else (book.format if book is not None else None)
    is_sf = True if eff_fmt is None or eff_fmt.superflex else False

    dp_years, dp_rows = _parse_dp_rows(dp_csv_text, draft_year, is_superflex=is_sf)
    meta_by_id, meta_by_key = _index_players_meta(players_meta)

    found: Dict[str, Prospect] = {}

    if book is not None:
        for asset in book.assets:
            if asset.is_pick:
                continue
            position = _POSITION_MAP.get((asset.position or "").upper())
            if position is None:
                continue
            key = normalize_name(asset.name)
            if not key:
                continue

            if key in dp_years and int(draft_year) not in dp_years[key]:
                continue

            sleeper_id, meta = _lookup_meta(
                asset, key, meta_by_id, meta_by_key, expected_pos=position
            )

            if meta is None or _meta_contradicts_draft_year(meta, draft_year):
                continue
            if _sleeper_year(meta) is None and key not in dp_rows:
                continue

            prospect = _build_market_prospect(
                key=key,
                name=asset.name,
                position=position,
                draft_year=draft_year,
                asset=asset,
                sleeper_id=sleeper_id,
                meta=meta,
                dp_entry=dp_rows.get(key),
            )
            if prospect is not None:
                prev = found.get(key)
                if prev is None or (prospect.market_value or 0) > (prev.market_value or 0):
                    found[key] = prospect

    for key, dp_entry in dp_rows.items():
        if key in found:
            continue
        dp_pos: SkillPosition = dp_entry["position"]
        matched_asset: Optional[Asset] = book.by_name.get(key) if book is not None else None
        if matched_asset is not None:
            asset_pos = (matched_asset.position or "").strip().upper()
            if asset_pos and asset_pos != dp_pos:
                matched_asset = None

        sleeper_id, meta = _lookup_meta(
            matched_asset, key, meta_by_id, meta_by_key, expected_pos=dp_pos
        )
        if meta is not None and _meta_contradicts_draft_year(meta, draft_year):
            matched_asset = None
            sleeper_id = None
            meta = None

        position = dp_pos
        name = matched_asset.name if matched_asset is not None else dp_entry["name"]

        prospect = _build_market_prospect(
            key=key,
            name=name,
            position=position,
            draft_year=draft_year,
            asset=matched_asset,
            sleeper_id=sleeper_id,
            meta=meta,
            dp_entry=dp_entry,
        )
        if prospect is not None:
            found[key] = prospect

    return sorted(
        found.values(),
        key=lambda p: (-(p.market_value or 0), -(p.secondary_value or 0), p.prospect_key),
    )
