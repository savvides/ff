"""Fresh I/O for weekly decisions. Calculations remain in analysis/.

The public schedule/player feeds are undocumented. Validate joins and fail closed
on unknown timing; never substitute a stale full-player cache for fresh status.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple

from ff.analysis.cleanup import designation, ir_eligible_statuses
from ff.analysis.compare import compare_players
from ff.analysis.news import attach_news_impacts
from ff.analysis.weekly_waivers import weekly_waiver_shortlist, weekly_waivers
from ff.contracts import NewsReview, Roster
from ff.contracts.models import PlayerComparison, WeeklyContext, WeeklyPlayer, WeeklyWaivers
from ff.core.http import get_json
from ff.news import review_players
from ff.sleeper import SleeperClient

NewsDecision = Literal["start", "trade", "drop", "waiver", "lookup"]
NewsReviewer = Callable[[Sequence[str], Dict[str, Any], NewsDecision], NewsReview]

SCHEDULE = "https://api.sleeper.com/schedule/nfl/regular"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
TEAM_ALIASES = {"WSH": "WAS", "LA": "LAR"}


def _team(value: str) -> str:
    return TEAM_ALIASES.get(value, value)


def game_facts(schedule: List[dict], scoreboard: dict, season: str,
               week: int) -> Dict[str, Tuple[str, Any]]:
    """Cross-check week and opponents before trusting an exact kickoff."""
    if not isinstance(schedule, list) or not isinstance(scoreboard, dict):
        raise ValueError("Schedule feed returned an unexpected shape")
    if (str(scoreboard.get("season", {}).get("year")) != season
            or scoreboard.get("season", {}).get("type") != 2
            or scoreboard.get("week", {}).get("number") != week):
        raise ValueError("Scoreboard season/week does not match the requested regular-season week")
    scheduled = [g for g in schedule if g.get("week") == week]
    if not scheduled:
        raise ValueError("No verified schedule for this week")
    espn = {}
    for event in scoreboard.get("events", []):
        for competition in event.get("competitions", []):
            pair = frozenset(_team(c["team"]["abbreviation"]) for c in competition.get("competitors", []))
            if len(pair) != 2 or pair in espn:
                raise ValueError("Ambiguous scoreboard team pairing")
            espn[pair] = competition
    out: Dict[str, Tuple[str, Any]] = {}
    for game in scheduled:
        pair = frozenset((_team(game["home"]), _team(game["away"])))
        competition = espn.get(pair, {})
        kind = competition.get("status", {}).get("type", {})
        kickoff = None
        try:
            kickoff = datetime.fromisoformat(competition["date"].replace("Z", "+00:00"))
            if kickoff.tzinfo is None:
                kickoff = None
        except (ValueError, KeyError, TypeError):
            pass
        status = "unknown"
        sleeper_status = game.get("status")
        if kind.get("name") == "STATUS_SCHEDULED" and sleeper_status == "pre_game" and kickoff:
            status = "scheduled"
        elif kind.get("completed") is True and sleeper_status == "complete":
            status = "final"
        elif kind.get("state") == "in" and sleeper_status in {"in_progress", "in_game", "halftime"}:
            status = "live"
        for team in pair:
            if team in out:
                raise ValueError("Multiple games for one team in this week")
            out[team] = status, kickoff
    if set(espn) != {frozenset((_team(g["home"]), _team(g["away"]))) for g in scheduled}:
        raise ValueError("Schedule sources disagree about this week's games")
    return out


def build_weekly(roster: Roster, meta: Dict[str, Any], games: Dict[str, tuple],
                 matchup: dict, settings: dict, roster_positions: List[str],
                 as_of: datetime) -> WeeklyContext:
    context = WeeklyContext(as_of=as_of)
    if settings.get("best_ball"):
        context.blocked_reason = "Best-ball leagues do not use manual start/sit decisions"
    if settings.get("max_subs"):
        context.blocked_reason = "AutoSubs are enabled; pairing locks cannot yet be verified through these feeds"
    matchup_starters = [str(p) if p else "0" for p in (matchup.get("starters") or [])]
    if matchup_starters != roster.starters:
        raise ValueError("Roster and matchup starters changed or disagree; rerun for a fresh snapshot")
    for pid, row in meta.items():
        team = _team(row.get("team") or "")
        status, kickoff = games.get(team, ("bye", None))
        injury = designation(row)
        context.players[pid] = WeeklyPlayer(
            game_status=status, kickoff=kickoff, injury_status=injury,
            actual=(matchup.get("players_points") or {}).get(pid),
            source=f"https://api.sleeper.com/players/nfl/{pid}",
        )
    for pid in roster.player_ids:
        if pid not in context.players:
            context.players[pid] = WeeklyPlayer()
    # Sleeper locks adds/drops (not lineup changes) while an IR slot holds a
    # player the league no longer lets onto IR, so this warns rather than blocks.
    ir_allowed = ir_eligible_statuses(settings)
    for pid in roster.reserve:
        status = context.players[pid].injury_status
        if (status or "").lower() not in ir_allowed:
            row = meta.get(pid) or {}
            name = " ".join(filter(None, [row.get("first_name"), row.get("last_name")])) or pid
            context.warnings.append(
                f"IR lock: {name} ({status or 'healthy'}) is no longer IR-eligible; Sleeper blocks "
                f"adds and waiver claims until he is activated or dropped. Lineup changes still work.")
    active_count = len(set(roster.player_ids) - set(roster.reserve) - set(roster.taxi))
    capacity = sum(s not in {"IR", "TAXI"} for s in roster_positions)
    if active_count > capacity or settings.get("capacity_override"):
        context.blocked_reason = "Roster capacity must be resolved in Sleeper before lineup changes"
    return context


def load_weekly(sc: SleeperClient, league_id: str, roster: Roster, season: str,
                week: int, league: dict, meta: Dict[str, Any],
                candidate_meta: Optional[Dict[str, Any]] = None) -> Tuple[WeeklyContext, Dict[str, Any]]:
    schedule = get_json(f"{SCHEDULE}/{season}", ttl=0)
    scoreboard = get_json(SCOREBOARD, params={"dates": season, "seasontype": 2, "week": week}, ttl=0)
    games = game_facts(schedule, scoreboard, season, week)
    fresh = dict(meta)
    fresh.update(candidate_meta or {})
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = dict(zip(roster.player_ids, pool.map(sc.player, roster.player_ids)))
    for pid, row in rows.items():
        if not isinstance(row, dict) or str(row.get("player_id")) != pid or "injury_status" not in row:
            raise ValueError(f"Fresh availability unavailable for player {pid}")
        fresh[pid] = row
    matchups = sc.matchups(league_id, week)
    matchup = next((m for m in matchups if m.get("roster_id") == roster.roster_id), None)
    if matchup is None:
        raise ValueError("No current-week matchup snapshot for this roster")
    verified = {**(candidate_meta or {}), **{p: fresh[p] for p in roster.player_ids}}
    context = build_weekly(roster, verified, games, matchup, league.get("settings") or {},
                           league.get("roster_positions") or [], datetime.now(timezone.utc))
    for pid in set(candidate_meta or {}) - set(roster.player_ids):
        context.players[pid].source = f"https://api.sleeper.com/projections/nfl/{season}/{week}?season_type=regular"
    return context, fresh


def active_roster_pids(roster: Any) -> List[str]:
    """Return rostered player IDs excluding reserve (IR) and taxi slots."""
    reserve = set(getattr(roster, "reserve", None) or ())
    taxi = set(getattr(roster, "taxi", None) or ())
    return [
        pid
        for pid in (getattr(roster, "player_ids", None) or ())
        if pid not in reserve and pid not in taxi
    ]


def apply_weekly_news(
    weekly: WeeklyContext,
    player_ids: Sequence[str],
    players_meta: Dict[str, Any],
    decision: NewsDecision,
    *,
    reviewer: Optional[NewsReviewer] = None,
) -> Tuple[WeeklyContext, NewsReview]:
    """Deduplicate player IDs in order, review news, and attach impacts to weekly."""
    deduped = list(dict.fromkeys(player_ids))
    review_fn = review_players if reviewer is None else reviewer
    news_rev = review_fn(deduped, players_meta, decision)
    return attach_news_impacts(weekly, news_rev), news_rev


def run_weekly_waivers(
    roster: Roster,
    rosters: List[Roster],
    projections: Dict[str, Any],
    scoring: Dict[str, Any],
    roster_positions: List[str],
    players_meta: Dict[str, Any],
    weekly: WeeklyContext,
    season: str,
    week: int,
    *,
    position: Optional[str] = None,
    limit: int = 20,
    trending_ids: Optional[Set[str]] = None,
    reviewer: Optional[NewsReviewer] = None,
) -> Tuple[WeeklyWaivers, WeeklyContext, NewsReview]:
    """Shortlist weekly waiver targets, apply waiver news triage, and rank additions."""
    shortlist = weekly_waiver_shortlist(
        roster,
        rosters,
        projections,
        scoring,
        roster_positions,
        players_meta,
        weekly,
        season,
        week,
        position=position,
        limit=limit,
        trending_ids=trending_ids,
    )
    news_pids = active_roster_pids(roster) + shortlist
    updated_weekly, news_rev = apply_weekly_news(
        weekly, news_pids, players_meta, "waiver", reviewer=reviewer
    )
    result = weekly_waivers(
        roster,
        rosters,
        projections,
        scoring,
        roster_positions,
        players_meta,
        updated_weekly,
        season,
        week,
        position=position,
        limit=limit,
        trending_ids=trending_ids,
    )
    return result, updated_weekly, news_rev


def run_player_comparison(
    player_ids: Sequence[str],
    roster: Roster,
    projections: Dict[str, Any],
    scoring: Dict[str, Any],
    roster_positions: List[str],
    players_meta: Dict[str, Any],
    weekly: WeeklyContext,
    season: str,
    week: int,
    *,
    reviewer: Optional[NewsReviewer] = None,
) -> Tuple[PlayerComparison, WeeklyContext, NewsReview]:
    """Validate rostered comparison targets, apply start news triage, and compare."""
    ids = list(player_ids)
    if len(ids) != 2 or len(set(ids)) != 2:
        raise ValueError("A comparison requires two different players")
    roster_pids = getattr(roster, "player_ids", None) or ()
    if any(pid not in roster_pids for pid in ids):
        raise ValueError("Start/sit comparisons require both players on the selected roster")
    news_pids = active_roster_pids(roster) + ids
    updated_weekly, news_rev = apply_weekly_news(
        weekly, news_pids, players_meta, "start", reviewer=reviewer
    )
    result = compare_players(
        ids,
        roster,
        projections,
        scoring,
        roster_positions,
        players_meta,
        updated_weekly,
        season,
        week,
    )
    return result, updated_weekly, news_rev
