"""Atomic local persistence for prospect targets, imported boards, and snapshots."""

from __future__ import annotations

import difflib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional, Sequence, Tuple

from pydantic import ValidationError

from ff.contracts import Prospect, ProspectSnapshot, ProspectTarget
from ff.core.config import atomic_write, home
from ff.core.text import sanitize_terminal_text
from ff.values.normalize import normalize_name

Priority = Literal["must", "target", "watch", "fade"]


class ProspectStore:
    """Local JSON/JSONL store for one draft class under `FF_HOME/prospects/<year>`."""

    def __init__(self, draft_year: int, root: Optional[Path] = None) -> None:
        self.draft_year = int(draft_year)
        self.root = Path(root) if root is not None else home() / "prospects" / str(self.draft_year)

    @property
    def _targets_path(self) -> Path:
        return self.root / "targets.json"

    @property
    def _board_path(self) -> Path:
        return self.root / "imported_board.json"

    @property
    def _snapshots_path(self) -> Path:
        return self.root / "snapshots.jsonl"

    @property
    def _espn_cache_path(self) -> Path:
        return self.root / "espn_cache.json"

    @staticmethod
    def _match_prospect(name: str, board: Sequence[Prospect]) -> Optional[Prospect]:
        norm = normalize_name(name)
        if not norm or not board:
            return None

        for p in board:
            if p.prospect_key == norm or normalize_name(p.name) == norm:
                return p

        norm_tokens = norm.split()
        token_hits = [
            p for p in board if all(tok in p.prospect_key.split() for tok in norm_tokens)
        ]
        if len({p.prospect_key for p in token_hits}) == 1:
            return token_hits[0]

        if len(norm) >= 4:
            sub_hits = [p for p in board if norm in p.prospect_key]
            if len({p.prospect_key for p in sub_hits}) == 1:
                return sub_hits[0]

        keys = [p.prospect_key for p in board]
        close = difflib.get_close_matches(norm, keys, n=1, cutoff=0.90)
        if close:
            for p in board:
                if p.prospect_key == close[0]:
                    return p
        return None

    def load_targets(self) -> List[ProspectTarget]:
        if not self._targets_path.exists():
            return []
        try:
            raw = json.loads(self._targets_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError(f"Corrupt targets store {self._targets_path}: expected a JSON list.")
            return [ProspectTarget.model_validate(item) for item in raw]
        except (json.JSONDecodeError, ValidationError, TypeError, OSError) as exc:
            raise ValueError(f"Corrupt targets store {self._targets_path}: {exc}") from exc

    def save_targets(self, targets: Sequence[ProspectTarget]) -> Path:
        payload = json.dumps([t.model_dump() for t in targets], indent=2)
        return atomic_write(self._targets_path, payload)

    def upsert_target(
        self,
        name: str,
        *,
        priority: Optional[Priority] = None,
        my_rank: Optional[int] = None,
        note: Optional[str] = None,
        position: Optional[str] = None,
        board: Sequence[Prospect] = (),
    ) -> ProspectTarget:
        matched = self._match_prospect(name, board)
        clean_pos = sanitize_terminal_text(position).strip().upper() if position else ""
        pos_override = clean_pos or None

        if matched is not None:
            key = matched.prospect_key
            display_name = sanitize_terminal_text(matched.name).strip()
            resolved_pos: Optional[str] = pos_override or matched.position
        else:
            clean_name = sanitize_terminal_text(name).strip()
            key = normalize_name(clean_name)
            if not key:
                raise ValueError("Target name must not be empty.")
            display_name = clean_name
            resolved_pos = pos_override

        targets = self.load_targets()
        existing_idx: Optional[int] = None
        existing: Optional[ProspectTarget] = None
        for idx, item in enumerate(targets):
            if item.prospect_key == key:
                existing_idx = idx
                existing = item
                if resolved_pos is None:
                    resolved_pos = item.position
                break

        resolved_rank = (
            my_rank
            if my_rank is not None
            else (existing.my_rank if existing is not None else None)
        )
        resolved_note = sanitize_terminal_text(
            note
            if note is not None
            else (existing.note if existing is not None else "")
        )

        updated = ProspectTarget(
            prospect_key=key,
            name=display_name,
            position=resolved_pos,
            priority=priority or (existing.priority if existing is not None else "target"),
            my_rank=resolved_rank,
            note=resolved_note,
            updated_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        )
        if existing_idx is not None:
            targets[existing_idx] = updated
        else:
            targets.append(updated)
        self.save_targets(targets)
        return updated

    def remove_target(self, name: str) -> bool:
        norm = normalize_name(name)
        raw_key = name.strip().lower()
        if not norm and not raw_key:
            return False
        targets = self.load_targets()
        remaining = [
            t
            for t in targets
            if t.prospect_key not in (norm, raw_key) and normalize_name(t.name) != norm
        ]
        if len(remaining) == len(targets):
            return False
        self.save_targets(remaining)
        return True

    def load_imported_board(self) -> Optional[Tuple[str, List[Prospect]]]:
        if not self._board_path.exists():
            return None
        try:
            data = json.loads(self._board_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Corrupt imported board store {self._board_path}: expected a JSON object.")
            raw_prospects = data.get("prospects", [])
            if not isinstance(raw_prospects, list):
                raise ValueError(f"Corrupt imported board store {self._board_path}: 'prospects' must be a list.")
            label = sanitize_terminal_text(str(data.get("label") or "import")).strip() or "import"
            prospects = [Prospect.model_validate(item) for item in raw_prospects]
            return (label, prospects)
        except (json.JSONDecodeError, ValidationError, TypeError, OSError) as exc:
            raise ValueError(f"Corrupt imported board store {self._board_path}: {exc}") from exc

    def save_imported_board(self, label: str, prospects: Sequence[Prospect]) -> Path:
        payload = json.dumps(
            {"label": label, "prospects": [p.model_dump() for p in prospects]},
            indent=2,
        )
        return atomic_write(self._board_path, payload)

    def clear_imported_board(self) -> bool:
        if not self._board_path.exists():
            return False
        self._board_path.unlink()
        return True

    def save_espn_cache(
        self,
        prospects: Sequence[Prospect],
        *,
        fetched_at: Optional[str] = None,
    ) -> Path:
        ts = fetched_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        payload = json.dumps(
            {"fetched_at": ts, "prospects": [p.model_dump() for p in prospects]},
            indent=2,
        )
        return atomic_write(self._espn_cache_path, payload)

    def load_espn_cache(self) -> Optional[Tuple[str, List[Prospect]]]:
        if not self._espn_cache_path.exists():
            return None
        try:
            data = json.loads(self._espn_cache_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            raw_prospects = data.get("prospects")
            if not isinstance(raw_prospects, list):
                return None
            prospects = [Prospect.model_validate(item) for item in raw_prospects]
            if not prospects:
                return None
            return (str(data.get("fetched_at") or "unknown"), prospects)
        except (json.JSONDecodeError, ValidationError, TypeError, OSError):
            return None

    def load_snapshots(self) -> List[ProspectSnapshot]:
        if not self._snapshots_path.exists():
            return []
        try:
            text = self._snapshots_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Corrupt snapshots store {self._snapshots_path}: {exc}") from exc
        snapshots: List[ProspectSnapshot] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                snapshots.append(ProspectSnapshot.model_validate_json(stripped))
            except (json.JSONDecodeError, ValidationError, ValueError):
                continue
        return snapshots

    def record_snapshot(self, snapshot: ProspectSnapshot) -> Path:
        key = (snapshot.date, snapshot.source, snapshot.format_key)
        try:
            text = self._snapshots_path.read_text(encoding="utf-8") if self._snapshots_path.exists() else ""
        except OSError as exc:
            raise ValueError(f"Corrupt snapshots store {self._snapshots_path}: {exc}") from exc
        out: List[str] = []
        replaced = False
        for line in (ln.strip() for ln in text.splitlines()):
            if not line:
                continue
            try:
                existing = ProspectSnapshot.model_validate_json(line)
            except (json.JSONDecodeError, ValidationError, ValueError):
                out.append(line)  # keep lines an older schema wrote; rewriting must not delete history
                continue
            if not replaced and (existing.date, existing.source, existing.format_key) == key:
                out.append(snapshot.model_dump_json())
                replaced = True
            else:
                out.append(line)
        if not replaced:
            out.append(snapshot.model_dump_json())
        return atomic_write(self._snapshots_path, "\n".join(out) + "\n")
