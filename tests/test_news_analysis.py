from datetime import datetime, timedelta, timezone

from ff.analysis.news import (
    attach_news_impacts,
    build_news_review,
    build_player_brief,
    canonical_url,
    dedupe_news,
    derive_news_impact,
    extract_flags,
)
from ff.contracts import FeedStatus, NewsItem, WeeklyContext, WeeklyPlayer


def _item(title: str, date_str: str, description: str = "") -> NewsItem:
    dt = datetime.fromisoformat(f"{date_str}T12:00:00+00:00")
    return NewsItem(
        provider="sleeper",
        source="RotoWire",
        title=title,
        description=description,
        published=int(dt.timestamp() * 1000),
    )


def _ts(as_of: datetime, hours_ago: float) -> int:
    return int((as_of - timedelta(hours=hours_ago)).timestamp() * 1000)


def test_canonical_url_strips_scheme_www_query_and_slash():
    assert canonical_url("https://www.espn.com/nfl/story?id=123/") == "espn.com/nfl/story"


def test_dedupe_news_collapses_url_and_title_similarity_keeps_richer_and_sorts():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(
            provider="rss",
            source="PFT",
            title="Justin Jefferson returns to practice Thursday",
            published=_ts(as_of, 6),
            url="https://www.nbcsports.com/story?utm=1",
        ),
        NewsItem(
            provider="sleeper",
            source="RotoWire",
            title="Justin Jefferson returns to practice Thursday",
            description="Full participant.",
            analysis="Start him.",
            published=_ts(as_of, 5),
            url="http://nbcsports.com/story/",
        ),
        NewsItem(
            provider="espn",
            source="ESPN",
            title="Justin Jefferson returns to practice",
            published=_ts(as_of, 8),
        ),
        NewsItem(provider="rss", source="PFT", title="Undated older note", published=None),
    ]
    deduped = dedupe_news(items)
    assert len(deduped) == 2
    assert deduped[0].provider == "sleeper"
    assert deduped[1].title == "Undated older note"


def test_extract_flags_window_recency_categories_and_word_boundaries():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(provider="espn", source="ESPN", title="Player ruled out with concussion", published=_ts(as_of, 4)),
        NewsItem(provider="sleeper", source="RotoWire", title="Suspended two games by NFL", published=_ts(as_of, 30)),
        NewsItem(provider="rss", source="PFT", title="Traded to Buffalo and named starter", published=_ts(as_of, 40)),
        NewsItem(provider="rss", source="PFT", title="Great cutback ability in any circumstance", published=_ts(as_of, 50)),
        NewsItem(provider="sleeper", source="RotoWire", title="Ruled out last month", published=_ts(as_of, 24 * 15)),
    ]
    flags = extract_flags(items, as_of)
    codes = {f.code for f in flags}
    assert {"BREAKING", "INJURY", "DISCIPLINE", "TRANSACTION", "ROLE_CHANGE"} == codes
    assert "RECENT" not in codes  # omitted when BREAKING is present

    # Word-boundary guard: "cutback" and "circumstance" must not trigger TRANSACTION or INJURY
    boundary_only = [
        NewsItem(
            provider="rss",
            source="PFT",
            title="Great cutback vision in any circumstance",
            published=_ts(as_of, 36),
        )
    ]
    b_flags = extract_flags(boundary_only, as_of)
    assert [f.code for f in b_flags] == ["RECENT"]


def test_build_news_review_contextual_warnings_and_loud_degradation():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    brief_drop = build_player_brief(
        "p1",
        {"full_name": "Backup RB", "position": "RB", "team": "KC"},
        [NewsItem(provider="espn", source="ESPN", title="Named starter after injury", published=_ts(as_of, 3))],
        [
            FeedStatus(provider="sleeper", ok=True, item_count=0),
            FeedStatus(provider="espn", ok=True, item_count=1),
            FeedStatus(provider="rss", ok=False, error="timeout"),
        ],
        as_of,
    )
    brief_all_fail = build_player_brief(
        "p2",
        {"full_name": "Mystery WR", "position": "WR", "team": "NYJ"},
        [],
        [
            FeedStatus(provider="sleeper", ok=False, error="500"),
            FeedStatus(provider="espn", ok=False, error="500"),
            FeedStatus(provider="rss", ok=False, error="timeout"),
        ],
        as_of,
    )
    review = build_news_review("drop", [brief_drop, brief_all_fail], as_of)
    assert set(review.degraded_feeds) == {"sleeper", "espn", "rss"}
    assert any("review before dropping" in w.lower() for w in review.warnings)
    assert any("could not be verified" in w.lower() for w in review.warnings)


def test_start_and_drop_warnings_cite_triggering_headline_not_recent():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(provider="espn", source="ESPN", title="Benign media availability quote", published=_ts(as_of, 30)),
        NewsItem(provider="sleeper", source="RotoWire", title="Player ruled out with ankle injury", published=_ts(as_of, 48)),
    ]
    feeds = [FeedStatus(provider="espn", ok=True, item_count=2)]
    brief = build_player_brief("p1", {"full_name": "Star WR"}, items, feeds, as_of)
    assert brief.flags[0].code == "RECENT"
    assert brief.flags[1].code == "INJURY"

    start_rev = build_news_review("start", [brief], as_of)
    assert any("Player ruled out with ankle injury" in w for w in start_rev.warnings)
    assert not any("Benign media availability quote" in w for w in start_rev.warnings)

    drop_items = [
        NewsItem(provider="espn", source="ESPN", title="Benign media availability quote", published=_ts(as_of, 30)),
        NewsItem(provider="sleeper", source="RotoWire", title="Backup named starter for Week 12", published=_ts(as_of, 48)),
    ]
    drop_brief = build_player_brief("p2", {"full_name": "Backup RB"}, drop_items, feeds, as_of)
    drop_rev = build_news_review("drop", [drop_brief], as_of)
    assert any("Backup named starter for Week 12" in w for w in drop_rev.warnings)
    assert not any("Benign media availability quote" in w for w in drop_rev.warnings)


def test_dedupe_news_does_not_merge_prefix_substring_words():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(provider="espn", source="ESPN", title="Jefferson out", published=_ts(as_of, 4)),
        NewsItem(provider="rss", source="PFT", title="Jefferson outlook improves after bye", published=_ts(as_of, 6)),
    ]
    deduped = dedupe_news(items)
    assert len(deduped) == 2


def test_multi_keyword_flags_across_items_and_tiers_follow_chronological_polarity():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    feeds = [FeedStatus(provider="sleeper", ok=True, item_count=2)]

    # Newer "named starter" supersedes older "benched" for start/drop decisions
    start_items = [
        NewsItem(provider="sleeper", source="RotoWire", title="Player named starter for Week 12", published=_ts(as_of, 30)),
        NewsItem(provider="sleeper", source="RotoWire", title="Player benched for disciplinary reasons", published=_ts(as_of, 50)),
    ]
    start_brief = build_player_brief("p1", {"full_name": "Split QB"}, start_items, feeds, as_of)
    assert start_brief.impact.sentiment == "positive"
    assert start_brief.impact.block_weekly is False
    start_rev = build_news_review("start", [start_brief], as_of)
    assert not any("benched" in w.lower() for w in start_rev.warnings)
    drop_rev_pos = build_news_review("drop", [start_brief], as_of)
    assert any("named starter" in w.lower() for w in drop_rev_pos.warnings)

    # Newer "benched" supersedes older "elevated" for start/drop decisions
    drop_items = [
        NewsItem(provider="sleeper", source="RotoWire", title="Player benched in Week 11", published=_ts(as_of, 30)),
        NewsItem(provider="sleeper", source="RotoWire", title="Player elevated to active roster", published=_ts(as_of, 50)),
    ]
    drop_brief = build_player_brief("p2", {"full_name": "Stash WR"}, drop_items, feeds, as_of)
    assert drop_brief.impact.block_weekly is True
    assert drop_brief.impact.sentiment == "negative"
    drop_rev = build_news_review("drop", [drop_brief], as_of)
    assert not any("elevated" in w.lower() for w in drop_rev.warnings)
    start_rev_neg = build_news_review("start", [drop_brief], as_of)
    assert any("benched" in w.lower() for w in start_rev_neg.warnings)


def test_decision_warnings_surface_matched_keywords():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    feeds = [FeedStatus(provider="sleeper", ok=True, item_count=1)]

    # Teammate-mention case: Bijan Robinson flagged because description mentions Brian Robinson's injury
    bijan_items = [
        NewsItem(
            provider="espn",
            source="ESPN",
            title="Bijan Robinson poised for heavy workload",
            description="Teammate Brian Robinson missed practice with a knee injury.",
            published=_ts(as_of, 40),
        )
    ]
    bijan_brief = build_player_brief("p1", {"full_name": "Bijan Robinson"}, bijan_items, feeds, as_of)
    for decision in ("trade", "start", "waiver"):
        rev = build_news_review(decision, [bijan_brief], as_of)
        assert any("(INJURY: missed practice/injury)" in w for w in rev.warnings), f"{decision}: {rev.warnings}"

    # Multi-keyword flag
    multi_items = [
        NewsItem(
            provider="sleeper",
            source="RotoWire",
            title="Player ruled out with concussion",
            published=_ts(as_of, 4),
        )
    ]
    multi_brief = build_player_brief("p2", {"full_name": "Star WR"}, multi_items, feeds, as_of)
    multi_trade = build_news_review("trade", [multi_brief], as_of)
    assert any("(BREAKING, INJURY: ruled out/concussion)" in w for w in multi_trade.warnings)

    # Chronological role direction: newer "benched" supersedes older "named starter"
    split_items = [
        NewsItem(provider="sleeper", source="RotoWire", title="Player benched for disciplinary reasons", published=_ts(as_of, 30)),
        NewsItem(provider="sleeper", source="RotoWire", title="Player named starter earlier", published=_ts(as_of, 50)),
    ]
    split_brief = build_player_brief("p3", {"full_name": "Split QB"}, split_items, feeds, as_of)
    start_rev = build_news_review("start", [split_brief], as_of)
    assert any("(ROLE_CHANGE: benched)" in w for w in start_rev.warnings)
    assert not any("named starter" in w for w in start_rev.warnings)
    drop_rev = build_news_review("drop", [split_brief], as_of)
    assert not any("benched" in w for w in drop_rev.warnings)
    assert not any("named starter" in w for w in drop_rev.warnings)

    # Waiver opportunity keywords
    waiver_items = [
        NewsItem(
            provider="rss",
            source="PFT",
            title="Player signed and named starter",
            published=_ts(as_of, 40),
        )
    ]
    waiver_brief = build_player_brief("p4", {"full_name": "Waiver RB"}, waiver_items, feeds, as_of)
    waiver_rev = build_news_review("waiver", [waiver_brief], as_of)
    assert any("TRANSACTION: signed" in w and "ROLE_CHANGE: named starter" in w for w in waiver_rev.warnings)


def test_practice_squad_reversion_supersedes_earlier_elevation():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    items = [
        _item("Jawhar Jordan - Reverts to practice squad", "2026-12-14"),
        _item("Jawhar Jordan elevated by Texans", "2026-12-12"),
    ]
    impact = derive_news_impact(items, now)
    assert impact.block_weekly is True
    assert impact.sentiment == "negative"
    assert impact.multiplier == 0.0
    assert impact.source == "rules"
    brief = build_player_brief("11588", {"full_name": "Jawhar Jordan"}, items, [], now)
    assert brief.impact.block_weekly is True
    review = build_news_review("waiver", [brief], now)
    assert not any(w.startswith("Waiver opportunity") for w in review.warnings)
    assert any(w.startswith("Waiver caution") for w in review.warnings)


def test_same_headline_elevated_from_practice_squad_is_positive():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    items = [_item("Texans elevated Jawhar Jordan from practice squad for Week 15", "2026-12-18")]
    impact = derive_news_impact(items, now)
    assert impact.block_weekly is False
    assert impact.sentiment == "positive"
    assert impact.multiplier == 1.08


def test_full_practice_supersedes_limited_practice():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    items = [
        _item("Player logged a full practice Thursday", "2026-12-17"),
        _item("Player was limited with a quad injury Wednesday", "2026-12-16"),
    ]
    impact = derive_news_impact(items, now)
    assert impact.block_weekly is False
    assert impact.sentiment == "positive"
    assert impact.multiplier == 1.05


def test_word_boundaries_and_neutral_keywords_do_not_supersede():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    assert derive_news_impact([_item("Nice cutback run; outplayed defenders", "2026-12-17")], now).multiplier == 1.0
    items = [
        _item("Player discussed in trade rumors and injury note", "2026-12-17"),
        _item("Player ruled out for Week 15", "2026-12-15"),
    ]
    assert derive_news_impact(items, now).block_weekly is True


def test_arrested_blocks_and_all_feeds_failed_fails_open():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    assert derive_news_impact([_item("Player arrested overnight", "2026-12-18")], now).block_weekly is True
    feeds = [FeedStatus(provider="sleeper", ok=False, error="timeout")]
    assert derive_news_impact([], now, feeds=feeds).multiplier == 1.0
    assert derive_news_impact([], now, feeds=feeds).block_weekly is False


def test_attach_news_impacts_returns_copy_without_mutating_caller():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    weekly = WeeklyContext(
        as_of=now,
        players={
            "p1": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(days=2)),
            "p2": WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(days=2)),
        },
    )
    brief = build_player_brief(
        "p1",
        {"full_name": "Star RB"},
        [_item("Star RB reverts to practice squad", "2026-12-18")],
        [FeedStatus(provider="sleeper", ok=True, item_count=1)],
        now,
    )
    review = build_news_review("start", [brief], now)
    attached = attach_news_impacts(weekly, review)
    assert weekly.players["p1"].news_impact is None
    assert attached is not weekly
    assert attached.players["p1"].news_impact is not None
    assert attached.players["p1"].news_impact.block_weekly is True
    assert attached.players["p2"].news_impact is None


def test_newer_named_starter_headline_not_leaked_from_superseded_benched():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    items = [
        _item("Player named starter for Week 15", "2026-12-17"),
        _item("Player benched in Week 14", "2026-12-12"),
    ]
    brief = build_player_brief(
        "p1",
        {"full_name": "Comeback QB"},
        items,
        [FeedStatus(provider="sleeper", ok=True, item_count=2)],
        now,
    )
    role_flag = next(f for f in brief.flags if f.code == "ROLE_CHANGE")
    assert role_flag.headline == "Player named starter for Week 15"
    assert role_flag.published_date == "2026-12-17"
    assert role_flag.direction == "positive"

    waiver_rev = build_news_review("waiver", [brief], now)
    opp_warnings = [w for w in waiver_rev.warnings if w.startswith("Waiver opportunity")]
    assert opp_warnings
    assert "Player named starter for Week 15" in opp_warnings[0]
    assert "benched" not in opp_warnings[0].lower()


def test_extract_flags_no_cross_code_contamination_or_superseded_keywords():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    def ms(days: int) -> int:
        return int((as_of - timedelta(days=days)).timestamp() * 1000)

    # 1. Newer "reverts to practice squad" + older "elevated"
    items_ps = [
        NewsItem(provider="espn", source="ESPN", title="Player reverts to practice squad", published=ms(1)),
        NewsItem(provider="espn", source="ESPN", title="Player elevated for Sunday", published=ms(3)),
    ]
    flags_ps = {f.code: f for f in extract_flags(items_ps, as_of)}
    assert flags_ps["TRANSACTION"].direction == "negative"
    assert flags_ps["TRANSACTION"].headline == "Player reverts to practice squad"
    assert flags_ps["ROLE_CHANGE"].direction == "positive"
    assert flags_ps["ROLE_CHANGE"].headline == "Player elevated for Sunday"
    brief_ps = build_player_brief("p1", {"full_name": "Test Player"}, items_ps, [], as_of)
    rev_ps = build_news_review("start", [brief_ps], as_of)
    assert not any("ROLE_CHANGE" in w for w in rev_ps.warnings)

    # 2. Newer "named starter" + older "suspended"
    items_disc = [
        NewsItem(provider="espn", source="ESPN", title="Player named starter for Week 12", published=ms(1)),
        NewsItem(provider="espn", source="ESPN", title="Player suspended two games", published=ms(4)),
    ]
    flags_disc = {f.code: f for f in extract_flags(items_disc, as_of)}
    assert flags_disc["ROLE_CHANGE"].direction == "positive"
    assert flags_disc["ROLE_CHANGE"].headline == "Player named starter for Week 12"
    assert flags_disc["DISCIPLINE"].direction == "negative"
    assert flags_disc["DISCIPLINE"].headline == "Player suspended two games"

    # 3. Newer "suspended" + older "signed to active roster"
    items_tx = [
        NewsItem(provider="espn", source="ESPN", title="Player suspended indefinitely", published=ms(1)),
        NewsItem(provider="espn", source="ESPN", title="Player signed to active roster", published=ms(4)),
    ]
    flags_tx = {f.code: f for f in extract_flags(items_tx, as_of)}
    assert flags_tx["DISCIPLINE"].direction == "negative"
    assert flags_tx["DISCIPLINE"].headline == "Player suspended indefinitely"
    assert flags_tx["TRANSACTION"].direction == "positive"
    assert flags_tx["TRANSACTION"].headline == "Player signed to active roster"

    # 4. Thursday "full practice" + Wednesday "limited with a quad injury"
    items_inj = [
        NewsItem(provider="espn", source="ESPN", title="Thursday: full practice", published=ms(1)),
        NewsItem(provider="espn", source="ESPN", title="Wednesday: limited with a quad injury", published=ms(2)),
    ]
    flags_inj = {f.code: f for f in extract_flags(items_inj, as_of)}
    assert flags_inj["INJURY"].direction == "positive"
    assert "full practice" in flags_inj["INJURY"].keywords
    assert "limited" not in flags_inj["INJURY"].keywords


def test_signed_from_practice_squad_is_positive_transaction():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(
            provider="espn",
            source="ESPN",
            title="Texans signed Player from practice squad",
            published=int((as_of - timedelta(hours=6)).timestamp() * 1000),
        )
    ]
    impact = derive_news_impact(items, as_of)
    assert impact.block_weekly is False
    assert impact.multiplier == 1.08
    assert impact.sentiment == "positive"
    assert impact.source == "rules"
    flags = {f.code: f for f in extract_flags(items, as_of)}
    assert flags["TRANSACTION"].direction == "positive"


def test_derive_news_impact_picks_primary_headline_by_highest_delta_then_recency():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    def ms(hours: int) -> int:
        return int((as_of - timedelta(hours=hours)).timestamp() * 1000)

    # Older injury (-0.15) outweighs newer full practice (+0.05) -> older higher-delta headline wins
    items = [
        NewsItem(provider="espn", source="ESPN", title="Named starter for Week 12", published=ms(24)),
        NewsItem(provider="espn", source="ESPN", title="Full practice Thursday", published=ms(2)),
    ]
    impact = derive_news_impact(items, as_of)
    assert impact.block_weekly is False
    assert impact.headline == "Named starter for Week 12"

    # Equal delta (|0.92 - 1.0| == |1.08 - 1.0| == 0.08) -> newest headline wins
    tie_items = [
        NewsItem(provider="espn", source="ESPN", title="Named starter", published=ms(24)),
        NewsItem(provider="espn", source="ESPN", title="Limited in practice", published=ms(2)),
    ]
    tie_impact = derive_news_impact(tie_items, as_of)
    assert tie_impact.headline == "Limited in practice"
