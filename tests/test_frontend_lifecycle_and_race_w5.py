"""W5 regression tests: frontend lifecycle, race, and error-boundary fixes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

_EXTRACT_FNS = r"""
function extractFn(src, marker) {
  const idx = src.indexOf(marker);
  if (idx === -1) throw new Error("Missing marker: " + marker);
  let i = src.indexOf("(", idx), p = 0, seen = false;
  for (; i < src.length; i++) {
    if (src[i] === "(") { p++; seen = true; }
    else if (src[i] === ")") { p--; if (seen && p === 0) break; }
  }
  const open = src.indexOf("{", i);
  let d = 0, inStr = null, esc = false, inLine = false, inBlk = false;
  for (let j = open; j < src.length; j++) {
    const ch = src[j], next = src[j + 1] || "";
    if (inLine) { if (ch === "\n") inLine = false; continue; }
    if (inBlk) { if (ch === "*" && next === "/") { inBlk = false; j++; } continue; }
    if (esc) { esc = false; continue; }
    if (inStr) {
      if (ch === "\\") esc = true;
      else if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === "/" && next === "/") { inLine = true; j++; continue; }
    if (ch === "/" && next === "*") { inBlk = true; j++; continue; }
    if (ch === '"' || ch === "'" || ch === "\x60") { inStr = ch; continue; }
    if (ch === "{") d++;
    else if (ch === "}") { d--; if (d === 0) return src.slice(idx, j + 1); }
  }
  throw new Error("Unbalanced: " + marker);
}
"""


def _run_node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for frontend regression tests")
    proc = subprocess.run(
        [node, "-"],
        cwd=ROOT,
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


def test_indices_poll_skips_tick_while_request_is_in_flight() -> None:
    """FE-01 class: a poll slower than its interval must complete, not be re-aborted each tick."""
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const apiSrc = fs.readFileSync("static/js/api.js", "utf8");

let intervalCb = null;
let fetchCalls = 0;
let barUpdates = 0;
let pending = null;
const ctx = {
  document: { hidden: false },
  AbortController,
  $logger: { warn() {} },
  _loadIndicesInterval: null,
  _indicesFetchGeneration: 0,
  setInterval(fn) { intervalCb = fn; return 77; },
  clearInterval() {},
  updateIndicesBar() { barUpdates += 1; },
  apiFetch(url, opts) {
    fetchCalls += 1;
    return new Promise((resolve) => { pending = { resolve, opts }; });
  },
};
vm.createContext(ctx);
vm.runInContext(
  extractFn(apiSrc, "async function loadIndicesLoop(") + "\n" +
    extractFn(apiSrc, "function stopLoadIndicesLoop("),
  ctx,
);

(async () => {
  ctx.loadIndicesLoop();
  assert.strictEqual(fetchCalls, 1, "initial fetch starts once");
  const firstController = ctx.loadIndicesLoop._abortController;
  assert.ok(firstController, "controller stored for teardown");
  assert.strictEqual(typeof intervalCb, "function");

  intervalCb();
  intervalCb();
  assert.strictEqual(fetchCalls, 1, "in-flight ticks must not start another request");
  assert.strictEqual(
    firstController.signal.aborted,
    false,
    "an interval tick must not abort the in-flight request",
  );

  pending.resolve({ data: { N225: { price: 40000 } } });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(barUpdates, 1, "the slow response is applied once it resolves");
  assert.strictEqual(ctx.loadIndicesLoop._abortController, null, "in-flight marker cleared");

  intervalCb();
  const second = pending.opts;
  assert.strictEqual(fetchCalls, 2, "next tick fetches after the previous completed");
  ctx.stopLoadIndicesLoop();
  assert.strictEqual(second.signal.aborted, true, "stop still aborts the in-flight request");
  process.stdout.write("ok");
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out == "ok"


_STATE_CTX = r"""
const noop = () => {};
function makeStateContext() {
  const ctx = {
    console, JSON, Math, Object, Array, String, Number, Boolean, Date,
    Map, Set, WeakMap, Promise, Error, Intl,
    performance: { now: () => 0 },
    setTimeout: () => 0,
    clearTimeout: noop,
    setInterval: () => 0,
    clearInterval: noop,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: noop,
    localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    APP_CONFIG: {},
    DEFAULT_SYMBOLS: { us: [], jp: [], idx: [] },
    document: {
      documentElement: {},
      readyState: "complete",
      hidden: false,
      addEventListener: noop,
      removeEventListener: noop,
      querySelector: () => null,
      querySelectorAll: () => [],
      getElementById: () => null,
      createElement: () => ({
        classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
        style: {}, appendChild: noop, setAttribute: noop, removeAttribute: noop,
      }),
      body: { classList: { add: noop, remove: noop, toggle: noop } },
    },
    window: {
      addEventListener: noop,
      removeEventListener: noop,
      requestAnimationFrame: (fn) => { fn(0); return 1; },
      cancelAnimationFrame: noop,
      getComputedStyle: () => ({ getPropertyValue: () => "" }),
      matchMedia: () => ({ matches: false, addEventListener: noop }),
      location: { href: "" },
    },
    IntersectionObserver: class { observe() {} unobserve() {} disconnect() {} },
    ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
    logger: { warn: noop, info: noop, debug: noop, error: noop },
    CSS: { escape: (s) => String(s) },
  };
  ctx.globalThis = ctx;
  return ctx;
}
"""


def test_replace_stock_notifies_subscribers_with_true_previous_snapshot() -> None:
    out = _run_node(r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
""" + _STATE_CTX + r"""
const ctx = makeStateContext();
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("static/js/state.js", "utf8"), ctx);

const first = { symbol: "AAPL", market: "us", price: 100 };
const second = { symbol: "AAPL", market: "us", price: 120 };
const stateManager = ctx.window.state;
stateManager.updateStocks({ us: [first], jp: [], idx: [] });
const events = [];
stateManager.subscribe("stocks", (newValue, oldValue) => events.push({ newValue, oldValue }));
const replaced = stateManager.replaceStock("us", "AAPL", second);
assert.strictEqual(replaced, true);
assert.strictEqual(events.length, 1, "one notification per replace");
const ev = events[0];
assert.notStrictEqual(ev.newValue, ev.oldValue, "oldValue must be a distinct snapshot");
assert.strictEqual(ev.newValue.us[0], second, "newValue carries the replacement row");
assert.strictEqual(ev.oldValue.us[0], first, "oldValue keeps the pre-mutation row");
assert.strictEqual(ev.newValue.us[0].price, 120);
assert.strictEqual(ev.oldValue.us[0].price, 100);
assert.strictEqual(ctx.getStockByKey("us:AAPL"), second, "lookup index follows the replacement");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_realtime_tombstone_removal_notifies_state_subscribers() -> None:
    out = _run_node(r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
""" + _STATE_CTX + r"""
const ctx = makeStateContext();
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("static/js/state.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("static/js/realtime_client.js", "utf8"), ctx);
assert.ok(ctx.window.realtimeClient, "realtime client initialised on readyState=complete");

ctx.window.state.updateStocks({
  us: [{ symbol: "AAA", market: "us", price: 100 }],
  jp: [{ symbol: "AAA", market: "jp", price: 200 }],
  idx: [],
});
const events = [];
ctx.window.state.subscribe("stocks", (newValue, oldValue) => events.push({ newValue, oldValue }));
ctx.window.realtimeClient.handleDeltas({ AAA: { symbol: "AAA", market: "jp", _removed: true } });
assert.strictEqual(events.length, 1, "removal must notify stocks subscribers through the setter");
assert.strictEqual(ctx.getStockByKey("jp:AAA"), null, "jp:AAA removed from lookup index");
assert.strictEqual(ctx.getStockByKey("us:AAA").price, 100, "other market entry survives");
assert.strictEqual(events[0].newValue.jp.length, 0);
assert.strictEqual(events[0].oldValue.jp.length, 1, "previous snapshot preserved for diffing");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_set_button_loading_preserves_original_child_nodes_and_reset_does_not_blank_plain_button() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const utilsSrc = fs.readFileSync("static/js/utils.js", "utf8");

function makeButton() {
  return {
    disabled: false,
    dataset: {},
    childNodes: [],
    appendChild(node) { this.childNodes.push(node); return node; },
    replaceChildren(...nodes) { this.childNodes = nodes.slice(); },
    get textContent() { return this.childNodes.map((n) => n.textContent).join(""); },
    set textContent(value) {
      const text = value === null || value === undefined ? "" : String(value);
      this.childNodes = text ? [{ nodeType: 3, textContent: text }] : [];
    },
  };
}
const ctx = {
  document: {
    createElement(tag) { return { tagName: tag.toUpperCase(), className: "", textContent: "" }; },
    createTextNode(text) { return { nodeType: 3, textContent: String(text) }; },
  },
};
vm.createContext(ctx);
vm.runInContext(
  extractFn(utilsSrc, "function setButtonLoading(") + "\n" +
    extractFn(utilsSrc, "function resetButton("),
  ctx,
);

const btn = makeButton();
const iconSpan = { tagName: "SPAN", textContent: "\u{1F504}" };
const label = { nodeType: 3, textContent: " リアルタイム更新" };
btn.childNodes = [iconSpan, label];

ctx.setButtonLoading(btn, "検索中...");
assert.strictEqual(btn.disabled, true);
assert.strictEqual(btn.textContent, "検索中...");
assert.ok(!btn.childNodes.includes(iconSpan), "loading replaces the children");
ctx.setButtonLoading(btn, "要約中...");
assert.strictEqual(btn.textContent, "要約中...");
ctx.resetButton(btn);
assert.strictEqual(btn.disabled, false);
assert.strictEqual(btn.childNodes[0], iconSpan, "original icon element is restored");
assert.strictEqual(btn.childNodes[1], label, "original text node is restored");
assert.strictEqual(btn.textContent, "\u{1F504} リアルタイム更新");
assert.ok(!("originalText" in btn.dataset), "saved state cleared after reset");

const plain = makeButton();
plain.childNodes = [{ nodeType: 3, textContent: "保存" }];
ctx.resetButton(plain);
assert.strictEqual(plain.textContent, "保存", "plain button label preserved");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_check_alerts_tolerates_malformed_chart_data_and_triggers_on_valid_ma_cross() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const src = fs.readFileSync("static/js/index_main.js", "utf8");

const alertsCfg = { "us:NVDA": { maCross: true, triggeredMaCrossUp: false, triggeredMaCrossDown: false } };
const toasts = [];
const ctx = {
  Number,
  makeStockKey: (m, s) => m + ":" + s,
  getAlertsConfig: () => alertsCfg,
  saveAlertsConfig: () => {},
  showToast: (msg) => toasts.push(msg),
  showBrowserNotification: () => {},
};
vm.createContext(ctx);
vm.runInContext(extractFn(src, "function checkAlerts("), ctx);

for (const chartData of [[null], [42], [{ ma5: null }], [{ ma5: "x" }]]) {
  ctx.checkAlerts({ symbol: "NVDA", market: "us", price: 150, chart_data: chartData }, 140);
}
assert.strictEqual(toasts.length, 0, "no alert from malformed chart_data");

toasts.length = 0;
ctx.checkAlerts({ symbol: "NVDA", market: "us", price: 160, chart_data: [{ ma5: 155 }] }, 150);
assert.strictEqual(toasts.length, 1, "valid MA5 up-cross fires");
assert.ok(toasts[0].includes("5日移動平均線を上抜けました"), "expected MA cross toast: " + toasts[0]);
assert.strictEqual(alertsCfg["us:NVDA"].triggeredMaCrossUp, true);
process.stdout.write("ok");
""")
    assert out == "ok"


def test_update_stock_ui_continues_rendering_when_alert_evaluation_throws() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");

const priceEl = { textContent: "", classList: { toggle() {}, add() {}, remove() {} } };
const wrapper = {
  isConnected: true,
  dataset: { stockKey: "us:AAPL", marketContext: "us", lastDataHash: "old" },
  __stockData: { symbol: "AAPL", market: "us", price: 1 },
  querySelector(sel) { return sel === ".compact-price" ? priceEl : null; },
  querySelectorAll() { return []; },
};
const warnings = [];
const ctx = {
  Date, Number, Array, Map,
  setTimeout: () => 1,
  clearTimeout: () => {},
  requestAnimationFrame() { return 1; },
  document: { getElementById: () => null, querySelector: () => null },
  stockRealtimeUpdateAt: new Map(),
  checkAlerts() { throw new TypeError("Cannot read properties of null (reading 'ma5')"); },
  updateOpenStockDetailDrawerHeader() {},
  hasFreshSparklineData: () => false,
  setSparklineVisibility() {},
  updatePortfolioInfoElements() {},
  isSparklineHidden: () => true,
  shouldUpdateSparkline: () => false,
  isElementInViewport: () => false,
  isStockDetailsCacheFresh: () => false,
  stockDetailsCache: new Map(),
  renderDetailExtras() {},
  triggerPriceFlash() {},
  formatStockChangeMetrics: () => ({ className: "compact-change", text: "--", ariaLabel: "--" }),
  getCurrencySymbol: () => "$",
  formatPrice: (v) => String(v),
  stockRenderHash: () => "new-hash",
  drawPnLChart() {},
  chartInstances: new Map(),
  getChartPref: () => "3mo",
  logger: { warn(...args) { warnings.push(args); } },
};
vm.createContext(ctx);
vm.runInContext(extractFn(uiSrc, "function updateStockUI("), ctx);

ctx.updateStockUI(wrapper, { symbol: "AAPL", market: "us", price: 123.45, chart_data: [] });
assert.strictEqual(priceEl.textContent, "123.45", "price render continues after alert failure");
assert.strictEqual(wrapper.dataset.lastDataHash, "new-hash");
assert.strictEqual(warnings.length, 1, "alert failure is logged, not swallowed silently");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_toggle_detail_cancels_pending_scroll_and_transition_on_early_close() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");

let nextId = 1;
const timers = new Map();
const setTimeoutFake = (fn, ms) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
const clearTimeoutFake = (id) => { timers.delete(id); };
function runTimersByDelay(target) {
  for (const [id, t] of Array.from(timers)) {
    if (t.ms === target) { timers.delete(id); t.fn(); }
  }
}
function runAllTimers() {
  for (const [id, t] of Array.from(timers)) { timers.delete(id); t.fn(); }
}
function makeClassList() {
  const s = new Set();
  return {
    add(...x) { x.forEach((i) => s.add(i)); },
    remove(...x) { x.forEach((i) => s.delete(i)); },
    toggle(x, f) { const n = f === undefined ? !s.has(x) : !!f; n ? s.add(x) : s.delete(x); return n; },
    contains: (x) => s.has(x),
  };
}

const listeners = { transitionend: new Set() };
let scrollCalls = 0;
const wrapper = {
  dataset: { stockKey: "us:AAPL" },
  __stockData: { symbol: "AAPL", market: "us", price: 100 },
  classList: makeClassList(),
  querySelector: (sel) => (sel === ".detail-panel" ? detail : null),
  scrollIntoView() { scrollCalls += 1; },
};
const detail = {
  classList: makeClassList(),
  dataset: {},
  addEventListener(type, fn) { (listeners[type] = listeners[type] || new Set()).add(fn); },
  removeEventListener(type, fn) { listeners[type] && listeners[type].delete(fn); },
  querySelector: () => null,
  querySelectorAll: () => [],
  closest: (sel) => (sel === ".stock-wrapper" ? wrapper : null),
};
const ctx = {
  document: { querySelectorAll: () => [], querySelector: () => null, getElementById: () => null },
  window: { matchMedia: () => ({ matches: false }) },
  setTimeout: setTimeoutFake,
  clearTimeout: clearTimeoutFake,
  getTransitionFallbackMs: () => 500,
  compactStockCardLayout() {},
  clearStockCardMinHeights() {},
  detailCloseGeneration: new WeakMap(),
  resolveCardChartParams: () => ({ period: "3mo", interval: "auto" }),
  refreshStockChart: () => Promise.resolve(),
  ensureStockDetails: () => Promise.resolve(),
};
vm.createContext(ctx);
vm.runInContext(
  extractFn(uiSrc, "function toggleDetail(") + "\n" +
    extractFn(uiSrc, "function closeDetailPanel(") + "\n" +
    extractFn(uiSrc, "function cancelScheduledDestroy("),
  ctx,
);

ctx.toggleDetail(wrapper);
assert.ok(detail.classList.contains("open"), "panel opened");
ctx.closeDetailPanel(detail);
assert.ok(!detail.classList.contains("open"), "panel closed");
runAllTimers();
assert.strictEqual(scrollCalls, 0, "cancelled scroll must not scroll after close");
assert.strictEqual((listeners.transitionend || new Set()).size, 0, "no transition listener leaked");

ctx.toggleDetail(wrapper);
runTimersByDelay(100);
assert.strictEqual(scrollCalls, 1, "open panel scrolls once");
ctx.closeDetailPanel(detail);
runAllTimers();
assert.strictEqual((listeners.transitionend || new Set()).size, 0, "listeners cleaned after close");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_ai_drawer_focus_timer_is_cancelled_by_close_and_generation() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");

let nextId = 1;
const timers = new Map();
const ctxSetTimeout = (fn, ms) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
const ctxClearTimeout = (id) => { timers.delete(id); };
function runAllTimers() {
  for (const [id, t] of Array.from(timers)) { timers.delete(id); t.fn(); }
}
function makeEl(initialClasses) {
  const s = new Set(initialClasses || []);
  const attrs = {};
  return {
    classList: {
      add(...x) { x.forEach((i) => s.add(i)); },
      remove(...x) { x.forEach((i) => s.delete(i)); },
      contains: (x) => s.has(x),
    },
    attrs,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    appendChild() {},
    replaceChildren() {},
    contains: () => false,
    focus() {},
  };
}
const overlay = makeEl(["hidden"]);
const inputEl = makeEl([]);
inputEl.value = "";
let focusCalls = 0;
inputEl.focus = () => { focusCalls += 1; };
const els = {
  "ai-drawer-overlay": overlay,
  "aiDrawerInput": inputEl,
  "sendAiDrawerBtn": makeEl([]),
  "ai-drawer-symbol": makeEl([]),
  "ai-drawer-name": makeEl([]),
  "ai-drawer-chat-messages": makeEl([]),
};
class FakeHTMLElement {}
const ctx = {
  HTMLElement: FakeHTMLElement,
  document: {
    activeElement: null,
    getElementById: (id) => els[id] || null,
    createElement: () => makeEl([]),
    createTextNode: () => ({}),
  },
  setTimeout: ctxSetTimeout,
  clearTimeout: ctxClearTimeout,
  lockBodyScroll() {},
  unlockBodyScroll() {},
  aiDrawerSendGeneration: 0,
  aiDrawerAbortController: null,
  aiDrawerTrigger: null,
  currentDrawerSymbol: "",
  currentDrawerName: "",
  currentDrawerMarket: "us",
};
vm.createContext(ctx);
vm.runInContext(
  extractFn(uiSrc, "function openAiDrawer(") + "\n" +
    extractFn(uiSrc, "function closeAiDrawer("),
  ctx,
);

ctx.openAiDrawer("AAPL", "Apple", "us");
assert.strictEqual(timers.size, 1, "focus timer scheduled on open");
ctx.closeAiDrawer();
runAllTimers();
assert.strictEqual(focusCalls, 0, "closing before the 200ms focus timer must cancel focus");

ctx.openAiDrawer("AAPL", "Apple", "us");
const stale = Array.from(timers.values())[0];
ctx.closeAiDrawer();
ctx.openAiDrawer("MSFT", "Microsoft", "us");
stale.fn();
assert.strictEqual(focusCalls, 0, "stale generation focus callback is ignored");
runAllTimers();
assert.strictEqual(focusCalls, 1, "the current open focus timer still focuses the input");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_bulk_analyze_hide_timer_does_not_blank_new_status() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");

let nextId = 1;
const timers = new Map();
const setTimeoutFake = (fn, ms) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
const clearTimeoutFake = (id) => { timers.delete(id); };
function runAllTimers() {
  for (const [id, t] of Array.from(timers)) { timers.delete(id); t.fn(); }
}
const classes = new Set();
const box = {
  textContent: "",
  classList: {
    add(...x) { x.forEach((i) => classes.add(i)); },
    remove(...x) { x.forEach((i) => classes.delete(i)); },
    contains: (x) => classes.has(x),
  },
  set className(v) { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); },
  get className() { return Array.from(classes).join(" "); },
  querySelector: () => null,
  querySelectorAll: () => [],
  appendChild() {},
  replaceChildren() {},
};
const ctx = {
  DOM: { get: (id) => (id === "bulkAnalyzeStatus" ? box : null) },
  document: { createElement: () => ({ className: "", textContent: "", appendChild() {}, setAttribute() {}, addEventListener() {} }) },
  setTimeout: setTimeoutFake,
  clearTimeout: clearTimeoutFake,
};
vm.createContext(ctx);
vm.runInContext(
  "let bulkAnalyzeStatusHideTimer = null;\n" +
    extractFn(uiSrc, "function hideBulkAnalyzeStatus(") + "\n" +
    extractFn(uiSrc, "function setBulkAnalyzeStatus("),
  ctx,
);

ctx.hideBulkAnalyzeStatus();
assert.strictEqual(timers.size, 1, "hide schedules delayed cleanup");
ctx.setBulkAnalyzeStatus("分析中です", "running");
assert.strictEqual(timers.size, 0, "showing a new status cancels the pending hide timer");
assert.strictEqual(box.textContent, "分析中です");
runAllTimers();
assert.strictEqual(box.textContent, "分析中です", "stale hide timer cannot blank the new status");
process.stdout.write("ok");
""")
    assert out == "ok"


def test_settings_and_ai_portfolio_error_state_and_shared_inflight_contracts() -> None:
    settings = (ROOT / "static/js/settings.js").read_text(encoding="utf-8")
    ai_portfolio = (ROOT / "static/js/ai_portfolio.js").read_text(encoding="utf-8")
    api = (ROOT / "static/js/api.js").read_text(encoding="utf-8")

    assert "認証設定の読み込みに失敗しました。" in settings
    assert "modelGrid.querySelector('input[name=\"mistralModel\"]')" in settings
    assert 'retryBtn.textContent = "再試行"' in settings
    assert "await loadStocks();\n    showToast(" in settings

    assert "if (addBtn.disabled) return;\n        if (isCopyingPortfolio) return;" in ai_portfolio
    assert "isCopyingPortfolio = true;\n        addBtn.disabled = true;" in ai_portfolio
    assert "isCopyingPortfolio = false;\n          addBtn.disabled = false;\n          syncActionButtonStates();" in ai_portfolio
    assert "currentAiPortfolio = data.portfolio;\n            // The saved response carries the id/title" in ai_portfolio
    assert "renderAiPortfolio(currentAiPortfolio);\n            renderSavedAiPortfolios();" in ai_portfolio

    assert "追加は完了しましたが一覧の更新に失敗しました" in api
    assert "Add stock succeeded but list refresh failed:" in api



def test_add_stock_refresh_failure_is_not_reported_as_add_failure() -> None:
    out = _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const apiSrc = fs.readFileSync("static/js/api.js", "utf8");
const toasts = [];
const ctx = {
  normalizeSymbolForMarketClient: (s) => String(s).trim().toUpperCase(),
  pendingAddSymbols: new Set(),
  apiFetch: async () => ({ data: { ok: true } }),
  showToast: (msg) => toasts.push(msg),
  setActiveTab() {},
  DOM: { get: () => null },
  fetchInitialStocks: async () => { throw new Error("refresh down"); },
  $logger: { warn() {}, error() {} },
  APIErrorType: { ABORTED: "aborted" },
};
vm.createContext(ctx);
vm.runInContext(extractFn(apiSrc, "async function addStock("), ctx);

(async () => {
  await ctx.addStock("AAPL", "Apple", "us");
  assert.ok(toasts.some((t) => t.includes("追加しました")), "success toast shown");
  assert.ok(
    toasts.some((t) => t.includes("追加は完了しましたが一覧の更新に失敗しました")),
    "refresh failure gets its own warning",
  );
  assert.ok(
    !toasts.some((t) => t.includes("追加エラー")),
    "a post-success refresh error must not be reported as an add error",
  );
  process.stdout.write("ok");
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out == "ok"


def test_ensure_stock_details_timeout_releases_controller_ownership() -> None:
    ui = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    assert (
        'if (isCurrentRequest()) {\n'
        '        wrapper.__detailsReqController = null;\n'
        '        showErrorBanner("タイムアウト");'
    ) in ui
