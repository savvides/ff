"""Unambiguous player lookup and whole-lineup start/sit comparisons."""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List

from ff.analysis.lineup import game_locked, optimal_lineup, project_points
from ff.contracts import Roster
from ff.contracts.models import ComparisonOption, PlayerComparison, WeeklyContext


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9 ]", "", text).split())


def _aliases(pid: str, row: dict) -> set:
    first, last = row.get("first_name") or "", row.get("last_name") or ""
    full = row.get("full_name") or f"{first} {last}"
    aliases = {_normalize(full), _normalize(f"{first} {last}")}
    if not last and full:
        parts = full.split()
        if parts:
            first, last = parts[0], " ".join(parts[1:])
    if last:
        aliases |= {_normalize(first), _normalize(last), _normalize(f"{first[:1]} {last}")}
    # Common typed omission of a suffix is safe only when it stays unique.
    aliases |= {re.sub(r"\s+(jr|sr|ii|iii|iv)$", "", a) for a in list(aliases)}
    return (aliases | {pid}) - {""}


def resolve_player(text: str, players_meta: Dict[str, Any]) -> str:
    query = _normalize(text)
    matches = [
        pid for pid, row in players_meta.items()
        if isinstance(row, dict) and query in _aliases(pid, row)
    ]
    if len(matches) > 1:
        active_true = [pid for pid in matches if players_meta[pid].get("active") is True]
        if len(active_true) == 1:
            return active_true[0]
        if not active_true:
            not_false = [pid for pid in matches if players_meta[pid].get("active") is not False]
            if len(not_false) == 1:
                return not_false[0]
        on_team = [pid for pid in (active_true or matches) if players_meta[pid].get("team")]
        if len(on_team) == 1:
            return on_team[0]
    if len(matches) != 1:
        raise ValueError(f"Player '{text}' is {'ambiguous' if matches else 'not found'}; use a full name or Sleeper player ID.")
    return matches[0]


def compare_players(player_ids: List[str], roster: Roster, projections: dict,
                    scoring: dict, roster_positions: List[str], meta: dict,
                    weekly: WeeklyContext, season: str, week: int) -> PlayerComparison:
    if len(player_ids) != 2 or len(set(player_ids)) != 2:
        raise ValueError("A comparison requires two different players")
    if any(pid not in roster.player_ids for pid in player_ids):
        raise ValueError("Start/sit comparisons require both players on the selected roster")
    baseline = optimal_lineup(roster, projections, scoring, roster_positions, meta,
                              season, week, weekly=weekly)
    options = []
    for pid, other in (player_ids, player_ids[::-1]):
        row = meta.get(pid, {})
        name = row.get("full_name") or " ".join(filter(None, [row.get("first_name"), row.get("last_name")])) or pid
        fact = weekly.players.get(pid)
        raw_proj = project_points(projections.get(pid, {}), scoring)
        impact = fact.news_impact if fact is not None else None
        option = ComparisonOption(
            player_id=pid,
            name=name,
            projected_points=raw_proj,
            availability=(fact.injury_status or "no injury designation") if fact else "unverified",
            adjusted_points=round(raw_proj * impact.multiplier, 2) if impact is not None else None,
            news_sentiment=impact.sentiment if impact is not None else None,
            news_note=(impact.reason or impact.headline or None) if impact is not None else None,
        )
        if fact is not None and not game_locked(fact, weekly) and impact is not None and impact.block_weekly:
            option.reason = f"Excluded by severe negative news ({impact.reason}): {impact.headline}"
        else:
            try:
                option.lineup = optimal_lineup(roster, projections, scoring, roster_positions, meta,
                                               season, week, weekly=weekly, required_start=pid, exclude={other}, contingencies=False)
            except ValueError as exc:
                option.reason = str(exc)
        options.append(option)
    both = set(player_ids) <= {s.player_id for s in baseline.slots}
    legal = [o for o in options if o.lineup is not None]
    winner = max(legal, key=lambda o: o.lineup.adjusted_total if o.lineup else float("-inf")) if legal else None
    totals = [o.lineup.adjusted_total for o in legal if o.lineup is not None]
    difference = round(abs(totals[0] - totals[1]), 2) if len(totals) == 2 else None
    if both:
        recommendation = "Both players belong in the best available lineup. The table shows the cost of sitting either one."
    elif winner and difference == 0:
        recommendation = "The two legal choices have equal projected lineup totals."
    elif winner:
        recommendation = f"Start {winner.name}" + (f": +{difference:.2f} lineup points." if difference is not None else "; the other choice is unavailable or unverified.")
        if any(s.player_id == winner.player_id and s.locked for s in baseline.slots):
            recommendation = f"Keep {winner.name} in the locked slot; that starter can no longer be swapped."
        elif winner.availability.lower() in {"questionable", "doubtful"}:
            recommendation = "If active, " + recommendation[0].lower() + recommendation[1:]
    else:
        recommendation = "Neither exclusive choice is currently available; see the lock, eligibility or availability reasons."
    return PlayerComparison(options=options, baseline=baseline, recommendation=recommendation,
                            difference=difference)
