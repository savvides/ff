"""Weekly advice must respect the clock, exact slots and availability."""
from datetime import datetime, timedelta, timezone

import pytest

from ff.analysis.lineup import optimal_lineup
from ff.contracts import Roster
from ff.contracts.models import WeeklyContext, WeeklyPlayer


NOW = datetime(2026, 9, 27, 17, tzinfo=timezone.utc)


def facts(**overrides):
    rows = {p: WeeklyPlayer(kickoff=NOW + timedelta(hours=i + 1), game_status="scheduled")
            for i, p in enumerate(["a", "b", "c"])}
    rows.update(overrides)
    return WeeklyContext(as_of=NOW, players=rows)


def solve(context, starters=None):
    roster = Roster(roster_id=1, player_ids=["a", "b", "c"],
                    starters=starters if starters is not None else ["a", "0"])
    return optimal_lineup(roster, {"a": {"rec": 5}, "b": {"rec": 10}, "c": {"rec": 20}},
                          {"rec": 1}, ["WR", "FLEX", "BN"],
                          {p: {"position": "WR", "full_name": p} for p in roster.player_ids},
                          weekly=context)


@pytest.mark.parametrize("actual", [0.0, -2.0])
def test_locked_starter_stays_in_exact_slot_with_actual_score(actual):
    lu = solve(facts(a=WeeklyPlayer(game_status="final", actual=actual)))
    assert [s.player_id for s in lu.slots] == ["a", "c"]
    assert lu.slots[0].locked and lu.slots[0].points == actual
    assert lu.slots[0].points_kind == "actual"


def test_locked_bench_never_enters_lineup():
    lu = solve(facts(c=WeeklyPlayer(game_status="live", actual=40)))
    assert {s.player_id for s in lu.slots} == {"a", "b"}


@pytest.mark.parametrize("offset,locked", [(1, False), (0, True), (-1, True)])
def test_kickoff_boundary(offset, locked):
    lu = solve(facts(a=WeeklyPlayer(game_status="scheduled", kickoff=NOW + timedelta(seconds=offset))))
    assert lu.slots[0].locked is locked
    if locked:
        assert lu.slots[0].player_id == "a"


def test_live_actuals_are_not_added_to_full_game_projection():
    lu = solve(facts(a=WeeklyPlayer(game_status="live", actual=3)))
    assert lu.total == 23
    assert lu.slots[0].points_kind == "actual so far"


@pytest.mark.parametrize("status", ["Out", "IR", "Suspended", "PUP"])
def test_confirmed_unavailable_player_is_not_started(status):
    lu = solve(facts(c=WeeklyPlayer(game_status="scheduled", kickoff=NOW + timedelta(hours=3), injury_status=status)))
    assert {s.player_id for s in lu.slots} == {"a", "b"}


def test_questionable_is_conditional_not_automatically_excluded():
    lu = solve(facts(c=WeeklyPlayer(game_status="scheduled", kickoff=NOW + timedelta(hours=3), injury_status="Questionable")))
    assert "c" in {s.player_id for s in lu.slots}
    assert next(s for s in lu.slots if s.player_id == "c").availability == "Questionable"


def test_unknown_timing_preserves_current_slot_and_blocks_bench():
    lu = solve(facts(a=WeeklyPlayer(), c=WeeklyPlayer()))
    assert [s.player_id for s in lu.slots] == ["a", "b"]
    assert lu.warnings


def test_empty_starter_slot_is_not_shifted():
    lu = solve(facts(a=WeeklyPlayer(game_status="final", actual=0)), ["0", "a"])
    assert lu.slots[1].player_id == "a" and lu.slots[1].locked


def test_later_selected_player_gets_flexible_slot_without_losing_points():
    lu = solve(facts())
    assert [s.player_id for s in lu.slots] == ["b", "c"]
    assert lu.total == 30


def test_unsupported_league_cannot_get_actionable_weekly_advice():
    with pytest.raises(ValueError, match="AutoSub"):
        solve(facts().model_copy(update={"blocked_reason": "AutoSubs need verified pairing data"}))


def test_missing_kickoff_is_not_an_unlocked_game():
    lu = solve(facts(c=WeeklyPlayer(game_status="scheduled")))
    assert "c" not in {s.player_id for s in lu.slots}


def test_conditional_backup_warns_before_earlier_replacement_kickoff():
    context = facts(c=WeeklyPlayer(game_status="scheduled", kickoff=NOW + timedelta(hours=3), injury_status="Questionable"))
    lu = solve(context)
    warning = next(w for w in lu.warnings if w.startswith("Conditional:"))
    assert "If out: a" in warning
    assert (NOW + timedelta(hours=1)).isoformat() in warning


def test_questionable_starter_with_unknown_timing_remains_frozen():
    lu = solve(facts(a=WeeklyPlayer(injury_status="Questionable")))
    assert lu.slots[0].player_id == "a"
    assert any("timing unverified" in w for w in lu.warnings)


def test_qa_detects_a_locked_player_moving_or_actual_score_changing():
    from ff.qa.validators import validate_lineup
    context = facts(a=WeeklyPlayer(game_status="final", actual=0))
    roster = Roster(roster_id=1, player_ids=["a", "b", "c"], starters=["a", "0"])
    lu = solve(context)
    assert all(c.passed for c in validate_lineup(lu, roster, weekly=context))
    lu.slots[0].points = 10
    assert not next(c for c in validate_lineup(lu, roster, weekly=context) if c.name == "Lineup Actual Scores").passed
    lu.slots.reverse()
    assert not next(c for c in validate_lineup(lu, roster, weekly=context) if c.name == "Lineup Preserves Frozen Slots").passed


def test_constrained_solver_matches_exhaustive_legal_lineups():
    """Independent enumeration checks the whole-lineup comparison calculation."""
    import itertools
    import random
    from ff.analysis.lineup import SLOT_ELIGIBILITY
    rng = random.Random(718)
    positions = {"a": "QB", "b": "WR", "c": "TE", "d": "RB", "e": "WR", "f": "QB"}
    slots = ["QB", "WR", "FLEX", "SUPER_FLEX"]
    roster = Roster(roster_id=1, player_ids=list(positions), starters=["a", "b", "c", "d"])
    meta = {p: {"position": pos} for p, pos in positions.items()}
    for _ in range(20):
        scores = {p: rng.randint(0, 30) for p in positions}
        scores["b"] = -2  # locked actual, even when every bench player looks better
        context = WeeklyContext(as_of=NOW, players={p: WeeklyPlayer(game_status="scheduled", kickoff=NOW + timedelta(hours=1)) for p in positions})
        context.players["b"] = WeeklyPlayer(game_status="final", actual=-2)
        result = optimal_lineup(roster, {p: {"rec": n} for p, n in scores.items()}, {"rec": 1}, slots, meta,
                                 weekly=context, required_start="f", exclude={"e"}, contingencies=False)
        legal = [order for order in itertools.permutations([p for p in positions if p != "e"], 4)
                 if order[1] == "b" and "f" in order and all(positions[p] in SLOT_ELIGIBILITY[s] for p, s in zip(order, slots))]
        assert result.total == max(sum(scores[p] for p in order) for order in legal)


def test_active_roster_pids_filters_reserve_and_taxi_for_roster_and_mocks():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from ff.services.weekly import active_roster_pids

    real_roster = Roster(
        roster_id=1,
        player_ids=["p1", "p2", "p3", "p4", "p5"],
        reserve=["p2"],
        taxi=["p4"],
    )
    assert active_roster_pids(real_roster) == ["p1", "p3", "p5"]

    duck_no_reserve_or_taxi = SimpleNamespace(player_ids=["p1", "p2"])
    assert active_roster_pids(duck_no_reserve_or_taxi) == ["p1", "p2"]

    duck_none_fields = SimpleNamespace(player_ids=["p1", "p2"], reserve=None, taxi=None)
    assert active_roster_pids(duck_none_fields) == ["p1", "p2"]

    mock_roster = MagicMock()
    mock_roster.player_ids = ["p1", "p2"]
    assert active_roster_pids(mock_roster) == ["p1", "p2"]


def test_apply_weekly_news_deduplicates_in_order_and_attaches_impacts():
    from ff.contracts import NewsImpact, NewsReview, PlayerNewsBrief
    from ff.services.weekly import apply_weekly_news

    context = facts()
    seen = []

    def fake_reviewer(pids, meta, decision):
        seen.append((list(pids), decision))
        return NewsReview(
            decision=decision,
            as_of=NOW,
            briefs=[
                PlayerNewsBrief(
                    player_id="a",
                    player_name="Player A",
                    impact=NewsImpact(
                        sentiment="positive",
                        block_weekly=False,
                        multiplier=1.1,
                        reason="Upgraded",
                        source="rules",
                    ),
                )
            ],
        )

    updated, rev = apply_weekly_news(
        context, ["b", "a", "b", "c", "a"], {"a": {"full_name": "Player A"}}, "start", reviewer=fake_reviewer
    )
    assert seen == [(["b", "a", "c"], "start")]
    assert rev.decision == "start"
    assert updated.players["a"].news_impact is not None
    assert updated.players["a"].news_impact.multiplier == 1.1
    assert context.players["a"].news_impact is None

    # Calling without explicit reviewer uses module-level review_players (stubbed offline by conftest).
    default_updated, default_rev = apply_weekly_news(context, ["a", "a"], {"a": {"full_name": "Player A"}}, "start")
    assert default_rev.decision == "start"
    assert default_updated.players["a"].news_impact is None


def test_run_weekly_waivers_orchestrates_shortlist_news_and_ranking():
    from ff.contracts import NewsImpact, NewsReview, PlayerNewsBrief
    from ff.services.weekly import run_weekly_waivers

    roster = Roster(roster_id=1, player_ids=["a", "ir1"], starters=["a"], reserve=["ir1"])
    meta = {
        "a": {"position": "WR", "full_name": "Starter WR"},
        "ir1": {"position": "WR", "full_name": "IR WR"},
        "fa1": {"position": "WR", "full_name": "Blocked FA"},
        "fa2": {"position": "WR", "full_name": "Good FA"},
    }
    projections = {
        "a": {"rec": 5},
        "fa1": {"rec": 20},
        "fa2": {"rec": 15},
    }
    context = WeeklyContext(
        as_of=NOW,
        players={
            pid: WeeklyPlayer(kickoff=NOW + timedelta(hours=2), game_status="scheduled")
            for pid in ("a", "ir1", "fa1", "fa2")
        },
    )
    calls = []

    def fake_reviewer(pids, players_meta, decision):
        calls.append((list(pids), decision))
        return NewsReview(
            decision=decision,
            as_of=NOW,
            briefs=[
                PlayerNewsBrief(
                    player_id="fa1",
                    player_name="Blocked FA",
                    impact=NewsImpact(
                        sentiment="negative",
                        block_weekly=True,
                        multiplier=0.0,
                        reason="Ruled out",
                        source="rules",
                    ),
                )
            ],
        )

    res, updated_weekly, rev = run_weekly_waivers(
        roster, [roster], projections, {"rec": 1}, ["WR", "BN"], meta, context, "2026", 1, reviewer=fake_reviewer
    )
    assert len(calls) == 1
    assert calls[0][1] == "waiver"
    assert "a" in calls[0][0]
    assert "ir1" not in calls[0][0]
    assert "fa1" in calls[0][0]
    assert updated_weekly.players["fa1"].news_impact is not None
    assert rev.decision == "waiver"
    assert [t.player_id for t in res.targets] == ["fa2"]


def test_run_player_comparison_validates_and_orchestrates_news():
    from ff.contracts import NewsImpact, NewsReview, PlayerNewsBrief
    from ff.services.weekly import run_player_comparison

    roster = Roster(roster_id=1, player_ids=["a", "b", "taxi1"], starters=["a"], taxi=["taxi1"])
    meta = {
        "a": {"position": "WR", "full_name": "Player A"},
        "b": {"position": "WR", "full_name": "Player B"},
        "taxi1": {"position": "WR", "full_name": "Taxi WR"},
    }
    projections = {"a": {"rec": 10}, "b": {"rec": 12}}
    context = WeeklyContext(
        as_of=NOW,
        players={
            pid: WeeklyPlayer(kickoff=NOW + timedelta(hours=2), game_status="scheduled")
            for pid in ("a", "b", "taxi1")
        },
    )
    calls = []

    def fake_reviewer(pids, players_meta, decision):
        calls.append((list(pids), decision))
        return NewsReview(
            decision=decision,
            as_of=NOW,
            briefs=[
                PlayerNewsBrief(
                    player_id="b",
                    player_name="Player B",
                    impact=NewsImpact(
                        sentiment="negative",
                        block_weekly=True,
                        multiplier=0.0,
                        reason="Ruled out",
                        source="rules",
                    ),
                )
            ],
        )

    with pytest.raises(ValueError, match="two different players"):
        run_player_comparison(["a", "a"], roster, projections, {"rec": 1}, ["WR", "BN"], meta, context, "2026", 1, reviewer=fake_reviewer)
    with pytest.raises(ValueError, match="both players on the selected roster"):
        run_player_comparison(["a", "other"], roster, projections, {"rec": 1}, ["WR", "BN"], meta, context, "2026", 1, reviewer=fake_reviewer)
    assert calls == []

    res, updated_weekly, rev = run_player_comparison(
        ["a", "b"], roster, projections, {"rec": 1}, ["WR", "BN"], meta, context, "2026", 1, reviewer=fake_reviewer
    )
    assert calls == [(["a", "b"], "start")]
    assert "taxi1" not in calls[0][0]
    assert updated_weekly.players["b"].news_impact is not None
    assert rev.decision == "start"
    assert "Start Player A" in res.recommendation
    assert "Excluded by severe negative news" in (res.options[1].reason or "")

