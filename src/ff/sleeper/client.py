"""Sleeper public API (https://docs.sleeper.com/).

Only the endpoints ff needs. Everything is a plain GET of JSON; the value-add
here is (a) caching via ff.core.http and (b) translating Sleeper's settings into
our `Format` so FantasyCalc gets queried correctly.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional

from ff.contracts import Format, Roster
from ff.core.http import get_json

BASE = "https://api.sleeper.app/v1"

# Per Sleeper's docs: fetch the players file at most once a day; it is ~15MB.
PLAYERS_TTL = 24 * 3600
TRENDING_TTL = 3600
LEAGUE_TTL = 1800  # rosters/transactions move during the season
DEFAULT_MAX_WORKERS = 8


class SleeperClient:
    """Thin, cached wrapper over the Sleeper REST API."""

    def __init__(self, base: str = BASE) -> None:
        self.base = base

    # --- generic ---------------------------------------------------------
    def _get(self, path: str, *, ttl: Optional[float] = LEAGUE_TTL,
             params: Optional[Dict[str, Any]] = None) -> Any:
        return get_json(f"{self.base}/{path}", params=params, ttl=ttl)

    # --- state / users ---------------------------------------------------
    def state(self, sport: str = "nfl", *, fresh: bool = False) -> Dict[str, Any]:
        return self._get(f"state/{sport}", ttl=0 if fresh else 3600)

    def user(self, username_or_id: str) -> Optional[Dict[str, Any]]:
        return self._get(f"user/{username_or_id}", ttl=24 * 3600)

    def user_leagues(self, user_id: str, season: str,
                     sport: str = "nfl") -> List[Dict[str, Any]]:
        return self._get(f"user/{user_id}/leagues/{sport}/{season}", ttl=3600) or []

    # --- league ----------------------------------------------------------
    def league(self, league_id: str, *, fresh: bool = False) -> Dict[str, Any]:
        return self._get(f"league/{league_id}", ttl=0 if fresh else LEAGUE_TTL)

    def rosters(self, league_id: str, *, fresh: bool = False) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/rosters", ttl=0 if fresh else LEAGUE_TTL) or []

    def matchups(self, league_id: str, week: int, *, ttl: float = 0) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/matchups/{week}", ttl=ttl) or []

    def matchups_for_weeks(
        self,
        league_id: str,
        weeks: Iterable[int],
        *,
        ttl: float = 0,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> Dict[int, List[Dict[str, Any]]]:
        """Fetch matchups for multiple weeks in parallel, preserving input week order."""
        week_list = list(weeks)
        if not week_list:
            return {}
        if len(week_list) == 1:
            w = week_list[0]
            return {w: self.matchups(league_id, w, ttl=ttl)}
        workers = max(1, min(max_workers, len(week_list)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(lambda w: self.matchups(league_id, w, ttl=ttl), week_list))
        return dict(zip(week_list, rows))

    def transactions(self, league_id: str, week: int) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/transactions/{week}", ttl=LEAGUE_TTL) or []

    def transactions_for_weeks(
        self,
        league_id: str,
        weeks: Iterable[int],
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> Dict[int, List[Dict[str, Any]]]:
        """Fetch transactions for multiple weeks in parallel, preserving input week order."""
        week_list = list(weeks)
        if not week_list:
            return {}
        if len(week_list) == 1:
            w = week_list[0]
            return {w: self.transactions(league_id, w)}
        workers = max(1, min(max_workers, len(week_list)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(lambda w: self.transactions(league_id, w), week_list))
        return dict(zip(week_list, rows))

    def player(self, player_id: str) -> Dict[str, Any]:
        return get_json(f"https://api.sleeper.com/players/nfl/{player_id}", ttl=0)

    def league_users(self, league_id: str) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/users", ttl=LEAGUE_TTL) or []

    def traded_picks(self, league_id: str) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/traded_picks", ttl=LEAGUE_TTL) or []

    def losers_bracket(self, league_id: str) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/losers_bracket", ttl=LEAGUE_TTL) or []

    # --- draft -----------------------------------------------------------
    # A live draft board changes pick to pick, so these never serve from cache
    # (ttl=0); the payloads are small and infrequent, well within Sleeper limits.
    def drafts(self, league_id: str) -> List[Dict[str, Any]]:
        return self._get(f"league/{league_id}/drafts", ttl=0) or []

    def draft(self, draft_id: str) -> Dict[str, Any]:
        return self._get(f"draft/{draft_id}", ttl=0)

    def draft_picks(self, draft_id: str) -> List[Dict[str, Any]]:
        return self._get(f"draft/{draft_id}/picks", ttl=0) or []

    def draft_traded_picks(self, draft_id: str) -> List[Dict[str, Any]]:
        return self._get(f"draft/{draft_id}/traded_picks", ttl=0) or []

    # --- players / trending ---------------------------------------------
    def players(self, sport: str = "nfl", *, fresh: bool = False) -> Dict[str, Any]:
        return self._get(f"players/{sport}", ttl=0 if fresh else PLAYERS_TTL)

    def trending(self, sport: str = "nfl", kind: str = "add",
                 lookback_hours: int = 24, limit: int = 25) -> List[Dict[str, Any]]:
        return self._get(
            f"players/{sport}/trending/{kind}",
            ttl=TRENDING_TTL,
            params={"lookback_hours": lookback_hours, "limit": limit},
        ) or []


# --- pure helpers & module wrappers ------------------------------------

def get_user(username_or_id: str) -> Dict[str, Any]:
    sc = SleeperClient()
    user = sc.user(username_or_id)
    if not user:
        raise ValueError(f"Sleeper user '{username_or_id}' not found.")
    return user


def get_user_leagues(user_id: str, season: Optional[str] = None) -> List[Dict[str, Any]]:
    sc = SleeperClient()
    s = season or sc.state().get("season", "2026")
    leagues = sc.user_leagues(user_id, str(s))
    if not leagues:
        prev = sc.state().get("previous_season")
        if prev:
            leagues = sc.user_leagues(user_id, str(prev))
    return leagues or []


def detect_format(league: Dict[str, Any] | str) -> Format:
    """Derive a `Format` from a Sleeper league object or league_id.

    This is the keystone: we never ask the user for superflex/PPR/team count -
    Sleeper already knows, so the values we pull are always right for the league.
    """
    if isinstance(league, str):
        sc = SleeperClient()
        league = sc.league(league) or {}
    elif not league:
        league = {}

    positions: List[str] = league.get("roster_positions") or []
    num_qbs = positions.count("QB") + positions.count("SUPER_FLEX")
    num_qbs = max(1, min(2, num_qbs))  # FantasyCalc supports 1 or 2
    superflex = "SUPER_FLEX" in positions or num_qbs >= 2

    scoring = league.get("scoring_settings") or {}
    rec = float(scoring.get("rec", 0.0) or 0.0)
    ppr = 1.0 if rec >= 1.0 else (0.5 if rec >= 0.5 else 0.0)

    settings = league.get("settings") or {}
    league_type = settings.get("type", 2)  # 0 redraft, 1 keeper, 2 dynasty
    tep = float(scoring.get("bonus_rec_te") or scoring.get("rec_te") or 0.0)

    return Format(
        is_dynasty=league_type == 2,
        superflex=superflex,
        num_qbs=num_qbs,
        num_teams=int(league.get("total_rosters") or 12),
        ppr=ppr,
        tep=tep,
        te_slots=positions.count("TE"),
    )



def team_names(users: List[Dict[str, Any]]) -> Dict[str, str]:
    """owner_id -> display label ('Team Name (@user)', '@user' if no team name, else 'Unknown')."""
    out: Dict[str, str] = {}
    for u in users:
        meta = u.get("metadata") or {}
        team = (meta.get("team_name") or "").strip()
        user = (u.get("display_name") or "").strip()
        if team and user and team.lower() != user.lower():
            name = f"{team} (@{user})"
        elif user:
            name = f"@{user}"
        elif team:
            name = team
        else:
            name = "Unknown"
        out[u["user_id"]] = name
    return out


def player_name(player_id: str, players_meta: Optional[Dict[str, Any]]) -> str:
    """Extract a player's full name from Sleeper metadata."""
    if not players_meta or player_id not in players_meta:
        return str(player_id)
    m = players_meta[player_id]
    name = m.get("full_name")
    if not name:
        name = " ".join(x for x in (m.get("first_name"), m.get("last_name")) if x)
    return name.strip() or str(player_id)


def build_rosters(rosters: List[Dict[str, Any]],
                  users: List[Dict[str, Any]]) -> List[Roster]:
    """Combine /rosters + /users into the contract's `Roster` list."""
    names = team_names(users)
    out: List[Roster] = []
    for r in rosters:
        settings = r.get("settings") or {}
        pts = float(settings.get("fpts", 0) or 0)
        pts += float(settings.get("fpts_decimal", 0) or 0) / 100.0
        max_pf = float(settings.get("ppts", 0) or 0)
        max_pf += float(settings.get("ppts_decimal", 0) or 0) / 100.0
        owner_id = str(r.get("owner_id") or "")
        out.append(
            Roster(
                roster_id=r["roster_id"],
                owner_id=r.get("owner_id"),
                team_name=names.get(owner_id, f"Team {r['roster_id']}"),
                player_ids=[p for p in (r.get("players") or []) if p],
                starters=[str(p) if p else "0" for p in (r.get("starters") or [])],
                taxi=[p for p in (r.get("taxi") or []) if p and p != "0"],
                reserve=[p for p in (r.get("reserve") or []) if p and p != "0"],
                wins=int(settings.get("wins", 0) or 0),
                losses=int(settings.get("losses", 0) or 0),
                ties=int(settings.get("ties", 0) or 0),
                points_for=pts,
                max_pf=max_pf,
                division=settings.get("division"),
                fab_used=int(settings.get("waiver_budget_used", 0) or 0),
            )
        )
    return out
