"""Shared test fixtures. Gate tests are offline + deterministic: FF_HOME is
redirected to a tmp dir so nothing reads/writes the user's real config or cache.
"""

import json
from pathlib import Path

import pytest

from ff.values import ValueBook
from ff.values.client import _asset_from_entry, normalize_name, normalize_pick

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.fixture(autouse=True)
def ff_home(tmp_path, monkeypatch, request):
    monkeypatch.setenv("FF_HOME", str(tmp_path / ".ff"))
    if "live" not in request.keywords:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("FF_DECISIONS", raising=False)
    return tmp_path


@pytest.fixture(autouse=True)
def verified_calculators(monkeypatch):
    """`ff trade` checks the calculator sites' live code for drift; the gate stays
    offline, so CLI runs treat the ported math as verified. Tests of the check
    itself exercise ff.values.calculators_live directly with mocked HTTP."""
    monkeypatch.setattr("ff.cli.check_calculators", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def offline_news_review(monkeypatch):
    """Keep existing offline CLI/dispatcher tests network-free; news integration tests
    explicitly restore `review_players` and mock HTTP with `responses`."""
    from datetime import datetime, timezone
    from ff.contracts import NewsReview

    def _stub_review(player_ids, players_meta, decision, **kwargs):
        return NewsReview(
            decision=decision,
            as_of=datetime(2026, 11, 24, tzinfo=timezone.utc),
            briefs=[],
            degraded_feeds=[],
            warnings=[],
        )

    for target in (
        "ff.cli.review_players",
        "ff.offers.review_players",
        "ff.services.llm.dispatcher.review_players",
    ):
        try:
            monkeypatch.setattr(target, _stub_review, raising=False)
        except Exception:
            pass


@pytest.fixture(autouse=True)
def offline_prospects(monkeypatch):
    """Keep existing offline CLI/dispatcher tests network-free; prospect integration tests
    explicitly restore `ProspectClient` and mock HTTP with `responses` or stub it."""
    from ff.prospects.client import RawProspectBundle

    class _OfflineProspectClient:
        def __init__(self, *args, **kwargs):
            self.store = kwargs.get("store")

        def fetch_raw(self, draft_year, *, source="auto", fresh=False, retries=True, **kwargs):
            imp_raw = []
            imp_label = None
            if self.store is not None and source in ("auto", "import"):
                loaded = self.store.load_imported_board()
                if loaded is not None:
                    imp_label, imp_raw = loaded
            return RawProspectBundle(
                import_raw=imp_raw,
                import_label=imp_label,
                warnings=[f"ESPN draft feed unavailable for {draft_year} (offline test stub)"],
            )

    for target in (
        "ff.cli.ProspectClient",
        "ff.services.llm.dispatcher.ProspectClient",
    ):
        try:
            monkeypatch.setattr(target, _OfflineProspectClient, raising=False)
        except Exception:
            pass


@pytest.fixture
def fc_entries():
    return load("fantasycalc_sf")


@pytest.fixture
def book(fc_entries):
    return ValueBook([_asset_from_entry(e) for e in fc_entries])


@pytest.fixture
def league():
    return load("league")


@pytest.fixture
def rosters_raw():
    return load("rosters")


@pytest.fixture
def users_raw():
    return load("users")


@pytest.fixture
def players_meta():
    return load("players_meta")


@pytest.fixture
def trending():
    return load("trending")


@pytest.fixture
def traded_picks():
    return load("traded_picks")


@pytest.fixture
def ktc_entries():
    return load("ktc_values")


@pytest.fixture
def dealer_entries(ktc_entries):
    return ktc_entries


@pytest.fixture
def ktc_map(ktc_entries):
    m = {}
    raw_players = ktc_entries.get("players", []) if isinstance(ktc_entries, dict) else ktc_entries
    for entry in raw_players:
        if not isinstance(entry, dict):
            continue
        sleeper_id = entry.get("sleeper_id")
        name = entry.get("playerName") or entry.get("name") or ""
        is_pick = entry.get("position") in ("PICK", "RDP") or str(sleeper_id or "").startswith("pick_")
        val_data = entry.get("superflexValues")
        raw_val = val_data.get("value") if isinstance(val_data, dict) else None
        if raw_val is None:
            raw_val = entry.get("current_value") or entry.get("value") or entry.get("base_value", 0)
        try:
            val = int(round(float(raw_val))) if raw_val is not None else 0
        except (ValueError, TypeError):
            continue

        if is_pick:
            norm_pk = normalize_pick(str(name)) if name else None
            if norm_pk:
                m[norm_pk] = val
            if sleeper_id:
                m[str(sleeper_id)] = val
        else:
            norm = normalize_name(str(name)) if name else None
            if norm:
                m[norm] = val
            if sleeper_id is not None:
                m[str(sleeper_id)] = val
    return m


@pytest.fixture
def dealer_map(ktc_map):
    return ktc_map


@pytest.fixture
def multi_market_book(fc_entries, ktc_map):
    return ValueBook([_asset_from_entry(e, secondary_map=ktc_map) for e in fc_entries])



@pytest.fixture
def fake_clients(monkeypatch, book, multi_market_book, league, rosters_raw, users_raw, players_meta,
                 trending, traded_picks):
    class FakeSleeper:
        def state(self, sport="nfl", *, fresh=False):
            return {"season": "2026", "previous_season": "2025"}

        def user(self, u):
            return {"user_id": "userA", "username": u}

        def user_leagues(self, uid, season, sport="nfl"):
            return [league]

        def league(self, lid, *, fresh=False):
            return league

        def rosters(self, lid, *, fresh=False):
            return rosters_raw

        def league_users(self, lid):
            return users_raw

        def players(self, sport="nfl", *, fresh=False):
            return players_meta

        def trending(self, sport="nfl", kind="add", lookback_hours=24, limit=25):
            return trending

        def traded_picks(self, lid):
            return traded_picks

        def matchups(self, lid, week, *, ttl=0):
            return []

        def transactions(self, lid, week):
            return []

        def player_news(self, pid):
            return [{
                "published": 1724800000000,
                "source": "RotoWire",
                "metadata": {
                    "title": "Practicing in full",
                    "description": "Participated in all drills.",
                    "analysis": "Expected to start Sunday.",
                    "url": "https://rotowire.com/example",
                }
            }]

        def drafts(self, lid):
            return [{"draft_id": "DR1", "status": "drafting", "type": "linear",
                     "season": "2026", "settings": {"teams": 3, "rounds": 2}}]

        def draft(self, did):
            return {"draft_id": "DR1", "status": "drafting", "type": "linear",
                     "settings": {"teams": 3, "rounds": 2, "reversal_round": 0},
                     "slot_to_roster_id": {"1": 1, "2": 2, "3": 3}}

        def draft_picks(self, did):
            return [{"pick_no": 1, "round": 1, "draft_slot": 1, "roster_id": 1,
                     "player_id": "7564",
                     "metadata": {"first_name": "Ja'Marr", "last_name": "Chase",
                                  "position": "WR"}}]

        def draft_traded_picks(self, did):
            return []

    class FakeValues:
        def fetch(self, fmt, include_secondary=True, include_ktc=True, **kwargs):
            return multi_market_book if (include_secondary and include_ktc) else book

    class FakeProjections:
        def week(self, season, week, positions=None, *, fresh=False):
            return {"7564": {"rec": 8, "rec_yd": 100, "rec_td": 1},
                    "9221": {"rush_yd": 90, "rush_td": 1}}

    def fake_weekly(sc, league_id, roster, season, week, league_data, meta, candidate_meta=None):
        from datetime import datetime, timezone, timedelta
        from ff.contracts.models import WeeklyContext, WeeklyPlayer
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        context = WeeklyContext(as_of=now, players={
            p: WeeklyPlayer(game_status="scheduled", kickoff=now + timedelta(days=1), source="fixture")
            for p in set(roster.player_ids) | set(candidate_meta or {})})
        return context, {**meta, **(candidate_meta or {})}

    monkeypatch.setattr("ff.cli.load_weekly", fake_weekly)
    monkeypatch.setattr("ff.cli.SleeperClient", lambda *a, **k: FakeSleeper())
    monkeypatch.setattr("ff.cli.ValuesClient", lambda *a, **k: FakeValues())
    monkeypatch.setattr("ff.cli.ProjectionsClient", lambda *a, **k: FakeProjections())
    monkeypatch.setenv("COLUMNS", "200")  # keep rich from wrapping cells

