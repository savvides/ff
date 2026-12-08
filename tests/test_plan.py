from ff.analysis.plan import buy_candidates, sell_candidates, trade_stance
from ff.contracts import Asset
from ff.values import ValueBook


def _a(i, pos, age, value, redraft):
    return Asset(id=i, name=i, position=pos, age=age, value=value, redraft_value=redraft)


OLD_RB = _a("old_rb", "RB", 28, 3000, 4500)      # aging and worth more to a contender
PRIME_WR = _a("prime_wr", "WR", 25, 6000, 6000)
YOUNG_WR = _a("young_wr", "WR", 22, 4000, 2000)   # priced for the future
OLD_QB = _a("old_qb", "QB", 38, 2000, 2100)
CHEAP = _a("cheap", "RB", 30, 500, 900)
RUDOLPH = _a("rudolph", "QB", 29, 350, 950)
ASSETS = [OLD_RB, PRIME_WR, YOUNG_WR, OLD_QB, CHEAP, RUDOLPH]


def test_stance_prefers_playoff_odds_over_roster_strength():
    assert trade_stance(1, 12, 0.02) == "seller"   # strong roster, dead season
    assert trade_stance(12, 12, 0.80) == "buyer"
    assert trade_stance(6, 12, 0.30) == "hold"
    assert [trade_stance(r, 12, None) for r in (1, 6, 12)] == ["buyer", "hold", "seller"]


def test_seller_shops_aging_and_win_now_players():
    sells = sell_candidates(ASSETS, "seller")
    assert [a.id for a, _ in sells] == ["old_rb", "old_qb"]
    assert "age 28" in sells[0][1] and "50% more" in sells[0][1]
    # Holding: age alone is a reason, a win-now premium is not.
    assert [a.id for a, _ in sell_candidates([PRIME_WR, _a("x", "WR", 26, 3000, 4500)], "hold")] == []
    assert sell_candidates(ASSETS, "buyer") == []


def test_buy_targets_follow_the_stance():
    book = ValueBook(ASSETS)
    young = buy_candidates(book, set(), "seller")
    assert [a.id for a, _ in young] == ["young_wr"] and "50% of his price" in young[0][1]
    assert [a.id for a, _ in buy_candidates(book, set(), "buyer")] == ["old_rb"]
    assert buy_candidates(book, {"young_wr"}, "seller") == []
    assert buy_candidates(book, set(), "hold") == []


def test_toilet_bowl_stance_and_candidates():
    book = ValueBook(ASSETS)
    assert trade_stance(10, 12, 0.02, toilet_bowl_signal="WIN_TOILET_BOWL") == "toilet_bowl"
    assert trade_stance(10, 12, 0.02, toilet_bowl_signal="NO_OWN_FIRST") == "seller"
    assert trade_stance(6, 12, 0.30, toilet_bowl_signal="WIN_TOILET_BOWL") == "hold"

    sells = sell_candidates([OLD_RB], "toilet_bowl")
    assert sells and "worth" not in sells[0][1] and "toilet bowl" in sells[0][1].lower()

    buys = buy_candidates(book, set(), "toilet_bowl")
    buy_ids = [a.id for a, _ in buys]
    assert "young_wr" in buy_ids
    assert "cheap" in buy_ids
    assert "rudolph" in buy_ids
    assert "old_rb" not in buy_ids


def test_toilet_bowl_buy_candidates_respects_floors_and_other_stances():
    cheap_young = _a("cheap_young", "WR", 22, 1000, 400)
    sub_floor = _a("sub_floor", "RB", 30, 200, 600)
    mid_rental = _a("mid_rental", "QB", 30, 900, 1800)
    book = ValueBook([*ASSETS, cheap_young, sub_floor, mid_rental])

    tb_ids = [a.id for a, _ in buy_candidates(book, set(), "toilet_bowl")]
    assert "young_wr" in tb_ids
    assert "rudolph" in tb_ids
    assert "mid_rental" in tb_ids
    assert "cheap_young" not in tb_ids   # young-future branch still requires min_value=1500
    assert "sub_floor" not in tb_ids     # below _TOILET_BOWL_MIN_COST=250

    # Explicit min_value lower than _TOILET_BOWL_MIN_COST still works as an override
    low_ids = [a.id for a, _ in buy_candidates(book, set(), "toilet_bowl", min_value=150)]
    assert "sub_floor" in low_ids

    # Seller and buyer keep min_value=1500 floor
    assert [a.id for a, _ in buy_candidates(book, set(), "seller")] == ["young_wr"]
    assert [a.id for a, _ in buy_candidates(book, set(), "buyer")] == ["old_rb"]
