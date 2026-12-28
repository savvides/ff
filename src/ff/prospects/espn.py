"""ESPN Core NFL Draft API client for upcoming rookie prospect boards."""

from __future__ import annotations

import math
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, FrozenSet, List, Literal, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import requests

from ff.contracts import Prospect
from ff.core.http import get_json
from ff.values.normalize import normalize_name

ESPN_DRAFT_BASE = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl"
ESPN_ALLOWED_HOSTS: FrozenSet[str] = frozenset(
    {"sports.core.api.espn.com", "site.api.espn.com"}
)
ESPN_DRAFT_TTL = 12 * 3600
ESPN_PAGE_LIMIT = 100
ESPN_MAX_WORKERS = 8

SkillPosition = Literal["QB", "RB", "WR", "TE"]
SKILL_POSITIONS: Dict[str, SkillPosition] = {"QB": "QB", "RB": "RB", "WR": "WR", "TE": "TE"}

_OVR_ATTR_NAMES = frozenset({"overall", "overallrank", "ovr", "ovrrk", "rank"})
_POS_ATTR_NAMES = frozenset({"position", "posrank", "posrk", "positionrank"})
_GRADE_ATTR_NAMES = frozenset({"grade", "scoutgrade", "draftgrade"})


def _has_unsafe_chars(s: str) -> bool:
    return "\\" in s or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in s)


def _normalize_ref(
    url: str,
    *,
    allowed_hosts: FrozenSet[str] = ESPN_ALLOWED_HOSTS,
    custom_origin: Optional[Tuple[str, str]] = None,
) -> str:
    """Validate and normalize an ESPN $ref URL.

    Allows only http(s) URLs without embedded credentials targeting an explicit
    ESPN host allowlist (upgrading http -> https and requiring standard ports),
    or the exact (scheme, netloc) origin of a custom base_url configured for tests.
    """
    if not isinstance(url, str):
        raise ValueError(f"Rejected non-string ESPN ref URL: {url!r}")
    s = url.strip()
    if not s or _has_unsafe_chars(s):
        raise ValueError(f"Rejected unsafe ESPN ref URL: {url!r}")

    parsed = urlparse(s)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Rejected ESPN ref URL with unsupported scheme: {url!r}")

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError(f"Rejected ESPN ref URL without hostname: {url!r}")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"Rejected ESPN ref URL with embedded credentials: {url!r}")

    # Validate port syntax even when comparing against custom_origin.
    port = parsed.port

    if custom_origin is not None:
        origin_scheme, origin_netloc = custom_origin
        if parsed.netloc.lower() == origin_netloc and scheme == origin_scheme:
            return urlunparse(
                (
                    origin_scheme,
                    origin_netloc,
                    parsed.path,
                    parsed.params,
                    parsed.query,
                    "",
                )
            )

    if hostname not in allowed_hosts:
        raise ValueError(f"Rejected ESPN ref URL for untrusted host {hostname!r}: {url!r}")

    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        raise ValueError(f"Rejected ESPN ref URL with non-standard port {port}: {url!r}")

    return urlunparse(
        (
            "https",
            hostname,
            parsed.path,
            parsed.params,
            parsed.query,
            "",
        )
    )


def clean_str(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if s and s.upper() != "NA" else None


def parse_number(val: Any) -> Optional[float]:
    """A finite number from an int, float or numeric string; None for bools,
    blanks, "NA", "--", inf and nan."""
    if isinstance(val, bool):
        return None
    if isinstance(val, str):
        try:
            val = float(val.strip())
        except ValueError:
            return None
    if not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    return float(val)


def _parse_positive_int(val: Any) -> Optional[int]:
    num = parse_number(val)
    parsed = int(round(num)) if num is not None else 0
    return parsed if parsed > 0 else None


def _parse_positive_float(val: Any) -> Optional[float]:
    num = parse_number(val)
    return num if num is not None and num > 0.0 else None


def format_height_value(val: Any) -> Optional[str]:
    """Normalize a raw display or integer-inches height into a compact string."""
    s = clean_str(val)
    if s is not None:
        if s.isdigit():
            inches = int(s)
            if inches >= 48:
                return f"{inches // 12}' {inches % 12}\""
        return s
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        inches = int(round(val))
        if inches >= 48:
            return f"{inches // 12}' {inches % 12}\""
        if inches > 0:
            return str(inches)
    return None


def format_weight_value(val: Any) -> Optional[str]:
    """Normalize a raw display or numeric weight into a compact `N lbs` string."""
    s = clean_str(val)
    if s is not None:
        return f"{s} lbs" if s.isdigit() else s
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        lbs = int(round(val))
        if lbs > 0:
            return f"{lbs} lbs"
    return None


def _extract_espn_id(data: Dict[str, Any], ref_url: Optional[str]) -> Optional[str]:
    raw_id = data.get("id")
    if raw_id is not None and not isinstance(raw_id, bool):
        s = str(raw_id).strip()
        if s:
            return s
    if ref_url:
        tail = ref_url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1].strip()
        if tail:
            return tail
    return None


def _extract_name(data: Dict[str, Any]) -> str:
    for key in ("fullName", "displayName"):
        val = clean_str(data.get(key))
        if val:
            return val
    first = clean_str(data.get("firstName")) or ""
    last = clean_str(data.get("lastName")) or ""
    combined = f"{first} {last}".strip()
    if combined:
        return combined
    return clean_str(data.get("shortName")) or ""


def _extract_college_name(data: Any) -> Optional[str]:
    if isinstance(data, str):
        return clean_str(data)
    if not isinstance(data, dict):
        return None
    for key in ("location", "shortDisplayName", "name", "displayName", "shortName"):
        val = clean_str(data.get(key))
        if val:
            return val
    return None


def _extract_attributes(
    attrs: Any,
) -> Tuple[Optional[int], Optional[int], Optional[float]]:
    ovr: Optional[int] = None
    pos_rk: Optional[int] = None
    grade: Optional[float] = None
    if not isinstance(attrs, list):
        return ovr, pos_rk, grade

    for item in attrs:
        if not isinstance(item, dict):
            continue
        abbr = str(item.get("abbreviation") or "").strip().upper()
        name = str(item.get("name") or "").strip().lower()
        val = item.get("value")
        disp = item.get("displayValue")

        if ovr is None and (abbr == "OVR RK" or name in _OVR_ATTR_NAMES):
            ovr = _parse_positive_int(val) or _parse_positive_int(disp)
        elif pos_rk is None and (abbr == "POS RK" or name in _POS_ATTR_NAMES):
            pos_rk = _parse_positive_int(val) or _parse_positive_int(disp)
        elif grade is None and (abbr == "GRADE" or name in _GRADE_ATTR_NAMES):
            grade = _parse_positive_float(val) or _parse_positive_float(disp)
    return ovr, pos_rk, grade


class _RefCache:
    """Thread-safe single-flight in-memory cache for shared ESPN $ref payloads."""

    def __init__(
        self,
        *,
        ttl: float,
        retries: bool,
        url_validator: Optional[Callable[[str], str]] = None,
        block_private_ips: bool = True,
    ) -> None:
        self._ttl = ttl
        self._retries = retries
        self._url_validator = url_validator or _normalize_ref
        self._block_private_ips = block_private_ips
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[threading.Event, Any, Optional[BaseException]]] = {}

    def get(self, url: str) -> Any:
        norm = self._url_validator(url)
        with self._lock:
            existing = self._entries.get(norm)
            if existing is None:
                event = threading.Event()
                self._entries[norm] = (event, None, None)
                is_owner = True
            else:
                event, _, _ = existing
                is_owner = False

        if not is_owner:
            event.wait()
            _, cached_data, cached_err = self._entries[norm]
            if cached_err is not None:
                raise cached_err
            return cached_data

        data: Any = None
        err: Optional[BaseException] = None
        try:
            data = get_json(
                norm,
                ttl=self._ttl,
                retries=self._retries,
                url_validator=self._url_validator,
                block_private_ips=self._block_private_ips,
            )
        except BaseException as exc:
            err = exc
        finally:
            with self._lock:
                self._entries[norm] = (event, data, err)
                event.set()
        if err is not None:
            raise err
        return data


def _resolve_ref_dict(
    raw: Any,
    *,
    ref_cache: Optional[_RefCache],
    ttl: float,
    retries: bool,
    url_validator: Optional[Callable[[str], str]] = None,
    block_private_ips: bool = True,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    if "$ref" in raw:
        raw_ref = raw["$ref"]
        if raw_ref is None or (isinstance(raw_ref, str) and not raw_ref.strip()):
            return None
        validator = url_validator or _normalize_ref
        url = validator(str(raw_ref))
        data = (
            ref_cache.get(url)
            if ref_cache is not None
            else get_json(
                url,
                ttl=ttl,
                retries=retries,
                url_validator=validator,
                block_private_ips=block_private_ips,
            )
        )
        return data if isinstance(data, dict) else None
    return raw


def _parse_custom_origin(base_url: str) -> Optional[Tuple[str, str]]:
    """Validate base_url and return (scheme, netloc) when it uses a non-ESPN origin."""
    s = base_url.strip()
    if not s or _has_unsafe_chars(s):
        raise ValueError(f"Invalid ESPN base_url: {base_url!r}")
    parsed = urlparse(s)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not hostname:
        raise ValueError(f"Invalid ESPN base_url: {base_url!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"ESPN base_url must not contain credentials: {base_url!r}")
    # Validate port syntax
    _ = parsed.port
    if hostname in ESPN_ALLOWED_HOSTS:
        return None
    return (scheme, parsed.netloc.lower())


class EspnDraftClient:
    """Fetches upcoming NFL draft prospects from ESPN's Core Draft API."""

    def __init__(self, base_url: str = ESPN_DRAFT_BASE) -> None:
        self.base_url = base_url.rstrip("/")
        self._custom_origin = _parse_custom_origin(self.base_url)
        self._block_private_ips = self._custom_origin is None

    def _validate_ref(self, url: str) -> str:
        return _normalize_ref(url, custom_origin=self._custom_origin)

    def _resolve_athlete(
        self,
        item: Any,
        draft_year: int,
        *,
        ttl: float,
        retries: bool,
        ref_cache: _RefCache,
    ) -> Optional[Prospect]:
        ref_url: Optional[str] = None
        try:
            if isinstance(item, dict) and "$ref" in item:
                ref_url = self._validate_ref(str(item["$ref"]))
                athlete = get_json(
                    ref_url,
                    ttl=ttl,
                    retries=retries,
                    url_validator=self._validate_ref,
                    block_private_ips=self._block_private_ips,
                )
            elif isinstance(item, dict):
                athlete = item
            else:
                return None
        except (requests.RequestException, ValueError, TypeError):
            return None

        if not isinstance(athlete, dict):
            return None

        # Some draft entries place bio fields under an inner college-football `athlete` $ref.
        if not _extract_name(athlete) and isinstance(athlete.get("athlete"), dict):
            try:
                inner = _resolve_ref_dict(
                    athlete.get("athlete"),
                    ref_cache=None,
                    ttl=ttl,
                    retries=retries,
                    url_validator=self._validate_ref,
                    block_private_ips=self._block_private_ips,
                )
                if inner:
                    merged = dict(inner)
                    for k, v in athlete.items():
                        if v is not None and (not isinstance(v, str) or v.strip() != ""):
                            merged[k] = v
                    athlete = merged
            except (requests.RequestException, ValueError, TypeError):
                pass

        # No except: a failed shared position ref would silently drop every player at
        # that position; propagating lets fetch_raw warn and use the cached board.
        pos_dict = _resolve_ref_dict(
            athlete.get("position"),
            ref_cache=ref_cache,
            ttl=ttl,
            retries=retries,
            url_validator=self._validate_ref,
            block_private_ips=self._block_private_ips,
        )

        pos_raw = str((pos_dict or {}).get("abbreviation") or "").strip().upper()
        position = SKILL_POSITIONS.get(pos_raw)
        if position is None:
            return None

        name = _extract_name(athlete)
        key = normalize_name(name)
        if not name or not key:
            return None

        college: Optional[str] = None
        raw_college = athlete.get("college")
        if isinstance(raw_college, str):
            college = clean_str(raw_college)
        elif raw_college is not None:
            try:
                college_dict = _resolve_ref_dict(
                    raw_college,
                    ref_cache=ref_cache,
                    ttl=ttl,
                    retries=retries,
                    url_validator=self._validate_ref,
                    block_private_ips=self._block_private_ips,
                )
                college = _extract_college_name(college_dict)
            except (requests.RequestException, ValueError, TypeError):
                college = None

        ovr_rk, pos_rk, grade = _extract_attributes(athlete.get("attributes"))

        nfl_round: Optional[int] = None
        nfl_pick: Optional[int] = None
        nfl_team: Optional[str] = None
        raw_pick = athlete.get("pick")
        if raw_pick is not None:
            try:
                pick_dict = _resolve_ref_dict(
                    raw_pick,
                    ref_cache=None,
                    ttl=ttl,
                    retries=retries,
                    url_validator=self._validate_ref,
                    block_private_ips=self._block_private_ips,
                )
                if pick_dict is not None:
                    nfl_round = _parse_positive_int(pick_dict.get("round"))
                    nfl_pick = _parse_positive_int(pick_dict.get("overall")) or _parse_positive_int(
                        pick_dict.get("pick")
                    )
                    raw_team = pick_dict.get("team")
                    if isinstance(raw_team, str):
                        nfl_team = (clean_str(raw_team) or "").upper() or None
                    elif raw_team is not None:
                        team_dict = _resolve_ref_dict(
                            raw_team,
                            ref_cache=ref_cache,
                            ttl=ttl,
                            retries=retries,
                            url_validator=self._validate_ref,
                            block_private_ips=self._block_private_ips,
                        )
                        if team_dict is not None:
                            team_str = (
                                clean_str(team_dict.get("abbreviation"))
                                or clean_str(team_dict.get("shortDisplayName"))
                                or clean_str(team_dict.get("name"))
                            )
                            nfl_team = team_str.upper() if team_str else None
            except (requests.RequestException, ValueError, TypeError):
                pass

        height = format_height_value(athlete.get("displayHeight")) or format_height_value(
            athlete.get("height")
        )
        weight = format_weight_value(athlete.get("displayWeight")) or format_weight_value(
            athlete.get("weight")
        )

        return Prospect(
            prospect_key=key,
            name=name,
            position=position,
            draft_year=int(draft_year),
            espn_id=_extract_espn_id(athlete, ref_url),
            college=college,
            height=height,
            weight=weight,
            nfl_overall_rank=ovr_rk,
            nfl_pos_rank=pos_rk,
            nfl_grade=grade,
            nfl_draft_round=nfl_round,
            nfl_draft_pick=nfl_pick,
            nfl_team=nfl_team,
            source="espn",
            source_label="ESPN",
        )

    def fetch_prospects(
        self,
        draft_year: int,
        *,
        fresh: bool = False,
        retries: bool = True,
        max_athletes: int = 300,
    ) -> List[Prospect]:
        """Paginate ESPN's NFL draft athletes feed and resolve skill-position prospects."""
        if max_athletes <= 0:
            return []

        ttl = 0 if fresh else ESPN_DRAFT_TTL
        list_url = f"{self.base_url}/seasons/{int(draft_year)}/draft/athletes"
        raw_items: List[Any] = []
        page = 1

        while len(raw_items) < max_athletes:
            payload = get_json(
                list_url,
                params={"limit": ESPN_PAGE_LIMIT, "page": page},
                ttl=ttl,
                retries=retries,
                url_validator=self._validate_ref,
                block_private_ips=self._block_private_ips,
            )
            if not isinstance(payload, dict):
                raise ValueError("Unexpected ESPN draft athletes payload shape")

            items = payload.get("items") or []
            if not isinstance(items, list) or not items:
                break

            remaining = max_athletes - len(raw_items)
            raw_items.extend(items[:remaining])

            page_count = _parse_positive_int(payload.get("pageCount"))
            total_count = _parse_positive_int(payload.get("count"))
            if page_count is not None:
                if page >= page_count:
                    break
            elif total_count is not None:
                if len(raw_items) >= total_count:
                    break
            elif len(items) < ESPN_PAGE_LIMIT:
                break
            page += 1

        if not raw_items:
            return []

        ref_cache = _RefCache(
            ttl=ttl,
            retries=retries,
            url_validator=self._validate_ref,
            block_private_ips=self._block_private_ips,
        )
        with ThreadPoolExecutor(max_workers=ESPN_MAX_WORKERS) as pool:
            resolved = list(
                pool.map(
                    lambda item: self._resolve_athlete(
                        item,
                        draft_year,
                        ttl=ttl,
                        retries=retries,
                        ref_cache=ref_cache,
                    ),
                    raw_items,
                )
            )

        dedup: Dict[str, Tuple[Tuple[int, int, int], Prospect]] = {}
        for idx, prospect in enumerate(resolved):
            if prospect is None:
                continue
            rank_key = (
                prospect.nfl_draft_pick if prospect.nfl_draft_pick is not None else sys.maxsize,
                prospect.nfl_overall_rank
                if prospect.nfl_overall_rank is not None
                else sys.maxsize,
                idx,
            )
            prev = dedup.get(prospect.prospect_key)
            if prev is None or rank_key < prev[0]:
                dedup[prospect.prospect_key] = (rank_key, prospect)

        ordered = sorted(dedup.values(), key=lambda pair: pair[0])
        return [prospect for _, prospect in ordered]
