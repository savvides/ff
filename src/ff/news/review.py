"""Orchestration helper combining multi-source fetch with pure news analysis."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from ff.analysis.news import (
    DecisionType,
    build_news_review,
    build_player_brief,
    dedupe_news,
    recent_news_items,
)
from ff.contracts import NewsItem, NewsReview, PlayerNewsBrief, SemanticNewsVerdict
from ff.news.client import NewsClient, PrefetchedNews
from ff.services.decisions import DecisionsClient, decisions_enabled, get_gemini_api_key

_MAX_ITEMS_FOR_TRIAGE = 5


def review_players(
    player_ids: Sequence[str],
    players_meta: Dict[str, Any],
    decision: Literal["start", "trade", "drop", "waiver", "lookup"],
    *,
    news_client: Optional[NewsClient] = None,
    decisions_client: Optional[DecisionsClient] = None,
    use_decisions: Optional[bool] = None,
    as_of: Optional[datetime] = None,
    prefetched_news: Optional[PrefetchedNews] = None,
) -> NewsReview:
    """Fetch multi-source news for unique player IDs and build a flagged NewsReview."""
    now = as_of or datetime.now(timezone.utc)
    seen: set[str] = set()
    clean_ids: List[str] = []
    for raw_id in player_ids:
        pid = str(raw_id)
        if not pid or pid == "0" or pid.startswith("pick_") or pid in seen:
            continue
        if pid not in players_meta:
            continue
        seen.add(pid)
        clean_ids.append(pid)

    client = news_client or NewsClient()
    if prefetched_news is not None:
        fetched = client.fetch_for_players(clean_ids, players_meta, prefetched=prefetched_news)
    else:
        fetched = client.fetch_for_players(clean_ids, players_meta)

    recent_by_pid: Dict[str, Tuple[Dict[str, Any], List[NewsItem]]] = {}
    for pid in clean_ids:
        items, _ = fetched.get(pid, ([], []))
        deduped = dedupe_news(items)[:_MAX_ITEMS_FOR_TRIAGE]
        recent_items = [item for item, _ in recent_news_items(deduped, now)]
        if recent_items:
            recent_by_pid[pid] = (players_meta.get(pid) or {}, recent_items)

    verdicts: Dict[str, SemanticNewsVerdict] = {}
    semantic_status: Literal["ok", "fallback", "disabled"] = "disabled"
    semantic_error: Optional[str] = None

    should_run = (
        (decisions_client is not None and use_decisions is not False)
        or decisions_enabled(override=use_decisions)
    )
    if should_run:
        if recent_by_pid:
            dclient = decisions_client or DecisionsClient()
            verdicts, semantic_error = dclient.classify_news(recent_by_pid)
            semantic_status = "fallback" if semantic_error else "ok"
        else:
            semantic_status = "ok"
    elif use_decisions is True and not get_gemini_api_key():
        semantic_status = "fallback"
        semantic_error = "GEMINI_API_KEY is not set"

    briefs: List[PlayerNewsBrief] = []
    for pid in clean_ids:
        items, feeds = fetched.get(pid, ([], []))
        meta = players_meta.get(pid) or {}
        briefs.append(build_player_brief(pid, meta, items, feeds, now, verdict=verdicts.get(pid)))

    typed_decision: DecisionType = decision
    return build_news_review(
        typed_decision,
        briefs,
        now,
        semantic_status=semantic_status,
        semantic_error=semantic_error,
    )
