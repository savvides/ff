"""Fresh I/O for weekly decisions. Calculations remain in analysis/.

The public schedule/player feeds are undocumented. Validate joins and fail closed
on unknown timing; never substitute a stale full-player cache for fresh status.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from ff.analysis.cleanup import designation, ir_eligible_statuses
from ff.contracts import Roster
from ff.contracts.models import WeeklyContext, WeeklyPlayer
from ff.core.http import get_json
from ff.news.client import NewsClient, PrefetchedNews
from ff.projections import ProjectionsClient
from ff.sleeper import SleeperClient, build_rosters

SCHEDULE = "https://api.sleeper.com/schedule/nfl/regular"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
TEAM_ALIASES = {"WSH": "WAS", "LA": "LAR"}
WAVE1_WORKERS = 4
WAVE2_WORKERS = 8


def current_week(state: Dict[str, Any]) -> int:
    """The NFL week whose lineup is still open: the later of Sleeper's `week` and
    `display_week`, never below 1."""
    return max(1, int(state.get("week") or 0), int(state.get("display_week") or 0))


@dataclass
class WeeklyWave1:
    """Fresh Wave 1 league/state/roster snapshot."""

    state: Dict[str, Any]
    league: Dict[str, Any]
    rosters: List[Roster]
    week: int


@dataclass
class WeeklySnapshot:
    """Complete two-wave weekly snapshot with optional overlapped active-roster news."""

    state: Dict[str, Any]
    league: Dict[str, Any]
    rosters: List[Roster]
    target: Roster
    season: str
    week: int
    projections: Dict[str, Dict[str, Any]]
    weekly: Optional[WeeklyContext]
    players_meta: Dict[str, Any]
    prefetched_news: Optional[PrefetchedNews] = None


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


def _validate_and_build_weekly(
    roster: Roster,
    season: str,
    week: int,
    league: dict,
    meta: Dict[str, Any],
    candidate_meta: Optional[Dict[str, Any]],
    schedule: Any,
    scoreboard: Any,
    player_rows: Dict[str, Any],
    matchups: List[dict],
) -> Tuple[WeeklyContext, Dict[str, Any]]:
    games = game_facts(schedule, scoreboard, season, week)
    fresh = dict(meta)
    fresh.update(candidate_meta or {})
    for pid in roster.player_ids:
        row = player_rows[pid]
        if not isinstance(row, dict) or str(row.get("player_id")) != pid or "injury_status" not in row:
            raise ValueError(f"Fresh availability unavailable for player {pid}")
        fresh[pid] = row
    matchup = next((m for m in matchups if m.get("roster_id") == roster.roster_id), None)
    if matchup is None:
        raise ValueError("No current-week matchup snapshot for this roster")
    verified = {**(candidate_meta or {}), **{p: fresh[p] for p in roster.player_ids}}
    context = build_weekly(
        roster,
        verified,
        games,
        matchup,
        league.get("settings") or {},
        league.get("roster_positions") or [],
        datetime.now(timezone.utc),
    )
    for pid in set(candidate_meta or {}) - set(roster.player_ids):
        context.players[pid].source = f"https://api.sleeper.com/projections/nfl/{season}/{week}?season_type=regular"
    return context, fresh


def fetch_weekly_wave1(sc: SleeperClient, league_id: str) -> WeeklyWave1:
    """Fetch fresh state, league, rosters, and league users concurrently (Wave 1)."""
    with ThreadPoolExecutor(max_workers=WAVE1_WORKERS) as pool:
        state_fut = pool.submit(sc.state, fresh=True)
        league_fut = pool.submit(sc.league, league_id, fresh=True)
        rosters_fut = pool.submit(sc.rosters, league_id, fresh=True)
        users_fut = pool.submit(sc.league_users, league_id)
        state = state_fut.result() or {}
        league = league_fut.result() or {}
        rosters_raw = rosters_fut.result()
        users_raw = users_fut.result()
    return WeeklyWave1(
        state=state,
        league=league,
        rosters=build_rosters(rosters_raw, users_raw),
        week=current_week(state),
    )


def load_weekly(sc: SleeperClient, league_id: str, roster: Roster, season: str,
                week: int, league: dict, meta: Dict[str, Any],
                candidate_meta: Optional[Dict[str, Any]] = None) -> Tuple[WeeklyContext, Dict[str, Any]]:
    with ThreadPoolExecutor(max_workers=WAVE2_WORKERS) as pool:
        schedule_fut = pool.submit(get_json, f"{SCHEDULE}/{season}", ttl=0)
        scoreboard_fut = pool.submit(
            get_json, SCOREBOARD, {"dates": season, "seasontype": 2, "week": week}, ttl=0
        )
        matchups_fut = pool.submit(sc.matchups, league_id, week)
        player_futs: Dict[str, Future[Dict[str, Any]]] = {
            pid: pool.submit(sc.player, pid) for pid in roster.player_ids
        }
        schedule = schedule_fut.result()
        scoreboard = scoreboard_fut.result()
        player_rows = {pid: player_futs[pid].result() for pid in roster.player_ids}
        matchups = matchups_fut.result()
    return _validate_and_build_weekly(
        roster, season, week, league, meta, candidate_meta,
        schedule, scoreboard, player_rows, matchups,
    )


def load_weekly_snapshot(
    sc: SleeperClient,
    league_id: str,
    configured_season: str,
    *,
    resolve_roster: Callable[[List[Roster]], Roster],
    players_meta_fn: Callable[[], Dict[str, Any]],
    projections_client: Optional[ProjectionsClient] = None,
    include_candidates: bool = False,
    requested_season: Optional[str] = None,
    requested_week: Optional[int] = None,
    allow_projection_only: bool = False,
    require_current_season: bool = True,
    empty_projections_error: Optional[Callable[[str, int], str]] = None,
    prefetch_news: bool = False,
    news_client: Optional[NewsClient] = None,
    load_weekly_fn: Optional[Callable[..., Tuple[WeeklyContext, Dict[str, Any]]]] = None,
    on_wave1: Optional[Callable[[WeeklyWave1], None]] = None,
) -> WeeklySnapshot:
    """Shared two-wave weekly snapshot loader with optional overlapped active-roster news."""
    wave1 = fetch_weekly_wave1(sc, league_id)
    if on_wave1 is not None:
        on_wave1(wave1)

    if allow_projection_only:
        target = resolve_roster(wave1.rosters)
        season = requested_season or str(configured_season)
        week = requested_week or wave1.week
        if week < 1:
            week = 1
        is_live = season == str(wave1.state.get("season")) and week == wave1.week
        if is_live and wave1.league.get("season_type", "regular") != "regular":
            raise ValueError("Weekly advice supports regular-season leagues only.")
    else:
        season = str(configured_season)
        week = wave1.week
        if require_current_season and str(wave1.state.get("season")) != season:
            raise ValueError("The configured season is not current. Run `ff setup <username>`.")
        if wave1.league.get("season_type", "regular") != "regular":
            raise ValueError("Weekly advice supports regular-season leagues only.")
        target = resolve_roster(wave1.rosters)
        is_live = True

    pc = projections_client or ProjectionsClient()
    empty_msg = (
        empty_projections_error(season, week)
        if empty_projections_error is not None
        else f"No projections available for {season} week {week}."
    )

    if not is_live:
        proj = pc.week(season, week, fresh=True)
        if not proj:
            raise ValueError(empty_msg)
        players_meta = players_meta_fn()
        return WeeklySnapshot(
            state=wave1.state,
            league=wave1.league,
            rosters=wave1.rosters,
            target=target,
            season=season,
            week=week,
            projections=proj,
            weekly=None,
            players_meta=players_meta,
            prefetched_news=None,
        )

    players_meta = players_meta_fn()
    reserve = set(target.reserve)
    taxi = set(target.taxi)
    active_news_pids = [
        pid
        for pid in target.player_ids
        if pid not in reserve
        and pid not in taxi
        and pid
        and pid != "0"
        and not pid.startswith("pick_")
        and pid in players_meta
    ]

    news_pool: Optional[ThreadPoolExecutor] = None
    news_fut: Optional[Future[PrefetchedNews]] = None
    if prefetch_news and active_news_pids:
        nc = news_client or NewsClient()
        news_pool = ThreadPoolExecutor(max_workers=1)
        news_fut = news_pool.submit(nc.prefetch, active_news_pids, players_meta)

    try:
        if load_weekly_fn is not None and load_weekly_fn is not load_weekly:
            candidates: Optional[Dict[str, Any]] = None
            if include_candidates:
                projections, candidates = pc.snapshot(season, week, fresh=True)
            else:
                projections = pc.week(season, week, fresh=True)
            if not projections:
                raise ValueError(empty_msg)
            if include_candidates:
                weekly_ctx, fresh_meta = load_weekly_fn(
                    sc, league_id, target, season, week, wave1.league, players_meta,
                    candidate_meta=candidates,
                )
            else:
                weekly_ctx, fresh_meta = load_weekly_fn(
                    sc, league_id, target, season, week, wave1.league, players_meta,
                )
        else:
            with ThreadPoolExecutor(max_workers=WAVE2_WORKERS) as pool:
                if include_candidates:
                    proj_snap_fut: Optional[Future[Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]]] = (
                        pool.submit(pc.snapshot, season, week, fresh=True)
                    )
                    proj_week_fut: Optional[Future[Dict[str, Dict[str, Any]]]] = None
                else:
                    proj_snap_fut = None
                    proj_week_fut = pool.submit(pc.week, season, week, fresh=True)
                schedule_fut = pool.submit(get_json, f"{SCHEDULE}/{season}", ttl=0)
                scoreboard_fut = pool.submit(
                    get_json, SCOREBOARD, {"dates": season, "seasontype": 2, "week": week}, ttl=0
                )
                matchups_fut = pool.submit(sc.matchups, league_id, week)
                player_futs: Dict[str, Future[Dict[str, Any]]] = {
                    pid: pool.submit(sc.player, pid) for pid in target.player_ids
                }

                candidates = None
                if proj_snap_fut is not None:
                    projections, candidates = proj_snap_fut.result()
                else:
                    assert proj_week_fut is not None
                    projections = proj_week_fut.result()
                if not projections:
                    raise ValueError(empty_msg)

                schedule = schedule_fut.result()
                scoreboard = scoreboard_fut.result()
                player_rows = {pid: player_futs[pid].result() for pid in target.player_ids}
                matchups = matchups_fut.result()

            weekly_ctx, fresh_meta = _validate_and_build_weekly(
                target, season, week, wave1.league, players_meta, candidates,
                schedule, scoreboard, player_rows, matchups,
            )

        prefetched = news_fut.result() if news_fut is not None else None
    finally:
        if news_pool is not None:
            news_pool.shutdown(wait=True)

    return WeeklySnapshot(
        state=wave1.state,
        league=wave1.league,
        rosters=wave1.rosters,
        target=target,
        season=season,
        week=week,
        projections=projections,
        weekly=weekly_ctx,
        players_meta=fresh_meta,
        prefetched_news=prefetched,
    )
