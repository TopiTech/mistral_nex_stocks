"""Phase 5 regression tests covering REV-25 through REV-31."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for frontend/extension JS tests")
    proc = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "OK" in proc.stdout


def test_rev25_tombstone_index_invalidation_market_isolation_and_focus_safety() -> None:
    """REV-25: Tombstones invalidate stockKey index, isolate markets, and protect focus restore."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// 1. StateManager invalidates stockKey index + strict updateIndices
const utilsSrc = fs.readFileSync("static/js/utils.js", "utf8");
const stateSrc = fs.readFileSync("static/js/state.js", "utf8");
const rtSrc = fs.readFileSync("static/js/realtime_client.js", "utf8");

function makeDomNode(opts = {}) {
  const attrs = new Map();
  const classes = new Set(opts.classes || []);
  let focusCalls = 0;
  return {
    id: opts.id || "",
    dataset: opts.dataset || {},
    style: {},
    children: [],
    isConnected: opts.isConnected !== false,
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, f) => (f === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : f ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    removeAttribute: (k) => attrs.delete(k),
    addEventListener: () => {},
    removeEventListener: () => {},
    querySelector: () => null,
    querySelectorAll: () => [],
    contains: () => false,
    blur: () => {},
    focus() { focusCalls += 1; },
    remove() { this.isConnected = false; this.removed = true; },
    get _focusCalls() { return focusCalls; },
  };
}

const fallbackFocusBtn = makeDomNode({ id: "searchInput" });
const detachedBtn = makeDomNode({ id: "detached", isConnected: false });
const modalNode = makeDomNode({ id: "chart-fullscreen-modal" });
modalNode._previousFocus = detachedBtn;

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  AbortController,
  addEventListener: () => {},
  removeEventListener: () => {},
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  APP_CONFIG: {},
  DEFAULT_SYMBOLS: { us: [], jp: [], idx: [] },
  Map,
  Set,
  Number,
  String,
  Array,
  Object,
  JSON,
  CSS: { escape: (s) => String(s) },
  localStorage: { getItem: () => null, setItem: () => {} },
  requestAnimationFrame: (fn) => { fn(); return 1; },
  cancelAnimationFrame: () => {},
  document: {
    hidden: false,
    readyState: "complete",
    activeElement: null,
    body: { classList: { contains: () => false }, style: {} },
    addEventListener: () => {},
    getElementById: (id) => (id === "chart-fullscreen-modal" ? modalNode : null),
    querySelector: (sel) => (sel.includes("searchInput") ? fallbackFocusBtn : null),
    querySelectorAll: () => [],
  },
};
sandbox.window = sandbox;
sandbox.global = sandbox;
vm.createContext(sandbox);
vm.runInContext(utilsSrc + "; this.closeModal = closeModal;", sandbox);
sandbox.CONSTANTS = undefined;
vm.runInContext(stateSrc + "; this.getStockByKey = getStockByKey;", sandbox);
vm.runInContext(rtSrc, sandbox);

// Populate multi-market symbol "AAA" in both us and jp
sandbox.state.updateStocks({
  us: [{ symbol: "AAA", market: "us", price: 100 }],
  jp: [{ symbol: "AAA", market: "jp", price: 200 }],
  idx: [],
});
assert.strictEqual(sandbox.getStockByKey("us:AAA").price, 100);
assert.strictEqual(sandbox.getStockByKey("jp:AAA").price, 200);

const usWrap = makeDomNode({ classes: ["stock-wrapper"], dataset: { symbol: "AAA", market: "us", stockKey: "us:AAA" } });
const jpWrap = makeDomNode({ classes: ["stock-wrapper"], dataset: { symbol: "AAA", market: "jp", stockKey: "jp:AAA" } });
sandbox.document.querySelectorAll = (sel) => (sel.includes("AAA") ? [usWrap, jpWrap] : []);

// Tombstone with market: "jp" must remove ONLY jp:AAA and invalidate getStockByKey("jp:AAA")
sandbox.window.realtimeClient.handleDeltas({ AAA: { symbol: "AAA", market: "jp", _removed: true } });
assert.strictEqual(sandbox.getStockByKey("jp:AAA"), null, "jp:AAA must be purged from index");
assert.strictEqual(sandbox.getStockByKey("us:AAA").price, 100, "us:AAA must stay in index");
assert.strictEqual(usWrap.isConnected, true, "us wrapper must survive jp tombstone");
assert.strictEqual(jpWrap.isConnected, false, "jp wrapper must be removed");

// closeModal must skip disconnected _previousFocus and focus fallback safely
modalNode.classList.add("show");
sandbox.closeModal("chart-fullscreen-modal");
assert.strictEqual(detachedBtn._focusCalls, 0, "disconnected trigger must not be focused");
assert.strictEqual(fallbackFocusBtn._focusCalls, 1, "fallback focus must be restored");
assert.strictEqual(modalNode._previousFocus, null);

// Check ui.js _teardownStockWrapper closes fullscreen modal + applyFsViewMode fallback
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
assert(uiSrc.includes("fsModal._activeWrapper === wrapper"), "_teardownStockWrapper must close matching fsModal");
assert(uiSrc.includes("const canUseTv =") && uiSrc.includes("effectiveMode"), "applyFsViewMode must sync effectiveMode");
assert(uiSrc.includes("loadingMsg?.parentNode") && uiSrc.includes("loadingMsg.remove()"), "sendAiDrawerMessage must remove loadingMsg on abort");

process.stdout.write("OK");
"""
    )


def test_rev26_heatmap_clear3d_and_bfcache_suspend_reset() -> None:
    """REV-26: Heatmap clears 3D meshes on error; Observatory suspend restores buttons & loading state."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// 1. Check heatmap.js clear3DMeshes integration
const hmSrc = fs.readFileSync("static/js/heatmap.js", "utf8");
assert(hmSrc.includes("function clear3DMeshes()"), "clear3DMeshes helper missing");
const showErrorStart = hmSrc.indexOf("function showError(");
const showErrorBlock = hmSrc.slice(showErrorStart, hmSrc.indexOf("function toFiniteOrNan", showErrorStart));
assert(showErrorBlock.includes("clear3DMeshes();"), "showError must clear 3D meshes");

// 2. AiDiveController.suspend resets disabled startAiBtn and clears loading box
const aiDiveSrc = fs.readFileSync("static/js/experimental/ai-dive-controller.js", "utf8");
const diveStartBtn = {
  disabled: true,
  textContent: "⏳ AI分析実行中...",
  addEventListener: () => {},
  removeEventListener: () => {},
};
const tier4El = {
  textContent: "",
  children: [],
  querySelector: (s) => (s === ".ai-loading-box" ? {} : null),
  querySelectorAll: () => [],
  addEventListener: () => {},
  removeEventListener: () => {},
  appendChild(c) { this.children.push(c); },
};
const diveCtx = {
  window: { APP_CONFIG: { ai_provider: "mistral" } },
  document: {
    createElement: (t) => ({ tagName: t, className: "", textContent: "" }),
  },
};
diveCtx.global = diveCtx;
vm.createContext(diveCtx);
vm.runInContext(aiDiveSrc, diveCtx);
const diveCtrl = new diveCtx.window.AiDiveController(
  { subscribe: () => () => {}, state: {} },
  { startAiBtn: diveStartBtn, tier4Container: tier4El }
);
const diveAc = new AbortController();
diveCtrl._abortController = diveAc;
diveCtrl._hasAnalysisResult = false;
diveCtrl.suspend();
assert.strictEqual(diveAc.signal.aborted, true);
assert.strictEqual(diveStartBtn.disabled, false);
assert.strictEqual(diveStartBtn.textContent, "✨ AI深層分析を開始");
assert.strictEqual(diveCtx.window.AiDiveController !== undefined, true);

// 3. ConstellationController.suspend restores aiCompareBtn & hides spinner + strict extractPointPrice
const constellSrc = fs.readFileSync("static/js/experimental/constellation-controller.js", "utf8");
const cmpBtn = {
  disabled: true,
  addEventListener: () => {},
  removeEventListener: () => {},
};
let containerHidden = false;
const resContainer = {
  textContent: "spinner",
  querySelector: (s) => (s === ".ai-loading-state" ? {} : null),
  addEventListener: () => {},
  removeEventListener: () => {},
  classList: {
    add: (c) => { if (c === "hidden") containerHidden = true; },
    remove: (c) => { if (c === "hidden") containerHidden = false; },
  },
};
const constellCtx = { window: {} };
constellCtx.global = constellCtx;
vm.createContext(constellCtx);
vm.runInContext(constellSrc, constellCtx);
const constellCtrl = new constellCtx.window.ConstellationController(
  {
    subscribe: () => () => {},
    state: { connectedSymbols: ["AAPL", "MSFT"], stocks: new Map([["AAPL", {}], ["MSFT", {}]]) },
  },
  { aiCompareBtn: cmpBtn, aiResultContainer: resContainer }
);
const cAc = new AbortController();
constellCtrl._abortController = cAc;
constellCtrl.suspend();
assert.strictEqual(cAc.signal.aborted, true);
assert.strictEqual(cmpBtn.disabled, false);
assert.strictEqual(containerHidden, true);

process.stdout.write("OK");
"""
    )


def test_rev27_strict_numeric_coercion_and_portfolio_canvas_id() -> None:
    """REV-27: Strict numeric parsers reject booleans/empty/Infinity; chart/canvas IDs align."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// 1. utils.toFiniteNumber & state.updateIndices
const utilsSrc = fs.readFileSync("static/js/utils.js", "utf8");
const stateSrc = fs.readFileSync("static/js/state.js", "utf8");
const ctx = {
  console, setTimeout, clearTimeout, Map, Set, Number, String, Array, Object, JSON,
  addEventListener: () => {},
  removeEventListener: () => {},
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  APP_CONFIG: {},
  DEFAULT_SYMBOLS: { us: [], jp: [], idx: [] },
  document: {
    addEventListener: () => {},
    body: { classList: { contains: () => false } },
  },
  localStorage: { getItem: () => null, setItem: () => {} },
};
ctx.window = ctx;
ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(utilsSrc + "; this.toFiniteNumber = toFiniteNumber;", ctx);
assert.strictEqual(ctx.toFiniteNumber(true, NaN), NaN);
assert.strictEqual(ctx.toFiniteNumber(false, NaN), NaN);
assert.strictEqual(ctx.toFiniteNumber("", NaN), NaN);
assert.strictEqual(ctx.toFiniteNumber("   ", -1), -1);
assert.strictEqual(ctx.toFiniteNumber(Infinity, 0), 0);
assert.strictEqual(ctx.toFiniteNumber("42.5", 0), 42.5);

vm.runInContext(stateSrc, ctx);
ctx.state.updateIndices({ USDJPY: { price: 154.25 } });
assert.strictEqual(ctx.state.exchangeRate, 154.25);
for (const bad of [true, "", " ", 0.5, 1.0, Infinity, null]) {
  ctx.state.updateIndices({ USDJPY: { price: bad } });
  assert.strictEqual(ctx.state.exchangeRate, 154.25, "must ignore bad rate: " + String(bad));
}

// 2. ai_portfolio.js toNumber rejects booleans & blank strings
const aiPfSrc = fs.readFileSync("static/js/ai_portfolio.js", "utf8");
const toNumStart = aiPfSrc.indexOf("function toNumber(");
const toNumEnd = aiPfSrc.indexOf("function computeAiSimulation", toNumStart);
const toNumCtx = { Number, String };
vm.runInNewContext(aiPfSrc.slice(toNumStart, toNumEnd) + "; this.toNumber = toNumber;", toNumCtx);
assert.strictEqual(toNumCtx.toNumber(true), null);
assert.strictEqual(toNumCtx.toNumber(""), null);
assert.strictEqual(toNumCtx.toNumber("1,234.5"), 1234.5);

// 3. ui.js drawPortfolioSummaryChart uses pf-summary-canvas and skips null/0 chart points
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
assert(!uiSrc.includes("portfolio-summary-chart"), "stale nonexistent canvas id must not be referenced");
assert(uiSrc.includes('DOM.get("pf-summary-canvas")'), "pf-summary-canvas clear must target actual canvas");

// 4. portfolioFixedExchangeChange snapshotted alongside portfolioFixedExchangeRate
const chartSrc = fs.readFileSync("static/js/chart.js", "utf8");
assert(chartSrc.includes("portfolioFixedExchangeChange ="), "chart.js must snapshot USDJPY change");
assert(uiSrc.includes("portfolioFixedExchangeChange"), "ui.js must consume snapshotted USDJPY change");

process.stdout.write("OK");
"""
    )


def test_rev28_observatory_market_inference_css_hidden_and_settings_blackout() -> None:
    """REV-28: CSS .hidden specificity, Observatory JP inference, and settings.js guards."""
    screener_css = (ROOT_DIR / "static" / "css" / "screener.css").read_text(encoding="utf-8")
    orbit_css = (ROOT_DIR / "static" / "css" / "experimental-orbit.css").read_text(encoding="utf-8")
    assert ".screener-chips-container.hidden {\n  display: none;" in screener_css
    assert ".orbit-search-results.hidden {\n  display: none;" in orbit_css

    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// 1. ObservatoryState market inference for ?symbol=7203.T / ?symbol=7203 / ?symbol=^N225
const adapterSrc = fs.readFileSync("static/js/experimental/data-adapter.js", "utf8");
const orbitStateSrc = fs.readFileSync("static/js/experimental/orbit-state.js", "utf8");
for (const [search, expectedMarket] of [
  ["?symbol=7203.T", "jp"],
  ["?symbol=7203", "jp"],
  ["?symbol=^N225", "all"],
  ["?symbol=AAPL", "us"],
  ["?symbol=7203.T&market=all", "all"],
]) {
  const ctx = {
    window: {
      location: { search, href: "http://localhost/experimental/orbit" + search },
      matchMedia: () => ({ matches: false }),
      history: { replaceState: () => {} },
    },
    localStorage: { getItem: () => null, setItem: () => {} },
    URLSearchParams,
    URL,
    Map,
    Set,
    console,
  };
  ctx.global = ctx;
  vm.createContext(ctx);
  vm.runInContext(adapterSrc, ctx);
  vm.runInContext(orbitStateSrc, ctx);
  const st = new ctx.window.ObservatoryState();
  assert.strictEqual(st.state.market, expectedMarket, `search=${search}`);
}
assert.strictEqual((() => {
  const ctx = { window: {} };
  ctx.global = ctx;
  vm.createContext(ctx);
  vm.runInContext(adapterSrc, ctx);
  return ctx.window.ObservatoryDataAdapter.inferMarketFromSymbol("7203");
})(), "jp");

// 2. settings.js DEFAULT_SYMBOLS undefined guard & blackout in saveModel finally
const settingsSrc = fs.readFileSync("static/js/settings.js", "utf8");
assert(settingsSrc.includes("Array.isArray(DEFAULT_SYMBOLS?.[marketKey])"));
assert(settingsSrc.includes('?.classList.contains("is-blacked-out")'));
assert(settingsSrc.includes("saveModelBtn.disabled = Boolean(isBlackout);"));

// 3. index_main.js loadPortfolioSnapshot renders cards on initial snapshot load
const indexMainSrc = fs.readFileSync("static/js/index_main.js", "utf8");
const snapStart = indexMainSrc.indexOf("async function loadPortfolioSnapshot()");
const snapEnd = indexMainSrc.indexOf("function initIndicesEvents", snapStart);
const snapFn = indexMainSrc.slice(snapStart, snapEnd);
assert(snapFn.includes('renderStocks("us", state.stocks.us)'));
assert(snapFn.includes("updateTabCounts()"));

// 4. api.js pageshow refreshes portfolio snapshot too
const apiSrc = fs.readFileSync("static/js/api.js", "utf8");
const pageshowIdx = apiSrc.indexOf('window.addEventListener("pageshow"');
assert(apiSrc.slice(pageshowIdx, pageshowIdx + 500).includes("loadPortfolioSnapshot"));

process.stdout.write("OK");
"""
    )


class _TemplateAuditParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.headings: list[int] = []
        self.footers: int = 0
        self.decorative_unhidden: list[str] = []
        self.favicons: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.headings.append(int(tag[1]))
        if tag == "footer":
            self.footers += 1
        if tag == "link" and attr_map.get("rel") == "icon":
            self.favicons.append(attr_map.get("href") or "")
        cls = (attr_map.get("class") or "").split()
        if any(c in ("nav-icon", "btn-icon") for c in cls) and attr_map.get("aria-hidden") != "true":
            self.decorative_unhidden.append(tag + "." + ".".join(cls))


def test_rev29_templates_accessibility_footer_headings_and_favicon(client) -> None:
    """REV-29: Pages expose footer landmarks, monotonic headings, hidden icons, and static_url favicon."""
    for path in ("/main", "/heatmap", "/screener", "/settings", "/experimental/orbit", "/setup"):
        res = client.get(path)
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        parser = _TemplateAuditParser()
        parser.feed(html)

        assert parser.footers >= 1, f"{path}: missing <footer> landmark"
        assert not parser.decorative_unhidden, f"{path}: icon spans missing aria-hidden=true: {parser.decorative_unhidden}"
        assert parser.favicons and "?v=" in parser.favicons[0], f"{path}: favicon missing static_url cache buster: {parser.favicons}"
        assert parser.headings and parser.headings[0] == 1, f"{path}: first heading must be h1, got {parser.headings}"
        for prev, curr in zip(parser.headings, parser.headings[1:]):
            assert curr <= prev + 1, f"{path}: heading level skipped h{prev} -> h{curr} in {parser.headings}"


def test_rev30_extension_popup_stopwords_and_ai_portfolio_busy() -> None:
    """REV-30: popup.js avoids double refresh & stop timeout poll restart; content.js ignores financial acronyms."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// 1. popup.js: refreshBtn invokes getContext once; stopBtn failure does NOT call refresh(); data-section isolates focus
const popupSrc = fs.readFileSync("chrome_extension/popup.js", "utf8");
assert(popupSrc.includes('data-section'), "popup.js must tag data-section for focus restoration");
const sendLog = [];
const listeners = new Map();
function makeBtn(id) {
  return {
    id,
    textContent: id,
    disabled: false,
    className: "",
    value: "",
    children: [],
    classList: { set: new Set(), add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); }, toggle() {}, contains(c) { return this.set.has(c); } },
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    addEventListener(t, fn) { listeners.set(`${id}:${t}`, fn); },
    querySelector: () => null,
    querySelectorAll: () => [],
    appendChild(c) { this.children.push(c); return c; },
  };
}
const nodes = new Map();
const getEl = (id) => {
  if (!nodes.has(id)) nodes.set(id, makeBtn(id));
  return nodes.get(id);
};
let stopFailMode = false;
const popCtx = {
  console, Promise, Map, Set, URL, Date, Math, Number, String, Array, Object, AbortController,
  setTimeout: () => 1,
  clearTimeout: () => {},
  document: {
    activeElement: null,
    getElementById: getEl,
    querySelectorAll: () => [],
    createElement: (t) => makeBtn(t),
    createDocumentFragment: () => ({ childNodes: [], appendChild(c) { this.childNodes.push(c); return c; } }),
    addEventListener: (t, fn) => { if (t === "DOMContentLoaded") fn(); },
  },
  window: { addEventListener: () => {} },
  chrome: {
    storage: { local: { get: (_k, cb) => cb({ backendPort: 5000 }) } },
    runtime: {
      lastError: null,
      sendMessage: async (msg) => {
        sendLog.push(msg.action);
        if (msg.action === "stopBackend" && stopFailMode) {
          return { ok: false, error: "timeout" };
        }
        return {
          ok: true,
          backendPort: 5000,
          browserName: "Chrome",
          extensionId: "a".repeat(32),
          hostName: "host",
          backendUrls: ["http://127.0.0.1:5000"],
          health: { ok: true, base: "http://127.0.0.1:5000", data: {} },
        };
      },
    },
  },
  fetch: async () => ({ ok: true, json: async () => ({ stocks: { us: [], jp: [], idx: [] }, indices: {} }) }),
};
popCtx.globalThis = popCtx;
vm.createContext(popCtx);
vm.runInContext(popupSrc, popCtx);

(async () => {
  sendLog.length = 0;
  listeners.get("refreshBtn:click")();
  await new Promise((r) => setImmediate(r));
  const getCtxCount = sendLog.filter((a) => a === "getContext").length;
  assert.strictEqual(getCtxCount, 1, "refreshBtn must invoke getContext exactly once, got " + getCtxCount);

  sendLog.length = 0;
  stopFailMode = true;
  listeners.get("stopBtn:click")();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(sendLog.filter((a) => a === "getContext").length, 0, "stopBtn failure must NOT call refresh()");
  assert.strictEqual(nodes.get("healthPill").textContent, "エラー");

  // 2. content.js: financial acronyms ignored in prose
  const contentSrc = fs.readFileSync("chrome_extension/content.js", "utf8");
  const cListeners = [];
  const textNodes = [
    { nodeValue: "ETF ROE FOMC PER PBR GDP NISA FX", parentElement: { tagName: "P", isContentEditable: false, closest: () => null } },
  ];
  let idx = -1;
  const cCtx = {
    window: { location: { href: "https://example.com" } },
    document: {
      title: "Acronyms",
      body: {},
      createTreeWalker: () => ({ nextNode: () => (++idx < textNodes.length ? textNodes[idx] : null) }),
    },
    NodeFilter: { SHOW_TEXT: 4, FILTER_REJECT: 2, FILTER_ACCEPT: 1, FILTER_SKIP: 3 },
    chrome: { runtime: { id: "ext-1", onMessage: { addListener: (fn) => cListeners.push(fn) } } },
    console, Set, Map, RegExp, String, Array, Math,
  };
  vm.runInNewContext(contentSrc, cCtx);
  let reply = null;
  cListeners[0]({ action: "detectTickers" }, { id: "ext-1" }, (r) => { reply = r; });
  assert.strictEqual(reply.tickers.length, 0, "Financial acronyms must not trigger ticker detection: " + JSON.stringify(reply.tickers));

  // 3. ai_portfolio.js showLoadingState locks action buttons while loading
  const aiPfSrc = fs.readFileSync("static/js/ai_portfolio.js", "utf8");
  const start = aiPfSrc.indexOf("function showLoadingState(");
  const end = aiPfSrc.indexOf("function getApiErrorMessage", start);
  const reb = { disabled: false };
  const sav = { disabled: false };
  const cpy = { disabled: false };
  const box = { replaceChildren() {}, appendChild() {}, querySelectorAll: () => [], querySelector: () => null };
  const lpCtx = {
    currentAiPortfolio: { id: "tech", items: [{ symbol: "AAPL" }] },
    document: {
      getElementById: (id) => ({ "ai-pf-rebalance-btn": reb, "ai-pf-save-btn": sav, "ai-pf-copy-btn": cpy, "ai-portfolio-stocks": box }[id] || null),
      createElement: () => ({ className: "", textContent: "", setAttribute() {}, appendChild() {} }),
    },
  };
  vm.runInNewContext(aiPfSrc.slice(start, end) + "; this.showLoadingState = showLoadingState;", lpCtx);
  lpCtx.showLoadingState(true);
  assert.strictEqual(reb.disabled, true);
  assert.strictEqual(sav.disabled, true);
  assert.strictEqual(cpy.disabled, true);
  lpCtx.showLoadingState(false);
  assert.strictEqual(reb.disabled, false);
  assert.strictEqual(sav.disabled, false);
  assert.strictEqual(cpy.disabled, false);

  process.stdout.write("OK");
})();
"""
    )


def test_rev31_native_host_fd_cleanup_nondict_ps1_and_guard_flag(tmp_path: Path) -> None:
    """REV-31: native_host closes leaked fd & replies on non-dict; pre_command_guard handles --ignore-file."""
    from native_host import native_host

    # 1. _sliding_window_allow closes fd if os.fstat raises OSError
    closed_fds: list[int] = []
    orig_disable = native_host._rate_limit_ledger_disabled
    native_host._rate_limit_ledger_disabled = False
    try:
        with (
            patch.object(native_host, "_RATE_LIMIT_LEDGER_PATH", tmp_path / "ledger.json"),
            patch.object(os, "open", return_value=77),
            patch.object(os, "fstat", side_effect=OSError("fstat failed")),
            patch.object(os, "close", side_effect=closed_fds.append),
            patch.object(os, "getuid", return_value=1000, create=True),
        ):
            timestamps: list[float] = []
            assert native_host._sliding_window_allow("ipc", timestamps, 10, 10.0) is True
            assert 77 in closed_fds
    finally:
        native_host._rate_limit_ledger_disabled = orig_disable

    # 2. main() sends structured error when non-dict JSON arrives
    sent: list[dict[str, Any]] = []
    with (
        patch.object(native_host, "read_message", side_effect=[["not", "a", "dict"], None]),
        patch.object(native_host, "send_message", side_effect=sent.append),
    ):
        native_host.main()
    assert sent == [{"ok": False, "error": "Invalid request format"}]

    # 3. pre_command_guard treats --ignore-file as value flag
    guard_path = ROOT_DIR / ".agents" / "scripts" / "pre_command_guard.py"
    spec = importlib.util.spec_from_file_location("pre_command_guard", guard_path)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    rewritten = guard.process_command("rg --ignore-file .gitignore needle")
    assert rewritten.endswith(" ."), rewritten

    # 4. validate_native_host_windows.ps1 returns structural error under StrictMode on missing fields
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh is not None:
        bad_manifest = tmp_path / "bad_host.json"
        bad_manifest.write_text(json.dumps({"allowed_origins": []}), encoding="utf-8")
        res = subprocess.run(
            [
                pwsh,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(ROOT_DIR / "native_host" / "validate_native_host_windows.ps1"),
                "-ManifestPath",
                str(bad_manifest),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            # Windows PowerShell 5.1 emits its error text in the console code page
            # (e.g. cp932 on a Japanese system), so decoding must never raise; a
            # UnicodeDecodeError here leaves stdout=None and fails the test.
            errors="replace",
            timeout=20,
            check=False,
        )
        assert res.returncode != 0
        combined = res.stdout + res.stderr
        assert "Invalid native host name." in combined
        assert "PropertyNotFoundException" not in combined
