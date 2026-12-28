"""Regression tests for the repo-audit fixes (config, offers, snapshots, ESPN, news, team lookup)."""

from __future__ import annotations

import pytest
import requests
import responses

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
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ff setup" in captured.err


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


def test_prospect_number_parsing_rejects_inf_nan_and_placeholders():
    from ff.prospects.espn import _parse_positive_int, parse_number
    from ff.prospects.importer import _parse_int

    for bad in ("inf", "-inf", "nan", float("inf"), "--", "NA", "", None, True):
        assert parse_number(bad) is None
        assert _parse_positive_int(bad) is None  # "inf" used to raise OverflowError
        assert _parse_int(bad) is None
    assert _parse_positive_int(" 12.4 ") == 12
    assert _parse_int(0, allow_zero=True) == 0


@responses.activate
def test_one_infinite_dp_row_keeps_the_rest_of_the_market():


    from ff.values.dp import DP_PLAYERIDS_URL, DP_VALUES_URL, DynastyProcessClient

    csv_text = (
        '"player","pos","value_1qb","value_2qb","fp_id"\n'
        '"Good Player","WR",100,200,""\n'
        '"Bad Row","WR",inf,inf,""\n'
    )
    responses.add(responses.GET, DP_VALUES_URL, body=csv_text, status=200)
    responses.add(responses.GET, DP_PLAYERIDS_URL, body="fantasypros_id,sleeper_id\n", status=200)
    vals = DynastyProcessClient().fetch_values(Format(superflex=True), use_cache=False)
    assert vals == {"good player": 200}


@responses.activate
def test_one_bad_decisions_answer_keeps_the_rest_of_the_batch(monkeypatch):


    from ff.contracts import NewsItem
    from ff.services.decisions import DECISIONS_URL, DecisionsClient

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    good = {"type": "choice", "choice": "routine", "confidence": 0.9}
    score = {"type": "score", "score": 0.2, "confidence": 0.9}
    answers = {
        "p0_relevant": {"type": "noul", "noul": 0.9, "confidence": 0.9},  # p0 has no event answer
        "p1_relevant": {"type": "noul", "noul": 0.9, "confidence": 0.9},
        "p1_event": good, "p1_risk": score, "p1_dynasty": score,
    }
    responses.add(responses.POST, DECISIONS_URL, json={"answers": answers}, status=200)
    item = [NewsItem(provider="rss", source="PFT", title="Practice note", published=1)]
    players = {"a": ({"full_name": "A A", "position": "WR"}, item),
               "b": ({"full_name": "B B", "position": "RB"}, item)}
    verdicts, err = DecisionsClient().classify_news(players)
    assert err is None
    assert set(verdicts) == {"b"}


def test_rss_feed_with_entity_declaration_is_rejected(monkeypatch):
    from ff.news import client as news_client

    bomb = '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>'
    monkeypatch.setattr(news_client, "get_text", lambda *a, **k: bomb)
    items, status = news_client.NewsClient().fetch_rss()
    assert items == []
    assert "entities" in str(status)


def test_fab_p75_rounds_half_up():
    from ff.analysis.fab import bid_summary

    s = bid_summary([1, 2, 3, 4, 5, 6, 7])  # index 4.5 -> 5th position, not round()'s 4
    assert s is not None and s["p75"] == 6
