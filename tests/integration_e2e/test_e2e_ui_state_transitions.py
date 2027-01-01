"""E2E: UI state transitions driven by real settings / index_main modules.

Runs the real frontend files in a Node VM with a deterministic mini-DOM and
fake timers so loading -> success/failure, retry exhaustion, stale-response
guards, double-submit dedupe, optimistic state updates and their rollback on
failure can be asserted without network or wall-clock flakiness.
"""

from __future__ import annotations

import json
from typing import Any

from tests.integration_e2e.e2e_support import NODE_HARNESS, node_run


def test_settings_load_stocks_loading_success_failure_retry_and_stale_generation() -> None:
    script = (
        NODE_HARNESS
        + r"""
const src = readRel("static/js/settings.js");
const timers = makeTimers();
const doc = makeDocument();
const lists = {
  us: doc.register("us-list", makeElement("ul")),
  jp: doc.register("jp-list", makeElement("ul")),
  idx: doc.register("idx-list", makeElement("ul")),
};
const toasts = [];
const calls = [];
let queue = [];
const apiFetch = (url, options) => {
  calls.push({ url, signal: options ? options.signal : null });
  const next = queue.shift();
  assert.ok(next, "unexpected apiFetch(" + url + ")");
  return next();
};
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
  Math,
  Date,
  AbortController,
  document: doc,
  window: { addEventListener() {} },
  localStorage: {
    getItem() { return null; },
    setItem() {},
    removeItem() {},
    length: 0,
    key() { return null; },
  },
  apiFetch,
  csrfFetch: async () => { throw new Error("unexpected csrfFetch"); },
  showToast: (message, color) => toasts.push({ message, color }),
  logger: { error() {}, warn() {}, info() {}, debug() {} },
  DEFAULT_SYMBOLS: { us: ["AAPL"], jp: [], idx: [] },
  APP_CONFIG: {},
  getSortOrder: () => [],
  setTimeout: timers.setTimeout,
  clearTimeout: timers.clearTimeout,
  confirm: () => true,
  requestAnimationFrame: (cb) => cb(),
};
vm.createContext(context);
vm.runInContext(src, context, { filename: "settings.js" });

(async () => {
  // 1) loading placeholder while the backend reports fetching=true, then the
  // scheduled retry renders the filtered + sorted user watchlist.
  queue.push(async () => ({ data: { fetching: true, stocks: { us: [], jp: [], idx: [] } } }));
  await context.loadStocks(0);
  await flushPromises();
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].url, "/api/stocks");
  assert.ok(lists.us.children[0].textContent.includes("銘柄データを準備中です"));
  assert.ok(lists.jp.children[0].textContent.includes("銘柄データを準備中です"));
  assert.strictEqual(timers.pendingCount(), 1, "fetching=true must schedule one retry timer");

  queue.push(async () => ({
    data: {
      fetching: false,
      stocks: {
        us: [
          { symbol: "AAPL", name: "Apple" },
          { symbol: "ZZZ", name: "Zed <tag> & 日本語" },
        ],
        jp: [],
        idx: [],
      },
    },
  }));
  assert.strictEqual(timers.runPending(), 1);
  await flushPromises();
  assert.strictEqual(calls.length, 2);
  const usItems = lists.us.querySelectorAll(".stock-item");
  assert.strictEqual(usItems.length, 1, "default symbols must be filtered out");
  assert.strictEqual(usItems[0].dataset.symbol, "ZZZ");
  assert.ok(usItems[0].textContent.includes("Zed <tag> & 日本語"));
  assert.ok(lists.jp.children[0].textContent.includes("追加銘柄はありません"));
  assert.ok(lists.idx.children[0].textContent.includes("追加銘柄はありません"));
  assert.strictEqual(timers.pendingCount(), 0);

  // 2) failure path renders the error state + retry button; clicking retry
  // re-requests the list and recovers to success.
  queue.push(async () => {
    throw Object.assign(new Error("HTTP 500"), { status: 500, type: "server" });
  });
  await context.loadStocks(0);
  await flushPromises();
  assert.strictEqual(calls.length, 3);
  assert.ok(lists.us.children[0].textContent.includes("銘柄リストの取得に失敗しました"));
  assert.ok(
    toasts.some((t) => t.message.includes("銘柄リストの取得に失敗しました")),
    "load failure must surface a toast",
  );
  const retryBtn = lists.us.querySelector(".retry-btn");
  assert.ok(retryBtn, "error state must render a retry button");
  assert.ok(retryBtn.textContent.includes("再試行"));
  queue.push(async () => ({
    data: {
      fetching: false,
      stocks: { us: [{ symbol: "REC1", name: "Recovered" }], jp: [], idx: [] },
    },
  }));
  retryBtn.click();
  await flushPromises();
  assert.strictEqual(calls.length, 4);
  assert.strictEqual(lists.us.querySelectorAll(".stock-item")[0].dataset.symbol, "REC1");

  // 3) retry exhaustion: 9 consecutive fetching responses (initial + 8
  // retries) end in the slow-preparation message and no pending timer.
  toasts.length = 0;
  const callsBefore = calls.length;
  for (let i = 0; i < 9; i++) {
    queue.push(async () => ({ data: { fetching: true } }));
  }
  await context.loadStocks(0);
  await flushPromises();
  assert.strictEqual(timers.pendingCount(), 1);
  for (let i = 0; i < 8; i++) {
    assert.strictEqual(timers.runPending(), 1);
    await flushPromises();
  }
  assert.strictEqual(calls.length - callsBefore, 9);
  assert.ok(lists.us.children[0].textContent.includes("時間がかかっています"));
  assert.ok(toasts.some((t) => t.message.includes("時間がかかっています")));
  assert.strictEqual(timers.pendingCount(), 0);

  // 4) stale generation guard: a slow first response that resolves after a
  // newer request must not overwrite the newer render.
  const first = deferred();
  const second = deferred();
  queue.push(() => first.promise, () => second.promise);
  const p1 = context.loadStocks(0);
  const p2 = context.loadStocks(0);
  await flushPromises();
  assert.strictEqual(calls[calls.length - 2].signal.aborted, true, "superseded request must be aborted");
  second.resolve({
    data: { fetching: false, stocks: { us: [{ symbol: "NEW1", name: "New" }], jp: [], idx: [] } },
  });
  await p2;
  await flushPromises();
  assert.strictEqual(lists.us.querySelectorAll(".stock-item")[0].dataset.symbol, "NEW1");
  first.resolve({
    data: { fetching: false, stocks: { us: [{ symbol: "OLD1", name: "Old" }], jp: [], idx: [] } },
  });
  await p1;
  await flushPromises();
  assert.strictEqual(
    lists.us.querySelectorAll(".stock-item")[0].dataset.symbol,
    "NEW1",
    "stale response must not overwrite the newer list",
  );

  // 5) AbortError from a superseded request is silently ignored.
  toasts.length = 0;
  const aborted = deferred();
  const latest = deferred();
  queue.push(() => aborted.promise, () => latest.promise);
  const pa = context.loadStocks(0);
  const pb = context.loadStocks(0);
  await flushPromises();
  aborted.reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
  latest.resolve({
    data: { fetching: false, stocks: { us: [{ symbol: "LATEST", name: "Latest" }], jp: [], idx: [] } },
  });
  await Promise.allSettled([pa, pb]);
  await flushPromises();
  assert.strictEqual(lists.us.querySelectorAll(".stock-item")[0].dataset.symbol, "LATEST");
  assert.ok(!toasts.some((t) => t.message.includes("取得に失敗しました")));

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 loadStocks state transitions") == "ok"


def test_settings_renders_the_real_stocks_envelope_end_to_end(
    real_envelopes: dict[str, dict[str, Any]],
) -> None:
    script = (
        NODE_HARNESS
        + r"""
const REAL = """
        + json.dumps(real_envelopes, ensure_ascii=False)
        + r""";

const doc = makeDocument();
const lists = {
  us: doc.register("us-list", makeElement("ul")),
  jp: doc.register("jp-list", makeElement("ul")),
  idx: doc.register("idx-list", makeElement("ul")),
};
const timers = makeTimers();
const toasts = [];
let fetchCount = 0;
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
  Math,
  Date,
  AbortController,
  document: doc,
  window: { addEventListener() {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {}, length: 0, key: () => null },
  apiFetch: async (url) => {
    fetchCount += 1;
    assert.strictEqual(url, "/api/stocks");
    return { data: REAL.stocks_ok.body };
  },
  csrfFetch: async () => { throw new Error("unexpected csrfFetch"); },
  showToast: (message, color) => toasts.push({ message, color }),
  logger: { error() {}, warn() {}, info() {}, debug() {} },
  DEFAULT_SYMBOLS: { us: ["AAPL"], jp: [], idx: [] },
  APP_CONFIG: {},
  getSortOrder: () => [],
  setTimeout: timers.setTimeout,
  clearTimeout: timers.clearTimeout,
  requestAnimationFrame: (cb) => cb(),
};
vm.createContext(context);
vm.runInContext(readRel("static/js/settings.js"), context, { filename: "settings.js" });

(async () => {
  await context.loadStocks(0);
  await flushPromises();
  assert.strictEqual(fetchCount, 1);
  const items = lists.us.querySelectorAll(".stock-item");
  assert.strictEqual(items.length, 1, "real /api/stocks payload should render UI1 only");
  assert.strictEqual(items[0].dataset.symbol, "UI1");
  assert.ok(items[0].textContent.includes("Ui One"));
  assert.ok(lists.jp.children[0].textContent.includes("追加銘柄はありません"));
  assert.strictEqual(toasts.length, 0, "successful render must not toast");
  assert.strictEqual(timers.pendingCount(), 0);

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 real stocks envelope renders in settings UI") == "ok"


def test_settings_delete_stock_dedupes_failure_and_awaits_refresh_before_toast(
    real_envelopes: dict[str, dict[str, Any]],
) -> None:
    script = (
        NODE_HARNESS
        + r"""
const REAL = """
        + json.dumps(real_envelopes, ensure_ascii=False)
        + r""";

const src = readRel("static/js/settings.js");
const timers = makeTimers();
const doc = makeDocument();
doc.register("us-list", makeElement("ul"));
doc.register("jp-list", makeElement("ul"));
doc.register("idx-list", makeElement("ul"));

const events = [];
const toasts = [];
let csrfQueue = [];
let apiQueue = [];
const removedStorageKeys = [];

function textResponse(status, statusText, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText,
    text: async () => JSON.stringify(body),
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
  Math,
  Date,
  AbortController,
  document: doc,
  window: { addEventListener() {} },
  localStorage: {
    getItem() { return null; },
    setItem() {},
    removeItem(key) { removedStorageKeys.push(key); },
    length: 0,
    key() { return null; },
  },
  apiFetch: async (url) => {
    events.push("apiFetch:" + url);
    const next = apiQueue.shift();
    return next ? next() : { data: { fetching: false, stocks: { us: [], jp: [], idx: [] } } };
  },
  csrfFetch: async (url, options) => {
    events.push("csrf:" + url + ":" + JSON.parse(options.body).symbol);
    const next = csrfQueue.shift();
    assert.ok(next, "unexpected csrfFetch " + url);
    return next();
  },
  showToast: (message, color) => {
    toasts.push({ message, color });
    events.push("toast");
  },
  logger: { error() {}, warn() {}, info() {}, debug() {} },
  DEFAULT_SYMBOLS: { us: ["AAPL"], jp: [], idx: [] },
  APP_CONFIG: {},
  getSortOrder: () => [],
  setTimeout: timers.setTimeout,
  clearTimeout: timers.clearTimeout,
  confirm: () => true,
  requestAnimationFrame: (cb) => cb(),
};
vm.createContext(context);
vm.runInContext(src, context, { filename: "settings.js" });

(async () => {
  // 1) Duplicate in-flight delete is deduped; failure uses the server reason
  // and never triggers a list refresh, then releases the guard for a retry.
  const pending = deferred();
  csrfQueue.push(() => pending.promise);
  const first = context.executeDeleteStock("us", "ERR1");
  const duplicate = context.executeDeleteStock("us", "ERR1");
  await flushPromises();
  assert.strictEqual(
    events.filter((e) => e.startsWith("csrf:")).length,
    1,
    "double click must issue one POST",
  );
  pending.resolve(textResponse(503, "Service Unavailable", REAL.persist_failed.body));
  await Promise.all([first, duplicate]);
  await flushPromises();
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("削除に失敗しました"));
  assert.ok(toasts[0].message.includes(REAL.persist_failed.body.details.reason));
  assert.ok(!events.some((e) => e.startsWith("apiFetch:")), "failure must not refresh the list");

  // Guard released: a retry after failure performs a new POST and success
  // awaits the list refresh BEFORE showing the success toast.
  events.length = 0;
  toasts.length = 0;
  csrfQueue.push(async () => textResponse(200, "OK", REAL.add_ok.body));
  let refreshResolve;
  const refreshPending = new Promise((resolve) => { refreshResolve = resolve; });
  apiQueue.push(() => refreshPending.then(() => ({ data: { fetching: false, stocks: { us: [], jp: [], idx: [] } } })));
  const retry = context.executeDeleteStock("us", "ERR1");
  await flushPromises();
  assert.deepStrictEqual(events, ["csrf:/api/stocks/delete:ERR1", "apiFetch:/api/stocks"]);
  assert.ok(removedStorageKeys.includes("ai_prev_us:ERR1"));
  refreshResolve();
  await retry;
  await flushPromises();
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("✓ ERR1 を削除しました"));
  assert.strictEqual(toasts[0].color, "#10b981");
  assert.strictEqual(events[events.length - 1], "toast", "toast must follow the awaited refresh");

  // 2) Inline confirm rolls back its optimistic hiding/label after confirm.
  const container = makeElement("div");
  const originalBtn = makeElement("button");
  container.appendChild(originalBtn);
  const confirmDeferred = deferred();
  context.attachInlineDeleteConfirm(container, originalBtn, () => confirmDeferred.promise);
  assert.strictEqual(originalBtn.style.display, "none");
  assert.strictEqual(timers.pendingCount(), 1, "auto-restore timer armed");
  const group = container.querySelector(".inline-confirm-group");
  assert.ok(group);
  const yesBtn = group.querySelector(".inline-confirm-yes");
  const noBtn = group.querySelector(".inline-confirm-no");
  assert.ok(yesBtn && noBtn);
  yesBtn.click();
  assert.strictEqual(yesBtn.disabled, true);
  assert.strictEqual(yesBtn.textContent, "削除中...");
  assert.strictEqual(timers.pendingCount(), 0, "auto-restore cancelled on confirm");
  confirmDeferred.resolve();
  await flushPromises();
  assert.strictEqual(container.children.includes(group), false, "confirm group removed");
  assert.strictEqual(originalBtn.style.display, "", "delete button restored after completion");

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 executeDeleteStock dedupe/rollback") == "ok"


def test_add_stock_pending_guard_duplicate_reason_and_partial_refresh_failure(
    real_envelopes: dict[str, dict[str, Any]],
) -> None:
    script = (
        NODE_HARNESS
        + r"""
const REAL = """
        + json.dumps(real_envelopes, ensure_ascii=False)
        + r""";

const apiSrc = readRel("static/js/api.js");
const start = apiSrc.indexOf("function inferMarketFromSymbol(");
const end = apiSrc.indexOf("// /api/chat が fetching:True");
assert.ok(start > 0 && end > start, "api.js addStock region markers missing");
const addStockBlock = apiSrc.slice(start, end);

const toasts = [];
const calls = [];
let apiQueue = [];
let refreshQueue = [];
const activeTabs = [];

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
  $logger: { debug() {}, info() {}, warn() {}, error() {} },
  APIErrorType: Object.freeze({
    NETWORK: "network",
    TIMEOUT: "timeout",
    ABORTED: "aborted",
    HTTP_ERROR: "http",
    PARSE_FAIL: "parse",
    RATE_LIMIT: "rate_limit",
    FORBIDDEN: "forbidden",
    SERVER_ERROR: "server",
    UNKNOWN: "unknown",
  }),
  apiFetch: async (url, options) => {
    calls.push({ url, body: JSON.parse(options.body) });
    const next = apiQueue.shift();
    assert.ok(next, "unexpected apiFetch " + url);
    return next();
  },
  showToast: (message, color) => toasts.push({ message, color }),
  setActiveTab: (market) => activeTabs.push(market),
  DOM: { get: () => null },
  fetchInitialStocks: async () => {
    const next = refreshQueue.shift();
    if (next) return next();
    return undefined;
  },
  document: { querySelector: () => null },
  window: {},
  confirm: () => true,
  CustomEvent: globalThis.CustomEvent,
};
vm.createContext(context);
vm.runInContext(
  addStockBlock + "\nglobalThis.__addStock = addStock;",
  context,
  { filename: "api.js#addStock" },
);

function apiError(envelope, type, status) {
  const reason = envelope.details && envelope.details.reason;
  const error = new Error(reason ? reason : "HTTP " + status);
  error.type = type;
  error.status = status;
  error.data = envelope;
  error.details = envelope.details;
  return error;
}

(async () => {
  // 1) Pending guard: double submit while the first request is in flight only
  // issues one POST; success toasts and clears the guard for the next add.
  const pending = deferred();
  apiQueue.push(() => pending.promise);
  const p1 = context.__addStock("AAA", "First", "us");
  const p2 = context.__addStock("AAA", "First", "us");
  await flushPromises();
  assert.strictEqual(calls.length, 1, "duplicate in-flight add must be suppressed");
  pending.resolve({ data: REAL.add_ok.body });
  await Promise.all([p1, p2]);
  await flushPromises();
  assert.strictEqual(calls[0].body.symbol, "AAA");
  assert.ok(toasts.some((t) => t.message.includes("AAA を 米国市場に追加しました")));
  assert.deepStrictEqual(activeTabs, ["us"]);

  // 2) Real duplicate envelope -> warning toast (never a red generic error).
  toasts.length = 0;
  apiQueue.push(async () => { throw apiError(REAL.duplicate.body, "http", 400); });
  await context.__addStock("UI1", "Ui Duplicate", "us");
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("UI1 は既に追加されています"));
  assert.strictEqual(toasts[0].color, "#ffb86c");

  // 3) Add succeeds but the follow-up refresh fails -> partial-failure warning
  // toast instead of claiming the add failed.
  toasts.length = 0;
  apiQueue.push(async () => ({ data: REAL.add_ok.body }));
  refreshQueue.push(async () => { throw new Error("refresh failed"); });
  await context.__addStock("BBB", "Second", "us");
  assert.ok(toasts.some((t) => t.message.includes("BBB を 米国市場に追加しました")));
  assert.ok(toasts.some((t) => t.message.includes("追加は完了しましたが一覧の更新に失敗しました")));
  assert.ok(!toasts.some((t) => t.message.includes("追加エラー")));

  // 4) JP 4-character code is normalized to .T in the outgoing body and toast.
  toasts.length = 0;
  calls.length = 0;
  apiQueue.push(async () => ({ data: REAL.add_ok.body }));
  await context.__addStock("130a", "JP Co", "jp");
  assert.strictEqual(calls[0].body.symbol, "130A.T");
  assert.ok(toasts.some((t) => t.message.includes("130A.T に補正して登録します")));
  assert.ok(toasts.some((t) => t.message.includes("130A.T を 日本市場に追加しました")));

  // 5) Aborted request stays silent; network failure uses the generic error toast.
  toasts.length = 0;
  apiQueue.push(async () => {
    throw Object.assign(new Error("aborted"), { type: "aborted", name: "AbortError" });
  });
  await context.__addStock("CCC", "Aborted", "us");
  assert.strictEqual(toasts.length, 0, "aborted add must not toast");

  apiQueue.push(async () => {
    throw Object.assign(new Error("Failed to fetch"), { type: "network" });
  });
  await context.__addStock("DDD", "Network", "us");
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("❌ 追加エラー: Failed to fetch"));

  // Guard cleared after failure: the same symbol can be retried.
  calls.length = 0;
  toasts.length = 0;
  apiQueue.push(async () => ({ data: REAL.add_ok.body }));
  await context.__addStock("DDD", "Network", "us");
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(toasts.length, 1);

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 addStock pending/partial failure") == "ok"


def test_portfolio_modal_save_rolls_back_on_failure_and_updates_state_on_success(
    real_envelopes: dict[str, dict[str, Any]],
) -> None:
    script = (
        NODE_HARNESS
        + r"""
const REAL = """
        + json.dumps(real_envelopes, ensure_ascii=False)
        + r""";

const indexSrc = readRel("static/js/index_main.js");
const utilsSrc = readRel("static/js/utils.js");
const parseFn = extractBlock(utilsSrc, "function parseRequiredNonNegativeNumber(");
const initFn = extractBlock(indexSrc, "function initPortfolioStepButtons(");
const updateFn = extractBlock(indexSrc, "function updatePortfolioModalTotalCost(");
const openFn = extractBlock(indexSrc, "function openPortfolioModal(");

const elements = {};
function element(id) {
  if (!elements[id]) elements[id] = makeElement("input");
  elements[id].id = id;
  return elements[id];
}
["pf-modal-symbol", "pf-shares-input", "pf-price-input", "pf-fx-rate-input", "pf-modal-total-cost", "savePortfolioBtn"].forEach(element);

const stocks = {
  "us:CALC": {
    symbol: "CALC",
    name: "Calc",
    market: "us",
    shares: 0,
    avg_price: 0,
    avg_fx_rate: 150.5,
  },
  "us:OTHER": {
    symbol: "OTHER",
    name: "Other",
    market: "us",
    shares: 1,
    avg_price: 2,
  },
};
const state = {
  exchangeRate: 150,
  stocks: { us: [stocks["us:CALC"], stocks["us:OTHER"]], jp: [], idx: [] },
  replaceCalls: [],
  replaceStock(market, symbol, updated) {
    state.replaceCalls.push({ market, symbol, updated });
    const list = state.stocks[market];
    const idx = list.findIndex((s) => s.symbol === symbol);
    if (idx !== -1) list[idx] = updated;
  },
};

const toasts = [];
const events = [];
let csrfQueue = [];
let csrfCalls = [];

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
  Math,
  Date,
  document: { querySelector: () => null, querySelectorAll: () => [] },
  window: { state: { exchangeRate: 150 } },
  DOM: { get: (id) => elements[id] || null },
  state,
  _currentPfStock: null,
  _pfSharesHandler: null,
  _pfPriceHandler: null,
  _pfFxRateHandler: null,
  _pfStepButtonsInitialized: false,
  getStockByKey: (key) => stocks[key] || null,
  openModal: (id, cb) => {
    events.push("openModal:" + id);
    cb();
  },
  closeModal: (id) => events.push("closeModal:" + id),
  toFiniteNumber: (value, fallback) => {
    if (value === null || value === undefined || typeof value === "boolean") return fallback;
    if (typeof value === "string" && value.trim() === "") return fallback;
    const num = Number(value);
    return Number.isFinite(num) ? num : fallback;
  },
  DECIMAL_NUMBER_PATTERN: /^[+-]?(?:\d+(?:\.\d*)?|\.?\d+)$/,
  showToast: (message, color) => toasts.push({ message, color }),
  invalidatePendingPortfolioSnapshot: () => events.push("invalidateSnapshot"),
  csrfFetch: async (url, options) => {
    csrfCalls.push({ url, body: JSON.parse(options.body) });
    const next = csrfQueue.shift();
    assert.ok(next, "unexpected csrfFetch " + url);
    return next();
  },
  fetchInitialStocks: () => events.push("fetchInitialStocks"),
  renderStocks: () => events.push("renderStocks"),
  renderPortfolio: () => events.push("renderPortfolio"),
  logger: { error() {}, warn() {}, info() {}, debug() {} },
};
vm.createContext(context);
vm.runInContext([parseFn, initFn, updateFn, openFn].join("\n"), context, {
  filename: "index_main.js#portfolioModal",
});

function jsonRes(ok, payload) {
  return {
    ok,
    status: ok ? 200 : 404,
    json: async () => payload,
  };
}

(async () => {
  // 1) Invalid input keeps the modal open and issues no request.
  context.openPortfolioModal("us:CALC");
  assert.strictEqual(elements["pf-shares-input"].value, 0);
  assert.strictEqual(elements["pf-fx-rate-input"].value, 150.5);
  elements["pf-shares-input"].value = "-1";
  await elements["savePortfolioBtn"].onclick();
  assert.strictEqual(toasts.length, 1);
  assert.ok(toasts[0].message.includes("保有数は0以上で入力してください"));
  assert.strictEqual(csrfCalls.length, 0);
  assert.strictEqual(elements["savePortfolioBtn"].disabled, false);

  // 2) Real 404 envelope: button disabled while in flight, then re-enabled;
  // modal stays open, state is NOT optimistically mutated and server reason
  // is surfaced.
  toasts.length = 0;
  events.length = 0;
  state.replaceCalls.length = 0;
  const pending = deferred();
  csrfQueue.push(() => pending.promise);
  elements["pf-shares-input"].value = "3";
  elements["pf-price-input"].value = "10";
  elements["pf-fx-rate-input"].value = "150.5";
  const failing = elements["savePortfolioBtn"].onclick();
  assert.strictEqual(elements["savePortfolioBtn"].disabled, true);
  await flushPromises();
  assert.strictEqual(csrfCalls.length, 1);
  assert.deepStrictEqual(csrfCalls[0].body, {
    symbol: "CALC",
    market: "us",
    shares: 3,
    avg_price: 10,
    avg_fx_rate: 150.5,
  });
  pending.resolve(jsonRes(false, REAL.not_found.body));
  await failing;
  await flushPromises();
  assert.strictEqual(elements["savePortfolioBtn"].disabled, false);
  assert.ok(!events.includes("closeModal:portfolioModal"), "failed save must keep the modal open");
  assert.strictEqual(state.replaceCalls.length, 0, "failed save must not mutate local state");
  assert.ok(!events.includes("fetchInitialStocks"));
  assert.strictEqual(toasts.length, 1);
  assert.strictEqual(toasts[0].color, "#ff7d7d");
  assert.ok(toasts[0].message.includes(REAL.not_found.body.details.reason));

  // 3) Success: real envelope with warnings updates state optimistically,
  // closes the modal, toasts success + warning and triggers a data refresh.
  toasts.length = 0;
  events.length = 0;
  state.replaceCalls.length = 0;
  csrfQueue.push(async () =>
    jsonRes(true, {
      ok: true,
      success: true,
      warnings: ["指数・ETFポートフォリオでは為替レート(avg_fx_rate)は無視されます"],
    }),
  );
  await elements["savePortfolioBtn"].onclick();
  await flushPromises();
  assert.strictEqual(elements["savePortfolioBtn"].disabled, false);
  assert.ok(events.includes("closeModal:portfolioModal"));
  assert.ok(events.includes("fetchInitialStocks"));
  assert.strictEqual(state.replaceCalls.length, 1);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(state.replaceCalls[0])), {
    market: "us",
    symbol: "CALC",
    updated: {
      symbol: "CALC",
      name: "Calc",
      market: "us",
      shares: 3,
      avg_price: 10,
      avg_fx_rate: 150.5,
    },
  });
  assert.ok(toasts.some((t) => t.message === "✅ ポートフォリオを更新しました"));
  assert.ok(toasts.some((t) => t.message.includes("⚠️ 指数・ETF")));

  // 4) Empty FX input sends explicit null (clear) and removes the local field
  // for a USD holding; server-side warnings are surfaced too.
  toasts.length = 0;
  state.replaceCalls.length = 0;
  elements["pf-fx-rate-input"].value = "";
  elements["pf-shares-input"].value = "0.1";
  elements["pf-price-input"].value = "0.2";
  csrfQueue.push(async () => jsonRes(true, REAL.portfolio_warning_ok.body));
  await elements["savePortfolioBtn"].onclick();
  await flushPromises();
  assert.strictEqual(csrfCalls[csrfCalls.length - 1].body.avg_fx_rate, null);
  assert.strictEqual(Object.hasOwn(state.replaceCalls[0].updated, "avg_fx_rate"), false);

  // 5) Stale modal generation: opening another holding while a save is in
  // flight prevents the old completion from closing the new modal.
  toasts.length = 0;
  events.length = 0;
  const oldSave = deferred();
  csrfQueue.push(() => oldSave.promise);
  context.openPortfolioModal("us:CALC");
  elements["pf-shares-input"].value = "1";
  elements["pf-price-input"].value = "2";
  elements["pf-fx-rate-input"].value = "150";
  const staleSave = elements["savePortfolioBtn"].onclick();
  await flushPromises();
  context.openPortfolioModal("us:OTHER");
  oldSave.resolve(jsonRes(true, { ok: true, success: true }));
  await staleSave;
  await flushPromises();
  assert.ok(
    !events.includes("closeModal:portfolioModal"),
    "stale save completion must not close the newly opened modal",
  );
  assert.strictEqual(elements["pf-shares-input"].value, 1, "new modal keeps OTHER inputs");

  // 6) Network exception surfaces the communication error and re-enables the button.
  toasts.length = 0;
  csrfQueue.push(async () => { throw new Error("offline"); });
  await elements["savePortfolioBtn"].onclick();
  await flushPromises();
  assert.ok(toasts.some((t) => t.message === "❌ 通信エラー"));
  assert.strictEqual(elements["savePortfolioBtn"].disabled, false);

  process.stdout.write("ok");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    )
    assert node_run(script, context="w10 portfolio modal state transitions") == "ok"
