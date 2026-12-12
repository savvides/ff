"""Regression tests for audit-2 group C fixes (offers, class targets, KTC parsing)."""

from __future__ import annotations

import pytest
from test_class_cli import class_env, runner  # noqa: F401  (class_env is a fixture)

from ff.contracts import Format
from ff.values.ktc import KtcClient


def test_ktc_infinite_value_skips_only_that_row(tmp_path):
    # json.dumps writes Infinity, which json.loads accepts; int(round(inf)) raises OverflowError.
    pool_file = tmp_path / "ktc.json"
    pool_file.write_text(
        '[{"playerName": "Bad Row", "position": "WR", "sleeper_id": "1", "superflexValues": {"value": Infinity}},'
        ' {"playerName": "Good Row", "position": "WR", "sleeper_id": "2", "superflexValues": {"value": 5000}}]',
        encoding="utf-8",
    )
    snap = KtcClient(file_path=pool_file).fetch_snapshot(Format(superflex=True))
    assert snap.values["2"] == 5000 and "1" not in snap.values


def test_offers_lineup_keeps_my_starter_unpriced_in_secondary_market(
    monkeypatch, capsys, league, rosters_raw, users_raw, players_meta, traded_picks, trending, book,
):
    from test_find_offers import _stub_offers_env

    from ff import offers as find_offers
    from ff.values import ValueBook

    # Roster 1 owns Chase (7564) and Gibbs (9221); DP prices Chase but not Gibbs.
    dp_map = {"7564": 9000, "8138": 8900}
    dp_book = ValueBook(
        [a.model_copy(update={"secondary_value": dp_map.get(a.id)}) for a in book.assets],
        secondary_map=dp_map, secondary_source="dp", secondary_label="DynastyProcess",
    )
    _stub_offers_env(monkeypatch, league, rosters_raw, users_raw, players_meta,
                     traded_picks, trending, dp_book)
    seen = []
    monkeypatch.setattr(find_offers, "search", lambda *a, **k: seen.append(k) or [])
    assert find_offers.main(["--sell", "Ja'Marr Chase"]) == 0
    assert seen and all("9221" in {a.id for a in k["my_players"]} for k in seen)


@pytest.mark.usefixtures("class_env")
def test_class_target_rank_only_update_keeps_tag():
    from ff.cli import app

    assert runner.invoke(app, ["class", "target", "add", "Jeremiah", "--tag", "must"]).exit_code == 0
    res = runner.invoke(app, ["class", "target", "add", "Jeremiah", "--rank", "2"])
    assert res.exit_code == 0, res.output
    assert "must" in res.output and "MyRk #2" in res.output


@pytest.mark.usefixtures("class_env")
def test_class_pick_tiers_round1_like_ff_picks_before_week1(monkeypatch):
    import ff.class_cli as class_cli_mod
    import ff.cli as cli_mod
    from ff.cli import app
    from ff.contracts import DraftOrderRules
    from ff.core.config import load_config, save_config

    cfg = load_config()
    cfg.draft_order = DraftOrderRules(
        round1_mode="toilet_bowl_lottery", lottery_weights=[20, 10], toilet_bowl_advances="winner",
    )
    save_config(cfg)
    monkeypatch.setattr(cli_mod, "_season_schedule_data", lambda *a, **k: ({}, [], 4, False))
    seen = []
    orig = class_cli_mod.pick_ledger
    monkeypatch.setattr(class_cli_mod, "pick_ledger",
                        lambda *a, **k: seen.append(k.get("round1_ranks")) or orig(*a, **k))
    res = runner.invoke(app, ["class", "pick", "2027 1st", "--sims", "20"])
    assert res.exit_code == 0, res.output
    # Pre-week-1, finish_ranks_by_round gives no R1 ranks, so R1 tiers by power rank as in `ff picks`.
    assert seen == [None]
