"""Shared helpers for the w10 cross-layer integration/E2E suite.

Keeps the new E2E tests focused on user-visible flows (API -> persistence ->
reload -> response envelope -> frontend VM) without re-implementing the
existing boundary helpers. Existing ``tests.test_support.w8_boundary``
primitives (strict JSON parsing, canonical envelope assertions and loopback
request plumbing) are re-exported so both suites agree on the wire contract.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

from app_state import app_state
from tests.test_support.environment import run_node_script
from tests.test_support.w8_boundary import (
    ERROR_ENVELOPE_KEYS,
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_error_envelope,
    assert_ok_envelope,
    post_json,
    strict_json,
)

__all__ = [
    "ERROR_ENVELOPE_KEYS",
    "LOOPBACK_ENV",
    "NODE_HARNESS",
    "ORIGIN_HEADERS",
    "assert_error_envelope",
    "assert_ok_envelope",
    "holding",
    "json_request",
    "mute_portfolio_side_effects",
    "mute_watchlist_side_effects",
    "node_run",
    "post_json",
    "read_user_stocks_bytes",
    "reload_user_stocks",
    "seed_market_cache",
    "strict_json",
]


def json_request(
    client: Any,
    method: str,
    path: str,
    payload: Any | None = None,
    *,
    headers: dict[str, str] | None = None,
    environ_base: dict[str, str] | None = None,
    raw_body: str | None = None,
) -> Any:
    """Send a JSON request from loopback with a trusted Origin by default."""
    merged_headers = dict(ORIGIN_HEADERS)
    if headers:
        merged_headers.update(headers)
    merged_env = dict(LOOPBACK_ENV)
    if environ_base:
        merged_env.update(environ_base)
    if raw_body is not None:
        data = raw_body
    elif payload is not None:
        data = json.dumps(payload)
    else:
        data = None
    return client.open(
        path,
        method=method,
        data=data,
        content_type="application/json",
        headers=merged_headers,
        environ_base=merged_env,
    )


@contextmanager
def mute_watchlist_side_effects() -> Iterator[None]:
    """Silence watchlist mutation follow-ups that would hit background work."""
    with ExitStack() as stack:
        stack.enter_context(
            patch("routes.stocks.views.schedule_sync_all_stocks_now", return_value=False)
        )
        stack.enter_context(patch("routes.stocks.common._sync_realtime_symbol", return_value=None))
        stack.enter_context(patch("routes.stocks.common._announce_watchlist_state", return_value=None))
        yield


@contextmanager
def mute_portfolio_side_effects() -> Iterator[None]:
    """Silence portfolio mutation follow-ups that would hit background work."""
    with ExitStack() as stack:
        stack.enter_context(
            patch("routes.stocks.portfolio.schedule_sync_all_stocks_now", return_value=False)
        )
        stack.enter_context(
            patch("routes.stocks.portfolio.announce_current_market_state", return_value=None)
        )
        stack.enter_context(
            patch("routes.stocks.portfolio.announce_real_market_state", return_value=None)
        )
        stack.enter_context(
            patch("routes.stocks.portfolio._invalidate_sse_payload_cache", return_value=None)
        )
        yield


def user_stocks_path() -> Path:
    import utils.storage as storage_module

    return Path(storage_module.USER_STOCKS_FILE)


def read_user_stocks_bytes() -> bytes:
    path = user_stocks_path()
    return path.read_bytes() if path.exists() else b""


def reload_user_stocks() -> None:
    import utils.storage as storage_module

    storage_module.load_user_stocks(force=True)


def holding(market: str, symbol: str) -> object:
    """Return the in-memory watchlist value for market/symbol under lock."""
    with app_state.market.user_stocks_lock:
        container = {
            "us": app_state.market.user_us,
            "jp": app_state.market.user_jp,
            "idx": app_state.market.user_idx,
        }[market]
        return container.get(symbol)


def seed_market_cache(rows_by_market: dict[str, list[dict[str, Any]]]) -> None:
    """Publish a deterministic snapshot cache for /api/stocks + snapshot tests."""
    cache = {
        "us": list(rows_by_market.get("us", [])),
        "jp": list(rows_by_market.get("jp", [])),
        "idx": list(rows_by_market.get("idx", [])),
    }
    with app_state.cache.sse_data_lock:
        app_state.market.current_stocks_cache = cache
        app_state.market.target_stocks_cache = {
            "us": list(cache["us"]),
            "jp": list(cache["jp"]),
            "idx": list(cache["idx"]),
        }


def node_run(script: str, *, context: str = "w10 E2E frontend harness") -> str:
    """Run a Node.js VM harness against the real frontend sources."""
    result = run_node_script(script, context=context)
    return result.stdout.strip()


NODE_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

function readRel(relPath) {
  return fs.readFileSync(path.join(process.cwd(), relPath), "utf8");
}

function extractBlock(src, marker) {
  const idx = src.indexOf(marker);
  assert.ok(idx !== -1, "missing marker: " + marker);
  let i = src.indexOf("(", idx);
  let p = 0;
  let seen = false;
  for (; i < src.length; i++) {
    if (src[i] === "(") { p++; seen = true; }
    else if (src[i] === ")") { p--; if (seen && p === 0) break; }
  }
  const open = src.indexOf("{", i);
  assert.ok(open !== -1, "missing body for " + marker);
  let d = 0;
  let inStr = null;
  let esc = false;
  let inLine = false;
  let inBlk = false;
  for (let j = open; j < src.length; j++) {
    const ch = src[j];
    const next = src[j + 1] || "";
    if (inLine) { if (ch === "\n") inLine = false; continue; }
    if (inBlk) { if (ch === "*" && next === "/") { inBlk = false; j++; } continue; }
    if (esc) { esc = false; continue; }
    if (inStr) {
      if (ch === "\\") esc = true;
      else if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === "/" && next === "/") { inLine = true; j++; continue; }
    if (ch === "/" && next === "*") { inBlk = true; j++; continue; }
    if (ch === '"' || ch === "'" || ch === "`") { inStr = ch; continue; }
    if (ch === "{") d++;
    else if (ch === "}") { d--; if (d === 0) return src.slice(idx, j + 1); }
  }
  throw new Error("unbalanced block: " + marker);
}

function makeClassList(initial) {
  const set = new Set(String(initial || "").split(/\s+/).filter(Boolean));
  return {
    add(...items) { items.forEach((c) => c && set.add(c)); },
    remove(...items) { items.forEach((c) => set.delete(c)); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return !!force;
    },
    replaceAll(str) {
      set.clear();
      String(str || "").split(/\s+/).filter(Boolean).forEach((c) => set.add(c));
    },
    toString() { return Array.from(set).join(" "); },
  };
}

function matchesSimple(el, sel) {
  const s = String(sel || "").trim();
  if (!s) return false;
  if (s.startsWith("#")) return el.id === s.slice(1);
  if (s.startsWith(".")) {
    return s.slice(1).split(".").every((cls) => cls && el.classList.contains(cls));
  }
  const dot = s.indexOf(".");
  if (dot > 0) {
    return el.tagName.toLowerCase() === s.slice(0, dot).toLowerCase()
      && s.slice(dot + 1).split(".").every((cls) => cls && el.classList.contains(cls));
  }
  return el.tagName.toLowerCase() === s.toLowerCase();
}

function matchesSelector(el, sel) {
  return String(sel || "").split(",").map((p) => p.trim()).filter(Boolean).some((part) => {
    let p = part;
    const notMatch = p.match(/:not\(([^)]+)\)/);
    if (notMatch) {
      if (matchesSimple(el, notMatch[1])) return false;
      p = p.replace(notMatch[0], "");
    }
    return matchesSimple(el, p);
  });
}

function collectDescendants(root, out) {
  for (const child of root.children || []) {
    out.push(child);
    collectDescendants(child, out);
  }
  return out;
}

function makeElement(tagName, text) {
  const listeners = new Map();
  const attrs = new Map();
  const children = [];
  const cls = makeClassList();
  const el = {
    nodeType: String(tagName).startsWith("#") ? 3 : 1,
    tagName: String(tagName).toUpperCase(),
    id: "",
    children,
    parentNode: null,
    parentElement: null,
    dataset: {},
    style: {
      display: "",
      setProperty(k, v) { this[k] = v; },
      getPropertyValue(k) { return this[k] || ""; },
    },
    hidden: false,
    disabled: false,
    draggable: false,
    value: "",
    type: "",
    scrollTop: 0,
    scrollHeight: 100,
    _text: String(text == null ? "" : text),
    get className() { return cls.toString(); },
    set className(v) { cls.replaceAll(v); },
    classList: cls,
    get textContent() {
      if (el.children.length) {
        return el._text + el.children.map((c) => c.textContent).join("");
      }
      return el._text;
    },
    set textContent(v) { el.children.length = 0; el._text = String(v == null ? "" : v); },
    setAttribute(k, v) {
      attrs.set(String(k), String(v));
      if (String(k) === "class") el.className = String(v);
    },
    getAttribute(k) { return attrs.has(String(k)) ? attrs.get(String(k)) : null; },
    hasAttribute(k) { return attrs.has(String(k)); },
    removeAttribute(k) { attrs.delete(String(k)); },
    appendChild(child) {
      if (!child) return child;
      if (typeof child === "string") child = makeElement("#text", child);
      child.parentNode = el;
      child.parentElement = el;
      el.children.push(child);
      return child;
    },
    append(...nodes) { nodes.forEach((n) => el.appendChild(n)); },
    insertBefore(node, ref) {
      if (!node) return node;
      node.parentNode = el;
      node.parentElement = el;
      const i = el.children.indexOf(ref);
      if (i === -1) el.children.push(node);
      else el.children.splice(i, 0, node);
      return node;
    },
    replaceChildren(...nodes) {
      el.children.length = 0;
      el._text = "";
      nodes.forEach((n) => el.appendChild(n));
    },
    remove() {
      if (el.parentNode && Array.isArray(el.parentNode.children)) {
        const i = el.parentNode.children.indexOf(el);
        if (i !== -1) el.parentNode.children.splice(i, 1);
      }
      el.parentNode = null;
      el.parentElement = null;
    },
    contains(other) {
      if (other === el) return true;
      return el.children.some((c) => c.contains && c.contains(other));
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type);
      if (!list) return;
      const i = list.indexOf(fn);
      if (i !== -1) list.splice(i, 1);
    },
    dispatchEvent(evt) {
      const list = listeners.get(evt.type) || [];
      list.slice().forEach((fn) => fn(evt));
    },
    click() {
      if (typeof el.onclick === "function") {
        el.onclick({ preventDefault() {}, stopPropagation() {} });
      }
      el.dispatchEvent({ type: "click", target: el, preventDefault() {}, stopPropagation() {} });
    },
    focus() {},
    blur() {},
    matches(sel) { return matchesSelector(el, sel); },
    querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      return collectDescendants(el, []).filter((c) => matchesSelector(c, sel));
    },
    closest(sel) {
      let cur = el;
      while (cur) {
        if (matchesSelector(cur, sel)) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
    getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20, bottom: 20 }; },
  };
  return el;
}

function makeDocument() {
  const byId = new Map();
  const docListeners = new Map();
  const doc = {
    readyState: "complete",
    body: makeElement("body"),
    activeElement: null,
    getElementById(id) { return byId.get(id) || null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeElement(tag); },
    createTextNode(text) { return makeElement("#text", String(text)); },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    register(id, el) {
      const node = el || makeElement("div");
      node.id = id;
      byId.set(id, node);
      return node;
    },
  };
  return doc;
}

function makeTimers() {
  const store = new Map();
  let nextId = 1;
  return {
    store,
    setTimeout(fn, ms) {
      const id = nextId++;
      store.set(id, { id, fn, ms, cleared: false });
      return id;
    },
    clearTimeout(id) {
      const t = store.get(id);
      if (t) t.cleared = true;
    },
    pendingCount() {
      return Array.from(store.values()).filter((t) => !t.cleared).length;
    },
    runPending() {
      const entries = Array.from(store.values()).filter((t) => !t.cleared);
      entries.forEach((t) => {
        if (!t.cleared) {
          t.cleared = true;
          t.fn();
        }
      });
      return entries.length;
    },
  };
}

async function flushPromises(rounds) {
  const n = rounds == null ? 8 : rounds;
  for (let i = 0; i < n; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
"""
