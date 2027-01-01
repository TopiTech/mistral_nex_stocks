"""E2E: real backend error envelopes -> frontend apiFetch / CSRF display.

The backend responses are captured from the live Flask stack (see
``real_envelopes``) and fed to the real ``static/js/api.js`` apiFetch and
``static/js/utils.js`` csrfFetch/isCsrfRejection code inside a Node VM so the
wire contract and the UI error/toast behaviour cannot drift apart.
"""

from __future__ import annotations

import json
from typing import Any

from tests.integration_e2e.e2e_support import NODE_HARNESS, node_run


def test_api_fetch_classifies_real_error_envelopes_and_toasts_reason(
    real_envelopes: dict[str, dict[str, Any]],
) -> None:
    script = (
        NODE_HARNESS
        + r"""
const REAL = """
        + json.dumps(real_envelopes, ensure_ascii=False)
        + r""";

const apiSrc = readRel("static/js/api.js");
const apiEnd = apiSrc.indexOf("// #region SSE & Real-time Integration");
assert.ok(apiEnd > 0, "api.js error handler region marker missing");

const toasts = [];
let behavior = null;

const context = {
  console,
  JSON,
  Error,
  TypeError,
  SyntaxError,
  Object,
  Promise,
  Number,
  String,
  Array,
  Math,
  logger: { debug() {}, info() {}, warn() {}, error() {} },
  showToast(message, color) {
    toasts.push({ message, color });
  },
  FAST_FETCH_TIMEOUT_MS: 1000,
  readJsonWithTimeout: async (response) => response._body,
  csrfFetch: async () => {
    if (behavior.throw) throw behavior.throw;
    return {
      ok: behavior.status < 400,
      status: behavior.status,
      url: "http://localhost:5000" + behavior.path,
      _body: behavior.body,
    };
  },
};
vm.createContext(context);
vm.runInContext(
  apiSrc.slice(0, apiEnd) +
    "\nglobalThis.__apiFetch = apiFetch;\nglobalThis.__APIErrorType = APIErrorType;",
  context,
  { filename: "api.js" },
);

const EXPECTED = {
  duplicate: ["http", "#ff7d7d"],
  name_too_long: ["http", "#ff7d7d"],
  not_found: ["http", "#ff7d7d"],
  forbidden: ["forbidden", "#ff7d7d"],
  payload_too_large: ["http", "#ff7d7d"],
  server_error: ["server", "#ff7d7d"],
  persist_failed: ["server", "#ff7d7d"],
  timeout: ["server", "#ff7d7d"],
  csrf: ["http", "#ff7d7d"],
};

(async () => {
  for (const [key, [expectedType, expectedColor]] of Object.entries(EXPECTED)) {
    const real = REAL[key];
    toasts.length = 0;
    behavior = { status: real.status, path: "/api/probe", body: real.body };
    let caught = null;
    try {
      await context.__apiFetch("/api/probe", { method: "POST" }, { showToast: true });
    } catch (error) {
      caught = error;
    }
    assert.ok(caught, key + " must reject on a non-2xx response");
    assert.strictEqual(caught.status, real.status, key + " status");
    assert.strictEqual(caught.type, expectedType, key + " type");
    assert.deepStrictEqual(caught.data, real.body, key + " data");
    if (real.body.details.reason != null) {
      assert.strictEqual(caught.details.reason, real.body.details.reason, key + " details");
    }
    assert.strictEqual(toasts.length, 1, key + " must show exactly one toast");
    assert.strictEqual(toasts[0].color, expectedColor, key + " toast color");
    const reason = real.body.details ? real.body.details.reason : null;
    if (typeof reason === "string" && reason.length > 0) {
      assert.ok(
        toasts[0].message.includes(reason),
        key + " toast dropped the server reason: " + toasts[0].message,
      );
    } else if (real.status >= 500) {
      assert.ok(
        toasts[0].message.includes("サーバーエラー"),
        key + " 5xx toast should use the generic server message",
      );
    }
    assert.ok(!toasts[0].message.includes("Traceback"), key + " leaked a traceback");
    assert.ok(!toasts[0].message.includes("secret-stack"), key + " leaked a secret");
    assert.ok(!toasts[0].message.includes("upstream-secret"), key + " leaked a secret");
  }

  // Success path returns the response + parsed strict payload untouched.
  toasts.length = 0;
  behavior = { status: 200, path: "/api/stocks", body: REAL.stocks_ok.body };
  const ok = await context.__apiFetch("/api/stocks", { method: "GET" });
  assert.strictEqual(ok.response.status, 200);
  assert.deepStrictEqual(ok.data, REAL.stocks_ok.body);
  assert.deepStrictEqual(ok.data.stocks.us[0].name, "Ui One");
  assert.strictEqual(toasts.length, 0, "success must not toast");

  // Client-side timeout error classification + message.
  toasts.length = 0;
  const timeoutErr = new Error("リクエストがタイムアウトしました（/api/stocks）");
  timeoutErr.name = "TimeoutError";
  behavior = { throw: timeoutErr };
  let timeoutCaught = null;
  try {
    await context.__apiFetch("/api/stocks", { method: "GET" });
  } catch (error) {
    timeoutCaught = error;
  }
  assert.strictEqual(timeoutCaught.type, "timeout");
  assert.strictEqual(timeoutCaught.name, "TimeoutError");
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("タイムアウト"));
  assert.ok(toasts[0].message.includes("/api/stocks"));
  assert.strictEqual(toasts[0].color, "#E67E22");

  // Abort is silent (no toast) and re-thrown with type aborted.
  toasts.length = 0;
  const abortErr = new Error("aborted");
  abortErr.name = "AbortError";
  behavior = { throw: abortErr };
  let abortCaught = null;
  try {
    await context.__apiFetch("/api/stocks", { method: "GET" });
  } catch (error) {
    abortCaught = error;
  }
  assert.strictEqual(abortCaught.type, "aborted");
  assert.strictEqual(toasts.length, 0, "aborted request must not toast");

  // Network TypeError -> network classification + dedicated message.
  toasts.length = 0;
  behavior = { throw: new TypeError("Failed to fetch") };
  let networkCaught = null;
  try {
    await context.__apiFetch("/api/stocks", { method: "GET" });
  } catch (error) {
    networkCaught = error;
  }
  assert.strictEqual(networkCaught.type, "network");
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("ネットワーク接続"));
  assert.strictEqual(toasts[0].color, "#ff7d7d");

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 apiFetch envelope UI contract") == "ok"


def test_csrf_fetch_refreshes_token_only_for_real_csrf_rejections(
    real_envelopes: dict[str, dict[str, Any]],
) -> None:
    script = (
        NODE_HARNESS
        + r"""
const REAL = """
        + json.dumps(real_envelopes, ensure_ascii=False)
        + r""";

const utilsSrc = readRel("static/js/utils.js");
const start = utilsSrc.indexOf("const _CSRF_SAFE_METHODS");
const end = utilsSrc.indexOf("// #region Global Error Handler", start);
assert.ok(start > 0 && end > start, "utils.js CSRF region marker missing");

let csrfToken = "stale-token";
const requests = [];
let queued = [];

function jsonResponse(status, body, contentType) {
  const raw = JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    url: "/api/probe",
    headers: {
      get(name) {
        return String(name).toLowerCase() === "content-type"
          ? contentType || "application/json"
          : "";
      },
    },
    clone() {
      return {
        headers: this.headers,
        json: async () => JSON.parse(raw),
        text: async () => raw,
      };
    },
    json: async () => JSON.parse(raw),
    text: async () => raw,
    body: { cancel: async () => {} },
  };
}

const context = {
  console,
  JSON,
  Error,
  TypeError,
  Object,
  Promise,
  Number,
  String,
  Array,
  Headers,
  AbortController,
  setTimeout,
  clearTimeout,
  showToast() {},
  document: {
    querySelector(selector) {
      if (!String(selector).includes("csrf-token")) return null;
      return {
        getAttribute: () => csrfToken,
        setAttribute: (_name, value) => {
          csrfToken = String(value);
        },
      };
    },
  },
  window: { addEventListener() {} },
  fetch(url, options = {}) {
    const target = String(url);
    requests.push({
      url: target,
      method: (options.method || "GET").toUpperCase(),
      headers: { ...(options.headers || {}) },
    });
    if (target.includes("/api/csrf-token")) {
      return Promise.resolve(jsonResponse(200, { ok: true, csrf_token: "fresh-token" }));
    }
    const next = queued.shift();
    assert.ok(next, "unexpected fetch for " + target);
    return Promise.resolve(next());
  },
};
vm.createContext(context);
vm.runInContext(
  utilsSrc.slice(start, end) +
    "\nglobalThis.__csrfFetch = csrfFetch;\nglobalThis.__isCsrfRejection = isCsrfRejection;",
  context,
  { filename: "utils.js" },
);

(async () => {
  // Real CSRF rejection body must be detected.
  const csrfResponse = jsonResponse(REAL.csrf.status, REAL.csrf.body);
  assert.strictEqual(await context.__isCsrfRejection(csrfResponse), true);
  // Real business 400 / 404 / 500 envelopes must NOT be treated as CSRF.
  for (const key of ["duplicate", "name_too_long", "not_found", "server_error"]) {
    const resp = jsonResponse(REAL[key].status, REAL[key].body);
    assert.strictEqual(
      await context.__isCsrfRejection(resp),
      false,
      key + " must not be misclassified as a CSRF rejection",
    );
  }
  // Non-JSON 400 is not a CSRF rejection either.
  const plain = jsonResponse(400, {}, "text/html");
  assert.strictEqual(await context.__isCsrfRejection(plain), false);

  // Real CSRF rejection -> refresh token -> retry with the fresh token.
  requests.length = 0;
  queued = [
    () => jsonResponse(REAL.csrf.status, REAL.csrf.body),
    () => jsonResponse(REAL.add_ok.status, REAL.add_ok.body),
  ];
  const retried = await context.__csrfFetch("/api/stocks/add", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol: "UI6", name: "Ui Six", market: "us" }),
  });
  assert.strictEqual(retried.status, 200);
  assert.strictEqual(requests.length, 3, "expected request + refresh + retry");
  assert.strictEqual(requests[0].url, "/api/stocks/add");
  assert.strictEqual(requests[0].headers["X-CSRFToken"], "stale-token");
  assert.strictEqual(requests[1].url, "/api/csrf-token");
  assert.strictEqual(requests[2].url, "/api/stocks/add");
  assert.strictEqual(requests[2].headers["X-CSRFToken"], "fresh-token");
  assert.strictEqual(csrfToken, "fresh-token");

  // Real business 400 (duplicate) must not trigger a token refresh/retry.
  requests.length = 0;
  queued = [() => jsonResponse(REAL.duplicate.status, REAL.duplicate.body)];
  const business = await context.__csrfFetch("/api/stocks/add", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol: "UI1", name: "Ui Duplicate", market: "us" }),
  });
  assert.strictEqual(business.status, 400);
  assert.strictEqual(requests.length, 1, "business 400 must not retry");

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 csrfFetch real envelope contract") == "ok"
