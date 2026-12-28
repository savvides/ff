"""ff command-line interface.

    ff setup <username>     pick your league, auto-detect its format, save it
    ff plan                 your team on one page: stance, this week's to-dos, who to shop/target
    ff standings            playoff odds and projected draft slot, simulated
    ff window [team]        competitive window, Max PF, middle-trap pivot, and RB risk
    ff fab                  waiver budgets left and what this league pays for claims
    ff offers --sell        packages for your asset that pass the offer rule
    ff roster [team]        price out a roster, with power rank + positions
    ff power                league power rankings by dynasty value
    ff picks [team]         future draft capital by team, tier-valued
    ff values [-p WR]       dynasty rankings for your league format
    ff trade --give --get   analyze a trade (players + picks), with a fairness call
    ff movers               buy-low / sell-high and cross-market arbitrage
    ff waivers              unrostered players by dynasty opportunity or weekly lineup gain
    ff news [team]          player health, depth roles, trending movement, or --player briefing
    ff cleanup [team]       roster capacity: who to drop / move to IR / stash on taxi for room
    ff lineup [team]        optimal start/sit for a week, scored by league rules
    ff compare A B          head-to-head start/sit comparison with game locks
    ff draft [-p QB] [-r]   live draft board: your picks + best available by fit
    ff ask "<query>"        natural-language Q&A via local terminal LLM runner
    ff qa                   full-system diagnostic invariant audits across domains
    ff config               manage LLM backend and window mode settings
    ff version              print the installed ff version
"""

from __future__ import annotations

import functools
import inspect
import json
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Literal, NoReturn, Optional, Sequence, Set, Tuple

import requests
import typer
from pydantic import ValidationError
from rich.console import Console
from rich.text import Text

from ff.output import (
    configure_output,
    emit_error,
    emit_json,
    is_json,
    render_line,
    render_markdown,
    render_panel,
    render_table,
)

from ff import __version__
from ff.analysis.fab import bid_summary, winning_bids
from ff.analysis.picks import (
    clean_team_text,
    extract_roster_from_query,
    chosen_pick_label,
    find_team,
    match_roster_by_query,
    ordinal_round,
    pick_label,
    team_pick_matches,
    parse_pick_query,
    resolve_pick_query,
)
from ff.analysis.plan import buy_candidates, sell_candidates, trade_partner_ids, trade_stance
from ff.analysis.prospects import _PRIORITY_ORDER, build_prospect_board, simulate_rookie_mock
from ff.analysis.compare import compare_players, resolve_player
from ff.analysis.standings import (
    _valid_live_bracket_rows,
    _validate_draft_order,
    finish_ranks_by_round as _finish_ranks_by_round,
    league_draft_orders,
)
from ff.analysis.lineup import game_locked
from ff.analysis.news import attach_news_impacts
from ff.analysis.weekly_waivers import weekly_waiver_shortlist, weekly_waivers
from ff.analysis import (
    analyze_league_windows,
    analyze_trade,
    assess_toilet_bowl_incentive,
    offer_verdict,
    audit_roster,
    available,
    detect_season_phase,
    evaluate_trade_filters,
    find_arbitrage_movers,
    ir_eligible_statuses,
    my_picks,
    optimal_lineup,
    pick_ledger,
    position_deltas,
    secondary_position_deltas,
    projected_points,
    simulate_season,
    rank_fits,
    top_movers,
    value_all_rosters,
    value_roster,
    waiver_targets,
)
from ff.class_cli import TAG_STYLES, class_app
from ff.contracts import (
    Asset,
    DraftOrderRules,
    Lineup,
    MockDraftResult,
    NewsReview,
    PickOutlook,
    PickProspectOdds,
    Roster,
    RosterValuation,
    SeasonPhase,
    StandingProjection,
    TeamPicks,
    TeamWindow,
)
from ff.contracts.models import PlayerComparison, WeeklyContext, WeeklyWaivers
from ff.core.config import Config, config_exists, keep_saved_settings, load_config, save_config
from ff.news import review_players
from ff.projections import ProjectionsClient
from ff.prospects import ProspectClient, ProspectStore
from ff.qa import render_qa_footer, render_qa_full_report, run_qa
from ff.services.llm.dispatcher import dispatch_tool
from ff.services.llm.onboarding import onboard_user
from ff.services.llm.runner import SUPPORTED_BACKENDS, TerminalRunner
from ff.services.llm.tools import ALLOWED_TOOLS, TOOL_SCHEMAS
from ff.services.weekly import load_weekly
from ff.sleeper import SleeperClient, build_rosters, detect_format, player_name
from ff.values import ValueBook, ValuesClient, normalize_name, normalize_pick
from ff.values.calculators_live import check_calculators

app = typer.Typer(add_completion=False, help="Manage a Sleeper dynasty league with free data.")
config_app = typer.Typer(help="Manage configuration settings.")
app.add_typer(config_app, name="config")
app.add_typer(class_app, name="class")
console = Console()


@app.callback()
def main_callback(
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        envvar="FF_FORMAT",
        help="Output format: rich, plain, or json.",
    ),
    no_color: bool = typer.Option(
        False,
        "--no-color",
        help="Disable ANSI colors and styling (also honors NO_COLOR).",
    ),
) -> None:
    """Manage a Sleeper dynasty league with free data."""
    try:
        configure_output(fmt=output_format, no_color=no_color)
    except ValueError as e:
        emit_error(str(e), console=console)
        raise typer.Exit(1)


# --- shared plumbing -----------------------------------------------------

def _fail(msg: str) -> NoReturn:
    emit_error(msg, console=console)
    raise typer.Exit(1)


def _guard(fn: Callable) -> Callable:
    """Turn the two expected real-world failures into a clean one-line error
    instead of a traceback: an unreachable/erroring API, and a corrupt config.
    Preserves the wrapped signature so Typer still sees the command's options."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except requests.exceptions.RequestException as e:
            _fail(f"could not reach a football data provider ({e}). Check your connection and retry.")
        except (ValidationError, json.JSONDecodeError):
            _fail("config is corrupt or out of date. Run `ff setup <sleeper-username>` to rebuild it.")
        except ValueError as e:
            _fail(str(e))

    wrapper.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]  # keep Typer's option parsing
    return wrapper


def _load() -> Tuple[Config, SleeperClient]:
    if not config_exists():
        _fail("no league configured. Run `ff setup <sleeper-username>` first.")
    cfg = load_config()
    sc = SleeperClient()
    try:
        league = sc.league(cfg.league_id)
        if league:
            fresh_fmt = detect_format(league)
            if fresh_fmt != cfg.format:
                cfg.format = fresh_fmt
                try:
                    save_config(cfg)
                except Exception:
                    pass
    except Exception:
        pass
    return cfg, sc


def _book(
    cfg: Config,
    include_secondary: bool = True,
    fresh: bool = False,
    sc: Optional[SleeperClient] = None,
    secondary: str = "dp",
    ktc_file: Optional[Path] = None,
) -> ValueBook:
    fmt = cfg.format
    if sc is not None:
        try:
            league = sc.league(cfg.league_id)
            if league:
                fmt = detect_format(league)
        except Exception:
            pass
    client = ValuesClient(secondary=secondary, ktc_file=ktc_file)
    return client.fetch(
        fmt,
        include_secondary=include_secondary,
        fresh=fresh,
        secondary=secondary,
        ktc_file=ktc_file,
    )


def _league_rosters(cfg: Config, sc: SleeperClient) -> List[Roster]:
    return build_rosters(sc.rosters(cfg.league_id), sc.league_users(cfg.league_id))


def _trending_adds(sc: SleeperClient, limit: int) -> List[Dict[str, Any]]:
    """Trending-add candidates for waiver ranking: three per requested row, at least 50."""
    return sc.trending(kind="add", limit=max(limit * 3, 50))


def _pick_window(sc: SleeperClient, cfg: Config, league: Dict[str, Any],
                 years: int = 2, rounds: Optional[int] = None) -> Tuple[List[str], int]:
    """(future seasons, rookie rounds per season) for a pick ledger."""
    # "Future" starts after the latest draft's season: once a year's rookie
    # draft exists its picks live on the draft board (`ff draft`), not here.
    latest = _active_draft(sc, cfg.league_id)
    base = int((latest or {}).get("season") or league.get("season") or cfg.season)
    start = base + 1 if latest else base
    seasons = [str(start + i) for i in range(max(1, years))]
    # Future rookie drafts are sized by the league's draft_rounds setting; the
    # latest draft's own round count is only a fallback because in a first-year
    # league that draft is the startup, whose 20+ rounds would fabricate future
    # picks. --rounds overrides both (the year-one escape hatch).
    rounds_n = int(rounds
                   or (league.get("settings") or {}).get("draft_rounds")
                   or (((latest or {}).get("settings")) or {}).get("rounds")
                   or 4)
    return seasons, rounds_n


_WINDOW_MODES = ("auto", "contend", "rebuild")


def _validate_window_mode(mode: Optional[str]) -> Optional[str]:
    if mode is None:
        return None
    clean = mode.lower()
    if clean not in _WINDOW_MODES:
        _fail("--mode must be auto, contend, or rebuild.")
    return clean


def _league_windows(
    sc: SleeperClient,
    cfg: Config,
    book: ValueBook,
    rosters: List[Roster],
    valuations: List[RosterValuation],
    *,
    league: Optional[Dict[str, Any]] = None,
    players_meta: Optional[Dict[str, Any]] = None,
    mode_override: Optional[str] = None,
    target_roster_id: Optional[int] = None,
    window_mode: Optional[str] = None,
    ledger: Optional[List[TeamPicks]] = None,
    season_phase: Optional[SeasonPhase] = None,
    season_sim: Optional[List[StandingProjection]] = None,
    next_season: Optional[str] = None,
) -> List[TeamWindow]:
    """Compute competitive windows and duration flags across all league rosters."""
    league_data = league if league is not None else (sc.league(cfg.league_id) or {})
    meta = players_meta if players_meta is not None else sc.players()
    phase = season_phase if season_phase is not None else detect_season_phase(sc.state())

    sim = season_sim
    if sim is None:  # tier picks by projected finish, like `ff power`, `ff picks` and `ff ask`
        sim = _season_sim_safe(cfg, sc, league_data, rosters)

    resolved_next_season = next_season
    seasons_for_ledger: Optional[List[str]] = None
    rounds_for_ledger: Optional[int] = None
    if ledger is None and cfg.format.is_dynasty and hasattr(sc, "traded_picks") and hasattr(sc, "drafts"):
        seasons_for_ledger, rounds_for_ledger = _pick_window(sc, cfg, league_data)
        if resolved_next_season is None and seasons_for_ledger:
            resolved_next_season = seasons_for_ledger[0]
        if sim:
            ranks, r1_ranks, _ = _finish_ranks_by_round(sim, valuations)
        else:
            ranks = {v.roster_id: v.power_rank for v in valuations}
            r1_ranks = None
        traded = sc.traded_picks(cfg.league_id)
        ledger = pick_ledger(
            rosters,
            traded,
            book,
            ranks,
            seasons=seasons_for_ledger,
            rounds=rounds_for_ledger,
            round1_ranks=r1_ranks,
        )
    elif resolved_next_season is None and ledger:
        seasons_in_ledger = sorted({str(pk.season) for tp in ledger for pk in tp.picks})
        if seasons_in_ledger:
            resolved_next_season = seasons_in_ledger[0]
    elif resolved_next_season is None and hasattr(sc, "drafts"):
        seasons_for_ledger, _ = _pick_window(sc, cfg, league_data)
        if seasons_for_ledger:
            resolved_next_season = seasons_for_ledger[0]

    resolved_mode = (
        (cfg.window_mode if target_roster_id is not None else "auto")
        if window_mode is None
        else window_mode
    )
    return analyze_league_windows(
        rosters,
        valuations,
        book,
        league_data.get("roster_positions") or [],
        season_phase=phase,
        pick_ledger=ledger,
        players_meta=meta,
        is_dynasty=cfg.format.is_dynasty,
        window_mode=resolved_mode,
        mode_override=mode_override,
        target_roster_id=target_roster_id,
        draft_order=cfg.draft_order,
        season_sim=sim,
        next_season=resolved_next_season,
    )


def _season_schedule_data(
    cfg: Config,
    sc: SleeperClient,
    league: Dict[str, Any],
    rosters: List[Roster],
) -> Tuple[Dict[int, List[float]], List[List[Tuple[int, int]]], int, bool]:
    """Completed weekly scores, remaining pairings, playoff team count, and median flag."""
    settings = league.get("settings") or {}
    median = bool(settings.get("league_average_match"))
    playoff_teams = int(settings.get("playoff_teams") or 6)
    done = max((r.wins + r.losses + r.ties for r in rosters), default=0) // (2 if median else 1)
    if not done:
        return {}, [], playoff_teams, median
    start = int(settings.get("start_week") or 1)
    end = int(settings.get("playoff_week_start") or 15)
    scores: Dict[int, List[float]] = {r.roster_id: [] for r in rosters}
    remaining: List[List[Tuple[int, int]]] = []
    for week in range(start, end):
        final = week < start + done
        # one TTL for every week: a file cached while the week was live must not be reused as final
        rows = sc.matchups(cfg.league_id, week, ttl=1800)
        games: Dict[int, List[int]] = {}
        for m in rows:
            if m.get("matchup_id") is None or m.get("roster_id") not in scores:
                continue
            if final:
                scores[m["roster_id"]].append(float(m.get("points") or 0))
            else:
                games.setdefault(m["matchup_id"], []).append(m["roster_id"])
        if not final:
            remaining.append([(g[0], g[1]) for g in games.values() if len(g) == 2])
    return scores, remaining, playoff_teams, median


def _live_losers_bracket(
    cfg: Config,
    sc: Any,
    remaining: Sequence[Sequence[Tuple[int, int]]],
) -> Tuple[Optional[List[Dict[str, Any]]], bool]:
    """Fetch and validate Sleeper `losers_bracket` when lottery is active and regular season is done."""
    if cfg.draft_order.round1_mode != "toilet_bowl_lottery" or remaining:
        return None, False
    if not hasattr(sc, "losers_bracket"):
        return None, False
    try:
        raw = sc.losers_bracket(cfg.league_id)
    except requests.exceptions.RequestException:
        return None, False
    if not raw or not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return None, False
    inferred_teams = {
        row[key]
        for row in raw
        if isinstance(row, dict)
        for key in ("t1", "t2")
        if not isinstance(row.get(f"{key}_from"), dict)
        and isinstance(row.get(key), int)
        and not isinstance(row.get(key), bool)
    }
    if not inferred_teams:
        return None, False
    valid = _valid_live_bracket_rows(raw, inferred_teams)
    if valid is None:
        return None, False
    return valid, True


def _run_season_sim(
    cfg: Config,
    sc: SleeperClient,
    league: Dict[str, Any],
    rosters: List[Roster],
) -> Tuple[List[StandingProjection], bool, bool]:
    """Run season simulation and report `(projections, regular_season_done, live_bracket_used)`."""
    scores, remaining, playoff_teams, median = _season_schedule_data(cfg, sc, league, rosters)
    if not scores:
        return [], False, False
    bracket, live_ok = _live_losers_bracket(cfg, sc, remaining)
    sim = simulate_season(
        rosters,
        scores,
        remaining,
        median_game=median,
        playoff_teams=playoff_teams,
        draft_order=cfg.draft_order,
        losers_bracket=bracket,
    )
    if live_ok and bracket is not None:
        non_playoff_set = {p.roster_id for p in sim if p.playoff_odds < 0.50}
        live_ok = _valid_live_bracket_rows(bracket, non_playoff_set) is not None
    return sim, not remaining, live_ok


def _season_sim(cfg: Config, sc: SleeperClient, league: Dict[str, Any],
                rosters: List[Roster]) -> List[StandingProjection]:
    """Simulated rest of the regular season; empty before the first game."""
    return _run_season_sim(cfg, sc, league, rosters)[0]


def _current_week(state: Dict[str, Any]) -> int:
    """The NFL week whose lineup is still open: the later of Sleeper's `week` and
    `display_week`, never below 1.

    The two flip at different times around the turn of a week, in either order
    (Sleeper returned week 4 / display_week 3 on Tuesday 2026-09-29, after week 3
    ended; its docs example shows week 2 / display_week 3), so neither is safe alone.
    """
    return max(1, int(state.get("week") or 0), int(state.get("display_week") or 0))


class _LazyContext(dict):
    """Lazy evaluation context for LLM dispatcher tools to avoid eager network/cache reads."""

    def __init__(self, cfg: Config, sc: SleeperClient, include_secondary: bool = True):
        super().__init__()
        self["config"] = cfg
        self["onboard_user"] = onboard_user
        self["season"] = str(cfg.season)
        self._cfg = cfg
        self._sc = sc
        self._include_secondary = include_secondary
        self._cache: Dict[str, Any] = {}

    def _get_league(self) -> Dict[str, Any]:
        if "_league" not in self._cache:
            self._cache["_league"] = self._sc.league(self._cfg.league_id) or {}
        return self._cache["_league"]

    def _get_state(self) -> Dict[str, Any]:
        if "_state" not in self._cache:
            self._cache["_state"] = self._sc.state() or {}
        return self._cache["_state"]

    def _get_pick_window(self) -> Tuple[List[str], int]:
        # One drafts read (uncached upstream) serves both 'seasons' and 'rounds'.
        if "_pick_window" not in self._cache:
            self._cache["_pick_window"] = _pick_window(self._sc, self._cfg, self._get_league())
        return self._cache["_pick_window"]

    def __getitem__(self, key: str) -> Any:
        if key in self:
            return super().__getitem__(key)
        val = self._compute(key)
        self[key] = val
        return val

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def _compute(self, key: str) -> Any:
        if key == "prepare_weekly":
            return lambda team: _prepare_weekly(self, team)
        if key == "rosters":
            return _league_rosters(self._cfg, self._sc)
        elif key == "value_book":
            return _book(self._cfg, include_secondary=self._include_secondary, sc=self._sc)
        elif key == "players_meta":
            return self._sc.players()
        elif key == "projections":
            week = self["week"]
            season = str(self._cfg.season)
            try:
                return ProjectionsClient().week(season, week)
            except Exception:
                return {}
        elif key == "scoring":
            return self._get_league().get("scoring_settings") or {}
        elif key == "roster_positions":
            return self._get_league().get("roster_positions") or []
        elif key == "traded_picks":
            return self._sc.traded_picks(self._cfg.league_id)
        elif key == "season_sim":
            return _season_sim(self._cfg, self._sc, self._get_league(), self["rosters"])
        elif key == "losers_bracket":
            draft_order = getattr(self._cfg, "draft_order", None)
            if getattr(draft_order, "round1_mode", None) != "toilet_bowl_lottery":
                return None
            if not hasattr(self._sc, "matchups") or not hasattr(self._sc, "losers_bracket"):
                return None
            try:
                sched = self["season_schedule"]
            except requests.exceptions.RequestException:
                return None
            scores = sched[0] if isinstance(sched, tuple) and len(sched) >= 2 else {}
            if not scores:
                return None
            remaining = sched[1]
            return _live_losers_bracket(self._cfg, self._sc, remaining)[0]
        elif key == "season_schedule":
            if hasattr(self._sc, "matchups"):
                return _season_schedule_data(self._cfg, self._sc, self._get_league(), self["rosters"])
            settings = self._get_league().get("settings") or {}
            return {}, [], int(settings.get("playoff_teams") or 6), bool(settings.get("league_average_match"))
        elif key == "playoff_teams":
            settings = self._get_league().get("settings") or {}
            return int(settings.get("playoff_teams") or 6)
        elif key == "seasons":
            return self._get_pick_window()[0]
        elif key == "rounds":
            return self._get_pick_window()[1]
        elif key == "state":
            return self._get_state()
        elif key == "week":
            state = self._get_state()
            return _current_week(state)
        elif key == "taxi_slots":
            settings = self._get_league().get("settings") or {}
            return int(settings.get("taxi_slots") or 0)
        elif key == "reserve_slots":
            settings = self._get_league().get("settings") or {}
            return int(settings.get("reserve_slots") or 0)
        elif key == "taxi_allow_vets":
            settings = self._get_league().get("settings") or {}
            return bool(settings.get("taxi_allow_vets"))
        elif key == "taxi_years":
            settings = self._get_league().get("settings") or {}
            return settings.get("taxi_years")
        elif key == "ir_statuses":
            return ir_eligible_statuses(self._get_league().get("settings") or {})
        raise KeyError(key)


def _analysis_ctx(cfg: Config, sc: SleeperClient, include_secondary: bool = True) -> _LazyContext:
    """I/O bundle the LLM dispatcher needs so tools see the same data as `ff` commands."""
    return _LazyContext(cfg, sc, include_secondary)


def _prepare_weekly(ctx: _LazyContext, team: Optional[str]) -> Roster:
    """Refresh one consistent current-week snapshot for every weekly entry point."""
    cfg, sc = ctx._cfg, ctx._sc
    ctx._cache["_state"] = state = sc.state(fresh=True) or {}
    ctx._cache["_league"] = sc.league(cfg.league_id, fresh=True)
    ctx["week"] = _current_week(state)
    if str(state.get("season")) != str(cfg.season):
        raise ValueError("The configured season is not current. Run `ff setup <username>`.")
    if ctx._get_league().get("season_type", "regular") != "regular":
        raise ValueError("Weekly advice supports regular-season leagues only.")
    ctx["rosters"] = build_rosters(sc.rosters(cfg.league_id, fresh=True), sc.league_users(cfg.league_id))
    target = next((r for r in ctx["rosters"] if str(r.roster_id) == team), None)
    if target is None:
        target = _pick_roster(ctx["rosters"], team, cfg.user_id)
    if target is None:
        raise ValueError("Could not find that team in the fresh roster snapshot.")
    candidates = None
    if ctx.get("weekly_candidates", False):
        ctx["projections"], candidates = ProjectionsClient().snapshot(str(cfg.season), ctx["week"], fresh=True)
    else:
        ctx["projections"] = ProjectionsClient().week(str(cfg.season), ctx["week"], fresh=True)
    if not ctx["projections"]:
        raise ValueError(f"No projections available for {cfg.season} week {ctx['week']}.")
    ctx["weekly"], ctx["players_meta"] = load_weekly(
        sc, cfg.league_id, target, str(cfg.season), ctx["week"], ctx._get_league(), ctx["players_meta"], candidate_meta=candidates)
    ctx["weekly_team"] = str(target.roster_id)
    return target


def _signed(n: int) -> str:
    return f"+{n:,}" if n > 0 else f"{n:,}"


def _has_secondary(book: ValueBook) -> bool:
    return bool(book.secondary_map) or any(a.secondary_value is not None for a in book.assets)


def _secondary_short(book: ValueBook) -> str:
    if book.secondary_source == "dp" or book.secondary_label == "DynastyProcess":
        return "DP"
    if book.secondary_label and book.secondary_label.lower() != "none":
        return book.secondary_label
    return "KTC"


def _secondary_name(book: ValueBook) -> str:
    if book.secondary_label == "KTC":
        return "KeepTradeCut"
    if book.secondary_label and book.secondary_label.lower() != "none":
        return book.secondary_label
    return "Secondary market"


def _ktc_site_verdict(evaluation: Any) -> str:
    """KTC's own verdict wording: 'Fair Trade', or who it favors, on its measure (the
    gap as a share of both sides, fair at 5% or less)."""
    site_pct = evaluation.secondary_site_pct or 0.0
    larger = evaluation.secondary_pct_diff or 0.0
    if evaluation.secondary_is_fair():
        return f"[bold yellow]Fair Trade[/] ({site_pct:.1f}% of both sides)"
    who = "you" if (evaluation.secondary_delta or 0) > 0 else "them"
    color = "green" if who == "you" else "red"
    return (f"[bold {color}]favors {who}[/] by {abs(evaluation.secondary_delta or 0):,} "
            f"({larger:.1f}% of the larger side; {site_pct:.1f}% of both)")


def _secondary_verdict(evaluation: Any) -> str:
    """Render the active secondary market's verdict line."""
    if evaluation.effective_secondary_source() == "dp":
        net = evaluation.secondary_delta or 0
        pct = evaluation.secondary_pct_diff or 0.0
        if pct <= 5.0:
            return f"[bold yellow]fair[/] - within {pct:.0f}%"
        if net > 0:
            return f"[bold green]you win[/] by {_signed(net)} ({pct:.0f}%)"
        return f"[bold red]you lose[/] by {_signed(net)} ({pct:.0f}%)"
    return _ktc_site_verdict(evaluation)


def _print_offer_rule(evaluation: Any, book: ValueBook, *, fc_only: bool = False) -> Any:
    """The offer rule on site-matching numbers, or why it cannot be judged."""
    check_ktc = (not fc_only) and book.secondary_source == "ktc"
    problems = check_calculators(book.secondary_html, check_ktc=check_ktc)
    v = offer_verdict(evaluation, calculator_problems=problems, fc_only=fc_only)
    if is_json():
        return v
    sec_label = v.secondary_label or book.secondary_label or "KTC"
    sec_short = _secondary_short(book)
    if fc_only:
        rule = f"FC-only mode: under {v.threshold_pct:g}% in FantasyCalc"
        if v.status == "CANNOT_JUDGE":
            render_line(f"[bold yellow]offer rule: cannot judge[/] ({rule}): " + "; ".join(v.reasons), console=console)
        else:
            mark = "[bold green]PASS[/]" if v.passes else "[bold red]FAIL[/]"
            render_line(f"offer rule: {mark} ({rule}): FC {v.fc_pct:.2f}%", console=console)
        return v

    is_dp = (v.secondary_source or book.secondary_source) == "dp"
    if is_dp:
        rule = f"under {v.threshold_pct:g}% in FantasyCalc and {sec_label}"
    else:
        rule = f"under {v.threshold_pct:g}% in FantasyCalc and {sec_label}, and {sec_label} says Fair"

    if v.status == "CANNOT_JUDGE":
        render_line(f"[bold yellow]offer rule: cannot judge[/] ({rule}): " + "; ".join(v.reasons), console=console)
    else:
        mark = "[bold green]PASS[/]" if v.passes else "[bold red]FAIL[/]"
        sec_pct = v.secondary_pct if v.secondary_pct is not None else v.ktc_pct
        sec_pct_str = f"{sec_pct:.2f}%" if sec_pct is not None else "--%"
        if is_dp:
            render_line(f"offer rule: {mark} ({rule}): FC {v.fc_pct:.2f}%, {sec_short} {sec_pct_str}", console=console)
        else:
            render_line(
                f"offer rule: {mark} ({rule}): FC {v.fc_pct:.2f}%, {sec_label} {sec_pct_str}, "
                f"{sec_label} site {'Fair' if v.ktc_site_fair else 'Favors one side'}",
                console=console,
            )
    return v


def _print_provenance(book: ValueBook, cfg: Config, include_secondary: bool) -> None:
    """Where the numbers came from, so nobody has to go check the sites."""
    def at(ts: Optional[float]) -> str:
        return datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "?"
    fmt = cfg.format
    fc_tep = fmt.fantasycalc_tep()
    parts = [f"FantasyCalc {at(book.fetched_at)} ({fmt.label()}" + (f", tep={fc_tep}" if fc_tep else "") + ")"]
    if include_secondary and _has_secondary(book):
        if book.secondary_source == "dp":
            parts.append(
                f"{book.secondary_label} {at(book.secondary_fetched_at)} "
                f"({'SF' if fmt.superflex else '1QB'})"
            )
        elif book.secondary_top:
            tier = ["", " TE+", " TE++"][fmt.ktc_tep_tier()]
            parts.append(
                f"{book.secondary_label} {at(book.secondary_fetched_at)} "
                f"({'SF' if fmt.superflex else '1QB'}{tier}, top {book.secondary_top:,})"
            )
    render_line("[dim]values: " + " | ".join(parts) + "[/]", console=console)


def _print_secondary_notes(book: ValueBook) -> None:
    """Print secondary-market caveat notes once."""
    for note in dict.fromkeys(book.secondary_notes):
        render_line(f"[yellow]note: {note}[/]", console=console)


def _ktc_missing(book: ValueBook) -> str:
    """Why a secondary number is missing, so a FantasyCalc-only fallback is never silent."""
    name = _secondary_name(book)
    if _has_secondary(book):
        return f"{name} has no value for part of this; showing FantasyCalc only."
    return f"{name} values are unavailable right now; showing FantasyCalc only."


def _secondary_down(book: ValueBook) -> str:
    return f"{_secondary_name(book)} values are unavailable right now"


# --- setup ---------------------------------------------------------------

@app.command()
@_guard
def setup(
    username: str = typer.Argument(..., help="Your Sleeper username."),
    season: Optional[str] = typer.Option(None, help="Season year; defaults to current."),
    league_id: Optional[str] = typer.Option(None, help="Skip selection; use this league id."),
    league_index: Optional[int] = typer.Option(
        None, "--league-index", "-n",
        help="Pick the Nth league non-interactively (index from the printed list)."),
) -> None:
    """Find your dynasty league, auto-detect its format, and save it."""
    sc = SleeperClient()
    season_val = str(season or sc.state().get("season") or "")

    # Always resolve the user so user_id is saved even when --league-id is given;
    # otherwise `ff roster` cannot tell which team is yours.
    user = sc.user(username)
    raw_uid = user.get("user_id") if user else None
    if not raw_uid:
        _fail(f"no Sleeper user named '{username}'.")
    user_id = str(raw_uid)

    if not league_id:
        leagues = sc.user_leagues(user_id, season_val)
        if not leagues:  # offseason: this season's leagues may not exist yet
            prev = sc.state().get("previous_season")
            if prev:
                season_val = str(prev)
                leagues = sc.user_leagues(user_id, season_val)
        if not leagues:
            _fail(f"no leagues for '{username}' in {season_val}.")
        if len(leagues) == 1:
            chosen = leagues[0]
        elif league_index is not None:
            if league_index < 0 or league_index >= len(leagues):
                _fail(f"--league-index {league_index} out of range (0-{len(leagues) - 1}).")
            chosen = leagues[league_index]
        else:
            if is_json():
                _fail("multiple leagues found; --format json requires --league-index N or --league-id <id>.")
            render_line(f"[bold]{username}[/] is in {len(leagues)} leagues for {season_val}:", console=console)
            for i, lg in enumerate(leagues):
                render_line(
                    f"  [cyan]{i}[/]  {lg.get('name')}  "
                    f"({lg.get('total_rosters')} teams)  [dim]id={lg.get('league_id')}[/]",
                    console=console,
                )
            if not sys.stdin.isatty():
                _fail("multiple leagues and no interactive terminal. "
                      "Re-run with --league-index N or --league-id <id>.")
            idx = typer.prompt("pick one", type=int)
            if idx < 0 or idx >= len(leagues):
                _fail("selection out of range.")
            chosen = leagues[idx]
        league_id = chosen["league_id"]

    league = sc.league(league_id)
    if not league:
        _fail(f"could not find Sleeper league with id '{league_id}'.")
    if not season and league.get("season"):
        season_val = str(league["season"])
    fmt = detect_format(league)
    cfg = Config(
        league_id=league_id,
        season=int(season_val),
        name=league.get("name", ""),
        league_name=league.get("name", ""),
        format=fmt,
        username=username,
        user_name=username,
        user_id=user_id,
    )
    cfg = keep_saved_settings(cfg)
    path = save_config(cfg)
    qa_rep = run_qa("setup", config=cfg)
    if is_json():
        emit_json({"config": cfg, "path": str(path)}, qa_report=qa_rep)
        return
    render_panel(
        f"[bold green]Saved[/] [bold]{cfg.name}[/]\n"
        f"format: [cyan]{fmt.label()}[/]\n"
        f"league_id: {cfg.league_id}\n"
        f"config: {path}",
        title="ff setup",
        console=console,
    )
    render_qa_footer(qa_rep, console)


# --- roster --------------------------------------------------------------

@app.command()
@_guard
def roster(
    team: Optional[str] = typer.Argument(None, help="Team name; defaults to yours."),
    top: int = typer.Option(15, help="How many top assets to list."),
) -> None:
    """Price out a roster: total value, power rank, positions, top assets."""
    cfg, sc = _load()
    if team is None and not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>` so it records you, "
              "or pass a team name: ff roster \"<team>\".")
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    players_meta = sc.players()

    target = _pick_roster(rosters, team, cfg.user_id)
    if target is None:
        _fail("could not find that team. Try `ff power` to list teams.")

    valuations = value_all_rosters(rosters, book, players_meta)
    val = next(v for v in valuations if v.roster_id == target.roster_id)
    qa_rep = run_qa("roster", valuation=val, target_roster=target)
    if is_json():
        emit_json(
            {
                "valuation": val,
                "league_size": len(rosters),
                "top": top,
            },
            qa_report=qa_rep,
        )
        return

    header = (f"[bold]{val.team_name}[/]   value [bold cyan]{val.total_value:,}[/]   "
              f"power rank [bold]#{val.power_rank}[/]/{len(rosters)}   "
              f"starters {val.starters_value:,}")
    render_panel(header, title="roster", console=console)

    pos_rows = [
        (pos, f"{v:,}")
        for pos, v in sorted(val.by_position.items(), key=lambda x: x[1], reverse=True)
        if v
    ]
    render_table("by position", ("pos", ("value", "right")), pos_rows, show_edge=False, console=console)

    t_cols = [
        (c, "right" if c in ("value", "ovr", "30d", "age") else "left")
        for c in ("player", "pos", "role", "age", "value", "ovr", "30d")
    ]
    t_rows = []
    for a in val.assets[:top]:
        name_cell = f"{a.name} [bold red]{a.injury_tag}[/]" if a.injury_tag else a.name
        t_rows.append((
            name_cell,
            a.position or "-",
            a.depth_role,
            f"{a.age:.0f}" if a.age else "-",
            f"{a.value:,}",
            str(a.overall_rank or "-"),
            _signed(a.trend_30day) if a.trend_30day else "-",
        ))
    render_table(f"top {top} assets", t_cols, t_rows, console=console)
    if val.unvalued:
        render_line(f"[dim]{len(val.unvalued)} unvalued (K/DEF/deep bench) not shown.[/]", console=console)
    render_line("[dim]value counts rostered players only, not your draft picks.[/]", console=console)
    render_qa_footer(qa_rep, console)


def _pick_roster(rosters: List[Roster], team: Optional[str],
                 user_id: Optional[str]) -> Optional[Roster]:
    if team:
        return find_team(rosters, team)
    if user_id:
        for r in rosters:
            if r.owner_id == user_id:
                return r
    # No silent rosters[0] fallback: returning the wrong team is worse than a
    # clear failure. Callers handle None.
    return None


# --- power ---------------------------------------------------------------

@app.command()
@_guard
def power() -> None:
    """League power rankings by total dynasty value."""
    cfg, sc = _load()
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    players_meta = sc.players()
    valuations = value_all_rosters(rosters, book, players_meta)
    by_id = {r.roster_id: r for r in rosters}
    mine = _pick_roster(rosters, None, cfg.user_id)
    league = sc.league(cfg.league_id) or {}
    sim = _season_sim(cfg, sc, league, rosters)
    seasons, rounds_n = _pick_window(sc, cfg, league, 3)
    later_ranks, r1_ranks, _ = _finish_ranks_by_round(sim, valuations)
    ledger = pick_ledger(
        rosters,
        sc.traded_picks(cfg.league_id),
        book,
        later_ranks,
        seasons=seasons,
        rounds=rounds_n,
        round1_ranks=r1_ranks,
    )
    windows = _league_windows(
        sc, cfg, book, rosters, valuations,
        league=league,
        players_meta=players_meta,
        target_roster_id=mine.roster_id if mine else None,
        window_mode=cfg.window_mode if mine else "auto",
        ledger=ledger,
        season_sim=sim,
        next_season=seasons[0],
    )
    win_by_id = {w.roster_id: w for w in windows}
    pick_value = {tp.roster_id: tp.total_value for tp in ledger}
    total = {v.roster_id: v.total_value + pick_value.get(v.roster_id, 0) for v in valuations}
    total_rank = {rid: i for i, rid in enumerate(sorted(total, key=lambda k: -total[k]), 1)}

    qa_rep = run_qa("power", valuations=valuations, rosters=rosters)
    if is_json():
        rankings_json = []
        for v in valuations:
            r = by_id[v.roster_id]
            w = win_by_id.get(v.roster_id)
            rankings_json.append({
                "power_rank": v.power_rank,
                "roster_id": v.roster_id,
                "team_name": v.team_name,
                "player_value": v.total_value,
                "pick_value": pick_value.get(v.roster_id, 0),
                "total_value": total[v.roster_id],
                "total_rank": total_rank[v.roster_id],
                "wins": r.wins,
                "losses": r.losses,
                "ties": r.ties,
                "points_for": r.points_for,
                "max_pf": r.max_pf,
                "window": w.effective_target if w is not None else None,
                "window_source": w.target_source if w is not None else None,
            })
        emit_json(
            {
                "league": cfg.name,
                "format": cfg.format,
                "seasons": seasons,
                "rankings": rankings_json,
                "valuations": valuations,
            },
            qa_report=qa_rep,
        )
        return

    t_cols = [
        (c, "left" if c in ("team", "record", "window") else "right")
        for c in ("#", "team", "players", "picks", "total", "total #", "record", "pts for", "max pf", "window")
    ]
    t_rows = []
    for v in valuations:
        r = by_id[v.roster_id]
        max_pf_cell = f"{r.max_pf:.0f}" if r.max_pf > 0 else "-"
        w = win_by_id.get(v.roster_id)
        if w is None:
            win_cell = "-"
        else:
            win_cell = "MIDDLE" if w.effective_target == "middle_trap" else w.effective_target.upper()
            if w.target_source == "config":
                win_cell += "*"
        t_rows.append((
            str(v.power_rank),
            v.team_name,
            f"{v.total_value:,}",
            f"{pick_value.get(v.roster_id, 0):,}",
            f"{total[v.roster_id]:,}",
            str(total_rank[v.roster_id]),
            f"{r.wins}-{r.losses}" + (f"-{r.ties}" if r.ties else ""),
            f"{r.points_for:.0f}",
            max_pf_cell,
            win_cell,
        ))
    render_table(f"{cfg.name} - power rankings ({cfg.format.label()})", t_cols, t_rows, console=console)
    render_line(
        f"[dim]# ranks rostered players (who wins now); picks = {seasons[0]}-{seasons[-1][2:]} "
        "draft capital (`ff picks`); total = both, the long-run asset base. "
        "Playoff odds: `ff standings`.[/]",
        console=console,
    )
    render_qa_footer(qa_rep, console)


# --- window --------------------------------------------------------------

@app.command()
@_guard
def window(
    team: Optional[str] = typer.Argument(None, help="Team name; defaults to yours."),
    mode: Optional[str] = typer.Option(
        None, "--mode",
        help="Override target window: auto, contend, or rebuild.",
    ),
) -> None:
    """Diagnose competitive window, Max PF, middle-trap pivot, and RB exposure."""
    mode_clean = _validate_window_mode(mode)
    cfg, sc = _load()
    if team is None and not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>` so it records you, "
              "or pass a team name: ff window \"<team>\".")
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    target = _pick_roster(rosters, team, cfg.user_id)
    if target is None:
        _fail("could not find that team. Try `ff power` to list teams.")

    players_meta = sc.players()
    valuations = value_all_rosters(rosters, book, players_meta)
    league = sc.league(cfg.league_id) or {}
    is_mine = bool(cfg.user_id and target.owner_id == cfg.user_id)
    windows = _league_windows(
        sc, cfg, book, rosters, valuations,
        league=league,
        players_meta=players_meta,
        mode_override=mode_clean,
        target_roster_id=target.roster_id,
        window_mode=cfg.window_mode if is_mine else "auto",
    )
    tw = next(w for w in windows if w.roster_id == target.roster_id)
    qa_rep = run_qa("window", windows=windows, rosters=rosters)
    if is_json():
        emit_json({"window": tw, "league_size": len(windows)}, qa_report=qa_rep)
        return

    diag_display = "MIDDLE TRAP" if tw.diagnosed == "MIDDLE_TRAP" else tw.diagnosed
    diag_style = {"CONTEND": "green", "MIDDLE TRAP": "yellow", "REBUILD": "cyan"}.get(diag_display, "white")
    target_style = {"contend": "green", "rebuild": "cyan", "middle_trap": "yellow"}.get(tw.effective_target, "white")
    max_pf_str = f"{tw.max_pf:.0f}" if tw.max_pf > 0 else "-"

    lines = [
        f"[bold]{tw.team_name}[/]   "
        f"Diagnosed: [bold {diag_style}]{diag_display}[/]   "
        f"Target: [bold {target_style}]{tw.effective_target}[/] ({tw.target_source})",
    ]
    if tw.pivot_lean:
        pivot_line = f"Pivot Lean: [bold]{tw.pivot_lean}[/]"
        if tw.pivot_reason:
            pivot_line += f" — {tw.pivot_reason}"
        lines.append(pivot_line)
    lines.extend([
        f"Win-Now Equity: [bold]#{tw.win_now_rank}[/]/{len(windows)} "
        f"(score {tw.win_now_score:.1f})   Max PF: {max_pf_str}   "
        f"Starters: {tw.starter_win_now_value:,}",
        f"Future Equity: [bold]#{tw.future_rank}[/]/{len(windows)} "
        f"(score {tw.future_score:.1f})   Dynasty Players: {tw.dynasty_player_value:,}   "
        f"Picks: {tw.pick_value:,}",
        f"Seasonal Liquidity: [bold]{tw.season_phase.label}[/] — {tw.season_phase.summary}",
    ])
    render_panel("\n".join(lines), title="Team Window", console=console)

    if tw.toilet_bowl is not None:
        tb = tw.toilet_bowl
        tb_style = {
            "WIN_TOILET_BOWL": "bold green",
            "NO_OWN_FIRST": "bold red",
            "PLAYOFF_BOUND": "cyan",
        }.get(tb.signal, "white")
        tb_lines = [f"Signal: [{tb_style}]{tb.signal}[/]"]
        if tb.expected_r1_slot is not None:
            odds_txt = f" (1.01: {tb.odds_101:.1%})" if tb.odds_101 is not None else ""
            later_txt = (
                f"   |   R2-4 exp slot: [bold]{tb.expected_later_slot:.1f}[/]"
                if tb.expected_later_slot is not None
                else ""
            )
            tb_lines.append(f"R1 exp slot: [bold]{tb.expected_r1_slot:.1f}[/]{odds_txt}{later_txt}")
        if tb.other_non_playoff_firsts:
            tb_lines.append(f"Other non-playoff 1sts held: {', '.join(tb.other_non_playoff_firsts)}")
        tb_lines.append(tb.summary)
        render_panel("\n".join(tb_lines), title="Toilet Bowl Incentive", console=console)

    if tw.flags:
        ft_cols = [
            (c, "right" if c in ("age", "value") else "left")
            for c in ("player", "pos", "age", "value", "flag", "reason")
        ]
        sev_styles = {"HIGH": "bold red", "MODERATE": "yellow", "INFO": "cyan"}
        ft_rows = []
        for fl in tw.flags:
            sev_style = sev_styles.get(fl.severity, "white")
            ft_rows.append((
                fl.name,
                fl.position or "-",
                f"{fl.age:.0f}" if fl.age is not None else "-",
                f"{fl.value:,}",
                f"[{sev_style}]{fl.severity}[/] {fl.kind}",
                fl.reason,
            ))
        render_table("Duration & RB Exposure", ft_cols, ft_rows, console=console)
    else:
        render_line("[green]No duration or RB exposure flags — roster aligns with current target.[/]", console=console)

    render_qa_footer(qa_rep, console)


# --- standings -----------------------------------------------------------

@app.command()
@_guard
def standings() -> None:
    """Standings with simulated playoff odds and projected rookie-draft slot."""
    cfg, sc = _load()
    league = sc.league(cfg.league_id) or {}
    rosters = _league_rosters(cfg, sc)
    sim, regular_done, live_bracket_used = _run_season_sim(cfg, sc, league, rosters)
    if not sim:
        _fail("no games played yet this season; standings start after week 1.")
    by_id = {r.roster_id: r for r in rosters}
    settings = league.get("settings") or {}
    is_lottery = cfg.draft_order.round1_mode == "toilet_bowl_lottery" or any(
        p.later_draft_slot is not None for p in sim
    )
    qa_rep = run_qa("standings", projections=sim, rosters=rosters)
    if is_json():
        standings_rows = []
        for i, p in enumerate(sim, 1):
            r = by_id[p.roster_id]
            standings_rows.append({
                "rank": i,
                "roster_id": p.roster_id,
                "team_name": p.team_name,
                "wins": r.wins,
                "losses": r.losses,
                "ties": r.ties,
                "points_for": r.points_for,
                "exp_wins": p.exp_wins,
                "playoff_odds": p.playoff_odds,
                "title_odds": p.title_odds,
                "draft_slot": p.draft_slot,
                "later_draft_slot": p.later_draft_slot,
                "lottery_odds_101": p.lottery_odds_101,
            })
        emit_json(
            {
                "league": cfg.name,
                "is_lottery": is_lottery,
                "regular_season_done": regular_done,
                "live_bracket_used": live_bracket_used,
                "standings": standings_rows,
                "projections": sim,
            },
            qa_report=qa_rep,
        )
        return

    cols = (
        ("#", "team", "record", "pts for", "exp wins", "playoffs", "title", "r1 slot", "1.01 %", "r2-4 slot")
        if is_lottery
        else ("#", "team", "record", "pts for", "exp wins", "playoffs", "title", "draft slot")
    )
    t_cols = [(c, "left" if c in ("team", "record") else "right") for c in cols]
    t_rows = []
    for i, p in enumerate(sim, 1):
        r = by_id[p.roster_id]
        mine = r.owner_id == cfg.user_id
        base_cells = [
            str(i),
            f"[bold]{p.team_name}[/]" if mine else p.team_name,
            f"{r.wins}-{r.losses}" + (f"-{r.ties}" if r.ties else ""),
            f"{r.points_for:.0f}",
            f"{p.exp_wins:.1f}",
            f"{p.playoff_odds:.0%}",
            f"{p.title_odds:.1%}" if p.title_odds is not None else "-",
        ]
        if is_lottery:
            odds_101_cell = f"{p.lottery_odds_101:.1%}" if p.lottery_odds_101 is not None else "-"
            later_cell = f"{p.later_draft_slot:.1f}" if p.later_draft_slot is not None else f"{p.draft_slot:.1f}"
            base_cells.extend([f"{p.draft_slot:.1f}", odds_101_cell, later_cell])
        else:
            base_cells.append(f"{p.draft_slot:.1f}")
        t_rows.append(base_cells)
    render_table(f"{cfg.name} - standings and outlook", t_cols, t_rows, console=console)
    if is_lottery:
        weights_txt = "/".join(str(w) for w in cfg.draft_order.lottery_weights)
        adv_txt = (
            "winner advances" if cfg.draft_order.toilet_bowl_advances == "winner" else "loser advances"
        )
        if live_bracket_used:
            bracket_note = (
                "Live Sleeper `losers_bracket` results are locked in "
                "(remaining bracket games, if any, simulated from PPG)."
            )
        elif regular_done:
            bracket_note = (
                "Live `losers_bracket` unavailable or incomplete; toilet bowl projected from PPG."
            )
        else:
            bracket_note = "Toilet bowl projected from simulated regular-season finishes and PPG."
        render_line(
            f"[dim]4,000 simulated finishes of the regular season (playoffs start week "
            f"{settings.get('playoff_week_start', '?')}, {settings.get('playoff_teams', '?')} teams): "
            f"Round 1 uses toilet-bowl lottery ({adv_txt}; weights {weights_txt}) for non-playoff teams; "
            f"Rounds 2-4 use strictly reverse regular-season standings (playoff teams last). "
            f"{bracket_note} Title plays a fixed bracket from the seeds (top seeds get byes). "
            f"Pick tiers in `ff picks` track Round 1 vs Rounds 2-4.[/]",
            console=console,
        )
    else:
        render_line(
            f"[dim]4,000 simulated finishes of the regular season (playoffs start week "
            f"{settings.get('playoff_week_start', '?')}, {settings.get('playoff_teams', '?')} teams): "
            "each team scores around its points per game, regressed toward the league "
            "average. Title plays a fixed bracket from the seeds (top seeds get byes). "
            "Draft slot assumes reverse order of standings, playoff teams last; "
            "it sets early/mid/late pick prices in `ff picks`.[/]",
            console=console,
        )
    render_qa_footer(qa_rep, console)


# --- plan ----------------------------------------------------------------

@app.command()
@_guard
def plan() -> None:
    """Your team in one page: where you stand and what to do about it now."""
    cfg, sc = _load()
    ctx = _analysis_ctx(cfg, sc, include_secondary=False)
    league = ctx._get_league()
    settings = league.get("settings") or {}
    rosters: List[Roster] = ctx["rosters"]
    me = _pick_roster(rosters, None, cfg.user_id)
    if me is None:
        _fail("your team is unknown. Re-run `ff setup <username>`.")
    book: ValueBook = ctx["value_book"]
    meta = ctx["players_meta"]
    valuations = value_all_rosters(rosters, book, meta)
    mine = next(v for v in valuations if v.roster_id == me.roster_id)
    sim = ctx["season_sim"]
    outlook = next((p for p in sim if p.roster_id == me.roster_id), None)
    later_ranks, r1_ranks, _ = _finish_ranks_by_round(sim, valuations)
    seasons, _ = _pick_window(sc, cfg, league, 3)
    ledger = pick_ledger(
        rosters,
        ctx["traded_picks"],
        book,
        later_ranks,
        seasons=seasons,
        rounds=ctx["rounds"],
        round1_ranks=r1_ranks,
    )
    pick_rank = next(i for i, tp in enumerate(ledger, 1) if tp.roster_id == me.roster_id)
    my_picks_value = ledger[pick_rank - 1].total_value
    my_tb = assess_toilet_bowl_incentive(
        me.roster_id, rosters, sim, ledger, cfg.draft_order, next_season=seasons[0]
    )
    winner_adv = cfg.draft_order.toilet_bowl_advances == "winner"
    my_tb_signal = my_tb.signal if (my_tb is not None and winner_adv) else None
    stance = trade_stance(
        mine.power_rank,
        len(rosters),
        outlook.playoff_odds if outlook else None,
        toilet_bowl_signal=my_tb_signal,
    )
    week = ctx["week"]
    deadline = int(settings.get("trade_deadline") or 0)
    # same FAB rule as `ff fab`: a budget counts only in FAAB (waiver_type 2) leagues
    budget = int(settings.get("waiver_budget") or 0) if settings.get("waiver_type") == 2 else 0

    head = [f"[bold]{me.team_name}[/]   {me.wins}-{me.losses}" + (f"-{me.ties}" if me.ties else "")]
    if outlook:
        if outlook.later_draft_slot is not None:
            odds_101_txt = (
                f" (1.01: {outlook.lottery_odds_101:.1%})"
                if outlook.lottery_odds_101 is not None
                else ""
            )
            head.append(
                f"playoff odds [bold]{outlook.playoff_odds:.0%}[/]   expected wins "
                f"{outlook.exp_wins:.1f}   R1 slot [bold]{outlook.draft_slot:.1f}[/]{odds_101_txt} | "
                f"R2-4 slot [bold]{outlook.later_draft_slot:.1f}[/]"
            )
        else:
            head.append(f"playoff odds [bold]{outlook.playoff_odds:.0%}[/]   expected wins "
                        f"{outlook.exp_wins:.1f}   projected draft slot [bold]{outlook.draft_slot:.1f}[/]")
    head.append(f"players {mine.total_value:,} (#{mine.power_rank}/{len(rosters)})   "
                f"picks {my_picks_value:,} (#{pick_rank}/{len(rosters)})")
    if my_tb is not None and my_tb.other_non_playoff_firsts:
        head.append(f"non-playoff {seasons[0]} 1sts held: {', '.join(my_tb.other_non_playoff_firsts)}")
    head.append(f"stance: [bold cyan]{stance}[/] - " + {
        "seller": "this season will not end in a title; turn points you cannot use into future value",
        "buyer": "you are in the hunt; turn future value into points now",
        "hold": "neither clearly in nor out; do not pay for either direction yet",
        "toilet_bowl": (
            "out of playoffs with own 1st; hold playable points through Weeks 15-17 "
            "for 1.01 lottery odds, then shop vets"
        ),
    }[stance])
    render_panel("\n".join(head), title=f"plan - week {week}", console=console)

    render_line("[bold]this week[/]", console=console)
    lu: Optional[Lineup] = None
    lineup_error: Optional[str] = None
    try:
        target = _prepare_weekly(ctx, None)
        active_pids = _active_roster_pids(target)
        weekly = ctx["weekly"]
        if weekly is not None and active_pids:
            weekly, _ = _with_weekly_news(weekly, active_pids, ctx["players_meta"], "start")
            ctx["weekly"] = weekly
        lu = optimal_lineup(target, ctx["projections"], ctx["scoring"], ctx["roster_positions"],
                            ctx["players_meta"], season=str(cfg.season), week=week, weekly=weekly)
        empty = sum(p == "0" for p in target.starters)
        swaps = len({s.player_id for s in lu.slots if s.player_id} - set(target.starters))
        if empty or swaps:
            render_line(
                f"  [yellow]lineup:[/] {swaps} better starter(s) on your bench"
                + (f", {empty} empty starting slot(s)" if empty else "") + " - run `ff lineup`",
                console=console,
            )
        else:
            render_line("  [green]lineup:[/] already optimal", console=console)
        for w in lu.warnings:
            if w.startswith("IR lock:") or "excluded by severe negative news" in w:
                render_line(f"  [red]{w}[/]", console=console)
    except (ValueError, requests.RequestException) as e:
        lineup_error = str(e)
        render_line(f"  [dim]lineup check unavailable: {e}[/]", console=console)
    audit = audit_roster(
        me, book, meta, roster_positions=league.get("roster_positions") or [],
        taxi_slots=int(settings.get("taxi_slots") or 0), reserve_slots=int(settings.get("reserve_slots") or 0),
        taxi_allow_vets=bool(settings.get("taxi_allow_vets")), taxi_years=settings.get("taxi_years"),
        is_superflex=bool(cfg.format.superflex), ir_statuses=ir_eligible_statuses(settings))
    for label, moves in (("IR", audit.ir_candidates), ("taxi", audit.taxi_candidates)):
        if moves:
            render_line(f"  [yellow]free roster room:[/] move {', '.join(s.name for s in moves)} to {label}", console=console)
    budget_info: Optional[Dict[str, Any]] = None
    if budget:
        left = sorted(((budget - r.fab_used, r.team_name) for r in rosters), reverse=True)
        budget_info = {
            "remaining": budget - me.fab_used,
            "total": budget,
            "league_max": left[0][0],
            "league_max_team": left[0][1],
        }
        render_line(
            f"  waiver budget: ${budget - me.fab_used} left of ${budget} "
            f"(most in the league: ${left[0][0]}, {left[0][1]}) - bid history in `ff fab`",
            console=console,
        )

    render_line("[bold]trades[/]", console=console)
    if deadline and week > deadline:
        render_line(f"  [dim]the trade deadline (week {deadline}) has passed; this is your offseason list.[/]", console=console)
    elif deadline:
        render_line(f"  trade deadline: week {deadline} ({deadline - week + 1} lineup week(s) left, this one included)", console=console)
    owner = {pid: r.team_name for r in rosters for pid in r.player_ids}
    sells = sell_candidates(mine.assets, stance)
    # Deal with teams going the other way: a seller's partners are the buyers.
    other = {"seller": "buyer", "buyer": "seller"}.get(stance)
    partner_ids = trade_partner_ids(
        me.roster_id, stance, rosters, valuations, sim, ledger, cfg.draft_order, seasons[0]
    )
    buys = buy_candidates(book, {a.id for a in book.assets} - partner_ids, stance)
    buy_title = (
        f"target these (on {other} rosters)"
        if other is not None
        else "target these (future youth & toilet-bowl points)"
    )
    for title, rows, col in (("shop these", sells, None),
                             (buy_title, buys, "owner")):
        if not rows:
            continue
        col_names = ("player", "pos", "age", "value", "win-now", *([col] if col else []), "why")
        t_cols = [(c, "right" if c in ("age", "value", "win-now") else "left") for c in col_names]
        t_rows = [
            (
                a.name,
                a.position or "-",
                f"{a.age:.0f}" if a.age else "-",
                f"{a.value:,}",
                f"{a.redraft_value:,}" if a.redraft_value else "-",
                *([owner.get(a.id, "free agent")] if col else []),
                why,
            )
            for a, why in rows
        ]
        render_table(title, t_cols, t_rows, title_justify="left", console=console)
    if not sells and not buys:
        render_line("  [dim]nothing on your roster or the market stands out for your stance.[/]", console=console)
    plan_pids = [a.id for a, _ in sells if not a.is_pick] + [a.id for a, _ in buys if not a.is_pick]
    news_rev: Optional[NewsReview] = None
    qa_rep = None
    if plan_pids:
        news_rev = review_players(plan_pids, meta, "trade")
        if not is_json():
            render_news_review(news_rev, console)
        qa_rep = run_qa("news_review", review=news_rev)
    if is_json():
        emit_json(
            {
                "team": me,
                "week": week,
                "stance": stance,
                "outlook": outlook,
                "valuation": mine,
                "pick_value": my_picks_value,
                "pick_rank": pick_rank,
                "league_size": len(rosters),
                "toilet_bowl": my_tb,
                "lineup": lu,
                "lineup_error": lineup_error,
                "audit": audit,
                "waiver_budget": budget_info,
                "trade_deadline": deadline,
                "sell_candidates": [{"asset": a, "why": why} for a, why in sells],
                "buy_candidates": [
                    {"asset": a, "owner": owner.get(a.id, "free agent"), "why": why}
                    for a, why in buys
                ],
                "news_review": news_rev,
            },
            qa_report=qa_rep,
        )
        return
    render_line(
        "[dim]value = FantasyCalc dynasty value; win-now = its redraft value on the same scale. "
        "Price any deal with `ff trade`. Stance uses `ff standings` odds once games exist, "
        "else roster rank. ff is read-only.[/]",
        console=console,
    )


# --- fab -----------------------------------------------------------------

def _fab_claims(cfg: Config, sc: SleeperClient) -> list:
    week = _current_week(sc.state() or {})
    return winning_bids([row for w in range(week + 1) for row in sc.transactions(cfg.league_id, w)])


@app.command()
@_guard
def fab(limit: int = typer.Option(12, help="How many recent contested claims to list.")) -> None:
    """Waiver budgets left and what this league has actually paid for claims."""
    cfg, sc = _load()
    league = sc.league(cfg.league_id) or {}
    budget = int((league.get("settings") or {}).get("waiver_budget") or 0)
    if (league.get("settings") or {}).get("waiver_type") != 2 or not budget:
        _fail("this league does not use a waiver budget (FAB).")
    rosters = _league_rosters(cfg, sc)
    meta = sc.players()
    claims = _fab_claims(cfg, sc)
    names = {r.roster_id: r.team_name for r in rosters}

    sorted_rosters = sorted(rosters, key=lambda r: r.fab_used)
    groups = [("all", claims), ("contested", [c for c in claims if c.bidders > 1])]
    groups += [(pos, [c for c in claims if (meta.get(c.player_id) or {}).get("position") == pos])
               for pos in ("QB", "RB", "WR", "TE")]
    summaries = {label: bid_summary([c.bid for c in group]) for label, group in groups}
    all_contested = [c for c in claims if c.runner_up is not None]
    contested = all_contested[:limit]
    over = statistics.median(c.bid - (c.runner_up or 0) for c in all_contested) if all_contested else None

    if is_json():
        emit_json({
            "budget": budget,
            "budgets": [
                {
                    "roster_id": r.roster_id,
                    "team_name": r.team_name,
                    "left": budget - r.fab_used,
                    "spent": r.fab_used,
                }
                for r in sorted_rosters
            ],
            "bid_summaries": {k: v for k, v in summaries.items() if v},
            "claims": claims,
            "contested_claims": [
                {
                    "week": c.week,
                    "player_id": c.player_id,
                    "player_name": player_name(c.player_id, meta),
                    "position": (meta.get(c.player_id) or {}).get("position"),
                    "winner": names.get(c.roster_id, "?"),
                    "bid": c.bid,
                    "runner_up": c.runner_up,
                    "bidders": c.bidders,
                }
                for c in contested
            ],
            "median_overpay": over,
        })
        return

    b_cols = [(c, "left" if c == "team" else "right") for c in ("team", "left", "spent")]
    b_rows = [
        (
            f"[bold]{r.team_name}[/]" if r.owner_id == cfg.user_id else r.team_name,
            f"${budget - r.fab_used}",
            f"${r.fab_used}",
        )
        for r in sorted_rosters
    ]
    render_table(f"waiver budgets (of ${budget})", b_cols, b_rows, console=console)

    if not claims:
        render_line("[dim]no waiver bids recorded this season yet.[/]", console=console)
        return
    w_cols = [(c, "left" if c == "group" else "right") for c in ("group", "claims", "median", "75th pct", "max")]
    w_rows = [
        (label, str(s["n"]), f"${s['median']:g}", f"${s['p75']:g}", f"${s['max']:g}")
        for label, s in summaries.items()
        if s
    ]
    render_table("winning bids this season", w_cols, w_rows, console=console)

    if contested:
        c_cols = [
            (c, "right" if c in ("bid", "next best", "bidders", "wk") else "left")
            for c in ("wk", "player", "pos", "winner", "bid", "next best", "bidders")
        ]
        c_rows = [
            (
                str(c.week),
                player_name(c.player_id, meta),
                (meta.get(c.player_id) or {}).get("position") or "-",
                names.get(c.roster_id, "?"),
                f"${c.bid}",
                f"${c.runner_up}",
                str(c.bidders),
            )
            for c in contested
        ]
        render_table("recent contested claims", c_cols, c_rows, console=console)
        render_line(f"[dim]winners of contested claims paid a median ${over:g} more than they needed to.[/]", console=console)
    render_line(
        "[dim]Sleeper shows a losing bid only when another team won the player, so "
        "uncontested claims have no 'next best'. A rival can never bid more than "
        "their budget left. ff is read-only; place bids in Sleeper.[/]",
        console=console,
    )


# --- picks ---------------------------------------------------------------

@app.command()
@_guard
def picks(
    team: Optional[str] = typer.Argument(None, help="Team name; omit for the whole league."),
    years: int = typer.Option(2, help="How many future seasons to show."),
    rounds: Optional[int] = typer.Option(None, help="Rookie rounds per season; "
                                         "overrides auto-detection."),
) -> None:
    """Future draft capital by team: every pick's current owner (endowment
    reconciled with trades), valued like `ff trade`. The half of team value
    that `power` leaves out."""
    cfg, sc = _load()
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    league = sc.league(cfg.league_id) or {}
    seasons, rounds_n = _pick_window(sc, cfg, league, years, rounds)

    valuations = value_all_rosters(rosters, book, sc.players())
    ranks, r1_ranks, basis = _finish_ranks_by_round(_season_sim(cfg, sc, league, rosters), valuations)
    traded = sc.traded_picks(cfg.league_id)
    ledger = pick_ledger(rosters, traded, book, ranks,
                         seasons=seasons, rounds=rounds_n, round1_ranks=r1_ranks)

    qa_rep = run_qa("picks", ledger=ledger, rosters=rosters)
    if team is None:
        if is_json():
            emit_json(
                {
                    "format": cfg.format,
                    "seasons": seasons,
                    "rounds": rounds_n,
                    "basis": basis,
                    "ledger": ledger,
                },
                qa_report=qa_rep,
            )
            return
        span = seasons[0] if len(seasons) == 1 else f"{seasons[0]}-{seasons[-1][2:]}"
        t_cols = [(c, "right" if c in ("#", "pick value") else "left") for c in ("#", "team", *seasons, "pick value")]
        t_rows = []
        for i, tp in enumerate(ledger, 1):
            cells = []
            for season in seasons:
                have = [p.label.split()[1] + ("[cyan]*[/]" if p.acquired else "")
                        for p in tp.picks if p.season == season]
                cells.append(", ".join(have) or "[dim]none[/]")
            t_rows.append((str(i), tp.team_name, *cells, f"{tp.total_value:,}"))
        render_table(f"draft capital - {span} ({cfg.format.label()})", t_cols, t_rows, console=console)
        render_line("[dim]* acquired via trade.[/]", console=console)
    else:
        target = _pick_roster(rosters, team, cfg.user_id)
        if target is None:
            _fail("could not find that team. Try `ff power` to list teams.")
        tp = next(x for x in ledger if x.roster_id == target.roster_id)
        rank = next((i for i, x in enumerate(ledger, 1) if x.roster_id == tp.roster_id))
        if is_json():
            emit_json(
                {
                    "format": cfg.format,
                    "seasons": seasons,
                    "rounds": rounds_n,
                    "basis": basis,
                    "rank": rank,
                    "league_size": len(ledger),
                    "team_picks": tp,
                },
                qa_report=qa_rep,
            )
            return
        render_panel(
            f"[bold]{tp.team_name}[/]   pick value [bold cyan]{tp.total_value:,}[/]   "
            f"draft capital rank [bold]#{rank}[/]/{len(ledger)}",
            title="picks",
            console=console,
        )
        t_cols = [(c, "right" if c == "value" else "left") for c in ("pick", "origin", "tier", "value")]
        t_rows = [
            (
                p.label,
                f"[cyan]from {p.original_team}[/]" if p.acquired else "own",
                p.tier or "-",
                f"{p.value:,}",
            )
            for p in tp.picks
        ]
        render_table(None, t_cols, t_rows, console=console)
    render_line(
        "[dim]picks only - players are `ff power`. Picks FantasyCalc tiers are priced "
        f"early/mid/late by the ORIGINAL team's {basis} (a bad team's own "
        "1st is an early one; see `ff standings`); other picks use the flat round value; "
        "0 = FantasyCalc does not price that round. This year's board: "
        "`ff draft`.[/]",
        console=console,
    )
    render_qa_footer(qa_rep, console)


# --- values / rankings ---------------------------------------------------

@app.command()
@_guard
def values(
    position: Optional[str] = typer.Option(None, "--position", "-p",
                                            help="QB/RB/WR/TE; omit for overall."),
    limit: int = typer.Option(40, help="How many to list."),
    market: str = typer.Option("both", "--market", "-m",
                               help="Market: fc, dp, ktc, or both (default: both)."),
    ktc_file: Optional[Path] = typer.Option(None, "--ktc-file",
                                            help="Load KeepTradeCut values from a local ktc_pool.json file."),
) -> None:
    """Dynasty rankings for your league format."""
    market = market.lower()
    if market not in ("fc", "dp", "dealer", "ktc", "both"):
        _fail("--market must be fc, dp, ktc, or both.")

    cfg, sc = _load()
    include_secondary = market != "fc"
    sec_arg = "ktc" if (market in ("dealer", "ktc") or ktc_file is not None) else ("none" if market == "fc" else "dp")
    book = _book(cfg, include_secondary=include_secondary, secondary=sec_arg, ktc_file=ktc_file)

    sec_only = market in ("dp", "dealer", "ktc")
    if sec_only:
        pool = [a for a in book.assets if not a.is_pick and a.secondary_value is not None]
        if position:
            pool = [a for a in pool if a.position == position.upper()]
        assets = sorted(pool, key=lambda a: a.secondary_value or 0, reverse=True)[:limit]
        if not assets:
            assets = book.top(position, limit)
    else:
        assets = book.top(position, limit)

    has_secondary = any(a.secondary_value is not None for a in assets)
    dual_market = market == "both" and has_secondary
    sec_short = _secondary_short(book)

    qa_rep = run_qa("values", assets=assets, position=position, market=market)
    if is_json():
        emit_json(
            {
                "format": cfg.format,
                "market": market,
                "position": position.upper() if position else None,
                "secondary_label": book.secondary_label if include_secondary else None,
                "has_secondary": has_secondary,
                "assets": assets,
                "notes": list(dict.fromkeys(book.secondary_notes)) if include_secondary else [],
            },
            qa_report=qa_rep,
        )
        return

    title = f"dynasty rankings - {cfg.format.label()}" + (f" - {position.upper()}" if position else "")
    if sec_only:
        title += f" - {_secondary_name(book)}"

    t_rows: List[Tuple[str, ...]] = []
    if dual_market:
        right: Set[str] = {"FC", sec_short, "30d", "age", "#", "posrk"}
        t_cols = [(c, "right" if c in right else "left") for c in ("#", "player", "pos", "posrk", "team", "age", "FC", sec_short, "30d")]
        for i, a in enumerate(assets, 1):
            posrk = f"{a.position}{a.position_rank}" if a.position_rank else "-"
            sec_str = f"{a.secondary_value:,}" if a.secondary_value is not None else "-"
            t_rows.append((
                str(i), a.name, a.position or "-", posrk, a.team or "-",
                f"{a.age:.0f}" if a.age else "-", f"{a.value:,}",
                sec_str,
                _signed(a.trend_30day) if a.trend_30day else "-",
            ))
    elif sec_only:
        # no posrk/30d here: both are FantasyCalc's and would contradict the secondary ordering
        right = {sec_short, "age", "#"}
        t_cols = [(c, "right" if c in right else "left") for c in ("#", "player", "pos", "team", "age", sec_short)]
        for i, a in enumerate(assets, 1):
            sec_str = f"{a.secondary_value:,}" if a.secondary_value is not None else "-"
            t_rows.append((
                str(i), a.name, a.position or "-", a.team or "-",
                f"{a.age:.0f}" if a.age else "-", sec_str,
            ))
    else:
        right = {"value", "30d", "age", "#", "posrk"}
        t_cols = [(c, "right" if c in right else "left") for c in ("#", "player", "pos", "posrk", "team", "age", "value", "30d")]
        for i, a in enumerate(assets, 1):
            posrk = f"{a.position}{a.position_rank}" if a.position_rank else "-"
            t_rows.append((
                str(i), a.name, a.position or "-", posrk, a.team or "-",
                f"{a.age:.0f}" if a.age else "-", f"{a.value:,}",
                _signed(a.trend_30day) if a.trend_30day else "-",
            ))
    render_table(title, t_cols, t_rows, console=console)
    if market != "fc" and not has_secondary:
        render_line(f"[yellow]{_ktc_missing(book)}[/]", console=console)
    if include_secondary:
        _print_secondary_notes(book)
    render_qa_footer(qa_rep, console)


# --- trade ---------------------------------------------------------------

@dataclass
class _TradePickLink:
    side_label: str
    display_label: str
    season: int
    round: int
    original_roster_id: Optional[int] = None
    team_linked: bool = False
    slot: Optional[int] = None
    tier: Optional[str] = None


@dataclass
class _TradePickContext:
    has_league_data: bool
    next_rookie_year: int
    default_rounds: int
    league: Optional[Dict[str, Any]] = None
    rosters: Optional[List[Roster]] = None
    valuations: Optional[List[RosterValuation]] = None
    traded_picks: Optional[List[Dict[str, Any]]] = None
    ledger: Optional[List[TeamPicks]] = None
    links: Optional[List[_TradePickLink]] = None
    season_sim: Optional[List[StandingProjection]] = None


def _match_partner_roster(partner: str, rosters: Sequence[Roster]) -> Optional[Roster]:
    explicit, _ = extract_roster_from_query(partner, rosters)
    if explicit is not None:
        return explicit
    return match_roster_by_query(clean_team_text(partner), rosters)


def _season_sim_safe(
    cfg: Config,
    sc: SleeperClient,
    league: Dict[str, Any],
    rosters: List[Roster],
) -> List[StandingProjection]:
    if not hasattr(sc, "matchups"):
        return []
    try:
        return _season_sim(cfg, sc, league, rosters)
    except requests.exceptions.RequestException:
        return []


def _extract_pick_years_and_rounds(
    tokens: Sequence[str], default_years: Sequence[str], default_rounds: int
) -> Tuple[List[str], int]:
    years = {str(y) for y in default_years}
    max_round = max(1, default_rounds)
    for tok in tokens:
        for ym in re.findall(r"\b(20\d{2})\b", tok):
            years.add(ym)
        _, slot_pair, parsed_round, _, _, _ = parse_pick_query(tok)
        if parsed_round is not None:
            max_round = max(max_round, parsed_round)
        if slot_pair is not None:
            max_round = max(max_round, slot_pair[0])
    return sorted(years), max_round


def _fallback_upcoming_links(
    give_tokens: Sequence[str],
    get_tokens: Sequence[str],
    fallback_year: int,
) -> List[_TradePickLink]:
    links: List[_TradePickLink] = []
    for side_label, side_tokens in (("You get", get_tokens), ("You give", give_tokens)):
        for tok in side_tokens:
            pk_norm = normalize_pick(tok)
            if pk_norm and pk_norm.startswith(f"{fallback_year} "):
                links.append(
                    _TradePickLink(
                        side_label=side_label,
                        display_label=tok.strip(),
                        season=fallback_year,
                        round=1,
                    )
                )
    return links


def _resolve_trade_pick_tokens(
    cfg: Config,
    sc: SleeperClient,
    book: ValueBook,
    players_meta: Dict[str, Any],
    give_tokens: List[str],
    get_tokens: List[str],
    partner: Optional[str],
) -> Tuple[List[str], List[str], _TradePickContext]:
    """Resolve team-prefixed or `--partner` pick tokens against `pick_ledger` before pricing."""
    fallback_year = int(cfg.season) + 1 if cfg.season else date.today().year + 1
    has_league_data = all(
        hasattr(sc, attr) for attr in ("league", "rosters", "league_users", "drafts", "traded_picks")
    )
    if not has_league_data:
        if partner and hasattr(sc, "rosters") and hasattr(sc, "league_users"):
            try:
                rosters_only = _league_rosters(cfg, sc)
                if _match_partner_roster(partner, rosters_only) is None:
                    _fail(f"could not find team matching '{partner}'.")
            except requests.exceptions.RequestException:
                pass
        return give_tokens, get_tokens, _TradePickContext(
            has_league_data=False,
            next_rookie_year=fallback_year,
            default_rounds=4,
            links=_fallback_upcoming_links(give_tokens, get_tokens, fallback_year),
        )

    try:
        league = sc.league(cfg.league_id) or {}
        rosters = _league_rosters(cfg, sc)
        seasons_2yr, default_rounds = _pick_window(sc, cfg, league, years=2)
        next_rookie_year = int(seasons_2yr[0])
        traded = sc.traded_picks(cfg.league_id)
        valuations = value_all_rosters(rosters, book, players_meta)
        sim = _season_sim_safe(cfg, sc, league, rosters)
        ranks, r1_ranks, _ = _finish_ranks_by_round(sim, valuations)
        ledger_seasons, ledger_rounds = _extract_pick_years_and_rounds(
            [*get_tokens, *give_tokens], seasons_2yr, default_rounds
        )
        ledger = pick_ledger(
            rosters,
            traded,
            book,
            ranks,
            seasons=ledger_seasons,
            rounds=ledger_rounds,
            round1_ranks=r1_ranks,
        )
    except requests.exceptions.RequestException:
        return give_tokens, get_tokens, _TradePickContext(
            has_league_data=False,
            next_rookie_year=fallback_year,
            default_rounds=4,
            links=_fallback_upcoming_links(give_tokens, get_tokens, fallback_year),
        )

    partner_roster: Optional[Roster] = None
    if partner is not None:
        partner_roster = _match_partner_roster(partner, rosters)
        if partner_roster is None:
            _fail(f"could not find team matching '{partner}'.")

    ledger_by_rid = {tp.roster_id: tp for tp in ledger}
    links = []

    def _resolve_side(side_label: str, tokens: List[str], *, allow_partner: bool) -> List[str]:
        out: List[str] = []
        for raw_tok in tokens:
            tok = raw_tok.strip()
            existing = book.resolve(tok)
            if existing is not None and not existing.is_pick:
                out.append(tok)
                continue

            parsed_year, slot_pair, parsed_round, parsed_tier, team_frag, explicit_roster = parse_pick_query(
                tok, rosters
            )

            target_roster: Optional[Roster] = None
            is_team_prefixed = (
                (explicit_roster is not None or bool(team_frag))
                and parsed_round is not None
                and slot_pair is None
            )
            is_partner_bare = (
                allow_partner
                and partner_roster is not None
                and explicit_roster is None
                and not team_frag
                and slot_pair is None
                and parsed_tier is None
                and parsed_round is not None
            )

            if is_team_prefixed:
                target_roster = (
                    explicit_roster
                    if explicit_roster is not None
                    else match_roster_by_query(team_frag, rosters)
                )
                if target_roster is None:
                    render_line(f"[yellow]note: could not match team in '{tok}'; pricing without team link.[/]", console=console)
                    out.append(tok)
                    continue
            elif is_partner_bare:
                target_roster = partner_roster

            if target_roster is not None and parsed_round is not None:
                target_year = parsed_year if parsed_year is not None else next_rookie_year
                owned_matches, eff_ranks = team_pick_matches(
                    ledger_by_rid.get(target_roster.roster_id), target_year, parsed_round, parsed_tier,
                    ranks, r1_ranks, len(rosters),
                )

                if not owned_matches:
                    tier_desc = f"{parsed_tier} " if parsed_tier else ""
                    render_line(
                        f"[yellow]note: {target_roster.team_name} currently owns no "
                        f"{target_year} {tier_desc}{ordinal_round(parsed_round)} pick; pricing '{tok}' generically.[/]",
                        console=console,
                    )
                    generic_lbl = pick_label(target_year, parsed_round, parsed_tier)
                    out.append(generic_lbl)
                    if target_year == next_rookie_year:
                        links.append(
                            _TradePickLink(
                                side_label=side_label,
                                display_label=generic_lbl,
                                season=target_year,
                                round=parsed_round,
                                tier=parsed_tier,
                            )
                        )
                    continue

                chosen = owned_matches[0]
                concrete_label, eff_tier = chosen_pick_label(chosen, eff_ranks, len(rosters), book.secondary_map)
                origin = f"via {chosen.original_team}" if chosen.acquired else "own pick"
                if len(owned_matches) > 1:
                    render_line(
                        f"[dim]{target_roster.team_name} owns {len(owned_matches)} "
                        f"{target_year} {ordinal_round(parsed_round)} picks; "
                        f"using highest-value: {concrete_label} ({origin}).[/]",
                        console=console,
                    )
                else:
                    render_line(
                        f"[dim]resolved '{tok}' -> {concrete_label} "
                        f"({target_roster.team_name}, {origin})[/]",
                        console=console,
                    )
                out.append(concrete_label)
                if target_year == next_rookie_year:
                    display_suffix = f" ({origin})" if chosen.acquired else ""
                    links.append(
                        _TradePickLink(
                            side_label=side_label,
                            display_label=f"{target_roster.team_name}'s {concrete_label}{display_suffix}",
                            season=target_year,
                            round=chosen.round,
                            original_roster_id=chosen.original_roster_id,
                            team_linked=True,
                            tier=eff_tier,
                        )
                    )
                continue

            out.append(tok)
            pk_norm = normalize_pick(tok)
            if pk_norm and pk_norm.startswith(f"{next_rookie_year} "):
                slot_m = re.match(r"20\d{2} pick (\d+)\.(\d+)$", pk_norm)
                if slot_m:
                    links.append(
                        _TradePickLink(
                            side_label=side_label,
                            display_label=tok,
                            season=next_rookie_year,
                            round=int(slot_m.group(1)),
                            slot=int(slot_m.group(2)),
                        )
                    )
                else:
                    rnd_m = re.match(r"20\d{2} (\d+)(?: (early|mid|late))?$", pk_norm)
                    if rnd_m:
                        links.append(
                            _TradePickLink(
                                side_label=side_label,
                                display_label=tok,
                                season=next_rookie_year,
                                round=int(rnd_m.group(1)),
                                tier=rnd_m.group(2),
                            )
                        )
        return out

    resolved_get = _resolve_side("You get", get_tokens, allow_partner=True)
    resolved_give = _resolve_side("You give", give_tokens, allow_partner=False)
    return resolved_give, resolved_get, _TradePickContext(
        has_league_data=True,
        next_rookie_year=next_rookie_year,
        default_rounds=default_rounds,
        league=league,
        rosters=rosters,
        valuations=valuations,
        traded_picks=traded,
        ledger=ledger,
        links=links,
        season_sim=sim,
    )


def _aggregate_pick_outlooks(
    outlooks: Sequence[PickOutlook],
) -> Tuple[int, int, float, List[PickProspectOdds]]:
    slot_low = min(po.slot_low for po in outlooks)
    slot_high = max(po.slot_high for po in outlooks)
    expected_slot = sum(po.expected_slot for po in outlooks) / len(outlooks)
    if len(outlooks) == 1:
        return slot_low, slot_high, expected_slot, list(outlooks[0].prospects)

    n = len(outlooks)
    agg: Dict[str, Tuple[PickProspectOdds, float, float]] = {}
    for po in outlooks:
        for ppo in po.prospects:
            prev = agg.get(ppo.prospect_key)
            if prev is None:
                agg[ppo.prospect_key] = (ppo, ppo.avail_pct, ppo.taken_pct)
            else:
                agg[ppo.prospect_key] = (prev[0], prev[1] + ppo.avail_pct, prev[2] + ppo.taken_pct)

    merged = [
        base.model_copy(
            update={
                "avail_pct": round(avail_sum / n, 4),
                "taken_pct": round(taken_sum / n, 4),
            }
        )
        for base, avail_sum, taken_sum in agg.values()
    ]
    merged.sort(key=lambda p: (-p.taken_pct, -p.avail_pct, p.class_rank, p.prospect_key))
    return slot_low, slot_high, expected_slot, merged


def _render_upcoming_class_context(
    cfg: Config,
    sc: SleeperClient,
    book: ValueBook,
    players_meta: Dict[str, Any],
    pick_ctx: _TradePickContext,
    windows_list: Optional[Sequence[TeamWindow]],
) -> None:
    links = pick_ctx.links or []
    if not links:
        return
    next_year = pick_ctx.next_rookie_year
    if not pick_ctx.has_league_data or not pick_ctx.rosters or not pick_ctx.ledger or pick_ctx.league is None:
        render_line(
            f"[dim]Upcoming class context unavailable for {next_year} (league draft/pick data incomplete).[/]",
            console=console,
        )
        return

    rosters = pick_ctx.rosters
    mock_res: Optional[MockDraftResult] = None
    try:
        num_teams = len(rosters) or cfg.format.num_teams
        max_round = max([pick_ctx.default_rounds] + [lk.round for lk in links])
        store = ProspectStore(next_year)
        bundle = ProspectClient(store=store).fetch_raw(
            next_year,
            source="auto",
            retries=False,
            book=book,
            players_meta=players_meta,
        )
        board = build_prospect_board(
            fmt=cfg.format,
            num_teams=num_teams,
            rounds=max_round,
            source="auto",
            espn_raw=bundle.espn_raw,
            market_raw=bundle.market_raw,
            import_raw=bundle.import_raw,
            import_label=bundle.import_label,
        )
        if not board:
            reason = "; ".join(bundle.warnings) if bundle.warnings else "no prospect board available"
            render_line(f"[dim]Upcoming class context unavailable for {next_year} ({reason}).[/]", console=console)
            return

        targets = store.load_targets()
        valuations = pick_ctx.valuations or value_all_rosters(rosters, book, players_meta)
        if windows_list is not None:
            windows_map = {w.roster_id: w for w in windows_list}
        else:
            windows_map = {
                w.roster_id: w
                for w in _league_windows(
                    sc,
                    cfg,
                    book,
                    rosters,
                    valuations,
                    league=pick_ctx.league,
                    players_meta=players_meta,
                    ledger=pick_ctx.ledger,
                    season_sim=pick_ctx.season_sim,
                    next_season=str(next_year),
                )
            }

        settings = pick_ctx.league.get("settings") or {}
        playoff_teams = int(settings.get("playoff_teams") or 6)
        schedule = None
        bracket = None
        if hasattr(sc, "matchups"):
            try:
                schedule = _season_schedule_data(cfg, sc, pick_ctx.league, rosters)
                bracket, _ = _live_losers_bracket(cfg, sc, schedule[1])
            except requests.exceptions.RequestException:
                schedule = None
        draft_orders, later_draft_orders, playoff_teams, _ = league_draft_orders(
            rosters, valuations, schedule, playoff_teams=playoff_teams,
            draft_order=cfg.draft_order, sims=400, losers_bracket=bracket,
        )

        mock_res = simulate_rookie_mock(
            board,
            rosters,
            valuations,
            pick_ctx.traded_picks or [],
            draft_orders,
            pick_ctx.league.get("roster_positions") or [],
            cfg.format,
            draft_year=next_year,
            rounds=max_round,
            sims=400,
            seed=0,
            targets=targets,
            windows=windows_map,
            playoff_teams=playoff_teams,
            later_draft_orders=later_draft_orders,
        )
    except Exception as exc:
        render_line(f"[dim]Upcoming class context unavailable for {next_year} ({exc}).[/]", console=console)
        return

    if mock_res is None:
        return
    run_qa("rookie_mock", mock=mock_res, rosters=rosters)

    outlook_by_key = {(po.round, po.original_roster_id): po for po in mock_res.pick_outlooks}
    sections: List[str] = []
    for lk in links:
        matched_outlooks: List[PickOutlook] = []
        if lk.team_linked and lk.original_roster_id is not None:
            po = outlook_by_key.get((lk.round, lk.original_roster_id))
            if po is not None:
                matched_outlooks = [po]
        elif lk.slot is not None:
            q = f"{lk.season} {lk.round}.{lk.slot:02d}"
            keys = resolve_pick_query(
                q,
                pick_ctx.ledger,
                rosters,
                draft_year=next_year,
                outlooks=mock_res.pick_outlooks,
            )
            matched_outlooks = [outlook_by_key[k] for k in keys if k in outlook_by_key]
        else:
            q = f"{lk.season} {ordinal_round(lk.round)}" + (f" {lk.tier}" if lk.tier else "")
            keys = resolve_pick_query(
                q,
                pick_ctx.ledger,
                rosters,
                draft_year=next_year,
                outlooks=mock_res.pick_outlooks,
            )
            matched_outlooks = [outlook_by_key[k] for k in keys if k in outlook_by_key]

        if not matched_outlooks:
            continue

        slot_low, slot_high, expected_slot, prospect_odds = _aggregate_pick_outlooks(matched_outlooks)
        slot_int = max(1, min(mock_res.num_teams, round(expected_slot)))
        slot_range = (
            f"{lk.round}.{slot_low:02d}"
            if slot_low == slot_high
            else f"{lk.round}.{slot_low:02d}-{lk.round}.{slot_high:02d}"
        )
        slot_line = f"Projected slot: {slot_range} (~{lk.round}.{slot_int:02d})"
        if lk.team_linked and matched_outlooks[0].bubble_note:
            slot_line += f" | {matched_outlooks[0].bubble_note}"

        realistic = [p for p in prospect_odds if p.avail_pct >= 0.25][:6]
        if len(realistic) < 6:
            seen_keys = {p.prospect_key for p in realistic}
            for p in prospect_odds:
                if p.avail_pct > 0.0 and p.prospect_key not in seen_keys:
                    realistic.append(p)
                    seen_keys.add(p.prospect_key)
                    if len(realistic) >= 6:
                        break
        realistic.sort(key=lambda p: (-p.avail_pct, p.class_rank, p.prospect_key))

        def _fmt_prospect(ppo: PickProspectOdds) -> str:
            tag = ""
            if ppo.priority in TAG_STYLES:
                tag = f" [{TAG_STYLES[ppo.priority]}][{ppo.priority.upper()}][/]"
            return f"{ppo.name}{tag} ({ppo.position}, {ppo.avail_pct:.0%} avail)"

        likely_txt = ", ".join(_fmt_prospect(p) for p in realistic) or "-"
        block_lines = [
            f"[bold]{lk.side_label}:[/] {lk.display_label}",
            f"  {slot_line}",
            f"  Likely available: {likely_txt}",
        ]
        reachable = sorted(
            (p for p in prospect_odds if p.priority in ("must", "target") and p.avail_pct >= 0.25),
            key=lambda p: (_PRIORITY_ORDER.get(p.priority or "", 9), -p.avail_pct, p.class_rank),
        )
        if reachable:
            block_lines.append("  Reachable targets (>=25%): " + ", ".join(_fmt_prospect(p) for p in reachable))
        sections.append("\n".join(block_lines))

    if sections:
        render_panel(
            "\n".join(sections),
            title=f"Upcoming Class Context ({next_year} — {mock_res.source_label})",
            console=console,
        )


@app.command()
@_guard
def trade(
    give: str = typer.Option(..., "--give", help="What you send, comma-separated."),
    get: str = typer.Option(..., "--get", help="What you receive, comma-separated."),
    market: str = typer.Option("dp", "--market", "-m",
                               help="Market: dp, ktc, both, or fc (default: dp)."),
    ktc_file: Optional[Path] = typer.Option(None, "--ktc-file",
                                            help="Load KeepTradeCut values from a local ktc_pool.json file."),
    fc_only: bool = typer.Option(False, "--fc-only",
                                 help="Evaluate the offer rule using FantasyCalc only."),
    mode: Optional[str] = typer.Option(
        None, "--mode",
        help="Override window target for strategy filters: auto, contend, or rebuild.",
    ),
    partner: Optional[str] = typer.Option(
        None, "--partner",
        help="Trade partner team/username for resolving bare round picks on --get.",
    ),
    no_prospects: bool = typer.Option(
        False, "--no-prospects",
        help="Skip the Upcoming Class Context panel.",
    ),
) -> None:
    """Analyze a trade. Players and picks both count (e.g. --get '2027 1st')."""
    market = market.lower()
    if market not in ("fc", "dp", "dealer", "ktc", "both"):
        _fail("--market must be fc, dp, ktc, or both.")
    mode_clean = _validate_window_mode(mode)

    cfg, sc = _load()
    include_secondary = not fc_only and market != "fc"
    sec_arg = "ktc" if (market in ("dealer", "ktc") or ktc_file is not None) else ("none" if not include_secondary else "dp")
    # Live values for both markets: a verdict should match what the sites show now.
    book = _book(cfg, include_secondary=include_secondary, fresh=True, secondary=sec_arg, ktc_file=ktc_file)
    give_tokens = [t.strip() for t in give.split(",") if t.strip()]
    get_tokens = [t.strip() for t in get.split(",") if t.strip()]
    players_meta = sc.players()
    give_tokens, get_tokens, pick_ctx = _resolve_trade_pick_tokens(
        cfg, sc, book, players_meta, give_tokens, get_tokens, partner
    )
    # Surface any non-exact (fuzzy/surname) match so a substitution is never silent.
    subs = []
    for tok in get_tokens + give_tokens:
        a = book.resolve(tok)
        if a and not a.is_pick and normalize_name(tok) != normalize_name(a.name):
            subs.append((tok.strip(), a.name))
    # side_a = what you receive, side_b = what you give: delta>0 means you win.
    evaluation, unresolved = analyze_trade(
        get_tokens, give_tokens, book, labels=("You get", "You give"),
        include_secondary=include_secondary,
        players_meta=players_meta,
    )

    def _fmt_trade_asset(a: Asset, val: Optional[int]) -> str:
        lbl = (f" [{a.depth_tag}]" if a.depth_tag else "") + (f" {a.injury_tag}" if a.injury_tag else "")
        val_str = f"{val:,}" if val is not None else "unpriced"
        return f"{a.name}{lbl} ({val_str})"

    has_secondary = (
        evaluation.secondary_value_a is not None
        and evaluation.secondary_value_b is not None
    )
    dual_market = (not fc_only) and market in ("dp", "ktc", "dealer", "both") and has_secondary
    sec_short = _secondary_short(book)

    show_ktc = (not fc_only) and market != "fc" and has_secondary
    t_cols: List[Any] = ["side", "assets", ("FC", "right")]
    if show_ktc:
        t_cols.append((sec_short, "right"))
    t_rows: List[List[str]] = []
    for label, style, side in (("You get", "green", evaluation.side_a),
                               ("You give", "red", evaluation.side_b)):
        cells = [f"[{style}]{label}[/]", ", ".join(
            _fmt_trade_asset(x, x.value) for x in side.assets) or "-", f"{side.total:,}"]
        if show_ktc:
            cells.append(f"{side.secondary_total:,}" if side.secondary_total is not None else "-")
        t_rows.append(cells)
        fc_adj = side.adjustment
        ktc_adj = side.secondary_adjustment if show_ktc else None
        if fc_adj or ktc_adj:
            adj = ["", "[dim]+ site package adjustment[/]"]
            tot = ["", "[bold]= site total[/]"]
            adj.append(f"+{fc_adj:,}" if fc_adj else "")
            tot.append(f"[bold]{side.adjusted_total:,}[/]")
            if show_ktc:
                adj.append(f"{ktc_adj:+,}" if ktc_adj else "")
                sec_total = side.secondary_adjusted_total
                tot.append(f"[bold]{sec_total:,}[/]" if sec_total is not None else "-")
            t_rows.append(adj)
            t_rows.append(tot)
    render_table("trade", t_cols, t_rows, console=console)
    if include_secondary and not has_secondary:
        render_line(f"[yellow]{_ktc_missing(book)}[/]", console=console)
    if show_ktc and evaluation.secondary_hidden:
        render_line(
            f"[dim]{sec_short} counts its value adjustment in the verdict but hides it on its "
            "page, where the team totals show the raw sums.[/]",
            console=console,
        )

    if dual_market:
        net_fc = evaluation.delta
        pct_fc = evaluation.pct_diff
        if evaluation.is_fair():
            verdict_fc = f"[bold yellow]fair[/] - within {pct_fc:.0f}%"
        elif net_fc > 0:
            verdict_fc = f"[bold green]you win[/] by {_signed(net_fc)} ({pct_fc:.0f}%)"
        else:
            verdict_fc = f"[bold red]you lose[/] by {_signed(net_fc)} ({pct_fc:.0f}%)"

        sec_net = evaluation.secondary_delta or 0
        verdict_sec = _secondary_verdict(evaluation)

        arb_label = evaluation.secondary_arbitrage_label()
        banner_lines = [
            f"FC:     net {_signed(net_fc)} value to you   |   {verdict_fc}",
            f"{sec_short + ':':<7} net {_signed(sec_net)} value to you   |   {verdict_sec}",
        ]
        if arb_label:
            banner_lines.append(f"arbitrage: [bold cyan]{arb_label}[/]")
        render_panel(
            "\n".join(banner_lines),
            title="verdict",
            subtitle=f"[bold cyan]{arb_label}[/]" if arb_label else None,
            console=console,
        )
    else:
        net = evaluation.delta  # >0 = in your favor
        pct = evaluation.pct_diff
        if evaluation.is_fair():
            verdict = f"[bold yellow]fair[/] - within {pct:.0f}%"
        elif net > 0:
            verdict = f"[bold green]you win[/] by {_signed(net)} ({pct:.0f}%)"
        else:
            verdict = f"[bold red]you lose[/] by {_signed(net)} ({pct:.0f}%)"
        if fc_only:
            title = "verdict (FC-only mode)"
        elif market in ("dealer", "ktc"):
            title = f"verdict (FantasyCalc - {sec_short} cannot price this)"
        else:
            title = "verdict"
        render_panel(f"net {_signed(net)} value to you   |   {verdict}", title=title, console=console)

    offer_rule_verdict = None
    if fc_only:
        offer_rule_verdict = _print_offer_rule(evaluation, book, fc_only=True)
    elif market in ("dp", "ktc", "dealer", "both"):
        offer_rule_verdict = _print_offer_rule(evaluation, book)
    else:
        render_line("[dim]offer rule: needs both markets - omit --market (or pass --fc-only) to judge it.[/]", console=console)
    _print_provenance(book, cfg, include_secondary)
    if include_secondary:
        _print_secondary_notes(book)

    my_window: Optional[TeamWindow] = None
    windows: Optional[List[TeamWindow]] = None
    phase: Optional[SeasonPhase] = None
    if hasattr(sc, "state"):
        phase = detect_season_phase(sc.state())
    else:
        phase = detect_season_phase(None)
    sim: List[StandingProjection] = list(pick_ctx.season_sim or [])
    if cfg.user_id and hasattr(sc, "rosters") and hasattr(sc, "league_users"):
        rosters = pick_ctx.rosters if pick_ctx.rosters is not None else _league_rosters(cfg, sc)
        if not sim and pick_ctx.has_league_data and cfg.draft_order.round1_mode == "toilet_bowl_lottery":
            league_for_sim = (
                pick_ctx.league if pick_ctx.league is not None else (sc.league(cfg.league_id) or {})
            )
            sim = _season_sim_safe(cfg, sc, league_for_sim, rosters)
        mine = _pick_roster(rosters, None, cfg.user_id)
        if mine is not None:
            valuations = (
                pick_ctx.valuations
                if pick_ctx.valuations is not None
                else value_all_rosters(rosters, book, players_meta)
            )
            windows = _league_windows(
                sc, cfg, book, rosters, valuations,
                league=pick_ctx.league,
                players_meta=players_meta,
                mode_override=mode_clean,
                target_roster_id=mine.roster_id,
                window_mode=cfg.window_mode,
                ledger=pick_ctx.ledger,
                season_phase=phase,
                season_sim=sim if pick_ctx.has_league_data else None,
                next_season=str(pick_ctx.next_rookie_year),
            )
            my_window = next((w for w in windows if w.roster_id == mine.roster_id), None)
    give_first_origins: Set[int] = {
        lk.original_roster_id
        for lk in (pick_ctx.links or ())
        if lk.side_label == "You give"
        and lk.season == pick_ctx.next_rookie_year
        and lk.round == 1
        and lk.original_roster_id is not None
    }
    get_first_origins: Set[int] = {
        lk.original_roster_id
        for lk in (pick_ctx.links or ())
        if lk.side_label == "You get"
        and lk.season == pick_ctx.next_rookie_year
        and lk.round == 1
        and lk.original_roster_id is not None
    }
    non_playoff_ids: Optional[Set[int]] = (
        {p.roster_id for p in sim if p.playoff_odds < 0.50} if sim else None
    )
    filters = evaluate_trade_filters(
        evaluation,
        my_window,
        phase,
        draft_order=cfg.draft_order,
        non_playoff_roster_ids=non_playoff_ids,
        next_season=str(pick_ctx.next_rookie_year),
        give_first_origins=give_first_origins or None,
        get_first_origins=get_first_origins or None,
    )
    signal_styles = {
        "ALIGNED": "bold green",
        "TAILWIND": "bold green",
        "CAUTION": "bold yellow",
        "HEADWIND": "bold red",
        "MISMATCH": "bold red",
        "NEUTRAL": "dim",
        "N/A": "dim",
    }
    ft_rows = []
    for fl in filters:
        st = signal_styles.get(fl.signal, "white")
        summary_cell = fl.summary
        if fl.details:
            summary_cell += f"\n[dim]{' | '.join(fl.details)}[/]"
        ft_rows.append((fl.name, f"[{st}]{fl.signal}[/]", summary_cell))
    render_table("Strategy Filters", ("Filter", "Signal", "Summary"), ft_rows, console=console)

    if market in ("dealer", "ktc") and has_secondary:
        deltas = secondary_position_deltas(evaluation)
    else:
        deltas = position_deltas(evaluation)
    if deltas:
        line = "   ".join(f"{p} {_signed(v)}" for p, v in
                          sorted(deltas.items(), key=lambda x: abs(x[1]), reverse=True) if v)
        if line:
            render_line(f"[dim]positional swing (raw, before package adjustments):[/] {line}", console=console)
    for tok, name in subs:
        render_line(f"[dim]matched '{tok}' -> {name}[/]", console=console)
    _print_generic_pick_hints(cfg, sc, book, give_tokens + get_tokens)
    if unresolved:
        render_line(
            f"[bold red]unmatched (ignored):[/] {', '.join(unresolved)} "
            f"[dim]- check spelling, or '2027 1st' / '2027 early 1st' for picks[/]",
            console=console,
        )
        for tok in unresolved:
            cands = book.suggest(tok)
            if cands:
                render_line(
                    f"[dim]  did you mean: {', '.join(c.name for c in cands)}?[/]",
                    console=console,
                )
    trade_pids = [
        a.id for a in (evaluation.side_a.assets + evaluation.side_b.assets) if not a.is_pick
    ]
    news_rev: Optional[NewsReview] = None
    if trade_pids:
        news_rev = review_players(trade_pids, sc.players() or {}, "trade")
        if not is_json():
            render_news_review(news_rev, console)
        run_qa("news_review", review=news_rev)
    if not no_prospects and not is_json():
        _render_upcoming_class_context(cfg, sc, book, players_meta, pick_ctx, windows)
    qa_rep = run_qa(
        "trade",
        evaluation=evaluation,
        give_tokens=give_tokens,
        get_tokens=get_tokens,
        filters=filters,
    )
    if is_json():
        emit_json(
            {
                "evaluation": evaluation,
                "offer_verdict": offer_rule_verdict,
                "filters": filters,
                "position_deltas": deltas,
                "unresolved": unresolved,
                "substitutions": [{"input": tok, "matched": name} for tok, name in subs],
                "news_review": news_rev,
            },
            qa_report=qa_rep,
        )
        return
    render_qa_footer(qa_rep, console)


def _print_generic_pick_hints(cfg: Config, sc: SleeperClient, book: ValueBook,
                              tokens: List[str]) -> None:
    """A round pick typed without a tier is priced as nobody's pick in
    particular; when the market tiers that round, show what it is really worth."""
    if is_json():
        return
    keys = sorted({k for k in map(normalize_pick, tokens) if k and f"{k} early" in book.picks})
    if not keys:
        return
    if not (hasattr(sc, "traded_picks") and hasattr(sc, "rosters") and hasattr(sc, "league_users")):
        return
    league = sc.league(cfg.league_id) or {}
    rosters = _league_rosters(cfg, sc)
    valuations = value_all_rosters(rosters, book, sc.players())
    ranks, r1_ranks, basis = _finish_ranks_by_round(_season_sim(cfg, sc, league, rosters), valuations)
    seasons = sorted({k.split()[0] for k in keys})
    ledger = pick_ledger(rosters, sc.traded_picks(cfg.league_id), book, ranks,
                         seasons=seasons, rounds=max(int(k.split()[1]) for k in keys),
                         round1_ranks=r1_ranks)
    mine = _pick_roster(rosters, None, cfg.user_id)
    for key in keys:
        season, rnd = key.split()
        flat = book.picks.get(key)
        tiers = " / ".join(f"{t} {book.picks[f'{key} {t}'].value:,}" for t in ("early", "mid", "late"))
        render_line(
            f"[yellow]'{flat.name if flat else key}' is priced as a generic pick"
            + (f" ({flat.value:,})" if flat else "") + f". By tier: {tiers}.[/]",
            console=console,
        )
        by_tier: Dict[str, List[str]] = {}
        for tp in ledger:
            for pk in tp.picks:
                if pk.season == season and pk.round == int(rnd) and pk.tier:
                    is_mine = bool(mine and tp.roster_id == mine.roster_id)
                    held = "[bold]you hold it[/]" if is_mine else f"held by {tp.team_name}"
                    by_tier.setdefault(pk.tier, []).append(
                        pk.original_team + (f" ({held})" if pk.acquired or is_mine else ""))
        for t in ("early", "mid", "late"):
            if by_tier.get(t):
                render_line(f"[dim]  {t} (original team, by {basis}): {', '.join(by_tier[t])}[/]", console=console)
        render_line(
            f"[dim]  name the tier for an exact price, e.g. "
            f"'{season} early {flat.name.split()[1] if flat else 'round ' + rnd}'.[/]",
            console=console,
        )


@app.command()
@_guard
def offers(
    sell: List[str] = typer.Option(..., "--sell", help="Asset you sell (repeatable)."),
    to: Optional[List[str]] = typer.Option(None, "--to", help="Manager's Sleeper username or team name "
                                           "(repeatable); default: every other team."),
    with_: Optional[List[str]] = typer.Option(None, "--with", help="Asset of yours allowed as a balancer "
                                              "(repeatable); default: your vets 27+ and picks after round 1."),
    max_age: float = typer.Option(26, help="Oldest player you would take back."),
    limit: int = typer.Option(5, help="Packages to show per manager."),
    market: str = typer.Option("dp", "--market", "-m",
                               help="Secondary market: dp or ktc (default: dp)."),
    ktc_file: Optional[Path] = typer.Option(None, "--ktc-file",
                                            help="Load KeepTradeCut values from a local ktc_pool.json file."),
    fc_only: bool = typer.Option(False, "--fc-only",
                                 help="Evaluate using FantasyCalc only (skip secondary market)."),
) -> None:
    """Find packages for what you sell that pass the offer rule in both markets,
    ranked by how well they fit your roster."""
    from ff.offers import main  # ff.offers imports this module

    market_clean = market.lower()
    if market_clean not in ("dp", "ktc", "dealer"):
        _fail("--market must be dp or ktc.")
    argv = ["--max-age", str(max_age), "--limit", str(limit), "--market", market_clean]
    if ktc_file is not None:
        argv += ["--ktc-file", str(ktc_file)]
    if fc_only:
        argv.append("--fc-only")
    for flag, vals in (("--sell", sell), ("--to", to), ("--with", with_)):
        for v in vals or []:
            argv += [flag, v]
    raise typer.Exit(main(argv))


def _render_table(console: Console, title: str, columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
    row_list = list(rows)
    if row_list:
        render_table(title, columns, row_list, markup_cells=False, console=console)
    else:
        render_line(f"{title}: no results.", markup=False, console=console)


def render_news_review(
    review: NewsReview,
    console: Console,
    max_items_per_player: int = 2,
    *,
    show_details: bool = False,
) -> None:
    """Render degraded feed banner, decision warnings, and Latest News Review table."""
    if is_json():
        return
    if not review.briefs and not review.degraded_feeds and not review.warnings:
        return
    if review.degraded_feeds:
        render_panel(
            Text(
                f"News feed(s) degraded or unreachable: {', '.join(review.degraded_feeds)}. "
                "Showing available sources."
            ),
            title="News Verification Warning",
            border_style="yellow",
            fit=False,
            console=console,
        )
    for w in review.warnings:
        if review.degraded_feeds and w.startswith("News feed(s) degraded"):
            continue
        render_line(f"! {w}", style="yellow", markup=False, console=console)

    if not review.briefs:
        return

    title = "Latest News Review (semantic)" if review.semantic_status == "ok" else "Latest News Review"
    news_rows: List[Tuple[str, str, str, str, str]] = []

    for brief in review.briefs:
        flag_str = ", ".join(f"[{f.code}]" for f in brief.flags) if brief.flags else "-"
        items = brief.items[:max_items_per_player]
        if not items:
            all_failed = bool(brief.feeds) and all(not f.ok for f in brief.feeds)
            empty_msg = "News unavailable (all feeds failed)" if all_failed else "No recent news (14d)"
            news_rows.append((
                brief.player_name,
                flag_str,
                "-",
                "-",
                empty_msg,
            ))
        else:
            for idx, item in enumerate(items):
                headline = item.title
                if show_details:
                    parts = [headline]
                    if item.description:
                        parts.append(item.description)
                    if item.url:
                        parts.append(item.url)
                    headline = "\n".join(parts)
                news_rows.append((
                    brief.player_name if idx == 0 else "",
                    flag_str if idx == 0 else "",
                    item.published_date,
                    f"{item.source} ({item.provider})",
                    headline,
                ))
        if show_details and brief.feeds:
            feed_summary = ", ".join(
                f"{f.provider}:{'ok' if f.ok else 'FAILED'}" for f in brief.feeds
            )
            render_line(f"Feeds ({brief.player_name}): {feed_summary}", style="dim", markup=False, console=console)
    if show_details and review.semantic_status == "fallback" and review.semantic_error:
        render_line(
            f"Semantic news triage unavailable ({review.semantic_error}); using keyword rules.",
            style="dim",
            markup=False,
            console=console,
        )
    render_table(
        title,
        [(col, "left") for col in ("player", "flags", "date", "source", "headline")],
        news_rows,
        markup_cells=False,
        console=console,
    )


def render_weekly_notes(lineup: Lineup, console: Console) -> None:
    if lineup.as_of:
        render_line(f"Availability and schedule checked {lineup.as_of.isoformat()} (UTC).", console=console)
        render_line("Live games show actual points so far; totals exclude their unplayed remainder. Recheck Sleeper before making changes.", console=console)
    if any(w.startswith("Conditional:") for w in lineup.warnings):
        render_line("Each injury scenario changes one player at a time; backups may overlap.", console=console)
    for warning in sorted(lineup.warnings, key=lambda w: 0 if w.startswith("Conditional:") else (2 if w.startswith("Reporting context") else 1)):
        render_line(warning, markup=False, console=console)


def _active_roster_pids(roster: Roster) -> List[str]:
    reserve = set(roster.reserve)
    taxi = set(roster.taxi)
    return [pid for pid in roster.player_ids if pid not in reserve and pid not in taxi]


def _with_weekly_news(
    weekly: WeeklyContext,
    pids: Sequence[str],
    players_meta: Dict[str, Any],
    decision: Literal["start", "trade", "drop", "waiver", "lookup"],
) -> Tuple[WeeklyContext, NewsReview]:
    deduped = list(dict.fromkeys(pids))
    news_rev = review_players(deduped, players_meta, decision)
    return attach_news_impacts(weekly, news_rev), news_rev


def _news_sentiment_tag(sentiment: Optional[str], *, blocked: bool = False) -> str:
    if blocked:
        return "BLOCKED"
    if sentiment == "positive":
        return "+"
    if sentiment == "negative":
        return "-"
    return ""


def _effective_starter_points(
    pid: str,
    raw_points: float,
    weekly: Optional[WeeklyContext],
    info_adj: Optional[float] = None,
) -> Tuple[float, bool]:
    if weekly is not None:
        fact = weekly.players.get(pid)
        impact = fact.news_impact if fact is not None else None
        if fact is not None and impact is not None and not game_locked(fact, weekly):
            if impact.block_weekly:
                return 0.0, True
            return round(raw_points * impact.multiplier, 2), False
    if info_adj is not None:
        return info_adj, False
    return raw_points, False


def render_comparison(
    result: PlayerComparison,
    target: Any,
    ctx: dict,
    console: Console,
    *,
    news_rev: Optional[NewsReview] = None,
) -> None:
    if news_rev is None:
        news_rev = review_players(
            [o.player_id for o in result.options],
            ctx["players_meta"],
            "start",
        )
    if is_json():
        run_qa("news_review", review=news_rev)
        report = run_qa("compare", result=result, target_roster=target, weekly=ctx["weekly"])
        emit_json({"comparison": result, "news_review": news_rev}, qa_report=report)
        return

    render_line(result.recommendation, markup=False, console=console)
    weekly = ctx.get("weekly")

    def _is_blocked(pid: str) -> bool:
        if weekly is None:
            return False
        fact = weekly.players.get(pid)
        return bool(
            fact is not None
            and not game_locked(fact, weekly)
            and fact.news_impact is not None
            and fact.news_impact.block_weekly
        )

    show_adj = any(
        (o.adjusted_points is not None and o.adjusted_points != o.projected_points)
        or (o.lineup is not None and o.lineup.adjusted_total != o.lineup.total)
        or _is_blocked(o.player_id)
        for o in result.options
    )
    if show_adj:
        headers: Tuple[str, ...] = ("start", "proj", "news-adj", "availability", "whole-lineup total", "constraint")
        rows = []
        for o in result.options:
            blocked = _is_blocked(o.player_id)
            tag = _news_sentiment_tag(o.news_sentiment, blocked=blocked)
            if blocked:
                adj_cell = "0.00 (BLOCKED)"
            elif o.adjusted_points is not None:
                adj_cell = f"{o.adjusted_points:.2f} ({tag})" if tag else f"{o.adjusted_points:.2f}"
            else:
                adj_cell = "-"
            rows.append((
                o.name,
                f"{o.projected_points:.2f}",
                adj_cell,
                o.availability,
                f"{o.lineup.adjusted_total:.2f}" if o.lineup else "-",
                o.reason or "other player sits",
            ))
        _render_table(console, "Start/sit comparison", headers, rows)
    else:
        _render_table(console, "Start/sit comparison", ("start", "proj", "availability", "whole-lineup total", "constraint"), (
            (o.name, f"{o.projected_points:.2f}", o.availability,
             f"{o.lineup.total:.2f}" if o.lineup else "-", o.reason or "other player sits") for o in result.options))
    render_weekly_notes(result.baseline, console)
    render_news_review(news_rev, console)
    run_qa("news_review", review=news_rev)
    report = run_qa("compare", result=result, target_roster=target, weekly=ctx["weekly"])
    render_qa_footer(report, console)


def render_weekly_waivers(
    result: WeeklyWaivers,
    target: Any,
    ctx: dict,
    console: Console,
    *,
    news_rev: Optional[NewsReview] = None,
) -> None:
    if news_rev is None:
        news_rev = review_players(
            [t.player_id for t in result.targets],
            ctx["players_meta"],
            "waiver",
        )
    if is_json():
        run_qa("news_review", review=news_rev)
        qa_rep = run_qa(
            "weekly_waivers",
            result=result,
            target_roster=target,
            rosters=ctx["rosters"],
            weekly=ctx["weekly"],
            roster_positions=ctx["roster_positions"],
        )
        emit_json({"mode": "weekly", "result": result, "news_review": news_rev}, qa_report=qa_rep)
        return

    if result.baseline.adjusted_total != result.baseline.total:
        baseline_txt = f"baseline {result.baseline.adjusted_total:.2f} (raw {result.baseline.total:.2f})"
    else:
        baseline_txt = f"baseline {result.baseline.total:.2f}"
    render_line(
        f"Weekly waiver lineup improvement: {result.baseline.season} week {result.baseline.week}; "
        f"{baseline_txt}; {result.candidates_evaluated} candidates evaluated.",
        console=console,
    )
    show_adj = any(
        t.adjusted_points is not None and t.adjusted_points != t.projected_points
        for t in result.targets
    )
    if show_adj:
        rows = []
        for t in result.targets:
            tag = _news_sentiment_tag(t.news_sentiment)
            if t.adjusted_points is not None:
                adj_cell = f"{t.adjusted_points:.2f} ({tag})" if tag else f"{t.adjusted_points:.2f}"
            else:
                adj_cell = "-"
            rows.append((t.name, t.position, f"{t.projected_points:.2f}", adj_cell, f"+{t.lineup_gain:.2f}", ", ".join(t.displaced) or "-"))
        _render_table(console, "Unrostered players by lineup gain", ("player", "pos", "proj", "news-adj", "lineup gain", "displaces"), rows)
    else:
        _render_table(console, "Unrostered players by lineup gain", ("player", "pos", "proj", "lineup gain", "displaces"), (
            (t.name, t.position, f"{t.projected_points:.2f}", f"+{t.lineup_gain:.2f}", ", ".join(t.displaced) or "-") for t in result.targets))
    for candidate in result.targets:
        kickoff = candidate.kickoff.strftime("%a %m-%d %H:%M UTC") if candidate.kickoff else "unverified"
        render_line(f"{candidate.name}: {candidate.availability}; kickoff {kickoff}.", markup=False, console=console)
    render_line(
        "Gains assume acquisition before kickoff and room on the active roster. No drop is selected. "
        "Unrostered does not establish claim status, waiver clearance or immediate pickup eligibility; check Sleeper. "
        "Zero gain means depth only; questionable players and the baseline remain conditional.",
        console=console,
    )
    render_weekly_notes(result.baseline, console)
    for warning in result.warnings:
        render_line(warning, markup=False, console=console)
    render_news_review(news_rev, console)
    run_qa("news_review", review=news_rev)
    render_qa_footer(run_qa("weekly_waivers", result=result, target_roster=target, rosters=ctx["rosters"],
                            weekly=ctx["weekly"], roster_positions=ctx["roster_positions"]), console)


# --- waivers -------------------------------------------------------------

@app.command()
@_guard
def waivers(
    limit: int = typer.Option(20, help="How many to show."),
    include_rostered: bool = typer.Option(False, "--all", help="Include rostered players."),
    position: Optional[str] = typer.Option(None, "--position", "-p", help="Filter by position."),
    trending_only: bool = typer.Option(False, "--trending", help="Only players in Sleeper's trending adds."),
    weekly: bool = typer.Option(False, "--weekly", help="Rank by current-week lineup improvement instead of dynasty value."),
) -> None:
    """Unrostered players by dynasty opportunity, or current-week lineup gain."""
    cfg, sc = _load()
    if weekly:
        if include_rostered:
            _fail("--weekly ranks unrostered acquisition candidates; it cannot be combined with --all.")
        ctx = _analysis_ctx(cfg, sc, include_secondary=False)
        ctx["weekly_candidates"] = True
        target = _prepare_weekly(ctx, None)
        trending_ids = {str(t["player_id"]) for t in _trending_adds(sc, limit)} if trending_only else None
        shortlist = weekly_waiver_shortlist(
            target, ctx["rosters"], ctx["projections"], ctx["scoring"],
            ctx["roster_positions"], ctx["players_meta"], ctx["weekly"],
            str(cfg.season), ctx["week"], position=position, limit=limit,
            trending_ids=trending_ids,
        )
        news_pids = _active_roster_pids(target) + shortlist
        updated_weekly, news_rev = _with_weekly_news(ctx["weekly"], news_pids, ctx["players_meta"], "waiver")
        ctx["weekly"] = updated_weekly
        result = weekly_waivers(target, ctx["rosters"], ctx["projections"], ctx["scoring"],
                                ctx["roster_positions"], ctx["players_meta"], ctx["weekly"], str(cfg.season),
                                ctx["week"], position=position, limit=limit, trending_ids=trending_ids)
        render_weekly_waivers(result, target, ctx, console, news_rev=news_rev)
        return
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    trending = _trending_adds(sc, limit)
    roster_positions = (sc.league(cfg.league_id) or {}).get("roster_positions") or []
    players_meta = sc.players(fresh=True)
    targets = waiver_targets(
        trending,
        book,
        rosters,
        players_meta,
        limit=limit,
        free_agents_only=not include_rostered,
        is_superflex=bool(cfg.format.superflex),
        position=position,
        roster_positions=roster_positions,
        trending_only=trending_only,
    )

    news_rev = review_players([t.asset.id for t in targets], players_meta, "waiver")
    run_qa("news_review", review=news_rev)
    qa_rep = run_qa("waivers", targets=targets, rosters=rosters, roster_positions=roster_positions)
    if is_json():
        emit_json({"mode": "dynasty", "targets": targets, "news_review": news_rev}, qa_report=qa_rep)
        return

    w_rows = []
    for tgt in targets:
        a = tgt.asset
        status = "[yellow]rostered[/]" if tgt.is_rostered else "[green]unrostered[/]"
        w_rows.append((a.name, a.position or "-", tgt.depth_role, f"{a.value:,}", f"{tgt.add_count:,}" if tgt.add_count else "-", status))
    render_table(
        "waiver targets - dynasty opportunity" + (" (trending only)" if trending_only else ""),
        [(c, "right" if c in ("value", "adds") else "left") for c in ("player", "pos", "role", "value", "adds", "status")],
        w_rows,
        console=console,
    )
    render_line("Unrostered does not establish waiver claim status or immediate pickup eligibility; check Sleeper. Adds: '-' means outside the trending sample. Rankings use dynasty opportunity, not weekly projected points.", console=console)
    render_news_review(news_rev, console)
    render_qa_footer(qa_rep, console)


# --- news / injuries -----------------------------------------------------

@app.command()
@_guard
def news(
    team: Optional[str] = typer.Argument(None, help="Team name; omit for the whole league."),
    limit: int = typer.Option(15, help="How many trending adds/drops to display."),
    player: Optional[str] = typer.Option(None, "--player", "-p", help="Show full merged news briefing for one player."),
    semantic: Optional[bool] = typer.Option(
        None,
        "--semantic/--no-semantic",
        help="Use Gemini Decisions API for semantic news triage (default: auto when GEMINI_API_KEY is set).",
    ),
) -> None:
    """Player health, depth chart roles, injuries, and trending news across Sleeper."""
    cfg, sc = _load()
    players_meta = sc.players()
    if player:
        pid = resolve_player(player, players_meta or {})
        news_rev = review_players([pid], players_meta or {}, "lookup", use_decisions=semantic)
        qa_rep = run_qa("news_review", review=news_rev)
        if is_json():
            emit_json({"mode": "player", "review": news_rev}, qa_report=qa_rep)
            return
        render_news_review(news_rev, console, max_items_per_player=5, show_details=True)
        render_qa_footer(qa_rep, console)
        return
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    valuations = value_all_rosters(rosters, book, players_meta)

    if team:
        target = _pick_roster(rosters, team, cfg.user_id)
        if target is None:
            _fail("could not find that team. Try `ff power` to list teams.")
        target_rosters = [v for v in valuations if v.roster_id == target.roster_id]
    else:
        target_rosters = valuations

    injured_assets = []
    for val in target_rosters:
        for a in val.assets:
            if a.injury_tag or (a.status and a.status != "Active"):
                injured_assets.append((val.team_name, a))

    # Fetch the same superset `waivers` does and slice locally: the disk cache
    # keys on url+params, so a per-command --limit would mint its own entry and
    # its own round trip for what is one logical feed.
    fetch = max(limit * 3, 50)
    adds = sc.trending(kind="add", lookback_hours=24, limit=fetch)[:limit]
    drops = sc.trending(kind="drop", lookback_hours=24, limit=fetch)[:limit]

    qa_rep = run_qa("news", injured_assets=injured_assets, trending=(adds + drops))
    if is_json():
        def _trend_entry(item: Dict[str, Any]) -> Dict[str, Any]:
            pid = str(item.get("player_id") or "")
            meta = (players_meta or {}).get(pid, {})
            asset = book.value_for_sleeper_id(pid)
            return {
                "player_id": pid,
                "player": player_name(pid, players_meta),
                "position": meta.get("position"),
                "team": meta.get("team"),
                "status": meta.get("injury_status") or meta.get("status") or "Active",
                "count": item.get("count", 0),
                "value": asset.value if asset else None,
            }

        emit_json(
            {
                "mode": "team" if team else "league",
                "injuries": [
                    {
                        "team": tname,
                        "player": a.name,
                        "depth": a.depth_tag or a.position,
                        "injury": a.injury_tag,
                        "status": a.injury_status or a.status or "Active",
                        "value": a.value,
                    }
                    for tname, a in sorted(injured_assets, key=lambda x: x[1].value, reverse=True)
                ],
                "trending_adds": [_trend_entry(i) for i in adds],
                "trending_drops": [_trend_entry(i) for i in drops],
            },
            qa_report=qa_rep,
        )
        return

    if injured_assets:
        title = f"injuries & player status ({target_rosters[0].team_name if len(target_rosters) == 1 else 'league-wide'})"
        inj_rows = [
            (
                tname,
                a.name,
                a.depth_tag or a.position or "-",
                a.injury_tag or "-",
                a.injury_status or a.status or "Active",
                f"{a.value:,}",
            )
            for tname, a in sorted(injured_assets, key=lambda x: x[1].value, reverse=True)
        ]
        render_table(
            title,
            [(c, "right" if c in ("value",) else "left") for c in ("team", "player", "depth", "injury", "status", "value")],
            inj_rows,
            console=console,
        )
    else:
        render_line("[dim]No reported injuries or reserve designations found.[/]", console=console)

    if adds or drops:
        trend_rows = []
        for label, items in (("[green]+ ADD[/]", adds), ("[red]- DROP[/]", drops)):
            for item in items:
                pid = str(item.get("player_id") or "")
                meta = (players_meta or {}).get(pid, {})
                asset = book.value_for_sleeper_id(pid)
                trend_rows.append((
                    label,
                    player_name(pid, players_meta),
                    f"{meta.get('position', '-')}/{meta.get('team', '-')}",
                    meta.get("injury_status") or meta.get("status") or "Active",
                    f"{item.get('count', 0):,}",
                    f"{asset.value:,}" if asset else "-",
                ))
        render_table(
            "Sleeper trending movement (24h)",
            [(c, "right" if c in ("count", "value") else "left") for c in ("type", "player", "pos/team", "status", "count", "value")],
            trend_rows,
            console=console,
        )
    render_qa_footer(qa_rep, console)


@app.command()
@_guard
def cleanup(
    team: Optional[str] = typer.Argument(None, help="Team name; defaults to yours."),
    drops: int = typer.Option(8, help="How many drop candidates to list."),
) -> None:
    """Roster cleanup: capacity vs fill, who to drop, who can move to IR, and which
    young players to stash on taxi so you free active room for a waiver add without
    losing value."""
    cfg, sc = _load()
    if team is None and not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>`, or pass a team name.")
    league = sc.league(cfg.league_id) or {}
    settings = league.get("settings") or {}
    roster_positions = league.get("roster_positions") or []
    book = _book(cfg, include_secondary=False)
    rosters = _league_rosters(cfg, sc)
    target = _pick_roster(rosters, team, cfg.user_id)
    if target is None:
        _fail("could not find that team. Try `ff power` to list teams.")
    players_meta = sc.players()

    audit = audit_roster(
        target, book, players_meta,
        roster_positions=roster_positions,
        taxi_slots=int(settings.get("taxi_slots") or 0),
        reserve_slots=int(settings.get("reserve_slots") or 0),
        taxi_allow_vets=bool(settings.get("taxi_allow_vets")),
        taxi_years=settings.get("taxi_years"),
        is_superflex=bool(cfg.format.superflex),
        drop_limit=drops,
        ir_statuses=ir_eligible_statuses(settings),
    )

    # Concrete "how to make room" line: IR moves, taxi stashes, and zero-value
    # bench drops each open one active slot right now.
    moved_ids = {s.player_id for s in audit.ir_candidates + audit.taxi_candidates}
    bench_zeros = [s for s in audit.drop_candidates if s.is_active and s.value == 0 and s.player_id not in moved_ids]
    openable = len(audit.ir_candidates) + len(audit.taxi_candidates) + len(bench_zeros)

    cleanup_pids = [
        s.player_id
        for s in (audit.drop_candidates + audit.ir_candidates + audit.taxi_candidates)
    ]
    news_rev: Optional[NewsReview] = None
    if cleanup_pids:
        news_rev = review_players(cleanup_pids, players_meta, "drop")
        run_qa("news_review", review=news_rev)
    qa_rep = run_qa("cleanup", audit=audit)

    if is_json():
        emit_json(
            {"audit": audit, "openable_active_slots": openable, "news_review": news_rev},
            qa_report=qa_rep,
        )
        return

    if audit.active_open < 0:
        active_txt = (f"[bold red]{audit.active_count}/{audit.active_cap} "
                      f"- OVER by {-audit.active_open}[/]")
    elif audit.active_open == 0:
        active_txt = f"[yellow]{audit.active_count}/{audit.active_cap} - full[/]"
    else:
        active_txt = (f"[green]{audit.active_count}/{audit.active_cap} "
                      f"- {audit.active_open} open[/]")
    render_panel(
        f"[bold]{audit.team_name}[/]\n"
        f"active (start+bench) {active_txt}\n"
        f"taxi {len(audit.taxi)}/{audit.taxi_cap}   IR {len(audit.ir)}/{audit.ir_cap}",
        title="roster cleanup",
        console=console,
    )

    if audit.active_open <= 0 and openable:
        render_line(
            f"[bold]make room:[/] up to [bold]{openable}[/] active slot(s) "
            f"available now ([green]{len(audit.ir_candidates)} IR move[/], "
            f"[green]{len(audit.taxi_candidates)} taxi stash[/], "
            f"[green]{len(bench_zeros)} zero-value bench drop[/]).",
            console=console,
        )

    right = ("age", "exp", "value", "30d")
    drop_rows = []
    for s in audit.drop_candidates:
        frees = "[green]active slot[/]" if s.is_active else f"[dim]{s.slot.lower()} slot only[/]"
        drop_rows.append((
            s.name, s.position or "-",
            s.team or "FA",
            s.depth_role,
            f"{s.age:.0f}" if s.age else "-",
            str(s.years_exp) if s.years_exp is not None else "-",
            f"{s.value:,}", _signed(s.trend_30day) if s.trend_30day else "-",
            s.slot, frees,
        ))
    render_table(
        "drop candidates - worst value first",
        [(c, "right" if c in right else "left") for c in ("player", "pos", "team", "role", "age", "exp", "value", "30d", "where", "frees")],
        drop_rows,
        console=console,
    )

    if audit.ir_candidates:
        ir_rows = [
            (s.name, s.position or "-", s.team or "FA", s.injury_status or "-", f"{s.value:,}", s.slot)
            for s in audit.ir_candidates
        ]
        render_table(
            "move to IR - frees an active slot, keeps the player",
            [(c, "right" if c == "value" else "left") for c in ("player", "pos", "team", "status", "value", "where")],
            ir_rows,
            console=console,
        )
        render_line(
            "[dim]If an IR player's designation clears, Sleeper blocks adds and drops "
            "until you move that player back to the active roster.[/]",
            console=console,
        )

    if audit.taxi_candidates:
        taxi_rows = [
            (
                s.name, s.position or "-",
                s.team or "FA",
                s.depth_role,
                f"{s.age:.0f}" if s.age else "-",
                f"{s.value:,}", _signed(s.trend_30day) if s.trend_30day else "-",
            )
            for s in audit.taxi_candidates
        ]
        render_table(
            "stash on taxi - frees an active slot, keeps the player",
            [(c, "right" if c in ("age", "value", "30d") else "left") for c in ("player", "pos", "team", "role", "age", "value", "30d")],
            taxi_rows,
            console=console,
        )
    elif audit.taxi_open > 0:
        render_line(
            f"[dim]{audit.taxi_open} taxi slot(s) open, but no taxi-eligible "
            f"bench player to stash.[/]",
            console=console,
        )

    render_line(
        "[dim]Dropping a taxi/IR player frees a taxi/IR slot, not an active one; "
        "only a bench drop, a taxi stash, or an IR move opens room for a waiver add. "
        "ff is read-only - make the moves in Sleeper.[/]",
        console=console,
    )
    if news_rev is not None:
        render_news_review(news_rev, console)
    render_qa_footer(qa_rep, console)


@app.command()
@_guard
def movers(
    buy: bool = typer.Option(False, "--buy", help="Show buy-low instead of sell-high (or Secondary > FC for arbitrage)."),
    sell: bool = typer.Option(False, "--sell", help="Show sell-high (or FC > Secondary for arbitrage)."),
    limit: int = typer.Option(20, help="How many to show."),
    min_value: int = typer.Option(1000, "--min-value",
                                  help="Floor on both values; filters deep stashes."),
    arbitrage: bool = typer.Option(False, "--arbitrage", "-a",
                                   help="Scan for market discrepancies between FantasyCalc and secondary market."),
    market: str = typer.Option("dp", "--market", "-m",
                               help="Market: dp, ktc, both, or fc (default: dp)."),
    ktc_file: Optional[Path] = typer.Option(None, "--ktc-file",
                                            help="Load KeepTradeCut values from a local ktc_pool.json file."),
) -> None:
    """Buy-low / sell-high: biggest gaps between dynasty and win-now value, or market arbitrage."""
    market_clean = market.lower()
    if market_clean not in ("fc", "dp", "dealer", "ktc", "both"):
        _fail("--market must be fc, dp, ktc, or both.")
    if arbitrage and market_clean == "fc":
        _fail("--arbitrage needs a secondary market (dp, ktc, or both).")

    cfg, sc = _load()
    include_secondary = arbitrage and market_clean != "fc"
    sec_arg = "ktc" if (market_clean in ("dealer", "ktc") or ktc_file is not None) else ("none" if not include_secondary else "dp")
    book = _book(cfg, include_secondary=include_secondary, secondary=sec_arg, ktc_file=ktc_file)

    if arbitrage:
        rosters = _league_rosters(cfg, sc)
        sec_short = _secondary_short(book)
        market_filter = None
        if buy and not sell:
            market_filter = book.secondary_source or "ktc"
        elif sell and not buy:
            market_filter = "fc"

        arb_movers = find_arbitrage_movers(
            rosters=rosters,
            book=book,
            min_value=min_value,
            limit=limit,
            market=market_filter,
        )

        qa_rep = run_qa("movers", movers=arb_movers, mode="arbitrage")
        if is_json():
            emit_json(
                {
                    "mode": "arbitrage",
                    "format": cfg.format,
                    "market": market_clean,
                    "movers": arb_movers,
                    "notes": list(dict.fromkeys(book.secondary_notes)),
                },
                qa_report=qa_rep,
            )
            return

        if market_filter in ("dp", "dealer", "ktc"):
            kind = f"{sec_short} > FC (buy on FC / hype)"
        elif market_filter == "fc":
            kind = f"FC > {sec_short} (value veterans / sell on {sec_short})"
        else:
            kind = f"market discrepancies (FC vs {sec_short})"

        right_arb: Set[str] = {"FC", sec_short, f"{sec_short}@FC", "diff", "gap%", "age"}
        arb_rows = []
        for m in arb_movers:
            a = m.asset
            owner = m.team_name or "-"
            bias_color = (
                f"[cyan]{sec_short}[/]"
                if m.market_bias in ("DP", "Dealer", "KTC")
                else ("[yellow]FC[/]" if m.market_bias == "FC" else "EVEN")
            )
            arb_rows.append((
                a.name,
                a.position or "-",
                owner,
                f"{m.fc_value:,}",
                f"{m.secondary_value:,}",
                f"{m.compared_value:,}",
                _signed(m.diff),
                f"{m.pct_diff:.0f}%",
                bias_color,
            ))
        render_table(
            f"arbitrage movers - {kind} - {cfg.format.label()}",
            [(c, "right" if c in right_arb else "left") for c in ("player", "pos", "owner", "FC", sec_short, f"{sec_short}@FC", "diff", "gap%", "bias")],
            arb_rows,
            console=console,
        )
        if not _has_secondary(book):
            render_line(f"[yellow]{_secondary_down(book)}; there is nothing to compare.[/]", console=console)
        elif not arb_movers:
            render_line("[dim]No market arbitrage opportunities found above the value floor.[/]", console=console)
        else:
            render_line(
                f"[dim]{sec_short}@FC = FantasyCalc's value at the asset's {sec_short} rank, since the two "
                f"markets use different scales. diff = {sec_short}@FC - FC; bias = the market that "
                "ranks the asset higher.[/]",
                console=console,
            )
        _print_secondary_notes(book)
        render_qa_footer(qa_rep, console)
        return

    rows = top_movers(book, buy=buy, limit=limit, min_value=min_value)
    qa_rep = run_qa("movers", movers=rows, mode="gap")
    if is_json():
        emit_json(
            {
                "mode": "buy" if buy else "sell",
                "format": cfg.format,
                "movers": [{"asset": a, "gap_pct": pct} for a, pct in rows],
            },
            qa_report=qa_rep,
        )
        return

    kind = "buy-low (dynasty > win-now)" if buy else "sell-high (win-now > dynasty)"
    right: Set[str] = {"dynasty", "redraft", "gap%", "age"}
    gap_rows = [
        (a.name, a.position or "-", f"{a.age:.0f}" if a.age else "-", f"{a.value:,}", f"{a.redraft_value:,}", f"{pct:+.0f}%")
        for a, pct in rows
    ]
    render_table(
        f"movers - {kind} - {cfg.format.label()}",
        [(c, "right" if c in right else "left") for c in ("player", "pos", "age", "dynasty", "redraft", "gap%")],
        gap_rows,
        console=console,
    )
    render_qa_footer(qa_rep, console)


@app.command()
@_guard
def lineup(
    team: Optional[str] = typer.Argument(None, help="Team name; defaults to yours."),
    week: Optional[int] = typer.Option(None, help="NFL week; defaults to the current/upcoming one."),
    season: Optional[str] = typer.Option(None, help="Season; defaults to your league's."),
) -> None:
    """Optimal start/sit for a week, scored by your league's exact rules (incl TEP)."""
    cfg, sc = _load()
    if team is None and not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>`, or pass a team name.")

    league = sc.league(cfg.league_id, fresh=True) or {}
    scoring = league.get("scoring_settings") or {}
    roster_positions = league.get("roster_positions") or []
    rosters = build_rosters(sc.rosters(cfg.league_id, fresh=True), sc.league_users(cfg.league_id))
    target = _pick_roster(rosters, team, cfg.user_id)
    if target is None:
        _fail("could not find that team. Try `ff power` to list teams.")

    state = sc.state(fresh=True) or {}
    season = season or str(cfg.season)
    week = week or _current_week(state)
    if week < 1:
        week = 1

    proj = ProjectionsClient().week(season, week, fresh=True)
    if not proj:
        _fail(f"no projections published for {season} week {week} yet. "
              f"Try a different --week, or wait until they post.")
    players_meta = sc.players()

    active_pids = _active_roster_pids(target)
    news_rev: Optional[NewsReview] = None
    weekly = None
    if season == str(state.get("season")) and week == _current_week(state):
        if league.get("season_type", "regular") != "regular":
            _fail("Weekly advice supports regular-season leagues only.")
        weekly, players_meta = load_weekly(sc, cfg.league_id, target, season, week, league, players_meta)
        if active_pids:
            weekly, news_rev = _with_weekly_news(weekly, active_pids, players_meta, "start")
    else:
        render_line("Projection-only scenario: current injuries and game locks are not applied.", console=console)
    lu = optimal_lineup(target, proj, scoring, roster_positions, players_meta,
                        season=season, week=week, weekly=weekly)
    info = projected_points(target, proj, scoring, players_meta)
    for slot in lu.slots + lu.bench:
        if slot.player_id in info:
            info[slot.player_id]["points"] = slot.points
            info[slot.player_id]["adjusted_points"] = slot.adjusted_points

    if active_pids and news_rev is None:
        news_rev = review_players(active_pids, players_meta, "start")
    if news_rev is not None:
        run_qa("news_review", review=news_rev)
    qa_rep = run_qa("lineup", lineup=lu, target_roster=target, scoring=scoring, weekly=weekly)

    if is_json():
        emit_json(
            {
                "team": target.team_name,
                "season": season,
                "week": week,
                "is_weekly": weekly is not None,
                "lineup": lu,
                "news_review": news_rev,
            },
            qa_report=qa_rep,
        )
        return

    # Compute effective points for supported current starters so we know if any starter is blocked or adjusted.
    optimal_ids = {s.player_id for s in lu.slots if s.player_id}
    roster_positions = league.get("roster_positions") or []
    unsupported_set = set(lu.unsupported_slots or [])
    supported_starters = []
    for idx, p in enumerate(target.starters):
        if p and p in info:
            slot_name = roster_positions[idx] if idx < len(roster_positions) else None
            if slot_name not in unsupported_set:
                supported_starters.append(p)
    eff_pts: Dict[str, float] = {}
    blocked_starters: Set[str] = set()
    for p in supported_starters:
        eff, is_blk = _effective_starter_points(
            p, info[p]["points"], weekly, info[p].get("adjusted_points")
        )
        eff_pts[p] = eff
        if is_blk:
            blocked_starters.add(p)

    show_adj = bool(blocked_starters) or any(
        s.adjusted_points is not None and s.adjusted_points != s.points
        for s in lu.slots
    )
    total_display = (
        f"[bold cyan]{lu.adjusted_total:g}[/] [dim](raw {lu.total:g})[/]"
        if lu.adjusted_total != lu.total
        else f"[bold cyan]{lu.total:g}[/]"
    )
    render_panel(
        f"[bold]{target.team_name}[/]   {season} week {week}   "
        f"{'actual + remaining projections' if weekly else 'projected'} {total_display}   [dim]({cfg.format.label()})[/]",
        title="optimal lineup",
        console=console,
    )

    cols = ("slot", "player", "pos", "proj", "news-adj", "basis", "status") if show_adj else ("slot", "player", "pos", "proj", "basis", "status")
    lu_rows: List[Tuple[str, ...]] = []
    for s in lu.slots:
        status_str = ("LOCKED; " if s.locked else "") + s.availability
        if show_adj:
            tag = _news_sentiment_tag(s.news_sentiment)
            if s.adjusted_points is not None:
                adj_str = f"{s.adjusted_points:g} ({tag})" if tag else f"{s.adjusted_points:g}"
            else:
                adj_str = "-"
            lu_rows.append((s.slot, s.name, s.position or "-", f"{s.points:g}", adj_str, s.points_kind, status_str))
        else:
            lu_rows.append((s.slot, s.name, s.position or "-", f"{s.points:g}", s.points_kind, status_str))
    render_table(
        None,
        [(c, "right" if c in ("proj", "news-adj") else "left") for c in cols],
        lu_rows,
        console=console,
    )
    render_weekly_notes(lu, console)
    if lu.unsupported_slots:
        render_line(
            f"[bold yellow]note:[/] this league uses slots the optimizer "
            f"can't place optimally ({', '.join(sorted(set(lu.unsupported_slots)))}); "
            f"they're left out of the lineup above.",
            console=console,
        )

    # Compare the same actual/projected basis on both sides, using effective adjusted totals.
    current = supported_starters
    if current:
        current_raw = round(sum(info[p]["points"] for p in current), 2)
        current_eff = round(sum(eff_pts[p] for p in current), 2)
        sit = [p for p in current if p not in optimal_ids]
        start = [s for s in lu.slots if s.player_id and s.player_id not in set(supported_starters)]
        if start or sit:
            gain = round(lu.adjusted_total - current_eff, 2)
            gain_str = f"+{gain:g}" if gain >= 0 else f"{gain:g}"
            raw_note = (
                f" [dim](raw: {current_raw:g} -> {lu.total:g})[/]"
                if (current_eff != current_raw or lu.adjusted_total != lu.total)
                else ""
            )
            render_line(
                f"[bold green]{gain_str} points[/] vs your current lineup "
                f"([dim]{current_eff:g} -> {lu.adjusted_total:g}[/]){raw_note}:",
                console=console,
            )
            for s in start:
                pts_txt = (
                    f"{s.adjusted_points:g} adj, {s.points:g} raw"
                    if (s.adjusted_points is not None and s.adjusted_points != s.points)
                    else f"{s.points:g}"
                )
                render_line(f"  [green]START[/] {s.name} ({pts_txt}) in {s.slot}", console=console)
            for p in sit:
                if p in blocked_starters:
                    pts_txt = f"0 BLOCKED; {info[p]['points']:g} raw"
                elif eff_pts[p] != info[p]["points"]:
                    pts_txt = f"{eff_pts[p]:g} adj, {info[p]['points']:g} raw"
                else:
                    pts_txt = f"{info[p]['points']:g}"
                render_line(f"  [red]SIT[/]   {info[p]['name']} ({pts_txt})", console=console)
        else:
            if weekly and [s.player_id or "0" for s in lu.slots] != target.starters:
                render_line("Selected starters are unchanged; use the slot assignments above to preserve late-game flexibility.", console=console)
            else:
                render_line("[dim]your current lineup is already optimal.[/]", console=console)

    if lu.bench:
        top_bench = ", ".join(f"{b.name} ({b.points:g})" for b in lu.bench[:5])
        render_line(f"[dim]bench: {top_bench}[/]", console=console)
    if news_rev is not None:
        render_news_review(news_rev, console)
    render_qa_footer(qa_rep, console)


@app.command()
@_guard
def compare(
    player_a: str = typer.Argument(..., help="First player's full name or Sleeper ID."),
    player_b: str = typer.Argument(..., help="Second player's full name or Sleeper ID."),
    team: Optional[str] = typer.Option(None, help="Team name; defaults to yours."),
) -> None:
    """Compare two rostered players for current-week start/sit, including game locks."""
    cfg, sc = _load()
    ctx = _analysis_ctx(cfg, sc, include_secondary=False)
    ids = [resolve_player(p, ctx["players_meta"]) for p in (player_a, player_b)]
    target = _prepare_weekly(ctx, team)
    if any(pid not in target.player_ids for pid in ids):
        raise ValueError("Start/sit comparisons require both players on the selected roster")
    news_pids = list(dict.fromkeys(_active_roster_pids(target) + ids))
    updated_weekly, news_rev = _with_weekly_news(ctx["weekly"], news_pids, ctx["players_meta"], "start")
    ctx["weekly"] = updated_weekly
    result = compare_players(ids, target, ctx["projections"], ctx["scoring"], ctx["roster_positions"],
                             ctx["players_meta"], ctx["weekly"], str(cfg.season), ctx["week"])
    render_comparison(result, target, ctx, console, news_rev=news_rev)


# --- draft ---------------------------------------------------------------

def _active_draft(sc: SleeperClient, league_id: str) -> Optional[Dict[str, Any]]:
    """The league's live draft if one is running, else the most recent.

    Prefers an in-progress (or paused) draft, then a not-yet-started one, then
    falls back to the newest by season/start time."""
    drafts = sc.drafts(league_id)
    if not drafts:
        return None
    for status in ("drafting", "paused", "pre_draft"):
        for d in drafts:
            if d.get("status") == status:
                return d
    return sorted(drafts, key=lambda d: (d.get("season", ""), d.get("start_time") or 0),
                  reverse=True)[0]


@app.command()
@_guard
def draft(
    position: Optional[str] = typer.Option(None, "--position", "-p",
                                           help="QB/RB/WR/TE; filter the available list."),
    limit: int = typer.Option(30, help="How many available players to list."),
    rookies: bool = typer.Option(False, "--rookies", "-r", help="Available rookies only."),
    mode: Optional[str] = typer.Option(
        None, "--mode",
        help="contend|rebuild|auto (auto uses live window diagnosis, ignoring saved config).",
    ),
    draft_id: Optional[str] = typer.Option(None, "--draft-id",
                                           help="Override the auto-detected draft."),
) -> None:
    """Live draft board scored FOR your team: your picks, where you stand, and the
    best available ranked by fit (roster need + win-now/rebuild horizon), not raw
    market value alone."""
    mode_clean = _validate_window_mode(mode)
    cfg, sc = _load()
    if not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>` so it records you.")

    if not draft_id:
        summary = _active_draft(sc, cfg.league_id)
        if not summary:
            _fail("no draft found for this league.")
        draft_id = summary["draft_id"]
    # Always pull the single-draft endpoint: the /drafts list omits
    # slot_to_roster_id, which pick ownership needs.
    d = sc.draft(draft_id)
    if not d:
        _fail("no draft found for this league.")

    settings = d.get("settings") or {}
    teams = int(settings.get("teams") or cfg.format.num_teams)
    rounds = int(settings.get("rounds") or 0)
    dtype = (d.get("type") or "linear").lower()
    snake = dtype == "snake"
    reversal = int(settings.get("reversal_round") or 0)
    slot_to_roster = {int(k): v for k, v in (d.get("slot_to_roster_id") or {}).items()}
    if dtype not in ("linear", "snake") or rounds < 1:
        _fail(f"draft type '{dtype}' with {rounds} rounds is not supported "
              f"(only snake/linear, slot-based drafts).")

    rosters = _league_rosters(cfg, sc)
    mine = _pick_roster(rosters, None, cfg.user_id)
    if mine is None:
        _fail("could not find your roster in this league.")

    picks = sc.draft_picks(draft_id)
    traded = sc.draft_traded_picks(draft_id)
    made = len(picks)
    on_clock = made + 1

    draft_status = str(d.get("status") or "")
    rnd_now = (on_clock - 1) // teams + 1 if teams else 0
    head_status = {"drafting": "[green]drafting[/]", "complete": "[dim]complete[/]"}.get(
        draft_status, draft_status or "?")
    progress = (f"complete ({made} picks)" if draft_status == "complete"
                else f"round {rnd_now}/{rounds}, pick [bold]#{on_clock}[/] on the clock")
    render_panel(
        f"[bold]{cfg.name.strip()}[/]   {head_status}   {dtype}   {progress}\n"
        f"[dim]{cfg.format.label()}[/]",
        title="draft",
        console=console,
    )

    # your picks (made + upcoming, with gaps)
    owned = my_picks(mine.roster_id, slot_to_roster, traded, picks,
                     teams=teams, rounds=rounds, snake=snake, reversal_round=reversal)
    pick_rows = []
    prev = made
    for p in owned:
        if p.used:
            st = f"[dim]used -> {p.player_name} ({p.position or '-'})[/]"
            when = ""
        else:
            st = "[green]available[/]"
            gap = p.pick_no - prev - 1
            is_active_draft = draft_status in ("drafting", "in_progress")
            if p.pick_no == on_clock:
                when = "[bold green]ON THE CLOCK[/]" if is_active_draft else "upcoming"
            else:
                when = f"{gap} pick{'s' if gap != 1 else ''} away"
            prev = p.pick_no
        pick_rows.append((f"#{p.pick_no}", str(p.round), st, when))
    render_table(
        "your picks",
        [(c, "right" if c in ("pick", "rnd") else "left") for c in ("pick", "rnd", "status", "when")],
        pick_rows,
        console=console,
    )

    # taken = rostered league-wide + already drafted here
    players_meta = sc.players()
    taken: set = set()
    for r in rosters:
        taken.update(str(pid) for pid in r.player_ids)
    drafted_by_me = []
    for pk in picks:
        pid = pk.get("player_id")
        if pid:
            taken.add(str(pid))
            if pk.get("roster_id") == mine.roster_id:
                drafted_by_me.append(str(pid))

    # your roster by position (a needs glance) - includes what you drafted today.
    # Value it through value_roster so positions/values match `roster`/`power`.
    book = _book(cfg, include_secondary=False)
    have = set(mine.player_ids)
    merged = mine.model_copy(update={
        "player_ids": list(mine.player_ids) + [p for p in drafted_by_me if p not in have]})
    val = value_roster(merged, book, players_meta)

    # Team context FIRST: a pick recommendation that ignores your roster is just
    # the market read back to you. Slots drive both standing and starter-upgrade.
    league = sc.league(cfg.league_id) or {}
    roster_positions = league.get("roster_positions") or []
    all_vals = value_all_rosters(rosters, book, players_meta)
    my_rank = next((v.power_rank for v in all_vals if v.roster_id == mine.roster_id), None)
    val.power_rank = my_rank
    windows = _league_windows(
        sc, cfg, book, rosters, all_vals,
        league=league,
        players_meta=players_meta,
        mode_override=mode_clean,
        target_roster_id=mine.roster_id,
        window_mode=cfg.window_mode,
    )
    tw = next((w for w in windows if w.roster_id == mine.roster_id), None)
    target_to_status = {"contend": "contend", "rebuild": "rebuild", "middle_trap": "balanced"}
    if mode_clean in ("contend", "rebuild"):
        status = mode_clean
    elif tw is not None:
        status = target_to_status.get(tw.effective_target, "balanced")
    elif mode_clean is None and cfg.window_mode in ("contend", "rebuild"):
        status = cfg.window_mode
    else:
        status = "balanced"

    pool = available(book, taken, position=position)
    if rookies:
        pool = [a for a in pool
                if (players_meta.get(str(a.id)) or {}).get("years_exp") == 0]
    ctx, fits = rank_fits(pool, val, all_vals, roster_positions, status, limit)

    qa_rep = run_qa("draft", my_picks=owned, taken=taken, fits=fits, team_val=val)
    if is_json():
        emit_json(
            {
                "draft_id": draft_id,
                "status": draft_status,
                "type": dtype,
                "rounds": rounds,
                "on_clock": on_clock,
                "owned_picks": owned,
                "team_status": status,
                "team_context": ctx,
                "fits": fits,
            },
            qa_report=qa_rep,
        )
        return

    badge = {"contend": "[green]CONTEND[/]", "rebuild": "[yellow]REBUILD[/]",
             "balanced": "[cyan]BALANCED[/]"}.get(status, status.upper())
    rank_txt = f"power rank {my_rank}/{len(all_vals)}" if my_rank else "power rank n/a"
    render_panel(
        f"[bold]{val.team_name}[/]   status: {badge}   {rank_txt}",
        title="your team",
        console=console,
    )
    if not roster_positions:
        render_line("[dim]roster slots unknown - showing market-anchored fit.[/]", console=console)

    st_rows = []
    for s in ctx.standings:
        flag = " [yellow]thin[/]" if s.is_hole else ""
        st_rows.append((s.position, f"{s.mine:,}", f"{s.median:,}", f"{_signed(s.gap)}{flag}"))
    render_table(
        "where you stand",
        [(c, "right" if c != "pos" else "left") for c in ("pos", "your startable", "league median", "gap")],
        st_rows,
        console=console,
    )

    # recommended pick + best available FOR YOU
    if fits:
        top = fits[0]
        render_line(
            f"[bold green]recommend[/] -> [bold]{top.asset.name}[/] "
            f"({top.asset.position or '-'}) - {top.why}",
            console=console,
        )
    title = "best available - FOR YOU" + (f" - {position.upper()}" if position else "") + \
            (" (rookies)" if rookies else "")
    right = ("fit#", "mkt#", "FitScore", "value", "30d", "posrk")
    # FantasyCalc prices TE premium only as te+/te++; flag TEs when the league's
    # premium is one it cannot express (e.g. +0.25), so the gap stays visible.
    tep_on = cfg.format.tep > 0 and cfg.format.fantasycalc_tep() is None
    fit_rows = []
    for i, f in enumerate(fits, 1):
        a = f.asset
        pos = (a.position or "-") + ("*" if tep_on and a.position == "TE" else "")
        posrk = f"{a.position}{a.position_rank}" if a.position_rank else "-"
        fit_rows.append((
            str(i), a.name, pos, posrk, str(f.market_rank),
            f"{f.fit_score:,.0f}", f"{a.value:,}",
            _signed(a.trend_30day) if a.trend_30day else "-", f.why,
        ))
    render_table(
        title,
        [(c, "right" if c in right else "left") for c in ("fit#", "player", "pos", "posrk", "mkt#", "FitScore", "value", "30d", "why")],
        fit_rows,
        console=console,
    )
    if tep_on:
        render_line(
            f"[dim]* TE value runs conservative: FantasyCalc's TE premium "
            f"starts at +0.5, but your league scores +{cfg.format.tep:g} TEP, "
            f"so TEs are worth a bit more than shown.[/]",
            console=console,
        )
    render_line(
        "[dim]FitScore = market value adjusted for YOUR roster fit + "
        "win-now/rebuild horizon. mkt# is the raw dynasty-value rank. "
        "The pick call is yours.[/]",
        console=console,
    )
    render_qa_footer(qa_rep, console)


_LLM_BACKENDS = SUPPORTED_BACKENDS + ["auto"]
MAX_ASK_TOOLS = 3


def _extract_ask_payload(response: str) -> Optional[Dict[str, Any]]:
    candidates = [response.strip()]
    for match in re.finditer(r"```(?:json)?\s*(.*?)\s*```", response, re.DOTALL):
        candidates.append(match.group(1).strip())
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            data = json.loads(cand)
        except Exception:
            continue
        if isinstance(data, dict) and ("tools" in data or "tool" in data):
            return data
    return None


def _parse_ask_calls(response: str) -> List[Tuple[Any, Dict[str, Any]]]:
    payload = _extract_ask_payload(response)
    if payload is None:
        return []
    if "tools" in payload and isinstance(payload["tools"], list):
        raw_items = payload["tools"]
    elif "tool" in payload:
        raw_items = [payload]
    else:
        return []
    calls: List[Tuple[Any, Dict[str, Any]]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            calls.append((item, {}))
            continue
        kwargs = item.get("kwargs") or {}
        if not isinstance(kwargs, dict):
            kwargs = {}
        calls.append((item.get("tool"), kwargs))
    return calls


@app.command()
@_guard
def ask(
    query: str = typer.Argument(..., help="Natural language question about your league"),
    backend: Optional[str] = typer.Option(None, "--backend", help="Override backend (agy, gemini, claude, ollama)"),
) -> None:
    """Ask natural language questions about trades, lineups, waivers, or league setup."""
    if is_json() and not query.strip():
        _fail("query cannot be empty.")
    cfg = load_config() if config_exists() else None
    target_backend = (backend or (cfg.llm_backend if cfg else "auto")).lower()
    if target_backend not in _LLM_BACKENDS:
        _fail(f"Invalid backend '{target_backend}'. Must be one of: {', '.join(_LLM_BACKENDS)}")
    ollama_model = cfg.ollama_model if cfg else "llama3.2"

    try:
        runner_inst = TerminalRunner(backend=target_backend, ollama_model=ollama_model)
    except RuntimeError as e:
        _fail(str(e))

    system_prompt = (
        f"You are an AI assistant for a Sleeper dynasty fantasy football CLI (`ff`).\n"
        f"Available tools: {json.dumps(TOOL_SCHEMAS)}\n"
        f"If the query requires league data, competitive window diagnosis, trade calculations, lineup optimization, "
        f"waivers, draft fit, or onboarding, respond with ONLY a JSON tool call block in either format:\n"
        f'{{"tool": "<tool_name>", "kwargs": {{ ... }}}}\n'
        f'Or for cross-cutting questions requiring up to {MAX_ASK_TOOLS} tools:\n'
        f'{{"tools": [{{"tool": "<tool_name>", "kwargs": {{ ... }}}}, ...]}}\n'
        f"Do NOT include conversational text when issuing a tool call. If no tool is needed, respond in plain Markdown."
    )

    try:
        first_response = runner_inst.run(prompt=query, system_prompt=system_prompt)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, RuntimeError) as e:
        _fail(f"LLM runner failed ({e}).")

    raw_calls = _parse_ask_calls(first_response)
    if not raw_calls:
        qa_rep = run_qa("ask", tool_name=None, result={}, query=query)
        if is_json():
            emit_json({"query": query, "tools": [], "response": first_response}, qa_report=qa_rep)
            return
        render_markdown(first_response, console=console)
        render_qa_footer(qa_rep, console)
        return

    unknown = [name for name, _ in raw_calls if not isinstance(name, str) or name not in ALLOWED_TOOLS]
    if unknown:
        bad = unknown[0]
        qa_rep = run_qa("ask", tool_name=str(bad), result={"error": f"Unknown tool: {bad}"}, query=query)
        if is_json():
            emit_json(
                {
                    "query": query,
                    "error": f"Unknown tool '{bad}'.",
                    "known_tools": sorted(ALLOWED_TOOLS),
                },
                qa_report=qa_rep,
            )
            return
        render_line(f"[red]Unknown tool '{bad}'.[/] Known tools: {', '.join(sorted(ALLOWED_TOOLS))}.", console=console)
        render_qa_footer(qa_rep, console)
        return

    setup_call = next(((n, kw) for n, kw in raw_calls if n == "setup_league"), None)
    if setup_call is not None and cfg:
        # a model's tool choice must never switch leagues (and drop draft_order) under a saved config
        if is_json():
            emit_json(
                {
                    "query": query,
                    "tool": "setup_league",
                    "already_configured": True,
                    "message": "Already configured; run `ff setup <username>` to switch leagues.",
                }
            )
            return
        render_line("Already configured; run `ff setup <username>` to switch leagues.", console=console)
        return
    if setup_call is not None:
        _, setup_kwargs = setup_call
        username = setup_kwargs.get("username")
        if not username:
            if is_json():
                emit_json(
                    {
                        "query": query,
                        "tool": "setup_league",
                        "error": "Please provide your Sleeper username to complete onboarding.",
                    }
                )
                return
            render_line("[yellow]Please provide your Sleeper username to complete onboarding.[/]", console=console)
            return
        try:
            cfg = onboard_user(username=username, league_id=setup_kwargs.get("league_id"))
        except ValueError as e:
            if is_json():
                emit_json({"query": query, "tool": "setup_league", "error": str(e)})
                return
            render_line(f"[red]{e}[/]", console=console)
            return
        qa_rep = run_qa("ask", tool_name="setup_league", result={"username": username}, query=query)
        if is_json():
            emit_json(
                {"query": query, "tool": "setup_league", "username": username, "config": cfg},
                qa_report=qa_rep,
            )
            return
        render_line(
            f"[bold green]Successfully onboarded Sleeper league[/] "
            f"[cyan]{cfg.league_name or cfg.league_id}[/] for user [bold]{username}[/]!",
            console=console,
        )
        render_qa_footer(qa_rep, console)
        return

    if not cfg:
        if is_json():
            emit_json(
                {
                    "query": query,
                    "error": "No league configured yet. Please provide your Sleeper username to get started.",
                }
            )
            return
        render_line("[yellow]No league configured yet.[/] Please provide your Sleeper username to get started (e.g. `ff ask 'setup league for username'`).", console=console)
        return

    calls: List[Tuple[str, Dict[str, Any]]] = []
    seen: Set[Tuple[str, str]] = set()
    for name, kwargs in raw_calls:
        tool_str = str(name)
        key = (tool_str, json.dumps(kwargs, sort_keys=True))
        if key in seen:
            continue
        seen.add(key)
        calls.append((tool_str, kwargs))
        if len(calls) >= MAX_ASK_TOOLS:
            break

    sc = SleeperClient()
    ctx = _analysis_ctx(cfg, sc)

    executed_names: List[str] = []
    batch_results: List[Dict[str, Any]] = []
    success_count = 0
    for tool_name, kwargs in calls:
        executed_names.append(tool_name)
        try:
            if tool_name in ("get_waivers", "get_weekly_waivers"):
                ctx["trending"] = _trending_adds(sc, int(kwargs.get("limit") or 25))
            res = dispatch_tool(tool_name, kwargs, ctx)
            batch_results.append({"tool": tool_name, "kwargs": kwargs, "result": res})
            success_count += 1
        except Exception as e:
            batch_results.append({"tool": tool_name, "kwargs": kwargs, "error": str(e)})

    if success_count == 0:
        if len(calls) == 1:
            only_name = executed_names[0]
            only_err = batch_results[0]["error"]
            qa_rep = run_qa(
                "ask",
                tool_name=only_name,
                tool_names=executed_names,
                result={"error": only_err},
                query=query,
            )
            if is_json():
                emit_json(
                    {
                        "query": query,
                        "tools": executed_names,
                        "results": batch_results,
                        "error": only_err,
                    },
                    qa_report=qa_rep,
                )
                return
            render_line(f"[red]Error executing tool calculation '{only_name}':[/] {only_err}", console=console)
        else:
            details = "; ".join(f"{r['tool']}: {r['error']}" for r in batch_results)
            qa_rep = run_qa(
                "ask",
                tool_name=None,
                tool_names=executed_names,
                result=batch_results,
                query=query,
            )
            if is_json():
                emit_json(
                    {
                        "query": query,
                        "tools": executed_names,
                        "results": batch_results,
                        "error": details,
                    },
                    qa_report=qa_rep,
                )
                return
            render_line(f"[red]Error executing tool calculation:[/] {details}", console=console)
        render_qa_footer(qa_rep, console)
        return

    qa_tool_name: Optional[str]
    qa_result: Any
    if len(calls) == 1:
        single_name, single_kwargs = calls[0]
        qa_tool_name = single_name
        qa_result = batch_results[0]["result"]
        synthesis_prompt = (
            f"User Query: '{query}'\n"
            f"Executed Tool: '{single_name}' with args {json.dumps(single_kwargs)}\n"
            f"Deterministic Calculation Result:\n{json.dumps(qa_result, indent=2)}\n\n"
            f"Provide a concise, helpful, human-friendly explanation of these results in plain Markdown."
        )
    else:
        qa_tool_name = None
        qa_result = batch_results
        synthesis_prompt = (
            f"User Query: '{query}'\n"
            f"Executed Tools ({len(batch_results)}):\n{json.dumps(batch_results, indent=2)}\n\n"
            f"Provide a concise, helpful, human-friendly explanation synthesizing all deterministic results in plain Markdown."
        )

    try:
        final_response = runner_inst.run(prompt=synthesis_prompt)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, RuntimeError) as e:
        _fail(f"LLM runner failed ({e}).")
    qa_rep = run_qa(
        "ask",
        tool_name=qa_tool_name,
        tool_names=executed_names,
        result=qa_result,
        query=query,
    )
    if is_json():
        emit_json(
            {
                "query": query,
                "tools": executed_names,
                "results": batch_results,
                "response": final_response,
            },
            qa_report=qa_rep,
        )
        return
    render_markdown(final_response, console=console)
    render_qa_footer(qa_rep, console)


@config_app.command(name="set-llm")
@_guard
def set_llm(
    backend: str = typer.Argument(..., help="LLM backend: auto, agy, gemini, claude, ollama"),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Ollama model name (defaults to llama3.2)"),
) -> None:
    """Configure the LLM backend used by 'ff ask'."""
    if not config_exists():
        _fail("No league configured. Run 'ff setup <username>' first.")
    try:
        cfg = load_config()
    except FileNotFoundError:
        _fail("No league configured. Run 'ff setup <username>' first.")
    backend_clean = backend.lower()
    if backend_clean not in _LLM_BACKENDS:
        _fail(f"Invalid backend '{backend}'. Must be one of: {', '.join(_LLM_BACKENDS)}")
    cfg.llm_backend = backend_clean
    if model:
        cfg.ollama_model = model
    path = save_config(cfg)
    if is_json():
        emit_json({"llm_backend": backend_clean, "ollama_model": cfg.ollama_model, "config_path": path})
        return
    render_line(
        f"[bold green]Updated LLM backend[/] to [cyan]{backend_clean}[/]"
        + (f" (model: [cyan]{model}[/])" if model else "")
        + f"\nconfig: {path}",
        console=console,
    )


_DECISIONS_MODES = ("auto", "off")


@config_app.command(name="set-decisions")
@_guard
def set_decisions(
    mode: str = typer.Argument(..., help="Semantic news triage mode: auto or off"),
) -> None:
    """Configure Gemini Decisions API semantic news triage (auto when GEMINI_API_KEY is set, or off)."""
    if not config_exists():
        _fail("No league configured. Run 'ff setup <username>' first.")
    try:
        cfg = load_config()
    except FileNotFoundError:
        _fail("No league configured. Run 'ff setup <username>' first.")
    mode_clean = mode.lower()
    if mode_clean not in _DECISIONS_MODES:
        _fail(f"Invalid decisions mode '{mode}'. Must be one of: {', '.join(_DECISIONS_MODES)}")
    cfg.decisions_mode = mode_clean  # type: ignore[assignment]
    path = save_config(cfg)
    if is_json():
        emit_json({"decisions_mode": mode_clean, "config_path": path})
        return
    render_line(f"[bold green]Updated decisions mode[/] to [cyan]{mode_clean}[/]\nconfig: {path}", console=console)


@config_app.command(name="set-window")
@_guard
def set_window(
    mode: str = typer.Argument(..., help="Target window mode: auto, contend, or rebuild"),
) -> None:
    """Configure the competitive window target mode used across commands."""
    if not config_exists():
        _fail("No league configured. Run 'ff setup <username>' first.")
    try:
        cfg = load_config()
    except FileNotFoundError:
        _fail("No league configured. Run 'ff setup <username>' first.")
    mode_clean = mode.lower()
    if mode_clean not in _WINDOW_MODES:
        _fail(f"Invalid window mode '{mode}'. Must be one of: {', '.join(_WINDOW_MODES)}")
    cfg.window_mode = mode_clean
    path = save_config(cfg)
    if is_json():
        emit_json({"window_mode": mode_clean, "config_path": path})
        return
    render_line(f"[bold green]Updated window mode[/] to [cyan]{mode_clean}[/]\nconfig: {path}", console=console)


_DRAFT_ORDER_MODES: Dict[str, Literal["reverse_standings", "toilet_bowl_lottery"]] = {
    "reverse-standings": "reverse_standings",
    "reverse_standings": "reverse_standings",
    "toilet-bowl-lottery": "toilet_bowl_lottery",
    "toilet_bowl_lottery": "toilet_bowl_lottery",
}
_TOILET_BOWL_ADVANCES: Dict[str, Literal["winner", "loser"]] = {
    "winner": "winner",
    "loser": "loser",
}


@config_app.command(name="set-draft-order")
@_guard
def set_draft_order(
    mode: str = typer.Argument(
        ..., help="Round 1 draft order mode: reverse-standings or toilet-bowl-lottery"
    ),
    weights: Optional[str] = typer.Option(
        None,
        "--weights",
        "-w",
        help="Comma-separated lottery weights ordered 1st..last in toilet bowl (e.g. '20,17,14,11,8,5')",
    ),
    advances: Optional[str] = typer.Option(
        None,
        "--advances",
        "-a",
        help="Toilet-bowl bracket advancement rule: winner or loser",
    ),
) -> None:
    """Configure Round 1 vs later-round rookie draft order rules."""
    if not config_exists():
        _fail("No league configured. Run 'ff setup <username>' first.")
    try:
        cfg = load_config()
    except FileNotFoundError:
        _fail("No league configured. Run 'ff setup <username>' first.")

    mode_clean = _DRAFT_ORDER_MODES.get(mode.strip().lower())
    if mode_clean is None:
        _fail(
            f"Invalid draft order mode '{mode}'. Must be one of: reverse-standings, toilet-bowl-lottery"
        )

    if weights is not None:
        raw_parts = [p.strip() for p in weights.split(",")]
        if any(not p for p in raw_parts):
            _fail(
                f"Invalid lottery weights '{weights}'. Expected comma-separated positive integers (e.g. '20,17,14,11,8,5')."
            )
        try:
            parsed_weights = [int(p) for p in raw_parts]
        except ValueError:
            _fail(
                f"Invalid lottery weights '{weights}'. Expected comma-separated positive integers (e.g. '20,17,14,11,8,5')."
            )
    else:
        parsed_weights = list(cfg.draft_order.lottery_weights)

    if advances is not None:
        advances_clean = _TOILET_BOWL_ADVANCES.get(advances.strip().lower())
        if advances_clean is None:
            _fail(
                f"Invalid --advances '{advances}'. Must be one of: {', '.join(_TOILET_BOWL_ADVANCES)}"
            )
    else:
        advances_clean = cfg.draft_order.toilet_bowl_advances

    try:
        rules = DraftOrderRules(
            round1_mode=mode_clean,
            later_rounds_mode=cfg.draft_order.later_rounds_mode,
            lottery_weights=parsed_weights,
            toilet_bowl_advances=advances_clean,
        )
    except ValidationError as e:
        _fail(f"Invalid draft order rules: {e}")
    if rules.round1_mode == "toilet_bowl_lottery":
        # reject weights that don't match this league's non-playoff team count before saving
        league = SleeperClient().league(cfg.league_id) or {}
        try:
            _validate_draft_order(
                int(league.get("total_rosters") or cfg.format.num_teams),
                int((league.get("settings") or {}).get("playoff_teams") or 6),
                rules,
            )
        except ValueError as e:
            _fail(str(e))

    cfg.draft_order = rules
    path = save_config(cfg)
    if is_json():
        emit_json({"draft_order": rules, "config_path": path})
        return
    weights_str = ", ".join(str(w) for w in rules.lottery_weights)
    render_line(
        f"[bold green]Updated draft order[/] Round 1: [cyan]{rules.round1_mode}[/] | "
        f"Rounds 2+: [cyan]{rules.later_rounds_mode}[/] | "
        f"advances: [cyan]{rules.toilet_bowl_advances}[/] | "
        f"weights: [cyan][{weights_str}][/] ({sum(rules.lottery_weights)} balls)\n"
        f"config: {path}",
        console=console,
    )


@app.command(name="qa")
@_guard
def qa_cmd(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show granular check details."),
) -> None:
    """Run full-system diagnostic invariant audits across all league domains."""
    cfg, sc = _load()
    reports: List[Any] = []

    # 1. Setup audit
    reports.append(run_qa("setup", config=cfg))

    # 2. Rosters & Power audit
    book = _book(cfg, include_secondary=True)
    rosters = _league_rosters(cfg, sc)
    players_meta = sc.players()
    valuations = value_all_rosters(rosters, book, players_meta)
    reports.append(run_qa("power", valuations=valuations, rosters=rosters))

    my_roster = _pick_roster(rosters, None, cfg.user_id)
    if my_roster:
        my_val = next((v for v in valuations if v.roster_id == my_roster.roster_id), valuations[0])
        reports.append(run_qa("roster", valuation=my_val, target_roster=my_roster))

    # 3. Draft picks ledger audit
    league = sc.league(cfg.league_id) or {}
    seasons, rounds_n = _pick_window(sc, cfg, league)
    sim = _season_sim(cfg, sc, league, rosters)
    if sim:
        reports.append(run_qa("standings", projections=sim, rosters=rosters))
    ranks, r1_ranks, _ = _finish_ranks_by_round(sim, valuations)
    traded = sc.traded_picks(cfg.league_id)
    ledger = pick_ledger(
        rosters, traded, book, ranks, seasons=seasons, rounds=rounds_n, round1_ranks=r1_ranks
    )
    reports.append(run_qa("picks", ledger=ledger, rosters=rosters))

    # 4. Values audit
    top_assets = book.top(limit=20)
    reports.append(run_qa("values", assets=top_assets, market="both"))

    # 5. Cleanup audit
    if my_roster:
        settings = league.get("settings") or {}
        audit = audit_roster(
            my_roster, book, players_meta,
            roster_positions=league.get("roster_positions") or [],
            taxi_slots=int(settings.get("taxi_slots") or 0),
            reserve_slots=int(settings.get("reserve_slots") or 0),
            taxi_allow_vets=bool(settings.get("taxi_allow_vets")),
            taxi_years=settings.get("taxi_years"),
            ir_statuses=ir_eligible_statuses(settings),
        )
        reports.append(run_qa("cleanup", audit=audit))

    # 6. Waivers audit
    trending_adds = sc.trending(kind="add", limit=50)
    targets = waiver_targets(trending_adds, book, rosters, players_meta, limit=20,
                             roster_positions=league.get("roster_positions") or [])
    reports.append(run_qa("waivers", targets=targets, rosters=rosters,
                          roster_positions=league.get("roster_positions") or []))

    # 7. Movers / Arbitrage audit
    arb_movers = find_arbitrage_movers(rosters=rosters, book=book, min_value=1000, limit=20)
    reports.append(run_qa("movers", movers=arb_movers, mode="arbitrage"))

    # 8. Window audit
    windows = _league_windows(
        sc, cfg, book, rosters, valuations,
        league=league,
        players_meta=players_meta,
        target_roster_id=my_roster.roster_id if my_roster else None,
        window_mode=cfg.window_mode if my_roster else "auto",
        ledger=ledger,
        season_sim=sim,
        next_season=seasons[0],
    )
    reports.append(run_qa("window", windows=windows, rosters=rosters))

    if verbose and not is_json():
        for r in reports:
            render_qa_footer(r, console, mode="verbose")
    render_qa_full_report(reports, console)


@app.command(name="doctor", hidden=True)
@_guard
def doctor_cmd(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show granular check details."),
) -> None:
    """Diagnostic system health check (alias for `ff qa`)."""
    qa_cmd(verbose=verbose)


@app.command()
def version() -> None:
    """Print the ff version."""
    if is_json():
        emit_json({"version": __version__})
        return
    render_line(f"ff {__version__}", console=console)


if __name__ == "__main__":
    app()
