"""Regression tests for Unit 4 (Frontend core, Experimental Orbit & CSS) fixes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    assert node is not None, "node is required for frontend regression tests"
    proc = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        # node writes UTF-8; without an explicit encoding Windows decodes with
        # the active ANSI code page (e.g. cp932) and mangles Japanese labels.
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_fix07_load_portfolio_snapshot_stamps_market_and_renders_new_rows() -> None:
    """FIX-07: loadPortfolioSnapshot must stamp market on snapshot-only rows and call renderStocks."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync("static/js/index_main.js", "utf8");
const rendered = [];
let updatedStocks = null;

const sandbox = {
  console,
  URLSearchParams,
  AbortController,
  Set,
  Map,
  Promise,
  setTimeout,
  clearTimeout,
  addEventListener: () => {},
  removeEventListener: () => {},
  window: {},
  DOM: { get: () => null },
  document: {
    querySelector: () => ({ id: "tab-jp" }),
    getElementById: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
  },
  logger: { warn: () => {}, error: () => {}, info: () => {}, debug: () => {} },
  state: {
    stocks: {
      us: [{ symbol: "AAPL", market: "us", price: 200 }],
      jp: [],
      idx: [],
    },
    updateStocks(next) {
      updatedStocks = next;
      this.stocks = next;
    },
  },
  renderPortfolio: () => {},
  renderStocks: (market, rows) => {
    rendered.push({ market, symbols: rows.map((r) => r.symbol), markets: rows.map((r) => r.market) });
  },
  apiFetch: async () => ({
    data: {
      ok: true,
      stocks: {
        us: [{ symbol: "AAPL", shares: 2, avg_price: 150 }],
        jp: [{ symbol: "7203.T", price: 2500, shares: 100 }],
        idx: [],
      },
    },
  }),
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(src, sandbox);

(async () => {
  await sandbox.loadPortfolioSnapshot();
  console.log(JSON.stringify({ updatedStocks, rendered }));
})();
"""
    out = _run_node(script)
    jp_rows = out["updatedStocks"]["jp"]
    assert len(jp_rows) == 1
    assert jp_rows[0]["symbol"] == "7203.T"
    assert jp_rows[0]["market"] == "jp"
    assert out["rendered"] == [{"market": "jp", "symbols": ["7203.T"], "markets": ["jp"]}]


def test_fix08_analyze_btn_does_not_reveal_ai_section_while_busy() -> None:
    """FIX-08: Clicking .analyze-btn when state.isAnalyzing is true must not reveal .ai-section."""
    ui_src = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    idx = ui_src.index('setupBtn(".analyze-btn"')
    snippet = ui_src[idx : idx + 500]
    assert "if (!state.isAnalyzing)" in snippet
    guard_pos = snippet.index("if (!state.isAnalyzing)")
    show_pos = snippet.index('aiSection?.classList.add("show")')
    assert guard_pos < show_pos


def test_fix09_temporal_controller_syncs_ui_immediately_on_uncached_fetch() -> None:
    """FIX-09: Uncached fetchHistoryForSymbol must clear activeHistory and sync granularity/timeline before awaiting fetch."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync("static/js/experimental/temporal-controller.js", "utf8");
const events = [];
let resolveFetch;

const sandbox = {
  console,
  AbortController,
  Map,
  Set,
  Promise,
  setTimeout,
  clearTimeout,
  addEventListener: () => {},
  removeEventListener: () => {},
  window: {},
  DOM: { get: () => null },
  document: {
    getElementById: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
  },
  apiFetch: () =>
    new Promise((resolve) => {
      events.push("fetch_started");
      resolveFetch = resolve;
    }),
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(src, sandbox);

const TemporalController = sandbox.TemporalController;
const fakeState = {
  state: { selectedSymbol: null, timeGranularity: "3mo", timeCursor: 0, stocks: new Map() },
  data: { activeHistory: [{ dateStr: "2026-01-01", close: 100 }] },
  subscribe: () => () => {},
  setTimeCursor: () => {},
  setTimeGranularity: () => {},
};
const timeSlider = { disabled: false, addEventListener: () => {}, removeEventListener: () => {} };
const timeDisplay = { textContent: "履歴取得に失敗しました" };
const timeBadge = { textContent: "ERROR", className: "time-badge error" };
const ctrl = new TemporalController(fakeState, { timeSlider, timeDisplay, timeBadge });
ctrl.syncGranularityUI = (p) => events.push("syncGranularity:" + p);

fakeState.state.selectedSymbol = "NVDA";
fakeState.state.timeGranularity = "1y";
const pending = ctrl.fetchHistoryForSymbol("NVDA", "1y", 0);
const activeHistoryDuringFetch = fakeState.data.activeHistory.slice();
const uiDuringFetch = {
  disabled: timeSlider.disabled,
  display: timeDisplay.textContent,
  badge: timeBadge.textContent,
};
resolveFetch({ history: [] });
pending.then(() => {
  console.log(JSON.stringify({ events, activeHistoryDuringFetch, uiDuringFetch }));
});
"""
    out = _run_node(script)
    assert out["activeHistoryDuringFetch"] == []
    assert out["events"].index("syncGranularity:1y") < out["events"].index("fetch_started")
    assert out["uiDuringFetch"] == {
        "disabled": True,
        "display": "リアルタイム (最新)",
        "badge": "LIVE",
    }


def test_fix10_ai_dive_rerun_suspend_resets_loading_spinner() -> None:
    """FIX-10: Re-running AI Dive resets _hasAnalysisResult and suspend() clears .ai-loading-box."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync("static/js/experimental/ai-dive-controller.js", "utf8");
let resetCalls = 0;

function makeEl(tag) {
  return {
    tagName: tag,
    className: "",
    textContent: "",
    disabled: false,
    children: [],
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    querySelector(sel) {
      if (sel === ".ai-loading-box") {
        return this.children.find((c) => c.className === "ai-loading-box") || null;
      }
      return null;
    },
  };
}

const sandbox = {
  console,
  AbortController,
  Map,
  Set,
  Promise,
  setTimeout,
  clearTimeout,
  addEventListener: () => {},
  removeEventListener: () => {},
  window: {},
  DOM: { get: () => null },
  document: {
    getElementById: () => null,
    createElement: (tag) => makeEl(tag),
    createTextNode: (t) => ({ nodeType: 3, textContent: t }),
    addEventListener: () => {},
    removeEventListener: () => {},
  },
  createRequestToken: () => "tok_ai_dive_rerun_123456",
  apiFetch: () => new Promise(() => {}),
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(src, sandbox);

const AiDiveController = sandbox.AiDiveController;
const fakeState = {
  state: { aiDiveOpen: true, aiDiveSymbol: "AAPL", stocks: new Map([["AAPL", { symbol: "AAPL", price: 200, market: "us" }]]) },
  subscribe: () => () => {},
};
const ctrl = new AiDiveController(fakeState);
const tier4 = makeEl("div");
const startBtn = makeEl("button");
ctrl.els = { tier4Container: tier4, startAiBtn: startBtn };
ctrl._hasAnalysisResult = true;
ctrl.resetTier4Ai = () => {
  resetCalls += 1;
  tier4.children = [];
};

// Trigger re-run (leaves request in flight with .ai-loading-box present)
ctrl.runDeepAiAnalysis({ symbol: "AAPL", price: 200, market: "us" });
const hasResultDuringRerun = ctrl._hasAnalysisResult;
const hasSpinnerBeforeSuspend = Boolean(tier4.querySelector(".ai-loading-box"));

ctrl.suspend();
const hasSpinnerAfterSuspend = Boolean(tier4.querySelector(".ai-loading-box"));

console.log(
  JSON.stringify({
    hasResultDuringRerun,
    hasSpinnerBeforeSuspend,
    hasSpinnerAfterSuspend,
    resetCalls,
    btnDisabled: startBtn.disabled,
  }),
);
"""
    out = _run_node(script)
    assert out["hasResultDuringRerun"] is False
    assert out["hasSpinnerBeforeSuspend"] is True
    assert out["hasSpinnerAfterSuspend"] is False
    assert out["resetCalls"] == 1
    assert out["btnDisabled"] is False


def test_fix11_mobile_observatory_disclaimer_anchored_to_header() -> None:
    """FIX-11: Mobile media query must anchor .observatory-disclaimer-panel to .observatory-header."""
    css = (ROOT / "static/css/experimental-orbit.css").read_text(encoding="utf-8")
    mq_idx = css.index("@media (max-width: 768px)")
    mq_block = css[mq_idx : mq_idx + 1200]
    assert ".observatory-disclaimer {" in mq_block
    assert "position: static;" in mq_block
    assert ".observatory-disclaimer-panel {" in mq_block
    assert "left: 12px;" in mq_block
    assert "right: 12px;" in mq_block
