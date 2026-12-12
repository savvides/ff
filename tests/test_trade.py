from ff.analysis import (
    analyze_trade,
    apply_site_adjustments,
    evaluate_trade,
    ktc_position_deltas,
    offer_verdict,
    position_deltas,
    secondary_position_deltas,
)
from ff.contracts import Asset, TradeEvaluation, TradeSide
from ff.analysis.calculators import ktc_adjustment
from ff.values import ValueBook


def make_mock_multi_market_book() -> ValueBook:
    return ValueBook([
        Asset(id="1", name="Player A", position="WR", value=2000, secondary_value=2500),
        Asset(id="2", name="Player B", position="RB", value=1500, secondary_value=1200),
        Asset(id="3", name="Player C", position="QB", value=3000, secondary_value=2000),
        Asset(id="4", name="Player D", position="TE", value=1000, secondary_value=1800),
    ])



def test_trade_with_players_and_picks(book):
    # You give Gibbs + a 2026 2nd; you get Bijan + a 2027 1st.
    evaluation, unresolved = analyze_trade(
        side_a_tokens=["Bijan Robinson", "2027 1st"],   # you get
        side_b_tokens=["Jahmyr Gibbs", "2026 2nd"],      # you give
        book=book,
        labels=("You get", "You give"),
    )
    assert not unresolved
    assert evaluation.value_a == 12000   # 9000 + 3000
    assert evaluation.value_b == 9500    # 8000 + 1500
    assert evaluation.delta == 2500
    assert round(evaluation.pct_diff) == 21
    assert evaluation.winner() == "You get"
    assert evaluation.is_fair(threshold_pct=5) is False
    assert evaluation.is_fair(threshold_pct=25) is True


def test_trade_unresolved_surfaced(book):
    evaluation, unresolved = analyze_trade(
        ["Bijan Robinson"], ["Madeup Guy"], book
    )
    assert unresolved == ["Madeup Guy"]
    assert evaluation.value_b == 0   # unmatched asset contributes nothing


def test_even_trade_is_fair(book):
    evaluation, _ = analyze_trade(["Bijan Robinson"], ["Bijan Robinson"], book)
    assert evaluation.delta == 0
    assert evaluation.winner() == "even"
    assert evaluation.is_fair()


def test_position_deltas(book):
    evaluation, _ = analyze_trade(
        ["Bijan Robinson"], ["Ja'Marr Chase"], book  # get RB, give WR
    )
    deltas = position_deltas(evaluation)
    assert deltas["RB"] == 9000
    assert deltas["WR"] == -9500


def test_trade_with_dual_market():
    book = make_mock_multi_market_book()
    eval = evaluate_trade(give=["Player B"], get=["Player A"], book=book)
    assert eval.secondary_delta is not None
    assert eval.ktc_delta is not None
    assert eval.dealer_delta is not None
    # Raw KTC sums are kept; the totals are what keeptradecut.com shows, which adds
    # its value adjustment even to a 1-for-1 (to the side with the better asset).
    assert eval.raw_secondary_value_a == 2500 and eval.raw_secondary_value_b == 1200
    k = ktc_adjustment([2500], [1200], book.secondary_top)
    assert eval.secondary_value_a == 2500 + k.adj1 == eval.ktc_value_a == eval.dealer_value_a
    assert eval.secondary_value_b == 1200 + k.adj2
    assert eval.arbitrage_label() in ["Consensus Win", "Hype Arbitrage", "Value Arbitrage", "Consensus Loss", "Fair"]
    assert eval.delta == 500  # FantasyCalc does not adjust equal piece counts
    assert eval.secondary_delta == eval.dealer_delta == eval.ktc_delta == (2500 + k.adj1) - (1200 + k.adj2)
    assert eval.arbitrage_label() == "Consensus Win"


def test_evaluate_trade_parameter_aliases():
    book = make_mock_multi_market_book()
    # Test (give, get, book)
    e1 = evaluate_trade(give=["Player B"], get=["Player A"], book=book)
    # Test (give_inputs, get_inputs, book)
    e2 = evaluate_trade(give_inputs=["Player B"], get_inputs=["Player A"], book=book)
    # Test positional (give_inputs, get_inputs, book)
    e3 = evaluate_trade(["Player B"], ["Player A"], book)
    assert e1.delta == e2.delta == e3.delta == 500
    assert e1.secondary_delta == e2.secondary_delta == e3.secondary_delta
    assert e1.ktc_delta == e2.ktc_delta == e3.ktc_delta == e1.secondary_delta


def test_evaluate_trade_include_secondary_false():
    book = make_mock_multi_market_book()
    eval_sec = evaluate_trade(give=["Player B"], get=["Player A"], book=book, include_secondary=False)
    assert eval_sec.delta == 500
    assert eval_sec.secondary_delta is None
    assert eval_sec.ktc_delta is None
    assert eval_sec.arbitrage_label() is None

    eval_ktc = evaluate_trade(give=["Player B"], get=["Player A"], book=book, include_ktc=False)
    assert eval_ktc.delta == 500
    assert eval_ktc.secondary_delta is None
    assert eval_ktc.ktc_delta is None
    assert eval_ktc.arbitrage_label() is None


def test_trade_arbitrage_classifications_in_evaluation():
    book = ValueBook([
        Asset(id="1", name="Hype Buy", value=1000, secondary_value=2000),
        Asset(id="2", name="Hype Sell", value=2000, secondary_value=1000),
        Asset(id="3", name="Value Buy", value=2000, secondary_value=1000),
        Asset(id="4", name="Value Sell", value=1000, secondary_value=2000),
        Asset(id="5", name="Fair A", value=1000, secondary_value=1000),
        Asset(id="6", name="Fair B", value=1000, secondary_value=1000),
    ])
    # Hype Arbitrage: You get Hype Buy (FC 1000, Dealer 2000) for Hype Sell (FC 2000, Dealer 1000)
    eval_hype = evaluate_trade(give=["Hype Sell"], get=["Hype Buy"], book=book)
    assert eval_hype.arbitrage_label() == "Hype Arbitrage"

    # Value Arbitrage: You get Value Buy (FC 2000, Dealer 1000) for Value Sell (FC 1000, Dealer 2000)
    eval_val = evaluate_trade(give=["Value Sell"], get=["Value Buy"], book=book)
    assert eval_val.arbitrage_label() == "Value Arbitrage"

    # Fair:
    eval_fair = evaluate_trade(give=["Fair B"], get=["Fair A"], book=book)
    assert eval_fair.arbitrage_label() == "Fair"


def test_secondary_position_deltas():
    book = make_mock_multi_market_book()
    # Get Player A (WR 2500 Secondary), Give Player B (RB 1200 Secondary)
    eval = evaluate_trade(give=["Player B"], get=["Player A"], book=book)
    deltas = secondary_position_deltas(eval)
    assert deltas["WR"] == 2500
    assert deltas["RB"] == -1200

    # Test backward-compatible alias
    ktc_deltas = ktc_position_deltas(eval)
    assert ktc_deltas["WR"] == 2500
    assert ktc_deltas["RB"] == -1200



def test_trade_enriches_player_metadata():
    book = ValueBook([
        Asset(id="8138", name="Bijan Robinson", position="RB", value=9000),
        Asset(id="4137", name="James Conner", position="RB", value=600),
    ])
    players_meta = {
        "8138": {"full_name": "Bijan Robinson", "position": "RB", "depth_chart_order": 1},
        "4137": {"full_name": "James Conner", "position": "RB", "depth_chart_order": 3, "injury_status": "Questionable", "injury_body_part": "Foot"},
    }
    eval, _ = analyze_trade(
        side_a_tokens=["Bijan Robinson"],
        side_b_tokens=["James Conner"],
        book=book,
        players_meta=players_meta,
    )
    bijan = eval.side_a.assets[0]
    assert bijan.depth_tag == "RB1"
    assert bijan.injury_tag == ""

    conner = eval.side_b.assets[0]
    assert conner.depth_tag == "RB3"
    assert conner.injury_tag == "[Q - Foot]"
    assert conner.status_label == "RB3 [Q - Foot]"


def test_evaluate_trade_string_inputs(book):
    eval_res = evaluate_trade(
        give="Jahmyr Gibbs, 2026 2nd",
        get="Bijan Robinson, 2027 1st",
        book=book,
    )
    assert eval_res.value_a == 12000
    assert eval_res.value_b == 9500
    assert eval_res.delta == 2500



def _pick_book():
    from ff.values import ValueBook
    # FantasyCalc has only a flat 2028 1st; KTC prices Early/Mid/Late, and ff's KTC map
    # keeps the Mid value under the generic key as a flagged stand-in.
    pick = Asset(id="2028 1", name="2028 1st", kind="pick", position="PICK", value=2200,
                 secondary_value=4600, secondary_approx=True)
    player = Asset(id="p", name="Some Player", position="WR", age=24, value=2200, secondary_value=4600)
    return ValueBook([pick, player], secondary_top=9999,
                     secondary_map={"2028 1 early": 5000, "2028 1 mid": 4600, "2028 1": 4600})


def test_a_generic_future_pick_cannot_be_judged_on_ktc():
    from ff.analysis import offer_verdict
    ev, _ = analyze_trade(["2028 1st"], ["Some Player"], _pick_book())
    verdict = offer_verdict(ev)
    assert verdict.status == "CANNOT_JUDGE"
    assert "name the tier for 2028 1st" in verdict.reasons[0]


def test_a_named_pick_tier_is_priced_at_that_exact_tier_on_ktc():
    from ff.analysis import offer_verdict
    ev, _ = analyze_trade(["2028 1st (Early)"], ["Some Player"], _pick_book())
    pick = ev.side_a.assets[0]
    assert (pick.name, pick.value, pick.secondary_value, pick.secondary_approx) == (
        "2028 1st (Early)", 2200, 5000, False)
    assert offer_verdict(ev).status in ("PASS", "FAIL")  # judged, not guessed


def test_a_generic_pick_resolved_to_fantasycalcs_mid_tier_cannot_be_judged():
    """When FantasyCalc prices a year only as Early/Mid/Late, a generic ask resolves
    to Mid. KTC's Mid is an exact key, but the tier is still ff's guess."""
    from ff.analysis import offer_verdict
    from ff.values import ValueBook
    tiers = [Asset(id=f"2027 1 {t}", name=f"2027 1st ({t.capitalize()})", kind="pick", position="PICK",
                   value=v, secondary_value=v)
             for t, v in (("early", 2600), ("mid", 2200), ("late", 1800))]
    player = Asset(id="p", name="Some Player", position="WR", age=24, value=2200, secondary_value=2200)
    book = ValueBook(tiers + [player], secondary_top=9999,
                     secondary_map={"2027 1 early": 2600, "2027 1 mid": 2200, "2027 1 late": 1800})
    ev, _ = analyze_trade(["2027 1st"], ["Some Player"], book)
    verdict = offer_verdict(ev)
    assert verdict.status == "CANNOT_JUDGE"
    assert "name the tier for 2027 1st (Mid)" in verdict.reasons[0]
    assert not book.resolve("2027 1st (Mid)").secondary_approx  # a named Mid is still judged


def test_offer_verdict_dp_raw_sums_pass_and_fail():
    a = Asset(id="1", name="Player A", position="WR", value=2000, secondary_value=1000)
    b = Asset(id="2", name="Player B", position="WR", value=2050, secondary_value=1050)
    ev = TradeEvaluation(side_a=TradeSide(assets=[a]), side_b=TradeSide(assets=[b]),
                         secondary_source="dp", secondary_label="DynastyProcess")
    apply_site_adjustments(ev)
    assert ev.side_a.secondary_adjustment == 0 and ev.side_b.secondary_adjustment == 0
    v = offer_verdict(ev)
    assert v.passes and v.secondary_source == "dp" and v.secondary_label == "DynastyProcess"
    assert v.secondary_pct is not None and v.secondary_pct < 10.0
    assert v.ktc_site_pct is None and v.ktc_site_fair is None

    c = Asset(id="3", name="Player C", position="WR", value=2000, secondary_value=1400)
    ev_fail = TradeEvaluation(side_a=TradeSide(assets=[a]), side_b=TradeSide(assets=[c]),
                              secondary_source="dp", secondary_label="DynastyProcess")
    apply_site_adjustments(ev_fail)
    v_fail = offer_verdict(ev_fail)
    assert v_fail.status == "FAIL" and v_fail.secondary_pct is not None and v_fail.secondary_pct > 10.0


def test_offer_verdict_dp_unpriced_2029_pick_cannot_judge():
    a = Asset(id="1", name="Michael Pittman Jr.", position="WR", value=1158, secondary_value=461)
    p29 = Asset(id="2029 2", name="2029 2nd (Mid)", kind="pick", position="PICK", value=1308, secondary_value=None)
    ev = TradeEvaluation(side_a=TradeSide(assets=[p29]), side_b=TradeSide(assets=[a]),
                         secondary_source="dp", secondary_label="DynastyProcess")
    apply_site_adjustments(ev)
    assert ev.side_a.secondary_adjustment is None and ev.side_b.secondary_adjustment is None
    v = offer_verdict(ev)
    assert v.status == "CANNOT_JUDGE"
    assert any("DynastyProcess has no value for 2029 2nd (Mid)" in r for r in v.reasons)


def test_offer_verdict_unavailable_secondary_gives_fc_only_hint():
    a = Asset(id="1", name="A", position="WR", value=2000, secondary_value=None)
    b = Asset(id="2", name="B", position="WR", value=2050, secondary_value=None)
    ev = TradeEvaluation(side_a=TradeSide(assets=[a]), side_b=TradeSide(assets=[b]),
                         secondary_source="dp", secondary_label="DynastyProcess")
    apply_site_adjustments(ev)
    v = offer_verdict(ev)
    assert v.status == "CANNOT_JUDGE"
    assert any("--fc-only" in r for r in v.reasons)


def test_offer_verdict_fc_only_ignores_secondary_but_enforces_fc_drift():
    a = Asset(id="1", name="A", position="WR", value=2000, secondary_value=None)
    b = Asset(id="2", name="B", position="WR", value=2050, secondary_value=None)
    ev = TradeEvaluation(side_a=TradeSide(assets=[a]), side_b=TradeSide(assets=[b]),
                         secondary_source="dp", secondary_label="DynastyProcess")
    apply_site_adjustments(ev)
    v_ok = offer_verdict(ev, fc_only=True)
    assert v_ok.passes and v_ok.fc_only is True
    v_ktc_drift = offer_verdict(ev, calculator_problems=["KTC calcAdjustPackageNew() changed"], fc_only=True)
    assert v_ktc_drift.passes
    v_drift = offer_verdict(ev, calculator_problems=["FantasyCalc getValueAdjustment() changed"], fc_only=True)
    assert v_drift.status == "CANNOT_JUDGE"

    d = Asset(id="4", name="D", position="WR", value=3000, secondary_value=None)
    ev_fail = TradeEvaluation(side_a=TradeSide(assets=[a]), side_b=TradeSide(assets=[d]),
                              secondary_source="dp", secondary_label="DynastyProcess")
    apply_site_adjustments(ev_fail)
    v_fail = offer_verdict(ev_fail, fc_only=True)
    assert v_fail.status == "FAIL" and v_fail.fc_only is True


def test_effective_secondary_source_backward_compat_and_analyze_trade_dp():
    a = Asset(id="1", name="Player A", position="WR", value=2000, secondary_value=1000)
    b = Asset(id="2", name="Player B", position="WR", value=2050, secondary_value=1050)
    legacy_ktc = TradeEvaluation(side_a=TradeSide(assets=[a]), side_b=TradeSide(assets=[b]),
                                 secondary_top=9999)
    assert legacy_ktc.effective_secondary_source() == "ktc"

    dp_book = ValueBook([a, b], secondary_source="dp", secondary_label="DynastyProcess")
    ev_dp, _ = analyze_trade(["Player A"], ["Player B"], dp_book)
    assert ev_dp.secondary_source == "dp"
    assert ev_dp.secondary_label == "DynastyProcess"
    assert ev_dp.side_a.secondary_adjustment == 0
    assert ev_dp.side_b.secondary_adjustment == 0
    verdict = offer_verdict(ev_dp, calculator_problems=["KTC calcAdjustPackageNew() changed"])
    assert verdict.passes and verdict.secondary_source == "dp"

    none_book = ValueBook([a.model_copy(update={"secondary_value": None}),
                           b.model_copy(update={"secondary_value": None})],
                          secondary_source="none", secondary_label="None")
    ev_none, _ = analyze_trade(["Player A"], ["Player B"], none_book)
    assert ev_none.secondary_source == "none"
    assert ev_none.side_a.secondary_adjustment is None
    assert offer_verdict(ev_none).status == "CANNOT_JUDGE"
    assert offer_verdict(ev_none, fc_only=True).passes


def _setup_trade_class_env(monkeypatch, *, complete_sleeper: bool = True):
    from rich.console import Console
    from ff.contracts import Format, Prospect
    from ff.core.config import Config, save_config
    from ff.prospects.client import RawProspectBundle
    from ff.prospects.store import ProspectStore
    from ff.sleeper import detect_format

    league = {
        "league_id": "LG_TRADE",
        "name": "Trade Class Dynasty",
        "season": "2026",
        "total_rosters": 6,
        "roster_positions": ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "SUPER_FLEX", "BN"],
        "scoring_settings": {"rec": 1.0, "bonus_rec_te": 0.5},
        "settings": {
            "type": 2,
            "draft_rounds": 2,
            "playoff_teams": 4,
            "start_week": 1,
            "playoff_week_start": 4,
        },
    }
    users_raw = [
        {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Dynasty Warriors"}},
        {"user_id": "u2", "display_name": "troyharris", "metadata": {"team_name": "Troy Harris"}},
        {"user_id": "u3", "display_name": "bob", "metadata": {"team_name": "Gridiron Kings"}},
        {"user_id": "u4", "display_name": "carol", "metadata": {"team_name": "Rebuild Crew"}},
        {"user_id": "u5", "display_name": "dave", "metadata": {"team_name": "Mid Pack"}},
        {"user_id": "u6", "display_name": "eve", "metadata": {"team_name": "Title Chasers"}},
    ]
    rosters_raw = [
        {"roster_id": 1, "owner_id": "u1", "players": ["p1"], "starters": ["p1"],
         "settings": {"wins": 1, "losses": 1, "ties": 0, "fpts": 230, "fpts_decimal": 0}},
        {"roster_id": 2, "owner_id": "u2", "players": ["p2"], "starters": ["p2"],
         "settings": {"wins": 1, "losses": 1, "ties": 0, "fpts": 215, "fpts_decimal": 0}},
        {"roster_id": 3, "owner_id": "u3", "players": ["p3"], "starters": ["p3"],
         "settings": {"wins": 2, "losses": 0, "ties": 0, "fpts": 280, "fpts_decimal": 0}},
        {"roster_id": 4, "owner_id": "u4", "players": ["p4"], "starters": ["p4"],
         "settings": {"wins": 0, "losses": 2, "ties": 0, "fpts": 160, "fpts_decimal": 0}},
        {"roster_id": 5, "owner_id": "u5", "players": ["p5"], "starters": ["p5"],
         "settings": {"wins": 1, "losses": 1, "ties": 0, "fpts": 205, "fpts_decimal": 0}},
        {"roster_id": 6, "owner_id": "u6", "players": ["p6"], "starters": ["p6"],
         "settings": {"wins": 2, "losses": 0, "ties": 0, "fpts": 265, "fpts_decimal": 0}},
    ]
    players_meta = {
        "p1": {"full_name": "Trey McBride", "position": "TE", "team": "ARI", "age": 26, "years_exp": 4},
        "p2": {"full_name": "Josh Allen", "position": "QB", "team": "BUF", "age": 30, "years_exp": 8},
        "p3": {"full_name": "Ja'Marr Chase", "position": "WR", "team": "CIN", "age": 26, "years_exp": 5},
        "p4": {"full_name": "Bench WR", "position": "WR", "team": "NYJ", "age": 23, "years_exp": 1},
        "p5": {"full_name": "Jayden Daniels", "position": "QB", "team": "WAS", "age": 25, "years_exp": 2},
        "p6": {"full_name": "Jahmyr Gibbs", "position": "RB", "team": "DET", "age": 24, "years_exp": 3},
    }
    # Troy Harris (2) traded away own 1st (to 4) and holds Mid Pack's (5) 1st.
    # Gridiron Kings (3) holds both own 1st (Late) and Rebuild Crew's (4) 1st (Early).
    traded = [
        {"season": "2027", "round": 1, "roster_id": 2, "previous_owner_id": 2, "owner_id": 4},
        {"season": "2027", "round": 1, "roster_id": 5, "previous_owner_id": 5, "owner_id": 2},
        {"season": "2027", "round": 1, "roster_id": 4, "previous_owner_id": 4, "owner_id": 3},
    ]
    matchup_weeks = {
        1: [
            {"roster_id": 3, "matchup_id": 1, "points": 145.0},
            {"roster_id": 4, "matchup_id": 1, "points": 80.0},
            {"roster_id": 1, "matchup_id": 2, "points": 120.0},
            {"roster_id": 2, "matchup_id": 2, "points": 110.0},
            {"roster_id": 6, "matchup_id": 3, "points": 135.0},
            {"roster_id": 5, "matchup_id": 3, "points": 105.0},
        ],
        2: [
            {"roster_id": 3, "matchup_id": 1, "points": 135.0},
            {"roster_id": 1, "matchup_id": 1, "points": 115.0},
            {"roster_id": 2, "matchup_id": 2, "points": 115.0},
            {"roster_id": 6, "matchup_id": 2, "points": 110.0},
            {"roster_id": 5, "matchup_id": 3, "points": 120.0},
            {"roster_id": 4, "matchup_id": 3, "points": 80.0},
        ],
        3: [
            {"roster_id": 3, "matchup_id": 1},
            {"roster_id": 4, "matchup_id": 1},
            {"roster_id": 1, "matchup_id": 2},
            {"roster_id": 6, "matchup_id": 2},
            {"roster_id": 5, "matchup_id": 3},
            {"roster_id": 2, "matchup_id": 3},
        ],
    }

    trade_book = ValueBook(
        [
            Asset(id="p1", name="Trey McBride", position="TE", team="ARI", age=26, value=5500, secondary_value=5600),
            Asset(id="p2", name="Josh Allen", position="QB", team="BUF", age=30, value=9500, secondary_value=9500),
            Asset(id="p3", name="Ja'Marr Chase", position="WR", team="CIN", age=26, value=9200, secondary_value=9200),
            Asset(id="p4", name="Bench WR", position="WR", team="NYJ", age=23, value=1800, secondary_value=1800),
            Asset(id="p5", name="Jayden Daniels", position="QB", team="WAS", age=25, value=6000, secondary_value=6000),
            Asset(id="p6", name="Jahmyr Gibbs", position="RB", team="DET", age=24, value=8400, secondary_value=8400),
            Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=6400, secondary_value=6400),
            Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=5300, secondary_value=5300),
            Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=3900, secondary_value=3900),
            Asset(id="2027 1", name="2027 1st", kind="pick", position="PICK", value=5000, secondary_value=5000),
            Asset(id="2027 2", name="2027 2nd", kind="pick", position="PICK", value=1600, secondary_value=1600),
        ],
        fmt=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=6, ppr=1.0, tep=0.5),
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_map={
            "2027 1 early": 6400,
            "2027 1 mid": 5300,
            "2027 1 late": 3900,
            "2027 1": 5000,
            "2027 2": 1600,
        },
    )

    espn_prospects = [
        Prospect(prospect_key=name.lower(), name=name, position=pos, draft_year=2027,
                 espn_id=str(100 + i), college=college, nfl_overall_rank=rk,
                 source="espn", source_label="ESPN")
        for i, (name, pos, rk, college) in enumerate([
            ("Jeremiah Smith", "WR", 1, "Ohio State"),
            ("Arch Manning", "QB", 2, "Texas"),
            ("Ryan Williams", "WR", 3, "Alabama"),
            ("Jadan Baugh", "RB", 5, "Florida"),
            ("Bryce Underwood", "QB", 6, "Michigan"),
            ("Cam Coleman", "WR", 8, "Auburn"),
            ("Nate Frazier", "RB", 11, "Georgia"),
            ("Dakorien Moore", "WR", 14, "Oregon"),
            ("Luke Hasz", "TE", 18, "Ole Miss"),
            ("Dylan Raiola", "QB", 22, "Nebraska"),
        ], 1)
    ]

    if complete_sleeper:
        class CompleteSleeper:
            def state(self, sport="nfl", *, fresh=False):
                return {"season": "2026", "previous_season": "2025", "week": 3, "display_week": 3}

            def league(self, lid, *, fresh=False):
                return league

            def rosters(self, lid, *, fresh=False):
                return rosters_raw

            def league_users(self, lid):
                return users_raw

            def players(self, sport="nfl", *, fresh=False):
                return players_meta

            def traded_picks(self, lid):
                return traded

            def matchups(self, lid, week, *, ttl=0):
                return matchup_weeks.get(week, [])

            def drafts(self, lid):
                return [{"draft_id": "D2026", "status": "complete", "type": "linear",
                         "season": "2026", "settings": {"teams": 6, "rounds": 2}}]

        sleeper_inst = CompleteSleeper()
    else:
        class MinimalSleeper:
            def state(self, sport="nfl", *, fresh=False):
                return {"season": "2026", "previous_season": "2025"}

            def league(self, lid, *, fresh=False):
                return league

            def rosters(self, lid, *, fresh=False):
                return rosters_raw

            def league_users(self, lid):
                return users_raw

            def players(self, sport="nfl", *, fresh=False):
                return players_meta

        sleeper_inst = MinimalSleeper()

    class StubValues:
        def fetch(self, fmt, include_secondary=True, include_ktc=True, **kwargs):
            return trade_book

    retries_seen = []

    class StubProspectClient:
        def __init__(self, store=None, espn_client=None):
            self.store = store

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            retries_seen.append(retries)
            return RawProspectBundle(espn_raw=list(espn_prospects))

    save_config(Config(
        league_id="LG_TRADE",
        season=2026,
        name="Trade Class Dynasty",
        format=detect_format(league),
        username="alice",
        user_name="alice",
        user_id="u1",
    ))
    ProspectStore(2027).upsert_target("Cam Coleman", priority="must", position="WR")
    monkeypatch.setattr("ff.cli.console", Console(width=200))
    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: sleeper_inst)
    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: StubValues())
    monkeypatch.setattr("ff.cli.ProspectClient", StubProspectClient)
    return trade_book, retries_seen


def test_trade_team_prefixed_pick_and_prospect_context(monkeypatch):
    from typer.testing import CliRunner
    from ff.cli import app

    trade_book, retries_seen = _setup_trade_class_env(monkeypatch, complete_sleeper=True)
    runner = CliRunner()

    # Exact baseline math for Trey McBride vs 2027 1st (Mid)
    expected_ev, _ = analyze_trade(["2027 1st (Mid)"], ["Trey McBride"], trade_book)
    expected_verdict = offer_verdict(expected_ev)
    assert expected_ev.delta == -200
    assert expected_verdict.status == "PASS"

    for args in (
        ["trade", "--give", "Trey McBride", "--get", "Troy Harris 2027 1st"],
        ["trade", "--give", "Trey McBride", "--get", "Troy's 2027 1st"],
        ["trade", "--give", "Trey McBride", "--get", "2027 1st", "--partner", "Troy Harris"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 0, f"{args} failed: {res.output}"
        assert "2027 1st (Mid)" in res.output
        assert "Mid Pack" in res.output
        assert "priced as a generic pick" not in res.output
        assert "-200" in res.output
        assert "PASS" in res.output
        assert "Upcoming Class Context" in res.output
        assert "1.0" in res.output
        assert "Playoff bubble:" in res.output
        assert "% avail" in res.output
        assert "Cam Coleman" in res.output
        assert "MUST" in res.output
        assert retries_seen and all(r is False for r in retries_seen)

    # Manager owning multiple picks in that round selects highest-value owned pick and prints disambiguation note
    res_multi = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Gridiron Kings 2027 1st"],
    )
    assert res_multi.exit_code == 0, res_multi.output
    assert "2027 1st (Early)" in res_multi.output
    assert "owns 2" in res_multi.output.lower()
    assert "highest-value" in res_multi.output.lower()


def test_trade_no_prospects_and_offline_fallback(monkeypatch):
    import responses
    from typer.testing import CliRunner
    from ff.cli import app
    from ff.prospects import ProspectClient

    _setup_trade_class_env(monkeypatch, complete_sleeper=True)
    runner = CliRunner()

    # --no-prospects keeps pick resolution + full verdict and suppresses the Upcoming Class Context panel
    res_no = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Troy Harris 2027 1st", "--no-prospects"],
    )
    assert res_no.exit_code == 0, res_no.output
    assert "2027 1st (Mid)" in res_no.output
    assert "offer rule: PASS" in res_no.output
    assert "Upcoming Class Context" not in res_no.output
    assert "context unavailable" not in res_no.output.lower()

    # Non-upcoming pick year (e.g. 2028) does not trigger Upcoming Class Context or fallback notes
    res_2028 = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "2028 1st"],
    )
    assert res_2028.exit_code == 0, res_2028.output
    assert "Upcoming Class Context" not in res_2028.output

    # Offline ESPN feed with retries=False still prints full verdict + dim fallback note
    monkeypatch.setattr("ff.cli.ProspectClient", ProspectClient)
    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes?limit=100&page=1",
            status=500,
        )
        res_off = runner.invoke(
            app,
            ["trade", "--give", "Trey McBride", "--get", "Troy Harris 2027 1st"],
        )
    assert res_off.exit_code == 0, res_off.output
    assert "offer rule: PASS" in res_off.output
    assert "unavailable" in res_off.output.lower()

    # Unknown --partner fails cleanly
    res_bad_partner = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "2027 1st", "--partner", "No Such Manager"],
    )
    assert res_bad_partner.exit_code == 1
    assert "could not find team" in res_bad_partner.output.lower()

    # Mocked SleeperClient lacking drafts/traded_picks degrades cleanly without failing ff trade
    _setup_trade_class_env(monkeypatch, complete_sleeper=False)
    res_min = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "2027 1st"],
    )
    assert res_min.exit_code == 0, res_min.output
    assert "verdict" in res_min.output.lower()
    assert "unavailable" in res_min.output.lower()


def test_trade_two_year_ledger_strict_qa_tier_note_and_single_slot(monkeypatch):
    from typer.testing import CliRunner
    import ff.cli as cli_mod
    from ff.cli import app
    from ff.qa.models import QAInvariantError

    _setup_trade_class_env(monkeypatch, complete_sleeper=True)
    runner = CliRunner()

    # 1. _league_windows receives a 2-season pick ledger (2027 and 2028)
    captured_ledgers = []
    orig_league_windows = cli_mod._league_windows

    def spy_league_windows(*args, **kwargs):
        captured_ledgers.append(kwargs.get("ledger"))
        return orig_league_windows(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "_league_windows", spy_league_windows)
    res_ok = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Troy Harris 2027 1st"],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert len(captured_ledgers) == 1 and captured_ledgers[0] is not None
    ledger_seasons = {pk.season for tp in captured_ledgers[0] for pk in tp.picks}
    assert {"2027", "2028"}.issubset(ledger_seasons)

    # 2. Tier-mismatch fallback note mentions requested tier
    res_tier = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Troy Harris 2027 early 1st"],
    )
    assert res_tier.exit_code == 0, res_tier.output
    assert "currently owns no 2027 early 1st pick" in res_tier.output.lower()

    # 3. Single-slot projected range (slot_low == slot_high) renders 1.01, not 1.01-1.01
    monkeypatch.setattr(
        cli_mod,
        "league_draft_orders",
        lambda *a, **k: ([[4, 5, 1, 2, 6, 3] for _ in range(10)], None, 6, True),
    )
    res_single = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "2027 1.01"],
    )
    assert res_single.exit_code == 0, res_single.output
    assert "Projected slot: 1.01 (~1.01)" in res_single.output
    assert "1.01-1.01" not in res_single.output

    # 4. QAInvariantError from rookie_mock propagates under FF_QA=strict
    monkeypatch.setenv("FF_QA", "strict")
    orig_run_qa = cli_mod.run_qa

    def failing_run_qa(kind, **kwargs):
        if kind == "rookie_mock":
            raise QAInvariantError("rookie_mock", ["forced rookie_mock strict failure"])
        return orig_run_qa(kind, **kwargs)

    monkeypatch.setattr(cli_mod, "run_qa", failing_run_qa)
    res_qa = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Troy Harris 2027 1st"],
    )
    assert res_qa.exit_code != 0
    assert isinstance(res_qa.exception, QAInvariantError)


def test_trade_toilet_bowl_first_origins_and_non_playoff_filter(monkeypatch):
    from typer.testing import CliRunner
    import ff.cli as cli_mod
    from ff.cli import app
    from ff.contracts import DraftOrderRules
    from ff.core.config import load_config, save_config

    _setup_trade_class_env(monkeypatch, complete_sleeper=True)
    cfg = load_config()
    cfg.draft_order = DraftOrderRules(
        round1_mode="toilet_bowl_lottery",
        lottery_weights=[20, 10],
        toilet_bowl_advances="winner",
    )
    save_config(cfg)

    seen_filter_kwargs = []
    orig_eval_filters = cli_mod.evaluate_trade_filters

    def _spy_eval_filters(*args, **kwargs):
        seen_filter_kwargs.append(kwargs)
        return orig_eval_filters(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "evaluate_trade_filters", _spy_eval_filters)
    runner = CliRunner()

    # In _setup_trade_class_env (6 teams, 4 playoff): Rebuild Crew (4) and Mid Pack (5) miss playoffs.
    # Gridiron Kings (3) owns Rebuild Crew's (4) 2027 1st, while Alice (1, playoff team) gives Trey McBride.
    res = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Gridiron Kings 2027 1st", "--no-prospects"],
    )
    assert res.exit_code == 0, res.output
    assert seen_filter_kwargs
    kw = seen_filter_kwargs[-1]
    assert kw["draft_order"] == cfg.draft_order
    assert kw["next_season"] == "2027"
    assert kw["get_first_origins"] == {4}
    assert kw["give_first_origins"] is None
    assert kw["non_playoff_roster_ids"] is not None and 4 in kw["non_playoff_roster_ids"]
    assert "Toilet Bowl" in res.output

    # With Upcoming Class Context enabled (default), simulate_rookie_mock receives non-None later_draft_orders
    seen_mock_later = []
    orig_sim_mock = cli_mod.simulate_rookie_mock

    def _spy_sim_mock(*args, **kwargs):
        seen_mock_later.append(kwargs.get("later_draft_orders"))
        return orig_sim_mock(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "simulate_rookie_mock", _spy_sim_mock)
    res_ctx = runner.invoke(
        app,
        ["trade", "--give", "Trey McBride", "--get", "Gridiron Kings 2027 1st"],
    )
    assert res_ctx.exit_code == 0, res_ctx.output
    assert seen_mock_later and seen_mock_later[-1] is not None
    assert "Upcoming Class Context" in res_ctx.output


