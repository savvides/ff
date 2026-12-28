"""Tests for ANSI/OSC/control-sequence sanitization across ingestion and CLI renderers."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import responses
from rich.console import Console
from typer.testing import CliRunner

from ff import offers as find_offers
from ff.cli import _render_table, app, render_news_review
from ff.contracts import (
    Asset,
    FeedStatus,
    Format,
    NewsItem,
    NewsReview,
    PlayerNewsBrief,
)
from ff.core.config import Config, save_config
from ff.core.http import _cache_file
from ff.core.text import sanitize_terminal_text
from ff.news.client import (
    ESPN_NFL_NEWS_URL,
    ESPN_PLAYER_NEWS_URL,
    RSS_FEEDS,
    SLEEPER_PLAYER_NEWS_URL,
    NewsClient,
    _str_field,
)
from ff.prospects.espn import clean_str as espn_clean_str
from ff.prospects.importer import parse_board_file
from ff.prospects.market import _clean_team as market_clean_team
from ff.prospects.store import ProspectStore
from ff.sleeper.client import BASE as SLEEPER_BASE, player_name, team_names
from ff.values.client import ValueBook, _asset_from_entry

OSC_MARKER = "\x1b]8;;https://example.invalid\x1b\\ANSI_OSC_CANARY\x1b]8;;\x1b\\"
CSI_MARKER = "\x1b[31mANSI_CSI_CANARY\x1b[0m"


# --- core helper unit tests ------------------------------------------------


def test_sanitize_strips_osc_bel_and_st_sequences():
    bel_osc = "\x1b]0;Fake Terminal Title\x07Safe Headline"
    assert sanitize_terminal_text(bel_osc) == "Safe Headline"
    assert sanitize_terminal_text(OSC_MARKER) == "ANSI_OSC_CANARY"
    assert "\x1b" not in sanitize_terminal_text(OSC_MARKER)


def test_sanitize_strips_csi_sgr_and_cursor_codes():
    payload = "\x1b[2J\x1b[1;1H\x1b[?25l" + CSI_MARKER + "\x1b[K"
    assert sanitize_terminal_text(payload) == "ANSI_CSI_CANARY"


def test_sanitize_strips_dcs_apc_pm_sos_and_single_byte_esc():
    payload = (
        "\x1bP1$r0m\x1b\\"
        "\x1b_Gpayload\x1b\\"
        "\x1b^private\x1b\\"
        "\x1bXsos\x1b\\"
        "\x1b(B\x1b7\x1bc"
        "CleanText"
        "\x1b8\x1b"
    )
    assert sanitize_terminal_text(payload) == "CleanText"


def test_sanitize_strips_c0_del_and_c1_control_bytes():
    c1_all = "".join(chr(c) for c in range(0x80, 0xA0))
    assert sanitize_terminal_text(f"A\x00\x07\x08\x0b\x0c\rB\x7f{c1_all}C") == "ABC"
    assert sanitize_terminal_text("A\x9b31mB\x9d0;title\x9cC") == "ABC"


def test_sanitize_allow_newlines_flag():
    payload = "line1\r\n\t\x1b[31mline2\x1b[0m\x00"
    assert sanitize_terminal_text(payload, allow_newlines=False) == "line1line2"
    assert sanitize_terminal_text(payload, allow_newlines=True) == "line1\n\tline2"


def test_sanitize_preserves_utf8_and_is_idempotent():
    normal = "Ja'Marr Chase — Tétairoa McMillan (WR1) • 100% ready! 🏈"
    assert sanitize_terminal_text(normal) == normal
    dirty = f"{OSC_MARKER} / {CSI_MARKER} — {normal}"
    once = sanitize_terminal_text(dirty)
    twice = sanitize_terminal_text(once)
    assert once == twice == f"ANSI_OSC_CANARY / ANSI_CSI_CANARY — {normal}"


# --- ingestion boundary tests ----------------------------------------------


def test_sleeper_team_names_and_player_name_sanitize_escape_sequences():
    users = [
        {
            "user_id": "u1",
            "display_name": f"mgr_{CSI_MARKER}",
            "metadata": {"team_name": f"Team {OSC_MARKER}"},
        },
        {
            "user_id": "u2",
            "display_name": "\x1b[31m   \x1b[0m",
            "metadata": {"team_name": "\x1b]0;spoof\x07"},
        },
    ]
    names = team_names(users)
    assert names["u1"] == "Team ANSI_OSC_CANARY (@mgr_ANSI_CSI_CANARY)"
    assert names["u2"] == "Unknown"
    assert "\x1b" not in names["u1"]

    meta = {
        "p1": {"full_name": f"Josh {CSI_MARKER} Allen"},
        "p2": {"first_name": OSC_MARKER, "last_name": "Smith"},
    }
    assert player_name("p1", meta) == "Josh ANSI_CSI_CANARY Allen"
    assert player_name("p2", meta) == "ANSI_OSC_CANARY Smith"
    assert player_name(f"raw_{CSI_MARKER}", meta) == "raw_ANSI_CSI_CANARY"


def test_news_ingestion_sanitizes_sleeper_espn_and_rss_payloads():
    item = NewsItem.from_payload(
        {
            "provider": "sleeper\x1b[31m",
            "source": f"Rotowire{OSC_MARKER}",
            "published": 1_700_000_000_000,
            "metadata": {
                "title": f"{OSC_MARKER} {CSI_MARKER}",
                "description": "Line 1\n\x1b[32mLine 2\x1b[0m",
                "analysis": "Note\x1b]0;x\x07",
                "url": "https://example.test/\x1b[31mnews\x1b[0m",
            },
        }
    )
    assert item.provider == "sleeper"
    assert item.source == "RotowireANSI_OSC_CANARY"
    assert item.title == "ANSI_OSC_CANARY ANSI_CSI_CANARY"
    assert item.description == "Line 1\nLine 2"
    assert item.analysis == "Note"
    assert item.url == "https://example.test/news"

    assert _str_field(f"  {CSI_MARKER}  ") == "ANSI_CSI_CANARY"

    rss_csi = "\x9b31mANSI_CSI_CANARY\x9b0m"
    rss_osc = "\x9d8;;https://example.invalid\x9cANSI_OSC_CANARY\x9d8;;\x9c"
    rss_xml = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<rss version='2.0'><channel><item>"
        f"<title>Josh Allen {rss_csi}</title>"
        f"<description>Practice update {rss_osc}</description>"
        "<link>https://example.test/rss</link>"
        "</item></channel></rss>"
    )
    with responses.RequestsMock() as rsps:
        for _, url in RSS_FEEDS:
            rsps.add(responses.GET, url, body=rss_xml, status=200)
        parsed, status = NewsClient().fetch_rss()
    assert status.ok
    assert parsed
    rss_item = parsed[0][0]
    assert rss_item.title == "Josh Allen ANSI_CSI_CANARY"
    assert rss_item.description == "Practice update ANSI_OSC_CANARY"
    assert "\x9b" not in rss_item.title and "\x9d" not in rss_item.description


def test_prospects_and_values_ingestion_sanitize_escape_sequences(tmp_path: Path):
    csv_path = tmp_path / "board.csv"
    csv_path.write_text(
        f"rank,name,pos,college\n1,Prospect {CSI_MARKER},WR,State {OSC_MARKER}\n",
        encoding="utf-8",
    )
    prospects, skipped = parse_board_file(csv_path, 2027, label=f"Custom {CSI_MARKER}")
    assert skipped == 0
    assert len(prospects) == 1
    assert prospects[0].name == "Prospect ANSI_CSI_CANARY"
    assert prospects[0].college == "State ANSI_OSC_CANARY"
    assert prospects[0].source_label == "Custom ANSI_CSI_CANARY"

    assert espn_clean_str(f"  {OSC_MARKER}  ") == "ANSI_OSC_CANARY"
    assert market_clean_team("\x1b[31mbuf\x1b[0m") == "BUF"

    store = ProspectStore(2027, root=tmp_path / "store")
    target = store.upsert_target(f"Rookie {CSI_MARKER}", note=f"Watch {OSC_MARKER}")
    assert target.name == "Rookie ANSI_CSI_CANARY"
    assert target.note == "Watch ANSI_OSC_CANARY"

    asset = _asset_from_entry(
        {
            "player": {
                "name": f"Player {CSI_MARKER}",
                "position": "WR",
                "maybeTeam": "BUF\x1b[0m",
                "sleeperId": "999",
            },
            "value": 5000,
        }
    )
    assert asset.name == "Player ANSI_CSI_CANARY"
    assert asset.team == "BUF"


# --- renderer defense-in-depth & CLI integration tests ---------------------


def test_render_news_review_and_render_table_strip_raw_escape_sequences():
    review = NewsReview(
        decision="lookup",
        as_of=datetime(2026, 11, 24, tzinfo=timezone.utc),
        briefs=[
            PlayerNewsBrief(
                player_id="1",
                player_name=f"Josh Allen {CSI_MARKER}",
                items=[
                    NewsItem(
                        provider="sleeper",
                        source=f"Feed {OSC_MARKER}",
                        title=f"{OSC_MARKER} and {CSI_MARKER}",
                        description=f"Details {CSI_MARKER}",
                        url="https://example.test/\x1b[31mpath\x1b[0m",
                        published=int(datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc).timestamp() * 1000),
                    )
                ],
                flags=[],
                feeds=[FeedStatus(provider="sleeper", ok=True, item_count=1)],
                warnings=[],
            )
        ],
        degraded_feeds=[f"rss{CSI_MARKER}"],
        warnings=[f"Heads up {OSC_MARKER}"],
        semantic_status="fallback",
        semantic_error=f"err {CSI_MARKER}",
    )
    c = Console(record=True, width=200, no_color=True)
    render_news_review(review, c, show_details=True)
    out = c.export_text()
    assert "ANSI_OSC_CANARY" in out
    assert "ANSI_CSI_CANARY" in out
    assert "\x1b" not in out

    c_tbl = Console(record=True, width=200, no_color=True)
    _render_table(c_tbl, f"Title {OSC_MARKER}", [f"Col {CSI_MARKER}"], [[f"Cell {OSC_MARKER}"]])
    tbl_out = c_tbl.export_text()
    assert "Title ANSI_OSC_CANARY" in tbl_out
    assert "Cell ANSI_OSC_CANARY" in tbl_out
    assert "\x1b" not in tbl_out


def test_offline_cli_news_player_strips_osc8_and_csi_from_cached_sleeper_news(monkeypatch):
    import ff.cli as cli_mod
    from ff.news import review_players as real_review_players

    monkeypatch.setattr(cli_mod, "review_players", real_review_players)
    save_config(
        Config(
            league_id="lg1",
            season=2026,
            name="Test League",
            league_name="Test League",
            format=Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0),
            username="tester",
            user_name="tester",
            user_id="u1",
        )
    )
    rec_console = Console(record=True, width=200, no_color=True)
    monkeypatch.setattr(cli_mod, "console", rec_console)

    now_ms = int(time.time() * 1000)

    def _seed_cache(url: str, payload: object, params=None) -> None:
        path = _cache_file(url, params)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    _seed_cache(
        f"{SLEEPER_BASE}/players/nfl",
        {
            "4984": {
                "full_name": "Josh Allen",
                "first_name": "Josh",
                "last_name": "Allen",
                "position": "QB",
                "team": "BUF",
                "active": True,
                "espn_id": "3918298",
            }
        },
    )
    _seed_cache(
        SLEEPER_PLAYER_NEWS_URL.format(pid="4984"),
        [
            {
                "source": "Rotowire",
                "published": now_ms,
                "metadata": {
                    "title": f"{OSC_MARKER} {CSI_MARKER}",
                    "description": "Routine practice report.",
                },
            }
        ],
    )
    _seed_cache(
        ESPN_PLAYER_NEWS_URL,
        {"feed": []},
        params={"playerId": "3918298", "limit": 10},
    )
    _seed_cache(ESPN_NFL_NEWS_URL, {"articles": []}, params={"limit": 50})
    for _, rss_url in RSS_FEEDS:
        rss_path = _cache_file(rss_url, None)
        rss_path.parent.mkdir(parents=True, exist_ok=True)
        rss_path.write_text("<rss version='2.0'><channel></channel></rss>", encoding="utf-8")

    result = CliRunner().invoke(app, ["news", "--player", "Josh Allen", "--no-semantic"])
    assert result.exit_code == 0, result.stdout
    stdout = rec_console.export_text()
    assert "ANSI_OSC_CANARY" in stdout and "ANSI_CSI_CANARY" in stdout
    assert "\x1b]8;;https://example.invalid" not in stdout
    assert "\x1b[31mANSI_CSI_CANARY" not in stdout
    assert "\x1b" not in stdout


def test_offers_cli_sanitizes_team_names_and_pick_origins(monkeypatch, capsys):
    import ff.cli as cli_mod

    fmt = Format(is_dynasty=True, superflex=True, num_qbs=2, num_teams=12, ppr=1.0)
    cfg = Config(league_id="L", season=2026, user_id="u1", format=fmt)
    league = {
        "roster_positions": ["QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "BN"],
        "scoring_settings": {"rec": 1.0},
        "total_rosters": 2,
        "settings": {"type": 2, "draft_rounds": 1},
        "season": "2026",
    }
    rosters_raw = [
        {"roster_id": 1, "owner_id": "u1", "players": ["1"], "starters": ["1"], "settings": {}},
        {"roster_id": 2, "owner_id": "u2", "players": ["2"], "starters": ["2"], "settings": {}},
    ]
    users_raw = [
        {"user_id": "u1", "display_name": "me", "metadata": {"team_name": "My Team"}},
        {
            "user_id": "u2",
            "display_name": f"rival{CSI_MARKER}",
            "metadata": {"team_name": f"Rival {OSC_MARKER}"},
        },
    ]
    players_meta = {
        "1": {"full_name": "Vet QB", "position": "QB", "age": 34},
        "2": {"full_name": f"Young WR {CSI_MARKER}", "position": "WR", "age": 23},
    }
    traded_picks = [
        {"season": "2027", "round": 1, "roster_id": 1, "owner_id": 2},
        {"season": "2027", "round": 1, "roster_id": 2, "owner_id": 1},
    ]
    assets = [
        Asset(id="1", name="Vet QB", position="QB", age=34, value=3000, secondary_value=3000),
        Asset(
            id="2",
            name=f"Young WR {CSI_MARKER}",
            position="WR",
            age=23,
            value=3000,
            secondary_value=3000,
        ),
        Asset(
            id="2027 1",
            name="2027 1st",
            kind="pick",
            position="PICK",
            value=3000,
            secondary_value=3000,
        ),
    ]
    book = ValueBook(
        assets,
        secondary_source="dp",
        secondary_label="DynastyProcess",
        secondary_map={"2027 1": 3000},
    )

    class _StubSleeper:
        def league(self, lid, fresh=False):
            return league

        def rosters(self, lid, fresh=False):
            return rosters_raw

        def league_users(self, lid):
            return users_raw

        def players(self):
            return players_meta

        def traded_picks(self, lid):
            return traded_picks

        def trending(self, kind="drop", limit=50):
            return []

        def drafts(self, lid):
            return []

        def state(self):
            return {"season": "2026", "week": 1}

    class _StubValues:
        def fetch(self, *a, **kw):
            return book

    monkeypatch.setattr(find_offers, "load_config", lambda: cfg)
    monkeypatch.setattr(find_offers, "SleeperClient", lambda: _StubSleeper())
    monkeypatch.setattr(find_offers, "ValuesClient", lambda *a, **kw: _StubValues())
    monkeypatch.setattr(find_offers, "check_calculators", lambda *a, **kw: [])
    monkeypatch.setattr(find_offers, "_season_sim", lambda *a, **kw: None)
    monkeypatch.setattr(find_offers, "_pick_window", lambda *a, **kw: (["2027"], 1))
    monkeypatch.setattr(
        find_offers,
        "review_players",
        lambda *a, **kw: NewsReview(decision="trade", as_of=datetime(2026, 11, 24, tzinfo=timezone.utc)),
    )
    monkeypatch.setattr(cli_mod, "console", Console(width=200, no_color=True))

    rc = find_offers.main(["--sell", "2027 1st", "--fc-only"])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "Rival ANSI_OSC_CANARY" in stdout
    assert "Young WR ANSI_CSI_CANARY" in stdout
    assert "from Rival ANSI_OSC_CANARY" in stdout
    assert "\x1b" not in stdout
