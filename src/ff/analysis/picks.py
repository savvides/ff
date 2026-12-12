"""Future-pick ownership: who holds which picks, and what they are worth.

All pure (no I/O). Sleeper has no per-team pick endpoint; ownership is derived:
every team owns its own pick for each (season, round) unless a `traded_picks`
row reassigns it. A pick traded twice keeps `roster_id` = the original team on
every row, so the last row per (season, round, roster_id) is the current owner.

Valuation is tier-aware: FantasyCalc prices near-season 1sts/2nds as Early/Mid/
Late, and which tier a pick lands in depends on how good the ORIGINAL team is
(a bad team's own 1st is an early one). We proxy that with the original team's
current power rank; rounds without tiered entries fall back to the flat round
value, and unpriced rounds (typically 4ths) are 0, never guessed.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ff.contracts import FuturePick, PickOutlook, Roster, TeamPicks
from ff.values import ValueBook


def pick_tier(power_rank: Optional[int], num_teams: int) -> str:
    """Early/mid/late from the ORIGINAL team's power rank: better team, later
    pick. Thirds, like `detect_status`; unknown rank prices neutrally as mid."""
    if not power_rank or num_teams < 3:
        return "mid"
    third = num_teams // 3
    if power_rank <= third:
        return "late"
    if power_rank > num_teams - third:
        return "early"
    return "mid"


def price_pick(book: ValueBook, season: str, round_: int,
               tier: str) -> Tuple[int, Optional[str]]:
    """(value, tier_used) for a (season, round) pick. Tiered entry when
    FantasyCalc has one, else the flat round entry (tier_used=None), else 0."""
    tiered = book.picks.get(f"{season} {round_} {tier}")
    if tiered:
        return tiered.value, tier
    flat = book.picks.get(f"{season} {round_}")
    if flat:
        return flat.value, None
    return 0, None


def pick_ledger(rosters: List[Roster], traded_picks: List[Dict[str, Any]],
                book: ValueBook, power_ranks: Dict[int, Optional[int]], *,
                seasons: List[str], rounds: int,
                round1_ranks: Optional[Dict[int, Optional[int]]] = None) -> List[TeamPicks]:
    """Every team's future picks, reconciled and valued, best capital first.

    `rounds` is the caller's best guess at the rookie-draft round count; a traded
    pick in a deeper round proves the draft has at least that many, so the ledger
    extends itself rather than silently dropping owned capital. When `round1_ranks`
    is provided, Round 1 picks use those ranks while Rounds 2+ continue using
    `power_ranks`."""
    season_set = set(str(s) for s in seasons)
    rounds = max([rounds] + [t["round"] for t in traded_picks
                             if str(t["season"]) in season_set])

    current: Dict[Tuple[str, int, int], int] = {}
    for t in traded_picks:  # later rows win: a re-traded pick's last row is current
        current[(str(t["season"]), t["round"], t["roster_id"])] = t["owner_id"]

    names = {r.roster_id: r.team_name for r in rosters}
    owned: Dict[int, List[FuturePick]] = {r.roster_id: [] for r in rosters}
    for season in seasons:
        for rnd in range(1, rounds + 1):
            ranks_for_round = (
                round1_ranks if rnd == 1 and round1_ranks is not None else power_ranks
            )
            for r in rosters:
                owner = current.get((season, rnd, r.roster_id), r.roster_id)
                value, tier_used = price_pick(
                    book,
                    season,
                    rnd,
                    pick_tier(ranks_for_round.get(r.roster_id), len(rosters)),
                )
                owned.setdefault(owner, []).append(FuturePick(
                    season=season, round=rnd,
                    original_roster_id=r.roster_id,
                    original_team=names.get(r.roster_id, f"Team {r.roster_id}"),
                    acquired=owner != r.roster_id,
                    tier=tier_used, value=value,
                ))

    out = [TeamPicks(roster_id=rid, team_name=names.get(rid, f"Team {rid}"),
                     picks=sorted(ps, key=lambda p: (p.season, p.round, -p.value)))
           for rid, ps in owned.items()]
    out.sort(key=lambda t: t.total_value, reverse=True)
    return out


_ROUND_WORDS: Dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
}
_TIER_ORDER: Dict[Optional[str], int] = {"early": 0, "mid": 1, "late": 2, None: 1}
_PICK_MODIFIER_TOKENS = frozenset(
    {"early", "mid", "late", "pick", "picks", *_ROUND_WORDS.keys()}
)


def clean_team_text(text: str) -> str:
    s = re.sub(r"(?:'s|’s)\b", " ", text, flags=re.IGNORECASE)
    s = re.sub(r"([A-Za-z0-9])['’](?=\s|$)", r"\1 ", s)
    s = s.replace("@", " ")
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s)
    return " ".join(s.lower().split())


def extract_roster_from_query(
    query: str,
    rosters: Sequence[Roster],
) -> Tuple[Optional[Roster], str]:
    """Match an explicit roster name/handle inside `query` before stripping pick modifiers."""
    if not rosters:
        return None, query
    cleaned_full = clean_team_text(query)
    if not cleaned_full:
        return None, query

    # Exact full-query match on roster full name, display name, or @handle.
    for r in rosters:
        handle_m = re.search(r"@([a-z0-9_.-]+)", r.team_name.lower())
        handle = clean_team_text(handle_m.group(1)) if handle_m else ""
        display = clean_team_text(re.sub(r"\(@[^)]+\)", "", r.team_name))
        full = clean_team_text(r.team_name)
        if cleaned_full in {c for c in (full, display, handle) if c}:
            return r, ""

    # Whole-phrase match inside query (e.g. "Mid Pack's 2027 1st"), longest phrase first.
    best: Optional[Tuple[int, int, int, Roster, str]] = None
    for idx, r in enumerate(rosters):
        handle_m = re.search(r"@([a-z0-9_.-]+)", r.team_name.lower())
        handle = clean_team_text(handle_m.group(1)) if handle_m else ""
        display = clean_team_text(re.sub(r"\(@[^)]+\)", "", r.team_name))
        full = clean_team_text(r.team_name)
        for cand in (full, display, handle):
            if not cand:
                continue
            cand_tokens = cand.split()
            if len(cand_tokens) == 1 and (
                cand_tokens[0] in _PICK_MODIFIER_TOKENS or len(cand_tokens[0]) < 2
            ):
                continue
            pat = (
                r"(?<![A-Za-z0-9])@?"
                + r"(?:['’]s\b|[^A-Za-z0-9])+".join(re.escape(tok) for tok in cand_tokens)
                + r"(?:['’]s|['’])?(?![A-Za-z0-9])"
            )
            m = re.search(pat, query, flags=re.IGNORECASE)
            if m is not None:
                rem = f"{query[:m.start()]} {query[m.end():]}"
                cand_key = (-len(cand_tokens), -len(cand), idx)
                if best is None or cand_key < best[:3]:
                    best = (*cand_key, r, rem)
    if best is not None:
        return best[3], best[4]
    return None, query


def parse_pick_query(
    query: str,
    rosters: Sequence[Roster] = (),
) -> Tuple[Optional[int], Optional[Tuple[int, int]], Optional[int], Optional[str], str, Optional[Roster]]:
    """Parse `(year, slot_pair, round_num, tier, team_fragment, explicit_roster)` from a query."""
    raw = query.strip()
    if not raw:
        return None, None, None, None, "", None

    explicit_roster, text = extract_roster_from_query(raw, rosters)
    parsed_year: Optional[int] = None
    slot_pair: Optional[Tuple[int, int]] = None
    parsed_round: Optional[int] = None
    parsed_tier: Optional[str] = None
    had_pick_token = False

    def _strip_first(pattern: str, s: str, flags: int = re.IGNORECASE) -> Tuple[Optional[re.Match[str]], str]:
        m = re.search(pattern, s, flags)
        if m is None:
            return None, s
        return m, f"{s[:m.start()]} {s[m.end():]}"

    ym, text = _strip_first(r"\b(20\d{2})\b", text)
    if ym is not None:
        parsed_year = int(ym.group(1))
        had_pick_token = True

    sm, text = _strip_first(r"\b([1-9])\.(\d{1,2})\b", text)
    if sm is not None:
        slot_pair = (int(sm.group(1)), int(sm.group(2)))
        parsed_round = slot_pair[0]
        had_pick_token = True

    tm, text = _strip_first(r"\b(early|mid|late)\b", text)
    if tm is not None:
        parsed_tier = tm.group(1).lower()
        had_pick_token = True

    # Require explicit round markers so team names like "Team 1" do not parse "1" as Round 1.
    rm, text = _strip_first(r"\b([1-9])(?:st|nd|rd|th)\b", text)
    if rm is not None:
        parsed_round = parsed_round or int(rm.group(1))
        had_pick_token = True
    else:
        rm, text = _strip_first(r"\b(?:round|rnd|rd)\s*([1-9])\b", text)
        if rm is not None:
            parsed_round = parsed_round or int(rm.group(1))
            had_pick_token = True
        else:
            rm, text = _strip_first(r"\br([1-9])\b", text)
            if rm is not None:
                parsed_round = parsed_round or int(rm.group(1))
                had_pick_token = True
            else:
                word_pat = r"\b(" + "|".join(_ROUND_WORDS) + r")\b"
                rm, text = _strip_first(word_pat, text)
                if rm is not None:
                    parsed_round = parsed_round or _ROUND_WORDS[rm.group(1).lower()]
                    had_pick_token = True

    if had_pick_token:
        text = re.sub(r"\bpicks?\b", " ", text, flags=re.IGNORECASE)

    team_frag = clean_team_text(text) if explicit_roster is None else ""
    return parsed_year, slot_pair, parsed_round, parsed_tier, team_frag, explicit_roster


def find_team(rosters: Sequence[Any], query: str) -> Optional[Any]:
    """Team for a `--team` query: roster id, then exact team name or owner id, then
    team-name substring (case-insensitive). Shared by the CLI and `ff ask`."""
    q = str(query).strip().lower()

    def name(r: Any) -> str:
        return str(getattr(r, "team_name", "") or "").lower()

    for hit in (
        lambda r: q == str(getattr(r, "roster_id", "")).lower(),
        lambda r: q in (name(r), str(getattr(r, "owner_id", "") or "").lower()),
        lambda r: q in name(r),
    ):
        found = next((r for r in rosters if hit(r)), None)
        if found is not None:
            return found
    return None


def match_roster_by_query(team_frag: str, rosters: Sequence[Roster]) -> Optional[Roster]:
    if not team_frag:
        return None
    frag_alnum = re.sub(r"[^a-z0-9]", "", team_frag)
    frag_tokens = team_frag.split()
    if not frag_tokens:
        return None
    long_tokens = [tok for tok in frag_tokens if len(tok) >= 2]

    best_score: Optional[Tuple[int, int]] = None
    best_roster: Optional[Roster] = None
    for idx, r in enumerate(rosters):
        full = r.team_name.lower()
        handle_m = re.search(r"@([a-z0-9_.-]+)", full)
        handle = handle_m.group(1) if handle_m else ""
        display = re.sub(r"\(@[^)]+\)", "", full).strip()

        full_alnum = re.sub(r"[^a-z0-9]", "", full)
        disp_alnum = re.sub(r"[^a-z0-9]", "", display)
        handle_alnum = re.sub(r"[^a-z0-9]", "", handle)
        name_tokens = re.findall(r"[a-z0-9]+", full)

        score: Optional[int] = None
        if team_frag in (full, display, handle) or (
            frag_alnum and frag_alnum in (full_alnum, disp_alnum, handle_alnum)
        ):
            score = 0
        elif all(tok in name_tokens for tok in frag_tokens):
            score = 1
        elif (len(team_frag) >= 2 and team_frag in full) or (
            len(frag_alnum) >= 3 and frag_alnum in full_alnum
        ):
            score = 2
        elif long_tokens and all(
            (tok in name_tokens) if len(tok) < 2 else any(tok in nt for nt in name_tokens)
            for tok in frag_tokens
        ):
            score = 3

        if score is not None:
            cand_key = (score, idx)
            if best_score is None or cand_key < best_score:
                best_score = cand_key
                best_roster = r
    return best_roster


def _order_picks(
    picks: Sequence[FuturePick],
    rosters_by_id: Dict[int, Roster],
    outlook_order: Dict[Tuple[int, int], float],
) -> List[FuturePick]:
    def _sort_key(pk: FuturePick) -> Tuple[int, float, int, float, int]:
        sim_slot = outlook_order.get((pk.round, pk.original_roster_id))
        if sim_slot is not None:
            return (pk.round, sim_slot, 0, 0.0, pk.original_roster_id)
        r = rosters_by_id.get(pk.original_roster_id)
        record_score = (r.wins - r.losses) if r is not None else 0
        pf = r.points_for if r is not None else 0.0
        return (
            pk.round,
            float(-pk.value),
            _TIER_ORDER.get(pk.tier, 1) * 1000 + record_score,
            pf,
            pk.original_roster_id,
        )

    return sorted(picks, key=_sort_key)


def _inferred_tiers_for_round(
    round_picks: Sequence[FuturePick],
    rosters_by_id: Dict[int, Roster],
    outlook_order: Dict[Tuple[int, int], float],
) -> Dict[int, str]:
    ordered = _order_picks(round_picks, rosters_by_id, outlook_order)
    n = len(ordered)
    tiers: Dict[int, str] = {}
    for idx, pk in enumerate(ordered, start=1):
        rank_best_first = n - idx + 1
        tiers[pk.original_roster_id] = pick_tier(rank_best_first, n)
    return tiers


def _resolve_slot_owner(
    slot_pair: Tuple[int, int],
    all_season_picks: Sequence[FuturePick],
    rosters_by_id: Dict[int, Roster],
    outlook_order: Dict[Tuple[int, int], float],
    outlooks: Optional[Sequence[PickOutlook]],
) -> Optional[Tuple[int, int]]:
    rnd, slot_num = slot_pair
    if outlooks:
        rnd_outlooks = sorted(
            (po for po in outlooks if po.round == rnd),
            key=lambda po: (po.expected_slot, po.original_roster_id),
        )
        if 1 <= slot_num <= len(rnd_outlooks):
            return (rnd, rnd_outlooks[slot_num - 1].original_roster_id)
        return None
    rnd_picks = _order_picks(
        [pk for pk in all_season_picks if pk.round == rnd],
        rosters_by_id,
        outlook_order,
    )
    if 1 <= slot_num <= len(rnd_picks):
        return (rnd, rnd_picks[slot_num - 1].original_roster_id)
    return None


def resolve_pick_query(
    query: str,
    ledger: Sequence[TeamPicks],
    rosters: Sequence[Roster],
    *,
    draft_year: int,
    outlooks: Optional[Sequence[PickOutlook]] = None,
) -> List[Tuple[int, int]]:
    """Resolve a slot (`1.06`), tier (`2027 1st mid`), or manager/team (`Troy Harris`)
    pick query into matching `(round, original_roster_id)` pairs against currently owned picks.
    """
    parsed_year, slot_pair, parsed_round, parsed_tier, team_frag, explicit_roster = parse_pick_query(
        query, rosters
    )
    if parsed_year is not None and parsed_year != int(draft_year):
        return []

    season_str = str(draft_year)
    rosters_by_id = {r.roster_id: r for r in rosters}
    outlook_order: Dict[Tuple[int, int], float] = {
        (po.round, po.original_roster_id): po.expected_slot for po in (outlooks or ())
    }

    all_season_picks: List[FuturePick] = [
        pk
        for tp in ledger
        for pk in tp.picks
        if pk.season == season_str
    ]

    if slot_pair is not None and explicit_roster is None and not team_frag:
        hit = _resolve_slot_owner(slot_pair, all_season_picks, rosters_by_id, outlook_order, outlooks)
        return [hit] if hit is not None else []

    if explicit_roster is not None or team_frag:
        matched = explicit_roster if explicit_roster is not None else match_roster_by_query(team_frag, rosters)
        if matched is None:
            return []
        tp = next((t for t in ledger if t.roster_id == matched.roster_id), None)
        if tp is None:
            return []
        owned = [pk for pk in tp.picks if pk.season == season_str]
        if slot_pair is not None:
            hit = _resolve_slot_owner(slot_pair, all_season_picks, rosters_by_id, outlook_order, outlooks)
            if hit is not None and any((pk.round, pk.original_roster_id) == hit for pk in owned):
                return [hit]
            return []
        if parsed_round is not None:
            owned = [pk for pk in owned if pk.round == parsed_round]
        if parsed_tier is not None:
            filtered: List[FuturePick] = []
            for pk in owned:
                rnd_pool = [p for p in all_season_picks if p.round == pk.round]
                if any(p.tier is not None for p in rnd_pool):
                    if pk.tier == parsed_tier:
                        filtered.append(pk)
                else:
                    inferred = _inferred_tiers_for_round(rnd_pool, rosters_by_id, outlook_order)
                    if inferred.get(pk.original_roster_id) == parsed_tier:
                        filtered.append(pk)
            owned = filtered
        ordered_owned = _order_picks(owned, rosters_by_id, outlook_order)
        return list(dict.fromkeys((pk.round, pk.original_roster_id) for pk in ordered_owned))

    if parsed_round is None and parsed_tier is None:
        return []

    candidates = list(all_season_picks)
    if parsed_round is not None:
        candidates = [pk for pk in candidates if pk.round == parsed_round]
    if parsed_tier is not None:
        filtered = []
        rounds_present = sorted({pk.round for pk in candidates})
        for rnd in rounds_present:
            rnd_pool = [pk for pk in all_season_picks if pk.round == rnd]
            use_explicit = any(pk.tier is not None for pk in rnd_pool)
            inferred = (
                {}
                if use_explicit
                else _inferred_tiers_for_round(rnd_pool, rosters_by_id, outlook_order)
            )
            for pk in candidates:
                if pk.round != rnd:
                    continue
                eff_tier = pk.tier if use_explicit else inferred.get(pk.original_roster_id)
                if eff_tier == parsed_tier:
                    filtered.append(pk)
        candidates = filtered

    ordered = _order_picks(candidates, rosters_by_id, outlook_order)
    return list(dict.fromkeys((pk.round, pk.original_roster_id) for pk in ordered))


_ORDINAL_ROUNDS = {1: "1st", 2: "2nd", 3: "3rd"}


def ordinal_round(rnd: int) -> str:
    return _ORDINAL_ROUNDS.get(rnd, f"{rnd}th")


def pick_label(season: Any, rnd: int, tier: Optional[str] = None) -> str:
    """`2027 1st`, or `2027 1st (Early)` with a tier: the form ValueBook resolves."""
    base = f"{season} {ordinal_round(rnd)}"
    return f"{base} ({tier.capitalize()})" if tier else base


def team_pick_matches(
    tp: Optional[TeamPicks],
    year: Any,
    rnd: int,
    tier: Optional[str],
    ranks: Dict[int, Optional[int]],
    round1_ranks: Optional[Dict[int, Optional[int]]],
    num_teams: int,
) -> Tuple[List[FuturePick], Dict[int, Optional[int]]]:
    """A team's owned picks for `year`/`rnd` (and `tier`), best first, plus the rank
    map that tiers them. Shared by `ff trade` and `ff ask` team-prefixed picks."""
    eff = round1_ranks if (rnd == 1 and round1_ranks is not None) else ranks
    matches = [pk for pk in (tp.picks if tp is not None else []) if str(pk.season) == str(year) and pk.round == rnd]
    if tier is not None:
        matches = [pk for pk in matches
                   if (pk.tier or pick_tier(eff.get(pk.original_roster_id), num_teams)) == tier]
    matches.sort(key=lambda pk: (-pk.value, -(eff.get(pk.original_roster_id) or 0), pk.original_roster_id))
    return matches, eff


def chosen_pick_label(
    pk: FuturePick, eff_ranks: Dict[int, Optional[int]], num_teams: int, secondary_map: Any,
) -> Tuple[str, Optional[str]]:
    """(label, tier) for a resolved pick; tiers it only when the secondary market prices tiers."""
    has_tiers = isinstance(secondary_map, dict) and f"{pk.season} {pk.round} early" in secondary_map
    tier = pk.tier or (pick_tier(eff_ranks.get(pk.original_roster_id), num_teams) if has_tiers else None)
    return pick_label(pk.season, pk.round, tier), tier
