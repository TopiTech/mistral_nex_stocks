// DEFAULT_SYMBOLS and APP_CONFIG are initialized by config_init.js
// #region UI Core Configuration
// --- UI Core Configuration ---
const getCssVar = (name, fallback) => {
  if (typeof window === "undefined") return fallback;
  const targetEl = document.body || document.documentElement;
  if (!targetEl) return fallback;
  return (
    window.getComputedStyle(targetEl).getPropertyValue(name).trim() || fallback
  );
};

const CONSTANTS = {
  COLORS: {
    PRIMARY: getCssVar("--primary", "#6bb6ff"),
    SUCCESS: getCssVar("--success", "#7dffb0"),
    DANGER: getCssVar("--danger", "#ff7d7d"),
    WARNING: getCssVar("--warning", "#ffcc66"),
    PURPLE: getCssVar("--purple", "#c28bff"),
    GOLD: getCssVar("--gold", "#ffd86b"),
    TEXT_MUTE: getCssVar("--text-mute", "#9ca3af"),
    CHIP_BG: getCssVar("--card-bg", "rgba(255, 255, 255, 0.06)"),
  },
  refreshColors() {
    const updated = {
      PRIMARY: getCssVar("--primary", "#6bb6ff"),
      SUCCESS: getCssVar("--success", "#7dffb0"),
      DANGER: getCssVar("--danger", "#ff7d7d"),
      WARNING: getCssVar("--warning", "#ffcc66"),
      PURPLE: getCssVar("--purple", "#c28bff"),
      GOLD: getCssVar("--gold", "#ffd86b"),
      TEXT_MUTE: getCssVar("--text-mute", "#9ca3af"),
      CHIP_BG: getCssVar("--card-bg", "rgba(255, 255, 255, 0.06)"),
    };
    if (this.COLORS) {
      Object.assign(this.COLORS, updated);
    } else {
      this.COLORS = updated;
    }
    return this.COLORS;
  },
  POLLING: {
    INITIAL_STOCKS: 60000,
    INDICES: 30000,
    SSE_RECONNECT: 3000,
    PORTFOLIO_DEBOUNCE: 500,
  },
  PERIODS: ["1d", "5d", "1mo", "3mo", "6mo", "1y", "max"],
  DEFAULT_PERIOD: "3mo",
  CHART_TYPES: {
    LINE: "line",
    CANDLESTICK: "candlestick",
  },
  PREFETCH: {
    PERIOD: "3mo",
    MAX_ITEMS: 24,
    CACHE_TTL_MS: 180000,
    STAGGER_MS: 200,
  },
  TIMEOUT: {
    STOCK_HISTORY: 30000,
    STOCK_HISTORY_RETRY: 60000,
    NEWS_REQUEST: 120000,
    SEARCH: 10000,
    ANALYSIS: 120000,
  },
};

/**
 * Centralized application state manager.
 * Manages stock lists (us/jp/idx), indices, favorites, streaming toggle,
 * analysis/news loading flags, and exchange rates.
 * Provides change-tracking to reduce redundant UI updates.
 */
class StateManager {
  constructor() {
    this._stocks = { us: [], jp: [], idx: [] };
    this._indices = {};
    this._favorites = this.loadFavorites();
    // SSE mode is the source of truth for streaming state (mns_sse_mode, default 2).
    // The legacy isStreamingEnabled key from the removed toggle is intentionally
    // NOT read here so a stale "false" value cannot desync state.isStreaming from
    // the actual SSE mode (which would suppress the SSE error fallback polling).
    let _savedSseMode = 2;
    try {
      _savedSseMode = parseInt(localStorage.getItem("mns_sse_mode") || "2", 10);
    } catch (_e) {
      // Storage can be unavailable in restricted browser contexts.
    }
    this._isStreaming = [0, 1, 2].includes(_savedSseMode)
      ? _savedSseMode !== 0
      : true;
    this._isAnalyzing = false;
    this._isLoadingNews = false;
    this._exchangeRate = null;
    this.hasLiveExchangeRate = false;
    this._isYfinanceRateLimited = false;

    // Listener registry: property -> Set of callback functions
    this._listeners = new Map();
  }

  /**
   * Subscribe to changes of a specific property.
   * @param {string} prop - The property name to watch.
   * @param {Function} callback - Callback function(newValue, oldValue).
   * @returns {Function} Unsubscribe function.
   */
  subscribe(prop, callback) {
    if (!this._listeners.has(prop)) {
      this._listeners.set(prop, new Set());
    }
    this._listeners.get(prop).add(callback);
    return () => {
      const set = this._listeners.get(prop);
      if (set) {
        set.delete(callback);
      }
    };
  }

  /**
   * Notify registered listeners of a property change.
   * @private
   */
  _notify(prop, newValue, oldValue) {
    const set = this._listeners.get(prop);
    if (set) {
      set.forEach((cb) => {
        try {
          cb(newValue, oldValue);
        } catch (e) {
          console.error(`[StateManager] Error in listener for ${prop}:`, e);
        }
      });
    }
  }

  // Getters and Setters with change notification
  get stocks() {
    return this._stocks;
  }
  set stocks(val) {
    const old = this._stocks;
    if (old !== val) {
      this._stocks = val;
      _invalidateStockKeyIndex();
      this._notify("stocks", val, old);
    }
  }

  get indices() {
    return this._indices;
  }
  set indices(val) {
    const old = this._indices;
    if (old !== val) {
      this._indices = val;
      this._notify("indices", val, old);
    }
  }

  get favorites() {
    return this._favorites;
  }
  set favorites(val) {
    const old = this._favorites;
    this._favorites = val;
    this._notify("favorites", val, old);
  }

  get isStreaming() {
    return this._isStreaming;
  }
  set isStreaming(val) {
    const old = this._isStreaming;
    if (old !== val) {
      this._isStreaming = val;
      // The legacy isStreamingEnabled localStorage key (from the removed toggle)
      // is intentionally no longer written here: the SSE mode (mns_sse_mode) is
      // the single source of truth for streaming state, so no stale key can
      // desync state.isStreaming from the effective SSE mode (R2).
      this._notify("isStreaming", val, old);
    }
  }

  get isAnalyzing() {
    return this._isAnalyzing;
  }
  set isAnalyzing(val) {
    const old = this._isAnalyzing;
    if (old !== val) {
      this._isAnalyzing = val;
      this._notify("isAnalyzing", val, old);
    }
  }

  get isLoadingNews() {
    return this._isLoadingNews;
  }
  set isLoadingNews(val) {
    const old = this._isLoadingNews;
    if (old !== val) {
      this._isLoadingNews = val;
      this._notify("isLoadingNews", val, old);
    }
  }

  get exchangeRate() {
    return this._exchangeRate;
  }
  set exchangeRate(val) {
    const old = this._exchangeRate;
    if (old !== val) {
      this._exchangeRate = val;
      this._notify("exchangeRate", val, old);
    }
  }

  get isYfinanceRateLimited() {
    return this._isYfinanceRateLimited;
  }
  set isYfinanceRateLimited(val) {
    const old = this._isYfinanceRateLimited;
    if (old !== val) {
      this._isYfinanceRateLimited = val;
      this._notify("isYfinanceRateLimited", val, old);
    }
  }

  /**
   * Loads stock Favorites from LocalStorage.
   * @returns {Set<string>} Set of favorited stock keys.
   */
  loadFavorites() {
    try {
      const f = JSON.parse(localStorage.getItem("favorites") || "[]");
      return Array.isArray(f) ? new Set(f) : new Set();
    } catch {
      return new Set();
    }
  }

  /**
   * Persists current favorites to LocalStorage.
   */
  saveFavorites() {
    try {
      localStorage.setItem("favorites", JSON.stringify([...this.favorites]));
    } catch (_e) {
      // storage full or blocked — degrade gracefully
    }
  }

  /**
   * 銘柄をお気に入りに登録または解除します。
   * @param {string} key - 銘柄を識別するキー (例: "us:AAPL")。
   */
  toggleFavorite(key) {
    const oldFavorites = new Set(this._favorites);
    const newFavorites = new Set(this._favorites);
    if (newFavorites.has(key)) {
      newFavorites.delete(key);
    } else {
      newFavorites.add(key);
    }
    this._favorites = newFavorites;
    this._notify("favorites", newFavorites, oldFavorites);
    this.saveFavorites();
  }

  isFavorite(key) {
    return this.favorites.has(key);
  }

  /**
   * Updates global stock data.
   * @param {Object} data - New stocks data object.
   */
  updateStocks(data) {
    this.stocks = data;
    // The O(1) lookup index caches object references. Replacing the arrays
    // (initial load, portfolio snapshot, SSE update) must invalidate it,
    // otherwise getStockByKey() keeps returning the pre-update object and
    // callers read stale holdings (e.g. the portfolio modal saving 0 shares
    // and clearing a stored avg_fx_rate). Rebuilt lazily on the next lookup.
    _invalidateStockKeyIndex();
  }

  invalidateStockKeyIndex() {
    _invalidateStockKeyIndex();
  }

  /**
   * Replace one stock object in place and keep the O(1) lookup index coherent.
   *
   * Direct ``state.stocks[market][idx] = updated`` assignments bypass the
   * ``stocks`` setter and leave ``getStockByKey()`` pointing at the old object;
   * the portfolio modal then re-saves stale holdings. Use this method for any
   * single-row replacement.
   * @param {string} market
   * @param {string} symbol
   * @param {Object} updated
   * @returns {boolean} true when the row was found and replaced.
   */
  replaceStock(market, symbol, updated) {
    const list = this._stocks?.[market];
    if (!Array.isArray(list)) return false;
    const idx = list.findIndex((s) => s && s.symbol === symbol);
    if (idx === -1) return false;
    // Capture a true pre-mutation snapshot for subscribers. The previous code
    // passed this._stocks as oldValue, but list is this._stocks[market] and
    // was mutated in place, so newValue === oldValue and listeners that diff
    // old/new saw "no change".
    const prevStocks = {
      ...this._stocks,
      [market]: list.slice(),
    };
    list[idx] = updated;
    _invalidateStockKeyIndex();
    this._notify("stocks", this._stocks, prevStocks);
    return true;
  }

  /**
   * Updates index data (Nikkei, Dow, FX, etc.).
   * @param {Object} data - Index information object from API.
   */
  updateIndices(data) {
    this.indices = data;
    const rawPrice = data?.USDJPY?.price;
    if (
      rawPrice !== null &&
      rawPrice !== undefined &&
      typeof rawPrice !== "boolean" &&
      String(rawPrice).trim() !== ""
    ) {
      const price = Number(rawPrice);
      if (Number.isFinite(price) && price > 1.0) {
        this.exchangeRate = price;
        this.hasLiveExchangeRate = true;
        return;
      }
    }
    if (!this.exchangeRate || this.exchangeRate <= 1.0) {
      this.exchangeRate = 150.0;
    }
  }
}

const state = new StateManager();
// tradingview_manager.js / realtime_client.js はクロージャ経由でなく
// window経由でstateを読むため、明示的にエクスポートする
// (トップレベルconstは語境界グローバル-bindingでありwindowプロパティには
// ならない。window.state は未代入のままだと dead reference になる)。
window.state = state;
window.invalidateStockKeyIndex = _invalidateStockKeyIndex;

// #region Registry & Cache
const chartInstances = new WeakMap();
const stockDetailsCache = new Map();
const stockDetailsCacheAt = new Map();
const historyPrefetchCache = new Map();
const historyPrefetchInFlight = new Map();
const stockRealtimeUpdateAt = new Map();
const sparklineUpdateAt = new Map();
const sparklineSignatureMap = new Map();
const stockHashMap = new Map(); // Added for change detection
const detailCloseGeneration = new WeakMap();
const compactLayoutTransitionCleanupMap = new WeakMap();
// Registry for O(1) wrapper lookups: stockKey -> Set<wrapper element>
// Avoids repeated querySelectorAll('.stock-wrapper[data-stock-key=...]') on every SSE tick
const wrapperRegistryMap = new Map();
// Incremented whenever a card wrapper is registered/unregistered. Consumers
// that cache DOM lookups per symbol (realtime_client.js) use this to notice a
// newly-added wrapper for the same symbol without re-querying on every frame.
let _wrapperRegistryVersion = 0;
let historyPrefetchTimer = null;
let historyPrefetchLastRunAt = 0;
let historyPrefetchJobTimers = [];
let portfolioChartLastAnimatedAt = 0;
const MAX_INITIAL_SNAPSHOT_AGE_MS = 15 * 60 * 1000;

// Global constant exchange rate for simple portfolio calc if needed
/**
 * PollingManager — centralized interval lifecycle manager.
 *
 * Replaces ad-hoc window.pollingTask assignments with a named API
 * that prevents stale-interval leaks and makes lifecycle explicit.
 *
 * Usage:
 *   pollingManager.setInterval("stocks-poll", fetchInitialStocks, 60000);
 *   pollingManager.clearInterval("stocks-poll");
 *   pollingManager.clearAll();
 */
class PollingManager {
  constructor() {
    /** @type {Map<string, ReturnType<typeof setInterval>>} */
    this._tasks = new Map();
  }

  /**
   * Register a named interval. If a task with the same name already
   * exists it will be cleared first (no-op replacement).
   * @param {string} name
   * @param {Function} fn
   * @param {number} ms
   * @returns {number} The interval id
   */
  setInterval(name, fn, ms) {
    this.clearInterval(name);
    const id = setInterval(fn, ms);
    this._tasks.set(name, id);
    return id;
  }

  /**
   * Clear a named interval.
   * @param {string} name
   */
  clearInterval(name) {
    if (this._tasks.has(name)) {
      clearInterval(this._tasks.get(name));
      this._tasks.delete(name);
    }
  }

  /**
   * Check if a named interval is currently registered.
   * @param {string} name
   * @returns {boolean}
   */
  has(name) {
    return this._tasks.has(name);
  }

  /**
   * Clear all registered intervals at once (e.g. on page unload).
   */
  clearAll() {
    for (const id of this._tasks.values()) {
      clearInterval(id);
    }
    this._tasks.clear();
  }

  /**
   * Return the number of active intervals.
   * @returns {number}
   */
  get size() {
    return this._tasks.size;
  }
}

/** Global PollingManager instance */
const pollingManager = new PollingManager();

let portfolioFixedExchangeRate = null;
let portfolioFixedExchangeChange = null;

// P4修正: ポートフォリオの毎秒フルリビルドをデバウンスで抑制
let _portfolioRenderTimer = null;
const debouncedRenderPortfolio = (
  delay = CONSTANTS.POLLING.PORTFOLIO_DEBOUNCE,
) => {
  if (_portfolioRenderTimer) clearTimeout(_portfolioRenderTimer);
  _portfolioRenderTimer = setTimeout(() => {
    _portfolioRenderTimer = null;
    renderPortfolio();
  }, delay);
};
if (
  typeof window !== "undefined" &&
  typeof window.addEventListener === "function"
) {
  const _clearPortfolioRenderTimer = () => {
    if (_portfolioRenderTimer !== null) {
      clearTimeout(_portfolioRenderTimer);
      _portfolioRenderTimer = null;
    }
  };
  window.addEventListener("beforeunload", _clearPortfolioRenderTimer);
  window.addEventListener("pagehide", _clearPortfolioRenderTimer);
}

function isReducedMotionPreferred() {
  return !!(
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

function getChartAnimationEnabled(requested = true) {
  return requested !== false && !isReducedMotionPreferred();
}

function resolvePortfolioChartAnimationControl() {
  if (isReducedMotionPreferred()) {
    return { animation: false, updateMode: "none" };
  }

  const now = Date.now();
  const shouldAnimate = now - portfolioChartLastAnimatedAt >= 1500;
  if (shouldAnimate) {
    portfolioChartLastAnimatedAt = now;
    return {
      animation: { duration: 320, easing: "linear" },
      updateMode: undefined,
    };
  }

  return { animation: false, updateMode: "none" };
}

function parseCssTimeToMs(value) {
  const text = String(value || "").trim();
  if (!text) return 0;
  if (text.endsWith("ms")) {
    const num = Number(text.slice(0, -2));
    return Number.isFinite(num) ? num : 0;
  }
  if (text.endsWith("s")) {
    const num = Number(text.slice(0, -1));
    return Number.isFinite(num) ? num * 1000 : 0;
  }
  const num = Number(text);
  return Number.isFinite(num) ? num : 0;
}

const getTransitionFallbackMs = (el, extraPaddingMs = 80) => {
  if (!el || !window.getComputedStyle) return 500;

  const style = window.getComputedStyle(el);
  const durations = String(style.transitionDuration ?? "")
    .split(",")
    .map(parseCssTimeToMs);
  const delays = String(style.transitionDelay ?? "")
    .split(",")
    .map(parseCssTimeToMs);
  const len = Math.max(durations.length, delays.length, 1);

  let maxMs = 0;
  for (let i = 0; i < len; i++) {
    const d = durations[i] ?? durations[0] ?? 0;
    const t = delays[i] ?? delays[0] ?? 0;
    maxMs = Math.max(maxMs, d + t);
  }
  return Math.max(180, Math.ceil(maxMs + extraPaddingMs));
};

// #endregion Registry & Cache

// #region Cache Eviction
const PREFETCH_CACHE_MAX_SIZE = 50;
// (L25, 2026-11-07 review) stockDetailsCache は閲覧した銘柄詳細を
// 永続キャッシュしていた(銘柄の削除・リスト変更後も残る)ため、
// historyPrefetchCache と同じ 50 銘柄上限の FIFO 退避に統一する。
const STOCK_DETAILS_CACHE_MAX_SIZE = 50;
// Fundamentals (PER, market cap, sector) move slowly but not never. Without
// a TTL a tab left open all day served the first fetch's values forever.
const STOCK_DETAILS_CACHE_TTL_MS = 15 * 60 * 1000;

function _trimMapCache(cache, maxSize, reserve = 0, auxCache = null) {
  const cap = Math.max(0, maxSize - (reserve > 0 ? reserve : 0));
  while (cache.size > cap) {
    // Get the oldest entry (first one added, Map maintains insertion order)
    const firstKey = cache.keys().next().value;
    if (firstKey === undefined) break;
    cache.delete(firstKey);
    if (auxCache) auxCache.delete(firstKey);
  }
}

function _enforcePrefetchCacheLimit(reserve = 0) {
  // FIFO eviction: remove oldest entries when exceeding maxSize (or reserve space before insert)
  _trimMapCache(historyPrefetchCache, PREFETCH_CACHE_MAX_SIZE, reserve);
}

function _enforceStockDetailsCacheLimit(reserve = 0) {
  // FIFO eviction: remove oldest entries when exceeding maxSize (or reserve space before insert)
  _trimMapCache(
    stockDetailsCache,
    STOCK_DETAILS_CACHE_MAX_SIZE,
    reserve,
    stockDetailsCacheAt,
  );
}

// APIキーはサーバーサイド（config.json / DPAPI/keyring）で安全に管理され、
// APP_CONFIG（サーバーサイド埋め込みJSON）からフロントエンドに状態のみ通知されます。
// レガシーlocalStorage/sessionStorage保存コードはセキュリティ強化のため削除済み。
// clearLegacyApiKeyStorage() が各ページのロード時に起動され、残存データを確実に消去します。

// HAS_MISTRAL_API_KEY gates all AI features in the UI. It is true for a real key
// *or* for the keyless preview mode (has_ai_access).
const _hasAiAccess = (cfg) =>
  cfg && cfg.has_ai_access !== undefined
    ? !!cfg.has_ai_access
    : !!(cfg && cfg.has_mistral_api_key);

let HAS_MISTRAL_API_KEY = _hasAiAccess(APP_CONFIG);
let HAS_LANGSEARCH_API_KEY = !!APP_CONFIG.has_langsearch_api_key;
let HAS_TAVILY_API_KEY = !!APP_CONFIG.has_tavily_api_key;
let IS_PREVIEW_MODE = !!APP_CONFIG.preview_mode;

async function refreshCredentialState() {
  try {
    const response = await fetchWithTimeout(
      "/api/credentials",
      { cache: "no-store" },
      FAST_FETCH_TIMEOUT_MS,
    );
    // A failed/truncated body read is a transport failure, not "no API key".
    // Defaulting to {} here made _hasAiAccess({}) return false, which cleared
    // HAS_MISTRAL_API_KEY and sent the dashboard to /setup on a stalled reload.
    let data = null;
    try {
      data = await readJsonWithTimeout(response, FAST_FETCH_TIMEOUT_MS);
    } catch (_readErr) {
      data = null;
    }
    if (
      response.ok &&
      data &&
      typeof data === "object" &&
      !Array.isArray(data) &&
      data.ok !== false
    ) {
      // Update credential flags from the backend response (not just static APP_CONFIG)
      HAS_MISTRAL_API_KEY = _hasAiAccess(data);
      HAS_LANGSEARCH_API_KEY = !!data.has_langsearch_api_key;
      HAS_TAVILY_API_KEY = !!data.has_tavily_api_key;
      IS_PREVIEW_MODE = !!data.preview_mode;
      if (typeof APP_CONFIG !== "undefined" && APP_CONFIG) {
        if (data.ai_provider) APP_CONFIG.ai_provider = data.ai_provider;
        if (data.preview_mode !== undefined) {
          APP_CONFIG.preview_mode = !!data.preview_mode;
        }
        if (data.has_ai_access !== undefined) {
          APP_CONFIG.has_ai_access = !!data.has_ai_access;
        }
        if (data.has_mistral_api_key !== undefined) {
          APP_CONFIG.has_mistral_api_key = !!data.has_mistral_api_key;
        }
        if (data.is_ai_technical_lines_eligible !== undefined) {
          APP_CONFIG.is_ai_technical_lines_eligible =
            !!data.is_ai_technical_lines_eligible;
        }
        if (data.mistral_model !== undefined) {
          APP_CONFIG.mistral_model = data.mistral_model;
        }
        if (data.api_mode !== undefined) {
          APP_CONFIG.api_mode = data.api_mode;
        }
        if (data.openai_model !== undefined) {
          APP_CONFIG.openai_model = data.openai_model;
        }
      }
      return data;
    }
  } catch (error) {
    console.warn("Failed to refresh backend credential state:", error);
  }

  return {
    has_mistral_api_key: HAS_MISTRAL_API_KEY,
    has_ai_access: HAS_MISTRAL_API_KEY,
    has_langsearch_api_key: HAS_LANGSEARCH_API_KEY,
    has_tavily_api_key: HAS_TAVILY_API_KEY,
    preview_mode: IS_PREVIEW_MODE,
  };
}

const makeStockKey = (market, symbol) => `${market}:${symbol}`;

const makeDomSafeKey = (stockKey) =>
  String(stockKey ?? "").replace(/[^a-zA-Z0-9_-]/g, "_");

// O(1) stock lookup index: stockKey -> stock object
const _stockKeyIndex = new Map();
let _stockKeyIndexDirty = true;

function _rebuildStockKeyIndex() {
  _stockKeyIndex.clear();
  const s = state.stocks;
  for (const list of [s.us, s.jp, s.idx]) {
    if (!Array.isArray(list)) continue;
    for (const stock of list) {
      const key = makeStockKey(stock.market, stock.symbol);
      _stockKeyIndex.set(key, stock);
    }
  }
  _stockKeyIndexDirty = false;
}

function _invalidateStockKeyIndex() {
  _stockKeyIndexDirty = true;
  _stockKeyIndex.clear();
}

function getStockByKey(stockKey) {
  if (_stockKeyIndexDirty) {
    _rebuildStockKeyIndex();
  }
  return _stockKeyIndex.get(stockKey) || null;
}

function registerWrapper(stockKey, wrapper) {
  if (!wrapperRegistryMap.has(stockKey))
    wrapperRegistryMap.set(stockKey, new Set());
  wrapperRegistryMap.get(stockKey).add(wrapper);
  _wrapperRegistryVersion++;
}

function unregisterWrapper(stockKey, wrapper) {
  if (
    wrapper &&
    typeof currentDrawerActiveWrapper !== "undefined" &&
    currentDrawerActiveWrapper === wrapper &&
    typeof closeStockDetailDrawer === "function"
  ) {
    closeStockDetailDrawer();
  }
  const wrappers = wrapperRegistryMap.get(stockKey);
  if (typeof document !== "undefined") {
    const fsModal = document.getElementById("chart-fullscreen-modal");
    const matchesWrapper = fsModal && fsModal._activeWrapper === wrapper;
    const isLastForKey =
      !wrappers || (wrappers.size <= 1 && wrappers.has(wrapper));
    if (
      fsModal &&
      !fsModal.classList.contains("hidden") &&
      typeof closeFsChartModal === "function" &&
      (matchesWrapper ||
        (!fsModal._activeWrapper &&
          isLastForKey &&
          stockKey &&
          fsModal.dataset?.stockKey === stockKey))
    ) {
      closeFsChartModal();
    }
  }
  if (wrappers) {
    wrappers.delete(wrapper);
    // Remove empty set from map to prevent accumulation
    if (wrappers.size === 0) {
      wrapperRegistryMap.delete(stockKey);
    }
    _wrapperRegistryVersion++;
  }
}

function findAllWrappersByStockKey(stockKey) {
  const set = wrapperRegistryMap.get(stockKey);
  return set ? Array.from(set) : [];
}

function findWrapperByStockKey(stockKey) {
  const set = wrapperRegistryMap.get(stockKey);
  return set?.values().next().value ?? null;
}

/**
 * Drop every per-stockKey cache entry owned by a removed symbol.
 *
 * All stock-keyed Maps (change-detection hash, realtime/sparkline timestamps
 * and signatures, cached details) plus the `ai_prev_<stockKey>` localStorage
 * entry are created lazily per symbol and would otherwise survive symbol
 * removal forever — an unbounded leak across add/remove cycles in a long
 * session, and stale analysis payloads lingering in localStorage after the
 * user deleted the stock. Both removal paths (SSE `_removed` diff in
 * api.js and the full renderStocks reconciliation in ui.js) call this so
 * the lifecycle stays single-owned.
 */
function purgeStockKeyCaches(stockKey) {
  if (!stockKey) return;
  stockHashMap.delete(stockKey);
  stockRealtimeUpdateAt.delete(stockKey);
  sparklineUpdateAt.delete(stockKey);
  sparklineSignatureMap.delete(stockKey);
  for (const key of Array.from(sparklineUpdateAt.keys())) {
    if (typeof key === "string" && key.startsWith(`${stockKey}|`)) {
      sparklineUpdateAt.delete(key);
    }
  }
  for (const key of Array.from(sparklineSignatureMap.keys())) {
    if (typeof key === "string" && key.startsWith(`${stockKey}|`)) {
      sparklineSignatureMap.delete(key);
    }
  }
  stockDetailsCache.delete(stockKey);
  stockDetailsCacheAt.delete(stockKey);
  historyPrefetchCache.delete(stockKey);
  // Prefetched history is keyed `${stockKey}|${period}|${interval}`, so the
  // bare delete above never matched. Sweep the full prefix; otherwise a
  // removed-and-re-added symbol can render the old cached history for the
  // prefetch TTL instead of fetching current bars.
  for (const key of Array.from(historyPrefetchCache.keys())) {
    if (typeof key === "string" && key.startsWith(`${stockKey}|`)) {
      historyPrefetchCache.delete(key);
    }
  }
  // Drop in-flight prefetches too: their completion handler only stores when
  // its entry still exists, so a fetch finishing after this purge cannot
  // repopulate the cache with the removed symbol's old history.
  for (const key of Array.from(historyPrefetchInFlight.keys())) {
    if (typeof key === "string" && key.startsWith(`${stockKey}|`)) {
      historyPrefetchInFlight.delete(key);
    }
  }
  try {
    localStorage.removeItem(`ai_prev_${stockKey}`);
  } catch {
    // storage blocked/full — the in-memory entries above are already gone
  }
}

function scheduleCompactLayoutAfterTransition(
  targetEl,
  listContainer,
  propertyName = "max-height",
  useCompactLayout = true,
) {
  if (!listContainer) return;
  if (!targetEl) {
    if (useCompactLayout) compactStockCardLayout(listContainer);
    return;
  }

  const previousCleanup = compactLayoutTransitionCleanupMap.get(targetEl);
  if (typeof previousCleanup === "function") {
    previousCleanup();
  }

  let done = false;
  let fallbackTimer = null;
  const cleanup = () => {
    targetEl.removeEventListener("transitionend", onTransitionEnd);
    if (fallbackTimer) {
      clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
    if (compactLayoutTransitionCleanupMap.get(targetEl) === cleanup) {
      compactLayoutTransitionCleanupMap.delete(targetEl);
    }
  };

  const finalize = () => {
    if (done) return;
    done = true;
    cleanup();
    if (useCompactLayout) compactStockCardLayout(listContainer);
  };

  const onTransitionEnd = (event) => {
    if (event.target !== targetEl) return;
    if (propertyName && event.propertyName !== propertyName) return;
    finalize();
  };

  targetEl.addEventListener("transitionend", onTransitionEnd);
  fallbackTimer = setTimeout(finalize, getTransitionFallbackMs(targetEl));
  compactLayoutTransitionCleanupMap.set(targetEl, cleanup);
}

function getHistoryPrefetchKey(stockKey, period, interval = "auto") {
  return `${stockKey}|${period}|${interval || "auto"}`;
}

function buildLocalDateKey(input) {
  const d = input instanceof Date ? input : new Date(input);
  if (!Number.isFinite(d.getTime())) return "";
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function getStockSnapshotTsMs(stock) {
  const value = Number(stock?.snapshot_ts_ms ?? stock?.snapshot_ts ?? 0);
  return Number.isFinite(value) ? value : 0;
}

function hasFreshSparklineData(stock) {
  const snapshotTs = getStockSnapshotTsMs(stock);
  if (snapshotTs > 0) {
    const ageMs = Math.max(0, Date.now() - snapshotTs);
    if (ageMs <= MAX_INITIAL_SNAPSHOT_AGE_MS) return true;
  }
  // snapshot timestamp が欠落していても、SSE更新で届いたデータは描画許可する
  if (stock?.__live_update) return true;
  // リアルタイムdeltaパスは snapshot_ts_ms を含まないため、is_realtime を鮮度シグナルとして扱う
  // (未接続のままだと15分後に updateStockUI が早期リターンし、開いているドロワーの値/チャートが凍結する)
  return Boolean(stock?.is_realtime);
}

function setSparklineVisibility(wrapper, visible) {
  const sparkline = wrapper?.querySelector(".sparkline");
  if (!sparkline) return;
  const wasHidden = sparkline.getAttribute("aria-hidden") === "true";
  sparkline.style.opacity = visible ? "1" : "0";
  sparkline.style.pointerEvents = visible ? "auto" : "none";
  sparkline.setAttribute("aria-hidden", visible ? "false" : "true");

  if (visible && wasHidden) {
    sparkline.classList.remove("sparkline-reveal");
    requestAnimationFrame(() => {
      sparkline.classList.add("sparkline-reveal");
    });
  }
}

function isSparklineHidden(wrapper) {
  const sparkline = wrapper?.querySelector(".sparkline");
  if (!sparkline) return true;
  return sparkline.getAttribute("aria-hidden") === "true";
}

const _sparklineSigBuffer = new ArrayBuffer(8);
const _sparklineSigFloat = new Float64Array(_sparklineSigBuffer);
const _sparklineSigWords = new Uint32Array(_sparklineSigBuffer);

function _mixSparklineHash(hash, word) {
  return Math.imul(hash ^ (word >>> 0), 0x01000193) >>> 0;
}

function getSparklineSignature(data) {
  if (!Array.isArray(data) || data.length === 0) return "";
  // U-06: O(n) numeric fingerprint over every point without building one
  // string per point. Hashing the whole series (not only the head/tail) is
  // required because drawSparkline() renders every price: a change in the
  // middle of the history must trigger a redraw. Accept the same point shapes
  // and precedence (price, then c; numeric entries) as drawSparkline() and
  // hasValidSparklineData(). Non-finite values hash as the canonical NaN
  // bit pattern so identical broken inputs still compare equal.
  let hashA = 0x811c9dc5;
  let hashB = 0x9e3779b9;
  let validPrices = 0;
  for (let i = 0; i < data.length; i += 1) {
    const point = data[i];
    const rawPrice =
      typeof point === "number" ? point : (point?.price ?? point?.c);
    const price =
      typeof rawPrice === "number" && Number.isFinite(rawPrice)
        ? rawPrice
        : NaN;
    if (Number.isFinite(price)) validPrices += 1;
    _sparklineSigFloat[0] = price;
    const low = _sparklineSigWords[0];
    const high = _sparklineSigWords[1];
    hashA = _mixSparklineHash(hashA, low);
    hashA = _mixSparklineHash(hashA, high);
    hashB = _mixSparklineHash(hashB, low ^ 0x85ebca6b);
    hashB = _mixSparklineHash(hashB, high ^ 0xc2b2ae35);
  }
  return `${data.length}:${validPrices}:${hashA.toString(16)}:${hashB.toString(16)}`;
}

function isElementInViewport(el) {
  if (!el) return false;
  // Use IntersectionObserver-driven visibility cache to avoid reflows
  if (el.dataset.visible === "true") return true;
  if (typeof IntersectionObserver !== "undefined") return false;
  // No IntersectionObserver (old browser): the observer fallback never sets
  // data-visible, which used to disable sparklines and lazy chart refresh
  // forever. Fall back to a one-off layout check in that environment only.
  try {
    const rect = el.getBoundingClientRect();
    const viewportWidth = window.innerWidth || 0;
    const viewportHeight = window.innerHeight || 0;
    return (
      rect.bottom >= 0 &&
      rect.right >= 0 &&
      rect.top <= viewportHeight &&
      rect.left <= viewportWidth
    );
  } catch (_e) {
    // Detached/hidden element without layout: keep the historical "visible"
    // decision to the observer path rather than blocking rendering.
    return true;
  }
}

function shouldUpdateSparkline(wrapper, stockKey, data) {
  if (!wrapper || !stockKey || !Array.isArray(data) || data.length === 0)
    return false;
  if (!isElementInViewport(wrapper)) return false;
  const signature = getSparklineSignature(data);
  if (!signature) return false;
  const sparkCtxKey = wrapper?.dataset?.marketContext
    ? `${stockKey}|${wrapper.dataset.marketContext}`
    : stockKey;
  if (sparklineSignatureMap.get(sparkCtxKey) === signature) return false;
  sparklineSignatureMap.set(sparkCtxKey, signature);
  sparklineUpdateAt.set(sparkCtxKey, Date.now());
  return true;
}

function normalizeHistoryData(history = []) {
  const formattedData = history.map((d) => ({
    x: d.x,
    date: new Date(d.x).toLocaleDateString(),
    price: d.c,
    o: d.o,
    h: d.h,
    l: d.l,
    c: d.c,
    v: d.v != null ? d.v : 0,
    ma5: d.ma5,
    ma25: d.ma25,
  }));
  const ohlcData = history.map((d) => ({
    x: d.x,
    o: d.o,
    h: d.h,
    l: d.l,
    c: d.c,
    v: d.v != null ? d.v : 0,
  }));
  return { formattedData, ohlcData };
}

function applyHistoryToStockAndWrapper(wrapper, formattedData, ohlcData) {
  if (!wrapper) return;
  if (wrapper.__stockData) {
    wrapper.__stockData.chart_data = formattedData;
    wrapper.__stockData.ohlc_data = ohlcData;
  }
  const stockKey = wrapper.dataset.stockKey;
  const liveStock = getStockByKey(stockKey);
  if (liveStock) {
    liveStock.chart_data = formattedData;
    liveStock.ohlc_data = ohlcData;
  }
}

if (typeof window !== "undefined") {
  window.CONSTANTS = CONSTANTS;
  window.hasAiAccess = () => HAS_MISTRAL_API_KEY;
  window._hasAiAccess = _hasAiAccess;
  window.getWrapperRegistryVersion = () => _wrapperRegistryVersion;
  window.purgeStockKeyCaches = purgeStockKeyCaches;
  window.debouncedRenderPortfolio = debouncedRenderPortfolio;
}
