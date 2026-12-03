"""Offline unit tests for DecisionReview contracts, posture rollup, and QA validator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ff.analysis.lineup import optimal_lineup, projected_points
from ff.analysis.redteam import (
    EXPECTED_CHECK_IDS,
    LINEUP_CHECK_IDS,
    TRADE_CHECK_IDS,
    WAIVER_CHECK_IDS,
    compute_posture,
    review_lineup,
    review_trade,
    review_waiver,
)
from ff.analysis.trade import analyze_trade, offer_verdict
from ff.contracts import (
    Asset,
    DecisionReview,
    FabClaim,
    FeedStatus,
    Format,
    Lineup,
    LineupSlot,
    NewsFlag,
    NewsItem,
    NewsReview,
    OfferVerdict,
    PlayerNewsBrief,
    ReviewAction,
    ReviewFinding,
    ReviewSeverity,
    Roster,
    SeasonPhase,
    StandingProjection,
    TeamWindow,
)
from ff.contracts.models import WeeklyContext, WeeklyPlayer, WeeklyWaivers, WeeklyWaiverTarget
from ff.qa import run_qa
from ff.values import ValueBook


def test_compute_posture_rules():
    def _f(cid: str, sev: ReviewSeverity) -> ReviewFinding:
        return ReviewFinding(
            check_id=cid,
            dimension=cid,
            severity=sev,
            summary="s",
            evidence=["e"] if sev != "CLEAR" else [],
        )

    assert compute_posture([]) == "GO"
    assert compute_posture([_f("a", "CLEAR"), _f("b", "CLEAR")]) == "GO"
    assert compute_posture([_f("a", "WATCH"), _f("b", "CLEAR")]) == "CAUTION"
    assert compute_posture([_f("a", "WATCH"), _f("b", "WATCH")]) == "CAUTION"
    assert compute_posture([_f("a", "UNKNOWN"), _f("b", "CLEAR")]) == "CAUTION"
    assert compute_posture([_f("a", "UNKNOWN"), _f("b", "UNKNOWN")]) == "CAUTION"
    assert compute_posture([_f("a", "RISK"), _f("b", "CLEAR")]) == "CAUTION"
    assert compute_posture([_f("a", "RISK"), _f("b", "WATCH")]) == "CAUTION"
    assert compute_posture([_f("a", "RISK"), _f("b", "UNKNOWN")]) == "RETHINK"
    assert compute_posture([_f("a", "RISK"), _f("b", "RISK")]) == "RETHINK"
    assert compute_posture([_f("a", "BLOCKER"), _f("b", "CLEAR")]) == "BLOCKED"
    assert compute_posture([_f("a", "BLOCKER"), _f("b", "RISK"), _f("c", "RISK")]) == "BLOCKED"


def test_expected_check_id_tuples_match_spec():
    assert TRADE_CHECK_IDS == (
        "asset_resolution",
        "value_edge",
        "offer_realism",
        "strategy_window",
        "roster_impact",
        "pick_sensitivity",
        "news_injury",
    )
    assert WAIVER_CHECK_IDS == (
        "eligibility",
        "free_slot_check",
        "drop_opportunity_cost",
        "window_fit",
        "fab_calibration",
        "news_injury",
    )
    assert LINEUP_CHECK_IDS == (
        "starter_legality",
        "points_left_on_bench",
        "tossup_margins",
        "kickoff_flex_trap",
        "waiver_upgrade_check",
        "news_and_window_context",
    )
    assert EXPECTED_CHECK_IDS == {
        "trade": TRADE_CHECK_IDS,
        "waiver": WAIVER_CHECK_IDS,
        "lineup": LINEUP_CHECK_IDS,
    }


def test_validate_review_enforces_order_posture_evidence_and_data_gaps():
    findings = [
        ReviewFinding(check_id=cid, dimension=cid, severity="CLEAR", summary="ok", evidence=[])
        for cid in TRADE_CHECK_IDS
    ]
    good = DecisionReview(action="trade", subject="A -> B", posture="GO", findings=findings, data_gaps=[])
    assert run_qa("review", review=good).passed

    bad_order = good.model_copy(update={"findings": list(reversed(findings))})
    assert not run_qa("review", review=bad_order).passed

    bad_posture = good.model_copy(update={"posture": "CAUTION"})
    assert not run_qa("review", review=bad_posture).passed

    missing_ev = findings.copy()
    missing_ev[0] = ReviewFinding(
        check_id=TRADE_CHECK_IDS[0], dimension="d", severity="WATCH", summary="w", evidence=[]
    )
    assert not run_qa(
        "review",
        review=DecisionReview(action="trade", subject="s", posture="CAUTION", findings=missing_ev),
    ).passed

    unk_no_gap = findings.copy()
    unk_no_gap[0] = ReviewFinding(
        check_id=TRADE_CHECK_IDS[0], dimension="d", severity="UNKNOWN", summary="u", evidence=["missing"]
    )
    assert not run_qa(
        "review",
        review=DecisionReview(action="trade", subject="s", posture="CAUTION", findings=unk_no_gap, data_gaps=[]),
    ).passed

    unk_with_gap = DecisionReview(
        action="trade",
        subject="s",
        posture="CAUTION",
        findings=unk_no_gap,
        data_gaps=["Secondary market unavailable"],
    )
    assert run_qa("review", review=unk_with_gap).passed

    risk_with_gap = findings.copy()
    risk_with_gap[-1] = ReviewFinding(
        check_id=TRADE_CHECK_IDS[-1], dimension="News & Injury", severity="RISK", summary="Questionable", evidence=["Q"]
    )
    assert run_qa(
        "review",
        review=DecisionReview(
            action="trade",
            subject="s",
            posture="CAUTION",
            findings=risk_with_gap,
            data_gaps=["ESPN news feed degraded"],
        ),
    ).passed


def test_validate_review_supports_waiver_and_lineup_check_ids():
    for action in ("waiver", "lineup"):
        act: ReviewAction = action
        findings = [
            ReviewFinding(check_id=cid, dimension=cid, severity="CLEAR", summary="ok")
            for cid in EXPECTED_CHECK_IDS[act]
        ]
        review = DecisionReview(action=act, subject=f"{act} test", posture="GO", findings=findings)
        assert run_qa("review", review=review).passed

        incomplete = review.model_copy(update={"findings": findings[:-1]})
        assert not run_qa("review", review=incomplete).passed


_SF_SLOTS = ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
_AS_OF = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)


def _phase(kind: str = "in_season_peak") -> SeasonPhase:
    labels = {
        "in_season_peak": ("Peak In-Season (Oct-Nov)", "points_premium", 7, "regular"),
        "offseason_draft": ("Offseason Rookie Hype (Mar-May)", "picks_premium", None, "off"),
    }
    label, bias, wk, st = labels[kind]
    return SeasonPhase(phase=kind, label=label, liquidity_bias=bias, week=wk, season_type=st, summary=label)  # type: ignore[arg-type]


def _win(
    roster_id: int = 1,
    diagnosed: str = "CONTEND",
    effective_target: str = "contend",
    target_source: str = "auto",
    pivot_lean: Optional[str] = None,
    phase: Optional[SeasonPhase] = None,
) -> TeamWindow:
    return TeamWindow(
        roster_id=roster_id,
        team_name=f"Team {roster_id}",
        diagnosed=diagnosed,  # type: ignore[arg-type]
        effective_target=effective_target,  # type: ignore[arg-type]
        target_source=target_source,  # type: ignore[arg-type]
        pivot_lean=pivot_lean,  # type: ignore[arg-type]
        win_now_score=75.0 if diagnosed == "CONTEND" else 35.0,
        win_now_rank=2 if diagnosed == "CONTEND" else 9,
        future_score=60.0,
        future_rank=5,
        starter_win_now_value=25000,
        season_phase=phase or _phase(),
    )


def _player(
    pid: str,
    name: str,
    pos: str,
    value: int,
    *,
    secondary: Optional[int] = None,
    redraft: Optional[int] = None,
    age: float = 24.0,
    injury_status: Optional[str] = None,
    status: Optional[str] = "Active",
    depth_chart_order: int = 1,
) -> Asset:
    return Asset(
        id=pid,
        name=name,
        kind="player",
        position=pos,
        team="KC",
        age=age,
        value=value,
        secondary_value=value if secondary is None else secondary,
        redraft_value=value if redraft is None else redraft,
        injury_status=injury_status,
        status=status,
        depth_chart_order=depth_chart_order,
    )


def _base_book(extra_assets: Sequence[Asset] = (), secondary_source: Optional[str] = "dp") -> ValueBook:
    assets: List[Asset] = [
        _player("101", "Patrick Mahomes", "QB", 8000, secondary=8000, redraft=8000, age=29.0),
        _player("102", "Caleb Williams", "QB", 6000, secondary=6000, redraft=5500, age=24.0),
        _player("103", "Alpha WR", "WR", 5000, secondary=5000, redraft=5000, age=24.0),
        _player("104", "Beta WR", "WR", 5000, secondary=5000, redraft=5000, age=24.0),
        _player("105", "Gamma RB", "RB", 4000, secondary=4000, redraft=4000, age=24.0),
        _player("106", "Delta TE", "TE", 3000, secondary=3000, redraft=3000, age=25.0),
        _player("107", "Bench RB", "RB", 1200, secondary=1200, redraft=1200, age=25.0),
        _player("108", "Bench WR", "WR", 450, secondary=450, redraft=450, age=25.0),
        _player("109", "Deep Stash", "WR", 100, secondary=100, redraft=100, age=23.0),
        Asset(
            id="2027 1",
            name="2027 1st",
            kind="pick",
            position="PICK",
            value=3100,
            secondary_value=3100,
        ),
        Asset(
            id="2027 1 early",
            name="2027 1st (Early)",
            kind="pick",
            position="PICK",
            value=4500,
            secondary_value=4500,
        ),
        Asset(
            id="2027 1 mid",
            name="2027 1st (Mid)",
            kind="pick",
            position="PICK",
            value=3100,
            secondary_value=3100,
        ),
        Asset(
            id="2027 1 late",
            name="2027 1st (Late)",
            kind="pick",
            position="PICK",
            value=2200,
            secondary_value=2200,
        ),
    ]
    assets.extend(a.model_copy() for a in extra_assets)
    sec_map: Dict[str, int] = {}
    if secondary_source != "none":
        for a in assets:
            if a.secondary_value is not None:
                sec_map[a.id] = a.secondary_value
    return ValueBook(
        assets,
        fmt=Format(superflex=True, num_qbs=2, num_teams=12),
        secondary_source=secondary_source,
        secondary_label="DynastyProcess" if secondary_source == "dp" else ("KTC" if secondary_source == "ktc" else "None"),
        secondary_map=sec_map,
    )


def _clean_news(pids: Sequence[str], *, degraded: Sequence[str] = ()) -> NewsReview:
    feeds = [
        FeedStatus(provider="sleeper", ok="sleeper" not in degraded, item_count=1),
        FeedStatus(provider="espn", ok="espn" not in degraded, item_count=0 if "espn" in degraded else 1),
    ]
    briefs = [
        PlayerNewsBrief(player_id=pid, player_name=f"Player {pid}", feeds=feeds)
        for pid in pids
    ]
    return NewsReview(
        decision="trade",
        as_of=_AS_OF,
        briefs=briefs,
        degraded_feeds=list(degraded),
        warnings=[f"News feed(s) degraded or unreachable: {', '.join(degraded)}."] if degraded else [],
    )


def _base_roster(player_ids: Optional[List[str]] = None) -> Roster:
    pids = player_ids or ["101", "102", "103", "105", "106", "107", "108", "109"]
    return Roster(
        roster_id=1,
        owner_id="u1",
        team_name="My Team",
        player_ids=pids,
        starters=["101", "102", "103", "105", "106"],
    )


def _finding(review: DecisionReview, check_id: str) -> ReviewFinding:
    return next(f for f in review.findings if f.check_id == check_id)


def _run_trade_review(
    *,
    get_tokens: List[str],
    give_tokens: List[str],
    book: Optional[ValueBook] = None,
    my_roster: Optional[Roster] = None,
    my_window: Optional[TeamWindow] = None,
    partner_window: Optional[TeamWindow] = None,
    season_phase: Optional[SeasonPhase] = None,
    roster_positions: Sequence[str] = _SF_SLOTS,
    players_meta: Optional[Dict[str, Any]] = None,
    news_review: Optional[NewsReview] = None,
    league_settings: Optional[Dict[str, Any]] = None,
    standings: Optional[Sequence[StandingProjection]] = None,
    pick_attributions: Optional[Sequence[Tuple[str, int, Optional[str]]]] = None,
    fc_only: bool = False,
) -> DecisionReview:
    bk = book or _base_book()
    ev, _ = analyze_trade(
        get_tokens,
        give_tokens,
        bk,
        labels=("You get", "You give"),
        include_secondary=not fc_only,
        players_meta=players_meta,
    )
    verd = offer_verdict(ev, fc_only=fc_only)
    pids = [a.id for a in ev.side_a.assets + ev.side_b.assets if not a.is_pick]
    rev = review_trade(
        evaluation=ev,
        verdict=verd,
        book=bk,
        my_roster=my_roster,
        my_window=my_window,
        season_phase=season_phase or _phase(),
        roster_positions=roster_positions,
        players_meta=players_meta,
        news_review=news_review if news_review is not None else _clean_news(pids),
        partner_window=partner_window,
        league_settings=league_settings,
        standings=standings,
        pick_attributions=pick_attributions,
        fc_only=fc_only,
    )
    assert [f.check_id for f in rev.findings] == list(TRADE_CHECK_IDS)
    assert run_qa("review", review=rev).passed
    return rev


def test_review_trade_unresolved_or_empty_is_blocked() -> None:
    roster = _base_roster()
    meta = {pid: {"position": "WR", "status": "Active"} for pid in roster.player_ids}

    rev_unres = _run_trade_review(
        get_tokens=["Not A Real Player"],
        give_tokens=["Alpha WR"],
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_unres, "asset_resolution").severity == "BLOCKER"
    assert rev_unres.posture == "BLOCKED"

    rev_empty = _run_trade_review(
        get_tokens=[],
        give_tokens=["Alpha WR"],
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_empty, "asset_resolution").severity == "BLOCKER"
    assert rev_empty.posture == "BLOCKED"

    no_sec_book = _base_book(secondary_source="none")
    for a in no_sec_book.assets:
        a.secondary_value = None
    rev_no_sec = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=no_sec_book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        fc_only=False,
    )
    assert _finding(rev_no_sec, "asset_resolution").severity == "UNKNOWN"
    assert rev_no_sec.data_gaps


def test_review_trade_value_edge_branches() -> None:
    extra = [
        _player("201", "Consensus Loser", "WR", 3500, secondary=3500, redraft=3500),
        _player("202", "Single Market Loser", "WR", 4900, secondary=4000, redraft=4900),
        _player("203", "Arb Winner", "WR", 5600, secondary=4700, redraft=5600),
        _player("204", "Slight Loss", "WR", 4650, secondary=4650, redraft=4650),
    ]
    book = _base_book(extra)
    roster = _base_roster()
    meta = {a.id: {"position": a.position, "status": "Active"} for a in book.assets if not a.is_pick}

    # Consensus >20% loss -> BLOCKER
    rev_cons = _run_trade_review(
        get_tokens=["Consensus Loser"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_cons, "value_edge").severity == "BLOCKER"
    assert rev_cons.posture == "BLOCKED"

    # fc_only=True >20% FC loss -> BLOCKER
    rev_fc = _run_trade_review(
        get_tokens=["Consensus Loser"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        fc_only=True,
    )
    assert _finding(rev_fc, "value_edge").severity == "BLOCKER"
    assert rev_fc.posture == "BLOCKED"

    # >10% single-market loss (DP loses 20%, FC only loses 2%) -> RISK
    rev_single = _run_trade_review(
        get_tokens=["Single Market Loser"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_single, "value_edge").severity == "RISK"

    # Value Arbitrage (FC +10.7%, DP -6.0% -> Value Arbitrage; neither >10% loss) -> WATCH
    rev_arb = _run_trade_review(
        get_tokens=["Arb Winner"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_arb, "value_edge").severity == "WATCH"

    # 5-10% loss (4650 vs 5000 = 7.0% loss) -> WATCH
    rev_slight = _run_trade_review(
        get_tokens=["Slight Loss"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_slight, "value_edge").severity == "WATCH"

    # Even trade (5000 vs 5000) -> CLEAR
    rev_even = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_even, "value_edge").severity == "CLEAR"


def test_review_trade_offer_realism_and_partner_fit() -> None:
    extra = [
        _player("211", "Star WR", "WR", 6200, secondary=6200, redraft=6200),
        _player("212", "WinNow Vet", "WR", 5000, secondary=5000, redraft=6500, age=27.0),
        _player("213", "Youth Stash", "WR", 5000, secondary=5000, redraft=2500, age=21.0),
        _player("214", "Sec Skew", "WR", 5100, secondary=4200, redraft=5100),
        _player("215", "Offseason Vet", "WR", 4500, secondary=4500, redraft=5500, age=27.0),
        _player("216", "Overpay Target", "WR", 4200, secondary=4200, redraft=4200, age=24.0),
    ]
    book = _base_book(extra)
    roster = _base_roster()
    meta = {a.id: {"position": a.position, "status": "Active"} for a in book.assets if not a.is_pick}

    # Winning >10% (6200 vs 5000) -> RISK
    rev_win = _run_trade_review(
        get_tokens=["Star WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_win, "offer_realism").severity == "RISK"

    # Partner window MISMATCH on mirrored trade (CONTEND partner gives WinNow Vet 6500 redraft for Youth Stash 2500) -> RISK
    rev_partner_bad = _run_trade_review(
        get_tokens=["WinNow Vet"],
        give_tokens=["Youth Stash"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2, diagnosed="CONTEND", effective_target="contend"),
        players_meta=meta,
    )
    assert _finding(rev_partner_bad, "offer_realism").severity == "RISK"

    # partner_window=None -> WATCH
    rev_no_partner = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=None,
        players_meta=meta,
    )
    assert _finding(rev_no_partner, "offer_realism").severity == "WATCH"

    # Secondary-only FAIL (FC +2% pass, DP -16% fail) with aligned partner -> WATCH
    rev_sec_only = _run_trade_review(
        get_tokens=["Sec Skew"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_sec_only, "offer_realism").severity == "WATCH"

    # CANNOT_JUDGE -> UNKNOWN + data_gaps
    no_sec = _base_book(extra, secondary_source="none")
    for a in no_sec.assets:
        a.secondary_value = None
    rev_unk = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=no_sec,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_unk, "offer_realism").severity == "UNKNOWN"
    assert rev_unk.data_gaps

    # PASS + partner aligned -> CLEAR
    rev_ok = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_ok, "offer_realism").severity == "CLEAR"

    # Partner window HEADWIND (offseason_draft: partner receives rookie pick for healthy vet) -> RISK
    offseason = _phase("offseason_draft")
    rev_partner_headwind = _run_trade_review(
        get_tokens=["Offseason Vet"],
        give_tokens=["2027 1st (Early)"],
        book=book,
        my_roster=roster,
        my_window=_win(1, diagnosed="CONTEND", effective_target="contend", phase=offseason),
        partner_window=_win(2, diagnosed="REBUILD", effective_target="rebuild", phase=offseason),
        season_phase=offseason,
        players_meta=meta,
        pick_attributions=[("give", 1, "2027 1st (Early)")],
    )
    assert _finding(rev_partner_headwind, "offer_realism").severity == "RISK"

    # Overpaying >= 10% FC in partner's favor with aligned partner -> WATCH with non-contradictory summary
    rev_overpay = _run_trade_review(
        get_tokens=["Overpay Target"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    or_overpay = _finding(rev_overpay, "offer_realism")
    assert or_overpay.severity == "WATCH"
    assert "partner's favor" in or_overpay.summary.lower()
    assert "within threshold" not in or_overpay.summary.lower()

    rev_overpay_no_partner = _run_trade_review(
        get_tokens=["Overpay Target"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=None,
        players_meta=meta,
    )
    or_overpay_np = _finding(rev_overpay_no_partner, "offer_realism")
    assert or_overpay_np.severity == "WATCH"
    assert "partner's favor" in or_overpay_np.summary.lower()
    assert "within threshold" not in or_overpay_np.summary.lower()


def test_review_trade_strategy_window_branches() -> None:
    extra = [
        _player("221", "WinNow Vet", "WR", 5000, secondary=5000, redraft=6500, age=27.0),
        _player("222", "Youth Stash", "WR", 5000, secondary=5000, redraft=2500, age=21.0),
        _player("223", "Old RB", "RB", 5000, secondary=5000, redraft=5200, age=28.0),
        _player("224", "Prime WR", "WR", 5000, secondary=5000, redraft=5000, age=24.0),
    ]
    book = _base_book(extra)
    roster = _base_roster()
    meta = {a.id: {"position": a.position, "status": "Active"} for a in book.assets if not a.is_pick}

    # MISMATCH: contender sells WinNow Vet for Youth Stash -> RISK
    rev_mismatch = _run_trade_review(
        get_tokens=["Youth Stash"],
        give_tokens=["WinNow Vet"],
        book=book,
        my_roster=roster,
        my_window=_win(1, diagnosed="CONTEND", effective_target="contend"),
        partner_window=_win(2, diagnosed="REBUILD", effective_target="rebuild"),
        players_meta=meta,
    )
    assert _finding(rev_mismatch, "strategy_window").severity == "RISK"

    # HEADWIND: offseason_draft buying rookie picks for healthy vet -> RISK
    offseason = _phase("offseason_draft")
    rev_headwind = _run_trade_review(
        get_tokens=["2027 1st (Mid)"],
        give_tokens=["WinNow Vet"],
        book=book,
        my_roster=roster,
        my_window=_win(1, diagnosed="REBUILD", effective_target="rebuild", phase=offseason),
        partner_window=_win(2, diagnosed="CONTEND", effective_target="contend", phase=offseason),
        season_phase=offseason,
        players_meta=meta,
        pick_attributions=[("get", 2, "2027 1st (Mid)")],
    )
    assert _finding(rev_headwind, "strategy_window").severity == "RISK"

    # CAUTION: contender acquires age-28 RB -> WATCH
    rev_caution = _run_trade_review(
        get_tokens=["Old RB"],
        give_tokens=["Prime WR"],
        book=book,
        my_roster=roster,
        my_window=_win(1, diagnosed="CONTEND", effective_target="contend"),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_caution, "strategy_window").severity == "WATCH"

    # auto MIDDLE_TRAP on neutral lateral trade -> WATCH
    rev_mid_trap = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(
            1,
            diagnosed="MIDDLE_TRAP",
            effective_target="middle_trap",
            target_source="auto",
            pivot_lean="PIVOT_REBUILD",
        ),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_mid_trap, "strategy_window").severity == "WATCH"

    # my_window=None -> UNKNOWN + data_gaps
    rev_no_win = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=None,
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_no_win, "strategy_window").severity == "UNKNOWN"
    assert rev_no_win.data_gaps

    # Aligned: contender adds WinNow Vet for Youth Stash -> CLEAR
    rev_aligned = _run_trade_review(
        get_tokens=["WinNow Vet"],
        give_tokens=["Youth Stash"],
        book=book,
        my_roster=roster,
        my_window=_win(1, diagnosed="CONTEND", effective_target="contend"),
        partner_window=_win(2, diagnosed="REBUILD", effective_target="rebuild"),
        players_meta=meta,
    )
    assert _finding(rev_aligned, "strategy_window").severity == "CLEAR"


def test_review_trade_roster_impact_drop_tax_and_starter_hole() -> None:
    extra = [
        _player("231", "Package A", "WR", 2400, secondary=2400, redraft=2400),
        _player("232", "Package B", "WR", 2400, secondary=2400, redraft=2400),
        _player("233", "Cut 1200", "RB", 1200, secondary=1200, redraft=1200),
        _player("234", "Cut 450", "WR", 450, secondary=450, redraft=450),
        _player("235", "Cut 200", "WR", 200, secondary=200, redraft=200),
    ]
    book = _base_book(extra)
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]

    def _meta_for(pids: Sequence[str]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for a in book.assets:
            if not a.is_pick and a.id in pids:
                out[a.id] = {"position": a.position, "status": "Active", "age": a.age}
        return out

    # Full 8-man roster (0 open), lowest active bench is Cut 1200 -> 2-for-1 forces 1,200 FC cut -> RISK
    full_1200 = Roster(
        roster_id=1,
        team_name="Full 1200",
        player_ids=["101", "102", "103", "105", "106", "104", "231", "233"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_1200 = _run_trade_review(
        get_tokens=["Package A", "Package B"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=full_1200,
        my_window=_win(),
        partner_window=_win(2),
        roster_positions=slots_8,
        players_meta=_meta_for(full_1200.player_ids + ["231", "232"]),
    )
    assert _finding(rev_1200, "roster_impact").severity == "RISK"

    # Full 8-man roster (0 open), lowest active bench is Cut 450 -> 2-for-1 forces 450 FC cut -> WATCH
    full_450 = Roster(
        roster_id=1,
        team_name="Full 450",
        player_ids=["101", "102", "103", "105", "106", "104", "233", "234"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_450 = _run_trade_review(
        get_tokens=["Package A", "Package B"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=full_450,
        my_window=_win(),
        partner_window=_win(2),
        roster_positions=slots_8,
        players_meta=_meta_for(full_450.player_ids + ["231", "232"]),
    )
    assert _finding(rev_450, "roster_impact").severity == "WATCH"

    # Sending away QB leaving <2 healthy QBs in Superflex -> RISK
    sf_two_qb = Roster(
        roster_id=1,
        team_name="Two QBs",
        player_ids=["101", "102", "103", "105", "106", "234"],
        starters=["101", "102", "103", "105", "106"],
    )
    rev_qb_hole = _run_trade_review(
        get_tokens=["Alpha WR"],
        give_tokens=["Caleb Williams"],
        book=book,
        my_roster=sf_two_qb,
        my_window=_win(),
        partner_window=_win(2),
        roster_positions=slots_8,
        players_meta=_meta_for(sf_two_qb.player_ids),
    )
    assert _finding(rev_qb_hole, "roster_impact").severity == "RISK"

    # Open spot (7 players on 8-slot roster -> active_open == 1) -> CLEAR
    open_spot_roster = Roster(
        roster_id=1,
        team_name="Open Spot",
        player_ids=["101", "102", "103", "105", "106", "104", "233"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_open = _run_trade_review(
        get_tokens=["Package A", "Package B"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=open_spot_roster,
        my_window=_win(),
        partner_window=_win(2),
        roster_positions=slots_8,
        players_meta=_meta_for(open_spot_roster.player_ids + ["231", "232"]),
    )
    assert _finding(rev_open, "roster_impact").severity == "CLEAR"

    # Low-value forced drop (200 FC) wipes out small positive trade gain (+147 FC) -> RISK
    wipe_book = _base_book(extra + [_player("236", "Trade Vet", "WR", 3900, secondary=3900, redraft=3900)])
    full_wipe = Roster(
        roster_id=1,
        team_name="Full Wipe",
        player_ids=["101", "102", "103", "105", "106", "236", "233", "235"],
        starters=["101", "102", "103", "105", "106", "236"],
    )
    rev_wipe = _run_trade_review(
        get_tokens=["Package A", "Package B"],
        give_tokens=["Trade Vet"],
        book=wipe_book,
        my_roster=full_wipe,
        my_window=_win(),
        partner_window=_win(2),
        roster_positions=slots_8,
        players_meta=_meta_for(full_wipe.player_ids + ["231", "232"]) | {"236": {"position": "WR", "status": "Active", "age": 25.0}},
    )
    assert _finding(rev_wipe, "roster_impact").severity == "RISK"

    # Full 8-man roster with an IR-eligible active player + open IR slot absorbs 2-for-1 -> CLEAR
    ir_meta = _meta_for(full_1200.player_ids + ["231", "232"])
    ir_meta["233"] = {"position": "RB", "status": "Injured Reserve", "injury_status": "IR", "age": 25.0}
    rev_ir_room = _run_trade_review(
        get_tokens=["Package A", "Package B"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=full_1200,
        my_window=_win(),
        partner_window=_win(2),
        roster_positions=slots_8,
        players_meta=ir_meta,
        league_settings={"reserve_slots": 1},
    )
    assert _finding(rev_ir_room, "roster_impact").severity == "CLEAR"


def test_review_trade_pick_sensitivity_bubble_flip_and_generic() -> None:
    extra = [
        _player("241", "Bubble Anchor", "WR", 4150, secondary=4150, redraft=4150),
        _player("242", "Mid Anchor", "WR", 3100, secondary=3100, redraft=3100),
        _player("244", "High Anchor", "WR", 11000, secondary=11000, redraft=11000),
        Asset(id="2027 2 early", name="2027 2nd (Early)", kind="pick", position="PICK", value=1900, secondary_value=1900),
        Asset(id="2027 2 mid", name="2027 2nd (Mid)", kind="pick", position="PICK", value=1550, secondary_value=1550),
        Asset(id="2027 2 late", name="2027 2nd (Late)", kind="pick", position="PICK", value=1200, secondary_value=1200),
    ]
    book = _base_book(extra)
    roster = _base_roster()
    meta = {a.id: {"position": a.position, "status": "Active"} for a in book.assets if not a.is_pick}

    # 1) No picks -> CLEAR (evidence=[])
    rev_no_picks = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    ps_no_picks = _finding(rev_no_picks, "pick_sensitivity")
    assert ps_no_picks.severity == "CLEAR"
    assert ps_no_picks.evidence == []

    # 2) Generic unattributed "2027 1st" -> WATCH
    rev_generic = _run_trade_review(
        get_tokens=["2027 1st"],
        give_tokens=["Mid Anchor"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_generic, "pick_sensitivity").severity == "WATCH"

    # 3) Bubble original owner (playoff_odds=0.50): get 2027 1st (Early) [4500] vs Bubble Anchor [4150]
    #    Before: +350 (+7.8% win). Adverse shift Early->Mid [3100] flips to 3100 - 4150 = -1050 (-25.3% loss!) -> RISK
    bubble_standings = [
        StandingProjection(
            roster_id=2,
            team_name="Bubble Team",
            exp_wins=7.0,
            playoff_odds=0.50,
            draft_slot=6.5,
            slot_odds={4: 0.25, 6: 0.50, 9: 0.25},
        ),
        StandingProjection(
            roster_id=3,
            team_name="Lock Team",
            exp_wins=11.0,
            playoff_odds=0.95,
            draft_slot=11.0,
            slot_odds={10: 0.30, 11: 0.50, 12: 0.20},
        ),
    ]
    rev_flip = _run_trade_review(
        get_tokens=["2027 1st (Early)"],
        give_tokens=["Bubble Anchor"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        standings=bubble_standings,
        pick_attributions=[("get", 2, "2027 1st (Early)")],
    )
    assert _finding(rev_flip, "pick_sensitivity").severity == "RISK"

    # 4) Bubble >=500 FC swing without >10% flip: Early 1st [4500] + Patrick Mahomes [8000] + adj vs High Anchor [11800]
    #    Swing is 1400 >= 500, stressed loss stays <= 10% -> WATCH
    rev_watch_swing = _run_trade_review(
        get_tokens=["2027 1st (Early)", "Patrick Mahomes"],
        give_tokens=["High Anchor"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        standings=bubble_standings,
        pick_attributions=[("get", 2, "2027 1st (Early)")],
    )
    assert _finding(rev_watch_swing, "pick_sensitivity").severity == "WATCH"

    # 5) Bubble shift < 500 FC without flipping (>10% loss): 2027 2nd (Early) [1900] -> Mid [1550] vs Flex WR [1650]
    #    Before: +250, After: -100 (-6.1% <= 10%), Swing: 350 < 500 -> CLEAR
    small_book = _base_book(
        [_player("243", "Flex WR", "WR", 1650, secondary=1650, redraft=1650)] + extra
    )
    rev_small_swing = _run_trade_review(
        get_tokens=["2027 2nd (Early)"],
        give_tokens=["Flex WR"],
        book=small_book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta | {"243": {"position": "WR", "status": "Active"}},
        standings=bubble_standings,
        pick_attributions=[("get", 2, "2027 2nd (Early)")],
    )
    assert _finding(rev_small_swing, "pick_sensitivity").severity == "CLEAR"

    # 6) Outgoing bubble pick via slot spread >=4 (playoff_odds=0.10, slot_odds spanning 1..5):
    #    give 2027 1st (Late) [2200] vs Flex WR [2150] -> before: -50 (-2.3%), Late->Mid [3100] -> -950 (-30.6% loss!) -> RISK
    spread_standings = [
        StandingProjection(
            roster_id=4,
            team_name="Volatile Team",
            exp_wins=4.5,
            playoff_odds=0.10,
            draft_slot=3.0,
            slot_odds={1: 0.40, 5: 0.60},
        )
    ]
    out_book = _base_book([_player("245", "Slot Anchor", "WR", 2150, secondary=2150, redraft=2150)] + extra)
    rev_outgoing_bubble = _run_trade_review(
        get_tokens=["Slot Anchor"],
        give_tokens=["2027 1st (Late)"],
        book=out_book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta | {"245": {"position": "WR", "status": "Active"}},
        standings=spread_standings,
        pick_attributions=[("give", 4, "2027 1st (Late)")],
    )
    assert _finding(rev_outgoing_bubble, "pick_sensitivity").severity == "RISK"

    # 7) Mixed unattributed generic + attributed exact same-round picks:
    #    First pick ("2027 1st") must NOT steal Lock Team's ("2027 1st (Early)") attribution -> generic pick flagged WATCH
    rev_mixed_generic = _run_trade_review(
        get_tokens=["2027 1st", "2027 1st (Early)"],
        give_tokens=["Patrick Mahomes"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        standings=bubble_standings,
        pick_attributions=[("get", 3, "2027 1st (Early)")],
    )
    ps_mixed = _finding(rev_mixed_generic, "pick_sensitivity")
    assert ps_mixed.severity == "WATCH"
    assert any("unattributed generic pick" in ev for ev in ps_mixed.evidence)

    # 8) Mixed unattributed Late + attributed bubble Early same-round picks:
    #    First pick ("2027 1st (Late)") must NOT steal Bubble Team's ("2027 1st (Early)") attribution -> RISK flip!
    rev_mixed_late_early = _run_trade_review(
        get_tokens=["2027 1st (Late)", "2027 1st (Early)"],
        give_tokens=["Caleb Williams"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        standings=bubble_standings,
        pick_attributions=[("get", 2, "2027 1st (Early)")],
    )
    assert _finding(rev_mixed_late_early, "pick_sensitivity").severity == "RISK"


def test_review_trade_news_injury_and_degraded_feed_precedence() -> None:
    extra = [
        _player("251", "Hurt Star", "WR", 5000, secondary=5000, redraft=5000, injury_status="Out"),
        _player("252", "Q WR", "WR", 5000, secondary=5000, redraft=5000, injury_status="Questionable"),
    ]
    book = _base_book(extra)
    roster = _base_roster()
    meta = {
        "103": {"position": "WR", "status": "Active"},
        "104": {"position": "WR", "status": "Active"},
        "251": {"position": "WR", "status": "Active", "injury_status": "Out"},
        "252": {"position": "WR", "status": "Active", "injury_status": "Questionable"},
    }

    high_flag = NewsFlag(
        code="INJURY",
        severity="high",
        label="Injury (High)",
        reason="Matched keyword(s): ruled out",
        headline="Hurt Star ruled out with hamstring injury",
        published_date="2026-10-15",
        keywords=["ruled out"],
    )
    med_flag = NewsFlag(
        code="INJURY",
        severity="medium",
        label="Injury (Monitor)",
        reason="Matched keyword(s): questionable",
        headline="Q WR questionable for Sunday",
        published_date="2026-10-15",
        keywords=["questionable"],
    )
    degraded_feeds = [
        FeedStatus(provider="sleeper", ok=True, item_count=1),
        FeedStatus(provider="espn", ok=False, error="timeout"),
    ]

    # Incoming high INJURY / Out -> RISK even when feed is degraded (data_gaps non-empty)
    news_risk_degraded = NewsReview(
        decision="trade",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="251",
                player_name="Hurt Star",
                injury_status="Out",
                items=[NewsItem(title="Hurt Star ruled out with hamstring injury", source="Sleeper")],
                flags=[high_flag],
                feeds=degraded_feeds,
            ),
            PlayerNewsBrief(player_id="103", player_name="Alpha WR", feeds=degraded_feeds),
        ],
        degraded_feeds=["espn"],
        warnings=["News feed(s) degraded or unreachable: espn. Showing available sources."],
    )
    rev_risk = _run_trade_review(
        get_tokens=["Hurt Star"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(1, diagnosed="REBUILD", effective_target="rebuild"),
        partner_window=_win(2),
        players_meta=meta,
        news_review=news_risk_degraded,
    )
    ni_risk = _finding(rev_risk, "news_injury")
    assert ni_risk.severity == "RISK"
    assert any("REBUILD" in ev for ev in ni_risk.evidence)
    assert rev_risk.data_gaps

    # Medium flag / Questionable -> WATCH
    news_watch = NewsReview(
        decision="trade",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="252",
                player_name="Q WR",
                injury_status="Questionable",
                items=[NewsItem(title="Q WR questionable for Sunday", source="Sleeper")],
                flags=[med_flag],
                feeds=[FeedStatus(provider="sleeper", ok=True, item_count=1)],
            ),
            PlayerNewsBrief(
                player_id="103",
                player_name="Alpha WR",
                feeds=[FeedStatus(provider="sleeper", ok=True, item_count=1)],
            ),
        ],
    )
    rev_watch = _run_trade_review(
        get_tokens=["Q WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        news_review=news_watch,
    )
    assert _finding(rev_watch, "news_injury").severity == "WATCH"

    # Degraded feed with no flags -> UNKNOWN + data_gaps
    rev_degraded = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
        news_review=_clean_news(["104", "103"], degraded=["espn"]),
    )
    assert _finding(rev_degraded, "news_injury").severity == "UNKNOWN"
    assert rev_degraded.data_gaps

    # Identical inputs run twice produce byte-for-byte identical model_dump_json()
    rev_a = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    rev_b = _run_trade_review(
        get_tokens=["Beta WR"],
        give_tokens=["Alpha WR"],
        book=book,
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert rev_a.model_dump_json() == rev_b.model_dump_json()


def _waiver_claims() -> List[FabClaim]:
    return [
        FabClaim(player_id="901", roster_id=2, week=1, bid=10, runner_up=6, bidders=2),
        FabClaim(player_id="902", roster_id=3, week=2, bid=15, runner_up=12, bidders=3),
        FabClaim(player_id="903", roster_id=4, week=3, bid=20, runner_up=18, bidders=2),
        FabClaim(player_id="904", roster_id=5, week=4, bid=2, runner_up=None, bidders=1),
    ]


def _run_waiver_review(
    *,
    add_token: str,
    drop_token: Optional[str] = None,
    bid: Optional[int] = 10,
    target_roster: Optional[Roster] = None,
    rosters: Optional[Sequence[Roster]] = None,
    book: Optional[ValueBook] = None,
    players_meta: Optional[Dict[str, Any]] = None,
    roster_positions: Sequence[str] = _SF_SLOTS,
    league_settings: Optional[Dict[str, Any]] = None,
    my_window: Optional[TeamWindow] = None,
    news_review: Optional[NewsReview] = None,
    fab_claims: Optional[Sequence[FabClaim]] = None,
    trending_ids: Optional[Set[str]] = None,
    projections: Optional[Dict[str, Dict[str, Any]]] = None,
    scoring: Optional[Dict[str, Any]] = None,
) -> DecisionReview:
    bk = book or _base_book()
    mine = target_roster or _base_roster()
    all_rosters = list(rosters) if rosters is not None else [mine]
    settings = {"waiver_type": 2, "waiver_budget": 100} if league_settings is None else league_settings
    claims = list(_waiver_claims()) if fab_claims is None else list(fab_claims)
    news = news_review if news_review is not None else _clean_news([])
    rev = review_waiver(
        add_token=add_token,
        drop_token=drop_token,
        bid=bid,
        target_roster=mine,
        rosters=all_rosters,
        book=bk,
        players_meta=players_meta,
        roster_positions=roster_positions,
        league_settings=settings,
        my_window=my_window,
        news_review=news,
        fab_claims=claims,
        trending_ids=trending_ids,
        projections=projections,
        scoring=scoring,
    )
    assert rev.action == "waiver"
    assert [f.check_id for f in rev.findings] == list(WAIVER_CHECK_IDS)
    assert run_qa("review", review=rev).passed
    return rev


def test_review_waiver_eligibility_blockers() -> None:
    extra = [
        _player("301", "Free Agent WR", "WR", 600, secondary=600, redraft=600),
        _player("302", "Other Team RB", "RB", 600, secondary=600, redraft=600),
        _player("303", "Taxi Rookie", "WR", 300, secondary=300, redraft=100, age=21.0),
        _player("304", "IR Vet", "RB", 500, secondary=500, redraft=0, injury_status="IR", status="Injured Reserve"),
    ]
    book = _base_book(extra)
    meta = {
        a.id: {
            "full_name": a.name,
            "position": a.position,
            "status": a.status or "Active",
            "injury_status": a.injury_status,
            "age": a.age,
            "years_exp": 0 if a.id == "303" else 3,
        }
        for a in book.assets
        if not a.is_pick
    }
    meta["999"] = {
        "full_name": "Unvalued Sleeper",
        "position": "WR",
        "status": "Active",
        "age": 22.0,
        "years_exp": 0,
        "team": "KC",
    }
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
    full_roster = Roster(
        roster_id=1,
        team_name="My Team",
        player_ids=["101", "102", "103", "105", "106", "107", "108", "109", "303", "304"],
        starters=["101", "102", "103", "105", "106", "107"],
        taxi=["303"],
        reserve=["304"],
    )
    other_roster = Roster(
        roster_id=2,
        team_name="Rival Team",
        player_ids=["302"],
        starters=["302"],
    )
    rosters = [full_roster, other_roster]
    settings = {"waiver_type": 2, "waiver_budget": 100, "taxi_slots": 1, "reserve_slots": 1}

    # 1) Unresolved --add
    rev_unres_add = _run_waiver_review(
        add_token="Nonexistent Player",
        drop_token="Deep Stash",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_unres_add, "eligibility").severity == "BLOCKER"
    assert rev_unres_add.posture == "BLOCKED"

    # 2) Already rostered --add
    rev_rostered_add = _run_waiver_review(
        add_token="Other Team RB",
        drop_token="Deep Stash",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_rostered_add, "eligibility").severity == "BLOCKER"
    assert rev_rostered_add.posture == "BLOCKED"

    # 3) Non-owned --drop
    rev_non_owned_drop = _run_waiver_review(
        add_token="Free Agent WR",
        drop_token="Other Team RB",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_non_owned_drop, "eligibility").severity == "BLOCKER"
    assert rev_non_owned_drop.posture == "BLOCKED"

    # 4) Dropping taxi player when active_open <= 0
    rev_taxi_drop = _run_waiver_review(
        add_token="Free Agent WR",
        drop_token="Taxi Rookie",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_taxi_drop, "eligibility").severity == "BLOCKER"
    assert rev_taxi_drop.posture == "BLOCKED"

    # 5) Dropping reserve/IR player when active_open <= 0
    rev_ir_drop = _run_waiver_review(
        add_token="Free Agent WR",
        drop_token="IR Vet",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_ir_drop, "eligibility").severity == "BLOCKER"
    assert rev_ir_drop.posture == "BLOCKED"

    # 6) Full roster with omitted --drop and zero IR/taxi moves
    rev_no_drop = _run_waiver_review(
        add_token="Free Agent WR",
        drop_token=None,
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_no_drop, "eligibility").severity == "BLOCKER"
    assert rev_no_drop.posture == "BLOCKED"

    # 7) Unvalued Sleeper player in meta resolves cleanly -> eligibility CLEAR
    rev_unvalued = _run_waiver_review(
        add_token="Unvalued Sleeper",
        drop_token="Deep Stash",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_unvalued, "eligibility").severity == "CLEAR"

    # 8) Draft pick token cannot be added on waivers -> BLOCKER
    rev_pick = _run_waiver_review(
        add_token="2027 1st",
        drop_token="Deep Stash",
        target_roster=full_roster,
        rosters=rosters,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings=settings,
        my_window=_win(),
    )
    assert _finding(rev_pick, "eligibility").severity == "BLOCKER"
    assert rev_pick.posture == "BLOCKED"


def test_review_waiver_free_slot_check() -> None:
    extra = [
        _player("311", "FA Target", "WR", 600, secondary=600, redraft=600),
        _player("312", "Cut 400", "WR", 400, secondary=400, redraft=400),
        _player("313", "Cut 100", "WR", 100, secondary=100, redraft=100),
        _player("314", "IR Stash", "RB", 800, secondary=800, redraft=0, injury_status="IR", status="Injured Reserve"),
        _player("315", "Taxi Stash", "WR", 500, secondary=500, redraft=200, age=21.0),
    ]
    book = _base_book(extra)
    meta = {
        a.id: {
            "full_name": a.name,
            "position": a.position,
            "status": a.status or "Active",
            "injury_status": a.injury_status,
            "age": a.age,
            "years_exp": 0 if a.id == "315" else 3,
        }
        for a in book.assets
        if not a.is_pick
    }
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]

    # 1) Open active slot + dropping 400 FC -> RISK
    open_roster = Roster(
        roster_id=1,
        team_name="Open Slot",
        player_ids=["101", "102", "103", "105", "106", "312", "313"],
        starters=["101", "102", "103", "105", "106"],
    )
    rev_open_400 = _run_waiver_review(
        add_token="FA Target",
        drop_token="Cut 400",
        target_roster=open_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_open_400, "free_slot_check").severity == "RISK"

    # 2) Full active roster with open IR move + dropping 400 FC -> RISK
    full_with_ir = Roster(
        roster_id=1,
        team_name="IR Open",
        player_ids=["101", "102", "103", "105", "106", "107", "312", "314"],
        starters=["101", "102", "103", "105", "106", "107"],
    )
    rev_ir_400 = _run_waiver_review(
        add_token="FA Target",
        drop_token="Cut 400",
        target_roster=full_with_ir,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings={"waiver_type": 2, "waiver_budget": 100, "reserve_slots": 1},
        my_window=_win(),
    )
    assert _finding(rev_ir_400, "free_slot_check").severity == "RISK"

    # 3) Full active roster with open Taxi move + dropping 400 FC -> RISK
    full_with_taxi = Roster(
        roster_id=1,
        team_name="Taxi Open",
        player_ids=["101", "102", "103", "105", "106", "107", "312", "315"],
        starters=["101", "102", "103", "105", "106", "107"],
    )
    rev_taxi_400 = _run_waiver_review(
        add_token="FA Target",
        drop_token="Cut 400",
        target_roster=full_with_taxi,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings={"waiver_type": 2, "waiver_budget": 100, "taxi_slots": 1},
        my_window=_win(),
    )
    assert _finding(rev_taxi_400, "free_slot_check").severity == "RISK"

    # 4) Open active slot + dropping 100 FC bench player -> WATCH
    rev_open_100 = _run_waiver_review(
        add_token="FA Target",
        drop_token="Cut 100",
        target_roster=open_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_open_100, "free_slot_check").severity == "WATCH"

    # 5) Omitting --drop when IR or open slot exists -> CLEAR
    rev_omit_open = _run_waiver_review(
        add_token="FA Target",
        drop_token=None,
        target_roster=open_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_omit_open, "free_slot_check").severity == "CLEAR"

    rev_omit_ir = _run_waiver_review(
        add_token="FA Target",
        drop_token=None,
        target_roster=full_with_ir,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings={"waiver_type": 2, "waiver_budget": 100, "reserve_slots": 1},
        my_window=_win(),
    )
    assert _finding(rev_omit_ir, "eligibility").severity == "CLEAR"
    assert _finding(rev_omit_ir, "free_slot_check").severity == "CLEAR"

    # 6) Dropping an active weekly starter (< 300 FC) when open slot exists -> RISK
    starter_low = Roster(
        roster_id=1,
        team_name="Low Starter",
        player_ids=["101", "102", "103", "105", "106", "313", "312"],
        starters=["101", "102", "103", "105", "106", "313"],
    )
    rev_low_starter = _run_waiver_review(
        add_token="FA Target",
        drop_token="Cut 100",
        target_roster=starter_low,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_low_starter, "free_slot_check").severity == "RISK"

    # 7) Full active roster with zero IR/taxi moves and dropping 400 FC -> CLEAR
    full_no_free = Roster(
        roster_id=1,
        team_name="Full No Free",
        player_ids=["101", "102", "103", "105", "106", "104", "107", "312"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_no_free = _run_waiver_review(
        add_token="FA Target",
        drop_token="Cut 400",
        target_roster=full_no_free,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_no_free, "free_slot_check").severity == "CLEAR"


def test_review_waiver_drop_opportunity_cost() -> None:
    extra = [
        _player("321", "High Cut", "WR", 900, secondary=900, redraft=900),
        _player("322", "Mid Cut", "WR", 450, secondary=450, redraft=450),
        _player("323", "Low Add", "WR", 200, secondary=200, redraft=200),
        _player("324", "WinNow Add", "WR", 200, secondary=200, redraft=800),
        _player("325", "Good Add", "WR", 1200, secondary=1200, redraft=1200),
        _player("326", "Thin QB2", "QB", 400, secondary=400, redraft=400),
        _player("327", "Zero Stash", "WR", 0, secondary=0, redraft=0),
        _player("328", "Zero Cut", "WR", 0, secondary=0, redraft=0),
    ]
    book = _base_book(extra)
    meta = {
        a.id: {"full_name": a.name, "position": a.position, "status": "Active", "age": a.age}
        for a in book.assets
        if not a.is_pick
    }
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
    full_roster = Roster(
        roster_id=1,
        team_name="Full",
        player_ids=["101", "102", "103", "105", "106", "104", "321", "322"],
        starters=["101", "102", "103", "105", "106", "104"],
    )

    # 1) Net dynasty loss > 500 FC without weekly starter upgrade -> RISK
    rev_loss_500 = _run_waiver_review(
        add_token="Low Add",
        drop_token="High Cut",
        target_roster=full_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_loss_500, "drop_opportunity_cost").severity == "RISK"

    # 2) Net dynasty loss > 500 FC WITH weekly starter upgrade -> CLEAR
    scoring = {"rec": 1.0, "rec_yd": 0.1, "rush_yd": 0.1, "pass_yd": 0.04}
    projections = {
        "101": {"pass_yd": 250.0},
        "102": {"pass_yd": 220.0},
        "103": {"rec": 6.0, "rec_yd": 90.0},
        "104": {"rec": 5.0, "rec_yd": 70.0},
        "105": {"rush_yd": 80.0},
        "106": {"rec": 4.0, "rec_yd": 50.0},
        "321": {"rec": 2.0, "rec_yd": 20.0},
        "322": {"rec": 1.0, "rec_yd": 10.0},
        "324": {"rec": 7.0, "rec_yd": 95.0},
    }
    rev_starter_gain = _run_waiver_review(
        add_token="WinNow Add",
        drop_token="High Cut",
        target_roster=full_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        projections=projections,
        scoring=scoring,
    )
    assert _finding(rev_starter_gain, "drop_opportunity_cost").severity == "CLEAR"

    # 3) Dropping an optimal starter -> RISK (even if add is worth more)
    rev_drop_starter = _run_waiver_review(
        add_token="Good Add",
        drop_token="Beta WR",
        target_roster=full_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        projections=projections,
        scoring=scoring,
    )
    assert _finding(rev_drop_starter, "drop_opportunity_cost").severity == "RISK"

    # 4) Dropping dedicated position below starting slots (QB in SF -> 1 QB left when 2 needed) -> RISK
    qb_thin_roster = Roster(
        roster_id=1,
        team_name="Two QBs",
        player_ids=["101", "326", "103", "105", "106", "104", "322", "328"],
        starters=["101", "103", "105", "106", "104", "326"],
    )
    rev_pos_hole = _run_waiver_review(
        add_token="Good Add",
        drop_token="Thin QB2",
        target_roster=qb_thin_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_pos_hole, "drop_opportunity_cost").severity == "RISK"

    # 5) Net dynasty loss 100-500 FC (450 - 200 = 250 loss) -> WATCH
    rev_mid_loss = _run_waiver_review(
        add_token="Low Add",
        drop_token="Mid Cut",
        target_roster=full_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_mid_loss, "drop_opportunity_cost").severity == "WATCH"

    # 6) 0 FC speculative add -> WATCH
    zero_roster = Roster(
        roster_id=1,
        team_name="Zero",
        player_ids=["101", "102", "103", "105", "106", "104", "322", "328"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_zero_add = _run_waiver_review(
        add_token="Zero Stash",
        drop_token="Zero Cut",
        target_roster=zero_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_zero_add, "drop_opportunity_cost").severity == "WATCH"

    # 7) Net upgrade (+750 FC) -> CLEAR
    rev_net_upgrade = _run_waiver_review(
        add_token="Good Add",
        drop_token="Mid Cut",
        target_roster=full_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_net_upgrade, "drop_opportunity_cost").severity == "CLEAR"

    # 8) Minimal cut cost (<= 100 FC loss: 200 vs 300 = 100 loss) -> CLEAR
    small_extra = extra + [_player("329", "Cut 300", "WR", 300, secondary=300, redraft=300)]
    small_book = _base_book(small_extra)
    small_meta = meta | {"329": {"full_name": "Cut 300", "position": "WR", "status": "Active", "age": 24.0}}
    small_roster = Roster(
        roster_id=1,
        team_name="Small Loss",
        player_ids=["101", "102", "103", "105", "106", "104", "321", "329"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_small_loss = _run_waiver_review(
        add_token="Low Add",
        drop_token="Cut 300",
        target_roster=small_roster,
        book=small_book,
        players_meta=small_meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_small_loss, "drop_opportunity_cost").severity == "CLEAR"

    # 9) Full roster with drop_token=None uses implied worst active bench cut (Mid Cut 450 vs Low Add 200 -> WATCH)
    rev_implied = _run_waiver_review(
        add_token="Low Add",
        drop_token=None,
        target_roster=full_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
    )
    assert _finding(rev_implied, "eligibility").severity == "BLOCKER"
    assert _finding(rev_implied, "drop_opportunity_cost").severity == "WATCH"


def test_review_waiver_window_fit() -> None:
    extra = [
        _player("331", "Young Stash", "WR", 250, secondary=250, redraft=250, age=22.0),
        _player("332", "Old Rental WR", "WR", 700, secondary=700, redraft=1200, age=29.0),
        _player("333", "Old Rental QB", "QB", 900, secondary=900, redraft=1100, age=31.0),
        _player("334", "Zero Stash", "WR", 150, secondary=150, redraft=0, age=22.0, depth_chart_order=4),
        _player("335", "Usable RB", "RB", 900, secondary=900, redraft=1300, age=26.0, depth_chart_order=2),
        _player("336", "Deep Scrub", "WR", 50, secondary=50, redraft=0, age=28.0, depth_chart_order=5),
    ]
    book = _base_book(extra)
    meta = {
        a.id: {
            "full_name": a.name,
            "position": a.position,
            "status": "Active",
            "age": a.age,
            "depth_chart_order": a.depth_chart_order,
            "team": "KC",
        }
        for a in book.assets
        if not a.is_pick
    }
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
    roster = Roster(
        roster_id=1,
        team_name="Window Team",
        player_ids=["101", "102", "103", "105", "106", "104", "331", "335"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    scoring = {"rec": 1.0, "rec_yd": 0.1, "rush_yd": 0.1}
    projections = {
        "101": {"rec": 1.0},
        "102": {"rec": 1.0},
        "103": {"rec": 6.0, "rec_yd": 80.0},
        "104": {"rec": 5.0, "rec_yd": 60.0},
        "105": {"rush_yd": 90.0},
        "106": {"rec": 4.0, "rec_yd": 40.0},
        "331": {"rec": 1.0, "rec_yd": 10.0},
        "335": {"rush_yd": 65.0},
        "334": {},
    }

    # 1) REBUILD cutting age <= 24 -> RISK
    rev_reb_cut_young = _run_waiver_review(
        add_token="Old Rental QB",
        drop_token="Young Stash",
        bid=0,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(1, diagnosed="REBUILD", effective_target="rebuild"),
    )
    assert _finding(rev_reb_cut_young, "window_fit").severity == "RISK"

    # 2) REBUILD bidding FAAB on age >= 28 non-QB (< 1,500 FC) -> RISK
    rev_reb_rental = _run_waiver_review(
        add_token="Old Rental WR",
        drop_token="Usable RB",
        bid=12,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(1, diagnosed="REBUILD", effective_target="rebuild"),
    )
    assert _finding(rev_reb_rental, "window_fit").severity == "RISK"

    # 3) CONTEND cutting usable depth for zero-point stash -> RISK
    rev_contend_stash = _run_waiver_review(
        add_token="Zero Stash",
        drop_token="Usable RB",
        bid=5,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(1, diagnosed="CONTEND", effective_target="contend"),
        projections=projections,
        scoring=scoring,
    )
    assert _finding(rev_contend_stash, "window_fit").severity == "RISK"

    # 4) MIDDLE_TRAP conflict with pivot_lean -> WATCH
    rev_mid_reb = _run_waiver_review(
        add_token="Old Rental WR",
        drop_token="Usable RB",
        bid=10,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(
            1,
            diagnosed="MIDDLE_TRAP",
            effective_target="middle_trap",
            pivot_lean="PIVOT_REBUILD",
        ),
    )
    assert _finding(rev_mid_reb, "window_fit").severity == "WATCH"

    rev_mid_con = _run_waiver_review(
        add_token="Zero Stash",
        drop_token="Usable RB",
        bid=5,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(
            1,
            diagnosed="MIDDLE_TRAP",
            effective_target="middle_trap",
            pivot_lean="PIVOT_CONTEND",
        ),
        projections=projections,
        scoring=scoring,
    )
    assert _finding(rev_mid_con, "window_fit").severity == "WATCH"

    # 5) my_window=None -> UNKNOWN + data_gaps
    rev_no_win = _run_waiver_review(
        add_token="Old Rental QB",
        drop_token="Young Stash",
        bid=5,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=None,
    )
    assert _finding(rev_no_win, "window_fit").severity == "UNKNOWN"
    assert rev_no_win.data_gaps

    # 6) Aligned REBUILD (adds age-22 stash, cuts age-28 scrub) -> CLEAR
    scrub_roster = Roster(
        roster_id=1,
        team_name="Rebuild",
        player_ids=["101", "102", "103", "105", "106", "104", "335", "336"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    rev_aligned = _run_waiver_review(
        add_token="Zero Stash",
        drop_token="Deep Scrub",
        bid=5,
        target_roster=scrub_roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(1, diagnosed="REBUILD", effective_target="rebuild"),
    )
    assert _finding(rev_aligned, "window_fit").severity == "CLEAR"


def test_review_waiver_fab_calibration() -> None:
    extra = [
        _player("341", "High Demand WR", "WR", 1700, secondary=1700, redraft=1700),
        _player("342", "Low Value WR", "WR", 800, secondary=800, redraft=800),
        _player("343", "Trending Sleeper", "RB", 400, secondary=400, redraft=400),
    ]
    book = _base_book(extra)
    meta = {
        a.id: {"full_name": a.name, "position": a.position, "status": "Active", "age": a.age}
        for a in book.assets
        if not a.is_pick
    }
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
    roster = Roster(
        roster_id=1,
        team_name="FAAB Team",
        player_ids=["101", "102", "103", "105", "106", "104", "108", "109"],
        starters=["101", "102", "103", "105", "106", "104"],
        fab_used=50,
    )
    # Contested claims: [10, 15, 20] -> median=15, p75=18 or 20 (with n=3, round(0.75*2)=round(1.5)=2 -> p75=20)
    claims = _waiver_claims()

    # 1) Non-FAAB league -> CLEAR ("Non-FAAB league")
    rev_non_faab = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=10,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings={"waiver_type": 0, "waiver_budget": 0},
        my_window=_win(),
        fab_claims=claims,
    )
    fab_non = _finding(rev_non_faab, "fab_calibration")
    assert fab_non.severity == "CLEAR"
    assert "Non-FAAB league" in fab_non.summary

    # 2) bid > remaining_fab (50 left, bid 60) -> BLOCKER
    rev_over_budget = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=60,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
    )
    assert _finding(rev_over_budget, "fab_calibration").severity == "BLOCKER"
    assert rev_over_budget.posture == "BLOCKED"

    # 3) bid > 2 * contested_p75 (contested p75 = 20, bid = 45 <= 50 remaining) -> RISK
    rev_over_2x = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=45,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
    )
    assert _finding(rev_over_2x, "fab_calibration").severity == "RISK"

    # 4) bid > 40% remaining on low-FC non-starter (remaining=50, bid=25, p75=20/high p75=30) -> RISK
    high_p75_claims = [
        FabClaim(player_id="901", roster_id=2, week=1, bid=25, runner_up=20, bidders=2),
        FabClaim(player_id="902", roster_id=3, week=2, bid=30, runner_up=25, bidders=3),
    ]
    rev_low_fc_heavy = _run_waiver_review(
        add_token="Low Value WR",
        drop_token="Deep Stash",
        bid=25,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=high_p75_claims,
    )
    assert _finding(rev_low_fc_heavy, "fab_calibration").severity == "RISK"

    # 5) bid == 0 on >= 1,500 FC target when contested_median > 0 -> RISK
    rev_zero_high_fc = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=0,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
    )
    assert _finding(rev_zero_high_fc, "fab_calibration").severity == "RISK"

    # 6) bid == 0 on trending target (< 1,500 FC) when contested_median > 0 -> RISK
    rev_zero_trending = _run_waiver_review(
        add_token="Trending Sleeper",
        drop_token="Deep Stash",
        bid=0,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
        trending_ids={"343"},
    )
    assert _finding(rev_zero_trending, "fab_calibration").severity == "RISK"

    # 7) bid is None -> WATCH (surfaces remaining budget & league stats)
    rev_none_bid = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=None,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
    )
    fab_none = _finding(rev_none_bid, "fab_calibration")
    assert fab_none.severity == "WATCH"
    assert any("50" in ev for ev in fab_none.evidence)

    # 8) Empty claim history -> WATCH
    rev_no_history = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=10,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=[],
    )
    assert _finding(rev_no_history, "fab_calibration").severity == "WATCH"

    # 9) bid > contested_p75 (bid=25 vs p75=20 on >= 1,500 FC target, <= 2*p75) -> WATCH
    rev_above_p75 = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=25,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
    )
    assert _finding(rev_above_p75, "fab_calibration").severity == "WATCH"

    # 10) Calibrated bid (bid=15 <= p75=20, <= 40% of 50 = 20) -> CLEAR
    rev_calibrated = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=15,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=claims,
    )
    assert _finding(rev_calibrated, "fab_calibration").severity == "CLEAR"

    # 11) >40% remaining on <1,500 FC target WITH weekly starter upgrade and <= p75 -> CLEAR
    scoring = {"rec": 1.0, "rec_yd": 0.1, "rush_yd": 0.1, "pass_yd": 0.04}
    projections = {
        "101": {"pass_yd": 250.0},
        "102": {"pass_yd": 220.0},
        "103": {"rec": 6.0, "rec_yd": 80.0},
        "104": {"rec": 2.0, "rec_yd": 20.0},
        "105": {"rush_yd": 80.0},
        "106": {"rec": 4.0, "rec_yd": 40.0},
        "108": {"rec": 1.0, "rec_yd": 10.0},
        "109": {"rec": 0.0, "rec_yd": 0.0},
        "342": {"rec": 7.0, "rec_yd": 100.0},
    }
    rev_upgrade_heavy = _run_waiver_review(
        add_token="Low Value WR",
        drop_token="Deep Stash",
        bid=25,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        fab_claims=high_p75_claims,
        projections=projections,
        scoring=scoring,
    )
    assert _finding(rev_upgrade_heavy, "fab_calibration").severity == "CLEAR"


def test_review_waiver_news_and_determinism() -> None:
    extra = [
        _player("351", "Suspended WR", "WR", 1600, secondary=1600, redraft=1600),
        _player("352", "Role Drop RB", "RB", 400, secondary=400, redraft=400),
        _player("353", "Q Add WR", "WR", 1500, secondary=1500, redraft=1500, injury_status="Questionable"),
        _player("354", "Healthy Add WR", "WR", 1500, secondary=1500, redraft=1500),
    ]
    book = _base_book(extra)
    meta = {
        a.id: {
            "full_name": a.name,
            "position": a.position,
            "status": a.status or "Active",
            "injury_status": a.injury_status,
            "age": a.age,
        }
        for a in book.assets
        if not a.is_pick
    }
    slots_8 = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
    roster = Roster(
        roster_id=1,
        team_name="News Team",
        player_ids=["101", "102", "103", "105", "106", "104", "352", "109"],
        starters=["101", "102", "103", "105", "106", "104"],
    )
    healthy_feeds = [
        FeedStatus(provider="sleeper", ok=True, item_count=1),
        FeedStatus(provider="espn", ok=True, item_count=1),
    ]
    degraded_feeds = [
        FeedStatus(provider="sleeper", ok=True, item_count=1),
        FeedStatus(provider="espn", ok=False, error="timeout"),
    ]

    # 1) Add has high DISCIPLINE / INJURY flag -> RISK
    disc_flag = NewsFlag(
        code="DISCIPLINE",
        severity="high",
        label="Discipline",
        reason="Matched keyword(s): suspended",
        headline="Suspended WR suspended 4 games",
        published_date="2026-10-15",
        keywords=["suspended"],
    )
    news_add_risk = NewsReview(
        decision="waiver",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="351",
                player_name="Suspended WR",
                flags=[disc_flag],
                feeds=healthy_feeds,
            ),
            PlayerNewsBrief(player_id="109", player_name="Deep Stash", feeds=healthy_feeds),
        ],
    )
    rev_add_risk = _run_waiver_review(
        add_token="Suspended WR",
        drop_token="Deep Stash",
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=news_add_risk,
    )
    assert _finding(rev_add_risk, "news_injury").severity == "RISK"

    # 2) Drop has recent ROLE_CHANGE flag -> RISK
    role_flag = NewsFlag(
        code="ROLE_CHANGE",
        severity="medium",
        label="Role Watch",
        reason="Matched keyword(s): elevated, lead back",
        headline="Role Drop RB elevated to lead back",
        published_date="2026-10-15",
        keywords=["elevated", "lead back"],
    )
    news_drop_role = NewsReview(
        decision="waiver",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(player_id="354", player_name="Healthy Add WR", feeds=healthy_feeds),
            PlayerNewsBrief(
                player_id="352",
                player_name="Role Drop RB",
                flags=[role_flag],
                feeds=healthy_feeds,
            ),
        ],
    )
    rev_drop_role = _run_waiver_review(
        add_token="Healthy Add WR",
        drop_token="Role Drop RB",
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=news_drop_role,
    )
    assert _finding(rev_drop_role, "news_injury").severity == "RISK"

    # 3) Medium flag / Questionable -> WATCH
    med_flag = NewsFlag(
        code="INJURY",
        severity="medium",
        label="Injury (Monitor)",
        reason="Matched keyword(s): questionable",
        headline="Q Add WR questionable with ankle",
        published_date="2026-10-15",
        keywords=["questionable"],
    )
    news_watch = NewsReview(
        decision="waiver",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="353",
                player_name="Q Add WR",
                injury_status="Questionable",
                flags=[med_flag],
                feeds=healthy_feeds,
            ),
            PlayerNewsBrief(player_id="109", player_name="Deep Stash", feeds=healthy_feeds),
        ],
    )
    rev_watch = _run_waiver_review(
        add_token="Q Add WR",
        drop_token="Deep Stash",
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=news_watch,
    )
    assert _finding(rev_watch, "news_injury").severity == "WATCH"

    # 4) Degraded feed alone (and news_review=None) -> UNKNOWN + data_gaps
    news_degraded = NewsReview(
        decision="waiver",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(player_id="354", player_name="Healthy Add WR", feeds=degraded_feeds),
            PlayerNewsBrief(player_id="109", player_name="Deep Stash", feeds=degraded_feeds),
        ],
        degraded_feeds=["espn"],
        warnings=["News feed(s) degraded or unreachable: espn."],
    )
    rev_degraded = _run_waiver_review(
        add_token="Healthy Add WR",
        drop_token="Deep Stash",
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=news_degraded,
    )
    assert _finding(rev_degraded, "news_injury").severity == "UNKNOWN"
    assert rev_degraded.data_gaps

    rev_no_news = review_waiver(
        add_token="Healthy Add WR",
        drop_token="Deep Stash",
        bid=10,
        target_roster=roster,
        rosters=[roster],
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        league_settings={"waiver_type": 2, "waiver_budget": 100},
        my_window=_win(),
        news_review=None,
        fab_claims=_waiver_claims(),
    )
    assert run_qa("review", review=rev_no_news).passed
    assert _finding(rev_no_news, "news_injury").severity == "UNKNOWN"
    assert rev_no_news.data_gaps

    # 5) Add ROLE_CHANGE ("named starter") is positive on waivers -> CLEAR
    add_promo_flag = NewsFlag(
        code="ROLE_CHANGE",
        severity="high",
        label="Role Change",
        reason="Matched keyword(s): named starter",
        headline="Healthy Add WR named starter for Week 7",
        published_date="2026-10-15",
        keywords=["named starter"],
    )
    news_add_promo = NewsReview(
        decision="waiver",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="354",
                player_name="Healthy Add WR",
                flags=[add_promo_flag],
                feeds=healthy_feeds,
            ),
            PlayerNewsBrief(player_id="109", player_name="Deep Stash", feeds=healthy_feeds),
        ],
    )
    rev_add_promo = _run_waiver_review(
        add_token="Healthy Add WR",
        drop_token="Deep Stash",
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=news_add_promo,
    )
    assert _finding(rev_add_promo, "news_injury").severity == "CLEAR"

    # 6) High RISK + degraded feed -> RISK with data_gaps populated
    news_risk_degraded = NewsReview(
        decision="waiver",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="351",
                player_name="Suspended WR",
                flags=[disc_flag],
                feeds=degraded_feeds,
            ),
            PlayerNewsBrief(player_id="109", player_name="Deep Stash", feeds=degraded_feeds),
        ],
        degraded_feeds=["espn"],
        warnings=["News feed(s) degraded or unreachable: espn."],
    )
    rev_risk_deg = _run_waiver_review(
        add_token="Suspended WR",
        drop_token="Deep Stash",
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=news_risk_degraded,
    )
    assert _finding(rev_risk_deg, "news_injury").severity == "RISK"
    assert rev_risk_deg.data_gaps

    # 7) Byte-for-byte determinism across repeated calls
    rev_a = _run_waiver_review(
        add_token="Healthy Add WR",
        drop_token="Deep Stash",
        bid=15,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=_clean_news(["354", "109"]),
    )
    rev_b = _run_waiver_review(
        add_token="Healthy Add WR",
        drop_token="Deep Stash",
        bid=15,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=slots_8,
        my_window=_win(),
        news_review=_clean_news(["354", "109"]),
    )
    assert rev_a.model_dump_json() == rev_b.model_dump_json()


_LINEUP_SCORING: Dict[str, float] = {
    "pass_yd": 0.04,
    "pass_td": 4.0,
    "rush_yd": 0.1,
    "rush_td": 6.0,
    "rec": 1.0,
    "rec_yd": 0.1,
    "rec_td": 6.0,
}


def _lineup_meta() -> Dict[str, Dict[str, Any]]:
    return {
        "qb1": {"full_name": "Starter QB", "position": "QB", "status": "Active"},
        "rb1": {"full_name": "Starter RB", "position": "RB", "status": "Active"},
        "wr1": {"full_name": "Starter WR1", "position": "WR", "status": "Active"},
        "wr2": {"full_name": "Starter WR2", "position": "WR", "status": "Active"},
        "te1": {"full_name": "Starter TE", "position": "TE", "status": "Active"},
        "bn_wr": {"full_name": "Bench WR", "position": "WR", "status": "Active"},
        "bn_rb": {"full_name": "Bench RB", "position": "RB", "status": "Active"},
        "bn_qb": {"full_name": "Bench QB", "position": "QB", "status": "Active"},
    }


def _lineup_weekly(
    pids: Sequence[str],
    *,
    overrides: Optional[Dict[str, WeeklyPlayer]] = None,
    blocked_reason: Optional[str] = None,
) -> WeeklyContext:
    players: Dict[str, WeeklyPlayer] = {
        pid: WeeklyPlayer(
            kickoff=_AS_OF + timedelta(hours=2),
            game_status="scheduled",
            source="https://api.sleeper.com/players/nfl/" + pid,
        )
        for pid in pids
    }
    if overrides:
        players.update(overrides)
    return WeeklyContext(as_of=_AS_OF, players=players, blocked_reason=blocked_reason)


def _run_lineup_review(
    *,
    target_roster: Roster,
    roster_positions: Sequence[str],
    players_meta: Dict[str, Any],
    projections: Optional[Dict[str, Dict[str, Any]]] = None,
    weekly: Optional[WeeklyContext] = None,
    optimal: Optional[Lineup] = None,
    auto_optimal: bool = True,
    current_info: Optional[Dict[str, Dict[str, Any]]] = None,
    news_review: Optional[NewsReview] = None,
    weekly_waivers_result: Optional[WeeklyWaivers] = None,
    my_window: Optional[TeamWindow] = None,
    unsupported_slots: Sequence[str] = (),
    subject: Optional[str] = None,
) -> DecisionReview:
    proj = projections or {}
    info = current_info if current_info is not None else projected_points(
        target_roster, proj, _LINEUP_SCORING, players_meta
    )
    opt = optimal
    if opt is None and auto_optimal:
        try:
            opt = optimal_lineup(
                target_roster,
                proj,
                _LINEUP_SCORING,
                list(roster_positions),
                players_meta,
                season="2026",
                week=7,
                weekly=weekly,
                contingencies=False,
            )
            for s in opt.slots + opt.bench:
                if s.player_id in info:
                    info[s.player_id]["points"] = s.points
        except ValueError:
            opt = None

    waivers_res = weekly_waivers_result
    if waivers_res is None and weekly is not None and opt is not None:
        waivers_res = WeeklyWaivers(
            baseline=opt,
            targets=[],
            candidates_evaluated=0,
        )

    starter_pids = [s.player_id for s in opt.slots if s.player_id] if opt is not None else [
        p for p in target_roster.starters if p and p != "0"
    ]
    news = news_review if news_review is not None else _clean_news(starter_pids)
    rev = review_lineup(
        target_roster=target_roster,
        optimal=opt,
        current_info=info,
        roster_positions=roster_positions,
        players_meta=players_meta,
        news_review=news,
        weekly=weekly,
        weekly_waivers_result=waivers_res,
        my_window=my_window,
        unsupported_slots=unsupported_slots,
        subject=subject,
    )
    assert rev.action == "lineup"
    assert [f.check_id for f in rev.findings] == list(LINEUP_CHECK_IDS)
    assert run_qa("review", review=rev).passed
    return rev


def test_analysis_package_reexports_redteam_entrypoints() -> None:
    import ff.analysis as analysis_pkg

    assert analysis_pkg.compute_posture is compute_posture
    assert analysis_pkg.review_trade is review_trade
    assert analysis_pkg.review_waiver is review_waiver
    assert analysis_pkg.review_lineup is review_lineup


def test_review_lineup_starter_legality() -> None:
    meta = _lineup_meta()
    slots = ["QB", "RB", "WR", "FLEX", "BN", "BN"]
    proj = {
        "qb1": {"pass_yd": 250.0, "pass_td": 2.0},  # 18.0
        "rb1": {"rush_yd": 120.0},  # 12.0
        "wr1": {"rec": 6.0, "rec_yd": 90.0},  # 15.0
        "wr2": {"rec": 5.0, "rec_yd": 70.0},  # 12.0
        "bn_wr": {"rec": 3.0, "rec_yd": 30.0},  # 6.0
        "bn_rb": {"rush_yd": 40.0},  # 4.0
    }
    base_roster = Roster(
        roster_id=1,
        team_name="Alpha Squad",
        player_ids=["qb1", "rb1", "wr1", "wr2", "bn_wr", "bn_rb"],
        starters=["qb1", "rb1", "wr1", "wr2"],
    )

    # 1) weekly.blocked_reason -> starter_legality == BLOCKER and optimal-dependent checks UNKNOWN
    blocked_weekly = _lineup_weekly(
        base_roster.player_ids,
        blocked_reason="Best-ball leagues do not use manual start/sit",
    )
    rev_blocked = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=blocked_weekly,
    )
    assert _finding(rev_blocked, "starter_legality").severity == "BLOCKER"
    assert rev_blocked.posture == "BLOCKED"
    for dep_id in ("points_left_on_bench", "tossup_margins", "kickoff_flex_trap", "waiver_upgrade_check"):
        assert _finding(rev_blocked, dep_id).severity == "UNKNOWN"
    assert rev_blocked.data_gaps

    # 2) Starter on Out / IR / bye -> BLOCKER
    for label, override in (
        ("Out", WeeklyPlayer(kickoff=_AS_OF + timedelta(hours=2), game_status="scheduled", injury_status="Out")),
        ("IR", WeeklyPlayer(kickoff=_AS_OF + timedelta(hours=2), game_status="scheduled", injury_status="IR")),
        ("bye", WeeklyPlayer(game_status="bye")),
    ):
        wk = _lineup_weekly(base_roster.player_ids, overrides={"wr2": override})
        rev_bad = _run_lineup_review(
            target_roster=base_roster,
            roster_positions=slots,
            players_meta=meta,
            projections=proj,
            weekly=wk,
        )
        leg = _finding(rev_bad, "starter_legality")
        assert leg.severity == "BLOCKER", f"Expected BLOCKER for starter status {label}"
        assert rev_bad.posture == "BLOCKED"

    # 3) Empty supported slot with healthy eligible bench player -> BLOCKER
    empty_roster = base_roster.model_copy(update={"starters": ["qb1", "rb1", "wr1", "0"]})
    rev_empty = _run_lineup_review(
        target_roster=empty_roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=_lineup_weekly(empty_roster.player_ids),
    )
    assert _finding(rev_empty, "starter_legality").severity == "BLOCKER"
    assert rev_empty.posture == "BLOCKED"

    # 4) weekly=None (projection-only) -> UNKNOWN + data_gaps
    rev_proj_only = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=None,
    )
    assert _finding(rev_proj_only, "starter_legality").severity == "UNKNOWN"
    assert _finding(rev_proj_only, "kickoff_flex_trap").severity == "UNKNOWN"
    assert _finding(rev_proj_only, "waiver_upgrade_check").severity == "UNKNOWN"
    assert rev_proj_only.data_gaps

    # 5) availability == "unverified" on a starter -> UNKNOWN + data_gaps
    wk_unver = _lineup_weekly(base_roster.player_ids, overrides={"wr2": WeeklyPlayer(game_status="unknown")})
    rev_unver = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk_unver,
    )
    assert _finding(rev_unver, "starter_legality").severity == "UNKNOWN"
    assert rev_unver.data_gaps

    # 6) Verified healthy starters matching optimal -> CLEAR (posture GO)
    rev_clear = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=_lineup_weekly(base_roster.player_ids),
    )
    assert _finding(rev_clear, "starter_legality").severity == "CLEAR"
    assert rev_clear.posture == "GO"


def test_review_lineup_availability_precedence_and_parity() -> None:
    slots = ["QB", "RB", "WR", "FLEX", "BN", "BN"]
    proj = {
        "qb1": {"pass_yd": 250.0, "pass_td": 2.0},  # 18.0
        "rb1": {"rush_yd": 120.0},  # 12.0
        "wr1": {"rec": 6.0, "rec_yd": 90.0},  # 15.0
        "wr2": {"rec": 5.0, "rec_yd": 70.0},  # 12.0
        "bn_wr": {"rec": 4.0, "rec_yd": 65.0},  # 10.5 (within 2.0 pts of wr2)
        "bn_rb": {"rush_yd": 40.0},  # 4.0
    }
    base_roster = Roster(
        roster_id=1,
        team_name="Alpha Squad",
        player_ids=["qb1", "rb1", "wr1", "wr2", "bn_wr", "bn_rb"],
        starters=["qb1", "rb1", "wr1", "wr2"],
    )

    # (a) Verified healthy WeeklyPlayer overrides stale players_meta "Out" and "Questionable"
    stale_out_meta = _lineup_meta()
    stale_out_meta["wr2"] = {"full_name": "Starter WR2", "position": "WR", "status": "Active", "injury_status": "Out"}
    verified_weekly = _lineup_weekly(
        base_roster.player_ids,
        overrides={
            "wr2": WeeklyPlayer(
                kickoff=_AS_OF + timedelta(hours=2),
                game_status="scheduled",
                injury_status=None,
                source="https://api.sleeper.com/players/nfl/wr2",
            )
        },
    )
    rev_live_clear = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=verified_weekly,
    )
    assert _finding(rev_live_clear, "starter_legality").severity == "CLEAR"

    rev_live_clear_no_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=verified_weekly,
        auto_optimal=False,
        optimal=None,
    )
    assert _finding(rev_live_clear_no_opt, "starter_legality").severity == "CLEAR"

    stale_q_meta = _lineup_meta()
    stale_q_meta["wr2"] = {"full_name": "Starter WR2", "position": "WR", "status": "Active", "injury_status": "Questionable"}
    rev_live_not_q = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_q_meta,
        projections=proj,
        weekly=verified_weekly,
    )
    assert _finding(rev_live_not_q, "tossup_margins").severity == "WATCH"
    assert _finding(rev_live_not_q, "kickoff_flex_trap").severity == "CLEAR"

    # (b) Parity between optimal is not None and optimal is None when weekly is None or fact is unverified
    rev_proj_only_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=None,
    )
    rev_proj_only_no_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=None,
        auto_optimal=False,
        optimal=None,
    )
    assert _finding(rev_proj_only_opt, "starter_legality").severity == "UNKNOWN"
    assert _finding(rev_proj_only_no_opt, "starter_legality").severity == "UNKNOWN"
    assert rev_proj_only_opt.data_gaps
    assert rev_proj_only_no_opt.data_gaps

    wk_unverified_fact = _lineup_weekly(
        base_roster.player_ids,
        overrides={"wr2": WeeklyPlayer(game_status="unknown", source="", injury_status=None)},
    )
    rev_unver_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=wk_unverified_fact,
    )
    rev_unver_no_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=wk_unverified_fact,
        auto_optimal=False,
        optimal=None,
    )
    assert _finding(rev_unver_opt, "starter_legality").severity == "UNKNOWN"
    assert _finding(rev_unver_no_opt, "starter_legality").severity == "UNKNOWN"
    assert rev_unver_opt.data_gaps
    assert rev_unver_no_opt.data_gaps

    # Also verify parity when wr2 is absent from weekly.players (fact is None)
    wk_missing_fact = _lineup_weekly([pid for pid in base_roster.player_ids if pid != "wr2"])
    rev_missing_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=wk_missing_fact,
    )
    rev_missing_no_opt = _run_lineup_review(
        target_roster=base_roster,
        roster_positions=slots,
        players_meta=stale_out_meta,
        projections=proj,
        weekly=wk_missing_fact,
        auto_optimal=False,
        optimal=None,
    )
    assert _finding(rev_missing_opt, "starter_legality").severity == "UNKNOWN"
    assert _finding(rev_missing_no_opt, "starter_legality").severity == "UNKNOWN"


def test_review_lineup_points_left_on_bench() -> None:
    meta = _lineup_meta()
    slots = ["QB", "RB", "WR", "FLEX", "BN"]
    pids = ["qb1", "rb1", "wr1", "wr2", "bn_wr"]
    roster = Roster(
        roster_id=1,
        team_name="Optimizer",
        player_ids=pids,
        starters=["qb1", "rb1", "wr1", "wr2"],
    )

    # 1) >= 3.0 pts optimal gain -> RISK (lists START / SIT)
    proj_risk = {
        "qb1": {"pass_yd": 250.0},  # 10.0
        "rb1": {"rush_yd": 100.0},  # 10.0
        "wr1": {"rec": 5.0, "rec_yd": 80.0},  # 13.0
        "wr2": {"rec": 2.0, "rec_yd": 20.0},  # 4.0 (currently started)
        "bn_wr": {"rec": 4.0, "rec_yd": 40.0},  # 8.0 (+4.0 gain on bench)
    }
    rev_risk = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_risk,
        weekly=_lineup_weekly(pids),
    )
    plb_risk = _finding(rev_risk, "points_left_on_bench")
    assert plb_risk.severity == "RISK"
    joined_risk = " ".join(plb_risk.evidence)
    assert "START" in joined_risk and "SIT" in joined_risk

    # 2) 0.1 - 2.99 pts optimal gain -> WATCH
    proj_watch = {
        "qb1": {"pass_yd": 250.0},  # 10.0
        "rb1": {"rush_yd": 100.0},  # 10.0
        "wr1": {"rec": 5.0, "rec_yd": 80.0},  # 13.0
        "wr2": {"rec": 2.0, "rec_yd": 25.0},  # 4.5
        "bn_wr": {"rec": 3.0, "rec_yd": 30.0},  # 6.0 (+1.5 gain)
    }
    rev_watch = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_watch,
        weekly=_lineup_weekly(pids),
    )
    assert _finding(rev_watch, "points_left_on_bench").severity == "WATCH"

    # 3) Slot-order-only flex swap (same starters, wr2 5h in WR and wr1 1h in FLEX) -> WATCH
    proj_even = {
        "qb1": {"pass_yd": 250.0},  # 10.0
        "rb1": {"rush_yd": 100.0},  # 10.0
        "wr1": {"rec": 5.0, "rec_yd": 80.0},  # 13.0
        "wr2": {"rec": 4.0, "rec_yd": 60.0},  # 10.0
        "bn_wr": {"rec": 1.0, "rec_yd": 10.0},  # 2.0
    }
    swap_roster = roster.model_copy(update={"starters": ["qb1", "rb1", "wr2", "wr1"]})
    wk_swap = _lineup_weekly(
        pids,
        overrides={
            "wr1": WeeklyPlayer(kickoff=_AS_OF + timedelta(hours=1), game_status="scheduled", source="s"),
            "wr2": WeeklyPlayer(kickoff=_AS_OF + timedelta(hours=5), game_status="scheduled", source="s"),
        },
    )
    rev_slot_swap = _run_lineup_review(
        target_roster=swap_roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_even,
        weekly=wk_swap,
    )
    assert _finding(rev_slot_swap, "points_left_on_bench").severity == "WATCH"

    # 4) < 0.1 pts and matching slots -> CLEAR
    proj_tiny = {
        "qb1": {"pass_yd": 250.0},
        "rb1": {"rush_yd": 100.0},
        "wr1": {"rec": 5.0, "rec_yd": 80.0},
        "wr2": {"rec": 4.0, "rec_yd": 60.0},
        "bn_wr": {"rec": 3.0, "rec_yd": 20.0},  # 5.0 -> current matches optimal
    }
    wk_matched = _lineup_weekly(pids)
    rev_clear = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_tiny,
        weekly=wk_matched,
    )
    assert _finding(rev_clear, "points_left_on_bench").severity == "CLEAR"

    # Also test exact < 0.1 delta when mocked Lineup differs by 0.05 pts on same slots -> CLEAR
    opt_tiny = optimal_lineup(
        roster, proj_tiny, _LINEUP_SCORING, slots, meta, season="2026", week=7, weekly=wk_matched, contingencies=False
    )
    opt_tiny.slots[-1].points = round(opt_tiny.slots[-1].points + 0.05, 2)
    rev_tiny_delta = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_tiny,
        weekly=wk_matched,
        optimal=opt_tiny,
        current_info=projected_points(roster, proj_tiny, _LINEUP_SCORING, meta),
    )
    assert _finding(rev_tiny_delta, "points_left_on_bench").severity == "CLEAR"

    # 5) Unsupported slot in roster_positions is excluded from current vs optimal comparison
    slots_unsup = ["QB", "RB", "WR", "FLEX", "WRRB_FLEX", "BN"]
    roster_unsup = Roster(
        roster_id=1,
        team_name="Unsup",
        player_ids=["qb1", "rb1", "wr1", "wr2", "bn_rb", "bn_wr"],
        starters=["qb1", "rb1", "wr1", "wr2", "bn_rb"],
    )
    info_unsup = projected_points(roster_unsup, proj_even | {"bn_rb": {"rush_yd": 90.0}}, _LINEUP_SCORING, meta)
    opt_supported_only = optimal_lineup(
        Roster(
            roster_id=1,
            team_name="Unsup",
            player_ids=["qb1", "rb1", "wr1", "wr2", "bn_wr"],
            starters=["qb1", "rb1", "wr1", "wr2"],
        ),
        proj_even,
        _LINEUP_SCORING,
        ["QB", "RB", "WR", "FLEX", "BN"],
        meta,
        season="2026",
        week=7,
        weekly=wk_matched,
        contingencies=False,
    )
    rev_unsup = _run_lineup_review(
        target_roster=roster_unsup,
        roster_positions=slots_unsup,
        players_meta=meta,
        current_info=info_unsup,
        optimal=opt_supported_only,
        weekly=_lineup_weekly(roster_unsup.player_ids),
        unsupported_slots=["WRRB_FLEX"],
    )
    assert _finding(rev_unsup, "points_left_on_bench").severity == "CLEAR"


def test_review_lineup_tossup_margins() -> None:
    meta = _lineup_meta()
    slots = ["QB", "RB", "WR", "FLEX", "BN", "BN"]
    pids = ["qb1", "rb1", "wr1", "wr2", "bn_wr", "bn_rb"]
    roster = Roster(
        roster_id=1,
        team_name="Tossup Team",
        player_ids=pids,
        starters=["qb1", "rb1", "wr1", "wr2"],
    )

    # 1) Healthy starter beating healthy eligible bench player by <= 2.0 pts -> WATCH
    proj_close = {
        "qb1": {"pass_yd": 300.0},  # 12.0
        "rb1": {"rush_yd": 120.0},  # 12.0
        "wr1": {"rec": 6.0, "rec_yd": 100.0},  # 16.0
        "wr2": {"rec": 4.0, "rec_yd": 60.0},  # 10.0
        "bn_wr": {"rec": 3.0, "rec_yd": 55.0},  # 8.5 (margin 1.5 <= 2.0)
        "bn_rb": {"rush_yd": 20.0},  # 2.0
    }
    rev_watch = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_close,
        weekly=_lineup_weekly(pids),
    )
    tm_watch = _finding(rev_watch, "tossup_margins")
    assert tm_watch.severity == "WATCH"
    assert any("Starter WR2" in ev and "Bench WR" in ev for ev in tm_watch.evidence)

    # 2) Questionable starter with <= 2.0 margin over healthy bench -> RISK
    wk_q = _lineup_weekly(
        pids,
        overrides={
            "wr2": WeeklyPlayer(
                kickoff=_AS_OF + timedelta(hours=2),
                game_status="scheduled",
                injury_status="Questionable",
                source="s",
            )
        },
    )
    rev_q_risk = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_close,
        weekly=wk_q,
    )
    assert _finding(rev_q_risk, "tossup_margins").severity == "RISK"

    # 3) Negative-news starter with <= 2.0 margin over healthy bench -> RISK
    neg_flag = NewsFlag(
        code="ROLE_CHANGE",
        severity="high",
        label="Role Change",
        reason="Matched keyword(s): demoted",
        headline="Starter WR2 demoted in three-WR sets",
        published_date="2026-10-15",
        keywords=["demoted"],
    )
    news_neg = NewsReview(
        decision="start",
        as_of=_AS_OF,
        briefs=[
            PlayerNewsBrief(
                player_id="wr2",
                player_name="Starter WR2",
                flags=[neg_flag],
                feeds=[FeedStatus(provider="sleeper", ok=True, item_count=1)],
            )
        ],
    )
    rev_news_risk = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_close,
        weekly=_lineup_weekly(pids),
        news_review=news_neg,
    )
    assert _finding(rev_news_risk, "tossup_margins").severity == "RISK"

    # 4) > 2.0 margin (or bench alt is Out/bye and filtered out) -> CLEAR
    proj_wide = dict(proj_close)
    proj_wide["bn_wr"] = {"rec": 2.0, "rec_yd": 40.0}  # 6.0 (margin 4.0 > 2.0)
    rev_clear = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_wide,
        weekly=_lineup_weekly(pids),
    )
    assert _finding(rev_clear, "tossup_margins").severity == "CLEAR"

    wk_bench_out = _lineup_weekly(
        pids,
        overrides={
            "bn_wr": WeeklyPlayer(
                kickoff=_AS_OF + timedelta(hours=2),
                game_status="scheduled",
                injury_status="Out",
                source="s",
            )
        },
    )
    rev_filtered_out = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj_close,
        weekly=wk_bench_out,
    )
    assert _finding(rev_filtered_out, "tossup_margins").severity == "CLEAR"


def test_review_lineup_kickoff_flex_trap() -> None:
    meta = _lineup_meta()
    slots = ["QB", "RB", "WR", "FLEX", "BN"]
    pids = ["qb1", "rb1", "wr1", "wr2", "bn_wr"]
    roster = Roster(
        roster_id=1,
        team_name="Clock Watchers",
        player_ids=pids,
        starters=["qb1", "rb1", "wr1", "wr2"],
    )
    proj = {
        "qb1": {"pass_yd": 250.0},  # 10.0
        "rb1": {"rush_yd": 120.0},  # 12.0
        "wr1": {"rec": 6.0, "rec_yd": 100.0},  # 16.0
        "wr2": {"rec": 5.0, "rec_yd": 80.0},  # 13.0
        "bn_wr": {"rec": 2.0, "rec_yd": 20.0},  # 4.0
    }
    early = _AS_OF + timedelta(hours=1)
    late = _AS_OF + timedelta(hours=5)

    # 1) Questionable/Doubtful starter kicking off strictly later than all healthy eligible bench backups -> RISK
    for status in ("Questionable", "Doubtful"):
        wk_trap = _lineup_weekly(
            pids,
            overrides={
                "qb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
                "rb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
                "wr1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
                "wr2": WeeklyPlayer(kickoff=late, game_status="scheduled", injury_status=status, source="s"),
                "bn_wr": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            },
        )
        rev_trap = _run_lineup_review(
            target_roster=roster,
            roster_positions=slots,
            players_meta=meta,
            projections=proj,
            weekly=wk_trap,
        )
        assert _finding(rev_trap, "kickoff_flex_trap").severity == "RISK", f"Expected RISK for {status}"

    # 2) Questionable starter with same/later healthy backup -> WATCH
    wk_hedged = _lineup_weekly(
        pids,
        overrides={
            "qb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "rb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "wr1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "wr2": WeeklyPlayer(kickoff=early, game_status="scheduled", injury_status="Questionable", source="s"),
            "bn_wr": WeeklyPlayer(kickoff=late, game_status="scheduled", source="s"),
        },
    )
    rev_hedged = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk_hedged,
    )
    assert _finding(rev_hedged, "kickoff_flex_trap").severity == "WATCH"

    # 3) Early-kickoff starter in FLEX with strictly later flex-eligible starter in dedicated WR slot -> WATCH
    wk_flex_waste = _lineup_weekly(
        pids,
        overrides={
            "qb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "rb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "wr1": WeeklyPlayer(kickoff=late, game_status="scheduled", source="s"),
            "wr2": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "bn_wr": WeeklyPlayer(kickoff=late, game_status="scheduled", source="s"),
        },
    )
    mock_wasted_opt = Lineup(
        slots=[
            LineupSlot(slot="QB", player_id="qb1", name="Starter QB", position="QB", points=10.0, availability="no injury designation", kickoff=early),
            LineupSlot(slot="RB", player_id="rb1", name="Starter RB", position="RB", points=12.0, availability="no injury designation", kickoff=early),
            LineupSlot(slot="WR", player_id="wr1", name="Starter WR1", position="WR", points=16.0, availability="no injury designation", kickoff=late),
            LineupSlot(slot="FLEX", player_id="wr2", name="Starter WR2", position="WR", points=13.0, availability="no injury designation", kickoff=early),
        ],
        bench=[
            LineupSlot(slot="BN", player_id="bn_wr", name="Bench WR", position="WR", points=4.0, availability="no injury designation", kickoff=late),
        ],
        season="2026",
        week=7,
    )
    rev_waste = _run_lineup_review(
        target_roster=roster.model_copy(update={"starters": ["qb1", "rb1", "wr1", "wr2"]}),
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk_flex_waste,
        optimal=mock_wasted_opt,
        current_info=projected_points(roster, proj, _LINEUP_SCORING, meta),
    )
    assert _finding(rev_waste, "kickoff_flex_trap").severity == "WATCH"

    # Also test SUPER_FLEX wasted flex lock (early QB in SUPER_FLEX, late QB in QB) -> WATCH
    sf_slots = ["QB", "RB", "WR", "SUPER_FLEX", "BN"]
    sf_pids = ["qb1", "rb1", "wr1", "bn_qb", "bn_wr"]
    sf_roster = Roster(
        roster_id=1,
        team_name="SF Watchers",
        player_ids=sf_pids,
        starters=["bn_qb", "rb1", "wr1", "qb1"],
    )
    wk_sf_waste = _lineup_weekly(
        sf_pids,
        overrides={
            "qb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "bn_qb": WeeklyPlayer(kickoff=late, game_status="scheduled", source="s"),
            "rb1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "wr1": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
            "bn_wr": WeeklyPlayer(kickoff=early, game_status="scheduled", source="s"),
        },
    )
    mock_sf_opt = Lineup(
        slots=[
            LineupSlot(slot="QB", player_id="bn_qb", name="Bench QB", position="QB", points=14.0, availability="no injury designation", kickoff=late),
            LineupSlot(slot="RB", player_id="rb1", name="Starter RB", position="RB", points=12.0, availability="no injury designation", kickoff=early),
            LineupSlot(slot="WR", player_id="wr1", name="Starter WR1", position="WR", points=16.0, availability="no injury designation", kickoff=early),
            LineupSlot(slot="SUPER_FLEX", player_id="qb1", name="Starter QB", position="QB", points=10.0, availability="no injury designation", kickoff=early),
        ],
        bench=[
            LineupSlot(slot="BN", player_id="bn_wr", name="Bench WR", position="WR", points=4.0, availability="no injury designation", kickoff=early),
        ],
        season="2026",
        week=7,
    )
    rev_sf_waste = _run_lineup_review(
        target_roster=sf_roster,
        roster_positions=sf_slots,
        players_meta=meta,
        current_info={
            "qb1": {"name": "Starter QB", "position": "QB", "points": 10.0},
            "bn_qb": {"name": "Bench QB", "position": "QB", "points": 14.0},
            "rb1": {"name": "Starter RB", "position": "RB", "points": 12.0},
            "wr1": {"name": "Starter WR1", "position": "WR", "points": 16.0},
            "bn_wr": {"name": "Bench WR", "position": "WR", "points": 4.0},
        },
        weekly=wk_sf_waste,
        optimal=mock_sf_opt,
    )
    assert _finding(rev_sf_waste, "kickoff_flex_trap").severity == "WATCH"

    # 4) Missing / None kickoffs -> UNKNOWN + data_gaps without TypeError
    wk_none_ko = _lineup_weekly(
        pids,
        overrides={
            "wr2": WeeklyPlayer(kickoff=None, game_status="scheduled", source="s"),
            "bn_wr": WeeklyPlayer(kickoff=None, game_status="scheduled", source="s"),
        },
    )
    mock_none_ko = mock_wasted_opt.model_copy(
        update={
            "slots": [
                s.model_copy(update={"kickoff": None}) if s.player_id == "wr2" else s
                for s in mock_wasted_opt.slots
            ],
            "bench": [
                b.model_copy(update={"kickoff": None}) for b in mock_wasted_opt.bench
            ],
        }
    )
    rev_none_ko = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk_none_ko,
        optimal=mock_none_ko,
        current_info=projected_points(roster, proj, _LINEUP_SCORING, meta),
    )
    assert _finding(rev_none_ko, "kickoff_flex_trap").severity == "UNKNOWN"
    assert rev_none_ko.data_gaps


def test_review_lineup_waiver_upgrade_and_news() -> None:
    meta = _lineup_meta()
    slots = ["QB", "RB", "WR", "FLEX", "BN"]
    pids = ["qb1", "rb1", "wr1", "wr2", "bn_wr"]
    roster = Roster(
        roster_id=1,
        team_name="Sunday Ready",
        player_ids=pids,
        starters=["qb1", "rb1", "wr1", "wr2"],
    )
    proj = {
        "qb1": {"pass_yd": 250.0},  # 10.0
        "rb1": {"rush_yd": 120.0},  # 12.0
        "wr1": {"rec": 6.0, "rec_yd": 100.0},  # 16.0
        "wr2": {"rec": 5.0, "rec_yd": 70.0},  # 12.0
        "bn_wr": {"rec": 2.0, "rec_yd": 20.0},  # 4.0
    }
    wk = _lineup_weekly(pids)
    opt = optimal_lineup(
        roster, proj, _LINEUP_SCORING, slots, meta, season="2026", week=7, weekly=wk, contingencies=False
    )

    def _waiver_res(gain: float) -> WeeklyWaivers:
        return WeeklyWaivers(
            baseline=opt,
            targets=[
                WeeklyWaiverTarget(
                    player_id="fa_wr",
                    name="Free Agent WR",
                    position="WR",
                    projected_points=12.0 + gain,
                    lineup_gain=gain,
                    displaced=["Starter WR2"],
                    availability="no injury designation",
                    kickoff=_AS_OF + timedelta(hours=2),
                )
            ],
            candidates_evaluated=1,
        )

    # 1) waiver lineup_gain >= 5.0 -> RISK; 3.0-4.99 -> WATCH; < 3.0 -> CLEAR; weekly=None -> UNKNOWN
    rev_w_risk = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        weekly_waivers_result=_waiver_res(5.5),
    )
    assert _finding(rev_w_risk, "waiver_upgrade_check").severity == "RISK"

    rev_w_watch = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        weekly_waivers_result=_waiver_res(3.5),
    )
    assert _finding(rev_w_watch, "waiver_upgrade_check").severity == "WATCH"

    rev_w_clear = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        weekly_waivers_result=_waiver_res(1.2),
    )
    assert _finding(rev_w_clear, "waiver_upgrade_check").severity == "CLEAR"

    rev_w_none = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=None,
        weekly_waivers_result=None,
    )
    assert _finding(rev_w_none, "waiver_upgrade_check").severity == "UNKNOWN"
    assert rev_w_none.data_gaps

    # 2) News & unsupported_slots checks
    healthy_feeds = [
        FeedStatus(provider="sleeper", ok=True, item_count=1),
        FeedStatus(provider="espn", ok=True, item_count=1),
    ]
    degraded_feeds = [
        FeedStatus(provider="sleeper", ok=True, item_count=1),
        FeedStatus(provider="espn", ok=False, error="timeout"),
    ]
    high_flag = NewsFlag(
        code="INJURY",
        severity="high",
        label="Injury (High)",
        reason="Matched keyword(s): dnp",
        headline="Starter WR2 did not practice Friday",
        published_date="2026-10-15",
        keywords=["dnp"],
    )
    med_flag = NewsFlag(
        code="INJURY",
        severity="medium",
        label="Injury (Monitor)",
        reason="Matched keyword(s): limited",
        headline="Starter WR2 limited in practice",
        published_date="2026-10-15",
        keywords=["limited"],
    )

    rev_news_risk = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        my_window=_win(1, diagnosed="CONTEND", effective_target="contend"),
        news_review=NewsReview(
            decision="start",
            as_of=_AS_OF,
            briefs=[PlayerNewsBrief(player_id="wr2", player_name="Starter WR2", flags=[high_flag], feeds=healthy_feeds)],
        ),
    )
    assert _finding(rev_news_risk, "news_and_window_context").severity == "RISK"

    rev_news_med = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        news_review=NewsReview(
            decision="start",
            as_of=_AS_OF,
            briefs=[PlayerNewsBrief(player_id="wr2", player_name="Starter WR2", flags=[med_flag], feeds=healthy_feeds)],
        ),
    )
    assert _finding(rev_news_med, "news_and_window_context").severity == "WATCH"

    rev_unsup_watch = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        unsupported_slots=["WRRB_FLEX"],
    )
    assert _finding(rev_unsup_watch, "news_and_window_context").severity == "WATCH"

    # optimal=None due to unsupported slot in roster_positions -> WATCH on news_and_window_context + UNKNOWN on optimal-dependent checks
    rev_unsup_blocked = _run_lineup_review(
        target_roster=roster.model_copy(update={"starters": ["qb1", "rb1", "wr1", "wr2", "bn_wr"]}),
        roster_positions=["QB", "RB", "WR", "FLEX", "WRRB_FLEX", "BN"],
        players_meta=meta,
        projections=proj,
        weekly=wk,
    )
    assert _finding(rev_unsup_blocked, "starter_legality").severity == "CLEAR"
    assert _finding(rev_unsup_blocked, "news_and_window_context").severity == "WATCH"
    for dep_id in ("points_left_on_bench", "tossup_margins", "kickoff_flex_trap", "waiver_upgrade_check"):
        assert _finding(rev_unsup_blocked, dep_id).severity == "UNKNOWN"
    assert rev_unsup_blocked.data_gaps

    rev_news_none = review_lineup(
        target_roster=roster,
        optimal=opt,
        current_info=projected_points(roster, proj, _LINEUP_SCORING, meta),
        roster_positions=slots,
        players_meta=meta,
        news_review=None,
        weekly=wk,
        weekly_waivers_result=_waiver_res(0.5),
    )
    assert run_qa("review", review=rev_news_none).passed
    assert _finding(rev_news_none, "news_and_window_context").severity == "UNKNOWN"
    assert rev_news_none.data_gaps

    rev_news_deg = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        news_review=NewsReview(
            decision="start",
            as_of=_AS_OF,
            briefs=[PlayerNewsBrief(player_id="wr2", player_name="Starter WR2", feeds=degraded_feeds)],
            degraded_feeds=["espn"],
            warnings=["News feed(s) degraded or unreachable: espn."],
        ),
    )
    assert _finding(rev_news_deg, "news_and_window_context").severity == "UNKNOWN"
    assert rev_news_deg.data_gaps

    # 3) Byte-for-byte determinism across repeated calls
    rev_a = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        weekly_waivers_result=_waiver_res(1.0),
        my_window=_win(),
    )
    rev_b = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
        weekly_waivers_result=_waiver_res(1.0),
        my_window=_win(),
    )
    assert rev_a.model_dump_json() == rev_b.model_dump_json()


def test_review_trade_empty_side_no_spurious_gap_and_none_label_normalized() -> None:
    roster = _base_roster()
    meta = {pid: {"position": "WR", "status": "Active"} for pid in roster.player_ids}

    # Empty receive side with a healthy DP book must NOT emit spurious DP unavailable gap.
    rev_empty_dp = _run_trade_review(
        get_tokens=[],
        give_tokens=["Alpha WR"],
        book=_base_book(secondary_source="dp"),
        my_roster=roster,
        my_window=_win(),
        partner_window=_win(2),
        players_meta=meta,
    )
    assert _finding(rev_empty_dp, "asset_resolution").severity == "BLOCKER"
    assert not any("values unavailable or incomplete" in g for g in rev_empty_dp.data_gaps)

    # Lowercase "none" and capitalized "None" secondary labels normalize cleanly (never "none unjudged").
    for bad_label in ("none", "None", ""):
        no_sec_book = ValueBook(
            [a.model_copy(update={"secondary_value": None}) for a in _base_book().assets],
            secondary_source="none",
            secondary_label=bad_label,
        )
        rev_none_lbl = _run_trade_review(
            get_tokens=["Beta WR"],
            give_tokens=["Alpha WR"],
            book=no_sec_book,
            my_roster=roster,
            my_window=_win(),
            partner_window=_win(2),
            players_meta=meta,
            fc_only=False,
        )
        res_f = _finding(rev_none_lbl, "asset_resolution")
        val_f = _finding(rev_none_lbl, "value_edge")
        assert "none unjudged" not in res_f.summary.lower()
        assert "none consensus" not in val_f.summary.lower()
        assert "secondary market" in res_f.summary.lower()
        assert "secondary market" in val_f.summary.lower()
        assert all(
            "none values" not in g.lower() and "none unavailable" not in g.lower()
            for g in rev_none_lbl.data_gaps
        )

    # Offer realism with verdict.secondary_label == "none" also normalizes cleanly.
    dp_book = _base_book(secondary_source="dp")
    ev, _ = analyze_trade(["Beta WR"], ["Alpha WR"], dp_book)
    ev_none_lbl = ev.model_copy(update={"secondary_label": "none"})
    verdict_none_fail = OfferVerdict(
        status="FAIL",
        threshold_pct=10.0,
        secondary_source="dp",
        secondary_label="none",
        fc_pct=0.0,
        secondary_pct=18.0,
        reasons=["failed"],
    )
    rev_offer = review_trade(
        evaluation=ev_none_lbl,
        verdict=verdict_none_fail,
        book=dp_book,
        my_roster=roster,
        my_window=_win(),
        season_phase=_phase(),
        roster_positions=_SF_SLOTS,
        players_meta=meta,
        news_review=_clean_news(["101", "102"]),
        partner_window=_win(2),
    )
    offer_f = _finding(rev_offer, "offer_realism")
    assert not offer_f.summary.lower().startswith("none ")
    assert "secondary market" in offer_f.summary.lower()


def test_review_waiver_negative_fab_bid_wording() -> None:
    book = _base_book([_player("341", "High Demand WR", "WR", 1700, secondary=1700, redraft=1700)])
    meta = {
        a.id: {"full_name": a.name, "position": a.position, "status": "Active", "age": a.age}
        for a in book.assets
        if not a.is_pick
    }
    roster = Roster(
        roster_id=1,
        team_name="FAAB Team",
        player_ids=["101", "102", "103", "105", "106", "104", "108", "109"],
        starters=["101", "102", "103", "105", "106", "104"],
        fab_used=10,
    )
    rev_neg = _run_waiver_review(
        add_token="High Demand WR",
        drop_token="Deep Stash",
        bid=-5,
        target_roster=roster,
        book=book,
        players_meta=meta,
        roster_positions=["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"],
        my_window=_win(),
        fab_claims=_waiver_claims(),
    )
    fab_f = _finding(rev_neg, "fab_calibration")
    assert fab_f.severity == "BLOCKER"
    assert fab_f.summary == "Proposed FAAB bid is invalid (negative)."


def test_review_lineup_out_starter_higher_raw_projection_wording() -> None:
    meta = _lineup_meta()
    meta["wr_out"] = {"full_name": "Out WR", "position": "WR", "status": "Active", "injury_status": "Out"}
    slots = ["QB", "RB", "WR", "FLEX", "BN"]
    pids = ["qb1", "rb1", "wr1", "wr_out", "bn_wr"]
    roster = Roster(
        roster_id=1,
        team_name="Out Starter Team",
        player_ids=pids,
        starters=["qb1", "rb1", "wr1", "wr_out"],
    )
    proj = {
        "qb1": {"pass_yd": 250.0},  # 10.0
        "rb1": {"rush_yd": 100.0},  # 10.0
        "wr1": {"rec": 5.0, "rec_yd": 80.0},  # 13.0
        "wr_out": {"rec": 6.0, "rec_yd": 60.0},  # 12.0 raw, but Out!
        "bn_wr": {"rec": 4.0, "rec_yd": 40.0},  # 8.0 healthy replacement
    }
    wk = _lineup_weekly(
        pids,
        overrides={
            "wr_out": WeeklyPlayer(
                kickoff=_AS_OF + timedelta(hours=2),
                game_status="scheduled",
                injury_status="Out",
                source="s",
            )
        },
    )
    rev = _run_lineup_review(
        target_roster=roster,
        roster_positions=slots,
        players_meta=meta,
        projections=proj,
        weekly=wk,
    )
    plb = _finding(rev, "points_left_on_bench")
    assert plb.severity == "CLEAR"
    assert "matches optimal projected value" not in plb.summary
    assert plb.summary == "No positive points left on bench (current 45 vs optimal 41 pts)."

    # Tiny negative diff (< 0.1) still says "matches optimal projected value".
    base_pids = ["qb1", "rb1", "wr1", "wr2", "bn_wr"]
    base_proj = {
        "qb1": {"pass_yd": 250.0},
        "rb1": {"rush_yd": 100.0},
        "wr1": {"rec": 5.0, "rec_yd": 80.0},
        "wr2": {"rec": 4.0, "rec_yd": 60.0},
        "bn_wr": {"rec": 1.0, "rec_yd": 10.0},
    }
    cur_roster = Roster(
        roster_id=1,
        team_name="Tiny",
        player_ids=base_pids,
        starters=["qb1", "rb1", "wr1", "wr2"],
    )
    opt_tiny_neg = optimal_lineup(
        cur_roster,
        base_proj,
        _LINEUP_SCORING,
        slots,
        meta,
        season="2026",
        week=7,
        weekly=_lineup_weekly(base_pids),
        contingencies=False,
    )
    opt_tiny_neg.slots[-1].points = round(opt_tiny_neg.slots[-1].points - 0.05, 2)
    cur_info = projected_points(cur_roster, base_proj, _LINEUP_SCORING, meta)
    rev_tiny_neg = _run_lineup_review(
        target_roster=cur_roster,
        roster_positions=slots,
        players_meta=meta,
        optimal=opt_tiny_neg,
        current_info=cur_info,
        weekly=_lineup_weekly(base_pids),
    )
    plb_tiny = _finding(rev_tiny_neg, "points_left_on_bench")
    assert plb_tiny.severity == "CLEAR"
    assert "Current lineup matches optimal projected value" in plb_tiny.summary



