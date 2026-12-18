from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from ff.contracts import FeedStatus, NewsFlag, NewsItem, NewsReview, PlayerNewsBrief
from ff.core.config import atomic_write as _atomic_write


def test_news_item_provider_default_and_from_payload():
    item = NewsItem.from_payload(
        {"source": "RotoWire", "published": 1700000000000, "metadata": {"title": "Healthy"}}
    )
    assert item.provider == "sleeper"
    assert item.title == "Healthy"


def test_news_review_contract_shapes():
    flag = NewsFlag(
        code="INJURY",
        severity="high",
        label="Injury",
        reason="Ruled out",
        headline="Player ruled out for Sunday",
        published_date="2026-11-23",
    )
    feed = FeedStatus(provider="espn", ok=True, item_count=1)
    brief = PlayerNewsBrief(
        player_id="1234",
        player_name="Test Player",
        position="WR",
        team="KC",
        injury_status="Out",
        items=[
            NewsItem(
                provider="espn",
                source="ESPN",
                title="Player ruled out for Sunday",
                published=1700000000000,
            )
        ],
        flags=[flag],
        feeds=[feed],
        warnings=["Test warning"],
    )
    review = NewsReview(
        decision="start",
        as_of=datetime(2026, 11, 24, tzinfo=timezone.utc),
        briefs=[brief],
        degraded_feeds=[],
        warnings=["Test warning"],
    )
    assert review.briefs[0].flags[0].code == "INJURY"


def test_atomic_write_concurrent_threads(tmp_path):
    target = tmp_path / "shared.json"
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_atomic_write, target, f'{{"n": {i}}}') for i in range(40)]
        for fut in futures:
            fut.result()
    assert target.exists()


def test_news_impact_defaults_and_lineup_adjusted_total():
    from ff.contracts import Lineup, LineupSlot, NewsImpact, PlayerNewsBrief, WeeklyPlayer

    impact = NewsImpact()
    assert impact.sentiment == "neutral"
    assert impact.block_weekly is False
    assert impact.multiplier == 1.0
    assert impact.reason == ""
    assert impact.headline == ""
    assert impact.published_date == "-"
    assert impact.source == "none"

    brief = PlayerNewsBrief(player_id="1", player_name="A")
    assert brief.impact == impact
    assert WeeklyPlayer().news_impact is None

    lu = Lineup(
        slots=[
            LineupSlot(slot="RB", player_id="1", points=10.0, adjusted_points=10.8),
            LineupSlot(slot="WR", player_id="2", points=8.0),
        ]
    )
    assert lu.total == 18.0
    assert lu.adjusted_total == 18.8


def test_weekly_models_optional_news_fields_and_zero_adjusted_points():
    from ff.contracts import (
        ComparisonOption,
        Lineup,
        LineupSlot,
        NewsImpact,
        WeeklyPlayer,
        WeeklyWaiverTarget,
    )

    impact = NewsImpact(
        sentiment="negative",
        block_weekly=True,
        multiplier=0.0,
        reason="Ruled out",
        headline="Player ruled out for Sunday",
        published_date="2026-11-29",
        source="rules",
    )
    wp = WeeklyPlayer(news_impact=impact)
    assert wp.news_impact is not None
    assert wp.news_impact.block_weekly is True

    slot = LineupSlot(
        slot="WR",
        player_id="1",
        points=12.3,
        adjusted_points=0.0,
        news_sentiment="negative",
        news_note="Ruled out",
    )
    assert slot.points == 12.3
    assert slot.adjusted_points == 0.0
    assert slot.news_sentiment == "negative"
    assert slot.news_note == "Ruled out"

    lu = Lineup(
        slots=[
            slot,
            LineupSlot(slot="RB", player_id="2", points=9.125, adjusted_points=9.126),
        ]
    )
    assert lu.total == 21.43
    assert lu.adjusted_total == 9.13

    target = WeeklyWaiverTarget(
        player_id="3",
        name="Waiver RB",
        position="RB",
        projected_points=11.0,
        lineup_gain=3.5,
        availability="healthy",
        adjusted_points=12.1,
        news_sentiment="positive",
        news_note="Lead role",
    )
    assert target.projected_points == 11.0
    assert target.adjusted_points == 12.1
    assert target.news_sentiment == "positive"
    assert target.news_note == "Lead role"

    default_target = WeeklyWaiverTarget(
        player_id="4",
        name="Default RB",
        position="RB",
        projected_points=7.5,
        lineup_gain=0.0,
        availability="healthy",
    )
    assert default_target.adjusted_points is None
    assert default_target.news_sentiment is None
    assert default_target.news_note is None

    option = ComparisonOption(
        player_id="5",
        name="Compare WR",
        projected_points=14.0,
        availability="healthy",
        adjusted_points=11.9,
        news_sentiment="negative",
        news_note="Limited practice",
    )
    assert option.projected_points == 14.0
    assert option.adjusted_points == 11.9
    assert option.news_sentiment == "negative"
    assert option.news_note == "Limited practice"

    default_option = ComparisonOption(
        player_id="6",
        name="Default WR",
        projected_points=10.0,
        availability="healthy",
    )
    assert default_option.adjusted_points is None
    assert default_option.news_sentiment is None
    assert default_option.news_note is None
