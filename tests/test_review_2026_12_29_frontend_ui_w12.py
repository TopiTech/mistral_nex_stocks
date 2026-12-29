"""W12 regression tests: TradingView message listener lifetime, AI portfolio bfcache
resume, and constellation AI-comparison resume (2026-12-29 review)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        import pytest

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
    assert proc.returncode == 0, "STDOUT:\n" + proc.stdout + "\nSTDERR:\n" + proc.stderr
    return proc.stdout.strip()


TV_HELPERS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const tvSrc = fs.readFileSync("static/js/tradingview_manager.js", "utf8");

function makeTvEl(id) {
  return {
    id: id,
    isConnected: true,
    dataset: {},
    style: {},
    children: [],
    classList: { contains: () => false, add() {}, remove() {}, toggle() {} },
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren() { this.children = []; },
    querySelector() { return null; },
    setAttribute() {},
    removeAttribute() {},
    remove() { this.isConnected = false; },
  };
}

function makeTvContext(dom, headChildren, tradingView) {
  const listeners = new Set();
  const ctx = {
    window: {
      addEventListener: (t, fn) => { if (t === "message") listeners.add(fn); },
      removeEventListener: (t, fn) => { if (t === "message") listeners.delete(fn); },
    },
    document: {
      body: { classList: { contains: () => false } },
      getElementById: (id) => dom.get(id) || null,
      createElement: (tag) => makeTvEl(tag),
      querySelector: () => null,
      head: { appendChild(el) { headChildren.push(el); } },
    },
    TradingView: tradingView,
    console: { error() {}, warn() {}, log() {} },
    Set, Promise, String, JSON, Array, Number, Math, Map,
  };
  if (tradingView) ctx.window.TradingView = tradingView;
  ctx.window.window = ctx.window;
  vm.createContext(ctx);
  vm.runInContext(tvSrc, ctx);
  return { ctx, listeners, mgr: ctx.window.TradingViewManager };
}
"""


def test_tradingview_message_listener_is_detached_when_mount_cannot_happen() -> None:
    out = _run_node(
        TV_HELPERS
        + r"""
// 1. Failed tv.js load: no iframe will ever exist -> detach the message listener.
{
  const dom = new Map();
  dom.set("tradingview-chart-container", makeTvEl("tradingview-chart-container"));
  const headChildren = [];
  const { listeners, mgr } = makeTvContext(dom, headChildren, undefined);
  mgr.renderAdvancedChart("tradingview-chart-container", "AAPL", "NASDAQ");
  assert.strictEqual(listeners.size, 1, "listener registered while tv.js loads");
  assert.strictEqual(typeof headChildren[0].onerror, "function");
  headChildren[0].onerror();
  assert.strictEqual(listeners.size, 0, "tv.js load failure must detach the listener");
}

// 2. Aborted mount (inner widget node missing) must not leave a window listener.
{
  const dom = new Map();
  dom.set("tradingview-chart-container", makeTvEl("tradingview-chart-container"));
  const headChildren = [];
  let widgetCalls = 0;
  const { listeners, mgr } = makeTvContext(dom, headChildren, {
    widget: function () { widgetCalls += 1; },
  });
  mgr.renderAdvancedChart("tradingview-chart-container", "AAPL", "NASDAQ");
  assert.strictEqual(widgetCalls, 0);
  assert.strictEqual(listeners.size, 0, "aborted mount must detach the listener");
}

// 3. Owner container removed from DOM: handler self-detaches on next event and
//    clearContainer("missing-id") drops a disconnected owner instead of leaking.
{
  const dom = new Map();
  const container = makeTvEl("tradingview-chart-container");
  dom.set("tradingview-chart-container", container);
  const { listeners, mgr } = makeTvContext(dom, [], undefined);
  mgr.renderAdvancedChart("tradingview-chart-container", "AAPL", "NASDAQ");
  assert.strictEqual(listeners.size, 1);
  container.isConnected = false;
  const handler = Array.from(listeners)[0];
  handler({ origin: "https://www.tradingview.com", source: {}, data: "invalid-symbol" });
  assert.strictEqual(listeners.size, 0, "detached container self-heals the listener");
  assert.strictEqual(mgr.hasSwitched, false, "no fallback switch from a dead container");

  mgr.renderAdvancedChart("tradingview-chart-container", "AAPL", "NASDAQ");
  assert.strictEqual(listeners.size, 1);
  container.isConnected = false;
  dom.delete("tradingview-chart-container");
  mgr.clearContainer("tradingview-chart-container");
  assert.strictEqual(listeners.size, 0, "clearing a missing id drops a detached owner");
}

process.stdout.write("tv_ok");
"""
    )
    assert out == "tv_ok"


AI_PORTFOLIO_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeClassList() {
  const set = new Set();
  return {
    add(...c) { c.forEach((x) => set.add(x)); },
    remove(...c) { c.forEach((x) => set.delete(x)); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) set.delete(c);
        else set.add(c);
      } else if (force) set.add(c);
      else set.delete(c);
      return set.has(c);
    },
  };
}

function makeEl(tag) {
  const listeners = new Map();
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: "",
    className: "",
    textContent: "",
    value: "",
    disabled: false,
    dataset: {},
    style: {},
    children: [],
    childNodes: [],
    isConnected: true,
    classList: makeClassList(),
    setAttribute(k, v) { this[k] = v; },
    removeAttribute(k) { delete this[k]; },
    hasAttribute() { return false; },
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
    appendChild(c) { this.children.push(c); this.childNodes.push(c); return c; },
    replaceChildren(...cs) { this.children = cs.slice(); this.childNodes = cs.slice(); },
    remove() { this.isConnected = false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() {},
    blur() {},
    getContext() { return null; },
  };
  return el;
}

function makeResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    headers: { get: () => null },
    json: async () => body,
  };
}

function bootAiPortfolio() {
  const byId = new Map();
  const getEl = (id) => {
    if (!byId.has(id)) {
      const e = makeEl("div");
      e.id = id;
      byId.set(id, e);
    }
    return byId.get(id);
  };
  // Ensure the 4 mode-switcher elements exist up front.
  ["pf-mode-my", "pf-mode-ai", "my-portfolio-view", "ai-portfolio-view"].forEach(getEl);
  const pills = ["tech", "dividend", "balanced", "custom"].map((p, i) => {
    const el = makeEl("button");
    el.dataset.preset = p;
    if (i === 0) el.classList.add("active");
    return el;
  });
  const docListeners = new Map();
  const document = {
    getElementById: (id) => getEl(id),
    querySelectorAll: (sel) => (sel === ".ai-preset-pill" ? pills : []),
    querySelector: () => null,
    createElement: (tag) => makeEl(tag),
    addEventListener: (t, fn) => {
      if (!docListeners.has(t)) docListeners.set(t, []);
      docListeners.get(t).push(fn);
    },
  };
  const winListeners = new Map();
  const window = {
    addEventListener: (t, fn) => {
      if (!winListeners.has(t)) winListeners.set(t, []);
      winListeners.get(t).push(fn);
    },
  };
  const calls = { saved: 0, generate: [], rebalance: [] };
  let tokenSeq = 0;
  function pending(url, opts, bucket) {
    const body = JSON.parse(opts.body);
    let entry;
    const promise = new Promise((resolve, reject) => {
      entry = {
        theme: body.theme,
        token: body.request_token,
        resolve: (status, payload) => resolve(makeResponse(status, payload)),
        reject: reject,
      };
    });
    entry.signal = opts.signal;
    if (opts.signal && typeof opts.signal.addEventListener === "function") {
      opts.signal.addEventListener("abort", () => {
        const err = new Error("Aborted");
        err.name = "AbortError";
        entry.reject(err);
      });
    }
    calls[bucket].push(entry);
    return promise;
  }
  const csrfFetch = (url, opts) => {
    if (url === "/api/ai-portfolio") {
      calls.saved += 1;
      return Promise.resolve(makeResponse(200, { ok: true, saved: [] }));
    }
    if (url === "/api/ai-portfolio/generate") {
      return pending(url, opts, "generate");
    }
    if (url === "/api/ai-portfolio/rebalance") {
      return pending(url, opts, "rebalance");
    }
    throw new Error("unexpected csrfFetch url: " + url);
  };
  const toasts = [];
  const ctx = {
    console: { log() {}, warn() {}, error() {} },
    setTimeout: (fn) => { return 0; },
    clearTimeout() {},
    AbortController,
    DOMException: typeof DOMException !== "undefined" ? DOMException : Error,
    document,
    window,
    csrfFetch,
    createRequestToken: () => "tok-" + (tokenSeq += 1),
    showToast: (msg) => toasts.push(msg),
  };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync("static/js/ai_portfolio.js", "utf8"), ctx);
  return { byId, docListeners, winListeners, calls, toasts };
}

async function flush() {
  for (let i = 0; i < 6; i += 1) await Promise.resolve();
  await new Promise((r) => setImmediate(r));
}
"""


def test_ai_portfolio_bfcache_pageshow_replays_interrupted_generate_and_guards_rebalance() -> None:
    out = _run_node(
        AI_PORTFOLIO_HARNESS
        + r"""
(async () => {
  const app = bootAiPortfolio();
  // Initialise the panel and let the saved-list load settle.
  (app.docListeners.get("DOMContentLoaded") || []).forEach((fn) => fn());
  await flush();
  assert.strictEqual(app.calls.saved, 1, "saved portfolios loaded on init");

  // Switch to the AI tab -> auto load of the default "tech" preset starts.
  app.byId.get("pf-mode-ai").dispatch("click");
  await flush();
  assert.strictEqual(app.calls.generate.length, 1, "generate started once");
  assert.strictEqual(app.calls.generate[0].theme, "tech");
  const rebalanceBtn = app.byId.get("ai-pf-rebalance-btn");
  assert.strictEqual(rebalanceBtn.disabled, true, "loading disables rebalance button");

  // Entering bfcache aborts the in-flight request.
  (app.winListeners.get("pagehide") || []).forEach((fn) => fn({ persisted: true }));
  await flush();
  assert.strictEqual(app.calls.generate[0].signal.aborted, true, "pagehide aborts request");

  // Restoring from bfcache must restart the interrupted generation instead of
  // leaving the panel empty with no request in flight and tokens unused.
  (app.winListeners.get("pageshow") || []).forEach((fn) => fn({ persisted: true }));
  await flush();
  assert.strictEqual(app.calls.generate.length, 2, "pageshow replayed the aborted generate");
  assert.strictEqual(app.calls.generate[1].theme, "tech", "same preset resumed");
  assert.strictEqual(app.calls.generate[1].token, "tok-2", "fresh token for a new operation");
  assert.strictEqual(rebalanceBtn.disabled, true, "resumed request is loading again");

  // Resolve the resumed request with a portfolio.
  app.calls.generate[1].resolve(200, {
    ok: true,
    portfolio: {
      id: "custom-tech-1",
      theme: "tech",
      title: "Tech Leaders",
      description: "d",
      risk_level: "low",
      expected_return: "10%",
      commentary: "c",
      items: [
        { symbol: "AAPL", market: "us", name: "Apple", weight_pct: 100, target_price: 150, rationale: "r" },
      ],
    },
  });
  await flush();
  assert.strictEqual(rebalanceBtn.disabled, false, "rebalance re-enabled after load");

  // A synchronous double activation of rebalance must only POST once.
  const before = app.calls.rebalance.length;
  rebalanceBtn.dispatch("click");
  rebalanceBtn.dispatch("click");
  await flush();
  assert.strictEqual(app.calls.rebalance.length - before, 1, "rebalance guarded against double submit");

  // Cleanup the pending rebalance through the unload lifecycle.
  (app.winListeners.get("beforeunload") || []).forEach((fn) => fn());
  await flush();
  assert.ok(app.calls.rebalance[0].signal.aborted, "beforeunload aborts rebalance");
  process.stdout.write("aipf_ok");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    )
    assert out == "aipf_ok"


def test_constellation_ai_comparison_resumes_same_token_after_suspend() -> None:
    out = _run_node(r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeClassList() {
  const set = new Set();
  return {
    add(...c) { c.forEach((x) => set.add(x)); },
    remove(...c) { c.forEach((x) => set.delete(x)); },
    contains(c) { return set.has(c); },
    toggle(c, f) {
      if (f === undefined) { if (set.has(c)) set.delete(c); else set.add(c); }
      else if (f) set.add(c); else set.delete(c);
      return set.has(c);
    },
  };
}
function makeNode() {
  const node = {
    className: "",
    textContent: "",
    children: [],
    classList: makeClassList(),
    appendChild(c) { this.children.push(c); return c; },
    addEventListener() {},
    removeEventListener() {},
    setAttribute() {},
    removeAttribute() {},
    querySelector(sel) {
      if (sel === ".ai-loading-state") {
        return this.children.some((c) => c && c.className === "ai-loading-state") ? {} : null;
      }
      return null;
    },
  };
  return node;
}

const stockMap = new Map([
  ["AAPL", { symbol: "AAPL", market: "us", name: "Apple", price: 200, changePercent: 1.2, sector: "Tech" }],
  ["MSFT", { symbol: "MSFT", market: "us", name: "Microsoft", price: 400, changePercent: 0.8, sector: "Tech" }],
]);

const stateObj = {
  state: {
    connectedSymbols: ["AAPL", "MSFT"],
    stocks: stockMap,
    isConnectMode: true,
  },
  subscribe() { return () => {}; },
  toggleConnectMode() {},
  clearConnectedSymbols() {},
};

const toggleBtn = makeNode();
const closeBtn = makeNode();
const aiCompareBtn = makeNode();
aiCompareBtn.disabled = false;
const aiResultContainer = makeNode();

const fetchCalls = [];
let tokenSeq = 0;
let pendingResolve = null;

const globalObj = {
  console: { log() {}, warn() {}, error() {} },
  document: {
    getElementById: () => null,
    createElement: () => makeNode(),
    createTextNode: (t) => ({ textContent: t }),
  },
  createRequestToken: () => "tok-" + (tokenSeq += 1),
  apiFetch: (url, opts) => {
    fetchCalls.push({ url, body: JSON.parse(opts.body), signal: opts.signal });
    return new Promise((resolve, reject) => {
      pendingResolve = resolve;
      if (opts.signal) {
        opts.signal.addEventListener("abort", () => {
          const err = new Error("Aborted");
          err.name = "AbortError";
          reject(err);
        });
      }
    });
  },
  AbortController,
  DOMException: typeof DOMException !== "undefined" ? DOMException : Error,
  setTimeout,
  clearTimeout,
  Promise,
};
globalObj.window = globalObj;
vm.createContext(globalObj);
vm.runInContext(
  fs.readFileSync("static/js/experimental/constellation-controller.js", "utf8"),
  globalObj,
);

async function flush() {
  for (let i = 0; i < 6; i += 1) await Promise.resolve();
  await new Promise((r) => setImmediate(r));
}

(async () => {
  const ctrl = new globalObj.ConstellationController(stateObj, {
    toggleBtn: toggleBtn,
    closeBtn: closeBtn,
    aiCompareBtn: aiCompareBtn,
    aiResultContainer: aiResultContainer,
  });

  ctrl.runAiComparison();
  await flush();
  assert.strictEqual(fetchCalls.length, 1, "comparison started");
  assert.strictEqual(fetchCalls[0].body.request_token, "tok-1");

  // bfcache suspend aborts the in-flight comparison.
  ctrl.suspend();
  await flush();
  assert.strictEqual(fetchCalls[0].signal.aborted, true, "suspend aborts request");
  assert.strictEqual(aiCompareBtn.disabled, false, "button restored after suspend");

  // Resume replays the same request_token (idempotent poll, no second LLM job).
  ctrl.resume();
  await flush();
  assert.strictEqual(fetchCalls.length, 2, "resume restarted the comparison");
  assert.strictEqual(
    fetchCalls[1].body.request_token,
    "tok-1",
    "resume must reuse the suspended request_token",
  );
  assert.strictEqual(tokenSeq, 1, "no new request token generated on resume");

  pendingResolve({
    response: { ok: true, status: 200 },
    json: async () => ({ ok: true, reply: "AAPL is stronger", disclaimer: "d" }),
  });
  await flush();
  assert.ok(
    aiResultContainer.children.some((c) => c.className === "ai-comparison-card"),
    "comparison result rendered after resume",
  );

  // If connected symbols changed while suspended, resume must not replay.
  const before = fetchCalls.length;
  ctrl.runAiComparison();
  await flush();
  assert.strictEqual(fetchCalls.length, before + 1);
  ctrl.suspend();
  await flush();
  stateObj.state.connectedSymbols = ["AAPL"];
  ctrl.resume();
  await flush();
  assert.strictEqual(fetchCalls.length, before + 1, "mismatched symbols must not resume");

  ctrl.destroy();
  process.stdout.write("constellation_ok");
})().catch((e) => { console.error(e); process.exit(1); });
""")
    assert out == "constellation_ok"
