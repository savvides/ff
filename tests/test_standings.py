import pytest

from ff.analysis.standings import (
    power_rank_round_draft_orders,
    scoring_model,
    simulate_round_draft_orders,
    simulate_season,
)
from ff.contracts import DraftOrderRules, Roster


def _league():
    # Four teams, two divisions; team 4 is winless and low scoring.
    return [Roster(roster_id=i, team_name=f"T{i}", wins=w, losses=3 - w,
                   points_for=pf, division=d)
            for i, w, pf, d in ((1, 3, 390.0, 1), (2, 2, 360.0, 1), (3, 1, 330.0, 2), (4, 0, 240.0, 2))]


SCORES = {1: [130, 125, 135], 2: [120, 115, 125], 3: [110, 105, 115], 4: [80, 75, 85]}


def test_no_games_played_gives_no_projection():
    assert simulate_season(_league(), {1: [], 2: []}, [], playoff_teams=2) == []


def test_scoring_model_shrinks_toward_league_mean():
    means, sd = scoring_model(SCORES)
    assert 80 < means[4] < 107.5 < means[1] < 130  # between own PPG and the league's
    assert sd == 5.0  # pooled within-team spread


def test_finished_season_is_the_final_standings():
    sim = simulate_season(_league(), SCORES, [], playoff_teams=2)
    by = {p.roster_id: p for p in sim}
    # Division winners (1 and 3) take the playoff spots, even over a better record.
    assert [by[i].playoff_odds for i in (1, 2, 3, 4)] == [1.0, 0.0, 1.0, 0.0]
    # Non-playoff teams pick first, worst record first; playoff teams after.
    assert [by[i].draft_slot for i in (4, 2, 3, 1)] == [1.0, 2.0, 3.0, 4.0]
    assert by[1].exp_wins == 3.0


def test_simulation_is_seeded_and_favors_the_stronger_team():
    args = (_league(), SCORES, [[(1, 4), (2, 3)], [(1, 2), (3, 4)]])
    a = simulate_season(*args, playoff_teams=2, sims=300)
    assert a == simulate_season(*args, playoff_teams=2, sims=300)
    by = {p.roster_id: p for p in a}
    assert by[1].exp_wins > 4.5 and by[4].exp_wins < 0.5
    assert by[4].draft_slot < by[2].draft_slot
    assert round(sum(p.playoff_odds for p in a), 6) == 2.0


def test_median_game_adds_a_second_weekly_result():
    sim = simulate_season(_league(), SCORES, [[(1, 4), (2, 3)]], playoff_teams=2,
                          median_game=True, sims=200)
    assert round(sum(p.exp_wins for p in sim), 1) == 6 + 2 + 2  # 2 head-to-head + 2 median wins


def test_slot_odds_and_simulate_draft_orders():
    rosters = [Roster(roster_id=i, owner_id=str(i), team_name=f"T{i}", wins=i % 3, losses=3 - (i % 3)) for i in range(1, 7)]
    scores = {i: [90.0 + i * 5.0, 95.0 + i * 4.0] for i in range(1, 7)}
    remaining = [[(1, 2), (3, 4), (5, 6)]]
    proj = simulate_season(rosters, scores, remaining, playoff_teams=4, sims=200, seed=42)
    for sp in proj:
        assert abs(sum(sp.slot_odds.values()) - 1.0) < 1e-6
    orders1 = simulate_round_draft_orders(rosters, scores, remaining, playoff_teams=4, sims=50, seed=7)[0]
    orders2 = simulate_round_draft_orders(rosters, scores, remaining, playoff_teams=4, sims=50, seed=7)[0]
    assert orders1 == orders2
    assert len(orders1) == 50
    assert all(sorted(o) == [1, 2, 3, 4, 5, 6] for o in orders1)
    assert simulate_round_draft_orders(rosters, {}, [], playoff_teams=4)[0] == []


def test_power_rank_draft_orders():
    ranks = {1: 1, 2: 2, 3: 3, 4: None}
    orders = power_rank_round_draft_orders(ranks, sims=200, seed=11)[0]
    assert len(orders) == 200
    avg_slot = {rid: sum(o.index(rid) + 1 for o in orders) / len(orders) for rid in ranks}
    assert avg_slot[3] < avg_slot[1]


def _twelve_team_league():
    # Rosters 1..6 make playoffs (1 best .. 6 worst among playoff teams).
    # Rosters 7..12 miss playoffs (12 best non-playoff, 7 worst).
    rosters = []
    scores = {}
    for i in range(1, 7):
        wins = 13 - i  # 12 down to 7
        rosters.append(
            Roster(roster_id=i, team_name=f"T{i}", wins=wins, losses=14 - wins, points_for=1550.0 - i * 40)
        )
        base = 135.0 - i * 3.0
        scores[i] = [base - 5.0, base, base + 5.0]
    for i in range(7, 13):
        wins = i - 6  # 7 has 1 win .. 12 has 6 wins
        rosters.append(
            Roster(roster_id=i, team_name=f"T{i}", wins=wins, losses=14 - wins, points_for=800.0 + (i - 7) * 60)
        )
        base = 80.0 + (i - 7) * 8.0
        scores[i] = [base - 5.0, base, base + 5.0]
    return rosters, scores


_LOTTERY_RULES = DraftOrderRules(
    round1_mode="toilet_bowl_lottery",
    lottery_weights=[20, 17, 14, 11, 8, 5],
)


def test_toilet_bowl_completed_live_bracket_converges_to_exact_lottery_weights():
    rosters, scores = _twelve_team_league()
    # Completed 2025-style 6-team losers_bracket gives exact finishes: [7, 8, 9, 10, 11, 12] -> 1st..6th in TB.
    completed_6team_bracket = [
        {"m": 1, "r": 1, "t1": 9, "t2": 12, "w": 9, "l": 12},
        {"m": 2, "r": 1, "t1": 10, "t2": 11, "w": 10, "l": 11},
        {"m": 3, "r": 2, "t1": 7, "t2": 9, "t2_from": {"w": 1}, "w": 7, "l": 9},
        {"m": 4, "r": 2, "t1": 8, "t2": 10, "t2_from": {"w": 2}, "w": 8, "l": 10},
        {"m": 5, "p": 5, "r": 2, "t1": 12, "t2": 11, "t1_from": {"l": 1}, "t2_from": {"l": 2}, "w": 11, "l": 12},
        {"m": 6, "p": 1, "r": 3, "t1": 7, "t2": 8, "t1_from": {"w": 3}, "t2_from": {"w": 4}, "w": 7, "l": 8},
        {"m": 7, "p": 3, "r": 3, "t1": 9, "t2": 10, "t1_from": {"l": 3}, "t2_from": {"l": 4}, "w": 9, "l": 10},
    ]
    sim = simulate_season(
        rosters,
        scores,
        [],
        playoff_teams=6,
        sims=12000,
        seed=0,
        draft_order=_LOTTERY_RULES,
        losers_bracket=completed_6team_bracket,
    )
    by = {p.roster_id: p for p in sim}
    expected_101 = {7: 20 / 75, 8: 17 / 75, 9: 14 / 75, 10: 11 / 75, 11: 8 / 75, 12: 5 / 75}
    for rid, exp in expected_101.items():
        assert abs((by[rid].lottery_odds_101 or 0.0) - exp) < 0.015
    # Rounds 2-4 stay strictly reverse regular-season standings (12 best non-playoff gets later slot 6.0; 7 worst gets 1.0).
    assert [by[i].later_draft_slot for i in (7, 8, 9, 10, 11, 12)] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert [by[i].draft_slot for i in (6, 5, 4, 3, 2, 1)] == [7.0, 8.0, 9.0, 10.0, 11.0, 12.0]
    assert all(abs(sum(p.later_slot_odds.values()) - 1.0) < 1e-6 for p in sim)


def test_toilet_bowl_partial_bracket_and_synthetic_advances_modes():
    rosters, scores = _twelve_team_league()
    partial_bracket = [
        {"m": 1, "r": 1, "t1": 9, "t2": 10, "w": 9, "l": 10},
        {"m": 2, "r": 1, "t1": 8, "t2": 11, "w": 11, "l": 8},
        {"m": 3, "r": 2, "t1": 12, "t2": 9, "t2_from": {"w": 1}},
        {"m": 4, "r": 2, "t1": 7, "t2": 11, "t2_from": {"w": 2}},
        {"m": 5, "p": 5, "r": 2, "t1": 10, "t2": 8, "t1_from": {"l": 1}, "t2_from": {"l": 2}},
        {"m": 6, "p": 1, "r": 3, "t1_from": {"w": 3}, "t2_from": {"w": 4}},
        {"m": 7, "p": 3, "r": 3, "t1_from": {"l": 3}, "t2_from": {"l": 4}},
    ]
    sim_partial = simulate_season(
        rosters,
        scores,
        [],
        playoff_teams=6,
        sims=1000,
        seed=0,
        draft_order=_LOTTERY_RULES,
        losers_bracket=partial_bracket,
    )
    by_p = {p.roster_id: p for p in sim_partial}
    # Losers of R1 (8, 10) are locked into the 5th-place game, so their 1.01 odds stay <= 8/75 (~10.7%).
    assert (by_p[8].lottery_odds_101 or 0.0) <= 0.13 and (by_p[10].lottery_odds_101 or 0.0) <= 0.13

    sim_win = simulate_season(rosters, scores, [], playoff_teams=6, sims=2000, seed=0, draft_order=_LOTTERY_RULES)
    loser_rules = DraftOrderRules(
        round1_mode="toilet_bowl_lottery",
        lottery_weights=[20, 17, 14, 11, 8, 5],
        toilet_bowl_advances="loser",
    )
    sim_lose = simulate_season(rosters, scores, [], playoff_teams=6, sims=2000, seed=0, draft_order=loser_rules)
    # Stronger non-playoff team (12) has better 1.01 odds when winners advance than when losers advance.
    assert ({p.roster_id: p for p in sim_win}[12].lottery_odds_101 or 0.0) > (
        {p.roster_id: p for p in sim_lose}[12].lottery_odds_101 or 0.0
    )


def test_skeleton_losers_bracket_with_null_teams_falls_back_cleanly():
    rosters, scores = _twelve_team_league()
    skeleton = [{"m": 1, "r": 1, "t1": None, "t2": None, "w": None, "l": None}]
    sim = simulate_season(
        rosters,
        scores,
        [],
        playoff_teams=6,
        sims=200,
        seed=1,
        draft_order=_LOTTERY_RULES,
        losers_bracket=skeleton,
    )
    assert len(sim) == 12 and all(p.lottery_odds_101 is not None for p in sim)

    # Also missing placement rows or playoff teams inside losers_bracket fall back cleanly.
    missing_p = [
        {"m": 1, "r": 1, "t1": 9, "t2": 10, "w": 9, "l": 10},
        {"m": 2, "r": 1, "t1": 8, "t2": 11, "w": 11, "l": 8},
    ]
    sim_missing_p = simulate_season(
        rosters,
        scores,
        [],
        playoff_teams=6,
        sims=200,
        seed=1,
        draft_order=_LOTTERY_RULES,
        losers_bracket=missing_p,
    )
    assert sim_missing_p == simulate_season(
        rosters, scores, [], playoff_teams=6, sims=200, seed=1, draft_order=_LOTTERY_RULES
    )


def test_lottery_weight_count_mismatch_raises_clear_error():
    rosters, scores = _twelve_team_league()
    bad = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10])
    with pytest.raises(ValueError, match="set-draft-order"):
        simulate_season(rosters, scores, [], playoff_teams=6, sims=50, draft_order=bad)


def test_round_draft_orders_and_power_rank_split():
    rosters, scores = _twelve_team_league()
    r1, later = simulate_round_draft_orders(
        rosters, scores, [], playoff_teams=6, sims=100, seed=3, draft_order=_LOTTERY_RULES
    )
    assert len(r1) == 100 and len(later) == 100
    assert any(o1 != o2 for o1, o2 in zip(r1, later))
    # Regular-season remaining schedule is deterministic under seed.
    rem = [[(1, 7), (2, 8), (3, 9), (4, 10), (5, 11), (6, 12)]]
    sim_a = simulate_season(rosters, scores, rem, playoff_teams=6, sims=200, seed=9, draft_order=_LOTTERY_RULES)
    sim_b = simulate_season(rosters, scores, rem, playoff_teams=6, sims=200, seed=9, draft_order=_LOTTERY_RULES)
    assert sim_a == sim_b

    pr1, pr_later = power_rank_round_draft_orders(
        {i: i for i in range(1, 13)}, playoff_teams=6, draft_order=_LOTTERY_RULES, sims=100, seed=3
    )
    assert len(pr1) == 100 and len(pr_later) == 100
    assert all(o[6:] == ol[6:] for o, ol in zip(pr1, pr_later))
    # Weight mismatch on power_rank_round_draft_orders raises the same clear error.
    bad = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10])
    with pytest.raises(ValueError, match="set-draft-order"):
        power_rank_round_draft_orders({i: i for i in range(1, 13)}, playoff_teams=6, draft_order=bad, sims=10)


def test_reverse_standings_preserves_none_later_fields_and_parity():
    args = (_league(), SCORES, [[(1, 4), (2, 3)]])
    default_sim = simulate_season(*args, playoff_teams=2, sims=200, seed=5)
    explicit_sim = simulate_season(
        *args, playoff_teams=2, sims=200, seed=5, draft_order=DraftOrderRules()
    )
    assert default_sim == explicit_sim
    assert all(
        p.later_draft_slot is None and p.later_slot_odds == {} and p.lottery_odds_101 is None
        for p in explicit_sim
    )


def test_synthetic_toilet_bowl_4team_and_5team_fallback():
    # 8-team league, 4 playoff -> 4 non-playoff teams
    rosters8 = [
        Roster(roster_id=i, team_name=f"T{i}", wins=9 - i, losses=i, points_for=1200.0 - i * 40)
        for i in range(1, 9)
    ]
    scores8 = {i: [120.0 - i * 5.0, 125.0 - i * 5.0] for i in range(1, 9)}
    rules4 = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[40, 30, 20, 10])
    sim8 = simulate_season(rosters8, scores8, [], playoff_teams=4, sims=200, seed=2, draft_order=rules4)
    assert len(sim8) == 8
    assert all(abs(sum(p.slot_odds.values()) - 1.0) < 1e-6 for p in sim8)
    assert all(abs(sum(p.later_slot_odds.values()) - 1.0) < 1e-6 for p in sim8)

    # 9-team league, 4 playoff -> 5 non-playoff teams (odd count fallback)
    rosters9 = rosters8 + [Roster(roster_id=9, team_name="T9", wins=0, losses=9, points_for=700.0)]
    scores9 = {**scores8, 9: [70.0, 75.0]}
    rules5 = DraftOrderRules(round1_mode="toilet_bowl_lottery", lottery_weights=[30, 25, 20, 15, 10])
    sim9 = simulate_season(rosters9, scores9, [], playoff_teams=4, sims=200, seed=2, draft_order=rules5)
    assert len(sim9) == 9
    assert all(abs(sum(p.slot_odds.values()) - 1.0) < 1e-6 for p in sim9)


def test_analysis_exports_round_draft_orders():
    from ff.analysis import power_rank_round_draft_orders as exported_pr
    from ff.analysis import simulate_round_draft_orders as exported_sim

    assert exported_pr is power_rank_round_draft_orders
    assert exported_sim is simulate_round_draft_orders


def test_toilet_bowl_live_bracket_respects_loser_advances():
    rosters, scores = _twelve_team_league()
    # Loser-advances 6-team bracket: losers of p=1, p=3, p=5 place ahead of winners.
    # Finishes [1st..6th]: [7, 8, 12, 11, 9, 10].
    loser_bracket = [
        {"m": 1, "r": 1, "t1": 9, "t2": 12, "w": 9, "l": 12},
        {"m": 2, "r": 1, "t1": 10, "t2": 11, "w": 10, "l": 11},
        {"m": 3, "r": 2, "t1": 7, "t2": 12, "t2_from": {"l": 1}, "w": 12, "l": 7},
        {"m": 4, "r": 2, "t1": 8, "t2": 11, "t2_from": {"l": 2}, "w": 11, "l": 8},
        {"m": 5, "p": 5, "r": 2, "t1": 9, "t2": 10, "t1_from": {"w": 1}, "t2_from": {"w": 2}, "w": 10, "l": 9},
        {"m": 6, "p": 1, "r": 3, "t1": 7, "t2": 8, "t1_from": {"l": 3}, "t2_from": {"l": 4}, "w": 8, "l": 7},
        {"m": 7, "p": 3, "r": 3, "t1": 12, "t2": 11, "t1_from": {"w": 3}, "t2_from": {"w": 4}, "w": 11, "l": 12},
    ]
    rules = DraftOrderRules(
        round1_mode="toilet_bowl_lottery",
        lottery_weights=[20, 17, 14, 11, 8, 5],
        toilet_bowl_advances="loser",
    )
    sim = simulate_season(
        rosters,
        scores,
        [],
        playoff_teams=6,
        sims=12000,
        seed=0,
        draft_order=rules,
        losers_bracket=loser_bracket,
    )
    by = {p.roster_id: p for p in sim}
    expected_101 = {7: 20 / 75, 8: 17 / 75, 12: 14 / 75, 11: 11 / 75, 9: 8 / 75, 10: 5 / 75}
    for rid, exp in expected_101.items():
        assert abs((by[rid].lottery_odds_101 or 0.0) - exp) < 0.015




def test_ties_count_half_a_win():
    rosters = _league()
    rosters[1] = rosters[1].model_copy(update={"wins": 1, "ties": 1, "losses": 1})
    by = {p.roster_id: p for p in simulate_season(rosters, SCORES, [], playoff_teams=2)}
    assert by[2].exp_wins == 1.5


def test_division_winners_beyond_playoff_spots_seed_by_record():
    from ff.analysis.standings import _seed_order

    rosters = [Roster(roster_id=i, team_name=f"T{i}", division=d) for i, d in ((1, 1), (2, 2), (3, 3), (4, 1))]
    key = {1: (10, 0.0), 4: (9, 0.0), 2: (8, 0.0), 3: (2, 0.0)}
    # Only two division winners get top seeds; weak winner 3 falls back to its record.
    assert _seed_order(rosters, key, playoff_teams=2) == [1, 2, 4, 3]


def test_six_team_toilet_bowl_placement_order():
    import random

    from ff.analysis.standings import _simulate_toilet_bowl

    seeds = [1, 2, 3, 4, 5, 6]  # best to worst; the stronger team always wins here
    means = {rid: 200.0 - 20 * rid for rid in seeds}
    placed = _simulate_toilet_bowl(seeds, means, 0.001, random.Random(0), advances="winner")
    assert placed == [1, 2, 3, 4, 5, 6]


def test_league_draft_orders_falls_back_to_power_rank_before_week_one():
    from ff.analysis.standings import league_draft_orders
    from ff.contracts import RosterValuation

    rosters = _league()
    vals = [RosterValuation(roster_id=r.roster_id, team_name=r.team_name, power_rank=r.roster_id)
            for r in rosters]
    r1, later, playoff_teams, simulated = league_draft_orders(
        rosters, vals, None, playoff_teams=2, draft_order=DraftOrderRules(), sims=5)
    assert not simulated and later is None and playoff_teams == 2
    assert len(r1) == 5 and sorted(r1[0]) == [1, 2, 3, 4]
    r1_sim, _, _, simulated = league_draft_orders(
        rosters, vals, (SCORES, [], 2, False), playoff_teams=6, draft_order=DraftOrderRules(), sims=5)
    assert simulated and r1_sim[0] == [4, 2, 3, 1]  # same as the finished-season draft slots


def test_title_odds_play_a_bracket_with_byes():
    sim = simulate_season(_league(), SCORES, [], playoff_teams=3, sims=2000)
    by = {p.roster_id: p for p in sim}
    assert sum(p.title_odds for p in sim) == pytest.approx(1.0)
    assert by[4].title_odds == 0.0  # missed the playoffs
    # Seed 1 (team 1) has a bye and the best PPG, so it is the clear favorite.
    assert by[1].title_odds > by[2].title_odds > 0
    assert by[1].title_odds > by[3].title_odds


def test_bracket_champion_six_team_layout():
    import random

    from ff.analysis.standings import _bracket_champion
    # Seed 6 is far stronger than everyone; it must win from the 3v6 game every time.
    means = {1: 100.0, 2: 100.0, 3: 100.0, 4: 100.0, 5: 100.0, 6: 1000.0}
    rng = random.Random(0)
    assert {_bracket_champion([1, 2, 3, 4, 5, 6], means, 1.0, rng, 100.0) for _ in range(50)} == {6}
    assert _bracket_champion([], means, 1.0, rng, 100.0) is None
