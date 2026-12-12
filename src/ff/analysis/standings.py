"""Rest-of-season simulation: expected wins, playoff odds, projected draft slot.

Pure and seeded (same input -> same output). Each team's weekly score is drawn
from a normal around its points-per-game, shrunk toward the league mean so a
few hot weeks do not look like a true talent level. Standings sort by wins,
then points for (Sleeper's default tiebreak).

Supports both reverse-standings draft order across all rounds and Round 1
toilet-bowl lottery (live `losers_bracket` or synthetic bracket) paired with
reverse-standings later rounds.
"""

from __future__ import annotations

import random
import statistics
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ff.contracts import DraftOrderRules, Roster, StandingProjection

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


def _seed_order(
    rosters: Sequence[Roster],
    key: Dict[int, Tuple[float, float]],
    playoff_teams: int,
) -> List[int]:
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


def _validate_draft_order(
    num_teams: int,
    playoff_teams: int,
    draft_order: Optional[DraftOrderRules],
) -> None:
    if draft_order is None or draft_order.round1_mode != "toilet_bowl_lottery":
        return
    non_playoff = num_teams - playoff_teams
    if non_playoff <= 0:
        raise ValueError(
            f"toilet_bowl_lottery requires non-playoff teams, got {num_teams} teams "
            f"with {playoff_teams} playoff teams. Use `ff config set-draft-order reverse-standings`."
        )
    if len(draft_order.lottery_weights) != non_playoff:
        raise ValueError(
            f"toilet_bowl_lottery has {len(draft_order.lottery_weights)} lottery_weights "
            f"for {non_playoff} non-playoff teams ({num_teams} teams, {playoff_teams} playoff). "
            f"Update with `ff config set-draft-order toilet-bowl-lottery --weights ...` "
            f"supplying {non_playoff} comma-separated weights."
        )


def _as_int(val: Any) -> Optional[int]:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _play_game(
    a: int,
    b: int,
    means: Dict[int, float],
    sd: float,
    rng: random.Random,
    seed_rank: Dict[int, int],
    *,
    advances: str = "winner",
    fallback_mean: float = 0.0,
) -> Tuple[int, int]:
    """Simulate one matchup and return (advancer, other) for `advances`."""
    pa = rng.gauss(means.get(a, fallback_mean), sd)
    pb = rng.gauss(means.get(b, fallback_mean), sd)
    if pa > pb or (pa == pb and seed_rank.get(a, 0) <= seed_rank.get(b, 0)):
        winner, loser = a, b
    else:
        winner, loser = b, a
    return (winner, loser) if advances == "winner" else (loser, winner)


def _valid_live_bracket_rows(
    live_bracket: Optional[Sequence[Dict[str, Any]]],
    non_playoff_set: Set[int],
) -> Optional[List[Dict[str, Any]]]:
    """Validate and `(r, m)`-sort Sleeper `losers_bracket` rows, or return None on incomplete/skeleton data."""
    if not live_bracket:
        return None
    sortable: List[Tuple[int, int, Dict[str, Any]]] = []
    match_ids: Set[int] = set()
    for row in live_bracket:
        if not isinstance(row, dict):
            return None
        r, m = _as_int(row.get("r")), _as_int(row.get("m"))
        if r is None or m is None or m in match_ids:
            return None
        match_ids.add(m)
        sortable.append((r, m, row))
    sortable.sort(key=lambda item: (item[0], item[1]))
    rows = [item[2] for item in sortable]

    placement_ids: List[int] = []
    for row in rows:
        p = _as_int(row.get("p"))
        if p is not None and p >= 1:
            placement_ids.append(p)
    if 2 * len(placement_ids) != len(non_playoff_set):
        return None
    if len(set(placement_ids)) != len(placement_ids):
        return None

    seen_matches: Set[int] = set()
    for row in rows:
        for key in ("t1", "t2"):
            src = row.get(f"{key}_from")
            if isinstance(src, dict):
                if "w" in src:
                    ref = _as_int(src["w"])
                elif "l" in src:
                    ref = _as_int(src["l"])
                else:
                    return None
                if ref is None or ref not in seen_matches:
                    return None
            else:
                val = _as_int(row.get(key))
                if val is None or val not in non_playoff_set:
                    return None
        raw_w, raw_l = row.get("w"), row.get("l")
        if raw_w is not None and raw_l is not None:
            w_val, l_val = _as_int(raw_w), _as_int(raw_l)
            if (
                w_val is None
                or l_val is None
                or w_val == l_val
                or w_val not in non_playoff_set
                or l_val not in non_playoff_set
            ):
                return None
        m = _as_int(row.get("m"))
        assert m is not None
        seen_matches.add(m)
    return rows


def _resolve_live_bracket(
    rows: Sequence[Dict[str, Any]],
    non_playoff_set: Set[int],
    means: Dict[int, float],
    sd: float,
    rng: random.Random,
    seed_rank: Dict[int, int],
    *,
    advances: str,
    fallback_mean: float,
) -> Optional[List[int]]:
    """Resolve a structurally valid live `losers_bracket` into `[1st..Kth]` finish order."""
    outcomes: Dict[int, Tuple[int, int]] = {}
    placement_rows: List[Tuple[int, int]] = []
    for row in rows:
        m = _as_int(row.get("m"))
        if m is None:
            return None
        resolved: List[int] = []
        for key in ("t1", "t2"):
            src = row.get(f"{key}_from")
            if isinstance(src, dict):
                ref = _as_int(src["w"]) if "w" in src else _as_int(src["l"])
                if ref is None:
                    return None
                team = outcomes[ref][0] if "w" in src else outcomes[ref][1]
            else:
                val = _as_int(row.get(key))
                if val is None:
                    return None
                team = val
            resolved.append(team)
        t1, t2 = resolved
        if t1 == t2:
            return None
        w_val, l_val = _as_int(row.get("w")), _as_int(row.get("l"))
        if w_val is not None and l_val is not None:
            if {w_val, l_val} != {t1, t2}:
                return None
            outcomes[m] = (w_val, l_val)
        else:
            outcomes[m] = _play_game(
                t1,
                t2,
                means,
                sd,
                rng,
                seed_rank,
                advances="winner",
                fallback_mean=fallback_mean,
            )
        p_val = _as_int(row.get("p"))
        if p_val is not None and p_val >= 1:
            placement_rows.append((p_val, m))

    placement_rows.sort(key=lambda item: item[0])
    placed: List[int] = []
    for _, m in placement_rows:
        winner, loser = outcomes[m]
        placed.extend((winner, loser) if advances == "winner" else (loser, winner))
    if len(placed) != len(non_playoff_set) or set(placed) != non_playoff_set:
        return None
    return placed


def _place_synthetic_bracket(
    seeds: Sequence[int],
    means: Dict[int, float],
    sd: float,
    rng: random.Random,
    seed_rank: Dict[int, int],
    *,
    advances: str,
    fallback_mean: float,
) -> List[int]:
    """Play a single-elimination placement bracket for `seeds` (best-to-worst)."""
    n = len(seeds)
    if n == 0:
        return []
    if n == 1:
        return [seeds[0]]
    if n == 2:
        a, b = _play_game(
            seeds[0],
            seeds[1],
            means,
            sd,
            rng,
            seed_rank,
            advances=advances,
            fallback_mean=fallback_mean,
        )
        return [a, b]
    if n == 6:
        s1, s2, s3, s4, s5, s6 = seeds
        adv1, oth1 = _play_game(
            s4, s5, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        adv2, oth2 = _play_game(
            s3, s6, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        adv3, oth3 = _play_game(
            s1, adv1, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        adv4, oth4 = _play_game(
            s2, adv2, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        adv5, oth5 = _play_game(
            oth1, oth2, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        adv6, oth6 = _play_game(
            adv3, adv4, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        adv7, oth7 = _play_game(
            oth3, oth4, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
        )
        return [adv6, oth6, adv7, oth7, adv5, oth5]

    bracket_size = 1 << (n - 1).bit_length()
    byes = bracket_size - n
    advancers = list(seeds[:byes])
    others: List[int] = []
    rem = seeds[byes:]
    for i in range(len(rem) // 2):
        adv, oth = _play_game(
            rem[i],
            rem[-1 - i],
            means,
            sd,
            rng,
            seed_rank,
            advances=advances,
            fallback_mean=fallback_mean,
        )
        advancers.append(adv)
        others.append(oth)
    return _place_synthetic_bracket(
        advancers, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
    ) + _place_synthetic_bracket(
        others, means, sd, rng, seed_rank, advances=advances, fallback_mean=fallback_mean
    )


def _simulate_toilet_bowl(
    non_playoff_seeds: Sequence[int],
    means: Dict[int, float],
    sd: float,
    rng: random.Random,
    *,
    advances: str,
    live_bracket: Optional[Sequence[Dict[str, Any]]] = None,
    fallback_mean: float = 0.0,
) -> List[int]:
    """Resolve `[1st..Kth]` toilet-bowl finish order for `non_playoff_seeds` (best-to-worst)."""
    seed_rank = {rid: idx for idx, rid in enumerate(non_playoff_seeds)}
    non_playoff_set = set(non_playoff_seeds)
    rows = _valid_live_bracket_rows(live_bracket, non_playoff_set)
    if rows is not None:
        placed = _resolve_live_bracket(
            rows,
            non_playoff_set,
            means,
            sd,
            rng,
            seed_rank,
            advances=advances,
            fallback_mean=fallback_mean,
        )
        if placed is not None:
            return placed
    return _place_synthetic_bracket(
        non_playoff_seeds,
        means,
        sd,
        rng,
        seed_rank,
        advances=advances,
        fallback_mean=fallback_mean,
    )


def _draw_lottery_order(
    tb_finish: Sequence[int],
    weights: Sequence[int],
    rng: random.Random,
) -> List[int]:
    """Sequential weighted sampling without replacement across all non-playoff slots."""
    pool = list(zip(tb_finish, weights))
    drawn: List[int] = []
    while len(pool) > 1:
        total = sum(w for _, w in pool)
        u = rng.uniform(0.0, float(total))
        acc = 0.0
        chosen = len(pool) - 1
        for idx, (_, w) in enumerate(pool):
            acc += w
            if u <= acc:
                chosen = idx
                break
        rid, _ = pool.pop(chosen)
        drawn.append(rid)
    if pool:
        drawn.append(pool[0][0])
    return drawn


def _tally_slot_orders(
    tot_w: Dict[int, float],
    orders: Sequence[Sequence[int]],
) -> Tuple[Dict[int, float], Dict[int, Dict[int, int]]]:
    tot_slot = dict.fromkeys(tot_w, 0.0)
    slot_counts: Dict[int, Dict[int, int]] = {rid: {} for rid in tot_w}
    for order in orders:
        for slot, rid in enumerate(order, 1):
            tot_slot[rid] += slot
            slot_counts[rid][slot] = slot_counts[rid].get(slot, 0) + 1
    return tot_slot, slot_counts


def _run_slot_trials(
    rosters: Sequence[Roster],
    scores: Dict[int, List[float]],
    remaining: Sequence[Sequence[Tuple[int, int]]],
    *,
    playoff_teams: int,
    median_game: bool = False,
    sims: int = 1000,
    seed: int = 0,
    draft_order: Optional[DraftOrderRules] = None,
    losers_bracket: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[Tuple[Dict[int, float], Dict[int, int], List[List[int]], List[List[int]]]]:
    """Run Monte Carlo season trials and return (tot_wins, playoff_counts, r1_orders, later_orders)."""
    if rosters:
        _validate_draft_order(len(rosters), playoff_teams, draft_order)
    means, sd = scoring_model(scores)
    if not means or not rosters or sims <= 0:
        return None
    fallback_mean = statistics.fmean(means.values())
    use_lottery = draft_order is not None and draft_order.round1_mode == "toilet_bowl_lottery"
    rng = random.Random(seed)
    base_w = {r.roster_id: r.wins + r.ties / 2.0 for r in rosters}
    base_pf = {r.roster_id: r.points_for for r in rosters}
    tot_w = dict.fromkeys(base_w, 0.0)
    made = dict.fromkeys(base_w, 0)
    r1_orders: List[List[int]] = []
    later_orders: List[List[int]] = []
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
        non_playoff_seeds = order[playoff_teams:]
        for rid in in_playoffs:
            made[rid] += 1
        # Slot 1 goes to the worst non-playoff team; playoff teams pick last.
        later_order = list(reversed(non_playoff_seeds)) + list(reversed(in_playoffs))
        later_orders.append(later_order)
        if use_lottery:
            assert draft_order is not None
            tb_finish = _simulate_toilet_bowl(
                non_playoff_seeds,
                means,
                sd,
                rng,
                advances=draft_order.toilet_bowl_advances,
                live_bracket=losers_bracket,
                fallback_mean=fallback_mean,
            )
            r1_non_playoff = _draw_lottery_order(tb_finish, draft_order.lottery_weights, rng)
            r1_orders.append(r1_non_playoff + list(reversed(in_playoffs)))
        else:
            r1_orders.append(list(later_order))
        for rid in w:
            tot_w[rid] += w[rid]
    return tot_w, made, r1_orders, later_orders


def simulate_season(
    rosters: Sequence[Roster],
    scores: Dict[int, List[float]],
    remaining: Sequence[Sequence[Tuple[int, int]]],
    *,
    playoff_teams: int,
    median_game: bool = False,
    sims: int = 4000,
    seed: int = 0,
    draft_order: Optional[DraftOrderRules] = None,
    losers_bracket: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[StandingProjection]:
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
        draft_order=draft_order,
        losers_bracket=losers_bracket,
    )
    if res is None:
        return []
    tot_w, made, r1_orders, later_orders = res
    use_lottery = draft_order is not None and draft_order.round1_mode == "toilet_bowl_lottery"
    tot_r1, r1_counts = _tally_slot_orders(tot_w, r1_orders)
    tot_later, later_counts = _tally_slot_orders(tot_w, later_orders) if use_lottery else ({}, {})
    names = {r.roster_id: r.team_name for r in rosters}
    out: List[StandingProjection] = []
    for rid in tot_w:
        r1_odds = {slot: round(cnt / sims, 4) for slot, cnt in sorted(r1_counts[rid].items())}
        later_slot = round(tot_later[rid] / sims, 2) if use_lottery else None
        later_odds = (
            {slot: round(cnt / sims, 4) for slot, cnt in sorted(later_counts[rid].items())}
            if use_lottery
            else {}
        )
        odds_101 = round(r1_counts[rid].get(1, 0) / sims, 4) if use_lottery else None
        out.append(
            StandingProjection(
                roster_id=rid,
                team_name=names[rid],
                exp_wins=round(tot_w[rid] / sims, 2),
                playoff_odds=made[rid] / sims,
                draft_slot=round(tot_r1[rid] / sims, 2),
                slot_odds=r1_odds,
                later_draft_slot=later_slot,
                later_slot_odds=later_odds,
                lottery_odds_101=odds_101,
            )
        )
    out.sort(key=lambda p: (p.playoff_odds, p.exp_wins), reverse=True)
    return out


def simulate_round_draft_orders(
    rosters: Sequence[Roster],
    scores: Dict[int, List[float]],
    remaining: Sequence[Sequence[Tuple[int, int]]],
    *,
    playoff_teams: int,
    median_game: bool = False,
    sims: int = 1000,
    seed: int = 0,
    draft_order: Optional[DraftOrderRules] = None,
    losers_bracket: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[List[List[int]], List[List[int]]]:
    """Return each simulated trial's (round_1_orders, later_round_orders)."""
    res = _run_slot_trials(
        rosters,
        scores,
        remaining,
        playoff_teams=playoff_teams,
        median_game=median_game,
        sims=sims,
        seed=seed,
        draft_order=draft_order,
        losers_bracket=losers_bracket,
    )
    return ([], []) if res is None else (res[2], res[3])


def simulate_draft_orders(
    rosters: Sequence[Roster],
    scores: Dict[int, List[float]],
    remaining: Sequence[Sequence[Tuple[int, int]]],
    *,
    playoff_teams: int,
    median_game: bool = False,
    sims: int = 1000,
    seed: int = 0,
    draft_order: Optional[DraftOrderRules] = None,
    losers_bracket: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[List[int]]:
    """Return each simulated trial's Round 1 rookie draft order (slot 1..N of original roster_ids)."""
    return simulate_round_draft_orders(
        rosters,
        scores,
        remaining,
        playoff_teams=playoff_teams,
        median_game=median_game,
        sims=sims,
        seed=seed,
        draft_order=draft_order,
        losers_bracket=losers_bracket,
    )[0]


def power_rank_round_draft_orders(
    power_ranks: Dict[int, Optional[int]],
    *,
    playoff_teams: int = 0,
    draft_order: Optional[DraftOrderRules] = None,
    sims: int = 1000,
    seed: int = 0,
) -> Tuple[List[List[int]], List[List[int]]]:
    """Generate seeded (round_1_orders, later_round_orders) from power ranks (1 = best)."""
    if not power_ranks or sims <= 0:
        return [], []
    use_lottery = (
        draft_order is not None
        and draft_order.round1_mode == "toilet_bowl_lottery"
        and playoff_teams > 0
    )
    if use_lottery:
        _validate_draft_order(len(power_ranks), playoff_teams, draft_order)
    mid = (len(power_ranks) + 1) / 2.0
    base = {rid: float(rank) if rank is not None else mid for rid, rank in power_ranks.items()}
    strength = {rid: len(power_ranks) + 1.0 - rank for rid, rank in base.items()}
    rids = list(power_ranks.keys())
    rng = random.Random(seed)
    r1_orders: List[List[int]] = []
    later_orders: List[List[int]] = []
    for _ in range(sims):
        later_order = sorted(
            rids, key=lambda rid: (base[rid] + rng.gauss(0.0, 1.5), rid), reverse=True
        )
        later_orders.append(later_order)
        if use_lottery:
            assert draft_order is not None
            best_to_worst = list(reversed(later_order))
            in_playoffs = best_to_worst[:playoff_teams]
            non_playoff_seeds = best_to_worst[playoff_teams:]
            tb_finish = _simulate_toilet_bowl(
                non_playoff_seeds,
                strength,
                1.5,
                rng,
                advances=draft_order.toilet_bowl_advances,
                live_bracket=None,
                fallback_mean=mid,
            )
            r1_non_playoff = _draw_lottery_order(tb_finish, draft_order.lottery_weights, rng)
            r1_orders.append(r1_non_playoff + list(reversed(in_playoffs)))
        else:
            r1_orders.append(list(later_order))
    return r1_orders, later_orders


def power_rank_draft_orders(
    power_ranks: Dict[int, Optional[int]],
    *,
    playoff_teams: int = 0,
    draft_order: Optional[DraftOrderRules] = None,
    sims: int = 1000,
    seed: int = 0,
) -> List[List[int]]:
    """Generate seeded Round 1 draft orders from power ranks (1 = best) with Gaussian jitter."""
    return power_rank_round_draft_orders(
        power_ranks,
        playoff_teams=playoff_teams,
        draft_order=draft_order,
        sims=sims,
        seed=seed,
    )[0]


def finish_ranks_by_round(
    sim: Sequence[StandingProjection],
    valuations: Sequence[Any],
) -> Tuple[Dict[int, Optional[int]], Optional[Dict[int, Optional[int]]], str]:
    """(later_ranks, round1_ranks, basis) for tiering next year's picks (1 = best finish)."""
    if not sim:
        return {v.roster_id: v.power_rank for v in valuations}, None, "power rank"
    if any(p.later_draft_slot is not None for p in sim):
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
        return (
            later_ranks,
            round1_ranks,
            "projected finish (R1 toilet-bowl lottery, R2-4 reverse standings)",
        )
    order = sorted(sim, key=lambda p: (p.draft_slot, p.roster_id), reverse=True)
    return {p.roster_id: i for i, p in enumerate(order, 1)}, None, "projected finish"


def league_draft_orders(
    rosters: Sequence[Roster],
    valuations: Sequence[Any],
    schedule: Optional[Tuple[Dict[int, List[float]], Sequence[Sequence[Tuple[int, int]]], int, bool]],
    *,
    playoff_teams: int,
    draft_order: DraftOrderRules,
    sims: int,
    losers_bracket: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[List[List[int]], Optional[List[List[int]]], int, bool]:
    """(round1_orders, later_orders, playoff_teams, simulated) for the next rookie draft.

    Simulates the rest of the season from `schedule` (scores, remaining, playoff_teams,
    median_game); with no schedule or no games yet, falls back to power-rank orders.
    `later_orders` is None unless the league uses the toilet-bowl lottery."""
    is_lottery = draft_order.round1_mode == "toilet_bowl_lottery"
    r1: List[List[int]] = []
    later: List[List[int]] = []
    if schedule is not None:
        scores, remaining, po_teams, median = schedule
        playoff_teams = int(po_teams or playoff_teams)
        r1, later = simulate_round_draft_orders(
            rosters, scores, remaining, playoff_teams=playoff_teams, median_game=median,
            sims=sims, seed=0, draft_order=draft_order,
            losers_bracket=losers_bracket if is_lottery else None,
        )
    simulated = bool(r1)
    if not r1:
        r1, later = power_rank_round_draft_orders(
            {v.roster_id: v.power_rank for v in valuations},
            playoff_teams=playoff_teams, draft_order=draft_order, sims=sims, seed=0,
        )
    return r1, (later or None) if is_lottery else None, playoff_teams, simulated
