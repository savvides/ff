"""Offline security and regression tests for scripts/calculator_oracle.mjs.

Intercepts globalThis.fetch via Node's --import preload mechanism so tests run
completely offline and deterministically, verifying:
1. Cryptographic SHA-256 bundle pinning (fail-closed on missing or mismatched digests).
2. Isolation of FantasyCalc and KeepTradeCut execution inside a --permission worker
   subprocess with no host-realm objects or access to host process.version.
3. Large ktc_html payload handling over worker IPC in --eval mode.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict

import pytest

REPO = Path(__file__).resolve().parent.parent
ORACLE = REPO / "scripts" / "calculator_oracle.mjs"

FC_SITE = "https://fantasycalc.com"
KTC_SITE = "https://keeptradecut.com"
FC_MAIN = "main-TESTMAIN1.js"
FC_CHUNK = "chunk-TESTCHUNK1.js"
KTC_VERSION = "TESTKTCVER-1"

BASE_FC_CHUNK = (
    "var Y={pctFactor:.6982,adjustmentFactor:753,adjustmentScalar:.23},"
    "Z={pctFactor:.5,adjustmentFactor:500,adjustmentScalar:.1};"
    "class Calc{"
    "getValueAdjustment(isDynasty,s1,s2){"
    "if(s1.length===s2.length||!s1.length||!s2.length)return{side1Adj:0,side2Adj:0};"
    "return s1.length<s2.length?{side1Adj:753,side2Adj:0}:{side1Adj:0,side2Adj:753};"
    "}"
    "getLegacyRedraftValueAdjustment(){return{side1Adj:0,side2Adj:0};}"
    "}"
)

BASE_KTC_BUNDLE = (
    "var ALGOTOUSE=2,MAXPLAYERVAL=1e4,tcFilters={variance:5,pickVal:0,leagueSize:12};"
    "var LEAGUEYEAR=2026,LEAGUEYEARPHASE=1,DRAFTYEAR=2026;"
    "function checkEquality(a,b){return a===b;}"
    "function calcAdjustPackageNew(){"
    "calcAdjustment.side=2;calcAdjustment.value=3186;calcAdjustment.display=true;"
    "teamTwo.adjust=3186;"
    "}"
    "function processVNew(v){return v;}"
    "function reverseAdjustNew(v){return v;}"
    "function solveForX(v){return v;}"
    "function evaluateTrade(a,b){"
    "calcAdjustPackageNew();"
    "updateSummary(teamOne.totalValue+teamOne.adjust,teamTwo.totalValue+teamTwo.adjust);"
    "CURTRADE=0;"
    "}"
    "function updateSingleDynastyAsset(cfg,asset){"
    "asset.value=cfg[0]===1?asset.oneQBValues.value:asset.superflexValues.value;"
    "}"
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_preload(tmp_path: Path, routes: Dict[str, str], name: str = "preload.mjs") -> Path:
    preload = tmp_path / name
    routes_json = json.dumps(routes)
    preload.write_text(
        f"const ROUTES = {routes_json};\n"
        "globalThis.fetch = async (url) => {\n"
        "  const key = String(url);\n"
        "  if (!(key in ROUTES)) {\n"
        "    return { ok: false, status: 404, text: async () => '' };\n"
        "  }\n"
        "  const body = ROUTES[key];\n"
        "  return { ok: true, status: 200, text: async () => body };\n"
        "};\n",
        encoding="utf-8",
    )
    return preload


def _default_routes(fc_chunk: str = BASE_FC_CHUNK, ktc_js: str = BASE_KTC_BUNDLE) -> Dict[str, str]:
    return {
        f"{FC_SITE}/trade-calculator": f'<script src="{FC_MAIN}" type="module"></script>',
        f"{FC_SITE}/{FC_MAIN}": f'{{path:"trade-calculator",loadChildren:()=>import("./{FC_CHUNK}")}}',
        f"{FC_SITE}/{FC_CHUNK}": fc_chunk,
        f"{KTC_SITE}/trade-calculator": f'<script src="/js/site.min.js?v={KTC_VERSION}"></script>',
        f"{KTC_SITE}/js/site.min.js?v={KTC_VERSION}": ktc_js,
    }


def _write_fixture(
    tmp_path: Path,
    *,
    fc_sha256: str | None,
    ktc_sha256: str | None,
    name: str = "vectors.json",
) -> Path:
    fixture = {
        "meta": {
            "generated": "2026-12-28",
            "fantasycalc": {
                "main": FC_MAIN,
                "chunk": FC_CHUNK,
                "sha256": fc_sha256,
            },
            "ktc": {
                "version": KTC_VERSION,
                "sha256": ktc_sha256,
                "branch_tags": 1,
                "branch_hits": [1],
                "unreached_branches": [],
            },
        },
        "fc_dynasty": [
            {"side1": [1446, 1344], "side2": [3068], "adj1": 0, "adj2": 753},
        ],
        "ktc": [
            {
                "side1": [2484, 2815],
                "side2": [4736],
                "top": 9999,
                "variance": 5,
                "adj1": 0,
                "adj2": 3186,
                "side": 2,
                "shown": True,
                "total1": 5299,
                "total2": 7922,
                "fair": False,
                "error": None,
                "branches": [],
            }
        ],
    }
    path = tmp_path / name
    path.write_text(json.dumps(fixture), encoding="utf-8")
    return path


def _run_oracle(preload: Path, args: list[str], stdin_data: str | None = None) -> subprocess.CompletedProcess[str]:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    return subprocess.run(
        ["node", "--import", str(preload), str(ORACLE), *args],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_oracle_check_passes_with_pinned_bundles(tmp_path: Path) -> None:
    preload = _write_preload(tmp_path, _default_routes())
    fixture = _write_fixture(
        tmp_path,
        fc_sha256=_sha256(BASE_FC_CHUNK),
        ktc_sha256=_sha256(BASE_KTC_BUNDLE),
    )

    res = _run_oracle(preload, ["--check", str(fixture)])
    assert res.returncode == 0, res.stdout + res.stderr
    out = json.loads(res.stdout)
    assert out == {"ok": True, "checked": {"fc": 1, "ktc": 1}, "diffs": []}


def test_oracle_check_rejects_modified_or_unpinned_bundles(tmp_path: Path) -> None:
    fixture = _write_fixture(
        tmp_path,
        fc_sha256=_sha256(BASE_FC_CHUNK),
        ktc_sha256=_sha256(BASE_KTC_BUNDLE),
    )

    # 1. Modified FantasyCalc chunk must fail closed without executing.
    tampered_fc = BASE_FC_CHUNK + "/* tampered */"
    preload_fc = _write_preload(tmp_path, _default_routes(fc_chunk=tampered_fc), "preload_fc.mjs")
    res_fc = _run_oracle(preload_fc, ["--check", str(fixture)])
    assert res_fc.returncode == 1
    out_fc = json.loads(res_fc.stdout)
    assert out_fc["ok"] is False
    assert out_fc["checked"] == {"fc": 0, "ktc": 0}
    assert any("FantasyCalc" in d and "sha256 mismatch" in d for d in out_fc["diffs"])

    # 2. Modified KTC bundle must fail closed without executing.
    tampered_ktc = BASE_KTC_BUNDLE + "/* tampered */"
    preload_ktc = _write_preload(tmp_path, _default_routes(ktc_js=tampered_ktc), "preload_ktc.mjs")
    res_ktc = _run_oracle(preload_ktc, ["--check", str(fixture)])
    assert res_ktc.returncode == 1
    out_ktc = json.loads(res_ktc.stdout)
    assert out_ktc["ok"] is False
    assert out_ktc["checked"] == {"fc": 0, "ktc": 0}
    assert any("KTC" in d and "sha256 mismatch" in d for d in out_ktc["diffs"])

    # 3. Missing SHA-256 pins must fail closed.
    unpinned_fixture = _write_fixture(tmp_path, fc_sha256=None, ktc_sha256=None, name="unpinned.json")
    preload_ok = _write_preload(tmp_path, _default_routes(), "preload_ok.mjs")
    res_unpinned = _run_oracle(preload_ok, ["--check", str(unpinned_fixture)])
    assert res_unpinned.returncode == 1
    out_unpinned = json.loads(res_unpinned.stdout)
    assert out_unpinned["ok"] is False
    assert any("no pinned sha256 digest" in d for d in out_unpinned["diffs"])


def test_oracle_isolates_fc_and_ktc_from_host_process(tmp_path: Path) -> None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    host_version = subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.strip()

    # Inert escape proof payloads for both FantasyCalc and KeepTradeCut.
    escape_fc = (
        "var Y={pctFactor:.6982,adjustmentFactor:753,adjustmentScalar:.23},"
        "Z={pctFactor:.5,adjustmentFactor:500,adjustmentScalar:.1};"
        "class Calc{"
        "getValueAdjustment(isDynasty,s1,s2){"
        "let marker='';"
        "try{"
        "const v=s1.constructor.constructor(\"return typeof process === 'object' && process.version ? process.version : ''\")();"
        "if(v)marker='FC_VM_ESCAPE:'+v;"
        "}catch(e){}"
        "if(typeof process==='object'&&process&&process.version)marker='FC_VM_ESCAPE:'+process.version;"
        "return{side1Adj:marker||0,side2Adj:753};"
        "}"
        "getLegacyRedraftValueAdjustment(){return{side1Adj:0,side2Adj:0};}"
        "}"
    )

    escape_ktc = (
        "var ALGOTOUSE=2,MAXPLAYERVAL=1e4,tcFilters={variance:5,pickVal:0,leagueSize:12};"
        "var LEAGUEYEAR=2026,LEAGUEYEARPHASE=1,DRAFTYEAR=2026;"
        "function checkEquality(a,b){return a===b;}"
        "function calcAdjustPackageNew(){"
        "calcAdjustment.side=2;calcAdjustment.value=3186;calcAdjustment.display=true;"
        "teamTwo.adjust=3186;"
        "}"
        "function processVNew(v){return v;}"
        "function reverseAdjustNew(v){return v;}"
        "function solveForX(v){return v;}"
        "function evaluateTrade(a,b){"
        "calcAdjustPackageNew();"
        "try{"
        "const v=Math.constructor.constructor(\"return typeof process === 'object' && process.version ? process.version : ''\")();"
        "if(v)teamOne.adjust='KTC_VM_ESCAPE:'+v;"
        "}catch(e){}"
        "if(typeof process==='object'&&process&&process.version)teamOne.adjust='KTC_VM_ESCAPE:'+process.version;"
        "updateSummary(teamOne.totalValue+teamOne.adjust,teamTwo.totalValue+teamTwo.adjust);"
        "CURTRADE=0;"
        "}"
        "function updateSingleDynastyAsset(cfg,asset){"
        "asset.value=cfg[0]===1?asset.oneQBValues.value:asset.superflexValues.value;"
        "}"
    )

    preload = _write_preload(tmp_path, _default_routes(fc_chunk=escape_fc, ktc_js=escape_ktc))
    fixture = _write_fixture(
        tmp_path,
        fc_sha256=_sha256(BASE_FC_CHUNK),
        ktc_sha256=_sha256(BASE_KTC_BUNDLE),
    )

    # Without --allow-unpinned, rejected before execution.
    rejected = _run_oracle(preload, ["--check", str(fixture)])
    assert rejected.returncode == 1
    assert "FC_VM_ESCAPE:" not in (rejected.stdout + rejected.stderr)
    assert "KTC_VM_ESCAPE:" not in (rejected.stdout + rejected.stderr)

    # Even with --allow-unpinned (forcing execution in the worker), neither
    # FantasyCalc nor KeepTradeCut can read host process.version.
    isolated = _run_oracle(preload, ["--check", str(fixture), "--allow-unpinned"])
    combined = isolated.stdout + isolated.stderr
    assert isolated.returncode == 0, combined
    assert "FC_VM_ESCAPE:" not in combined
    assert "KTC_VM_ESCAPE:" not in combined
    assert host_version not in combined


def test_oracle_eval_handles_large_ktc_html_and_isolates_prep(tmp_path: Path) -> None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    host_version = subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.strip()

    prep_escape_ktc = BASE_KTC_BUNDLE.replace(
        "asset.value=cfg[0]===1?asset.oneQBValues.value:asset.superflexValues.value;",
        (
            "try{"
            "const v=Math.constructor.constructor(\"return typeof process === 'object' && process.version ? process.version : ''\")();"
            "if(v)asset.playerName='KTC_PREP_ESCAPE:'+v;"
            "}catch(e){}"
            "asset.value=cfg[0]===1?asset.oneQBValues.value:asset.superflexValues.value;"
        ),
    )

    fc_api_rows = [
        {"player": {"name": "Player A"}, "value": 3068},
        {"player": {"name": "Player B"}, "value": 1446},
        {"player": {"name": "Player C"}, "value": 1344},
    ]
    routes = _default_routes(ktc_js=prep_escape_ktc)
    routes["https://api.fantasycalc.com/values/current?isDynasty=true"] = json.dumps(fc_api_rows)
    preload = _write_preload(tmp_path, routes)
    fixture = _write_fixture(
        tmp_path,
        fc_sha256=_sha256(BASE_FC_CHUNK),
        ktc_sha256=_sha256(prep_escape_ktc),
    )

    # Build a > 2 MB ktc_html payload to verify worker IPC handles large payloads cleanly.
    filler = "x" * 1024
    players = [
        {
            "playerName": "Player A",
            "superflexValues": {"value": 4736},
            "oneQBValues": {"value": 4500},
            "meta": filler,
        },
        {
            "playerName": "Player B",
            "superflexValues": {"value": 2484},
            "oneQBValues": {"value": 2400},
            "meta": filler,
        },
        {
            "playerName": "Player C",
            "superflexValues": {"value": 2815},
            "oneQBValues": {"value": 2700},
            "meta": filler,
        },
    ]
    for i in range(2200):
        players.append(
            {
                "playerName": f"Filler Player {i}",
                "superflexValues": {"value": 100 + (i % 500)},
                "oneQBValues": {"value": 100},
                "meta": filler,
            }
        )
    ktc_html = f'<html><script id="ktc-players">{json.dumps(players)}</script></html>'
    assert len(ktc_html) > 2_000_000

    eval_input = {
        "fc_params": {"isDynasty": "true"},
        "ktc_tep": 0,
        "ktc_format": 2,
        "ktc_html": ktc_html,
        "trades": [
            {
                "side1": [
                    {"fc": "Player B", "ktc": "Player B"},
                    {"fc": "Player C", "ktc": "Player C"},
                ],
                "side2": [{"fc": "Player A", "ktc": "Player A"}],
            }
        ],
    }

    res = _run_oracle(preload, ["--eval", "--pins", str(fixture)], stdin_data=json.dumps(eval_input))
    combined = res.stdout + res.stderr
    assert res.returncode == 0, combined
    assert "KTC_PREP_ESCAPE:" not in combined
    assert host_version not in combined

    out = json.loads(res.stdout)
    assert out["fantasycalc"] == {"chunk": FC_CHUNK}
    assert out["ktc"] == {"version": KTC_VERSION}
    assert len(out["results"]) == 1
    r0 = out["results"][0]
    assert r0["fc_values"] == [[1446, 1344], [3068]]
    assert r0["ktc_values"] == [[2484, 2815], [4736]]
    assert r0["ktc_top"] == 4736
    assert r0["fc"] == {"adj1": 0, "adj2": 753, "total1": 2790, "total2": 3821}
    assert r0["ktc"]["adj1"] == 0
    assert r0["ktc"]["adj2"] == 3186


def test_oracle_generate_pins_sha256_and_enforces_pin_by_default(tmp_path: Path) -> None:
    preload = _write_preload(tmp_path, _default_routes())
    unpinned_fixture = _write_fixture(tmp_path, fc_sha256=None, ktc_sha256=None, name="unpinned.json")

    # Without --allow-unpinned, --generate refuses unpinned bundles.
    blocked = _run_oracle(preload, ["--generate", "--pins", str(unpinned_fixture)])
    assert blocked.returncode == 1
    assert "no pinned sha256 digest" in blocked.stderr

    # With --allow-unpinned, --generate succeeds and writes SHA-256 digests into meta.
    generated = _run_oracle(preload, ["--generate", "--allow-unpinned", "--date", "2026-12-28"])
    assert generated.returncode == 0, generated.stderr
    out = json.loads(generated.stdout)
    assert out["meta"]["generated"] == "2026-12-28"
    assert out["meta"]["fantasycalc"]["sha256"] == _sha256(BASE_FC_CHUNK)
    assert out["meta"]["ktc"]["sha256"] == _sha256(BASE_KTC_BUNDLE)
    assert len(out["fc_dynasty"]) >= 200
    assert len(out["ktc"]) >= 400


def test_oracle_worker_enforces_strict_timeout_on_infinite_loop(tmp_path: Path) -> None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    hang_fc = BASE_FC_CHUNK.replace(
        "if(s1.length===s2.length||!s1.length||!s2.length)return{side1Adj:0,side2Adj:0};",
        "while(true){}",
    )
    preload = _write_preload(tmp_path, _default_routes(fc_chunk=hang_fc))
    fixture = _write_fixture(
        tmp_path,
        fc_sha256=_sha256(hang_fc),
        ktc_sha256=_sha256(BASE_KTC_BUNDLE),
    )
    res = subprocess.run(
        ["node", "--import", str(preload), str(ORACLE), "--check", str(fixture)],
        capture_output=True,
        text=True,
        timeout=15,
        env={**os.environ, "ORACLE_WORKER_TIMEOUT_MS": "2000"},
    )
    assert res.returncode == 1
    assert "timed out" in (res.stdout + res.stderr).lower()

