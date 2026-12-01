from __future__ import annotations

import json

import pytest

from ff.contracts import Prospect, ProspectSnapshot
from ff.prospects.importer import parse_board_file
from ff.prospects.store import ProspectStore


def test_store_targets_and_snapshot_dedup(ff_home):
    store = ProspectStore(2027)
    board = [
        Prospect(
            prospect_key="jeremiah smith",
            name="Jeremiah Smith",
            position="WR",
            draft_year=2027,
            source="espn",
            source_label="ESPN",
        )
    ]
    t = store.upsert_target("jeremiah", priority="must", my_rank=1, note="WR1", board=board)
    assert t.prospect_key == "jeremiah smith"
    assert t.position == "WR"

    sleeper = store.upsert_target("Sleepy Back", priority="watch", position="RB", board=board)
    assert sleeper.prospect_key == "sleepy back"
    assert len(store.load_targets()) == 2

    # Fresh store instance reads persisted state from FF_HOME/prospects/2027
    reloaded = ProspectStore(2027)
    assert [x.prospect_key for x in reloaded.load_targets()] == [
        "jeremiah smith",
        "sleepy back",
    ]

    assert store.remove_target("sleepy back") is True
    assert store.remove_target("nonexistent player") is False
    assert len(reloaded.load_targets()) == 1

    s1 = ProspectSnapshot(
        date="2026-12-01",
        source="espn",
        source_label="ESPN",
        format_key="sf-ppr",
        ranks={"jeremiah smith": 1},
    )
    s2 = ProspectSnapshot(
        date="2026-12-01",
        source="espn",
        source_label="ESPN",
        format_key="sf-ppr",
        ranks={"jeremiah smith": 2},
    )
    s3 = ProspectSnapshot(
        date="2026-12-02",
        source="espn",
        source_label="ESPN",
        format_key="sf-ppr",
        ranks={"jeremiah smith": 1},
    )
    store.record_snapshot(s1)
    store.record_snapshot(s2)
    store.record_snapshot(s3)
    snaps = reloaded.load_snapshots()
    assert len(snaps) == 2
    assert snaps[0].ranks["jeremiah smith"] == 2
    assert snaps[1].date == "2026-12-02"


def test_store_upsert_updates_existing_and_validates_name(ff_home):
    store = ProspectStore(2027)
    store.upsert_target("Ryan Williams", priority="watch", position="WR", my_rank=4, note="early")
    updated = store.upsert_target("Ryan Williams", priority="must", my_rank=2, note="WR2")
    targets = store.load_targets()
    assert len(targets) == 1
    assert updated.priority == "must"
    assert targets[0].my_rank == 2
    assert targets[0].position == "WR"
    assert targets[0].note == "WR2"

    with pytest.raises(ValueError):
        store.upsert_target("   ")


def test_store_imported_board_lifecycle(ff_home):
    store = ProspectStore(2027)
    assert store.load_imported_board() is None
    assert store.clear_imported_board() is False

    prospects = [
        Prospect(
            prospect_key="jeremiah smith",
            name="Jeremiah Smith",
            position="WR",
            draft_year=2027,
            imported_rank=1,
            source="import",
            source_label="Custom",
        )
    ]
    path = store.save_imported_board("Custom", prospects)
    assert path.exists()

    loaded = ProspectStore(2027).load_imported_board()
    assert loaded is not None
    label, items = loaded
    assert label == "Custom"
    assert len(items) == 1
    assert items[0].prospect_key == "jeremiah smith"

    assert store.clear_imported_board() is True
    assert store.clear_imported_board() is False
    assert store.load_imported_board() is None


def test_importer_csv_bom_invalid_positions_and_duplicates(tmp_path):
    csv_file = tmp_path / "board.csv"
    csv_file.write_text(
        "\ufeffRank, Player , Pos, College\n"
        "1, Jeremiah Smith , WR, Ohio State\n"
        "2, Abdul Carter, EDGE, Penn State\n"
        "3, Jeremiah Smith, WR, OSU\n"
        "4, Jadan Baugh, RB, Florida\n",
        encoding="utf-8",
    )
    prospects, skipped = parse_board_file(csv_file, 2027, label="MyBoard")
    assert skipped == 1
    assert [p.prospect_key for p in prospects] == ["jeremiah smith", "jadan baugh"]
    assert prospects[0].imported_rank == 1
    assert prospects[0].source_label == "MyBoard"
    assert prospects[0].college == "Ohio State"

    # Duplicate appearing with a better rank later still wins
    csv_reverse = tmp_path / "reverse.csv"
    csv_reverse.write_text(
        "overall_rank,playername,position,school\n"
        "5,Jeremiah Smith Jr.,WR,OSU\n"
        "2,Jeremiah Smith,WR,Ohio State\n"
        " , ,WR,\n",
        encoding="utf-8",
    )
    rev_prospects, rev_skipped = parse_board_file(csv_reverse, 2027)
    assert rev_skipped == 1
    assert len(rev_prospects) == 1
    assert rev_prospects[0].imported_rank == 2
    assert rev_prospects[0].source_label == "reverse"


def test_importer_json_list_and_dict(tmp_path):
    list_file = tmp_path / "list_board.json"
    list_file.write_text(
        json.dumps(
            [
                {"rk": 1, "name": "Arch Manning", "pos": "QB", "college": "Texas", "tier": 1, "value": 8500},
                {"rk": 2, "name": "Caleb Downs", "pos": "S", "college": "Ohio State"},
                {"rk": 3, "name": "Ryan Williams", "pos": "WR", "school": "Alabama", "note": "explosive"},
            ]
        ),
        encoding="utf-8",
    )
    prospects, skipped = parse_board_file(list_file, 2027, label="JSONList")
    assert skipped == 1
    assert [p.prospect_key for p in prospects] == ["arch manning", "ryan williams"]
    assert prospects[0].market_value == 8500
    assert prospects[0].tier == 1
    assert prospects[0].source == "import"
    assert prospects[0].source_label == "JSONList"

    dict_file = tmp_path / "dict_board.json"
    dict_file.write_text(
        json.dumps(
            {
                "players": [
                    {"rank": 1, "player": "Jeremiah Smith", "position": "WR", "tier": 1},
                    {"rank": 2, "player": "", "position": "RB"},
                    {"rank": 3, "player": "Bryce Underwood", "position": "QB", "college": "Michigan"},
                ]
            }
        ),
        encoding="utf-8",
    )
    dict_prospects, dict_skipped = parse_board_file(dict_file, 2027, label="JSONDict")
    assert dict_skipped == 1
    assert [p.prospect_key for p in dict_prospects] == ["jeremiah smith", "bryce underwood"]
    assert dict_prospects[1].college == "Michigan"
