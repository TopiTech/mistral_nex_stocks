"""Regression tests for 2026-12-15 comprehensive code review — Unit 6 (Frontend & Scripts)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")
    res = subprocess.run(
        [node_bin, "-e", script],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, f"Node test failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


def test_g6_01_04_05_07_api_and_index_main_lifecycle_and_dedup() -> None:
    """G6-01/04/05/07: lazy sseApiClient, realtimeTerminalized persistence, addStock dedup, deep-link cleanup."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const apiSource = fs.readFileSync("static/js/api.js", "utf8");
const indexSource = fs.readFileSync("static/js/index_main.js", "utf8");

let createdClients = 0;
let destroyedClients = 0;
let openSseCalls = 0;
let addFetchCalls = 0;
let resolveAddFetch = null;
const windowListeners = {};
const documentListeners = {};

class FakeAPIClient {
  constructor() {
    createdClients += 1;
    this.lastEventId = 0;
    this.sseReconnectAttempt = 0;
    this.currentEventSource = null;
    this.isConnecting = false;
    this.ssePendingReconnectTimeout = null;
  }
  hasActiveSSE() { return false; }
  openSSE(url, onMsg, onErr, opts) {
    openSseCalls += 1;
    this.currentEventSource = { readyState: 2, close() {} };
  }
  closeSSE() { this.currentEventSource = null; }
  destroy() { destroyedClients += 1; this.closeSSE(); }
}

const context = {
  console,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  AbortController,
  CustomEvent: class CustomEvent { constructor(name) { this.name = name; } },
  Event: class Event { constructor(name) { this.name = name; } },
  APIClient: FakeAPIClient,
  EventSource: { CONNECTING: 0, OPEN: 1, CLOSED: 2 },
  localStorage: { getItem: () => "2", setItem: () => {} },
  location: { search: "" },
  URLSearchParams,
  $logger: { info() {}, warn() {}, error() {}, debug() {} },
  logger: { info() {}, warn() {}, error() {}, debug() {} },
  DOM: { get: () => null },
  state: { isStreaming: true, stocks: { us: [], jp: [], idx: [] }, indices: {} },
  CONSTANTS: { TIMEOUT: { SEARCH: 5000 } },
  APIErrorType: { ABORTED: "ABORTED", TIMEOUT: "TIMEOUT" },
  pollingManager: { clearInterval() {}, setInterval() {}, clearAll() {} },
  showToast() {},
  updateSseModeSelectorUI() {},
  stopLoadIndicesLoop() {},
  fetchInitialStocks: async () => "ok",
  setActiveTab() {},
  renderStocks() {},
  renderSkeletons() {},
  updateTabCounts() {},
  apiFetch: async (url) => {
    if (url === "/api/stocks/add") {
      addFetchCalls += 1;
      return await new Promise((r) => { resolveAddFetch = r; });
    }
    return { data: {} };
  },
  csrfFetch: async () => ({ ok: true, json: async () => ({ ok: true }) }),
  document: {
    hidden: false,
    addEventListener(type, fn) { (documentListeners[type] = documentListeners[type] || []).push(fn); },
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  window: {
    APP_CONFIG: {},
    addEventListener(type, fn) { (windowListeners[type] = windowListeners[type] || []).push(fn); },
  },
};
context.globalThis = context;
vm.createContext(context);
vm.runInContext(apiSource, context, { filename: "api.js" });
vm.runInContext(indexSource, context, { filename: "index_main.js" });
context.apiFetch = async (url) => {
  if (url === "/api/stocks/add") {
    addFetchCalls += 1;
    return await new Promise((r) => { resolveAddFetch = r; });
  }
  return { data: {} };
};
context.csrfFetch = async () => ({ ok: true, json: async () => ({ ok: true }) });
context.fetchInitialStocks = async () => "ok";

// G6-07: sseApiClient must NOT be instantiated on script parse
assert.strictEqual(createdClients, 0, "sseApiClient must be lazy until SSE connects");
assert.strictEqual(vm.runInContext("sseApiClient", context), null);

// Connecting SSE instantiates sseApiClient lazily
vm.runInContext("connectSSE(2)", context);
assert.strictEqual(createdClients, 1);
assert.strictEqual(openSseCalls, 1);

// G6-01: terminalizing prevents visibilitychange from restarting SSE
vm.runInContext("sseState.realtimeTerminalized = true; sseState.stockEventSource = null;", context);
vm.runInContext("initVisibilityHandler()", context);
(documentListeners.visibilitychange || []).forEach((fn) => fn());
assert.strictEqual(openSseCalls, 1, "visibilitychange must not restart terminalized SSE");

// Explicit setSseMode(2) resets realtimeTerminalized and reconnects
vm.runInContext("setSseMode(2)", context);
assert.strictEqual(vm.runInContext("sseState.realtimeTerminalized", context), false);
assert.strictEqual(openSseCalls, 2);

// G6-07: pagehide destroys and clears sseApiClient
(windowListeners.pagehide || []).forEach((fn) => fn({ persisted: false }));
assert.strictEqual(destroyedClients, 1);
assert.strictEqual(vm.runInContext("sseApiClient", context), null);

// G6-05: abortActiveSearch aborts active search controller and handleUrlSearchParam honors pagehide cancellation
const abortedCtrl = new AbortController();
context.__testCtrl = abortedCtrl;
vm.runInContext("activeSearchController = __testCtrl; window.abortActiveSearch();", context);
assert.strictEqual(abortedCtrl.signal.aborted, true, "window.abortActiveSearch must abort in-flight search");

// Deep-link search canceled by pagehide before retry fires must not open modal or leave generation active
let openedModal = false;
context.window.location = { search: "?q=AAPL" };
context.location = context.window.location;
context.getStockByKey = () => null;
context.makeStockKey = (m, s) => `${m}:${s}`;
context.openSearchModal = () => { openedModal = true; };
context.performSearch = () => { openedModal = true; };
vm.runInContext("handleUrlSearchParam()", context);
const genBefore = vm.runInContext("handleUrlSearchParam._generation", context);
(windowListeners.pagehide || []).forEach((fn) => fn({ persisted: false }));
const genAfter = vm.runInContext("handleUrlSearchParam._generation", context);
assert.notStrictEqual(genAfter, genBefore, "pagehide must cancel deep-link retry generation");

// G6-04: concurrent addStock for same symbol+market is deduplicated
(async () => {
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(openedModal, false, "cancelled deep-link search must not open after pagehide");
  const p1 = vm.runInContext('addStock("7203", "Toyota", "jp")', context);
  const p2 = vm.runInContext('addStock("7203.T", "Toyota", "jp")', context);
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(addFetchCalls, 1, "duplicate in-flight addStock must be ignored");
  resolveAddFetch({ data: { ok: true } });
  await Promise.all([p1, p2]);
  const p3 = vm.runInContext('addStock("7203", "Toyota", "jp")', context);
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(addFetchCalls, 2);
  resolveAddFetch({ data: { ok: true } });
  await p3;
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    )


def test_g6_02_and_g6_06_css_stacking_and_heatmap_container_query() -> None:
    """G6-02 & G6-06: Z-index tokens match Escape order and heatmap sector label has container-type."""
    colors_css = (ROOT_DIR / "static/css/colors.css").read_text(encoding="utf-8")
    index_css = (ROOT_DIR / "static/css/index.css").read_text(encoding="utf-8")
    heatmap_css = (ROOT_DIR / "static/css/heatmap.css").read_text(encoding="utf-8")
    heatmap_js = (ROOT_DIR / "static/js/heatmap.js").read_text(encoding="utf-8")

    assert "--z-detail-drawer: 1250;" in colors_css
    assert "--z-ai-drawer: 1500;" in colors_css
    assert "--z-modal: 1300;" in colors_css
    assert "--z-dialog-modal: 1600;" in colors_css
    assert "z-index: var(--z-ai-drawer);" in index_css
    assert "z-index: var(--z-detail-drawer);" in index_css
    assert "z-index: var(--z-dialog-modal);" in index_css

    assert ".sector-label-container" in heatmap_css
    assert "container-type: inline-size;" in heatmap_css
    assert "sector-label-container" in heatmap_js


def test_g6_03_ai_portfolio_finally_respects_loading_state() -> None:
    """G6-03: saveBtn/copyBtn .finally() recomputes disabled state instead of unconditionally enabling."""
    src = (ROOT_DIR / "static/js/ai_portfolio.js").read_text(encoding="utf-8")
    assert "function syncActionButtonStates(" in src
    assert "isLoadingPortfolio" in src
    assert "syncActionButtonStates(" in src


def test_g7_experimental_controllers_and_renderer_fixes() -> None:
    """G7-01..08: experimental gesture, constellation, ai-dive, accessibility, and orbit-renderer fixes."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// Load experimental controllers & renderer into a lightweight browser-like sandbox
function loadScript(rel, extra = {}) {
  const src = fs.readFileSync(rel, "utf8");
  const ctx = {
    console,
    Math,
    Number,
    Array,
    Map,
    Set,
    AbortController,
    DOMException,
    setTimeout,
    clearTimeout,
    performance: { now: () => 0 },
    document: {
      activeElement: null,
      addEventListener() {},
      removeEventListener() {},
      getElementById: () => null,
      querySelector: () => null,
      createTextNode: (text) => ({ nodeType: 3, textContent: text }),
      createElement: (tag) => ({
        tagName: tag.toUpperCase(),
        className: "",
        textContent: "",
        children: [],
        appendChild(c) { this.children.push(c); return c; },
      }),
    },
    window: { addEventListener() {}, removeEventListener() {} },
    ...extra,
  };
  ctx.window = ctx;
  ctx.addEventListener = () => {};
  ctx.removeEventListener = () => {};
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: rel });
  return ctx;
}

// G7-01: GestureController long-press + slight pointer move + pointerup must never leave draggedSymbol stuck
let draggedCalls = [];
const gestureCtx = loadScript("static/js/experimental/gesture-controller.js");
const GestureController = gestureCtx.GestureController;
const fakeCanvas = {
  style: { cursor: "default" },
  addEventListener() {},
  removeEventListener() {},
  getBoundingClientRect: () => ({ left: 0, top: 0 }),
  setPointerCapture() {},
  releasePointerCapture() {},
};
const fakeState = {
  state: { isConnectMode: false, hoveredSymbol: null, draggedSymbol: null },
  openAiDive() {},
  setDraggedSymbol(sym, pos, over) { draggedCalls.push({ sym, over }); },
  setHoveredSymbol() {},
};
const fakeRenderer = {
  centerX: 200,
  centerY: 200,
  hitTest: () => ({ symbol: "AAPL" }),
};
const gc = new GestureController(fakeCanvas, fakeState, fakeRenderer);
gc.longPressTriggered = true;
gc.pointerDownTarget = { symbol: "AAPL" };
gc.handlePointerMove({ pointerId: 1, clientX: 50, clientY: 50, target: fakeCanvas });
assert.strictEqual(gc.isDragging, false, "must not enter drag mode after longPressTriggered");
// Even if isDragging somehow became true, handlePointerUp must clear draggedSymbol
gc.isDragging = true;
gc.handlePointerUp({ pointerId: 1 });
assert.strictEqual(draggedCalls[draggedCalls.length - 1].sym, null);

// G7-04: AccessibilityController ignores Ctrl+C / Ctrl+D / Alt+ArrowLeft, keeps Ctrl+K
let actions = [];
const a11yCtx = loadScript("static/js/experimental/accessibility-controller.js");
const A11y = a11yCtx.AccessibilityController;
const a11y = new A11y(
  { state: { isConnectMode: false, connectedSymbols: [] }, subscribe: () => () => {}, clearConnectedSymbols() {}, toggleConnectMode() {} },
  {},
  { openSearchModal: () => actions.push("search") },
);
a11y.openSearchModal = () => actions.push("search");
let prevented = false;
a11y.handleKeydown({ key: "c", ctrlKey: true, metaKey: false, altKey: false, preventDefault() { prevented = true; } });
assert.strictEqual(prevented, false, "Ctrl+C must not be prevented");
a11y.handleKeydown({ key: "k", ctrlKey: true, metaKey: false, altKey: false, preventDefault() { prevented = true; } });
assert.strictEqual(prevented, true, "Ctrl+K must be handled");
assert.deepStrictEqual(actions, ["search"]);

// G7-05 & G7-06: OrbitRenderer assigns orbits before drawing tracks and wraps angles to [0, 2PI)
const rendererCtx = loadScript("static/js/experimental/orbit-renderer.js");
const Renderer = rendererCtx.OrbitRenderer;
const r = new Renderer(
  {
    getContext: () => ({ save() {}, scale() {}, restore() {}, clearRect() {}, setTransform() {} }),
    getBoundingClientRect: () => ({ width: 800, height: 600 }),
    style: {},
    width: 800,
    height: 600,
  },
  {
    state: {
      stockList: [
        { symbol: "MSFT", shares: 0, volatility: 1 },
        { symbol: "AAPL", shares: 5, volatility: 1 },
      ],
      selectedSymbol: "MSFT",
      paused: true,
      reducedMotion: true,
    },
  },
);
r.width = 800;
r.height = 600;
r.centerX = 400;
r.centerY = 300;
r.radii = { inner: 100, middle: 180, outer: 260 };
const trackedLabels = [];
r.renderBackground = () => {};
r.renderStarfield = () => {};
r.renderOrbitTracks = () => trackedLabels.push(r._hasPortfolioHoldings);
r.renderCenterDropZone = () => {};
r.renderShockwaves = () => {};
r.updateAndRenderNodes = () => {};
r.renderConstellations = () => {};
r.renderDraggedNode = () => {};
r.renderHoverTooltip = () => {};
r.render();
assert.strictEqual(trackedLabels[0], true, "assignOrbits must run before renderOrbitTracks");

// G7-05 runtime: angle wrapping keeps renderData.angle within [0, 2PI) without blocking loops
r.nodeRenderData.set("AAPL", { currentX: 400, currentY: 300, currentRadius: 20, angle: 1e6, trail: [] });
const rReal = new Renderer(
  {
    getContext: () => ({
      save() {}, scale() {}, restore() {}, clearRect() {}, setTransform() {},
      beginPath() {}, arc() {}, fill() {}, stroke() {}, fillText() {}, measureText: () => ({ width: 20 }),
      createRadialGradient: () => ({ addColorStop() {} }),
    }),
    getBoundingClientRect: () => ({ width: 800, height: 600 }),
    style: {},
    width: 800,
    height: 600,
  },
  {
    state: {
      stockList: [{ symbol: "AAPL", shares: 5, volatility: 1, price: 100 }],
      selectedSymbol: null,
      paused: false,
      reducedMotion: false,
    },
  },
);
rReal.renderSingleNode = () => {};
rReal.nodeRenderData.set("AAPL", { currentX: 400, currentY: 300, currentRadius: 20, angle: 1e6, trail: [] });
rReal.updateAndRenderNodes(
  rReal.ctx,
  [{ symbol: "AAPL", shares: 5, volatility: 1, price: 100, targetRadius: 100, baseAngle: 0 }],
  { paused: false, reducedMotion: false, connectedSymbols: [] },
  0.1,
  0,
);
const wrappedAngle = rReal.nodeRenderData.get("AAPL").angle;
assert.ok(wrappedAngle >= 0 && wrappedAngle < Math.PI * 2, `angle must wrap into [0, 2PI), got ${wrappedAngle}`);

// G7-03 runtime: AiDiveController clears _abortController on failure in finally block
const diveCtx = loadScript("static/js/experimental/ai-dive-controller.js", {
  APP_CONFIG: {},
  createRequestToken: () => "tok_dive_1234",
  extractApiErrorMessage: () => "err",
  csrfFetch: async () => { throw new Error("network boom"); },
});
const AiDiveController = diveCtx.AiDiveController;
const diveCtrl = new AiDiveController(
  { state: { aiDiveOpen: true, aiDiveSymbol: "AAPL", stocks: new Map([["AAPL", { symbol: "AAPL", price: 100 }]]) }, subscribe: () => () => {} },
  {
    startAiBtn: { disabled: false, textContent: "", addEventListener() {} },
    tier4Container: { textContent: "", appendChild() {} },
  },
);
Promise.resolve(diveCtrl.runDeepAiAnalysis()).then(() => {
  assert.strictEqual(diveCtrl._abortController, null, "AiDiveController._abortController must be cleared in finally");
}).catch((err) => {
  console.error(err);
  process.exit(1);
});

// G7-08 & G7-02: ConstellationController NaN changePercent -> text-neg? No, sanitized to 0 -> text-pos
const constCtx = loadScript("static/js/experimental/constellation-controller.js", {
  ObservatoryDataAdapter: { formatPrice: (p) => String(p), formatMarketCap: (m) => String(m) },
});
const CC = constCtx.ConstellationController;
const btn = { disabled: false };
const listContainer = {
  innerHTML: "",
  textContent: "",
  children: [],
  appendChild(c) { this.children.push(c); return c; },
};
const cc = new CC({
  state: {
    isConnectMode: true,
    connectedSymbols: ["AAPL", "MSFT"],
    stocks: new Map([
      ["AAPL", { symbol: "AAPL", price: 100, changePercent: Number.NaN }],
      ["MSFT", { symbol: "MSFT", price: 200, changePercent: 1.2 }],
    ]),
  },
  subscribe() {},
});
cc.els = {
  drawer: {
    classList: { remove() {}, add() {} },
    setAttribute() {},
    removeAttribute() {},
    contains: () => false,
  },
  listContainer,
  aiCompareBtn: btn,
};
cc._abortController = new AbortController();
cc.renderHUD(cc.state.state);
assert.strictEqual(btn.disabled, true, "renderHUD must keep aiCompareBtn disabled while request is in flight");
const tableEl = listContainer.children[0];
const tbody = tableEl.children[1];
const chgRow = tbody.children[2];
assert.strictEqual(chgRow.children[1].className, "text-pos", "NaN changePercent formatted as +0.00% must get text-pos");
"""
    )


def test_g7_07_verify_ui_safety_contracts_comment_and_data_src_checks() -> None:
    """G7-07: verify_ui_safety_contracts.mjs ignores commented listeners and checks <script data-src=...>."""
    script_src = (ROOT_DIR / "scripts/verify_ui_safety_contracts.mjs").read_text(encoding="utf-8")
    assert r"(?![^>]*\s+src\s*=)" in script_src
    assert "const source = cleanSource;" in script_src
    assert "source.matchAll(msgRe)" in script_src
    assert "const lines = cleanSource.split" in script_src
