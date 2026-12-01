"""Rest-of-season simulation: expected wins, playoff odds, projected draft slot.

Pure and seeded (same input -> same output). Each team's weekly score is drawn
from a normal around its points-per-game, shrunk toward the league mean so a
few hot weeks do not look like a true talent level. Standings sort by wins,
then points for (Sleeper's default tiebreak).

Draft slot follows the common dynasty rule: non-playoff teams pick in reverse
order of standings, playoff teams after them. Playoff results are not simulated,
so playoff teams are ordered by reverse seed.
shortcut: leagues that set draft order by max PF or lottery differ, add a setting if one is needed.
"""

from __future__ import annotations

import random
import statistics
from typing import Dict, List, Optional, Sequence, Tuple

from ff.contracts import Roster, StandingProjection

_SHRINK_GAMES = 3.0  # prior weight: a team's PPG counts fully only after many games
_DEFAULT_SD = 25.0  # typical weekly team-score spread when the sample is too small


def scoring_model(scores: Dict[int, List[float]]) -> Tuple[Dict[int, float], float]:
    """({roster_id: expected weekly score}, weekly sd) from scores to date."""
    played = [x for xs in scores.values() for x in xs]
    if not played:
        return {}, _DEFAULT_SD
    league = statistics.fmean(played)
    means: Dict[int, float] = {}
    resid: List[float] = []
    for rid, xs in scores.items():
        if not xs:
            means[rid] = league
            continue
        m = statistics.fmean(xs)
        means[rid] = league + (m - league) * len(xs) / (len(xs) + _SHRINK_GAMES)
        resid += [x - m for x in xs]
    dof = len(resid) - sum(1 for xs in scores.values() if xs)
    sd = (sum(r * r for r in resid) / dof) ** 0.5 if dof > 0 else _DEFAULT_SD
    return means, sd or _DEFAULT_SD


def _seed_order(rosters: Sequence[Roster], key: Dict[int, Tuple[float, float]],
                playoff_teams: int) -> List[int]:
    """Roster ids best-first; division winners take the top seeds."""
    order = sorted((r.roster_id for r in rosters), key=lambda rid: key[rid], reverse=True)
    division = {r.roster_id: r.division for r in rosters}
    winners: List[int] = []
    seen = set()
    for rid in order:
        d = division[rid]
        if d is not None and d not in seen:
            seen.add(d)
            winners.append(rid)
    winners = winners[:playoff_teams]
    return winners + [rid for rid in order if rid not in winners]


def _run_slot_trials(
    rosters: Sequence[Roster],
    scores: Dict[int, List[float]],
    remaining: Sequence[Sequence[Tuple[int, int]]],
    *,
    playoff_teams: int,
    median_game: bool = False,
    sims: int = 1000,
    seed: int = 0,
) -> Optional[Tuple[Dict[int, float], Dict[int, int], List[List[int]]]]:
    """Run Monte Carlo season trials and return (tot_wins, playoff_counts, draft_orders)."""
    means, sd = scoring_model(scores)
    if not means or not rosters or sims <= 0:
        return None
    rng = random.Random(seed)
    base_w = {r.roster_id: r.wins + r.ties / 2.0 for r in rosters}
    base_pf = {r.roster_id: r.points_for for r in rosters}
    tot_w = dict.fromkeys(base_w, 0.0)
    made = dict.fromkeys(base_w, 0)
    draft_orders: List[List[int]] = []
    for _ in range(sims):
        w = dict(base_w)
        pf = dict(base_pf)
        for week in remaining:
            pts = {rid: rng.gauss(means[rid], sd) for pair in week for rid in pair}
            for a, b in week:
                if pts[a] != pts[b]:
                    w[a if pts[a] > pts[b] else b] += 1
            if median_game and pts:
                cut = statistics.median(pts.values())
                for rid, x in pts.items():
                    w[rid] += x > cut
            for rid, x in pts.items():
                pf[rid] += x
        order = _seed_order(rosters, {rid: (w[rid], pf[rid]) for rid in w}, playoff_teams)
        in_playoffs = order[:playoff_teams]
        for rid in in_playoffs:
            made[rid] += 1
        # Slot 1 goes to the worst non-playoff team; playoff teams pick last.
        draft_orders.append(list(reversed(order[playoff_teams:])) + list(reversed(in_playoffs)))
        for rid in w:
            tot_w[rid] += w[rid]
    return tot_w, made, draft_orders


def simulate_season(rosters: Sequence[Roster], scores: Dict[int, List[float]],
                    remaining: Sequence[Sequence[Tuple[int, int]]], *, playoff_teams: int,
                    median_game: bool = False, sims: int = 4000,
                    seed: int = 0) -> List[StandingProjection]:
    """Project the regular season. `scores` are each team's weekly totals so
    far, `remaining` the unplayed weeks as (roster_id, roster_id) pairings.
    `median_game` adds Sleeper's extra weekly game against the league median.
    Returns best expected finish first; empty when no game has been played."""
    res = _run_slot_trials(
        rosters,
        scores,
        remaining,
        playoff_teams=playoff_teams,
        median_game=median_game,
        sims=sims,
        seed=seed,
    )
    if res is None:
        return []
    tot_w, made, draft_orders = res
    tot_slot = dict.fromkeys(tot_w, 0.0)
    slot_counts: Dict[int, Dict[int, int]] = {rid: {} for rid in tot_w}
    for draft_order in draft_orders:
        for slot, rid in enumerate(draft_order, 1):
            tot_slot[rid] += slot
            slot_counts[rid][slot] = slot_counts[rid].get(slot, 0) + 1
    names = {r.roster_id: r.team_name for r in rosters}
    out = [StandingProjection(roster_id=rid, team_name=names[rid],
                              exp_wins=round(tot_w[rid] / sims, 2),
                              playoff_odds=made[rid] / sims,
                              draft_slot=round(tot_slot[rid] / sims, 2),
                              slot_odds={slot: round(cnt / sims, 4)
                                         for slot, cnt in sorted(slot_counts[rid].items())})
           for rid in tot_w]
    out.sort(key=lambda p: (p.playoff_odds, p.exp_wins), reverse=True)
    return out


def simulate_draft_orders(
    rosters: Sequence[Roster],
    scores: Dict[int, List[float]],
    remaining: Sequence[Sequence[Tuple[int, int]]],
    *,
    playoff_teams: int,
    median_game: bool = False,
    sims: int = 1000,
    seed: int = 0,
) -> List[List[int]]:
    """Return each simulated trial's rookie draft order (slot 1..N of original roster_ids)."""
    res = _run_slot_trials(
        rosters,
        scores,
        remaining,
        playoff_teams=playoff_teams,
        median_game=median_game,
        sims=sims,
        seed=seed,
    )
    return [] if res is None else res[2]


def power_rank_draft_orders(
    power_ranks: Dict[int, Optional[int]],
    *,
    sims: int = 1000,
    seed: int = 0,
) -> List[List[int]]:
    """Generate seeded draft orders from power ranks (1 = best) with Gaussian jitter."""
    if not power_ranks or sims <= 0:
        return []
    mid = (len(power_ranks) + 1) / 2.0
    base = {rid: float(rank) if rank is not None else mid for rid, rank in power_ranks.items()}
    rids = list(power_ranks.keys())
    rng = random.Random(seed)
    return [
        sorted(rids, key=lambda rid: (base[rid] + rng.gauss(0.0, 1.5), rid), reverse=True)
        for _ in range(sims)
    ]
