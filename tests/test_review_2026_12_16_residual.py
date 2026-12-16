"""Residual-candidate disposition tests (REVIEW_FINDINGS_2026_12_16 supplement).

H-1: services.ai_service must import mistral_compat (which runs the
mistralai==2.4.6 guard) before any direct ``mistralai`` import.
M-01: every costly GET route must be in hooks._CROSS_SITE_COSTLY_GET_PATHS
so Sec-Fetch-Site cross-site rejection covers its side effects.
P-06 (remaining): analyze-v2 already runs fetch_stock inside its executor
job (not on the request thread); technical-lines fetches before the slot.
U-01: calculateSMA/calculateBollingerBands must be O(n) sliding-window
implementations with identical semantics (verified against naive oracles).
U-05: hidden-tab deltas sync state without card DOM writes; tombstones
still apply while hidden.
"""

from __future__ import annotations

import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_ai_service_imports_mistral_compat_before_direct_mistralai():
    src = (ROOT / "services" / "ai_service.py").read_text(encoding="utf-8")
    compat_pos = src.index("from mistral_compat import")
    direct_pos = src.index("from mistralai.")
    assert compat_pos < direct_pos


def test_costly_get_routes_are_all_sec_fetch_covered():
    from app_factory.hooks import _CROSS_SITE_COSTLY_GET_PATHS

    expected = {
        "/api/indices",
        "/api/stocks",
        "/api/stock-details",
        "/api/stock-history",
        "/api/search",
        "/api/heatmap",
        "/api/trending",
        "/api/screener",
        "/api/stocks/stream",
        "/stocks/stream",
        "/api/news",
        "/api/ai-portfolio",
    }
    missing = expected - set(_CROSS_SITE_COSTLY_GET_PATHS)
    assert not missing, f"costly GET paths missing Sec-Fetch-Site cover: {missing}"


def test_analyze_v2_fetches_inside_executor_job():
    import routes.api_analysis as analyzer

    src = inspect.getsource(analyzer)
    # fetch_stock for analyze-v2 lives inside _run_analyze_job (executor),
    # not inline in the request handler.
    job_pos = src.index("def _run_analyze_job")
    fetch_pos = src.index("fetched = fetch_stock(symbol, name, market)")
    assert job_pos < fetch_pos


def test_sma_sliding_window_matches_naive_oracle():
    import subprocess

    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync("static/js/chart.js", "utf8");
const smaStart = src.indexOf("function calculateSMA(");
const smaEnd = src.indexOf("\nfunction calculateEMA(");
const bbStart = src.indexOf("function calculateBollingerBands(");
const bbEnd = src.indexOf("\nfunction calculateRSI(");
const ctx = { console };
vm.createContext(ctx);
vm.runInContext(src.slice(smaStart, smaEnd) + ";" + src.slice(bbStart, bbEnd), ctx);

function naiveSMA(series, period) {
  const out = [];
  for (let i = 0; i < series.length; i++) {
    if (i < period - 1) { out.push(null); continue; }
    let s = 0, c = 0;
    for (let j = i - period + 1; j <= i; j++) {
      const v = typeof series[j] === "number" ? series[j] : (series[j]?.c ?? series[j]?.price);
      if (Number.isFinite(v)) { s += v; c++; }
    }
    out.push(c === period ? s / period : null);
  }
  return out;
}
function eq(a, b, msg) {
  if (a.length !== b.length) throw new Error(msg + " len " + a.length + " vs " + b.length);
  for (let i = 0; i < a.length; i++) {
    if (a[i] === null || b[i] === null) {
      if (a[i] !== b[i]) throw new Error(msg + " null mismatch at " + i + ": " + a[i] + " vs " + b[i]);
    } else if (Math.abs(a[i] - b[i]) > 1e-9) {
      throw new Error(msg + " value mismatch at " + i + ": " + a[i] + " vs " + b[i]);
    }
  }
}
const plain = Array.from({length: 50}, (_, i) => 100 + i * 1.5);
const objects = plain.map((c) => ({ c }));
const withGaps = plain.map((v, i) => (i % 7 === 3 ? null : v));
for (const p of [1, 5, 20, 25]) {
  eq(ctx.calculateSMA(plain, p), naiveSMA(plain, p), "plain p=" + p);
  eq(ctx.calculateSMA(objects, p), naiveSMA(objects, p), "objects p=" + p);
  eq(ctx.calculateSMA(withGaps, p), naiveSMA(withGaps, p), "gaps p=" + p);
}
// Bollinger: compare middle/upper/lower against naive variance.
function naiveBB(series, period, mult) {
  const sma = naiveSMA(series, period);
  const upper = [], middle = [], lower = [];
  for (let i = 0; i < series.length; i++) {
    const avg = sma[i];
    if (avg === null || i < period - 1) { upper.push(null); middle.push(null); lower.push(null); continue; }
    let vs = 0, c = 0;
    for (let j = i - period + 1; j <= i; j++) {
      const v = series[j];
      if (Number.isFinite(v)) { vs += Math.pow(v - avg, 2); c++; }
    }
    if (c !== period) { upper.push(null); middle.push(null); lower.push(null); continue; }
    const sd = Math.sqrt(vs / period);
    middle.push(avg); upper.push(avg + mult * sd); lower.push(avg - mult * sd);
  }
  return { upper, middle, lower };
}
const bb = ctx.calculateBollingerBands(plain, 20, 2);
const nb = naiveBB(plain, 20, 2);
eq(bb.middle, nb.middle, "bb middle");
eq(bb.upper, nb.upper, "bb upper");
eq(bb.lower, nb.lower, "bb lower");
console.log("ok");
"""
    result = subprocess.run(
        ["node", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout
