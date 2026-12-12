"""Trade stance for a team, and the players that stance says to sell or buy.

Pure. The stance comes from this season's playoff odds when games exist (a team
with no path to the playoffs gains nothing from points scored this year), else
from roster strength. Sell and buy signals use two things the value book
already carries: age against the point where each position's production
typically falls off, and the gap between a player's dynasty and redraft value
(what he is worth to a team that only cares about this season).

Decline ages follow published aging studies: running backs fall off steeply in
their late twenties, receivers and tight ends hold up to around 29-30, and
quarterbacks age slowest. Values lead the decline, so a player is flagged one
year before it.
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Sequence, Set, Tuple

from ff.analysis.fit import detect_status
from ff.analysis.movers import value_redraft_gap
from ff.analysis.window import assess_toilet_bowl_incentive
from ff.contracts import Asset, DraftOrderRules, Roster, RosterValuation, StandingProjection, TeamPicks
from ff.values import ValueBook

DECLINE_AGE = {"RB": 27, "WR": 29, "TE": 30, "QB": 33}
_GAP = 15.0  # % dynasty-vs-redraft gap that counts as a real premium
_FUTURE_SHARE = 0.25  # share of dynasty value not backed by this season's production
_YOUNG = {"QB": 26}  # default 24
_TOILET_BOWL_MIN_COST = 250
_TOILET_BOWL_MAX_COST = 2500


def trade_stance(
    power_rank: Optional[int],
    num_teams: int,
    playoff_odds: Optional[float],
    *,
    toilet_bowl_signal: Optional[str] = None,
) -> str:
    """'seller', 'buyer', 'hold', or 'toilet_bowl'."""
    if playoff_odds is not None:
        if playoff_odds < 0.10:
            if toilet_bowl_signal == "WIN_TOILET_BOWL":
                return "toilet_bowl"
            return "seller"
        return "buyer" if playoff_odds >= 0.50 else "hold"
    return {"rebuild": "seller", "contend": "buyer"}.get(detect_status(power_rank, num_teams), "hold")


def trade_partner_ids(
    me_roster_id: int,
    stance: str,
    rosters: Sequence[Roster],
    valuations: Sequence[RosterValuation],
    sim: Sequence[StandingProjection],
    ledger: Optional[Sequence[TeamPicks]],
    draft_order: Optional[DraftOrderRules],
    next_season: str,
) -> Set[str]:
    """Player ids on rosters going the other way (a seller's partners are the
    buyers); every other roster when no team qualifies. Free agents never count."""
    odds = {p.roster_id: p.playoff_odds for p in sim}
    winner_adv = draft_order is not None and draft_order.toilet_bowl_advances == "winner"
    other = {"seller": "buyer", "buyer": "seller"}.get(stance)
    wanted = {other} if other else ({"buyer", "seller"} if stance == "toilet_bowl" else set())

    def _stance(v: RosterValuation) -> str:
        tb = assess_toilet_bowl_incentive(
            v.roster_id, rosters, sim, ledger, draft_order, next_season=next_season
        ) if winner_adv else None
        return trade_stance(v.power_rank, len(rosters), odds.get(v.roster_id),
                            toilet_bowl_signal=tb.signal if tb is not None else None)

    by_id = {r.roster_id: r for r in rosters}
    partners = [by_id[v.roster_id] for v in valuations
                if v.roster_id in by_id and v.roster_id != me_roster_id and _stance(v) in wanted]
    return {pid for r in (partners or [r for r in rosters if r.roster_id != me_roster_id]) for pid in r.player_ids}


def sell_candidates(assets: Iterable[Asset], stance: str, *,
                    min_value: int = 1000) -> List[Tuple[Asset, str]]:
    """(asset, why) on your roster worth shopping, most valuable first. A buyer
    sells nothing: the veterans this would flag are the ones winning for him."""
    if stance == "buyer":
        return []
    out: List[Tuple[Asset, str]] = []
    for a in assets:
        if a.is_pick or a.value < min_value:
            continue
        why = []
        decline = DECLINE_AGE.get(a.position or "")
        if decline and a.age is not None and a.age >= decline - 1:
            note = f"age {a.age:.0f}, {a.position}s decline from about {decline}"
            if stance == "toilet_bowl":
                note += " (needed for toilet bowl if starting; shop after Weeks 15-17)"
            why.append(note)
        gap = value_redraft_gap(a, min_value)
        if stance == "seller" and gap is not None and gap <= -_GAP:
            premium = ((a.redraft_value or 0) - a.value) / a.value * 100
            why.append(f"worth {premium:.0f}% more to a team winning now")
        if why:
            out.append((a, "; ".join(why)))
    out.sort(key=lambda x: x[0].value, reverse=True)
    return out


def buy_candidates(book: ValueBook, exclude: Set[str], stance: str, *,
                   min_value: int = 1500, limit: int = 8) -> List[Tuple[Asset, str]]:
    """(asset, why) to target, skipping ids in `exclude`. A seller wants young
    players whose price is mostly future value (a contender gives up few points
    by moving them); a buyer wants production priced below its points; a
    toilet-bowl team wants young future value plus affordable short-term points."""
    floor = min(min_value, _TOILET_BOWL_MIN_COST) if stance == "toilet_bowl" else min_value
    out: List[Tuple[Asset, float, str]] = []
    for a in book.assets:
        if a.is_pick or a.id in exclude or a.value < floor or a.value <= 0 or a.redraft_value is None:
            continue
        gap = value_redraft_gap(a, floor)
        future = (a.value - a.redraft_value) / a.value
        if stance in ("seller", "toilet_bowl") and a.value >= min_value \
                and future >= _FUTURE_SHARE and a.age is not None \
                and a.age <= _YOUNG.get(a.position or "", 24):
            out.append((a, float(a.value), f"age {a.age:.0f}, {future:.0%} of his price is future value"))
        elif stance == "toilet_bowl" and a.value <= _TOILET_BOWL_MAX_COST \
                and gap is not None and gap <= -_GAP and a.redraft_value > a.value:
            out.append((a, float(a.redraft_value),
                        f"cheap toilet-bowl points (redraft {a.redraft_value:,}, costs {a.value:,})"))
        elif stance == "buyer" and gap is not None and gap <= -_GAP:
            out.append((a, float(a.redraft_value or 0),
                        f"scores like a {a.redraft_value:,} player, costs {a.value:,}"))
    out.sort(key=lambda x: x[1], reverse=True)
    return [(a, why) for a, _, why in out[:limit]]
