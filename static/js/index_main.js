// #region Initialization — Event Registration Helpers

/** Initialize search button and keyboard events */
function initSearchEvents() {
  const searchBtn = document.getElementById("searchBtn");
  const searchInput = document.getElementById("searchInput");
  const resultsContainer = document.getElementById("search-results-list");

  if (searchBtn) {
    searchBtn.addEventListener("click", (e) => {
      e.preventDefault();
      searchStocks();
    });
  }
  if (searchInput) {
    let focusIdx = -1;

    const clearHighlightedResult = () => {
      focusIdx = -1;
      searchInput.removeAttribute("aria-activedescendant");
      resultsContainer
        ?.querySelectorAll(".search-result-item")
        .forEach((item) => {
          item.classList.remove("highlighted");
          item.setAttribute("aria-selected", "false");
        });
    };

    const setHighlightedResult = (items, index) => {
      focusIdx = index;
      items.forEach((item, itemIndex) => {
        const isSelected = itemIndex === focusIdx;
        item.classList.toggle("highlighted", isSelected);
        item.setAttribute("aria-selected", String(isSelected));
      });
      const activeItem = items[focusIdx];
      if (activeItem?.id) {
        searchInput.setAttribute("aria-activedescendant", activeItem.id);
        activeItem.scrollIntoView({ block: "nearest" });
      }
    };

    searchInput.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      const items = Array.from(
        resultsContainer
          ? resultsContainer.querySelectorAll(".search-result-item")
          : [],
      );
      if (!items.length) {
        if (e.key === "Enter") {
          e.preventDefault();
          searchStocks();
        }
        return;
      }

      if (e.key === "ArrowDown") {
        e.preventDefault();
        setHighlightedResult(items, (focusIdx + 1) % items.length);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setHighlightedResult(
          items,
          (focusIdx - 1 + items.length) % items.length,
        );
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (focusIdx >= 0 && items[focusIdx]) {
          items[focusIdx].click();
          focusIdx = -1;
        } else {
          searchStocks();
        }
      }
    });

    searchInput.addEventListener("input", clearHighlightedResult);
    searchInput.addEventListener("searchresultschange", clearHighlightedResult);
  }
}

/** Initialize tab switching events */
function initTabEvents() {
  const tabs = [
    ["tab-us", "us"],
    ["tab-jp", "jp"],
    ["tab-idx", "idx"],
    ["tab-portfolio", "portfolio"],
  ];
  tabs.forEach(([id, market], index) => {
    const tab = document.getElementById(id);
    if (!tab) return;
    tab.addEventListener("click", () => setActiveTab(market));
    tab.addEventListener("keydown", (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        setActiveTab(market);
        return;
      }
      if (
        [
          "ArrowLeft",
          "ArrowRight",
          "ArrowUp",
          "ArrowDown",
          "Home",
          "End",
        ].includes(event.key)
      ) {
        event.preventDefault();
        const direction =
          event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 1;
        const nextIndex =
          event.key === "Home"
            ? 0
            : event.key === "End"
              ? tabs.length - 1
              : (index + direction + tabs.length) % tabs.length;
        const nextTab = document.getElementById(tabs[nextIndex][0]);
        nextTab?.focus();
        setActiveTab(tabs[nextIndex][1]);
      }
    });
  });
}

/** Initialize 3-stage SSE mode selector events */
function initStreamToggleEvents() {
  const container = document.getElementById("sseModeSelector");
  if (!container) return;

  const currentMode = typeof getSseMode === "function" ? getSseMode() : 2;
  if (typeof updateSseModeSelectorUI === "function") {
    updateSseModeSelectorUI(currentMode);
  }

  const buttons = Array.from(container.querySelectorAll(".sse-mode-btn"));
  buttons.forEach((btn, index) => {
    btn.addEventListener("keydown", (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (
        [
          "ArrowLeft",
          "ArrowRight",
          "ArrowUp",
          "ArrowDown",
          "Home",
          "End",
        ].includes(event.key)
      ) {
        event.preventDefault();
        const direction =
          event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 1;
        const nextIndex =
          event.key === "Home"
            ? 0
            : event.key === "End"
              ? buttons.length - 1
              : (index + direction + buttons.length) % buttons.length;
        const nextBtn = buttons[nextIndex];
        buttons.forEach((b, i) => {
          b.setAttribute("tabindex", i === nextIndex ? "0" : "-1");
        });
        nextBtn?.focus();
        nextBtn?.click();
      }
    });
  });

  container.addEventListener("click", (e) => {
    const btn = e.target.closest(".sse-mode-btn");
    if (!btn) return;
    const mode = parseInt(btn.dataset.mode, 10);
    if (!isNaN(mode) && typeof setSseMode === "function") {
      setSseMode(mode);
    }
  });
}

/** Initialize news refresh button */
function initNewsEvents() {
  document
    .getElementById("newsRefreshBtn")
    ?.addEventListener("click", forceRefreshNews);
}

/** Initialize navigation and settings button events */
function initNavigationEvents() {
  document.getElementById("settingsBtn")?.addEventListener("click", () => {
    window.location.href = "/settings";
  });
  // mobileSettingsBtn is a plain <a href="/settings"> link. Intercept plain left
  // clicks while preserving auxiliary navigation such as Ctrl/Cmd+click.
  document
    .getElementById("mobileSettingsBtn")
    ?.addEventListener("click", (event) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      ) {
        return;
      }
      event.preventDefault();
      window.location.href = "/settings";
    });
  document
    .getElementById("mobileAiPortfolioBtn")
    ?.addEventListener("click", () => {
      if (typeof setActiveTab === "function") {
        setActiveTab("portfolio");
      }
      const aiModeBtn = document.getElementById("pf-mode-ai");
      if (aiModeBtn) {
        aiModeBtn.click();
      }
      const pfWrapper = document.getElementById("portfolio-wrapper");
      if (pfWrapper) {
        pfWrapper.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
}

/** Initialize sync stocks button */
function initSyncEvents() {
  document
    .getElementById("syncStocksBtn")
    ?.addEventListener("click", handleSyncClick);
}

/** Handle sync stocks button click */
async function handleSyncClick() {
  const btn = document.getElementById("syncStocksBtn");
  if (btn) btn.disabled = true;
  showToast("🔄 株価を今すぐ同期しています...", "#6bb6ff");
  try {
    const result = await fetchInitialStocks(true);
    if (result === INITIAL_STOCKS_FETCH_RESULT.UPDATED) {
      showToast("✅ 株価の同期が完了しました", "#7dffb0");
    } else if (result === INITIAL_STOCKS_FETCH_RESULT.FAILED) {
      showToast("❌ 同期エラーが発生しました", "#ff7d7d");
    } else {
      showToast("ℹ️ 最新データの到着を待っています", "#6bb6ff");
    }
  } catch (_e) {
    showToast("❌ 同期エラーが発生しました", "#ff7d7d");
  } finally {
    if (btn) btn.disabled = false;
  }
}

/** Initialize bulk analyze button */
function initBulkAnalyzeEvents() {
  document
    .getElementById("bulkAnalyzeFavoritesBtn")
    ?.addEventListener("click", bulkAnalyzeFavorites);
}
/** Initialize visibility change handler: refresh stock data when the tab
 * regains focus and no live SSE stream is feeding updates.
 *
 * api_client.js already reconnects the SSE stream on visibilitychange, so a
 * full refresh is only needed when streaming is disabled (mode 0) or the
 * connection is down — without SSE, the 60s background poll is the only other
 * refresh, leaving data up to a minute stale after a tab switch.
 */
function initVisibilityHandler() {
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    const activeSource =
      sseState.stockEventSource ||
      (typeof sseApiClient !== "undefined" && sseApiClient
        ? sseApiClient.currentEventSource
        : null);
    const connectingState =
      typeof EventSource !== "undefined" ? EventSource.CONNECTING : 0;
    const openState = typeof EventSource !== "undefined" ? EventSource.OPEN : 1;
    const closedState =
      typeof EventSource !== "undefined" ? EventSource.CLOSED : 2;
    // SSE が OPEN なら api_client.js の再接続・ストリーム更新で十分 —
    // タブ復帰のたびに /api/stocks を全取得して再描画する必要はない。
    // ただし非表示中に届いた SSE は state だけ更新して DOM を触らないため、
    // 復帰時に一度だけ state から再描画する (静かな市場で更新が止まり、
    // 削除/追加カードが残留するのを防ぐ)。
    if (sseState.hiddenUpdatesPending) {
      ["us", "jp", "idx"].forEach((market) => {
        renderStocks(market, state.stocks[market]);
      });
      if (typeof updateTabCounts === "function") {
        updateTabCounts();
      }
      if (
        typeof document.querySelector === "function" &&
        document.querySelector(".tab.active")?.id === "tab-portfolio" &&
        typeof renderPortfolio === "function"
      ) {
        renderPortfolio();
      }
      if (
        state.indices &&
        Object.keys(state.indices).length > 0 &&
        typeof updateIndicesBar === "function"
      ) {
        updateIndicesBar(state.indices);
      }
      sseState.hiddenUpdatesPending = false;
    }
    if (activeSource && activeSource.readyState === openState) return;
    fetchInitialStocks();
    const isAlreadyResumingOrActive =
      (typeof sseApiClient !== "undefined" &&
        sseApiClient &&
        ((typeof sseApiClient.hasActiveSSE === "function" &&
          sseApiClient.hasActiveSSE()) ||
          Boolean(sseApiClient.isConnecting) ||
          sseApiClient.ssePendingReconnectTimeout !== null)) ||
      Boolean(
        activeSource &&
        (activeSource.readyState === openState ||
          activeSource.readyState === connectingState),
      );
    if (isAlreadyResumingOrActive) return;
    if (!activeSource || activeSource.readyState === closedState) {
      // api_client.js only *resumes* a paused stream; a fully disconnected
      // stream (e.g. max reconnect attempts reached while hidden) needs an
      // explicit restart. Mode 0 (disabled) and terminalized streams stay on
      // background polling.
      if (
        !sseState?.realtimeTerminalized &&
        typeof getSseMode === "function" &&
        getSseMode() !== 0
      ) {
        connectSSE();
      }
    }
  });
}

/** Handle ?q= URL parameter from heatmap page */
function handleUrlSearchParam() {
  const urlParams = new URLSearchParams(window.location.search);
  const qParam = urlParams.get("q");
  if (!qParam) return;
  const marketParam = (urlParams.get("market") || "").toLowerCase();
  const searchInput = DOM.get("searchInput");
  if (searchInput) {
    searchInput.value = qParam;
  }

  // Deep links from the browser extension must open the requested card, not
  // merely populate the search field. Rendering is asynchronous, so retry
  // briefly until the stock wrapper is available.
  // N20-06: guard the retry chain with a generation counter so a navigation
  // or a second ?q= handling cannot leave a stale chain touching the DOM up
  // to 10s later.
  const deepLinkGeneration = (handleUrlSearchParam._generation || 0) + 1;
  handleUrlSearchParam._generation = deepLinkGeneration;
  let attempts = 0;
  let fallbackSearchTriggered = false;
  let retryTimerId = null;
  const cancelDeepLinkSearch = () => {
    if (handleUrlSearchParam._generation === deepLinkGeneration) {
      handleUrlSearchParam._generation += 1;
    }
    if (retryTimerId !== null) {
      clearTimeout(retryTimerId);
      retryTimerId = null;
    }
  };
  if (
    typeof window !== "undefined" &&
    typeof window.addEventListener === "function"
  ) {
    window.addEventListener("pagehide", cancelDeepLinkSearch, { once: true });
  }
  if (searchInput && typeof searchInput.addEventListener === "function") {
    searchInput.addEventListener("input", cancelDeepLinkSearch, { once: true });
  }
  const openRequestedCard = () => {
    if (handleUrlSearchParam._generation !== deepLinkGeneration) return;
    retryTimerId = null;
    attempts += 1;
    const normalizedQ = qParam.trim().toUpperCase();
    const resolveForMarket = (market) => {
      const sym =
        typeof normalizeSymbolForMarketClient === "function"
          ? normalizeSymbolForMarketClient(normalizedQ, market)
          : market === "jp" && /^\d{3}[0-9A-Z]$/.test(normalizedQ)
            ? `${normalizedQ}.T`
            : normalizedQ;
      return getStockByKey(makeStockKey(market, sym));
    };
    const stock = marketParam
      ? resolveForMarket(marketParam)
      : ["us", "jp", "idx"].map(resolveForMarket).find(Boolean);
    if (stock) {
      const key = makeStockKey(stock.market, stock.symbol);
      const wrapper = findWrapperByStockKey(key);
      if (wrapper) {
        if (stock.market && typeof setActiveTab === "function") {
          setActiveTab(stock.market);
        }
        const searchResults = DOM.get("search-results");
        if (searchResults) searchResults.style.display = "none";
        if (searchInput) {
          searchInput.setAttribute?.("aria-expanded", "false");
          searchInput.removeAttribute?.("aria-activedescendant");
          if (
            typeof window !== "undefined" &&
            typeof window.Event === "function" &&
            typeof searchInput.dispatchEvent === "function"
          ) {
            searchInput.dispatchEvent(new window.Event("searchresultschange"));
          }
        }
        if (typeof window !== "undefined") {
          window.abortActiveSearch?.();
        }
        // The inline detail-panel is permanently hidden by CSS
        // (.detail-panel { display:none !important }); the detail drawer is
        // the real detail UI, so deep links must open the drawer — same path
        // as card clicks and the expand button.
        openStockDetailDrawer(getLatestStockForDrawer(stock, wrapper), wrapper);
        wrapper.scrollIntoView({ behavior: "smooth", block: "nearest" });
        cancelDeepLinkSearch();
        return;
      }
    }
    if (attempts === 2 && !fallbackSearchTriggered && searchInput) {
      fallbackSearchTriggered = true;
      searchStocks();
    }
    if (
      attempts < 40 &&
      handleUrlSearchParam._generation === deepLinkGeneration
    ) {
      retryTimerId = setTimeout(openRequestedCard, 250);
    }
  };
  retryTimerId = setTimeout(openRequestedCard, 600);
}

/** Main initialization - called once on DOMContentLoaded */
async function initializeApp() {
  initSearchEvents();

  await refreshCredentialState();
  if (!HAS_MISTRAL_API_KEY) {
    window.location.href = "/setup";
    return;
  }

  updateApiStatus();
  initNewsEvents();
  initNavigationEvents();
  initTabEvents();
  initBulkAnalyzeEvents();
  initSyncEvents();
  initStreamToggleEvents();
  initIndicesEvents();
  initVisibilityHandler();
  initPortfolioStepButtons();

  setActiveTab("us");
  setBulkAnalyzeStatus("");

  // Open the realtime stream immediately instead of waiting for the initial
  // /api/stocks GET (which can be slow on a cold yfinance cache) and the
  // portfolio snapshot. The SSE snapshot invalidates an in-flight initial
  // fetch, so it is the faster recovery path; the GET remains a cache-first
  // first paint.
  connectSSE();
  // 初回データ取得 — force=false でキャッシュから即座に表示し、
  // SSE が届けば invalidatePendingInitialStocksFetch() で上書きする。
  // force=true だと yfinance への不要なリクエストが発生し、
  // 429 レート制限のリスクが高まるため、初回はキャッシュ利用を優先する。
  void fetchInitialStocks(false)
    .then(async (result) => {
      if (result === INITIAL_STOCKS_FETCH_RESULT.FAILED) {
        logger.warn("Initial stock fetch failed; continuing with SSE recovery");
      }
      await loadPortfolioSnapshot();
    })
    .catch((error) => {
      // fetchInitialStocks normally returns a result value, but preserve the
      // startup path if an unexpected rendering error escapes it.
      logger.error("Unexpected initial stock fetch failure:", error);
    });
  loadIndicesLoop();
  loadTrending();
  if (typeof loadNews === "function") {
    void loadNews(false);
  }

  handleUrlSearchParam();
}

let _portfolioSnapshotGeneration = 0;
let _portfolioSnapshotAbortController = null;

function invalidatePendingPortfolioSnapshot() {
  _portfolioSnapshotGeneration += 1;
  if (_portfolioSnapshotAbortController) {
    _portfolioSnapshotAbortController.abort();
    _portfolioSnapshotAbortController = null;
  }
}

async function loadPortfolioSnapshot() {
  invalidatePendingPortfolioSnapshot();
  const requestGeneration = _portfolioSnapshotGeneration;
  const controller = new AbortController();
  _portfolioSnapshotAbortController = controller;
  try {
    const { data } = await apiFetch(
      "/api/stocks/portfolio/snapshot",
      { method: "POST", signal: controller.signal },
      { showToast: false },
    );
    if (
      requestGeneration !== _portfolioSnapshotGeneration ||
      controller.signal.aborted
    ) {
      return;
    }
    if (!data?.stocks) return;

    const currentStocks = state.stocks;
    const hasCurrentStocks =
      currentStocks &&
      ["us", "jp", "idx"].some(
        (m) => Array.isArray(currentStocks[m]) && currentStocks[m].length > 0,
      );

    if (!hasCurrentStocks) {
      state.updateStocks(
        mergeStocksWithExistingHistory(data.stocks, currentStocks, false, {
          preserveLiveQuotes: true,
        }),
      );
      const hasLoadedStocks = ["us", "jp", "idx"].some(
        (m) => Array.isArray(state.stocks?.[m]) && state.stocks[m].length > 0,
      );
      if (hasLoadedStocks) {
        if (typeof renderStocks === "function") {
          renderStocks("us", state.stocks.us);
          renderStocks("jp", state.stocks.jp);
          renderStocks("idx", state.stocks.idx);
        }
        if (typeof updateTabCounts === "function") {
          updateTabCounts();
        }
        ["us", "jp", "idx"].forEach((market) => {
          document
            .getElementById(`${market}-stocks`)
            ?.setAttribute("aria-busy", "false");
        });
        if (typeof sseState !== "undefined" && sseState) {
          sseState.skeletonShownAt = 0;
        }
        clearInitialSkeletonWatchdog();
        if (typeof scheduleHistoryPrefetchWarmup === "function") {
          scheduleHistoryPrefetchWarmup();
        }
      }
    } else {
      // Merge only portfolio holding fields onto the current live stock list
      // so concurrent add/delete/SSE updates are never overwritten by a stale
      // full snapshot.
      const mergedByMarket = { us: [], jp: [], idx: [] };
      const portfolioFields = [
        "shares",
        "avg_price",
        "avg_fx_rate",
        "portfolio_value",
        "portfolio_pl",
      ];
      const marketsWithNewRows = new Set();
      for (const market of ["us", "jp", "idx"]) {
        const snapRows = Array.isArray(data.stocks[market])
          ? data.stocks[market]
          : [];
        const snapBySymbol = new Map();
        for (const row of snapRows) {
          if (row && typeof row.symbol === "string") {
            snapBySymbol.set(row.symbol, row);
          }
        }
        const curRows = Array.isArray(currentStocks[market])
          ? currentStocks[market]
          : [];
        mergedByMarket[market] = curRows.map((cur) => {
          if (!cur || typeof cur.symbol !== "string") return cur;
          const snap = snapBySymbol.get(cur.symbol);
          if (!snap) return cur;
          const updated = { ...cur };
          for (const field of portfolioFields) {
            if (Object.prototype.hasOwnProperty.call(snap, field)) {
              updated[field] = snap[field];
            }
          }
          return updated;
        });
        // Do not drop snapshot-only rows: when /api/stocks failed but the
        // snapshot succeeded, a newly added holding exists only here, and
        // mapping over the stale current list would hide it until the next
        // full fetch.
        const knownSymbols = new Set(
          mergedByMarket[market]
            .filter((row) => row && typeof row.symbol === "string")
            .map((row) => row.symbol),
        );
        for (const row of snapRows) {
          if (
            row &&
            typeof row.symbol === "string" &&
            !knownSymbols.has(row.symbol)
          ) {
            mergedByMarket[market].push({ ...row, market });
            knownSymbols.add(row.symbol);
            marketsWithNewRows.add(market);
          }
        }
      }
      state.updateStocks(mergedByMarket);
      if (typeof renderStocks === "function") {
        for (const market of marketsWithNewRows) {
          renderStocks(market, state.stocks[market]);
        }
      }
    }
    if (document.querySelector(".tab.active")?.id === "tab-portfolio") {
      renderPortfolio();
    }
  } catch (error) {
    if (error?.name === "AbortError" || controller.signal.aborted) {
      return;
    }
    logger.warn("Failed to load portfolio snapshot:", error);
  } finally {
    if (_portfolioSnapshotAbortController === controller) {
      _portfolioSnapshotAbortController = null;
    }
  }
}

/** Initialize index bar pause button toggle */
function initIndicesEvents() {
  const indicesPauseBtn = document.getElementById("indices-pause-btn");
  if (indicesPauseBtn && !indicesPauseBtn._hasListener) {
    indicesPauseBtn._hasListener = true;
    indicesPauseBtn.addEventListener("click", () => {
      const wrapper = indicesPauseBtn.closest(".indices-bar-wrapper");
      if (!wrapper) return;
      const isPaused = wrapper.classList.toggle("paused");
      const icon = indicesPauseBtn.querySelector(".indices-pause-icon");
      if (icon) icon.textContent = isPaused ? "▶" : "⏸";
      indicesPauseBtn.setAttribute(
        "aria-label",
        isPaused
          ? "ティッカーの自動スクロールを再開"
          : "ティッカーの自動スクロールを停止",
      );
      indicesPauseBtn.setAttribute("aria-pressed", String(isPaused));
      indicesPauseBtn.classList.toggle("paused", isPaused);
    });
  }
}

document.addEventListener("DOMContentLoaded", initializeApp);

// A full /api/stocks response must never replace a fresher fetch or SSE update.
// The active request is aborted when superseded, and the generation check is
// retained because an abort can race with a response already being decoded.
let fetchInitialStocksGeneration = 0;
let fetchInitialStocksAbortController = null;
let initialSkeletonWatchdogId = null;

function clearInitialSkeletonWatchdog() {
  if (initialSkeletonWatchdogId !== null) {
    clearTimeout(initialSkeletonWatchdogId);
    initialSkeletonWatchdogId = null;
  }
}

function armInitialSkeletonWatchdog() {
  if (initialSkeletonWatchdogId !== null) return;
  const delay =
    typeof INITIAL_SKELETON_MAX_WAIT_MS !== "undefined"
      ? INITIAL_SKELETON_MAX_WAIT_MS
      : (typeof window !== "undefined" &&
          window.INITIAL_SKELETON_MAX_WAIT_MS) ||
        8000;
  initialSkeletonWatchdogId = setTimeout(() => {
    initialSkeletonWatchdogId = null;
    const stillSkeleton = document.querySelector(".skeleton-card") !== null;
    const stillNoData =
      (state.stocks.us?.length || 0) +
        (state.stocks.jp?.length || 0) +
        (state.stocks.idx?.length || 0) ===
      0;
    if (stillSkeleton && stillNoData) {
      renderInitialLoadingTimeoutState();
    }
  }, delay);
}

const INITIAL_STOCKS_FETCH_RESULT = Object.freeze({
  UPDATED: "updated",
  DEFERRED: "deferred",
  STALE: "stale",
  FAILED: "failed",
});

function isCurrentInitialStocksFetch(generation, abortController) {
  return (
    generation === fetchInitialStocksGeneration &&
    abortController === fetchInitialStocksAbortController &&
    !abortController.signal.aborted
  );
}

/**
 * Called by the SSE paths when they apply newer quote data.  Keep it on
 * window because api.js is loaded before this file and only invokes it later.
 */
function invalidatePendingInitialStocksFetch() {
  clearInitialSkeletonWatchdog();
  if (!fetchInitialStocksAbortController) return;
  fetchInitialStocksGeneration += 1;
  fetchInitialStocksAbortController.abort();
}

window.invalidatePendingInitialStocksFetch =
  invalidatePendingInitialStocksFetch;

async function fetchInitialStocks(force = false) {
  if (fetchInitialStocksAbortController) {
    fetchInitialStocksAbortController.abort();
  }
  const abortController = new AbortController();
  fetchInitialStocksAbortController = abortController;
  const myGeneration = ++fetchInitialStocksGeneration;
  try {
    const hasAnyCards = document.querySelectorAll(".stock-wrapper").length > 0;
    const hasSkeleton = document.querySelector(".skeleton-card") !== null;
    const noStateData =
      (state.stocks.us?.length || 0) +
        (state.stocks.jp?.length || 0) +
        (state.stocks.idx?.length || 0) ===
      0;
    if (!hasAnyCards && noStateData) {
      // connectSSE() may already have rendered skeletons. Arm the watchdog
      // regardless: previously it was skipped in exactly that startup path,
      // leaving a hung /api/stocks with skeletons forever.
      if (!hasSkeleton) renderSkeletons();
      armInitialSkeletonWatchdog();
    }

    const url = force ? "/api/stocks?force=true" : "/api/stocks";
    const { data } = await apiFetch(
      url,
      { signal: abortController.signal },
      { showToast: false },
    );
    if (!isCurrentInitialStocksFetch(myGeneration, abortController)) {
      logger.info("Ignoring stale /api/stocks response");
      return INITIAL_STOCKS_FETCH_RESULT.STALE;
    }
    if (!data) return INITIAL_STOCKS_FETCH_RESULT.DEFERRED;

    if (data.fetching) {
      logger.info(
        "Initial stocks still fetching; deferring render to SSE/next sync",
      );
      return INITIAL_STOCKS_FETCH_RESULT.DEFERRED;
    }

    handleYfinanceRateLimitStatus(data.is_yfinance_rate_limited);

    // Handle new response format { stocks: { us, jp, idx }, indices: { ... } }
    const stocksObj = data.stocks || data;
    const incomingData = {
      us: (stocksObj.us || []).map((s) => ({ ...s, market: "us" })),
      jp: (stocksObj.jp || []).map((s) => ({ ...s, market: "jp" })),
      idx: (stocksObj.idx || []).map((s) => ({ ...s, market: "idx" })),
    };
    // GET /api/stocks strips portfolio fields (H-3 security).
    // Merge with existing state to preserve portfolio data received via SSE.
    const stocks = mergeStocksWithExistingHistory(
      incomingData,
      state.stocks,
      false,
      { preserveLiveQuotes: !force },
    );
    state.updateStocks(stocks);

    if (data.indices) {
      if (typeof advanceIndicesFetchGeneration === "function") {
        advanceIndicesFetchGeneration();
      }
      updateIndicesBar(data.indices);
    }

    renderStocks("us", state.stocks.us);
    renderStocks("jp", state.stocks.jp);
    renderStocks("idx", state.stocks.idx);
    updateTabCounts();
    ["us", "jp", "idx"].forEach((market) => {
      document
        .getElementById(`${market}-stocks`)
        ?.setAttribute("aria-busy", "false");
    });
    sseState.skeletonShownAt = 0;
    clearInitialSkeletonWatchdog();
    scheduleHistoryPrefetchWarmup();

    // ポートフォリオタブが表示されている場合は再描画
    if (document.querySelector(".tab.active")?.id === "tab-portfolio") {
      renderPortfolio();
    }
    return INITIAL_STOCKS_FETCH_RESULT.UPDATED;
  } catch (e) {
    if (!isCurrentInitialStocksFetch(myGeneration, abortController)) {
      logger.info("Ignoring stale /api/stocks failure");
      return INITIAL_STOCKS_FETCH_RESULT.STALE;
    }
    if (e?.name === "AbortError") {
      return INITIAL_STOCKS_FETCH_RESULT.STALE;
    }
    logger.warn("Init fetch err:", e);
    // (L18, 2026-11-07 review) this terminal outcome must reset the skeleton
    // session timestamp: renderSkeletons only stamps when falsy, so a stale
    // value let the SSE watchdog flip the NEXT session's fresh skeletons to
    // the timeout state well before the intended window.
    sseState.skeletonShownAt = 0;
    clearInitialSkeletonWatchdog();
    const hasAnyCards = document.querySelectorAll(".stock-wrapper").length > 0;
    const hasStateData =
      (state.stocks.us?.length || 0) +
        (state.stocks.jp?.length || 0) +
        (state.stocks.idx?.length || 0) >
      0;
    if (hasAnyCards || hasStateData) {
      // A failed refresh is not "there is no data": keep the healthy board
      // (or rebuild it from state) and surface a non-destructive warning.
      if (!hasAnyCards && hasStateData) {
        renderStocks("us", state.stocks.us);
        renderStocks("jp", state.stocks.jp);
        renderStocks("idx", state.stocks.idx);
        updateTabCounts();
      }
      ["us", "jp", "idx"].forEach((market) => {
        document
          .getElementById(`${market}-stocks`)
          ?.setAttribute("aria-busy", "false");
      });
      showToast(
        "⚠️ 株価データの更新に失敗しました。表示中のデータを継続します。",
        "#ffd166",
      );
      return INITIAL_STOCKS_FETCH_RESULT.FAILED;
    }
    ["us", "jp", "idx"].forEach((market) => {
      const container = document.getElementById(`${market}-stocks`);
      if (!container) return;
      container.setAttribute("aria-busy", "false");
      container.querySelectorAll(".stock-wrapper").forEach((w) => {
        if (
          typeof currentDrawerActiveWrapper !== "undefined" &&
          currentDrawerActiveWrapper === w &&
          typeof closeStockDetailDrawer === "function"
        ) {
          closeStockDetailDrawer();
        }
        w.querySelectorAll("canvas").forEach((canvas) => destroyChart(canvas));
        if (cardIntersectionObserver) {
          cardIntersectionObserver.unobserve(w);
        }
        unregisterWrapper(w.dataset.stockKey, w);
      });
      container.textContent = "";
      const error = createEl("div", "no-results data-error-state");
      error.style.gridColumn = "1 / -1";
      error.appendChild(
        createEl("strong", "", "株価データを取得できませんでした"),
      );
      error.appendChild(
        document.createTextNode("。通信状態を確認して再試行してください。"),
      );
      const retry = createEl("button", "retry-btn", "再試行");
      retry.type = "button";
      retry.addEventListener("click", () => fetchInitialStocks(force));
      error.appendChild(retry);
      container.appendChild(error);
    });
    return INITIAL_STOCKS_FETCH_RESULT.FAILED;
  } finally {
    if (fetchInitialStocksAbortController === abortController) {
      fetchInitialStocksAbortController = null;
    }
  }
}

async function loadTrending() {
  try {
    const { data } = await apiFetch("/api/trending", {}, { showToast: false });
    if (data.trending && Array.isArray(data.trending)) {
      renderTrendingBadges(data.trending);
    }
  } catch (e) {
    logger.warn("Failed to load trending", e);
  }
}

function renderTrendingBadges(trendingList) {
  const container = DOM.get("trending-list");
  const area = DOM.get("trending-area");
  if (!container || !area) return;

  if (!trendingList || trendingList.length === 0) {
    area.style.display = "none";
    return;
  }

  area.style.display = "flex";
  container.textContent = "";
  const fragment = document.createDocumentFragment();
  trendingList.forEach((t) => {
    const badge = document.createElement("span");
    badge.className = "trending-badge";
    badge.textContent = t;
    fragment.appendChild(badge);
  });
  container.appendChild(fragment);
}

// -----------------------------------------------------
// Portfolio Modal Logic
// -----------------------------------------------------
let _currentPfStock = null;
let _pfSharesHandler = null;
let _pfPriceHandler = null;
let _pfFxRateHandler = null;
let _pfStepButtonsInitialized = false;

function updatePortfolioModalTotalCost() {
  const sharesInput = DOM.get("pf-shares-input");
  const priceInput = DOM.get("pf-price-input");
  const fxInput = DOM.get("pf-fx-rate-input");
  const costDisplay = DOM.get("pf-modal-total-cost");
  if (!sharesInput || !priceInput || !costDisplay) return;

  const parsedShares = parseFloat(sharesInput.value);
  const parsedPrice = parseFloat(priceInput.value);
  const shares = Number.isFinite(parsedShares) ? parsedShares : 0;
  const price = Number.isFinite(parsedPrice) ? parsedPrice : 0;
  const total = shares * price;
  if (!Number.isFinite(total)) {
    // Overflowed / non-finite products (e.g. 1e308 * 1e308) must not be
    // rendered as "Infinity円"; keep the preview placeholder instead.
    costDisplay.textContent = "--";
    return;
  }

  const isUs =
    _currentPfStock &&
    (_currentPfStock.market === "us" || _currentPfStock.currency === "USD");

  if (isUs) {
    const fxVal = parseFloat(fxInput?.value);
    const stateRate =
      typeof state !== "undefined" ? Number(state.exchangeRate) : NaN;
    const windowStateRate =
      typeof window !== "undefined" ? Number(window.state?.exchangeRate) : NaN;
    const fxRate =
      Number.isFinite(fxVal) && fxVal > 0
        ? fxVal
        : Number.isFinite(stateRate) && stateRate > 1.0
          ? stateRate
          : Number.isFinite(windowStateRate) && windowStateRate > 1.0
            ? windowStateRate
            : 150;
    const jpyEstimated = Math.round(total * fxRate);
    const usdFormatted = total.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const jpyFormatted = Number.isFinite(jpyEstimated)
      ? jpyEstimated.toLocaleString(undefined)
      : "--";
    costDisplay.textContent = `$${usdFormatted} (約${jpyFormatted}円)`;
  } else {
    costDisplay.textContent = `${total.toLocaleString(undefined, {
      minimumFractionDigits: 0,
      maximumFractionDigits: 2,
    })}円`;
  }
}

function initPortfolioStepButtons() {
  if (_pfStepButtonsInitialized) return;
  _pfStepButtonsInitialized = true;

  document.querySelectorAll("#portfolioModal .pf-step-btn").forEach((btn) => {
    btn.onclick = () => {
      const targetId = btn.getAttribute("data-target");
      const step = parseFloat(btn.getAttribute("data-step") || "0");
      const input = targetId ? document.getElementById(targetId) : null;
      if (input) {
        let val = parseFloat(input.value) || 0;
        let increment = step;

        // Dynamically adjust step for price based on current value magnitude
        if (targetId === "pf-price-input") {
          if (val > 1000) increment = step * 100;
          else if (val > 100) increment = step * 10;
          else if (val < 10) increment = step * 0.1;
        } else {
          // shares step is 1 unless it's very large
          if (val > 1000) increment = step * 100;
          else if (val > 100) increment = step * 10;
        }

        val = Math.max(0, val + increment);
        input.value = parseFloat(val.toPrecision(12));
        input.dispatchEvent(new window.Event("input", { bubbles: true }));
        updatePortfolioModalTotalCost();
      }
    };
  });
}

function openPortfolioModal(stockKey) {
  const stock = getStockByKey(stockKey);
  if (!stock) return;
  _currentPfStock = stock;
  const myModalGen = (openPortfolioModal._openGen =
    (openPortfolioModal._openGen || 0) + 1);

  initPortfolioStepButtons();

  const sharesInput = DOM.get("pf-shares-input");
  const priceInput = DOM.get("pf-price-input");
  const fxInput = DOM.get("pf-fx-rate-input");

  if (_pfSharesHandler && sharesInput)
    sharesInput.removeEventListener("input", _pfSharesHandler);
  if (_pfPriceHandler && priceInput)
    priceInput.removeEventListener("input", _pfPriceHandler);
  if (_pfFxRateHandler && fxInput)
    fxInput.removeEventListener("input", _pfFxRateHandler);

  _pfSharesHandler = updatePortfolioModalTotalCost;
  _pfPriceHandler = updatePortfolioModalTotalCost;
  _pfFxRateHandler = updatePortfolioModalTotalCost;

  openModal("portfolioModal", () => {
    DOM.get("pf-modal-symbol").textContent = `${stock.symbol} - ${stock.name}`;
    DOM.get("pf-shares-input").value = toFiniteNumber(stock.shares, 0);
    DOM.get("pf-price-input").value = toFiniteNumber(stock.avg_price, 0);
    if (fxInput) {
      const savedFxRate = toFiniteNumber(stock.avg_fx_rate, 0);
      fxInput.value =
        stock.avg_fx_rate !== undefined &&
        stock.avg_fx_rate !== null &&
        savedFxRate > 0
          ? savedFxRate
          : "";
    }
    updatePortfolioModalTotalCost();
  });

  sharesInput?.addEventListener("input", _pfSharesHandler);
  priceInput?.addEventListener("input", _pfPriceHandler);
  fxInput?.addEventListener("input", _pfFxRateHandler);

  const saveBtn = DOM.get("savePortfolioBtn");
  saveBtn.disabled = false;
  saveBtn.onclick = async () => {
    saveBtn.disabled = true;
    try {
      const sharesInput = DOM.get("pf-shares-input")?.value;
      const avgPriceInput = DOM.get("pf-price-input")?.value;
      const fxRateInput = DOM.get("pf-fx-rate-input")?.value;

      const sharesParsed = parseRequiredNonNegativeNumber(
        sharesInput,
        "保有数",
      );
      if (!sharesParsed.ok) {
        showToast(`❌ ${sharesParsed.error}`, "#ff7d7d");
        return;
      }
      const avgPriceParsed = parseRequiredNonNegativeNumber(
        avgPriceInput,
        "平均取得単価",
      );
      if (!avgPriceParsed.ok) {
        showToast(`❌ ${avgPriceParsed.error}`, "#ff7d7d");
        return;
      }
      const fxRateParsed =
        fxRateInput && fxRateInput.trim() !== ""
          ? parseRequiredNonNegativeNumber(fxRateInput, "決済時為替レート")
          : { ok: true, value: null };
      if (!fxRateParsed.ok) {
        showToast(`❌ ${fxRateParsed.error}`, "#ff7d7d");
        return;
      }
      if (fxRateParsed.value !== null && fxRateParsed.value <= 0) {
        showToast(
          "❌ 決済時為替レートは0より大きい数値を入力してください",
          "#ff7d7d",
        );
        return;
      }

      const requestBody = {
        symbol: stock.symbol,
        market: stock.market,
        shares: sharesParsed.value,
        avg_price: avgPriceParsed.value,
        // Always send the field: null is an explicit "clear the saved FX
        // basis", while omission means "leave it unchanged" on the server.
        // The previous omission-on-empty form made an unrelated shares/price
        // update silently delete a stored avg_fx_rate.
        avg_fx_rate: fxRateParsed.value,
      };

      if (typeof invalidatePendingPortfolioSnapshot === "function") {
        invalidatePendingPortfolioSnapshot();
      }
      const res = await csrfFetch("/api/stocks/portfolio", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(requestBody),
      });
      const payload = await res.json().catch(() => ({}));
      if (res.ok && !payload.error) {
        showToast("✅ ポートフォリオを更新しました", "#7dffb0");
        if (Array.isArray(payload?.warnings) && payload.warnings.length > 0) {
          payload.warnings.forEach((w) => {
            if (typeof w === "string" && w.trim()) {
              showToast(`⚠️ ${w.trim()}`, "#ffd166");
            }
          });
        }
        if (myModalGen === openPortfolioModal._openGen) {
          closeModal("portfolioModal");
        }
        // Immediately update local state so portfolio data is not lost
        // when fetchInitialStocks() receives stripped data from GET /api/stocks.
        const market = stock.market;
        const list = state.stocks[market];
        if (Array.isArray(list)) {
          const idx = list.findIndex((s) => s.symbol === stock.symbol);
          if (idx !== -1) {
            const updated = {
              ...list[idx],
              shares: sharesParsed.value,
              avg_price: avgPriceParsed.value,
            };
            const canTrackAvgFx = String(market || "").toLowerCase() === "us";
            if (
              canTrackAvgFx &&
              fxRateParsed.value !== null &&
              fxRateParsed.value > 0
            ) {
              updated.avg_fx_rate = fxRateParsed.value;
            } else {
              delete updated.avg_fx_rate;
            }
            // Keep the O(1) lookup index pointing at the replacement object;
            // a bare list[idx] assignment leaves getStockByKey() stale.
            state.replaceStock(market, stock.symbol, updated);
            if (typeof renderStocks === "function") {
              renderStocks(market, state.stocks[market]);
            }
            if (
              document.querySelector(".tab.active")?.id === "tab-portfolio" &&
              typeof renderPortfolio === "function"
            ) {
              renderPortfolio();
            }
          }
        }
        // Force refresh data
        fetchInitialStocks();
      } else {
        const detailReason = payload?.details?.reason
          ? String(payload.details.reason)
          : "";
        const msg =
          detailReason ||
          (payload?.error
            ? String(payload.error)
            : payload?.message
              ? String(payload.message)
              : "更新に失敗しました");
        showToast(`❌ ${msg}`, "#ff7d7d");
      }
    } catch (_e) {
      showToast("❌ 通信エラー", "#ff7d7d");
    } finally {
      if (myModalGen === openPortfolioModal._openGen) {
        saveBtn.disabled = false;
      }
    }
  };
}

document
  .getElementById("closePortfolioModal")
  ?.addEventListener("click", () => {
    closeModal("portfolioModal");
  });

// -----------------------------------------------------
// Alerts Logic
// -----------------------------------------------------
function getAlertsConfig() {
  const cloneMap = (source) => {
    const copy = {};
    if (!source || typeof source !== "object" || Array.isArray(source)) {
      return copy;
    }
    for (const [k, v] of Object.entries(source)) {
      copy[k] = v && typeof v === "object" && !Array.isArray(v) ? { ...v } : v;
    }
    return copy;
  };
  let rawStr;
  try {
    rawStr = localStorage.getItem("userAlerts") || "{}";
  } catch {
    return {};
  }
  const cache =
    getAlertsConfig._alertsCache ||
    (getAlertsConfig._alertsCache = { raw: null, obj: null });
  if (cache.obj === null || rawStr !== cache.raw) {
    try {
      const parsed = JSON.parse(rawStr);
      cache.obj =
        parsed && typeof parsed === "object" && !Array.isArray(parsed)
          ? parsed
          : {};
    } catch {
      cache.obj = {};
    }
    cache.raw = rawStr;
  }
  return cloneMap(cache.obj);
}
function normalizeAlertsConfig(cfg) {
  const normalized = {};
  if (cfg && typeof cfg === "object" && !Array.isArray(cfg)) {
    for (const [k, v] of Object.entries(cfg)) {
      normalized[k] =
        v && typeof v === "object" && !Array.isArray(v) ? { ...v } : v;
    }
  }
  const serialized = JSON.stringify(normalized);
  if (typeof getAlertsConfig === "function") {
    getAlertsConfig._alertsCache = { raw: serialized, obj: normalized };
  }
  return serialized;
}
function saveAlertsConfig(cfg) {
  try {
    localStorage.setItem("userAlerts", normalizeAlertsConfig(cfg));
  } catch (_e) {
    // storage full or blocked — degrade gracefully
  }
}

function openAlertModal(stockKey) {
  const stock = getStockByKey(stockKey);
  if (!stock) return;
  const cfg = getAlertsConfig()[stockKey] || {};

  openModal("alertModal", () => {
    DOM.get("alert-modal-symbol").textContent =
      `${stock.symbol} - アラート設定`;
    DOM.get("alert-price-up").value = cfg.priceUp ?? "";
    DOM.get("alert-price-down").value = cfg.priceDown ?? "";
    DOM.get("alert-ma-cross").checked = !!cfg.maCross;
  });

  if ("Notification" in window && Notification.permission === "default") {
    Promise.resolve(Notification.requestPermission()).catch(() => {});
  }

  const saveBtn = DOM.get("saveAlertBtn");
  saveBtn.onclick = () => {
    const upParsed = parseOptionalNonNegativeNumber(
      DOM.get("alert-price-up")?.value,
      "目標到達価格",
    );
    if (!upParsed.ok) {
      showToast(`❌ ${upParsed.error}`, "#ff7d7d");
      return;
    }
    const downParsed = parseOptionalNonNegativeNumber(
      DOM.get("alert-price-down")?.value,
      "下落価格",
    );
    if (!downParsed.ok) {
      showToast(`❌ ${downParsed.error}`, "#ff7d7d");
      return;
    }

    const alerts = getAlertsConfig();
    alerts[stockKey] = {
      priceUp: upParsed.value,
      priceDown: downParsed.value,
      maCross: DOM.get("alert-ma-cross").checked,
      triggeredUp: false,
      triggeredDown: false,
      triggeredMaCrossUp: false,
      triggeredMaCrossDown: false,
    };
    saveAlertsConfig(alerts);
    showToast("✅ アラート設定を保存しました", "#7dffb0");
    closeModal("alertModal");
  };
}

DOM.get("closeAlertModal")?.addEventListener("click", () => {
  closeModal("alertModal");
});

// window click to close modals and search results
window.addEventListener("click", (e) => {
  ["portfolioModal", "alertModal"].forEach((id) => {
    const m = document.getElementById(id);
    if (e.target === m) {
      closeModal(id);
    }
  });

  const searchInput = DOM.get("searchInput");
  const searchBtn = DOM.get("searchBtn");
  const searchResults = DOM.get("search-results");
  const isSearchResultsVisible =
    searchResults &&
    (typeof window.getComputedStyle === "function"
      ? window.getComputedStyle(searchResults).display !== "none"
      : Boolean(
          searchResults.style.display && searchResults.style.display !== "none",
        ));
  if (isSearchResultsVisible) {
    // Exclude both searchInput and searchBtn from triggering searchResults close.
    // Also check if searchBtn contains the target (in case it has child elements).
    const clickedSearchBtn =
      searchBtn === e.target || searchBtn?.contains(e.target);
    const clickedSearchInput =
      searchInput === e.target || searchInput?.contains(e.target);
    const clickedInsideResults = searchResults.contains(e.target);

    if (!clickedInsideResults && !clickedSearchInput && !clickedSearchBtn) {
      searchResults.style.display = "none";
      if (searchInput) {
        searchInput.setAttribute?.("aria-expanded", "false");
        searchInput.removeAttribute?.("aria-activedescendant");
        if (
          typeof CustomEvent === "function" &&
          typeof searchInput.dispatchEvent === "function"
        ) {
          searchInput.dispatchEvent(new CustomEvent("searchresultschange"));
        }
      }
    }
  }
});

function showBrowserNotification(title, body) {
  if (!("Notification" in window)) return;
  if (Notification.permission === "granted") {
    try {
      new Notification(title, {
        body: body,
        icon: "/static/favicon.ico",
      });
    } catch (e) {
      // Some platforms expose Notification/permission but make the
      // constructor illegal (e.g. Chrome on Android). A best-effort alert
      // must never abort the caller's price/UI update.
      console.warn("Browser notification could not be shown:", e);
    }
  }
}

function checkAlerts(stock, oldPrice) {
  if (
    !stock ||
    typeof stock.price !== "number" ||
    !Number.isFinite(stock.price)
  )
    return;
  if (typeof oldPrice !== "number" || !Number.isFinite(oldPrice)) return;
  const stockKey = makeStockKey(stock.market, stock.symbol);
  const cfg = getAlertsConfig()[stockKey];
  if (!cfg) return;
  let updateRequired = false;

  const currentPrice = stock.price;

  const hasPriceUp =
    typeof cfg.priceUp === "number" && Number.isFinite(cfg.priceUp);
  const hasPriceDown =
    typeof cfg.priceDown === "number" && Number.isFinite(cfg.priceDown);

  if (hasPriceUp && !cfg.triggeredUp && currentPrice >= cfg.priceUp) {
    const msg = `目標価格 (${cfg.priceUp}) に到達しました！ 現在値: ${currentPrice}`;
    showToast(`🔔 【${stock.symbol}】 ${msg}`, "#7dffb0");
    showBrowserNotification(`価格アラート: ${stock.symbol}`, msg);
    cfg.triggeredUp = true;
    updateRequired = true;
  } else if (hasPriceUp && cfg.triggeredUp && currentPrice < cfg.priceUp) {
    // リセット
    cfg.triggeredUp = false;
    updateRequired = true;
  }

  if (hasPriceDown && !cfg.triggeredDown && currentPrice <= cfg.priceDown) {
    const msg = `設定価格 (${cfg.priceDown}) を下回りました。 現在値: ${currentPrice}`;
    showToast(`📉 【${stock.symbol}】 ${msg}`, "#ff7d7d");
    showBrowserNotification(`価格アラート: ${stock.symbol}`, msg);
    cfg.triggeredDown = true;
    updateRequired = true;
  } else if (
    hasPriceDown &&
    cfg.triggeredDown &&
    currentPrice > cfg.priceDown
  ) {
    cfg.triggeredDown = false;
    updateRequired = true;
  }

  // MA Cross Check
  if (cfg.maCross) {
    const history = stock.chart_data;
    if (Array.isArray(history) && history.length > 0) {
      // chart_data entries may be numbers or malformed (see stockRenderHash /
      // drawSparkline which guard "typeof point === number"). Reading .ma5
      // from a null entry threw and aborted the whole SSE update pass.
      const lastPoint = history[history.length - 1];
      const ma5 =
        lastPoint && typeof lastPoint === "object" ? lastPoint.ma5 : undefined;
      if (typeof ma5 === "number" && Number.isFinite(ma5) && ma5 > 0) {
        if (oldPrice < ma5 && currentPrice >= ma5) {
          if (!cfg.triggeredMaCrossUp) {
            const msg = `5日移動平均線を上抜けました！`;
            showToast(`🚀 【${stock.symbol}】 ${msg}`, "#ffcc66");
            showBrowserNotification(`テクニカルアラート: ${stock.symbol}`, msg);
            cfg.triggeredMaCrossUp = true;
            cfg.triggeredMaCrossDown = false;
            updateRequired = true;
          }
        } else if (oldPrice > ma5 && currentPrice <= ma5) {
          if (!cfg.triggeredMaCrossDown) {
            const msg = `5日移動平均線を下抜けました。`;
            showToast(`⚠️ 【${stock.symbol}】 ${msg}`, "#ffcc66");
            showBrowserNotification(`テクニカルアラート: ${stock.symbol}`, msg);
            cfg.triggeredMaCrossDown = true;
            cfg.triggeredMaCrossUp = false;
            updateRequired = true;
          }
        } else {
          if (cfg.triggeredMaCrossUp && currentPrice < ma5) {
            cfg.triggeredMaCrossUp = false;
            updateRequired = true;
          }
          if (cfg.triggeredMaCrossDown && currentPrice > ma5) {
            cfg.triggeredMaCrossDown = false;
            updateRequired = true;
          }
        }
      }
    }
  }

  if (updateRequired) {
    const alerts = getAlertsConfig();
    alerts[stockKey] = cfg;
    saveAlertsConfig(alerts);
  }
}

// Cleanup pending initial stocks fetch request on page unload/pagehide
if (
  typeof window !== "undefined" &&
  typeof window.addEventListener === "function"
) {
  const cleanupInitialStocksFetch = () => {
    clearInitialSkeletonWatchdog();
    invalidatePendingInitialStocksFetch();
    invalidatePendingPortfolioSnapshot();
  };
  window.addEventListener("beforeunload", cleanupInitialStocksFetch);
  window.addEventListener("pagehide", cleanupInitialStocksFetch);
}

// showToastはutils.jsで定義済み（全ページ共通）
// #endregion Initialization
