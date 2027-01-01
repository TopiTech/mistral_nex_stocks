// #region Unified API Error Handler
/**
 * Unified API error handler that categorizes errors and shows appropriate toast messages.
 */
const APIErrorType = Object.freeze({
  NETWORK: "network", // fetch itself failed (offline, DNS, CORS)
  TIMEOUT: "timeout", // request timed out
  ABORTED: "aborted", // user/component manually aborted request
  HTTP_ERROR: "http", // non-2xx HTTP response
  PARSE_FAIL: "parse", // JSON parsing failed
  RATE_LIMIT: "rate_limit", // 429
  FORBIDDEN: "forbidden", // 403
  SERVER_ERROR: "server", // 500+
  UNKNOWN: "unknown",
});

const API_ERROR_MESSAGES = {
  [APIErrorType.NETWORK]: () =>
    "ネットワーク接続を確認できません。オフラインになっていないか確認してください。",
  [APIErrorType.TIMEOUT]: (path) =>
    `リクエストがタイムアウトしました（${path}）。サーバーの負荷が高い可能性があります。`,
  [APIErrorType.RATE_LIMIT]: () =>
    "レート制限に達しました。しばらく待ってから再試行してください。",
  [APIErrorType.FORBIDDEN]: () =>
    "アクセスが拒否されました。ローカル環境からのみアクセス可能です。",
  [APIErrorType.SERVER_ERROR]: () =>
    "サーバーエラーが発生しました。しばらくしてから再試行してください。",
  [APIErrorType.PARSE_FAIL]: () => "サーバーからの応答を解析できませんでした。",
  [APIErrorType.HTTP_ERROR]: (status, path) =>
    `HTTP ${status} エラー（${path}）`,
  [APIErrorType.UNKNOWN]: (err) =>
    `予期しないエラー: ${err?.message || "不明"}`,
};

const API_ERROR_COLORS = {
  [APIErrorType.NETWORK]: "#ff7d7d",
  [APIErrorType.TIMEOUT]: "#E67E22",
  [APIErrorType.RATE_LIMIT]: "#ffcc66",
  [APIErrorType.FORBIDDEN]: "#ff7d7d",
  [APIErrorType.SERVER_ERROR]: "#ff7d7d",
  [APIErrorType.PARSE_FAIL]: "#ffcc66",
  [APIErrorType.HTTP_ERROR]: "#ff7d7d",
  [APIErrorType.UNKNOWN]: "#ff7d7d",
};

/**
 * Logger instance used by api.js for diagnostics.
 * Falls back to console.log if the global `logger` is not defined
 * (e.g. when this module is loaded independently in tests).
 * Routes that require structured logging override this by defining
 * a global `logger` before loading api.js (see index_main.js).
 */
const $logger = typeof logger !== "undefined" && logger ? logger : console;

/**
 * Classify an error from a fetch call into APIErrorType.
 * @param {Error} error - The caught error object
 * @param {Response} [response] - Optional fetch Response object
 * @returns {{ type: string, message: string, color: string }}
 */
function classifyAPIError(error, response, requestUrl = "") {
  if (error?.name === "AbortError" || error?.name === "TimeoutError") {
    const isTimeout =
      error?.name === "TimeoutError" ||
      error?.reason === "timeout" ||
      error?.cause === "timeout" ||
      (typeof error?.message === "string" &&
        error.message.toLowerCase().includes("timeout"));
    if (isTimeout) {
      const normalizedReqPath =
        typeof requestUrl === "string" && requestUrl.trim()
          ? requestUrl.replace(/^.*\/\/[^/]+/, "")
          : "";
      const path =
        (typeof error?.message === "string" &&
          error.message.match(/\/\S+/)?.[0]) ||
        normalizedReqPath ||
        "unknown";
      return {
        type: APIErrorType.TIMEOUT,
        message: API_ERROR_MESSAGES[APIErrorType.TIMEOUT](path),
        color: API_ERROR_COLORS[APIErrorType.TIMEOUT],
      };
    }
    return {
      type: APIErrorType.ABORTED,
      message: "リクエストがキャンセルされました。",
      color: "transparent",
    };
  }
  if (error instanceof TypeError) {
    // Network errors (messages differ by browser: Chrome "Failed to fetch", Firefox "NetworkError when attempting to fetch resource")
    return {
      type: APIErrorType.NETWORK,
      message: API_ERROR_MESSAGES[APIErrorType.NETWORK](),
      color: API_ERROR_COLORS[APIErrorType.NETWORK],
    };
  }
  if (response) {
    if (response.status === 429) {
      return {
        type: APIErrorType.RATE_LIMIT,
        message: API_ERROR_MESSAGES[APIErrorType.RATE_LIMIT](),
        color: API_ERROR_COLORS[APIErrorType.RATE_LIMIT],
      };
    }
    if (response.status === 403) {
      return {
        type: APIErrorType.FORBIDDEN,
        message: API_ERROR_MESSAGES[APIErrorType.FORBIDDEN](),
        color: API_ERROR_COLORS[APIErrorType.FORBIDDEN],
      };
    }
    if (response.status >= 500) {
      return {
        type: APIErrorType.SERVER_ERROR,
        message: API_ERROR_MESSAGES[APIErrorType.SERVER_ERROR](),
        color: API_ERROR_COLORS[APIErrorType.SERVER_ERROR],
      };
    }
    return {
      type: APIErrorType.HTTP_ERROR,
      message: API_ERROR_MESSAGES[APIErrorType.HTTP_ERROR](
        response.status,
        response.url?.replace(/^.*\/\/.*?\//, "/") || "",
      ),
      color: API_ERROR_COLORS[APIErrorType.HTTP_ERROR],
    };
  }
  if (error instanceof SyntaxError) {
    return {
      type: APIErrorType.PARSE_FAIL,
      message: API_ERROR_MESSAGES[APIErrorType.PARSE_FAIL](),
      color: API_ERROR_COLORS[APIErrorType.PARSE_FAIL],
    };
  }
  return {
    type: APIErrorType.UNKNOWN,
    message: API_ERROR_MESSAGES[APIErrorType.UNKNOWN](error),
    color: API_ERROR_COLORS[APIErrorType.UNKNOWN],
  };
}

async function apiFetch(url, options = {}, behaviors = {}) {
  const showToastOnError = behaviors.showToast !== false;
  // csrfFetch は utils.js で定義されており、CSRF トークン注入を行う
  const csrfOptions = { ...options };
  let response;
  try {
    response = await csrfFetch(url, csrfOptions);
  } catch (error) {
    const classified = classifyAPIError(error, undefined, url);
    if (classified.type === APIErrorType.ABORTED) {
      $logger.debug(`[apiFetch] aborted: request cancelled for ${url}`);
      if (error instanceof Error) {
        error.type = APIErrorType.ABORTED;
        throw error;
      }
      const err = new Error("Request aborted");
      err.name = "AbortError";
      err.type = APIErrorType.ABORTED;
      throw err;
    }
    $logger.error(
      `[apiFetch] ${classified.type}: ${classified.message}`,
      error,
    );
    if (showToastOnError) showToast(classified.message, classified.color);
    const err = new Error(classified.message);
    err.name = error?.name || "APIError";
    err.type = classified.type;
    throw Object.assign(err, { type: classified.type });
  }
  if (!response.ok) {
    let errorBody;
    try {
      errorBody = await readJsonWithTimeout(
        response,
        typeof FAST_FETCH_TIMEOUT_MS === "number"
          ? FAST_FETCH_TIMEOUT_MS
          : 10000,
        options.signal || null,
      ).catch(() => null);
    } catch (_e) {
      errorBody = null;
    }
    const errorMessage =
      errorBody?.error || errorBody?.message || `HTTP ${response.status}`;
    const classified = classifyAPIError(null, response);
    const detailReason =
      errorBody?.details?.reason ||
      (errorBody?.message && errorBody.message !== `HTTP ${response.status}`
        ? errorBody.message
        : "") ||
      (typeof errorBody?.error === "string" ? errorBody.error : "");
    const enhancedMessage = detailReason
      ? `${classified.message}（${detailReason}）`
      : classified.message;
    $logger.error(
      `[apiFetch] ${classified.type} ${response.status}: ${errorMessage}`,
    );
    if (showToastOnError) showToast(enhancedMessage, classified.color);
    const err = new Error(enhancedMessage);
    err.type = classified.type;
    err.status = response.status;
    err.response = response;
    err.data = errorBody;
    err.details = errorBody?.details;
    throw err;
  }
  let data;
  try {
    data = await readJsonWithTimeout(
      response,
      undefined,
      options.signal || null,
    );
  } catch (error) {
    const classified = classifyAPIError(error, undefined, url);
    if (classified.type === APIErrorType.ABORTED) {
      $logger.debug(
        `[apiFetch] aborted while reading JSON: ${url}`,
        error?.message || "",
      );
      const abortErr = new Error(classified.message);
      abortErr.name = "AbortError";
      abortErr.type = APIErrorType.ABORTED;
      throw abortErr;
    }
    $logger.error(
      `[apiFetch] ${classified.type}: ${classified.message}`,
      error,
    );
    if (showToastOnError) showToast(classified.message, classified.color);
    const err = new Error(classified.message);
    err.name = error?.name || "APIError";
    err.type = classified.type;
    throw err;
  }
  return { response, data };
}

// #endregion Unified API Error Handler

// #region SSE & Real-time Integration
/**
 * SSE and polling real-time communication manager.
 * Wraps APIClient for SSE lifecycle management.
 */
// Single SSE client. connectSSE() (below) is the only SSE entry point. It
// opens the connection via sseApiClient.openSSE with autoReconnect:true and a
// urlProvider that mints a fresh session-bound ticket for every (re)connect
// (EventSource cannot send headers, and each ticket is single-use). connectSSE
// remains the owner of the connection lifecycle: it resets reconnect state on
// the first successful message and starts fallback polling on error.
// handleSseError's fallback polling is a safety net that runs alongside the
// client-side auto-reconnect and stops as soon as the stream delivers a
// message again. (M-7: removed the unused sseManager wrapper that duplicated
// the openSSE path to avoid confusion / drift.)
// (L12, 2026-11-07 review) サーバのハートビート間隔は
// MNS_SSE_HEARTBEAT_INTERVAL(3..120 秒)で環境依存だが、クライアントの
// watchdog タイムアウトは 45 秒固定だった。間隔 >15 秒のデプロイでは
// 「まだ生きている接続」が毎周期 kill されて reconnect churn になる。
// APP_CONFIG 経由で実効間隔を受け取り、タイムアウトを
// max(45 秒, サーバ間隔 x 3) に揃える（config_init.js は api.js より
// 先に読み込まれるので window.APP_CONFIG が利用可能）。
const _sseHeartbeatIntervalSec = Number(
  (typeof window !== "undefined" &&
    window.APP_CONFIG?.sse_heartbeat_interval) ||
    NaN,
);
const sseHeartbeatTimeoutMs =
  Number.isFinite(_sseHeartbeatIntervalSec) && _sseHeartbeatIntervalSec > 0
    ? Math.max(45000, Math.ceil(_sseHeartbeatIntervalSec * 1000) * 3)
    : 45000;
let sseApiClient = null;

function getSseApiClient() {
  if (!sseApiClient && typeof APIClient === "function") {
    sseApiClient = new APIClient("/api", {
      sseHeartbeatTimeout: sseHeartbeatTimeoutMs,
    });
  }
  return sseApiClient;
}

function _clearSseApiClient() {
  sseApiClient = null;
}

/**
 * Maximum time (ms) to keep showing skeletons before falling back to a
 * timeout/error state when no stock data has arrived. Referenced as a bare
 * global from both api.js and index_main.js, so it must be a module-level
 * const (not a property of sseState).
 */
const INITIAL_SKELETON_MAX_WAIT_MS = 8000;
if (typeof window !== "undefined") {
  window.INITIAL_SKELETON_MAX_WAIT_MS = INITIAL_SKELETON_MAX_WAIT_MS;
}

// Malformed realtime frames are recovered by requesting a fresh snapshot, but
// a persistently malformed stream must not create an unbounded hot reconnect
// loop. Reuse the APIClient's backoff policy and stop after a bounded number of
// resync cycles, leaving the fallback poller as the terminal data path.
const MAX_REALTIME_PARSE_ERRORS = 3;
const MAX_REALTIME_RESYNCS = 3;

/**
 * Handle a malformed realtime frame.
 *
 * `recovery` is owned by the active connection and carries the two counters
 * plus the two terminal actions, so this policy can be exercised without a
 * browser EventSource.
 */
function handleRealtimeParseError(err, eventType, recovery) {
  if (recovery.terminalized) return;
  $logger.error(`${eventType} parse error:`, err);
  recovery.parseErrorCount += 1;
  if (recovery.parseErrorCount < MAX_REALTIME_PARSE_ERRORS) return;
  recovery.parseErrorCount = 0;

  if (recovery.resyncCount >= MAX_REALTIME_RESYNCS) {
    $logger.error(
      `[connectSSE] Realtime stream still malformed after ${recovery.resyncCount} resyncs. Stopping reconnect.`,
    );
    recovery.terminal();
    return;
  }

  recovery.resyncCount += 1;
  $logger.warn(
    `[connectSSE] Detected ${MAX_REALTIME_PARSE_ERRORS} consecutive parse errors. Scheduling full resync ${recovery.resyncCount}/${MAX_REALTIME_RESYNCS}.`,
  );
  recovery.reconnect(recovery.resyncCount);
}

/**
 * Namespace for all SSE connection lifecycle state.
 * Previously these were loose module-level vars scattered across api.js and
 * index_main.js. Grouping them here improves discoverability and makes the
 * coupling between files more explicit. A future refactor should encapsulate
 * this in a proper class with methods.
 */
const sseState = {
  /** @type {EventSource|null} */
  stockEventSource: null,
  reconnectAttempts: 0,
  /** @type {number|null} */
  reconnectTimer: null,
  /** @type {number|null} */
  fallbackPolling: null,
  /** @type {boolean} */
  fallbackPollInFlight: false,
  // True when SSE messages arrived while the tab was hidden. The hidden
  // branch deliberately skips DOM work; the visibility handler reconciles
  // once on return so a closed market / quiet stream cannot leave stale cards.
  hiddenUpdatesPending: false,
  disconnectedSince: 0,
  lastNotifyAt: 0,
  skeletonShownAt: 0,
  /** @type {number|null} */
  activeMode: null,
  // Incremented for every connect attempt.  A ticket request that resolves
  // after a mode switch must not create an EventSource for the old mode.
  connectionGeneration: 0,
  /** @type {AbortController|null} */
  ticketAbortController: null,
  // True when the ticker tape was initialized from its local fallback list
  // because a replay frame did not carry the initial snapshot metadata.
  tickerTapeUsesFallback: false,
  // True once realtimeRecovery.terminal() disables SSE due to repeated
  // malformed frames; cleared only by an explicit setSseMode() selection.
  realtimeTerminalized: false,
};

// M-5: SSE connection state is managed exclusively through sseState.
// All code should read/write sseState properties directly.
// Backward-compatible let aliases have been removed in favor of sseState.

function handleYfinanceRateLimitStatus(isLimited) {
  if (isLimited !== undefined) {
    const apiStatus = DOM.get("apiStatus");
    if (isLimited && !state.isYfinanceRateLimited) {
      state.isYfinanceRateLimited = true;
      showToast(
        "⚠️ Yahoo Financeのアクセス制限を検知しました。UAをローテーションして待機中です。(約60秒後に自動再試行されます)",
        "#ffcc66",
      );
      if (apiStatus) {
        apiStatus.textContent = "● Data Limited";
        apiStatus.style.color = "var(--acc-orange)";
      }
    } else if (!isLimited && state.isYfinanceRateLimited) {
      state.isYfinanceRateLimited = false;
      showToast(
        "✅ Yahoo Financeのアクセス制限が解除されました。更新を再開します。",
        "#7dffb0",
      );
      if (apiStatus) {
        apiStatus.style.color = ""; // Clear inline color so CSS classes can style it
        if (typeof updateApiStatus === "function") {
          updateApiStatus();
        } else {
          apiStatus.textContent = "● AI Ready";
        }
      }
    }
  }
}

function startSseFallbackPolling() {
  if (sseState.fallbackPolling) return;
  sseState.fallbackPolling = setInterval(() => {
    if (typeof document !== "undefined" && document.hidden) return;
    // FE-01: fetchInitialStocks() aborts its predecessor, so a tick that fires
    // while the previous request is still running would cancel it and the UI
    // would never update. Skip the tick instead of restarting the request.
    if (sseState.fallbackPollInFlight) return;
    sseState.fallbackPollInFlight = true;
    Promise.resolve(fetchInitialStocks())
      .catch((err) => {
        $logger.warn("[startSseFallbackPolling] poll failed:", err);
      })
      .finally(() => {
        sseState.fallbackPollInFlight = false;
      });
  }, 30000);
}

function stopSseFallbackPolling() {
  if (!sseState.fallbackPolling) return;
  clearInterval(sseState.fallbackPolling);
  sseState.fallbackPolling = null;
}

const INDEX_BAR_CONFIG = [
  { label: "日経平均", key: "N225" },
  { label: "NYダウ", key: "DJI" },
  { label: "ドル円", key: "USDJPY" },
  { label: "ユーロ円", key: "EURJPY" },
  { label: "NASDAQ", key: "NASDAQ" },
  { label: "S&P500", key: "SP500" },
  { label: "VIX", key: "VIX" },
];

const _parseFiniteIndexMetric = (value) => {
  if (value == null || typeof value === "boolean" || Array.isArray(value)) {
    return NaN;
  }
  if (typeof value === "string" && value.trim() === "") {
    return NaN;
  }
  const num = Number(value);
  return Number.isFinite(num) ? num : NaN;
};

const formatIndexNumber = (value) => {
  const num = _parseFiniteIndexMetric(value);
  return Number.isFinite(num) ? num.toLocaleString() : "--";
};

function buildIndexChip(label, key, isDuplicateCopy = false) {
  const chip = document.createElement("span");
  chip.className = "index-chip";
  chip.dataset.indexKey = key;
  if (isDuplicateCopy) {
    chip.tabIndex = -1;
    chip.setAttribute("aria-hidden", "true");
  } else {
    chip.tabIndex = 0;
  }

  const strong = document.createElement("strong");
  strong.textContent = label;
  chip.appendChild(strong);

  chip.appendChild(createEl("span", "index-price", "--"));
  chip.appendChild(createEl("span", "index-change", "--"));

  // Event listeners for global tooltip
  chip.addEventListener("mouseenter", (e) => showIndexTooltip(e, key));
  chip.addEventListener("mousemove", (e) => moveIndexTooltip(e));
  chip.addEventListener("mouseleave", () => hideIndexTooltip());
  chip.addEventListener("focus", (e) => showIndexTooltip(e, key));
  chip.addEventListener("blur", () => hideIndexTooltip());

  return chip;
}
function showIndexTooltip(event, key) {
  const tooltip = document.getElementById("indices-tooltip");
  const idx = state.indices[key];
  if (!tooltip || !idx) return;

  tooltip.textContent = "";
  const rows = [
    { label: "始値:", value: formatIndexNumber(idx.open), cls: "index-open" },
    { label: "高値:", value: formatIndexNumber(idx.high), cls: "index-high" },
    { label: "安値:", value: formatIndexNumber(idx.low), cls: "index-low" },
    {
      label: "出来高:",
      value: formatIndexNumber(idx.volume),
      cls: "index-volume",
    },
  ];
  for (const row of rows) {
    const div = document.createElement("div");
    div.className = "tooltip-row";
    const labelSpan = document.createElement("span");
    labelSpan.textContent = row.label;
    const valueSpan = document.createElement("span");
    valueSpan.className = row.cls;
    valueSpan.textContent = row.value;
    div.append(labelSpan, valueSpan);
    tooltip.appendChild(div);
  }
  tooltip.classList.add("show");
  moveIndexTooltip(event, event?.currentTarget || event?.target);
}

function moveIndexTooltip(event, targetEl = null) {
  const tooltip = document.getElementById("indices-tooltip");
  if (!tooltip || !tooltip.classList.contains("show")) return;

  const rect = tooltip.getBoundingClientRect();
  let x, y;
  if (
    event &&
    typeof event.clientX === "number" &&
    (event.clientX !== 0 || event.clientY !== 0)
  ) {
    x = event.clientX - rect.width / 2;
    y = event.clientY + 25; // 25px below the cursor to avoid overlap
  } else {
    const el = targetEl || event?.target;
    if (el && typeof el.getBoundingClientRect === "function") {
      const chipRect = el.getBoundingClientRect();
      x = chipRect.left + chipRect.width / 2 - rect.width / 2;
      y = chipRect.bottom + 8;
    } else {
      x = 10;
      y = 50;
    }
  }

  tooltip.style.left = `${Math.max(10, Math.min(x, window.innerWidth - rect.width - 10))}px`;
  tooltip.style.top = `${Math.min(y, window.innerHeight - rect.height - 10)}px`;
}

function hideIndexTooltip() {
  const tooltip = document.getElementById("indices-tooltip");
  if (tooltip) tooltip.classList.remove("show");
}

function ensureIndicesBarStructure(bar) {
  if (!bar || bar.dataset.initialized === "true") return;
  const fragment = document.createDocumentFragment();
  for (let copy = 0; copy < 2; copy++) {
    const isDuplicateCopy = copy > 0;
    INDEX_BAR_CONFIG.forEach(({ label, key }) => {
      fragment.appendChild(buildIndexChip(label, key, isDuplicateCopy));
    });
  }
  bar.replaceChildren(fragment);
  bar.dataset.initialized = "true";
}

function updateSingleIndexChip(chip, idx) {
  if (!chip || !idx) return;
  const parseMetric =
    typeof _parseFiniteIndexMetric === "function"
      ? _parseFiniteIndexMetric
      : (v) => {
          if (v == null || typeof v === "boolean" || Array.isArray(v)) {
            return NaN;
          }
          if (typeof v === "string" && v.trim() === "") return NaN;
          const n = Number(v);
          return Number.isFinite(n) ? n : NaN;
        };
  const changeNum = parseMetric(idx.change);
  const pctNum = parseMetric(idx.percent);
  const hasChange = Number.isFinite(changeNum);
  const hasPct = Number.isFinite(pctNum);
  const basisNum = hasChange ? changeNum : pctNum;
  // Unknown change must stay neutral: colouring "--" green ("pos") made
  // missing index data look like a gain.
  const cls = Number.isFinite(basisNum) ? (basisNum >= 0 ? "pos" : "neg") : "";
  const priceEl = chip.querySelector(".index-price");
  const changeEl = chip.querySelector(".index-change");
  const openEl = chip.querySelector(".index-open");
  const highEl = chip.querySelector(".index-high");
  const lowEl = chip.querySelector(".index-low");
  const volEl = chip.querySelector(".index-volume");

  if (priceEl) {
    const nextPrice = formatIndexNumber(idx.price);
    const oldPriceStr = priceEl.textContent;
    if (oldPriceStr !== nextPrice) {
      priceEl.textContent = nextPrice;
      if (oldPriceStr !== "--") {
        const oldP = parseFloat(oldPriceStr.replace(/,/g, ""));
        const newP = parseFloat(nextPrice.replace(/,/g, ""));
        if (Number.isFinite(oldP) && Number.isFinite(newP) && oldP !== newP) {
          const flashCls = newP > oldP ? "flash-up" : "flash-down";
          priceEl.classList.remove("flash-up", "flash-down");
          if (
            priceEl.__flashRafId &&
            typeof cancelAnimationFrame === "function"
          ) {
            cancelAnimationFrame(priceEl.__flashRafId);
            priceEl.__flashRafId = null;
          }
          if (typeof requestAnimationFrame === "function") {
            priceEl.__flashRafId = requestAnimationFrame(() => {
              priceEl.__flashRafId = null;
              priceEl.classList.add(flashCls);
            });
          } else {
            priceEl.classList.add(flashCls);
          }
        }
      }
    }
    // Live update indicator
    priceEl.classList.add("updating");
    if (priceEl.__updateTimer) clearTimeout(priceEl.__updateTimer);
    priceEl.__updateTimer = setTimeout(
      () => priceEl.classList.remove("updating"),
      600,
    );
  }
  if (changeEl) {
    // Format the parsed finite numbers rather than the raw payload: numeric
    // noise such as 0.30000000000000004 or padded strings must render as the
    // same rounded value the sign/colour decision used.
    const roundMetric = (num) =>
      String(Math.round((num + Number.EPSILON) * 10000) / 10000);
    const chgSign = hasChange && changeNum >= 0 ? "+" : "";
    const pctSign = hasPct && pctNum >= 0 ? "+" : "";
    const changeText = hasChange ? `${chgSign}${roundMetric(changeNum)}` : "--";
    const pctText = hasPct ? `${pctSign}${roundMetric(pctNum)}` : "--";
    changeEl.className = cls ? `index-change ${cls}` : "index-change";
    changeEl.textContent = `${changeText} (${pctText}%)`;
  }
  if (openEl) openEl.textContent = formatIndexNumber(idx.open);
  if (highEl) highEl.textContent = formatIndexNumber(idx.high);
  if (lowEl) lowEl.textContent = formatIndexNumber(idx.low);
  if (volEl) volEl.textContent = formatIndexNumber(idx.volume);
}

let lastIndicesSignature = "";

function updateIndicesBar(indices) {
  if (!indices) return;
  state.updateIndices(indices);
  const bar = DOM.get("indices-bar");
  const srBar = document.getElementById("indices-bar-sr");
  if (!bar) return;
  ensureIndicesBarStructure(bar);

  // Mode 2 sends the full indices map with every diff frame. Re-writing 14
  // chips (and forcing layout via offsetWidth) for an unchanged payload is
  // pure layout thrash and spams the polite live region.
  const signature = JSON.stringify(
    INDEX_BAR_CONFIG.map(({ key }) => {
      const idx = indices[key];
      if (!idx) return null;
      return [
        idx.price,
        idx.change,
        idx.percent,
        idx.open,
        idx.high,
        idx.low,
        idx.volume,
      ];
    }),
  );
  if (signature === lastIndicesSignature) return;
  lastIndicesSignature = signature;

  INDEX_BAR_CONFIG.forEach(({ key }) => {
    const idx = indices[key];
    if (!idx) return;
    bar
      .querySelectorAll(`.index-chip[data-index-key="${key}"]`)
      .forEach((chip) => updateSingleIndexChip(chip, idx));
  });

  if (srBar) {
    const roundMetric = (num) =>
      String(Math.round((num + Number.EPSILON) * 10000) / 10000);
    const parts = INDEX_BAR_CONFIG.map(({ label, key }) => {
      const idx = indices[key];
      if (!idx) return null;
      const chg = _parseFiniteIndexMetric(idx.change);
      const pct = _parseFiniteIndexMetric(idx.percent);
      const chgText = Number.isFinite(chg)
        ? `${chg >= 0 ? "+" : ""}${roundMetric(chg)}`
        : "--";
      const pctText = Number.isFinite(pct)
        ? `${pct >= 0 ? "+" : ""}${roundMetric(pct)}`
        : "--";
      return `${label} ${formatIndexNumber(idx.price)} ${chgText} (${pctText}%)`;
    }).filter(Boolean);
    if (parts.length) srBar.textContent = parts.join(" ｜ ");
  }
}

const LIVE_QUOTE_FIELDS = [
  "price",
  "change",
  "change_percent",
  "volume",
  "previous_close",
  "pts_price",
  "pts_change",
  "pts_change_percent",
  "pts_time",
  "high",
  "low",
  "open",
  "is_realtime",
  "snapshot_ts_ms",
];

function mergeStocksWithExistingHistory(
  nextData,
  existingData,
  isDiff = false,
  options = {},
) {
  const preserveLiveQuotes = Boolean(options?.preserveLiveQuotes);
  // A stock row is only usable when it carries a keyable symbol; dropping
  // null/primitive/symbol-less entries here keeps one malformed payload row
  // from crashing the merge (null.symbol) or creating a phantom "undefined"
  // card in state and DOM.
  const isStockRow = (value) =>
    Boolean(value) &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    typeof value.symbol === "string" &&
    value.symbol.trim() !== "";
  const chooseHistorySeries = (incomingSeries, prevSeries) => {
    const incoming = Array.isArray(incomingSeries) ? incomingSeries : [];
    const prev = Array.isArray(prevSeries) ? prevSeries : [];
    if (incoming.length === 0) return prev;
    if (prev.length === 0) return incoming;
    // SSE軽量ペイロード（短い履歴）で長い履歴を上書きしない
    return incoming.length >= prev.length ? incoming : prev;
  };

  const merged = { us: [], jp: [], idx: [] };
  ["us", "jp", "idx"].forEach((market) => {
    const previousList = Array.isArray(existingData?.[market])
      ? existingData[market]
      : [];
    const previousRows = previousList.filter(isStockRow);
    const prevMap = new Map(previousRows.map((s) => [s.symbol, s]));
    if (!nextData || !Array.isArray(nextData[market])) {
      merged[market] = existingData?.[market] || [];
      return;
    }
    const incoming = nextData[market].filter(isStockRow);
    const rows = isDiff ? previousRows : incoming;
    const rowMap = new Map(rows.map((s) => [s.symbol, s]));
    incoming.forEach((s) => {
      if (s?._removed) {
        rowMap.delete(s.symbol);
        return;
      }
      const prev = prevMap.get(s.symbol) || {};
      const chartData = chooseHistorySeries(s.chart_data, prev.chart_data);
      const ohlcData = chooseHistorySeries(s.ohlc_data, prev.ohlc_data);
      const mergedEntry = {
        ...prev,
        ...s,
        market,
        chart_data: Array.isArray(chartData) ? chartData : [],
        ohlc_data: Array.isArray(ohlcData) ? ohlcData : [],
      };
      if (preserveLiveQuotes && prev.__live_update && !s.__live_update) {
        for (const field of LIVE_QUOTE_FIELDS) {
          if (field in prev && prev[field] !== undefined) {
            mergedEntry[field] = prev[field];
          }
        }
      }
      // The live marker is not a quote. It was copied by the spread above and
      // then kept forever, making hasFreshSparklineData() permanently true
      // even after the stream died. A full snapshot that is not itself live
      // resets it; the next live delta sets it again.
      if (!s.__live_update) {
        delete mergedEntry.__live_update;
      }
      rowMap.set(s.symbol, mergedEntry);
    });
    merged[market] = [...rowMap.values()];
  });
  return merged;
}

/**
 * Get active SSE mode (0: disabled, 1: complementary, 2: tradingview_realtime).
 * Defaults to 2 (TradingView Realtime Mode).
 * @returns {number}
 */
function getSseMode() {
  let saved = null;
  try {
    saved = localStorage.getItem("mns_sse_mode");
  } catch (_e) {
    // Storage can be unavailable in restricted browser contexts.
  }
  if (saved !== null) {
    const val = parseInt(saved, 10);
    if (!isNaN(val) && [0, 1, 2].includes(val)) return val;
  }
  return 2;
}

/**
 * Update SSE mode selector UI button states and TradingView ticker tape visibility.
 * @param {number} mode
 */
function updateSseModeSelectorUI(mode) {
  const selector = document.getElementById("sseModeSelector");
  if (selector) {
    const buttons = selector.querySelectorAll(".sse-mode-btn");
    buttons.forEach((btn) => {
      const btnMode = parseInt(btn.dataset.mode, 10);
      const isActive = btnMode === mode;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-pressed", isActive ? "true" : "false");
      btn.setAttribute("tabindex", isActive ? "0" : "-1");
    });
  }

  const indicesWrapper = document.querySelector(".indices-bar-wrapper");
  if (indicesWrapper) {
    indicesWrapper.style.display = mode === 2 ? "none" : "";
  }

  const tickerTapeContainer = document.getElementById(
    "tradingview-ticker-tape-container",
  );
  // Mode 2 does NOT activate the ticker tape here: the widget is initialized
  // (and the container activated) only when the first SSE snapshot with
  // tv_ticker_tape arrives (see processSseData). This avoids showing an empty
  // 48px band while the stream is connecting or down.
  if (tickerTapeContainer && mode !== 2) {
    tickerTapeContainer.classList.remove("active");
    sseState.tickerTapeUsesFallback = false;
    if (window.TradingViewManager) {
      window.TradingViewManager.clearContainer(tickerTapeContainer);
    }
  }

  // Keep the market-data disclosure note accurate for the active mode:
  const noteEl = document.getElementById("marketDataNote");
  if (noteEl) {
    if (mode === 2) {
      noteEl.textContent =
        "⚡ TV連携SSE（スクレイピング実データ配信：米国株・インデックス: TradingView WS / 日本株: Yahoo!ファイナンス / 仮想補完なし）。";
    } else if (mode === 1) {
      noteEl.textContent =
        "⚡ 補完SSEが有効です（バックグラウンド同期による定期価格更新）。";
    } else {
      noteEl.textContent = "ℹ️ SSE配信は停止中です（60秒ポーリング）。";
    }
  }
}

/**
 * Set active SSE mode, persist preference, update UI, and reconnect stream.
 * @param {number} mode - 0: Disabled, 1: Complementary, 2: TradingView Realtime
 */
function setSseMode(mode) {
  const targetMode = parseInt(mode, 10);
  if (![0, 1, 2].includes(targetMode)) return;
  try {
    localStorage.setItem("mns_sse_mode", String(targetMode));
  } catch (_e) {
    // quota/permission restricted — degrade gracefully
  }
  updateSseModeSelectorUI(targetMode);
  sseState.realtimeTerminalized = false;

  if (targetMode === 0) {
    state.isStreaming = false;
    showToast("🚫 SSE配信を停止しました（60秒ポーリング）", "#ff7d7d");
  } else if (targetMode === 1) {
    state.isStreaming = true;
    showToast("⚡ 補完SSE（標準配信）に切替えました", "#ffcc66");
  } else if (targetMode === 2) {
    state.isStreaming = true;
    showToast(
      "🚀 TV連携リアルタイムSSEに切替えました（実データのみ配信・仮想補完なし）",
      "#7dffb0",
    );
  }
  connectSSE(targetMode);
}

/**
 * Establish SSE (Server-Sent Events) connection for real-time stock data.
 * Supports 3-stage mode: 0 (disabled), 1 (complementary), 2 (tradingview_realtime).
 * @param {number} [overrideMode]
 */
function connectSSE(overrideMode) {
  const requestedMode =
    overrideMode !== undefined ? overrideMode : getSseMode();
  const currentMode =
    overrideMode === undefined && sseState.realtimeTerminalized
      ? 0
      : requestedMode;
  const connectionGeneration = ++sseState.connectionGeneration;
  if (sseState.ticketAbortController) {
    sseState.ticketAbortController.abort();
    sseState.ticketAbortController = null;
  }
  updateSseModeSelectorUI(currentMode);

  // A mode switch changes the stream semantics (and the server's event-log
  // namespace): the last-seen event id from the previous mode must not be
  // replayed against the new mode, so force a fresh full snapshot by resetting
  // it on the next connect.
  if (sseState.activeMode !== null && sseState.activeMode !== currentMode) {
    if (typeof sseApiClient !== "undefined" && sseApiClient) {
      sseApiClient.lastEventId = 0;
    }
  }
  sseState.activeMode = currentMode;

  // Keep state.isStreaming consistent with the effective SSE mode so the SSE
  // error handler's fallback polling works even when the legacy
  // "isStreamingEnabled" localStorage key (removed toggle) is stale/false.
  state.isStreaming = currentMode !== 0;

  stopSseFallbackPolling();
  pollingManager.clearInterval("fallback-polling");
  if (sseState.reconnectTimer) {
    clearTimeout(sseState.reconnectTimer);
    sseState.reconnectTimer = null;
  }

  if (typeof sseApiClient !== "undefined" && sseApiClient) {
    sseApiClient.closeSSE();
    sseState.stockEventSource = null;
  }

  if (currentMode === 0) {
    $logger.info("SSE Mode 0 (Disabled). Switching to 60s background polling.");
    stopSseFallbackPolling();
    // fetchInitialStocks() aborts its predecessor. Without an in-flight
    // guard, a request slower than 60s was aborted and restarted on every
    // tick and never completed. Mirror startSseFallbackPolling().
    pollingManager.setInterval(
      "fallback-polling",
      () => {
        if (typeof document !== "undefined" && document.hidden) return;
        if (sseState.fallbackPollInFlight) return;
        sseState.fallbackPollInFlight = true;
        Promise.resolve(fetchInitialStocks())
          .catch((err) => {
            $logger.warn("[Mode0 polling] fetchInitialStocks failed:", err);
          })
          .finally(() => {
            sseState.fallbackPollInFlight = false;
          });
      },
      60000,
    );
    return;
  }

  if (
    state.stocks.us.length === 0 &&
    state.stocks.jp.length === 0 &&
    state.stocks.idx.length === 0
  ) {
    renderSkeletons();
  }

  const ticketAbortController = new AbortController();
  sseState.ticketAbortController = ticketAbortController;
  const isCurrentConnection = () =>
    sseState.connectionGeneration === connectionGeneration &&
    sseState.activeMode === currentMode &&
    !ticketAbortController.signal.aborted;

  /**
   * Mark the stream as alive again after an error/reconnect: reset the
   * reconnect state and stop the fallback polling safety net. Called on ANY
   * incoming SSE event (including custom events such as replayed
   * realtime_update frames that never reach processSseData).
   */
  const markStreamAlive = () => {
    const clientAttempt =
      typeof sseApiClient !== "undefined" && sseApiClient
        ? sseApiClient.sseReconnectAttempt
        : 0;
    if (
      sseState.reconnectAttempts > 0 ||
      clientAttempt > 0 ||
      sseState.disconnectedSince > 0 ||
      sseState.fallbackPolling
    ) {
      sseState.reconnectAttempts = 0;
      if (typeof sseApiClient !== "undefined" && sseApiClient) {
        sseApiClient.sseReconnectAttempt = 0;
      }
      sseState.disconnectedSince = 0;
      stopSseFallbackPolling();
    }
  };

  /**
   * Process incoming SSE data: update state, re-render UI.
   * @param {Object} data - Parsed SSE payload
   */
  const processSseData = (data) => {
    try {
      handleYfinanceRateLimitStatus(data.is_yfinance_rate_limited);

      // Reset reconnect state on successful message
      markStreamAlive();

      // An SSE snapshot/diff is newer than any in-flight /api/stocks GET.
      // Invalidate it before mutating state so either order of completion keeps
      // the newest quote data on screen.
      const hasIncomingStocks = Boolean(
        data.stocks &&
        (data.stocks.us?.length || 0) +
          (data.stocks.jp?.length || 0) +
          (data.stocks.idx?.length || 0) >
          0,
      );
      if (
        hasIncomingStocks &&
        typeof window.invalidatePendingInitialStocksFetch === "function"
      ) {
        window.invalidatePendingInitialStocksFetch();
      }

      // Initialize the ticker tape after the first mode-2 event.  A replay-only
      // reconnect may omit the initial snapshot's tv_ticker_tape metadata, so
      // use the manager's safe defaults temporarily and replace them if the
      // actual symbol list arrives later.
      if (currentMode === 2 && window.TradingViewManager) {
        const tapeContainer = document.getElementById(
          "tradingview-ticker-tape-container",
        );
        const hasTickerTape =
          Array.isArray(data.tv_ticker_tape) && data.tv_ticker_tape.length > 0;
        if (
          tapeContainer &&
          (tapeContainer.children.length === 0 ||
            (hasTickerTape && sseState.tickerTapeUsesFallback))
        ) {
          window.TradingViewManager.initTickerTape(
            "tradingview-ticker-tape-container",
            hasTickerTape ? data.tv_ticker_tape : undefined,
          );
          tapeContainer.classList.add("active");
          sseState.tickerTapeUsesFallback = !hasTickerTape;
        }
      }

      // Apply queued realtime deltas before any snapshot/diff (including while
      // the tab is hidden): paused rAF frames would otherwise run on return and
      // overwrite newer hidden-tab state.
      if (typeof window.flushPendingRealtimeDeltas === "function") {
        window.flushPendingRealtimeDeltas();
      }

      if (document.hidden) {
        if (data.stocks) {
          const isInitialHiddenSnapshot =
            data.stream_event === "initial_snapshot";
          const isHiddenDiff = data.stream_event === "diff";
          const { incomingData: hiddenIncomingData, removedEntries } =
            _prepareSseIncomingStocks(data.stocks, {
              isDiff: isHiddenDiff,
              isInitialSnapshot: isInitialHiddenSnapshot,
            });
          state.updateStocks(
            mergeStocksWithExistingHistory(
              hiddenIncomingData,
              state.stocks,
              isHiddenDiff,
            ),
          );
          removedEntries.forEach(({ market, symbol }) => {
            const stockKey = makeStockKey(market, symbol);
            if (typeof window.purgeStockKeyCaches === "function") {
              window.purgeStockKeyCaches(stockKey);
            } else {
              stockHashMap.delete(stockKey);
            }
          });
        }
        if (data.indices) {
          _indicesFetchGeneration++;
          state.updateIndices(data.indices);
        }
        if (data.stocks || data.indices) sseState.hiddenUpdatesPending = true;
        return;
      }

      if (data.stocks) {
        updateStocksFromSseData(data);
      }
      if (data.indices) {
        // Invalidate an in-flight /api/indices poll: its payload may have been
        // computed before this SSE update, and applying it later would regress
        // the bar and the FX rate used by the portfolio header.
        _indicesFetchGeneration++;
        updateIndicesBar(data.indices);
      }
    } catch (e) {
      $logger.error("SSE message processing error:", e);
    }
  };

  /**
   * Handle SSE connection errors with fallback polling and scheduled reconnect.
   * @param {Error} error
   */
  const handleSseError = (error) => {
    $logger.error("SSE error:", error);
    if (!state.isStreaming || currentMode === 0) return;

    if (!sseState.disconnectedSince) sseState.disconnectedSince = Date.now();

    startSseFallbackPolling();

    const now = Date.now();
    if (now - sseState.lastNotifyAt > 20000) {
      showToast(
        "⚠️ リアルタイム配信が一時切断されました。再接続を試行中です",
        "#ffcc66",
      );
      sseState.lastNotifyAt = now;
    }
  };

  const realtimeRecovery = {
    parseErrorCount: 0,
    resyncCount: 0,
    terminalized: false,
    reconnect: (attempt) => {
      if (typeof sseApiClient === "undefined" || !sseApiClient) return;
      // A full resync must not replay the malformed frames from the previous
      // cursor. The reconnect itself goes through the shared backoff scheduler
      // so the next request is delayed and jittered.
      sseApiClient.lastEventId = 0;
      sseApiClient.reconnectWithBackoff(handleSseError, attempt);
      sseState.stockEventSource = null;
      startSseFallbackPolling();
    },
    terminal: () => {
      realtimeRecovery.terminalized = true;
      sseState.realtimeTerminalized = true;
      $logger.error(
        "[connectSSE] Real-time stream disabled after repeated malformed frames",
      );
      if (typeof sseApiClient !== "undefined" && sseApiClient) {
        sseApiClient.lastEventId = 0;
        sseApiClient.closeSSE();
      }
      sseState.stockEventSource = null;
      state.isStreaming = false;
      updateSseModeSelectorUI(0);
      startSseFallbackPolling();
      showToast(
        "⚠️ リアルタイム配信を停止しました。ページを再読み込みしてください",
        "#ff7d7d",
      );
    },
  };

  const attachRealtimeListeners = (es) => {
    if (!es) return;
    es.addEventListener("realtime_update", (e) => {
      try {
        if (
          typeof sseApiClient !== "undefined" &&
          sseApiClient &&
          typeof sseApiClient.resetHeartbeat === "function"
        ) {
          sseApiClient.resetHeartbeat();
        }
        // Replayed frames after a reconnect carry realtime data; the fallback
        // polling safety net must stop as soon as the stream delivers again.
        const deltaData = JSON.parse(e.data);
        realtimeRecovery.parseErrorCount = 0;
        realtimeRecovery.resyncCount = 0;
        markStreamAlive();
        if (
          deltaData &&
          deltaData.deltas &&
          typeof window.handleRealtimeDeltas === "function"
        ) {
          const hasStateStocks =
            (state?.stocks?.us?.length || 0) +
              (state?.stocks?.jp?.length || 0) +
              (state?.stocks?.idx?.length || 0) >
            0;
          if (hasStateStocks) {
            window.invalidatePendingInitialStocksFetch?.();
          }
          window.handleRealtimeDeltas(deltaData.deltas);
        }
      } catch (err) {
        handleRealtimeParseError(err, "Realtime delta", realtimeRecovery);
      }
    });
    es.addEventListener("pts_update", (e) => {
      try {
        if (
          typeof sseApiClient !== "undefined" &&
          sseApiClient &&
          typeof sseApiClient.resetHeartbeat === "function"
        ) {
          sseApiClient.resetHeartbeat();
        }
        const ptsData = JSON.parse(e.data);
        realtimeRecovery.parseErrorCount = 0;
        realtimeRecovery.resyncCount = 0;
        markStreamAlive();
        if (
          ptsData &&
          ptsData.deltas &&
          typeof window.handlePtsDeltas === "function"
        ) {
          const hasStateStocks =
            (state?.stocks?.us?.length || 0) +
              (state?.stocks?.jp?.length || 0) +
              (state?.stocks?.idx?.length || 0) >
            0;
          if (hasStateStocks) {
            window.invalidatePendingInitialStocksFetch?.();
          }
          window.handlePtsDeltas(ptsData.deltas);
        }
      } catch (err) {
        handleRealtimeParseError(err, "PTS delta", realtimeRecovery);
      }
    });
  };

  const buildStreamUrl = async () => {
    if (!isCurrentConnection()) return null;
    let streamUrl = `/api/stocks/stream?mode=${currentMode}`;
    try {
      const ticketResponse = await csrfFetch("/api/stocks/stream/ticket", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        signal: ticketAbortController.signal,
        timeoutMs:
          typeof FAST_FETCH_TIMEOUT_MS === "number"
            ? FAST_FETCH_TIMEOUT_MS
            : 10000,
      });
      if (!isCurrentConnection()) return null;
      if (!ticketResponse.ok) {
        $logger.warn(
          `[connectSSE] Failed to obtain SSE ticket: HTTP ${ticketResponse.status}`,
        );
        return null;
      }
      const ticketData = await readJsonWithTimeout(
        ticketResponse,
        typeof FAST_FETCH_TIMEOUT_MS === "number"
          ? FAST_FETCH_TIMEOUT_MS
          : 10000,
        ticketAbortController.signal,
      );
      if (!ticketData?.ok) {
        $logger.warn(
          "[connectSSE] Ticket endpoint returned an invalid response",
        );
        return null;
      }
    } catch (e) {
      if (e?.name === "AbortError" || !isCurrentConnection()) return null;
      $logger.warn("[connectSSE] Failed to obtain SSE ticket:", e);
      return null;
    }
    // Last-Event-ID resume: the server replays any events missed during the
    // disconnect window from its sliding event log (falling back to a full
    // initial snapshot when the gap is no longer covered).
    const lastEventId =
      typeof sseApiClient !== "undefined" && sseApiClient
        ? Number(sseApiClient.lastEventId) || 0
        : 0;
    if (lastEventId > 0) {
      streamUrl += `&last_event_id=${lastEventId}`;
    }
    return isCurrentConnection() ? streamUrl : null;
  };

  const openSseWithTicket = () => {
    if (!isCurrentConnection()) return;
    const sseClient = getSseApiClient();
    if (!sseClient) return;
    // EventSource cannot send custom headers. The CSRF-protected POST sets a
    // short-lived, session-bound HttpOnly cookie which the same-origin stream
    // request sends automatically. Never copy that credential into the URL.
    //
    // url is intentionally empty: APIClient resolves it through urlProvider
    // before the first open, so a failed initial ticket request goes through
    // the shared onError/backoff path (fallback polling + retry) instead of
    // silently leaving the stream closed while state.isStreaming stays true.
    sseClient.openSSE("", processSseData, handleSseError, {
      autoReconnect: true,
      maxReconnectAttempts: 7,
      // Every reconnect needs a brand-new ticket; the old one was consumed.
      urlProvider: async () => buildStreamUrl(),
      onReconnect: (reconnectedEs) => {
        if (!isCurrentConnection()) {
          reconnectedEs.close();
          return;
        }
        sseState.stockEventSource = reconnectedEs;
        sseState.reconnectAttempts = sseClient.sseReconnectAttempt;
        attachRealtimeListeners(reconnectedEs);
      },
    });
  };

  openSseWithTicket();
}

function _sseStockList(value) {
  return Array.isArray(value) ? value : [];
}

function _prepareSseIncomingStocks(rawStocks, { isDiff, isInitialSnapshot }) {
  const stocks =
    rawStocks && typeof rawStocks === "object" && !Array.isArray(rawStocks)
      ? rawStocks
      : {};
  const removedEntries = [];
  // Only plain objects with a keyable string symbol are stock rows. A null or
  // primitive entry used to spread into a symbol-less object that then became
  // a phantom card ("undefined" symbol) in state and DOM.
  const isStockRow = (value) =>
    Boolean(value) &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    typeof value.symbol === "string" &&
    value.symbol.trim() !== "";
  if (isDiff) {
    ["us", "jp", "idx"].forEach((market) => {
      _sseStockList(stocks[market]).forEach((s) => {
        if (isStockRow(s) && s._removed) {
          removedEntries.push({ market, symbol: s.symbol });
        }
      });
    });
  }
  // Copy only markets that actually arrive as arrays: a malformed frame must
  // not throw (which would drop the whole event) and a missing market must
  // keep the existing list instead of being replaced with [].
  const incomingData = {};
  ["us", "jp", "idx"].forEach((market) => {
    if (!Array.isArray(stocks[market])) return;
    incomingData[market] = stocks[market].filter(isStockRow).map((s) => ({
      ...s,
      market,
      __live_update: !isInitialSnapshot,
    }));
  });
  return { incomingData, removedEntries };
}

/**
 * Update stock cards from SSE data payload (differential update for performance).
 * @param {Object} data - SSE payload with stocks.us, stocks.jp, stocks.idx
 */
function updateStocksFromSseData(data) {
  if (!data) return;
  const isInitialSnapshot = data.stream_event === "initial_snapshot";
  const isDiff = data.stream_event === "diff";
  const stocks = data.stocks || {};
  const { incomingData, removedEntries } = _prepareSseIncomingStocks(stocks, {
    isDiff,
    isInitialSnapshot,
  });
  const nextData = mergeStocksWithExistingHistory(
    incomingData,
    state.stocks,
    isDiff,
  );

  const hasSkeleton = document.querySelector(".skeleton-card") !== null;
  const hasAnyCards = document.querySelectorAll(".stock-wrapper").length > 0;
  const incomingCount =
    nextData.us.length + nextData.jp.length + nextData.idx.length;

  state.updateStocks(nextData);

  // 削除された銘柄の DOM カードを破棄（renderStocks のクリーンアップと同等）
  removedEntries.forEach(({ market, symbol }) => {
    const stockKey = makeStockKey(market, symbol);
    // Single owner for every per-stockKey cache (hash/timestamps/details
    // Maps + the ai_prev_* localStorage entry) so a removed symbol leaves
    // no residue in long sessions.
    if (typeof window.purgeStockKeyCaches === "function") {
      window.purgeStockKeyCaches(stockKey);
    } else {
      stockHashMap.delete(stockKey);
    }
    findAllWrappersByStockKey(stockKey).forEach((wrapper) => {
      if (typeof window._teardownStockWrapper === "function") {
        window._teardownStockWrapper(wrapper, {
          purgeCaches: false,
          removeNode: true,
        });
        return;
      }
      // 詳細ドロワーに内容を貸し出しているカードは先にドロワーを閉じる
      // (renderStocks のクリーンアップと同一パターン。閉じないまま削除すると
      // detached ノードを参照したドロワーが開き続ける)
      if (
        typeof currentDrawerActiveWrapper !== "undefined" &&
        currentDrawerActiveWrapper === wrapper &&
        typeof closeStockDetailDrawer === "function"
      ) {
        closeStockDetailDrawer();
      }
      wrapper._chartAbortController?.abort();
      wrapper._chartAbortController = null;
      wrapper.__detailsReqController?.abort();
      wrapper.__detailsReqController = null;
      wrapper.__aiTechnicalLinesController?.abort();
      wrapper.__aiTechnicalLinesController = null;
      wrapper.__chatAbortController?.abort();
      wrapper.__chatAbortController = null;
      wrapper.__pendingSparklineData = null;
      const priceEl = wrapper.querySelector?.(".compact-price");
      if (priceEl) {
        if (priceEl.__updateTimer) {
          clearTimeout(priceEl.__updateTimer);
          priceEl.__updateTimer = null;
        }
        if (priceEl.__flashCleanupTimer) {
          clearTimeout(priceEl.__flashCleanupTimer);
          priceEl.__flashCleanupTimer = null;
        }
        if (
          priceEl.__flashRafId &&
          typeof cancelAnimationFrame === "function"
        ) {
          cancelAnimationFrame(priceEl.__flashRafId);
          priceEl.__flashRafId = null;
        }
      }
      wrapper
        .querySelectorAll("canvas")
        .forEach((canvas) => destroyChart(canvas));
      if (cardIntersectionObserver) {
        cardIntersectionObserver.unobserve(wrapper);
      }
      unregisterWrapper(stockKey, wrapper);
      wrapper.remove();
    });
  });

  // Handle empty initial payload: keep skeleton display
  if (incomingCount === 0 && hasSkeleton && !hasAnyCards) {
    if (
      sseState.skeletonShownAt &&
      Date.now() - sseState.skeletonShownAt > INITIAL_SKELETON_MAX_WAIT_MS
    ) {
      renderInitialLoadingTimeoutState();
      sseState.skeletonShownAt = 0;
    }
    return;
  }
  if (incomingCount > 0) {
    sseState.skeletonShownAt = 0;
  }

  const shouldFullRender = hasSkeleton || !hasAnyCards;

  // Per-market reconciliation. The old decision used document-global flags:
  // if *any* card existed, a new symbol in a diff (added in another tab) had
  // no wrapper and was never created; a symbol removed while the tab was
  // hidden kept its stale card. Compare each market's state keys with its
  // container and fall back to the full reconciling render only for markets
  // that actually diverged.
  const marketsToReconcile = [];
  if (!shouldFullRender) {
    ["us", "jp", "idx"].forEach((market) => {
      const container = document.getElementById(`${market}-stocks`);
      if (!container) return;
      const stateKeys = new Set(
        (state.stocks[market] || []).map((stock) =>
          makeStockKey(market, stock.symbol),
        ),
      );
      const domKeys = new Set(
        Array.from(container.querySelectorAll(".stock-wrapper"))
          .map((wrapper) => wrapper.dataset.stockKey)
          .filter(Boolean),
      );
      if (stateKeys.size !== domKeys.size) {
        marketsToReconcile.push(market);
        return;
      }
      if (
        stateKeys.size === 0 &&
        typeof container.querySelector === "function" &&
        !container.querySelector(".market-empty-state")
      ) {
        marketsToReconcile.push(market);
        return;
      }
      for (const key of stateKeys) {
        if (!domKeys.has(key)) {
          marketsToReconcile.push(market);
          return;
        }
      }
    });
  }

  const diffUpdateMarket = (market) => {
    (state.stocks[market] || []).forEach((stock) => {
      const stockKey = makeStockKey(market, stock.symbol);
      const lastTs = stockHashMap.get(stockKey);
      // 差分ゲートは ui.js の描画ハッシュと同じ組成(utils.js の
      // stockUpdateSignature)を使う。snapshot_ts_ms だけに頼ると、
      // そのフィールドを含まないリアルタイム delta フレームで
      // volume/high/low/pts_price の変化を取りこぼす。
      const currentTs = stockUpdateSignature(stock);
      if (lastTs === currentTs) return;
      stockHashMap.set(stockKey, currentTs);
      findAllWrappersByStockKey(stockKey).forEach((wrapper) =>
        updateExistingCard(wrapper, stock),
      );
    });
  };

  if (shouldFullRender) {
    renderStocks("us", state.stocks.us);
    renderStocks("jp", state.stocks.jp);
    renderStocks("idx", state.stocks.idx);
  } else if (marketsToReconcile.length > 0) {
    const reconcileSet = new Set(marketsToReconcile);
    marketsToReconcile.forEach((market) =>
      renderStocks(market, state.stocks[market]),
    );
    ["us", "jp", "idx"].forEach((market) => {
      if (!reconcileSet.has(market)) diffUpdateMarket(market);
    });
  } else {
    // Differential update: only update changed cards
    ["us", "jp", "idx"].forEach(diffUpdateMarket);
  }

  const activeTab = document.querySelector(".tab.active")?.id;
  if (activeTab === "tab-portfolio") debouncedRenderPortfolio();
}

let _loadIndicesInterval = null;
let _indicesFetchGeneration = 0;

/**
 * Invalidate any in-flight /api/indices poll after a fresher indices snapshot
 * has already been applied (e.g. from fetchInitialStocks).
 */
function advanceIndicesFetchGeneration() {
  _indicesFetchGeneration++;
}

async function loadIndicesLoop() {
  stopLoadIndicesLoop();
  const fetchIndices = async () => {
    if (typeof document !== "undefined" && document.hidden) return;
    // FE-01 contract (same as startSseFallbackPolling): skip the tick while the
    // previous /api/indices request is still in flight instead of aborting it.
    // Aborting cancelled a response slower than the 30s interval and the
    // already-advanced generation silently discarded it, so the index bar and
    // FX rate never updated while the server stayed slow. stopLoadIndicesLoop()
    // still aborts on teardown / generation invalidation.
    if (loadIndicesLoop._abortController) return;
    const controller =
      typeof AbortController === "function" ? new AbortController() : null;
    loadIndicesLoop._abortController = controller;
    const generation = ++_indicesFetchGeneration;
    try {
      const fetchOpts = controller ? { signal: controller.signal } : {};
      const { data } = await apiFetch("/api/indices", fetchOpts, {
        showToast: false,
      });
      // A response slower than the 30s interval can resolve after a newer
      // tick. Only the newest request may publish, otherwise an older index
      // payload (and its FX rate) regresses the bar.
      if (generation !== _indicesFetchGeneration) return;
      if (data && !data.fetching) {
        updateIndicesBar(data);
      }
    } catch (e) {
      if (e?.name === "AbortError") return;
      if (generation === _indicesFetchGeneration) {
        $logger.warn("Index fetch error:", e);
      }
    } finally {
      if (loadIndicesLoop._abortController === controller) {
        loadIndicesLoop._abortController = null;
      }
    }
  };
  fetchIndices();
  _loadIndicesInterval = setInterval(fetchIndices, 30000);
}

function stopLoadIndicesLoop() {
  _indicesFetchGeneration++;
  if (loadIndicesLoop._abortController) {
    loadIndicesLoop._abortController.abort();
    loadIndicesLoop._abortController = null;
  }
  if (_loadIndicesInterval) {
    clearInterval(_loadIndicesInterval);
    _loadIndicesInterval = null;
  }
}

// Declare shared AbortControllers before lifecycle listeners so handlers never
// hit a temporal dead zone during early unload/pagehide events.
let activeSearchController = null;
let bulkAnalyzeAbortController = null;
let activeNewsRequestController = null;
let activeAnalyzeAbortController = null;
const activeSendChatControllers = new Set();

function abortActiveSearch() {
  if (activeSearchController) {
    activeSearchController.abort();
    activeSearchController = null;
  }
}

if (typeof window !== "undefined") {
  window.abortActiveSearch = abortActiveSearch;
}

const cleanupApiLifecycleResources = () => {
  stopLoadIndicesLoop();
  stopSseFallbackPolling();
  if (typeof sseState !== "undefined" && sseState) {
    if (sseState.ticketAbortController) {
      sseState.ticketAbortController.abort();
      sseState.ticketAbortController = null;
    }
    if (sseState.reconnectTimer) {
      clearTimeout(sseState.reconnectTimer);
      sseState.reconnectTimer = null;
    }
    sseState.stockEventSource = null;
  }
  if (typeof sseApiClient !== "undefined" && sseApiClient) {
    if (typeof sseApiClient.destroy === "function") {
      sseApiClient.destroy();
    } else if (typeof sseApiClient.closeSSE === "function") {
      sseApiClient.closeSSE();
    }
    if (typeof _clearSseApiClient === "function") {
      _clearSseApiClient();
    }
  }
  if (
    typeof pollingManager !== "undefined" &&
    pollingManager &&
    typeof pollingManager.clearAll === "function"
  ) {
    pollingManager.clearAll();
  }
  abortActiveSearch();
  if (activeNewsRequestController) {
    activeNewsRequestController.abort();
    activeNewsRequestController = null;
  }
  if (activeAnalyzeAbortController) {
    activeAnalyzeAbortController.abort();
    activeAnalyzeAbortController = null;
  }
  if (bulkAnalyzeAbortController) {
    bulkAnalyzeAbortController.abort();
    bulkAnalyzeAbortController = null;
  }
  if (
    typeof bulkAnalyzeFavorites === "function" &&
    bulkAnalyzeFavorites._progressHideTimer
  ) {
    clearTimeout(bulkAnalyzeFavorites._progressHideTimer);
    bulkAnalyzeFavorites._progressHideTimer = null;
  }
  for (const controller of activeSendChatControllers) {
    controller.abort();
  }
  activeSendChatControllers.clear();
};

if (
  typeof window !== "undefined" &&
  typeof window.addEventListener === "function"
) {
  window.addEventListener("beforeunload", cleanupApiLifecycleResources);
  window.addEventListener("pagehide", cleanupApiLifecycleResources);
  window.addEventListener("pageshow", (event) => {
    if (!event?.persisted) return;
    if (
      typeof state === "undefined" ||
      typeof document === "undefined" ||
      !document.getElementById("us-stocks")
    ) {
      return;
    }
    if (typeof loadIndicesLoop === "function") {
      loadIndicesLoop();
    }
    if (typeof fetchInitialStocks === "function") {
      void fetchInitialStocks();
    }
    if (typeof loadPortfolioSnapshot === "function") {
      void loadPortfolioSnapshot();
    }
    if (typeof connectSSE === "function") {
      connectSSE();
    }
  });
}

// #endregion SSE & Real-time Integration

// =============================================
// News & Trends — Extracted Helper Functions
// =============================================

function _normalizeNewsSectionContent(raw, sectionKey) {
  let text = String(raw || "").trim();
  if (!text) return "";
  text = text
    .replace(/^```[a-zA-Z0-9_-]*\s*\n?/, "")
    .replace(/\n?```$/, "")
    .trim();

  try {
    const parsed = JSON.parse(text);
    if (
      parsed &&
      typeof parsed === "object" &&
      !Array.isArray(parsed) &&
      sectionKey in parsed
    ) {
      return parsed[sectionKey];
    }
    return parsed;
  } catch (_) {
    return text;
  }
}

function _isMetadataLine(line) {
  return /^(?:source|date|url)\s*:/i.test(String(line || "").trim());
}

function _isNoiseLine(line) {
  const s = String(line || "").trim();
  if (!s) return true;
  const lower = s.toLowerCase();
  if (_isMetadataLine(s)) return true;
  if (lower.startsWith("http://") || lower.startsWith("https://")) return true;
  if (lower.includes("news.google.com/rss/articles")) return true;
  if (/<[^>]+>/.test(s)) return true;
  if (/(?:<a\s|<li|<ol|<ul)/i.test(s)) return true;
  return false;
}

function _flattenStructuredItem(item) {
  if (item == null) return "";
  if (typeof item === "string") return item.trim();
  if (typeof item === "number" || typeof item === "boolean")
    return String(item);
  if (Array.isArray(item)) {
    return item.map(_flattenStructuredItem).filter(Boolean).join(" / ");
  }
  if (typeof item === "object") {
    const topic = String(item.topic || item.title || "").trim();
    const summary = String(item.summary || item.description || "").trim();
    const impact =
      item.market_impact && typeof item.market_impact === "object"
        ? Object.entries(item.market_impact)
            .map(([k, v]) => `${k}: ${String(v || "").trim()}`)
            .filter((x) => x && !x.endsWith(": "))
            .join(" | ")
        : "";
    const parts = [topic, summary, impact].filter(Boolean);
    if (parts.length) return parts.join(" - ");
    return Object.entries(item)
      .map(([k, v]) => `${k}: ${String(v || "").trim()}`)
      .filter((x) => x && !x.endsWith(": "))
      .join(" | ");
  }
  return "";
}

function _parseNewsItems(raw) {
  if (Array.isArray(raw)) {
    return raw
      .map(_flattenStructuredItem)
      .filter(Boolean)
      .filter((x) => !_isNoiseLine(x));
  }
  if (raw && typeof raw === "object") {
    const values = Object.values(raw)
      .map(_flattenStructuredItem)
      .filter(Boolean)
      .filter((x) => !_isNoiseLine(x));
    if (values.length) return values;
    return [];
  }

  let text = String(raw || "").trim();
  if (!text) return [];

  text = text
    .replace(/^```[a-zA-Z0-9_-]*\s*\n?/, "")
    .replace(/\n?```$/, "")
    .trim();

  if (!text) return [];

  try {
    const parsed = JSON.parse(text);
    if (Array.isArray(parsed)) {
      return parsed
        .map(_flattenStructuredItem)
        .filter(Boolean)
        .filter((x) => !_isNoiseLine(x));
    }
    if (parsed && typeof parsed === "object") {
      const values = Object.values(parsed)
        .map(_flattenStructuredItem)
        .filter(Boolean)
        .filter((x) => !_isNoiseLine(x));
      if (values.length) return values;
    }
  } catch (_) {}

  if (text.startsWith("[") && text.endsWith("]")) {
    const inner = text.slice(1, -1).trim();
    const split = inner
      .split(/'\s*,\s*'|"\s*,\s*"|」\s*,\s*「/g)
      .map((x) => x.replace(/^['"「\s]+|['"」\s]+$/g, "").trim())
      .filter(Boolean)
      .filter((x) => !_isNoiseLine(x));
    if (split.length > 1) return split;
    text = inner.replace(/^['"「\s]+|['"」\s]+$/g, "").trim();
  }

  const lines = text
    .split(/\n+|\s*[•▪]\s*/g)
    .map((x) => x.replace(/^[-*]\s+|^\d+[.)]\s+/, "").trim())
    .map((x) => x.replace(/^\[\d+\]\s*/, "").trim())
    .map((x) => x.replace(/^summary\s*:\s*/i, "").trim())
    .map((x) =>
      x
        .replace(
          /^"(?:topic|summary|details|market_impact|title|description)"\s*:\s*/,
          "",
        )
        .trim(),
    )
    .map((x) => x.replace(/^"|"$/g, "").trim())
    .filter((x) => !_isNoiseLine(x))
    .filter((x) => !/^[[{}\]]$/.test(x))
    .filter(Boolean);
  if (lines.length) return lines;

  if (
    /^[\s[{]/.test(text) ||
    /"(?:us|jp|trends|topic|summary|details|market_impact)"\s*:/.test(text)
  ) {
    return [];
  }
  return _isNoiseLine(text) ? [] : [text];
}

function _ensureMinimumNewsLines(items, _minLines = 5) {
  const normalized = [];
  const seen = new Set();
  items.forEach((line) => {
    const s = String(line || "").trim();
    if (!s) return;
    if (/(?:<a\s|<li|<ol|<ul|<[^>]+>)/i.test(s)) return;
    if (/^https?:\/\//i.test(s) || /news\.google\.com\/rss\/articles/i.test(s))
      return;
    if (/^(?:source|date|url)\s*:/i.test(s)) return;
    if (seen.has(s)) return;
    seen.add(s);
    normalized.push(s);
  });
  return normalized;
}

function _renderNewsContent(el, content, sectionKey) {
  if (!el) return;
  const normalizedContent = _normalizeNewsSectionContent(content, sectionKey);
  const parsedItems = _parseNewsItems(normalizedContent);
  const items = _ensureMinimumNewsLines(parsedItems, 5).slice(0, 12);
  if (!items.length) {
    el.textContent = "情報を取得できませんでした";
    return { displayCount: 0, parsedCount: parsedItems.length };
  }
  if (items.length === 1) {
    el.textContent = items[0];
    return { displayCount: 1, parsedCount: parsedItems.length };
  }
  const fragment = document.createDocumentFragment();
  items.forEach((item) => {
    const lineDiv = document.createElement("div");
    lineDiv.className = "news-line";

    const bulletSpan = document.createElement("span");
    bulletSpan.className = "news-bullet";
    bulletSpan.textContent = "•";

    const textSpan = document.createElement("span");
    textSpan.textContent = item;

    lineDiv.appendChild(bulletSpan);
    lineDiv.appendChild(textSpan);
    fragment.appendChild(lineDiv);
  });
  el.textContent = "";
  el.appendChild(fragment);
  return { displayCount: items.length, parsedCount: parsedItems.length };
}

function _getStatusBadge(status) {
  const badges = {
    success: "✓",
    empty: "◉",
    error: "✗",
    timeout: "⏱",
    pending: "⏳",
    unknown: "?",
  };
  const colors = {
    success: "#27ae60",
    empty: "#f39c12",
    error: "#e74c3c",
    timeout: "#E67E22",
    pending: "#95a5a6",
    unknown: "#95a5a6",
  };
  return { badge: badges[status] || "?", color: colors[status] || "#666" };
}

function _buildNewsMetaStatsEl(
  newsMetaStatsEl,
  usStats,
  jpStats,
  trStats,
  usStatus,
  jpStatus,
  trendsStatus,
  data,
) {
  if (!newsMetaStatsEl) return;
  const _tagCount = Array.isArray(data.trending_raw)
    ? data.trending_raw.length
    : 0;
  const timestamp =
    data.us?.timestamp || data.jp?.timestamp || data.trends?.timestamp || "";
  let timeLabel = "--:--";
  if (timestamp) {
    const d = new Date(timestamp);
    if (!Number.isNaN(d.getTime())) {
      timeLabel = d.toLocaleTimeString("ja-JP", {
        hour: "2-digit",
        minute: "2-digit",
      });
    }
  }
  newsMetaStatsEl.textContent = "";
  const outerSpan = document.createElement("span");
  outerSpan.style.cssText = "display:inline-flex;gap:8px;align-items:center;";

  const countSpan = document.createElement("span");
  countSpan.textContent = `表示 US:${usStats.displayCount}件 JP:${jpStats.displayCount}件 TR:${trStats.displayCount}件`;
  outerSpan.appendChild(countSpan);

  const badgeSpan = document.createElement("span");
  badgeSpan.style.cssText = "border-left:1px solid #ddd;padding-left:8px;";
  const usBadge = document.createElement("span");
  usBadge.style.cssText = `color:${usStatus.color};font-weight:bold;`;
  usBadge.textContent = `US${usStatus.badge}`;
  const jpBadge = document.createElement("span");
  jpBadge.style.cssText = `color:${jpStatus.color};font-weight:bold;`;
  jpBadge.textContent = `JP${jpStatus.badge}`;
  const trBadge = document.createElement("span");
  trBadge.style.cssText = `color:${trendsStatus.color};font-weight:bold;`;
  trBadge.textContent = `TR${trendsStatus.badge}`;
  badgeSpan.appendChild(usBadge);
  badgeSpan.appendChild(document.createTextNode(" "));
  badgeSpan.appendChild(jpBadge);
  badgeSpan.appendChild(document.createTextNode(" "));
  badgeSpan.appendChild(trBadge);
  outerSpan.appendChild(badgeSpan);

  const timeSpan = document.createElement("span");
  timeSpan.style.cssText = "border-left:1px solid #ddd;padding-left:8px;";
  timeSpan.textContent = `更新: ${timeLabel}`;
  outerSpan.appendChild(timeSpan);

  newsMetaStatsEl.appendChild(outerSpan);
}

// #region News & Trends
function abortableSleep(ms, signal) {
  if (signal?.aborted) {
    const err = new Error("Aborted");
    err.name = "AbortError";
    return Promise.reject(err);
  }
  return new Promise((resolve, reject) => {
    let timer = null;
    const onAbort = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    };
    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }
    timer = setTimeout(() => {
      timer = null;
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
  });
}

async function loadNews(forceRefresh = false) {
  if (state.isLoadingNews || !HAS_MISTRAL_API_KEY) {
    if (!HAS_MISTRAL_API_KEY) showToast("❌ APIキーが未設定です", "#ff7d7d");
    return;
  }
  const usBox = DOM.get("news-us");
  const jpBox = DOM.get("news-jp");
  const trendsBox = DOM.get("news-trends");
  const refreshBtn = DOM.get("newsRefreshBtn");
  const newsMetaStatsEl = DOM.get("news-meta-stats");
  const newsUrl = forceRefresh ? "/api/news?force=true" : "/api/news";

  state.isLoadingNews = true;
  setButtonLoading(refreshBtn, "検索中...");
  usBox?.classList.remove("show");
  jpBox?.classList.remove("show");
  trendsBox?.classList.remove("show");
  if (usBox) usBox.textContent = "最新情報を検索・分析中...";
  if (jpBox) jpBox.textContent = "最新情報を検索・分析中...";
  if (trendsBox) trendsBox.textContent = "最新情報を検索・分析中...";
  if (newsMetaStatsEl) newsMetaStatsEl.textContent = "表示件数: 取得中...";

  let timeoutId = null;
  let timedOut = false;
  let newsRequestController = null;
  try {
    const headers = {
      "Content-Type": "application/json",
    };
    // FE-02: one token for the whole job so the server's polling-skip can
    // recognise the retries instead of counting each one against the quota.
    const newsRequestToken = createRequestToken();

    newsRequestController = new AbortController();
    if (typeof activeNewsRequestController !== "undefined") {
      activeNewsRequestController = newsRequestController;
    }
    timeoutId = setTimeout(() => {
      timedOut = true;
      newsRequestController.abort();
    }, CONSTANTS.TIMEOUT.NEWS_REQUEST);

    const { data } = await apiFetch(
      newsUrl,
      {
        method: "POST",
        headers,
        body: JSON.stringify({ request_token: newsRequestToken }),
        signal: newsRequestController.signal,
      },
      { showToast: false },
    );

    // apiFetch は !response.ok で既に throw するため、ここでの res.ok 再チェックは不要。
    // タイムアウト timer は fetching ポーリング全体をカバーするため、ここでは解除しない。

    // data は apiFetch が既にパース済み（{response, data} の data）。
    // バックグラウンドで生成中の場合は fetching:true が返る。
    // クライアント側でバックオフ付き再試行し、完了後に描画する。
    if (data && data.fetching) {
      const maxAttempts = 30; // 最大約120〜150秒待機（推論モデル・混雑時対応）
      let attempt = 0;
      let finished = false;
      while (attempt < maxAttempts) {
        attempt += 1;
        const backoff = Math.min(1000 + attempt * 200, 3000);
        await abortableSleep(backoff, newsRequestController.signal);
        // 初回リクエストと同じ AbortController の signal を引き継ぐことで、
        // NEWS_REQUEST タイムアウトがポーリング全体をカバーする(signal なしの
        // ループはユーザーが中断できない最長2〜3分の固まりになっていた)。
        const poll = await apiFetch(
          newsUrl,
          {
            method: "POST",
            headers,
            body: JSON.stringify({ request_token: newsRequestToken }),
            signal: newsRequestController.signal,
          },
          { showToast: false },
        );
        const pollData = poll.data;
        if (pollData && !pollData.fetching) {
          delete data.fetching;
          Object.assign(data, pollData);
          finished = true;
          break;
        }
        if (pollData && pollData.fetching) {
          const progressMsg = pollData.message || "ニュース要約を生成中...";
          const elapsedSec = pollData.elapsed_sec
            ? ` (${pollData.elapsed_sec}秒経過)`
            : "";
          setButtonLoading(refreshBtn, `${progressMsg}${elapsedSec}`);
          if (newsMetaStatsEl) {
            newsMetaStatsEl.textContent = `${progressMsg}${elapsedSec}`;
          }
        }
      }
      if (!finished) {
        throw new Error(
          "ニュース要約の生成がタイムアウトしました。サーバーの負荷状況を確認して再試行してください。",
        );
      }
    }

    if (timeoutId) {
      clearTimeout(timeoutId);
      timeoutId = null;
    }

    if (data.error) {
      throw new APIError(
        400,
        data.error_code || 9999,
        data.error,
        data.details,
      );
    }

    const retrieveStatus = data.retrieve_status || {
      us: data.us?.status || "success",
      jp: data.jp?.status || "success",
      trends: data.trends?.status || "success",
    };

    const usStatus = _getStatusBadge(retrieveStatus.us);
    const jpStatus = _getStatusBadge(retrieveStatus.jp);
    const trendsStatus = _getStatusBadge(retrieveStatus.trends);

    const usStats = _renderNewsContent(usBox, data.us?.content, "us") || {
      displayCount: 0,
      parsedCount: 0,
    };
    const jpStats = _renderNewsContent(jpBox, data.jp?.content, "jp") || {
      displayCount: 0,
      parsedCount: 0,
    };
    const trStats = _renderNewsContent(
      trendsBox,
      data.trends?.content,
      "trends",
    ) || {
      displayCount: 0,
      parsedCount: 0,
    };

    // トレンドバッジの同期更新
    if (data.trending_raw && Array.isArray(data.trending_raw)) {
      renderTrendingBadges(data.trending_raw);
    }

    _buildNewsMetaStatsEl(
      newsMetaStatsEl,
      usStats,
      jpStats,
      trStats,
      usStatus,
      jpStatus,
      trendsStatus,
      data,
    );

    requestAnimationFrame(() => {
      usBox?.classList.add("show");
      jpBox?.classList.add("show");
      trendsBox?.classList.add("show");
    });
  } catch (e) {
    if (newsRequestController?.signal?.aborted && !timedOut) {
      return;
    }
    $logger.error("News error:", e);
    const isTimeout =
      timedOut || e?.name === "AbortError" || e?.name === "TimeoutError";
    const message = isTimeout
      ? "ニュース取得がタイムアウトしました。一部の情報が表示されない可能性があります。"
      : `ニュース取得エラー: ${e.message}`;
    $logger.warn(message);

    if (newsMetaStatsEl) {
      newsMetaStatsEl.textContent = "";
      if (isTimeout) {
        const loadingPlaceholder = "最新情報を検索・分析中...";
        const hasPartial = [usBox, jpBox, trendsBox].some(
          (box) =>
            box &&
            box.textContent?.trim() &&
            box.textContent.trim() !== loadingPlaceholder,
        );
        const timeoutSpan = document.createElement("span");
        timeoutSpan.style.cssText = "color:#E67E22;font-weight:bold;";
        timeoutSpan.textContent = hasPartial
          ? "⏱ タイムアウト: 部分結果を表示しています"
          : "⏱ タイムアウト: 更新ボタンで再試行してください";
        newsMetaStatsEl.appendChild(timeoutSpan);
      } else {
        newsMetaStatsEl.textContent = "表示件数: 取得失敗";
      }
    }

    if (!isTimeout) {
      showToast(message, "#ff7d7d");
      if (usBox) {
        usBox.textContent = `エラー: ${e.message}`;
        usBox.classList.add("show");
      }
      if (jpBox) {
        jpBox.textContent = "情報取得失敗";
        jpBox.classList.add("show");
      }
      if (trendsBox) {
        trendsBox.textContent = "情報取得失敗";
        trendsBox.classList.add("show");
      }
    } else {
      const loadingPlaceholder = "最新情報を検索・分析中...";
      const timeoutPlaceholder =
        "タイムアウトしました。更新ボタンで再試行してください。";
      [usBox, jpBox, trendsBox].forEach((box) => {
        if (!box) return;
        if (
          !box.textContent?.trim() ||
          box.textContent.trim() === loadingPlaceholder
        ) {
          box.textContent = timeoutPlaceholder;
        }
      });
      requestAnimationFrame(() => {
        usBox?.classList.add("show");
        jpBox?.classList.add("show");
        trendsBox?.classList.add("show");
      });
    }
  } finally {
    if (
      typeof activeNewsRequestController !== "undefined" &&
      newsRequestController &&
      activeNewsRequestController === newsRequestController
    ) {
      activeNewsRequestController = null;
    }
    if (timeoutId) {
      // No later statement reads this local — clearing alone is enough.
      clearTimeout(timeoutId);
    }
    state.isLoadingNews = false;
    resetButton(refreshBtn);
  }
}

const forceRefreshNews = async () => {
  if (!state.isLoadingNews) await loadNews(true);
};

async function searchStocks() {
  const input = document.getElementById("searchInput");
  const q = input?.value.trim();
  const box = document.getElementById("search-results");
  const list = document.getElementById("search-results-list");

  input?.setAttribute("aria-expanded", "false");
  input?.dispatchEvent(new CustomEvent("searchresultschange"));
  if (!q || q.length < 2) {
    showToast("⚠️ 検索ワードは2文字以上入力してください", "#ffcc66");
    return;
  }
  if (box) box.style.display = "block";
  if (list) {
    list.textContent = "";
    list.appendChild(createEl("div", "no-results", "検索中..."));
  }
  activeSearchController?.abort();
  const controller = new AbortController();
  activeSearchController = controller;
  try {
    const { data } = await apiFetch(
      `/api/search?q=${encodeURIComponent(q)}`,
      {
        signal: controller.signal,
        timeoutMs: CONSTANTS.TIMEOUT.SEARCH,
      },
      { showToast: false },
    );
    if (activeSearchController !== controller) return;
    if (data.error) {
      if (list) {
        list.textContent = "";
        const errorDetail = data.details?.reason || data.message || data.error;
        list.appendChild(
          createEl("div", "no-results", `エラー: ${errorDetail}`),
        );
      }
      input?.setAttribute("aria-expanded", "false");
      return;
    }
    if (!data.results?.length) {
      if (list) {
        list.textContent = "";
        list.appendChild(
          createEl("div", "no-results", "該当する銘柄が見つかりませんでした。"),
        );
      }
      input?.setAttribute("aria-expanded", "false");
      return;
    }
    if (list) list.textContent = "";
    data.results.forEach((item, index) => {
      // L-8: Backend no longer provides a hardcoded fallback string.
      const displayName = item.name || "名称不明";
      const row = document.createElement("div");
      row.className = "search-result-item";
      row.id = `search-result-option-${index}`;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", "false");
      row.tabIndex = -1;
      row.setAttribute(
        "aria-label",
        `${item.symbol || ""} ${displayName}をウォッチリストに追加`,
      );

      const label = document.createElement("span");
      label.textContent = `${item.symbol || ""} - ${displayName}`;
      row.appendChild(label);

      const exchange = document.createElement("span");
      exchange.textContent = item.exchange || "";
      row.appendChild(exchange);

      row.addEventListener("click", () =>
        addStockPrompt(item.symbol, displayName),
      );
      list?.appendChild(row);
    });
    input?.setAttribute("aria-expanded", "true");
    input?.dispatchEvent(new CustomEvent("searchresultschange"));
  } catch (err) {
    if (activeSearchController !== controller) return;
    if (err.name === "AbortError") return;
    $logger.error("Search error:", err);
    if (list) {
      list.textContent = "";
      const errText =
        err.type === APIErrorType.TIMEOUT
          ? "検索がタイムアウトしました。しばらくしてから再試行してください。"
          : `検索エラーが発生しました: ${err.message || ""}`;
      list.appendChild(createEl("div", "no-results", errText));
    }
    input?.setAttribute("aria-expanded", "false");
  } finally {
    if (activeSearchController === controller) activeSearchController = null;
  }
}

function inferMarketFromSymbol(symbol, currentTab) {
  const s = String(symbol ?? "")
    .trim()
    .toUpperCase();
  if (/^\d{3}[0-9A-Z]$/.test(s) || s.endsWith(".T")) return "jp";
  if (s.startsWith("^")) return "idx";
  // Indices/ETFs are an explicit user choice: any ticker is valid there.
  if (currentTab === "idx") return "idx";
  // A plain alphabetic ticker (AAPL, BRK.B, ...) is never a JP securities
  // code, so the JP tab must not turn it into a JP watchlist entry. Such an
  // entry would be valued in JPY and its holdings could never be set.
  if (/^[A-Z]/.test(s)) return "us";
  if (currentTab === "jp" || currentTab === "us") return currentTab;
  return "us";
}

function addStockPrompt(symbol, name) {
  let activeTab = document.querySelector(".tab.active")?.id.replace("tab-", "");
  // ポートフォリオタブは市場ではないので、デフォルトで "us" を使う
  if (!activeTab || activeTab === "portfolio") activeTab = "us";
  const targetMarket = inferMarketFromSymbol(symbol, activeTab);
  const marketNames = { us: "米国", jp: "日本", idx: "インデックス/ETF" };
  const normalizedSymbol = normalizeSymbolForMarketClient(symbol, targetMarket);
  const normalizeNote =
    normalizedSymbol !==
    String(symbol || "")
      .trim()
      .toUpperCase()
      ? `\n\n※ 日本株コードとして ${normalizedSymbol} で登録します。`
      : "";
  if (
    confirm(
      `${symbol}（${name}）を${marketNames[targetMarket] || targetMarket}タブに追加しますか？${normalizeNote}`,
    )
  ) {
    addStock(symbol, name, targetMarket);
  }
}

const normalizeSymbolForMarketClient = (symbol, market) => {
  const s = String(symbol ?? "")
    .trim()
    .toUpperCase();
  // JP securities codes are 4 characters (7203, 130A, ...); normalize both
  // forms client-side so the optimistic UI/toast matches the symbol the
  // backend persists.
  if (market === "jp" && /^\d{3}[0-9A-Z]$/.test(s)) return `${s}.T`;
  return s;
};

const pendingAddSymbols = new Set();

async function addStock(symbol, name, market) {
  const normalizedSymbol = normalizeSymbolForMarketClient(symbol, market);
  const addKey = `${String(market || "").toLowerCase()}:${normalizedSymbol}`;
  if (pendingAddSymbols.has(addKey)) return;
  pendingAddSymbols.add(addKey);
  try {
    if (
      normalizedSymbol !==
      String(symbol || "")
        .trim()
        .toUpperCase()
    ) {
      showToast(
        `ℹ️ 日本株コードを ${normalizedSymbol} に補正して登録します`,
        "#6bb6ff",
      );
    }

    const { data } = await apiFetch(
      "/api/stocks/add",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol: normalizedSymbol, name, market }),
      },
      { showToast: false },
    );
    if (data?.error) {
      const errorDetail =
        data.details?.reason || data.message || data.error || "不明なエラー";
      if (String(errorDetail).includes("既に追加済み")) {
        showToast(`⚠️ ${normalizedSymbol} は既に追加されています`, "#ffb86c");
      } else {
        showToast(`❌ 追加エラー: ${errorDetail}`, "#ff7d7d");
      }
      return;
    }
    const marketNames = { us: "米国", jp: "日本", idx: "インデックス/ETF" };
    showToast(
      `✅ ${normalizedSymbol} を ${marketNames[market]}市場に追加しました`,
      "#7dffb0",
    );
    setActiveTab(market);
    const resultBox = DOM.get("search-results");
    const searchInput = DOM.get("searchInput");
    if (resultBox) resultBox.style.display = "none";
    if (searchInput) {
      searchInput.value = "";
      searchInput.setAttribute?.("aria-expanded", "false");
      searchInput.removeAttribute?.("aria-activedescendant");
      if (
        typeof CustomEvent === "function" &&
        typeof searchInput.dispatchEvent === "function"
      ) {
        searchInput.dispatchEvent(new CustomEvent("searchresultschange"));
      }
    }
    // The add already succeeded and was announced above. A failure of the
    // follow-up list refresh must not fall into the add-error handler and tell
    // the user the symbol was not added.
    try {
      await fetchInitialStocks();
    } catch (refreshErr) {
      $logger.warn("Add stock succeeded but list refresh failed:", refreshErr);
      showToast("⚠️ 追加は完了しましたが一覧の更新に失敗しました", "#ffd166");
    }
  } catch (e) {
    $logger.error("Add stock error:", e);
    if (e?.type !== APIErrorType.ABORTED) {
      const detailReason = e?.data?.details?.reason || e?.details?.reason || "";
      const isDuplicate =
        String(detailReason).includes("既に追加済み") ||
        String(e?.message).includes("既に追加済み");
      if (isDuplicate) {
        showToast(`⚠️ ${normalizedSymbol} は既に追加されています`, "#ffb86c");
      } else {
        const errorMsg =
          detailReason || e?.message || "通信エラーが発生しました";
        showToast(
          errorMsg.startsWith("❌") ? errorMsg : `❌ 追加エラー: ${errorMsg}`,
          "#ff7d7d",
        );
      }
    }
  } finally {
    pendingAddSymbols.delete(addKey);
  }
}

// /api/chat が fetching:True を返した際のポーリング設定（バックグラウンドAI実行対応）
const CHAT_POLL_MAX_ATTEMPTS = 25; // 25 attempts * 2s = 50s (+8s initial wait = 58s total window, matching server 60s cache TTL)
const CHAT_POLL_INTERVAL_MS = 2000;

// チャット SSE は delta と delta の間に keepalive を送らないため、モデル推論中の
// 沈黙は正常。ただし読み取りに上限が無いと、TCP 半断やワーカー再起動で
// reader.read() が永久に待機し、呼び出し元の finally(input/sendBtn の
// disabled 解除)に到達しないまま UI が固まる。沈黙に上限を設け、値を超えたら
// isStreamFallback 付きで失敗させて既存のポーリング経路に回復させる。
const CHAT_STREAM_IDLE_TIMEOUT_MS = 120000;

/**
 * reader.read() に無応答タイムアウトを付ける。
 * @param {{read: () => Promise<Object>}} reader - ストリームリーダー
 * @param {number} idleTimeoutMs - チャンク間の最大待機時間(0 以下で無効)
 * @returns {Promise<Object>} ReadableStreamReadResult
 */
function readStreamChunk(reader, idleTimeoutMs, signal = null) {
  if (signal?.aborted) {
    const abortErr = new Error("Aborted");
    abortErr.name = "AbortError";
    return Promise.reject(abortErr);
  }
  if ((!idleTimeoutMs || idleTimeoutMs <= 0) && !signal) {
    return reader.read();
  }
  let timerId = null;
  let onAbort = null;
  const racers = [reader.read()];
  if (idleTimeoutMs && idleTimeoutMs > 0) {
    racers.push(
      new Promise((_resolve, reject) => {
        timerId = setTimeout(() => {
          const err = new Error("ストリームが無応答のため中断しました");
          err.name = "TimeoutError";
          err.isStreamFallback = true;
          err.isStreamIdleTimeout = true;
          reject(err);
        }, idleTimeoutMs);
      }),
    );
  }
  if (signal) {
    racers.push(
      new Promise((_resolve, reject) => {
        onAbort = () => {
          const abortErr = new Error("Aborted");
          abortErr.name = "AbortError";
          reject(abortErr);
        };
        signal.addEventListener("abort", onAbort, { once: true });
      }),
    );
  }
  return Promise.race(racers).finally(() => {
    if (timerId !== null) clearTimeout(timerId);
    if (signal && onAbort) signal.removeEventListener("abort", onAbort);
  });
}

function createRequestToken() {
  const webCrypto = globalThis.crypto;
  if (typeof webCrypto?.randomUUID === "function") {
    return webCrypto.randomUUID();
  }
  if (typeof webCrypto?.getRandomValues === "function") {
    const bytes = new Uint8Array(24);
    webCrypto.getRandomValues(bytes);
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join(
      "",
    );
  }

  // M-5: a request token is an idempotency key the server treats as a security
  // boundary, so it must carry cryptographic entropy.  Never fabricate one from
  // a predictable source (Date.now/Math.random); if Web Crypto is unavailable we
  // stop the request instead of sending a guessable token.  The token shape
  // above (UUID / 48-char hex) is unchanged for callers that validate it.
  throw new Error(
    "createRequestToken: Web Crypto unavailable; refusing to send a predictable request token",
  );
}

if (typeof window !== "undefined") {
  window.createRequestToken = createRequestToken;
}
if (typeof globalThis !== "undefined") {
  globalThis.createRequestToken = createRequestToken;
}

/**
 * Ensure the chat log carries an investment-disclaimer note.
 * The note is kept below the latest AI reply (moved to the end on each message).
 */
function ensureChatDisclaimer(log) {
  if (!log) return;
  let disc = log.querySelector(".chat-disclaimer");
  if (!disc) {
    disc = document.createElement("div");
    disc.className = "chat-disclaimer";
    disc.textContent =
      "※ 本回答は情報提供を目的とした参考情報であり、投資助言を構成するものではありません。";
    log.appendChild(disc);
  } else {
    log.appendChild(disc); // move below the latest reply
  }
}

/**
 * Stream a chat reply over SSE (/api/chat with stream:true).
 * Calls onDelta(partialReply) for every received chunk and resolves with the
 * full reply text. Throws with err.isStreamFallback=true when an HTTP 200
 * response is plain JSON / lacks body / stalls / ends without a done frame.
 * HTTP error responses (!resp.ok) throw with err.isMistralError=true and do NOT
 * trigger polling fallback.
 */
async function streamChatReply(payload, onDelta, options) {
  const signal = options?.signal;
  const fetchOptions = {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...payload, stream: true }),
  };
  if (signal) {
    fetchOptions.signal = signal;
  }
  const resp = await csrfFetch("/api/chat", fetchOptions);
  if (!resp.ok) {
    let errData = null;
    if (typeof resp.json === "function") {
      try {
        errData = await resp.json();
      } catch (_e) {
        errData = null;
      }
    }
    const detailReason = errData?.details?.reason
      ? String(errData.details.reason)
      : "";
    const errMsg =
      detailReason ||
      String(errData?.message || errData?.error || `HTTP ${resp.status}`);
    const err = new Error(errMsg);
    err.status = resp.status;
    err.response = resp;
    err.data = errData;
    err.isMistralError = true;
    throw err;
  }
  const contentType = resp.headers?.get("content-type") || "";
  if (!contentType.includes("text/event-stream")) {
    // サーバーがHTTP 200の通常JSONで応答した（fetching:True / 旧バックエンド）。
    // 呼び出し元はポーリングへフォールバックする。
    const err = new Error("not-stream");
    err.response = resp;
    err.isStreamFallback = true;
    throw err;
  }
  if (!resp.body) {
    const err = new Error("このブラウザはストリーミングに対応していません");
    err.isStreamFallback = true;
    throw err;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let reply = "";
  // (L13, 2026-11-07 review) the server emits an explicit done frame only on
  // a clean finish; a clean EOF without it means the stream was cut
  // (proxy/worker restart) and the accumulated text is a TRUNCATED reply —
  // the pre-existing code returned it as the complete answer.
  let sawDoneFrame = false;
  try {
    const processBufferedEvents = () => {
      if (buffer.indexOf("\r") !== -1) {
        buffer = buffer.replace(/\r\n/g, "\n");
      }
      let sep;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const dataLines = raw
          .split("\n")
          .filter((l) => l.startsWith("data:"))
          .map((l) => (l.startsWith("data: ") ? l.slice(6) : l.slice(5)));
        if (!dataLines.length) continue;
        let evt;
        try {
          evt = JSON.parse(dataLines.join("\n"));
        } catch (_e) {
          continue;
        }
        if (evt.error) {
          // ストリーム自体が完了しているAPIエラー:呼び出し元がメッセージを
          // そのまま表示できるよう isMistralError を立てる(ポーリングはしない)。
          const apiErr = new Error(evt.error);
          apiErr.isMistralError = true;
          throw apiErr;
        }
        if (typeof evt.delta === "string" && evt.delta) {
          reply += evt.delta;
          onDelta(reply);
        }
        if (evt.done) {
          sawDoneFrame = true;
          reply = evt.reply || reply;
          if (!reply || !String(reply).trim()) {
            throw new Error("応答を取得できませんでした");
          }
          return true;
        }
      }
      return false;
    };

    for (;;) {
      const { done, value } = await readStreamChunk(
        reader,
        CHAT_STREAM_IDLE_TIMEOUT_MS,
        signal,
      );
      if (done) {
        const flushed = decoder.decode();
        if (flushed) {
          buffer += flushed;
        }
        if (processBufferedEvents()) {
          return reply;
        }
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      if (processBufferedEvents()) {
        return reply;
      }
    }
    if (!sawDoneFrame) {
      // EOF without a done frame: the partial reply must NOT be presented as
      // complete. Fall back to polling (the caller can recover the
      // server-cached full reply via request_token).
      const truncErr = new Error(
        "ストリームが中断されました。再試行してください",
      );
      truncErr.isStreamFallback = true;
      throw truncErr;
    }
    if (!reply || !String(reply).trim()) {
      throw new Error("応答を取得できませんでした");
    }
    return reply;
  } finally {
    // エラー・早期リターン時にストリームロックとバッファを確実に解放する
    // (連続失敗時の接続/メモリ蓄積を防ぐ)。
    try {
      await reader.cancel();
    } catch (_e) {
      /* already released or cancelled — nothing to do */
    }
  }
}

/**
 * Poll /api/chat until the background AI job finishes (fetching:True path).
 * Returns the final reply text.
 */
async function chatPollingReply(payload, options = {}) {
  const signal = options?.signal;
  let data = {};
  let resOk = false;
  for (let attempt = 0; attempt <= CHAT_POLL_MAX_ATTEMPTS; attempt++) {
    const fetchOptions = {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    };
    if (signal) {
      fetchOptions.signal = signal;
    }
    const { data: fetched } = await apiFetch("/api/chat", fetchOptions, {
      showToast: false,
    });
    data = fetched || {};
    if (data.ok === false || data.error_flag === true) {
      const detailReason = data?.details?.reason
        ? String(data.details.reason)
        : "";
      const errMsg =
        detailReason ||
        String(
          data.message ||
            data.error ||
            data.reply ||
            "AI応答の生成に失敗しました",
        );
      throw new Error(errMsg);
    }
    if (!data.fetching) {
      resOk = true;
      break;
    }
    if (attempt < CHAT_POLL_MAX_ATTEMPTS) {
      await abortableSleep(CHAT_POLL_INTERVAL_MS, signal);
    }
  }
  if (!resOk) {
    throw new Error("AI応答の生成がタイムアウトしました");
  }
  return data.reply || "応答を取得できませんでした";
}

async function sendChat(wrapper, inputEl = null) {
  const targetWrapper =
    wrapper ||
    (typeof currentDrawerActiveWrapper !== "undefined"
      ? currentDrawerActiveWrapper
      : null);
  if (!targetWrapper && !inputEl) return;

  const targetWrapperKey =
    targetWrapper?.dataset?.stockKey ||
    (targetWrapper?.__stockData?.symbol
      ? makeStockKey(
          targetWrapper.__stockData.market || "us",
          targetWrapper.__stockData.symbol,
        )
      : "");
  const drawerEl = document.getElementById("stock-detail-drawer");
  const isDrawerOwnedByTarget =
    !targetWrapper ||
    (typeof currentDrawerActiveWrapper !== "undefined" &&
      currentDrawerActiveWrapper === targetWrapper) ||
    Boolean(
      drawerEl?.classList?.contains("open") &&
      targetWrapperKey &&
      drawerEl.dataset?.stockKey === targetWrapperKey,
    );

  let input = inputEl;
  if (!input) {
    if (targetWrapper && typeof targetWrapper.querySelector === "function") {
      input = targetWrapper.querySelector(".chat-input");
    }
    if (!input && isDrawerOwnedByTarget) {
      const drawerAi = document.getElementById("drawerTabAiContent");
      input = drawerAi?.querySelector(".chat-input");
    }
    if (!input && isDrawerOwnedByTarget) {
      input = document.querySelector("#stock-detail-drawer .chat-input");
    }
  }
  if (!input) return;

  const chatSection =
    input.closest(".chat-section") || input.parentElement?.parentElement;
  const sendBtn =
    chatSection?.querySelector(".chat-send-btn") ||
    targetWrapper?.querySelector?.(".chat-send-btn");
  const log =
    chatSection?.querySelector(".chat-log") ||
    targetWrapper?.querySelector?.(".chat-log");
  const stockKey =
    targetWrapperKey ||
    (isDrawerOwnedByTarget ? drawerEl?.dataset?.stockKey || "" : "");

  if (input.disabled || sendBtn?.disabled) return;

  const msg = input.value.trim();
  if (!msg) return;

  if (!HAS_MISTRAL_API_KEY) {
    if (typeof showToast === "function") {
      showToast(
        "❌ APIキーが未設定です。設定画面で登録してください。",
        "#ff7d7d",
      );
    }
    return;
  }

  input.disabled = true;
  if (sendBtn) sendBtn.disabled = true;

  if (!log) {
    $logger.warn("Chat log container not found for sendChat");
    if (input) input.disabled = false;
    if (sendBtn) sendBtn.disabled = false;
    return;
  }

  const stock = getStockByKey(stockKey);
  let resolvedSymbol = stock?.symbol || "";
  let resolvedMarket = stock?.market || "";

  if (!resolvedSymbol && stockKey) {
    if (stockKey.includes(":")) {
      const colonIdx = stockKey.indexOf(":");
      resolvedMarket = stockKey.substring(0, colonIdx);
      resolvedSymbol = stockKey.substring(colonIdx + 1);
    } else {
      resolvedSymbol = stockKey;
    }
  }

  if (!resolvedSymbol) {
    if (typeof showToast === "function") {
      showToast("銘柄情報を取得できませんでした", "#ff7d7d");
    }
    if (input) input.disabled = false;
    if (sendBtn) sendBtn.disabled = false;
    return;
  }

  const userDiv = document.createElement("div");
  userDiv.className = "chat-msg user";
  userDiv.textContent = msg;
  log.appendChild(userDiv);
  if (input) input.value = "";
  log.scrollTop = log.scrollHeight;

  const aiDiv = document.createElement("div");
  aiDiv.className = "chat-msg ai";
  aiDiv.textContent = "考え中...";
  log.appendChild(aiDiv);
  ensureChatDisclaimer(log);

  if (!resolvedMarket) {
    const isJp =
      resolvedSymbol.endsWith(".T") ||
      resolvedSymbol.endsWith(".t") ||
      /^\d{4}$/.test(resolvedSymbol) ||
      /^[0-9][A-Z0-9]{3}$/.test(resolvedSymbol.toUpperCase());
    resolvedMarket = isJp ? "jp" : "us";
  }

  let chatController = null;
  try {
    chatController =
      typeof AbortController === "function" ? new AbortController() : null;
    if (
      chatController &&
      typeof activeSendChatControllers !== "undefined" &&
      activeSendChatControllers
    ) {
      activeSendChatControllers.add(chatController);
    }
    if (chatController && targetWrapper) {
      if (
        targetWrapper.__chatAbortController &&
        targetWrapper.__chatAbortController !== chatController
      ) {
        targetWrapper.__chatAbortController.abort();
      }
      targetWrapper.__chatAbortController = chatController;
    }
    const signalOptions = chatController
      ? { signal: chatController.signal }
      : {};
    // Build the payload inside the try: createRequestToken() deliberately
    // throws when Web Crypto is unavailable, and doing it before the
    // try/finally left the input and send button permanently disabled.
    const payload = {
      symbol: resolvedSymbol,
      market: resolvedMarket,
      message: msg,
      request_token: createRequestToken(),
    };
    // C-2: ストリーミングを試み、失敗/非対応時は従来のポーリングへフォールバック。
    let reply;
    try {
      reply = await streamChatReply(
        payload,
        (partial) => {
          aiDiv.textContent = partial;
          log.scrollTop = log.scrollHeight;
        },
        signalOptions,
      );
    } catch (streamErr) {
      if (!streamErr || !streamErr.isStreamFallback) {
        // サーバーからの明示的なHTTP/APIエラーや中断：ポーリングによる二重POSTを行わない。
        throw streamErr;
      }
      reply = await chatPollingReply(payload, signalOptions);
    }
    aiDiv.textContent = reply || "応答を取得できませんでした";
  } catch (e) {
    if (e?.name === "AbortError") {
      aiDiv.textContent = "送信を中断しました";
    } else {
      aiDiv.textContent = "通信エラーが発生しました";
      showToast("❌ チャット通信エラー: " + e.message, "#ff7d7d");
    }
  } finally {
    if (
      chatController &&
      typeof activeSendChatControllers !== "undefined" &&
      activeSendChatControllers
    ) {
      activeSendChatControllers.delete(chatController);
    }
    if (
      chatController &&
      targetWrapper &&
      targetWrapper.__chatAbortController === chatController
    ) {
      targetWrapper.__chatAbortController = null;
    }
    if (input) {
      input.disabled = false;
      const canRestoreFocus =
        input.isConnected !== false &&
        (typeof input.closest !== "function" ||
          (!input.closest("[inert]") &&
            !input.closest("[hidden]") &&
            !input.closest(".hidden") &&
            !input.closest(".detail-panel:not(.open)") &&
            !input.closest(".chat-section:not(.show)")));
      if (canRestoreFocus) {
        input.focus();
      }
    }
    if (sendBtn) {
      sendBtn.disabled = false;
    }
  }
  ensureChatDisclaimer(log);
  log.scrollTop = log.scrollHeight;
}

function applyAnalysisResult(wrapper, stock, data, options = {}) {
  clearAnalysisError(wrapper);
  const stockKey = wrapper.dataset.stockKey;
  const drawerEl = document.getElementById("stock-detail-drawer");
  const isDrawerActiveForStock = Boolean(
    stockKey &&
    drawerEl?.classList.contains("open") &&
    drawerEl.dataset.stockKey === stockKey,
  );
  const drawerAiContent = document.getElementById("drawerTabAiContent");

  // Retrieve previous state for diffing (allow caller to supply snapshot once per analysis batch)
  const hasProvidedPrev = Boolean(
    options && Object.prototype.hasOwnProperty.call(options, "prevData"),
  );
  let prevData = hasProvidedPrev ? options.prevData : null;
  if (!hasProvidedPrev) {
    try {
      prevData = JSON.parse(localStorage.getItem(`ai_prev_${stockKey}`));
    } catch (_e) {}
  }

  // Save new state after updating sections unless caller already persisted for the batch

  // Determine diff logic
  const getDiffArrow = (prev, curr, goodVals, badVals) => {
    if (!prev || prev === curr) return null;
    if (goodVals.includes(curr) && badVals.includes(prev)) {
      return { text: "▲ 改善", color: "#7dffb0" };
    }
    if (badVals.includes(curr) && goodVals.includes(prev)) {
      return { text: "▼ 悪化", color: "#ff7d7d" };
    }
    return { text: "● 変化", color: "#ffcc66" };
  };

  const applyArrowToElement = (el, valText, arrowObj) => {
    if (!el) return;
    el.textContent = "";
    el.appendChild(document.createTextNode(valText ?? "--"));
    if (arrowObj) {
      const arrowSpan = document.createElement("span");
      arrowSpan.style.marginLeft = "5px";
      arrowSpan.style.color = arrowObj.color;
      arrowSpan.textContent = arrowObj.text;
      el.appendChild(arrowSpan);
    }
  };

  const recArrow = getDiffArrow(
    prevData?.recommendation,
    data.recommendation,
    ["強い買い", "買い"],
    ["強い売り", "売り", "中立"],
  );

  const sentArrow = getDiffArrow(
    prevData?.sentiment,
    data.sentiment,
    ["強気"],
    ["弱気", "中立"],
  );

  const targetSections = [];
  const wrapperAiSection = wrapper?.querySelector(".ai-section");
  if (wrapperAiSection) targetSections.push(wrapperAiSection);
  if (isDrawerActiveForStock) {
    const drawerAiSection =
      drawerAiContent?.querySelector(".ai-section") ||
      drawerEl?.querySelector(".ai-section");
    if (drawerAiSection && !targetSections.includes(drawerAiSection)) {
      targetSections.push(drawerAiSection);
    }
  }

  targetSections.forEach((aiSection) => {
    if (data.search_failed && aiSection) {
      let box = aiSection.querySelector(".ai-warning-banner");
      if (!box) {
        box = document.createElement("div");
        box.className = "ai-warning-banner";
        box.style.cssText =
          "margin:8px 0 12px;padding:8px 10px;border-radius:8px;background:rgba(230,126,34,0.14);border:1px solid rgba(230,126,34,0.45);color:#ffe5d9;font-size:0.82rem;";
        box.textContent =
          "⚠️ 最新ニュースの取得に失敗したため、基本財務データのみで分析しています。";
        const aiSlider = aiSection.querySelector(".ai-slider");
        aiSection.insertBefore(box, aiSlider || null);
      }
    }
    const recEl = aiSection.querySelector(".ai-rec");
    const sentEl = aiSection.querySelector(".ai-sent");
    const targetEl = aiSection.querySelector(".ai-target");
    const upsideEl = aiSection.querySelector(".ai-upside");
    const catEl = aiSection.querySelector(".ai-cat");
    const riskEl = aiSection.querySelector(".ai-risk");

    applyArrowToElement(recEl, data.recommendation, recArrow);
    applyArrowToElement(sentEl, data.sentiment, sentArrow);
    if (targetEl)
      targetEl.textContent =
        data.target_price_3m != null
          ? formatPrice(data.target_price_3m, stock)
          : "--";
    if (upsideEl) {
      const upside = data.upside_3m ?? "";
      upsideEl.textContent = upside ? `上昇余地: ${upside}` : "";
      const upsideNum = parseFloat(String(upside).replace("%", ""));
      if (!upside || !Number.isFinite(upsideNum) || upsideNum === 0) {
        upsideEl.style.color = "#9ca3af";
      } else {
        upsideEl.style.color =
          String(upside).includes("+") || upsideNum > 0 ? "#7dffb0" : "#ff7d7d";
      }
    }

    const catalystsText =
      Array.isArray(data.key_catalysts) && data.key_catalysts.length
        ? data.key_catalysts.join(" / ")
        : "--";
    if (catEl) catEl.textContent = catalystsText;

    const risksText =
      Array.isArray(data.risk_factors) && data.risk_factors.length
        ? data.risk_factors.join(" / ")
        : "--";
    if (riskEl) riskEl.textContent = risksText;

    const aiSlider = aiSection.querySelector(".ai-slider");
    if (
      aiSlider &&
      (data.analyzed_at || data.confidence || data.latest_news_impact)
    ) {
      aiSlider.querySelectorAll(".ai-extra-card").forEach((c) => c.remove());

      if (data.analyzed_at) {
        const parsedDate = new Date(data.analyzed_at);
        if (!Number.isNaN(parsedDate.getTime())) {
          const dateCard = document.createElement("div");
          dateCard.className = "ai-card ai-extra-card";

          const dateTitle = document.createElement("div");
          dateTitle.className = "ai-card-title";
          dateTitle.textContent = "分析日時";

          const dateContent = document.createElement("div");
          dateContent.className = "ai-card-content";
          dateContent.style.fontSize = "0.85rem";
          dateContent.textContent = parsedDate.toLocaleString();

          dateCard.appendChild(dateTitle);
          dateCard.appendChild(dateContent);
          aiSlider.appendChild(dateCard);
        }
      }

      if (data.confidence) {
        const confCard = document.createElement("div");
        confCard.className = "ai-card ai-extra-card";

        const confTitle = document.createElement("div");
        confTitle.className = "ai-card-title";
        confTitle.textContent = "AI確信度";

        const confContent = document.createElement("div");
        confContent.className = "ai-card-content";
        confContent.textContent = data.confidence;

        const confLabel = document.createElement("div");
        confLabel.className = "ai-confidence-label";
        confLabel.textContent = "Intelligence Confidence";

        confCard.appendChild(confTitle);
        confCard.appendChild(confContent);
        confCard.appendChild(confLabel);
        aiSlider.appendChild(confCard);
      }

      if (data.latest_news_impact) {
        const newsCard = document.createElement("div");
        newsCard.className = "ai-card ai-extra-card";

        const newsTitle = document.createElement("div");
        newsTitle.className = "ai-card-title";
        newsTitle.textContent = "最新ニュース影響";

        const newsContent = document.createElement("div");
        newsContent.className = "ai-card-content";
        newsContent.textContent = data.latest_news_impact;

        newsCard.appendChild(newsTitle);
        newsCard.appendChild(newsContent);
        aiSlider.appendChild(newsCard);
      }
    }

    aiSection.classList.add("show");
    const listContainer = aiSection.closest(".stocks-list");
    if (listContainer) {
      scheduleCompactLayoutAfterTransition(
        aiSection,
        listContainer,
        "max-height",
        false,
      );
    }
  });
  if (options?.persist === false) return;
  try {
    localStorage.setItem(`ai_prev_${stockKey}`, JSON.stringify(data));
  } catch (_e) {
    // quota/permission restricted — degrade gracefully
  }
}

function clearAnalysisError(wrapper) {
  const stockKey = wrapper?.dataset?.stockKey;
  const drawerEl = document.getElementById("stock-detail-drawer");
  const isDrawerActiveForStock = Boolean(
    stockKey &&
    drawerEl?.classList.contains("open") &&
    drawerEl.dataset.stockKey === stockKey,
  );
  const drawerAiContent = document.getElementById("drawerTabAiContent");

  const targets = [wrapper];
  if (isDrawerActiveForStock) {
    if (drawerAiContent) targets.push(drawerAiContent);
    if (drawerEl) targets.push(drawerEl);
  }
  targets.forEach((target) => {
    if (!target) return;
    const errorBox = target.querySelector(".ai-error-banner");
    if (errorBox) errorBox.remove();
    const warnBox = target.querySelector(".ai-warning-banner");
    if (warnBox) warnBox.remove();
  });
}

function applyAnalysisError(wrapper, message) {
  const stockKey = wrapper?.dataset?.stockKey;
  const drawerEl = document.getElementById("stock-detail-drawer");
  const isDrawerActiveForStock = Boolean(
    stockKey &&
    drawerEl?.classList.contains("open") &&
    drawerEl.dataset.stockKey === stockKey,
  );
  const drawerAiContent = document.getElementById("drawerTabAiContent");

  const targetSections = [];
  const wrapperAiSection = wrapper?.querySelector(".ai-section");
  if (wrapperAiSection) targetSections.push(wrapperAiSection);
  if (isDrawerActiveForStock) {
    const drawerAiSection =
      drawerAiContent?.querySelector(".ai-section") ||
      drawerEl?.querySelector(".ai-section");
    if (drawerAiSection && !targetSections.includes(drawerAiSection)) {
      targetSections.push(drawerAiSection);
    }
  }

  if (targetSections.length === 0) return;

  targetSections.forEach((aiSection) => {
    const listContainer = aiSection.closest(".stocks-list");
    aiSection.classList.add("show");
    if (listContainer) {
      scheduleCompactLayoutAfterTransition(
        aiSection,
        listContainer,
        "max-height",
        false,
      );
    }

    let box = aiSection.querySelector(".ai-error-banner");
    if (!box) {
      box = document.createElement("div");
      box.className = "ai-error-banner";
      box.style.cssText =
        "margin:8px 0 12px;padding:8px 10px;border-radius:8px;background:rgba(255,125,125,0.14);border:1px solid rgba(255,125,125,0.45);color:#ffd7d7;font-size:0.82rem;";
      aiSection.insertBefore(
        box,
        aiSection.querySelector(".ai-slider") || null,
      );
    }
    box.textContent = `分析エラー: ${message || "不明なエラー"}`;

    const recEl = aiSection.querySelector(".ai-rec");
    const sentEl = aiSection.querySelector(".ai-sent");
    const targetEl = aiSection.querySelector(".ai-target");
    const upsideEl = aiSection.querySelector(".ai-upside");
    const catEl = aiSection.querySelector(".ai-cat");
    const riskEl = aiSection.querySelector(".ai-risk");
    if (recEl) recEl.textContent = "エラー";
    if (sentEl) sentEl.textContent = "エラー";
    if (targetEl) targetEl.textContent = "--";
    if (upsideEl) upsideEl.textContent = "";
    if (catEl) catEl.textContent = "--";
    if (riskEl) riskEl.textContent = "--";
  });
}

const ANALYZE_POLL_MAX_ATTEMPTS = 30; // 30 attempts * (8s wait + 2s sleep) allows up to ~150s for heavy reasoning models
const ANALYZE_POLL_INTERVAL_MS = 2000;

async function requestStockAnalysis(
  stockKey,
  onProgress = null,
  signal = null,
) {
  if (signal?.aborted) {
    const err = new Error("Request aborted");
    err.name = "AbortError";
    throw err;
  }
  if (!HAS_MISTRAL_API_KEY) throw new Error("APIキーが未設定です");
  const stock = getStockByKey(stockKey);
  if (!stock) throw new Error("最新の銘柄データを取得できませんでした");

  const headers = {
    "Content-Type": "application/json",
  };

  const safePrice =
    typeof stock.price === "number" &&
    Number.isFinite(stock.price) &&
    stock.price >= 0
      ? stock.price
      : null;
  const cappedChartData = Array.isArray(stock.chart_data)
    ? stock.chart_data.slice(-5000)
    : [];
  const payload = {
    symbol: stock.symbol,
    name: stock.name,
    price: safePrice,
    chart_data: cappedChartData,
    sector: stock.sector,
    industry: stock.industry,
    market_cap: stock.market_cap,
    pe_ratio: stock.pe_ratio,
    market: stock.market,
    request_token: createRequestToken(),
  };

  let data = {};
  let resOk = false;

  for (let attempt = 0; attempt <= ANALYZE_POLL_MAX_ATTEMPTS; attempt++) {
    if (signal?.aborted) {
      const err = new Error("Request aborted");
      err.name = "AbortError";
      throw err;
    }
    const { data: fetched } = await apiFetch(
      "/api/analyze-v2",
      {
        method: "POST",
        headers,
        body: JSON.stringify(payload),
        signal,
      },
      { showToast: false },
    );
    data = fetched || {};
    if (!data.fetching) {
      resOk = true;
      break;
    }
    if (typeof onProgress === "function") {
      const elapsed = data.elapsed_sec
        ? `${Math.round(data.elapsed_sec)}s`
        : `${attempt * 8}s`;
      const stepMsg = data.message || "AI分析・思考中...";
      onProgress(`${stepMsg} (${elapsed})`);
    }
    if (signal?.aborted) {
      const err = new Error("Request aborted");
      err.name = "AbortError";
      throw err;
    }
    if (attempt < ANALYZE_POLL_MAX_ATTEMPTS) {
      await abortableSleep(ANALYZE_POLL_INTERVAL_MS, signal);
    }
  }

  if (!resOk) {
    throw new Error(
      "AI分析の生成がタイムアウトしました。モデルの推論に時間がかかっています。しばらく待ってから再試行してください。",
    );
  }

  if (data.provider_error) {
    const errMsg =
      data.provider_error.message || JSON.stringify(data.provider_error);
    throw new Error(`AIサービスエラー: ${errMsg}`);
  }

  if (data.step === "error") {
    throw new Error(
      data.message || data.error || "AI分析処理でエラーが発生しました",
    );
  }

  if (
    data.parsed === false &&
    (data.error || data.provider_error || !data.recommendation)
  ) {
    throw new Error(data.error || "AIの応答を構造化できませんでした");
  }
  return { stock, data };
}

async function analyzeStock(btnEl, wrapper) {
  const stockKey = wrapper.dataset.stockKey;
  if (state.isAnalyzing) {
    showToast("⏳ 他のAI分析を実行中です。完了までお待ちください", "#ffcc66");
    return;
  }
  if (!HAS_MISTRAL_API_KEY) {
    applyAnalysisError(wrapper, "APIキーが未設定です");
    showToast("❌ APIキーが未設定です", "#ff7d7d");
    return;
  }
  const analyzeController =
    typeof AbortController === "function" ? new AbortController() : null;
  if (
    analyzeController &&
    typeof activeAnalyzeAbortController !== "undefined"
  ) {
    activeAnalyzeAbortController = analyzeController;
  }
  setButtonLoading(btnEl, "AI分析中...");
  state.isAnalyzing = true;
  try {
    const { stock, data } = await requestStockAnalysis(
      stockKey,
      (progressMsg) => {
        setButtonLoading(btnEl, progressMsg);
      },
      analyzeController?.signal ?? null,
    );
    // 同一銘柄が市場タブとポートフォリオタブの両方に存在するため、
    // ai_prev_* は初回読み取り・単回保存を共有して全ラッパーで差分バッジを保持する
    let prevAnalysis = null;
    try {
      prevAnalysis = JSON.parse(localStorage.getItem(`ai_prev_${stockKey}`));
    } catch (_e) {}
    findAllWrappersByStockKey(stockKey).forEach((w, idx) =>
      applyAnalysisResult(w, stock, data, {
        prevData: prevAnalysis,
        persist: idx === 0,
      }),
    );
    if (data.fallback_used) {
      showToast(
        "⚠️ 一部データの取得に失敗したため、保守的判定結果を表示しています",
        "#ffcc66",
      );
    }
  } catch (e) {
    if (e?.name === "AbortError" || analyzeController?.signal?.aborted) {
      return;
    }
    $logger.error("Analysis error:", e);
    findAllWrappersByStockKey(stockKey).forEach((w) =>
      applyAnalysisError(w, e.message),
    );
    showToast(`❌ 分析エラー: ${e.message}`, "#ff7d7d");
  } finally {
    if (
      analyzeController &&
      typeof activeAnalyzeAbortController !== "undefined" &&
      activeAnalyzeAbortController === analyzeController
    ) {
      activeAnalyzeAbortController = null;
    }
    resetButton(btnEl);
    state.isAnalyzing = false;
  }
}

let bulkAnalyzeCancelled = false;

async function bulkAnalyzeFavorites() {
  if (
    typeof bulkAnalyzeFavorites === "function" &&
    bulkAnalyzeFavorites._progressHideTimer
  ) {
    clearTimeout(bulkAnalyzeFavorites._progressHideTimer);
    bulkAnalyzeFavorites._progressHideTimer = null;
  }
  if (state.isAnalyzing || !HAS_MISTRAL_API_KEY) {
    if (!HAS_MISTRAL_API_KEY) {
      setBulkAnalyzeStatus(
        "APIキーが未設定です。設定画面でキーを登録してください。",
        "error",
      );
      showToast("❌ APIキーが未設定です", "#ff7d7d");
    }
    return;
  }
  const btn = DOM.get("bulkAnalyzeFavoritesBtn");
  const cancelBtn = DOM.get("cancelBulkAnalyzeBtn");
  const progressWrapper = DOM.get("bulkAnalyzeProgressWrapper");
  const progressBar = DOM.get("bulkAnalyzeProgressBar");

  const favorites = [...state.favorites];
  const targetKeys = favorites.filter((stockKey) => !!getStockByKey(stockKey));
  if (!targetKeys.length) {
    setBulkAnalyzeStatus(
      "お気に入り銘柄がありません。★を付けた銘柄だけが対象です。",
      "error",
    );
    return;
  }
  state.isAnalyzing = true;
  bulkAnalyzeCancelled = false;
  if (bulkAnalyzeAbortController) {
    bulkAnalyzeAbortController.abort();
  }
  bulkAnalyzeAbortController = new AbortController();
  const bulkSignal = bulkAnalyzeAbortController.signal;

  if (btn) setButtonLoading(btn, "お気に入り分析中...");
  if (cancelBtn) {
    cancelBtn.classList.remove("hidden");
    cancelBtn.disabled = false;
    cancelBtn.onclick = () => {
      bulkAnalyzeCancelled = true;
      if (bulkAnalyzeAbortController) {
        bulkAnalyzeAbortController.abort();
      }
      cancelBtn.disabled = true;
      setBulkAnalyzeStatus("キャンセル処理中...", "running");
    };
  }
  if (progressWrapper) {
    progressWrapper.classList.remove("hidden");
  }
  if (progressBar) {
    progressBar.style.width = "0%";
  }

  const success = [];
  const failed = [];
  try {
    const totalCount = targetKeys.length;
    setBulkAnalyzeStatus(
      `お気に入り ${totalCount} 件を2並列でAI分析します...`,
      "running",
    );

    // 2 concurrent workers pull from a shared queue
    let completedCount = 0;
    const queue = targetKeys.map((stockKey, idx) => ({ stockKey, idx }));
    let queueIndex = 0;
    const queueLock = () => {
      if (
        bulkAnalyzeCancelled ||
        bulkSignal.aborted ||
        queueIndex >= queue.length
      )
        return null;
      const item = queue[queueIndex++];
      return item;
    };

    const worker = async () => {
      while (true) {
        if (bulkAnalyzeCancelled || bulkSignal.aborted) break;
        const item = queueLock();
        if (!item) break;
        const { stockKey, idx: _idx } = item;
        const stock = getStockByKey(stockKey);
        if (!stock) {
          failed.push({
            symbol: stockKey,
            market: "--",
            name: stockKey,
            stockKey,
            error: "銘柄データが見つかりません",
          });
          completedCount++;
          continue;
        }

        // Update progress
        if (progressBar) {
          const pct = Math.round((completedCount / totalCount) * 100);
          progressBar.style.width = `${Math.min(pct, 99)}%`;
        }

        const completedList = [
          ...success.map(
            (item) =>
              `✓ ${item.symbol}: ${item.recommendation} / ${item.sentiment}`,
          ),
          ...failed.map((item) => `✗ ${item.symbol}: ${item.error}`),
        ];
        const logSuffix =
          completedList.length > 0
            ? `\n\n【完了した銘柄】\n${completedList.join("\n")}`
            : "";
        setBulkAnalyzeStatus(
          `(${completedCount + 1}/${totalCount}) ${stock.symbol} を分析中...\n` +
            `並列ワーカー動作中 | 完了: ${success.length}件 / 失敗: ${failed.length}件${logSuffix}`,
          "running",
        );

        const drawerEl = document.getElementById("stock-detail-drawer");
        const isDrawerActiveForStock = Boolean(
          stockKey &&
          drawerEl?.classList.contains("open") &&
          drawerEl.dataset?.stockKey === stockKey,
        );
        const drawerAiContent = document.getElementById("drawerTabAiContent");
        const startedSections = new Set();
        const openAiSection = (aiSection, wrapperEl) => {
          if (!aiSection || startedSections.has(aiSection)) return;
          startedSections.add(aiSection);
          const listContainer =
            aiSection.closest?.(".stocks-list") ||
            wrapperEl?.closest?.(".stocks-list");
          aiSection.classList.add("show");
          scheduleCompactLayoutAfterTransition(
            aiSection,
            listContainer,
            "max-height",
            false,
          );
        };
        findAllWrappersByStockKey(stockKey).forEach((wrapper) => {
          openAiSection(wrapper.querySelector(".ai-section"), wrapper);
          if (isDrawerActiveForStock) {
            const drawerAiSection =
              drawerAiContent?.querySelector(".ai-section") ||
              drawerEl?.querySelector(".ai-section");
            openAiSection(drawerAiSection, wrapper);
          }
        });

        try {
          const result = await requestStockAnalysis(stockKey, null, bulkSignal);
          let prevAnalysis = null;
          try {
            prevAnalysis = JSON.parse(
              localStorage.getItem(`ai_prev_${stockKey}`),
            );
          } catch (_e) {}
          findAllWrappersByStockKey(stockKey).forEach((w, idx) =>
            applyAnalysisResult(w, result.stock, result.data, {
              prevData: prevAnalysis,
              persist: idx === 0,
            }),
          );
          success.push({
            symbol: result.stock.symbol,
            market: result.stock.market,
            name: result.stock.name,
            stockKey: stockKey,
            recommendation: result.data.recommendation ?? "--",
            sentiment: result.data.sentiment ?? "--",
          });
        } catch (e) {
          if (
            e.name === "AbortError" ||
            bulkSignal.aborted ||
            bulkAnalyzeCancelled
          ) {
            break;
          }
          $logger.error(`Bulk analysis failed (${stock.symbol}):`, e);
          findAllWrappersByStockKey(stockKey).forEach((w) =>
            applyAnalysisError(w, e.message),
          );
          failed.push({
            symbol: stock.symbol,
            market: stock.market,
            name: stock.name,
            stockKey: stockKey,
            error: e.message || "不明なエラー",
          });
        }

        completedCount++;

        // Small delay between items to avoid overwhelming the API
        if (bulkAnalyzeCancelled || bulkSignal.aborted) break;
        try {
          await abortableSleep(250, bulkSignal);
        } catch (sleepErr) {
          if (sleepErr && sleepErr.name === "AbortError") break;
          throw sleepErr;
        }
      }
    };

    // Start 2 concurrent workers
    const workers = [worker(), worker()];
    await Promise.all(workers);

    if (progressBar && !bulkAnalyzeCancelled) {
      progressBar.style.width = "100%";
    }

    if (bulkAnalyzeCancelled || bulkSignal.aborted) {
      const message =
        `一括AI分析がキャンセルされました。\n` +
        `完了分 成功: ${success.length}件 / 失敗: ${failed.length}件`;
      setBulkAnalyzeStatus(message, "error", {
        success,
        failed,
        isCancelled: true,
      });
      showToast("⚠️ 一括AI分析をキャンセルしました", "#ffcc66");
    } else {
      const message =
        `一括AI分析が完了しました。\n` +
        `成功: ${success.length}件 / 失敗: ${failed.length}件`;
      setBulkAnalyzeStatus(message, failed.length ? "error" : "success", {
        success,
        failed,
        isCancelled: false,
      });
    }
  } finally {
    bulkAnalyzeAbortController = null;
    state.isAnalyzing = false;
    if (btn) resetButton(btn);
    if (cancelBtn) {
      cancelBtn.classList.add("hidden");
    }
    if (progressWrapper) {
      if (bulkAnalyzeFavorites._progressHideTimer) {
        clearTimeout(bulkAnalyzeFavorites._progressHideTimer);
      }
      bulkAnalyzeFavorites._progressHideTimer = setTimeout(() => {
        bulkAnalyzeFavorites._progressHideTimer = null;
        if (!state.isAnalyzing) {
          progressWrapper.classList.add("hidden");
        }
      }, 2000);
    }
  }
}

// #endregion News & Trends
