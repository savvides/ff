from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import requests

from ff.analysis import cleanup, fit, lineup, movers, picks, plan, roster, trade, waivers, window
from ff.analysis.draft import available
from ff.analysis.compare import compare_players, resolve_player
from ff.analysis.picks import match_roster_by_query, parse_pick_query, resolve_pick_query
from ff.analysis.prospects import (
    build_class_strategy,
    build_prospect_board,
    compute_stock_moves,
    prospect_format_key,
    simulate_rookie_mock,
)
from ff.analysis.standings import (
    power_rank_draft_orders,
    power_rank_round_draft_orders,
    simulate_draft_orders,
    simulate_round_draft_orders,
)
from ff.analysis.weekly_waivers import weekly_waivers
from ff.contracts import Format, NewsReview, PickOutlook, Prospect, ProspectTarget, TradeEvaluation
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


def _optional_season_sim(ctx: Dict[str, Any]) -> List[Any]:
    sc = getattr(ctx, "_sc", None)
    if "season_sim" in ctx or sc is None or hasattr(sc, "matchups"):
        try:
            return list(ctx.get("season_sim") or [])
        except requests.exceptions.RequestException:
            return []
    return []


def _ranks_from_sim(
    sim: Sequence[Any],
    valuations: Sequence[Any],
) -> Tuple[Dict[int, Optional[int]], Optional[Dict[int, Optional[int]]]]:
    if not sim:
        return {v.roster_id: v.power_rank for v in valuations}, None
    if any(getattr(p, "later_draft_slot", None) is not None for p in sim):
        later_order = sorted(
            sim,
            key=lambda p: (
                p.later_draft_slot if p.later_draft_slot is not None else p.draft_slot,
                p.draft_slot,
                p.roster_id,
            ),
            reverse=True,
        )
        r1_order = sorted(
            sim,
            key=lambda p: (
                p.draft_slot,
                p.later_draft_slot if p.later_draft_slot is not None else p.draft_slot,
                p.roster_id,
            ),
            reverse=True,
        )
        later_ranks: Dict[int, Optional[int]] = {
            p.roster_id: i for i, p in enumerate(later_order, 1)
        }
        round1_ranks: Dict[int, Optional[int]] = {
            p.roster_id: i for i, p in enumerate(r1_order, 1)
        }
        return later_ranks, round1_ranks
    order = sorted(sim, key=lambda p: (p.draft_slot, p.roster_id), reverse=True)
    return {p.roster_id: i for i, p in enumerate(order, 1)}, None


def _resolve_next_season(
    ctx: Dict[str, Any],
    *,
    cfg: Any = None,
    ledger: Optional[Sequence[Any]] = None,
) -> Optional[str]:
    if ledger:
        seasons_in_ledger = sorted({str(pk.season) for tp in ledger for pk in tp.picks})
        if seasons_in_ledger:
            return seasons_in_ledger[0]
    sc = getattr(ctx, "_sc", None)
    if "seasons" in ctx or sc is None or hasattr(sc, "drafts"):
        try:
            seasons = ctx.get("seasons") or []
        except requests.exceptions.RequestException:
            seasons = []
        if seasons:
            return str(seasons[0])
    season_val = getattr(cfg, "season", None) if cfg else None
    if isinstance(season_val, int) and not isinstance(season_val, bool):
        return str(season_val + 1)
    if isinstance(season_val, str) and season_val.isdigit():
        return str(int(season_val) + 1)
    return None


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
    sim = _optional_season_sim(ctx)
    later_ranks, round1_ranks = _ranks_from_sim(sim, valuations)
    return picks.pick_ledger(
        rosters,
        traded_picks,
        value_book,
        later_ranks,
        seasons=seasons,
        rounds=rounds,
        round1_ranks=round1_ranks,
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
    valuations: Optional[List[Any]] = None,
    ledger: Optional[List[Any]] = None,
    next_season: Optional[str] = None,
) -> List[Any]:
    cfg = ctx.get("config")
    fmt = getattr(cfg, "format", None) if cfg else None
    is_dynasty = bool(fmt.is_dynasty) if fmt is not None else True
    draft_order = getattr(cfg, "draft_order", None) if cfg else None
    vals = valuations if valuations is not None else (
        roster.value_all_rosters(rosters, value_book, players_meta) if (rosters and value_book) else []
    )
    resolved_ledger = ledger if ledger is not None else _optional_pick_ledger(ctx, rosters, vals, value_book, is_dynasty)
    sim = _optional_season_sim(ctx)
    resolved_next = next_season if next_season is not None else _resolve_next_season(
        ctx, cfg=cfg, ledger=resolved_ledger
    )
    return window.analyze_league_windows(
        rosters,
        vals,
        value_book,
        ctx.get("roster_positions", []),
        season_phase=season_phase,
        pick_ledger=resolved_ledger,
        players_meta=players_meta,
        is_dynasty=is_dynasty,
        window_mode=window_mode,
        mode_override=mode_override,
        target_roster_id=target_roster_id,
        draft_order=draft_order,
        season_sim=sim or None,
        next_season=resolved_next,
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
            valuations=valuations,
            next_season=str(draft_year),
        )
        windows_map = {w.roster_id: w for w in windows}

    draft_order = getattr(cfg, "draft_order", None) if cfg else None
    is_lottery = draft_order is not None and getattr(draft_order, "round1_mode", None) == "toilet_bowl_lottery"
    losers_bracket: Optional[List[Dict[str, Any]]] = None
    if "losers_bracket" in ctx or (is_lottery and sc is not None and hasattr(sc, "losers_bracket")):
        try:
            losers_bracket = ctx.get("losers_bracket")
        except requests.exceptions.RequestException:
            losers_bracket = None

    draft_orders: List[List[int]] = []
    later_draft_orders: Optional[List[List[int]]] = None
    playoff_teams = int(ctx.get("playoff_teams") or 6) if "playoff_teams" in ctx or hasattr(ctx, "_sc") else 6
    if "draft_orders" in ctx and ctx["draft_orders"]:
        draft_orders = [list(o) for o in ctx["draft_orders"]]
        if "later_draft_orders" in ctx and ctx["later_draft_orders"]:
            later_draft_orders = [list(o) for o in ctx["later_draft_orders"]]
    elif "season_schedule" in ctx or (hasattr(ctx, "_sc") and (sc is None or hasattr(sc, "matchups"))):
        try:
            sched = ctx.get("season_schedule")
        except requests.exceptions.RequestException:
            sched = None
        if isinstance(sched, tuple) and len(sched) == 4:
            scores, remaining, po_teams, median = sched
            playoff_teams = int(po_teams or playoff_teams)
            if is_lottery:
                draft_orders, later_orders = simulate_round_draft_orders(
                    rosters,
                    scores,
                    remaining,
                    playoff_teams=playoff_teams,
                    median_game=median,
                    sims=sims,
                    seed=0,
                    draft_order=draft_order,
                    losers_bracket=losers_bracket,
                )
                later_draft_orders = later_orders or None
            else:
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
        if is_lottery:
            draft_orders, later_orders = power_rank_round_draft_orders(
                power_ranks,
                playoff_teams=playoff_teams,
                draft_order=draft_order,
                sims=sims,
                seed=0,
            )
            later_draft_orders = later_orders or None
        else:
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
        later_draft_orders=later_draft_orders,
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
    later_ranks, round1_ranks = _ranks_from_sim(raw_sim, valuations)
    traded_picks = (
        list(ctx["traded_picks"])
        if ("traded_picks" in ctx and ctx["traded_picks"] is not None)
        else (list(ctx.get("traded_picks") or []) if (sc is None or hasattr(sc, "traded_picks")) else [])
    )
    ledger = picks.pick_ledger(
        rosters,
        traded_picks,
        book,
        later_ranks,
        seasons=[str(draft_year)],
        rounds=max(default_rounds, parsed_round or 1),
        round1_ranks=round1_ranks,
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


_ORDINAL_ROUNDS = {1: "1st", 2: "2nd", 3: "3rd"}


def _ordinal_round(rnd: int) -> str:
    return _ORDINAL_ROUNDS.get(rnd, f"{rnd}th")


def _format_pick_token_label(pk: Any, eff_tier: Optional[str]) -> str:
    base = f"{pk.season} {_ordinal_round(pk.round)}"
    return f"{base} ({eff_tier.capitalize()})" if eff_tier else base


def _resolve_trade_side_tokens(
    tokens: Sequence[str],
    *,
    rosters: Sequence[Any],
    ledger: Sequence[Any],
    book: ValueBook,
    next_season: str,
    later_ranks: Dict[int, Optional[int]],
    round1_ranks: Optional[Dict[int, Optional[int]]],
) -> Tuple[List[str], Set[int]]:
    """Resolve team-prefixed pick tokens against `ledger`, collecting next-season R1 origin roster IDs."""
    ledger_by_rid = {tp.roster_id: tp for tp in ledger}
    out: List[str] = []
    first_origins: Set[int] = set()
    secondary_map = getattr(book, "secondary_map", None) or {}
    for raw_tok in tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        existing = book.resolve(tok)
        if existing is not None and not existing.is_pick:
            out.append(tok)
            continue
        parsed_year, slot_pair, parsed_round, parsed_tier, team_frag, explicit_roster = parse_pick_query(
            tok, rosters
        )
        target_roster = (
            explicit_roster
            if explicit_roster is not None
            else (match_roster_by_query(team_frag, rosters) if team_frag else None)
        )
        if target_roster is not None and parsed_round is not None and slot_pair is None:
            target_year = str(parsed_year) if parsed_year is not None else str(next_season)
            eff_ranks = round1_ranks if (parsed_round == 1 and round1_ranks is not None) else later_ranks
            tp = ledger_by_rid.get(target_roster.roster_id)
            owned_matches = (
                [
                    pk
                    for pk in tp.picks
                    if str(pk.season) == target_year and pk.round == parsed_round
                ]
                if tp is not None
                else []
            )
            if parsed_tier is not None:
                owned_matches = [
                    pk
                    for pk in owned_matches
                    if (
                        pk.tier
                        or picks.pick_tier(eff_ranks.get(pk.original_roster_id), len(rosters))
                    ) == parsed_tier
                ]
            if not owned_matches:
                generic_lbl = f"{target_year} {_ordinal_round(parsed_round)}"
                if parsed_tier:
                    generic_lbl += f" ({parsed_tier.capitalize()})"
                out.append(generic_lbl)
                continue
            owned_matches.sort(
                key=lambda pk: (
                    -pk.value,
                    -(eff_ranks.get(pk.original_roster_id) or 0),
                    pk.original_roster_id,
                )
            )
            chosen = owned_matches[0]
            has_sec_tiers = isinstance(secondary_map, dict) and f"{chosen.season} {chosen.round} early" in secondary_map
            eff_tier = chosen.tier or (
                picks.pick_tier(eff_ranks.get(chosen.original_roster_id), len(rosters))
                if has_sec_tiers
                else None
            )
            out.append(_format_pick_token_label(chosen, eff_tier))
            if str(chosen.season) == str(next_season) and chosen.round == 1:
                first_origins.add(chosen.original_roster_id)
            continue
        out.append(tok)
    return out, first_origins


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
        cfg = ctx.get("config")
        rosters = ctx.get("rosters")
        fmt = getattr(cfg, "format", None) if cfg else None
        is_dynasty = bool(getattr(fmt, "is_dynasty", True)) if fmt is not None else True
        draft_order = getattr(cfg, "draft_order", None) if cfg else None

        resolved_give = list(give)
        resolved_get = list(get)
        give_first_origins: Set[int] = set()
        get_first_origins: Set[int] = set()
        valuations: Optional[List[Any]] = None
        ledger: Optional[List[Any]] = None
        next_season: Optional[str] = None
        sim: List[Any] = []
        if cfg and rosters and value_book is not None:
            valuations = roster.value_all_rosters(rosters, value_book, players_meta)
            ledger = _optional_pick_ledger(ctx, rosters, valuations, value_book, is_dynasty)
            next_season = _resolve_next_season(ctx, cfg=cfg, ledger=ledger)
            sim = _optional_season_sim(ctx)
            if ledger and next_season is not None:
                later_ranks, r1_ranks = _ranks_from_sim(sim, valuations)
                resolved_give, give_first_origins = _resolve_trade_side_tokens(
                    resolved_give,
                    rosters=rosters,
                    ledger=ledger,
                    book=value_book,
                    next_season=next_season,
                    later_ranks=later_ranks,
                    round1_ranks=r1_ranks,
                )
                resolved_get, get_first_origins = _resolve_trade_side_tokens(
                    resolved_get,
                    rosters=rosters,
                    ledger=ledger,
                    book=value_book,
                    next_season=next_season,
                    later_ranks=later_ranks,
                    round1_ranks=r1_ranks,
                )

        res = trade.evaluate_trade(
            give_inputs=resolved_give,
            get_inputs=resolved_get,
            book=value_book,
            players_meta=players_meta,
        )
        out = res.model_dump() if hasattr(res, "model_dump") else res
        if cfg and rosters and isinstance(res, TradeEvaluation) and isinstance(out, dict):
            sc = getattr(ctx, "_sc", None)
            raw_state = (
                ctx.get("state")
                if ("state" in ctx or sc is None or hasattr(sc, "state"))
                else None
            )
            season_phase = window.detect_season_phase(raw_state)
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
                    valuations=valuations,
                    ledger=ledger,
                    next_season=next_season,
                )
                my_window = next((w for w in windows if w.roster_id == target_r.roster_id), None)
            non_playoff_ids: Optional[Set[int]] = (
                {p.roster_id for p in sim if p.playoff_odds < 0.50} if sim else None
            )
            filters = window.evaluate_trade_filters(
                res,
                my_window,
                season_phase,
                draft_order=draft_order,
                non_playoff_roster_ids=non_playoff_ids,
                next_season=next_season,
                give_first_origins=give_first_origins or None,
                get_first_origins=get_first_origins or None,
            )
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
        players_meta = ctx.get("players_meta")
        target_r = _require_roster(rosters, kwargs.get("team"), ctx)
        valuations = roster.value_all_rosters(rosters, value_book, players_meta)
        mine = next(v for v in valuations if v.roster_id == target_r.roster_id)
        sim = _optional_season_sim(ctx)
        odds = {p.roster_id: p.playoff_odds for p in sim}
        cfg = ctx.get("config")
        draft_order = getattr(cfg, "draft_order", None) if cfg else None
        tb_signal: Optional[str] = None
        if (
            draft_order is not None
            and getattr(draft_order, "round1_mode", None) == "toilet_bowl_lottery"
            and value_book is not None
        ):
            sc = getattr(ctx, "_sc", None)
            raw_state = (
                ctx.get("state")
                if ("state" in ctx or sc is None or hasattr(sc, "state"))
                else None
            )
            season_phase = window.detect_season_phase(raw_state)
            wm = getattr(cfg, "window_mode", "auto") if cfg else "auto"
            cfg_mode = wm if isinstance(wm, str) else "auto"
            my_roster = _find_roster(rosters, None, ctx) if cfg else None
            is_mine = bool(my_roster is not None and target_r.roster_id == my_roster.roster_id)
            windows = _compute_league_windows(
                ctx,
                rosters=rosters,
                value_book=value_book,
                players_meta=players_meta,
                season_phase=season_phase,
                target_roster_id=target_r.roster_id,
                window_mode=cfg_mode if is_mine else "auto",
                valuations=valuations,
            )
            tw = next((w for w in windows if w.roster_id == target_r.roster_id), None)
            if (
                tw is not None
                and tw.toilet_bowl is not None
                and getattr(draft_order, "toilet_bowl_advances", "winner") == "winner"
            ):
                tb_signal = tw.toilet_bowl.signal

        stance = plan.trade_stance(
            mine.power_rank,
            len(rosters),
            odds.get(target_r.roster_id),
            toilet_bowl_signal=tb_signal,
        )

        def rows(found: Any) -> List[Dict[str, Any]]:
            return [{"player": a.name, "position": a.position, "age": a.age, "value": a.value,
                     "win_now_value": a.redraft_value, "why": why} for a, why in found]

        sells = plan.sell_candidates(mine.assets, stance)
        buys = plan.buy_candidates(value_book, set(target_r.player_ids), stance)
        pids = [a.id for a, _ in sells if not a.is_pick] + [a.id for a, _ in buys if not a.is_pick]
        outlook = next((p for p in sim if p.roster_id == target_r.roster_id), None)
        plan_out: Dict[str, Any] = {
            "team": target_r.team_name,
            "stance": stance,
            "playoff_odds": odds.get(target_r.roster_id),
            "shop": rows(sells),
            "target": rows(buys),
            "news_review": _compact_news_review(
                review_players(pids, players_meta or {}, "trade")
            ),
        }
        if outlook is not None and getattr(outlook, "later_draft_slot", None) is not None:
            plan_out["r1_slot"] = outlook.draft_slot
            plan_out["lottery_odds_101"] = outlook.lottery_odds_101
            plan_out["later_slot"] = outlook.later_draft_slot
        return plan_out

    elif tool_name == "get_picks":
        rosters = ctx.get("rosters", [])
        traded_picks = ctx.get("traded_picks", [])
        value_book = ctx.get("value_book")
        players_meta = ctx.get("players_meta")
        valuations = roster.value_all_rosters(rosters, value_book, players_meta) if (rosters and value_book) else []
        sim = ctx.get("season_sim") or []
        later_ranks, round1_ranks = _ranks_from_sim(sim, valuations)
        seasons = ctx.get("seasons", ["2026", "2027", "2028"])
        rounds = ctx.get("rounds", 4)
        ledger = picks.pick_ledger(
            rosters,
            traded_picks,
            value_book,
            later_ranks,
            seasons=seasons,
            rounds=rounds,
            round1_ranks=round1_ranks,
        )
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

    raise ValueError(f"Unknown tool: {tool_name}")
