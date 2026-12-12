"""Pure news merging, deduplication, deterministic flagging, and decision warnings."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from ff.contracts import (
    FeedStatus,
    NewsFlag,
    NewsItem,
    NewsReview,
    PlayerNewsBrief,
    SemanticNewsVerdict,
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

_SIGNAL_RULES: Tuple[
    Tuple[
        Literal["INJURY", "DISCIPLINE", "TRANSACTION", "ROLE_CHANGE"],
        Literal["high", "medium"],
        str,
        Tuple[str, ...],
    ],
    ...,
] = (
    (
        "INJURY",
        "high",
        "Injury (High)",
        (
            "ruled out",
            "doubtful",
            "dnp",
            "did not practice",
            "ir",
            "injured reserve",
            "surgery",
            "torn",
            "concussion",
            "season-ending",
        ),
    ),
    (
        "INJURY",
        "medium",
        "Injury (Monitor)",
        ("questionable", "limited", "day-to-day", "injury"),
    ),
    (
        "DISCIPLINE",
        "high",
        "Discipline",
        ("suspended", "suspension", "exempt list", "arrested"),
    ),
    (
        "TRANSACTION",
        "high",
        "Transaction",
        (
            "traded",
            "released",
            "waived",
            "cut",
            "signed",
            "claimed",
            "activated",
            "designated to return",
        ),
    ),
    (
        "ROLE_CHANGE",
        "high",
        "Role Change",
        ("benched", "demoted", "healthy scratch", "inactive", "named starter", "promoted"),
    ),
    (
        "ROLE_CHANGE",
        "medium",
        "Role Watch",
        ("elevated", "lead back", "workhorse", "snap share", "depth chart"),
    ),
)

_COMPILED_RULES = [
    (
        code,
        severity,
        label,
        [(kw, re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE)) for kw in keywords],
    )
    for code, severity, label, keywords in _SIGNAL_RULES
]

_NEGATIVE_ROLE_KWS = {"benched", "demoted", "healthy scratch", "inactive"}
_POSITIVE_ROLE_KWS = {"named starter", "promoted", "elevated", "lead back"}
_POSITIVE_TX_KWS = {"signed", "traded", "activated", "designated to return"}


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

    by_code: Dict[
        Literal["INJURY", "DISCIPLINE", "TRANSACTION", "ROLE_CHANGE"],
        Tuple[Literal["high", "medium"], str, NewsItem, List[str]],
    ] = {}
    for code, severity, label, patterns in _COMPILED_RULES:
        for item, _ in recent_items:
            text = f"{item.title} {item.description}".strip()
            matched = [kw for kw, rx in patterns if rx.search(text)]
            if not matched:
                continue
            if code not in by_code:
                by_code[code] = (severity, label, item, list(matched))
            else:
                _, _, _, existing_kws = by_code[code]
                for kw in matched:
                    if kw not in existing_kws:
                        existing_kws.append(kw)

    for code, (severity, label, item, kws) in by_code.items():
        flags.append(
            NewsFlag(
                code=code,
                severity=severity,
                label=label,
                reason=f"Matched keyword(s): {', '.join(kws)}",
                headline=item.title,
                published_date=item.published_date,
                keywords=kws,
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
        if role is not None and role.source == "decisions":
            neg_role_kws: Set[str] = set()
            neg_role = role.direction == "negative"
        else:
            neg_role_kws = _flag_keywords(role) & _NEGATIVE_ROLE_KWS if role is not None else set()
            neg_role = bool(neg_role_kws)
        if any(c in codes for c in ("BREAKING", "INJURY", "DISCIPLINE")) or neg_role:
            trigger_flags = [
                f for f in brief.flags
                if f.code in {"BREAKING", "INJURY", "DISCIPLINE"} or (f.code == "ROLE_CHANGE" and neg_role)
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
                and not any(c in codes for c in ("BREAKING", "INJURY", "DISCIPLINE"))
            ):
                headline = _headline_for_keywords(brief, neg_role_kws, headline)
            elif neg_role and role is not None and role.source == "decisions" and not any(
                c in codes for c in ("BREAKING", "INJURY", "DISCIPLINE")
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
        if role is not None and role.source == "decisions":
            pos_role_kws: Set[str] = set()
            pos_role = role.direction == "positive"
        else:
            pos_role_kws = _flag_keywords(role) & _POSITIVE_ROLE_KWS if role is not None else set()
            pos_role = bool(pos_role_kws)
        if tx is not None and tx.source == "decisions":
            pos_tx_kws: Set[str] = set()
            pos_tx = tx.direction == "positive"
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
        negative_kws = _NEGATIVE_ROLE_KWS | {"released", "waived", "cut"}
        opp_flags = [
            f
            for f in brief.flags
            if (f.code in {"ROLE_CHANGE", "TRANSACTION"} and f.source == "rules" and not _flag_keywords(f) & negative_kws)
            or (f.code in {"ROLE_CHANGE", "TRANSACTION"} and f.source == "decisions" and f.direction == "positive")
        ]
        caution_flags = [
            f
            for f in brief.flags
            if f.code in {"INJURY", "DISCIPLINE"}
            or (f.code in {"ROLE_CHANGE", "TRANSACTION"} and f.source == "rules" and _flag_keywords(f) & negative_kws)
            or (f.code in {"ROLE_CHANGE", "TRANSACTION"} and f.source == "decisions" and f.direction == "negative")
        ]
        if opp_flags:
            reasons = [_format_flag_reason(f) for f in opp_flags]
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
