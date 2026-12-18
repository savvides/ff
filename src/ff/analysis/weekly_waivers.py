"""Rank the full projected unrostered pool by this roster's lineup gain."""
from __future__ import annotations

from typing import List, Optional, Tuple

from ff.analysis.lineup import game_locked, optimal_lineup, project_points, unavailable
from ff.analysis.waivers import waiver_positions
from ff.contracts import Roster
from ff.contracts.models import WeeklyContext, WeeklyWaivers, WeeklyWaiverTarget


def _player_name(pid: str, row: dict) -> str:
    return (
        row.get("full_name")
        or " ".join(filter(None, [row.get("first_name"), row.get("last_name")]))
        or pid
    )


def weekly_waiver_shortlist(
    roster: Roster,
    rosters: List[Roster],
    projections: dict,
    scoring: dict,
    roster_positions: List[str],
    meta: dict,
    weekly: WeeklyContext,
    season: str,
    week: int,
    *,
    position: Optional[str] = None,
    limit: int = 20,
    trending_ids: Optional[set] = None,
) -> List[str]:
    """Return top unrostered, unlocked, available player IDs for news fetching.

    Ranks by raw lineup gain descending, then raw projected points descending,
    capped at ``max(limit * 2, 30)``.
    """
    has_news = any(f.news_impact is not None for f in weekly.players.values())
    raw_weekly = (
        weekly.model_copy(
            update={
                "players": {
                    p: f.model_copy(update={"news_impact": None})
                    for p, f in weekly.players.items()
                }
            }
        )
        if has_news
        else weekly
    )
    baseline = optimal_lineup(
        roster, projections, scoring, roster_positions, meta, season, week, weekly=raw_weekly
    )
    owned = {pid for r in rosters for pid in r.player_ids}
    allowed = waiver_positions(roster_positions) - {"BN", "IR", "TAXI"}
    if position and position.upper() not in allowed:
        raise ValueError("Requested position is not a starting position in this league")
    ranked: List[Tuple[float, float, str, str]] = []
    for pid in sorted(projections):
        row = meta.get(pid, {})
        pos = row.get("position")
        if (
            pid in owned
            or pos not in allowed
            or row.get("active") is False
            or (position and pos != position.upper())
            or (trending_ids is not None and pid not in trending_ids)
        ):
            continue
        fact = weekly.players.get(pid)
        if (
            fact is None
            or fact.game_status == "unknown"
            or (
                fact.game_status == "scheduled"
                and (fact.kickoff is None or fact.kickoff.tzinfo is None)
            )
        ):
            continue
        if fact.game_status != "scheduled" or game_locked(fact, weekly) or unavailable(fact):
            continue
        augmented = roster.model_copy(update={"player_ids": roster.player_ids + [pid]})
        lineup = optimal_lineup(
            augmented,
            projections,
            scoring,
            roster_positions,
            meta,
            season,
            week,
            weekly=raw_weekly,
            contingencies=False,
        )
        gain = round(max(0, lineup.total - baseline.total), 2)
        raw_proj = project_points(projections[pid], scoring)
        ranked.append((gain, raw_proj, _player_name(pid, row), pid))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
    cap = max(limit * 2, 30)
    return [item[3] for item in ranked[:cap]]


def weekly_waivers(roster: Roster, rosters: List[Roster], projections: dict,
                   scoring: dict, roster_positions: List[str], meta: dict,
                   weekly: WeeklyContext, season: str, week: int,
                   position: Optional[str] = None, limit: int = 20,
                   trending_ids: Optional[set] = None) -> WeeklyWaivers:
    baseline = optimal_lineup(roster, projections, scoring, roster_positions, meta,
                              season, week, weekly=weekly)
    owned = {pid for r in rosters for pid in r.player_ids}
    allowed = waiver_positions(roster_positions) - {"BN", "IR", "TAXI"}
    if position and position.upper() not in allowed:
        raise ValueError("Requested position is not a starting position in this league")
    selected = {s.player_id: s.name for s in baseline.slots if s.player_id}
    targets = []
    news_warnings: List[str] = []
    unverified = 0
    for pid in sorted(projections):
        row = meta.get(pid, {})
        pos = row.get("position")
        if (pid in owned or pos not in allowed or row.get("active") is False
                or (position and pos != position.upper())
                or (trending_ids is not None and pid not in trending_ids)):
            continue
        fact = weekly.players.get(pid)
        if fact is None or fact.game_status == "unknown" or (fact.game_status == "scheduled" and (fact.kickoff is None or fact.kickoff.tzinfo is None)):
            unverified += 1
            continue
        if fact.game_status != "scheduled" or game_locked(fact, weekly):
            continue
        name = _player_name(pid, row)
        if unavailable(fact):
            if fact.news_impact is not None and fact.news_impact.block_weekly:
                news_warnings.append(
                    f"Excluded by severe negative news: {name} ({fact.news_impact.reason})."
                )
            continue
        augmented = roster.model_copy(update={"player_ids": roster.player_ids + [pid]})
        lineup = optimal_lineup(augmented, projections, scoring, roster_positions, meta,
                                season, week, weekly=weekly, contingencies=False)
        new_ids = {s.player_id for s in lineup.slots}
        gain = round(max(0, lineup.adjusted_total - baseline.adjusted_total), 2)
        raw_proj = project_points(projections[pid], scoring)
        impact = fact.news_impact
        targets.append(WeeklyWaiverTarget(
            player_id=pid,
            name=name,
            position=pos,
            projected_points=raw_proj,
            lineup_gain=gain,
            displaced=[n for p, n in selected.items() if p not in new_ids] if gain > 0 else [],
            availability=fact.injury_status or "no injury designation",
            kickoff=fact.kickoff,
            adjusted_points=round(raw_proj * impact.multiplier, 2) if impact is not None else None,
            news_sentiment=impact.sentiment if impact is not None else None,
            news_note=(impact.reason or impact.headline or None) if impact is not None else None,
        ))
    targets.sort(key=lambda t: (-t.lineup_gain, -t.projected_points, t.name, t.player_id))
    warnings = [f"{unverified} projected unrostered candidates excluded because fresh availability or timing could not be verified."] if unverified else []
    warnings.extend(news_warnings)
    return WeeklyWaivers(baseline=baseline, targets=targets[:max(0, limit)],
                         candidates_evaluated=len(targets), warnings=warnings)
