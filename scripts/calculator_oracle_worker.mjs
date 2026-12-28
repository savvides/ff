#!/usr/bin/env node
// Locked-down worker subprocess for scripts/calculator_oracle.mjs.
// Launched with Node.js --permission (no fs, child_process, or worker access)
// and an empty environment. Exchanges only newline-delimited JSON over stdio
// and executes extracted remote JS inside a clean vm context with no host
// objects, no code generation from strings, and strict execution timeouts.

import vm from "node:vm";

const VM_TIMEOUT_MS = Number(process.env.ORACLE_VM_TIMEOUT_MS) || 5000;

let fcCtx = null;
let ktcCtx = null;
let ktcPrepCtx = null;

function makeIsolatedContext() {
  return vm.createContext(Object.create(null), {
    codeGeneration: { strings: false, wasm: false },
  });
}

function runJsonInContext(ctx, fnName, payload) {
  ctx.__input = JSON.stringify(payload);
  try {
    const raw = vm.runInContext(`${fnName}(__input)`, ctx, { timeout: VM_TIMEOUT_MS });
    return JSON.parse(raw);
  } finally {
    ctx.__input = "";
  }
}

function handleRequest(req) {
  switch (req.op) {
    case "init_fc": {
      const ctx = makeIsolatedContext();
      const bootstrap = `
        const console = { log() {}, warn() {}, error() {}, info() {}, debug() {} };
        ${req.src}
        function __runFcBatch(jsonStr) {
          const cases = JSON.parse(jsonStr);
          const out = [];
          for (let i = 0; i < cases.length; i++) {
            const c = cases[i];
            const s1 = c[0].map(value => ({ value }));
            const s2 = c[1].map(value => ({ value }));
            const r = __svc.getValueAdjustment(true, s1, s2);
            out.push([r.side1Adj, r.side2Adj]);
          }
          return JSON.stringify(out);
        }
      `;
      vm.runInContext(bootstrap, ctx, { timeout: VM_TIMEOUT_MS });
      fcCtx = ctx;
      return { ok: true };
    }

    case "fc_dynasty_batch": {
      if (!fcCtx) throw new Error("FC context not initialized");
      return { results: runJsonInContext(fcCtx, "__runFcBatch", req.cases) };
    }

    case "init_ktc": {
      const ctx = makeIsolatedContext();
      const bootstrap = `
        const console = { log() {}, warn() {}, error() {}, info() {}, debug() {} };
        const __noop = new Proxy(function () {}, {
          get: (t, k) => (k === Symbol.toPrimitive ? () => "" : __noop),
          apply: () => __noop,
        });
        var $ = __noop;
        var d3 = __noop;
        function dtcSetURLParams() {}
        function displayAdjustment() {}
        function displayPlayerToEven() {}
        function tradeExamples() {}
        function tradeGraphs() {}
        function clearGraphs() {}
        function tcEvaluateInsights() {}
        var __summary = null;
        function updateSummary(t, r) { __summary = [t, r]; }
        var ALGOTOUSE = 2;
        var MAXPLAYERVAL = 1e4;
        var CURTRADE = 0;
        var tcFilters = { variance: 5, pickVal: 0, leagueSize: 12 };
        var calcAdjustment = { side: -1, value: 0, display: false };
        var playersArray = [{ value: 9999 }];
        var __branch = [];
        function __hit(i) { __branch.push(i); }
        var tOne, tTwo, teamOne, teamTwo;
        ${req.functionsSrc}
        function __makeTeam(values) {
          return {
            totalValue: values.reduce((a, b) => a + b, 0),
            totalPlayers: values.length,
            players: values.map(value => ({ value, position: "WR" })),
            adjust: 0,
            adjTotal: 0,
            rawAdj: 0,
            maxVal: Math.max(0, ...values),
          };
        }
        function __runKtcOne(s1, s2, top, variance) {
          playersArray = [{ value: top }];
          tcFilters.variance = variance;
          teamOne = __makeTeam(s1);
          teamTwo = __makeTeam(s2);
          __branch = [];
          __summary = null;
          CURTRADE = 0;
          let error = null;
          try {
            evaluateTrade(true, false);
          } catch (e) {
            error = String(e && e.message ? e.message : e);
          }
          const a = calcAdjustment;
          return {
            adj1: teamOne.adjust,
            adj2: teamTwo.adjust,
            side: a.side,
            shown: Boolean(a.display) && (s1.length > 1 || s2.length > 1),
            total1: __summary ? __summary[0] : null,
            total2: __summary ? __summary[1] : null,
            fair: CURTRADE === 1,
            error,
            branches: __branch.filter(i => i !== 0),
          };
        }
        function __runKtcBatch(jsonStr) {
          const cases = JSON.parse(jsonStr);
          const out = [];
          for (let i = 0; i < cases.length; i++) {
            const c = cases[i];
            out.push(__runKtcOne(c.s1, c.s2, c.top, c.variance));
          }
          return JSON.stringify(out);
        }
      `;
      vm.runInContext(bootstrap, ctx, { timeout: VM_TIMEOUT_MS });
      ktcCtx = ctx;
      return { ok: true };
    }

    case "ktc_run_batch": {
      if (!ktcCtx) throw new Error("KTC context not initialized");
      return { results: runJsonInContext(ktcCtx, "__runKtcBatch", req.cases) };
    }

    case "ktc_prep_assets": {
      const g = req.globals || {};
      const numLit = v => (typeof v === "number" && Number.isFinite(v) ? String(v) : "NaN");
      const ctx = makeIsolatedContext();
      const bootstrap = `
        const console = { log() {}, warn() {}, error() {}, info() {}, debug() {} };
        function hideForValueSource() {}
        var $ = new Proxy(function () {}, {
          get: () => () => {},
          apply: () => undefined,
        });
        var LEAGUEYEAR = ${numLit(g.LEAGUEYEAR)};
        var LEAGUEYEARPHASE = ${numLit(g.LEAGUEYEARPHASE)};
        var DRAFTYEAR = ${numLit(g.DRAFTYEAR)};
        ${req.prepSrc}
        function __prepAssets(jsonStr) {
          const data = JSON.parse(jsonStr);
          const cfg = data.cfg;
          const assets = data.assets;
          let top = -Infinity;
          const entries = [];
          for (let i = 0; i < assets.length; i++) {
            const a = assets[i];
            updateSingleDynastyAsset(cfg, a);
            if (a.value > top) top = a.value;
            entries.push([a.playerName, a.value]);
          }
          return JSON.stringify({ top: entries.length ? top : 0, entries });
        }
      `;
      vm.runInContext(bootstrap, ctx, { timeout: VM_TIMEOUT_MS });
      ktcPrepCtx = ctx;
      return runJsonInContext(ktcPrepCtx, "__prepAssets", {
        cfg: req.cfg,
        assets: req.assets,
      });
    }

    default:
      throw new Error(`Unknown worker op: ${req.op}`);
  }
}

let buffer = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", chunk => {
  buffer += chunk;
  let nl;
  while ((nl = buffer.indexOf("\n")) !== -1) {
    const line = buffer.slice(0, nl).trim();
    buffer = buffer.slice(nl + 1);
    if (!line) continue;
    let id = null;
    try {
      const req = JSON.parse(line);
      id = req.id;
      const result = handleRequest(req);
      process.stdout.write(JSON.stringify({ id, ok: true, result }) + "\n");
    } catch (err) {
      process.stdout.write(
        JSON.stringify({
          id,
          ok: false,
          error: String(err && err.message ? err.message : err),
        }) + "\n",
      );
    }
  }
});

process.stdin.on("end", () => {
  process.exit(0);
});
