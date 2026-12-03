"""Offline unit tests for DecisionReview contracts, posture rollup, and QA validator."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ff.analysis.redteam import (
    EXPECTED_CHECK_IDS,
    LINEUP_CHECK_IDS,
    TRADE_CHECK_IDS,
    WAIVER_CHECK_IDS,
    compute_posture,
    review_trade,
)
from ff.analysis.trade import analyze_trade, offer_verdict
from ff.contracts import (
    Asset,
    DecisionReview,
    FeedStatus,
    Format,
    NewsFlag,
    NewsItem,
    NewsReview,
    PlayerNewsBrief,
    ReviewAction,
    ReviewFinding,
    ReviewSeverity,
    Roster,
    SeasonPhase,
    StandingProjection,
    TeamWindow,
)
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


