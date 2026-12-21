"""Contract and behavior regression tests for Unit 4 (REV-15..REV-22) JS fixes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node executable not available")
    proc = subprocess.run(
        [node, "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    return proc.stdout


def test_rev15_ai_portfolio_independent_save_copy_inflight_guards():
    src = (REPO_ROOT / "static/js/ai_portfolio.js").read_text(encoding="utf-8")
    assert "let isSavingPortfolio = false;" in src
    assert "let isCopyingPortfolio = false;" in src
    assert "saveBtn.disabled = isBusy || isSaving || !currentAiPortfolio;" in src
    assert "isCopying ||" in src


def test_rev16_fetch_initial_stocks_advances_indices_generation():
    api_src = (REPO_ROOT / "static/js/api.js").read_text(encoding="utf-8")
    main_src = (REPO_ROOT / "static/js/index_main.js").read_text(encoding="utf-8")
    assert "function advanceIndicesFetchGeneration()" in api_src
    assert "advanceIndicesFetchGeneration();" in main_src


def test_rev17_screener_clears_revert_timers_in_all_paths():
    src = (REPO_ROOT / "static/js/screener.js").read_text(encoding="utf-8")
    # Appears in definition + fetchScreenerResults + empty render + rAF + cleanupScreenerResources.
    assert src.count("clearPendingScreenerRevertTimers();") >= 4


def test_rev18_calculate_portfolio_metrics_rejects_nonfinite_and_bool_avg_fx():
    script = r"""
const fs = require("fs");
const vm = require("vm");
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
const start = uiSrc.indexOf("function calculatePortfolioMetrics(");
const end = uiSrc.indexOf("\nfunction ", start + 1);
const fnSrc = uiSrc.slice(start, end);
const ctx = {
  toFiniteNumber: (v, fallback) => {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") return fallback;
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  },
  isJapaneseMarketStock: () => false,
  isUsdHolding: () => true,
  getCurrencyInfo: () => ({ isUSD: true, symbol: "$" }),
  Number,
  Math,
  Array,
  Object,
  NaN,
  Infinity,
};
vm.createContext(ctx);
vm.runInContext(fnSrc, ctx);
for (const badFx of [Infinity, "Infinity", -Infinity, NaN, true, false, 0, -150, null, undefined, ""]) {
  const m = ctx.calculatePortfolioMetrics(
    [{ symbol: "AAPL", market: "us", shares: 1, avg_price: 100, price: 110, change: 0, avg_fx_rate: badFx }],
    150,
    150
  );
  if (!Number.isFinite(m.totalCost) || m.totalCost !== 15000 || !Number.isFinite(m.totalPl) || m.totalPl !== 1500) {
    throw new Error(`badFx=${String(badFx)} produced totalCost=${m.totalCost} totalPl=${m.totalPl}`);
  }
}
console.log("ok");
"""
    assert "ok" in _run_node(script)


def test_rev19_and_rev20_experimental_controllers_resume_after_bfcache():
    script = r"""
const fs = require("fs");
const vm = require("vm");

function loadController(path, globalName, extras = {}) {
  const src = fs.readFileSync(path, "utf8");
  const ctx = {
    window: null,
    document: {
      activeElement: null,
      contains: () => false,
      getElementById: () => null,
      createElement: () => ({
        className: "",
        textContent: "",
        style: {},
        appendChild() {},
        setAttribute() {},
        querySelector: () => null,
      }),
    },
    AbortController,
    Map,
    Set,
    Promise,
    console,
    setTimeout,
    clearTimeout,
    ...extras,
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  return ctx[globalName];
}

const TemporalController = loadController(
  "static/js/experimental/temporal-controller.js",
  "TemporalController"
);
const fetchedHistory = [];
const tState = {
  state: { selectedSymbol: "AAPL", timeGranularity: "1d" },
  subscribe: () => () => {},
};
const tc = new TemporalController(tState, {});
tc.fetchHistoryForSymbol = (sym, gran) => fetchedHistory.push(`${sym}:${gran}`);
tc.historyCache.clear();
tc.inFlightRequests.clear();
tc.resume();
if (fetchedHistory.length !== 1 || fetchedHistory[0] !== "AAPL:1d") {
  throw new Error(`unexpected history resume: ${JSON.stringify(fetchedHistory)}`);
}

const AiDiveController = loadController(
  "static/js/experimental/ai-dive-controller.js",
  "AiDiveController"
);
const fetchedNews = [];
const aState = {
  state: {
    aiDiveOpen: true,
    aiDiveSymbol: "AAPL",
    stocks: new Map([["AAPL", { symbol: "AAPL", name: "Apple" }]]),
  },
  subscribe: () => () => {},
};
const ac = new AiDiveController(aState, {});
ac.fetchAndRenderNews = (stock) => fetchedNews.push(stock.symbol);
ac._newsAbortController = new AbortController();
ac.suspend();
ac.resume();
if (fetchedNews.length !== 1 || fetchedNews[0] !== "AAPL") {
  throw new Error(`unexpected news resume: ${JSON.stringify(fetchedNews)}`);
}
const orbitSrc = fs.readFileSync("static/js/experimental/orbit-entry.js", "utf8");
if (!orbitSrc.includes("temporalController.resume?.();") || !orbitSrc.includes("aiDiveController.resume?.();")) {
  throw new Error("orbit-entry.js pageshow does not resume controllers");
}
console.log("ok");
"""
    assert "ok" in _run_node(script)


def test_rev21_ui_clears_completed_lines_controller():
    ui_src = (REPO_ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    assert "targetWrapper.__aiTechnicalLinesController = null;" in ui_src


def test_rev22_extension_clears_rejected_shutdown_token():
    src = (REPO_ROOT / "chrome_extension/background.js").read_text(encoding="utf-8")
    idx = src.index("if (isShutdownTokenError) {")
    snippet = src[idx : idx + 120]
    assert "setMnsShutdownToken(null);" in snippet
