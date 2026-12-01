"""Atomic local persistence for prospect targets, imported boards, and snapshots."""

from __future__ import annotations

import difflib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional, Sequence, Tuple

from ff.contracts import Prospect, ProspectSnapshot, ProspectTarget
from ff.core.config import home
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

    @staticmethod
    def _atomic_write(path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
        return path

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
        raw = json.loads(self._targets_path.read_text(encoding="utf-8"))
        return [ProspectTarget.model_validate(item) for item in raw]

    def save_targets(self, targets: Sequence[ProspectTarget]) -> Path:
        payload = json.dumps([t.model_dump() for t in targets], indent=2)
        return self._atomic_write(self._targets_path, payload)

    def upsert_target(
        self,
        name: str,
        *,
        priority: Priority = "target",
        my_rank: Optional[int] = None,
        note: str = "",
        position: Optional[str] = None,
        board: Sequence[Prospect] = (),
    ) -> ProspectTarget:
        matched = self._match_prospect(name, board)
        pos_override = position.strip().upper() if position and position.strip() else None

        if matched is not None:
            key = matched.prospect_key
            display_name = matched.name
            resolved_pos: Optional[str] = pos_override or matched.position
        else:
            key = normalize_name(name)
            if not key:
                raise ValueError("Target name must not be empty.")
            display_name = name.strip()
            resolved_pos = pos_override

        targets = self.load_targets()
        existing_idx: Optional[int] = None
        for idx, item in enumerate(targets):
            if item.prospect_key == key:
                existing_idx = idx
                if resolved_pos is None:
                    resolved_pos = item.position
                break

        updated = ProspectTarget(
            prospect_key=key,
            name=display_name,
            position=resolved_pos,
            priority=priority,
            my_rank=my_rank,
            note=note,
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
        data = json.loads(self._board_path.read_text(encoding="utf-8"))
        label = str(data.get("label") or "import")
        prospects = [Prospect.model_validate(item) for item in data.get("prospects", [])]
        return (label, prospects)

    def save_imported_board(self, label: str, prospects: Sequence[Prospect]) -> Path:
        payload = json.dumps(
            {"label": label, "prospects": [p.model_dump() for p in prospects]},
            indent=2,
        )
        return self._atomic_write(self._board_path, payload)

    def clear_imported_board(self) -> bool:
        if not self._board_path.exists():
            return False
        self._board_path.unlink()
        return True

    def load_snapshots(self) -> List[ProspectSnapshot]:
        if not self._snapshots_path.exists():
            return []
        snapshots: List[ProspectSnapshot] = []
        for line in self._snapshots_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped:
                snapshots.append(ProspectSnapshot.model_validate_json(stripped))
        return snapshots

    def record_snapshot(self, snapshot: ProspectSnapshot) -> Path:
        snapshots = self.load_snapshots()
        key = (snapshot.date, snapshot.source, snapshot.format_key)
        replaced = False
        for idx, existing in enumerate(snapshots):
            if (existing.date, existing.source, existing.format_key) == key:
                snapshots[idx] = snapshot
                replaced = True
                break
        if not replaced:
            snapshots.append(snapshot)
        lines = "\n".join(s.model_dump_json() for s in snapshots)
        content = f"{lines}\n" if lines else ""
        return self._atomic_write(self._snapshots_path, content)
