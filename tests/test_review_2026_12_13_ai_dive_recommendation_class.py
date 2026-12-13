"""Regression tests for the AI Dive recommendation badge class (2026-12-13 review).

Root cause: ``renderAiAnalysisResult`` resolved the provider-supplied
recommendation through a plain object literal::

    const recClass = RECOMMENDATION_CLASS_MAP[rawRec] || ... || `rec-${...}`

``RECOMMENDATION_CLASS_MAP`` inherits ``Object.prototype``, so an external value
such as ``"constructor"`` or ``"__proto__"`` returned a *function* / *object*
instead of ``undefined``. That truthy value skipped the ``rec-*`` fallback and
was interpolated into ``className``, producing tokens like
``ai-rec-badge function Object() { [native code] }``. Unmapped text also reached
``className`` unfiltered (brackets, spaces, punctuation), yielding invalid CSS
class tokens.

The fix keeps the lookup to own string entries and reduces unmapped text to a
single ``a-z0-9-`` token. These tests pin both halves of that contract.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

_NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEl(id = "") {
  const classes = new Set();
  const attrs = new Map();
  return {
    id,
    textContent: "",
    disabled: false,
    children: [],
    className: "",
    style: {},
    classList: {
      add: (...n) => n.forEach((x) => classes.add(x)),
      remove: (...n) => n.forEach((x) => classes.delete(x)),
      toggle: (x, f) =>
        f === undefined
          ? classes.has(x)
            ? classes.delete(x)
            : classes.add(x)
          : f
            ? classes.add(x)
            : classes.delete(x),
      contains: (x) => classes.has(x),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    removeAttribute: (k) => attrs.delete(k),
    hasAttribute: (k) => attrs.has(k),
    appendChild(c) {
      this.children.push(c);
      return c;
    },
    querySelector: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
    focus: () => {},
    contains: () => false,
  };
}

const window = {
  location: { search: "", href: "http://localhost/experimental/orbit" },
  matchMedia: () => ({
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }),
  history: { replaceState: () => {} },
  APP_CONFIG: { ai_provider: "mistral" },
  createRequestToken: () => "tok-rec",
  apiFetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
};
window.window = window;

const document = {
  body: { classList: { contains: () => false } },
  activeElement: null,
  contains: () => false,
  getElementById: () => null,
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => ({ nodeValue: String(t), textContent: String(t) }),
};

const ctx = {
  window,
  global: window,
  document,
  console,
  URLSearchParams,
  URL,
  AbortController,
  DOMException,
  setTimeout,
  clearTimeout,
  Number,
  String,
  Object,
  Math,
  Array,
  Map,
  Set,
  Promise,
  localStorage: { getItem: () => null, setItem: () => {} },
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("static/js/experimental/data-adapter.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("static/js/experimental/orbit-state.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("static/js/experimental/ai-dive-controller.js", "utf8"), ctx);

const VALID_CLASS = /^ai-rec-badge rec-(strong-buy|buy|hold|sell|strong-sell|[a-z0-9]+(?:-[a-z0-9]+)*)$/;

function renderBadge(recommendation) {
  const state = new window.ObservatoryState();
  state.setStocks([
    { symbol: "AAPL", market: "us", name: "Apple", price: 180, changePercent: 1.5 },
  ]);
  const els = {
    overlay: makeEl("overlay"),
    closeBtn: makeEl("closeBtn"),
    symbolTitle: makeEl("symbolTitle"),
    nameSubtitle: makeEl("nameSubtitle"),
    tier1Container: makeEl("tier1"),
    tier2Container: makeEl("tier2"),
    tier3Container: makeEl("tier3"),
    tier4Container: makeEl("tier4"),
    tier4ProviderLabel: makeEl("providerLabel"),
    startAiBtn: makeEl("startBtn"),
  };
  const ctrl = new window.AiDiveController(state, els);
  state.openAiDive("AAPL");
  // The fake element does not clear children on textContent=""; the real
  // renderAiAnalysisResult starts from an empty container, so reset it here.
  els.tier4Container.children.length = 0;
  ctrl.renderAiAnalysisResult({ recommendation, sentiment: "ポジティブ" });
  const resultBox = els.tier4Container.children[0];
  const recHeader = resultBox.children[0];
  const recBadge = recHeader.children[0];
  return { className: recBadge.className, textContent: recBadge.textContent };
}

// 1. Prototype-chain names must not resolve to inherited members.
for (const hostile of [
  "constructor",
  "__proto__",
  "toString",
  "valueOf",
  "hasOwnProperty",
  "isPrototypeOf",
  "propertyIsEnumerable",
  "toLocaleString",
  "__defineGetter__",
]) {
  const { className } = renderBadge(hostile);
  assert.ok(
    VALID_CLASS.test(className),
    `prototype name ${hostile} produced invalid className: ${className}`,
  );
  assert.ok(
    !className.includes("function") && !className.includes("["),
    `prototype name ${hostile} leaked an inherited member: ${className}`,
  );
}

// 1a. Exact fallback tokens for the two canonical prototype names.
assert.strictEqual(renderBadge("constructor").className, "ai-rec-badge rec-constructor");
assert.strictEqual(renderBadge("__proto__").className, "ai-rec-badge rec-proto");

// 2. Documented English keys still map (exact and case-insensitive).
assert.strictEqual(renderBadge("STRONG_BUY").className, "ai-rec-badge rec-strong-buy");
assert.strictEqual(renderBadge("STRONG BUY").className, "ai-rec-badge rec-strong-buy");
assert.strictEqual(renderBadge("BUY").className, "ai-rec-badge rec-buy");
assert.strictEqual(renderBadge("buy").className, "ai-rec-badge rec-buy");
assert.strictEqual(renderBadge("HOLD").className, "ai-rec-badge rec-hold");
assert.strictEqual(renderBadge("SELL").className, "ai-rec-badge rec-sell");
// STRONG_SELL / "STRONG SELL" intentionally share the plain sell class.
assert.strictEqual(renderBadge("STRONG_SELL").className, "ai-rec-badge rec-sell");
assert.strictEqual(renderBadge("STRONG SELL").className, "ai-rec-badge rec-sell");

// 3. Japanese keys still map (exact match only, as before).
assert.strictEqual(renderBadge("強い買い").className, "ai-rec-badge rec-strong-buy");
assert.strictEqual(renderBadge("買い").className, "ai-rec-badge rec-buy");
assert.strictEqual(renderBadge("中立").className, "ai-rec-badge rec-hold");
assert.strictEqual(renderBadge("売り").className, "ai-rec-badge rec-sell");
assert.strictEqual(renderBadge("強い売り").className, "ai-rec-badge rec-sell");

// 4. Unmapped text is reduced to one CSS-safe token (was passed through raw).
const punctuation = renderBadge("1st Buy!");
assert.strictEqual(punctuation.className, "ai-rec-badge rec-1st-buy");
assert.strictEqual(punctuation.textContent, "1ST BUY!");

const bracketed = renderBadge("[object Object]");
assert.strictEqual(bracketed.className, "ai-rec-badge rec-object-object");

// 5. Non-string / empty values degrade to HOLD instead of "rec-undefined".
for (const empty of [undefined, null, "", "   "]) {
  const { className, textContent } = renderBadge(empty);
  assert.strictEqual(className, "ai-rec-badge rec-hold");
  assert.strictEqual(textContent, "HOLD");
}

const objectValue = renderBadge({ nested: true });
assert.strictEqual(objectValue.className, "ai-rec-badge rec-object-object");

const numeric = renderBadge(42);
assert.strictEqual(numeric.className, "ai-rec-badge rec-42");
assert.strictEqual(numeric.textContent, "42");

// 6. A long multi-word sentence still yields a single valid token.
const sentence = renderBadge("Buy   the dip / long term");
assert.ok(VALID_CLASS.test(sentence.className), sentence.className);
// Exactly two single-space separated tokens: the static badge class + one rec-* class.
const tokens = sentence.className.split(" ");
assert.strictEqual(tokens.length, 2, sentence.className);
assert.ok(tokens.every((t) => t && !/\s/.test(t)), sentence.className);

process.stdout.write("OK");
"""


def _run_node(script: str, timeout: int = 30) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for JavaScript VM regression tests")
    result = subprocess.run(
        [node, "-"],
        cwd=ROOT,
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, (
        f"Node script failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    )
    return result.stdout


def test_recommendation_badge_class_is_own_property_and_css_safe() -> None:
    """Provider text must never resolve prototype members or break the class list."""
    assert _run_node(_NODE_HARNESS) == "OK"


def test_ai_dive_controller_has_no_bare_map_lookup() -> None:
    """Guard the root cause: no unguarded ``RECOMMENDATION_CLASS_MAP[...]`` read."""
    source = (ROOT / "static/js/experimental/ai-dive-controller.js").read_text(
        encoding="utf-8"
    )
    assert "RECOMMENDATION_CLASS_MAP[rawRec]" not in source
    assert "hasOwnProperty.call(map, key)" in source
