"""ff.offers: only packages that pass the offer rule on site-adjusted
numbers come back, best rebuild fit first."""

from ff import offers as find_offers
from ff.contracts import Asset

TOP = 9999
SALE = Asset(id="1", name="Vet QB", position="QB", age=38, value=3000, secondary_value=5000, redraft_value=2800)


def _theirs():
    return [
        Asset(id="2", name="Young Twin", position="WR", age=24, value=3000, secondary_value=5000),
        Asset(id="3", name="Old Twin", position="WR", age=31, value=3000, secondary_value=5000),
        Asset(id="4", name="Stud", position="RB", age=23, value=8000, secondary_value=9000),
        Asset(id="5", name="Half A", position="WR", age=24, value=1500, secondary_value=2500),
        Asset(id="6", name="Half B", position="WR", age=24, value=1500, secondary_value=2500),
    ]


def test_only_passing_packages_come_back_and_each_re_judges_as_pass():
    rows = find_offers.search([SALE], _theirs(), [], top=TOP)
    assert [r["get"] for r in rows] == [["Young Twin"]]
    for r in rows:
        _, verdict = find_offers.judge([SALE], [a for a in _theirs() if a.name in r["get"]], top=TOP)
        assert verdict.passes and r["fc_pct"] < 10 and r["ktc_pct"] < 10


def test_older_players_are_never_offered_back():
    names = {n for r in find_offers.search([SALE], _theirs(), [], top=TOP, limit=50) for n in r["get"]}
    assert "Old Twin" not in names


def test_a_raw_even_two_for_one_fails_once_the_sites_adjust_it():
    # 3000 vs 1500 + 1500 sums even, but FantasyCalc credits the single-asset side
    # floor(min(1500 * 0.6982, 753)) = 753 -> 3753 vs 3000, a 20% gap.
    _, verdict = find_offers.judge([SALE], [a for a in _theirs() if a.name.startswith("Half")], top=TOP)
    assert verdict.status == "FAIL" and round(verdict.fc_pct, 1) == 20.1
    rows = find_offers.search([SALE], _theirs(), [], top=TOP, limit=50)
    assert ["Half A", "Half B"] not in [r["get"] for r in rows]


def test_ledger_picks_are_priced_at_their_projected_tier_and_labeled_by_origin():
    from ff.contracts import FuturePick
    from ff.values import ValueBook
    flat = Asset(id="2028 4", name="2028 4th", kind="pick", position="PICK", value=800,
                 secondary_value=1600, secondary_approx=True)
    book = ValueBook([flat], secondary_top=9999,
                     secondary_map={"2028 4 early": 1900, "2028 4 mid": 1600, "2028 4 late": 1300})
    picks = [FuturePick(season="2028", round=4, original_roster_id=7),
             FuturePick(season="2028", round=4, original_roster_id=8)]  # both project Late
    origins = {}
    assets = find_offers._roster_assets(book, [], picks, lambda rid, rnd: "late",
                                        lambda rid: f"from roster {rid}", origins)
    assert [(a.name, a.value, a.secondary_value, a.secondary_approx) for a in assets] == [
        ("2028 4th (Late)", 800, 1300, False), ("2028 4th (Late) #2", 800, 1300, False)]
    assert origins == {"2028 4th (Late)": "from roster 7", "2028 4th (Late) #2": "from roster 8"}


def test_two_picks_at_the_same_tier_can_both_be_asked_for_and_are_not_listed_twice():
    pick = Asset(id="2028 2 late", name="2028 2nd (Late)", kind="pick", position="PICK",
                 value=3000, secondary_value=5000)
    twin = pick.model_copy(update={"name": "2028 2nd (Late) #2"})
    assert [r["get"] for r in find_offers.search([SALE], [pick, twin], [], top=TOP)] == [["2028 2nd (Late)"]]
    other = Asset(id="1b", name="Vet WR", position="WR", age=33, value=3000, secondary_value=5000)
    assert [r["get"] for r in find_offers.search([SALE, other], [pick, twin], [], top=TOP)] == [
        ["2028 2nd (Late)", "2028 2nd (Late) #2"]]


RPOS = ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN", "BN"]
MY_PLAYERS = [  # a weak QB room, two strong TEs
    SALE.model_copy(update={"position": "WR"}),
    Asset(id="m1", name="My QB", position="QB", age=30, value=500, secondary_value=1200),
    Asset(id="m2", name="My TE1", position="TE", age=23, value=6000, secondary_value=7000),
    Asset(id="m3", name="My TE2", position="TE", age=24, value=5000, secondary_value=6000),
    Asset(id="m4", name="My RB", position="RB", age=24, value=4000, secondary_value=5500),
    Asset(id="m5", name="My RB2", position="RB", age=25, value=3500, secondary_value=5000),
    Asset(id="m6", name="My WR", position="WR", age=24, value=4500, secondary_value=6000),
]


def test_a_young_starter_at_a_need_outranks_a_surplus_piece_of_equal_value():
    theirs = [
        Asset(id="q", name="Young QB", position="QB", age=24, value=3000, secondary_value=5000),
        Asset(id="t", name="Young TE", position="TE", age=23, value=3000, secondary_value=5000),
    ]
    rows = find_offers.search([SALE], theirs, [], top=TOP, my_players=MY_PLAYERS,
                              roster_positions=RPOS, needs={"QB"}, limit=50)
    singles = [r for r in rows if len(r["get"]) == 1]
    assert [r["get"] for r in singles] == [["Young QB"], ["Young TE"]]  # both pass; the QB fills the need
    assert singles[0]["roles"]["Young QB"] == "starts at QB"
    assert singles[1]["roles"]["Young TE"] == "surplus TE, behind My TE1, My TE2"  # TE2 starts at FLEX
    assert singles[1]["net_youth"] == 0  # a surplus piece is not counted as gained young value


def test_warnings_for_injured_falling_or_dropped_pieces():
    hurt = Asset(id="f", name="Hurt TE", position="TE", age=23, value=1800, secondary_value=3600,
                 injury_status="Questionable", injury_body_part="Ankle", trend_30day=-715)
    warn = find_offers.flags(hurt, dropped={"f"})
    assert warn[0].startswith("Q") and "value -715 in 30 days" in warn
    assert "among Sleeper's most-dropped players today" in warn


def test_a_flagged_starter_is_not_counted_as_young_value():
    theirs = [
        Asset(id="q", name="Young QB", position="QB", age=24, value=3000, secondary_value=5000),
        Asset(id="f", name="Hurt QB", position="QB", age=24, value=3000, secondary_value=5000,
              injury_status="Questionable", injury_body_part="Ankle"),
    ]
    rows = find_offers.search([SALE], theirs, [], top=TOP, my_players=MY_PLAYERS,
                              roster_positions=RPOS, needs={"QB"}, dropped=set(), limit=50)
    singles = [r for r in rows if len(r["get"]) == 1]
    assert [r["get"] for r in singles] == [["Young QB"], ["Hurt QB"]]
    assert singles[1]["roles"]["Hurt QB"] == "starts at QB" and singles[1]["net_youth"] == 0


def _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta, traded_picks,
                     trending, book, *, seen_vc=None):
    from ff.core.config import Config
    from ff.sleeper import detect_format

    cfg = Config(
        league_id="LG1", season="2026", name="Test Dynasty",
        format=detect_format(league), username="alice", user_id="userA",
    )

    class _StubSleeper:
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

        def trending(self, sport="nfl", kind="add", lookback_hours=24, limit=25):
            return trending

        def traded_picks(self, lid):
            return traded_picks

        def matchups(self, lid, week, *, ttl=0):
            return []

        def drafts(self, lid):
            return [{"draft_id": "DR1", "status": "complete", "type": "linear",
                     "season": "2026", "settings": {"teams": 3, "rounds": 2}}]

    class _StubVC:
        def __init__(self, *args, **kwargs):
            if seen_vc is not None:
                seen_vc.append(kwargs)

        def fetch(self, fmt, **kwargs):
            return book

    monkeypatch.setattr(find_offers, "load_config", lambda: cfg)
    monkeypatch.setattr(find_offers, "SleeperClient", lambda *a, **k: _StubSleeper())
    monkeypatch.setattr(find_offers, "ValuesClient", _StubVC)
    monkeypatch.setattr(find_offers, "check_calculators", lambda *a, **k: [])


def test_offers_search_with_dp_market():
    sale_dp = Asset(id="1", name="Vet QB", position="QB", age=38, value=3000, secondary_value=2000,
                    redraft_value=2800)
    theirs_dp = [
        Asset(id="2", name="Young WR", position="WR", age=24, value=3050, secondary_value=2050),
        Asset(id="3", name="DP Overvalued", position="WR", age=24, value=3000, secondary_value=4000),
        Asset(id="4", name="Old WR", position="WR", age=31, value=3000, secondary_value=2000),
    ]
    rows = find_offers.search(
        [sale_dp], theirs_dp, [], top=None,
        secondary_source="dp", secondary_label="DynastyProcess",
    )
    assert [r["get"] for r in rows] == [["Young WR"]]
    assert rows[0]["fc_pct"] < 10
    assert rows[0]["secondary_pct"] is not None and rows[0]["secondary_pct"] < 10
    assert rows[0]["ktc_pct"] is None
    _, verdict = find_offers.judge(
        [sale_dp], [theirs_dp[0]], top=None,
        secondary_source="dp", secondary_label="DynastyProcess",
    )
    assert verdict.passes and verdict.secondary_source == "dp"


def test_offers_search_fc_only_mode():
    sale_no_sec = Asset(id="1", name="Vet QB", position="QB", age=38, value=3000,
                        secondary_value=None, redraft_value=2800)
    theirs_no_sec = [
        Asset(id="2", name="Young WR", position="WR", age=24, value=3050, secondary_value=None),
        Asset(id="3", name="Reach WR", position="WR", age=24, value=5000, secondary_value=None),
    ]
    rows = find_offers.search([sale_no_sec], theirs_no_sec, [], top=None, fc_only=True)
    assert [r["get"] for r in rows] == [["Young WR"]]
    assert rows[0]["fc_pct"] < 10
    assert rows[0]["secondary_pct"] is None
    assert rows[0]["ktc_totals"] == (None, None)


def test_offers_main_empty_secondary_market_gives_actionable_error(
    monkeypatch, capsys, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from ff.values import ValueBook

    empty_sec_book = ValueBook(
        [a.model_copy() for a in book.assets],
        secondary_map={},
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
    )
    _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta,
                     traded_picks, trending, empty_sec_book)

    rc = find_offers.main(["--sell", "Ja'Marr Chase"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "values unavailable" in captured.err
    assert "--fc-only" in captured.err
    assert "--ktc-file" in captured.err


def test_offers_main_unpriced_rostered_asset_distinct_from_missing(
    monkeypatch, capsys, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from ff.values import ValueBook

    # Roster 1 owns Ja'Marr Chase (7564) and Jahmyr Gibbs (9221); DP only prices Chase & Bijan.
    dp_map = {"7564": 9000, "8138": 8900}
    assets = [
        a.model_copy(update={"secondary_value": dp_map.get(a.id)})
        for a in book.assets
    ]
    dp_book = ValueBook(
        assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
    )
    _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta,
                     traded_picks, trending, dp_book)

    rc_unpriced = find_offers.main(["--sell", "Jahmyr Gibbs"])
    cap_unpriced = capsys.readouterr()
    assert rc_unpriced == 2
    assert cap_unpriced.out == ""
    assert "on your roster in FantasyCalc, but unpriced in DynastyProcess (pass --fc-only or --market ktc)" in cap_unpriced.err
    assert "not on your roster" not in cap_unpriced.err

    rc_missing = find_offers.main(["--sell", "Bijan Robinson"])
    cap_missing = capsys.readouterr()
    assert rc_missing == 2
    assert cap_missing.out == ""
    assert "not on your roster" in cap_missing.err


def test_offers_main_dp_skips_2029_picks_with_note_and_prints_tep_caveat(
    monkeypatch, capsys, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from ff.values import ValueBook

    dp_map = {"7564": 9000, "8138": 8900, "2027 1": 3100, "2028 1": 2200}
    assets = [a.model_copy(update={"secondary_value": dp_map.get(a.id)}) for a in book.assets]
    assets.append(Asset(id="2029 1", name="2029 1st", kind="pick", position="PICK",
                        value=2000, secondary_value=None))
    dp_book = ValueBook(
        assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
        secondary_notes=["DynastyProcess values do not adjust for TE premium"],
    )
    _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta,
                     traded_picks, trending, dp_book)

    rc = find_offers.main(["--sell", "Ja'Marr Chase", "--to", "Gridiron Kings", "--years", "3"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "2029" in out and "skipped" in out.lower()
    assert out.count("DynastyProcess values do not adjust for TE premium") == 1
    assert "Bijan Robinson" in out


def test_offers_main_missing_ktc_file_errors_cleanly(
    monkeypatch, capsys, tmp_path, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book, fc_entries,
):
    from ff.values import ValuesClient as RealValuesClient

    _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta,
                     traded_picks, trending, book)
    monkeypatch.setattr(find_offers, "ValuesClient", RealValuesClient)
    monkeypatch.setattr("ff.values.client.get_json", lambda *a, **k: fc_entries)

    rc = find_offers.main(["--sell", "Ja'Marr Chase", "--ktc-file", str(tmp_path / "missing.json")])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "Invalid or missing KTC pool file" in captured.err


def test_offers_main_unpriced_2029_sell_pick_explains_dp_gap(
    monkeypatch, capsys, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from ff.values import ValueBook

    dp_map = {"7564": 9000, "8138": 8900, "2027 2": 1500, "2028 2": 1300}
    assets = [a.model_copy(update={"secondary_value": dp_map.get(a.id)}) for a in book.assets]
    assets.append(Asset(id="2029 2", name="2029 2nd", kind="pick", position="PICK",
                        value=1200, secondary_value=None))
    dp_book = ValueBook(
        assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
    )
    _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta,
                     traded_picks, trending, dp_book)

    rc = find_offers.main(["--sell", "2029 2nd", "--years", "3"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "on your roster in FantasyCalc, but unpriced in DynastyProcess (pass --fc-only or --market ktc)" in captured.err
    assert "not on your roster" not in captured.err


def test_search_includes_give_assets_with_balancer():
    sale = [Asset(id="1", name="Vet QB", position="QB", age=38, value=2500, secondary_value=3000)]
    balancer = Asset(id="b1", name="Vet WR", position="WR", age=30, value=1000, secondary_value=2000)
    theirs = [Asset(id="2", name="Young WR", position="WR", age=24, value=3000, secondary_value=5000)]
    rows = find_offers.search(
        sale,
        theirs,
        [balancer],
        top=None,
        secondary_source="dp",
        secondary_label="DynastyProcess",
    )
    assert len(rows) == 1
    assert [a.id for a in rows[0]["give_assets"]] == ["1", "b1"]


def test_offers_main_reviews_give_side_balancer_players_and_uses_cli_console(
    monkeypatch, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from datetime import datetime, timezone
    from rich.console import Console
    from ff import cli as ff_cli
    from ff.contracts import FeedStatus, NewsItem, NewsReview, PlayerNewsBrief
    from ff.values import ValueBook

    assert not hasattr(find_offers, "Console")

    fc_map = {"7564": 4000, "9221": 4000, "8138": 7800}
    dp_map = {"7564": 4000, "9221": 4000, "8138": 8000}
    assets = [
        a.model_copy(
            update={
                "value": fc_map.get(a.id, a.value),
                "secondary_value": dp_map.get(a.id),
            }
        )
        for a in book.assets
    ]
    dp_book = ValueBook(
        assets,
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_top=None,
    )
    _stub_offers_env(
        monkeypatch,
        league,
        rosters_raw,
        users_raw,
        players_meta,
        traded_picks,
        trending,
        dp_book,
    )

    captured_ids = []

    def _spy_review(player_ids, meta, decision, **kwargs):
        captured_ids.extend(player_ids)
        return NewsReview(
            decision=decision,
            as_of=datetime(2026, 11, 24, tzinfo=timezone.utc),
            briefs=[
                PlayerNewsBrief(
                    player_id="9221",
                    player_name="Jahmyr Gibbs",
                    items=[
                        NewsItem(
                            provider="sleeper",
                            source="RotoWire",
                            title="Gibbs news headline",
                            published=int(datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc).timestamp() * 1000),
                        )
                    ],
                    flags=[],
                    feeds=[FeedStatus(provider="sleeper", ok=True, item_count=1)],
                    warnings=[],
                )
            ],
            degraded_feeds=[],
            warnings=[],
        )

    rec_console = Console(record=True, width=120)
    monkeypatch.setattr(ff_cli, "console", rec_console)
    monkeypatch.setattr(find_offers, "review_players", _spy_review)

    rc = find_offers.main(["--sell", "Ja'Marr Chase", "--with", "Jahmyr Gibbs", "--to", "Gridiron Kings"])
    assert rc == 0
    assert set(captured_ids) == {"7564", "9221", "8138"}
    out = rec_console.export_text()
    assert "Latest News Review" in out
    assert "Gibbs news headline" in out


def test_offers_passes_round1_ranks_to_pick_ledger(
    monkeypatch, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from rich.console import Console
    from ff import cli as ff_cli
    from ff.contracts import DraftOrderRules, Format
    from ff.core.config import Config
    from ff.values import ValueBook

    # 4-team league with 2 playoff teams and 2 non-playoff teams where Team 4 is stronger
    # than Team 3 in PPG/TB while worse in regular-season record, or completed bracket flips R1 vs R2+.
    tb_league = {
        "league_id": "LG_OFF",
        "name": "Offers TB League",
        "season": "2026",
        "total_rosters": 4,
        "roster_positions": ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN"],
        "scoring_settings": {"rec": 1.0, "bonus_rec_te": 0.5},
        "settings": {"type": 2, "draft_rounds": 2, "playoff_teams": 2, "start_week": 1, "playoff_week_start": 3},
    }
    tb_users = [
        {"user_id": "u1", "display_name": "alice", "metadata": {"team_name": "Alpha"}},
        {"user_id": "u2", "display_name": "bob", "metadata": {"team_name": "Beta"}},
        {"user_id": "u3", "display_name": "carol", "metadata": {"team_name": "Gamma"}},
        {"user_id": "u4", "display_name": "dave", "metadata": {"team_name": "Delta"}},
    ]
    tb_rosters = [
        {"roster_id": 1, "owner_id": "u1", "players": ["7564"], "starters": ["7564"], "settings": {"wins": 2, "losses": 0, "ties": 0, "fpts": 280}},
        {"roster_id": 2, "owner_id": "u2", "players": ["8138"], "starters": ["8138"], "settings": {"wins": 2, "losses": 0, "ties": 0, "fpts": 260}},
        {"roster_id": 3, "owner_id": "u3", "players": ["9221"], "starters": ["9221"], "settings": {"wins": 0, "losses": 2, "ties": 0, "fpts": 190}},
        {"roster_id": 4, "owner_id": "u4", "players": ["4984"], "starters": ["4984"], "settings": {"wins": 0, "losses": 2, "ties": 0, "fpts": 170}},
    ]
    dp_map = {
        "7564": 9000, "8138": 8900, "9221": 8500, "4984": 7000,
        "2027 1": 5000, "2027 1 early": 5800, "2027 1 mid": 5000, "2027 1 late": 4200,
        "2027 2": 2000, "2027 2 early": 2400, "2027 2 mid": 2000, "2027 2 late": 1600,
    }
    assets = [
        a.model_copy(update={"secondary_value": dp_map.get(a.id)})
        for a in book.assets
    ] + [
        Asset(id="2027 1 early", name="2027 1st (Early)", kind="pick", position="PICK", value=5800, secondary_value=5800),
        Asset(id="2027 1 mid", name="2027 1st (Mid)", kind="pick", position="PICK", value=5000, secondary_value=5000),
        Asset(id="2027 1 late", name="2027 1st (Late)", kind="pick", position="PICK", value=4200, secondary_value=4200),
        Asset(id="2027 2 early", name="2027 2nd (Early)", kind="pick", position="PICK", value=2400, secondary_value=2400),
        Asset(id="2027 2 mid", name="2027 2nd (Mid)", kind="pick", position="PICK", value=2000, secondary_value=2000),
        Asset(id="2027 2 late", name="2027 2nd (Late)", kind="pick", position="PICK", value=1600, secondary_value=1600),
    ]
    dp_book = ValueBook(
        assets,
        fmt=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=4, ppr=1.0, tep=0.5),
        secondary_map=dp_map,
        secondary_source="dp",
        secondary_label="DynastyProcess",
    )
    cfg = Config(
        league_id="LG_OFF",
        season=2026,
        name="Offers TB League",
        format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=4, ppr=1.0, tep=0.5),
        username="alice",
        user_id="u1",
        draft_order=DraftOrderRules(
            round1_mode="toilet_bowl_lottery",
            lottery_weights=[90, 10],
            toilet_bowl_advances="winner",
        ),
    )

    class _StubSleeper:
        def state(self, sport="nfl", *, fresh=False):
            return {"season": "2026", "previous_season": "2025"}

        def league(self, lid, *, fresh=False):
            return tb_league

        def rosters(self, lid, *, fresh=False):
            return tb_rosters

        def league_users(self, lid):
            return tb_users

        def players(self, sport="nfl", *, fresh=False):
            return players_meta

        def trending(self, sport="nfl", kind="add", lookback_hours=24, limit=25):
            return []

        def traded_picks(self, lid):
            return []

        def matchups(self, lid, week, *, ttl=0):
            if week == 1:
                return [
                    {"roster_id": 1, "matchup_id": 1, "points": 140.0},
                    {"roster_id": 3, "matchup_id": 1, "points": 95.0},
                    {"roster_id": 2, "matchup_id": 2, "points": 130.0},
                    {"roster_id": 4, "matchup_id": 2, "points": 85.0},
                ]
            if week == 2:
                return [
                    {"roster_id": 1, "matchup_id": 1, "points": 140.0},
                    {"roster_id": 4, "matchup_id": 1, "points": 85.0},
                    {"roster_id": 2, "matchup_id": 2, "points": 130.0},
                    {"roster_id": 3, "matchup_id": 2, "points": 95.0},
                ]
            return []

        def drafts(self, lid):
            return [{"draft_id": "DR_OFF", "status": "complete", "type": "linear",
                     "season": "2026", "settings": {"teams": 4, "rounds": 2}}]

        def losers_bracket(self, lid):
            # Team 3 (better non-playoff finish, later_slot=2.0) wins toilet bowl -> gets 90% 1.01 odds -> flips R1 vs R2!
            return [{"m": 1, "r": 1, "p": 1, "t1": 3, "t2": 4, "w": 3, "l": 4}]

    class _StubVC:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, fmt, **kwargs):
            return dp_book

    captured = {}
    orig_pick_ledger = find_offers.pick_ledger

    def _spy_pick_ledger(rosters, traded_picks_arg, book_arg, ranks, *, seasons, rounds, round1_ranks=None):
        captured["ranks"] = ranks
        captured["round1_ranks"] = round1_ranks
        res_ledger = orig_pick_ledger(
            rosters, traded_picks_arg, book_arg, ranks,
            seasons=seasons, rounds=rounds, round1_ranks=round1_ranks,
        )
        captured["ledger"] = res_ledger
        return res_ledger

    seen_tiers = []
    orig_roster_assets = find_offers._roster_assets

    def _spy_roster_assets(book_arg, players_arg, picks_arg, tier_of, origin_of, origins, **kwargs):
        for pk in picks_arg:
            seen_tiers.append((pk.original_roster_id, pk.round, tier_of(pk.original_roster_id, pk.round)))
        return orig_roster_assets(book_arg, players_arg, picks_arg, tier_of, origin_of, origins, **kwargs)

    monkeypatch.setattr(find_offers, "load_config", lambda: cfg)
    monkeypatch.setattr(find_offers, "SleeperClient", lambda *a, **k: _StubSleeper())
    monkeypatch.setattr(find_offers, "ValuesClient", _StubVC)
    monkeypatch.setattr(find_offers, "check_calculators", lambda *a, **k: [])
    monkeypatch.setattr(find_offers, "pick_ledger", _spy_pick_ledger)
    monkeypatch.setattr(find_offers, "_roster_assets", _spy_roster_assets)
    monkeypatch.setattr(ff_cli, "console", Console(width=200))

    rc = find_offers.main(["--sell", "Ja'Marr Chase", "--years", "1"])
    assert rc == 0
    assert captured["round1_ranks"] is not None
    assert captured["round1_ranks"] != captured["ranks"]
    assert (3, 1, "early") in seen_tiers
    assert (3, 2, "mid") in seen_tiers
    assert (4, 1, "mid") in seen_tiers
    assert (4, 2, "early") in seen_tiers

