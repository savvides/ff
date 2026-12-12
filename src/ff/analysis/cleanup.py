"""Roster-cleanup audit: capacity vs fill, plus drop and taxi-move suggestions.

Pure and deterministic (same input -> same output), so it is gate-tested, not
evaluated. The one judgment this encodes is the distinction that actually matters
when you need waiver room: only starter/bench players occupy an *active* slot, so
dropping a taxi/IR player frees a taxi/IR slot but adds NO room for a waiver add.
The levers are therefore surfaced separately:
  * drop candidates  - non-starters ranked worst-first (each flagged whether the
                       drop frees an active slot)
  * IR candidates    - active players whose designation the league lets onto IR,
                       moved there to free an active slot without dropping anyone
  * taxi candidates  - taxi-eligible bench players that could be stashed to free
                       an active slot without dropping anyone
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, List, Optional

from ff.analysis.depth import (
    opportunity_score,
    precompute_qb2_promotions,
    precompute_starter_injuries,
)
from ff.contracts import Roster, RosterAudit, RosterSlot
from ff.sleeper import player_name
from ff.values import ValueBook

# Slots in roster_positions that are not active starting slots.
_NON_STARTER = {"BN", "TAXI", "IR"}

# Sleeper IR rules, lowercased: designations that may always sit on IR, and the
# ones each `reserve_allow_*` league setting adds.
_ALWAYS_IR = {"ir", "injured reserve", "pup", "physically unable to perform"}
_RESERVE_ALLOW = {"out": {"out"}, "sus": {"sus", "suspended"}, "doubtful": {"doubtful"},
                  "na": {"na", "inactive"}, "dnr": {"dnr"}, "cov": {"cov"}}
# Roster statuses that override a player's injury tag as the designation.
_STATUS_DESIGNATIONS = {"Injured Reserve", "Suspended", "PUP", "Inactive"}
# IR suggestions go longest-expected-absence first.
_IR_ORDER = {"ir": 0, "injured reserve": 0, "pup": 0, "physically unable to perform": 0,
             "sus": 1, "suspended": 1, "na": 2, "inactive": 2, "dnr": 2, "cov": 2,
             "out": 3, "doubtful": 4}


def designation(row: Dict[str, Any]) -> Optional[str]:
    """A player's current Sleeper designation: the roster status when that is a
    reserve list (IR, Suspended, PUP, Inactive), else the injury tag."""
    if row.get("status") == "Inactive" and row.get("injury_status") == "IR":
        return "IR"  # Sleeper marks real IR players status Inactive + injury_status IR
    if row.get("status") in _STATUS_DESIGNATIONS:
        return row["status"]
    return row.get("injury_status")


def ir_eligible_statuses(settings: Dict[str, Any]) -> FrozenSet[str]:
    """Lowercased designations this league lets onto IR: IR and PUP always, plus
    each designation a `reserve_allow_*` setting turns on."""
    allowed = set(_ALWAYS_IR)
    for key, statuses in _RESERVE_ALLOW.items():
        if settings.get("reserve_allow_" + key):
            allowed |= statuses
    return frozenset(allowed)


def taxi_eligible(
    years_exp: Optional[int],
    *,
    allow_vets: bool,
    taxi_years: Optional[int],
) -> bool:
    """Whether a player may be stashed on the taxi squad.

    Sleeper's taxi rules: if the league allows veterans (`taxi_allow_vets`), any
    player qualifies. Otherwise a player qualifies only inside the rookie window,
    i.e. experience <= `taxi_years` (and `taxi_years` unset means rookies only).
    Unknown experience is treated as ineligible (conservative: never suggest a
    move the league might reject).
    """
    if allow_vets:
        return True
    if years_exp is None:
        return False
    if taxi_years is not None:
        return years_exp <= taxi_years
    return years_exp == 0


def audit_roster(
    roster: Roster,
    book: ValueBook,
    players_meta: Optional[Dict[str, Any]] = None,
    *,
    roster_positions: Optional[List[str]] = None,
    taxi_slots: int = 0,
    reserve_slots: int = 0,
    taxi_allow_vets: bool = False,
    taxi_years: Optional[int] = None,
    is_superflex: bool = True,
    drop_limit: int = 8,
    ir_statuses: FrozenSet[str] = frozenset(),
) -> RosterAudit:
    """Categorize every player, compute capacity, and rank drop / IR / taxi moves.

    `ir_statuses` is the league's IR rule (`ir_eligible_statuses(settings)`);
    empty means no IR suggestions."""
    roster_positions = roster_positions or []
    starter_cap = sum(1 for p in roster_positions if p not in _NON_STARTER)
    bench_cap = roster_positions.count("BN")

    starter_set = set(roster.starters)
    taxi_set = set(roster.taxi)
    reserve_set = set(roster.reserve)
    qb2_promoted = precompute_qb2_promotions(players_meta)
    starter_injuries = precompute_starter_injuries(players_meta)

    slots: List[RosterSlot] = []
    for pid in roster.player_ids:
        m = (players_meta or {}).get(pid, {})
        valued = book.value_for_sleeper_id(pid)
        # Category precedence: a player can appear in both `starters` and `taxi`
        # only through bad data; taxi/IR win because they define slot occupancy.
        if pid in taxi_set:
            cat = "TAXI"
        elif pid in reserve_set:
            cat = "IR"
        elif pid in starter_set:
            cat = "START"
        else:
            cat = "BENCH"
        years_exp = m.get("years_exp")
        team = m.get("team")
        depth_chart_order = 2 if str(pid) in qb2_promoted else m.get("depth_chart_order")
        pos = valued.position if valued else m.get("position")
        val = valued.value if valued else 0
        starter_inj = (
            starter_injuries.get((team, pos))
            if team and pos and depth_chart_order == 2
            else None
        )
        age = valued.age if valued and valued.age is not None else m.get("age")
        opp_score = opportunity_score(
            val,
            pos,
            depth_chart_order,
            team,
            is_superflex=is_superflex,
            injury_status=m.get("injury_status"),
            status=m.get("status"),
            starter_injury=starter_inj,
            injury_body_part=m.get("injury_body_part"),
            age=age,
            years_exp=years_exp,
            secondary_value=valued.secondary_value if valued else None,
        )
        slots.append(RosterSlot(
            player_id=pid,
            name=valued.name if valued else player_name(pid, players_meta),
            position=pos,
            team=team,
            depth_chart_order=depth_chart_order,
            age=age,
            years_exp=years_exp,
            value=val,
            opportunity_score=opp_score,
            trend_30day=valued.trend_30day if valued else None,
            slot=cat,
            taxi_eligible=taxi_eligible(
                years_exp, allow_vets=taxi_allow_vets, taxi_years=taxi_years),
            injury_status=designation(m),
        ))

    audit = RosterAudit(
        team_name=roster.team_name,
        starter_cap=starter_cap,
        bench_cap=bench_cap,
        taxi_cap=taxi_slots,
        ir_cap=reserve_slots,
        slots=slots,
    )

    # Drop candidates: never a current starter (you do not cut a starter to add a
    # free agent). Worst-first = lowest opportunity score (dynasty value x depth chart),
    # then oldest, then most experienced (least rebuild upside).
    # Tie-break by name keeps the order stable.
    non_starters = [s for s in slots if s.slot != "START"]
    non_starters.sort(key=lambda s: (
        s.opportunity_score if s.opportunity_score is not None else s.value,
        -(s.age or 0),
        -(s.years_exp if s.years_exp is not None else -1),
        s.name,
    ))
    audit.drop_candidates = non_starters[:drop_limit]

    # IR candidates: active players whose designation the league lets onto IR,
    # capped at open IR slots. Healthy scratches (Out, "Coach's Decision") are
    # skipped: that tag flips week to week, and an IR occupant whose designation
    # clears blocks every add and drop until moved back.
    ir_eligible = [
        s for s in slots
        if s.is_active and (s.injury_status or "").lower() in ir_statuses
        and (players_meta or {}).get(s.player_id, {}).get("injury_body_part") != "Coach's Decision"
    ]
    ir_eligible.sort(key=lambda s: (_IR_ORDER.get((s.injury_status or "").lower(), 5), -s.value, s.name))
    audit.ir_candidates = ir_eligible[:max(0, audit.ir_open)]
    ir_ids = {s.player_id for s in audit.ir_candidates}

    # Taxi candidates: eligible bench players, best-first, capped at open taxi
    # slots. Stashing them frees an active slot while keeping the player.
    taxi_open = max(0, taxi_slots - len(audit.taxi))
    eligible_bench = [s for s in slots if s.slot == "BENCH" and s.taxi_eligible
                      and s.player_id not in ir_ids]
    eligible_bench.sort(key=lambda s: (-s.value, s.name))
    audit.taxi_candidates = eligible_bench[:taxi_open]

    return audit
