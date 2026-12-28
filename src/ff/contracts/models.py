"""Shared data models - the contract between modules.

Kept deliberately small. `Asset` is the unit of value: it covers both rostered
players and draft picks, because in dynasty a trade is a basket of both.
"""

from __future__ import annotations

import math

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, model_validator


class Format(BaseModel):
    """A league's scoring/roster format - everything needed to ask FantasyCalc
    for the *right* values. Derived from Sleeper's own league settings so it is
    always correct for the user's league (never guessed)."""

    is_dynasty: bool = True
    superflex: bool = False
    num_qbs: int = 1
    num_teams: int = 12
    ppr: float = 1.0
    # Tight-end premium (Sleeper `bonus_rec_te`) and dedicated TE starting slots.
    # Both markets price TEs up in TE-premium leagues: FantasyCalc through its `tep`
    # param ('te+'/'te++'; a number like 0.5 is a 404), KTC through its TE+/TE++ tiers.
    tep: float = 0.0
    te_slots: int = 1

    def fantasycalc_tep(self) -> Optional[str]:
        """FantasyCalc's own league mapping (its `Ie()`): 2+ starting TEs or a premium
        above 1.0 is 'te++', a premium of at least 0.5 is 'te+', otherwise none."""
        if self.te_slots >= 2 or self.tep > 1:
            return "te++"
        if self.tep >= 0.5:
            return "te+"
        return None

    def ktc_tep_tier(self) -> int:
        """KTC's TEP tier (0 none, 1 TE+, 2 TE++), on FantasyCalc's cut points so both
        markets price the same league the same way."""
        return {"te+": 1, "te++": 2}.get(self.fantasycalc_tep() or "", 0)

    def fantasycalc_params(self) -> Dict[str, str]:
        """Map to FantasyCalc's /values/current query params."""
        teams = min((8, 10, 12, 14), key=lambda t: abs(t - self.num_teams))
        params = {
            "isDynasty": "true" if self.is_dynasty else "false",
            "numQbs": str(self.num_qbs),
            "numTeams": str(teams),
            "ppr": str(self.ppr),
        }
        tep = self.fantasycalc_tep()
        if tep:
            params["tep"] = tep
        return params

    def label(self) -> str:
        kind = "Dynasty" if self.is_dynasty else "Redraft"
        qb = "Superflex" if self.superflex else "1QB"
        scoring = {1.0: "PPR", 0.5: "Half-PPR", 0.0: "Standard"}.get(self.ppr, f"{self.ppr}PPR")
        tep = f" +{self.tep:g}TEP" if self.tep else ""
        return f"{self.num_teams}-team {kind} {qb} {scoring}{tep}"


# Availability fields only Sleeper's players file supplies; FantasyCalc has none
# of them, so `Asset.fill_from_meta` only ever fills blanks.
_META_FIELDS = ("injury_status", "injury_body_part", "depth_chart_order", "status")


class Asset(BaseModel):
    """A tradeable thing: a player or a draft pick, with its dynasty value."""

    id: str  # sleeper_id for players, a normalized label for picks ("2027 1st")
    name: str
    kind: str = "player"  # "player" | "pick"
    position: Optional[str] = None  # QB/RB/WR/TE for players, "PICK" for picks
    team: Optional[str] = None
    age: Optional[float] = None
    value: int = 0  # FantasyCalc dynasty value (0 if unvalued)
    secondary_value: Optional[int] = None  # Secondary market (Dynasty Dealer / KTC) dynasty value
    # secondary_value is a stand-in: KTC has no such asset, so another priced it
    # (its Mid pick for a generic one).
    secondary_approx: bool = False
    overall_rank: Optional[int] = None
    position_rank: Optional[int] = None
    trend_30day: Optional[int] = None  # 30-day value change (+/-)
    redraft_value: Optional[int] = None  # win-now value, for buy-low/sell-high
    injury_status: Optional[str] = None  # Questionable, Out, IR, Doubtful, Sus
    injury_body_part: Optional[str] = None  # Foot, Knee, Hamstring, etc.
    depth_chart_order: Optional[int] = None  # 1, 2, 3...
    status: Optional[str] = None  # Active, Injured Reserve, etc.

    @model_validator(mode="before")
    @classmethod
    def _remap_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if data.get("secondary_value") is None:
                if "ktc_value" in data and data.get("ktc_value") is not None:
                    data = dict(data)
                    data["secondary_value"] = data["ktc_value"]
                elif "dealer_value" in data and data.get("dealer_value") is not None:
                    data = dict(data)
                    data["secondary_value"] = data["dealer_value"]
        return data

    @property
    def ktc_value(self) -> Optional[int]:
        return self.secondary_value

    @ktc_value.setter
    def ktc_value(self, val: Optional[int]) -> None:
        self.secondary_value = val

    @property
    def dealer_value(self) -> Optional[int]:
        return self.secondary_value

    @dealer_value.setter
    def dealer_value(self, val: Optional[int]) -> None:
        self.secondary_value = val

    @property
    def is_pick(self) -> bool:
        return self.kind == "pick"

    def fill_from_meta(self, meta: Optional[Dict[str, Any]]) -> None:
        """Fill blank availability fields from a Sleeper players-file entry.

        The book prices players; only Sleeper knows whether they can play. Both
        `value_roster` and the trade resolver need that join, so it lives here -
        `contracts` is the one module they may both import from.
        """
        if not isinstance(meta, dict):
            return
        for field in _META_FIELDS:
            if getattr(self, field) is None:
                setattr(self, field, meta.get(field))
        if not self.team and meta.get("team"):
            self.team = meta.get("team")
        if self.depth_chart_order is None and meta.get("depth_chart_order"):
            self.depth_chart_order = meta.get("depth_chart_order")
        if self.age is None and meta.get("age"):
            self.age = meta.get("age")

    @property
    def injury_tag(self) -> str:
        """Short injury label: '[Q]', '[Q - Foot]', '[IR]', '[O]', '[D]'. Empty if healthy."""
        if self.is_pick:
            return ""
        if self.status == "Injured Reserve" or self.injury_status == "IR":
            return "[IR]"
        if not self.injury_status or self.injury_status.lower() in ("active", "healthy", "none"):
            return ""
        code = {
            "Questionable": "Q",
            "Doubtful": "D",
            "Out": "O",
            "Suspended": "SUS",
        }.get(self.injury_status, self.injury_status[:1].upper())
        if self.injury_body_part:
            return f"[{code} - {self.injury_body_part}]"
        return f"[{code}]"

    @property
    def depth_tag(self) -> str:
        """Depth chart role: 'RB1', 'WR2', 'QB1', etc."""
        if self.is_pick or not self.position or self.depth_chart_order is None:
            return ""
        return f"{self.position}{self.depth_chart_order}"

    @property
    def depth_role(self) -> str:
        """Format depth chart role (e.g. 'QB1', 'QB2', 'RB2', 'WR4', 'FA', or '-')."""
        if self.is_pick:
            return "PICK"
        if not self.team or self.team in ("FA", "None"):
            return "FA"
        if self.depth_chart_order and self.position:
            return f"{self.position}{self.depth_chart_order}"
        return self.position or "-"

    @property
    def status_label(self) -> str:
        """Combined depth & injury status string: 'RB3 [Q - Foot]' or 'WR1' or '[IR]'."""
        parts = []
        if self.depth_tag:
            parts.append(self.depth_tag)
        if self.injury_tag:
            parts.append(self.injury_tag)
        return " ".join(parts)


class DraftPickInfo(BaseModel):
    """One draft pick a roster owns - upcoming, or already used on a player."""

    pick_no: int  # overall pick number (1-indexed)
    round: int
    slot: int  # draft slot (1..teams) the pick belongs to
    used: bool = False
    player_id: Optional[str] = None  # set once used
    player_name: Optional[str] = None
    position: Optional[str] = None


class FuturePick(BaseModel):
    """One future rookie-draft pick a roster currently owns.

    Sleeper has no per-team pick endpoint: ownership is the default endowment
    (every team owns its own pick per season/round) reconciled with the league's
    `traded_picks`. `tier` records which FantasyCalc tier priced it (early/mid/
    late, from the original team's power rank), None when only the flat round
    value existed."""

    season: str
    round: int
    original_roster_id: int
    original_team: str = ""
    acquired: bool = False  # came from another team via trade
    tier: Optional[str] = None  # "early" | "mid" | "late" | None (flat round value)
    value: int = 0

    @property
    def label(self) -> str:
        n = self.round
        if 10 <= n % 100 <= 20:  # 11th-13th, not 11st/12nd/13rd
            suffix = "th"
        else:
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{self.season} {n}{suffix}"


class TeamPicks(BaseModel):
    """Every future pick one roster owns, valued - a team's draft capital."""

    roster_id: int
    team_name: str = ""
    picks: List[FuturePick] = Field(default_factory=list)

    @property
    def total_value(self) -> int:
        return sum(p.value for p in self.picks)


class Roster(BaseModel):
    """A team in the league, as Sleeper reports it (before valuation)."""

    roster_id: int
    owner_id: Optional[str] = None
    team_name: str = "Unknown"
    player_ids: List[str] = Field(default_factory=list)
    starters: List[str] = Field(default_factory=list)
    # Taxi (practice squad) and reserve (IR) are subsets of player_ids that do
    # NOT occupy an active roster slot. Empty for leagues without those pools.
    taxi: List[str] = Field(default_factory=list)
    reserve: List[str] = Field(default_factory=list)
    wins: int = 0
    losses: int = 0
    ties: int = 0
    points_for: float = 0.0
    max_pf: float = 0.0
    division: Optional[int] = None
    fab_used: int = 0  # waiver budget spent this season


class DraftOrderRules(BaseModel):
    """Per-league rookie draft-order rules for Round 1 and later rounds."""

    round1_mode: Literal["reverse_standings", "toilet_bowl_lottery"] = "reverse_standings"
    later_rounds_mode: Literal["reverse_standings"] = "reverse_standings"
    # Ball weights ordered 1st -> last place in the toilet bowl.
    lottery_weights: List[int] = Field(default_factory=lambda: [20, 17, 14, 11, 8, 5])
    toilet_bowl_advances: Literal["winner", "loser"] = "winner"

    @model_validator(mode="after")
    def _validate_lottery_weights(self) -> DraftOrderRules:
        if self.round1_mode == "toilet_bowl_lottery":
            if not self.lottery_weights or any(w <= 0 for w in self.lottery_weights):
                raise ValueError(
                    "lottery_weights must be a non-empty list of positive integers "
                    "when round1_mode is 'toilet_bowl_lottery'"
                )
        return self


class StandingProjection(BaseModel):
    """One team's simulated rest-of-season outlook."""

    roster_id: int
    team_name: str
    exp_wins: float  # expected final wins (ties count half)
    playoff_odds: float  # 0..1
    draft_slot: float  # expected pick slot in next year's rookie draft (1 = first)
    slot_odds: Dict[int, float] = Field(default_factory=dict)
    later_draft_slot: Optional[float] = None
    later_slot_odds: Dict[int, float] = Field(default_factory=dict)
    lottery_odds_101: Optional[float] = None
    title_odds: Optional[float] = None  # 0..1, wins the playoff bracket


class FabClaim(BaseModel):
    """A winning waiver bid, with the best losing bid when it was contested."""

    player_id: str
    roster_id: int
    week: int
    bid: int
    runner_up: Optional[int] = None  # highest losing bid on the same player that run
    bidders: int = 1  # teams that bid on the player in that run


class RosterValuation(BaseModel):
    """A team's roster priced out with dynasty values."""

    roster_id: int
    team_name: str
    total_value: int = 0
    starters_value: int = 0
    by_position: Dict[str, int] = Field(default_factory=dict)
    assets: List[Asset] = Field(default_factory=list)  # sorted desc by value
    unvalued: List[str] = Field(default_factory=list)  # player_ids with no value
    power_rank: Optional[int] = None  # 1 = most valuable roster in the league


class RosterSlot(BaseModel):
    """One rostered player, categorized by where they sit, with the signals a
    roster-cleanup decision needs: value, age/experience, and taxi eligibility."""

    player_id: str
    name: str
    position: Optional[str] = None
    team: Optional[str] = None
    depth_chart_order: Optional[int] = None
    age: Optional[float] = None
    years_exp: Optional[int] = None
    value: int = 0
    trend_30day: Optional[int] = None
    slot: str = "BENCH"  # START | BENCH | TAXI | IR
    taxi_eligible: bool = False
    opportunity_score: Optional[int] = None
    injury_status: Optional[str] = None  # current Sleeper designation (e.g. Out, IR, Sus)

    @property
    def depth_role(self) -> str:
        """Format depth chart role (e.g. 'QB1', 'QB2', 'RB2', 'WR4', 'FA', or '-')."""
        if not self.team or self.team in ("FA", "None"):
            return "FA"
        if self.depth_chart_order and self.position:
            return f"{self.position}{self.depth_chart_order}"
        return self.position or "-"

    @property
    def is_active(self) -> bool:
        """Occupies a starter/bench slot (so dropping it frees active room).
        Taxi and IR players do not, which is why cutting them adds no waiver room."""
        return self.slot in ("START", "BENCH")


class RosterAudit(BaseModel):
    """A roster's capacity vs its fill, plus ranked drop, IR-move, and taxi-move
    suggestions - the input to a cleanup decision. Pure, deterministic."""

    team_name: str
    starter_cap: int = 0
    bench_cap: int = 0
    taxi_cap: int = 0
    ir_cap: int = 0
    slots: List[RosterSlot] = Field(default_factory=list)  # every owned player
    # Non-starters ranked worst-first (lowest value); dropping one frees an active
    # slot only if it is_active (bench), not if it is on taxi/IR.
    drop_candidates: List[RosterSlot] = Field(default_factory=list)
    # Taxi-eligible bench players (best first) that could be stashed to free an
    # active slot WITHOUT dropping anyone; capped at the open taxi slots.
    taxi_candidates: List[RosterSlot] = Field(default_factory=list)
    # Active players the league lets onto IR (longest absence first), which frees
    # an active slot WITHOUT dropping anyone; capped at the open IR slots.
    ir_candidates: List[RosterSlot] = Field(default_factory=list)

    def _in(self, slot: str) -> List[RosterSlot]:
        return [s for s in self.slots if s.slot == slot]

    @property
    def starters(self) -> List[RosterSlot]:
        return self._in("START")

    @property
    def bench(self) -> List[RosterSlot]:
        return self._in("BENCH")

    @property
    def taxi(self) -> List[RosterSlot]:
        return self._in("TAXI")

    @property
    def ir(self) -> List[RosterSlot]:
        return self._in("IR")

    @property
    def active_count(self) -> int:
        return len(self.starters) + len(self.bench)

    @property
    def active_cap(self) -> int:
        return self.starter_cap + self.bench_cap

    @property
    def active_open(self) -> int:
        """Open active slots; negative means the roster is over the cap."""
        return self.active_cap - self.active_count

    @property
    def taxi_open(self) -> int:
        return self.taxi_cap - len(self.taxi)

    @property
    def ir_open(self) -> int:
        return self.ir_cap - len(self.ir)


class TradeSide(BaseModel):
    assets: List[Asset] = Field(default_factory=list)
    # The package adjustments the calculator sites add to this side before judging
    # (FantasyCalc's "Waiver Adjustment", KTC's "Value Adjustment"), set by
    # analysis.trade.analyze_trade. None = not computed; totals then stay raw.
    adjustment: Optional[int] = None
    secondary_adjustment: Optional[int] = None

    @property
    def total(self) -> int:
        """Raw FantasyCalc sum, before any adjustment."""
        return sum(a.value for a in self.assets)

    @property
    def adjusted_total(self) -> int:
        """What fantasycalc.com shows as this side's total."""
        return self.total + (self.adjustment or 0)

    @property
    def secondary_complete(self) -> bool:
        """Every asset has a KTC value (KTC's adjustment needs them all)."""
        return bool(self.assets) and all(a.secondary_value is not None for a in self.assets)

    @property
    def secondary_adjusted_total(self) -> Optional[int]:
        """What KTC's verdict uses for this side (clamped at 0 like the site), or None
        when any asset lacks a KTC value."""
        if not self.secondary_complete:
            return None
        return max(0, (self.secondary_total or 0) + (self.secondary_adjustment or 0))

    @property
    def secondary_total(self) -> Optional[int]:
        """Raw KTC sum (unpriced assets count 0), or None when none are priced."""
        if not any(a.secondary_value is not None for a in self.assets):
            return None
        return sum(a.secondary_value or 0 for a in self.assets)

    @property
    def ktc_total(self) -> Optional[int]:
        return self.secondary_total

    @property
    def dealer_total(self) -> Optional[int]:
        return self.secondary_total


class TradeEvaluation(BaseModel):
    """Result of analyzing a proposed trade between two sides.

    `value_*` / `secondary_value_*` are the totals each calculator site would show,
    i.e. raw sums plus the side's adjustment (see `TradeSide`); `raw_*` are the
    plain sums. side_a is the site's Team 1."""

    side_a: TradeSide
    side_b: TradeSide
    label_a: str = "Side A"
    label_b: str = "Side B"
    adjusted: bool = False  # analyze_trade applied both sites' adjustments
    is_dynasty: bool = True
    secondary_top: Optional[int] = None  # KTC's top value used for its adjustment
    secondary_hidden: bool = False  # KTC counts its adjustment but its page hides it
    secondary_source: Optional[str] = None  # "dp" | "ktc" | "none" | None
    secondary_label: str = "KTC"
    unresolved: List[str] = Field(default_factory=list)

    def effective_secondary_source(self) -> Optional[str]:
        """Active secondary market source, inferring legacy KTC when `secondary_top` is set."""
        if self.secondary_source is None and self.secondary_top is not None:
            return "ktc"
        return self.secondary_source

    @property
    def value_a(self) -> int:
        return self.side_a.adjusted_total

    @property
    def value_b(self) -> int:
        return self.side_b.adjusted_total

    @property
    def raw_value_a(self) -> int:
        return self.side_a.total

    @property
    def raw_value_b(self) -> int:
        return self.side_b.total

    @property
    def delta(self) -> int:
        """Positive => side A receives more value."""
        return self.value_a - self.value_b

    @property
    def pct_diff(self) -> float:
        """Gap as a % of the larger side (0 = even, 100 = total blowout)."""
        larger = max(self.value_a, self.value_b)
        return 0.0 if larger == 0 else abs(self.delta) / larger * 100.0

    @property
    def secondary_value_a(self) -> Optional[int]:
        return self.side_a.secondary_adjusted_total

    @property
    def secondary_value_b(self) -> Optional[int]:
        return self.side_b.secondary_adjusted_total

    @property
    def raw_secondary_value_a(self) -> Optional[int]:
        return self.side_a.secondary_total

    @property
    def raw_secondary_value_b(self) -> Optional[int]:
        return self.side_b.secondary_total

    @property
    def secondary_site_pct(self) -> Optional[float]:
        """KTC's own verdict percentage: gap as a share of BOTH sides combined."""
        if self.secondary_value_a is None or self.secondary_value_b is None:
            return None
        both = self.secondary_value_a + self.secondary_value_b
        return 0.0 if both == 0 else min(100.0, abs(self.secondary_value_a - self.secondary_value_b) / both * 100.0)

    @property
    def secondary_delta(self) -> Optional[int]:
        if self.secondary_value_a is None or self.secondary_value_b is None:
            return None
        return self.secondary_value_a - self.secondary_value_b

    @property
    def secondary_pct_diff(self) -> Optional[float]:
        if self.secondary_value_a is None or self.secondary_value_b is None:
            return None
        larger = max(self.secondary_value_a, self.secondary_value_b)
        delta = self.secondary_value_a - self.secondary_value_b
        return 0.0 if larger == 0 else abs(delta) / larger * 100.0

    @property
    def ktc_value_a(self) -> Optional[int]:
        return self.secondary_value_a

    @property
    def dealer_value_a(self) -> Optional[int]:
        return self.secondary_value_a

    @property
    def ktc_value_b(self) -> Optional[int]:
        return self.secondary_value_b

    @property
    def dealer_value_b(self) -> Optional[int]:
        return self.secondary_value_b

    @property
    def ktc_delta(self) -> Optional[int]:
        return self.secondary_delta

    @property
    def dealer_delta(self) -> Optional[int]:
        return self.secondary_delta

    @property
    def ktc_pct_diff(self) -> Optional[float]:
        return self.secondary_pct_diff

    @property
    def dealer_pct_diff(self) -> Optional[float]:
        return self.secondary_pct_diff

    def winner(self) -> str:
        if self.delta == 0:
            return "even"
        return self.label_a if self.delta > 0 else self.label_b

    def is_fair(self, threshold_pct: float = 5.0) -> bool:
        return self.pct_diff <= threshold_pct

    def secondary_is_fair(self, threshold_pct: float = 5.0) -> bool:
        """KTC's own "Fair Trade" rule: its percentage (a share of both sides),
        rounded to 0.1 the way the page rounds it, is at most `threshold_pct`
        (the page's variance slider, default 5)."""
        pct = self.secondary_site_pct
        if pct is None:
            return False
        return math.floor(10 * pct + 0.5) / 10 <= threshold_pct

    def ktc_is_fair(self, threshold_pct: float = 5.0) -> bool:
        return self.secondary_is_fair(threshold_pct)

    def dealer_is_fair(self, threshold_pct: float = 5.0) -> bool:
        return self.secondary_is_fair(threshold_pct)

    def secondary_arbitrage_label(self, threshold_pct: float = 5.0) -> Optional[str]:
        if self.secondary_delta is None or self.secondary_pct_diff is None:
            return None
        fc_fair = self.is_fair(threshold_pct)
        if self.effective_secondary_source() == "dp":
            sec_fair = self.secondary_pct_diff <= threshold_pct
        else:
            sec_fair = self.secondary_is_fair(threshold_pct)

        if fc_fair and sec_fair:
            return "Fair"

        fc_win = self.delta > 0 and not fc_fair
        fc_loss = self.delta < 0 and not fc_fair
        sec_win = self.secondary_delta > 0 and not sec_fair
        sec_loss = self.secondary_delta < 0 and not sec_fair

        if fc_win and sec_win:
            return "Consensus Win"
        if fc_loss and sec_loss:
            return "Consensus Loss"
        if fc_win and (sec_loss or sec_fair):
            return "Value Arbitrage"
        if (fc_loss or fc_fair) and sec_win:
            return "Hype Arbitrage"
        if fc_loss or sec_loss:
            return "Consensus Loss"
        return "Fair"

    def arbitrage_label(self, threshold_pct: float = 5.0) -> Optional[str]:
        return self.secondary_arbitrage_label(threshold_pct)

    def ktc_arbitrage_label(self, threshold_pct: float = 5.0) -> Optional[str]:
        return self.secondary_arbitrage_label(threshold_pct)

    def dealer_arbitrage_label(self, threshold_pct: float = 5.0) -> Optional[str]:
        return self.secondary_arbitrage_label(threshold_pct)


class OfferVerdict(BaseModel):
    """The offer rule: the gap on the site-adjusted totals is under `threshold_pct`
    of the larger side in BOTH FantasyCalc and the active secondary market (plus KTC's
    own "Fair Trade" verdict when KTC is active), unless `fc_only=True`. CANNOT_JUDGE
    lists why (missing prices, redraft, drifted site code...), so a verdict is never
    reported on numbers the sites would not show."""

    status: str  # "PASS" | "FAIL" | "CANNOT_JUDGE"
    threshold_pct: float = 10.0
    fc_pct: Optional[float] = None
    ktc_pct: Optional[float] = None
    ktc_site_pct: Optional[float] = None
    ktc_site_fair: Optional[bool] = None
    secondary_pct: Optional[float] = None
    secondary_source: Optional[str] = None
    secondary_label: str = "KTC"
    fc_only: bool = False
    reasons: List[str] = Field(default_factory=list)

    @property
    def passes(self) -> bool:
        return self.status == "PASS"

class ArbitrageMover(BaseModel):
    """An asset with valuation discrepancies across FantasyCalc and secondary market (DynastyProcess / KTC)."""

    asset: Asset
    fc_value: int = 0
    secondary_value: int = 0
    # The secondary market's view restated on FantasyCalc's scale: the FC value
    # at the asset's secondary-market rank. None means the raw values are compared.
    secondary_scaled: Optional[int] = None
    diff: int = 0  # compared_value - fc_value
    pct_diff: float = 0.0  # abs(diff) / max(fc, compared_value) * 100.0
    diff_pct: float = 0.0
    roster_id: Optional[int] = None
    team_name: Optional[str] = None
    market_bias: str = ""  # "DP" | "Dealer" | "KTC" | "FC" | "EVEN"

    @model_validator(mode="before")
    @classmethod
    def _remap_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "secondary_value" not in data or data.get("secondary_value") is None:
                if "ktc_value" in data and data.get("ktc_value") is not None:
                    data = dict(data)
                    data["secondary_value"] = data["ktc_value"]
                elif "dealer_value" in data and data.get("dealer_value") is not None:
                    data = dict(data)
                    data["secondary_value"] = data["dealer_value"]
        return data

    @property
    def ktc_value(self) -> int:
        return self.secondary_value

    @ktc_value.setter
    def ktc_value(self, val: int) -> None:
        self.secondary_value = val

    @property
    def dealer_value(self) -> int:
        return self.secondary_value

    @dealer_value.setter
    def dealer_value(self, val: int) -> None:
        self.secondary_value = val

    @property
    def compared_value(self) -> int:
        """What `diff` measures against FC: the rank-scaled value when present."""
        return self.secondary_value if self.secondary_scaled is None else self.secondary_scaled

    def model_post_init(self, __context: Any) -> None:
        if self.fc_value == 0 and self.asset.value:
            self.fc_value = self.asset.value
        if self.secondary_value == 0 and self.asset.secondary_value:
            self.secondary_value = self.asset.secondary_value
        if self.diff == 0 and (self.compared_value or self.fc_value):
            self.diff = self.compared_value - self.fc_value
        if self.pct_diff == 0.0 and (self.compared_value or self.fc_value):
            larger = max(self.fc_value, self.compared_value)
            self.pct_diff = (abs(self.diff) / larger * 100.0) if larger > 0 else 0.0
        if self.diff_pct == 0.0 and self.pct_diff != 0.0:
            self.diff_pct = self.pct_diff
        if not self.market_bias:
            if self.diff > 0:
                self.market_bias = "Dealer"
            elif self.diff < 0:
                self.market_bias = "FC"
            else:
                self.market_bias = "EVEN"


class WaiverTarget(BaseModel):
    """A trending add joined to its dynasty value and roster availability."""

    asset: Asset
    add_count: int = 0  # how many Sleeper users added in the trending window
    is_rostered: bool = False  # taken somewhere in *this* league?
    team: Optional[str] = None
    depth_chart_order: Optional[int] = None
    opportunity_score: Optional[int] = None

    @property
    def depth_role(self) -> str:
        """Format depth chart role (e.g. 'QB1', 'QB2', 'RB2', 'WR4', 'FA', or '-')."""
        team = self.team or (self.asset.team if self.asset else None)
        if not team or team in ("FA", "None"):
            return "FA"
        order = (
            self.depth_chart_order
            if self.depth_chart_order is not None
            else (self.asset.depth_chart_order if self.asset else None)
        )
        pos = self.asset.position if self.asset else None
        if order and pos:
            return f"{pos}{order}"
        return pos or "-"


class NewsImpact(BaseModel):
    """Structured weekly/decision impact derived from a player's recent news."""

    sentiment: Literal["positive", "negative", "neutral"] = "neutral"
    block_weekly: bool = False
    multiplier: float = 1.0
    reason: str = ""
    headline: str = ""
    published_date: str = "-"
    source: Literal["rules", "decisions", "none"] = "none"


class WeeklyPlayer(BaseModel):
    """Fresh weekly facts; unknown data is explicit, never a guessed healthy player."""

    kickoff: Optional[datetime] = None
    game_status: str = "unknown"  # scheduled / live / final / bye / unknown
    injury_status: Optional[str] = None
    actual: Optional[float] = None
    source: str = ""
    news_impact: Optional[NewsImpact] = None


class WeeklyContext(BaseModel):
    as_of: datetime
    players: Dict[str, WeeklyPlayer] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)
    blocked_reason: Optional[str] = None


class LineupSlot(BaseModel):
    """One starting slot (or a bench entry) with its projected player."""

    slot: str  # QB / RB / WR / TE / FLEX / SUPER_FLEX / BN ...
    player_id: Optional[str] = None
    name: str = "(empty)"
    position: Optional[str] = None
    points: float = 0.0
    points_kind: str = "projected"
    locked: bool = False
    availability: str = "unverified"
    kickoff: Optional[datetime] = None
    adjusted_points: Optional[float] = None
    news_sentiment: Optional[Literal["positive", "negative", "neutral"]] = None
    news_note: Optional[str] = None


class Lineup(BaseModel):
    """An optimal starting lineup for one week plus the leftover bench."""

    slots: List[LineupSlot] = Field(default_factory=list)
    bench: List[LineupSlot] = Field(default_factory=list)
    season: str = ""
    week: int = 0
    # Starting slots the optimizer does not support (non-laminar flexes, IDP, ...).
    # Surfaced so the lineup is never silently wrong for those leagues.
    unsupported_slots: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    as_of: Optional[datetime] = None

    @property
    def total(self) -> float:
        return round(sum(s.points for s in self.slots), 2)

    @property
    def adjusted_total(self) -> float:
        return round(
            sum(s.adjusted_points if s.adjusted_points is not None else s.points for s in self.slots),
            2,
        )


class WeeklyWaiverTarget(BaseModel):
    player_id: str
    name: str
    position: str
    projected_points: float
    lineup_gain: float
    displaced: List[str] = Field(default_factory=list)
    availability: str
    kickoff: Optional[datetime] = None
    adjusted_points: Optional[float] = None
    news_sentiment: Optional[Literal["positive", "negative", "neutral"]] = None
    news_note: Optional[str] = None


class WeeklyWaivers(BaseModel):
    baseline: Lineup
    targets: List[WeeklyWaiverTarget]
    candidates_evaluated: int
    warnings: List[str] = Field(default_factory=list)


class ComparisonOption(BaseModel):
    player_id: str
    name: str
    projected_points: float
    availability: str
    lineup: Optional[Lineup] = None
    reason: Optional[str] = None
    adjusted_points: Optional[float] = None
    news_sentiment: Optional[Literal["positive", "negative", "neutral"]] = None
    news_note: Optional[str] = None


class PlayerComparison(BaseModel):
    options: List[ComparisonOption]
    baseline: Lineup
    recommendation: str
    difference: Optional[float] = None


class PositionStanding(BaseModel):
    """Where one roster stands at a position vs the league, by startable value."""

    position: str
    mine: int = 0  # this team's startable value at the position
    median: int = 0  # league median startable value at the position

    @property
    def gap(self) -> int:
        """Positive => stronger than the median team at this position."""
        return self.mine - self.median

    @property
    def is_hole(self) -> bool:
        return self.median > 0 and self.mine < self.median


class TeamContext(BaseModel):
    """A team's competitive status and positional standing - the lens a draft
    recommendation is made through."""

    status: str = "balanced"  # "contend" | "rebuild" | "balanced"
    power_rank: Optional[int] = None  # 1 = most valuable roster in the league
    num_teams: int = 12
    standings: List[PositionStanding] = Field(default_factory=list)


class DraftFit(BaseModel):
    """One available player scored for *this* team: market value (the anchor)
    adjusted by roster-fit and win-now/rebuild horizon."""

    asset: Asset
    fit_score: float = 0.0
    market_rank: int = 0  # 1-based rank by raw dynasty value among available
    marginal_starter: int = 0  # value this player adds to the starting lineup
    upgrade_tilt: float = 0.0
    horizon_tilt: float = 0.0
    standing_tilt: float = 0.0
    why: str = ""


class NewsItem(BaseModel):
    """One headline from Sleeper's per-player news feed.

    The feed is undocumented and its `metadata` block varies by source (a real
    10-item sample carried `url` on 6 and `analysis` on 7), so every field but
    the title/description pair is optional and parsing never raises.
    """

    provider: str = "sleeper"
    published: Optional[int] = None  # epoch MILLISECONDS, as Sleeper sends it
    source: str = "?"
    title: str = "(untitled)"
    description: str = ""
    analysis: Optional[str] = None
    url: Optional[str] = None

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "NewsItem":
        from ff.core.text import sanitize_terminal_text

        raw_meta = payload.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}

        def _clean(val: Any, *, allow_newlines: bool = False) -> str:
            if not isinstance(val, str):
                return ""
            return sanitize_terminal_text(val, allow_newlines=allow_newlines).strip()

        return cls(
            provider=_clean(payload.get("provider")) or "sleeper",
            published=payload.get("published"),
            source=_clean(payload.get("source")) or "?",
            title=_clean(meta.get("title")) or "(untitled)",
            description=_clean(meta.get("description"), allow_newlines=True),
            analysis=_clean(meta.get("analysis"), allow_newlines=True) or None,
            url=_clean(meta.get("url")) or None,
        )

    @property
    def published_date(self) -> str:
        """YYYY-MM-DD, or '-' when the feed omitted a timestamp."""
        if not self.published:
            return "-"
        return datetime.fromtimestamp(self.published / 1000).strftime("%Y-%m-%d")


class NewsFlag(BaseModel):
    """Deterministic or semantic signal derived from a player's recent news."""

    code: Literal["BREAKING", "RECENT", "INJURY", "ROLE_CHANGE", "TRANSACTION", "DISCIPLINE"]
    severity: Literal["high", "medium", "info"]
    label: str
    reason: str
    headline: str
    published_date: str
    keywords: List[str] = Field(default_factory=list)
    source: Literal["rules", "decisions"] = "rules"
    confidence: Optional[float] = None
    direction: Optional[Literal["positive", "negative", "neutral"]] = None


class SemanticNewsVerdict(BaseModel):
    """Calibrated classification verdict for one player's recent news batch."""

    relevant_prob: float
    relevant_confidence: float
    primary_event: Literal[
        "routine",
        "injury_concern",
        "injury_cleared",
        "role_up",
        "role_down",
        "tx_positive",
        "tx_negative",
        "discipline",
    ]
    event_confidence: float
    availability_risk: float
    availability_confidence: float
    dynasty_impact: float
    dynasty_confidence: float
    primary_item_index: int = 0
    model: str = "gemini-decision-1"


class FeedStatus(BaseModel):
    """Health and item count for a single news provider."""

    provider: str
    ok: bool
    item_count: int = 0
    error: Optional[str] = None


class PlayerNewsBrief(BaseModel):
    """Merged, deduplicated news briefing and flags for one player."""

    player_id: str
    player_name: str
    position: Optional[str] = None
    team: Optional[str] = None
    injury_status: Optional[str] = None
    items: List[NewsItem] = Field(default_factory=list)
    flags: List[NewsFlag] = Field(default_factory=list)
    feeds: List[FeedStatus] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    impact: NewsImpact = Field(default_factory=NewsImpact)


class NewsReview(BaseModel):
    """Complete multi-source news review attached to a player decision."""

    decision: Literal["start", "trade", "drop", "waiver", "lookup"]
    as_of: datetime
    briefs: List[PlayerNewsBrief] = Field(default_factory=list)
    degraded_feeds: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    semantic_status: Optional[Literal["ok", "fallback", "disabled"]] = None
    semantic_error: Optional[str] = None


class SeasonPhase(BaseModel):
    """Current NFL seasonal liquidity regime."""

    phase: Literal[
        "in_season_early",
        "in_season_peak",
        "playoffs",
        "offseason_draft",
        "offseason_quiet",
    ]
    label: str
    liquidity_bias: str
    week: Optional[int] = None
    season_type: Optional[str] = None
    summary: str


class AssetDurationFlag(BaseModel):
    """Duration or RB option-decay diagnostic flag for a rostered player."""

    player_id: str
    name: str
    position: Optional[str] = None
    age: Optional[float] = None
    value: int = 0
    kind: Literal[
        "RB_OFFSEASON_DECAY",
        "RB_WINDOW_MISMATCH",
        "RB_CLIFF_WATCH",
        "RB_CALL_OPTION",
        "SELL_POINTS",
        "TRADEABLE_LIQUIDITY",
    ]
    severity: Literal["HIGH", "MODERATE", "INFO"]
    reason: str


class DecisionFilter(BaseModel):
    """Deterministic strategy filter verdict for trade evaluation."""

    name: str
    signal: Literal[
        "ALIGNED",
        "TAILWIND",
        "NEUTRAL",
        "CAUTION",
        "HEADWIND",
        "MISMATCH",
        "N/A",
    ]
    summary: str
    details: List[str] = Field(default_factory=list)


class ToiletBowlIncentive(BaseModel):
    """Toilet-bowl draft-lottery incentive and Round 1 vs later-round outlook."""

    active: bool
    owns_own_first: bool
    own_first_owner: Optional[str] = None
    other_non_playoff_firsts: List[str] = Field(default_factory=list)
    signal: Literal["WIN_TOILET_BOWL", "NO_OWN_FIRST", "PLAYOFF_BOUND"]
    expected_r1_slot: Optional[float] = None
    odds_101: Optional[float] = None
    expected_later_slot: Optional[float] = None
    summary: str


class TeamWindow(BaseModel):
    """A team's competitive window diagnosis, equity scores, and asset flags."""

    roster_id: int
    team_name: str
    diagnosed: Literal["CONTEND", "MIDDLE_TRAP", "REBUILD"]
    effective_target: Literal["contend", "rebuild", "middle_trap"]
    target_source: Literal["auto", "config", "override"]
    pivot_lean: Optional[Literal["PIVOT_CONTEND", "PIVOT_REBUILD"]] = None
    pivot_reason: Optional[str] = None
    win_now_score: float
    win_now_rank: int
    future_score: float
    future_rank: int
    starter_win_now_value: int
    max_pf: float = 0.0
    dynasty_player_value: int = 0
    pick_value: int = 0
    season_phase: SeasonPhase
    flags: List[AssetDurationFlag] = Field(default_factory=list)
    toilet_bowl: Optional[ToiletBowlIncentive] = None


class Prospect(BaseModel):
    """An upcoming rookie draft prospect normalized across ESPN, market, or imported boards."""

    prospect_key: str
    name: str
    position: Literal["QB", "RB", "WR", "TE"]
    draft_year: int
    espn_id: Optional[str] = None
    sleeper_id: Optional[str] = None
    college: Optional[str] = None
    height: Optional[str] = None
    weight: Optional[str] = None
    nfl_overall_rank: Optional[int] = None
    nfl_pos_rank: Optional[int] = None
    nfl_grade: Optional[float] = None
    nfl_draft_round: Optional[int] = None
    nfl_draft_pick: Optional[int] = None
    nfl_team: Optional[str] = None
    market_value: Optional[int] = None
    secondary_value: Optional[int] = None
    imported_rank: Optional[int] = None
    source: Literal["espn", "market", "import", "blended"]
    source_label: str
    class_score: float = 0.0
    class_rank: int = 0
    pos_rank: int = 0
    tier: int = 1
    expected_pick_low: int = 1
    expected_pick_high: int = 1


class ProspectTarget(BaseModel):
    """A manager's watchlist entry, priority tag, and optional personal rank override."""

    prospect_key: str
    name: str
    position: Optional[str] = None
    priority: Literal["must", "target", "watch", "fade"] = "target"
    my_rank: Optional[int] = None
    note: str = ""
    updated_at: str


class ProspectSnapshot(BaseModel):
    """A dated consensus board snapshot used to track prospect stock movement."""

    date: str
    source: str
    source_label: str
    format_key: str
    ranks: Dict[str, int]
    nfl_ranks: Dict[str, int] = Field(default_factory=dict)


class StockMove(BaseModel):
    """Rank delta for a prospect between the current board and a prior same-source snapshot."""

    prospect_key: str
    name: str
    position: str
    current_rank: int
    previous_rank: Optional[int] = None
    rank_delta: Optional[int] = None
    nfl_rank_delta: Optional[int] = None
    is_new: bool = False


class PickProspectOdds(BaseModel):
    """Simulated availability and selection odds for one prospect at a specific rookie pick."""

    prospect_key: str
    name: str
    position: str
    class_rank: int
    tier: int
    avail_pct: float
    taken_pct: float
    priority: Optional[str] = None


class PickOutlook(BaseModel):
    """Simulated draft slot range, playoff-bubble split, and likely prospects for one pick."""

    season: str
    round: int
    owner_roster_id: int
    owner_team: str
    original_roster_id: int
    original_team: str
    acquired: bool = False
    expected_slot: float
    slot_low: int
    slot_high: int
    slot_odds: Dict[int, float] = Field(default_factory=dict)
    bubble_note: Optional[str] = None
    prospects: List[PickProspectOdds] = Field(default_factory=list)


class ProspectLanding(BaseModel):
    """Simulated draft-range percentiles and most likely drafting teams for a prospect."""

    prospect_key: str
    name: str
    position: str
    class_rank: int
    p10_pick: int
    median_pick: int
    p90_pick: int
    top_teams: List[Tuple[str, float]] = Field(default_factory=list)


class MockPick(BaseModel):
    """One selection in an illustrative deterministic rookie mock draft."""

    overall_pick: int
    round: int
    slot: int
    pick_label: str
    owner_roster_id: int
    owner_team: str
    original_team: str
    acquired: bool
    prospect_key: str
    prospect_name: str
    position: str
    class_rank: int
    rationale: str


class MockDraftResult(BaseModel):
    """Complete output of a league-aware Monte Carlo rookie mock draft simulation."""

    draft_year: int
    source_label: str
    sims: int
    rounds: int
    num_teams: int
    prospect_count: int
    truncated: bool
    illustrative: List[MockPick]
    pick_outlooks: List[PickOutlook]
    landings: Dict[str, ProspectLanding]


class TargetReachability(BaseModel):
    """Reachability and trade-up guidance for a targeted prospect relative to owned picks."""

    target: ProspectTarget
    class_rank: Optional[int]
    p10_pick: Optional[int]
    median_pick: Optional[int]
    p90_pick: Optional[int]
    best_owned_pick: Optional[str]
    avail_at_best_pick: float
    recommended_slot: Optional[int]
    action: str


class DraftClassStrategy(BaseModel):
    """Team-specific draft class strategy combining window, owned picks, targets, and cliffs."""

    draft_year: int
    source_label: str
    window_label: str
    positional_holes: List[str]
    owned_picks: List[PickOutlook]
    target_reachability: List[TargetReachability]
    tier_cliffs: List[str]
