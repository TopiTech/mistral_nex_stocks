"""Regression tests for Unit 6 (Frontend Core JS/TS, Feature Pages, Orbit, Templates & CSS)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
NODE_BIN = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"


def _run_node(script: str) -> None:
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_s7_frontend_core_regressions() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const path = require("path");

function extractFn(src, prefix) {
  const start = src.indexOf(prefix);
  assert(start !== -1, `missing ${prefix}`);
  const open = src.indexOf("{", start);
  let depth = 0;
  let inStr = null;
  let esc = false;
  for (let i = open; i < src.length; i += 1) {
    const ch = src[i];
    if (esc) { esc = false; continue; }
    if (inStr) {
      if (ch === "\\") esc = true;
      else if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === "`") inStr = ch;
    else if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced ${prefix}`);
}

const apiSrc = fs.readFileSync(path.join("static/js/api.js"), "utf8");
const chartSrc = fs.readFileSync(path.join("static/js/chart.js"), "utf8");
const uiSrc = fs.readFileSync(path.join("static/js/ui.js"), "utf8");
const tvSrc = fs.readFileSync(path.join("static/js/tradingview_manager.js"), "utf8");
const indexMainSrc = fs.readFileSync(path.join("static/js/index_main.js"), "utf8");
const rtSrc = fs.readFileSync(path.join("static/js/realtime_client.js"), "utf8");
const apiClientTs = fs.readFileSync(path.join("static/js/api_client.ts"), "utf8");

// S7-15: classifyAPIError resolves explicit requestUrl when timeout message omits path
{
  const ctx = {
    APIErrorType: {
      TIMEOUT: "timeout",
      ABORTED: "aborted",
      NETWORK: "network",
      RATE_LIMIT: "rate_limit",
      FORBIDDEN: "forbidden",
      SERVER_ERROR: "server_error",
      HTTP_ERROR: "http_error",
      PARSE_FAIL: "parse_fail",
      UNKNOWN: "unknown",
    },
    API_ERROR_MESSAGES: {
      timeout: (p) => `TIMEOUT:${p}`,
      network: () => "NET",
      rate_limit: () => "RL",
      forbidden: () => "403",
      server_error: () => "500",
      http_error: (s, u) => `${s}:${u}`,
      parse_fail: () => "PARSE",
      unknown: (e) => String(e),
    },
    API_ERROR_COLORS: { timeout: "#f00", aborted: "transparent", network: "#f00", unknown: "#f00" },
  };
  vm.runInNewContext(extractFn(apiSrc, "function classifyAPIError(") + "; this.classifyAPIError = classifyAPIError;", ctx);
  const timeoutErr = Object.assign(new Error("リクエストがタイムアウトしました"), { name: "TimeoutError" });
  const res = ctx.classifyAPIError(timeoutErr, undefined, "https://localhost:5000/api/stocks?full=1");
  assert.strictEqual(res.message, "TIMEOUT:/api/stocks?full=1");
}

// S7-14: formatPrice & formatMarketCap reject NaN / Infinity
{
  const chartCtx = {
    getCurrencySymbol: (stock) => (stock?.market === "jp" ? "¥" : "$"),
  };
  vm.runInNewContext(extractFn(chartSrc, "function formatPrice(") + "; this.formatPrice = formatPrice;", chartCtx);
  assert.strictEqual(chartCtx.formatPrice(NaN, { market: "us" }), "$--");
  assert.strictEqual(chartCtx.formatPrice(Infinity, { market: "us" }), "$--");
  assert.strictEqual(chartCtx.formatPrice(-Infinity, { market: "jp" }), "¥--");

  const uiCtx = {};
  const fmtMcapMatch = uiSrc.match(/const formatMarketCap = \(value\) => \{[\s\S]*?\n\};/);
  assert(fmtMcapMatch, "formatMarketCap not found");
  vm.runInNewContext(fmtMcapMatch[0] + "; this.formatMarketCap = formatMarketCap;", uiCtx);
  assert.strictEqual(uiCtx.formatMarketCap(NaN), "--");
  assert.strictEqual(uiCtx.formatMarketCap(Infinity), "--");
  assert.strictEqual(uiCtx.formatMarketCap(-Infinity), "--");
}

// S7-02 & S7-07 & S7-01 & S7-16 invariants
assert(apiSrc.includes("stock.chart_data.slice(-5000)"), "analyze-v2 payload must cap chart_data to 5000");
assert(uiSrc.includes("prefetch.formattedData.slice(-5000)"), "technical-lines payload must cap history_data to 5000");
assert(apiSrc.includes("hasIncomingStocks"), "processSseData must gate invalidation on non-empty stocks");
assert(apiSrc.includes("hasStateStocks"), "realtime/pts updates must gate invalidation on non-empty state.stocks");
assert(apiSrc.includes("persist: idx === 0"), "bulk/single analysis must persist ai_prev once per result");
assert(indexMainSrc.includes('DOM.get("search-results")'), "handleUrlSearchParam must target #search-results");
assert(indexMainSrc.includes("openPortfolioModal._openGen"), "openPortfolioModal must track modal generation");
assert(indexMainSrc.includes("invalidatePendingPortfolioSnapshot();"), "cleanup/save must invalidate pending snapshot");
assert(rtSrc.includes("hasResolvedFromState"), "realtime_client must decouple yfPrevClose from resolved state propagation");
assert(apiClientTs.includes("this.ssePendingReconnectTimeout = null;"), "api_client.ts must clear timer handle on fire");

// S7-03: chartErrorHosts routes portfolio wrapper to .pnl-chart-container using single-class selector
{
  const makeNode = (cls) => ({
    className: cls,
    querySelector(sel) {
      if (sel === `.${cls}`) return this;
      return (this.children || []).find((c) => c.className === sel.slice(1)) || null;
    },
    children: [],
  });
  const pfContainer = makeNode("pnl-chart-container");
  const hiddenContainer = makeNode("chart-container");
  const pfWrapper = {
    dataset: { stockKey: "us:AAPL", marketContext: "portfolio" },
    querySelector(sel) {
      if (sel === ".pnl-chart-container") return pfContainer;
      if (sel === ".chart-container") return hiddenContainer;
      return null;
    },
  };
  const uiCtx = {
    document: { getElementById: () => null },
    currentDrawerActiveWrapper: null,
  };
  vm.runInNewContext(extractFn(uiSrc, "function chartErrorHosts(") + "; this.chartErrorHosts = chartErrorHosts;", uiCtx);
  const hosts = uiCtx.chartErrorHosts(pfWrapper);
  assert.strictEqual(hosts[0], pfContainer);
}

// S7-12: TradingView symbol mapper parity (EURJPY=X, crypto pairs, bare 4-char JP code)
{
  const body = extractFn(tvSrc, "function resolveTvSymbolMetaJS(");
  const tvCtx = {
    window: {},
    KNOWN_US_STOCK_TV_MAP: {},
    resolveExchangePrefixJS: () => "",
  };
  vm.runInNewContext(body + "; this.resolveTvSymbolMetaJS = resolveTvSymbolMetaJS;", tvCtx);
  assert.strictEqual(tvCtx.resolveTvSymbolMetaJS("EURJPY=X").tvSymbol, "FX:EURJPY");
  assert.strictEqual(tvCtx.resolveTvSymbolMetaJS("ETH-USD").tvSymbol, "COINBASE:ETHUSD");
  assert.strictEqual(tvCtx.resolveTvSymbolMetaJS("SOL-JPY").tvSymbol, "BITFLYER:SOLJPY");
  assert.strictEqual(tvCtx.resolveTvSymbolMetaJS("7203").tvSymbol, "TSE:7203");
  assert.strictEqual(tvCtx.resolveTvSymbolMetaJS("130A").tvSymbol, "TSE:130A");
}
"""
    _run_node(script)


def test_s8_pages_orbit_templates_and_css_regressions() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const path = require("path");

const heatmapSrc = fs.readFileSync(path.join("static/js/heatmap.js"), "utf8");
const aiPfSrc = fs.readFileSync(path.join("static/js/ai_portfolio.js"), "utf8");
const screenerSrc = fs.readFileSync(path.join("static/js/screener.js"), "utf8");
const settingsSrc = fs.readFileSync(path.join("static/js/settings.js"), "utf8");
const orbitStateSrc = fs.readFileSync(path.join("static/js/experimental/orbit-state.js"), "utf8");
const orbitEntrySrc = fs.readFileSync(path.join("static/js/experimental/orbit-entry.js"), "utf8");
const aiDiveSrc = fs.readFileSync(path.join("static/js/experimental/ai-dive-controller.js"), "utf8");
const constellSrc = fs.readFileSync(path.join("static/js/experimental/constellation-controller.js"), "utf8");
const tempSrc = fs.readFileSync(path.join("static/js/experimental/temporal-controller.js"), "utf8");
const gestureSrc = fs.readFileSync(path.join("static/js/experimental/gesture-controller.js"), "utf8");
const a11ySrc = fs.readFileSync(path.join("static/js/experimental/accessibility-controller.js"), "utf8");

// S8-02: toFiniteOrNan rejects null, "", booleans and normalizeStock yields null price
{
  const fn1 = heatmapSrc.match(/  function toFiniteOrNan\(value\) \{[\s\S]*?\n  \}/)[0];
  const fn2 = heatmapSrc.match(/  function normalizeStock\(stock\) \{[\s\S]*?\n  \}/)[0];
  const ctx = { state: { sizeMetric: "market_cap" } };
  vm.runInNewContext(fn1 + "\n" + fn2 + "; this.toFiniteOrNan = toFiniteOrNan; this.normalizeStock = normalizeStock;", ctx);
  assert(Number.isNaN(ctx.toFiniteOrNan(null)));
  assert(Number.isNaN(ctx.toFiniteOrNan("")));
  assert(Number.isNaN(ctx.toFiniteOrNan(false)));
  assert(Number.isNaN(ctx.toFiniteOrNan(true)));
  const norm = ctx.normalizeStock({ symbol: "AAPL", price: null, change_percent: null, market_cap: 1e9 });
  assert.strictEqual(norm.price, null);
  assert.strictEqual(norm.size, 1e9);
}

// S8-01, S8-03, S8-04, S8-07..S8-14, S8-19, S8-20 source invariants
assert(aiDiveSrc.includes('(global.csrfFetch || fetch)("/api/news"'), "ai-dive news fallback must attach csrfFetch");
assert(aiPfSrc.includes("AI_PORTFOLIO_PRESET_IDS.has(activeAiPreset)"), "switchToAi must validate preset before generating");
assert(aiPfSrc.includes('typeof rawTarget === "boolean"') && aiPfSrc.includes('typeof rawWeight === "boolean"'), "copyAiPortfolioToMy must reject bool numerics");
assert(screenerSrc.includes("market: normalizedMarket"), "screener must submit normalizedMarket");
assert(screenerSrc.includes("parseFiniteScreenerNumber(stock.high)"), "screener high/low must use parseFiniteScreenerNumber");
assert(settingsSrc.includes("data?.fetching === true"), "settings fetchStocksForMarket must surface fetching/errors");
assert(settingsSrc.includes("if (headerBadge && data.model_badge)"), "settings save handlers must refresh .model-badge");
assert(orbitEntrySrc.includes("gestureController.suspend?.()"), "pagehide persisted branch must suspend Orbit controllers");
assert(aiDiveSrc.includes("suspend()") && constellSrc.includes("suspend()") && tempSrc.includes("suspend()") && gestureSrc.includes("suspend()"));
assert(gestureSrc.includes("this.state.setHoveredSymbol(null)"), "gesture handlePointerMove must clear hover off-canvas");
assert(orbitStateSrc.includes("const filteredConnected = prevConnected.filter"), "OrbitState.setStocks must prune stale connectedSymbols");
assert(tempSrc.includes('"time-badge error"'), "TemporalController must apply error class on ERROR badge");
assert(!a11ySrc.includes("this.closeSearchModal();\n            e.preventDefault();"), "AccessibilityController unreachable Escape branch should be removed");
assert(a11ySrc.includes("requestAnimationFrame(applyMessage)"), "AccessibilityController.announce must toggle text on next frame");
"""
    _run_node(script)

    colors_css = (ROOT_DIR / "static" / "css" / "colors.css").read_text(encoding="utf-8")
    assert "--color-muted: var(--text-muted);" in colors_css

    orbit_css = (ROOT_DIR / "static" / "css" / "experimental-orbit.css").read_text(encoding="utf-8")
    assert "flex-direction: row;" in orbit_css
    assert ".time-badge.error" in orbit_css

    screener_css = (ROOT_DIR / "static" / "css" / "screener.css").read_text(encoding="utf-8")
    assert 'td[data-colspan-full="8"]' in screener_css

    setup_css = (ROOT_DIR / "static" / "css" / "setup.css").read_text(encoding="utf-8")
    assert "button:disabled" in setup_css

    settings_css = (ROOT_DIR / "static" / "css" / "settings.css").read_text(encoding="utf-8")
    assert "var(--primary, #3b82f6)" in settings_css
    assert "#save-alpha-btn:disabled" in settings_css

    orbit_html = (ROOT_DIR / "templates" / "experimental_orbit.html").read_text(encoding="utf-8")
    assert 'id="orbit-search-empty"' in orbit_html

    setup_html = (ROOT_DIR / "templates" / "setup.html").read_text(encoding="utf-8")
    assert 'id="openaiPresetLabel"' in setup_html
    assert "<label>プリセット設定（ワンクリック適用）</label>" not in setup_html

    settings_html = (ROOT_DIR / "templates" / "settings.html").read_text(encoding="utf-8")
    assert 'aria-label="デフォルト表示モード選択"' in settings_html
    assert 'aria-label="市場騰落カラーテーマ選択"' in settings_html
    assert 'var(--accent,' not in settings_html
