"""Cross-layer integration tests: transport errors, timezone, search & UI helper.

Covers the Flask handler boundary (404/405/413/500/503), strict JSON for every
error shape, UTC-aware health timestamps, search query length/special-character
boundaries with secret redaction, and the frontend `isCsrfRejection` helper
consuming the real backend CSRF/business 400 envelopes through a Node VM.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import requests

from app import app
from app_state import app_state
from constants import MAX_JSON_SIZE
from error_codes import ErrorCode
from tests.test_support.environment import run_node_script
from tests.test_support.w8_boundary import (
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_error_envelope,
    assert_ok_envelope,
    post_json,
)


@pytest.fixture
def client() -> Iterator[object]:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as test_client:
        yield test_client


def test_transport_error_handlers_share_the_ui_envelope_and_hide_internals(
    client: object,
) -> None:
    missing = client.get("/api/w8-missing-route")
    assert_error_envelope(missing, status=404, error_code=ErrorCode.NOT_FOUND)

    wrong_method = client.delete("/api/stocks/add")
    method_body = assert_error_envelope(
        wrong_method, status=405, error_code=ErrorCode.METHOD_NOT_ALLOWED
    )
    assert method_body["message"] == "Method Not Allowed"
    allow_header = wrong_method.headers.get("Allow", "")
    assert "POST" in allow_header and "OPTIONS" in allow_header

    malformed = client.post(
        "/api/stocks/add",
        data="{bad json",
        content_type="application/json",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    assert_error_envelope(malformed, status=400, error_code=ErrorCode.MALFORMED_INPUT)

    internal_secret = "secret-token-xyz Traceback (most recent call last): boom"
    with patch(
        "routes.stocks.views._parse_json_request", side_effect=RuntimeError(internal_secret)
    ):
        crashed = post_json(
            client, "/api/stocks/add", {"symbol": "W8ERR", "name": "x", "market": "us"}
        )
    assert_error_envelope(crashed, status=500, error_code=ErrorCode.INTERNAL_SERVER_ERROR)
    crash_text = crashed.get_data(as_text=True)
    for leaked in ("secret-token-xyz", "RuntimeError", "Traceback"):
        assert leaked not in crash_text

    with patch(
        "routes.stocks.quotes.resolve_stocks_for_response",
        side_effect=TimeoutError("upstream timeout secret-token-abc"),
    ):
        timed_out = client.get("/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    assert_error_envelope(timed_out, status=503, error_code=ErrorCode.TIMEOUT_ERROR)
    assert "secret-token-abc" not in timed_out.get_data(as_text=True)


@pytest.mark.parametrize(
    "path",
    ["/api/stocks/add", "/api/stocks/delete", "/api/stocks/portfolio"],
)
def test_oversized_body_returns_413_envelope_across_mutation_routes(
    client: object, path: str
) -> None:
    oversized = "x" * (MAX_JSON_SIZE + 1)
    resp = client.post(
        path,
        data=oversized,
        content_type="application/json",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    assert_error_envelope(resp, status=413, error_code=ErrorCode.PAYLOAD_TOO_LARGE)


def test_real_csrf_and_business_error_bodies_drive_frontend_is_csrf_rejection(
    client: object,
) -> None:
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        with app.test_client() as csrf_client:
            csrf_resp = csrf_client.post(
                "/api/stocks/add",
                json={"symbol": "W8CSRF", "name": "x", "market": "us"},
                headers=ORIGIN_HEADERS,
                environ_base=LOOPBACK_ENV,
            )
    finally:
        app.config["WTF_CSRF_ENABLED"] = False
    assert csrf_resp.status_code == 400
    csrf_body = csrf_resp.get_json()
    assert "csrf token" in csrf_body["details"]["reason"].lower()

    business_resp = client.post(
        "/api/stocks/add",
        data='{"symbol":"a b","name":"x","market":"us"}',
        content_type="application/json",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    assert business_resp.status_code == 400
    business_body = business_resp.get_json()
    assert business_body["error_code"] == int(ErrorCode.INVALID_SYMBOL)

    oversized_resp = client.post(
        "/api/stocks/add",
        data="x" * (MAX_JSON_SIZE + 1),
        content_type="application/json",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    assert oversized_resp.status_code == 413
    oversized_body = oversized_resp.get_json()

    payload = {
        "csrf": {"status": csrf_resp.status_code, "body": csrf_body},
        "business": {"status": business_resp.status_code, "body": business_body},
        "oversized": {"status": oversized_resp.status_code, "body": oversized_body},
    }
    script = (
        r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const REAL = """
        + json.dumps(payload)
        + r""";
function makeEl(tag, cls = "", text = "") {
  const classes = new Set(String(cls || "").split(/s+/).filter(Boolean));
  return {
    tagName: String(tag || "div").toUpperCase(),
    className: Array.from(classes).join(" "),
    classList: { add: () => {}, remove: () => {}, contains: (c) => classes.has(c) },
    children: [], style: {}, dataset: {}, hidden: false,
    textContent: String(text || ""),
    addEventListener() {}, removeEventListener() {},
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren() { this.children = []; },
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    insertBefore(child) { this.children.push(child); return child; },
    focus() {}, blur() {}, click() {},
  };
}
const doc = {
  readyState: "complete", hidden: false,
  addEventListener() {}, getElementById: () => null,
  querySelector: () => null, querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag), createTextNode: (t) => makeEl("#text", "", t),
};
const win = {
  location: { pathname: "/", search: "" }, addEventListener() {},
  requestAnimationFrame(cb) { cb(); return 1; },
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
};
const ctx = {
  console, document: doc, window: win,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: {}, URLSearchParams, AbortController, setTimeout, clearTimeout,
  setInterval: () => 0, clearInterval() {},
  state: { stocks: { us: [], jp: [], idx: [] }, chartPrefs: {} },
  DOM: { get: () => null }, fetch: async () => ({ ok: true, json: async () => ({}) }),
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("static/js/utils.js", "utf8"), ctx, { filename: "utils.js" });
assert.strictEqual(typeof ctx.isCsrfRejection, "function");
function makeResponse(status, body, contentType) {
  return {
    status,
    headers: { get: (name) => (String(name).toLowerCase() === "content-type" ? contentType : null) },
    clone() { return makeResponse(status, body, contentType); },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}
(async () => {
  const realCsrf = await ctx.isCsrfRejection(
    makeResponse(REAL.csrf.status, REAL.csrf.body, "application/json"),
  );
  assert.strictEqual(realCsrf, true, "real Flask-WTF CSRF 400 must be detected");
  const realBusiness = await ctx.isCsrfRejection(
    makeResponse(REAL.business.status, REAL.business.body, "application/json"),
  );
  assert.strictEqual(realBusiness, false, "real business 400 must not be treated as CSRF");
  const realOversized = await ctx.isCsrfRejection(
    makeResponse(REAL.oversized.status, REAL.oversized.body, "application/json"),
  );
  assert.strictEqual(realOversized, false, "413 must not be treated as CSRF");
  const mentionOnly = await ctx.isCsrfRejection(
    makeResponse(400, { ok: false, details: { reason: "csrf field invalid" } }, "application/json"),
  );
  assert.strictEqual(mentionOnly, false, "must match the CSRF token phrase specifically");
  const htmlBody = await ctx.isCsrfRejection(
    makeResponse(400, { ok: false, error: "The CSRF token is missing." }, "text/html"),
  );
  assert.strictEqual(htmlBody, false, "non-JSON error pages are not CSRF rejections");
  process.stdout.write("ok");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
"""
    )
    result = run_node_script(script, context="w8 UI/backend CSRF rejection contract")
    assert result.stdout == "ok"


def test_search_length_boundaries_special_chars_and_secret_redaction(client: object) -> None:
    raw_name = '<script>alert(1)</script> 日本語 \U0001F600'
    seen: list[str] = []

    def _fake_search(query: str, max_results: int = 10) -> list[dict[str, str]]:
        seen.append(query)
        return [{"symbol": "W8X", "name": raw_name}]

    with patch.object(app_state.stock_provider, "search", side_effect=_fake_search):
        too_short = client.get(
            "/api/search",
            query_string={"q": "a"},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_error_envelope(too_short, status=400, error_code=ErrorCode.INVALID_INPUT)
        assert seen == []

        ok_small = client.get(
            "/api/search",
            query_string={"q": "  ab  "},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        small_body = assert_ok_envelope(ok_small)
        assert seen == ["ab"]
        assert small_body["results"] == [{"symbol": "W8X", "name": raw_name}]

        # Same trimmed query is served from cache (no duplicate provider call).
        cached = client.get(
            "/api/search",
            query_string={"q": "ab"},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_ok_envelope(cached)
        assert seen == ["ab"]

        exact = "x" * 200
        ok_exact = client.get(
            "/api/search",
            query_string={"q": exact},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_ok_envelope(ok_exact)
        assert seen[-1] == exact

        over = client.get(
            "/api/search",
            query_string={"q": "x" * 201},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_error_envelope(over, status=400, error_code=ErrorCode.INVALID_INPUT)
        assert seen[-1] == exact

        cjk_exact = "日" * 200
        ok_cjk = client.get(
            "/api/search",
            query_string={"q": cjk_exact},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_ok_envelope(ok_cjk)
        assert seen[-1] == cjk_exact

        cjk_over = client.get(
            "/api/search",
            query_string={"q": "日" * 201},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_error_envelope(cjk_over, status=400, error_code=ErrorCode.INVALID_INPUT)

        special = '<script>&"\x00'
        ok_special = client.get(
            "/api/search",
            query_string={"q": special},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        special_body = assert_ok_envelope(ok_special)
        assert seen[-1] == special
        assert special_body["results"][0]["name"] == raw_name

    with patch.object(
        app_state.stock_provider,
        "search",
        side_effect=requests.RequestException("api_key=supersecret123 token=leak-me"),
    ):
        failed = client.get(
            "/api/search",
            query_string={"q": "w8secret"},
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    assert_error_envelope(failed, status=502, error_code=ErrorCode.API_SERVICE_ERROR)
    failed_text = failed.get_data(as_text=True)
    assert "supersecret123" not in failed_text
    assert "leak-me" not in failed_text


def test_health_timestamps_are_utc_aware_and_rate_limit_window_is_iso_utc(
    client: object,
) -> None:
    health = client.get("/api/health", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    body = assert_ok_envelope(health)
    timestamp = datetime.fromisoformat(body["timestamp"])
    assert timestamp.tzinfo is not None
    assert timestamp.utcoffset() == timedelta(0)
    assert abs((datetime.now(UTC) - timestamp).total_seconds()) < 120

    fixed_until = 1_900_000_000.0
    assert fixed_until > time.time()
    previous_until = app_state.market.yfinance_rate_limit_until
    previous_flag = app_state.market.is_yfinance_rate_limited
    app_state.market.yfinance_rate_limit_until = fixed_until
    app_state.market.is_yfinance_rate_limited = True
    try:
        limited = client.get("/api/health", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    finally:
        app_state.market.yfinance_rate_limit_until = previous_until
        app_state.market.is_yfinance_rate_limited = previous_flag
    limited_body = assert_ok_envelope(limited)
    assert limited_body["is_yfinance_rate_limited"] is True
    assert limited_body["yfinance_rate_limit_until"] == datetime.fromtimestamp(
        fixed_until, UTC
    ).isoformat()
