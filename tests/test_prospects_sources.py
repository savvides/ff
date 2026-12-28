from __future__ import annotations

import json

import pytest
import requests
import responses

from ff.contracts import Asset, Format, Prospect, ProspectSnapshot
from ff.prospects.client import ProspectClient, RawProspectBundle
from ff.prospects.espn import ESPN_DRAFT_BASE, EspnDraftClient
from ff.prospects.importer import parse_board_file
from ff.prospects.market import extract_market_rookies
from ff.prospects.store import ProspectStore
from ff.values import ValueBook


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


@responses.activate
def test_espn_pagination_filters_offense_and_survives_broken_ref(ff_home):
    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    wr_ref = "http://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/101"
    edge_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/102"
    qb_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/103"
    broken_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/104"

    pos_wr = "http://sports.core.api.espn.com/v2/sports/football/leagues/nfl/positions/1"
    pos_edge = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/positions/32"
    pos_qb = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/positions/8"
    college_osu = "http://sports.core.api.espn.com/v2/sports/football/leagues/college-football/teams/194"

    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        json={
            "count": 4,
            "pageIndex": 1,
            "pageSize": 100,
            "pageCount": 2,
            "items": [{"$ref": wr_ref}, {"$ref": edge_ref}],
        },
        status=200,
    )
    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=2",
        json={
            "count": 4,
            "pageIndex": 2,
            "pageSize": 100,
            "pageCount": 2,
            "items": [{"$ref": qb_ref}, {"$ref": broken_ref}],
        },
        status=200,
    )

    responses.add(
        responses.GET,
        wr_ref.replace("http://", "https://"),
        json={
            "id": "101",
            "fullName": "Jeremiah Smith",
            "displayHeight": "6' 3\"",
            "displayWeight": "215 lbs",
            "position": {"$ref": pos_wr},
            "college": {"$ref": college_osu},
            "attributes": [
                {"name": "overall", "abbreviation": "OVR RK", "displayValue": "1", "value": 1.0},
                {"name": "position", "abbreviation": "POS RK", "displayValue": "1", "value": 1.0},
                {"name": "grade", "abbreviation": "GRADE", "displayValue": "95", "value": 95.0},
            ],
        },
        status=200,
    )
    responses.add(
        responses.GET,
        edge_ref,
        json={
            "id": "102",
            "fullName": "Colin Simmons",
            "position": {"$ref": pos_edge},
            "attributes": [
                {"name": "overall", "abbreviation": "OVR RK", "displayValue": "2", "value": 2.0},
                {"name": "position", "abbreviation": "POS RK", "displayValue": "1", "value": 1.0},
            ],
        },
        status=200,
    )
    responses.add(
        responses.GET,
        qb_ref,
        json={
            "id": "103",
            "fullName": "Arch Manning",
            "position": {"$ref": pos_qb},
            "attributes": [
                {"name": "overall", "abbreviation": "OVR RK", "displayValue": "4", "value": 4.0},
                {"name": "position", "abbreviation": "POS RK", "displayValue": "1", "value": 1.0},
            ],
        },
        status=200,
    )
    responses.add(responses.GET, broken_ref, status=500)

    responses.add(
        responses.GET,
        pos_wr.replace("http://", "https://"),
        json={"id": "1", "abbreviation": "WR", "displayName": "Wide Receiver"},
        status=200,
    )
    responses.add(
        responses.GET,
        pos_edge,
        json={"id": "32", "abbreviation": "EDGE", "displayName": "Edge Rusher"},
        status=200,
    )
    responses.add(
        responses.GET,
        pos_qb,
        json={"id": "8", "abbreviation": "QB", "displayName": "Quarterback"},
        status=200,
    )
    responses.add(
        responses.GET,
        college_osu.replace("http://", "https://"),
        json={"id": "194", "location": "Ohio State", "name": "Buckeyes", "shortDisplayName": "Ohio State"},
        status=200,
    )

    prospects = EspnDraftClient().fetch_prospects(2027, retries=False)
    assert [p.prospect_key for p in prospects] == ["jeremiah smith", "arch manning"]

    wr, qb = prospects
    assert wr.espn_id == "101"
    assert wr.position == "WR"
    assert wr.college == "Ohio State"
    assert wr.height == "6' 3\""
    assert wr.weight == "215 lbs"
    assert wr.nfl_overall_rank == 1
    assert wr.nfl_pos_rank == 1
    assert wr.nfl_grade == 95.0
    assert wr.source == "espn"
    assert wr.source_label == "ESPN"

    assert qb.espn_id == "103"
    assert qb.position == "QB"
    assert qb.nfl_overall_rank == 4
    assert qb.nfl_pos_rank == 1
    assert qb.college is None


@responses.activate
def test_espn_drafted_pick_ref_caching_and_broken_college(ff_home):
    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    a1_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/201"
    a2_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/202"
    pos_wr = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/positions/1"
    college_bama = "https://sports.core.api.espn.com/v2/sports/football/leagues/college-football/teams/333"
    college_broken = "https://sports.core.api.espn.com/v2/sports/football/leagues/college-football/teams/999"
    pick_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/rounds/1/picks/5"
    team_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/teams/5"

    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        json={"count": 2, "pageIndex": 1, "pageCount": 1, "items": [{"$ref": a1_ref}, {"$ref": a2_ref}]},
        status=200,
    )
    responses.add(
        responses.GET,
        a1_ref,
        json={
            "id": "201",
            "fullName": "Ryan Williams",
            "position": {"$ref": pos_wr},
            "college": {"$ref": college_bama},
            "pick": {"$ref": pick_ref},
            "attributes": [
                {"abbreviation": "OVR RK", "displayValue": "5", "value": 5.0},
                {"abbreviation": "POS RK", "displayValue": "2", "value": 2.0},
            ],
        },
        status=200,
    )
    responses.add(
        responses.GET,
        a2_ref,
        json={
            "id": "202",
            "fullName": "Cam Coleman",
            "position": {"$ref": pos_wr},
            "college": {"$ref": college_broken},
            "attributes": [
                {"abbreviation": "OVR RK", "displayValue": "--", "value": 0.0},
            ],
        },
        status=200,
    )
    responses.add(responses.GET, pos_wr, json={"abbreviation": "WR"}, status=200)
    responses.add(responses.GET, college_bama, json={"location": "Alabama", "name": "Crimson Tide"}, status=200)
    responses.add(responses.GET, college_broken, status=404)
    responses.add(
        responses.GET,
        pick_ref,
        json={"round": 1, "pick": 5, "overall": 5, "team": {"$ref": team_ref}},
        status=200,
    )
    responses.add(responses.GET, team_ref, json={"abbreviation": "CLE"}, status=200)

    prospects = EspnDraftClient().fetch_prospects(2027, retries=False)
    assert [p.prospect_key for p in prospects] == ["ryan williams", "cam coleman"]
    assert prospects[0].nfl_draft_round == 1
    assert prospects[0].nfl_draft_pick == 5
    assert prospects[0].nfl_team == "CLE"
    assert prospects[0].college == "Alabama"
    assert prospects[1].college is None
    assert prospects[1].nfl_overall_rank is None

    # Position $ref was shared by both WRs and cached in-memory for the call.
    pos_calls = [c for c in responses.calls if c.request.url == pos_wr]
    assert len(pos_calls) == 1


def test_extract_market_rookies_threshold_and_dp_join():
    # Fewer than 10 rookies still returns the detected list (caller checks >= 10).
    book = ValueBook(
        [
            Asset(id="9001", name="Jeremiah Smith", position="WR", value=7200, secondary_value=7000),
            Asset(id="9002", name="Prior Rookie", position="RB", value=5100),
            Asset(id="9003", name="Ryan Williams", position="WR", value=5800),
        ]
    )
    players_meta = {
        "9001": {
            "full_name": "Jeremiah Smith",
            "position": "WR",
            "years_exp": 0,
            "college": "Ohio State",
            "metadata": {"rookie_year": "2027"},
        },
        "9002": {
            "full_name": "Prior Rookie",
            "position": "RB",
            "years_exp": 0,
            "metadata": {"rookie_year": "2026"},
        },
    }
    dp_csv = (
        '"player","pos","team","age","draft_year","ecr_1qb","ecr_2qb","ecr_pos","value_1qb","value_2qb","scrape_date","fp_id"\n'
        '"Jeremiah Smith","WR","CIN",21.2,2027,8.0,10.0,4.0,6900,6800,"2027-05-01","101"\n'
        '"Ryan Williams","WR","BUF",20.4,2027,18.0,22.0,9.0,5500,5400,"2027-05-01","102"\n'
        '"Jadan Baugh","RB","KC",21.5,2027,35.0,40.0,15.0,3200,3100,"2027-05-01","103"\n'
        '"2027 1st","PICK",,, ,40.0,30.0,,3000,3200,"2027-05-01",\n'
        '"Old Vet","QB","DAL",29.0,2020,25.0,12.0,10.0,1200,2600,"2027-05-01","104"\n'
    )

    rookies = extract_market_rookies(
        2027, book, players_meta, dp_csv_text=dp_csv, fmt=Format(superflex=True)
    )
    assert len(rookies) == 3
    assert len(rookies) < 10
    assert [p.prospect_key for p in rookies] == ["jeremiah smith", "ryan williams", "jadan baugh"]

    smith, williams, baugh = rookies
    assert smith.source == "market"
    assert smith.market_value == 7200
    assert smith.secondary_value == 7000
    assert smith.sleeper_id == "9001"
    assert smith.college == "Ohio State"
    assert smith.nfl_team == "CIN"

    # Ryan Williams came from DP join + book ValueBook without needing Sleeper meta
    assert williams.market_value == 5800
    assert williams.secondary_value == 5400

    # Jadan Baugh came strictly from DP CSV
    assert baugh.market_value == 3100
    assert baugh.secondary_value == 3100
    assert baugh.nfl_team == "KC"

    # 1QB format picks value_1qb from DP when not in ValueBook
    rookies_1qb = extract_market_rookies(
        2027, None, None, dp_csv_text=dp_csv, fmt=Format(superflex=False)
    )
    assert [p.market_value for p in rookies_1qb] == [6900, 5500, 3200]


@responses.activate
def test_prospect_client_offline_warning(ff_home):
    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        body=requests.exceptions.ConnectionError("network unreachable"),
    )

    store = ProspectStore(2027)
    bundle = ProspectClient(store=store).fetch_raw(2027, retries=False)
    assert isinstance(bundle, RawProspectBundle)
    assert bundle.espn_raw == []
    assert bundle.market_raw == []
    assert bundle.import_raw == []
    assert len(bundle.warnings) == 1
    assert "espn" in bundle.warnings[0].lower()

    # Imported board still loads even when ESPN is offline.
    store.save_imported_board(
        "MyBoard",
        [
            Prospect(
                prospect_key="jeremiah smith",
                name="Jeremiah Smith",
                position="WR",
                draft_year=2027,
                imported_rank=1,
                source="import",
                source_label="MyBoard",
            )
        ],
    )
    bundle_with_import = ProspectClient(store=store).fetch_raw(2027, retries=False)
    assert bundle_with_import.espn_raw == []
    assert bundle_with_import.import_label == "MyBoard"
    assert [p.prospect_key for p in bundle_with_import.import_raw] == ["jeremiah smith"]
    assert len(bundle_with_import.warnings) == 1


@responses.activate
def test_prospect_client_source_modes_and_max_athletes(ff_home):
    import ff.prospects as prospects_pkg

    assert set(prospects_pkg.__all__) == {
        "EspnDraftClient",
        "ProspectClient",
        "ProspectStore",
        "RawProspectBundle",
        "extract_market_rookies",
        "parse_board_file",
    }

    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    a1_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/301"
    a2_ref = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/302"
    pos_wr = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/positions/1"

    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        json={"count": 2, "pageIndex": 1, "pageCount": 1, "items": [{"$ref": a1_ref}, {"$ref": a2_ref}]},
        status=200,
    )
    responses.add(
        responses.GET,
        a1_ref,
        json={"id": "301", "fullName": "Jeremiah Smith", "position": {"$ref": pos_wr}},
        status=200,
    )
    responses.add(responses.GET, pos_wr, json={"abbreviation": "WR"}, status=200)

    # max_athletes=1 truncates before fetching a2_ref
    capped = EspnDraftClient().fetch_prospects(2027, retries=False, max_athletes=1)
    assert [p.prospect_key for p in capped] == ["jeremiah smith"]

    store = ProspectStore(2027)
    store.save_imported_board(
        "FullMeta",
        [
            Prospect(
                prospect_key="jeremiah smith",
                name="Jeremiah Smith",
                position="WR",
                draft_year=2027,
                college="Ohio State",
                height="6' 3\"",
                weight="215 lbs",
                nfl_overall_rank=1,
                nfl_draft_pick=1,
                imported_rank=1,
                source="import",
                source_label="FullMeta",
            )
        ],
    )
    # source="import" with complete metadata skips ESPN and market detection
    imp_bundle = ProspectClient(store=store).fetch_raw(2027, source="import", retries=False)
    assert imp_bundle.import_label == "FullMeta"
    assert len(imp_bundle.import_raw) == 1
    assert imp_bundle.espn_raw == []
    assert imp_bundle.market_raw == []
    assert imp_bundle.warnings == []

    # source="espn" ignores import_raw and market_raw
    espn_bundle = ProspectClient(store=store).fetch_raw(2027, source="espn", retries=False)
    assert [p.prospect_key for p in espn_bundle.espn_raw] == ["jeremiah smith"]
    assert espn_bundle.import_raw == []
    assert espn_bundle.market_raw == []

    with pytest.raises(ValueError):
        ProspectClient(store=store).fetch_raw(2027, source="bogus")


def test_extract_market_rookies_rejects_colliding_id_and_veteran_name_collision():
    # FantasyCalc unlinked rookie uses internal id "4046", which collides with Patrick
    # Mahomes's Sleeper ID in players_meta; veteran "John Smith Jr." also shares a
    # normalized name with incoming 2027 DP rookie "John Smith".
    book = ValueBook(
        [
            Asset(id="4046", name="Arch Manning", position="QB", value=6400),
            Asset(id="555", name="John Smith Jr.", position="WR", team="DAL", value=4500),
        ]
    )
    players_meta = {
        "4046": {
            "full_name": "Patrick Mahomes",
            "position": "QB",
            "team": "KC",
            "college": "Texas Tech",
            "height": "74",
            "weight": "225",
            "years_exp": 9,
            "metadata": {"rookie_year": "2017"},
        },
        "555": {
            "full_name": "John Smith Jr.",
            "position": "WR",
            "team": "DAL",
            "college": "Texas",
            "height": "72",
            "weight": "205",
            "years_exp": 4,
            "metadata": {"rookie_year": "2023"},
        },
    }
    dp_csv = (
        '"player","pos","team","age","draft_year","ecr_1qb","ecr_2qb","ecr_pos","value_1qb","value_2qb","scrape_date","fp_id"\n'
        '"Arch Manning","QB","NO",22.0,2027,15.0,5.0,3.0,4200,6100,"2027-05-01","201"\n'
        '"John Smith","WR","FA",21.0,2027,60.0,70.0,30.0,1500,1400,"2027-05-01","202"\n'
    )

    rookies = extract_market_rookies(
        2027, book, players_meta, dp_csv_text=dp_csv, fmt=Format(superflex=True)
    )
    assert [p.prospect_key for p in rookies] == ["arch manning", "john smith"]

    arch, john = rookies
    # Arch Manning retains his own FantasyCalc market value & DP team, never Mahomes's bio/id
    assert arch.market_value == 6400
    assert arch.secondary_value == 6100
    assert arch.sleeper_id is None
    assert arch.college is None
    assert arch.height is None
    assert arch.weight is None
    assert arch.nfl_team == "NO"

    # John Smith never inherits veteran John Smith Jr.'s value, id, bio, or team
    assert john.name == "John Smith"
    assert john.market_value == 1400
    assert john.secondary_value == 1400
    assert john.sleeper_id is None
    assert john.college is None
    assert john.nfl_team is None

    # When the unlinked FC rookie DOES exist under a different Sleeper ID, fall back by name
    players_meta["994046"] = {
        "full_name": "Arch Manning",
        "position": "QB",
        "college": "Texas",
        "years_exp": 0,
        "metadata": {"rookie_year": "2027"},
    }
    rookies_linked = extract_market_rookies(
        2027, book, players_meta, dp_csv_text=None, fmt=Format(superflex=True)
    )
    assert len(rookies_linked) == 1
    assert rookies_linked[0].sleeper_id == "994046"
    assert rookies_linked[0].college == "Texas"
    assert rookies_linked[0].market_value == 6400


@responses.activate
def test_prospect_client_fetches_dp_csv_best_effort(ff_home):
    from ff.values.dp import DP_VALUES_URL

    dp_csv = (
        '"player","pos","team","age","draft_year","ecr_1qb","ecr_2qb","ecr_pos","value_1qb","value_2qb","scrape_date","fp_id"\n'
        '"Jeremiah Smith","WR","CIN",21.2,2027,8.0,10.0,4.0,6900,6800,"2027-05-01","101"\n'
    )
    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    responses.add(responses.GET, DP_VALUES_URL, body=dp_csv, status=200)
    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        json={"count": 0, "pageIndex": 1, "pageCount": 1, "items": []},
        status=200,
    )

    store = ProspectStore(2027)
    bundle = ProspectClient(store=store).fetch_raw(2027, source="market", retries=False)
    assert [p.prospect_key for p in bundle.market_raw] == ["jeremiah smith"]
    assert bundle.market_raw[0].market_value == 6800
    assert bundle.warnings == []

    # When DP fails in auto mode, no DP warning is emitted; ESPN warning remains single
    responses.replace(responses.GET, DP_VALUES_URL, status=500)
    responses.replace(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        body=requests.exceptions.ConnectionError("offline"),
    )
    auto_bundle = ProspectClient(store=store).fetch_raw(2027, source="auto", fresh=True, retries=False)
    assert len(auto_bundle.warnings) == 1
    assert "espn" in auto_bundle.warnings[0].lower()


def test_espn_extract_name_and_importer_market_edge_cases(ff_home, tmp_path):
    from ff.prospects.espn import _extract_name

    assert _extract_name({"firstName": "Jeremiah", "lastName": "Smith", "shortName": "J. Smith"}) == "Jeremiah Smith"
    assert _extract_name({"shortName": "J. Smith"}) == "J. Smith"
    assert _extract_name({"displayName": "Jeremiah Smith", "firstName": "J.", "lastName": "S."}) == "Jeremiah Smith"

    # UTF-8 BOM JSON and non-finite numeric strings/values
    bom_json = tmp_path / "bom_board.json"
    bom_json.write_text(
        "\ufeff"
        + json.dumps(
            [
                {"rank": "1", "name": "Arch Manning", "pos": "QB", "value": "NaN", "tier": "inf"},
                {"rank": float("nan"), "name": "Ryan Williams", "pos": "WR", "value": float("inf")},
            ]
        ),
        encoding="utf-8",
    )
    prospects, skipped = parse_board_file(bom_json, 2027)
    assert skipped == 0
    assert [p.prospect_key for p in prospects] == ["arch manning", "ryan williams"]
    assert prospects[0].market_value is None
    assert prospects[0].tier == 1
    assert prospects[1].imported_rank is None
    assert prospects[1].market_value is None

    dp_nonfinite = (
        '"player","pos","team","age","draft_year","ecr_1qb","ecr_2qb","ecr_pos","value_1qb","value_2qb","scrape_date","fp_id"\n'
        '"Bad Year","WR","BUF",21.0,NaN,10.0,10.0,5.0,5000,5000,"2027-05-01","1"\n'
        '"Bad Val","WR","CIN",21.0,2027,10.0,10.0,5.0,inf,NaN,"2027-05-01","2"\n'
        '"Good Rookie","RB","KC",21.0,2027,20.0,22.0,10.0,4100,4000,"2027-05-01","3"\n'
    )
    rookies = extract_market_rookies(2027, None, None, dp_csv_text=dp_nonfinite, fmt=Format(superflex=True))
    assert [r.prospect_key for r in rookies] == ["good rookie"]

    store = ProspectStore(2027)
    store.upsert_target("Arch Manning", priority="must", position="QB")
    assert store.remove_target("   ") is False
    assert len(store.load_targets()) == 1


def test_importer_and_store_raise_value_error_on_corrupt_files_and_preserve_target(ff_home, tmp_path):
    bad_json = tmp_path / "malformed.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="malformed\\.json"):
        parse_board_file(bad_json, 2027)

    store = ProspectStore(2027)
    store._targets_path.parent.mkdir(parents=True, exist_ok=True)
    store._targets_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="targets\\.json"):
        store.load_targets()
    store._targets_path.unlink()

    store._board_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="imported_board\\.json"):
        store.load_imported_board()
    store._board_path.unlink()

    valid_snap = ProspectSnapshot(
        date="2026-12-01",
        source="espn",
        source_label="ESPN",
        format_key="sf-ppr1-tep0.5-t12",
        ranks={"jeremiah smith": 1},
    )
    store._snapshots_path.write_text(
        valid_snap.model_dump_json() + "\n{bad line\n",
        encoding="utf-8",
    )
    snaps = store.load_snapshots()
    assert len(snaps) == 1
    assert snaps[0].ranks["jeremiah smith"] == 1

    # upsert_target preserves my_rank/note when omitted, and clears note when note=""
    store.upsert_target("Arch Manning", priority="target", position="QB", my_rank=2, note="QB1 upside")
    updated = store.upsert_target("Arch Manning", priority="must")
    assert updated.my_rank == 2
    assert updated.note == "QB1 upside"
    cleared = store.upsert_target("Arch Manning", priority="watch", note="")
    assert cleared.my_rank == 2
    assert cleared.note == ""


def test_espn_stale_cache_fallback_and_inner_athlete_merge(ff_home):
    prospects = [
        Prospect(
            prospect_key="jeremiah smith",
            name="Jeremiah Smith",
            position="WR",
            draft_year=2027,
            espn_id="101",
            source="espn",
            source_label="ESPN",
        )
    ]

    class FlakyEspn:
        def __init__(self) -> None:
            self.fail = False

        def fetch_prospects(self, draft_year, *, fresh=False, retries=True):
            if self.fail:
                raise requests.ConnectionError("espn down")
            return list(prospects)

    store = ProspectStore(2027)
    espn = FlakyEspn()
    client = ProspectClient(store=store, espn_client=espn)  # type: ignore[arg-type]

    first = client.fetch_raw(2027, source="espn")
    assert len(first.espn_raw) == 1
    assert store._espn_cache_path.exists()

    espn.fail = True
    fallback = client.fetch_raw(2027, source="espn")
    assert len(fallback.espn_raw) == 1
    assert fallback.espn_raw[0].prospect_key == "jeremiah smith"
    assert any("cached ESPN board" in w for w in fallback.warnings)

    store._espn_cache_path.write_text("{corrupt", encoding="utf-8")
    empty = client.fetch_raw(2027, source="espn")
    assert empty.espn_raw == []
    assert any("ESPN draft feed unavailable" in w for w in empty.warnings)

    # Outer athlete None/"" fields do not clobber inner college-football athlete bio
    with responses.RequestsMock() as rsps:
        base = ESPN_DRAFT_BASE
        rsps.add(
            responses.GET,
            f"{base}/seasons/2027/draft/athletes",
            json={"items": [{"$ref": f"{base}/athletes/outer1"}]},
            status=200,
        )
        rsps.add(
            responses.GET,
            f"{base}/athletes/outer1",
            json={
                "id": "outer1",
                "fullName": "",
                "displayHeight": None,
                "displayWeight": "",
                "athlete": {"$ref": f"{base}/college/athletes/inner1"},
                "position": {"$ref": f"{base}/positions/wr"},
            },
            status=200,
        )
        rsps.add(
            responses.GET,
            f"{base}/college/athletes/inner1",
            json={
                "fullName": "Jeremiah Smith",
                "displayHeight": "6' 3\"",
                "displayWeight": "215 lbs",
            },
            status=200,
        )
        rsps.add(
            responses.GET,
            f"{base}/positions/wr",
            json={"abbreviation": "WR"},
            status=200,
        )
        resolved = EspnDraftClient().fetch_prospects(2027, retries=False)
        assert len(resolved) == 1
        assert resolved[0].name == "Jeremiah Smith"
        assert resolved[0].height == "6' 3\""
        assert resolved[0].weight == "215 lbs"


def test_espn_normalize_ref_strict_validation():
    from ff.prospects.espn import _normalize_ref

    # Valid ESPN URLs normalize scheme/host and upgrade http -> https.
    assert (
        _normalize_ref("  http://sports.core.api.espn.com/v2/athletes/1?lang=en  ")
        == "https://sports.core.api.espn.com/v2/athletes/1?lang=en"
    )
    assert (
        _normalize_ref("HTTP://SPORTS.CORE.API.ESPN.COM:80/v2/athletes/1")
        == "https://sports.core.api.espn.com/v2/athletes/1"
    )
    assert (
        _normalize_ref("HTTPS://site.api.espn.com:443/apis/site/v2/x")
        == "https://site.api.espn.com/apis/site/v2/x"
    )

    # Custom test origin matches only exact (scheme, netloc) and does not upgrade to https.
    assert (
        _normalize_ref(
            "HTTP://127.0.0.1:18080/v2/athletes/1",
            custom_origin=("http", "127.0.0.1:18080"),
        )
        == "http://127.0.0.1:18080/v2/athletes/1"
    )
    with pytest.raises(ValueError):
        _normalize_ref(
            "HTTP://127.0.0.1:19999/internal",
            custom_origin=("http", "127.0.0.1:18080"),
        )

    bad_urls = [
        "",
        "   ",
        "/v2/sports/football/leagues/nfl/athletes/1",
        "https:///v2/athletes/1",
        "HTTP://127.0.0.1:8080/internal-ssrf-marker",
        "http://127.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "https://[::1]/internal",
        "https://evil.example/v2/athletes/1",
        "https://sports.core.api.espn.com.evil.example/v2/athletes/1",
        "https://user:pass@sports.core.api.espn.com/v2/athletes/1",
        "https://@sports.core.api.espn.com/v2/athletes/1",
        "https://sports.core.api.espn.com:8443/v2/athletes/1",
        "http://sports.core.api.espn.com:8080/v2/athletes/1",
        "https://sports.core.api.espn.com:80/v2/athletes/1",
        "file:///etc/passwd",
        "ftp://sports.core.api.espn.com/v2/athletes/1",
        "https://sports.core.api.espn.com\\@evil.example/x",
    ]
    for bad in bad_urls:
        with pytest.raises(ValueError):
            _normalize_ref(bad)


@responses.activate
def test_espn_blocks_unsafe_refs_and_redirects_without_caching(ff_home):
    from ff.core.config import cache_dir

    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    good_ref = "HTTP://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/501"
    good_ref_https = (
        "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/501"
    )
    redirect_ref = (
        "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/502"
    )
    pos_wr = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/positions/1"

    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        json={
            "count": 5,
            "pageIndex": 1,
            "pageCount": 1,
            "items": [
                {"$ref": "HTTP://127.0.0.1:9999/internal-ssrf-marker"},
                {"$ref": "http://169.254.169.254/latest/meta-data/"},
                {"$ref": "https://evil.example/attacker"},
                {"$ref": redirect_ref},
                {"$ref": good_ref},
            ],
        },
        status=200,
    )
    responses.add(
        responses.GET,
        redirect_ref,
        status=302,
        headers={"Location": "http://127.0.0.1:9999/redirect-ssrf-marker"},
    )
    responses.add(
        responses.GET,
        good_ref_https,
        json={
            "id": "501",
            "fullName": "Jeremiah Smith",
            "position": {"$ref": pos_wr},
            "college": {"$ref": "http://169.254.169.254/latest/meta-data/"},
            "pick": {"$ref": "https://evil.example/pick"},
        },
        status=200,
    )
    responses.add(responses.GET, pos_wr, json={"abbreviation": "WR"}, status=200)

    prospects = EspnDraftClient().fetch_prospects(2027, fresh=True, retries=False)
    assert [p.prospect_key for p in prospects] == ["jeremiah smith"]
    assert prospects[0].college is None
    assert prospects[0].nfl_draft_pick is None

    called_urls = [c.request.url for c in responses.calls]
    assert all("127.0.0.1" not in u for u in called_urls)
    assert all("169.254.169.254" not in u for u in called_urls)
    assert all("evil.example" not in u for u in called_urls)

    # Only the 3 legitimate ESPN responses (list, good athlete, position) were cached;
    # none of the rejected URLs or redirect targets were cached.
    from ff.core.http import _cache_file

    assert len(list(cache_dir().glob("*.json"))) == 3
    for blocked in (
        "HTTP://127.0.0.1:9999/internal-ssrf-marker",
        "http://127.0.0.1:9999/internal-ssrf-marker",
        "http://127.0.0.1:9999/redirect-ssrf-marker",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.example/attacker",
        "https://evil.example/pick",
        redirect_ref,
    ):
        assert not _cache_file(blocked, None).exists()


@responses.activate
def test_espn_rejected_position_ref_propagates_without_request_or_cache(ff_home):
    from ff.core.config import cache_dir
    from ff.core.http import _cache_file

    list_url = f"{ESPN_DRAFT_BASE}/seasons/2027/draft/athletes"
    athlete_ref = (
        "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes/601"
    )
    evil_pos = "http://127.0.0.1:8080/evil-position"
    responses.add(
        responses.GET,
        f"{list_url}?limit=100&page=1",
        json={"count": 1, "pageIndex": 1, "pageCount": 1, "items": [{"$ref": athlete_ref}]},
        status=200,
    )
    responses.add(
        responses.GET,
        athlete_ref,
        json={
            "id": "601",
            "fullName": "Jeremiah Smith",
            "position": {"$ref": evil_pos},
        },
        status=200,
    )

    with pytest.raises(ValueError, match="untrusted host"):
        EspnDraftClient().fetch_prospects(2027, fresh=True, retries=False)

    assert all("127.0.0.1" not in c.request.url for c in responses.calls)
    assert len(list(cache_dir().glob("*.json"))) == 2
    assert not _cache_file(evil_pos, None).exists()


@responses.activate
def test_espn_blocks_dns_resolution_to_non_public_ip(ff_home, monkeypatch):
    import socket

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    with pytest.raises(ValueError, match="non-public IP"):
        EspnDraftClient().fetch_prospects(2027, fresh=True, retries=False)

    assert len(responses.calls) == 0


def test_espn_local_loopback_listener_blocks_ssrf_and_302_redirect(ff_home):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from ff.core.config import cache_dir

    internal_hits = []
    espn_hits = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            internal_hits.append(self.path)
            body = json.dumps({"marker": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    target_server = HTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target_server.server_port

    class EspnHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            espn_hits.append(self.path)
            if self.path.startswith("/v2/sports/football/leagues/nfl/seasons/2027/draft/athletes"):
                payload = {
                    "pageCount": 1,
                    "count": 2,
                    "items": [
                        {"$ref": f"HTTP://127.0.0.1:{target_port}/internal-ssrf-marker"},
                        {
                            "$ref": f"http://127.0.0.1:{self.server.server_port}/redirect-to-internal"
                        },
                    ],
                }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/redirect-to-internal":
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{target_port}/redirect-ssrf-marker"
                )
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    espn_server = HTTPServer(("127.0.0.1", 0), EspnHandler)
    espn_port = espn_server.server_port

    t_target = threading.Thread(target=target_server.serve_forever, daemon=True)
    t_espn = threading.Thread(target=espn_server.serve_forever, daemon=True)
    t_target.start()
    t_espn.start()
    try:
        client = EspnDraftClient(
            base_url=f"http://127.0.0.1:{espn_port}/v2/sports/football/leagues/nfl"
        )
        prospects = client.fetch_prospects(2027, fresh=True, retries=False, max_athletes=5)
        assert prospects == []
        assert len(espn_hits) == 2
        assert internal_hits == []
        for path in cache_dir().glob("*.json"):
            text = path.read_text(encoding="utf-8")
            assert "redirect-ssrf-marker" not in text
            assert '"marker"' not in text
    finally:
        espn_server.shutdown()
        target_server.shutdown()
        espn_server.server_close()
        target_server.server_close()


