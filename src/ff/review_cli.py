"""CLI sub-app (`ff review`) for deterministic trade, waiver, and lineup red-team reviews."""

from __future__ import annotations

import functools
import inspect
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional, Sequence, Set, Tuple

import requests
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ff.analysis import (
    analyze_trade,
    audit_roster,
    detect_season_phase,
    ir_eligible_statuses,
    offer_verdict,
    optimal_lineup,
    projected_points,
    review_lineup,
    review_trade,
    review_waiver,
    value_all_rosters,
)
from ff.analysis.compare import resolve_player
from ff.analysis.lineup import BENCH_SLOTS, SLOT_ELIGIBILITY
from ff.analysis.weekly_waivers import weekly_waivers
from ff.contracts import (
    DecisionReview,
    FabClaim,
    Lineup,
    NewsReview,
    Roster,
    TeamWindow,
)
from ff.contracts.models import WeeklyContext, WeeklyWaivers
from ff.news import review_players
from ff.projections import ProjectionsClient
from ff.qa import render_qa_footer, run_qa
from ff.services.weekly import load_weekly
from ff.sleeper import build_rosters
from ff.values import ValueBook

review_app = typer.Typer(
    help="Run deterministic red-team reviews for trade, waiver, and lineup decisions."
)

_ORIG_PROJECTIONS_CLIENT = ProjectionsClient
_ORIG_LOAD_WEEKLY = load_weekly

_POSTURE_STYLES: Dict[str, Tuple[str, str]] = {
    "BLOCKED": ("bold red", "red"),
    "RETHINK": ("bold red", "red"),
    "CAUTION": ("bold yellow", "yellow"),
    "GO": ("bold green", "green"),
}

_SEVERITY_STYLES: Dict[str, str] = {
    "BLOCKER": "bold red",
    "RISK": "red",
    "WATCH": "yellow",
    "UNKNOWN": "cyan",
    "CLEAR": "dim",
}


def _cli() -> Any:
    import ff.cli as cli_mod

    return cli_mod


def _console() -> Console:
    return _cli().console


def _fail(msg: str) -> NoReturn:
    _cli()._fail(msg)
    raise typer.Exit(1)


def _guard(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Delegate exception handling to `ff.cli._guard` while preserving Typer signatures."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _cli()._guard(fn)(*args, **kwargs)

    wrapper.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    return wrapper


def _projections_client() -> Any:
    if ProjectionsClient is not _ORIG_PROJECTIONS_CLIENT:
        return ProjectionsClient()
    return getattr(_cli(), "ProjectionsClient", ProjectionsClient)()


def _call_load_weekly(
    sc: Any,
    league_id: str,
    roster: Roster,
    season: str,
    week: int,
    league: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    candidate_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[WeeklyContext, Dict[str, Any]]:
    fn = load_weekly if load_weekly is not _ORIG_LOAD_WEEKLY else getattr(_cli(), "load_weekly", load_weekly)
    if candidate_meta:
        return fn(sc, league_id, roster, season, week, league, meta, candidate_meta=candidate_meta)
    return fn(sc, league_id, roster, season, week, league, meta)


def _fetch_weekly_bundle(
    *,
    sc: Any,
    cfg: Any,
    target: Roster,
    league: Dict[str, Any],
    players_meta: Dict[str, Any],
    season_val: str,
    week_val: int,
    attempt_weekly: bool,
    require_proj_for_weekly: bool = False,
) -> Tuple[Optional[Dict[str, Dict[str, Any]]], Optional[WeeklyContext], Dict[str, Any], List[str]]:
    """Fetch weekly projections and optional live WeeklyContext, degrading cleanly on errors."""
    proj_client = _projections_client()
    candidate_meta: Optional[Dict[str, Any]] = None
    proj: Optional[Dict[str, Dict[str, Any]]] = None
    gaps: List[str] = []

    try:
        if hasattr(proj_client, "snapshot"):
            raw_proj, candidate_meta = proj_client.snapshot(season_val, week_val, fresh=True)
        else:
            raw_proj = proj_client.week(season_val, week_val, fresh=True)
        proj = raw_proj or None
    except (ValueError, requests.exceptions.RequestException) as exc:
        gaps.append(f"Weekly projections unavailable for {season_val} week {week_val}: {exc}")

    if proj is None and not gaps:
        gaps.append(f"No projections published for {season_val} week {week_val}.")

    weekly: Optional[WeeklyContext] = None
    updated_meta = players_meta
    if attempt_weekly:
        if league.get("season_type", "regular") != "regular":
            gaps.append(
                "League is not in regular season; weekly availability and game locks unverified."
            )
        elif not require_proj_for_weekly or proj is not None:
            try:
                weekly, updated_meta = _call_load_weekly(
                    sc,
                    cfg.league_id,
                    target,
                    season_val,
                    week_val,
                    league,
                    players_meta,
                    candidate_meta=candidate_meta,
                )
            except (ValueError, requests.exceptions.RequestException) as exc:
                weekly = None
                gaps.append(f"Weekly schedule/availability feed unavailable: {exc}")

    return proj, weekly, updated_meta, gaps


def _split_tokens(values: Sequence[str]) -> List[str]:
    """Flatten repeatable and comma-separated asset tokens while preserving order."""
    out: List[str] = []
    for raw in values:
        for part in raw.split(","):
            tok = part.strip()
            if tok:
                out.append(tok)
    return out


def _resolve_player_id(
    token: Optional[str],
    book: ValueBook,
    meta: Dict[str, Any],
) -> Optional[str]:
    if token is None:
        return None
    tok = token.strip()
    if not tok:
        return None
    if tok in meta and isinstance(meta[tok], dict):
        return tok
    if meta:
        try:
            return resolve_player(tok, meta)
        except ValueError:
            pass
    resolved = book.resolve(tok)
    if resolved is not None and not resolved.is_pick:
        return resolved.id
    return None


def _resolve_picks_for_review(
    cli: Any,
    cfg: Any,
    sc: Any,
    book: ValueBook,
    players_meta: Dict[str, Any],
    give_tokens: List[str],
    get_tokens: List[str],
    partner: Optional[str],
    *,
    json_output: bool,
) -> Tuple[List[str], List[str], Any]:
    if not json_output:
        return cli._resolve_trade_pick_tokens(
            cfg, sc, book, players_meta, give_tokens, get_tokens, partner
        )
    captured_err = ""
    try:
        with cli.console.capture() as cap:
            try:
                return cli._resolve_trade_pick_tokens(
                    cfg, sc, book, players_meta, give_tokens, get_tokens, partner
                )
            except typer.Exit:
                captured_err = cap.get()
                raise
    except typer.Exit:
        if captured_err:
            cli.console.print(captured_err.rstrip("\n"), markup=False)
        raise


def render_decision_review(review: DecisionReview, console: Console) -> None:
    """Render a DecisionReview posture panel, fixed-order checks table, and data gaps."""
    posture_style, border_style = _POSTURE_STYLES.get(review.posture, ("bold white", "white"))
    header = Text()
    header.append(f"Posture: {review.posture}", style=posture_style)
    header.append("   ")
    header.append(review.subject, style="bold")
    console.print(Panel.fit(header, title=f"Decision Review ({review.action})", border_style=border_style))

    table = Table(title=f"Checks ({len(review.findings)})")
    table.add_column("Dimension")
    table.add_column("Severity")
    table.add_column("Summary & Evidence")

    for finding in review.findings:
        is_clear = finding.severity == "CLEAR"
        dim_cell = Text(finding.dimension, style="dim" if is_clear else "bold")
        sev_cell = Text(finding.severity, style=_SEVERITY_STYLES.get(finding.severity, "white"))
        detail_cell = Text(finding.summary, style="dim" if is_clear else "")
        for item in finding.evidence:
            detail_cell.append(f"\n• {item}", style="dim" if is_clear else "")
        table.add_row(dim_cell, sev_cell, detail_cell)

    console.print(table)

    if review.data_gaps:
        console.print("[bold yellow]Data Gaps:[/]")
        for gap in review.data_gaps:
            console.print(Text(f"  • {gap}", style="yellow"))


def _emit_review(review: DecisionReview, *, json_output: bool) -> None:
    qa_rep = run_qa("review", review=review)
    if json_output:
        typer.echo(review.model_dump_json(indent=2))
        return
    con = _console()
    render_decision_review(review, con)
    render_qa_footer(qa_rep, con)


@review_app.command(name="trade")
@_guard
def review_trade_cmd(
    give: List[str] = typer.Option(..., "--give", help="Assets you send (repeatable or comma-separated)."),
    get: List[str] = typer.Option(..., "--get", help="Assets you receive (repeatable or comma-separated)."),
    partner: Optional[str] = typer.Option(
        None, "--partner", help="Trade partner team/username for pick attribution and window fit."
    ),
    market: str = typer.Option(
        "dp", "--market", "-m", help="Market: dp, ktc, both, or fc (default: dp)."
    ),
    ktc_file: Optional[Path] = typer.Option(
        None, "--ktc-file", help="Load KeepTradeCut values from a local ktc_pool.json file."
    ),
    fc_only: bool = typer.Option(
        False, "--fc-only", help="Evaluate using FantasyCalc only (skip secondary market)."
    ),
    mode: Optional[str] = typer.Option(
        None, "--mode", help="Override window target: auto, contend, or rebuild."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print only machine-readable DecisionReview JSON to stdout."
    ),
) -> None:
    """Run all 7 deterministic red-team checks on a proposed trade."""
    cli = _cli()
    market_clean = market.lower()
    if market_clean not in ("fc", "dp", "dealer", "ktc", "both"):
        _fail("--market must be fc, dp, ktc, or both.")
    mode_clean = cli._validate_window_mode(mode)

    cfg, sc = cli._load()
    include_secondary = not fc_only and market_clean != "fc"
    sec_arg = (
        "ktc"
        if (market_clean in ("dealer", "ktc") or ktc_file is not None)
        else ("none" if not include_secondary else "dp")
    )
    effective_fc_only = fc_only or (market_clean == "fc")
    book = cli._book(
        cfg,
        include_secondary=include_secondary,
        fresh=True,
        sc=sc,
        secondary=sec_arg,
        ktc_file=ktc_file,
    )

    give_tokens = _split_tokens(give)
    get_tokens = _split_tokens(get)
    players_meta = sc.players() or {}
    give_tokens, get_tokens, pick_ctx = _resolve_picks_for_review(
        cli,
        cfg,
        sc,
        book,
        players_meta,
        give_tokens,
        get_tokens,
        partner,
        json_output=json_output,
    )

    evaluation, _ = analyze_trade(
        get_tokens,
        give_tokens,
        book,
        labels=("You get", "You give"),
        include_secondary=include_secondary,
        players_meta=players_meta,
    )
    check_ktc = (not effective_fc_only) and book.secondary_source == "ktc"
    problems = cli.check_calculators(book.secondary_html, check_ktc=check_ktc)
    verdict = offer_verdict(evaluation, calculator_problems=problems, fc_only=effective_fc_only)

    season_phase = detect_season_phase(sc.state() if hasattr(sc, "state") else None)
    league = (
        pick_ctx.league
        if pick_ctx.league is not None
        else (sc.league(cfg.league_id) or {} if hasattr(sc, "league") else {})
    )
    rosters: List[Roster] = (
        pick_ctx.rosters
        if pick_ctx.rosters is not None
        else (
            cli._league_rosters(cfg, sc)
            if hasattr(sc, "rosters") and hasattr(sc, "league_users")
            else []
        )
    )
    my_roster = cli._pick_roster(rosters, None, cfg.user_id) if (rosters and cfg.user_id) else None
    partner_roster = cli._match_partner_roster(partner, rosters) if (partner and rosters) else None

    my_window: Optional[TeamWindow] = None
    partner_window: Optional[TeamWindow] = None
    if rosters and (my_roster is not None or partner_roster is not None):
        valuations = (
            pick_ctx.valuations
            if pick_ctx.valuations is not None
            else value_all_rosters(rosters, book, players_meta)
        )
        windows = cli._league_windows(
            sc,
            cfg,
            book,
            rosters,
            valuations,
            league=league,
            players_meta=players_meta,
            mode_override=mode_clean,
            target_roster_id=my_roster.roster_id if my_roster is not None else None,
            window_mode=cfg.window_mode if my_roster is not None else "auto",
            ledger=pick_ctx.ledger,
            season_phase=season_phase,
        )
        if my_roster is not None:
            my_window = next((w for w in windows if w.roster_id == my_roster.roster_id), None)
        if partner_roster is not None:
            partner_window = next(
                (w for w in windows if w.roster_id == partner_roster.roster_id), None
            )

    standings = cli._season_sim_safe(cfg, sc, league, rosters) if (rosters and league) else []
    pick_attributions: List[Tuple[str, int, Optional[str]]] = []
    for lk in pick_ctx.links or ():
        if lk.team_linked and lk.original_roster_id is not None:
            side = "get" if lk.side_label == "You get" else "give"
            pick_tok = f"{lk.season} {cli._ordinal_round(lk.round)}" + (
                f" ({lk.tier.capitalize()})" if lk.tier else ""
            )
            pick_attributions.append((side, lk.original_roster_id, pick_tok))

    trade_pids = [
        a.id for a in (evaluation.side_a.assets + evaluation.side_b.assets) if not a.is_pick
    ]
    news_rev: Optional[NewsReview] = (
        review_players(trade_pids, players_meta, "trade") if trade_pids else None
    )

    review = review_trade(
        evaluation=evaluation,
        verdict=verdict,
        book=book,
        my_roster=my_roster,
        my_window=my_window,
        season_phase=season_phase,
        roster_positions=league.get("roster_positions") or [],
        players_meta=players_meta,
        news_review=news_rev,
        partner_window=partner_window,
        league_settings=league.get("settings") or {},
        standings=standings,
        pick_attributions=pick_attributions or None,
        fc_only=effective_fc_only,
    )
    _emit_review(review, json_output=json_output)


@review_app.command(name="waiver")
@_guard
def review_waiver_cmd(
    add: str = typer.Option(..., "--add", help="Player name or Sleeper ID to add."),
    drop: Optional[str] = typer.Option(
        None, "--drop", help="Player name or Sleeper ID to drop (optional when room exists)."
    ),
    bid: Optional[int] = typer.Option(None, "--bid", help="Proposed FAAB bid in dollars."),
    team: Optional[str] = typer.Option(None, "--team", help="Team name; defaults to yours."),
    mode: Optional[str] = typer.Option(
        None, "--mode", help="Override window target: auto, contend, or rebuild."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print only machine-readable DecisionReview JSON to stdout."
    ),
) -> None:
    """Run all 6 deterministic red-team checks on a proposed waiver claim."""
    cli = _cli()
    mode_clean = cli._validate_window_mode(mode)
    cfg, sc = cli._load()
    if team is None and not cfg.user_id:
        _fail(
            "your team is unknown. Re-run `ff setup <username>` so it records you, "
            'or pass --team "<team>".'
        )

    league = sc.league(cfg.league_id) or {}
    rosters = cli._league_rosters(cfg, sc)
    target = cli._pick_roster(rosters, team, cfg.user_id)
    if target is None:
        _fail("could not find that team. Try `ff power` to list teams.")

    book = cli._book(cfg, include_secondary=False, sc=sc)
    players_meta = sc.players(fresh=True) or {}
    roster_positions = league.get("roster_positions") or []
    league_settings = league.get("settings") or {}
    scoring = league.get("scoring_settings") or {}

    valuations = value_all_rosters(rosters, book, players_meta)
    state = sc.state() or {}
    season_phase = detect_season_phase(state)
    is_mine = bool(cfg.user_id and target.owner_id == cfg.user_id)
    windows = cli._league_windows(
        sc,
        cfg,
        book,
        rosters,
        valuations,
        league=league,
        players_meta=players_meta,
        mode_override=mode_clean,
        target_roster_id=target.roster_id,
        window_mode=cfg.window_mode if is_mine else "auto",
        season_phase=season_phase,
    )
    my_window = next((w for w in windows if w.roster_id == target.roster_id), None)

    fab_claims: Sequence[FabClaim] = ()
    if league_settings.get("waiver_type") == 2 and int(league_settings.get("waiver_budget") or 0) > 0:
        fab_claims = cli._fab_claims(cfg, sc)

    trending_rows = cli._trending_adds(sc, 25)
    trending_ids: Set[str] = {str(t["player_id"]) for t in trending_rows if t.get("player_id")}

    season_str = str(cfg.season)
    week_num = cli._current_week(state)
    proj: Optional[Dict[str, Dict[str, Any]]] = None
    weekly: Optional[WeeklyContext] = None
    extra_gaps: List[str] = []
    if (
        league.get("season_type", "regular") == "regular"
        and str(state.get("season") or cfg.season) == season_str
    ):
        proj, weekly, players_meta, weekly_gaps = _fetch_weekly_bundle(
            sc=sc,
            cfg=cfg,
            target=target,
            league=league,
            players_meta=players_meta,
            season_val=season_str,
            week_val=week_num,
            attempt_weekly=True,
            require_proj_for_weekly=True,
        )
        is_offseason = season_phase.phase.startswith("offseason")
        extra_gaps.extend(
            g
            for g in weekly_gaps
            if not (is_offseason and g.startswith("No projections published"))
        )

    add_pid = _resolve_player_id(add, book, players_meta)
    drop_pid = _resolve_player_id(drop, book, players_meta)
    if drop is None:
        audit = audit_roster(
            target,
            book,
            players_meta,
            roster_positions=roster_positions,
            taxi_slots=int(league_settings.get("taxi_slots") or 0),
            reserve_slots=int(league_settings.get("reserve_slots") or 0),
            taxi_allow_vets=bool(league_settings.get("taxi_allow_vets")),
            taxi_years=league_settings.get("taxi_years"),
            is_superflex=bool(cfg.format.superflex),
            drop_limit=max(16, len(target.player_ids)),
            ir_statuses=ir_eligible_statuses(league_settings),
        )
        net_open = audit.active_open + len(audit.ir_candidates) + len(audit.taxi_candidates)
        if net_open <= 0:
            active_drops = [d for d in audit.drop_candidates if d.is_active]
            if not active_drops:
                active_drops = sorted(audit.starters, key=lambda s: (s.value, s.name))
            if active_drops:
                drop_pid = active_drops[0].player_id

    news_pids = [pid for pid in (add_pid, drop_pid) if pid]
    news_rev = review_players(news_pids, players_meta, "waiver")

    review = review_waiver(
        add_token=add,
        drop_token=drop,
        bid=bid,
        target_roster=target,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        roster_positions=roster_positions,
        league_settings=league_settings,
        my_window=my_window,
        news_review=news_rev,
        fab_claims=fab_claims,
        trending_ids=trending_ids,
        projections=proj,
        scoring=scoring,
        weekly=weekly,
        season=season_str,
        week=week_num,
    )
    if extra_gaps:
        merged_gaps = list(dict.fromkeys([*review.data_gaps, *extra_gaps]))
        review = review.model_copy(update={"data_gaps": merged_gaps})
    _emit_review(review, json_output=json_output)


@review_app.command(name="lineup")
@_guard
def review_lineup_cmd(
    team: Optional[str] = typer.Argument(None, help="Team name; defaults to yours."),
    week: Optional[int] = typer.Option(None, "--week", help="NFL week; defaults to the current/upcoming one."),
    season: Optional[str] = typer.Option(None, "--season", help="Season; defaults to your league's."),
    json_output: bool = typer.Option(
        False, "--json", help="Print only machine-readable DecisionReview JSON to stdout."
    ),
) -> None:
    """Run all 6 deterministic red-team checks on a weekly starting lineup."""
    cli = _cli()
    cfg, sc = cli._load()
    if team is None and not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>`, or pass a team name.")

    league = sc.league(cfg.league_id, fresh=True) or {}
    scoring = league.get("scoring_settings") or {}
    roster_positions = league.get("roster_positions") or []
    rosters = build_rosters(sc.rosters(cfg.league_id, fresh=True), sc.league_users(cfg.league_id))
    target = cli._pick_roster(rosters, team, cfg.user_id)
    if target is None:
        _fail("could not find that team. Try `ff power` to list teams.")

    state = sc.state(fresh=True) or {}
    season_val = season or str(cfg.season)
    week_val = week or cli._current_week(state)
    if week_val < 1:
        week_val = 1

    players_meta = sc.players() or {}
    is_current_week = season_val == str(state.get("season")) and week_val == cli._current_week(state)
    proj_opt, weekly, players_meta, extra_gaps = _fetch_weekly_bundle(
        sc=sc,
        cfg=cfg,
        target=target,
        league=league,
        players_meta=players_meta,
        season_val=season_val,
        week_val=week_val,
        attempt_weekly=is_current_week,
    )
    proj: Dict[str, Dict[str, Any]] = proj_opt or {}

    unsupported_slots = [
        s for s in roster_positions if s not in SLOT_ELIGIBILITY and s not in BENCH_SLOTS
    ]
    lu: Optional[Lineup] = None
    if proj:
        try:
            lu = optimal_lineup(
                target,
                proj,
                scoring,
                roster_positions,
                players_meta,
                season=season_val,
                week=week_val,
                weekly=weekly,
            )
        except ValueError as exc:
            msg = str(exc)
            expected_blocked = (
                weekly is not None
                and bool(weekly.blocked_reason)
                and msg == weekly.blocked_reason
            )
            expected_unsupported = (
                weekly is not None
                and bool(unsupported_slots)
                and msg == "Unsupported lineup slots: " + ", ".join(unsupported_slots)
            )
            if expected_blocked or expected_unsupported:
                lu = None
            else:
                raise

    current_info = projected_points(target, proj, scoring, players_meta)
    if lu is not None:
        for slot in lu.slots + lu.bench:
            if slot.player_id in current_info:
                current_info[slot.player_id]["points"] = slot.points

    weekly_waivers_result: Optional[WeeklyWaivers] = None
    if weekly is not None and lu is not None and proj:
        try:
            weekly_waivers_result = weekly_waivers(
                target,
                rosters,
                proj,
                scoring,
                roster_positions,
                players_meta,
                weekly,
                season_val,
                week_val,
                limit=10,
            )
        except ValueError as exc:
            extra_gaps.append(f"Weekly waiver upgrade scan unavailable: {exc}")
            weekly_waivers_result = None

    my_window: Optional[TeamWindow] = None
    try:
        book = cli._book(cfg, include_secondary=False, sc=sc)
        valuations = value_all_rosters(rosters, book, players_meta)
        is_mine = bool(cfg.user_id and target.owner_id == cfg.user_id)
        windows = cli._league_windows(
            sc,
            cfg,
            book,
            rosters,
            valuations,
            league=league,
            players_meta=players_meta,
            target_roster_id=target.roster_id,
            window_mode=cfg.window_mode if is_mine else "auto",
            season_phase=detect_season_phase(state),
        )
        my_window = next((w for w in windows if w.roster_id == target.roster_id), None)
    except requests.exceptions.RequestException as exc:
        my_window = None
        extra_gaps.append(f"Team competitive window unavailable: {exc}")

    active_pids = [
        pid
        for pid in target.player_ids
        if pid not in set(target.reserve) and pid not in set(target.taxi)
    ]
    news_rev = review_players(active_pids, players_meta, "start")

    review = review_lineup(
        target_roster=target,
        optimal=lu,
        current_info=current_info,
        roster_positions=roster_positions,
        players_meta=players_meta,
        news_review=news_rev,
        weekly=weekly,
        weekly_waivers_result=weekly_waivers_result,
        my_window=my_window,
        unsupported_slots=unsupported_slots,
        subject=f"{target.team_name} Wk {week_val}",
    )
    if extra_gaps:
        merged_gaps = list(dict.fromkeys([*review.data_gaps, *extra_gaps]))
        review = review.model_copy(update={"data_gaps": merged_gaps})

    _emit_review(review, json_output=json_output)
