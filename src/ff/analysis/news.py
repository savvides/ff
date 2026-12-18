"""Pure news merging, deduplication, deterministic flagging, and decision warnings."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from ff.contracts import (
    FeedStatus,
    NewsFlag,
    NewsImpact,
    NewsItem,
    NewsReview,
    PlayerNewsBrief,
    SemanticNewsVerdict,
    WeeklyContext,
    WeeklyPlayer,
)

DecisionType = Literal["start", "trade", "drop", "waiver", "lookup"]

SEMANTIC_CONFIDENCE_THRESHOLD = 0.70
SEMANTIC_RELEVANCE_THRESHOLD = 0.50

_STOPWORDS: Set[str] = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "by",
    "for",
    "from",
    "in",
    "into",
    "is",
    "of",
    "on",
    "or",
    "the",
    "to",
    "was",
    "were",
    "with",
}

_MAX_ITEMS_PER_PLAYER = 5
_LOOKBACK_DAYS = 14
_DEDUPE_WINDOW_MS = 24 * 3600 * 1000

_Domain = Literal["roster", "injury"]
_FlagCode = Literal["INJURY", "DISCIPLINE", "TRANSACTION", "ROLE_CHANGE"]
_FlagSeverity = Literal["high", "medium", "info"]
_Direction = Optional[Literal["positive", "negative"]]

# Rule tuple: (domain, code, severity, label, multiplier, block_weekly, direction, tier_rank, keywords)
# Lower tier_rank wins within the same headline (severe=0 > high-concern=1 > monitor=2 > positive=3 > info=4).
_DomainRuleSpec = Tuple[
    _Domain,
    _FlagCode,
    _FlagSeverity,
    str,
    float,
    bool,
    _Direction,
    int,
    Tuple[str, ...],
]

_DOMAIN_RULES: Tuple[_DomainRuleSpec, ...] = (
    # --- Roster / Role / Transaction / Discipline domain ---
    (
        "roster",
        "DISCIPLINE",
        "high",
        "Discipline",
        0.0,
        True,
        "negative",
        0,
        ("suspended", "suspension", "exempt list", "arrested"),
    ),
    (
        "roster",
        "TRANSACTION",
        "high",
        "Transaction",
        0.0,
        True,
        "negative",
        0,
        (
            "reverts to practice squad",
            "reverted to practice squad",
            "practice squad",
            "cut",
            "waived",
            "released",
        ),
    ),
    (
        "roster",
        "ROLE_CHANGE",
        "high",
        "Role Change",
        0.0,
        True,
        "negative",
        0,
        ("benched", "healthy scratch", "inactive", "emergency qb", "third-string"),
    ),
    (
        "roster",
        "ROLE_CHANGE",
        "high",
        "Role Change",
        0.85,
        False,
        "negative",
        1,
        ("demoted", "losing snaps"),
    ),
    (
        "roster",
        "ROLE_CHANGE",
        "medium",
        "Role Watch",
        0.92,
        False,
        "negative",
        2,
        ("backup duties", "backup role", "limited snaps"),
    ),
    (
        "roster",
        "ROLE_CHANGE",
        "high",
        "Role Change",
        1.08,
        False,
        "positive",
        3,
        (
            "named starter",
            "will start",
            "promoted",
            "lead back",
            "workhorse",
            "expanded role",
            "more playing time",
            "elevated",
        ),
    ),
    (
        "roster",
        "TRANSACTION",
        "high",
        "Transaction",
        1.08,
        False,
        "positive",
        3,
        ("activated", "designated to return", "signed to active roster"),
    ),
    (
        "roster",
        "TRANSACTION",
        "high",
        "Transaction",
        1.0,
        False,
        None,
        4,
        ("traded", "signed", "claimed"),
    ),
    (
        "roster",
        "ROLE_CHANGE",
        "medium",
        "Role Watch",
        1.0,
        False,
        None,
        4,
        ("snap share", "depth chart"),
    ),
    # --- Injury domain ---
    (
        "injury",
        "INJURY",
        "high",
        "Injury (High)",
        0.0,
        True,
        "negative",
        0,
        (
            "ruled out",
            "will not play",
            "won't play",
            "placed on ir",
            "injured reserve",
            "season-ending",
            "surgery",
            "torn",
        ),
    ),
    (
        "injury",
        "INJURY",
        "high",
        "Injury (High)",
        0.85,
        False,
        "negative",
        1,
        ("doubtful", "setback", "downgraded", "concussion"),
    ),
    (
        "injury",
        "INJURY",
        "medium",
        "Injury (Monitor)",
        0.92,
        False,
        "negative",
        2,
        ("questionable", "limited", "dnp", "did not practice", "missed practice", "day-to-day"),
    ),
    (
        "injury",
        "INJURY",
        "info",
        "Injury (Cleared)",
        1.05,
        False,
        "positive",
        3,
        (
            "cleared",
            "full practice",
            "full participant",
            "off the injury report",
            "no injury designation",
            "expected to play",
            "will play",
            "avoids ir",
        ),
    ),
    (
        "injury",
        "INJURY",
        "medium",
        "Injury (Monitor)",
        1.0,
        False,
        None,
        4,
        ("injury",),
    ),
)

_COMPILED_DOMAIN_RULES = [
    (
        domain,
        code,
        severity,
        label,
        multiplier,
        block_weekly,
        direction,
        tier_rank,
        [(kw, re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE)) for kw in keywords],
    )
    for domain, code, severity, label, multiplier, block_weekly, direction, tier_rank, keywords in _DOMAIN_RULES
]

_PS_PROMOTION_RX = re.compile(
    r"\b(?:elevated|signed|promoted)\b[^.;,]{0,40}\bfrom\s+(?:the\s+)?practice\s+squad\b",
    re.IGNORECASE,
)
_SIGNED_FROM_PS_RX = re.compile(
    r"\bsigned\b[^.;,]{0,40}\bfrom\s+(?:the\s+)?practice\s+squad\b",
    re.IGNORECASE,
)

_NEGATIVE_ROLE_KWS = {
    "benched",
    "demoted",
    "healthy scratch",
    "inactive",
    "emergency qb",
    "third-string",
    "losing snaps",
    "backup duties",
    "backup role",
    "limited snaps",
}
_POSITIVE_ROLE_KWS = {
    "named starter",
    "will start",
    "promoted",
    "lead back",
    "workhorse",
    "expanded role",
    "more playing time",
    "elevated",
}
_POSITIVE_TX_KWS = {
    "signed",
    "traded",
    "activated",
    "designated to return",
    "signed to active roster",
    "signed from practice squad",
}
_NEGATIVE_TX_KWS = {"released", "waived", "cut", "practice squad", "reverts to practice squad", "reverted to practice squad"}


def _mask_roster_text(text: str) -> str:
    """Mask bare 'practice squad' inside promotion/elevation phrases in the same headline."""
    return _PS_PROMOTION_RX.sub(
        lambda m: re.sub(r"\bpractice\s+squad\b", " ", m.group(0), flags=re.IGNORECASE),
        text,
    )


def canonical_url(url: Optional[str]) -> Optional[str]:
    """Normalize a URL by stripping scheme, www., query params, and trailing slash."""
    if not url:
        return None
    raw = url.strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/")
    if not host and not path:
        return None
    return f"{host}{path}"


def _norm_tokens(title: str) -> Tuple[str, Set[str]]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", title.lower())
    tokens = [tok for tok in cleaned.split() if tok and tok not in _STOPWORDS]
    return " ".join(tokens), set(tokens)


def _richness(item: NewsItem) -> Tuple[int, int, int]:
    return (
        1 if item.published else 0,
        1 if item.url else 0,
        len(item.description or "") + len(item.analysis or ""),
    )


def _titles_similar(a: NewsItem, b: NewsItem) -> bool:
    if a.published and b.published and abs(a.published - b.published) > _DEDUPE_WINDOW_MS:
        return False
    norm_a, set_a = _norm_tokens(a.title)
    norm_b, set_b = _norm_tokens(b.title)
    if not norm_a or not norm_b:
        return False
    if (len(set_a) >= 2 and set_a.issubset(set_b)) or (len(set_b) >= 2 and set_b.issubset(set_a)):
        return True
    union = set_a | set_b
    if not union:
        return False
    return (len(set_a & set_b) / len(union)) >= 0.65


def _pick_richer(existing: NewsItem, candidate: NewsItem) -> NewsItem:
    return candidate if _richness(candidate) > _richness(existing) else existing


def dedupe_news(items: Sequence[NewsItem]) -> List[NewsItem]:
    """Collapse duplicate headlines across sources and sort newest-first (undated last)."""
    by_url: Dict[str, NewsItem] = {}
    no_url_items: List[NewsItem] = []

    for item in items:
        c_url = canonical_url(item.url)
        if c_url:
            if c_url in by_url:
                by_url[c_url] = _pick_richer(by_url[c_url], item)
            else:
                by_url[c_url] = item
        else:
            no_url_items.append(item)

    merged: List[NewsItem] = []
    for item in list(by_url.values()) + no_url_items:
        matched_idx: Optional[int] = None
        for idx, existing in enumerate(merged):
            if _titles_similar(existing, item):
                matched_idx = idx
                break
        if matched_idx is not None:
            merged[matched_idx] = _pick_richer(merged[matched_idx], item)
        else:
            merged.append(item)

    return sorted(merged, key=lambda n: (n.published is not None, n.published or 0), reverse=True)


def _published_dt(item: NewsItem) -> Optional[datetime]:
    if not item.published:
        return None
    return datetime.fromtimestamp(item.published / 1000, tz=timezone.utc)


def recent_news_items(items: Sequence[NewsItem], as_of: datetime) -> List[Tuple[NewsItem, datetime]]:
    """Return items within the 14-day lookback window sorted newest-first."""
    as_of_utc = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    cutoff = as_of_utc - timedelta(days=_LOOKBACK_DAYS)
    recent_items: List[Tuple[NewsItem, datetime]] = []
    for item in items:
        dt = _published_dt(item)
        if dt is not None and cutoff <= dt <= as_of_utc + timedelta(hours=1):
            recent_items.append((item, dt))
    recent_items.sort(key=lambda pair: pair[1], reverse=True)
    return recent_items


def _semantic_content_flags(
    recent_items: Sequence[Tuple[NewsItem, datetime]],
    verdict: SemanticNewsVerdict,
) -> List[NewsFlag]:
    idx = max(0, min(verdict.primary_item_index, len(recent_items) - 1))
    cited = recent_items[idx][0]
    conf = round(verdict.event_confidence, 3)
    ev = verdict.primary_event

    if ev in ("routine", "injury_cleared"):
        return []
    if ev == "injury_concern":
        if verdict.availability_risk >= 2.5:
            return [
                NewsFlag(
                    code="INJURY",
                    severity="high",
                    label="Injury (High)",
                    reason=f"Semantic injury risk ({verdict.availability_risk:.1f}/4, {conf:.0%} conf)",
                    headline=cited.title,
                    published_date=cited.published_date,
                    source="decisions",
                    confidence=conf,
                    direction="negative",
                )
            ]
        if verdict.availability_risk >= 1.5:
            return [
                NewsFlag(
                    code="INJURY",
                    severity="medium",
                    label="Injury (Monitor)",
                    reason=f"Semantic injury monitor ({verdict.availability_risk:.1f}/4, {conf:.0%} conf)",
                    headline=cited.title,
                    published_date=cited.published_date,
                    source="decisions",
                    confidence=conf,
                    direction="negative",
                )
            ]
        return []
    if ev == "discipline":
        return [
            NewsFlag(
                code="DISCIPLINE",
                severity="high",
                label="Discipline",
                reason=f"Semantic discipline signal ({conf:.0%} conf)",
                headline=cited.title,
                published_date=cited.published_date,
                source="decisions",
                confidence=conf,
                direction="negative",
            )
        ]
    if ev == "role_up":
        return [
            NewsFlag(
                code="ROLE_CHANGE",
                severity="high" if verdict.dynasty_impact >= 3.0 else "medium",
                label="Role Up",
                reason=f"Semantic positive role shift ({conf:.0%} conf)",
                headline=cited.title,
                published_date=cited.published_date,
                source="decisions",
                confidence=conf,
                direction="positive",
            )
        ]
    if ev == "role_down":
        severe = verdict.availability_risk >= 2.0 or verdict.dynasty_impact <= 1.0
        return [
            NewsFlag(
                code="ROLE_CHANGE",
                severity="high" if severe else "medium",
                label="Role Down",
                reason=f"Semantic negative role shift ({conf:.0%} conf)",
                headline=cited.title,
                published_date=cited.published_date,
                source="decisions",
                confidence=conf,
                direction="negative",
            )
        ]
    if ev == "tx_positive":
        return [
            NewsFlag(
                code="TRANSACTION",
                severity="high",
                label="Transaction (+)",
                reason=f"Semantic positive transaction ({conf:.0%} conf)",
                headline=cited.title,
                published_date=cited.published_date,
                source="decisions",
                confidence=conf,
                direction="positive",
            )
        ]
    if ev == "tx_negative":
        return [
            NewsFlag(
                code="TRANSACTION",
                severity="high",
                label="Transaction (-)",
                reason=f"Semantic negative transaction ({conf:.0%} conf)",
                headline=cited.title,
                published_date=cited.published_date,
                source="decisions",
                confidence=conf,
                direction="negative",
            )
        ]
    return []


_DomainWin = Tuple[NewsItem, datetime, _FlagCode, _FlagSeverity, str, float, bool, Literal["positive", "negative"], List[str]]


def _match_rule_keywords(
    domain: _Domain,
    code: _FlagCode,
    direction: _Direction,
    tier_rank: int,
    patterns: Sequence[Tuple[str, re.Pattern[str]]],
    text: str,
    raw_text: str,
) -> List[str]:
    matched = [kw for kw, rx in patterns if rx.search(text)]
    if (
        domain == "roster"
        and code == "TRANSACTION"
        and direction == "positive"
        and tier_rank == 3
        and _SIGNED_FROM_PS_RX.search(raw_text)
        and "signed from practice squad" not in matched
    ):
        matched.append("signed from practice squad")
    return matched


def _evaluate_domain(
    recent_items: Sequence[Tuple[NewsItem, datetime]],
    domain: _Domain,
) -> Optional[_DomainWin]:
    """Return the newest directional rule match for a domain (informational items never supersede)."""
    rules = [r for r in _COMPILED_DOMAIN_RULES if r[0] == domain]
    for item, dt in recent_items:
        raw_text = f"{item.title} {item.description}".strip()
        text = _mask_roster_text(raw_text) if domain == "roster" else raw_text
        best_rank = 99
        best_match: Optional[_DomainWin] = None
        for _, code, severity, label, multiplier, block_weekly, direction, tier_rank, patterns in rules:
            if direction is None:
                continue
            matched = _match_rule_keywords(domain, code, direction, tier_rank, patterns, text, raw_text)
            if not matched:
                continue
            if tier_rank < best_rank:
                best_rank = tier_rank
                best_match = (item, dt, code, severity, label, multiplier, block_weekly, direction, matched)
            elif tier_rank == best_rank and best_match is not None:
                existing_kws = best_match[8]
                for kw in matched:
                    if kw not in existing_kws:
                        existing_kws.append(kw)
        if best_match is not None:
            return best_match
    return None


def _semantic_news_impact(
    recent_items: Sequence[Tuple[NewsItem, datetime]],
    verdict: SemanticNewsVerdict,
) -> Optional[NewsImpact]:
    """Map a calibrated semantic verdict to NewsImpact; return None to fall through to rules."""
    if (
        verdict.relevant_confidence >= SEMANTIC_CONFIDENCE_THRESHOLD
        and verdict.relevant_prob < SEMANTIC_RELEVANCE_THRESHOLD
    ):
        return NewsImpact(
            sentiment="neutral",
            block_weekly=False,
            multiplier=1.0,
            reason="Semantic relevance rejected",
            source="decisions",
        )
    if verdict.event_confidence < SEMANTIC_CONFIDENCE_THRESHOLD:
        return None

    idx = max(0, min(verdict.primary_item_index, len(recent_items) - 1))
    cited = recent_items[idx][0]
    ev = verdict.primary_event
    risk = verdict.availability_risk
    conf = verdict.event_confidence

    if (
        risk >= 3.5
        or ev in {"tx_negative", "discipline"}
        or (ev == "role_down" and risk >= 2.5)
    ):
        return NewsImpact(
            sentiment="negative",
            block_weekly=True,
            multiplier=0.0,
            reason=f"Semantic {ev} (risk {risk:.1f}/4, {conf:.0%} conf)",
            headline=cited.title,
            published_date=cited.published_date,
            source="decisions",
        )

    if ev in {"injury_concern", "role_down"} and risk >= 2.5:
        mult = 0.80
        sentiment: Literal["positive", "negative", "neutral"] = "negative"
    elif ev in {"injury_concern", "role_down"} and risk >= 1.5:
        mult = 0.90
        sentiment = "negative"
    elif ev in {"role_up", "tx_positive"}:
        mult = 1.08
        sentiment = "positive"
    elif ev == "injury_cleared":
        mult = 1.05
        sentiment = "positive"
    else:
        mult = 1.0
        sentiment = "neutral"

    return NewsImpact(
        sentiment=sentiment,
        block_weekly=False,
        multiplier=round(max(0.80, min(1.10, mult)), 2),
        reason=f"Semantic {ev} (risk {risk:.1f}/4, {conf:.0%} conf)",
        headline=cited.title,
        published_date=cited.published_date,
        source="decisions",
    )


def derive_news_impact(
    items: Sequence[NewsItem],
    as_of: datetime,
    *,
    verdict: Optional[SemanticNewsVerdict] = None,
    feeds: Sequence[FeedStatus] = (),
) -> NewsImpact:
    """Derive a structured NewsImpact using chronological two-domain polarity rules or semantic triage."""
    as_of_utc = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    recent_items = recent_news_items(items, as_of_utc)
    if not recent_items:
        return NewsImpact()

    if verdict is not None:
        sem_impact = _semantic_news_impact(recent_items, verdict)
        if sem_impact is not None:
            return sem_impact

    winners: List[_DomainWin] = []
    for domain in ("roster", "injury"):
        win = _evaluate_domain(recent_items, domain)
        if win is not None:
            winners.append(win)

    if not winners:
        return NewsImpact()

    blocked = [w for w in winners if w[6]]
    if blocked:
        blocked.sort(key=lambda w: w[1], reverse=True)
        item, _, code, _, _, _, _, _, kws = blocked[0]
        return NewsImpact(
            sentiment="negative",
            block_weekly=True,
            multiplier=0.0,
            reason=f"{code}: {', '.join(kws)}",
            headline=item.title,
            published_date=item.published_date,
            source="rules",
        )

    winners.sort(key=lambda w: w[1], reverse=True)
    mult = 1.0
    reasons: List[str] = []
    for _, _, code, _, _, w_mult, _, _, kws in winners:
        mult *= w_mult
        reasons.append(f"{code}: {', '.join(kws)}")
    clamped = round(max(0.80, min(1.10, mult)), 2)
    sentiment: Literal["positive", "negative", "neutral"] = (
        "positive" if clamped > 1.0 else ("negative" if clamped < 1.0 else "neutral")
    )
    primary_win = max(winners, key=lambda w: (round(abs(w[5] - 1.0), 6), w[1]))
    primary_item = primary_win[0]
    return NewsImpact(
        sentiment=sentiment,
        block_weekly=False,
        multiplier=clamped,
        reason="; ".join(reasons),
        headline=primary_item.title,
        published_date=primary_item.published_date,
        source="rules",
    )


def attach_news_impacts(weekly: WeeklyContext, review: NewsReview) -> WeeklyContext:
    """Return a copy of weekly with NewsImpact attached for matching player IDs."""
    by_pid = {brief.player_id: brief.impact for brief in review.briefs}
    updated_players: Dict[str, WeeklyPlayer] = {}
    for pid, wp in weekly.players.items():
        impact = by_pid.get(pid)
        if impact is not None:
            updated_players[pid] = wp.model_copy(update={"news_impact": impact})
        else:
            updated_players[pid] = wp
    return weekly.model_copy(update={"players": updated_players})


def extract_flags(
    items: Sequence[NewsItem],
    as_of: datetime,
    *,
    verdict: Optional[SemanticNewsVerdict] = None,
) -> List[NewsFlag]:
    """Derive recency and content signal flags within the 14-day window."""
    as_of_utc = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    recent_items = recent_news_items(items, as_of_utc)
    if (
        verdict is not None
        and recent_items
        and verdict.relevant_confidence >= SEMANTIC_CONFIDENCE_THRESHOLD
        and verdict.relevant_prob < SEMANTIC_RELEVANCE_THRESHOLD
    ):
        return []

    flags: List[NewsFlag] = []

    if recent_items:
        newest, newest_dt = recent_items[0]
        age = as_of_utc - newest_dt
        if age < timedelta(hours=24):
            flags.append(
                NewsFlag(
                    code="BREAKING",
                    severity="high",
                    label="Breaking (<24h)",
                    reason="Published within 24 hours",
                    headline=newest.title,
                    published_date=newest.published_date,
                )
            )
        elif age < timedelta(hours=72):
            flags.append(
                NewsFlag(
                    code="RECENT",
                    severity="info",
                    label="Recent (<72h)",
                    reason="Published within 72 hours",
                    headline=newest.title,
                    published_date=newest.published_date,
                )
            )

    if (
        verdict is not None
        and recent_items
        and verdict.event_confidence >= SEMANTIC_CONFIDENCE_THRESHOLD
    ):
        flags.extend(_semantic_content_flags(recent_items, verdict))
        return flags

    code_order: Tuple[_FlagCode, ...] = ("DISCIPLINE", "TRANSACTION", "ROLE_CHANGE", "INJURY")
    for code in code_order:
        code_rules = [r for r in _COMPILED_DOMAIN_RULES if r[1] == code]
        win: Optional[Tuple[_FlagSeverity, str, NewsItem, List[str], _Direction]] = None
        for item, _ in recent_items:
            best_rank = 99
            item_match: Optional[Tuple[_FlagSeverity, str, NewsItem, List[str], _Direction]] = None
            for domain, _, severity, label, _, _, direction, tier_rank, patterns in code_rules:
                if direction is None:
                    continue
                raw_text = f"{item.title} {item.description}".strip()
                text = _mask_roster_text(raw_text) if domain == "roster" else raw_text
                matched = _match_rule_keywords(domain, code, direction, tier_rank, patterns, text, raw_text)
                if not matched:
                    continue
                if tier_rank < best_rank:
                    best_rank = tier_rank
                    prev_kws = item_match[3] if item_match is not None else []
                    merged_kws = list(matched) + [kw for kw in prev_kws if kw not in matched]
                    item_match = (severity, label, item, merged_kws, direction)
                elif item_match is not None:
                    existing_kws = item_match[3]
                    for kw in matched:
                        if kw not in existing_kws:
                            existing_kws.append(kw)
            if item_match is not None:
                # Include informational keywords (e.g. "injury") from the same winning item only.
                for domain, _, _, _, _, _, direction, tier_rank, patterns in code_rules:
                    if direction is not None:
                        continue
                    raw_text = f"{item.title} {item.description}".strip()
                    text = _mask_roster_text(raw_text) if domain == "roster" else raw_text
                    for kw in _match_rule_keywords(domain, code, direction, tier_rank, patterns, text, raw_text):
                        if kw not in item_match[3]:
                            item_match[3].append(kw)
                win = item_match
                break

        if win is None:
            for item, _ in recent_items:
                for domain, _, severity, label, _, _, direction, tier_rank, patterns in code_rules:
                    if direction is not None:
                        continue
                    raw_text = f"{item.title} {item.description}".strip()
                    text = _mask_roster_text(raw_text) if domain == "roster" else raw_text
                    matched = _match_rule_keywords(domain, code, direction, tier_rank, patterns, text, raw_text)
                    if matched:
                        win = (severity, label, item, list(matched), None)
                        break
                if win is not None:
                    break

        if win is not None:
            severity, label, item, kws, direction = win
            flags.append(
                NewsFlag(
                    code=code,
                    severity=severity,
                    label=label,
                    reason=f"Matched keyword(s): {', '.join(kws)}",
                    headline=item.title,
                    published_date=item.published_date,
                    keywords=kws,
                    direction=direction,
                )
            )

    return flags


def build_player_brief(
    player_id: str,
    player_meta: Dict[str, Any],
    items: Sequence[NewsItem],
    feeds: Sequence[FeedStatus],
    as_of: datetime,
    *,
    verdict: Optional[SemanticNewsVerdict] = None,
) -> PlayerNewsBrief:
    """Build a deduplicated, flagged PlayerNewsBrief for one player."""
    first = player_meta.get("first_name") or ""
    last = player_meta.get("last_name") or ""
    name = (
        player_meta.get("full_name")
        or " ".join(part for part in (first, last) if part)
        or player_id
    )
    deduped = dedupe_news(items)[:_MAX_ITEMS_PER_PLAYER]
    flags = extract_flags(deduped, as_of, verdict=verdict)
    impact = derive_news_impact(deduped, as_of, verdict=verdict, feeds=feeds)
    warnings: List[str] = []
    if feeds and all(not f.ok for f in feeds):
        warnings.append(f"{name}: news could not be verified (all feeds failed)")

    return PlayerNewsBrief(
        player_id=player_id,
        player_name=name,
        position=player_meta.get("position"),
        team=player_meta.get("team"),
        injury_status=player_meta.get("injury_status"),
        items=deduped,
        flags=flags,
        feeds=list(feeds),
        warnings=warnings,
        impact=impact,
    )


def _flag_keywords_list(flag: NewsFlag) -> List[str]:
    if flag.keywords:
        return list(flag.keywords)
    prefix = "Matched keyword(s): "
    if flag.reason.startswith(prefix):
        return [part.strip() for part in flag.reason[len(prefix) :].split(",") if part.strip()]
    return []


def _flag_keywords(flag: NewsFlag) -> Set[str]:
    return {kw.lower() for kw in _flag_keywords_list(flag)}


def _format_flag_reason(flag: NewsFlag, allowed_kws: Optional[Set[str]] = None) -> str:
    if flag.source == "decisions":
        conf = f" ({flag.confidence:.0%})" if flag.confidence is not None else ""
        return f"{flag.code}: {flag.label.lower()}{conf}"
    kws = _flag_keywords_list(flag)
    if allowed_kws is not None:
        kws = [kw for kw in kws if kw.lower() in allowed_kws]
    if kws:
        return f"{flag.code}: {'/'.join(kws)}"
    return flag.code


def _headline_for_keywords(brief: PlayerNewsBrief, target_kws: Set[str], fallback: str) -> str:
    for item in brief.items:
        text = f"{item.title} {item.description}".lower()
        if any(re.search(rf"\b{re.escape(kw)}\b", text) for kw in target_kws):
            return item.title
    return fallback


def _decision_warnings_for_brief(decision: DecisionType, brief: PlayerNewsBrief) -> List[str]:
    out: List[str] = list(brief.warnings)
    codes = {f.code: f for f in brief.flags}

    if decision == "start":
        role = codes.get("ROLE_CHANGE")
        inj = codes.get("INJURY")
        inj_active = inj is not None and inj.direction != "positive"
        if role is not None and role.direction is not None:
            neg_role = role.direction == "negative"
            neg_role_kws = _flag_keywords(role) & _NEGATIVE_ROLE_KWS if (neg_role and role.source == "rules") else set()
        else:
            neg_role_kws = _flag_keywords(role) & _NEGATIVE_ROLE_KWS if role is not None else set()
            neg_role = bool(neg_role_kws)
        if "BREAKING" in codes or "DISCIPLINE" in codes or inj_active or neg_role:
            trigger_flags = [
                f for f in brief.flags
                if f.code in {"BREAKING", "DISCIPLINE"}
                or (f.code == "INJURY" and inj_active)
                or (f.code == "ROLE_CHANGE" and neg_role)
            ]
            reasons = [
                _format_flag_reason(
                    f,
                    _NEGATIVE_ROLE_KWS if (f.code == "ROLE_CHANGE" and f.source == "rules") else None,
                )
                for f in trigger_flags
            ]
            headline = trigger_flags[0].headline if trigger_flags else ""
            if (
                neg_role
                and role is not None
                and role.source == "rules"
                and not ("BREAKING" in codes or "DISCIPLINE" in codes or inj_active)
            ):
                headline = _headline_for_keywords(brief, neg_role_kws, headline)
            elif neg_role and role is not None and role.source == "decisions" and not (
                "BREAKING" in codes or "DISCIPLINE" in codes or inj_active
            ):
                headline = role.headline
            out.append(f"Start check — {brief.player_name} ({', '.join(reasons)}): {headline}")

    elif decision == "trade":
        active_flags = [
            f for f in brief.flags
            if f.code in {"BREAKING", "INJURY", "DISCIPLINE", "TRANSACTION", "ROLE_CHANGE"}
        ]
        if active_flags:
            reasons = [_format_flag_reason(f) for f in active_flags]
            headline = active_flags[0].headline
            out.append(
                f"Trade check — {brief.player_name} ({', '.join(reasons)}): market values may lag breaking news — {headline}"
            )

    elif decision == "drop":
        role = codes.get("ROLE_CHANGE")
        tx = codes.get("TRANSACTION")
        if role is not None and role.direction is not None:
            pos_role = role.direction == "positive"
            pos_role_kws = _flag_keywords(role) & _POSITIVE_ROLE_KWS if (pos_role and role.source == "rules") else set()
        else:
            pos_role_kws = _flag_keywords(role) & _POSITIVE_ROLE_KWS if role is not None else set()
            pos_role = bool(pos_role_kws)
        if tx is not None and tx.direction is not None:
            pos_tx = tx.direction == "positive"
            pos_tx_kws = _flag_keywords(tx) & _POSITIVE_TX_KWS if (pos_tx and tx.source == "rules") else set()
        else:
            pos_tx_kws = _flag_keywords(tx) & _POSITIVE_TX_KWS if tx is not None else set()
            pos_tx = bool(pos_tx_kws)
        if "BREAKING" in codes or pos_role or pos_tx:
            drop_flags = [
                f for f in brief.flags
                if (f.code == "BREAKING")
                or (f.code == "ROLE_CHANGE" and pos_role)
                or (f.code == "TRANSACTION" and pos_tx)
            ]
            drop_reasons = [
                _format_flag_reason(
                    f,
                    _POSITIVE_ROLE_KWS
                    if (f.code == "ROLE_CHANGE" and f.source == "rules")
                    else (_POSITIVE_TX_KWS if (f.code == "TRANSACTION" and f.source == "rules") else None),
                )
                for f in drop_flags
            ]
            headline = drop_flags[0].headline if drop_flags else ""
            if (pos_role or pos_tx) and "BREAKING" not in codes and (pos_role_kws or pos_tx_kws):
                headline = _headline_for_keywords(brief, pos_role_kws | pos_tx_kws, headline)
            out.append(
                f"Drop check — {brief.player_name} ({', '.join(drop_reasons)}): review before dropping — {headline}"
            )

    elif decision == "waiver":
        negative_kws = _NEGATIVE_ROLE_KWS | _NEGATIVE_TX_KWS
        opp_flags = (
            []
            if brief.impact.block_weekly
            else [
                f
                for f in brief.flags
                if f.code in {"ROLE_CHANGE", "TRANSACTION"}
                and (
                    f.direction == "positive"
                    or (f.source == "rules" and f.direction is None and not (_flag_keywords(f) & negative_kws))
                )
            ]
        )
        caution_flags = [
            f
            for f in brief.flags
            if (f.code == "INJURY" and f.direction != "positive")
            or f.code == "DISCIPLINE"
            or (
                f.code in {"ROLE_CHANGE", "TRANSACTION"}
                and (
                    f.direction == "negative"
                    or (f.source == "rules" and f.direction is None and bool(_flag_keywords(f) & negative_kws))
                )
            )
        ]
        if opp_flags:
            reasons = [
                _format_flag_reason(
                    f,
                    (_flag_keywords(f) - negative_kws)
                    if (f.code in {"ROLE_CHANGE", "TRANSACTION"} and f.source == "rules")
                    else None,
                )
                for f in opp_flags
            ]
            headline = opp_flags[0].headline
            out.append(f"Waiver opportunity — {brief.player_name} ({', '.join(reasons)}): {headline}")
        if caution_flags:
            reasons = [_format_flag_reason(f) for f in caution_flags]
            headline = caution_flags[0].headline
            out.append(
                f"Waiver caution — {brief.player_name} ({', '.join(reasons)}): verify before spending FAAB — {headline}"
            )

    return out


def build_news_review(
    decision: DecisionType,
    briefs: Sequence[PlayerNewsBrief],
    as_of: datetime,
    *,
    semantic_status: Optional[Literal["ok", "fallback", "disabled"]] = None,
    semantic_error: Optional[str] = None,
) -> NewsReview:
    """Aggregate player briefs, degraded feeds, and decision-contextual warnings."""
    degraded: List[str] = []
    seen_degraded: Set[str] = set()
    for brief in briefs:
        for feed in brief.feeds:
            if not feed.ok and feed.provider not in seen_degraded:
                seen_degraded.add(feed.provider)
                degraded.append(feed.provider)

    warnings: List[str] = []
    if degraded:
        warnings.append(
            f"News feed(s) degraded or unreachable: {', '.join(degraded)}. Showing available sources."
        )

    for brief in briefs:
        for w in _decision_warnings_for_brief(decision, brief):
            if w not in warnings:
                warnings.append(w)

    return NewsReview(
        decision=decision,
        as_of=as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc),
        briefs=list(briefs),
        degraded_feeds=degraded,
        warnings=warnings,
        semantic_status=semantic_status,
        semantic_error=semantic_error,
    )
