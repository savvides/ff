"""Multi-source news I/O client (Sleeper, ESPN, and free NFL RSS feeds)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from ff.contracts import FeedStatus, NewsItem
from ff.core.http import get_json, get_text

NEWS_TTL = 300.0
NEWS_TIMEOUT = 10
MAX_WORKERS = 12

SLEEPER_PLAYER_NEWS_URL = "https://api.sleeper.com/players/nfl/{pid}/news"
ESPN_PLAYER_NEWS_URL = "https://site.api.espn.com/apis/fantasy/v2/games/ffl/news/players"
ESPN_NFL_NEWS_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/news"
RSS_FEEDS: Tuple[Tuple[str, str], ...] = (
    ("espn_rss", "https://www.espn.com/espn/rss/nfl/news"),
    ("pft_rss", "https://www.nbcsports.com/nfl/profootballtalk.rss"),
)


_SUFFIX_RX = re.compile(r"\b(?:jr|sr|ii|iii|iv)\b$")


def _strip_html(value: str) -> str:
    return re.sub(r"<[^>]+>", " ", value)


def _norm_text(value: str) -> str:
    stripped = _strip_html(value)
    no_poss = re.sub(r"['’]s\b", "", stripped.lower())
    no_dots = re.sub(r"[.'’]", "", no_poss)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", no_dots)
    return " ".join(cleaned.split())


def _name_variants(name: str) -> List[str]:
    norm = _norm_text(name)
    if not norm:
        return []
    variants = [norm]
    no_suffix = _SUFFIX_RX.sub("", norm).strip()
    if no_suffix and no_suffix != norm:
        variants.append(no_suffix)
    return variants


def _player_full_name(meta: Dict[str, Any], pid: str) -> str:
    first = meta.get("first_name") or ""
    last = meta.get("last_name") or ""
    return (
        meta.get("full_name")
        or " ".join(part for part in (first, last) if part)
        or pid
    )


def _str_field(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_iso_ms(raw: Any) -> Optional[int]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _parse_rfc822_ms(raw: Any) -> Optional[int]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _espn_article_to_item(article: Dict[str, Any]) -> NewsItem:
    raw_links = article.get("links")
    links = raw_links if isinstance(raw_links, dict) else {}
    raw_web = links.get("web")
    web = raw_web if isinstance(raw_web, dict) else {}
    url_str = _str_field(web.get("href")) or _str_field(article.get("link")) or None
    title = _str_field(article.get("headline")) or _str_field(article.get("title")) or "(untitled)"
    description = _str_field(article.get("description"))
    published = _parse_iso_ms(article.get("published")) or _parse_iso_ms(article.get("lastModified"))
    source = _str_field(article.get("byline")) or "ESPN"
    return NewsItem(
        provider="espn",
        published=published,
        source=source,
        title=title,
        description=description,
        url=url_str,
    )


def _matches_player(
    text_norm: str,
    raw_text: str,
    meta: Dict[str, Any],
    pid: str,
    ambiguous_names: set[str],
) -> bool:
    variants = [v for v in _name_variants(_player_full_name(meta, pid)) if len(v) >= 4]
    if not variants:
        return False
    if not any(re.search(rf"\b{re.escape(v)}\b", text_norm) for v in variants):
        return False
    base_norm = variants[0]
    if base_norm in ambiguous_names or variants[-1] in ambiguous_names:
        clean_raw = _strip_html(raw_text)
        team = (meta.get("team") or "").upper()
        pos = (meta.get("position") or "").upper()
        team_hit = bool(team and re.search(rf"\b{re.escape(team)}\b", clean_raw))
        pos_hit = bool(pos and re.search(rf"\b{re.escape(pos)}\b", clean_raw))
        return team_hit or pos_hit
    return True


_FANTASY_POSITIONS = {"QB", "RB", "WR", "TE", "K"}


def _ambiguous_name_set(players_meta: Dict[str, Any]) -> set[str]:
    counts: Dict[str, int] = {}
    for pid, meta in players_meta.items():
        # Only fantasy positions: a retired guard named Josh Allen must not make the QB ambiguous.
        if not isinstance(meta, dict) or meta.get("position") not in _FANTASY_POSITIONS:
            continue
        norm = _norm_text(_player_full_name(meta, str(pid)))
        if norm:
            counts[norm] = counts.get(norm, 0) + 1
    return {name for name, count in counts.items() if count > 1}


@dataclass
class PrefetchedNews:
    """Reusable news fetch results across overlapping Wave 2 and waiver delta fetches."""

    rss: Optional[Tuple[List[Tuple[NewsItem, str, str]], FeedStatus]] = None
    league_espn: Optional[Tuple[List[Dict[str, Any]], Optional[str]]] = None
    players: Dict[str, Tuple[List[NewsItem], List[FeedStatus]]] = field(default_factory=dict)


class NewsClient:
    """Fetches and normalizes player news from Sleeper, ESPN, and NFL RSS feeds."""

    def fetch_sleeper(self, pid: str) -> Tuple[List[NewsItem], FeedStatus]:
        url = SLEEPER_PLAYER_NEWS_URL.format(pid=pid)
        try:
            payload = get_json(url, ttl=NEWS_TTL, timeout=NEWS_TIMEOUT, retries=False) or []
            if not isinstance(payload, list):
                raise ValueError("Unexpected Sleeper news payload shape")
            items = [
                NewsItem.from_payload({**row, "provider": "sleeper"})
                for row in payload
                if isinstance(row, dict)
            ]
            return items, FeedStatus(provider="sleeper", ok=True, item_count=len(items))
        except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
            return [], FeedStatus(provider="sleeper", ok=False, error=str(exc))

    def fetch_espn(
        self,
        pid: str,
        meta: Dict[str, Any],
        league_espn: Optional[Tuple[List[Dict[str, Any]], Optional[str]]] = None,
        ambiguous_names: Optional[set[str]] = None,
    ) -> Tuple[List[NewsItem], FeedStatus]:
        espn_id = meta.get("espn_id")
        if espn_id:
            try:
                data = get_json(
                    ESPN_PLAYER_NEWS_URL,
                    params={"playerId": str(espn_id), "limit": 10},
                    ttl=NEWS_TTL,
                    timeout=NEWS_TIMEOUT,
                    retries=False,
                )
                if not isinstance(data, dict):
                    raise ValueError("Unexpected ESPN news payload shape")
                articles = data.get("feed") or []
                if not isinstance(articles, list):
                    raise ValueError("Unexpected ESPN feed payload shape")
                items = [_espn_article_to_item(a) for a in articles if isinstance(a, dict)]
                return items, FeedStatus(provider="espn", ok=True, item_count=len(items))
            except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
                return [], FeedStatus(provider="espn", ok=False, error=str(exc))

        if league_espn is None:
            articles, err = self._fetch_espn_league_feed()
        else:
            articles, err = league_espn
        if err is not None:
            return [], FeedStatus(provider="espn", ok=False, error=err)

        try:
            ambiguous = ambiguous_names or set()
            matched_items: List[NewsItem] = []
            for article in articles:
                if not isinstance(article, dict):
                    continue
                item = _espn_article_to_item(article)
                raw_text = f"{item.title} {item.description}"
                text_norm = _norm_text(raw_text)
                if _matches_player(text_norm, raw_text, meta, pid, ambiguous):
                    matched_items.append(item)
            return matched_items, FeedStatus(provider="espn", ok=True, item_count=len(matched_items))
        except (ValueError, TypeError, AttributeError) as exc:
            return [], FeedStatus(provider="espn", ok=False, error=str(exc))

    def _fetch_espn_league_feed(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        try:
            data = get_json(
                ESPN_NFL_NEWS_URL,
                params={"limit": 50},
                ttl=NEWS_TTL,
                timeout=NEWS_TIMEOUT,
                retries=False,
            )
            if not isinstance(data, dict):
                return [], "Unexpected ESPN news payload shape"
            articles = data.get("articles") or []
            if not isinstance(articles, list):
                return [], "Unexpected ESPN news payload shape"
            return articles, None
        except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
            return [], str(exc)

    def _fetch_one_rss(
        self,
        source_name: str,
        url: str,
    ) -> Tuple[List[Tuple[NewsItem, str, str]], Optional[str]]:
        parsed_items: List[Tuple[NewsItem, str, str]] = []
        try:
            body = get_text(url, ttl=NEWS_TTL, timeout=NEWS_TIMEOUT)
            if "<!ENTITY" in body:  # entity expansion can blow up memory on older expat
                raise ValueError("feed declares XML entities")
            root = ET.fromstring(body)
            label = "ESPN" if source_name == "espn_rss" else "ProFootballTalk"
            for elem in root.findall(".//item"):
                title = (elem.findtext("title") or "").strip() or "(untitled)"
                desc = (elem.findtext("description") or "").strip()
                link = (elem.findtext("link") or "").strip() or None
                pub_ms = _parse_rfc822_ms(elem.findtext("pubDate"))
                item = NewsItem(
                    provider="rss",
                    published=pub_ms,
                    source=label,
                    title=title,
                    description=desc,
                    url=link,
                )
                raw_text = f"{title} {desc}"
                parsed_items.append((item, _norm_text(raw_text), raw_text))
            return parsed_items, None
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            return parsed_items, f"{source_name}: {exc}"

    @staticmethod
    def _combine_rss(
        feed_results: Sequence[Tuple[List[Tuple[NewsItem, str, str]], Optional[str]]],
    ) -> Tuple[List[Tuple[NewsItem, str, str]], FeedStatus]:
        parsed_items: List[Tuple[NewsItem, str, str]] = []
        errors: List[str] = []
        for items, err in feed_results:
            parsed_items.extend(items)
            if err is not None:
                errors.append(err)
        if errors:
            return parsed_items, FeedStatus(
                provider="rss",
                ok=False,
                item_count=len(parsed_items),
                error="; ".join(errors),
            )
        return parsed_items, FeedStatus(provider="rss", ok=True, item_count=len(parsed_items))

    def fetch_rss(self) -> Tuple[List[Tuple[NewsItem, str, str]], FeedStatus]:
        """Fetch configured NFL RSS feeds and return (NewsItem, normalized_text, raw_text) tuples."""
        if len(RSS_FEEDS) <= 1:
            results = [self._fetch_one_rss(name, url) for name, url in RSS_FEEDS]
            return self._combine_rss(results)
        with ThreadPoolExecutor(max_workers=len(RSS_FEEDS)) as pool:
            futs = [pool.submit(self._fetch_one_rss, name, url) for name, url in RSS_FEEDS]
            return self._combine_rss([f.result() for f in futs])

    def prefetch(
        self,
        player_ids: Sequence[str],
        players_meta: Dict[str, Any],
        *,
        prefetched: Optional[PrefetchedNews] = None,
    ) -> PrefetchedNews:
        """Fetch RSS, optional league ESPN, and per-player Sleeper/ESPN news in one bounded wave."""
        unique_ids = list(dict.fromkeys(player_ids))
        rss = prefetched.rss if prefetched is not None else None
        league_espn = prefetched.league_espn if prefetched is not None else None
        existing_players = dict(prefetched.players) if prefetched is not None else {}

        if not unique_ids:
            return PrefetchedNews(rss=rss, league_espn=league_espn, players=existing_players)

        missing_pids = [pid for pid in unique_ids if pid not in existing_players]
        need_rss = rss is None
        need_league_espn = league_espn is None and any(
            not (players_meta.get(pid) or {}).get("espn_id") for pid in missing_pids
        )
        direct_espn_pids = [
            pid for pid in missing_pids if (players_meta.get(pid) or {}).get("espn_id")
        ]

        total_tasks = (
            (len(RSS_FEEDS) if need_rss else 0)
            + (1 if need_league_espn else 0)
            + len(missing_pids)
            + len(direct_espn_pids)
        )

        rss_futs: List[Future[Tuple[List[Tuple[NewsItem, str, str]], Optional[str]]]] = []
        league_espn_fut: Optional[Future[Tuple[List[Dict[str, Any]], Optional[str]]]] = None
        sleeper_futs: Dict[str, Future[Tuple[List[NewsItem], FeedStatus]]] = {}
        espn_futs: Dict[str, Future[Tuple[List[NewsItem], FeedStatus]]] = {}

        if total_tasks > 0:
            workers = min(MAX_WORKERS, total_tasks)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                if need_rss:
                    rss_futs = [
                        pool.submit(self._fetch_one_rss, source_name, url)
                        for source_name, url in RSS_FEEDS
                    ]
                if need_league_espn:
                    league_espn_fut = pool.submit(self._fetch_espn_league_feed)
                for pid in missing_pids:
                    sleeper_futs[pid] = pool.submit(self.fetch_sleeper, pid)
                    meta = players_meta.get(pid) or {}
                    if meta.get("espn_id"):
                        espn_futs[pid] = pool.submit(self.fetch_espn, pid, meta)

        if need_rss:
            rss = self._combine_rss([fut.result() for fut in rss_futs])
        if league_espn_fut is not None:
            league_espn = league_espn_fut.result()

        if missing_pids:
            ambiguous = _ambiguous_name_set(players_meta)
            rss_items, rss_status = rss if rss is not None else ([], FeedStatus(provider="rss", ok=True, item_count=0))
            for pid in missing_pids:
                meta = players_meta.get(pid) or {}
                sleeper_items, sleeper_status = sleeper_futs[pid].result()
                if pid in espn_futs:
                    espn_items, espn_status = espn_futs[pid].result()
                else:
                    espn_items, espn_status = self.fetch_espn(
                        pid, meta, league_espn=league_espn, ambiguous_names=ambiguous
                    )
                matched_rss = [
                    item
                    for item, text_norm, raw_text in rss_items
                    if _matches_player(text_norm, raw_text, meta, pid, ambiguous)
                ]
                player_rss_status = FeedStatus(
                    provider="rss",
                    ok=rss_status.ok,
                    item_count=len(matched_rss),
                    error=rss_status.error,
                )
                existing_players[pid] = (
                    sleeper_items + espn_items + matched_rss,
                    [sleeper_status, espn_status, player_rss_status],
                )

        return PrefetchedNews(rss=rss, league_espn=league_espn, players=existing_players)

    def fetch_for_players(
        self,
        player_ids: Sequence[str],
        players_meta: Dict[str, Any],
        *,
        prefetched: Optional[PrefetchedNews] = None,
    ) -> Dict[str, Tuple[List[NewsItem], List[FeedStatus]]]:
        """Fetch Sleeper, ESPN, and RSS news for the given players with bounded concurrency."""
        if not player_ids:
            return {}
        bundle = self.prefetch(player_ids, players_meta, prefetched=prefetched)
        return {pid: bundle.players[pid] for pid in player_ids if pid in bundle.players}
