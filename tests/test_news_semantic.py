import json
from datetime import datetime, timedelta, timezone
from rich.console import Console
from typer.testing import CliRunner
import responses

from ff.analysis.news import build_news_review, build_player_brief, derive_news_impact, extract_flags
from ff.cli import app, render_news_review
from ff.contracts import FeedStatus, NewsItem, SemanticNewsVerdict
from ff.core.config import Config, load_config, save_config
from ff.news import NewsClient, review_players
from ff.news.client import ESPN_NFL_NEWS_URL, ESPN_PLAYER_NEWS_URL, RSS_FEEDS, SLEEPER_PLAYER_NEWS_URL
from ff.qa.validators import validate_news_review
from ff.services.decisions import DECISIONS_URL


def _ts(as_of: datetime, hours_ago: float) -> int:
    return int((as_of - timedelta(hours=hours_ago)).timestamp() * 1000)


def _verdict(**overrides) -> SemanticNewsVerdict:
    base = dict(
        relevant_prob=0.95,
        relevant_confidence=0.95,
        primary_event="routine",
        event_confidence=0.92,
        availability_risk=0.2,
        availability_confidence=0.90,
        dynasty_impact=2.0,
        dynasty_confidence=0.88,
        primary_item_index=0,
    )
    base.update(overrides)
    return SemanticNewsVerdict(**base)


def test_semantic_injury_cleared_suppresses_negation_false_positives():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(
            provider="espn",
            source="ESPN",
            title="Cleared from concussion protocol, avoids knee surgery",
            published=_ts(as_of, 4),
        )
    ]
    # Regex baseline would raise INJURY
    assert any(f.code == "INJURY" for f in extract_flags(items, as_of))

    # Semantic verdict knows this is recovery/cleared
    flags = extract_flags(items, as_of, verdict=_verdict(primary_event="injury_cleared"))
    assert [f.code for f in flags] == ["BREAKING"]

    brief = build_player_brief(
        "p1",
        {"full_name": "Healthy Star", "position": "WR", "team": "CIN"},
        items,
        [FeedStatus(provider="espn", ok=True, item_count=1)],
        as_of,
        verdict=_verdict(primary_event="injury_cleared"),
    )
    review = build_news_review("trade", [brief], as_of, semantic_status="ok")
    assert all("INJURY" not in w for w in review.warnings)
    assert all(c.passed for c in validate_news_review(review))


def test_semantic_roundup_noise_suppresses_all_flags_and_keeps_items():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(
            provider="espn",
            source="ESPN",
            title="Week 12 injury roundup: Other RB suffers torn ACL",
            published=_ts(as_of, 2),
        )
    ]
    verdict = _verdict(relevant_prob=0.08, relevant_confidence=0.92, primary_event="injury_concern", availability_risk=3.8)
    brief = build_player_brief(
        "p1",
        {"full_name": "Bystander WR", "position": "WR", "team": "MIN"},
        items,
        [FeedStatus(provider="espn", ok=True, item_count=1)],
        as_of,
        verdict=verdict,
    )
    assert len(brief.items) == 1
    assert brief.flags == []
    review = build_news_review("start", [brief], as_of, semantic_status="ok")
    assert review.warnings == []


def test_semantic_vet_rest_vs_high_injury_risk():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [NewsItem(provider="sleeper", source="RotoWire", title="Did not practice Wednesday (rest)", published=_ts(as_of, 30))]

    rest_flags = extract_flags(
        items,
        as_of,
        verdict=_verdict(primary_event="injury_concern", availability_risk=1.0),
    )
    assert [f.code for f in rest_flags] == ["RECENT"]

    risk_flags = extract_flags(
        items,
        as_of,
        verdict=_verdict(primary_event="injury_concern", availability_risk=3.4),
    )
    inj = next(f for f in risk_flags if f.code == "INJURY")
    assert inj.severity == "high"
    assert inj.source == "decisions"
    assert inj.confidence == 0.92


def test_semantic_directional_role_and_transaction_warnings():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(provider="espn", source="ESPN", title="Team shifts backfield snap distribution", published=_ts(as_of, 30)),
        NewsItem(provider="rss", source="PFT", title="Coach comments on rotation", published=_ts(as_of, 40)),
    ]
    role_up = build_player_brief(
        "p1",
        {"full_name": "Rising RB", "position": "RB", "team": "PHI"},
        items,
        [FeedStatus(provider="espn", ok=True, item_count=1)],
        as_of,
        verdict=_verdict(primary_event="role_up", dynasty_impact=3.5, primary_item_index=99),
    )
    # Out-of-range primary_item_index clamps cleanly to valid brief item (index 1)
    role_flag = next(f for f in role_up.flags if f.code == "ROLE_CHANGE")
    assert role_flag.headline == items[1].title

    # Start check ignores positive role_up when not BREAKING, Drop check warns, Waiver marks opportunity
    assert build_news_review("start", [role_up], as_of).warnings == []
    assert any(w.startswith("Drop check") for w in build_news_review("drop", [role_up], as_of).warnings)
    assert any(w.startswith("Waiver opportunity") for w in build_news_review("waiver", [role_up], as_of).warnings)

    role_down = build_player_brief(
        "p2",
        {"full_name": "Fading RB", "position": "RB", "team": "PHI"},
        items,
        [FeedStatus(provider="espn", ok=True, item_count=1)],
        as_of,
        verdict=_verdict(primary_event="role_down", dynasty_impact=0.8),
    )
    assert any(w.startswith("Start check") for w in build_news_review("start", [role_down], as_of).warnings)
    assert build_news_review("drop", [role_down], as_of).warnings == []
    assert any(w.startswith("Waiver caution") for w in build_news_review("waiver", [role_down], as_of).warnings)
    assert all(c.passed for c in validate_news_review(build_news_review("start", [role_down], as_of)))


def test_semantic_low_confidence_falls_back_to_rules():
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [NewsItem(provider="espn", source="ESPN", title="Ruled out with hamstring", published=_ts(as_of, 4))]
    flags = extract_flags(
        items,
        as_of,
        verdict=_verdict(primary_event="routine", event_confidence=0.55),
    )
    inj = next(f for f in flags if f.code == "INJURY")
    assert inj.source == "rules"
    assert "ruled out" in inj.keywords


def _register_player_feeds(as_of: datetime, title: str, pid: str = "p1"):
    responses.add(
        responses.GET,
        SLEEPER_PLAYER_NEWS_URL.format(pid=pid),
        json=[
            {
                "published": _ts(as_of, 3),
                "source": "RotoWire",
                "metadata": {"title": title, "description": "", "url": "https://example.com/1"},
            }
        ],
        status=200,
    )
    responses.add(responses.GET, ESPN_PLAYER_NEWS_URL, json={"feed": []}, status=200)
    responses.add(responses.GET, ESPN_NFL_NEWS_URL, json={"articles": []}, status=200)
    for _, rss_url in RSS_FEEDS:
        responses.add(responses.GET, rss_url, body="<rss><channel></channel></rss>", status=200)


@responses.activate
def test_review_players_auto_enables_and_falls_back_cleanly(monkeypatch):
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    meta = {"p1": {"full_name": "Justin Jefferson", "position": "WR", "team": "MIN", "espn_id": "4262921"}}

    # 1. No API key -> disabled, zero Decisions HTTP calls
    _register_player_feeds(as_of, "Cleared from concussion protocol")
    rev_off = review_players(["p1"], meta, "trade", as_of=as_of)
    assert rev_off.semantic_status == "disabled"
    assert any(f.code == "INJURY" and f.source == "rules" for f in rev_off.briefs[0].flags)

    # 2. Key set -> auto-enabled, clears false-positive injury flag
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    responses.add(
        responses.POST,
        DECISIONS_URL,
        json={
            "answers": {
                "p0_relevant": {"type": "noul", "noul": 0.96, "confidence": 0.95},
                "p0_event": {"type": "choice", "choice": "injury_cleared", "confidence": 0.93},
                "p0_risk": {"type": "score", "score": 0.1, "confidence": 0.92},
                "p0_dynasty": {"type": "score", "score": 2.3, "confidence": 0.88},
            }
        },
        status=200,
    )
    rev_on = review_players(["p1"], meta, "trade", as_of=as_of)
    assert rev_on.semantic_status == "ok"
    assert [f.code for f in rev_on.briefs[0].flags] == ["BREAKING"]
    assert all(c.passed for c in validate_news_review(rev_on))

    # 3. Upstream 500 on Decisions API -> graceful fallback without polluting degraded_feeds
    responses.reset()
    meta_p2 = {"p2": {"full_name": "Justin Jefferson", "position": "WR", "team": "MIN", "espn_id": "4262921"}}
    _register_player_feeds(as_of, "Suffers torn hamstring in practice", pid="p2")
    responses.add(responses.POST, DECISIONS_URL, status=500, json={"error": "unavailable"})
    rev_fb = review_players(["p2"], meta_p2, "trade", as_of=as_of, use_decisions=True)
    assert rev_fb.semantic_status == "fallback"
    assert rev_fb.semantic_error is not None
    assert rev_fb.degraded_feeds == []
    assert any(f.code == "INJURY" and f.source == "rules" for f in rev_fb.briefs[0].flags)
    assert all(c.passed for c in validate_news_review(rev_fb))


@responses.activate
def test_cli_set_decisions_and_news_semantic_flags(monkeypatch, players_meta):
    save_config(Config(league_id="L1", season=2026))
    monkeypatch.setattr("ff.cli.console", Console(width=200))

    runner = CliRunner()
    res_off = runner.invoke(app, ["config", "set-decisions", "off"])
    assert res_off.exit_code == 0
    assert load_config().decisions_mode == "off"

    res_auto = runner.invoke(app, ["config", "set-decisions", "auto"])
    assert res_auto.exit_code == 0
    assert load_config().decisions_mode == "auto"

    # Exercise ff news -p with --no-semantic and --semantic using mocked feeds + Decisions API
    as_of = datetime.now(timezone.utc)
    pid = next(iter(players_meta))
    pname = players_meta[pid]["full_name"]

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("ff.cli.SleeperClient.players", lambda self, *a, **k: players_meta)

    responses.add(
        responses.GET,
        SLEEPER_PLAYER_NEWS_URL.format(pid=pid),
        json=[
            {
                "published": _ts(as_of, 2),
                "source": "RotoWire",
                "metadata": {"title": f"{pname} cleared from concussion protocol", "description": ""},
            }
        ],
        status=200,
    )
    responses.add(responses.GET, ESPN_PLAYER_NEWS_URL, json={"feed": []}, status=200)
    responses.add(responses.GET, ESPN_NFL_NEWS_URL, json={"articles": []}, status=200)
    for _, rss_url in RSS_FEEDS:
        responses.add(responses.GET, rss_url, body="<rss><channel></channel></rss>", status=200)
    responses.add(
        responses.POST,
        DECISIONS_URL,
        json={
            "answers": {
                "p0_relevant": {"type": "noul", "noul": 0.95, "confidence": 0.94},
                "p0_event": {"type": "choice", "choice": "injury_cleared", "confidence": 0.92},
                "p0_risk": {"type": "score", "score": 0.2, "confidence": 0.91},
                "p0_dynasty": {"type": "score", "score": 2.1, "confidence": 0.85},
            }
        },
        status=200,
    )

    # Restore real review_players for this integration test (conftest stubs ff.cli.review_players)
    monkeypatch.setattr("ff.cli.review_players", review_players)

    res_no_sem = runner.invoke(app, ["news", "-p", pname, "--no-semantic"])
    assert res_no_sem.exit_code == 0
    assert "Latest News Review (semantic)" not in res_no_sem.output
    assert not any(c.request.url == DECISIONS_URL for c in responses.calls)

    res_sem = runner.invoke(app, ["news", "-p", pname, "--semantic"])
    assert res_sem.exit_code == 0
    assert "Latest News Review (semantic)" in res_sem.output
    assert any(c.request.url == DECISIONS_URL for c in responses.calls)


def test_relevance_rejected_semantic_verdict_returns_neutral_no_fallthrough():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    items = [
        NewsItem(
            provider="espn",
            source="ESPN",
            title="Other player ruled out for season",
            published=int(now.timestamp() * 1000),
        )
    ]
    verdict = SemanticNewsVerdict(
        relevant_prob=0.1,
        relevant_confidence=0.95,
        primary_event="injury_concern",
        event_confidence=0.9,
        availability_risk=4.0,
        availability_confidence=0.9,
        dynasty_impact=0.0,
        dynasty_confidence=0.9,
    )
    impact = derive_news_impact(items, now, verdict=verdict)
    assert impact.block_weekly is False
    assert impact.multiplier == 1.0
    assert impact.sentiment == "neutral"
    assert impact.source == "decisions"


import pytest

@pytest.mark.parametrize(
    "event,expected_mult,expected_sentiment",
    [
        ("injury_cleared", 1.05, "positive"),
        ("role_up", 1.08, "positive"),
        ("tx_positive", 1.08, "positive"),
        ("routine", 1.0, "neutral"),
    ],
)
def test_semantic_risk_15_does_not_downgrade_non_concern_events(event, expected_mult, expected_sentiment):
    as_of = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    items = [NewsItem(provider="espn", source="ESPN", title="Player update", published=_ts(as_of, 2))]
    impact = derive_news_impact(
        items,
        as_of,
        verdict=_verdict(primary_event=event, event_confidence=0.92, availability_risk=2.0),
    )
    assert impact.block_weekly is False
    assert impact.multiplier == expected_mult
    assert impact.sentiment == expected_sentiment
