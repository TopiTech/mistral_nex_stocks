// --- Security Utilities ---
/**
 * ルートパスをサニタイズ
 * @param {string} route - サニタイズ対象のルートパス
 * @returns {string} サニタイズされたルートパス
 */
const ALLOWED_ROUTES = new Set([
  "/main",
  "/screener",
  "/heatmap",
  "/setup",
  "/settings",
  "/experimental/orbit",
  "/",
]);

function sanitizeRoute(route) {
  if (!route || typeof route !== "string") {
    return "/";
  }
  const trimmed = route.trim();
  const normalized = trimmed.startsWith("/") ? trimmed : "/" + trimmed;
  return ALLOWED_ROUTES.has(normalized) ? normalized : "/";
}

const HOST_NAME = "com.mistral_nex_stocks.host";
const DEFAULT_BACKEND_PORT = 5000;
const ADD_STOCK_TIMEOUT_MS = 10000;
const BADGE_FETCH_TIMEOUT_MS = 10000;
const HEALTH_TIMEOUT_MS = 3000;
const SHUTDOWN_TIMEOUT_MS = 5000;
let mnsShutdownToken = null;
let mnsExtensionToken = null;
let mnsExtensionTokenForceInflight = null;
// Incremented on every forced refresh so an older in-flight acquisition that
// resolves late cannot overwrite the newer token (or resurrect a rejected one).
let mnsExtensionTokenGeneration = 0;
let backendPort = DEFAULT_BACKEND_PORT;
// null = native host could not verify (legacy/manual backend); false = the
// listening port is known NOT to belong to this app's backend process.
let backendVerified = null;

function normalizeBackendPort(value) {
  const port = Number(value);
  if (Number.isInteger(port) && port > 0 && port <= 65535) {
    return port;
  }
  return DEFAULT_BACKEND_PORT;
}

/**
 * fetch with a bounded wait for the backend to answer. A stalled backend must
 * never leave the service worker waiting forever (badge updates hold a lock,
 * and add/stop flows hold the popup's button state).
 *
 * The budget covers body consumption too: a server can send response headers
 * and then stall the body forever, so the timer is cleared only after the
 * caller has read the body (or the request failed). Without this, `res.json()`
 * could hang indefinitely even though `fetch()` had already resolved.
 */
function fetchWithTimeout(url, options = {}, timeoutMs = ADD_STOCK_TIMEOUT_MS) {
  const defaultTimeoutMs =
    typeof ADD_STOCK_TIMEOUT_MS === "number" &&
    Number.isFinite(ADD_STOCK_TIMEOUT_MS) &&
    ADD_STOCK_TIMEOUT_MS > 0
      ? ADD_STOCK_TIMEOUT_MS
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
      // Keep the timeout armed until every body-reading method completes.
      // Response objects are extensible; if a host freezes one, fall back to
      // the original method (the timer still aborts the underlying stream).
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

function buildBackendUrls(port = backendPort) {
  const normalized = normalizeBackendPort(port);
  return [`http://127.0.0.1:${normalized}`, `http://localhost:${normalized}`];
}

let BACKEND_URLS = buildBackendUrls();

// The shutdown token is single-use and minted per shutdown flow, so it
// is kept only in memory: persisting it in chrome.storage.session would
// widen its exposure surface without benefit (only this worker uses it).
function setMnsShutdownToken(value) {
  mnsShutdownToken = value;
}

function getMnsSessionStorage() {
  return chrome.storage && chrome.storage.session
    ? chrome.storage.session
    : null;
}

function setMnsExtensionToken(value) {
  mnsExtensionToken = value;
  // Use session storage when available; older browsers keep the token in memory.
  const sessionStorage = getMnsSessionStorage();
  if (!sessionStorage || typeof sessionStorage.set !== "function") return;
  try {
    const pending = sessionStorage.set({ mnsExtensionToken: value });
    if (pending && typeof pending.catch === "function") {
      pending.catch((error) =>
        console.warn(
          "Failed to persist extension token in session storage:",
          error,
        ),
      );
    }
  } catch (error) {
    console.warn(
      "Failed to persist extension token in session storage:",
      error,
    );
  }
}

let backendPortExplicitlySet = false;
let resolveBackendPortHydrated = null;
const backendPortHydrated = new Promise((resolve) => {
  resolveBackendPortHydrated = resolve;
});

function finishBackendPortHydration() {
  if (resolveBackendPortHydrated) {
    const done = resolveBackendPortHydrated;
    resolveBackendPortHydrated = null;
    done();
  }
}

function setBackendPort(value) {
  backendPortExplicitlySet = true;
  backendPort = normalizeBackendPort(value);
  BACKEND_URLS = buildBackendUrls(backendPort);
  chrome.storage.local.set({ backendPort: backendPort }, () => {
    const err = chrome.runtime?.lastError;
    if (err) console.warn("Failed to persist backendPort:", err);
  });
  finishBackendPortHydration();
}

// Load persisted state from storage
{
  const hydrationFallbackTimer =
    typeof setTimeout === "function"
      ? setTimeout(finishBackendPortHydration, 100)
      : null;
  const clearFallbackTimer = () => {
    if (hydrationFallbackTimer !== null && typeof clearTimeout === "function") {
      clearTimeout(hydrationFallbackTimer);
    }
  };
  try {
    const maybePromise = chrome.storage.local.get(["backendPort"], (items) => {
      clearFallbackTimer();
      if (!backendPortExplicitlySet && items && items.backendPort) {
        backendPort = normalizeBackendPort(items.backendPort);
        BACKEND_URLS = buildBackendUrls(backendPort);
      }
      finishBackendPortHydration();
    });
    if (maybePromise && typeof maybePromise.then === "function") {
      maybePromise.then(
        () => {
          clearFallbackTimer();
          finishBackendPortHydration();
        },
        () => {
          clearFallbackTimer();
          finishBackendPortHydration();
        },
      );
    }
  } catch (error) {
    clearFallbackTimer();
    console.warn("Failed to read backendPort from storage.local:", error);
    finishBackendPortHydration();
  }
}
// Remove shutdown tokens written by older versions to persistent storage.
chrome.storage.local.remove("mnsShutdownToken", () => {
  const err = chrome.runtime?.lastError;
  if (err) console.warn("Failed to remove legacy shutdown token:", err);
});

let mnsSessionStorage = null;
try {
  mnsSessionStorage = getMnsSessionStorage();
} catch (error) {
  // Some older Chromium-compatible browsers expose storage.session but throw
  // when the API is accessed.  The token can still be kept in memory.
  console.warn("Failed to access storage.session:", error);
}
if (mnsSessionStorage && typeof mnsSessionStorage.get === "function") {
  try {
    const pending = mnsSessionStorage.get(["mnsExtensionToken"], (items) => {
      // A token acquired while this read was pending is newer than the copy
      // this callback started with, so never overwrite it or resurrect a
      // token rejected by a concurrent forced refresh.
      if (
        items?.mnsExtensionToken &&
        !mnsExtensionToken &&
        mnsExtensionTokenGeneration === 0 &&
        !mnsExtensionTokenForceInflight
      ) {
        mnsExtensionToken = items.mnsExtensionToken;
      }
    });
    if (pending && typeof pending.catch === "function") {
      pending.catch((error) =>
        console.warn("Failed to load token from storage.session:", error),
      );
    }
  } catch (error) {
    // Treat session storage as an optional cache; native token retrieval below
    // remains the source of truth.
    console.warn("Failed to load token from storage.session:", error);
  }
}

let mnsExtensionTokenInflight = null;

async function _acquireExtensionToken(forceRefresh, generation) {
  const isCurrent = () => generation === mnsExtensionTokenGeneration;
  // After a forced refresh the persisted copy is known to be rejected (or
  // could not be removed), so only the native host can provide a valid one.
  if (!forceRefresh) {
    try {
      const sessionStorage = getMnsSessionStorage();
      if (sessionStorage && typeof sessionStorage.get === "function") {
        const items = await sessionStorage.get("mnsExtensionToken");
        if (items && items.mnsExtensionToken) {
          if (isCurrent()) {
            mnsExtensionToken = items.mnsExtensionToken;
            return mnsExtensionToken;
          }
          return mnsExtensionTokenForceInflight || mnsExtensionToken || "";
        }
      }
    } catch (e) {
      console.warn("Failed to get token from storage.session:", e);
    }
  }
  try {
    const res = await sendNativeMessage({
      action: "get_extension_api_token",
    });
    if (res && res.ok && res.token) {
      if (isCurrent()) {
        setMnsExtensionToken(res.token);
        return res.token;
      }
      return mnsExtensionTokenForceInflight || mnsExtensionToken || "";
    }
  } catch (e) {
    console.warn("Failed to query extension api token via native host:", e);
  }
  return "";
}

async function getOrFetchExtensionToken(forceRefresh = false) {
  if (forceRefresh) {
    // The backend rejected the cached value, so drop both copies and ask the
    // native host again (it owns the token's rotation). Concurrent forced
    // callers share one acquisition: clearing the in-flight promise here
    // instead would let each caller spend one native token-read from the
    // host's small per-window budget.
    mnsExtensionToken = null;
    if (mnsExtensionTokenForceInflight) return mnsExtensionTokenForceInflight;
    mnsExtensionTokenGeneration += 1;
    const generation = mnsExtensionTokenGeneration;

    const acquisition = (async () => {
      try {
        const sessionStorage = getMnsSessionStorage();
        if (sessionStorage && typeof sessionStorage.remove === "function") {
          await sessionStorage.remove("mnsExtensionToken");
        }
      } catch (e) {
        console.warn("Failed to clear stale extension token:", e);
      }
      return _acquireExtensionToken(true, generation);
    })();
    mnsExtensionTokenForceInflight = acquisition;
    try {
      return await acquisition;
    } finally {
      if (mnsExtensionTokenForceInflight === acquisition) {
        mnsExtensionTokenForceInflight = null;
      }
    }
  }
  if (mnsExtensionToken) return mnsExtensionToken;

  // The native host only returns a few secrets per window: concurrent callers
  // share one acquisition, and getContext/startBackend never read this token.
  if (mnsExtensionTokenForceInflight) return mnsExtensionTokenForceInflight;
  if (mnsExtensionTokenInflight) return mnsExtensionTokenInflight;

  const generation = mnsExtensionTokenGeneration;
  const acquisition = _acquireExtensionToken(false, generation);
  mnsExtensionTokenInflight = acquisition;
  try {
    return await acquisition;
  } finally {
    if (mnsExtensionTokenInflight === acquisition) {
      mnsExtensionTokenInflight = null;
    }
  }
}

/**
 * POST a stock through the extension-authenticated endpoint.
 * A 401/403 can mean that the backend rotated its age-limited token after the
 * service worker cached the previous value. Refresh once, then return the
 * final response without retrying indefinitely.
 */
async function addStockViaExtension(base, symbol, market) {
  if (typeof backendVerified !== "undefined" && backendVerified === false) {
    // The native host proved that the listening port is not owned by this
    // app's backend process. Never hand the extension token to that process.
    throw new Error(
      "バックエンドの正当性を確認できません。別のプロセスがポートを使用している可能性があります。",
    );
  }
  let forceRefresh = false;
  for (let attempt = 0; attempt < 2; attempt++) {
    const token = await getOrFetchExtensionToken(forceRefresh);
    if (!token) {
      // トークン取得失敗(ネイティブホスト未導入/トークンアクション上限)を
      // 空 Bearer で POST してバックエンド 403 に擬態させない(FE-ext-6)。
      // 呼び出し側の catch がこの文言をユーザーに表示する。
      throw new Error(
        "拡張機能トークンを取得できません。ネイティブホストの状態を確認してください。",
      );
    }
    const res = await fetchWithTimeout(
      `${base}/api/stocks/add_ext`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-MNS-Extension-Request": "true",
          Authorization: `Bearer ${token || ""}`,
        },
        body: JSON.stringify({ symbol, market }),
      },
      ADD_STOCK_TIMEOUT_MS,
    );
    const rawData = await res.json().catch((err) => {
      if (err?.name === "TimeoutError" || err?.name === "AbortError") {
        throw err;
      }
      return null;
    });
    const data =
      rawData && typeof rawData === "object"
        ? rawData
        : res.ok
          ? { ok: false, error: "バックエンド応答の解析に失敗しました" }
          : {};
    // Only a rejected extension credential justifies spending another native
    // token read. A 403 for remote mode / untrusted origin / a missing
    // extension marker means the request itself is disallowed; refreshing the
    // token cannot fix it and would exhaust the native host's 3/30s budget.
    const reason = data?.details?.reason || data?.error || data?.message || "";
    const tokenRejected =
      res.status === 401 ||
      (res.status === 403 &&
        typeof reason === "string" &&
        reason.toLowerCase().includes("extension token"));
    if (tokenRejected && !forceRefresh) {
      forceRefresh = true;
      continue;
    }
    return { res, data };
  }
  throw new Error("Extension stock request retry limit reached");
}

let refreshBackendPortInflight = null;

async function refreshBackendPort() {
  await backendPortHydrated;
  if (refreshBackendPortInflight) {
    return refreshBackendPortInflight;
  }
  const pending = (async () => {
    try {
      const response = await sendNativeMessage({ action: "get_backend_port" });
      if (response && response.ok) {
        setBackendPort(response.port);
        backendVerified =
          typeof response.verified === "boolean" ? response.verified : null;
      } else {
        backendVerified = null;
      }
    } catch (e) {
      console.warn("Failed to query backend port:", e);
      backendVerified = null;
      BACKEND_URLS = buildBackendUrls(backendPort);
    } finally {
      if (refreshBackendPortInflight === pending) {
        refreshBackendPortInflight = null;
      }
    }
    return backendPort;
  })();
  refreshBackendPortInflight = pending;
  return pending;
}

async function checkHealth(
  retries = 1,
  timeoutMs = HEALTH_TIMEOUT_MS,
  { refreshPort = true } = {},
) {
  await backendPortHydrated;
  let lastError = null;
  const attempts = [];
  const port = refreshPort ? await refreshBackendPort() : backendPort;
  const urls = buildBackendUrls(port);

  for (let attempt = 0; attempt <= retries; attempt++) {
    for (const base of urls) {
      try {
        const res = await fetchWithTimeout(
          `${base}/api/health`,
          { method: "GET", cache: "no-store" },
          timeoutMs,
        );
        if (!res.ok) {
          res?.body?.cancel?.().catch(() => {});
          res?._mnsCleanupTimeout?.();
          throw new Error(`HTTP status ${res.status}`);
        }
        const data = await res.json();
        if (
          data?.ok !== true ||
          data?.app !== "Mistral NeX Stocks" ||
          data?.ready !== true
        ) {
          throw new Error("Unexpected backend health response");
        }
        return { ok: true, base, data };
      } catch (e) {
        console.debug("checkHealth attempt failed:", e);
        lastError = e;
        attempts.push({ base, error: e.message || String(e) });
      }
    }
    if (attempt < retries) {
      // 指数バックオフ + ジッター (0.5~1.5倍の揺らぎ)
      const baseDelay = 1000 * Math.pow(2, attempt);
      const jitter = 0.5 + Math.random() * 1.0;
      const delay = Math.min(baseDelay * jitter, 15000);
      console.debug(
        `checkHealth retry ${attempt + 1}/${retries} in ${Math.round(delay)}ms`,
      );
      await new Promise((r) => setTimeout(r, delay));
    }
  }
  return {
    ok: false,
    error: lastError
      ? lastError.message || String(lastError)
      : "No connection attempts succeeded",
    attempts,
  };
}

function detectBrowserName() {
  const ua = navigator.userAgent || "";
  if (ua.includes("Edg/")) return "Microsoft Edge";
  if (ua.includes("Chrome/")) return "Google Chrome";
  return "Chromium Browser";
}

async function sendNativeMessage(message, retries = 3) {
  const safeMessage = { ...(message || {}), extensionId: chrome.runtime.id };

  for (let attempt = 0; attempt <= retries; attempt++) {
    try {
      const response = await new Promise((resolve, reject) => {
        chrome.runtime.sendNativeMessage(HOST_NAME, safeMessage, (res) => {
          const err = chrome.runtime.lastError;
          if (err) {
            reject(
              new Error(
                err.message ||
                  "Error when communicating with the native messaging host",
              ),
            );
          } else {
            resolve(res || { ok: false, error: "No response" });
          }
        });
      });

      if (
        response &&
        response.ok === false &&
        response.error === "Rate limit exceeded"
      ) {
        if (attempt < retries) {
          const delay = 500 * Math.pow(1.5, attempt) + Math.random() * 200;
          console.warn(
            `Native host rate limited, retrying in ${Math.round(delay)}ms...`,
          );
          await new Promise((r) => setTimeout(r, delay));
          continue;
        }
      }
      return response;
    } catch (err) {
      const errMsg = String(err?.message || err || "").toLowerCase();
      const isDeterministicHostError =
        errMsg.includes("not found") ||
        errMsg.includes("forbidden") ||
        errMsg.includes("invalid extension id") ||
        errMsg.includes("native host has exited");
      if (!isDeterministicHostError && attempt < retries) {
        const delay = 500 * Math.pow(1.5, attempt) + Math.random() * 200;
        console.warn(
          `Native messaging error, retrying in ${Math.round(delay)}ms...`,
        );
        await new Promise((r) => setTimeout(r, delay));
        continue;
      }
      console.error("Native messaging error:", err.message || err);
      throw err;
    }
  }
}

async function openRoute(route) {
  const health = await checkHealth();
  if (!health.ok) {
    // The popup contract treats a non-ok result as "show the error"; opening
    // the first candidate URL anyway would land on a connection-refused tab.
    return {
      ok: false,
      error:
        "バックエンドに接続できません。先にバックエンドを起動してください。",
    };
  }
  const base = health.base;
  const sanitizedRoute = sanitizeRoute(route);
  await chrome.tabs.create({ url: `${base}${sanitizedRoute}` });
  return { ok: true, base, route: sanitizedRoute };
}

const DEFAULT_BADGE_COLOR = "#4d8fff";
const DEFAULT_BADGE_DURATION = 2500;
let badgeClearTimer = null;
let badgeToken = 0;

function cancelBadgeClearTimer() {
  if (badgeClearTimer) {
    clearTimeout(badgeClearTimer);
    badgeClearTimer = null;
  }
}

function commitBadgeText(text, color = null) {
  badgeToken += 1;
  cancelBadgeClearTimer();
  chrome.action.setBadgeText({ text });
  if (color) {
    chrome.action.setBadgeBackgroundColor({ color });
  }
}

function setBadgeMessage(
  text,
  color = DEFAULT_BADGE_COLOR,
  durationMs = DEFAULT_BADGE_DURATION,
) {
  const token = ++badgeToken;
  cancelBadgeClearTimer();
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
  badgeClearTimer = setTimeout(() => {
    badgeClearTimer = null;
    if (token !== badgeToken) return;
    chrome.action.setBadgeText({ text: "" });
  }, durationMs);
}

// ------------------------------------------------------------------
// Side Panel Support
// ------------------------------------------------------------------
function enableActionPopupFallback() {
  if (chrome.action && typeof chrome.action.setPopup === "function") {
    chrome.action.setPopup({ popup: "popup.html" });
  }
}

if (chrome.sidePanel?.setPanelBehavior) {
  chrome.sidePanel
    .setPanelBehavior({ openPanelOnActionClick: true })
    .catch((error) => {
      console.error(error);
      enableActionPopupFallback();
    });
} else if (chrome.action?.onClicked && chrome.sidePanel?.open) {
  chrome.action.onClicked.addListener((tab) => {
    if (tab && typeof tab.windowId === "number") {
      chrome.sidePanel.open({ windowId: tab.windowId }).catch((error) => {
        console.error(error);
        enableActionPopupFallback();
      });
    }
  });
} else {
  enableActionPopupFallback();
}

// ------------------------------------------------------------------
// Context Menus
// ------------------------------------------------------------------
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create(
      {
        id: "open-side-panel",
        title: "Mistral NeX: サイドパネルを開く",
        contexts: ["all"],
      },
      () => {
        if (chrome.runtime.lastError) {
          console.error(
            "Failed to create context menu open-side-panel:",
            chrome.runtime.lastError.message,
          );
        }
      },
    );
    chrome.contextMenus.create(
      {
        id: "add-us-stock",
        title: "Mistral NeX: 米国株に追加 '%s'",
        contexts: ["selection"],
      },
      () => {
        if (chrome.runtime.lastError) {
          console.error(
            "Failed to create context menu add-us-stock:",
            chrome.runtime.lastError.message,
          );
        }
      },
    );
    chrome.contextMenus.create(
      {
        id: "add-jp-stock",
        title: "Mistral NeX: 日本株に追加 '%s'",
        contexts: ["selection"],
      },
      () => {
        if (chrome.runtime.lastError) {
          console.error(
            "Failed to create context menu add-jp-stock:",
            chrome.runtime.lastError.message,
          );
        }
      },
    );
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === "open-side-panel") {
    const isRestrictedUrl = (url) => {
      if (!url || typeof url !== "string") return false;
      const lower = url.toLowerCase();
      return (
        lower.startsWith("chrome://") ||
        lower.startsWith("edge://") ||
        lower.startsWith("about:") ||
        lower.startsWith("chrome-extension://") ||
        lower.startsWith("devtools://")
      );
    };

    if (tab && tab.url && isRestrictedUrl(tab.url)) {
      console.debug("open-side-panel skipped on restricted page:", tab.url);
      return;
    }

    if (tab && typeof tab.windowId === "number") {
      chrome.sidePanel
        ?.open({ windowId: tab.windowId })
        ?.catch((error) =>
          console.debug("Side panel open on window failed:", error),
        );
    } else {
      chrome.windows.getCurrent((win) => {
        if (win && typeof win.id === "number") {
          chrome.sidePanel
            ?.open({ windowId: win.id })
            ?.catch((error) =>
              console.debug("Side panel open on current window failed:", error),
            );
        }
      });
    }
    return;
  }
  const symbol = (info.selectionText || "").trim();
  if (!symbol) return;

  // Client-side validation before hitting the backend: stock symbols are
  // 1-15 chars of ASCII alphanumerics plus '.', '-', '^', '='.
  const SYMBOL_RE = /^[A-Za-z0-9.\-^=]{1,15}$/;
  if (!SYMBOL_RE.test(symbol)) {
    console.warn("Rejected invalid stock symbol from context menu");
    setBadgeMessage("NG", "#ff7d7d");
    return;
  }

  const market = info.menuItemId === "add-jp-stock" ? "jp" : "us";
  let health = await checkHealth();
  if (!health.ok) {
    console.info("Backend not running. Attempting auto-start...");
    try {
      const startRes = await sendNativeMessage({ action: "start_backend" });
      if (startRes && startRes.port) {
        setBackendPort(startRes.port);
      }
      if (!startRes || startRes.ok !== false) {
        backendVerified = null;
        // ポーリング間隔を一定に保ちつつ、起動完了次第すぐ続行する（最大15秒）
        const deadline = Date.now() + 15000;
        do {
          await new Promise((r) => setTimeout(r, 1000));
          health = await checkHealth(0, HEALTH_TIMEOUT_MS, {
            refreshPort: false,
          });
        } while (!health.ok && Date.now() < deadline);
        if (health.ok) {
          await refreshBackendPort();
        }
      }
    } catch (e) {
      console.warn("Auto-start failed:", e);
    }
  }

  if (!health.ok) {
    console.error("Backend not running after auto-start. Cannot add stock.");
    setBadgeMessage("NG", "#ff7d7d");
    return;
  }

  try {
    const { res, data } = await addStockViaExtension(
      health.base,
      symbol,
      market,
    );
    if (!res.ok || data?.ok === false) {
      console.error(
        "Add stock API failed:",
        data?.details?.reason ||
          data?.message ||
          data?.error ||
          `HTTP ${res.status}`,
      );
      setBadgeMessage("NG", "#ff7d7d");
      return;
    }
    setBadgeMessage("OK", "#7dffb0");
  } catch (e) {
    console.error("Add stock failed:", e);
    setBadgeMessage("NG", "#ff7d7d");
  }
});

// ------------------------------------------------------------------
// Badge Updates (Nikkei 225)
// ------------------------------------------------------------------
let isUpdatingBadge = false;

async function updateBadge() {
  if (isUpdatingBadge) {
    console.debug("updateBadge is already in progress, skipping...");
    return;
  }
  isUpdatingBadge = true;
  const startBadgeToken = badgeToken;
  try {
    await backendPortHydrated;
    const health = await checkHealth();
    if (!health.ok) {
      if (badgeToken === startBadgeToken) {
        commitBadgeText("");
      }
      return;
    }

    try {
      const res = await fetchWithTimeout(
        `${health.base}/api/indices`,
        { method: "GET", cache: "no-store" },
        BADGE_FETCH_TIMEOUT_MS,
      );
      if (!res.ok) {
        res?.body?.cancel?.().catch(() => {});
        res?._mnsCleanupTimeout?.();
        return;
      }
      const data = await res.json();
      if (badgeToken !== startBadgeToken) return;
      const n225 = data["N225"];
      // popup.js と同様に change_percent フォールバックを持たせる(経路により
      // percent ではなく change_percent のみを持つ指数キャッシュがありうる)。
      const pctRaw = n225 ? (n225.percent ?? n225.change_percent) : null;
      if (pctRaw !== null && pctRaw !== undefined) {
        const pctValue = parseFloat(pctRaw);
        if (Number.isFinite(pctValue)) {
          const text =
            (pctValue >= 0 ? "+" : "") + Math.round(pctValue).toString() + "%";
          const color = pctValue >= 0 ? "#7dffb0" : "#ff7d7d";

          commitBadgeText(text, color);
        } else {
          commitBadgeText("");
        }
      } else {
        commitBadgeText("");
      }
    } catch (e) {
      console.debug("Badge update failed:", e);
    }
  } finally {
    isUpdatingBadge = false;
  }
}

// MV3 Alarm registration triggered via browser lifecycle events (avoid waking alarm check per message)
function ensureBadgeAlarm() {
  if (chrome.alarms && typeof chrome.alarms.get === "function") {
    chrome.alarms.get("badgeUpdate", (alarm) => {
      if (!alarm && typeof chrome.alarms.create === "function") {
        chrome.alarms.create("badgeUpdate", { periodInMinutes: 3 }); // 個人利用向けに最適化
      }
    });
  }
}

if (chrome.alarms && chrome.alarms.onAlarm) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === "badgeUpdate") {
      updateBadge().catch((e) =>
        console.error("Alarm badge update failed:", e),
      );
    }
  });
}

chrome.runtime?.onInstalled?.addListener?.(() => {
  ensureBadgeAlarm();
  updateBadge().catch((e) =>
    console.error("Installed badge update failed:", e),
  );
});

chrome.runtime?.onStartup?.addListener?.(() => {
  ensureBadgeAlarm();
  updateBadge().catch((e) => console.error("Startup badge update failed:", e));
});

// Initial update - catch async rejections to prevent unhandled SW errors
updateBadge().catch((e) => console.error("Initial badge update failed:", e));

// ------------------------------------------------------------------
// Message Listeners
// ------------------------------------------------------------------
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  let responded = false;
  const safeSendResponse = (data) => {
    if (!responded) {
      responded = true;
      try {
        sendResponse(data);
      } catch (e) {
        console.warn("sendResponse failed:", e);
      }
    }
  };

  if (sender?.id !== chrome.runtime.id || sender?.tab) {
    safeSendResponse({ ok: false, error: "Unauthorized sender" });
    return true;
  }
  if (!message || !message.action) {
    safeSendResponse({ ok: false, error: "No action provided" });
    return true;
  }

  (async () => {
    try {
      if (message.action === "health") {
        const retries =
          typeof message.retries === "number" &&
          Number.isFinite(message.retries) &&
          message.retries >= 0
            ? Math.min(Math.floor(message.retries), 10)
            : 1;
        const timeoutMs =
          typeof message.timeoutMs === "number" &&
          Number.isFinite(message.timeoutMs) &&
          message.timeoutMs > 0
            ? message.timeoutMs
            : HEALTH_TIMEOUT_MS;
        const refreshPort =
          typeof message.refreshPort === "boolean" ? message.refreshPort : true;
        return safeSendResponse(
          await checkHealth(retries, timeoutMs, { refreshPort }),
        );
      }
      if (message.action === "getContext") {
        const health = await checkHealth();
        // Do not read either token here: the popup only needs diagnostics,
        // and both secrets are acquired lazily by the actions that use them.
        return safeSendResponse({
          ok: true,
          hostName: HOST_NAME,
          extensionId: chrome.runtime.id,
          browserName: detectBrowserName(),
          backendUrls: BACKEND_URLS,
          backendPort,
          health,
        });
      }
      if (message.action === "startBackend") {
        setMnsShutdownToken(null);
        const res = await sendNativeMessage({
          action: "start_backend",
        });
        if (res && res.ok !== false) {
          backendVerified = null;
        }
        if (res && res.port) {
          setBackendPort(res.port);
        }
        // Token acquisition is demand-driven (addStockViaExtension /
        // stopBackend) so startup cannot exhaust the native host's shared
        // 3-requests-per-30-seconds secret budget.
        // Start badge update soon after backend starts
        setTimeout(() => {
          updateBadge().catch((e) =>
            console.error("Post-start badge update failed:", e),
          );
        }, 2000);
        return safeSendResponse(res);
      }
      if (message.action === "stopBackend") {
        const health = await checkHealth();
        if (!health.ok) {
          return safeSendResponse({
            ok: false,
            error: "バックエンドは既に停止しています(未接続)",
          });
        }
        if (
          typeof backendVerified !== "undefined" &&
          backendVerified === false
        ) {
          // The native host proved the listening port is not owned by this
          // backend process. Never acquire or transmit shutdown tokens.
          return safeSendResponse({
            ok: false,
            error:
              "バックエンドの正当性を確認できません。別のプロセスがポートを使用している可能性があります。",
          });
        }

        const acquireShutdownToken = async (forceRefresh = false) => {
          if (forceRefresh) {
            setMnsShutdownToken(null);
          }
          if (mnsShutdownToken) {
            return { ok: true, token: mnsShutdownToken, rateLimited: false };
          }
          try {
            const tokenRes = await sendNativeMessage({
              action: "get_shutdown_token",
            });
            if (tokenRes && tokenRes.ok && tokenRes.token) {
              setMnsShutdownToken(tokenRes.token);
              return { ok: true, token: tokenRes.token, rateLimited: false };
            }
            const errText = String(tokenRes?.error || "");
            const rateLimited = errText.toLowerCase().includes("rate limit");
            return { ok: false, error: errText, rateLimited };
          } catch (e) {
            console.warn("Failed to query shutdown token before shutdown:", e);
            return {
              ok: false,
              error: e?.message || String(e),
              rateLimited: false,
            };
          }
        };

        try {
          for (let attempt = 0; attempt < 2; attempt++) {
            const tokenState = await acquireShutdownToken(false);
            if (tokenState.rateLimited) {
              return safeSendResponse({
                ok: false,
                error:
                  tokenState.error ||
                  "シャットダウントークン取得のレート制限に達しました。少し待ってから再試行してください。",
              });
            }
            if (!tokenState.ok && !mnsShutdownToken) {
              return safeSendResponse({
                ok: false,
                error:
                  tokenState.error ||
                  "シャットダウントークンの取得に失敗しました。",
              });
            }

            const res = await fetchWithTimeout(
              `${health.base}/api/shutdown`,
              {
                method: "POST",
                headers: {
                  "Content-Type": "application/json",
                  "X-MNS-Shutdown-Token": mnsShutdownToken || "",
                },
                body: JSON.stringify({ confirm: true }),
                cache: "no-store",
              },
              SHUTDOWN_TIMEOUT_MS,
            );
            const rawData = await res.json().catch((err) => {
              if (err?.name === "TimeoutError" || err?.name === "AbortError") {
                throw err;
              }
              return null;
            });
            const data =
              rawData && typeof rawData === "object"
                ? rawData
                : res.ok
                  ? { ok: false, error: "バックエンド応答の解析に失敗しました" }
                  : {};
            if (!res.ok || data?.ok === false) {
              const rawError = String(data?.error || `HTTP ${res.status}`);
              // 現行バックエンドはトークン失敗を統一エラーエンベロープ
              // (403 + details.reason)で返すため、安定フィールドでも判定する。
              // 旧英語文言マッチは旧バックエンド互換として残す。
              const isShutdownTokenError =
                rawError.includes("shutdown token is not configured") ||
                rawError.includes("invalid or missing shutdown token") ||
                (res.status === 403 &&
                  data?.details?.reason === "invalid shutdown request");
              if (isShutdownTokenError && attempt === 0) {
                const refreshed = await acquireShutdownToken(true);
                if (refreshed.rateLimited) {
                  return safeSendResponse({
                    ok: false,
                    error:
                      refreshed.error ||
                      "シャットダウントークン再取得のレート制限に達しました。少し待ってから再試行してください。",
                  });
                }
                if (refreshed.ok) {
                  continue;
                }
                if (refreshed.error) {
                  return safeSendResponse({
                    ok: false,
                    error: refreshed.error,
                  });
                }
              }
              if (isShutdownTokenError) {
                setMnsShutdownToken(null);
                return safeSendResponse({
                  ok: false,
                  error:
                    "古いバックエンドが起動しているか、シャットダウントークンが無効です。バックエンドを再起動し、拡張機能を再読み込みしてください。",
                });
              }
              return safeSendResponse({ ok: false, error: rawError });
            }
            commitBadgeText("");
            setMnsShutdownToken(null);
            return safeSendResponse({ ok: true });
          }
        } catch (_e) {
          // The fetch failed, which may occur if Flask closed the connection during
          // shutdown. Verify if the backend is down before treating as success.
          const checkAfterError = await checkHealth();
          if (!checkAfterError.ok) {
            commitBadgeText("");
            setMnsShutdownToken(null);
            return safeSendResponse({ ok: true, stopped: true });
          }
          return safeSendResponse({
            ok: false,
            error:
              _e?.message || "シャットダウンリクエストの送信に失敗しました",
          });
        }
      }
      if (message.action === "addDetectedStock") {
        const symbol = String(message.symbol || "").trim();
        const market = message.market === "jp" ? "jp" : "us";
        if (!symbol) {
          return safeSendResponse({
            ok: false,
            error: "銘柄シンボルが指定されていません",
          });
        }
        const SYMBOL_RE = /^[A-Za-z0-9.\-^=]{1,15}$/;
        if (!SYMBOL_RE.test(symbol)) {
          return safeSendResponse({
            ok: false,
            error: "銘柄シンボルの形式が不正です",
          });
        }
        const health = await checkHealth();
        if (!health.ok) {
          return safeSendResponse({
            ok: false,
            error: "バックエンドに接続できません",
          });
        }
        try {
          const { res, data } = await addStockViaExtension(
            health.base,
            symbol,
            market,
          );
          if (!res.ok || data?.ok === false) {
            return safeSendResponse({
              ok: false,
              error:
                data?.details?.reason ||
                data?.message ||
                data?.error ||
                `HTTP ${res.status}`,
            });
          }
          return safeSendResponse({ ok: true });
        } catch (e) {
          return safeSendResponse({
            ok: false,
            error: e.message || String(e),
          });
        }
      }
      if (message.action === "openMain") {
        return safeSendResponse(await openRoute("/main"));
      }
      if (message.action === "openSetup") {
        return safeSendResponse(await openRoute("/setup"));
      }
      if (message.action === "openSettings") {
        return safeSendResponse(await openRoute("/settings"));
      }
      if (message.action === "openScreener") {
        return safeSendResponse(await openRoute("/screener"));
      }
      if (message.action === "openHeatmap") {
        return safeSendResponse(await openRoute("/heatmap"));
      }
      if (message.action === "openOrbit") {
        return safeSendResponse(await openRoute("/experimental/orbit"));
      }
      if (message.action === "openRoute") {
        return safeSendResponse(await openRoute(message.route));
      }

      return safeSendResponse({ ok: false, error: "Unknown action" });
    } catch (e) {
      return safeSendResponse({ ok: false, error: e.message || String(e) });
    }
  })();

  return true;
});
