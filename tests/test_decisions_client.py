import json
from datetime import datetime, timezone

import pytest
import requests
import responses

from ff.contracts import NewsItem
from ff.core.config import Config, save_config
from ff.services.decisions import (
    DECISIONS_URL,
    MAX_QUESTIONS_PER_BATCH,
    DecisionsClient,
    decisions_enabled,
)


def _ts(hour: int = 10) -> int:
    return int(datetime(2026, 11, 24, hour, 0, tzinfo=timezone.utc).timestamp() * 1000)


def _mock_answers_for(questions: dict) -> dict:
    answers = {}
    tags = sorted({k.split("_", 1)[0] for k in questions})
    for tag in tags:
        answers[f"{tag}_relevant"] = {"type": "noul", "noul": 0.94, "confidence": 0.95}
        answers[f"{tag}_event"] = {"type": "choice", "choice": "injury_cleared", "confidence": 0.91}
        answers[f"{tag}_risk"] = {"type": "score", "score": 0.2, "confidence": 0.90}
        answers[f"{tag}_dynasty"] = {"type": "score", "score": 2.4, "confidence": 0.85}
        if f"{tag}_item" in questions:
            answers[f"{tag}_item"] = {"type": "choice", "choice": "item_1", "confidence": 0.88}
    return {"answers": answers}


def test_decisions_enabled_precedence(monkeypatch):
    assert decisions_enabled() is False

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert decisions_enabled() is True

    save_config(Config(league_id="L1", season=2026, decisions_mode="off"))
    assert decisions_enabled() is False

    # FF_DECISIONS env overrides saved config
    monkeypatch.setenv("FF_DECISIONS", "1")
    assert decisions_enabled() is True

    monkeypatch.setenv("FF_DECISIONS", "0")
    assert decisions_enabled() is False

    # Explicit override beats FF_DECISIONS
    assert decisions_enabled(override=True) is True
    assert decisions_enabled(override=False) is False

    # Missing key disables even if override=True
    monkeypatch.delenv("GEMINI_API_KEY")
    assert decisions_enabled(override=True) is False


@responses.activate
def test_decisions_client_batches_payload_and_caches(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    seen_payloads = []

    def _callback(request):
        assert request.headers["x-goog-api-key"] == "test-key"
        body = json.loads(request.body)
        seen_payloads.append(body)
        return (200, {}, json.dumps(_mock_answers_for(body["questions"])))

    responses.add_callback(
        responses.POST,
        DECISIONS_URL,
        callback=_callback,
        content_type="application/json",
    )

    items_p1 = [
        NewsItem(provider="espn", source="ESPN", title="Cleared from concussion protocol", published=_ts(12)),
        NewsItem(provider="sleeper", source="RotoWire", title="Full participant Friday", published=_ts(9)),
    ]
    items_p2 = [
        NewsItem(provider="rss", source="PFT", title="Routine film recap", published=_ts(8)),
    ]
    players = {
        "p1": ({"full_name": "Player One", "position": "WR", "team": "MIN"}, items_p1),
        "p2": ({"full_name": "Player Two", "position": "RB", "team": "DET"}, items_p2),
    }

    client = DecisionsClient()
    verdicts, err = client.classify_news(players)
    assert err is None
    assert len(seen_payloads) == 1
    body = seen_payloads[0]
    assert body["model"] == "gemini-decision-1"
    questions = body["questions"]
    # p1 has 2 items -> emits p0_item; p2 has 1 item -> omits p1_item
    assert "p0_item" in questions
    assert "p1_item" not in questions
    assert questions["p0_risk"]["type"] == "score"
    assert isinstance(questions["p0_risk"]["criteria"], list)
    assert len(questions["p0_risk"]["criteria"]) == 5
    assert "none_of_the_above" not in questions["p0_event"]["criteria"]

    assert verdicts["p1"].primary_event == "injury_cleared"
    assert verdicts["p1"].primary_item_index == 1
    assert verdicts["p2"].primary_item_index == 0

    # Second run hits content-hash disk cache (0 additional POST calls)
    verdicts_cached, err_cached = client.classify_news(players)
    assert err_cached is None
    assert len(responses.calls) == 1
    assert verdicts_cached["p1"] == verdicts["p1"]


@responses.activate
def test_decisions_client_chunks_above_batch_limit(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    question_counts = []

    def _callback(request):
        body = json.loads(request.body)
        question_counts.append(len(body["questions"]))
        return (200, {}, json.dumps(_mock_answers_for(body["questions"])))

    responses.add_callback(
        responses.POST,
        DECISIONS_URL,
        callback=_callback,
        content_type="application/json",
    )

    # 200 players * 5 questions = 1000 questions -> must split into 2 batches <= 900
    players = {
        f"p{i}": (
            {"full_name": f"Player {i}", "position": "WR", "team": "BUF"},
            [
                NewsItem(provider="espn", source="ESPN", title=f"Note A {i}", published=_ts(10)),
                NewsItem(provider="rss", source="PFT", title=f"Note B {i}", published=_ts(9)),
            ],
        )
        for i in range(200)
    }

    verdicts, err = DecisionsClient(cache_ttl=0).classify_news(players)
    assert err is None
    assert len(verdicts) == 200
    assert len(question_counts) == 2
    assert all(c <= MAX_QUESTIONS_PER_BATCH for c in question_counts)


@pytest.mark.parametrize(
    "exc_or_status",
    [
        500,
        429,
        requests.exceptions.Timeout("timed out"),
    ],
)
@responses.activate
def test_decisions_client_fails_open_on_http_error_or_timeout(monkeypatch, exc_or_status):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    if isinstance(exc_or_status, int):
        responses.add(responses.POST, DECISIONS_URL, status=exc_or_status, json={"error": "boom"})
    else:
        responses.add(responses.POST, DECISIONS_URL, body=exc_or_status)

    players = {
        "p1": (
            {"full_name": "Player One", "position": "QB", "team": "KC"},
            [NewsItem(provider="espn", source="ESPN", title="Questionable ankle", published=_ts(10))],
        )
    }
    verdicts, err = DecisionsClient(cache_ttl=0).classify_news(players)
    assert verdicts == {}
    assert err is not None
