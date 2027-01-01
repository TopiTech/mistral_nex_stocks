// --- Security Utilities ---
function setSafeText(element, text) {
  if (!element) return;
  element.textContent = String(text || "");
}

function debounce(fn, delay = 150) {
  let timer = null;
  return (...args) => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn(...args);
    }, delay);
  };
}

const $ = (id) => document.getElementById(id);
const healthPill = $("healthPill");
const healthMeta = $("healthMeta");
const browserPill = $("browserPill");
const diagBox = $("diagBox");

const DEFAULT_BACKEND_PORT = 5000;
const STOCK_POLL_TIMEOUT_MS = 10000;

function normalizeBackendPort(value) {
  const port = Number(value);
  if (Number.isInteger(port) && port > 0 && port <= 65535) {
    return port;
  }
  return DEFAULT_BACKEND_PORT;
}

/**
 * fetch with a bounded wait for the backend to answer. A stalled backend must
 * not freeze the 5-second poll chain (or leave the last result looking fresh).
 *
 * The budget covers body consumption too: a server can send response headers
 * and then stall the body forever, so the timer is cleared only after the
 * caller has read the body (or the request failed).
 */
function fetchWithTimeout(
  url,
  options = {},
  timeoutMs = STOCK_POLL_TIMEOUT_MS,
) {
  const defaultTimeoutMs =
    typeof STOCK_POLL_TIMEOUT_MS === "number" &&
    Number.isFinite(STOCK_POLL_TIMEOUT_MS) &&
    STOCK_POLL_TIMEOUT_MS > 0
      ? STOCK_POLL_TIMEOUT_MS
      : 10000;
  const effectiveTimeoutMs =
    typeof timeoutMs === "number" && Number.isFinite(timeoutMs) && timeoutMs > 0
      ? timeoutMs
      : defaultTimeoutMs;
  const controller = new AbortController();
  let timedOut = false;
  let timeoutId = null;
  const callerSignal = options.signal;
  const cleanup = () => {
    if (timeoutId !== null) {
      clearTimeout(timeoutId);
      timeoutId = null;
    }
    callerSignal?.removeEventListener("abort", abortFromCaller);
  };
  const abortFromCaller = () => {
    controller.abort();
    cleanup();
  };
  const makeTimeoutError = () => {
    const timeoutError = new Error("リクエストがタイムアウトしました");
    timeoutError.name = "TimeoutError";
    return timeoutError;
  };
  timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
    cleanup();
  }, effectiveTimeoutMs);
  if (callerSignal) {
    if (callerSignal.aborted) {
      controller.abort();
      cleanup();
    } else {
      callerSignal.addEventListener("abort", abortFromCaller, { once: true });
    }
  }
  return fetch(url, { ...options, signal: controller.signal })
    .then((response) => {
      for (const method of [
        "json",
        "text",
        "arrayBuffer",
        "blob",
        "formData",
      ]) {
        const original = response[method];
        if (typeof original !== "function") continue;
        try {
          response[method] = async (...args) => {
            try {
              return await original.apply(response, args);
            } catch (error) {
              if (timedOut) throw makeTimeoutError();
              throw error;
            } finally {
              cleanup();
            }
          };
        } catch (error) {
          console.warn("Failed to wrap response body reader:", error);
        }
      }
      if (typeof response?.body?.cancel === "function") {
        const originalCancel = response.body.cancel;
        try {
          response.body.cancel = async (...args) => {
            try {
              return await originalCancel.apply(response.body, args);
            } catch (error) {
              if (timedOut) throw makeTimeoutError();
              throw error;
            } finally {
              cleanup();
            }
          };
        } catch (error) {
          console.warn("Failed to wrap response body cancel:", error);
        }
      }
      try {
        Object.defineProperty(response, "_mnsCleanupTimeout", {
          value: cleanup,
          configurable: true,
        });
      } catch {
        // Non-extensible Response objects still release timers via wrapped readers/cancel.
      }
      return response;
    })
    .catch((error) => {
      cleanup();
      if (timedOut) throw makeTimeoutError();
      throw error;
    });
}

// Fallback base used before/without a successful health check. background.js
// persists the resolved port, so a custom backend port (MNS_BACKEND_PORT)
// still works here even when health has not been confirmed yet.
function fallbackBackendBase() {
  return `http://127.0.0.1:${normalizeBackendPort(backendPort)}`;
}

let backendPort = DEFAULT_BACKEND_PORT;
let currentBackendBase = fallbackBackendBase();
let backendPortResolvedByLiveCheck = false;
// backendPort の storage.local 水和が完了するのを待つ共有 Promise。
// ポップアップ起動直後のクリックで古い既定ポートへ遷移しないようにする(FE-ext-10)。
const backendPortHydrated = new Promise((resolve) => {
  if (typeof chrome !== "undefined" && chrome.storage?.local) {
    chrome.storage.local.get(["backendPort"], (items) => {
      try {
        if (chrome.runtime?.lastError) return;
        if (!backendPortResolvedByLiveCheck && items && items.backendPort) {
          backendPort = normalizeBackendPort(items.backendPort);
          currentBackendBase = fallbackBackendBase();
        }
      } finally {
        resolve();
      }
    });
  } else {
    resolve();
  }
});

async function send(action, payload) {
  const message = { action, ...(payload || {}) };
  return chrome.runtime.sendMessage(message);
}

let stockPollInterval = null;
let stockPollAbortController = null;
let stockPollActive = false;
let stockPollGeneration = 0;
let allStocksData = null;

// Tab Switching
function initTabSwitching() {
  const buttons = Array.from(document.querySelectorAll(".tab-btn"));
  const selectTab = (btn, moveFocus = false) => {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.remove("active");
      b.setAttribute("aria-selected", "false");
      b.tabIndex = -1;
    });
    document.querySelectorAll(".tab-content").forEach((c) => {
      c.classList.add("hidden");
      c.hidden = true;
      c.setAttribute("aria-hidden", "true");
    });

    btn.classList.add("active");
    btn.setAttribute("aria-selected", "true");
    btn.tabIndex = 0;
    if (moveFocus) btn.focus();
    const targetTab = btn.dataset.tab;
    const contentEl = $(`tab-content-${targetTab}`);
    if (contentEl) {
      contentEl.classList.remove("hidden");
      contentEl.hidden = false;
      contentEl.setAttribute("aria-hidden", "false");
    }
    if (targetTab === "detector") {
      loadDetectedTickers().catch((e) =>
        console.error("Detector tab load error:", e),
      );
    }
  };
  buttons.forEach((btn) => {
    btn.tabIndex = btn.getAttribute("aria-selected") === "true" ? 0 : -1;
    btn.addEventListener("click", () => selectTab(btn));
    btn.addEventListener("keydown", (event) => {
      const index = buttons.indexOf(btn);
      // All non-Return branches below assign nextIndex (or return) before use.
      let nextIndex;
      if (event.key === "ArrowRight") nextIndex = (index + 1) % buttons.length;
      else if (event.key === "ArrowLeft")
        nextIndex = (index - 1 + buttons.length) % buttons.length;
      else if (event.key === "Home") nextIndex = 0;
      else if (event.key === "End") nextIndex = buttons.length - 1;
      else if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectTab(btn);
        return;
      } else return;
      event.preventDefault();
      selectTab(buttons[nextIndex], true);
    });
  });
}

function formatPopupPrice(price, market = "", symbol = "", currency = "") {
  if (price === null || price === undefined || price === "--") {
    return "--";
  }
  if (typeof price !== "number") {
    return String(price);
  }
  if (!Number.isFinite(price)) {
    return "--";
  }
  const currencyUpper = String(currency || "").toUpperCase();
  const marketLower = String(market || "").toLowerCase();
  const upperSymbol = String(symbol || "").toUpperCase();
  if (
    currencyUpper === "JPY" ||
    marketLower === "jp" ||
    (!currencyUpper && !marketLower && /\.T$/.test(upperSymbol))
  ) {
    return `¥${Math.round(price).toLocaleString("ja-JP")}`;
  }
  if (upperSymbol === "USDJPY=X") {
    return `¥${price.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}`;
  }
  if (marketLower === "idx" && !currencyUpper && upperSymbol.startsWith("^")) {
    return price.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }
  return `$${price.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function renderStockItem(
  symbol,
  name,
  price,
  changePercent,
  market = "",
  currency = "",
) {
  const container = document.createElement("div");
  container.className = "stock-item";
  container.setAttribute("data-symbol", symbol);
  container.setAttribute("role", "button");
  container.setAttribute("tabindex", "0");
  container.setAttribute(
    "aria-label",
    `${symbol}${name ? ` ${name}` : ""} の詳細を開く`,
  );

  let changeClass = "neutral";
  let changeSign = "";
  const val = parseFloat(changePercent);
  if (Number.isFinite(val)) {
    if (val > 0) {
      changeClass = "plus";
      changeSign = "+";
    } else if (val < 0) {
      changeClass = "minus";
    }
  }
  const pctStr = Number.isFinite(val)
    ? `${changeSign}${val.toFixed(2)}%`
    : "--%";
  const priceStr = formatPopupPrice(price, market, symbol, currency);

  const infoDiv = document.createElement("div");
  infoDiv.className = "stock-info";

  const symbolSpan = document.createElement("span");
  symbolSpan.className = "stock-symbol";
  symbolSpan.textContent = symbol;

  const nameSpan = document.createElement("span");
  nameSpan.className = "stock-name";
  nameSpan.textContent = name || "";

  infoDiv.appendChild(symbolSpan);
  infoDiv.appendChild(nameSpan);

  const valuesDiv = document.createElement("div");
  valuesDiv.className = "stock-values";

  const priceSpan = document.createElement("span");
  priceSpan.className = "stock-price";
  priceSpan.textContent = priceStr;

  const changeSpan = document.createElement("span");
  changeSpan.className = `stock-change ${changeClass}`;
  changeSpan.textContent = pctStr;

  valuesDiv.appendChild(priceSpan);
  valuesDiv.appendChild(changeSpan);

  container.appendChild(infoDiv);
  container.appendChild(valuesDiv);

  // Click on stock item -> open main app
  const openStock = async () => {
    try {
      // ポート水和完了後に基点を解決し、起動直後の古い既定ポート遷移を防ぐ。
      await backendPortHydrated;
      const base = currentBackendBase || fallbackBackendBase();
      const marketQuery = market ? `&market=${encodeURIComponent(market)}` : "";
      const url = `${base}/main?q=${encodeURIComponent(symbol)}${marketQuery}`;
      await chrome.tabs.create({ url });
    } catch (error) {
      console.warn("Failed to open stock tab:", error);
    }
  };
  container.addEventListener("click", openStock);
  container.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openStock();
    }
  });

  return container;
}

function filterAndRenderStocks() {
  if (!allStocksData) return;
  const filterText = ($("extStockFilter")?.value || "").toLowerCase().trim();
  const container = $("stockListContainer");
  if (!container) return;

  const activeElement = document.activeElement;
  let focusedSymbol = null;
  let focusedSection = null;
  if (activeElement && container.contains(activeElement)) {
    focusedSymbol = activeElement.getAttribute("data-symbol");
    focusedSection = activeElement.getAttribute("data-section");
  }
  const prevScrollTop = container.scrollTop;

  const fragment = document.createDocumentFragment();

  // Render Indices
  if (allStocksData.indices && Object.keys(allStocksData.indices).length > 0) {
    const indicesMapping = {
      N225: { name: "日経平均", symbol: "^N225" },
      DJI: { name: "NYダウ", symbol: "^DJI" },
      USDJPY: { name: "米ドル/円", symbol: "USDJPY=X" },
      SP500: { name: "S&P 500", symbol: "^GSPC" },
      NASDAQ: { name: "NASDAQ", symbol: "^IXIC" },
    };

    const matchingIndices = [];
    for (const key of ["N225", "DJI", "USDJPY", "SP500", "NASDAQ"]) {
      const item = allStocksData.indices[key];
      if (item) {
        const mapped = indicesMapping[key] || { name: key, symbol: key };
        const name = mapped.name;
        if (
          !filterText ||
          key.toLowerCase().includes(filterText) ||
          name.toLowerCase().includes(filterText)
        ) {
          matchingIndices.push({ key, name, symbol: mapped.symbol, item });
        }
      }
    }

    if (matchingIndices.length > 0) {
      const title = document.createElement("div");
      title.className = "section-title";
      title.textContent = "主要指数";
      fragment.appendChild(title);

      for (const { name, symbol, item } of matchingIndices) {
        const pct = item.percent ?? item.change_percent;
        const row = renderStockItem(symbol, name, item.price, pct, "idx");
        row.setAttribute("data-section", "indices");
        fragment.appendChild(row);
      }
    }
  }

  // Render Stocks
  const usStocks = allStocksData.stocks?.us || [];
  const jpStocks = allStocksData.stocks?.jp || [];
  const idxStocks = allStocksData.stocks?.idx || [];
  const allList = [
    ...usStocks.map((stock) => ({ ...stock, market: "us" })),
    ...jpStocks.map((stock) => ({ ...stock, market: "jp" })),
    ...idxStocks.map((stock) => ({ ...stock, market: "idx" })),
  ];

  const matchingStocks = allList.filter((s) => {
    if (!filterText) return true;
    const sym = String(s.symbol || "").toLowerCase();
    const nm = String(s.name || "").toLowerCase();
    return sym.includes(filterText) || nm.includes(filterText);
  });

  if (matchingStocks.length > 0) {
    const title = document.createElement("div");
    title.className = "section-title";
    title.textContent = "登録銘柄";
    fragment.appendChild(title);

    for (const s of matchingStocks) {
      const pct = s.change_percent ?? s.percent;
      const row = renderStockItem(
        s.symbol,
        s.name,
        s.price,
        pct,
        s.market,
        s.currency,
      );
      row.setAttribute("data-section", "stocks");
      fragment.appendChild(row);
    }
  }

  container.textContent = "";
  if (fragment.childNodes.length > 0) {
    container.appendChild(fragment);
  } else {
    const emptyDiv = document.createElement("div");
    emptyDiv.className = "meta text-center p-14";
    emptyDiv.textContent = filterText
      ? "該当する銘柄が見つかりません"
      : "表示可能なデータがありません";
    container.appendChild(emptyDiv);
  }

  container.scrollTop = prevScrollTop;
  if (focusedSymbol) {
    const esc = (val) =>
      window.CSS && typeof CSS.escape === "function"
        ? CSS.escape(val)
        : String(val).replace(/"/g, '\\"');
    const escapedSymbol = esc(focusedSymbol);
    const selector = focusedSection
      ? `[data-section="${esc(focusedSection)}"][data-symbol="${escapedSymbol}"]`
      : `[data-symbol="${escapedSymbol}"]`;
    const elementToFocus =
      container.querySelector(selector) ||
      container.querySelector(`[data-symbol="${escapedSymbol}"]`);
    if (elementToFocus && typeof elementToFocus.focus === "function") {
      elementToFocus.focus({ preventScroll: true });
    }
  }
}

async function fetchAndRenderStocks(base, signal = null, generation = null) {
  const isStalePoll = () =>
    Boolean(signal?.aborted) ||
    (generation !== null &&
      (!stockPollActive || generation !== stockPollGeneration));
  try {
    const fetchOptions = signal
      ? { cache: "no-store", signal }
      : { cache: "no-store" };
    const res = await fetchWithTimeout(
      `${base}/api/stocks`,
      fetchOptions,
      STOCK_POLL_TIMEOUT_MS,
    );
    if (isStalePoll()) {
      res?.body?.cancel?.().catch(() => {});
      res?._mnsCleanupTimeout?.();
      return;
    }
    if (!res.ok) {
      res?.body?.cancel?.().catch(() => {});
      res?._mnsCleanupTimeout?.();
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();
    if (isStalePoll()) return;

    allStocksData = data;
    const stockContainer = $("stockListContainer");
    stockContainer?.classList.remove("stale");
    stockContainer?.removeAttribute("aria-label");

    filterAndRenderStocks();

    const now = new Date();
    const timeStr = now.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
    setSafeText($("stockRefreshTime"), timeStr);
  } catch (err) {
    if (isStalePoll() || err?.name === "AbortError") {
      return;
    }
    const stockContainer = $("stockListContainer");
    if (stockContainer) {
      stockContainer.classList.add("stale");
      stockContainer.setAttribute(
        "aria-label",
        "更新に失敗しました。表示中の株価は古い可能性があります。",
      );
    }
    setSafeText(
      $("stockRefreshTime"),
      "更新失敗 — 表示中のデータは古い可能性があります",
    );
    if (stockPollActive) {
      if (
        err instanceof TypeError ||
        err?.name === "TypeError" ||
        String(err?.message || "").includes("Failed to fetch")
      ) {
        console.warn(
          "Backend unavailable during stock fetch:",
          err.message || err,
        );
      } else {
        console.error("Failed to fetch/render stocks:", err);
      }
    }
  }
}

function startStockPolling(base) {
  if (stockPollInterval) clearTimeout(stockPollInterval);
  if (stockPollAbortController) {
    stockPollAbortController.abort();
    stockPollAbortController = null;
  }
  stockPollActive = true;
  const generation = ++stockPollGeneration;

  async function poll() {
    const controller =
      typeof AbortController === "function" ? new AbortController() : null;
    stockPollAbortController = controller;
    await fetchAndRenderStocks(
      base,
      controller ? controller.signal : null,
      generation,
    );
    if (stockPollAbortController === controller) {
      stockPollAbortController = null;
    }
    if (stockPollActive && generation === stockPollGeneration) {
      stockPollInterval = setTimeout(poll, 5000);
    }
  }

  poll();
}

function stopStockPolling() {
  stockPollActive = false;
  stockPollGeneration += 1;
  if (stockPollAbortController) {
    stockPollAbortController.abort();
    stockPollAbortController = null;
  }
  if (stockPollInterval) {
    clearTimeout(stockPollInterval);
    stockPollInterval = null;
  }
}

let healthRetryTimer = null;
let lifecycleTransitionInProgress = false;

function setLifecycleButtonsDisabled(disabled) {
  for (const id of ["refreshBtn", "startBtn", "stopBtn"]) {
    const el = $(id);
    if (el) el.disabled = disabled;
  }
}

function scheduleHealthRetry() {
  // U-04: while offline, keep a low-frequency health re-check alive so the
  // panel recovers on its own once the backend comes back, instead of
  // requiring the user to press "再確認".
  if (healthRetryTimer || lifecycleTransitionInProgress) return;
  healthRetryTimer = setTimeout(async () => {
    healthRetryTimer = null;
    if (lifecycleTransitionInProgress) return;
    try {
      await refresh();
    } catch (_) {
      scheduleHealthRetry();
    }
  }, 15000);
}

function clearHealthRetry() {
  if (healthRetryTimer) {
    clearTimeout(healthRetryTimer);
    healthRetryTimer = null;
  }
}

function setHealth(health) {
  if (health?.ok) {
    clearHealthRetry();
    backendPortResolvedByLiveCheck = true;
    currentBackendBase = health.base || fallbackBackendBase();
    setSafeText(healthPill, "起動済み");
    healthPill.className = "pill ok";
    setSafeText(
      healthMeta,
      `${health.base} / model=${health.data?.model || "-"}`,
    );
    $("startBtn").classList.add("hidden");
    $("stopBtn").classList.remove("hidden");
    startStockPolling(health.base);
  } else {
    scheduleHealthRetry();
    setSafeText(healthPill, "未起動");
    healthPill.className = "pill ng";
    setSafeText(healthMeta, "バックエンドに接続できません");
    $("startBtn").classList.remove("hidden");
    $("stopBtn").classList.add("hidden");
    stopStockPolling();
    allStocksData = null;
    const stockContainer = $("stockListContainer");
    if (stockContainer) {
      stockContainer.classList.add("stale");
      stockContainer.setAttribute(
        "aria-label",
        "バックエンドに接続できていません。",
      );
      stockContainer.textContent = "";
      const offlineDiv = document.createElement("div");
      offlineDiv.className = "meta text-center p-14";
      offlineDiv.textContent = "バックエンド未起動 — 起動後に株価を表示します";
      stockContainer.appendChild(offlineDiv);
    }
    setSafeText($("stockRefreshTime"), "未接続 (オフライン)");
  }
}

function maskExtensionId(extensionId) {
  if (!extensionId) return "";
  const text = String(extensionId);
  if (text.length <= 8) return "*".repeat(text.length);
  return `${text.slice(0, 4)}...${text.slice(-4)}`;
}

function buildDiagnostics(ctx) {
  return [
    `browser      : ${ctx.browserName}`,
    `extensionId  : ${maskExtensionId(ctx.extensionId)}`,
    `hostName     : ${ctx.hostName}`,
    `backendUrls  : ${ctx.backendUrls.join(", ")}`,
    `backendAlive : ${ctx.health?.ok ? "yes" : "no"}`,
    ctx.health?.ok ? `backendBase  : ${ctx.health.base}` : "",
    ctx.health?.ok ? `model        : ${ctx.health.data?.model || ""}` : "",
  ]
    .filter(Boolean)
    .join("\n");
}

async function refresh() {
  const ctx = await send("getContext");
  if (!ctx?.ok) throw new Error(ctx?.error || "状態取得に失敗しました");
  if (ctx.backendPort) {
    backendPortResolvedByLiveCheck = true;
    backendPort = normalizeBackendPort(ctx.backendPort);
    currentBackendBase = fallbackBackendBase();
  }
  setSafeText(browserPill, ctx.browserName);
  setHealth(ctx.health);
  setSafeText(diagBox, buildDiagnostics(ctx));
  return ctx;
}

async function withBusy(btn, fn, busyText = null) {
  const options =
    arguments.length > 3 && arguments[3] && typeof arguments[3] === "object"
      ? arguments[3]
      : {};
  const refreshAfter = options.refreshAfter !== false;
  const refreshOnError = options.refreshOnError !== false;
  const prev = btn.textContent;
  btn.disabled = true;
  if (busyText) {
    btn.textContent = busyText;
  }
  let succeeded = false;
  try {
    const result = await fn();
    succeeded = true;
    return result;
  } finally {
    btn.disabled = false;
    btn.textContent = prev;
    if (refreshAfter && (succeeded || refreshOnError)) {
      try {
        await refresh();
      } catch (_) {
        // 復旧時のrefreshエラーは呼び出し元の結果を上書きしないよう抑制
      }
    }
  }
}

function handleUIError(error) {
  const message =
    error && error.message ? error.message : String(error || "不明なエラー");
  healthPill.textContent = "エラー";
  healthPill.className = "pill ng";
  healthMeta.textContent = message;
}

function bindAsyncButton(id, handler) {
  const el = $(id);
  if (!el) return;
  el.addEventListener("click", () => {
    Promise.resolve(handler()).catch((e) => {
      console.error(e);
      handleUIError(e);
    });
  });
}

const ROUTE_ACTION_MAP = {
  "/main": "openMain",
  "/screener": "openScreener",
  "/heatmap": "openHeatmap",
  "/experimental/orbit": "openOrbit",
  "/setup": "openSetup",
  "/settings": "openSettings",
};

async function openAppPage(path = "/") {
  try {
    // ポート水和を待ってからバックグラウンド経由で安全に開く(既定ポートへの誤遷移防止)。
    await backendPortHydrated;
    const action = ROUTE_ACTION_MAP[path];
    const res = action
      ? await send(action)
      : await send("openRoute", { route: path });
    if (!res?.ok) {
      throw new Error(res?.error || "画面を開けませんでした");
    }
  } catch (e) {
    console.error("Failed to open app page:", e);
    handleUIError(e);
  }
}

async function waitForBackendStopped(maxWaitMs = 5000) {
  const start = Date.now();
  while (Date.now() - start < maxWaitMs) {
    const health = await send("health", {
      retries: 0,
      timeoutMs: 1000,
      refreshPort: false,
    });
    if (!health?.ok) {
      return true;
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  return false;
}

async function waitForBackendReady(maxWaitMs = 30000) {
  const start = Date.now();
  while (Date.now() - start < maxWaitMs) {
    const health = await send("health", {
      retries: 0,
      timeoutMs: 1500,
      refreshPort: false,
    });
    if (health?.ok) {
      return await send("getContext");
    }
    await new Promise((r) => setTimeout(r, 800));
  }
  throw new Error("バックエンド起動の待機がタイムアウトしました");
}

document.addEventListener("DOMContentLoaded", () => {
  initTabSwitching();

  $("extStockFilter")?.addEventListener(
    "input",
    debounce(filterAndRenderStocks, 150),
  );

  bindAsyncButton("refreshBtn", () =>
    withBusy($("refreshBtn"), refresh, null, { refreshAfter: false }),
  );

  bindAsyncButton("startBtn", () =>
    withBusy(
      $("startBtn"),
      async () => {
        clearHealthRetry();
        lifecycleTransitionInProgress = true;
        setLifecycleButtonsDisabled(true);
        try {
          setSafeText(healthMeta, "バックエンド起動中... (最大30秒)");
          const res = await send("startBackend");
          if (!res?.ok) throw new Error(res?.error || "起動に失敗しました");
          await waitForBackendReady();
        } finally {
          lifecycleTransitionInProgress = false;
          setLifecycleButtonsDisabled(false);
        }
      },
      "⏳ 起動中...",
    ),
  );

  bindAsyncButton("stopBtn", () =>
    withBusy(
      $("stopBtn"),
      async () => {
        clearHealthRetry();
        lifecycleTransitionInProgress = true;
        setLifecycleButtonsDisabled(true);
        try {
          setSafeText(healthMeta, "バックエンド停止中...");
          const res = await send("stopBackend");
          if (!res?.ok) throw new Error(res?.error || "停止に失敗しました");
          stopStockPolling();
          const stopped = await waitForBackendStopped();
          if (!stopped) {
            // U-03: resume against the last resolved backend base. Calling
            // startStockPolling() with no argument polled "undefined/api/stocks"
            // forever and the stock list could never recover.
            startStockPolling(currentBackendBase || fallbackBackendBase());
            throw new Error("バックエンド停止の確認がタイムアウトしました");
          }
        } finally {
          lifecycleTransitionInProgress = false;
          setLifecycleButtonsDisabled(false);
        }
      },
      "⏳ 停止中...",
      { refreshOnError: false },
    ),
  );

  $("openMainBtn")?.addEventListener("click", () => openAppPage("/main"));
  $("openScreenerBtn")?.addEventListener("click", () =>
    openAppPage("/screener"),
  );
  $("openHeatmapBtn")?.addEventListener("click", () => openAppPage("/heatmap"));
  $("openOrbitBtn")?.addEventListener("click", () =>
    openAppPage("/experimental/orbit"),
  );
  $("openSetupBtn")?.addEventListener("click", () => openAppPage("/setup"));
  $("openSettingsBtn")?.addEventListener("click", () =>
    openAppPage("/settings"),
  );

  $("rescanDetectorBtn")?.addEventListener("click", () => {
    loadDetectedTickers().catch((e) => console.error("Rescan failed:", e));
  });

  let copyDiagTimer = null;
  const copyDiagBtn = $("copyDiagBtn");
  const defaultDiagBtnText = copyDiagBtn?.textContent || "診断コピー";

  copyDiagBtn?.addEventListener("click", async () => {
    const text = $("diagBox")?.textContent || "";
    if (!text) return;

    if (copyDiagTimer) {
      clearTimeout(copyDiagTimer);
      copyDiagTimer = null;
    }

    copyDiagBtn.disabled = true;
    try {
      await navigator.clipboard.writeText(text);
      copyDiagBtn.textContent = "コピー完了!";
    } catch (err) {
      console.error("Failed to copy diagnostics to clipboard:", err);
      copyDiagBtn.textContent = "コピー失敗";
    } finally {
      copyDiagTimer = setTimeout(() => {
        copyDiagBtn.textContent = defaultDiagBtnText;
        copyDiagBtn.disabled = false;
        copyDiagTimer = null;
      }, 1500);
    }
  });

  refresh().catch((err) => {
    console.error("Initial refresh failed:", err);
    handleUIError(err);
  });
});

/**
 * Helper to determine if a URL can have content scripts injected.
 * Chrome restricts content script injection on extension internal pages, browser settings, webstore, etc.
 */
function isInjectableUrl(url) {
  if (!url || typeof url !== "string") return true;
  const lower = url.toLowerCase();
  if (
    // (L30, 2026-11-07 review) file:// はユーザーが拡張機能詳細ページで
    // 「ファイルへのアクセスを許可」を明示有効化しない限り content script
    // が injection されない。従来はここを通過し、executeScript の失敗が
    // 下流で「ティッカー0件」(データ主張)として誤報告されていた。
    lower.startsWith("file://") ||
    lower.startsWith("chrome://") ||
    lower.startsWith("chrome-extension://") ||
    lower.startsWith("edge://") ||
    lower.startsWith("brave://") ||
    lower.startsWith("extension://") ||
    lower.startsWith("about:") ||
    lower.startsWith("view-source:") ||
    lower.startsWith("devtools://") ||
    lower.startsWith("data:") ||
    lower.startsWith("javascript:")
  ) {
    return false;
  }
  let host = "";
  let pathname = "";
  if (/^https?:\/\//i.test(url)) {
    try {
      if (typeof URL === "function") {
        const parsed = new URL(url);
        host = parsed.hostname.toLowerCase();
        pathname = parsed.pathname.toLowerCase();
      } else {
        const match = /^https?:\/\/(?:[^@/?#]+@)?([^/:?#]+)([^?#]*)/i.exec(url);
        if (!match) return false;
        host = match[1].toLowerCase();
        pathname = (match[2] || "").toLowerCase();
      }
    } catch {
      return false;
    }
  }
  if (
    host === "chromewebstore.google.com" ||
    (host === "chrome.google.com" && pathname.startsWith("/webstore")) ||
    (host === "microsoftedge.microsoft.com" && pathname.startsWith("/addons"))
  ) {
    return false;
  }
  return true;
}

let detectorGeneration = 0;

// (L30) content script の injection/messaging 失敗時に出す固定メッセージ。
// 権限関連の表示はすべてこの 1 文に集約し、データ不在(ティッカー0件)と
// 区別されるレビュー契約とする。
const INJECTION_FAILED_MSG =
  "このページの内容は拡張機能から読み取れませんでした（アクセス権・制限付きページの可能性）。ページを開き直すか、公開ページでお試しください。";

// Ticker Auto-Detection logic for Active Web Page
async function loadDetectedTickers() {
  const container = $("detectedListContainer");
  const titleEl = $("detectorPageTitle");
  if (!container) return;

  const currentGen = ++detectorGeneration;

  container.textContent = "";
  const loadingDiv = document.createElement("div");
  loadingDiv.className = "detector-loading";
  loadingDiv.textContent = "ページ上のティッカーを検出中...";
  container.appendChild(loadingDiv);
  if (titleEl) setSafeText(titleEl, "アクティブページを解析中...");

  try {
    const [tab] = await chrome.tabs.query({
      active: true,
      currentWindow: true,
    });
    if (currentGen !== detectorGeneration) return;
    if (!tab || !tab.id) {
      container.textContent = "";
      const emptyDiv = document.createElement("div");
      emptyDiv.className = "detector-empty";
      emptyDiv.textContent = "アクティブなタブが見つかりません。";
      container.appendChild(emptyDiv);
      return;
    }

    const tabUrl = tab.url || tab.pendingUrl;
    // activeTab グラントが無いタブ(サイドパネルを開いたまま別タブへ
    // 切り替えた場合等)では tab.url/title が undefined。そのままでは
    // 「ティッカー0件」と同文に見えるため、権限エラーと区別して表示する。
    if (!tabUrl && !tab.title) {
      if (currentGen !== detectorGeneration) return;
      container.textContent = "";
      const permDiv = document.createElement("div");
      permDiv.className = "detector-empty";
      permDiv.textContent =
        "ページ内容へのアクセス権がありません。ツールバーの拡張機能アイコンから再度開いてください。";
      container.appendChild(permDiv);
      if (titleEl) setSafeText(titleEl, "アクティブページ");
      return;
    }
    if (titleEl)
      setSafeText(titleEl, tab.title || tabUrl || "アクティブページ");

    // Check if the current tab URL is eligible for script injection/messaging
    if (tabUrl && !isInjectableUrl(tabUrl)) {
      if (currentGen !== detectorGeneration) return;
      container.textContent = "";
      const emptyDiv = document.createElement("div");
      emptyDiv.className = "detector-empty";
      emptyDiv.textContent =
        "このページ（ブラウザ特殊ページ・拡張機能ページ等）ではティッカー検出がサポートされていません。";
      container.appendChild(emptyDiv);
      return;
    }

    let response;
    let injectionFailed = false;
    try {
      response = await chrome.tabs.sendMessage(tab.id, {
        action: "detectTickers",
      });
    } catch (_err) {
      // Content script may not be injected yet (e.g. page loaded before extension installed/updated)
      if (chrome.scripting) {
        try {
          await chrome.scripting.executeScript({
            target: { tabId: tab.id },
            files: ["content.js"],
          });
          if (currentGen !== detectorGeneration) return;
          response = await chrome.tabs.sendMessage(tab.id, {
            action: "detectTickers",
          });
        } catch (e2) {
          // (L30, 2026-11-07 review) injection(messaging)成否と「ページ内に
          // ティッカーが存在しない」ことは別の事件。executeScript 拒否
          // (file:// 無効化・ポリシー制限・activeTab 失効等)はアクセス権
          // の問題であり、データ不在の主張に偽装してはならない。
          console.debug("Script injection skipped or failed:", e2);
          injectionFailed = true;
        }
      } else {
        injectionFailed = true;
      }
    }

    if (currentGen !== detectorGeneration) return;

    if (injectionFailed) {
      container.textContent = "";
      const permDiv = document.createElement("div");
      permDiv.className = "detector-empty";
      permDiv.textContent = INJECTION_FAILED_MSG;
      container.appendChild(permDiv);
      return;
    }

    if (response && response.ok === false) {
      // A content-script failure is not "no tickers": showing the empty-state
      // text here would claim data absence for a permission/parse error.
      container.textContent = "";
      const errorDiv = document.createElement("div");
      errorDiv.className = "detector-empty";
      errorDiv.setAttribute?.("role", "alert");
      errorDiv.textContent =
        typeof response.error === "string" && response.error.trim()
          ? response.error
          : "ティッカー検出に失敗しました。ページを再読み込みして再試行してください。";
      container.appendChild(errorDiv);
      return;
    }

    if (
      !response ||
      !Array.isArray(response.tickers) ||
      response.tickers.length === 0
    ) {
      container.textContent = "";
      const noTickersDiv = document.createElement("div");
      noTickersDiv.className = "detector-empty";
      noTickersDiv.textContent =
        "このWebページ上に検出可能な銘柄ティッカーは見つかりませんでした。";
      container.appendChild(noTickersDiv);
      return;
    }

    container.textContent = "";
    const list = response.tickers;

    for (const item of list) {
      const card = document.createElement("div");
      card.className = "detected-card";

      const header = document.createElement("div");
      header.className = "detected-card-header";

      const symBox = document.createElement("div");
      symBox.className = "detected-sym-box";

      const symbolSpan = document.createElement("span");
      symbolSpan.className = "detected-symbol";
      symbolSpan.textContent = item.symbol;

      const badgeMarket = item.market === "jp" ? "jp" : "us";
      const mktSpan = document.createElement("span");
      mktSpan.className = `detected-mkt-badge ${badgeMarket}`;
      mktSpan.textContent = badgeMarket === "jp" ? "JP" : "US";

      const countSpan = document.createElement("span");
      countSpan.className = "detected-count-badge";
      countSpan.textContent = `${item.count}件検出`;

      symBox.appendChild(symbolSpan);
      symBox.appendChild(mktSpan);
      symBox.appendChild(countSpan);

      let inlineErrorEl = null;
      const setCardError = (message) => {
        if (!message) {
          if (inlineErrorEl) {
            inlineErrorEl.textContent = "";
            inlineErrorEl.classList?.add("hidden");
          }
          return;
        }
        if (!inlineErrorEl) {
          inlineErrorEl = document.createElement("div");
          inlineErrorEl.className = "detector-inline-error";
          inlineErrorEl.setAttribute?.("role", "alert");
          card.appendChild(inlineErrorEl);
        } else {
          inlineErrorEl.classList?.remove("hidden");
        }
        inlineErrorEl.textContent = message;
      };

      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "mini-add-btn";
      addBtn.textContent = "➕ 追加";
      let revertTimerId = null;
      const clearRevertTimer = () => {
        if (revertTimerId !== null) {
          clearTimeout(revertTimerId);
          revertTimerId = null;
        }
      };
      const scheduleRevertLabel = () => {
        clearRevertTimer();
        revertTimerId = setTimeout(() => {
          revertTimerId = null;
          if (
            addBtn.dataset.inFlight !== "true" &&
            addBtn.textContent !== "✓ 追加済"
          ) {
            addBtn.textContent = "➕ 追加";
          }
        }, 2500);
      };
      addBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (addBtn.dataset.inFlight === "true") return;
        clearRevertTimer();
        addBtn.dataset.inFlight = "true";
        try {
          setCardError("");
          addBtn.disabled = true;
          addBtn.textContent = "追加中...";
          const response = await send("addDetectedStock", {
            symbol: item.symbol,
            market: item.market,
          });
          if (response?.ok) {
            setCardError("");
            addBtn.textContent = "✓ 追加済";
            addBtn.className = "mini-add-btn success";
            addBtn.title = "";
          } else {
            const errorMsg = response?.error || "銘柄の追加に失敗しました";
            setCardError(errorMsg);
            addBtn.title = errorMsg;
            addBtn.textContent = "失敗";
            addBtn.disabled = false;
            scheduleRevertLabel();
          }
        } catch (err) {
          const errorMsg =
            err?.message || String(err || "銘柄の追加中にエラーが発生しました");
          setCardError(errorMsg);
          addBtn.title = errorMsg;
          addBtn.textContent = "エラー";
          addBtn.disabled = false;
          scheduleRevertLabel();
        } finally {
          delete addBtn.dataset.inFlight;
        }
      });

      header.appendChild(symBox);
      header.appendChild(addBtn);
      card.appendChild(header);

      if (item.snippet) {
        const snippetEl = document.createElement("div");
        snippetEl.className = "detected-snippet";
        snippetEl.textContent = `"... ${item.snippet} ..."`;
        card.appendChild(snippetEl);
      }

      container.appendChild(card);
    }
  } catch (err) {
    if (currentGen !== detectorGeneration) return;
    console.error("loadDetectedTickers error:", err);
    const errorDiv = document.createElement("div");
    errorDiv.className = "detector-empty";
    errorDiv.textContent = `検出エラー: ${err.message || String(err)}`;
    container.textContent = "";
    container.appendChild(errorDiv);
  }
}

// Clean up background polling and active timers when the popup is closed.
// (L29, 2026-11-07 review) the deprecated `unload` listener is dead weight:
// Chrome does not fire it for many navigations, pagehide always precedes it
// when it does fire, and keeping it pins the deprecated-event path in the
// lint/lifecycle baselines.
window.addEventListener("pagehide", stopStockPolling);
window.addEventListener("beforeunload", stopStockPolling);
window.addEventListener("pagehide", clearHealthRetry);
window.addEventListener("beforeunload", clearHealthRetry);
