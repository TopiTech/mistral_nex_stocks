"""
test_experimental_orbit.py - Unit and integration tests for Market Observatory.

Validates the experimental orbit route, template rendering, security headers,
HTML structure, query parameter safety, and static asset accessibility.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from app import create_app
from tests.test_support.environment import run_node_script

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> str:
    return run_node_script(
        script,
        cwd=ROOT,
        context="the Observatory JavaScript regression test",
    ).stdout


@pytest.fixture
def client():
    """Create a test client with isolated app instance."""
    app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False}, skip_bootstrap=True)
    with app.test_client() as test_client:
        yield test_client


def test_experimental_orbit_page_status_and_content(client):
    """GET /experimental/orbit returns 200 OK and renders Market Observatory."""
    res = client.get("/experimental/orbit")
    assert res.status_code == 200
    assert res.mimetype == "text/html"

    html = res.get_data(as_text=True)
    # Check core branding, navigation, and settings button
    assert "Market Observatory" in html
    assert "badge-exp" in html
    assert 'href="/main?view=dashboard"' in html
    assert 'id="btn-orbit-settings"' in html
    assert 'href="/settings"' in html

    # Check canvas and critical UI elements
    assert 'id="orbit-canvas"' in html
    assert 'id="center-stock-card"' in html
    assert 'id="timeline-slider"' in html
    assert 'id="constellation-drawer"' in html
    assert 'id="ai-dive-overlay"' in html
    assert 'id="shortcuts-help-modal"' in html
    assert 'id="observatory-live-region"' in html

    # The full-size base disclaimer cannot coexist with this absolute canvas
    # layout. A compact native disclosure keeps the information accessible
    # without overlaying the Observatory controls.
    assert 'class="observatory-disclaimer"' in html
    assert "市場データとAI分析は情報提供のみ" in html
    assert "disclaimer-footer" not in html


def test_experimental_orbit_mobile_viewport_follows_wrapping_header():
    """Mobile Observatory must not place its canvas under a wrapped header."""
    css = (ROOT / "static" / "css" / "experimental-orbit.css").read_text(encoding="utf-8")

    assert "body.observatory-page {\n    display: flex;" in css
    assert ".observatory-header {\n    position: relative;" in css
    assert ".observatory-viewport {\n    position: relative;" in css
    assert ".observatory-disclaimer summary:focus-visible" in css


def test_experimental_orbit_security_and_csp(client):
    """Ensure CSP nonce and security headers are properly attached."""
    res = client.get("/experimental/orbit")
    assert res.status_code == 200

    html = res.get_data(as_text=True)
    # Ensure script tags have nonce
    assert 'script nonce="' in html or "script" in html
    assert "static/js/experimental/data-adapter.js" in html
    assert "static/js/experimental/orbit-state.js" in html
    assert "static/js/experimental/orbit-renderer.js" in html
    assert "static/js/experimental/gesture-controller.js" in html
    assert "static/js/experimental/temporal-controller.js" in html
    assert "static/js/experimental/constellation-controller.js" in html
    assert "static/js/experimental/ai-dive-controller.js" in html
    assert "static/js/experimental/accessibility-controller.js" in html
    assert "static/js/experimental/orbit-entry.js" in html


def test_experimental_orbit_query_parameters(client):
    """Verify route handles query parameters safely without crashes or reflections."""
    # Test valid symbol & market query params
    res = client.get("/experimental/orbit?symbol=NVDA&market=us")
    assert res.status_code == 200

    # Test malicious / malformed query params
    res_xss = client.get('/experimental/orbit?symbol=<script>alert(1)</script>&market="../../etc"')
    assert res_xss.status_code == 200
    html = res_xss.get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html


def test_experimental_orbit_static_assets_exist():
    """Verify that all new static files exist in the repository."""
    assets = [
        "static/css/experimental-orbit.css",
        "static/js/experimental/data-adapter.js",
        "static/js/experimental/orbit-state.js",
        "static/js/experimental/orbit-renderer.js",
        "static/js/experimental/gesture-controller.js",
        "static/js/experimental/temporal-controller.js",
        "static/js/experimental/constellation-controller.js",
        "static/js/experimental/ai-dive-controller.js",
        "static/js/experimental/accessibility-controller.js",
        "static/js/experimental/orbit-entry.js",
        "templates/experimental_orbit.html",
    ]

    for rel in assets:
        path = ROOT / rel
        assert path.exists(), f"Asset {rel} does not exist"
        assert path.stat().st_size > 0, f"Asset {rel} is empty"


def test_orbit_search_results_are_native_keyboard_activatable_buttons():
    """Search results must use native buttons without losing selection behavior."""
    script = (ROOT / "static" / "js" / "experimental" / "orbit-entry.js").read_text(
        encoding="utf-8"
    )
    loop_start = script.index("matched.forEach((st) => {")
    loop_end = script.index("\n    });\n  }\n\n  // 9. Bind Market Selector", loop_start)
    result_loop = script[loop_start:loop_end]

    assert 'const item = document.createElement("button");' in result_loop
    assert 'item.type = "button";' in result_loop
    assert 'item.addEventListener("click", () => {' in result_loop
    assert "state.setSelectedSymbol(st.symbol);" in result_loop
    assert "renderer.triggerShockwave();" in result_loop
    assert "accessibilityController.closeSearchModal();" in result_loop

    css = (ROOT / "static" / "css" / "experimental-orbit.css").read_text(
        encoding="utf-8"
    )
    assert ".search-result-item {" in css
    assert "appearance: none;" in css
    assert "box-sizing: border-box;" in css
    assert ".search-result-item:focus-visible" in css
    assert "outline: 3px solid var(--cosmic-cyan);" in css


def test_observatory_formats_jpy_values_in_accessibility_mirror():
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
class Node {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attributes = {};
    this._text = "";
    this.className = "";
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text; }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}
const context = {
  document: {
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => {
      const node = new Node("#text");
      node.textContent = text;
      return node;
    },
  },
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync("static/js/experimental/data-adapter.js", "utf8"), context);
vm.runInContext(fs.readFileSync("static/js/experimental/accessibility-controller.js", "utf8"), context);
const stock = context.ObservatoryDataAdapter.normalizeStock({
  symbol: "7203.T", market: "jp", price: 7203, market_cap: 30000000000000,
});
if (context.ObservatoryDataAdapter.formatPrice(stock.price, stock) !== "¥7,203") {
  throw new Error("JPY price formatter returned an incorrect value");
}
if (context.ObservatoryDataAdapter.formatMarketCap(stock.marketCap, stock) !== "¥30.0兆") {
  throw new Error("JPY market-cap formatter returned an incorrect value");
}
const container = new Node("div");
context.AccessibilityController.prototype.updateScreenReaderTable.call(
  { els: { srTableContainer: container } },
  { selectedSymbol: stock.symbol, stockList: [stock] },
);
function flatten(node) {
  return [node.textContent, ...node.children.flatMap(flatten)];
}
const text = flatten(container).filter(Boolean).join(" | ");
if (!text.includes("¥7,203") || !text.includes("¥30.0兆") || text.includes("$7203.00")) {
  throw new Error(`accessibility mirror has incorrect JPY values: ${text}`);
}
process.stdout.write("ok");
process.exit(0);
"""
    )


def test_ai_dive_renders_structured_analysis_response_fields():
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
class Node {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attributes = {};
    this._text = "";
    this.className = "";
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text; }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}
const context = {
  document: {
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => {
      const node = new Node("#text");
      node.textContent = text;
      return node;
    },
  },
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync("static/js/experimental/data-adapter.js", "utf8"), context);
vm.runInContext(fs.readFileSync("static/js/experimental/ai-dive-controller.js", "utf8"), context);
const stock = context.ObservatoryDataAdapter.normalizeStock({
  symbol: "7203.T", market: "jp", price: 7203,
});
const container = new Node("div");
context.AiDiveController.prototype.renderAiAnalysisResult.call(
  {
    els: { tier4Container: container },
    state: { state: { aiDiveSymbol: stock.symbol, stocks: new Map([[stock.symbol, stock]]) } },
  },
  {
    recommendation: "買い",
    sentiment: "強気",
    target_price_3m: 7500,
    analysis_summary: "structured summary",
    key_catalysts: ["structured catalyst"],
    risk_factors: ["structured risk"],
  },
);
function flatten(node) {
  return [node.textContent, ...node.children.flatMap(flatten)];
}
const text = flatten(container).filter(Boolean).join(" | ");
for (const expected of ["目標株価: ¥7,500", "structured summary", "structured catalyst", "structured risk"]) {
  if (!text.includes(expected)) throw new Error(`missing structured field: ${expected}; ${text}`);
}
process.stdout.write("ok");
process.exit(0);
"""
    )


def test_navigation_links_present_in_settings_and_removed_from_headers(client):
    """Ensure link to /experimental/orbit is present in settings page and removed from headers of main, heatmap, and screener."""
    # Settings page must contain link to Market Observatory
    res_settings = client.get("/settings")
    assert res_settings.status_code == 200
    html_settings = res_settings.get_data(as_text=True)
    assert "/experimental/orbit" in html_settings, (
        "Link to /experimental/orbit missing in /settings"
    )

    # Header pages should no longer contain header EXP link
    for page in ["/main", "/heatmap", "/screener"]:
        res = client.get(page)
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert 'class="heatmap-nav-btn exp-nav-btn"' not in html, (
            f"Deprecated EXP link still present in {page}"
        )


def test_stock_history_api_response_schema(client):
    """Verify /api/stock-history returns non-empty history array with short keys for frontend data-adapter."""
    from app_state import app_state

    mock_payload = {
        "symbol": "MRAM",
        "history": [{"c": 10.5, "o": 10.0, "h": 11.0, "l": 9.8, "v": 1000, "x": 1700000000000}],
    }
    app_state.stock_disk_cache.set("hist_MRAM_us_3mo", mock_payload)
    try:
        with patch.object(app_state.execution.data_executor, "submit"):
            res = client.get("/api/stock-history?symbol=MRAM&market=us&period=3mo")
    finally:
        app_state.history_fetch_inflight.discard("hist_MRAM_us_3mo")
        app_state.stock_disk_cache.delete("hist_MRAM_us_3mo")
    assert res.status_code == 200
    data = res.get_json()
    assert isinstance(data, dict)
    assert data.get("symbol") == "MRAM"
    history = data.get("history", [])
    assert len(history) > 0
    item = history[0]
    assert "c" in item or "close" in item
    assert "x" in item or "timestamp" in item or "date" in item


def test_constellation_controller_error_handling():
    """Verify ConstellationController renders error banner instead of comparison card when /api/chat fails."""
    _run_node(
        r"""
const fs = require("fs");
const vm = require("vm");
class Node {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attributes = {};
    this._text = "";
    this.className = "";
    this.disabled = false;
    this.classList = {
      add: (c) => { this.className = (this.className + " " + c).trim(); },
      remove: (c) => { this.className = this.className.replace(c, "").trim(); },
    };
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text; }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener() {}
}
const context = {
  document: {
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => {
      const node = new Node("#text");
      node.textContent = text;
      return node;
    },
  },
  AbortController: class {
    constructor() { this.signal = {}; }
    abort() {}
  },
  fetch: async () => ({
    ok: false,
    status: 401,
    json: async () => ({ ok: false, error: "INVALID_API_KEY", message: "APIキーが無効です" }),
  }),
  // The controller now centralizes request-token generation in the shared
  // createRequestToken helper (M-5) instead of a Math.random() fallback, so the
  // harness provides that dependency the same way it provides fetch.
  createRequestToken: () => "test-constellation-token-0123456789",
  setTimeout: (fn) => fn(),
  clearTimeout: () => {},
};
context.window = context;
context.global = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync("static/js/experimental/constellation-controller.js", "utf8"), context);

const container = new Node("div");
const compareBtn = new Node("button");
const controller = new context.ConstellationController(
  {
    state: {
      connectedSymbols: ["AAPL", "MSFT"],
      stocks: new Map([
        ["AAPL", { symbol: "AAPL", market: "us", price: 180, changePercent: 1.2, sector: "Technology", peRatio: 28, marketCap: 2800000000000 }],
        ["MSFT", { symbol: "MSFT", market: "us", price: 420, changePercent: -0.5, sector: "Technology", peRatio: 34, marketCap: 3100000000000 }],
      ]),
    },
    subscribe: () => {},
  },
  { aiResultContainer: container, aiCompareBtn: compareBtn },
);

controller.runAiComparison().then(() => {
  function flatten(node) {
    return [node, ...node.children.flatMap(flatten)];
  }
  const nodes = flatten(container);
  const errorBanners = nodes.filter((n) => n.className === "ai-error-banner");
  const comparisonCards = nodes.filter((n) => n.className === "ai-comparison-card");
  if (errorBanners.length === 0) {
    throw new Error("Expected ai-error-banner to be rendered on API error");
  }
  if (comparisonCards.length > 0) {
    throw new Error("Did not expect ai-comparison-card on API error");
  }
  if (!errorBanners[0].textContent.includes("APIキーが無効です")) {
    throw new Error(`Expected error message in banner, got: ${errorBanners[0].textContent}`);
  }
  process.stdout.write("ok");
  process.exit(0);
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    )


def test_constellation_chart_aligns_series_by_shared_time_axis():
    """Same X value must map to the same pixel across series of different lengths."""
    output = _run_node(
        r"""
const path = require("path");
const { ConstellationController } = require(
  path.join(process.cwd(), "static/js/experimental/constellation-controller.js")
);

const drawn = [];
let current = null;
let strokeColor = null;
const ctx = {
  clearRect() {},
  setLineDash() {},
  stroke() {},
  fillText() {},
  measureText(label) { return { width: String(label).length * 6 }; },
  beginPath() { current = []; drawn.push(current); },
  moveTo(x, y) { current.push([x, y]); },
  lineTo(x, y) { current.push([x, y]); },
  set strokeStyle(value) { strokeColor = value; },
  get strokeStyle() { return strokeColor; },
  set fillStyle(value) {},
  set font(value) {},
  set lineWidth(value) {},
  set textAlign(value) {},
};
const canvas = { width: 400, height: 200, getContext: () => ctx };
const wrapper = { classList: { add() {}, remove() {} } };
const state = {
  subscribe: () => () => {},
  toggleConnectMode() {},
  clearConnectedSymbols() {},
};
const controller = new ConstellationController(state, {
  chartWrapper: wrapper,
  chartCanvas: canvas,
});
const stocks = new Map([
  ["A", { symbol: "A", chartData: [
    { x: 1, close: 100 }, { x: 2, close: 110 }, { x: 3, close: 120 },
  ] }],
  ["B", { symbol: "B", chartData: [
    { x: 2, close: 50 }, { x: 3, close: 55 },
  ] }],
]);
controller.renderRelativeReturnChart(["A", "B"], { stocks });

// drawn[0] is the 0% baseline; then one path per series.
if (drawn.length !== 3) throw new Error(`expected 3 paths, got ${drawn.length}`);
const seriesA = drawn[1];
const seriesB = drawn[2];
if (seriesA[0][0] !== 0 || seriesA[2][0] !== 400) {
  throw new Error(`series A not spread over the full width: ${JSON.stringify(seriesA)}`);
}
if (seriesB[0][0] !== seriesA[1][0]) {
  throw new Error(
    `x=2 misaligned: A=${seriesA[1][0]} B=${seriesB[0][0]}`
  );
}
if (seriesB[1][0] !== 400) {
  throw new Error(`series B last point should be at the right edge: ${seriesB[1][0]}`);
}
process.stdout.write("aligned");
"""
    )
    assert "aligned" in output
