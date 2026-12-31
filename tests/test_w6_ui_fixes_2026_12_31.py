"""Regression tests for UI-layer (w6) fixes from the 2026-12-31 review.

Covers:
- Numeric display formatters reject whitespace-only strings / arrays instead of
  coercing them to "$0"/"$5" (chart.js, ui.js, data-adapter.js, heatmap.js).
- screener change_percent uses the strict numeric parser (no parseFloat prefix
  matching / array coercion).
- index chips format parsed finite values (no floating-point noise) and keep
  unknown change neutral instead of painting it green.
- sparkline handles very large histories without Math.min(...spread) overflow.
- portfolio modal total preview never renders Infinity.
- settings verify handlers keep button/status ownership on supersede/abort and
  reset the pending status instead of freezing on "照会中...".
- setup verify abort resets the pending status after bfcache/pagehide.
- AI portfolio renderers tolerate non-array items / null entries.
- TradingView external script loads recover from a hung CDN via timeout.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    proc = subprocess.run(
        [node, "-"],
        cwd=str(ROOT),
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=40,
        check=False,
    )
    assert proc.returncode == 0, (
        "node failed:\nSTDOUT:\n" + proc.stdout + "\nSTDERR:\n" + proc.stderr
    )
    return proc.stdout.strip()


def test_numeric_formatters_reject_whitespace_and_array_coercion() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// chart.js formatPrice (extracted standalone like the existing S7-14 gate)
const chartSrc = fs.readFileSync("static/js/chart.js", "utf8");
const fpMatch = chartSrc.match(/function formatPrice\(value, stock\) \{[\s\S]*?\n\}/);
assert(fpMatch, "chart.js formatPrice not found");
const chartCtx = { getCurrencySymbol: (s) => (s && s.market === "jp" ? "¥" : "$") };
vm.runInNewContext(fpMatch[0] + "; this.formatPrice = formatPrice;", chartCtx);
assert.strictEqual(chartCtx.formatPrice("   ", { market: "us" }), "$--");
assert.strictEqual(chartCtx.formatPrice([12], { market: "us" }), "$--");
assert.strictEqual(chartCtx.formatPrice({}, { market: "jp" }), "¥--");
assert.strictEqual(chartCtx.formatPrice("12.5", { market: "us" }), "$12.5");
assert.strictEqual(chartCtx.formatPrice(2500, { market: "jp" }), "¥2,500");

// ui.js formatMarketCap (same regex contract as existing S7-14 gate)
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
const mcapMatch = uiSrc.match(/const formatMarketCap = \(value\) => \{[\s\S]*?\n\};/);
assert(mcapMatch, "ui.js formatMarketCap not found");
const uiCtx = {};
vm.runInNewContext(mcapMatch[0] + "; this.formatMarketCap = formatMarketCap;", uiCtx);
assert.strictEqual(uiCtx.formatMarketCap("   "), "--");
assert.strictEqual(uiCtx.formatMarketCap([123]), "--");
assert.strictEqual(uiCtx.formatMarketCap(1234), "1,234");

// data-adapter.js formatPrice / formatMarketCap / toFiniteNumberSafe
const daSrc = fs.readFileSync("static/js/experimental/data-adapter.js", "utf8");
const daWin = {};
daWin.window = daWin;
daWin.globalThis = daWin;
vm.createContext(daWin);
vm.runInContext(daSrc, daWin);
const da = daWin.ObservatoryDataAdapter;
assert.strictEqual(da.formatPrice("   ", "jp"), "--");
assert.strictEqual(da.formatPrice([150], "jp"), "--");
assert.strictEqual(da.formatPrice(150, "jp"), "¥150");
assert.strictEqual(da.formatMarketCap("   ", "us"), "--");
assert.strictEqual(da.formatMarketCap([2500000000], "us"), "--");
assert.strictEqual(da.formatMarketCap(2500000000, "us"), "$2.50B");
assert.strictEqual(da.toFiniteNumberSafe("   ", 7), 7);
assert.strictEqual(da.toFiniteNumberSafe([5], 7), 7);
assert.strictEqual(da.toFiniteNumberSafe("5", 7), 5);

// heatmap.js toFiniteOrNan / formatNumber / formatCompact
const hmSrc = fs.readFileSync("static/js/heatmap.js", "utf8");
const toFiniteBlock = hmSrc.match(/  function toFiniteOrNan\(value\) \{[\s\S]*?\n  \}/)[0];
const fmtNumBlock = hmSrc.match(/  function formatNumber\(value, market\) \{[\s\S]*?\n  \}/)[0];
const fmtCompactBlock = hmSrc.match(/  function formatCompact\(value, market\) \{[\s\S]*?\n  \}/)[0];
const hmCtx = { Number };
vm.runInNewContext(
  toFiniteBlock + "\n" + fmtNumBlock + "\n" + fmtCompactBlock +
    "; this.toFiniteOrNan = toFiniteOrNan; this.formatNumber = formatNumber; this.formatCompact = formatCompact;",
  hmCtx,
);
assert(Number.isNaN(hmCtx.toFiniteOrNan("   ")));
assert(Number.isNaN(hmCtx.toFiniteOrNan([1])));
assert.strictEqual(hmCtx.toFiniteOrNan("2.5"), 2.5);
assert.strictEqual(hmCtx.formatNumber("   ", "us"), "--");
assert.strictEqual(hmCtx.formatNumber([12], "us"), "--");
assert.strictEqual(hmCtx.formatNumber(12, "us"), "$12.00");
assert.strictEqual(hmCtx.formatCompact("   ", "us"), "--");
assert.strictEqual(hmCtx.formatCompact([2500000000], "us"), "--");
assert.strictEqual(hmCtx.formatCompact(2500000000, "us"), "$2.50B");
process.stdout.write("OK");
"""
    assert _run_node(script) == "OK"


def test_screener_percent_rejects_partial_and_array_values() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeClassList() {
  const set = new Set();
  return {
    contains: (c) => set.has(c),
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, f) => {
      const on = f === undefined ? !set.has(c) : Boolean(f);
      if (on) set.add(c); else set.delete(c);
      return on;
    },
  };
}
function makeEl(tag) {
  const listeners = new Map();
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    value: "",
    disabled: false,
    dataset: {},
    style: {},
    children: [],
    classList: makeClassList(),
    setAttribute(k, v) { this[k] = v; },
    getAttribute(k) { return this[k] === undefined ? null : this[k]; },
    addEventListener(t, fn) {
      if (!listeners.has(t)) listeners.set(t, []);
      listeners.get(t).push(fn);
    },
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...cs) { this.children = cs.slice(); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    focus() {},
  };
  return el;
}
function findAll(node, pred, out = []) {
  if (!node || typeof node !== "object") return out;
  if (pred(node)) out.push(node);
  for (const c of node.children || []) findAll(c, pred, out);
  return out;
}

const src = fs.readFileSync("static/js/screener.js", "utf8");
const sliceFn = (name) => {
  const start = src.indexOf("  function " + name + "(");
  assert(start !== -1, name + " missing");
  let i = src.indexOf("{", start);
  let depth = 0;
  for (; i < src.length; i += 1) {
    if (src[i] === "{") depth += 1;
    else if (src[i] === "}") {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error("unterminated " + name);
};
const parseFn = sliceFn("parseFiniteScreenerNumber");
const renderRows = sliceFn("renderTableRows");
const clearTimers = sliceFn("clearPendingScreenerRevertTimers");

const tbody = makeEl("tbody");
const ctx = {
  document: {
    createElement: (tag) => makeEl(tag),
    createDocumentFragment: () => makeEl("fragment"),
    getElementById: (id) => (id === "screenerTableBody" ? tbody : null),
  },
  setTimeout: () => 1,
  clearTimeout: () => {},
  requestAnimationFrame: (fn) => fn(),
  Number, parseFloat, isNaN, String, Array, Math,
  screenerRequestGeneration: 1,
  formatCurrency: (v) => String(v),
  formatMarketCap: (v) => String(v),
  csrfFetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true }) }),
  showToast: () => {},
  encodeURIComponent,
};
vm.runInNewContext(
  "const pendingScreenerRevertTimers = new Set();\n" + clearTimers + "\n" + parseFn + "\n" + renderRows +
    "; this.renderTableRows = renderTableRows;",
  ctx,
);
ctx.renderTableRows(
  [
    { symbol: "PART", market: "us", name: "Part", price: 10, change_percent: "2.5abc" },
    { symbol: "ARR", market: "us", name: "Arr", price: 10, change_percent: [1.2] },
    { symbol: "WS", market: "us", name: "Ws", price: 10, change_percent: "   " },
    { symbol: "OK", market: "us", name: "Ok", price: 10, change_percent: "1.25" },
  ],
  1,
);
const pctCells = findAll(tbody, (el) => el.tagName === "TD" && el.textContent.endsWith("%"));
assert.strictEqual(pctCells.length, 4);
assert.strictEqual(pctCells[0].textContent, "--%");
assert(pctCells[0].className.includes("neutral"));
assert.strictEqual(pctCells[1].textContent, "--%");
assert(pctCells[1].className.includes("neutral"));
assert.strictEqual(pctCells[2].textContent, "--%");
assert.strictEqual(pctCells[3].textContent, "+1.25%");
assert(pctCells[3].className.includes("plus"));
process.stdout.write("OK");
"""
    assert _run_node(script) == "OK"


def test_index_chip_formats_parsed_numbers_and_unknown_is_neutral() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const apiSrc = fs.readFileSync("static/js/api.js", "utf8");
const extract = (startMarker) => {
  const start = apiSrc.indexOf(startMarker);
  assert(start !== -1, startMarker + " missing");
  let i = apiSrc.indexOf("{", start);
  let depth = 0;
  for (; i < apiSrc.length; i += 1) {
    if (apiSrc[i] === "{") depth += 1;
    else if (apiSrc[i] === "}") {
      depth -= 1;
      if (depth === 0) return apiSrc.slice(start, i + 1);
    }
  }
  throw new Error("unterminated " + startMarker);
};
const parseBlock = apiSrc.slice(
  apiSrc.indexOf("const _parseFiniteIndexMetric ="),
  apiSrc.indexOf("const formatIndexNumber ="),
);
const fmtBlock = apiSrc.slice(
  apiSrc.indexOf("const formatIndexNumber ="),
  apiSrc.indexOf("function buildIndexChip("),
);
const updateChip = extract("function updateSingleIndexChip(chip, idx)");

function makeClassList() {
  const set = new Set();
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    contains: (c) => set.has(c),
  };
}
function makeEl() {
  return { className: "", textContent: "", classList: makeClassList(), style: {} };
}
const chipCtx = {
  Number, NaN, console, document: {},
  requestAnimationFrame: (cb) => cb(),
  clearTimeout: () => {},
  setTimeout: () => 1,
};
vm.runInNewContext(
  parseBlock + "\n" + fmtBlock + "\n" + updateChip +
    "\nthis.updateSingleIndexChip = updateSingleIndexChip;",
  chipCtx,
);

function renderChip(idx) {
  const els = {
    ".index-change": makeEl(),
    ".index-price": makeEl(),
    ".index-open": makeEl(),
    ".index-high": makeEl(),
    ".index-low": makeEl(),
    ".index-volume": makeEl(),
  };
  const chip = { querySelector: (sel) => els[sel] || null };
  chipCtx.updateSingleIndexChip(chip, idx);
  return els;
}

// float noise is rounded for display while sign follows the parsed value
const noisy = renderChip({
  price: 100,
  change: 0.30000000000000004,
  percent: -0.30000000000000004,
});
assert.strictEqual(noisy[".index-change"].textContent, "+0.3 (-0.3%)");
assert.strictEqual(noisy[".index-change"].className, "index-change pos");

// unknown change/percent stays neutral (was colored green "pos")
const unknown = renderChip({ price: 100, change: null, percent: null });
assert.strictEqual(unknown[".index-change"].textContent, "-- (--%)");
assert.strictEqual(unknown[".index-change"].className, "index-change");

// existing contract: percent-only negative renders without a plus sign
const pctOnly = renderChip({ price: 100, change: null, percent: -1.5 });
assert.strictEqual(pctOnly[".index-change"].textContent, "-- (-1.5%)");
assert.strictEqual(pctOnly[".index-change"].className, "index-change neg");
process.stdout.write("OK");
"""
    assert _run_node(script) == "OK"


def test_sparkline_handles_large_history_without_stack_overflow() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
const start = uiSrc.indexOf("const drawSparkline = (wrapper, data) => {");
assert(start !== -1, "drawSparkline missing");
let i = uiSrc.indexOf("{", start);
let depth = 0;
let end = -1;
for (; i < uiSrc.length; i += 1) {
  if (uiSrc[i] === "{") depth += 1;
  else if (uiSrc[i] === "}") {
    depth -= 1;
    if (depth === 0) { end = i + 1; break; }
  }
}
const fnSrc = uiSrc.slice(start, end) + "; this.drawSparkline = drawSparkline;";

let strokes = 0;
const gradient = { addColorStop() {} };
const ctx2d = {
  save() {}, scale() {}, clearRect() {}, createLinearGradient: () => gradient,
  beginPath() {}, moveTo() {}, bezierCurveTo() {}, lineTo() {}, closePath() {},
  fill() {}, stroke() { strokes += 1; }, restore() {},
};
const canvas = {
  width: 0, height: 0,
  getBoundingClientRect: () => ({ width: 220, height: 40 }),
  getContext: () => ctx2d,
};
const sparkline = { style: {}, setAttribute() {}, classList: { add() {}, remove() {} } };
const wrapper = {
  dataset: { stockKey: "us:BIG", marketContext: "dashboard" },
  __stockData: { change: 1 },
  querySelector: (sel) => (sel === ".spark-canvas" ? canvas : sel === ".sparkline" ? sparkline : null),
};
const sandbox = {
  window: { devicePixelRatio: 1 },
  setSparklineVisibility() {},
  getSparklineSignature() { return "sig"; },
  sparklineSignatureMap: new Map(),
  destroyChart() {},
  getColorSchemePreference: () => "us_standard",
  Number, Math, Array, Object, String,
};
vm.runInNewContext(fnSrc, sandbox);
// 150k finite points: Math.min(...prices) would throw RangeError before the fix
const big = new Array(150000);
for (let n = 0; n < big.length; n += 1) big[n] = 100 + (n % 50);
sandbox.drawSparkline(wrapper, big);
assert.strictEqual(strokes, 1, "sparkline must render large histories");
process.stdout.write("OK");
"""
    assert _run_node(script) == "OK"


def test_portfolio_modal_preview_guards_non_finite_total() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync("static/js/index_main.js", "utf8");
const start = src.indexOf("function updatePortfolioModalTotalCost() {");
assert(start !== -1, "updatePortfolioModalTotalCost missing");
let i = src.indexOf("{", start);
let depth = 0;
let end = -1;
for (; i < src.length; i += 1) {
  if (src[i] === "{") depth += 1;
  else if (src[i] === "}") {
    depth -= 1;
    if (depth === 0) { end = i + 1; break; }
  }
}
const fnSrc = src.slice(start, end) + "; this.updatePortfolioModalTotalCost = updatePortfolioModalTotalCost;";

const inputs = {
  "pf-shares-input": { value: "" },
  "pf-price-input": { value: "" },
  "pf-fx-rate-input": { value: "" },
  "pf-modal-total-cost": { textContent: "" },
};
const sandbox = {
  DOM: { get: (id) => inputs[id] || null },
  _currentPfStock: { market: "us", currency: "USD" },
  state: { exchangeRate: 150 },
  window: {},
};
vm.runInNewContext(fnSrc, sandbox);
function set(shares, price, fx, stock) {
  inputs["pf-shares-input"].value = shares;
  inputs["pf-price-input"].value = price;
  inputs["pf-fx-rate-input"].value = fx;
  sandbox._currentPfStock = stock || { market: "us", currency: "USD" };
  sandbox.updatePortfolioModalTotalCost();
  return inputs["pf-modal-total-cost"].textContent;
}
assert.strictEqual(set("1e308", "1e308", ""), "--");
const jpOverflow = set("1e308", "10", "", { market: "jp" });
assert.strictEqual(jpOverflow, "--");
const usdJpyOverflow = set("1e306", "10", "150");
assert(!usdJpyOverflow.includes("Infinity"), "JPY estimate must not render Infinity: " + usdJpyOverflow);
assert(usdJpyOverflow.includes("(約--円)"), usdJpyOverflow);
const normal = set("10", "100", "150");
assert(normal.includes("$1,000.00"), normal);
assert(normal.includes("150,000"), normal);
process.stdout.write("OK");
"""
    assert _run_node(script) == "OK"


def test_settings_verify_abort_and_supersede_preserve_owner_ui_state() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeClassList() {
  const set = new Set();
  const list = {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    contains: (c) => set.has(c),
    toggle: (c, f) => {
      const on = f === undefined ? !set.has(c) : Boolean(f);
      if (on) set.add(c); else set.delete(c);
      return on;
    },
    _setFromString: (str) => {
      set.clear();
      String(str || "").split(/\s+/).filter(Boolean).forEach((x) => set.add(x));
    },
  };
  return list;
}
function makeEl(tag) {
  const listeners = new Map();
  const classList = makeClassList();
  let className = "";
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    value: "",
    textContent: "",
    disabled: false,
    dataset: {},
    style: {},
    classList,
    get className() { return className; },
    set className(v) { className = String(v || ""); classList._setFromString(v); },
    setAttribute(k, v) { this[k] = v; },
    removeAttribute(k) { delete this[k]; },
    addEventListener(t, fn) {
      if (!listeners.has(t)) listeners.set(t, []);
      listeners.get(t).push(fn);
    },
    removeEventListener() {},
    dispatch(t, ev) {
      (listeners.get(t) || []).slice().forEach((fn) =>
        fn(ev || { preventDefault() {}, stopPropagation() {}, isComposing: false, key: "" }),
      );
    },
    appendChild() {},
    replaceChildren() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    focus() {},
    blur() {},
  };
  return el;
}

const domListeners = [];
const mistralBtn = makeEl("button");
const mistralStatus = makeEl("div");
const openaiBtn = makeEl("button");
const openaiStatus = makeEl("div");
const urlInput = makeEl("input");
const keyInput = makeEl("input");
urlInput.value = "http://localhost:11434/v1";
keyInput.value = "sk-test";
const providerRadios = [makeEl("input"), makeEl("input")];
const byId = {
  "verify-mistral-btn": mistralBtn,
  "mistral-verify-status": mistralStatus,
  "verify-openai-btn": openaiBtn,
  "openai-verify-status": openaiStatus,
  "openai-base-url-input": urlInput,
  "openai-api-key-input": keyInput,
};

const verifyCalls = [];
const sandbox = {
  document: {
    addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") domListeners.push(fn); },
    getElementById: (id) => byId[id] || null,
    querySelectorAll: (sel) => (sel === 'input[name="aiProvider"]' ? providerRadios : []),
    querySelector: () => null,
    createElement: (tag) => makeEl(tag),
    createTextNode: (t) => ({ nodeType: 3, textContent: String(t ?? "") }),
  },
  window: { addEventListener() {} },
  localStorage: { getItem: () => null, setItem: () => {} },
  navigator: {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  getColorSchemePreference: () => "us_standard",
  initThemeColorScheme: () => {},
  showSettingsMessage: () => {},
  showToast: () => {},
  logger: { error() {}, warn() {}, debug() {} },
  CONSTANTS: { refreshColors: () => {} },
  DEFAULT_SYMBOLS: { us: [], jp: [], idx: [] },
  getSortOrder: () => [],
  apiFetch: async () => ({ data: { stocks: { us: [], jp: [], idx: [] } } }),
  csrfFetch: (url, opts) => {
    if (String(url).includes("/api/credentials/verify")) {
      return new Promise((resolve, reject) => {
        const call = { url, opts, resolve, reject, signal: opts && opts.signal };
        verifyCalls.push(call);
        if (opts && opts.signal) {
          opts.signal.addEventListener("abort", () => {
            const err = new Error("aborted");
            err.name = "AbortError";
            reject(err);
          });
        }
      });
    }
    return Promise.resolve({ ok: true, status: 200, text: async () => "{}", json: async () => ({ ok: true }) });
  },
  AbortController, Promise, String, Number, Array, Object, Error, console,
};
sandbox.window = Object.assign(sandbox.window, sandbox);
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync("static/js/settings.js", "utf8"), sandbox, { filename: "settings.js" });
domListeners.forEach((fn) => fn());

async function flush() {
  for (let n = 0; n < 8; n += 1) await Promise.resolve();
  await new Promise((r) => setImmediate(r));
}

(async () => {
  // 1. Superseded Mistral verification: the aborted first call must not
  //    re-enable / re-label the button while call #2 is in flight.
  mistralBtn.dispatch("click");
  await flush();
  assert.strictEqual(verifyCalls.length, 1);
  assert.strictEqual(mistralBtn.disabled, true);
  mistralBtn.dispatch("click");
  await flush();
  assert.strictEqual(verifyCalls.length, 2);
  assert.strictEqual(verifyCalls[0].signal.aborted, true);
  assert.strictEqual(mistralBtn.disabled, true, "stale finally must not re-enable the button");
  assert.strictEqual(mistralBtn.textContent, "検証中...");
  verifyCalls[1].resolve({
    ok: true,
    status: 200,
    json: async () => ({ ok: true, message: "ok", tier_name: "free", model_count: 1 }),
  });
  await flush();
  assert.strictEqual(mistralBtn.disabled, false);
  assert.strictEqual(mistralBtn.textContent, "接続テスト & モデル確認");
  assert(mistralStatus.className.includes("success"), mistralStatus.className);

  // 2. Provider switch aborts an in-flight Mistral verification and the
  //    pending status is reset instead of being frozen on "照会中...".
  mistralBtn.dispatch("click");
  await flush();
  assert(mistralStatus.className.includes("pending"));
  assert(mistralStatus.textContent.includes("照会中"));
  providerRadios[1].dispatch("change", { target: { value: "openai_compatible" } });
  await flush();
  assert.strictEqual(mistralStatus.textContent, "検証を中断しました");
  assert(!mistralStatus.className.includes("pending"), mistralStatus.className);
  assert.strictEqual(mistralBtn.disabled, false);
  assert.strictEqual(mistralBtn.textContent, "接続テスト & モデル確認");

  // 3. Same abort path for the OpenAI-compatible verification.
  openaiBtn.dispatch("click");
  await flush();
  assert.strictEqual(openaiBtn.disabled, true);
  assert(openaiStatus.className.includes("pending"));
  providerRadios[0].dispatch("change", { target: { value: "mistral" } });
  await flush();
  assert.strictEqual(openaiStatus.textContent, "検証を中断しました");
  assert(!openaiStatus.className.includes("pending"), openaiStatus.className);
  assert.strictEqual(openaiBtn.disabled, false);
  assert.strictEqual(openaiBtn.textContent, "接続テスト & モデル取得");
  process.stdout.write("OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    assert _run_node(script) == "OK"


def test_setup_verify_abort_resets_pending_status() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEl() {
  const listeners = new Map();
  return {
    value: "", textContent: "", className: "", disabled: false, style: {},
    classList: { contains: (c) => String(this.className).split(/\s+/).includes(c) },
    addEventListener: (t, fn) => { listeners[t] = fn; },
    click() { if (listeners.click) listeners.click(); },
    focus() {},
    setAttribute() {},
    removeAttribute() {},
  };
}
const els = {
  apiKey: makeEl(),
  agentId: makeEl(),
  verifyMistralSetupBtn: makeEl(),
  mistralSetupVerifyStatus: makeEl(),
  openaiBaseUrl: makeEl(),
  openaiOpenAiKey: makeEl(),
  openaiApiKey: makeEl(),
  verifyOpenaiSetupBtn: makeEl(),
  openaiSetupVerifyStatus: makeEl(),
};
els.apiKey.value = "k".repeat(32);
const winListeners = new Map();
const sandbox = {
  document: {
    getElementById: (id) => els[id] || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  },
  window: {
    addEventListener: (t, fn) => { winListeners.set(t, fn); },
    location: { search: "", href: "" },
  },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { removeItem() {} },
  APP_CONFIG: {},
  MIN_KEY_LENGTHS: { mistral: 32, langsearch: 20, tavily: 5 },
  csrfFetch: (url, opts) => new Promise((resolve, reject) => {
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => {
        const err = new Error("aborted");
        err.name = "AbortError";
        reject(err);
      });
    }
  }),
  AbortController, Promise, String, Number, Array, Object, Error, console,
  setTimeout: () => 1, clearTimeout: () => {},
  clearLegacyBrowserCredentials() {},
  fetchWithTimeout: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  readJsonWithTimeout: async () => ({}),
  FAST_FETCH_TIMEOUT_MS: 10000,
  getApiMode: () => "chat",
};
sandbox.window.window = sandbox.window;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync("static/js/setup.js", "utf8"), sandbox, { filename: "setup.js" });

(async () => {
  const promise = sandbox.verifyMistralSetup();
  assert.strictEqual(els.verifyMistralSetupBtn.disabled, true);
  assert.strictEqual(els.mistralSetupVerifyStatus.textContent, "接続確認中...");
  const onPageHide = winListeners.get("pagehide");
  assert(onPageHide, "pagehide cleanup must be registered");
  onPageHide({ persisted: true });
  await promise;
  await Promise.resolve();
  assert.strictEqual(els.mistralSetupVerifyStatus.textContent, "接続確認を中断しました");
  assert.strictEqual(els.mistralSetupVerifyStatus.className, "verify-status");
  assert.strictEqual(els.verifyMistralSetupBtn.disabled, false);
  assert.strictEqual(els.verifyMistralSetupBtn.textContent, "接続テスト");
  process.stdout.write("OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    assert _run_node(script) == "OK"


def test_ai_portfolio_tolerates_non_array_items_and_null_entries() -> None:
    import importlib

    mod = importlib.import_module("tests.test_review_2026_12_29_frontend_ui_w12")
    harness = mod.AI_PORTFOLIO_HARNESS
    script = harness + r"""
(async () => {
  const app = bootAiPortfolio();
  (app.docListeners.get("DOMContentLoaded") || []).forEach((fn) => fn());
  await flush();
  const aiTab = app.byId.get("pf-mode-ai");
  aiTab.dispatch("click");
  await flush();
  assert.strictEqual(app.calls.generate.length, 1, "generate started once");

  // Malformed non-array items must render an empty portfolio, not throw and
  // turn into an "AI generation failed" error box.
  app.calls.generate[0].resolve(200, {
    ok: true,
    portfolio: { id: "bad-items", theme: "tech", title: "Bad", items: "oops" },
  });
  await flush();
  const stocks = app.byId.get("ai-portfolio-stocks");
  assert.strictEqual(app.byId.get("ai-pf-count").textContent, "0 銘柄");
  assert(
    !stocks.children.some((c) => c.className === "ai-error-box"),
    "non-array items must not surface as a generation failure",
  );
  assert(
    !app.toasts.some((t) => String(t).includes("生成に失敗")),
    "no error toast for recoverable payload shape: " + JSON.stringify(app.toasts),
  );

  // A valid array containing a null entry must skip the bad row and still
  // render the valid card.
  app.calls.generate[0].resolve; // keep reference; start a new generation
  const rebalanceBtn = app.byId.get("ai-pf-rebalance-btn");
  rebalanceBtn.dispatch("click");
  await flush();
  assert.strictEqual(app.calls.rebalance.length, 1);
  app.calls.rebalance[0].resolve(200, {
    ok: true,
    portfolio: {
      id: "null-entry",
      theme: "tech",
      title: "Mixed",
      items: [null, { symbol: "AAPL", market: "us", name: "Apple", weight_pct: 100, target_price: 150, rationale: "r" }],
    },
  });
  await flush();
  assert.strictEqual(app.byId.get("ai-pf-count").textContent, "1 銘柄");
  assert(
    !stocks.children.some((c) => c.className === "ai-error-box"),
    "null item entry must not abort the whole render",
  );
  process.stdout.write("aipf_ok");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    assert _run_node(script) == "aipf_ok"


def test_tradingview_script_timeout_recovers_like_load_error() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeClassList() {
  const set = new Set();
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    contains: (c) => set.has(c),
    toggle: (c, f) => {
      const on = f === undefined ? !set.has(c) : Boolean(f);
      if (on) set.add(c); else set.delete(c);
      return on;
    },
  };
}
function makeEl(tag, id) {
  const children = [];
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: id || "",
    isConnected: true,
    dataset: {},
    style: {},
    nonce: "",
    classList: makeClassList(),
    children,
    appendChild(c) { children.push(c); c.parentNode = el; return c; },
    removeChild(c) { const i = children.indexOf(c); if (i >= 0) children.splice(i, 1); },
    replaceChildren() { children.length = 0; },
    remove() {
      this.isConnected = false;
      if (this.parentNode) this.parentNode.removeChild(this);
      if (this._onRemoved) this._onRemoved(this);
    },
    querySelector(sel) {
      if (sel === "iframe") return null;
      if (sel === ".tv-load-error") {
        return children.find((c) => c.className === "tv-load-error") || null;
      }
      if (sel === "script[nonce]") return null;
      return null;
    },
    querySelectorAll() { return []; },
    getAttribute() { return null; },
    setAttribute(k, v) { this[k] = v; },
    removeAttribute() {},
    focus() {},
  };
  return el;
}

const chartContainer = makeEl("div", "tradingview-chart-container");
const tapeContainer = makeEl("div", "tradingview-ticker-tape-container");
const head = {
  children: [],
  appendChild(el) {
    this.children.push(el);
    el.parentNode = head;
    el._onRemoved = (e) => {
      const i = head.children.indexOf(e);
      if (i >= 0) head.children.splice(i, 1);
    };
  },
  removeChild(el) {
    const i = this.children.indexOf(el);
    if (i >= 0) this.children.splice(i, 1);
  },
};
const timers = new Map();
let timerSeq = 0;
const windowListeners = { message: new Set() };

const document = {
  body: { classList: { contains: () => false } },
  getElementById: (id) => {
    if (id === "tradingview-chart-container") return chartContainer;
    if (id === "tradingview-ticker-tape-container") return tapeContainer;
    if (id === "tv-script-js") return head.children.find((el) => el.id === "tv-script-js") || null;
    if (id === "tradingview-chart-container-inner") {
      return chartContainer.children.find((c) => c.id === "tradingview-chart-container-inner") || null;
    }
    return null;
  },
  createElement: (tag) => makeEl(tag),
  querySelector: () => null,
  head,
};

const windowObj = {
  addEventListener: (t, fn) => windowListeners[t]?.add(fn),
  removeEventListener: (t, fn) => windowListeners[t]?.delete(fn),
  setTimeout: (fn) => { const id = ++timerSeq; timers.set(id, fn); return id; },
  clearTimeout: (id) => { timers.delete(id); },
};
const sandbox = {
  window: windowObj,
  document,
  console: { log() {}, warn() {}, error() {} },
  setTimeout: windowObj.setTimeout,
  clearTimeout: windowObj.clearTimeout,
  Set, Map, Promise, String, JSON, Array, Number, Math, Object,
};
windowObj.window = windowObj;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync("static/js/tradingview_manager.js", "utf8"), sandbox);
const mgr = windowObj.TradingViewManager;

function fireAllTimers() {
  const pending = Array.from(timers.entries());
  timers.clear();
  pending.forEach(([, fn]) => fn());
}

// 1. Fullscreen chart: a hung tv.js load times out, is removed, detaches the
//    window message listener and shows the alert inside the container.
mgr.renderAdvancedChart("tradingview-chart-container", "AAPL", "NASDAQ");
const firstScript = head.children.find((el) => el.id === "tv-script-js");
assert(firstScript, "tv.js script must be appended");
assert.strictEqual(timers.size, 1, "tv.js load timeout must be armed");
assert.strictEqual(windowListeners.message.size, 1, "message listener attached");
fireAllTimers();
assert.strictEqual(firstScript.dataset.loadFailed, "true");
assert.strictEqual(document.getElementById("tv-script-js"), null, "hung script tag must be removed");
assert.strictEqual(windowListeners.message.size, 0, "message listener must be detached on timeout");
assert(chartContainer.querySelector(".tv-load-error"), "load error alert must be shown");
assert.strictEqual(timers.size, 0, "timeout must not reschedule itself");

// 2. Retry after timeout creates a fresh script (recovery path is reusable).
mgr.renderAdvancedChart("tradingview-chart-container", "AAPL", "NASDAQ");
const secondScript = head.children.find((el) => el.id === "tv-script-js");
assert(secondScript && secondScript !== firstScript, "retry must append a fresh script");

// 3. Ticker tape: hung embed script is cleaned up on timeout.
mgr.initTickerTape("tradingview-ticker-tape-container", undefined);
assert.strictEqual(tapeContainer.children.length, 1, "ticker tape widget appended");
assert(timers.size >= 1, "ticker tape load timeout must be armed");
fireAllTimers();
assert.strictEqual(tapeContainer.children.length, 0, "hung ticker tape is cleared on timeout");
process.stdout.write("OK");
"""
    assert _run_node(script) == "OK"
