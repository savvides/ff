"""Regression tests for the repo-audit fixes (config, offers, snapshots, ESPN, news, team lookup)."""

from __future__ import annotations

import pytest
import requests

from ff.contracts import DraftOrderRules, Format, ProspectSnapshot, Roster


def test_resetup_keeps_preferences_and_same_league_draft_rules(tmp_path):
    from ff.core.config import Config, keep_saved_settings, save_config

    path = tmp_path / "config.json"
    lottery = DraftOrderRules(round1_mode="toilet_bowl_lottery")
    save_config(Config(league_id="L1", season=2026, llm_backend="ollama", window_mode="rebuild",
                       decisions_mode="off", draft_order=lottery), path)

    same = keep_saved_settings(Config(league_id="L1", season=2026, format=Format()), path)
    assert (same.llm_backend, same.window_mode, same.decisions_mode) == ("ollama", "rebuild", "off")
    assert same.draft_order == lottery

    other = keep_saved_settings(Config(league_id="L2", season=2026), path)
    assert other.llm_backend == "ollama"
    assert other.draft_order == DraftOrderRules()  # draft rules belong to the old league


def test_offers_without_config_is_a_message_not_a_traceback(capsys):
    from ff import offers

    assert offers.main(["--sell", "Anyone"]) == 1
    assert "ff setup" in capsys.readouterr().out


def _snap(day: str) -> ProspectSnapshot:
    return ProspectSnapshot(date=day, source="espn", source_label="ESPN", format_key="sf", ranks={"a": 1})


def test_recording_a_snapshot_keeps_lines_an_older_schema_wrote(tmp_path):
    from ff.prospects import ProspectStore

    store = ProspectStore(2027, root=tmp_path)
    store.record_snapshot(_snap("2026-01-01"))
    old_line = '{"date": "2025-12-01", "ranks": {"a": 3}}'  # missing fields the model now needs
    path = store._snapshots_path
    path.write_text(old_line + "\n" + path.read_text(encoding="utf-8"), encoding="utf-8")

    store.record_snapshot(_snap("2026-01-01"))  # replaces the same-key line
    store.record_snapshot(_snap("2026-01-02"))
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == old_line and len(lines) == 3


def test_failed_position_ref_propagates_instead_of_dropping_players(monkeypatch):
    from ff.prospects import espn

    def boom(*a, **k):
        raise requests.ConnectionError("position ref down")

    monkeypatch.setattr(espn, "_resolve_ref_dict", boom)
    client = espn.EspnDraftClient()
    item = {"displayName": "Some WR", "position": {"$ref": "https://x/positions/1"}}
    with pytest.raises(requests.RequestException):
        client._resolve_athlete(item, 2027, ttl=0, retries=False, ref_cache=espn._RefCache(ttl=0, retries=False))


def test_retired_namesake_does_not_make_a_star_ambiguous():
    from ff.news.client import _ambiguous_name_set

    meta = {
        "1": {"first_name": "Josh", "last_name": "Allen", "position": "QB"},
        "2": {"first_name": "Josh", "last_name": "Allen", "position": "OL"},
        "3": {"first_name": "DJ", "last_name": "Moore", "position": "WR"},
        "4": {"first_name": "DJ", "last_name": "Moore", "position": "WR"},
    }
    assert _ambiguous_name_set(meta) == {"dj moore"}


def test_team_lookup_is_shared_and_strict():
    from ff.analysis.picks import find_team
    from ff.services.llm.dispatcher import _require_roster

    rosters = [Roster(roster_id=1, team_name="Team 2 Fans", owner_id="u1"),
               Roster(roster_id=2, team_name="Bob's Squad", owner_id="u2")]
    assert find_team(rosters, "2").roster_id == 2      # roster id beats a name containing "2"
    assert find_team(rosters, "U1").roster_id == 1     # owner id
    assert find_team(rosters, "bob").roster_id == 2    # name substring
    with pytest.raises(ValueError):
        _require_roster(rosters, "nobody", {})
