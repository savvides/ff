"""CLI sub-app (`ff class`) for upcoming rookie draft class tracking and mock projections."""

from __future__ import annotations

import functools
import inspect
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional, Sequence, Tuple

import requests
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from ff.analysis import positional_standing, value_all_rosters
from ff.analysis.picks import pick_ledger, pick_tier
from ff.analysis.prospects import (
    build_class_strategy,
    build_prospect_board,
    compute_stock_moves,
    simulate_rookie_mock,
)
from ff.analysis.standings import power_rank_draft_orders, simulate_draft_orders
from ff.contracts import (
    Format,
    FuturePick,
    MockDraftResult,
    PickOutlook,
    Prospect,
    ProspectSnapshot,
    ProspectTarget,
    Roster,
    RosterValuation,
    StockMove,
    TargetReachability,
    TeamPicks,
    TeamWindow,
)
from ff.core.config import Config, config_exists, load_config
from ff.prospects import ProspectClient, ProspectStore, parse_board_file
from ff.prospects.store import Priority
from ff.qa import render_qa_footer, run_qa
from ff.values import ValueBook

class_app = typer.Typer(
    invoke_without_command=True,
    help="Track upcoming rookie draft classes, mocks, pick odds, watchlist targets, and risers.",
)
target_app = typer.Typer(help="Manage your rookie prospect watchlist.")
class_app.add_typer(target_app, name="target")

_VALID_SOURCES = ("auto", "espn", "market", "import")
_VALID_POSITIONS = ("QB", "RB", "WR", "TE")
_VALID_TAGS: Dict[str, Priority] = {
    "must": "must",
    "target": "target",
    "watch": "watch",
    "fade": "fade",
}
_TAG_STYLES = {
    "must": "bold green",
    "target": "cyan",
    "watch": "yellow",
    "fade": "dim red",
}
_ROUND_WORDS: Dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
}
_TIER_ORDER: Dict[Optional[str], int] = {"early": 0, "mid": 1, "late": 2, None: 1}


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


def _validate_source(source: str) -> str:
    clean = source.strip().lower()
    if clean not in _VALID_SOURCES:
        _fail("--source must be auto, espn, market, or import.")
    return clean


def _validate_position(pos: Optional[str]) -> Optional[str]:
    if pos is None:
        return None
    clean = pos.strip().upper()
    if clean not in _VALID_POSITIONS:
        _fail("--pos must be QB, RB, WR, or TE.")
    return clean


def _validate_tag(tag: str) -> Priority:
    clean = tag.strip().lower()
    if clean not in _VALID_TAGS:
        _fail("--tag must be must, target, watch, or fade.")
    return _VALID_TAGS[clean]


def _format_key(fmt: Format) -> str:
    qb = "sf" if (fmt.superflex or fmt.num_qbs >= 2) else "1qb"
    return f"{qb}-ppr{fmt.ppr:g}-tep{fmt.tep:g}-t{fmt.num_teams}"


def _format_pick_label(overall_pick: int, num_teams: int) -> str:
    n = max(1, num_teams)
    rnd = ((overall_pick - 1) // n) + 1
    slot = ((overall_pick - 1) % n) + 1
    return f"{rnd}.{slot:02d}"


def _format_pick_range(low: int, high: int, num_teams: int) -> str:
    low_lbl = _format_pick_label(low, num_teams)
    high_lbl = _format_pick_label(high, num_teams)
    return low_lbl if low_lbl == high_lbl else f"{low_lbl}-{high_lbl}"


def _format_nfl_rank(p: Prospect) -> str:
    if p.nfl_draft_pick is not None:
        if p.nfl_draft_round is not None:
            return f"Rd{p.nfl_draft_round} #{p.nfl_draft_pick}"
        return f"#{p.nfl_draft_pick}"
    if p.nfl_overall_rank is not None:
        return str(p.nfl_overall_rank)
    return "-"


def _format_move(move: Optional[StockMove]) -> str:
    if move is None:
        return "-"
    if move.is_new:
        return "[bold cyan]NEW[/]"
    if move.rank_delta is None or move.rank_delta == 0:
        return "-"
    if move.rank_delta > 0:
        return f"[green]+{move.rank_delta}[/]"
    return f"[red]{move.rank_delta}[/]"


def _resolve_year_only(year: Optional[int]) -> Tuple[int, Optional[Config]]:
    if year is not None:
        cfg = load_config() if config_exists() else None
        return int(year), cfg
    cli = _cli()
    cfg, sc = cli._load()
    try:
        league = sc.league(cfg.league_id) or {}
        seasons, _ = cli._pick_window(sc, cfg, league, years=1)
        return int(seasons[0]), cfg
    except requests.exceptions.RequestException:
        return int(cfg.season) + 1, cfg


def _record_board_snapshot(
    store: ProspectStore,
    board: Sequence[Prospect],
    fmt: Format,
) -> None:
    if not board:
        return
    ranks = {p.prospect_key: p.class_rank for p in board if p.class_rank > 0}
    nfl_ranks: Dict[str, int] = {}
    for p in board:
        rk = p.nfl_draft_pick if p.nfl_draft_pick is not None else p.nfl_overall_rank
        if rk is not None and rk > 0:
            nfl_ranks[p.prospect_key] = rk
    store.record_snapshot(
        ProspectSnapshot(
            date=date.today().isoformat(),
            source=board[0].source,
            source_label=board[0].source_label,
            format_key=_format_key(fmt),
            ranks=ranks,
            nfl_ranks=nfl_ranks,
        )
    )


def _fetch_board_and_snapshots(
    *,
    draft_year: int,
    fmt: Format,
    num_teams: int,
    rounds_n: int,
    source: str,
    fresh: bool = False,
    retries: bool = True,
    book: Optional[ValueBook] = None,
    players_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[ProspectStore, List[Prospect], List[ProspectSnapshot], List[str]]:
    store = ProspectStore(draft_year)
    prior_snapshots = store.load_snapshots()
    bundle = ProspectClient(store=store).fetch_raw(
        draft_year,
        source=source,
        fresh=fresh,
        retries=retries,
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
    if board:
        _record_board_snapshot(store, board, fmt)
    return store, board, prior_snapshots, list(bundle.warnings)


def _print_warnings_and_empty(draft_year: int, warnings: Sequence[str], *, empty_board: bool) -> None:
    con = _console()
    for w in warnings:
        con.print(f"[yellow]note: {w}[/]")
    if empty_board:
        con.print(
            f"[yellow]No prospects available for the {draft_year} draft class.[/] "
            "Import a custom board with `ff class import <file>` or retry when feeds are available."
        )


def _load_league_bundle(
    *,
    year: Optional[int] = None,
    rounds: Optional[int] = None,
) -> Tuple[Config, Any, Dict[str, Any], List[Roster], ValueBook, Dict[str, Any], List[RosterValuation], List[Dict[str, Any]], int, int]:
    cli = _cli()
    cfg, sc = cli._load()
    league = sc.league(cfg.league_id) or {}
    rosters = cli._league_rosters(cfg, sc)
    book = cli._book(cfg, include_secondary=False)
    players_meta = sc.players()
    valuations = value_all_rosters(rosters, book, players_meta)
    traded_picks = sc.traded_picks(cfg.league_id)
    seasons, default_rounds = cli._pick_window(sc, cfg, league, years=1, rounds=rounds)
    draft_year = int(year) if year is not None else int(seasons[0])
    rounds_n = int(rounds) if rounds is not None else int(default_rounds)
    return cfg, sc, league, rosters, book, players_meta, valuations, traded_picks, draft_year, rounds_n


def _run_league_mock(
    *,
    cfg: Config,
    sc: Any,
    league: Dict[str, Any],
    rosters: List[Roster],
    book: ValueBook,
    players_meta: Dict[str, Any],
    valuations: List[RosterValuation],
    traded_picks: List[Dict[str, Any]],
    board: Sequence[Prospect],
    targets: Sequence[ProspectTarget],
    draft_year: int,
    rounds_n: int,
    sims: int,
    windows_map: Optional[Dict[int, TeamWindow]] = None,
) -> Tuple[MockDraftResult, Dict[int, TeamWindow], str]:
    cli = _cli()
    if windows_map is None:
        mine = cli._pick_roster(rosters, None, cfg.user_id)
        windows = cli._league_windows(
            sc,
            cfg,
            book,
            rosters,
            valuations,
            league=league,
            players_meta=players_meta,
            target_roster_id=mine.roster_id if mine is not None else None,
            window_mode=cfg.window_mode if mine is not None else "auto",
        )
        windows_map = {w.roster_id: w for w in windows}

    scores, remaining, playoff_teams, median = cli._season_schedule_data(cfg, sc, league, rosters)
    draft_orders = simulate_draft_orders(
        rosters,
        scores,
        remaining,
        playoff_teams=playoff_teams,
        median_game=median,
        sims=sims,
        seed=0,
    )
    order_basis = "simulated standings"
    if not draft_orders:
        power_ranks = {v.roster_id: v.power_rank for v in valuations}
        draft_orders = power_rank_draft_orders(power_ranks, sims=sims, seed=0)
        order_basis = "power rank (pre-week-1)"

    league_playoff_teams = int((league.get("settings") or {}).get("playoff_teams") or 6)
    mock = simulate_rookie_mock(
        board,
        rosters,
        valuations,
        traded_picks,
        draft_orders,
        league.get("roster_positions") or [],
        cfg.format,
        draft_year=draft_year,
        rounds=rounds_n,
        sims=sims,
        seed=0,
        targets=targets,
        windows=windows_map,
        playoff_teams=league_playoff_teams,
    )
    return mock, windows_map, order_basis


def _render_owned_picks_table(
    title: str,
    owned_outlooks: Sequence[PickOutlook],
    num_teams: int,
) -> None:
    con = _console()
    ot = Table(title=title)
    for col in ("Pick", "Origin", "Range", "Likely Prospects"):
        ot.add_column(col)
    for po in owned_outlooks:
        slot_int = max(1, min(num_teams, round(po.expected_slot)))
        pick_lbl = f"{po.round}.{slot_int:02d}"
        origin_lbl = f"via {po.original_team}" if po.acquired else "own"
        range_lbl = f"{po.round}.{po.slot_low:02d}-{po.round}.{po.slot_high:02d}"
        if po.bubble_note:
            range_lbl += f" ({po.bubble_note})"
        likely = ", ".join(
            f"{ppo.name} ({ppo.position}, {ppo.avail_pct:.0%} avail)"
            for ppo in po.prospects[:4]
        ) or "-"
        ot.add_row(pick_lbl, origin_lbl, range_lbl, likely)
    con.print(ot)


# --- pick query resolution ------------------------------------------------

_PICK_MODIFIER_TOKENS = frozenset(
    {"early", "mid", "late", "pick", "picks", *_ROUND_WORDS.keys()}
)


def _clean_team_text(text: str) -> str:
    s = re.sub(r"(?:'s|’s)\b", " ", text, flags=re.IGNORECASE)
    s = re.sub(r"([A-Za-z0-9])['’](?=\s|$)", r"\1 ", s)
    s = s.replace("@", " ")
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s)
    return " ".join(s.lower().split())


def _extract_roster_from_query(
    query: str,
    rosters: Sequence[Roster],
) -> Tuple[Optional[Roster], str]:
    """Match an explicit roster name/handle inside `query` before stripping pick modifiers."""
    if not rosters:
        return None, query
    cleaned_full = _clean_team_text(query)
    if not cleaned_full:
        return None, query

    # Exact full-query match on roster full name, display name, or @handle.
    for r in rosters:
        handle_m = re.search(r"@([a-z0-9_.-]+)", r.team_name.lower())
        handle = _clean_team_text(handle_m.group(1)) if handle_m else ""
        display = _clean_team_text(re.sub(r"\(@[^)]+\)", "", r.team_name))
        full = _clean_team_text(r.team_name)
        if cleaned_full in {c for c in (full, display, handle) if c}:
            return r, ""

    # Whole-phrase match inside query (e.g. "Mid Pack's 2027 1st"), longest phrase first.
    best: Optional[Tuple[int, int, int, Roster, str]] = None
    for idx, r in enumerate(rosters):
        handle_m = re.search(r"@([a-z0-9_.-]+)", r.team_name.lower())
        handle = _clean_team_text(handle_m.group(1)) if handle_m else ""
        display = _clean_team_text(re.sub(r"\(@[^)]+\)", "", r.team_name))
        full = _clean_team_text(r.team_name)
        for cand in (full, display, handle):
            if not cand:
                continue
            cand_tokens = cand.split()
            if len(cand_tokens) == 1 and (
                cand_tokens[0] in _PICK_MODIFIER_TOKENS or len(cand_tokens[0]) < 2
            ):
                continue
            pat = (
                r"(?<![A-Za-z0-9])@?"
                + r"[^A-Za-z0-9]+".join(re.escape(tok) for tok in cand_tokens)
                + r"(?:['’]s|['’])?(?![A-Za-z0-9])"
            )
            m = re.search(pat, query, flags=re.IGNORECASE)
            if m is not None:
                rem = f"{query[:m.start()]} {query[m.end():]}"
                cand_key = (-len(cand_tokens), -len(cand), idx)
                if best is None or cand_key < best[:3]:
                    best = (*cand_key, r, rem)
    if best is not None:
        return best[3], best[4]
    return None, query


def _parse_pick_query(
    query: str,
    rosters: Sequence[Roster] = (),
) -> Tuple[Optional[int], Optional[Tuple[int, int]], Optional[int], Optional[str], str, Optional[Roster]]:
    """Parse `(year, slot_pair, round_num, tier, team_fragment, explicit_roster)` from a query."""
    raw = query.strip()
    if not raw:
        return None, None, None, None, "", None

    explicit_roster, text = _extract_roster_from_query(raw, rosters)
    parsed_year: Optional[int] = None
    slot_pair: Optional[Tuple[int, int]] = None
    parsed_round: Optional[int] = None
    parsed_tier: Optional[str] = None
    had_pick_token = False

    def _strip_first(pattern: str, s: str, flags: int = re.IGNORECASE) -> Tuple[Optional[re.Match[str]], str]:
        m = re.search(pattern, s, flags)
        if m is None:
            return None, s
        return m, f"{s[:m.start()]} {s[m.end():]}"

    ym, text = _strip_first(r"\b(20\d{2})\b", text)
    if ym is not None:
        parsed_year = int(ym.group(1))
        had_pick_token = True

    sm, text = _strip_first(r"\b([1-9])\.(\d{1,2})\b", text)
    if sm is not None:
        slot_pair = (int(sm.group(1)), int(sm.group(2)))
        parsed_round = slot_pair[0]
        had_pick_token = True

    tm, text = _strip_first(r"\b(early|mid|late)\b", text)
    if tm is not None:
        parsed_tier = tm.group(1).lower()
        had_pick_token = True

    # Require explicit round markers so team names like "Team 1" do not parse "1" as Round 1.
    rm, text = _strip_first(r"\b([1-9])(?:st|nd|rd|th)\b", text)
    if rm is not None:
        parsed_round = parsed_round or int(rm.group(1))
        had_pick_token = True
    else:
        rm, text = _strip_first(r"\b(?:round|rnd|rd)\s*([1-9])\b", text)
        if rm is not None:
            parsed_round = parsed_round or int(rm.group(1))
            had_pick_token = True
        else:
            rm, text = _strip_first(r"\br([1-9])\b", text)
            if rm is not None:
                parsed_round = parsed_round or int(rm.group(1))
                had_pick_token = True
            else:
                word_pat = r"\b(" + "|".join(_ROUND_WORDS) + r")\b"
                rm, text = _strip_first(word_pat, text)
                if rm is not None:
                    parsed_round = parsed_round or _ROUND_WORDS[rm.group(1).lower()]
                    had_pick_token = True

    if had_pick_token:
        text = re.sub(r"\bpicks?\b", " ", text, flags=re.IGNORECASE)

    team_frag = _clean_team_text(text) if explicit_roster is None else ""
    return parsed_year, slot_pair, parsed_round, parsed_tier, team_frag, explicit_roster


def _match_roster_by_query(team_frag: str, rosters: Sequence[Roster]) -> Optional[Roster]:
    if not team_frag:
        return None
    frag_alnum = re.sub(r"[^a-z0-9]", "", team_frag)
    frag_tokens = team_frag.split()
    if not frag_tokens:
        return None
    long_tokens = [tok for tok in frag_tokens if len(tok) >= 2]

    best_score: Optional[Tuple[int, int]] = None
    best_roster: Optional[Roster] = None
    for idx, r in enumerate(rosters):
        full = r.team_name.lower()
        handle_m = re.search(r"@([a-z0-9_.-]+)", full)
        handle = handle_m.group(1) if handle_m else ""
        display = re.sub(r"\(@[^)]+\)", "", full).strip()

        full_alnum = re.sub(r"[^a-z0-9]", "", full)
        disp_alnum = re.sub(r"[^a-z0-9]", "", display)
        handle_alnum = re.sub(r"[^a-z0-9]", "", handle)
        name_tokens = re.findall(r"[a-z0-9]+", full)

        score: Optional[int] = None
        if team_frag in (full, display, handle) or (
            frag_alnum and frag_alnum in (full_alnum, disp_alnum, handle_alnum)
        ):
            score = 0
        elif all(tok in name_tokens for tok in frag_tokens):
            score = 1
        elif (len(team_frag) >= 2 and team_frag in full) or (
            len(frag_alnum) >= 3 and frag_alnum in full_alnum
        ):
            score = 2
        elif long_tokens and all(
            (tok in name_tokens) if len(tok) < 2 else any(tok in nt for nt in name_tokens)
            for tok in frag_tokens
        ):
            score = 3

        if score is not None:
            cand_key = (score, idx)
            if best_score is None or cand_key < best_score:
                best_score = cand_key
                best_roster = r
    return best_roster


def _order_picks(
    picks: Sequence[FuturePick],
    rosters_by_id: Dict[int, Roster],
    outlook_order: Dict[Tuple[int, int], float],
) -> List[FuturePick]:
    def _sort_key(pk: FuturePick) -> Tuple[int, float, int, float, int]:
        sim_slot = outlook_order.get((pk.round, pk.original_roster_id))
        if sim_slot is not None:
            return (pk.round, sim_slot, 0, 0.0, pk.original_roster_id)
        r = rosters_by_id.get(pk.original_roster_id)
        record_score = (r.wins - r.losses) if r is not None else 0
        pf = r.points_for if r is not None else 0.0
        return (
            pk.round,
            float(-pk.value),
            _TIER_ORDER.get(pk.tier, 1) * 1000 + record_score,
            pf,
            pk.original_roster_id,
        )

    return sorted(picks, key=_sort_key)


def _inferred_tiers_for_round(
    round_picks: Sequence[FuturePick],
    rosters_by_id: Dict[int, Roster],
    outlook_order: Dict[Tuple[int, int], float],
) -> Dict[int, str]:
    ordered = _order_picks(round_picks, rosters_by_id, outlook_order)
    n = len(ordered)
    tiers: Dict[int, str] = {}
    for idx, pk in enumerate(ordered, start=1):
        rank_best_first = n - idx + 1
        tiers[pk.original_roster_id] = pick_tier(rank_best_first, n)
    return tiers


def _resolve_slot_owner(
    slot_pair: Tuple[int, int],
    all_season_picks: Sequence[FuturePick],
    rosters_by_id: Dict[int, Roster],
    outlook_order: Dict[Tuple[int, int], float],
    outlooks: Optional[Sequence[PickOutlook]],
) -> Optional[Tuple[int, int]]:
    rnd, slot_num = slot_pair
    if outlooks:
        rnd_outlooks = sorted(
            (po for po in outlooks if po.round == rnd),
            key=lambda po: (po.expected_slot, po.original_roster_id),
        )
        if 1 <= slot_num <= len(rnd_outlooks):
            return (rnd, rnd_outlooks[slot_num - 1].original_roster_id)
        return None
    rnd_picks = _order_picks(
        [pk for pk in all_season_picks if pk.round == rnd],
        rosters_by_id,
        outlook_order,
    )
    if 1 <= slot_num <= len(rnd_picks):
        return (rnd, rnd_picks[slot_num - 1].original_roster_id)
    return None


def resolve_pick_query(
    query: str,
    ledger: Sequence[TeamPicks],
    rosters: Sequence[Roster],
    *,
    draft_year: int,
    outlooks: Optional[Sequence[PickOutlook]] = None,
) -> List[Tuple[int, int]]:
    """Resolve a slot (`1.06`), tier (`2027 1st mid`), or manager/team (`Troy Harris`)
    pick query into matching `(round, original_roster_id)` pairs against currently owned picks.
    """
    parsed_year, slot_pair, parsed_round, parsed_tier, team_frag, explicit_roster = _parse_pick_query(
        query, rosters
    )
    if parsed_year is not None and parsed_year != int(draft_year):
        return []

    season_str = str(draft_year)
    rosters_by_id = {r.roster_id: r for r in rosters}
    outlook_order: Dict[Tuple[int, int], float] = {
        (po.round, po.original_roster_id): po.expected_slot for po in (outlooks or ())
    }

    all_season_picks: List[FuturePick] = [
        pk
        for tp in ledger
        for pk in tp.picks
        if pk.season == season_str
    ]

    if slot_pair is not None and explicit_roster is None and not team_frag:
        hit = _resolve_slot_owner(slot_pair, all_season_picks, rosters_by_id, outlook_order, outlooks)
        return [hit] if hit is not None else []

    if explicit_roster is not None or team_frag:
        matched = explicit_roster if explicit_roster is not None else _match_roster_by_query(team_frag, rosters)
        if matched is None:
            return []
        tp = next((t for t in ledger if t.roster_id == matched.roster_id), None)
        if tp is None:
            return []
        owned = [pk for pk in tp.picks if pk.season == season_str]
        if slot_pair is not None:
            hit = _resolve_slot_owner(slot_pair, all_season_picks, rosters_by_id, outlook_order, outlooks)
            if hit is not None and any((pk.round, pk.original_roster_id) == hit for pk in owned):
                return [hit]
            return []
        if parsed_round is not None:
            owned = [pk for pk in owned if pk.round == parsed_round]
        if parsed_tier is not None:
            filtered: List[FuturePick] = []
            for pk in owned:
                rnd_pool = [p for p in all_season_picks if p.round == pk.round]
                if any(p.tier is not None for p in rnd_pool):
                    if pk.tier == parsed_tier:
                        filtered.append(pk)
                else:
                    inferred = _inferred_tiers_for_round(rnd_pool, rosters_by_id, outlook_order)
                    if inferred.get(pk.original_roster_id) == parsed_tier:
                        filtered.append(pk)
            owned = filtered
        ordered_owned = _order_picks(owned, rosters_by_id, outlook_order)
        return list(dict.fromkeys((pk.round, pk.original_roster_id) for pk in ordered_owned))

    if parsed_round is None and parsed_tier is None:
        return []

    candidates = list(all_season_picks)
    if parsed_round is not None:
        candidates = [pk for pk in candidates if pk.round == parsed_round]
    if parsed_tier is not None:
        filtered = []
        rounds_present = sorted({pk.round for pk in candidates})
        for rnd in rounds_present:
            rnd_pool = [pk for pk in all_season_picks if pk.round == rnd]
            use_explicit = any(pk.tier is not None for pk in rnd_pool)
            inferred = (
                {}
                if use_explicit
                else _inferred_tiers_for_round(rnd_pool, rosters_by_id, outlook_order)
            )
            for pk in candidates:
                if pk.round != rnd:
                    continue
                eff_tier = pk.tier if use_explicit else inferred.get(pk.original_roster_id)
                if eff_tier == parsed_tier:
                    filtered.append(pk)
        candidates = filtered

    ordered = _order_picks(candidates, rosters_by_id, outlook_order)
    return list(dict.fromkeys((pk.round, pk.original_roster_id) for pk in ordered))


# --- board ----------------------------------------------------------------

def _run_board(
    *,
    year: Optional[int],
    pos: Optional[str],
    limit: int,
    source: str,
    targets_only: bool,
    fresh: bool,
) -> None:
    cli = _cli()
    con = _console()
    src_clean = _validate_source(source)
    pos_clean = _validate_position(pos)
    if limit < 1:
        _fail("--limit must be >= 1.")

    cfg, sc = cli._load()
    league = sc.league(cfg.league_id) or {}
    rosters = cli._league_rosters(cfg, sc)
    seasons, rounds_n = cli._pick_window(sc, cfg, league, years=1)
    draft_year = int(year) if year is not None else int(seasons[0])

    book: Optional[ValueBook] = None
    extra_warnings: List[str] = []
    if src_clean in ("auto", "market"):
        try:
            book = cli._book(cfg, include_secondary=False)
        except requests.exceptions.RequestException:
            extra_warnings.append("Market values unavailable right now; using non-market prospect boards.")

    players_meta: Optional[Dict[str, Any]] = None
    if src_clean in ("auto", "market"):
        try:
            players_meta = sc.players()
        except requests.exceptions.RequestException:
            players_meta = None

    num_teams = len(rosters) or cfg.format.num_teams
    store, board_list, prior_snapshots, warnings = _fetch_board_and_snapshots(
        draft_year=draft_year,
        fmt=cfg.format,
        num_teams=num_teams,
        rounds_n=rounds_n,
        source=src_clean,
        fresh=fresh,
        book=book,
        players_meta=players_meta,
    )
    all_warnings = extra_warnings + warnings
    if not board_list:
        _print_warnings_and_empty(draft_year, all_warnings, empty_board=True)
        qa_rep = run_qa("prospect_board", board=board_list)
        render_qa_footer(qa_rep, con)
        return

    _print_warnings_and_empty(draft_year, all_warnings, empty_board=False)

    targets = store.load_targets()
    targets_by_key = {t.prospect_key: t for t in targets}
    moves = compute_stock_moves(board_list, prior_snapshots, board_list[0].source)
    moves_by_key = {m.prospect_key: m for m in moves}

    # Personal `my_rank` reorders the user's personal board only.
    display = sorted(
        board_list,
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
    if pos_clean is not None:
        display = [p for p in display if p.position == pos_clean]
    if targets_only:
        display = [p for p in display if p.prospect_key in targets_by_key]
    display = display[:limit]

    if not display:
        con.print(f"[yellow]No {draft_year} prospects match the active filters.[/]")
        qa_rep = run_qa("prospect_board", board=board_list)
        render_qa_footer(qa_rep, con)
        return

    title = (
        f"{draft_year} Draft Class — {board_list[0].source_label} ({cfg.format.label()})"
        + (f" [{pos_clean}]" if pos_clean else "")
        + (" [targets only]" if targets_only else "")
    )
    t = Table(title=title)
    right_cols = {"#", "MyRk", "NFL Rk", "Tier"}
    for col in ("#", "MyRk", "Prospect", "Pos", "College", "NFL Rk", "Proj Pick Range", "Trend", "Tag", "Tier"):
        t.add_column(col, justify="right" if col in right_cols else "left")

    for p in display:
        tgt = targets_by_key.get(p.prospect_key)
        my_rk = str(tgt.my_rank) if (tgt is not None and tgt.my_rank is not None) else "-"
        tag_cell = (
            f"[{_TAG_STYLES[tgt.priority]}]{tgt.priority.upper()}[/]"
            if tgt is not None
            else "-"
        )
        t.add_row(
            str(p.class_rank),
            my_rk,
            p.name,
            p.position,
            p.college or "-",
            _format_nfl_rank(p),
            _format_pick_range(p.expected_pick_low, p.expected_pick_high, num_teams),
            _format_move(moves_by_key.get(p.prospect_key)),
            tag_cell,
            str(p.tier),
        )
    con.print(t)
    con.print(
        f"[dim]Showing {len(display)} of {len(board_list)} prospects ({board_list[0].source_label}). "
        "Personal MyRk overrides reorder your board only.[/]"
    )
    qa_rep = run_qa("prospect_board", board=board_list)
    render_qa_footer(qa_rep, con)


@class_app.callback(invoke_without_command=True)
@_guard
def class_callback(
    ctx: typer.Context,
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year (defaults to next rookie season)."),
    pos: Optional[str] = typer.Option(None, "--pos", "-p", help="Filter by QB, RB, WR, or TE."),
    limit: int = typer.Option(30, "--limit", "-l", help="How many prospects to display."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
    targets_only: bool = typer.Option(False, "--targets-only", help="Show only watchlist targets."),
    fresh: bool = typer.Option(False, "--fresh", help="Bypass cached prospect feeds."),
) -> None:
    """Upcoming rookie draft class board, league mock, pick odds, watchlist, and strategy."""
    if ctx.invoked_subcommand is not None:
        return
    _run_board(
        year=year,
        pos=pos,
        limit=limit,
        source=source,
        targets_only=targets_only,
        fresh=fresh,
    )


@class_app.command(name="board")
@_guard
def board(
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year (defaults to next rookie season)."),
    pos: Optional[str] = typer.Option(None, "--pos", "-p", help="Filter by QB, RB, WR, or TE."),
    limit: int = typer.Option(30, "--limit", "-l", help="How many prospects to display."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
    targets_only: bool = typer.Option(False, "--targets-only", help="Show only watchlist targets."),
    fresh: bool = typer.Option(False, "--fresh", help="Bypass cached prospect feeds."),
) -> None:
    """Ranked upcoming rookie prospect board for your league format."""
    _run_board(
        year=year,
        pos=pos,
        limit=limit,
        source=source,
        targets_only=targets_only,
        fresh=fresh,
    )


# --- mock -----------------------------------------------------------------

@class_app.command(name="mock")
@_guard
def mock(
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
    rounds: Optional[int] = typer.Option(None, "--rounds", "-r", help="Rookie draft rounds to simulate."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
    sims: int = typer.Option(1000, "--sims", help="Monte Carlo simulation trials."),
) -> None:
    """Simulate a league-aware rookie mock draft and summarize your owned picks."""
    cli = _cli()
    con = _console()
    src_clean = _validate_source(source)
    if sims < 1:
        _fail("--sims must be >= 1.")
    if rounds is not None and rounds < 1:
        _fail("--rounds must be >= 1.")

    cfg, sc, league, rosters, book, players_meta, valuations, traded_picks, draft_year, rounds_n = _load_league_bundle(
        year=year,
        rounds=rounds,
    )
    num_teams = len(rosters) or cfg.format.num_teams

    store, board_list, _, warnings = _fetch_board_and_snapshots(
        draft_year=draft_year,
        fmt=cfg.format,
        num_teams=num_teams,
        rounds_n=rounds_n,
        source=src_clean,
        book=book,
        players_meta=players_meta,
    )
    if not board_list:
        _print_warnings_and_empty(draft_year, warnings, empty_board=True)
        return
    _print_warnings_and_empty(draft_year, warnings, empty_board=False)

    targets = store.load_targets()
    targets_by_key = {t.prospect_key: t for t in targets}
    mock_res, windows_map, order_basis = _run_league_mock(
        cfg=cfg,
        sc=sc,
        league=league,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        valuations=valuations,
        traded_picks=traded_picks,
        board=board_list,
        targets=targets,
        draft_year=draft_year,
        rounds_n=rounds_n,
        sims=sims,
    )

    mine = cli._pick_roster(rosters, None, cfg.user_id)
    con.print(
        Panel.fit(
            f"[bold]{draft_year} Rookie Mock[/]   source: [cyan]{mock_res.source_label}[/]   "
            f"rounds: {mock_res.rounds}   sims: {mock_res.sims:,}   "
            f"prospects: {mock_res.prospect_count}\n"
            f"[dim]draft order basis: {order_basis} ({cfg.format.label()})[/]",
            title="ff class mock",
        )
    )

    mt = Table(title=f"Illustrative Rookie Mock ({draft_year})")
    for col in ("Pick", "Owner", "Origin", "Window", "Prospect", "Pos", "Rk", "Rationale"):
        mt.add_column(col, justify="right" if col == "Rk" else "left")

    for mp in mock_res.illustrative:
        is_mine = bool(mine and mp.owner_roster_id == mine.roster_id)
        owner_cell = f"[bold]{mp.owner_team}[/]" if is_mine else mp.owner_team
        origin_cell = f"[cyan]via {mp.original_team}[/]" if mp.acquired else "own"
        tw = windows_map.get(mp.owner_roster_id)
        win_cell = (
            "MIDDLE"
            if (tw and tw.effective_target == "middle_trap")
            else (tw.effective_target.upper() if tw else "-")
        )
        tgt = targets_by_key.get(mp.prospect_key)
        prospect_cell = (
            f"{mp.prospect_name} [{_TAG_STYLES[tgt.priority]}][{tgt.priority.upper()}][/]"
            if tgt is not None
            else mp.prospect_name
        )
        mt.add_row(
            mp.pick_label,
            owner_cell,
            origin_cell,
            win_cell,
            prospect_cell,
            mp.position,
            str(mp.class_rank),
            mp.rationale,
        )
    con.print(mt)

    if mock_res.truncated:
        con.print(
            f"[yellow]note:[/] prospect pool ({mock_res.prospect_count}) is smaller than "
            f"{mock_res.rounds * mock_res.num_teams} mock slots; mock capped at {len(mock_res.illustrative)} picks."
        )

    if mine is not None:
        owned_outlooks = [po for po in mock_res.pick_outlooks if po.owner_roster_id == mine.roster_id]
        if owned_outlooks:
            _render_owned_picks_table(
                f"Your Owned Picks ({mine.team_name})",
                owned_outlooks,
                mock_res.num_teams,
            )

    qa_rep = run_qa("rookie_mock", mock=mock_res, rosters=rosters)
    render_qa_footer(qa_rep, con)


# --- pick -----------------------------------------------------------------

@class_app.command(name="pick")
@_guard
def pick(
    query: str = typer.Argument(..., help="Slot (1.06), tier ('2027 1st mid'), or manager/team ('Troy Harris')."),
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
    sims: int = typer.Option(1000, "--sims", help="Monte Carlo simulation trials."),
) -> None:
    """Inspect simulated slot odds and prospect availability for a pick or manager."""
    cli = _cli()
    con = _console()
    src_clean = _validate_source(source)
    if sims < 1:
        _fail("--sims must be >= 1.")

    cfg, sc, league, rosters, book, players_meta, valuations, traded_picks, draft_year, default_rounds = _load_league_bundle(
        year=year,
    )
    ranks, _ = cli._finish_ranks(cli._season_sim(cfg, sc, league, rosters), valuations)
    ledger = pick_ledger(
        rosters,
        traded_picks,
        book,
        ranks,
        seasons=[str(draft_year)],
        rounds=default_rounds,
    )
    _, _, parsed_round, _, team_frag, explicit_roster = _parse_pick_query(query, rosters)
    max_ledger_round = max(
        (pk.round for tp in ledger for pk in tp.picks if pk.season == str(draft_year)),
        default=1,
    )
    rounds_n = max(default_rounds, parsed_round or 1, max_ledger_round)
    num_teams = len(rosters) or cfg.format.num_teams

    store, board_list, _, warnings = _fetch_board_and_snapshots(
        draft_year=draft_year,
        fmt=cfg.format,
        num_teams=num_teams,
        rounds_n=rounds_n,
        source=src_clean,
        book=book,
        players_meta=players_meta,
    )
    if not board_list:
        _print_warnings_and_empty(draft_year, warnings, empty_board=True)
        return
    _print_warnings_and_empty(draft_year, warnings, empty_board=False)

    targets = store.load_targets()
    mock_res, _, order_basis = _run_league_mock(
        cfg=cfg,
        sc=sc,
        league=league,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        valuations=valuations,
        traded_picks=traded_picks,
        board=board_list,
        targets=targets,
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
    if not matches:
        matched_team = (
            explicit_roster
            if explicit_roster is not None
            else (_match_roster_by_query(team_frag, rosters) if team_frag else None)
        )
        if matched_team is not None:
            con.print(
                f"[yellow]{matched_team.team_name} currently owns no matching {draft_year} picks for '{query}'.[/]"
            )
            return
        _fail(f"no matching {draft_year} picks found for '{query}'.")

    outlook_by_key = {(po.round, po.original_roster_id): po for po in mock_res.pick_outlooks}
    for rnd, orig_rid in matches:
        po = outlook_by_key.get((rnd, orig_rid))
        if po is None:
            continue
        slot_int = max(1, min(mock_res.num_teams, round(po.expected_slot)))
        origin_txt = f"acquired from {po.original_team}" if po.acquired else "own pick"
        slot_dist = ", ".join(
            f"{po.round}.{s:02d}: {prob:.0%}"
            for s, prob in sorted(po.slot_odds.items())
            if prob >= 0.01
        )
        header_lines = [
            f"[bold]{draft_year} Round {po.round} (~{po.round}.{slot_int:02d})[/]   "
            f"owner: [bold cyan]{po.owner_team}[/]   [dim]({origin_txt})[/]",
            f"Projected slot: {po.expected_slot:.2f} (range {po.round}.{po.slot_low:02d}-{po.round}.{po.slot_high:02d})   "
            f"[dim]{order_basis}[/]",
        ]
        if slot_dist:
            header_lines.append(f"Slot distribution: {slot_dist}")
        if po.bubble_note:
            header_lines.append(f"[yellow]{po.bubble_note}[/]")
        con.print(Panel.fit("\n".join(header_lines), title=f"Pick Outlook — {po.owner_team}"))

        top_rows = list(po.prospects[:12])
        seen_keys = {ppo.prospect_key for ppo in top_rows}
        for ppo in po.prospects[12:]:
            if ppo.priority is not None and ppo.avail_pct > 0.0 and ppo.prospect_key not in seen_keys:
                top_rows.append(ppo)
                seen_keys.add(ppo.prospect_key)

        if not top_rows:
            con.print("[dim]No prospects projected to reach this pick (board depth exhausted earlier).[/]")
            continue

        pt = Table(title=f"Prospect Odds at {po.round}.{slot_int:02d} ({po.owner_team})")
        for col in ("Prospect", "Pos", "Rk", "Tier", "% Avail", "% Taken Here", "Tag"):
            pt.add_column(col, justify="right" if col in ("Rk", "Tier", "% Avail", "% Taken Here") else "left")

        for ppo in top_rows:
            is_target = ppo.priority is not None
            name_cell = f"[bold]{ppo.name}[/]" if is_target else ppo.name
            tag_cell = (
                f"[{_TAG_STYLES[ppo.priority]}]{ppo.priority.upper()}[/]"
                if ppo.priority is not None and ppo.priority in _TAG_STYLES
                else "-"
            )
            pt.add_row(
                name_cell,
                ppo.position,
                str(ppo.class_rank),
                str(ppo.tier),
                f"{ppo.avail_pct:.0%}",
                f"{ppo.taken_pct:.0%}",
                tag_cell,
            )
        con.print(pt)

    qa_rep = run_qa("rookie_mock", mock=mock_res, rosters=rosters)
    render_qa_footer(qa_rep, con)


# --- target ---------------------------------------------------------------

def _best_effort_board_for_target(draft_year: int) -> List[Prospect]:
    cli = _cli()
    store = ProspectStore(draft_year)
    if config_exists():
        try:
            cfg, sc = cli._load()
            league = sc.league(cfg.league_id) or {}
            rosters = cli._league_rosters(cfg, sc)
            num_teams = len(rosters) or cfg.format.num_teams
            _, default_rounds = cli._pick_window(sc, cfg, league, years=1)
            bundle = ProspectClient(store=store).fetch_raw(
                draft_year,
                source="auto",
                retries=False,
            )
            return build_prospect_board(
                fmt=cfg.format,
                num_teams=num_teams,
                rounds=default_rounds,
                source="auto",
                espn_raw=bundle.espn_raw,
                market_raw=bundle.market_raw,
                import_raw=bundle.import_raw,
                import_label=bundle.import_label,
            )
        except Exception:
            pass
    loaded = store.load_imported_board()
    if loaded is not None:
        return loaded[1]
    return []


@target_app.command(name="add")
@_guard
def target_add(
    name: str = typer.Argument(..., help="Prospect name (fuzzy-matched against active board)."),
    tag: str = typer.Option("target", "--tag", "-t", help="Priority tag: must, target, watch, or fade."),
    rank: Optional[int] = typer.Option(None, "--rank", "-r", help="Optional personal rank override."),
    note: str = typer.Option("", "--note", "-n", help="Scouting note."),
    pos: Optional[str] = typer.Option(None, "--pos", "-p", help="Optional position (QB/RB/WR/TE)."),
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
) -> None:
    """Add or update a prospect on your draft-class watchlist."""
    con = _console()
    priority = _validate_tag(tag)
    pos_clean = _validate_position(pos)
    if rank is not None and rank < 1:
        _fail("--rank must be >= 1.")

    draft_year, _ = _resolve_year_only(year)
    board_list = _best_effort_board_for_target(draft_year)
    store = ProspectStore(draft_year)
    saved = store.upsert_target(
        name,
        priority=priority,
        my_rank=rank,
        note=note,
        position=pos_clean,
        board=board_list,
    )
    details = [f"[{_TAG_STYLES[saved.priority]}]{saved.priority}[/]"]
    if saved.position:
        details.append(saved.position)
    if saved.my_rank is not None:
        details.append(f"MyRk #{saved.my_rank}")
    if saved.note:
        details.append(f'"{saved.note}"')
    con.print(f"[bold green]Saved target[/] ({draft_year}): [bold]{saved.name}[/] — " + " | ".join(details))


@target_app.command(name="remove")
@_guard
def target_remove(
    name: str = typer.Argument(..., help="Prospect name to remove from watchlist."),
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
) -> None:
    """Remove a prospect from your draft-class watchlist."""
    con = _console()
    draft_year, _ = _resolve_year_only(year)
    store = ProspectStore(draft_year)
    if store.remove_target(name):
        con.print(f"[green]Removed[/] '{name}' from {draft_year} targets.")
    else:
        con.print(f"[yellow]No target matching '{name}' in {draft_year} watchlist.[/]")


@target_app.command(name="list")
@_guard
def target_list(
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
) -> None:
    """List your watchlist targets with movement, simulated landing range, and pick reachability."""
    cli = _cli()
    con = _console()
    src_clean = _validate_source(source)
    draft_year, _ = _resolve_year_only(year)
    store = ProspectStore(draft_year)
    targets = store.load_targets()
    if not targets:
        con.print(f"[dim]No targets saved for {draft_year}. Add one with `ff class target add \"<name>\"`.[/]")
        return

    moves_by_key: Dict[str, StockMove] = {}
    reach_by_key: Dict[str, TargetReachability] = {}
    board_by_key: Dict[str, Prospect] = {}
    num_teams = 12
    warnings: List[str] = []

    if config_exists():
        try:
            cfg, sc, league, rosters, book, players_meta, valuations, traded_picks, _, default_rounds = _load_league_bundle(
                year=draft_year,
            )
            num_teams = len(rosters) or cfg.format.num_teams
            _, board_list, prior_snaps, warnings = _fetch_board_and_snapshots(
                draft_year=draft_year,
                fmt=cfg.format,
                num_teams=num_teams,
                rounds_n=default_rounds,
                source=src_clean,
                book=book,
                players_meta=players_meta,
            )
            board_by_key = {p.prospect_key: p for p in board_list}
            if board_list:
                moves = compute_stock_moves(board_list, prior_snaps, board_list[0].source)
                moves_by_key = {m.prospect_key: m for m in moves}
                mine = cli._pick_roster(rosters, None, cfg.user_id)
                if mine is not None:
                    mock_res, windows_map, _ = _run_league_mock(
                        cfg=cfg,
                        sc=sc,
                        league=league,
                        rosters=rosters,
                        book=book,
                        players_meta=players_meta,
                        valuations=valuations,
                        traded_picks=traded_picks,
                        board=board_list,
                        targets=targets,
                        draft_year=draft_year,
                        rounds_n=default_rounds,
                        sims=500,
                    )
                    my_val = next(v for v in valuations if v.roster_id == mine.roster_id)
                    my_standings = positional_standing(my_val, valuations, league.get("roster_positions") or [])
                    tw = windows_map.get(mine.roster_id)
                    win_label = tw.diagnosed if tw is not None else "BALANCED"
                    strat = build_class_strategy(
                        mock_res,
                        mine.roster_id,
                        win_label,
                        my_standings,
                        targets,
                        board_list,
                    )
                    reach_by_key = {tr.target.prospect_key: tr for tr in strat.target_reachability}
        except requests.exceptions.RequestException as exc:
            warnings.append(f"League/market data unavailable ({exc}); showing saved watchlist.")

    _print_warnings_and_empty(draft_year, warnings, empty_board=False)

    t = Table(title=f"Target Watchlist ({draft_year})")
    right_cols = {"MyRk", "Rk", "Reachable"}
    for col in ("Prospect", "Pos", "Tag", "MyRk", "Rk", "Move", "p10-p90", "Best Pick", "Reachable", "Note"):
        t.add_column(col, justify="right" if col in right_cols else "left")

    ordered_targets = sorted(
        targets,
        key=lambda tgt: (
            {"must": 0, "target": 1, "watch": 2, "fade": 3}.get(tgt.priority, 9),
            tgt.my_rank if tgt.my_rank is not None else sys.maxsize,
            board_by_key[tgt.prospect_key].class_rank
            if tgt.prospect_key in board_by_key and board_by_key[tgt.prospect_key].class_rank > 0
            else sys.maxsize,
            tgt.name.lower(),
        ),
    )

    for tgt in ordered_targets:
        tr = reach_by_key.get(tgt.prospect_key)
        p = board_by_key.get(tgt.prospect_key)
        rk = (
            str(tr.class_rank)
            if (tr is not None and tr.class_rank is not None)
            else (str(p.class_rank) if p is not None and p.class_rank > 0 else "-")
        )
        if tr is not None and tr.p10_pick is not None and tr.p90_pick is not None:
            rng = _format_pick_range(tr.p10_pick, tr.p90_pick, num_teams)
        else:
            rng = "-"
        best_pick = tr.best_owned_pick if (tr is not None and tr.best_owned_pick) else "-"
        reach_pct = (
            f"{tr.avail_at_best_pick:.0%}"
            if (tr is not None and tr.best_owned_pick)
            else "-"
        )
        t.add_row(
            tgt.name,
            tgt.position or (p.position if p is not None else "-"),
            f"[{_TAG_STYLES[tgt.priority]}]{tgt.priority.upper()}[/]",
            str(tgt.my_rank) if tgt.my_rank is not None else "-",
            rk,
            _format_move(moves_by_key.get(tgt.prospect_key)),
            rng,
            best_pick,
            reach_pct,
            tgt.note or "-",
        )
    con.print(t)


# --- risers ---------------------------------------------------------------

@class_app.command(name="risers")
@_guard
def risers(
    days: Optional[int] = typer.Option(None, "--days", "-d", help="Compare against snapshot closest to N days ago."),
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
) -> None:
    """Biggest rank risers, fallers, and new entrants against prior same-source snapshots."""
    cli = _cli()
    con = _console()
    src_clean = _validate_source(source)
    if days is not None and days < 0:
        _fail("--days must be >= 0.")

    cfg, sc = cli._load()
    league = sc.league(cfg.league_id) or {}
    rosters = cli._league_rosters(cfg, sc)
    seasons, rounds_n = cli._pick_window(sc, cfg, league, years=1)
    draft_year = int(year) if year is not None else int(seasons[0])

    book: Optional[ValueBook] = None
    players_meta: Optional[Dict[str, Any]] = None
    if src_clean in ("auto", "market"):
        try:
            book = cli._book(cfg, include_secondary=False)
            players_meta = sc.players()
        except requests.exceptions.RequestException:
            pass

    num_teams = len(rosters) or cfg.format.num_teams
    _, board_list, prior_snapshots, warnings = _fetch_board_and_snapshots(
        draft_year=draft_year,
        fmt=cfg.format,
        num_teams=num_teams,
        rounds_n=rounds_n,
        source=src_clean,
        book=book,
        players_meta=players_meta,
    )
    if not board_list:
        _print_warnings_and_empty(draft_year, warnings, empty_board=True)
        return
    _print_warnings_and_empty(draft_year, warnings, empty_board=False)

    active_source = board_list[0].source
    moves = compute_stock_moves(board_list, prior_snapshots, active_source, days=days)
    if not moves:
        con.print(
            f"[dim]No prior '{active_source}' snapshots found for {draft_year}. "
            "Today's snapshot is recorded — re-run later to track risers and fallers.[/]"
        )
        return

    up = sorted(
        (m for m in moves if not m.is_new and (m.rank_delta or 0) > 0),
        key=lambda m: (-(m.rank_delta or 0), m.current_rank),
    )
    down = sorted(
        (m for m in moves if not m.is_new and (m.rank_delta or 0) < 0),
        key=lambda m: (m.rank_delta or 0, m.current_rank),
    )
    new_entries = sorted((m for m in moves if m.is_new), key=lambda m: m.current_rank)

    if not up and not down and not new_entries:
        con.print(f"[dim]No rank changes detected for {draft_year} ({board_list[0].source_label}).[/]")
        return

    def _render_move_table(title: str, rows: Sequence[StockMove], *, new_mode: bool = False) -> None:
        if not rows:
            return
        tbl = Table(title=title)
        right = {"Curr Rk", "Prev Rk"}
        cols = ("Prospect", "Pos", "Curr Rk", "Status") if new_mode else ("Prospect", "Pos", "Curr Rk", "Prev Rk", "Move", "NFL Move")
        for c in cols:
            tbl.add_column(c, justify="right" if c in right else "left")
        for m in rows[:15]:
            if new_mode:
                tbl.add_row(m.name, m.position, str(m.current_rank), "[bold cyan]NEW[/]")
            else:
                nfl_str = (
                    f"+{m.nfl_rank_delta}"
                    if (m.nfl_rank_delta is not None and m.nfl_rank_delta > 0)
                    else (str(m.nfl_rank_delta) if m.nfl_rank_delta is not None and m.nfl_rank_delta < 0 else "-")
                )
                tbl.add_row(
                    m.name,
                    m.position,
                    str(m.current_rank),
                    str(m.previous_rank) if m.previous_rank is not None else "-",
                    _format_move(m),
                    nfl_str,
                )
        con.print(tbl)

    _render_move_table(f"Risers — {board_list[0].source_label} ({draft_year})", up)
    _render_move_table(f"Fallers — {board_list[0].source_label} ({draft_year})", down)
    _render_move_table(f"New Entrants — {board_list[0].source_label} ({draft_year})", new_entries, new_mode=True)


# --- import ---------------------------------------------------------------

@class_app.command(name="import")
@_guard
def import_board(
    file: Optional[Path] = typer.Argument(None, help="CSV or JSON rookie board file."),
    label: Optional[str] = typer.Option(None, "--label", help="Custom source label for the imported board."),
    clear: bool = typer.Option(False, "--clear", help="Clear the saved imported board for this class."),
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
) -> None:
    """Import or clear a custom CSV/JSON rookie draft board."""
    con = _console()
    draft_year, cfg = _resolve_year_only(year)
    store = ProspectStore(draft_year)

    if clear:
        if file is not None:
            _fail("cannot combine a file path with --clear.")
        if store.clear_imported_board():
            con.print(f"[green]Cleared[/] imported prospect board for {draft_year}.")
        else:
            con.print(f"[dim]No imported prospect board saved for {draft_year}.[/]")
        return

    if file is None:
        _fail("provide a CSV or JSON file path, or pass --clear.")
    if not file.exists():
        _fail(f"file not found: {file}")

    prospects, skipped = parse_board_file(file, draft_year, label=label)
    if not prospects:
        _fail(f"no valid QB/RB/WR/TE prospects found in {file} ({skipped} row(s) skipped).")

    source_label = label.strip() if label and label.strip() else prospects[0].source_label
    saved_path = store.save_imported_board(source_label, prospects)
    fmt = cfg.format if cfg is not None else Format()
    finalized = build_prospect_board(
        fmt=fmt,
        num_teams=fmt.num_teams,
        rounds=4,
        source="import",
        import_raw=prospects,
        import_label=source_label,
    )
    _record_board_snapshot(store, finalized, fmt)
    skipped_note = f" ({skipped} row(s) skipped)" if skipped else ""
    con.print(
        f"[bold green]Imported[/] {len(prospects)} prospects for {draft_year} "
        f"([cyan]{source_label}[/]){skipped_note}\nsaved: {saved_path}"
    )


# --- strategy -------------------------------------------------------------

@class_app.command(name="strategy")
@_guard
def strategy(
    year: Optional[int] = typer.Option(None, "--year", "-y", help="Draft class year."),
    source: str = typer.Option("auto", "--source", "-s", help="Board source: auto, espn, market, or import."),
    sims: int = typer.Option(1000, "--sims", help="Monte Carlo simulation trials."),
) -> None:
    """Combine your competitive window, positional holes, owned picks, targets, and tier cliffs."""
    cli = _cli()
    con = _console()
    src_clean = _validate_source(source)
    if sims < 1:
        _fail("--sims must be >= 1.")

    cfg, sc, league, rosters, book, players_meta, valuations, traded_picks, draft_year, default_rounds = _load_league_bundle(
        year=year,
    )
    if not cfg.user_id:
        _fail("your team is unknown. Re-run `ff setup <username>`.")

    mine = cli._pick_roster(rosters, None, cfg.user_id)
    if mine is None:
        _fail("could not find your roster in this league.")

    num_teams = len(rosters) or cfg.format.num_teams
    store, board_list, _, warnings = _fetch_board_and_snapshots(
        draft_year=draft_year,
        fmt=cfg.format,
        num_teams=num_teams,
        rounds_n=default_rounds,
        source=src_clean,
        book=book,
        players_meta=players_meta,
    )
    if not board_list:
        _print_warnings_and_empty(draft_year, warnings, empty_board=True)
        return
    _print_warnings_and_empty(draft_year, warnings, empty_board=False)

    targets = store.load_targets()
    mock_res, windows_map, order_basis = _run_league_mock(
        cfg=cfg,
        sc=sc,
        league=league,
        rosters=rosters,
        book=book,
        players_meta=players_meta,
        valuations=valuations,
        traded_picks=traded_picks,
        board=board_list,
        targets=targets,
        draft_year=draft_year,
        rounds_n=default_rounds,
        sims=sims,
    )

    my_val = next(v for v in valuations if v.roster_id == mine.roster_id)
    roster_positions = league.get("roster_positions") or []
    my_standings = positional_standing(my_val, valuations, roster_positions)
    tw = windows_map.get(mine.roster_id)
    win_label = (
        f"{tw.diagnosed} (target: {tw.effective_target})"
        if tw is not None
        else "BALANCED"
    )
    strat = build_class_strategy(
        mock_res,
        mine.roster_id,
        win_label,
        my_standings,
        targets,
        board_list,
    )

    holes_txt = ", ".join(strat.positional_holes) if strat.positional_holes else "None"
    con.print(
        Panel.fit(
            f"[bold]{mine.team_name}[/]   class: [bold]{strat.draft_year}[/]   "
            f"source: [cyan]{strat.source_label}[/]\n"
            f"Window: [bold]{strat.window_label}[/]   Positional Holes: [bold]{holes_txt}[/]\n"
            f"[dim]draft order basis: {order_basis} ({mock_res.sims:,} sims)[/]",
            title="Draft Class Strategy",
        )
    )

    if strat.owned_picks:
        _render_owned_picks_table("Owned Picks", strat.owned_picks, mock_res.num_teams)
    else:
        con.print(f"[yellow]No owned {strat.draft_year} picks in Rounds 1-{mock_res.rounds}.[/]")

    if strat.target_reachability:
        tt = Table(title="Watchlist Reachability")
        for col in ("Prospect", "Pos", "Tag", "Rk", "p10-p90", "Best Pick", "Avail", "Action"):
            tt.add_column(col, justify="right" if col in ("Rk", "Avail") else "left")
        for tr in strat.target_reachability:
            rng = (
                _format_pick_range(tr.p10_pick, tr.p90_pick, mock_res.num_teams)
                if (tr.p10_pick is not None and tr.p90_pick is not None)
                else "-"
            )
            tt.add_row(
                tr.target.name,
                tr.target.position or "-",
                f"[{_TAG_STYLES[tr.target.priority]}]{tr.target.priority.upper()}[/]",
                str(tr.class_rank) if tr.class_rank is not None else "-",
                rng,
                tr.best_owned_pick or "-",
                f"{tr.avail_at_best_pick:.0%}" if tr.best_owned_pick else "-",
                tr.action,
            )
        con.print(tt)
    else:
        con.print("[dim]No watchlist targets yet. Add targets with `ff class target add \"<name>\"`.[/]")

    if strat.tier_cliffs:
        con.print("[bold]Tier Cliffs Near Your Picks:[/]")
        for cliff in strat.tier_cliffs:
            con.print(f"  • {cliff}")
    else:
        con.print("[dim]No positional tier cliffs within ±2 picks of your owned slots.[/]")

    qa_rep = run_qa("rookie_mock", mock=mock_res, rosters=rosters)
    render_qa_footer(qa_rep, con)
