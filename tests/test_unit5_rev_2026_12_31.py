"""Regression tests for Unit 5 frontend review fixes (REV-20..REV-24)."""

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


def test_rev20_portfolio_summary_chart_seeds_empty_history_with_current_price() -> None:
    """REV-20: holdings with empty chart_data must be valued at stock.price, not 0."""
    src = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    assert "const fallbackPrice = toFiniteNumber(stock.price, 0);" in src
    script = r"""
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("static/js/ui.js", "utf8");
const start = src.indexOf("const lastPrices = new Map();");
const end = src.indexOf("const [year, month, day] =", start);
assert(start > 0 && end > start);
const snippet = src.slice(start, end) + "  return { totalValue };\n  });\n  return dataPoints;";
const makeStockKey = (m, s) => `${m}:${s}`;
const toFiniteNumber = (v, fb = 0) => {
  const n = Number(v);
  return Number.isFinite(n) ? n : fb;
};
const sortedDates = ["2026-12-30", "2026-12-31"];
const holdings = [
  { market: "us", symbol: "AAA", price: 100, shares: 10 },
  { market: "us", symbol: "BBB", price: 50, shares: 10 },
  { market: "us", symbol: "CCC", price: NaN, shares: 5 },
];
const stockHistoryMap = new Map([
  ["us:AAA", { days: new Map([["2026-12-30", 100], ["2026-12-31", 105]]), shares: 10, rate: 1 }],
  ["us:BBB", { days: new Map(), shares: 10, rate: 1 }],
  ["us:CCC", { days: new Map(), shares: 5, rate: 1 }],
]);
const fn = new Function("holdings", "stockHistoryMap", "sortedDates", "makeStockKey", "toFiniteNumber", snippet);
const out = fn(holdings, stockHistoryMap, sortedDates, makeStockKey, toFiniteNumber);
assert.strictEqual(out[0].totalValue, 1500);
assert.strictEqual(out[1].totalValue, 1550);
console.log("ok");
"""
    assert _run_node(script) == "ok"


def test_rev21_fallback_fx_rate_does_not_pin_portfolio_tab() -> None:
    """REV-21: fallback 150.0 must not set hasLiveExchangeRate or block live USDJPY."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const stateSrc = fs.readFileSync("static/js/state.js", "utf8");
const sandbox = {
  window: { getComputedStyle: () => ({ getPropertyValue: () => "" }) },
  document: { body: null, documentElement: null, getElementById: () => null },
  console,
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  DEFAULT_SYMBOLS: [],
  APP_CONFIG: {},
};
vm.createContext(sandbox);
vm.runInContext(stateSrc, sandbox);
const sm = vm.runInContext("state", sandbox);
assert.strictEqual(sm.hasLiveExchangeRate, false);
sm.updateIndices({});
assert.strictEqual(sm.exchangeRate, 150.0);
assert.strictEqual(sm.hasLiveExchangeRate, false);
sm.updateIndices({ USDJPY: { price: 158.42, change: 0.85 } });
assert.strictEqual(sm.exchangeRate, 158.42);
assert.strictEqual(sm.hasLiveExchangeRate, true);
console.log("ok");
"""
    assert _run_node(script) == "ok"
    chart_src = (ROOT / "static/js/chart.js").read_text(encoding="utf-8")
    assert "state.hasLiveExchangeRate &&" in chart_src
    ui_src = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    assert "portfolioFixedExchangeRate === null &&" in ui_src
    assert "state.hasLiveExchangeRate &&" in ui_src


def test_rev22_ai_dive_controller_sanitizes_analyze_v2_payload() -> None:
    """REV-22: chart_data is filtered to objects & capped at 5000; negative numerics become null."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const src = fs.readFileSync("static/js/experimental/ai-dive-controller.js", "utf8");
assert(src.includes(".slice(-5000)"));
const start = src.indexOf("const safePrice =");
const end = src.indexOf("request_token: global.createRequestToken(),", start);
assert(start > 0 && end > start);
const snippet = src.slice(start, end) + "request_token: 'tok' }; return payload;";
const chartData = Array.from({ length: 5500 }, (_, i) => ({ x: i, c: 100 }));
chartData.push(null, "bad", [1, 2], { x: 9999, c: 101 });
const stock = {
  symbol: "AAPL",
  name: "Apple",
  price: -1,
  marketCap: -100,
  peRatio: Infinity,
  chartData,
  market: "us",
};
const payload = new Function("stock", snippet)(stock);
assert.strictEqual(payload.price, null);
assert.strictEqual(payload.market_cap, null);
assert.strictEqual(payload.pe_ratio, null);
assert.strictEqual(payload.chart_data.length, 5000);
assert(payload.chart_data.every((e) => e !== null && typeof e === "object" && !Array.isArray(e)));
assert.strictEqual(payload.chart_data[payload.chart_data.length - 1].x, 9999);
console.log("ok");
"""
    assert _run_node(script) == "ok"


def test_rev23_heatmap_cleanup_calls_dispose_and_force_context_loss() -> None:
    """REV-23: cleanupHeatmapResources calls both dispose and forceContextLoss."""
    src = (ROOT / "static/js/heatmap.js").read_text(encoding="utf-8")
    start = src.index("const cleanupHeatmapResources = () => {")
    end = src.index('window.addEventListener("beforeunload", cleanupHeatmapResources);', start)
    assert start > 0 and end > start
    cleanup_body = src[start:end]
    assert "state.three.renderer.dispose()" in cleanup_body
    assert "state.three.renderer.forceContextLoss()" in cleanup_body


def test_rev24_chart_and_orbit_encode_query_parameters() -> None:
    """REV-24: market and period query parameters must be percent-encoded."""
    chart_src = (ROOT / "static/js/chart.js").read_text(encoding="utf-8")
    assert "&market=${encodeURIComponent(market)}&period=${encodeURIComponent(period)}" in chart_src
    orbit_src = (ROOT / "static/js/experimental/orbit-entry.js").read_text(encoding="utf-8")
    assert "`/api/heatmap?market=${encodeURIComponent(hmMarket)}`" in orbit_src
