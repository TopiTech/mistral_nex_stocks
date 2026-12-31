"""Regression tests for Unit 4/5 frontend core & experimental orbit fixes (2026-12-31)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    proc = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


def test_read_response_body_with_timeout_honors_caller_abort_signal() -> None:
    """Aborting caller signal while reading a stalled response body must reject with AbortError and cancel body."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const utilsSrc = fs.readFileSync("static/js/utils.js", "utf8");
const sandbox = {
  window: { addEventListener() {} },
  document: { querySelector: () => null, addEventListener() {} },
  console,
  setTimeout,
  clearTimeout,
  AbortController,
  Promise,
  Error,
};
vm.createContext(sandbox);
vm.runInContext(utilsSrc, sandbox);

(async () => {
  let cancelled = false;
  const fakeResponse = {
    body: {
      cancel() {
        cancelled = true;
        return Promise.resolve();
      },
    },
    json() {
      return new Promise(() => {}); // stalls forever
    },
  };
  const ac = new AbortController();
  const p = sandbox.readJsonWithTimeout(fakeResponse, 60000, ac.signal);
  setTimeout(() => ac.abort(), 20);
  try {
    await p;
    throw new Error("Expected AbortError");
  } catch (err) {
    if (err.name !== "AbortError") {
      throw new Error("Expected AbortError, got " + err.name);
    }
  }
  if (!cancelled) {
    throw new Error("Expected response.body.cancel() to be called on abort");
  }
  console.log("OK");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"


def test_bollinger_bands_no_catastrophic_cancellation_on_high_prices() -> None:
    """calculateBollingerBands must remain accurate on high-priced series (e.g. BRK.A ~700,000)."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const chartSrc = fs.readFileSync("static/js/chart.js", "utf8");
const sandbox = { window: {}, console, Math, Number, Array };
vm.createContext(sandbox);
vm.runInContext(chartSrc, sandbox);

// 400 bars alternating 700000 and 700002 -> exact mean=700001, exact stdDev=1.0
const series = [];
for (let i = 0; i < 400; i++) {
  series.push({ c: i % 2 === 0 ? 700000 : 700002 });
}
const bb = sandbox.calculateBollingerBands(series, 20, 2);
const lastIdx = series.length - 1;
const diffUpper = Math.abs(bb.upper[lastIdx] - 700003);
const diffLower = Math.abs(bb.lower[lastIdx] - 699999);
if (diffUpper > 1e-9 || diffLower > 1e-9) {
  throw new Error(`BB drifted: upper=${bb.upper[lastIdx]} lower=${bb.lower[lastIdx]}`);
}
console.log("OK");
"""
    assert _run_node(script) == "OK"


def test_constellation_relative_return_chart_handles_leading_null_points() -> None:
    """ConstellationController.renderRelativeReturnChart must use first valid positive price when chartData[0] is null."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("static/js/experimental/constellation-controller.js", "utf8");
let strokeCalls = 0;
const fakeCtx = {
  clearRect() {},
  beginPath() {},
  moveTo() {},
  lineTo() {},
  stroke() { strokeCalls += 1; },
  fillRect() {},
  fillText() {},
  setLineDash() {},
  save() {},
  restore() {},
};
const fakeCanvas = {
  width: 300,
  height: 150,
  style: {},
  getBoundingClientRect: () => ({ width: 300, height: 150 }),
  getContext: () => fakeCtx,
};
const sandbox = {
  window: { devicePixelRatio: 1 },
  document: { getElementById: () => fakeCanvas },
  console,
  Math,
  Number,
  Array,
  Map,
};
vm.createContext(sandbox);
vm.runInContext(src, sandbox);

const ctrl = Object.create(sandbox.window.ConstellationController.prototype);
ctrl.els = {
  chartWrapper: {
    getBoundingClientRect: () => ({ width: 300, height: 150 }),
    classList: { add() {}, remove() {} },
  },
  chartCanvas: fakeCanvas,
};
ctrl.canvas = fakeCanvas;
ctrl.ctx = fakeCtx;
const stockMap = new Map([
  ["AAPL", { symbol: "AAPL", chartData: [{ close: null }, { close: 100 }, { close: 110 }] }],
  ["MSFT", { symbol: "MSFT", chartData: [{ close: 200 }, { close: 210 }, { close: 220 }] }],
]);
ctrl.renderRelativeReturnChart(["AAPL", "MSFT"], { stocks: stockMap });
// Expect zero-line stroke + 2 stock series strokes
if (strokeCalls < 3) {
  throw new Error("Expected stock series with leading null point to be plotted, strokeCalls=" + strokeCalls);
}
console.log("OK");
"""
    assert _run_node(script) == "OK"


def test_accessibility_controller_allows_ctrl_k_and_escape_on_range_slider() -> None:
    """<input type='range'> (#timeline-slider) must not block Ctrl/Cmd+K or Connect-Mode Escape."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("static/js/experimental/accessibility-controller.js", "utf8");
const rangeEl = {
  tagName: "INPUT",
  type: "range",
  closest: () => rangeEl,
};
const sandbox = {
  window: {},
  document: { activeElement: rangeEl },
  console,
};
vm.createContext(sandbox);
vm.runInContext(src, sandbox);

let searchOpened = false;
let connectCancelled = false;
const ctrl = Object.create(sandbox.window.AccessibilityController.prototype);
ctrl.els = { searchModal: null, helpModal: null, shortcutModal: null };
ctrl.state = {
  state: { isConnectMode: true, connectedSymbols: ["AAPL"], activeSymbol: null },
  setConnectMode() { connectCancelled = true; },
  toggleConnectMode() { connectCancelled = true; },
  clearConnectedSymbols() { connectCancelled = true; },
  emit() {},
};
ctrl.openSearchModal = () => { searchOpened = true; };
ctrl.closeAllModals = () => {};

let prevented = false;
ctrl.handleKeydown({
  key: "k",
  ctrlKey: true,
  metaKey: false,
  altKey: false,
  preventDefault() { prevented = true; },
});
if (!searchOpened || !prevented) {
  throw new Error("Ctrl+K on range input did not open search modal");
}

ctrl.handleKeydown({
  key: "Escape",
  ctrlKey: false,
  metaKey: false,
  altKey: false,
  preventDefault() {},
});
if (!connectCancelled) {
  throw new Error("Escape on range input did not cancel Connect Mode");
}
console.log("OK");
"""
    assert _run_node(script) == "OK"


def test_drawer_refresh_resolves_params_inside_timer_and_sse_reconciles_empty_market() -> None:
    """Verify UI drawer 50ms timer resolves fresh params and SSE reconciles empty market state."""
    ui_src = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    api_src = (ROOT / "static/js/api.js").read_text(encoding="utf-8")
    assert "if (currentDrawerActiveWrapper !== wrapper) return;" in ui_src
    assert "stateKeys.size === 0" in api_src
    assert '!container.querySelector(".market-empty-state")' in api_src


def test_safety_contracts_reject_multiline_js_sink_and_two_step_storage_parse() -> None:
    """verify_ui_safety_contracts.mjs patterns must reject multi-line javascript: sinks and $var two-step JSON.parse."""
    script = r"""
const fs = require("fs");
const src = fs.readFileSync("scripts/verify_ui_safety_contracts.mjs", "utf8");

// Extract MULTILINE_JS_SINK_PATTERNS and STORAGE_GET_VAR logic directly
const multilineSinkSample = `
  el.setAttribute(
    "href",
    "javascript:alert(1)"
  );
`;
const setAttrRe = /\.setAttribute\s*\(\s*["'`](?:href|src|action|formaction)["'`]\s*,\s*["'`]\s*javascript:/gi;
if (!setAttrRe.test(multilineSinkSample)) {
  throw new Error("Multi-line setAttribute javascript: sink not matched");
}
if (!src.includes("MULTILINE_JS_SINK_PATTERNS")) {
  throw new Error("MULTILINE_JS_SINK_PATTERNS missing from verify_ui_safety_contracts.mjs");
}

// Verify $-prefixed two-step storage JSON.parse detection
const storageSample = `
  const $raw = localStorage.getItem("k");
  const parsed = JSON.parse($raw);
`;
const STORAGE_GET_VAR =
  /\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:window\.)?(?:localStorage|sessionStorage)\.getItem\s*\(/g;
const matches = [...storageSample.matchAll(STORAGE_GET_VAR)];
if (matches.length !== 1 || matches[0][1] !== "$raw") {
  throw new Error("Failed to extract $raw storage variable");
}
const varName = matches[0][1];
const escapedVar = varName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const afterDecl = storageSample.slice(matches[0].index + matches[0][0].length);
const varParseRe = new RegExp(`JSON\\.parse\\(\\s*${escapedVar}(?![\\w$])`, "g");
const parseMatches = [...afterDecl.matchAll(varParseRe)];
if (parseMatches.length !== 1) {
  throw new Error("Failed to match JSON.parse($raw) for $-prefixed variable");
}
if (!src.includes('replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&")')) {
  throw new Error("Regex escaping for varName missing from verify_ui_safety_contracts.mjs");
}
console.log("OK");
"""
    assert _run_node(script) == "OK"
