from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from ff.analysis import cleanup, fit, lineup, movers, picks, plan, redteam, roster, trade, waivers, window
from ff.analysis.draft import available
from ff.analysis.compare import compare_players, resolve_player
from ff.analysis.picks import (
    clean_team_text,
    match_roster_by_query,
    parse_pick_query,
    resolve_pick_query,
)
from ff.analysis.prospects import (
    build_class_strategy,
    build_prospect_board,
    compute_stock_moves,
    prospect_format_key,
    simulate_rookie_mock,
)
from ff.analysis.standings import power_rank_draft_orders, simulate_draft_orders
from ff.analysis.weekly_waivers import weekly_waivers
from ff.contracts import (
    FabClaim,
    Format,
    Lineup,
    NewsReview,
    PickOutlook,
    Prospect,
    ProspectTarget,
    Roster,
    StandingProjection,
    TeamWindow,
    TradeEvaluation,
)
from ff.contracts.models import WeeklyContext, WeeklyWaivers
from ff.news import review_players
from ff.prospects import ProspectClient, ProspectStore
from ff.services.llm.tools import ALLOWED_TOOLS
from ff.values import ValueBook


def _find_roster(rosters: List[Any], team_query: Optional[str], ctx: Dict[str, Any]) -> Any:
    if not rosters:
        return None
    if team_query:
        q = str(team_query).lower()
        for r in rosters:
            if q == str(getattr(r, "roster_id", "")).lower():
                return r
        for r in rosters:
            team_name = (getattr(r, "team_name", "") or "").lower()
            owner_id = (getattr(r, "owner_id", "") or "").lower()
            if q == team_name or q == owner_id:
                return r
        for r in rosters:
            team_name = (getattr(r, "team_name", "") or "").lower()
            if q in team_name:
                return r
        return None
    cfg = ctx.get("config")
    if cfg:
        user_id = (getattr(cfg, "user_id", "") or "").lower()
        user_name = (getattr(cfg, "user_name", "") or getattr(cfg, "username", "") or "").lower()
        if user_id:
            for r in rosters:
                owner_id = (getattr(r, "owner_id", "") or "").lower()
                if user_id == owner_id:
                    return r
        if user_name:
            for r in rosters:
                team_name = (getattr(r, "team_name", "") or "").lower()
                if user_name == team_name:
                    return r
            for r in rosters:
                team_name = (getattr(r, "team_name", "") or "").lower()
                if user_name in team_name:
                    return r
    return None


def _find_roster_valuation(all_vals: List[Any], team_query: Optional[str], ctx: Dict[str, Any]) -> Any:
    if not all_vals:
        return None
    if team_query:
        q = str(team_query).lower()
        for v in all_vals:
            team_name = (getattr(v, "team_name", "") or "").lower()
            roster_id = str(getattr(v, "roster_id", "")).lower()
            if q == team_name or q == roster_id:
                return v
        for v in all_vals:
            team_name = (getattr(v, "team_name", "") or "").lower()
            if q in team_name:
                return v
        return None
    cfg = ctx.get("config")
    if cfg:
        mine = _find_roster(ctx.get("rosters") or [], None, ctx)
        if mine is not None:
            rid = getattr(mine, "roster_id", None)
            for v in all_vals:
                if getattr(v, "roster_id", None) == rid:
                    return v
        user_name = (getattr(cfg, "user_name", "") or getattr(cfg, "username", "") or "").lower()
        if user_name:
            for v in all_vals:
                team_name = (getattr(v, "team_name", "") or "").lower()
                if user_name == team_name:
                    return v
            for v in all_vals:
                team_name = (getattr(v, "team_name", "") or "").lower()
                if user_name in team_name:
                    return v
    return None


def _require_roster(rosters: List[Any], team_query: Optional[str], ctx: Dict[str, Any]) -> Any:
    r = _find_roster(rosters, team_query, ctx)
    if r is None:
        raise ValueError("could not find that team")
    return r


def _optional_pick_ledger(
    ctx: Dict[str, Any],
    rosters: List[Any],
    valuations: List[Any],
    value_book: Any,
    is_dynasty: bool,
) -> Optional[List[Any]]:
    if not is_dynasty or not rosters or not value_book:
        return None
    if "pick_ledger" in ctx and ctx["pick_ledger"] is not None:
        return list(ctx["pick_ledger"])
    # Avoid invoking _LazyContext._get_pick_window when a mock SleeperClient lacks drafts/traded_picks.
    sc = getattr(ctx, "_sc", None)
    if sc is not None and not (hasattr(sc, "traded_picks") and hasattr(sc, "drafts")):
        return None
    traded_picks = ctx.get("traded_picks")
    if traded_picks is None:
        return None
    seasons = ctx.get("seasons")
    rounds = ctx.get("rounds")
    if not seasons or not rounds:
        return None
    power_ranks = {v.roster_id: v.power_rank for v in valuations}
    return picks.pick_ledger(
        rosters,
        traded_picks,
        value_book,
        power_ranks,
        seasons=seasons,
        rounds=rounds,
    )


def _compute_league_windows(
    ctx: Dict[str, Any],
    *,
    rosters: List[Any],
    value_book: Any,
    players_meta: Any,
    season_phase: Any,
    target_roster_id: Optional[int],
    window_mode: str,
    mode_override: Optional[str] = None,
) -> List[Any]:
    cfg = ctx.get("config")
    fmt = getattr(cfg, "format", None) if cfg else None
    is_dynasty = bool(fmt.is_dynasty) if fmt is not None else True
    valuations = roster.value_all_rosters(rosters, value_book, players_meta) if (rosters and value_book) else []
    ledger = _optional_pick_ledger(ctx, rosters, valuations, value_book, is_dynasty)
    return window.analyze_league_windows(
        rosters,
        valuations,
        value_book,
        ctx.get("roster_positions", []),
        season_phase=season_phase,
        pick_ledger=ledger,
        players_meta=players_meta,
        is_dynasty=is_dynasty,
        window_mode=window_mode,
        mode_override=mode_override,
        target_roster_id=target_roster_id,
    )


def _parse_mode_override(mode_raw: Any) -> Optional[str]:
    if mode_raw is None:
        return None
    mode_clean = str(mode_raw).strip().lower()
    if mode_clean not in ("auto", "contend", "rebuild"):
        raise ValueError("mode must be auto, contend, or rebuild")
    return mode_clean


def _compact_news_review(review: NewsReview, *, max_items: int = 2) -> Dict[str, Any]:
    return {
        "decision": review.decision,
        "degraded_feeds": list(review.degraded_feeds),
        "warnings": list(review.warnings),
        "briefs": [
            {
                "player_id": b.player_id,
                "player_name": b.player_name,
                "flags": [f.model_dump() for f in b.flags],
                "items": [
                    {
                        "provider": i.provider,
                        "source": i.source,
                        "published_date": i.published_date,
                        "title": i.title,
                        "url": i.url,
                    }
                    for i in b.items[:max_items]
                ],
            }
            for b in review.briefs
        ],
    }


_VALID_CLASS_SOURCES = ("auto", "espn", "market", "import")
_VALID_CLASS_POSITIONS = ("QB", "RB", "WR", "TE")


def _validate_class_source(raw: Any) -> str:
    clean = str(raw or "auto").strip().lower()
    if clean not in _VALID_CLASS_SOURCES:
        raise ValueError("source must be auto, espn, market, or import")
    return clean


def _validate_class_position(raw: Any) -> Optional[str]:
    if raw is None or not str(raw).strip():
        return None
    clean = str(raw).strip().upper()
    if clean not in _VALID_CLASS_POSITIONS:
        raise ValueError("position must be QB, RB, WR, or TE")
    return clean


def _draft_class_year_and_rounds(ctx: Dict[str, Any], year: Any) -> Tuple[int, int]:
    cfg = ctx.get("config")
    sc = getattr(ctx, "_sc", None)
    can_pick_window = sc is None or hasattr(sc, "drafts")
    if year is not None:
        draft_year = int(year)
    elif "seasons" in ctx and ctx["seasons"]:
        draft_year = int(ctx["seasons"][0])
    elif can_pick_window and hasattr(ctx, "_sc"):
        seasons = ctx.get("seasons") or []
        draft_year = int(seasons[0]) if seasons else (int(cfg.season) + 1 if cfg and cfg.season else date.today().year + 1)
    elif cfg and getattr(cfg, "season", None):
        draft_year = int(cfg.season) + 1
    else:
        draft_year = date.today().year + 1

    if "rounds" in ctx and ctx["rounds"]:
        rounds_n = int(ctx["rounds"])
    elif can_pick_window and hasattr(ctx, "_sc"):
        rounds_n = int(ctx.get("rounds") or 4)
    else:
        rounds_n = 4
    return draft_year, max(1, rounds_n)


def _load_class_board(
    ctx: Dict[str, Any],
    *,
    draft_year: int,
    fmt: Format,
    num_teams: int,
    rounds_n: int,
    source: str,
) -> Tuple[ProspectStore, List[Prospect], List[str]]:
    store = ProspectStore(draft_year)
    extra_warnings: List[str] = []
    book: Optional[ValueBook] = None
    if source in ("auto", "market") or "value_book" in ctx:
        try:
            book = ctx.get("value_book")
        except requests.exceptions.RequestException:
            book = None
            extra_warnings.append(
                "Market values unavailable right now; using non-market prospect boards."
            )
    players_meta: Optional[Dict[str, Any]] = None
    if source in ("auto", "market") or "players_meta" in ctx:
        try:
            players_meta = ctx.get("players_meta")
        except requests.exceptions.RequestException:
            players_meta = None
    bundle = ProspectClient(store=store).fetch_raw(
        draft_year,
        source=source,
        retries=False,
        book=book,
        players_meta=players_meta,
    )
    board = build_prospect_board(
        fmt=fmt,
        num_teams=num_teams,
        rounds=rounds_n,
        source=source,
        espn_raw=bundle.espn_raw,
        market_raw=bundle.market_raw,
        import_raw=bundle.import_raw,
        import_label=bundle.import_label,
    )
    return store, board, extra_warnings + list(bundle.warnings)


def _compact_pick_outlook(po: PickOutlook, *, max_prospects: int = 12) -> Dict[str, Any]:
    top_rows = list(po.prospects[:max_prospects])
    seen = {ppo.prospect_key for ppo in top_rows}
    for ppo in po.prospects[max_prospects:]:
        if ppo.priority is not None and ppo.avail_pct > 0.0 and ppo.prospect_key not in seen:
            top_rows.append(ppo)
            seen.add(ppo.prospect_key)
    data = po.model_dump()
    data["prospects"] = [ppo.model_dump() for ppo in top_rows]
    return data


def _run_class_mock_for_ctx(
    ctx: Dict[str, Any],
    *,
    rosters: List[Any],
    board: Sequence[Prospect],
    targets: Sequence[ProspectTarget],
    draft_year: int,
    rounds_n: int,
    sims: int,
) -> Tuple[Any, List[Any], Dict[int, Any]]:
    cfg = ctx.get("config")
    fmt: Format = getattr(cfg, "format", None) or Format(num_teams=max(1, len(rosters)))
    try:
        book = ctx.get("value_book") or ValueBook([])
    except requests.exceptions.RequestException:
        book = ValueBook([])
    try:
        players_meta = ctx.get("players_meta") or {}
    except requests.exceptions.RequestException:
        players_meta = {}
    valuations = roster.value_all_rosters(rosters, book, players_meta) if rosters else []

    sc = getattr(ctx, "_sc", None)
    traded_picks: List[Dict[str, Any]] = []
    if "traded_picks" in ctx and ctx["traded_picks"] is not None:
        traded_picks = list(ctx["traded_picks"])
    elif sc is None or hasattr(sc, "traded_picks"):
        traded_picks = list(ctx.get("traded_picks") or [])

    windows_map: Dict[int, Any] = {}
    if rosters:
        mine = _find_roster(rosters, None, ctx) if cfg else None
        wm = getattr(cfg, "window_mode", "auto") if cfg else "auto"
        cfg_mode = wm if isinstance(wm, str) else "auto"
        raw_state = (
            ctx.get("state")
            if ("state" in ctx or sc is None or hasattr(sc, "state"))
            else None
        )
        season_phase = window.detect_season_phase(raw_state)
        windows = _compute_league_windows(
            ctx,
            rosters=rosters,
            value_book=book,
            players_meta=players_meta,
            season_phase=season_phase,
            target_roster_id=mine.roster_id if mine is not None else None,
            window_mode=cfg_mode,
        )
        windows_map = {w.roster_id: w for w in windows}

    draft_orders: List[List[int]] = []
    playoff_teams = int(ctx.get("playoff_teams") or 6) if "playoff_teams" in ctx or hasattr(ctx, "_sc") else 6
    if "draft_orders" in ctx and ctx["draft_orders"]:
        draft_orders = [list(o) for o in ctx["draft_orders"]]
    elif "season_schedule" in ctx or (hasattr(ctx, "_sc") and (sc is None or hasattr(sc, "matchups"))):
        try:
            sched = ctx.get("season_schedule")
        except requests.exceptions.RequestException:
            sched = None
        if isinstance(sched, tuple) and len(sched) == 4:
            scores, remaining, po_teams, median = sched
            playoff_teams = int(po_teams or playoff_teams)
            draft_orders = simulate_draft_orders(
                rosters,
                scores,
                remaining,
                playoff_teams=playoff_teams,
                median_game=median,
                sims=sims,
                seed=0,
            )
    if not draft_orders:
        power_ranks = {v.roster_id: v.power_rank for v in valuations}
        draft_orders = power_rank_draft_orders(power_ranks, sims=sims, seed=0)

    mock_res = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        traded_picks,
        draft_orders,
        ctx.get("roster_positions") or [],
        fmt,
        draft_year=draft_year,
        rounds=rounds_n,
        sims=sims,
        seed=0,
        targets=targets,
        windows=windows_map,
        playoff_teams=playoff_teams,
    )
    return mock_res, valuations, windows_map


def _handle_draft_class_board(kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    source = _validate_class_source(kwargs.get("source"))
    pos_filter = _validate_class_position(kwargs.get("position"))
    limit = int(kwargs.get("limit") or 25)
    if limit < 1:
        raise ValueError("limit must be >= 1")
    targets_only = bool(kwargs.get("targets_only", False))
    cfg = ctx.get("config")
    fmt: Format = getattr(cfg, "format", None) or Format()
    rosters = ctx.get("rosters") or []
    num_teams = len(rosters) or fmt.num_teams
    draft_year, rounds_n = _draft_class_year_and_rounds(ctx, kwargs.get("year"))
    store, board, warnings = _load_class_board(
        ctx,
        draft_year=draft_year,
        fmt=fmt,
        num_teams=num_teams,
        rounds_n=rounds_n,
        source=source,
    )
    class_targets: List[ProspectTarget] = store.load_targets()
    targets_by_key = {t.prospect_key: t for t in class_targets}
    moves_by_key: Dict[str, Any] = {}
    if board:
        moves = compute_stock_moves(
            board,
            store.load_snapshots(),
            board[0].source,
            format_key=prospect_format_key(fmt),
        )
        moves_by_key = {m.prospect_key: m for m in moves}
    display = sorted(
        board,
        key=lambda p: (
            targets_by_key[p.prospect_key].my_rank
            if (p.prospect_key in targets_by_key and targets_by_key[p.prospect_key].my_rank is not None)
            else p.class_rank,
            0
            if (p.prospect_key in targets_by_key and targets_by_key[p.prospect_key].my_rank is not None)
            else 1,
            p.class_rank,
        ),
    )
    if pos_filter is not None:
        display = [p for p in display if p.position == pos_filter]
    if targets_only:
        display = [p for p in display if p.prospect_key in targets_by_key]
    display = display[:limit]
    return {
        "draft_year": draft_year,
        "source": board[0].source if board else source,
        "source_label": board[0].source_label if board else "",
        "total_count": len(board),
        "warnings": warnings,
        "prospects": [
            {
                "class_rank": p.class_rank,
                "my_rank": targets_by_key[p.prospect_key].my_rank if p.prospect_key in targets_by_key else None,
                "name": p.name,
                "position": p.position,
                "college": p.college,
                "nfl_overall_rank": p.nfl_overall_rank,
                "nfl_draft_round": p.nfl_draft_round,
                "nfl_draft_pick": p.nfl_draft_pick,
                "nfl_team": p.nfl_team,
                "tier": p.tier,
                "expected_pick_low": p.expected_pick_low,
                "expected_pick_high": p.expected_pick_high,
                "tag": targets_by_key[p.prospect_key].priority if p.prospect_key in targets_by_key else None,
                "note": (targets_by_key[p.prospect_key].note or None) if p.prospect_key in targets_by_key else None,
                "rank_delta": moves_by_key[p.prospect_key].rank_delta if p.prospect_key in moves_by_key else None,
                "is_new": moves_by_key[p.prospect_key].is_new if p.prospect_key in moves_by_key else False,
            }
            for p in display
        ],
    }


def _handle_draft_class_pick(kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    query = str(kwargs.get("query") or "").strip()
    if not query:
        raise ValueError("query is required")
    source = _validate_class_source(kwargs.get("source"))
    sims = int(kwargs.get("sims") or 500)
    if sims < 1:
        raise ValueError("sims must be >= 1")
    rosters = ctx.get("rosters") or []
    if not rosters:
        raise ValueError("league rosters are required")
    cfg = ctx.get("config")
    fmt = getattr(cfg, "format", None) or Format(num_teams=len(rosters))
    parsed_year, _, parsed_round, _, _, _ = parse_pick_query(query, rosters)
    raw_year = kwargs.get("year")
    effective_year = raw_year if raw_year is not None else parsed_year
    draft_year, default_rounds = _draft_class_year_and_rounds(ctx, effective_year)

    try:
        book = ctx.get("value_book") or ValueBook([])
    except requests.exceptions.RequestException:
        book = ValueBook([])
    try:
        players_meta = ctx.get("players_meta") or {}
    except requests.exceptions.RequestException:
        players_meta = {}
    valuations = roster.value_all_rosters(rosters, book, players_meta)
    sc = getattr(ctx, "_sc", None)
    raw_sim: List[Any] = []
    if "season_sim" in ctx or sc is None or hasattr(sc, "matchups"):
        try:
            raw_sim = ctx.get("season_sim") or []
        except requests.exceptions.RequestException:
            raw_sim = []
    sim = sorted(raw_sim, key=lambda p: p.draft_slot, reverse=True)
    ranks: Dict[int, Optional[int]] = (
        {p.roster_id: i for i, p in enumerate(sim, 1)}
        if sim
        else {v.roster_id: v.power_rank for v in valuations}
    )
    traded_picks = (
        list(ctx["traded_picks"])
        if ("traded_picks" in ctx and ctx["traded_picks"] is not None)
        else (list(ctx.get("traded_picks") or []) if (sc is None or hasattr(sc, "traded_picks")) else [])
    )
    ledger = picks.pick_ledger(
        rosters,
        traded_picks,
        book,
        ranks,
        seasons=[str(draft_year)],
        rounds=max(default_rounds, parsed_round or 1),
    )
    max_ledger_round = max(
        (pk.round for tp in ledger for pk in tp.picks if pk.season == str(draft_year)),
        default=1,
    )
    rounds_n = max(default_rounds, parsed_round or 1, max_ledger_round)
    store, board, warnings = _load_class_board(
        ctx,
        draft_year=draft_year,
        fmt=fmt,
        num_teams=len(rosters),
        rounds_n=rounds_n,
        source=source,
    )
    if not board:
        return {
            "draft_year": draft_year,
            "query": query,
            "source_label": "",
            "warnings": warnings,
            "picks": [],
        }
    class_targets: List[ProspectTarget] = store.load_targets()
    mock_res, _, _ = _run_class_mock_for_ctx(
        ctx,
        rosters=rosters,
        board=board,
        targets=class_targets,
        draft_year=draft_year,
        rounds_n=rounds_n,
        sims=sims,
    )
    matches = resolve_pick_query(
        query,
        ledger,
        rosters,
        draft_year=draft_year,
        outlooks=mock_res.pick_outlooks,
    )
    outlook_by_key = {(po.round, po.original_roster_id): po for po in mock_res.pick_outlooks}
    matched_outlooks = [
        _compact_pick_outlook(outlook_by_key[key])
        for key in matches
        if key in outlook_by_key
    ]
    return {
        "draft_year": draft_year,
        "query": query,
        "source_label": mock_res.source_label,
        "warnings": warnings,
        "picks": matched_outlooks,
    }


def _handle_draft_class_strategy(kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    source = _validate_class_source(kwargs.get("source"))
    sims = int(kwargs.get("sims") or 500)
    if sims < 1:
        raise ValueError("sims must be >= 1")
    rosters = ctx.get("rosters") or []
    target_r = _require_roster(rosters, kwargs.get("team"), ctx)
    cfg = ctx.get("config")
    fmt = getattr(cfg, "format", None) or Format(num_teams=len(rosters))
    draft_year, rounds_n = _draft_class_year_and_rounds(ctx, kwargs.get("year"))
    store, board, warnings = _load_class_board(
        ctx,
        draft_year=draft_year,
        fmt=fmt,
        num_teams=len(rosters),
        rounds_n=rounds_n,
        source=source,
    )
    if not board:
        return {
            "draft_year": draft_year,
            "team": target_r.team_name,
            "source_label": "",
            "window_label": "BALANCED",
            "positional_holes": [],
            "owned_picks": [],
            "target_reachability": [],
            "tier_cliffs": [],
            "warnings": warnings,
        }
    class_targets: List[ProspectTarget] = store.load_targets()
    mock_res, valuations, windows_map = _run_class_mock_for_ctx(
        ctx,
        rosters=rosters,
        board=board,
        targets=class_targets,
        draft_year=draft_year,
        rounds_n=rounds_n,
        sims=sims,
    )
    my_val = next(v for v in valuations if v.roster_id == target_r.roster_id)
    my_standings = fit.positional_standing(my_val, valuations, ctx.get("roster_positions") or [])
    tw = windows_map.get(target_r.roster_id)
    win_label = (
        f"{tw.diagnosed} (target: {tw.effective_target})"
        if tw is not None
        else "BALANCED"
    )
    strat = build_class_strategy(
        mock_res,
        target_r.roster_id,
        win_label,
        my_standings,
        class_targets,
        board,
    )
    out = strat.model_dump()
    out["team"] = target_r.team_name
    out["warnings"] = warnings
    out["owned_picks"] = [_compact_pick_outlook(po, max_prospects=8) for po in strat.owned_picks]
    return out


def _split_asset_tokens(raw: Any) -> List[str]:
    """Normalize a string or sequence of asset strings into clean comma-split tokens."""
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: List[str] = []
    for item in items:
        for part in str(item).split(","):
            tok = part.strip()
            if tok:
                out.append(tok)
    return out


def _ctx_league(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Read league metadata from a plain or lazy context."""
    league = ctx.get("league")
    if isinstance(league, dict) and league:
        return league
    getter = getattr(ctx, "_get_league", None)
    if callable(getter):
        try:
            loaded = getter()
            if isinstance(loaded, dict):
                return loaded
        except requests.exceptions.RequestException:
            pass
    return league if isinstance(league, dict) else {}


def _ctx_state(ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Read Sleeper NFL state safely even when a minimal mock SleeperClient lacks `state`."""
    sc = getattr(ctx, "_sc", None)
    if "state" not in ctx and sc is not None and not hasattr(sc, "state"):
        return None
    try:
        raw = ctx.get("state")
    except requests.exceptions.RequestException:
        return None
    return raw if isinstance(raw, dict) else None


def _ctx_week(ctx: Dict[str, Any]) -> int:
    """Read current NFL week safely even when `sc.state()` is missing or unreachable."""
    sc = getattr(ctx, "_sc", None)
    if "week" not in ctx and sc is not None and not hasattr(sc, "state"):
        return 0
    try:
        return int(ctx.get("week") or 0)
    except requests.exceptions.RequestException:
        return 0


def _ctx_season(ctx: Dict[str, Any]) -> str:
    """Read configured season safely."""
    cfg = ctx.get("config")
    try:
        raw = ctx.get("season")
    except requests.exceptions.RequestException:
        raw = None
    return str(raw or (cfg.season if cfg else ""))


def _ctx_standings(ctx: Dict[str, Any]) -> List[StandingProjection]:
    """Read simulated standings from `standings` or `season_sim` safely."""
    sc = getattr(ctx, "_sc", None)
    for key in ("standings", "season_sim"):
        if key in ctx and ctx[key] is not None:
            return list(ctx[key])
    if sc is None or hasattr(sc, "matchups"):
        try:
            rows = ctx.get("standings") or ctx.get("season_sim") or []
            return list(rows)
        except requests.exceptions.RequestException:
            return []
    return []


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


def _strip_secondary_book(book: ValueBook) -> ValueBook:
    """Return an FC-only copy of `book` with all secondary-market prices cleared."""
    stripped_assets = [
        a.model_copy(update={"secondary_value": None, "secondary_approx": False})
        for a in book.assets
    ]
    return ValueBook(
        stripped_assets,
        secondary_top=None,
        fmt=book.format,
        fetched_at=book.fetched_at,
        secondary_fetched_at=None,
        secondary_html="",
        secondary_map={},
        secondary_source="none",
        secondary_label="None",
        secondary_notes=list(book.secondary_notes),
    )


def _resolve_review_trade_book(
    ctx: Dict[str, Any],
    *,
    market_raw: str,
    fc_only: bool,
) -> Tuple[ValueBook, List[str]]:
    """Reuse `ctx["value_book"]` safely, never substituting a mismatched secondary market."""
    book = ctx.get("value_book")
    if fc_only:
        return (book if book is not None else ValueBook([])), []

    wanted = "ktc" if market_raw in ("ktc", "dealer") else ("dp" if market_raw in ("dp", "both") else "none")
    current_src = getattr(book, "secondary_source", None) if book is not None else None
    if book is not None and (wanted == "none" or current_src in (None, wanted)):
        return book, []

    fetcher = ctx.get("value_book_for_market")
    fetch_err: Optional[str] = None
    if callable(fetcher):
        try:
            fetched = fetcher(wanted)
            if fetched is not None:
                fetched_src = getattr(fetched, "secondary_source", None)
                if fetched_src in (None, wanted):
                    return fetched, []
                fetch_err = f"returned '{fetched_src}' instead of '{wanted}'"
        except requests.exceptions.RequestException as exc:
            fetch_err = str(exc)

    if book is None:
        if fetch_err is not None:
            raise requests.exceptions.RequestException(
                f"Failed to fetch {wanted.upper()} market values: {fetch_err}"
            )
        return ValueBook([]), []

    label = "KTC" if wanted == "ktc" else "DynastyProcess"
    detail = f" ({fetch_err})" if fetch_err else ""
    gap = f"{label} secondary market unavailable{detail}; evaluated without {label} values."
    return _strip_secondary_book(book), [gap]


def _resolve_trade_picks_for_ctx(
    ctx: Dict[str, Any],
    *,
    rosters: List[Roster],
    book: ValueBook,
    players_meta: Dict[str, Any],
    give_tokens: List[str],
    get_tokens: List[str],
    partner_roster: Optional[Roster],
) -> Tuple[List[str], List[str], List[Tuple[str, int, Optional[str]]]]:
    """Resolve team-prefixed or partner bare picks against pick_ledger when available."""
    if not rosters or not book.assets:
        return give_tokens, get_tokens, []
    cfg = ctx.get("config")
    fmt = getattr(cfg, "format", None) if cfg else None
    is_dynasty = bool(fmt.is_dynasty) if fmt is not None else True
    valuations = roster.value_all_rosters(rosters, book, players_meta)
    try:
        ledger = _optional_pick_ledger(ctx, rosters, valuations, book, is_dynasty)
    except requests.exceptions.RequestException:
        ledger = None
    if not ledger:
        return give_tokens, get_tokens, []

    seasons = ctx.get("seasons") or []
    fallback_year = (
        int(seasons[0])
        if seasons
        else (int(cfg.season) + 1 if cfg and getattr(cfg, "season", None) else date.today().year + 1)
    )
    ledger_by_rid = {tp.roster_id: tp for tp in ledger}
    attributions: List[Tuple[str, int, Optional[str]]] = []

    def _resolve_side(side: str, tokens: List[str], *, allow_partner: bool) -> List[str]:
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
            elif is_partner_bare:
                target_roster = partner_roster

            if target_roster is not None and parsed_round is not None:
                target_year = parsed_year if parsed_year is not None else fallback_year
                tp = ledger_by_rid.get(target_roster.roster_id)
                owned = (
                    [
                        pk
                        for pk in tp.picks
                        if pk.season == str(target_year) and pk.round == parsed_round
                        and (parsed_tier is None or pk.tier == parsed_tier)
                    ]
                    if tp is not None
                    else []
                )
                if len(owned) == 1:
                    pk = owned[0]
                    tier_str = f" ({pk.tier.capitalize()})" if pk.tier else ""
                    resolved_tok = f"{pk.season} {redteam._ordinal_round(pk.round)}{tier_str}"
                    out.append(resolved_tok)
                    attributions.append((side, pk.original_roster_id, resolved_tok))
                    continue
            out.append(tok)
        return out

    return (
        _resolve_side("give", give_tokens, allow_partner=False),
        _resolve_side("get", get_tokens, allow_partner=True),
        attributions,
    )


def _find_partner_roster(
    rosters: List[Roster],
    partner: Optional[str],
    ctx: Dict[str, Any],
) -> Optional[Roster]:
    if not partner:
        return None
    found = _find_roster(rosters, partner, ctx)
    if found is None and rosters:
        found = match_roster_by_query(clean_team_text(partner), rosters)
    if rosters and found is None:
        raise ValueError(f"could not find team matching '{partner}'")
    return found


def _handle_review_trade(kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    market_raw = str(kwargs.get("market") or "dp").strip().lower()
    if market_raw not in ("fc", "dp", "dealer", "ktc", "both"):
        raise ValueError("market must be fc, dp, ktc, or both")
    mode_override = _parse_mode_override(kwargs.get("mode"))
    fc_only = bool(kwargs.get("fc_only", False)) or (market_raw == "fc")
    include_secondary = not fc_only

    partner_raw = kwargs.get("partner")
    partner = str(partner_raw).strip() or None if partner_raw is not None else None
    give_tokens = _split_asset_tokens(kwargs.get("give"))
    get_tokens = _split_asset_tokens(kwargs.get("get"))

    cfg = ctx.get("config")
    rosters: List[Roster] = list(ctx.get("rosters") or [])
    players_meta: Dict[str, Any] = ctx.get("players_meta") or {}
    league = _ctx_league(ctx)
    roster_positions = ctx.get("roster_positions") or league.get("roster_positions") or []
    league_settings = league.get("settings") or {}
    book, market_gaps = _resolve_review_trade_book(ctx, market_raw=market_raw, fc_only=fc_only)

    my_roster = _find_roster(rosters, None, ctx) if rosters else None
    partner_roster = _find_partner_roster(rosters, partner, ctx)
    give_tokens, get_tokens, pick_attributions = _resolve_trade_picks_for_ctx(
        ctx,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        give_tokens=give_tokens,
        get_tokens=get_tokens,
        partner_roster=partner_roster,
    )

    evaluation, _ = trade.analyze_trade(
        get_tokens,
        give_tokens,
        book,
        labels=("You get", "You give"),
        include_secondary=include_secondary,
        players_meta=players_meta,
    )
    problems = tuple(ctx.get("calculator_problems") or ())
    verdict = trade.offer_verdict(evaluation, calculator_problems=problems, fc_only=fc_only)

    season_phase = window.detect_season_phase(_ctx_state(ctx))
    my_window: Optional[TeamWindow] = None
    partner_window: Optional[TeamWindow] = None
    if rosters and (my_roster is not None or partner_roster is not None):
        wm = getattr(cfg, "window_mode", "auto") if cfg else "auto"
        cfg_mode = wm if isinstance(wm, str) else "auto"
        windows = _compute_league_windows(
            ctx,
            rosters=rosters,
            value_book=book,
            players_meta=players_meta,
            season_phase=season_phase,
            target_roster_id=my_roster.roster_id if my_roster is not None else None,
            window_mode=cfg_mode if my_roster is not None else "auto",
            mode_override=mode_override,
        )
        if my_roster is not None:
            my_window = next((w for w in windows if w.roster_id == my_roster.roster_id), None)
        if partner_roster is not None:
            partner_window = next(
                (w for w in windows if w.roster_id == partner_roster.roster_id), None
            )

    standings = _ctx_standings(ctx) if rosters else []
    trade_pids = [
        a.id for a in (evaluation.side_a.assets + evaluation.side_b.assets) if not a.is_pick
    ]
    news_rev: Optional[NewsReview] = (
        review_players(trade_pids, players_meta, "trade") if trade_pids else None
    )

    review = redteam.review_trade(
        evaluation=evaluation,
        verdict=verdict,
        book=book,
        my_roster=my_roster,
        my_window=my_window,
        season_phase=season_phase,
        roster_positions=roster_positions,
        players_meta=players_meta,
        news_review=news_rev,
        partner_window=partner_window,
        league_settings=league_settings,
        standings=standings,
        pick_attributions=pick_attributions or None,
        fc_only=fc_only,
    )
    if market_gaps:
        merged_gaps = list(dict.fromkeys([*review.data_gaps, *market_gaps]))
        review = review.model_copy(update={"data_gaps": merged_gaps})
    return review.model_dump(mode="json")


def _target_window_for_roster(
    ctx: Dict[str, Any],
    *,
    target: Roster,
    rosters: List[Roster],
    book: ValueBook,
    players_meta: Dict[str, Any],
    season_phase: Any,
    mode_override: Optional[str] = None,
) -> Optional[TeamWindow]:
    cfg = ctx.get("config")
    my_roster = _find_roster(rosters, None, ctx) if cfg else None
    is_mine = bool(my_roster is not None and target.roster_id == my_roster.roster_id)
    wm = getattr(cfg, "window_mode", "auto") if cfg else "auto"
    cfg_mode = wm if (is_mine and isinstance(wm, str)) else "auto"
    windows = _compute_league_windows(
        ctx,
        rosters=rosters,
        value_book=book,
        players_meta=players_meta,
        season_phase=season_phase,
        target_roster_id=target.roster_id,
        window_mode=cfg_mode,
        mode_override=mode_override,
    )
    return next((w for w in windows if w.roster_id == target.roster_id), None)


def _handle_review_waiver(kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    add_token = str(kwargs.get("add") or "").strip()
    if not add_token:
        raise ValueError("add is required")
    drop_raw = kwargs.get("drop")
    drop_token: Optional[str] = str(drop_raw).strip() or None if drop_raw is not None else None
    bid_raw = kwargs.get("bid")
    bid: Optional[int] = int(bid_raw) if bid_raw is not None else None
    team = kwargs.get("team")
    mode_override = _parse_mode_override(kwargs.get("mode"))

    cfg = ctx.get("config")
    sc = getattr(ctx, "_sc", None)
    rosters: List[Roster] = list(ctx.get("rosters") or [])
    target = _require_roster(rosters, team, ctx)
    book = ctx.get("value_book") or ValueBook([])
    players_meta: Dict[str, Any] = ctx.get("players_meta") or {}
    league = _ctx_league(ctx)
    roster_positions = ctx.get("roster_positions") or league.get("roster_positions") or []
    league_settings = league.get("settings") or {}
    scoring = ctx.get("scoring") or league.get("scoring_settings") or {}

    state = _ctx_state(ctx)
    season_phase = window.detect_season_phase(state)
    my_window = _target_window_for_roster(
        ctx,
        target=target,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        season_phase=season_phase,
        mode_override=mode_override,
    )

    fab_claims: Sequence[FabClaim] = ()
    if league_settings.get("waiver_type") == 2 and int(league_settings.get("waiver_budget") or 0) > 0:
        if "fab_claims" in ctx and ctx["fab_claims"] is not None:
            fab_claims = ctx["fab_claims"]
        elif sc is None or (hasattr(sc, "transactions") and hasattr(sc, "state")):
            try:
                fab_claims = ctx.get("fab_claims") or ()
            except requests.exceptions.RequestException:
                fab_claims = ()

    trending_rows: List[Any] = []
    if "trending" in ctx and ctx["trending"] is not None:
        trending_rows = list(ctx["trending"])
    elif sc is None or hasattr(sc, "trending"):
        try:
            trending_rows = list(ctx.get("trending") or [])
        except requests.exceptions.RequestException:
            trending_rows = []
    trending_ids = {
        str(t["player_id"])
        for t in trending_rows
        if isinstance(t, dict) and t.get("player_id")
    }

    season_str = _ctx_season(ctx)
    week_num = _ctx_week(ctx)
    extra_gaps: List[str] = []
    weekly_matches_target = (
        "weekly" in ctx
        and ctx["weekly"] is not None
        and ctx.get("weekly_team") in (None, str(target.roster_id))
    )
    proj: Optional[Dict[str, Dict[str, Any]]] = (
        ctx.get("projections") if weekly_matches_target and "projections" in ctx else None
    )
    weekly: Optional[WeeklyContext] = ctx.get("weekly") if weekly_matches_target else None
    prepare = ctx.get("prepare_weekly")
    needs_candidates = weekly is not None and not ctx.get("weekly_has_candidates")
    if (
        (weekly is None or needs_candidates)
        and prepare is not None
        and league.get("season_type", "regular") == "regular"
    ):
        prior_weekly, prior_proj = weekly, proj
        ctx["weekly_candidates"] = True
        try:
            target = prepare(team)
            weekly = ctx.get("weekly")
            proj = ctx.get("projections") or None
            players_meta = ctx.get("players_meta") or players_meta
            rosters = list(ctx.get("rosters") or rosters)
            season_str = str(ctx.get("season") or season_str)
            week_num = int(ctx.get("week") or week_num)
        except (ValueError, requests.exceptions.RequestException) as exc:
            weekly = prior_weekly
            proj = prior_proj
            msg = str(exc)
            if not (
                season_phase.phase.startswith("offseason")
                and msg.startswith("No projections available")
            ):
                extra_gaps.append(f"Weekly schedule/availability feed unavailable: {msg}")

    add_pid = _resolve_player_id(add_token, book, players_meta)
    drop_pid = _resolve_player_id(drop_token, book, players_meta)
    if drop_token is None:
        audit = cleanup.audit_roster(
            target,
            book,
            players_meta,
            roster_positions=roster_positions,
            taxi_slots=int(league_settings.get("taxi_slots") or 0),
            reserve_slots=int(league_settings.get("reserve_slots") or 0),
            taxi_allow_vets=bool(league_settings.get("taxi_allow_vets")),
            taxi_years=league_settings.get("taxi_years"),
            is_superflex=bool(cfg.format.superflex) if cfg else True,
            drop_limit=max(16, len(target.player_ids)),
            ir_statuses=cleanup.ir_eligible_statuses(league_settings),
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

    review = redteam.review_waiver(
        add_token=add_token,
        drop_token=drop_token,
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
    return review.model_dump(mode="json")


def _handle_review_lineup(kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    team = kwargs.get("team")
    req_week = kwargs.get("week")
    req_season = kwargs.get("season")

    sc = getattr(ctx, "_sc", None)
    rosters: List[Roster] = list(ctx.get("rosters") or [])
    players_meta: Dict[str, Any] = ctx.get("players_meta") or {}
    league = _ctx_league(ctx)
    scoring = ctx.get("scoring") or league.get("scoring_settings") or {}
    roster_positions = ctx.get("roster_positions") or league.get("roster_positions") or []

    default_season = _ctx_season(ctx)
    season_val = str(req_season) if req_season is not None else default_season
    ctx_week = _ctx_week(ctx)
    week_val = max(1, int(req_week if req_week is not None else (ctx_week or 1)))
    same_week = (req_week is None or week_val == ctx_week) and (
        req_season is None or season_val == default_season
    )

    extra_gaps: List[str] = []
    weekly: Optional[WeeklyContext] = None
    proj: Dict[str, Dict[str, Any]] = {}
    prepare = ctx.get("prepare_weekly")
    target = _require_roster(rosters, team, ctx)

    if same_week:
        weekly_matches_target = (
            "weekly" in ctx
            and ctx["weekly"] is not None
            and ctx.get("weekly_team") in (None, str(target.roster_id))
        )
        if weekly_matches_target:
            weekly = ctx["weekly"]
            proj = ctx.get("projections") or {}
        elif prepare is not None:
            try:
                target = prepare(team)
                weekly = ctx.get("weekly")
                proj = ctx.get("projections") or {}
                rosters = list(ctx.get("rosters") or rosters)
                players_meta = ctx.get("players_meta") or players_meta
            except (ValueError, requests.exceptions.RequestException) as exc:
                weekly = None
                proj = ctx.get("projections") or {}
                extra_gaps.append(f"Weekly schedule/availability feed unavailable: {exc}")
        else:
            proj = ctx.get("projections") or {}
    else:
        proj_fn = ctx.get("projections_for_week")
        if callable(proj_fn):
            try:
                proj = proj_fn(season_val, week_val) or {}
            except (ValueError, requests.exceptions.RequestException) as exc:
                extra_gaps.append(
                    f"Weekly projections unavailable for {season_val} week {week_val}: {exc}"
                )
        extra_gaps.append(
            f"Projection-only review for {season_val} week {week_val}; live game locks unverified."
        )

    if not proj:
        extra_gaps.append(f"No projections available for {season_val} week {week_val}.")

    unsupported_slots = [
        s
        for s in roster_positions
        if s not in lineup.SLOT_ELIGIBILITY and s not in lineup.BENCH_SLOTS
    ]
    lu: Optional[Lineup] = None
    if proj:
        try:
            lu = lineup.optimal_lineup(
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
                weekly is not None and bool(weekly.blocked_reason) and msg == weekly.blocked_reason
            )
            expected_unsupported = (
                weekly is not None
                and bool(unsupported_slots)
                and msg == "Unsupported lineup slots: " + ", ".join(unsupported_slots)
            )
            if not (expected_blocked or expected_unsupported):
                raise

    current_info = lineup.projected_points(target, proj, scoring, players_meta)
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

    my_window: Optional[TeamWindow] = None
    if rosters and ("value_book" in ctx or sc is None or hasattr(ctx, "_sc")):
        try:
            book = ctx.get("value_book")
            if book is not None:
                my_window = _target_window_for_roster(
                    ctx,
                    target=target,
                    rosters=rosters,
                    book=book,
                    players_meta=players_meta,
                    season_phase=window.detect_season_phase(_ctx_state(ctx)),
                )
        except requests.exceptions.RequestException as exc:
            my_window = None
            extra_gaps.append(f"Team competitive window unavailable: {exc}")

    active_pids = [
        pid
        for pid in target.player_ids
        if pid not in set(target.reserve) and pid not in set(target.taxi)
    ]
    news_rev = review_players(active_pids, players_meta, "start")

    review = redteam.review_lineup(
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
    return review.model_dump(mode="json")


def dispatch_tool(tool_name: str, kwargs: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    if tool_name not in ALLOWED_TOOLS:
        raise ValueError(f"Unknown tool: {tool_name}")

    res: Any = None
    value_book: Any = None

    if tool_name == "setup_league":
        username = kwargs.get("username", "")
        onboard_fn = ctx.get("onboard_user")
        if onboard_fn:
            cfg = onboard_fn(username=username)
        else:
            from ff.services.llm.onboarding import onboard_user
            cfg = onboard_user(username=username)
        return cfg.model_dump() if hasattr(cfg, "model_dump") else cfg

    elif tool_name == "evaluate_trade":
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        give = kwargs.get("give", [])
        get = kwargs.get("get", [])
        if isinstance(give, str):
            give = [t.strip() for t in give.split(",") if t.strip()]
        if isinstance(get, str):
            get = [t.strip() for t in get.split(",") if t.strip()]
        res = trade.evaluate_trade(
            give_inputs=give,
            get_inputs=get,
            book=value_book,
            players_meta=players_meta,
        )
        out = res.model_dump() if hasattr(res, "model_dump") else res
        cfg = ctx.get("config")
        rosters = ctx.get("rosters")
        if cfg and rosters and isinstance(res, TradeEvaluation) and isinstance(out, dict):
            season_phase = window.detect_season_phase(ctx.get("state"))
            my_window = None
            target_r = _find_roster(rosters, None, ctx)
            if target_r is not None and value_book is not None:
                wm = getattr(cfg, "window_mode", "auto")
                cfg_mode = wm if isinstance(wm, str) else "auto"
                windows = _compute_league_windows(
                    ctx,
                    rosters=rosters,
                    value_book=value_book,
                    players_meta=players_meta,
                    season_phase=season_phase,
                    target_roster_id=target_r.roster_id,
                    window_mode=cfg_mode,
                )
                my_window = next((w for w in windows if w.roster_id == target_r.roster_id), None)
            filters = window.evaluate_trade_filters(res, my_window, season_phase)
            out["strategy_filters"] = [f.model_dump() for f in filters]
        if isinstance(res, TradeEvaluation) and isinstance(out, dict):
            pids = [
                a.id
                for a in (res.side_a.assets + res.side_b.assets)
                if not a.is_pick
            ]
            out["news_review"] = _compact_news_review(
                review_players(pids, players_meta or {}, "trade")
            )
        return out

    elif tool_name == "get_weekly_waivers":
        team = kwargs.get("team")
        ctx["weekly_candidates"] = True
        prepare = ctx.get("prepare_weekly")
        r = prepare(team) if prepare and ctx.get("weekly_team") != team else _require_roster(ctx.get("rosters", []), team, ctx)
        if not ctx.get("weekly"):
            raise ValueError("Fresh weekly context is required for weekly waivers")
        trending_ids = {str(t["player_id"]) for t in ctx.get("trending", [])} if kwargs.get("trending_only") else None
        res = weekly_waivers(r, ctx.get("rosters", []), ctx.get("projections", {}), ctx.get("scoring", {}),
                             ctx.get("roster_positions", []), ctx.get("players_meta", {}), ctx["weekly"],
                             ctx.get("season", ""), ctx.get("week", 0), position=kwargs.get("position"),
                             limit=kwargs.get("limit", 20), trending_ids=trending_ids)
        out = res.model_dump()
        out["news_review"] = _compact_news_review(
            review_players([t.player_id for t in res.targets], ctx.get("players_meta") or {}, "waiver")
        )
        return out

    elif tool_name == "get_player_comparison":
        team = kwargs.get("team")
        prepare = ctx.get("prepare_weekly")
        r = prepare(team) if prepare and ctx.get("weekly_team") != team else _require_roster(ctx.get("rosters", []), team, ctx)
        if not ctx.get("weekly"):
            raise ValueError("Fresh weekly context is required for comparisons")
        res = compare_players(kwargs.get("player_ids", []), r, ctx.get("projections", {}), ctx.get("scoring", {}),
                              ctx.get("roster_positions", []), ctx.get("players_meta", {}), ctx["weekly"],
                              ctx.get("season", ""), ctx.get("week", 0))
        out = res.model_dump()
        out["news_review"] = _compact_news_review(
            review_players([o.player_id for o in res.options], ctx.get("players_meta") or {}, "start")
        )
        return out

    elif tool_name == "get_lineup":
        rosters = ctx.get("rosters", [])
        team = kwargs.get("team")
        prepare = ctx.get("prepare_weekly")
        if prepare and ctx.get("weekly_team") != team:
            r = prepare(team)
        else:
            r = _require_roster(rosters, team, ctx)
        if ctx.get("weekly") and kwargs.get("week") not in (None, ctx.get("week")):
            raise ValueError("Fresh weekly advice is for the current week; use ff lineup --week N for a projection-only scenario")
        projections = ctx.get("projections", {})
        scoring = ctx.get("scoring", {})
        roster_positions = ctx.get("roster_positions", [])
        players_meta = ctx.get("players_meta")
        season = ctx.get("season", "")
        week = kwargs.get("week") or ctx.get("week", 0)
        res = lineup.optimal_lineup(r, projections, scoring, roster_positions, players_meta, season=season, week=week, weekly=ctx.get("weekly"))
        out = res.model_dump() if hasattr(res, "model_dump") else res
        if isinstance(out, dict):
            active_pids = [
                pid for pid in (getattr(r, "player_ids", None) or [])
                if pid not in set(getattr(r, "reserve", None) or [])
                and pid not in set(getattr(r, "taxi", None) or [])
            ]
            out["news_review"] = _compact_news_review(
                review_players(active_pids, players_meta or {}, "start")
            )
        return out

    elif tool_name == "get_waivers":
        trending = ctx.get("trending", [])
        value_book = ctx.get("value_book")
        rosters = ctx.get("rosters", [])
        players_meta = ctx.get("players_meta")
        limit = kwargs.get("limit", 25)
        free_agents_only = kwargs.get("free_agents_only", True)
        position = kwargs.get("position")
        targets = waivers.waiver_targets(
            trending=trending,
            book=value_book,
            rosters=rosters,
            players_meta=players_meta,
            limit=limit,
            free_agents_only=free_agents_only,
            is_superflex=bool(ctx["config"].format.superflex) if ctx.get("config") else True,
            position=position,
            roster_positions=ctx.get("roster_positions"),
            trending_only=bool(kwargs.get("trending_only", False)),
        )
        pids = [t.asset.id for t in targets if hasattr(t, "asset") and not t.asset.is_pick]
        return {
            "targets": [t.model_dump() if hasattr(t, "model_dump") else t for t in targets],
            "news_review": _compact_news_review(
                review_players(pids, players_meta or {}, "waiver")
            ),
        }

    elif tool_name == "get_roster":
        rosters = ctx.get("rosters", [])
        team = kwargs.get("team")
        r = _require_roster(rosters, team, ctx)
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        res = roster.value_roster(r, value_book, players_meta)
        return res.model_dump() if hasattr(res, "model_dump") else res

    elif tool_name == "get_power_rankings":
        rosters = ctx.get("rosters", [])
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        valuations = roster.value_all_rosters(rosters, value_book, players_meta)
        return [v.model_dump() if hasattr(v, "model_dump") else v for v in valuations]

    elif tool_name == "get_standings":
        return [p.model_dump() for p in ctx.get("season_sim") or []]

    elif tool_name == "get_trade_plan":
        rosters = ctx.get("rosters", [])
        value_book = ctx.get("value_book")
        target_r = _require_roster(rosters, kwargs.get("team"), ctx)
        valuations = roster.value_all_rosters(rosters, value_book, ctx.get("players_meta"))
        mine = next(v for v in valuations if v.roster_id == target_r.roster_id)
        odds = {p.roster_id: p.playoff_odds for p in ctx.get("season_sim") or []}
        stance = plan.trade_stance(mine.power_rank, len(rosters), odds.get(target_r.roster_id))

        def rows(found: Any) -> List[Dict[str, Any]]:
            return [{"player": a.name, "position": a.position, "age": a.age, "value": a.value,
                     "win_now_value": a.redraft_value, "why": why} for a, why in found]

        sells = plan.sell_candidates(mine.assets, stance)
        buys = plan.buy_candidates(value_book, set(target_r.player_ids), stance)
        pids = [a.id for a, _ in sells if not a.is_pick] + [a.id for a, _ in buys if not a.is_pick]
        return {"team": target_r.team_name, "stance": stance,
                "playoff_odds": odds.get(target_r.roster_id),
                "shop": rows(sells),
                "target": rows(buys),
                "news_review": _compact_news_review(
                    review_players(pids, ctx.get("players_meta") or {}, "trade")
                )}

    elif tool_name == "get_picks":
        rosters = ctx.get("rosters", [])
        traded_picks = ctx.get("traded_picks", [])
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        valuations = roster.value_all_rosters(rosters, value_book, players_meta) if (rosters and value_book) else []
        sim = sorted(ctx.get("season_sim") or [], key=lambda p: p.draft_slot, reverse=True)
        power_ranks: Dict[int, Optional[int]] = (
            {p.roster_id: i for i, p in enumerate(sim, 1)} if sim
            else {v.roster_id: v.power_rank for v in valuations})
        seasons = ctx.get("seasons", ["2026", "2027", "2028"])
        rounds = ctx.get("rounds", 4)
        ledger = picks.pick_ledger(rosters, traded_picks, value_book, power_ranks, seasons=seasons, rounds=rounds)
        team = kwargs.get("team")
        if team and rosters:
            target_r = _find_roster(rosters, team, ctx)
            if target_r:
                ledger = [tp for tp in ledger if tp.roster_id == target_r.roster_id]
        return [tp.model_dump() if hasattr(tp, "model_dump") else tp for tp in ledger]

    elif tool_name == "get_roster_cleanup":
        rosters = ctx.get("rosters", [])
        team = kwargs.get("team")
        r = _require_roster(rosters, team, ctx)
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        roster_positions = ctx.get("roster_positions", [])
        res = cleanup.audit_roster(
            r,
            value_book,
            players_meta,
            roster_positions=roster_positions,
            taxi_slots=ctx.get("taxi_slots", 0),
            reserve_slots=ctx.get("reserve_slots", 0),
            taxi_allow_vets=ctx.get("taxi_allow_vets", False),
            taxi_years=ctx.get("taxi_years", None),
            is_superflex=bool(ctx["config"].format.superflex) if ctx.get("config") else True,
            drop_limit=kwargs.get("limit", 8),
            ir_statuses=ctx.get("ir_statuses", frozenset()),
        )
        out = res.model_dump() if hasattr(res, "model_dump") else res
        if isinstance(out, dict):
            pids = [
                s.player_id
                for s in (
                    getattr(res, "drop_candidates", [])
                    + getattr(res, "ir_candidates", [])
                    + getattr(res, "taxi_candidates", [])
                )
            ]
            out["news_review"] = _compact_news_review(
                review_players(pids, players_meta or {}, "drop")
            )
        return out

    elif tool_name == "get_movers":
        value_book = ctx.get("value_book")
        buy = kwargs.get("buy", False)
        limit = kwargs.get("limit", 20)
        res = movers.top_movers(value_book, buy=buy, limit=limit)
        out = []
        for asset, gap in res:
            asset_dict = asset.model_dump() if hasattr(asset, "model_dump") else asset
            out.append({"asset": asset_dict, "gap_pct": gap})
        return out

    elif tool_name == "get_draft_fit":
        rosters = ctx.get("rosters", [])
        team = kwargs.get("team")
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        roster_positions = ctx.get("roster_positions", [])
        all_vals = roster.value_all_rosters(rosters, value_book, players_meta) if (rosters and value_book) else []
        my_val = _find_roster_valuation(all_vals, team, ctx)
        if all_vals and my_val is None:
            raise ValueError("could not find that team")
        cfg = ctx.get("config")
        wm = getattr(cfg, "window_mode", None) if cfg else None
        mode_override = _parse_mode_override(kwargs.get("mode"))
        target_r = _find_roster(rosters, team, ctx) if rosters else None
        my_roster = _find_roster(rosters, None, ctx) if cfg else None
        is_mine = bool(my_roster is not None and target_r is not None and target_r.roster_id == my_roster.roster_id)
        if value_book is not None and rosters and all_vals and target_r is not None:
            season_phase = window.detect_season_phase(ctx.get("state"))
            windows = _compute_league_windows(
                ctx,
                rosters=rosters,
                value_book=value_book,
                players_meta=players_meta,
                season_phase=season_phase,
                target_roster_id=target_r.roster_id,
                window_mode=wm if (is_mine and isinstance(wm, str)) else "auto",
                mode_override=mode_override,
            )
            tw = next((w for w in windows if w.roster_id == target_r.roster_id), None)
            target_to_status = {"contend": "contend", "rebuild": "rebuild", "middle_trap": "balanced"}
            if mode_override in ("contend", "rebuild"):
                status = mode_override
            elif tw is not None:
                status = target_to_status.get(tw.effective_target, "balanced")
            else:
                status = fit.detect_status(my_val.power_rank if my_val else None, len(all_vals))
        elif mode_override in ("contend", "rebuild"):
            status = mode_override
        elif mode_override is None and is_mine and isinstance(wm, str) and wm in ("contend", "rebuild"):
            status = wm
        else:
            status = fit.detect_status(my_val.power_rank if my_val else None, len(all_vals))
        position = kwargs.get("position")
        limit = kwargs.get("limit", 10)
        taken = {
            str(pid)
            for r in rosters
            for pid in (getattr(r, "player_ids", None) or [])
        }
        candidates = (
            available(value_book, taken, position=position)
            if value_book else []
        )
        team_ctx, fit_list = fit.rank_fits(candidates, my_val, all_vals, roster_positions, status, limit)
        return {
            "context": team_ctx.model_dump() if hasattr(team_ctx, "model_dump") else team_ctx,
            "fits": [f.model_dump() if hasattr(f, "model_dump") else f for f in fit_list]
        }

    elif tool_name == "get_dynasty_values":
        value_book = ctx.get("value_book")
        position = kwargs.get("position")
        limit = kwargs.get("limit", 50)
        assets = value_book.top(position=position, limit=limit) if value_book else []
        return [a.model_dump() if hasattr(a, "model_dump") else a for a in assets]

    elif tool_name == "get_team_window":
        rosters = ctx.get("rosters", [])
        team = kwargs.get("team")
        target_r = _require_roster(rosters, team, ctx)
        mode_override = _parse_mode_override(kwargs.get("mode"))
        cfg = ctx.get("config")
        value_book = ctx.get("value_book")
        book = value_book if value_book is not None else ValueBook([])
        players_meta = ctx.get("players_meta")
        season_phase = window.detect_season_phase(ctx.get("state"))
        my_roster = _find_roster(rosters, None, ctx) if cfg else None
        is_mine = bool(my_roster is not None and target_r is not None and target_r.roster_id == my_roster.roster_id)
        wm = getattr(cfg, "window_mode", "auto") if cfg else "auto"
        cfg_mode = wm if (is_mine and isinstance(wm, str)) else "auto"
        windows = _compute_league_windows(
            ctx,
            rosters=rosters,
            value_book=book,
            players_meta=players_meta,
            season_phase=season_phase,
            target_roster_id=target_r.roster_id,
            window_mode=cfg_mode,
            mode_override=mode_override,
        )
        target_win = next(w for w in windows if w.roster_id == target_r.roster_id)
        return target_win.model_dump()

    elif tool_name == "get_player_news":
        players_meta = ctx.get("players_meta") or {}
        player_query = str(kwargs.get("player") or "").strip()
        if not player_query:
            raise ValueError("player is required")
        pid = resolve_player(player_query, players_meta)
        return _compact_news_review(
            review_players([pid], players_meta, "lookup"),
            max_items=5,
        )

    elif tool_name == "draft_class_board":
        return _handle_draft_class_board(kwargs, ctx)

    elif tool_name == "draft_class_pick":
        return _handle_draft_class_pick(kwargs, ctx)

    elif tool_name == "draft_class_strategy":
        return _handle_draft_class_strategy(kwargs, ctx)

    elif tool_name == "review_trade":
        return _handle_review_trade(kwargs, ctx)

    elif tool_name == "review_waiver":
        return _handle_review_waiver(kwargs, ctx)

    elif tool_name == "review_lineup":
        return _handle_review_lineup(kwargs, ctx)

    raise ValueError(f"Unknown tool: {tool_name}")
