"""Regression tests for the 2026-12-20 frontend review fixes.

Runs the shipped classic scripts in a Node ``vm`` sandbox, extracting only the
targeted function blocks so no browser or network is required.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent

_NODE_SCRIPT = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

function readRel(relPath) {
  return fs.readFileSync(path.join(process.cwd(), relPath), "utf8");
}

function extractNamedBlock(src, marker) {
  const start = src.indexOf(marker);
  assert(start !== -1, "Missing marker: " + marker);
  const declStart = src.lastIndexOf("\n", start) + 1;
  let i = src.indexOf("(", start);
  let parens = 0;
  let inParen = false;
  for (; i < src.length; i++) {
    if (src[i] === "(") { parens++; inParen = true; }
    else if (src[i] === ")") { parens--; if (inParen && parens === 0) break; }
  }
  const open = src.indexOf("{", i);
  let depth = 0;
  for (let j = open; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") {
      depth--;
      if (depth === 0) return src.slice(declStart, j + 1);
    }
  }
  throw new Error("Unbalanced block for " + marker);
}

(async () => {
  // 1. isElementInViewport falls back to layout only when the observer API is absent.
  const stateSrc = readRel("static/js/state.js");
  const visibleBlock = extractNamedBlock(stateSrc, "function isElementInViewport(el)");
  const viewCtx = { window: { innerWidth: 1000, innerHeight: 800 } };
  vm.runInNewContext(visibleBlock + "; this.isElementInViewport = isElementInViewport;", viewCtx);
  const el = {
    dataset: {},
    getBoundingClientRect: () => ({ top: 10, left: 10, bottom: 100, right: 100 }),
  };
  assert.strictEqual(viewCtx.isElementInViewport(el), true, "no observer: rect fallback must report visible");
  viewCtx.IntersectionObserver = function () {};
  assert.strictEqual(viewCtx.isElementInViewport(el), false, "observer present: cache stays authoritative");
  el.dataset.visible = "true";
  assert.strictEqual(viewCtx.isElementInViewport(el), true);

  // 2. Cancelling an AI-portfolio request clears the loading state.
  const pfSrc = readRel("static/js/ai_portfolio.js");
  const cancelBlock = extractNamedBlock(pfSrc, "function cancelAiPortfolioRequest()");
  const pfCtx = {
    aiPortfolioRequestGeneration: 0,
    aiPortfolioAbortController: { abort() { pfCtx.aborted = true; } },
    loadingCalls: [],
    showLoadingState: (value) => pfCtx.loadingCalls.push(value),
  };
  vm.runInNewContext(cancelBlock + "; this.cancelAiPortfolioRequest = cancelAiPortfolioRequest;", pfCtx);
  pfCtx.cancelAiPortfolioRequest();
  assert.strictEqual(pfCtx.aborted, true);
  assert.deepStrictEqual(pfCtx.loadingCalls, [false], "cancel must clear the loading state");
  assert.strictEqual(pfCtx.aiPortfolioAbortController, null);

  // 3. The initial-loading timeout state clears aria-busy.
  const uiSrc = readRel("static/js/ui.js");
  const timeoutBlock = extractNamedBlock(uiSrc, "function renderInitialLoadingTimeoutState()");
  const attrs = {};
  const container = {
    querySelectorAll: () => [],
    setAttribute: (key, value) => { attrs[key] = value; },
    appendChild: () => {},
    set textContent(_value) {},
  };
  const uiCtx = {
    document: { getElementById: (id) => (id === "us-stocks" ? container : null) },
    createEl: (tag, cls, text) => ({ tag, cls, text }),
  };
  vm.runInNewContext(timeoutBlock + "; this.renderInitialLoadingTimeoutState = renderInitialLoadingTimeoutState;", uiCtx);
  uiCtx.renderInitialLoadingTimeoutState();
  assert.strictEqual(attrs["aria-busy"], "false", "timeout state must clear aria-busy");

  // 4. openRoute reports failure instead of opening a dead tab.
  const bgSrc = readRel("chrome_extension/background.js");
  const openRouteBlock = extractNamedBlock(bgSrc, "async function openRoute(route)");
  const routeCtx = {
    checkHealth: async () => ({ ok: false }),
    sanitizeRoute: (route) => route,
    BACKEND_URLS: ["http://127.0.0.1:5000"],
    chrome: { tabs: { create: async () => { routeCtx.created = true; } } },
  };
  vm.runInNewContext(openRouteBlock + "; this.openRoute = openRoute;", routeCtx);
  const routeRes = await routeCtx.openRoute("/main");
  assert.strictEqual(routeRes.ok, false);
  assert.strictEqual(routeCtx.created, undefined, "must not open a tab for an unreachable backend");

  // 5. The accessibility controller syncs its initial reduced-motion state.
  const accSrc = readRel("static/js/experimental/accessibility-controller.js");
  const accCtx = {
    window: { addEventListener: () => {}, removeEventListener: () => {} },
    document: { addEventListener: () => {}, getElementById: () => null },
    console,
  };
  vm.runInNewContext(accSrc, accCtx);
  const motionBtn = {
    attributes: {},
    classList: { toggle: () => {} },
    addEventListener: () => {},
    removeEventListener: () => {},
    setAttribute(key, value) { this.attributes[key] = value; },
    querySelector: () => ({ textContent: "" }),
  };
  const controllerState = {
    state: { reducedMotion: true },
    subscribe: () => () => {},
    toggleReducedMotion: () => {},
  };
  new accCtx.window.AccessibilityController(controllerState, { motionBtn });
  assert.strictEqual(
    motionBtn.attributes["aria-pressed"],
    "true",
    "initial reduced-motion preference must be reflected in the toggle",
  );

  console.log("FRONTEND REVIEW FIXES PASS");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def test_frontend_review_fixes() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for frontend regression tests")
    result = subprocess.run(
        [node, "-"],
        cwd=ROOT_DIR,
        input=_NODE_SCRIPT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert result.stdout.strip().endswith("FRONTEND REVIEW FIXES PASS")
