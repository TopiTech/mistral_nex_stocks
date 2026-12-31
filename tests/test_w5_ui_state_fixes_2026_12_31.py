"""Regression tests for w5 UI/state/API-client fixes (2026-12-31).

Covers:
- accessibility-controller: selectedSymbol changes patch the screen-reader
  mirror table in place instead of rebuilding every row on each arrow key.
- chart.js prefetch: a purged/superseded prefetch must not overwrite cache or
  delete the newer in-flight task registered under the same cacheKey.
- settings.js moveStock: concurrent moves for different symbols must both be
  applied (starting a second move must not abort the first).
- heatmap.js 3D scene: a failed init must dispose the renderer it created and
  a retry must not leak the previous WebGL context.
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
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


def test_screen_reader_table_updates_selection_in_place() -> None:
    """Arrow-key selection must reuse rows; only a new stock list rebuilds."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeNode(tag) {
  const attrs = {};
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    children: [],
    className: "",
    _text: "",
    attrs,
    isConnected: true,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    appendChild(child) { this.children.push(child); child.parentNode = this; return child; },
    contains(target) {
      if (target === this) return true;
      return this.children.some((c) => c === target || (c.contains && c.contains(target)));
    },
  };
  Object.defineProperty(node, "textContent", {
    get() { return node._text; },
    set(v) { node._text = String(v); if (node._text === "") node.children = []; },
  });
  return node;
}

const sandbox = {
  window: {},
  document: { createElement: makeNode },
  console,
};
sandbox.window.ObservatoryDataAdapter = {
  formatPrice: (p) => "$" + p,
  formatMarketCap: (c) => "$" + c,
};
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync("static/js/experimental/accessibility-controller.js", "utf8"),
  sandbox,
);

const ctrl = Object.create(sandbox.window.AccessibilityController.prototype);
const container = makeNode("div");
ctrl.els = { srTableContainer: container };
ctrl._srTableCache = null;

const stocks = [
  { symbol: "AAPL", name: "Apple", price: 100, changePercent: 1.5, marketCap: 3e12, tier: "tier1" },
  { symbol: "MSFT", name: "Microsoft", price: 200, changePercent: -0.5, marketCap: 2e12, tier: "tier2" },
];
ctrl.updateScreenReaderTable({ stockList: stocks, selectedSymbol: "AAPL" });
const firstTable = container.children[0];
assert(firstTable, "table must be built");
const firstRows = firstTable.children[2].children;
assert.strictEqual(firstRows.length, 2);

ctrl.updateScreenReaderTable({ stockList: stocks, selectedSymbol: "MSFT" });
assert.strictEqual(container.children[0], firstTable, "selection change must reuse the table node");
assert.strictEqual(firstTable.children[0].textContent, "現在選択中の基準銘柄: MSFT");
assert.strictEqual(firstRows[0].className, "");
assert.strictEqual(firstRows[0].children[5].textContent, "tier1");
assert.strictEqual(firstRows[1].className, "sr-selected-row");
assert.strictEqual(firstRows[1].children[5].textContent, "中央（基準銘柄）");

// A brand-new stock list array still rebuilds (price/name updates apply).
const refreshed = stocks.map((s) => ({ ...s }));
ctrl.updateScreenReaderTable({ stockList: refreshed, selectedSymbol: "MSFT" });
assert.notStrictEqual(container.children[0], firstTable, "new stock list must rebuild the table");
console.log("OK");
"""
    assert _run_node(script) == "OK"


def test_prefetch_identity_prevents_stale_task_overwriting_or_clearing_newer_task() -> None:
    """After purge + re-add, old prefetch completion must leave the new task's slot and cache intact."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEl(tag, cls) {
  const classes = new Set((cls || "").split(/\s+/).filter(Boolean));
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    children: [],
    dataset: {},
    style: { setProperty() {}, removeProperty() {} },
    hidden: false,
    textContent: "",
    isConnected: true,
    classList: {
      add(...items) { items.forEach((c) => classes.add(c)); },
      remove(...items) { items.forEach((c) => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) { const next = force === undefined ? !classes.has(c) : Boolean(force); if (next) classes.add(c); else classes.delete(c); return next; },
    },
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren() { this.children = []; },
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    addEventListener() {},
    removeEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    getContext() { return { createLinearGradient: () => ({ addColorStop() {} }) }; },
  };
  return el;
}

function FakeChart() {
  this.destroy = () => {};
  this.update = () => {};
  this.resize = () => {};
}
FakeChart.register = () => {};

const storage = new Map();
const doc = {
  readyState: "complete",
  hidden: false,
  body: makeEl("body"),
  addEventListener() {},
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => makeEl("#text", "", t),
};
const win = {
  location: { pathname: "/", search: "" },
  APP_CONFIG: {},
  addEventListener() {},
  requestAnimationFrame(cb) { cb(); return 1; },
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
};
const ctx = {
  console,
  document: doc,
  window: win,
  APP_CONFIG: win.APP_CONFIG,
  localStorage: {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  },
  navigator: {},
  URLSearchParams,
  AbortController,
  Chart: FakeChart,
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  clearInterval() {},
  DOM: { get: () => null },
  fetch: async () => ({ ok: true, json: async () => ({ history: [] }) }),
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("static/js/utils.js", "utf8"), ctx, { filename: "utils.js" });
vm.runInContext(fs.readFileSync("static/js/state.js", "utf8"), ctx, { filename: "state.js" });
ctx.window.formatPtsPriceText = ctx.formatPtsPriceText;
vm.runInContext(fs.readFileSync("static/js/ui.js", "utf8"), ctx, { filename: "ui.js" });
vm.runInContext(fs.readFileSync("static/js/chart.js", "utf8"), ctx, { filename: "chart.js" });
ctx.window.getCurrencySymbol = ctx.getCurrencySymbol;

(async () => {
  const prefetchCache = vm.runInContext("historyPrefetchCache", ctx);
  const inFlight = vm.runInContext("historyPrefetchInFlight", ctx);
  prefetchCache.clear();
  inFlight.clear();

  const wrapper = makeEl("div", "stock-wrapper");
  wrapper.dataset.stockKey = "us:AAA";
  wrapper.dataset.market = "us";
  wrapper.__stockData = { symbol: "AAA", market: "us" };

  const resolvers = [];
  ctx.fetchStockHistoryPayload = () =>
    new Promise((resolve) => {
      resolvers.push(resolve);
    });

  ctx.prefetchStockHistory(wrapper, "3mo", "1d");
  const key = ctx.getHistoryPrefetchKey("us:AAA", "3mo", "1d");
  assert.strictEqual(inFlight.has(key), true);
  const firstToken = inFlight.get(key);

  // Purge (symbol removed) then re-add the symbol before the old request settles.
  ctx.purgeStockKeyCaches("us:AAA");
  assert.strictEqual(inFlight.has(key), false);
  ctx.prefetchStockHistory(wrapper, "3mo", "1d");
  assert.strictEqual(inFlight.has(key), true);
  const secondToken = inFlight.get(key);
  assert.notStrictEqual(secondToken, firstToken);
  assert.strictEqual(resolvers.length, 2);

  const oldPayload = {
    formattedData: [{ x: 1, price: 1 }],
    ohlcData: [{ x: 1, c: 1 }],
  };
  const newPayload = {
    formattedData: [{ x: 2, price: 2 }],
    ohlcData: [{ x: 2, c: 2 }],
  };

  resolvers[0](oldPayload);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.strictEqual(
    inFlight.get(key),
    secondToken,
    "stale completion must not delete the newer in-flight entry",
  );
  assert.strictEqual(
    prefetchCache.has(key),
    false,
    "stale completion must not populate the cache after purge+re-add",
  );

  resolvers[1](newPayload);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.strictEqual(inFlight.has(key), false);
  assert.strictEqual(prefetchCache.has(key), true);
  assert.strictEqual(prefetchCache.get(key).formattedData[0].x, 2);
  console.log("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"


def test_concurrent_move_stock_applies_both_moves() -> None:
    """A second moveStock on another symbol must not abort the first move."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const storage = new Map();
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  AbortController,
  document: {
    addEventListener() {},
    getElementById: () => null,
    querySelectorAll: () => [],
    querySelector: () => null,
  },
  window: { addEventListener() {}, location: { pathname: "/settings" } },
  localStorage: {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  },
  location: { href: "" },
  logger: { error() {}, warn() {}, info() {} },
  showToast() {},
  showSettingsMessage() {},
  DEFAULT_SYMBOLS: { us: [], jp: [], idx: [] },
  getSortOrder: () => JSON.parse(storage.get("sort_us") || "[]"),
};
const pending = [];
sandbox.apiFetch = (url, opts) =>
  new Promise((resolve, reject) => {
    pending.push(() =>
      resolve({
        data: {
          stocks: { us: [{ symbol: "AAPL" }, { symbol: "MSFT" }, { symbol: "NVDA" }] },
        },
      }),
    );
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => {
        const err = new Error("aborted");
        err.name = "AbortError";
        reject(err);
      });
    }
  });
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync("static/js/settings.js", "utf8"), sandbox, {
  filename: "settings.js",
});
// renderList touches DOM elements this harness does not model.
sandbox.renderList = () => {};
sandbox.renderStocksError = () => {};

(async () => {
  const p1 = sandbox.moveStock("us", "MSFT", -1);
  const p2 = sandbox.moveStock("us", "NVDA", -1);
  assert.strictEqual(pending.length, 2, "both moves should issue their own fetch");
  pending[0]();
  await new Promise((r) => setTimeout(r, 0));
  pending[1]();
  await Promise.all([p1, p2]);
  const saved = JSON.parse(storage.get("sort_us") || "[]");
  assert.deepStrictEqual(
    saved,
    ["MSFT", "NVDA", "AAPL"],
    "both concurrent moves must be applied in order (got " + JSON.stringify(saved) + ")",
  );
  console.log("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"


def test_heatmap_failed_3d_init_disposes_renderer_and_retry_does_not_leak() -> None:
    """A throwing init must dispose its WebGL renderer; the retry must own the only canvas."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeElement(tag) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: "",
    children: [],
    dataset: {},
    style: {},
    hidden: false,
    disabled: false,
    title: "",
    clientWidth: 1000,
    clientHeight: 600,
    _text: "",
    classList: {
      add(...items) { items.forEach((c) => classes.add(c)); },
      remove(...items) { items.forEach((c) => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) { const on = force === undefined ? !classes.has(c) : Boolean(force); if (on) classes.add(c); else classes.delete(c); return on; },
    },
    appendChild(child) { this.children.push(child); child.parentNode = this; return child; },
    replaceChildren(...nodes) { this.children = []; nodes.forEach((n) => this.appendChild(n)); },
    append(...nodes) { nodes.forEach((n) => this.appendChild(n)); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener() {},
    dispatchEvent(evt) { (listeners[evt.type] || []).forEach((fn) => fn(evt)); },
    click() { (listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} })); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    contains(target) { return target === this; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 1000, height: 600, bottom: 600, right: 1000 }; },
  };
  Object.defineProperty(el, "textContent", {
    get() { return el._text; },
    set(v) { el._text = String(v); if (el._text === "") el.children = []; },
  });
  return el;
}

const ids = new Map();
function reg(tag, id) {
  const el = makeElement(tag);
  el.id = id;
  ids.set(id, el);
  return el;
}
const canvas2d = reg("div", "heatmap-canvas");
const canvas3d = reg("div", "heatmap-3d-canvas");
const btn2d = reg("button", "view-2d");
const btn3d = reg("button", "view-3d");
const controls3d = reg("div", "heatmap-3d-controls");
const toggleUs = reg("button", "toggle-us");
const toggleJp = reg("button", "toggle-jp");
const body = makeElement("body");
body.querySelector = () => null;

let domReady = null;
const renderers = [];
let orbitControlsShouldThrow = true;

const sandbox = {
  console,
  AbortController,
  setTimeout,
  clearTimeout,
  requestAnimationFrame() { return 1; },
  cancelAnimationFrame() {},
  showToast() {},
  logger: { error() {}, warn() {}, info() {} },
  toFiniteNumber: (v, fb = 0) => (Number.isFinite(Number(v)) ? Number(v) : fb),
  formatNumber: (v) => "$" + Number(v || 0).toFixed(2),
  formatCompact: (v) => String(v || 0),
  getColorSchemePreference: () => "us_standard",
  apiFetch: async () => ({ data: { stocks: [] } }),
  document: {
    body,
    addEventListener(type, fn) { if (type === "DOMContentLoaded") domReady = fn; },
    getElementById: (id) => ids.get(id) || null,
    createElement: (tag) => makeElement(tag),
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  window: {
    innerWidth: 1280,
    innerHeight: 800,
    devicePixelRatio: 1,
    location: { href: "" },
    addEventListener() {},
    removeEventListener() {},
  },
  THREE: {
    PCFSoftShadowMap: 1,
    Scene: function () { this.add = () => {}; this.remove = () => {}; },
    Color: function () {},
    FogExp2: function () {},
    PerspectiveCamera: function () { this.position = { set() {} }; this.updateProjectionMatrix = () => {}; },
    WebGLRenderer: function () {
      const rec = { disposeCalls: 0, forceLossCalls: 0, domElement: makeElement("canvas") };
      rec.domElement.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1000, height: 600 });
      rec.domElement.clientWidth = 1000;
      rec.domElement.clientHeight = 600;
      this.domElement = rec.domElement;
      this.shadowMap = {};
      this.setSize = () => {};
      this.setPixelRatio = () => {};
      this.render = () => {};
      this.dispose = () => { rec.disposeCalls += 1; };
      this.forceContextLoss = () => { rec.forceLossCalls += 1; };
      renderers.push(rec);
    },
    OrbitControls: function () {
      if (orbitControlsShouldThrow) throw new Error("OrbitControls failed");
      this.update = () => {};
      this.dispose = () => {};
    },
    AmbientLight: function () {},
    DirectionalLight: function () { this.position = { set() {} }; },
    GridHelper: function () { this.position = { y: 0 }; },
    Raycaster: function () { this.setFromCamera = () => {}; this.intersectObjects = () => []; },
    Vector2: function () {},
  },
};
sandbox.window.window = sandbox.window;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync("static/js/heatmap.js", "utf8"), sandbox, {
  filename: "heatmap.js",
});
domReady();

(async () => {
  await new Promise((r) => setTimeout(r, 10));
  // First 3D init fails inside OrbitControls after the WebGLRenderer exists.
  btn3d.click();
  assert.strictEqual(renderers.length, 1, "first init creates one renderer");
  assert.strictEqual(renderers[0].disposeCalls, 1, "failed init must dispose its renderer");
  assert.strictEqual(renderers[0].forceLossCalls, 1, "failed init must release the WebGL context");
  assert.strictEqual(canvas3d.children.length, 0, "failed init must detach the renderer canvas");

  // Retry succeeds and owns the only canvas/context.
  orbitControlsShouldThrow = false;
  btn3d.click();
  assert.strictEqual(renderers.length, 2, "retry creates a fresh renderer");
  assert.strictEqual(renderers[0].disposeCalls, 1, "old renderer stays disposed");
  assert.strictEqual(renderers[1].disposeCalls, 0, "new renderer stays live");
  assert.strictEqual(
    canvas3d.children.includes(renderers[0].domElement),
    false,
    "the failed renderer's canvas must be gone",
  );
  assert.strictEqual(
    canvas3d.children.includes(renderers[1].domElement),
    true,
    "the retry renderer canvas must be attached",
  );
  assert.strictEqual(
    canvas3d.children.filter((c) => c.tagName === "CANVAS").length,
    1,
    "only one renderer canvas may remain",
  );
  console.log("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"
