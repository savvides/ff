"""The analysis layer - pure functions over the contract + a ValueBook.

No I/O here. Everything is same-input-same-output, which is exactly why the test
suite is deterministic gate tests (see AGENTS.md): roster math and trade math are
deterministic-space work, not latent-space work.
"""

from __future__ import annotations

from ff.analysis.cleanup import audit_roster, designation, ir_eligible_statuses, taxi_eligible
from ff.analysis.depth import (
    depth_chart_multiplier,
    opportunity_score,
    precompute_qb2_promotions,
    precompute_starter_injuries,
)
from ff.analysis.draft import available, my_picks, pick_number
from ff.analysis.fit import detect_status, positional_standing, rank_fits
from ff.analysis.lineup import (
    optimal_lineup,
    project_points,
    projected_points,
    starting_slots,
)
from ff.analysis.movers import find_arbitrage_movers, top_movers, value_redraft_gap
from ff.analysis.news import attach_news_impacts, derive_news_impact
from ff.analysis.picks import pick_ledger, pick_tier, price_pick, resolve_pick_query
from ff.analysis.standings import (
    power_rank_round_draft_orders,
    simulate_round_draft_orders,
    simulate_season,
)
from ff.analysis.roster import value_all_rosters, value_roster
from ff.analysis.trade import (
    analyze_trade,
    apply_site_adjustments,
    evaluate_trade,
    offer_verdict,
    position_deltas,
    secondary_position_deltas,
)
from ff.analysis.waivers import waiver_targets
from ff.analysis.weekly_waivers import weekly_waiver_shortlist
from ff.analysis.window import (
    analyze_league_windows,
    assess_toilet_bowl_incentive,
    detect_season_phase,
    evaluate_trade_filters,
)
from ff.contracts import ArbitrageMover

__all__ = [
    "value_roster",
    "value_all_rosters",
    "analyze_trade",
    "apply_site_adjustments",
    "offer_verdict",
    "evaluate_trade",
    "position_deltas",
    "secondary_position_deltas",
    "waiver_targets",
    "weekly_waiver_shortlist",

    "top_movers",
    "value_redraft_gap",
    "find_arbitrage_movers",
    "ArbitrageMover",
    "optimal_lineup",
    "project_points",
    "projected_points",
    "starting_slots",
    "pick_number",
    "my_picks",
    "available",
    "pick_ledger",
    "simulate_season",
    "simulate_round_draft_orders",
    "power_rank_round_draft_orders",
    "pick_tier",
    "price_pick",
    "resolve_pick_query",
    "rank_fits",
    "detect_status",
    "positional_standing",
    "audit_roster",
    "designation",
    "ir_eligible_statuses",
    "taxi_eligible",
    "depth_chart_multiplier",
    "opportunity_score",
    "precompute_qb2_promotions",
    "precompute_starter_injuries",
    "detect_season_phase",
    "analyze_league_windows",
    "assess_toilet_bowl_incentive",
    "evaluate_trade_filters",
    "attach_news_impacts",
    "derive_news_impact",
]

