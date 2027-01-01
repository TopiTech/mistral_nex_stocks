"""Regression tests for the 2027-01-01 frontend (w6) review fixes.

Covers:
- Malformed SSE/stock rows (null, primitive, array, missing/blank symbol) are
  dropped during normalization/merge instead of creating symbol-less phantom
  cards or crashing on `null.symbol`; non-array market payloads keep the
  existing list instead of throwing or clearing it.
- refreshCredentialState() keeps the last known credential flags when the 200
  response body cannot be parsed (stall/truncation) instead of defaulting to
  `{}` -> HAS_MISTRAL_API_KEY=false -> redirect to /setup.
- The bulk-analyze result detail button escapes selector values through a
  helper that works when CSS.escape is unavailable (older WebViews).
- drawChart()/drawPnLChart() (and the portfolio chart constructors) degrade
  cleanly when the Chart.js CDN bundle is unavailable instead of throwing a
  ReferenceError from `new Chart(...)`.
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
        timeout=40,
        check=False,
    )
    assert proc.returncode == 0, (
        "node failed:\nSTDOUT:\n" + proc.stdout + "\nSTDERR:\n" + proc.stderr
    )
    return proc.stdout.strip()


def test_malformed_stock_rows_are_dropped_by_prepare_and_merge() -> None:
    script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");
const { pathToFileURL } = require("url");

(async () => {
  const { extractFunction } = await import(
    pathToFileURL(path.join(process.cwd(), "scripts", "_brace_matcher.mjs")).href
  );
  const src = fs.readFileSync("static/js/api.js", "utf8");
  const ctx = { LIVE_QUOTE_FIELDS: [] };
  vm.createContext(ctx);
  vm.runInContext(
    [
      extractFunction(src, "_sseStockList", "api.js"),
      extractFunction(src, "_prepareSseIncomingStocks", "api.js"),
      extractFunction(src, "mergeStocksWithExistingHistory", "api.js"),
    ].join("\n"),
    ctx,
  );

  // Null / primitive / array / symbol-less rows must not survive normalization.
  const prepared = ctx._prepareSseIncomingStocks(
    {
      us: [
        null,
        "bad",
        42,
        ["AAPL"],
        { symbol: "" },
        { symbol: "   " },
        { symbol: 123 },
        { symbol: "AAPL", price: 5, _removed: true },
        { symbol: "MSFT", price: 9 },
      ],
    },
    { isDiff: true, isInitialSnapshot: false },
  );
  assert.strictEqual(
    JSON.stringify(prepared.incomingData.us.map((s) => s.symbol)),
    JSON.stringify(["AAPL", "MSFT"]),
  );
  assert.strictEqual(prepared.incomingData.us[1].market, "us");
  assert.strictEqual(
    JSON.stringify(prepared.removedEntries),
    JSON.stringify([{ market: "us", symbol: "AAPL" }]),
  );

  // mergeStocksWithExistingHistory tolerates junk on both sides: junk in the
  // existing state must not throw (null.symbol), junk incoming rows are dropped.
  const existing = {
    us: [null, { symbol: "AAPL", price: 1 }, "junk", { symbol: "  " }],
    jp: [],
    idx: [],
  };
  const merged = ctx.mergeStocksWithExistingHistory(
    {
      us: [null, { symbol: "AAPL", price: 7 }, { symbol: undefined }, 9],
      jp: { bad: 1 },
    },
    existing,
    false,
  );
  assert.strictEqual(
    JSON.stringify(merged.us.map((s) => s.symbol)),
    JSON.stringify(["AAPL"]),
  );
  assert.strictEqual(merged.us[0].price, 7);
  // Non-array market payload keeps the existing list instead of clearing it.
  assert.strictEqual(merged.jp, existing.jp);
  assert.strictEqual(merged.idx, existing.idx);

  // Normal snapshot/diff behavior still works (regression).
  const normal = ctx._prepareSseIncomingStocks(
    { us: [{ symbol: "AAPL", price: 10 }] },
    { isDiff: false, isInitialSnapshot: true },
  );
  const normalMerged = ctx.mergeStocksWithExistingHistory(normal.incomingData, existing, false);
  assert.strictEqual(
    JSON.stringify(normalMerged.us.map((s) => s.symbol)),
    JSON.stringify(["AAPL"]),
  );
  assert.strictEqual(normalMerged.us[0].price, 10);
  process.stdout.write("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"


def test_refresh_credential_state_keeps_flags_on_body_read_failure() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function buildContext() {
  const ctx = {
    window: {},
    APP_CONFIG: {
      ai_provider: "mistral",
      preview_mode: false,
      has_ai_access: true,
      has_mistral_api_key: true,
    },
    document: { querySelectorAll: () => [], getElementById: () => null },
    fetchWithTimeout: async () => ({ ok: true }),
    FAST_FETCH_TIMEOUT_MS: 3000,
    readJsonWithTimeout: async () => {
      throw new Error("body read timed out");
    },
    console,
    Map,
    Set,
    Date,
    Object,
  };
  ctx.window.APP_CONFIG = ctx.APP_CONFIG;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync("static/js/state.js", "utf8"), ctx);
  return ctx;
}

(async () => {
  const ctx = buildContext();
  const result = await ctx.refreshCredentialState();
  // A 200 response whose body could not be read is NOT evidence the key was
  // removed: flags must stay as loaded from APP_CONFIG.
  assert.strictEqual(vm.runInContext("HAS_MISTRAL_API_KEY", ctx), true);
  assert.strictEqual(result.has_ai_access, true);
  assert.strictEqual(ctx.APP_CONFIG.has_ai_access, true);

  // A parsed response still updates the flags as before.
  ctx.readJsonWithTimeout = async () => ({
    ok: true,
    has_ai_access: false,
    has_mistral_api_key: false,
    preview_mode: true,
    ai_provider: "openai_compatible",
  });
  const updated = await ctx.refreshCredentialState();
  assert.strictEqual(vm.runInContext("HAS_MISTRAL_API_KEY", ctx), false);
  assert.strictEqual(vm.runInContext("IS_PREVIEW_MODE", ctx), true);
  assert.strictEqual(ctx.APP_CONFIG.ai_provider, "openai_compatible");
  assert.strictEqual(updated.has_ai_access, false);

  // An explicit error envelope (ok:false) also leaves the flags untouched.
  ctx.readJsonWithTimeout = async () => ({ ok: false, error: "denied" });
  await ctx.refreshCredentialState();
  assert.strictEqual(vm.runInContext("IS_PREVIEW_MODE", ctx), true);
  process.stdout.write("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"


def test_selector_escape_helper_works_without_css_escape() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const path = require("path");
const { pathToFileURL } = require("url");

(async () => {
  const { extractFunction } = await import(
    pathToFileURL(path.join(process.cwd(), "scripts", "_brace_matcher.mjs")).href
  );
  const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
  const helperSrc = extractFunction(uiSrc, "escapeCssSelectorValue", "ui.js");

  // Modern browsers delegate to CSS.escape.
  const modern = { CSS: { escape: (s) => "ESC:" + s }, String };
  vm.createContext(modern);
  vm.runInContext(helperSrc + "; this.fn = escapeCssSelectorValue;", modern);
  assert.strictEqual(modern.fn('us:BRK.B'), "ESC:us:BRK.B");

  // Environments without CSS.escape must not throw; quotes/colons are escaped.
  const legacy = { String };
  vm.createContext(legacy);
  vm.runInContext(helperSrc + "; this.fn = escapeCssSelectorValue;", legacy);
  const escaped = legacy.fn('us:BRK"B');
  assert.strictEqual(escaped.includes('\\"'), true);
  assert.strictEqual(escaped, String.raw`us\:BRK\"B`);
  assert.strictEqual(legacy.fn(null), "");

  // The bulk-result detail handler must use the guarded helper, not bare CSS.escape.
  const handler = uiSrc.slice(uiSrc.indexOf("bulk-card-detail-btn"));
  assert.ok(handler.includes("escapeCssSelectorValue(stockKey)"));
  assert.ok(handler.includes('escapeCssSelectorValue(item.symbol || "")'));
  assert.strictEqual(
    (uiSrc.match(/CSS\.escape\(/g) || []).length,
    1,
    "the only CSS.escape() call is the one inside the guarded helper",
  );
  process.stdout.write("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"


def test_chart_renderers_degrade_when_chart_library_is_missing() -> None:
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const path = require("path");
const { pathToFileURL } = require("url");

(async () => {
  const { extractFunction } = await import(
    pathToFileURL(path.join(process.cwd(), "scripts", "_brace_matcher.mjs")).href
  );
  const chartSrc = fs.readFileSync("static/js/chart.js", "utf8");
  const errors = [];
  const chartCtx = {
    chartInstances: new Map(),
    document: { getElementById: () => null, querySelector: () => null },
    createEl: (tag, cls, text) => ({ tag, cls, text }),
    getChartAnimationEnabled: () => false,
    getChartPref: (_k, _p, d) => d,
    getColorSchemePreference: () => "us_standard",
    getCurrencySymbol: () => "$",
    getStockByKey: () => null,
    destroyChart: () => {},
    _safeDestroyChart: () => {},
    showChartError: (wrapper, msg, type) => { errors.push({ msg, type }); },
    showToast: () => {},
    Array,
    Number,
    Date,
    Math,
    Boolean,
    Object,
    String,
  };
  vm.createContext(chartCtx);
  vm.runInContext(
    extractFunction(chartSrc, "drawChart", "chart.js") +
      "\n" +
      extractFunction(chartSrc, "drawPnLChart", "chart.js"),
    chartCtx,
  );

  const canvas = { getContext: () => ({}) };
  const wrapper = {
    isConnected: true,
    dataset: { stockKey: "us:AAPL", market: "us" },
    querySelector: (sel) => (sel === ".chart-canvas" ? canvas : null),
  };
  // Chart is intentionally undefined in this context (CDN script failed).
  chartCtx.drawChart(wrapper, [{ x: 1, c: 10 }, { x: 2, c: 11 }], [], {});
  assert.strictEqual(errors.length, 1, "missing Chart library must surface one error");
  assert.strictEqual(errors[0].type, "error");
  assert.ok(errors[0].msg.includes("チャートライブラリ"));

  // drawPnLChart must throw nothing when Chart is missing.
  chartCtx.drawPnLChart(canvas, [{ x: 1, c: 10 }, { x: 2, c: 11 }], 100, {});

  // The portfolio PnL/summary/sector constructors in ui.js are guarded too.
  const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
  const guarded = uiSrc.match(/if \(typeof Chart === "undefined"\) return;/g) || [];
  assert.ok(
    guarded.length >= 2,
    "ui.js portfolio chart constructors must return early when Chart is missing",
  );
  process.stdout.write("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    assert _run_node(script) == "OK"
