"""Sleeper helpers: format auto-detection and roster building (the part that
makes values correct for the user's league). Plus one mocked client call."""

from __future__ import annotations

import responses

from ff.sleeper import SleeperClient, build_rosters, detect_format, team_names


def test_detect_format_superflex_ppr_dynasty(league):
    fmt = detect_format(league)
    assert fmt.superflex is True
    assert fmt.num_qbs == 2
    assert fmt.num_teams == 12
    assert fmt.ppr == 1.0
    assert fmt.is_dynasty is True
    # the fixture league scores +0.5 per TE catch, so FantasyCalc prices TE+ values
    assert fmt.tep == 0.5 and fmt.te_slots == 1
    assert fmt.fantasycalc_params() == {
        "isDynasty": "true", "numQbs": "2", "numTeams": "12", "ppr": "1.0", "tep": "te+"
    }


def test_detect_format_one_qb_half_ppr_redraft():
    league = {
        "total_rosters": 10,
        "roster_positions": ["QB", "RB", "WR", "FLEX", "BN"],
        "scoring_settings": {"rec": 0.5},
        "settings": {"type": 0},
    }
    fmt = detect_format(league)
    assert fmt.superflex is False
    assert fmt.num_qbs == 1
    assert fmt.ppr == 0.5
    assert fmt.is_dynasty is False
    assert fmt.label() == "10-team Redraft 1QB Half-PPR"


def test_detect_format_two_qb_without_superflex():
    league = {
        "total_rosters": 12,
        "roster_positions": ["QB", "QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "BN"],
        "scoring_settings": {"rec": 1.0},
        "settings": {"type": 2},
    }
    fmt = detect_format(league)
    assert fmt.superflex is True
    assert fmt.num_qbs == 2
    assert "Superflex" in fmt.label()


def test_detect_format_rec_te_premium():
    league = {
        "total_rosters": 12,
        "roster_positions": ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "BN"],
        "scoring_settings": {"rec": 1.0, "rec_te": 0.5},
        "settings": {"type": 2},
    }
    fmt = detect_format(league)
    assert fmt.tep == 0.5
    assert fmt.fantasycalc_tep() == "te+"


def test_fantasycalc_params_maps_unsupported_team_counts():
    from ff.contracts import Format
    assert Format(num_teams=16).fantasycalc_params()["numTeams"] == "14"
    assert Format(num_teams=6).fantasycalc_params()["numTeams"] == "8"


def test_fantasycalc_params_track_format():
    from ff.contracts import Format
    sf = Format(superflex=True, num_qbs=2, num_teams=12, ppr=1.0).fantasycalc_params()
    one = Format(superflex=False, num_qbs=1, num_teams=10, ppr=0.5).fantasycalc_params()
    assert sf["numQbs"] == "2" and one["numQbs"] == "1"
    assert sf["numTeams"] == "12" and one["numTeams"] == "10"
    assert sf["ppr"] == "1.0" and one["ppr"] == "0.5"


def test_te_premium_follows_fantasycalcs_league_mapping():
    # Port of FantasyCalc's own Ie(): 2+ starting TEs or a premium above 1 -> te++,
    # a premium of at least 0.5 -> te+; KTC's tier uses the same cut points.
    from ff.contracts import Format
    cases = [(0.0, 1, None, 0), (0.25, 1, None, 0), (0.5, 1, "te+", 1), (1.0, 1, "te+", 1),
             (1.5, 1, "te++", 2), (0.0, 2, "te++", 2)]
    for tep, slots, fc, ktc in cases:
        f = Format(tep=tep, te_slots=slots)
        assert (f.fantasycalc_tep(), f.ktc_tep_tier()) == (fc, ktc), (tep, slots)
        assert f.fantasycalc_params().get("tep") == fc


def test_format_label_shows_tep_when_present():
    from ff.contracts import Format
    assert "+0.5TEP" in Format(superflex=True, num_qbs=2, ppr=0.5, tep=0.5).label()
    assert "TEP" not in Format(ppr=1.0, tep=0.0).label()


def test_team_names_falls_back_to_username(users_raw):
    names = team_names(users_raw)
    assert names["userA"] == "Dynasty Warriors (@alice)"
    assert names["userC"] == "@carol"  # no team_name set


def test_team_names_edge_cases():
    users = [
        {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Alice"}},
        {"user_id": "u2", "display_name": "", "metadata": {"team_name": "Only Team"}},
        {"user_id": "u3", "display_name": "", "metadata": {}},
    ]
    names = team_names(users)
    assert names["u1"] == "@alice"
    assert names["u2"] == "Only Team"
    assert names["u3"] == "Unknown"


def test_build_rosters(rosters_raw, users_raw):
    rosters = build_rosters(rosters_raw, users_raw)
    r1 = next(r for r in rosters if r.roster_id == 1)
    assert r1.team_name == "Dynasty Warriors (@alice)"
    assert r1.player_ids == ["7564", "9221", "9999"]
    assert r1.starters == ["7564", "9221"]
    assert r1.wins == 8 and r1.losses == 5
    assert r1.points_for == 1500.45
    # leagues without taxi/IR: those lists default empty
    assert r1.taxi == [] and r1.reserve == []


def test_build_rosters_taxi_and_reserve():
    raw = [{"roster_id": 1, "owner_id": "u",
            "players": ["a", "b", "c", "d"], "starters": ["a"],
            "taxi": ["c", "0"], "reserve": ["d"], "settings": {}}]
    users = [{"user_id": "u", "display_name": "x", "metadata": {}}]
    r = build_rosters(raw, users)[0]
    assert r.taxi == ["c"]          # empty-slot "0" filtered out
    assert r.reserve == ["d"]
    assert r.player_ids == ["a", "b", "c", "d"]  # taxi/IR are subsets of players


@responses.activate
def test_client_get_is_cached(rosters_raw, monkeypatch):
    """One network hit even across two calls (disk cache)."""
    url = "https://api.sleeper.app/v1/league/LG1/rosters"
    responses.add(responses.GET, url, json=rosters_raw, status=200)
    sc = SleeperClient()
    first = sc.rosters("LG1")
    second = sc.rosters("LG1")
    assert first == second == rosters_raw
    assert len(responses.calls) == 1  # second served from cache


def test_players_fresh_flag(monkeypatch):
    sc = SleeperClient()
    called = {}
    def mock_get(path, ttl=None):
        called["path"] = path
        called["ttl"] = ttl
        return {"p1": {"name": "Test"}}
    monkeypatch.setattr(sc, "_get", mock_get)
    sc.players()
    assert called["ttl"] == 24 * 3600
    sc.players(fresh=True)
    assert called["ttl"] == 0


def test_build_rosters_parses_max_pf():
    raw = [
        {
            "roster_id": 1,
            "owner_id": "u1",
            "players": ["a"],
            "starters": ["a"],
            "settings": {
                "wins": 5,
                "losses": 3,
                "fpts": 1100,
                "fpts_decimal": 50,
                "ppts": 1620,
                "ppts_decimal": 35,
            },
        },
        {
            "roster_id": 2,
            "owner_id": "u2",
            "players": ["b"],
            "starters": ["b"],
            "settings": {},
        },
    ]
    users = [
        {"user_id": "u1", "display_name": "a", "metadata": {}},
        {"user_id": "u2", "display_name": "b", "metadata": {}},
    ]
    rosters = build_rosters(raw, users)
    assert rosters[0].max_pf == 1620.35
    assert rosters[1].max_pf == 0.0


@responses.activate
def test_losers_bracket_fetches_endpoint():
    from ff.sleeper.client import BASE

    responses.add(
        responses.GET,
        f"{BASE}/league/L1/losers_bracket",
        json=[{"m": 1, "r": 1, "t1": 3, "t2": 4}],
    )
    assert SleeperClient().losers_bracket("L1") == [{"m": 1, "r": 1, "t1": 3, "t2": 4}]


def test_matchups_for_weeks_preserves_order_ttl_and_edge_cases(monkeypatch):
    sc = SleeperClient()
    seen_ttls = {}

    def fake_matchups(league_id, week, *, ttl=0):
        seen_ttls[week] = ttl
        return [{"week": week, "league_id": league_id}]

    monkeypatch.setattr(sc, "matchups", fake_matchups)

    assert sc.matchups_for_weeks("LG", [], ttl=1800) == {}
    assert sc.matchups_for_weeks("LG", [3], ttl=1800) == {3: [{"week": 3, "league_id": "LG"}]}

    weeks = [5, 2, 4, 1, 3]
    res = sc.matchups_for_weeks("LG", weeks, ttl=1800)
    assert list(res.keys()) == weeks
    assert all(res[w] == [{"week": w, "league_id": "LG"}] for w in weeks)
    assert all(seen_ttls[w] == 1800 for w in weeks)


def test_transactions_for_weeks_preserves_order_and_uses_league_ttl(monkeypatch):
    from ff.sleeper.client import LEAGUE_TTL

    sc = SleeperClient()
    seen = {}

    def fake_get(path, *, ttl=None, params=None):
        seen[path] = ttl
        return [{"path": path}]

    monkeypatch.setattr(sc, "_get", fake_get)

    assert sc.transactions_for_weeks("LG", []) == {}
    assert sc.transactions_for_weeks("LG", [0]) == {0: [{"path": "league/LG/transactions/0"}]}

    weeks = [3, 0, 2, 1]
    res = sc.transactions_for_weeks("LG", weeks)
    assert list(res.keys()) == weeks
    for w in weeks:
        path = f"league/LG/transactions/{w}"
        assert res[w] == [{"path": path}]
        assert seen[path] == LEAGUE_TTL


def test_batch_helpers_execute_concurrently(monkeypatch):
    import threading

    sc = SleeperClient()

    matchup_barrier = threading.Barrier(4, timeout=2.0)

    def barrier_matchups(league_id, week, *, ttl=0):
        matchup_barrier.wait()
        return [{"week": week}]

    monkeypatch.setattr(sc, "matchups", barrier_matchups)
    m_res = sc.matchups_for_weeks("LG", [1, 2, 3, 4], ttl=1800)
    assert list(m_res.keys()) == [1, 2, 3, 4]

    tx_barrier = threading.Barrier(4, timeout=2.0)

    def barrier_transactions(league_id, week):
        tx_barrier.wait()
        return [{"week": week}]

    monkeypatch.setattr(sc, "transactions", barrier_transactions)
    t_res = sc.transactions_for_weeks("LG", [0, 1, 2, 3])
    assert list(t_res.keys()) == [0, 1, 2, 3]


def test_batch_helpers_propagate_http_errors(monkeypatch):
    import pytest
    import requests

    sc = SleeperClient()

    def failing_matchups(league_id, week, *, ttl=0):
        if week == 3:
            raise requests.exceptions.HTTPError("500 Server Error")
        return [{"week": week}]

    monkeypatch.setattr(sc, "matchups", failing_matchups)
    with pytest.raises(requests.exceptions.HTTPError):
        sc.matchups_for_weeks("LG", [1, 2, 3, 4], ttl=1800)

    def failing_transactions(league_id, week):
        if week == 2:
            raise requests.exceptions.HTTPError("503 Service Unavailable")
        return [{"week": week}]

    monkeypatch.setattr(sc, "transactions", failing_transactions)
    with pytest.raises(requests.exceptions.HTTPError):
        sc.transactions_for_weeks("LG", [0, 1, 2, 3])



