"""High-level raw prospect loader orchestrating store, market detection, and ESPN."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import requests

from ff.contracts import Prospect
from ff.core.errors import ProviderError
from ff.core.http import get_text
from ff.prospects.espn import EspnDraftClient
from ff.prospects.market import extract_market_rookies
from ff.prospects.store import ProspectStore
from ff.values import ValueBook
from ff.values.dp import DP_VALUES_TTL, DP_VALUES_URL

_VALID_SOURCES = frozenset({"auto", "espn", "market", "import"})


@dataclass
class RawProspectBundle:
    """Raw prospect pools collected across local imports, market rookies, and ESPN."""

    espn_raw: List[Prospect] = field(default_factory=list)
    market_raw: List[Prospect] = field(default_factory=list)
    import_raw: List[Prospect] = field(default_factory=list)
    import_label: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


def _needs_espn_enrichment(prospect: Prospect) -> bool:
    return (
        prospect.college is None
        or prospect.nfl_overall_rank is None
        or prospect.height is None
        or prospect.weight is None
        or prospect.nfl_draft_pick is None
    )


class ProspectClient:
    """Orchestrates fetching/loading raw prospect lists without performing board math."""

    def __init__(
        self,
        store: Optional[ProspectStore] = None,
        espn_client: Optional[EspnDraftClient] = None,
    ) -> None:
        self.store = store
        self.espn_client = espn_client or EspnDraftClient()

    def fetch_raw(
        self,
        draft_year: int,
        *,
        source: str = "auto",
        fresh: bool = False,
        retries: bool = True,
        book: Optional[ValueBook] = None,
        players_meta: Optional[Dict[str, Any]] = None,
        dp_csv_text: Optional[str] = None,
    ) -> RawProspectBundle:
        """Load local imported board, market rookies, and/or ESPN prospects."""
        mode = (source or "auto").strip().lower()
        if mode not in _VALID_SOURCES:
            raise ValueError(
                f"Unsupported prospect source: {source!r} "
                "(expected 'auto', 'espn', 'market', or 'import')"
            )

        store = self.store if self.store is not None else ProspectStore(draft_year)
        espn_raw: List[Prospect] = []
        market_raw: List[Prospect] = []
        import_raw: List[Prospect] = []
        import_label: Optional[str] = None
        warnings: List[str] = []

        if mode in ("auto", "import"):
            loaded = store.load_imported_board()
            if loaded is not None:
                import_label, import_raw = loaded
            elif mode == "import":
                warnings.append(f"No imported prospect board found for {draft_year}.")

        if mode in ("auto", "market"):
            if dp_csv_text is None:
                try:
                    dp_csv_text = get_text(DP_VALUES_URL, ttl=0 if fresh else DP_VALUES_TTL)
                except Exception:
                    dp_csv_text = None
            fmt = book.format if book is not None else None
            market_raw = extract_market_rookies(
                draft_year, book, players_meta, dp_csv_text, fmt=fmt
            )
            if mode == "market" and not market_raw:
                warnings.append(f"No market rookies detected for {draft_year}.")

        active = market_raw if mode == "market" else import_raw
        need_espn = mode in ("auto", "espn") or (
            bool(active) and any(_needs_espn_enrichment(p) for p in active)
        )
        if need_espn:
            try:
                espn_raw = self.espn_client.fetch_prospects(
                    draft_year, fresh=fresh, retries=retries
                )
                if espn_raw:
                    try:
                        store.save_espn_cache(espn_raw)
                    except OSError:
                        pass
            except (requests.RequestException, ProviderError, ValueError) as exc:
                cached = store.load_espn_cache()
                if cached is not None and cached[1]:
                    fetched_at, espn_raw = cached
                    warnings.append(
                        f"ESPN draft feed unavailable for {draft_year} ({exc}); "
                        f"using cached ESPN board from {fetched_at}."
                    )
                else:
                    warnings.append(f"ESPN draft feed unavailable for {draft_year}: {exc}")

        return RawProspectBundle(
            espn_raw=espn_raw,
            market_raw=market_raw,
            import_raw=import_raw,
            import_label=import_label,
            warnings=warnings,
        )
