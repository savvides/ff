"""Gemini Decisions API client for calibrated news triage (latency-bounded, cached)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple, cast

import requests

from ff.contracts import NewsItem, SemanticNewsVerdict
from ff.core.config import atomic_write, cache_dir, config_exists, load_config

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_DECISIONS_MODEL = "gemini-decision-1"
DECISIONS_TIMEOUT = 4
DECISIONS_CACHE_TTL = 86400.0
DECISIONS_SCHEMA_VERSION = "news-v1"
MAX_QUESTIONS_PER_BATCH = 900

_TRUE_VALUES = {"1", "true", "on", "yes"}
_FALSE_VALUES = {"0", "false", "off", "no"}

PrimaryEvent = Literal[
    "routine",
    "injury_concern",
    "injury_cleared",
    "role_up",
    "role_down",
    "tx_positive",
    "tx_negative",
    "discipline",
]
_VALID_EVENTS: Tuple[PrimaryEvent, ...] = (
    "routine",
    "injury_concern",
    "injury_cleared",
    "role_up",
    "role_down",
    "tx_positive",
    "tx_negative",
    "discipline",
)

_EVENT_CRITERIA: Dict[str, str] = {
    "routine": "Routine recap, stat projection, fantasy advice, or no material status/role/transaction change.",
    "injury_concern": "Active injury, setback, missed practice due to injury, IR/PUP placement, surgery, concussion, or downgrade.",
    "injury_cleared": "Cleared from injury/concussion protocol, returned to full practice, avoids surgery/IR, or positive health recovery update.",
    "role_up": "Promoted, named starter, expanding snap/target share, or emerging as lead back/option.",
    "role_down": "Benched, demoted, healthy scratch, inactive, or losing snaps/role.",
    "tx_positive": "Signed, traded to an active opportunity, activated from IR/PUP, designated to return, or contract extension.",
    "tx_negative": "Cut, waived, released, or demoted to practice squad.",
    "discipline": "Suspended, arrest, commissioner's exempt list, or league discipline.",
}

_RISK_CRITERIA: List[str] = [
    "0: Full go, cleared, healthy, or positive return news.",
    "1: Routine veteran rest day or minor non-threatening note.",
    "2: Monitor — questionable, limited practice, or day-to-day uncertainty.",
    "3: High risk — doubtful, setback, or likely multi-week absence.",
    "4: Out — ruled out, IR/PUP, surgery, season-ending injury, or suspended.",
]

_DYNASTY_CRITERIA: List[str] = [
    "0: Major dynasty value drop (severe injury, cut, benched, suspension).",
    "1: Mildly bearish (minor setback or slipping role).",
    "2: Neutral or short-term weekly noise only.",
    "3: Mildly bullish (positive health recovery or growing role).",
    "4: Major dynasty value surge (breakout starter promotion, prime trade/extension).",
]


def get_gemini_api_key() -> str:
    """Read GEMINI_API_KEY from the environment without storing it on disk."""
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def _saved_decisions_mode() -> str:
    if not config_exists():
        return "auto"
    try:
        return load_config().decisions_mode
    except Exception:
        return "auto"


def decisions_enabled(
    override: Optional[bool] = None,
    config_mode: Optional[str] = None,
) -> bool:
    """Resolve whether Decisions API triage should run.

    Precedence: explicit override > FF_DECISIONS env var > Config.decisions_mode > GEMINI_API_KEY.
    """
    key_present = bool(get_gemini_api_key())
    if override is not None:
        return bool(override) and key_present

    env_val = (os.environ.get("FF_DECISIONS") or "").strip().lower()
    if env_val in _FALSE_VALUES:
        return False
    if env_val in _TRUE_VALUES:
        return key_present

    mode = (config_mode if config_mode is not None else _saved_decisions_mode()).strip().lower()
    if mode == "off":
        return False
    return key_present


def _player_display(pid: str, meta: Dict[str, Any]) -> Tuple[str, str, str]:
    first = str(meta.get("first_name") or "").strip()
    last = str(meta.get("last_name") or "").strip()
    name = (
        str(meta.get("full_name") or "").strip()
        or " ".join(part for part in (first, last) if part)
        or pid
    )
    pos = str(meta.get("position") or "?").strip() or "?"
    team = str(meta.get("team") or "FA").strip() or "FA"
    return name, pos, team


def _cache_path(
    model: str,
    pid: str,
    name: str,
    pos: str,
    team: str,
    items: Sequence[NewsItem],
) -> Path:
    payload = [
        DECISIONS_SCHEMA_VERSION,
        model,
        pid,
        name,
        pos,
        team,
        [
            [item.published_date, item.title, item.description or "", item.analysis or ""]
            for item in items
        ],
    ]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]
    return cache_dir() / f"decisions_{digest}.json"


def _read_cached(path: Path, ttl: float) -> Optional[SemanticNewsVerdict]:
    if ttl <= 0 or not path.exists():
        return None
    try:
        if (time.time() - path.stat().st_mtime) >= ttl:
            return None
        return SemanticNewsVerdict.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_cached(path: Path, verdict: SemanticNewsVerdict) -> None:
    atomic_write(path, verdict.model_dump_json())


def _format_player_block(tag: str, name: str, pos: str, team: str, items: Sequence[NewsItem]) -> str:
    lines = [f"[PLAYER {tag}] {name} ({pos}, {team})"]
    for idx, item in enumerate(items):
        parts = [f"[{idx}] {item.published_date} | {item.title}"]
        desc = (item.description or "").strip()
        if desc:
            parts.append(desc[:280])
        analysis = (item.analysis or "").strip()
        if analysis:
            parts.append(analysis[:200])
        lines.append(" — ".join(parts))
    return "\n".join(lines)


def _build_player_questions(
    tag: str,
    name: str,
    pos: str,
    team: str,
    items: Sequence[NewsItem],
) -> Dict[str, Dict[str, Any]]:
    questions: Dict[str, Dict[str, Any]] = {
        f"{tag}_relevant": {
            "type": "noul",
            "instructions": f"Do the articles under [PLAYER {tag}] report actual news about {name} ({pos}, {team})?",
            "criteria": {
                "true_description": f"At least one article reports meaningful news specifically about {name}.",
                "false_description": (
                    f"Articles only mention {name} in passing, are multi-player roundups about other "
                    "players' injuries/moves, or are about a different person."
                ),
            },
        },
        f"{tag}_event": {
            "type": "choice",
            "instructions": f"Classify the most important recent news event for {name} under [PLAYER {tag}].",
            "criteria": dict(_EVENT_CRITERIA),
        },
        f"{tag}_risk": {
            "type": "score",
            "instructions": f"Rate near-term game availability risk for {name} based on [PLAYER {tag}].",
            "criteria": list(_RISK_CRITERIA),
        },
        f"{tag}_dynasty": {
            "type": "score",
            "instructions": f"Rate the dynasty fantasy value direction for {name} based on [PLAYER {tag}].",
            "criteria": list(_DYNASTY_CRITERIA),
        },
    }
    if len(items) >= 2:
        questions[f"{tag}_item"] = {
            "type": "choice",
            "instructions": (
                f"Which numbered article under [PLAYER {tag}] best supports the primary news "
                f"classification for {name}?"
            ),
            "criteria": {f"item_{i}": f"{item.published_date}: {item.title}" for i, item in enumerate(items)},
        }
    return questions


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _parse_item_index(choice_val: Any, item_count: int) -> int:
    if item_count <= 1 or not isinstance(choice_val, str):
        return 0
    if choice_val.startswith("item_"):
        try:
            idx = int(choice_val.split("_", 1)[1])
            return max(0, min(idx, item_count - 1))
        except ValueError:
            return 0
    return 0


def _parse_player_verdict(
    tag: str,
    answers: Dict[str, Any],
    item_count: int,
    model: str,
) -> SemanticNewsVerdict:
    rel = answers.get(f"{tag}_relevant")
    evt = answers.get(f"{tag}_event")
    risk = answers.get(f"{tag}_risk")
    dynasty = answers.get(f"{tag}_dynasty")
    if (
        not isinstance(rel, dict)
        or not isinstance(evt, dict)
        or not isinstance(risk, dict)
        or not isinstance(dynasty, dict)
    ):
        raise ValueError(f"Missing required Decisions answers for {tag}")

    raw_event = str(evt.get("choice") or "routine")
    if raw_event not in _VALID_EVENTS:
        raise ValueError(f"Unexpected primary_event '{raw_event}' for {tag}")
    primary_event = cast(PrimaryEvent, raw_event)

    item_idx = 0
    if item_count >= 2:
        item_ans = answers.get(f"{tag}_item")
        if isinstance(item_ans, dict):
            item_idx = _parse_item_index(item_ans.get("choice"), item_count)

    return SemanticNewsVerdict(
        relevant_prob=_clamp(float(rel["noul"]), 0.0, 1.0),
        relevant_confidence=_clamp(float(rel.get("confidence", 0.0)), 0.0, 1.0),
        primary_event=primary_event,
        event_confidence=_clamp(float(evt.get("confidence", 0.0)), 0.0, 1.0),
        availability_risk=_clamp(float(risk["score"]), 0.0, 4.0),
        availability_confidence=_clamp(float(risk.get("confidence", 0.0)), 0.0, 1.0),
        dynasty_impact=_clamp(float(dynasty["score"]), 0.0, 4.0),
        dynasty_confidence=_clamp(float(dynasty.get("confidence", 0.0)), 0.0, 1.0),
        primary_item_index=item_idx,
        model=model,
    )


class DecisionsClient:
    """Latency-bounded REST client for Gemini Decisions API (`v1beta/decisions`)."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout: int = DECISIONS_TIMEOUT,
        cache_ttl: float = DECISIONS_CACHE_TTL,
        url: str = DECISIONS_URL,
    ) -> None:
        self.api_key = (api_key if api_key is not None else get_gemini_api_key()).strip()
        if model is not None:
            self.model = model
        elif config_exists():
            try:
                self.model = load_config().decisions_model or DEFAULT_DECISIONS_MODEL
            except Exception:
                self.model = DEFAULT_DECISIONS_MODEL
        else:
            self.model = DEFAULT_DECISIONS_MODEL
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.url = url

    def _post_batch(
        self,
        batch: Sequence[Tuple[str, str, str, str, Sequence[NewsItem], Path]],
    ) -> Dict[str, SemanticNewsVerdict]:
        blocks: List[str] = []
        questions: Dict[str, Dict[str, Any]] = {}
        tag_map: Dict[str, Tuple[str, Sequence[NewsItem], Path]] = {}

        for idx, (pid, name, pos, team, items, cpath) in enumerate(batch):
            tag = f"p{idx}"
            tag_map[tag] = (pid, items, cpath)
            blocks.append(_format_player_block(tag, name, pos, team, items))
            questions.update(_build_player_questions(tag, name, pos, team, items))

        payload = {
            "model": self.model,
            "input": "\n\n".join(blocks),
            "questions": questions,
        }
        resp = requests.post(
            self.url,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
                "User-Agent": "ff/0.1 (+https://github.com/savvides/ff)",
            },
            json=payload,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
            raise ValueError("Unexpected Decisions API response payload")
        answers: Dict[str, Any] = data["answers"]

        out: Dict[str, SemanticNewsVerdict] = {}
        for tag, (pid, items, cpath) in tag_map.items():
            try:
                verdict = _parse_player_verdict(tag, answers, len(items), self.model)
            except (ValueError, KeyError, TypeError):
                continue  # one bad answer: this player falls back to the regex rules
            out[pid] = verdict
            if self.cache_ttl > 0:
                try:
                    _write_cached(cpath, verdict)
                except OSError:
                    pass
        return out

    def classify_news(
        self,
        players_items: Mapping[str, Tuple[Dict[str, Any], Sequence[NewsItem]]],
    ) -> Tuple[Dict[str, SemanticNewsVerdict], Optional[str]]:
        """Classify recent news per player in batched Decisions API calls.

        Returns `(verdicts_by_pid, error_message)`. Cached verdicts are preserved even if
        a live call fails for remaining uncached players.
        """
        verdicts: Dict[str, SemanticNewsVerdict] = {}
        pending: List[Tuple[str, str, str, str, Sequence[NewsItem], Path]] = []

        for pid, (meta, items) in players_items.items():
            if not items:
                continue
            name, pos, team = _player_display(pid, meta)
            cpath = _cache_path(self.model, pid, name, pos, team, items)
            cached = _read_cached(cpath, self.cache_ttl)
            if cached is not None:
                verdicts[pid] = cached
            else:
                pending.append((pid, name, pos, team, items, cpath))

        if not pending:
            return verdicts, None

        if not self.api_key:
            return verdicts, "GEMINI_API_KEY is not set"

        chunk: List[Tuple[str, str, str, str, Sequence[NewsItem], Path]] = []
        chunk_questions = 0
        batches: List[List[Tuple[str, str, str, str, Sequence[NewsItem], Path]]] = []
        for entry in pending:
            q_count = 5 if len(entry[4]) >= 2 else 4
            if chunk and chunk_questions + q_count > MAX_QUESTIONS_PER_BATCH:
                batches.append(chunk)
                chunk = []
                chunk_questions = 0
            chunk.append(entry)
            chunk_questions += q_count
        if chunk:
            batches.append(chunk)

        for batch in batches:
            try:
                verdicts.update(self._post_batch(batch))
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                return verdicts, str(exc)

        return verdicts, None
