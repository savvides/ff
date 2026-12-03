"""Offline unit tests for DecisionReview contracts, posture rollup, and QA validator."""

from __future__ import annotations

from ff.analysis.redteam import (
    EXPECTED_CHECK_IDS,
    LINEUP_CHECK_IDS,
    TRADE_CHECK_IDS,
    WAIVER_CHECK_IDS,
    compute_posture,
)
from ff.contracts import DecisionReview, ReviewAction, ReviewFinding, ReviewSeverity
from ff.qa import run_qa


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

