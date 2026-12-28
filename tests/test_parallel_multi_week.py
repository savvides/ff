"""Parity and fallback tests for parallel multi-week Sleeper helpers in CLI callers."""

from __future__ import annotations

from typing import Any, Dict, List

import ff.cli as cli
from ff.contracts import Roster
from ff.core.config import Config
from ff.sleeper import SleeperClient


def _sample_matchups_by_week() -> Dict[int, List[Dict[str, Any]]]:
    data: Dict[int, List[Dict[str, Any]]] = {}
    for w in range(1, 15):
        # Rotate pairings each week and include deterministic fractional points
        pairings = (
            [(1, 2), (3, 4)] if w % 3 == 1 else ([(1, 3), (2, 4)] if w % 3 == 2 else [(1, 4), (2, 3)])
        )
        rows: List[Dict[str, Any]] = []
        for mid, (a, b) in enumerate(pairings, start=1):
            rows.append({"roster_id": a, "matchup_id": mid, "points": round(95.25 + w * 1.7 + a, 2)})
            rows.append({"roster_id": b, "matchup_id": mid, "points": round(90.5 + w * 1.3 + b, 2)})
        # Include an ignored bye/orphan row to ensure filtering matches identically
        rows.append({"roster_id": 99, "matchup_id": 1, "points": 12.0})
        rows.append({"roster_id": 1, "matchup_id": None, "points": 50.0})
        data[w] = rows
    return data


class _SerialOnlyClient:
    """Lightweight test double without batch helpers (exercises fallback path)."""

    def __init__(
        self,
        matchups_data: Dict[int, List[Dict[str, Any]]] | None = None,
        tx_data: Dict[int, List[Dict[str, Any]]] | None = None,
        week: int = 18,
    ) -> None:
        self._matchups = matchups_data or {}
        self._tx = tx_data or {}
        self._week = week
        self.matchup_ttls: List[float] = []

    def state(self) -> Dict[str, Any]:
        return {"week": self._week, "display_week": self._week}

    def matchups(self, league_id: str, week: int, *, ttl: float = 0) -> List[Dict[str, Any]]:
        self.matchup_ttls.append(ttl)
        return list(self._matchups.get(week, []))

    def transactions(self, league_id: str, week: int) -> List[Dict[str, Any]]:
        return list(self._tx.get(week, []))


def _make_parallel_client(
    monkeypatch,
    matchups_data: Dict[int, List[Dict[str, Any]]] | None = None,
    tx_data: Dict[int, List[Dict[str, Any]]] | None = None,
    week: int = 18,
) -> SleeperClient:
    sc = SleeperClient()
    m_data = matchups_data or {}
    t_data = tx_data or {}

    monkeypatch.setattr(sc, "state", lambda sport="nfl", fresh=False: {"week": week, "display_week": week})
    monkeypatch.setattr(sc, "matchups", lambda lid, w, *, ttl=0: list(m_data.get(w, [])))
    monkeypatch.setattr(sc, "transactions", lambda lid, w: list(t_data.get(w, [])))
    return sc


def test_season_schedule_data_parity_regular_league(monkeypatch):
    cfg = Config(league_id="LG", season=2026)
    league = {"settings": {"start_week": 1, "playoff_week_start": 15, "playoff_teams": 4}}
    rosters = [
        Roster(roster_id=1, wins=6, losses=4),
        Roster(roster_id=2, wins=5, losses=5),
        Roster(roster_id=3, wins=7, losses=3),
        Roster(roster_id=4, wins=2, losses=8),
    ]
    data = _sample_matchups_by_week()

    serial_sc = _SerialOnlyClient(matchups_data=data)
    parallel_sc = _make_parallel_client(monkeypatch, matchups_data=data)

    serial_res = cli._season_schedule_data(cfg, serial_sc, league, rosters)  # type: ignore[arg-type]
    parallel_res = cli._season_schedule_data(cfg, parallel_sc, league, rosters)

    assert parallel_res == serial_res
    assert serial_sc.matchup_ttls == [1800] * 14
    scores, remaining, playoff_teams, median = parallel_res
    assert playoff_teams == 4
    assert median is False
    assert all(len(v) == 10 for v in scores.values())
    assert len(remaining) == 4


def test_season_schedule_data_parity_median_league(monkeypatch):
    cfg = Config(league_id="LG", season=2026)
    league = {
        "settings": {
            "start_week": 1,
            "playoff_week_start": 15,
            "playoff_teams": 6,
            "league_average_match": 1,
        }
    }
    # 16 total decisions with median game => 8 completed weeks
    rosters = [
        Roster(roster_id=1, wins=10, losses=6),
        Roster(roster_id=2, wins=8, losses=8),
        Roster(roster_id=3, wins=9, losses=7),
        Roster(roster_id=4, wins=5, losses=11),
    ]
    data = _sample_matchups_by_week()

    serial_sc = _SerialOnlyClient(matchups_data=data)
    parallel_sc = _make_parallel_client(monkeypatch, matchups_data=data)

    serial_res = cli._season_schedule_data(cfg, serial_sc, league, rosters)  # type: ignore[arg-type]
    parallel_res = cli._season_schedule_data(cfg, parallel_sc, league, rosters)

    assert parallel_res == serial_res
    scores, remaining, playoff_teams, median = parallel_res
    assert playoff_teams == 6
    assert median is True
    assert all(len(v) == 8 for v in scores.values())
    assert len(remaining) == 6


def test_fab_claims_parity_multi_week_history(monkeypatch):
    cfg = Config(league_id="LG", season=2026)
    tx_data: Dict[int, List[Dict[str, Any]]] = {}
    for w in range(19):
        pid = f"p{w}"
        created = 1_700_000_000_000 + w * 1000
        tx_data[w] = [
            {
                "type": "waiver",
                "status": "complete",
                "roster_ids": [1],
                "adds": {pid: 1},
                "settings": {"waiver_bid": 10 + w},
                "status_updated": created,
                "created": created,
                "leg": w,
            },
            {
                "type": "waiver",
                "status": "failed",
                "roster_ids": [2],
                "adds": {pid: 2},
                "settings": {"waiver_bid": 5 + w},
                "metadata": {"notes": "This player was claimed by another owner."},
                "status_updated": created,
                "created": created,
                "leg": w,
            },
        ]

    serial_sc = _SerialOnlyClient(tx_data=tx_data, week=18)
    parallel_sc = _make_parallel_client(monkeypatch, tx_data=tx_data, week=18)

    serial_claims = cli._fab_claims(cfg, serial_sc)  # type: ignore[arg-type]
    parallel_claims = cli._fab_claims(cfg, parallel_sc)

    assert parallel_claims == serial_claims
    assert len(parallel_claims) == 19
