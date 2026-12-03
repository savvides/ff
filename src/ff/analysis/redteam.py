"""Pure deterministic decision-review checks and posture rollup."""

from __future__ import annotations

from typing import Dict, Sequence, Tuple

from ff.contracts import ReviewAction, ReviewFinding, ReviewPosture

TRADE_CHECK_IDS: Tuple[str, ...] = (
    "asset_resolution",
    "value_edge",
    "offer_realism",
    "strategy_window",
    "roster_impact",
    "pick_sensitivity",
    "news_injury",
)

WAIVER_CHECK_IDS: Tuple[str, ...] = (
    "eligibility",
    "free_slot_check",
    "drop_opportunity_cost",
    "window_fit",
    "fab_calibration",
    "news_injury",
)

LINEUP_CHECK_IDS: Tuple[str, ...] = (
    "starter_legality",
    "points_left_on_bench",
    "tossup_margins",
    "kickoff_flex_trap",
    "waiver_upgrade_check",
    "news_and_window_context",
)

EXPECTED_CHECK_IDS: Dict[ReviewAction, Tuple[str, ...]] = {
    "trade": TRADE_CHECK_IDS,
    "waiver": WAIVER_CHECK_IDS,
    "lineup": LINEUP_CHECK_IDS,
}


def compute_posture(findings: Sequence[ReviewFinding]) -> ReviewPosture:
    """Roll up finding severities into a single deterministic decision posture."""
    if any(f.severity == "BLOCKER" for f in findings):
        return "BLOCKED"
    risk_count = sum(1 for f in findings if f.severity == "RISK")
    unknown_count = sum(1 for f in findings if f.severity == "UNKNOWN")
    watch_count = sum(1 for f in findings if f.severity == "WATCH")
    if risk_count >= 2 or (risk_count == 1 and unknown_count >= 1):
        return "RETHINK"
    if risk_count >= 1 or watch_count >= 1 or unknown_count >= 1:
        return "CAUTION"
    return "GO"
