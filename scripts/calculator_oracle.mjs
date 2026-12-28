#!/usr/bin/env node
// Runs FantasyCalc's and KeepTradeCut's own trade-calculator code, fetched live,
// so ff's Python ports (src/ff/analysis/calculators.py) can be checked against
// the sites instead of against a re-typed formula. Needs Node 20+ (global fetch
// and --permission); no npm packages. Writes nothing to disk: every mode prints
// JSON to stdout.
//
//   node scripts/calculator_oracle.mjs --generate [--allow-unpinned] > tests/fixtures/calculator_vectors.json
//   node scripts/calculator_oracle.mjs --check tests/fixtures/calculator_vectors.json
//   echo '{"trades":[...]}' | node scripts/calculator_oracle.mjs --eval
//
// --generate        builds golden vectors (seeded, deterministic) and fails unless every
//                   KTC branch that random + targeted search can reach has >= 5 vectors.
// --check           verifies bundle SHA-256 pins and recomputes every vector with live
//                   code in a locked-down worker; exit 1 on any pin mismatch or diff.
// --eval            reads {"fc_params":{...}, "ktc_tep":0..3, "ktc_format":1|2, "ktc_html"?:page,
//                   "trades":[{"side1":[{"fc":name,"ktc":name}],"side2":[...]}]} and prints
//                   each asset's value as the sites look it up, the KTC top value, and the
//                   sites' adjustments, totals and verdicts.
// --pins <path>     fixture JSON containing pinned bundle SHA-256 digests (defaults to
//                   tests/fixtures/calculator_vectors.json for --eval and --generate).
// --allow-unpinned  explicitly bypass SHA-256 pin verification during manual regeneration.

import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const UA = { "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)" };
const FC_SITE = "https://fantasycalc.com";
const KTC_SITE = "https://keeptradecut.com";
const DEFAULT_FIXTURE_PATH = fileURLToPath(
  new URL("../tests/fixtures/calculator_vectors.json", import.meta.url),
);
const WORKER_PATH = fileURLToPath(new URL("./calculator_oracle_worker.mjs", import.meta.url));
const WORKER_TIMEOUT_MS = Number(process.env.ORACLE_WORKER_TIMEOUT_MS) || 30000;
const SHA256_RE = /^[0-9a-f]{64}$/;

class PinMismatchError extends Error {
  constructor(errors) {
    super(errors.join("; "));
    this.name = "PinMismatchError";
    this.errors = errors;
  }
}

function sha256(content) {
  return createHash("sha256").update(content, "utf8").digest("hex");
}

function permissionFlag() {
  const [major, minor] = process.versions.node.split(".").map(Number);
  return major > 22 || (major === 22 && minor >= 13) ? "--permission" : "--experimental-permission";
}

function extractPins(fixture) {
  const meta = fixture && fixture.meta ? fixture.meta : {};
  const fc = meta.fantasycalc || {};
  const ktc = meta.ktc || {};
  return {
    fcSha256: fc.sha256 ?? fc.chunk_sha256 ?? null,
    ktcSha256: ktc.sha256 ?? ktc.bundle_sha256 ?? null,
  };
}

function readPinsFile(path) {
  const fixture = JSON.parse(readFileSync(path, "utf8"));
  return extractPins(fixture);
}

function checkBundlePin(label, identifier, actualSha256, expectedSha256, allowUnpinned) {
  if (allowUnpinned) return null;
  const expected = typeof expectedSha256 === "string" ? expectedSha256.trim().toLowerCase() : "";
  if (!SHA256_RE.test(expected)) {
    return (
      `${label} bundle (${identifier}) has no pinned sha256 digest (actual ${actualSha256}); ` +
      `refusing to execute unreviewed remote code (pass --allow-unpinned to regenerate)`
    );
  }
  if (actualSha256 !== expected) {
    return (
      `${label} bundle (${identifier}) sha256 mismatch: expected ${expected}, got ${actualSha256}; ` +
      `refusing to execute unreviewed remote code (pass --allow-unpinned to regenerate)`
    );
  }
  return null;
}

async function text(url) {
  const res = await fetch(url, { headers: UA });
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  return res.text();
}

// Brace-matched source of every definition of `name` (function or class method).
function extractFunctions(js, name) {
  const out = [];
  const re = new RegExp(`(?<![\\w$.])${name.replace(/\$/g, "\\$")}\\(`, "g");
  let m;
  while ((m = re.exec(js))) {
    let i = m.index + m[0].length - 1, depth = 0, endParams = -1;
    for (; i < js.length; i++) {
      const ch = js[i];
      if (ch === '"' || ch === "'" || ch === "`") { i = skipString(js, i); continue; }
      if (ch === "(") depth++;
      else if (ch === ")" && --depth === 0) { endParams = i + 1; break; }
    }
    if (endParams < 0) continue;
    let j = endParams;
    while (/\s/.test(js[j])) j++;
    if (js[j] !== "{") continue; // a call, not a definition
    depth = 0;
    for (let k = j; k < js.length; k++) {
      const ch = js[k];
      if (ch === '"' || ch === "'" || ch === "`") { k = skipString(js, k); continue; }
      if (ch === "{") depth++;
      else if (ch === "}" && --depth === 0) { out.push(js.slice(m.index, k + 1)); break; }
    }
  }
  return out;
}

function skipString(js, i) {
  const q = js[i];
  for (let k = i + 1; k < js.length; k++) {
    if (js[k] === "\\") { k++; continue; }
    if (js[k] === q) return k;
  }
  return js.length;
}

function one(js, name) {
  const defs = extractFunctions(js, name);
  if (!defs.length) throw new Error(`function ${name} not found in bundle`);
  return defs[0];
}

// ------------------------------------------------------------ Isolated Worker

class OracleWorker {
  constructor(timeoutMs = WORKER_TIMEOUT_MS) {
    this.timeoutMs = timeoutMs;
    this.nextId = 1;
    this.pending = new Map();
    this.buffer = "";
    this.stderr = "";
    this.closed = false;
    this.child = spawn(process.execPath, [permissionFlag(), WORKER_PATH], {
      stdio: ["pipe", "pipe", "pipe"],
      env: {},
    });
    this.child.stdout.setEncoding("utf8");
    this.child.stdout.on("data", chunk => this._onStdout(chunk));
    this.child.stderr.setEncoding("utf8");
    this.child.stderr.on("data", chunk => {
      if (this.stderr.length < 65536) this.stderr += chunk;
    });
    this.child.on("error", err => this._failAll(err));
    this.child.on("exit", (code, signal) => {
      if (this.pending.size > 0) {
        const detail = this.stderr.trim() ? `: ${this.stderr.trim()}` : "";
        this._failAll(new Error(`oracle worker exited unexpectedly (code=${code}, signal=${signal})${detail}`));
      }
    });
  }

  _onStdout(chunk) {
    this.buffer += chunk;
    let nl;
    while ((nl = this.buffer.indexOf("\n")) !== -1) {
      const line = this.buffer.slice(0, nl).trim();
      this.buffer = this.buffer.slice(nl + 1);
      if (!line) continue;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch (err) {
        this._failAll(new Error(`invalid JSON from oracle worker: ${err.message}`));
        return;
      }
      const entry = this.pending.get(msg.id);
      if (!entry) continue;
      this.pending.delete(msg.id);
      clearTimeout(entry.timer);
      if (msg.ok) entry.resolve(msg.result);
      else entry.reject(new Error(msg.error || "oracle worker error"));
    }
  }

  _failAll(err) {
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer);
      entry.reject(err);
    }
    this.pending.clear();
  }

  call(op, params = {}) {
    if (this.closed) return Promise.reject(new Error("oracle worker is closed"));
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        this.child.kill("SIGKILL");
        reject(new Error(`oracle worker timed out after ${this.timeoutMs}ms during ${op}`));
      }, this.timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      const line = JSON.stringify({ id, op, ...params }) + "\n";
      this.child.stdin.write(line, err => {
        if (err && this.pending.has(id)) {
          this.pending.delete(id);
          clearTimeout(timer);
          reject(err);
        }
      });
    });
  }

  async close() {
    if (this.closed) return;
    this.closed = true;
    this._failAll(new Error("oracle worker closed"));
    if (this.child.exitCode !== null || this.child.signalCode !== null) return;
    await new Promise(resolve => {
      const killTimer = setTimeout(() => {
        this.child.kill("SIGKILL");
        resolve();
      }, 1000);
      this.child.once("exit", () => {
        clearTimeout(killTimer);
        resolve();
      });
      try {
        this.child.stdin.end();
      } catch {
        this.child.kill("SIGKILL");
      }
    });
  }
}

// ---------------------------------------------------------------- FantasyCalc

async function fetchFantasyCalcBundle() {
  const page = await text(`${FC_SITE}/trade-calculator`);
  const main = (page.match(/src="(main-[A-Z0-9]+\.js)"/) || [])[1];
  if (!main) throw new Error("FantasyCalc main bundle not found");
  const mainJs = await text(`${FC_SITE}/${main}`);
  const chunk = (mainJs.match(/path:"trade-calculator"[^}]*?import\("\.\/(chunk-[A-Z0-9]+\.js)"\)/) || [])[1];
  if (!chunk) throw new Error("FantasyCalc trade-calculator chunk not found");
  const js = await text(`${FC_SITE}/${chunk}`);
  return { main, chunk, js, sha256: sha256(js) };
}

async function initFantasyCalc(bundle, worker) {
  const { main, chunk, js } = bundle;
  const consts = [...js.matchAll(/([\w$]+)=(\{pctFactor:[\d.]+,adjustmentFactor:[\d.]+,adjustmentScalar:[\d.]+\})/g)];
  if (consts.length < 2) throw new Error("FantasyCalc adjustment constants not found");
  const src =
    consts.map(([, n, obj]) => `const ${n}=${obj};`).join("") +
    `class S{${one(js, "getValueAdjustment")}${one(js, "getLegacyRedraftValueAdjustment")}}; const __svc = new S();`;
  await worker.call("init_fc", { src });
  return {
    main,
    chunk,
    sha256: bundle.sha256,
    dynastyBatch: async cases => (await worker.call("fc_dynasty_batch", { cases })).results,
    dynasty: async (s1, s2) => (await worker.call("fc_dynasty_batch", { cases: [[s1, s2]] })).results[0],
  };
}

// ------------------------------------------------------------------------ KTC

const BRANCH_TAG = /calcAdjustment\.value=(?!=)/g;

async function fetchKtcBundle() {
  const page = await text(`${KTC_SITE}/trade-calculator`);
  const version = (page.match(/site\.min\.js\?v=([\w-]+)/) || [])[1];
  if (!version) throw new Error("KTC site.min.js version not found");
  const js = await text(`${KTC_SITE}/js/site.min.js?v=${version}`);
  return { version, js, page, sha256: sha256(js) };
}

async function initKtc(bundle, worker) {
  const { version, js, page } = bundle;
  for (const [re, what] of [[/\bALGOTOUSE=2\b/, "ALGOTOUSE=2"], [/\bMAXPLAYERVAL=1e4\b/, "MAXPLAYERVAL=1e4"], [/\btcFilters=\{variance:5,pickVal:0\b/, "tcFilters defaults"]]) {
    if (!re.test(js)) throw new Error(`KTC ${what} changed`);
  }
  let tag = 0;
  const adjust = one(js, "calcAdjustPackageNew").replace(BRANCH_TAG, () => `__hit(${tag++}),calcAdjustment.value=`);
  const branchCount = tag;
  const functionsSrc =
    [one(js, "checkEquality"), adjust, one(js, "processVNew"), one(js, "reverseAdjustNew"),
     one(js, "solveForX"), one(js, "evaluateTrade")].map(s => `function ${s}`).join("\n");
  await worker.call("init_ktc", { functionsSrc });

  const pageGlobal = name => {
    const raw = (js.match(new RegExp(`\\b${name}=(\\d+)`)) || [])[1];
    return raw === undefined ? null : Number(raw);
  };

  return {
    version,
    sha256: bundle.sha256,
    branchCount,
    js,
    page,
    runBatch: async cases => (await worker.call("ktc_run_batch", { cases })).results,
    run: async (s1, s2, top, variance = 5) =>
      (await worker.call("ktc_run_batch", { cases: [{ s1, s2, top, variance }] })).results[0],
    prepAssets: async (cfg, assets) =>
      worker.call("ktc_prep_assets", {
        prepSrc: `function ${one(js, "updateSingleDynastyAsset")}`,
        globals: {
          LEAGUEYEAR: pageGlobal("LEAGUEYEAR"),
          LEAGUEYEARPHASE: pageGlobal("LEAGUEYEARPHASE"),
          DRAFTYEAR: pageGlobal("DRAFTYEAR"),
        },
        cfg,
        assets,
      }),
  };
}

async function loadBundles({ pins, allowUnpinned }) {
  const [fcBundle, ktcBundle] = await Promise.all([fetchFantasyCalcBundle(), fetchKtcBundle()]);
  const pinErrors = [
    checkBundlePin("FantasyCalc", fcBundle.chunk, fcBundle.sha256, pins.fcSha256, allowUnpinned),
    checkBundlePin("KTC", ktcBundle.version, ktcBundle.sha256, pins.ktcSha256, allowUnpinned),
  ].filter(Boolean);
  if (pinErrors.length) throw new PinMismatchError(pinErrors);

  const worker = new OracleWorker();
  try {
    const fc = await initFantasyCalc(fcBundle, worker);
    const ktc = await initKtc(ktcBundle, worker);
    return { fc, ktc, close: () => worker.close() };
  } catch (err) {
    await worker.close();
    throw err;
  }
}

// -------------------------------------------------------------------- vectors

function rng(seed) { // mulberry32
  return () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}
const randSide = (r, n, lo, hi) => Array.from({ length: n }, () => Math.round(lo + r() * (hi - lo)));

async function generate({ date, pinsPath, allowUnpinned }) {
  const pins = allowUnpinned ? { fcSha256: null, ktcSha256: null } : readPinsFile(pinsPath);
  const { fc, ktc, close } = await loadBundles({ pins, allowUnpinned });
  try {
    const r = rng(20260930);

    const fcCases = [[[1446, 1344], [3068]], [[3068], [1446, 1344]], [[5000], [3000, 2000]], [[8000], [3000, 2500, 2000]],
      [[9000], [2000, 2000, 2000, 2000]], [[100], [50, 40]], [[10], [5, 3, 1]], [[4000, 3000], [2000, 1500]], [[1078], [1078, 1078]],
      [[1079], [1079, 1079]], [[9000], [1, 1, 1, 1, 1, 1, 1]], [[5000], [1000, 1000, 1000]], [[], [5000]], [[5000], []]];
    for (let i = 0; i < 200; i++) {
      const n1 = 1 + Math.floor(r() * 4), n2 = 1 + Math.floor(r() * 4);
      fcCases.push([randSide(r, n1, 50, 11000), randSide(r, n2, 50, 11000)]);
    }
    const fcResults = await fc.dynastyBatch(fcCases);
    const fcVectors = fcCases.map(([side1, side2], idx) => {
      const [a1, a2] = fcResults[idx];
      return { side1, side2, adj1: a1, adj2: a2 };
    });

    const ktcVectors = [];
    const hits = new Array(ktc.branchCount).fill(0);
    const initialKtcCases = [];
    const fixed = [[[2484, 2815], [4736]], [[2454, 2824], [4729]], [[5000], [5000]], [[5100], [5000]], [[6000], [5000]],
      [[9999], [3000]], [[9999], [9997]], [[8000], [4000, 4000]], [[8000], [6000, 5000]], [[8000], [6000, 4500]],
      [[6000, 3000], [5000, 4000]], [[4628], [9967, 8531, 6620]], [[3075, 4014, 4047], [970]], [[9731, 7730], [9962, 6198, 3787]],
      [[1000, 1000, 1000, 1000, 1000], [5000]], [[5000, 5000], [5000, 5000]], [[0], [5000]], [[0], [0]], [[0, 0], [0]]];
    for (const [s1, s2] of fixed) initialKtcCases.push({ s1, s2, top: 9999, variance: 5 });
    initialKtcCases.push({ s1: [2454, 2824], s2: [4729], top: 9000, variance: 5 });
    initialKtcCases.push({ s1: [9731, 7730], s2: [9962, 6198, 3787], top: 9999, variance: 10 });
    for (let i = 0; i < 400; i++) {
      const n1 = 1 + Math.floor(r() * 4), n2 = 1 + Math.floor(r() * 4);
      initialKtcCases.push({
        s1: randSide(r, n1, 100, 9999),
        s2: randSide(r, n2, 100, 9999),
        top: 9990 + Math.floor(r() * 10),
        variance: 5,
      });
    }
    const initialKtcResults = await ktc.runBatch(initialKtcCases);
    for (let i = 0; i < initialKtcCases.length; i++) {
      const c = initialKtcCases[i];
      const out = initialKtcResults[i];
      out.branches.forEach(b => hits[b]++);
      ktcVectors.push({ side1: c.s1, side2: c.s2, top: c.top, variance: c.variance, ...out });
    }

    // Targeted search: keep sampling until every branch reachable by 1-6 vs 1-6
    // trades has >= 5 vectors (rare ones are ~0.1% of random trades).
    const MIN = 5;
    const BATCH = 500;
    const MAX_ITERS = 400000;
    for (let i = 0; i < MAX_ITERS && hits.some((h, b) => b > 0 && h > 0 && h < MIN); ) {
      const count = Math.min(BATCH, MAX_ITERS - i);
      const batchCases = [];
      for (let j = 0; j < count; j++) {
        const n1 = 1 + Math.floor(r() * 6), n2 = 1 + Math.floor(r() * 6);
        batchCases.push({ s1: randSide(r, n1, 50, 9999), s2: randSide(r, n2, 50, 9999), top: 9999, variance: 5 });
      }
      const batchResults = await ktc.runBatch(batchCases);
      for (let j = 0; j < batchResults.length && hits.some((h, b) => b > 0 && h > 0 && h < MIN); j++, i++) {
        const c = batchCases[j];
        const out = batchResults[j];
        if (out.branches.some(b => hits[b] < MIN)) {
          out.branches.forEach(b => hits[b]++);
          ktcVectors.push({ side1: c.s1, side2: c.s2, top: 9999, variance: 5, ...out });
        }
      }
    }
    const unreached = hits.map((h, b) => [b, h]).filter(([b, h]) => b > 0 && h === 0).map(([b]) => b);
    const thin = hits.map((h, b) => [b, h]).filter(([b, h]) => b > 0 && h > 0 && h < MIN);
    if (thin.length) throw new Error(`KTC branches with fewer than ${MIN} vectors: ${JSON.stringify(thin)}`);

    return {
      meta: {
        generated: date || "unknown",
        fantasycalc: { main: fc.main, chunk: fc.chunk, sha256: fc.sha256 },
        ktc: { version: ktc.version, sha256: ktc.sha256, branch_tags: ktc.branchCount - 1, branch_hits: hits.slice(1), unreached_branches: unreached },
      },
      fc_dynasty: fcVectors,
      ktc: ktcVectors,
    };
  } finally {
    await close();
  }
}

async function check(path, { allowUnpinned }) {
  const fixture = JSON.parse(readFileSync(path, "utf8"));
  const pins = extractPins(fixture);
  let loaded;
  try {
    loaded = await loadBundles({ pins, allowUnpinned });
  } catch (err) {
    if (err instanceof PinMismatchError) {
      console.log(JSON.stringify({ ok: false, checked: { fc: 0, ktc: 0 }, diffs: err.errors }, null, 1));
      console.error(err.message);
      process.exit(1);
    }
    throw err;
  }

  const { fc, ktc, close } = loaded;
  try {
    const diffs = [];
    if (fc.chunk !== fixture.meta.fantasycalc.chunk) diffs.push(`FantasyCalc chunk ${fixture.meta.fantasycalc.chunk} -> ${fc.chunk}`);
    if (ktc.version !== fixture.meta.ktc.version) diffs.push(`KTC version ${fixture.meta.ktc.version} -> ${ktc.version}`);

    const fcResults = await fc.dynastyBatch(fixture.fc_dynasty.map(v => [v.side1, v.side2]));
    for (let i = 0; i < fixture.fc_dynasty.length; i++) {
      const v = fixture.fc_dynasty[i];
      const [a1, a2] = fcResults[i];
      if (a1 !== v.adj1 || a2 !== v.adj2) diffs.push(`FC ${JSON.stringify([v.side1, v.side2])}: fixture ${v.adj1}/${v.adj2}, site ${a1}/${a2}`);
    }

    const ktcResults = await ktc.runBatch(
      fixture.ktc.map(v => ({ s1: v.side1, s2: v.side2, top: v.top, variance: v.variance })),
    );
    const same = (x, y) => (Number.isNaN(x) && Number.isNaN(y)) || x === y;
    for (let i = 0; i < fixture.ktc.length; i++) {
      const v = fixture.ktc[i];
      const o = ktcResults[i];
      if (!same(o.adj1, v.adj1) || !same(o.adj2, v.adj2) || o.fair !== v.fair || o.shown !== v.shown)
        diffs.push(`KTC ${JSON.stringify([v.side1, v.side2, v.top])}: fixture ${v.adj1}/${v.adj2}/${v.fair}, site ${o.adj1}/${o.adj2}/${o.fair}`);
    }
    console.log(JSON.stringify({ ok: diffs.length === 0, checked: { fc: fixture.fc_dynasty.length, ktc: fixture.ktc.length }, diffs: diffs.slice(0, 50) }, null, 1));
    process.exit(diffs.length ? 1 : 0);
  } finally {
    await close();
  }
}

async function evaluate({ pinsPath, allowUnpinned }) {
  const input = JSON.parse(readFileSync(0, "utf8"));
  const pins = allowUnpinned ? { fcSha256: null, ktcSha256: null } : readPinsFile(pinsPath);
  const { fc, ktc, close } = await loadBundles({ pins, allowUnpinned });
  try {
    // FantasyCalc values: the same public endpoint the site's client calls.
    const q = new URLSearchParams(input.fc_params || {});
    const fcRows = JSON.parse(await text(`https://api.fantasycalc.com/values/current?${q}`));
    const fcByName = new Map(fcRows.map(e => [e.player.name, e.value]));
    // KTC values: the page's own payload, prepared by the site's own function. KTC's
    // crowdsourced values move between fetches, so a caller can pass the exact page
    // snapshot it priced from ("ktc_html") to compare like with like.
    const page = input.ktc_html || ktc.page;
    const payload = JSON.parse(page.match(/<script[^>]*id="ktc-players"[^>]*>([\s\S]*?)<\/script>/)[1]);
    const cfg = [input.ktc_format === 1 ? 1 : 2, input.ktc_tep || 0, 1];
    const assets = payload.filter(e => e.superflexValues.value > 0 || e.oneQBValues.value > 0);
    const prepared = await ktc.prepAssets(cfg, assets);
    const top = prepared.top;
    const ktcByName = new Map(prepared.entries);

    const results = [];
    for (const t of input.trades) {
      const look = (side, key, map) => side.map(x => (map.has(x[key]) ? map.get(x[key]) : null));
      const f1 = look(t.side1, "fc", fcByName), f2 = look(t.side2, "fc", fcByName);
      const k1 = look(t.side1, "ktc", ktcByName), k2 = look(t.side2, "ktc", ktcByName);
      const res = { fc_values: [f1, f2], ktc_values: [k1, k2], ktc_top: top };
      if (![...f1, ...f2].includes(null)) {
        const [a1, a2] = await fc.dynasty(f1, f2);
        res.fc = { adj1: a1, adj2: a2, total1: f1.reduce((a, b) => a + b, 0) + a1, total2: f2.reduce((a, b) => a + b, 0) + a2 };
      }
      if (![...k1, ...k2].includes(null)) res.ktc = await ktc.run(k1, k2, top);
      results.push(res);
    }
    console.log(JSON.stringify({ fantasycalc: { chunk: fc.chunk }, ktc: { version: ktc.version }, results }, null, 1));
  } finally {
    await close();
  }
}

function parseArgs(argv) {
  let mode = null;
  let fixturePath = null;
  let pinsPath = DEFAULT_FIXTURE_PATH;
  let allowUnpinned = false;
  let date = "unknown";

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--generate" || arg === "--check" || arg === "--eval") {
      mode = arg;
      if (arg === "--check" && argv[i + 1] && !argv[i + 1].startsWith("--")) {
        fixturePath = argv[++i];
      }
    } else if (arg === "--allow-unpinned") {
      allowUnpinned = true;
    } else if (arg === "--pins") {
      pinsPath = argv[++i];
    } else if (arg === "--date") {
      date = argv[++i];
    } else if (!arg.startsWith("--") && mode === "--check" && !fixturePath) {
      fixturePath = arg;
    }
  }
  return { mode, fixturePath, pinsPath, allowUnpinned, date };
}

const opts = parseArgs(process.argv.slice(2));
try {
  if (opts.mode === "--generate") {
    console.log(JSON.stringify(await generate(opts)));
  } else if (opts.mode === "--check") {
    if (!opts.fixturePath) throw new Error("--check requires a fixture path");
    await check(opts.fixturePath, opts);
  } else if (opts.mode === "--eval") {
    await evaluate(opts);
  } else {
    console.error("usage: --generate [--allow-unpinned] | --check <fixture> [--allow-unpinned] | --eval [--pins <path>] [--allow-unpinned] < trades.json");
    process.exit(2);
  }
} catch (e) {
  console.error(String(e.stack || e));
  process.exit(1);
}
