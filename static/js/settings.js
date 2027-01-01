/**
 * Settings page controller.
 * Manages stock list CRUD, drag-and-drop reordering, and custom AI prompt.
 * All DOM manipulation uses safe APIs (textContent, createElement) - no innerHTML.
 */

// DEFAULT_SYMBOLS and APP_CONFIG are initialized by config_init.js

const dragInitialized = new Set();
const STOCKS_LOAD_RETRY_DELAY_MS = 1500;
const STOCKS_LOAD_MAX_RETRIES = 8;
let stocksLoadRetryTimer = null;
let stocksLoadAbortController = null;
let stocksLoadGeneration = 0;
let credentialsAbortController = null;
let credentialsStateGeneration = 0;
let verifyMistralAbortController = null;
let verifyOpenAIAbortController = null;
let _currentCredentialsData = null;
// 移動操作の多重実行ガード: 連打で同一スワップが2回適用されるのを防ぐ。
const stocksMoveInFlight = new Set();
// 並行移動中の各リクエストの中断トークン。別銘柄の移動を後続クリックが
// abortすると先の移動が AbortError で黙って失われるため、開始時の abort は
// 行わず pagehide 時にまとめて中断する。
const stocksMoveAbortControllers = new Set();
// 全銘柄初期化の多重実行ガード: 確認クリック中に再度クリックすると
// 2 本目の POST が走っていた (FE-03)。
let resetAllStocksInFlight = false;

// getSortOrder は utils.js で定義済み(全ページ共通)。
// saveSortOrder は本ページで使う localStorage 保存ユーティリティ。
function saveSortOrder(market, order) {
  try {
    localStorage.setItem(`sort_${market}`, JSON.stringify(order));
  } catch (_e) {
    // storage full or blocked — degrade gracefully
  }
}

function sortIndex(order, symbol) {
  const idx = order.indexOf(symbol);
  return idx === -1 ? Number.MAX_SAFE_INTEGER : idx;
}

// escapeHtml関数は index.js から利用可能

function ensureDragContainer(container, market) {
  if (dragInitialized.has(market)) return;
  container.addEventListener("dragover", (e) => {
    e.preventDefault();
    const after = getDragAfterElement(container, e.clientY);
    const dragging = container.querySelector(".stock-item.dragging");
    if (!dragging) return;
    if (after == null) container.appendChild(dragging);
    else container.insertBefore(dragging, after);
  });
  dragInitialized.add(market);
}

function renderStocksLoading() {
  ["us", "jp", "idx"].forEach((market) => {
    const listEl = document.getElementById(`${market}-list`);
    if (!listEl) return;
    listEl.textContent = "";
    const loading = document.createElement("li");
    loading.className = "empty-message";
    loading.textContent = "銘柄データを準備中です...";
    listEl.appendChild(loading);
  });
}

function renderStocksError(message) {
  ["us", "jp", "idx"].forEach((market) => {
    const listEl = document.getElementById(`${market}-list`);
    if (!listEl) return;
    listEl.textContent = "";
    const error = document.createElement("li");
    error.className = "empty-message";
    error.textContent = message;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "retry-btn";
    retry.textContent = "再試行";
    retry.addEventListener("click", () => loadStocks(0));
    error.appendChild(document.createTextNode(" "));
    error.appendChild(retry);
    listEl.appendChild(error);
  });
}

async function loadStocks(retryAttempt = 0) {
  const requestGeneration = ++stocksLoadGeneration;
  if (stocksLoadAbortController) stocksLoadAbortController.abort();
  if (stocksLoadRetryTimer) {
    clearTimeout(stocksLoadRetryTimer);
    stocksLoadRetryTimer = null;
  }
  const abortController = new AbortController();
  stocksLoadAbortController = abortController;

  try {
    const { data } = await apiFetch(
      "/api/stocks",
      { signal: abortController.signal },
      { showToast: false },
    );
    if (requestGeneration !== stocksLoadGeneration) return;
    if (data?.fetching) {
      renderStocksLoading();
      if (retryAttempt >= STOCKS_LOAD_MAX_RETRIES) {
        const message =
          "銘柄データの準備に時間がかかっています。しばらくして再度お試しください。";
        showSettingsMessage(message);
        renderStocksError(message);
        return;
      }
      stocksLoadRetryTimer = setTimeout(() => {
        if (requestGeneration === stocksLoadGeneration) {
          loadStocks(retryAttempt + 1);
        }
      }, STOCKS_LOAD_RETRY_DELAY_MS);
      return;
    }
    const getDefaultSymbolsForMarket = (marketKey) =>
      typeof DEFAULT_SYMBOLS !== "undefined" &&
      Array.isArray(DEFAULT_SYMBOLS?.[marketKey])
        ? DEFAULT_SYMBOLS[marketKey]
        : [];
    const stocksObj = data.stocks || data;
    const userUS = (stocksObj.us || []).filter(
      (s) => !getDefaultSymbolsForMarket("us").includes(s.symbol),
    );
    const userJP = (stocksObj.jp || []).filter(
      (s) => !getDefaultSymbolsForMarket("jp").includes(s.symbol),
    );
    const userIdx = (stocksObj.idx || []).filter(
      (s) => !getDefaultSymbolsForMarket("idx").includes(s.symbol),
    );
    renderList("us", userUS);
    renderList("jp", userJP);
    renderList("idx", userIdx);
  } catch (e) {
    if (
      requestGeneration !== stocksLoadGeneration ||
      e?.name === "AbortError"
    ) {
      return;
    }
    logger.error("Failed to load stocks:", e);
    const message =
      "銘柄リストの取得に失敗しました。しばらくして再度お試しください。";
    showSettingsMessage(message);
    renderStocksError(message);
  }
}

function renderList(market, stocks) {
  const listEl = document.getElementById(`${market}-list`);
  if (!listEl) return;
  listEl.textContent = "";
  ensureDragContainer(listEl, market);
  if (!stocks.length) {
    const empty = document.createElement("li");
    empty.className = "empty-message";
    empty.textContent = "追加銘柄はありません";
    listEl.appendChild(empty);
    return;
  }
  const order = getSortOrder(market);
  const sorted = [...stocks].sort(
    (a, b) => sortIndex(order, a.symbol) - sortIndex(order, b.symbol),
  );
  sorted.forEach((stock) => {
    const li = document.createElement("li");
    li.className = "stock-item";
    li.draggable = true;
    li.dataset.symbol = stock.symbol;

    const left = document.createElement("div");
    left.className = "stock-left";

    const handle = document.createElement("span");
    handle.className = "drag-handle";
    handle.textContent = "☰";
    left.appendChild(handle);

    const symbolEl = document.createElement("span");
    symbolEl.className = "stock-symbol";
    symbolEl.textContent = stock.symbol || "";
    left.appendChild(symbolEl);

    const nameEl = document.createElement("span");
    nameEl.className = "stock-name";
    nameEl.textContent = stock.name || "";
    left.appendChild(nameEl);

    const deleteBtn = document.createElement("button");
    deleteBtn.className = "delete-btn";
    deleteBtn.type = "button";
    deleteBtn.textContent = "削除";
    deleteBtn.setAttribute("aria-label", `${stock.symbol} を削除`);

    const moveUpBtn = document.createElement("button");
    moveUpBtn.className = "stock-move-btn stock-move-up";
    moveUpBtn.type = "button";
    moveUpBtn.textContent = "▲";
    moveUpBtn.setAttribute("aria-label", `${stock.symbol} を上に移動`);
    moveUpBtn.setAttribute("title", `${stock.symbol} を上に移動`);

    const moveDownBtn = document.createElement("button");
    moveDownBtn.className = "stock-move-btn stock-move-down";
    moveDownBtn.type = "button";
    moveDownBtn.textContent = "▼";
    moveDownBtn.setAttribute("aria-label", `${stock.symbol} を下に移動`);
    moveDownBtn.setAttribute("title", `${stock.symbol} を下に移動`);

    const controls = document.createElement("div");
    controls.className = "stock-controls";
    controls.appendChild(moveUpBtn);
    controls.appendChild(moveDownBtn);
    controls.appendChild(deleteBtn);

    li.appendChild(left);
    li.appendChild(controls);

    addDragEvents(listEl, li, market);
    deleteBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      attachInlineDeleteConfirm(controls, deleteBtn, () =>
        executeDeleteStock(market, stock.symbol),
      );
    });
    moveUpBtn.addEventListener("click", () =>
      moveStock(market, stock.symbol, -1),
    );
    moveDownBtn.addEventListener("click", () =>
      moveStock(market, stock.symbol, 1),
    );
    listEl.appendChild(li);
  });
}

async function moveStock(market, symbol, direction) {
  // 連打で同一スワップが2回適用されるのを防ぐ(非同期待機中の再入を遮断)。
  const moveKey = `${market}:${symbol}`;
  if (stocksMoveInFlight.has(moveKey)) return;
  stocksMoveInFlight.add(moveKey);
  const moveController =
    typeof AbortController === "function" ? new AbortController() : null;
  if (moveController) stocksMoveAbortControllers.add(moveController);
  moveStock._abortController = moveController;
  try {
    const stocksObj = await fetchStocksForMarket(
      market,
      moveController ? { signal: moveController.signal } : {},
    );
    // Read the order AFTER the await: two moves for different symbols can be
    // in flight concurrently, and a pre-await snapshot would make the second
    // save overwrite the first move with the same old order.
    const order = getSortOrder(market);
    const defaultForMarket =
      typeof DEFAULT_SYMBOLS !== "undefined" &&
      Array.isArray(DEFAULT_SYMBOLS?.[market])
        ? DEFAULT_SYMBOLS[market]
        : [];
    const userStocks = (stocksObj || []).filter(
      (s) => !defaultForMarket.includes(s.symbol),
    );
    const symbols = [...userStocks.map((s) => s.symbol)];

    // order にないものは末尾に追加（既存の並びを尊重）
    const ordered = order.filter((s) => symbols.includes(s));
    symbols.forEach((s) => {
      if (!ordered.includes(s)) ordered.push(s);
    });

    const idx = ordered.indexOf(symbol);
    const target = idx + direction;
    if (idx === -1 || target < 0 || target >= ordered.length) return;

    [ordered[idx], ordered[target]] = [ordered[target], ordered[idx]];
    saveSortOrder(market, ordered);
    renderList(market, userStocks);
    const listEl = document.getElementById(`${market}-list`);
    if (listEl) {
      const btnSelector = direction < 0 ? ".stock-move-up" : ".stock-move-down";
      const items = Array.from(listEl.querySelectorAll(".stock-item"));
      const movedItem = items.find((el) => el.dataset?.symbol === symbol);
      movedItem?.querySelector(btnSelector)?.focus?.();
    }
    showSettingsMessage(
      `${symbol} を${direction < 0 ? "上" : "下"}に移動しました`,
      false,
    );
  } catch (err) {
    if (err?.name === "AbortError") {
      return;
    }
    logger.error("Move stock failed:", err);
    showSettingsMessage(
      err?.message || "銘柄の並び替えに必要なデータの取得に失敗しました",
      true,
    );
  } finally {
    if (moveController) stocksMoveAbortControllers.delete(moveController);
    if (moveStock._abortController === moveController) {
      moveStock._abortController = null;
    }
    stocksMoveInFlight.delete(moveKey);
  }
}

async function fetchStocksForMarket(market, fetchOptions = {}) {
  const { data } = await apiFetch("/api/stocks", fetchOptions, {
    showToast: false,
  });
  if (data?.fetching === true) {
    throw new Error("銘柄データを同期中です。完了後に再試行してください");
  }
  const stocksObj = data?.stocks || data || {};
  return stocksObj[market] || [];
}

function addDragEvents(container, item, market) {
  item.addEventListener("dragstart", (e) => {
    item.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
  });
  item.addEventListener("dragend", () => {
    item.classList.remove("dragging");
    const symbols = [...container.querySelectorAll(".stock-item")].map(
      (li) => li.dataset.symbol,
    );
    saveSortOrder(market, symbols);
  });
}

function getDragAfterElement(container, y) {
  const items = [...container.querySelectorAll(".stock-item:not(.dragging)")];
  return items.reduce(
    (closest, child) => {
      const box = child.getBoundingClientRect();
      const offset = y - box.top - box.height / 2;
      if (offset < 0 && offset > closest.offset)
        return { offset, element: child };
      return closest;
    },
    { offset: Number.NEGATIVE_INFINITY },
  ).element;
}

const _inlineDeleteRestoreTimers = new Set();

function attachInlineDeleteConfirm(container, originalBtn, onConfirm) {
  // Hide original delete button
  originalBtn.style.display = "none";

  // Create inline confirmation buttons
  const group = document.createElement("div");
  group.className = "inline-confirm-group";

  const yesBtn = document.createElement("button");
  yesBtn.type = "button";
  yesBtn.className = "inline-confirm-yes";
  yesBtn.textContent = "削除する";
  yesBtn.setAttribute("aria-label", "削除を確定する");
  yesBtn.setAttribute("title", "削除を確定する");

  const noBtn = document.createElement("button");
  noBtn.type = "button";
  noBtn.className = "inline-confirm-no";
  noBtn.textContent = "✕";
  noBtn.setAttribute("aria-label", "削除をキャンセル");
  noBtn.setAttribute("title", "キャンセル");

  group.appendChild(yesBtn);
  group.appendChild(noBtn);
  container.appendChild(group);
  yesBtn.focus();

  let cleanup = (restoreFocus = false) => {
    group.remove();
    originalBtn.style.display = "";
    if (restoreFocus && originalBtn.isConnected) {
      originalBtn.focus();
    }
  };

  yesBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    yesBtn.disabled = true;
    yesBtn.textContent = "削除中...";
    onConfirm().finally(() => cleanup(false));
  });

  noBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    cleanup(true);
  });

  // (L24, 2026-11-07 review) the auto-restore must never fire while the
  // deletion request is still in flight: re-showing the delete button mid-
  // request let the user submit a second POST for the same symbol and race
  // the backend. The yes handler clears the timer before confirming; the
  // in-flight Set guard in executeDeleteStock dedupes any residual click.
  const autoRestoreTimer = setTimeout(() => {
    _inlineDeleteRestoreTimers.delete(autoRestoreTimer);
    if (group.parentElement) cleanup(false);
  }, 6000);
  _inlineDeleteRestoreTimers.add(autoRestoreTimer);
  const _origCleanup = cleanup;
  cleanup = (restoreFocus = false) => {
    clearTimeout(autoRestoreTimer);
    _inlineDeleteRestoreTimers.delete(autoRestoreTimer);
    _origCleanup(restoreFocus);
  };
  yesBtn.addEventListener(
    "click",
    (e) => {
      e.stopPropagation();
      clearTimeout(autoRestoreTimer);
    },
    { capture: true },
  );
}

/**
 * Parse a settings-mutation response and surface the server's own reason.
 * Both delete and reset go through this so the API envelope's
 * details.reason/error message is not replaced by a bare HTTP status.
 */
async function readSettingsApiResponse(res) {
  const payload = await res.text();
  // Every success path assigns below; the thrown parse error carries the
  // original exception for diagnostics (M36: preserve-caught-error).
  let data;
  try {
    data = payload ? JSON.parse(payload) : {};
  } catch (_parseErr) {
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}: ${res.statusText}`, {
        cause: _parseErr,
      });
    }
    throw new Error(
      `サーバー応答の解析に失敗しました: ${payload ? payload.slice(0, 200) : "(empty)"}`,
      { cause: _parseErr },
    );
  }
  if (!res.ok) {
    throw new Error(
      data.details?.reason ||
        data.error ||
        `HTTP ${res.status}: ${res.statusText}`,
    );
  }
  if (data.error) {
    throw new Error(data.details?.reason || data.message || data.error);
  }
  return data;
}

const deletingStockKeys = new Set();
async function executeDeleteStock(market, symbol) {
  // (L24, 2026-11-07 review) dedupe in-flight deletions for the same symbol:
  // the confirm UI previously allowed a second POST while the first was
  // still in flight (slow server >6s), producing a duplicated backend race.
  const key = `${market}:${symbol}`;
  if (deletingStockKeys.has(key)) return;
  deletingStockKeys.add(key);
  try {
    const res = await csrfFetch("/api/stocks/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol, market }),
    });
    await readSettingsApiResponse(res);
    // Purge per-stock caches (incl. the ai_prev_* localStorage entry) for the
    // deleted symbol; settings.html loads api.js but not state.js, so guard.
    if (
      typeof window !== "undefined" &&
      typeof window.purgeStockKeyCaches === "function"
    ) {
      window.purgeStockKeyCaches(`${market}:${symbol}`);
    } else {
      try {
        localStorage.removeItem(`ai_prev_${market}:${symbol}`);
      } catch {
        // storage blocked — nothing else to clean on this page
      }
    }
    // Await the list refresh so deletingStockKeys protects the still-visible
    // row until the row is actually removed (otherwise a second click on the
    // restored delete button could POST again before the refresh lands).
    await loadStocks();
    showToast(`✓ ${symbol} を削除しました`, "#10b981");
  } catch (e) {
    logger.error(e);
    showToast(`削除に失敗しました: ${e.message || "不明なエラー"}`, "#ff7d7d");
  } finally {
    deletingStockKeys.delete(key);
  }
}

async function resetAllStocks() {
  const resetBtn = document.getElementById("reset-btn");
  // (FE-03, 2026-11-08 review) the confirm flow only guarded the *first*
  // click: a third click re-armed __isConfirming and a fourth fired a second
  // POST while the first was still in flight. Guard the request itself.
  if (resetAllStocksInFlight) return;
  if (resetBtn && !resetBtn.__isConfirming) {
    resetBtn.__isConfirming = true;
    const originalText = resetBtn.textContent;
    resetBtn.textContent = "⚠️ 本当に削除しますか？もう一度クリックで実行";
    resetBtn.style.background = "#e11d48";

    const revertTimer = setTimeout(() => {
      resetBtn.__isConfirming = false;
      resetBtn.textContent = originalText;
      resetBtn.style.background = "";
    }, 4500);

    resetBtn.__revertTimer = revertTimer;
    return;
  }

  if (resetBtn && resetBtn.__revertTimer) {
    clearTimeout(resetBtn.__revertTimer);
    resetBtn.__isConfirming = false;
  }

  resetAllStocksInFlight = true;
  if (resetBtn) {
    resetBtn.disabled = true;
    resetBtn.textContent = "初期化中...";
  }

  try {
    const res = await csrfFetch("/api/stocks/reset", { method: "POST" });
    await readSettingsApiResponse(res);
    try {
      localStorage.removeItem("sort_us");
      localStorage.removeItem("sort_jp");
      localStorage.removeItem("sort_idx");
    } catch (_e) {
      // Storage can be unavailable in restricted browser contexts.
    }
    // Reset drops every watchlist symbol: sweep the per-symbol ai_prev_*
    // analysis-diff entries too, otherwise deleted/reset symbols keep
    // stale AI payloads in localStorage forever. Kept outside the sort-key
    // try/catch (whose exact shape is pinned by a legacy test) but still
    // guarded so a blocked storage never aborts the reset flow.
    try {
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && k.startsWith("ai_prev_")) localStorage.removeItem(k);
      }
    } catch (_e) {
      // Storage can be unavailable in restricted browser contexts.
    }
    loadStocks();
    showToast("✓ 銘柄リストを初期化しました", "#10b981");
  } catch (e) {
    logger.error(e);
    showToast(
      `初期化に失敗しました: ${e.message || "不明なエラー"}`,
      "#ff7d7d",
    );
  } finally {
    resetAllStocksInFlight = false;
    if (resetBtn) {
      resetBtn.disabled = false;
      resetBtn.textContent = "⚠️ すべての追加銘柄を削除して初期化";
      resetBtn.style.background = "";
    }
  }
}

function logout() {
  if (!confirm("APIキーを削除してログアウトしますか？")) return;

  const logoutBtn = document.getElementById("logout-btn");
  const originalText = logoutBtn ? logoutBtn.textContent : "";
  if (logoutBtn) {
    logoutBtn.disabled = true;
    logoutBtn.textContent = "ログアウト中...";
  }

  // Clear browser storage immediately to ensure it's always removed
  clearLegacyApiKeyStorage();

  // Attempt to clear server-side credentials
  csrfFetch("/api/credentials", { method: "DELETE" })
    .then(async (response) => {
      const data = await response.json().catch(() => ({}));
      if (!response.ok || data.ok === false) {
        const detail =
          data.details?.reason ||
          data.error ||
          data.message ||
          `Server error: ${response.status}`;
        throw new Error(detail);
      }
      try {
        // 既知の認証関連キーのみ削除する(機能フラグ等の無関係な
        // sessionStorage エントリを巻き上げない)。
        ["MISTRAL_API_KEY", "LANGSEARCH_API_KEY", "TAVILY_API_KEY"].forEach(
          (key) => {
            try {
              sessionStorage.removeItem(key);
            } catch (_e) {
              // Ignore storage access failures in restricted contexts.
            }
          },
        );
      } catch (_e) {}
      // Server-side clear succeeded, navigate to setup
      location.href = "/setup?logout=1";
    })
    .catch((error) => {
      logger.error("Server-side logout failed:", error);
      if (logoutBtn) {
        logoutBtn.disabled = false;
        logoutBtn.textContent = originalText;
      }
      showToast(
        `ログアウトに失敗しました: ${error.message || "不明なエラー"}。一部の認証情報が端末に残っている可能性があります。`,
        "#ff7d7d",
      );
      // Do not redirect on failure: credentials may still exist server-side.
    });
}

document.addEventListener("DOMContentLoaded", () => {
  loadStocks();

  // Navigation buttons (back-btn, screener-btn) are native <a> elements.
  // Their default navigation handles clicks and modifier keys natively.

  const resetBtn = document.getElementById("reset-btn");
  if (resetBtn) resetBtn.addEventListener("click", resetAllStocks);

  const logoutBtn = document.getElementById("logout-btn");
  if (logoutBtn) logoutBtn.addEventListener("click", logout);

  // Load and bind Default View Mode radio options
  const viewModeRadios = document.querySelectorAll(
    'input[name="defaultViewMode"]',
  );
  let currentViewMode = "dashboard";
  try {
    currentViewMode =
      localStorage.getItem("mns_default_view_mode") || "dashboard";
  } catch (_e) {
    // Storage can be unavailable in restricted browser contexts.
  }
  viewModeRadios.forEach((radio) => {
    if (radio.value === currentViewMode) {
      radio.checked = true;
    }
    radio.addEventListener("change", (e) => {
      const selected = e.target.value;
      try {
        localStorage.setItem("mns_default_view_mode", selected);
      } catch (_e) {
        // storage full or blocked — degrade gracefully
      }
      showSettingsMessage(
        `デフォルト表示モードを更新しました: ${selected === "observatory" ? "Market Observatory" : "標準ダッシュボード"}`,
        false,
      );
    });
  });

  // Load and bind Market Color Scheme radio options
  const colorSchemeRadios = document.querySelectorAll(
    'input[name="colorScheme"]',
  );
  const currentScheme = getColorSchemePreference
    ? getColorSchemePreference()
    : "us_standard";
  colorSchemeRadios.forEach((radio) => {
    if (radio.value === currentScheme) {
      radio.checked = true;
    }
    radio.addEventListener("change", (e) => {
      const selected = e.target.value;
      try {
        localStorage.setItem("mns_color_scheme", selected);
      } catch (_e) {
        // storage full or blocked — degrade gracefully
      }
      if (typeof initThemeColorScheme === "function") {
        initThemeColorScheme();
      }
      if (typeof window !== "undefined") {
        window.CONSTANTS?.refreshColors?.();
      }
      showSettingsMessage(
        `カラーテーマを更新しました: ${selected === "jp_standard" ? "日本市場標準" : "米国標準"}`,
        false,
      );
    });
  });

  function renderModelOptions(container, models, currentModelName, meta = {}) {
    container.textContent = "";
    const resolvedMeta =
      typeof meta === "boolean" ? { modelSelectable: meta } : meta || {};

    const isAgentsMode =
      (resolvedMeta.apiMode === "agents" && Boolean(resolvedMeta.agentId)) ||
      resolvedMeta.modelSelectable === false;
    const isPreview = !!resolvedMeta.previewMode;

    if (isAgentsMode) {
      const notice = document.createElement("div");
      notice.className = "model-locked-notice";

      const header = document.createElement("div");
      header.className = "model-locked-header";
      const icon = document.createElement("span");
      icon.className = "model-locked-icon";
      icon.textContent = "🔒";
      const title = document.createElement("span");
      title.className = "model-locked-title";
      title.textContent = "Agents API モードで接続中（モデル選択不可）";
      header.appendChild(icon);
      header.appendChild(title);
      notice.appendChild(header);

      const p = document.createElement("p");
      p.textContent =
        "モデルおよび推論設定は、Mistral AI Console上のAgent設定にあらかじめ指定されています。アプリ側でのモデル選択はできません。";
      notice.appendChild(p);

      if (resolvedMeta.agentId) {
        const idInfo = document.createElement("p");
        idInfo.style.fontSize = "0.85rem";
        idInfo.style.opacity = "0.9";
        idInfo.textContent = "現在のAgent ID: ";
        const code = document.createElement("code");
        code.textContent = resolvedMeta.agentId;
        idInfo.appendChild(code);
        notice.appendChild(idInfo);
      }

      const note = document.createElement("small");
      note.textContent = "※モデルやシステムプロンプトの変更は ";
      const consoleLink = document.createElement("a");
      consoleLink.href = "https://console.mistral.ai/build/agents";
      consoleLink.target = "_blank";
      consoleLink.rel = "noopener noreferrer";
      consoleLink.textContent = "Mistral AI Console";
      note.appendChild(consoleLink);
      note.appendChild(document.createTextNode(" で行ってください。"));
      notice.appendChild(note);

      container.appendChild(notice);

      if (saveModelBtn) {
        saveModelBtn.style.display = "none";
      }
      return;
    }

    if (saveModelBtn) {
      saveModelBtn.style.display = "";
    }

    if (isPreview) {
      const previewBanner = document.createElement("div");
      previewBanner.className = "model-locked-notice";
      previewBanner.style.borderColor = "rgba(251, 191, 36, 0.4)";
      previewBanner.style.background = "rgba(251, 191, 36, 0.08)";
      previewBanner.style.marginBottom = "14px";

      const previewHeader = document.createElement("div");
      previewHeader.className = "model-locked-header";
      const previewIcon = document.createElement("span");
      previewIcon.className = "model-locked-icon";
      previewIcon.textContent = "⚡";
      const previewTitle = document.createElement("strong");
      previewTitle.style.color = "#fbbf24";
      previewTitle.textContent = "プレビューモードで動作中";
      previewHeader.appendChild(previewIcon);
      previewHeader.appendChild(previewTitle);
      previewBanner.appendChild(previewHeader);

      const previewP = document.createElement("p");
      previewP.style.margin = "0";
      previewP.style.fontSize = "0.88rem";
      previewP.textContent =
        "APIキーが未設定のため、AI機能はサンプル出力を返します。「API・システム」タブからAPIキーを登録すると本番モデルが有効化されます。";
      previewBanner.appendChild(previewP);
      container.appendChild(previewBanner);
    }

    if (!Array.isArray(models) || models.length === 0) {
      const emptyMsg = document.createElement("div");
      emptyMsg.className = "model-loading";
      emptyMsg.textContent = "モデル一覧が取得できませんでした";
      container.appendChild(emptyMsg);
      return;
    }

    models.forEach((m) => {
      const label = document.createElement("label");
      label.className = "model-option-label";

      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "mistralModel";
      radio.value = m.name;
      if (m.name === currentModelName) {
        radio.checked = true;
      }

      const card = document.createElement("div");
      card.className = "model-option-card";

      const header = document.createElement("div");
      header.className = "model-card-header";

      const title = document.createElement("strong");
      title.className = "model-card-title";
      title.textContent = m.label || m.name;
      header.appendChild(title);

      const radioIndicator = document.createElement("span");
      radioIndicator.className = "model-radio-indicator";
      radioIndicator.setAttribute("aria-hidden", "true");
      header.appendChild(radioIndicator);

      card.appendChild(header);

      const badges = document.createElement("div");
      badges.className = "model-card-badges";

      // Tier badge (Free vs Paid)
      if (m.tier === "free" || m.tier_label?.includes("Free")) {
        const tierBadge = document.createElement("span");
        tierBadge.className = "model-tier-tag model-tier-free";
        tierBadge.textContent = m.tier_label || "Free Tier 推奨";
        badges.appendChild(tierBadge);
      } else if (m.tier === "paid" || m.tier_label?.includes("有料")) {
        const tierBadge = document.createElement("span");
        tierBadge.className = "model-tier-tag model-tier-paid";
        tierBadge.textContent = m.tier_label || "有料プラン推奨";
        badges.appendChild(tierBadge);
      } else if (m.tier_label) {
        const tierBadge = document.createElement("span");
        tierBadge.className = "model-tier-tag";
        tierBadge.textContent = m.tier_label;
        badges.appendChild(tierBadge);
      }

      if (m.recommended) {
        const recBadge = document.createElement("span");
        recBadge.className = "model-rec-tag";
        recBadge.textContent = "★ 推奨";
        badges.appendChild(recBadge);
      }

      if (m.supports_reasoning) {
        const capTag = document.createElement("span");
        capTag.className = "model-cap-tag";
        capTag.textContent = "🧠 推論";
        badges.appendChild(capTag);
      }

      if (m.supports_vision) {
        const visTag = document.createElement("span");
        visTag.className = "model-cap-tag";
        visTag.textContent = "👁️ 画像";
        badges.appendChild(visTag);
      }

      if (m.supports_tools) {
        const toolTag = document.createElement("span");
        toolTag.className = "model-cap-tag";
        toolTag.textContent = "🛠️ ツール";
        badges.appendChild(toolTag);
      }

      if (m.badge) {
        const badgeTag = document.createElement("span");
        badgeTag.className = "model-badge-tag";
        badgeTag.textContent = m.badge;
        badges.appendChild(badgeTag);
      }

      card.appendChild(badges);

      if (m.description) {
        const desc = document.createElement("span");
        desc.className = "model-card-desc";
        desc.textContent = m.description;
        card.appendChild(desc);
      }

      label.appendChild(radio);
      label.appendChild(card);
      container.appendChild(label);
    });

    // If none is checked, select default or recommended
    const anyChecked = container.querySelector(
      'input[name="mistralModel"]:checked',
    );
    if (!anyChecked) {
      const recommendedModel = models.find((m) => m.recommended);
      // サーバー提供のモデル名を CSS セレクタへ直接埋め込むと、名前に
      // 引用符等が含まれた場合に SyntaxError で描画全体が中断する。
      // 値一致で radio を探す(後段の既定値フォールバックも同様)。
      const findRadioByValue = (value) =>
        Array.from(
          container.querySelectorAll('input[name="mistralModel"]'),
        ).find((radio) => radio.value === value);
      const defaultRadio =
        (recommendedModel && findRadioByValue(recommendedModel.name)) ||
        findRadioByValue("mistral-small-2603") ||
        findRadioByValue("mistral-medium-2604") ||
        container.querySelector('input[name="mistralModel"]');
      if (defaultRadio) defaultRadio.checked = true;
    }

    // If the section is currently blacked out (OpenAI compatible mode), disable newly generated radios
    const mistralSection = document.getElementById("mistral-model-section");
    if (mistralSection && mistralSection.classList.contains("is-blacked-out")) {
      container
        .querySelectorAll('input[name="mistralModel"]')
        .forEach((radio) => {
          radio.disabled = true;
        });
    }
  }

  const modelGrid = document.getElementById("model-selection-grid");
  const saveModelBtn = document.getElementById("save-model-btn");
  const modelStatus = document.getElementById("model-save-status");

  if (modelGrid && saveModelBtn) {
    saveModelBtn.addEventListener("click", async () => {
      if (
        saveModelBtn.disabled ||
        document
          .getElementById("mistral-model-section")
          ?.classList.contains("is-blacked-out")
      ) {
        return;
      }
      const selectedRadio = modelGrid.querySelector(
        'input[name="mistralModel"]:checked',
      );
      if (!selectedRadio) {
        showToast("モデルを選択してください", "#ff7d7d");
        return;
      }
      const chosenModel = selectedRadio.value;
      saveModelBtn.disabled = true;
      saveModelBtn.textContent = "保存中...";
      credentialsStateGeneration += 1;
      if (credentialsAbortController) {
        credentialsAbortController.abort();
        credentialsAbortController = null;
      }
      try {
        const res = await csrfFetch("/api/credentials", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mistral_model: chosenModel }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data?.ok) {
          throw new Error(
            data?.details?.reason ||
              data?.error ||
              `保存に失敗しました (HTTP ${res.status})`,
          );
        }
        if (modelStatus) {
          modelStatus.textContent = "✓ モデル設定を保存しました";
          _scheduleStatusClear(modelStatus);
        }
        _currentCredentialsData = data;
        const headerBadge = document.querySelector(".model-badge");
        if (headerBadge && data.model_badge) {
          headerBadge.textContent = data.model_badge;
        }
        showToast(
          `Mistralモデルを「${data.model_label || chosenModel}」に設定しました`,
          "#10b981",
        );
      } catch (err) {
        logger.error("Save model error:", err);
        showToast(`モデル設定の保存に失敗しました: ${err.message}`, "#ff7d7d");
      } finally {
        const isBlackout = document
          .getElementById("mistral-model-section")
          ?.classList.contains("is-blacked-out");
        saveModelBtn.disabled = Boolean(isBlackout);
        saveModelBtn.textContent = "モデル設定を保存";
      }
    });
  }

  // Verify Mistral API key & available models button
  const verifyMistralBtn = document.getElementById("verify-mistral-btn");
  const mistralVerifyStatus = document.getElementById("mistral-verify-status");
  const mistralKeyInput = document.getElementById("mistral-api-key-input");

  const resetMistralVerifyUi = () => {
    if (verifyMistralBtn) {
      verifyMistralBtn.disabled = false;
      verifyMistralBtn.textContent = "接続テスト & モデル確認";
    }
    if (
      mistralVerifyStatus &&
      mistralVerifyStatus.classList?.contains("pending")
    ) {
      mistralVerifyStatus.className = "verify-status-msg";
      mistralVerifyStatus.textContent = "検証を中断しました";
    }
  };

  if (verifyMistralBtn && mistralVerifyStatus) {
    verifyMistralBtn.addEventListener("click", async () => {
      verifyMistralBtn.disabled = true;
      verifyMistralBtn.textContent = "検証中...";
      mistralVerifyStatus.className = "verify-status-msg pending";
      mistralVerifyStatus.textContent =
        "Mistral APIに接続してモデル情報を照会中...";

      const typedKey =
        mistralKeyInput && mistralKeyInput.value
          ? mistralKeyInput.value.trim()
          : "";
      // This button verifies Mistral. Without an explicit target provider the
      // backend falls back to the *saved* provider, so a user who switched the
      // radio to Mistral but has not saved yet would verify the OpenAI
      // endpoint with the stored OpenAI key instead.
      const payload = typedKey
        ? { mistral_api_key: typedKey, ai_provider: "mistral" }
        : { ai_provider: "mistral" };
      if (_currentCredentialsData?.api_mode === "agents") {
        payload.mistral_api_mode = "agents";
        const agentSettingsEl = document.getElementById(
          "agent-id-settings-input",
        );
        const curAgentId = agentSettingsEl
          ? agentSettingsEl.value?.trim() || ""
          : _currentCredentialsData.agent_id || "";
        if (curAgentId) {
          payload.mistral_agent_id = curAgentId;
        }
      }

      if (verifyMistralAbortController) {
        verifyMistralAbortController.abort();
      }
      const verifyController =
        typeof AbortController === "function" ? new AbortController() : null;
      verifyMistralAbortController = verifyController;
      try {
        const res = await csrfFetch("/api/credentials/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
          ...(verifyController ? { signal: verifyController.signal } : {}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data?.ok) {
          throw new Error(
            data?.details?.reason ||
              data?.message ||
              data?.error ||
              `接続テストに失敗しました (HTTP ${res.status})`,
          );
        }

        mistralVerifyStatus.className = "verify-status-msg success";
        const verificationMessage = String(data.message || "接続成功");
        const tierName = String(data.tier_name || "不明");
        const modelCount = Number.isFinite(data.model_count)
          ? data.model_count
          : 0;
        const verificationMessageElement = document.createElement("strong");
        verificationMessageElement.textContent = verificationMessage;
        const verificationDetailsElement = document.createElement("small");
        verificationDetailsElement.style.opacity = "0.85";
        verificationDetailsElement.textContent = `判定: ${tierName} (モデル数: ${modelCount}件)`;
        mistralVerifyStatus.replaceChildren(
          "✓ ",
          verificationMessageElement,
          document.createElement("br"),
          verificationDetailsElement,
        );
        showToast(`APIキー検証成功: ${tierName}`, "#10b981");

        // Auto select recommended model
        if (typeof data.recommended_model === "string" && modelGrid) {
          const targetRadio = Array.from(
            modelGrid.querySelectorAll('input[name="mistralModel"]'),
          ).find((radio) => radio.value === data.recommended_model);
          if (targetRadio) {
            targetRadio.checked = true;
          }
        }
      } catch (err) {
        if (err?.name === "AbortError") {
          // A superseded/aborted verification must not leave the status stuck
          // on the pending "照会中..." text. Only the request that still owns
          // (or has released) the controller may reset it.
          if (
            verifyMistralAbortController === verifyController ||
            verifyMistralAbortController === null
          ) {
            mistralVerifyStatus.className = "verify-status-msg";
            mistralVerifyStatus.textContent = "検証を中断しました";
          }
          return;
        }
        mistralVerifyStatus.className = "verify-status-msg error";
        mistralVerifyStatus.textContent = `✗ ${err.message}`;
        showToast(`APIキー検証失敗: ${err.message}`, "#ff7d7d");
      } finally {
        // Only the newest verification owns the button state; an older
        // aborted request finishing late must not re-enable/re-label the
        // button while the newer request is still in flight.
        if (verifyMistralAbortController === verifyController) {
          verifyMistralAbortController = null;
          verifyMistralBtn.disabled = false;
          verifyMistralBtn.textContent = "接続テスト & モデル確認";
        }
      }
    });
  }

  // --- OpenAI-Compatible Provider Handlers (Beta) ---
  const providerRadios = document.querySelectorAll('input[name="aiProvider"]');
  const mistralGroup = document.getElementById("mistral-settings-group");
  const openaiGroup = document.getElementById("openai-settings-group");
  const openaiBetaNotice = document.getElementById("openai-beta-notice");

  function setMistralModelSectionBlackout(isBlackout) {
    const section = document.getElementById("mistral-model-section");
    const overlay = document.getElementById("mistral-model-blackout-overlay");
    const saveBtn = document.getElementById("save-model-btn");
    const grid = document.getElementById("model-selection-grid");
    const content = section?.querySelector(".mistral-model-content");

    if (section) {
      section.classList.toggle("is-blacked-out", isBlackout);
      section.setAttribute("aria-disabled", String(isBlackout));
    }
    if (content) {
      if (isBlackout) {
        content.setAttribute("inert", "");
      } else {
        content.removeAttribute("inert");
      }
    }
    if (overlay) {
      overlay.style.display = isBlackout ? "flex" : "none";
      overlay.setAttribute("aria-hidden", String(!isBlackout));
    }
    if (saveBtn) {
      saveBtn.disabled = isBlackout;
    }
    if (grid) {
      grid.querySelectorAll('input[name="mistralModel"]').forEach((radio) => {
        radio.disabled = isBlackout;
      });
    }
  }

  function syncProviderUI(provider) {
    const isOpenAI = provider === "openai_compatible";
    if (isOpenAI) {
      if (mistralGroup) mistralGroup.style.display = "none";
      if (openaiGroup) openaiGroup.style.display = "block";
      if (openaiBetaNotice) openaiBetaNotice.style.display = "block";
    } else {
      if (mistralGroup) mistralGroup.style.display = "block";
      if (openaiGroup) openaiGroup.style.display = "none";
      if (openaiBetaNotice) openaiBetaNotice.style.display = "none";
    }
    setMistralModelSectionBlackout(isOpenAI);
  }

  function updateConnectionModeDisplay(data) {
    if (!data) return;
    const modeLabel = document.getElementById("current-api-mode-label");
    const modeBadge = document.getElementById("api-connection-mode-badge");
    const agentIdGroup = document.getElementById("agent-id-settings-group");
    const agentIdInput = document.getElementById("agent-id-settings-input");
    const agentIdDisplay = document.getElementById("current-agent-id-display");
    if (agentIdDisplay) {
      agentIdDisplay.style.display = "none";
      agentIdDisplay.textContent = "";
    }

    if (data.ai_provider === "openai_compatible") {
      const oaRadio = document.querySelector(
        'input[name="aiProvider"][value="openai_compatible"]',
      );
      if (oaRadio) oaRadio.checked = true;
      syncProviderUI("openai_compatible");
      if (modeLabel)
        modeLabel.textContent = `OpenAI互換 (Beta): ${data.openai_model || "gpt-4o-mini"}`;
      if (modeBadge) {
        modeBadge.textContent = "OpenAI Beta";
        modeBadge.className = "api-connection-mode-badge badge-preview";
      }
      if (agentIdGroup) agentIdGroup.style.display = "none";
    } else if (data.api_mode === "agents") {
      const misRadio = document.querySelector(
        'input[name="aiProvider"][value="mistral"]',
      );
      if (misRadio) misRadio.checked = true;
      syncProviderUI("mistral");
      if (modeLabel) modeLabel.textContent = "Agents API (Mistral Agent連携)";
      if (modeBadge) {
        modeBadge.textContent = "Agents API";
        modeBadge.className = "api-connection-mode-badge badge-agents";
      }
      if (agentIdGroup) agentIdGroup.style.display = "block";
      if (agentIdInput) agentIdInput.value = data.agent_id || "";
      if (agentIdDisplay) {
        if (data.agent_id) {
          agentIdDisplay.style.display = "inline";
          agentIdDisplay.textContent = `(ID: ${data.agent_id})`;
        } else {
          agentIdDisplay.style.display = "none";
          agentIdDisplay.textContent = "";
        }
      }
    } else if (data.preview_mode) {
      const misRadio = document.querySelector(
        'input[name="aiProvider"][value="mistral"]',
      );
      if (misRadio) misRadio.checked = true;
      syncProviderUI("mistral");
      if (modeLabel) modeLabel.textContent = "プレビューモード (APIキー未設定)";
      if (modeBadge) {
        modeBadge.textContent = "プレビュー";
        modeBadge.className = "api-connection-mode-badge badge-preview";
      }
      if (agentIdGroup) agentIdGroup.style.display = "none";
    } else {
      const misRadio = document.querySelector(
        'input[name="aiProvider"][value="mistral"]',
      );
      if (misRadio) misRadio.checked = true;
      syncProviderUI("mistral");
      if (modeLabel) modeLabel.textContent = "通常 API (Chat Completions)";
      if (modeBadge) {
        modeBadge.textContent = "通常API";
        modeBadge.className = "api-connection-mode-badge";
      }
      if (agentIdGroup) agentIdGroup.style.display = "none";
    }
  }

  providerRadios.forEach((radio) => {
    radio.addEventListener("change", (e) => {
      if (verifyMistralAbortController) {
        verifyMistralAbortController.abort();
        verifyMistralAbortController = null;
        resetMistralVerifyUi();
      }
      if (verifyOpenAIAbortController) {
        verifyOpenAIAbortController.abort();
        verifyOpenAIAbortController = null;
        resetOpenAIVerifyUi();
      }
      syncProviderUI(e.target.value);
    });
  });

  const goToSystemBtn = document.getElementById("go-to-system-settings-btn");
  if (goToSystemBtn) {
    goToSystemBtn.addEventListener("click", () => {
      const systemTabBtn = document.getElementById("tab-btn-system");
      if (systemTabBtn) {
        systemTabBtn.click();
      }
    });
  }

  // Presets handling
  const PRESET_MAP = {
    openai: {
      url: "https://api.openai.com/v1",
      model: "gpt-4o-mini",
      emb: "text-embedding-3-small",
    },
    ollama: {
      url: "http://localhost:11434/v1",
      model: "llama3.2",
      emb: "nomic-embed-text",
    },
    groq: {
      url: "https://api.groq.com/openai/v1",
      model: "llama-3.3-70b-versatile",
      emb: "",
    },
    deepseek: {
      url: "https://api.deepseek.com/v1",
      model: "deepseek-chat",
      emb: "",
    },
    openrouter: {
      url: "https://openrouter.ai/api/v1",
      model: "meta-llama/llama-3.3-70b-instruct",
      emb: "",
    },
  };

  document.querySelectorAll(".preset-pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const presetKey = btn.dataset.preset;
      const conf = PRESET_MAP[presetKey];
      if (conf) {
        const urlInput = document.getElementById("openai-base-url-input");
        const modelInput = document.getElementById("openai-model-input");
        const embInput = document.getElementById(
          "openai-embeddings-model-input",
        );
        if (urlInput) urlInput.value = conf.url;
        if (modelInput) modelInput.value = conf.model;
        if (embInput) embInput.value = conf.emb;
        const keyInput = document.getElementById("openai-api-key-input");
        if (keyInput) {
          if (presetKey === "ollama") {
            keyInput.placeholder = "ローカル接続（Ollama等）は未入力で利用可能";
          } else if (_currentCredentialsData?.has_openai_api_key) {
            keyInput.placeholder = "設定済み (変更する場合のみ入力)";
          } else {
            keyInput.placeholder = "APIキーを入力 (例: sk-...)";
          }
        }
        showToast(
          `プリセット [${btn.textContent.trim()}] を適用しました`,
          "#00f2fe",
        );
      }
    });
  });

  // Verify OpenAI-compatible endpoint button
  const verifyOpenAIBtn = document.getElementById("verify-openai-btn");
  const openaiVerifyStatus = document.getElementById("openai-verify-status");
  const openaiDiscoveredModels = document.getElementById(
    "openai-discovered-models",
  );

  const resetOpenAIVerifyUi = () => {
    if (verifyOpenAIBtn) {
      verifyOpenAIBtn.disabled = false;
      verifyOpenAIBtn.textContent = "接続テスト & モデル取得";
    }
    if (
      openaiVerifyStatus &&
      openaiVerifyStatus.classList?.contains("pending")
    ) {
      openaiVerifyStatus.className = "verify-status-msg";
      openaiVerifyStatus.textContent = "検証を中断しました";
    }
  };

  if (verifyOpenAIBtn && openaiVerifyStatus) {
    verifyOpenAIBtn.addEventListener("click", async () => {
      verifyOpenAIBtn.disabled = true;
      verifyOpenAIBtn.textContent = "接続テスト中...";
      openaiVerifyStatus.className = "verify-status-msg pending";
      openaiVerifyStatus.textContent =
        "OpenAI互換エンドポイントに接続してモデル情報を照会中...";

      const typedUrl =
        document.getElementById("openai-base-url-input")?.value?.trim() || "";
      const typedKey =
        document.getElementById("openai-api-key-input")?.value?.trim() || "";
      const payload = {
        ai_provider: "openai_compatible",
        openai_base_url: typedUrl,
        openai_api_key: typedKey,
      };

      if (verifyOpenAIAbortController) {
        verifyOpenAIAbortController.abort();
      }
      const verifyController =
        typeof AbortController === "function" ? new AbortController() : null;
      verifyOpenAIAbortController = verifyController;
      try {
        const res = await csrfFetch("/api/credentials/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
          ...(verifyController ? { signal: verifyController.signal } : {}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data?.ok) {
          throw new Error(
            data?.details?.reason ||
              data?.message ||
              data?.error ||
              `接続テストに失敗しました (HTTP ${res.status})`,
          );
        }

        openaiVerifyStatus.className = "verify-status-msg success";
        openaiVerifyStatus.textContent = `✓ ${data.message || "接続成功"}`;
        showToast("OpenAI互換サーバー接続成功", "#10b981");

        // Render discovered model chips
        if (
          Array.isArray(data.models) &&
          data.models.length > 0 &&
          openaiDiscoveredModels
        ) {
          openaiDiscoveredModels.textContent = "";
          openaiDiscoveredModels.style.display = "flex";

          const header = document.createElement("div");
          header.style.width = "100%";
          header.style.fontSize = "0.78rem";
          header.style.color = "#94a3b8";
          header.style.marginBottom = "4px";
          header.textContent = "利用可能モデル一覧（クリックで入力欄に反映）:";
          openaiDiscoveredModels.appendChild(header);

          data.models.forEach((mId) => {
            const chip = document.createElement("button");
            chip.type = "button";
            chip.className = "model-chip";
            chip.textContent = mId;
            chip.addEventListener("click", () => {
              const modelInput = document.getElementById("openai-model-input");
              if (modelInput) modelInput.value = mId;
              showToast(`モデル選択: ${mId}`, "#00f2fe");
            });
            openaiDiscoveredModels.appendChild(chip);
          });
        } else if (openaiDiscoveredModels) {
          openaiDiscoveredModels.textContent = "";
          openaiDiscoveredModels.style.display = "none";
        }
      } catch (err) {
        if (err?.name === "AbortError") {
          if (
            verifyOpenAIAbortController === verifyController ||
            verifyOpenAIAbortController === null
          ) {
            openaiVerifyStatus.className = "verify-status-msg";
            openaiVerifyStatus.textContent = "検証を中断しました";
          }
          return;
        }
        if (openaiDiscoveredModels) {
          openaiDiscoveredModels.textContent = "";
          openaiDiscoveredModels.style.display = "none";
        }
        openaiVerifyStatus.className = "verify-status-msg error";
        openaiVerifyStatus.textContent = `✗ ${err.message}`;
        showToast(`接続テスト失敗: ${err.message}`, "#ff7d7d");
      } finally {
        // Ownership guard: a superseded verification that resolves late must
        // not overwrite the in-flight button state of the newer request.
        if (verifyOpenAIAbortController === verifyController) {
          verifyOpenAIAbortController = null;
          verifyOpenAIBtn.disabled = false;
          verifyOpenAIBtn.textContent = "接続テスト & モデル取得";
        }
      }
    });
  }

  const promptInput = document.getElementById("custom-prompt-input");
  const savePromptBtn = document.getElementById("save-prompt-btn");
  const promptStatus = document.getElementById("prompt-save-status");
  const promptCounter = document.getElementById("custom-prompt-counter");

  const updatePromptCounter = () => {
    if (!promptInput) return;
    const len = promptInput.value.length;
    if (promptCounter) {
      promptCounter.textContent = `${len} / 5000文字`;
    }
    if (savePromptBtn) {
      savePromptBtn.disabled = len > 5000;
    }
  };

  // _currentCredentialsData はモジュール先頭(line 15)で宣言済み —
  // ここで再宣言すると外側が永久に null の死んだ状態になり、
  // クロージャ外のヘルパーから参照した際に黙って null を読む。

  if (promptInput && savePromptBtn) {
    updatePromptCounter();
    promptInput.addEventListener("input", updatePromptCounter);

    const applyCredentialsStateToUI = (data) => {
      if (!data || !data.ok) return;
      _currentCredentialsData = data;
      if (data.custom_ai_prompt && !promptInput.value) {
        promptInput.value = data.custom_ai_prompt;
        updatePromptCounter();
      }
      if (modelGrid) {
        renderModelOptions(
          modelGrid,
          data.available_models,
          data.mistral_model,
          {
            apiMode: data.api_mode,
            agentId: data.agent_id,
            modelSelectable: data.model_selectable,
            previewMode: data.preview_mode,
          },
        );
      }

      // Update connection mode display in Tab 4
      updateConnectionModeDisplay(data);

      const oaUrlInput = document.getElementById("openai-base-url-input");
      // ユーザーが既に入力・編集済みの値は、遅れて到着したGET応答で
      // 上書きしない(編集内容の喪失を防ぐ)。
      if (oaUrlInput && data.openai_base_url && !oaUrlInput.value) {
        oaUrlInput.value = data.openai_base_url;
      }
      const oaModelInput = document.getElementById("openai-model-input");
      if (oaModelInput && data.openai_model && !oaModelInput.value) {
        oaModelInput.value = data.openai_model;
      }
      const oaEmbInput = document.getElementById(
        "openai-embeddings-model-input",
      );
      if (oaEmbInput && data.openai_embeddings_model && !oaEmbInput.value) {
        oaEmbInput.value = data.openai_embeddings_model;
      }
      const oaKeyInput = document.getElementById("openai-api-key-input");
      if (oaKeyInput) {
        if (data.has_openai_api_key) {
          oaKeyInput.placeholder = "設定済み (変更する場合のみ入力)";
        } else if (data.is_local_openai_base_url) {
          oaKeyInput.placeholder = "ローカル接続（Ollama等）は未入力で利用可能";
        }
      }

      const mistralInput = document.getElementById("mistral-api-key-input");
      if (mistralInput && data.has_mistral_api_key) {
        mistralInput.placeholder = "設定済み (変更する場合のみ入力)";
      }
      const tavilyInput = document.getElementById("tavily-api-key-input");
      if (tavilyInput && data.has_tavily_api_key) {
        tavilyInput.placeholder = "設定済み (変更する場合のみ入力)";
      }
      const alphaInput = document.getElementById("alphavantage-api-key-input");
      if (alphaInput && data.has_alphavantage_api_key) {
        alphaInput.placeholder = "設定済み (変更する場合のみ入力)";
      }
    };

    // Load existing credentials state (custom prompt, model catalog, etc.)
    if (credentialsAbortController) {
      credentialsAbortController.abort();
    }
    credentialsAbortController = new AbortController();
    const initialCredsCtrl = credentialsAbortController;
    const initialCredsGen = ++credentialsStateGeneration;
    apiFetch(
      "/api/credentials",
      { signal: initialCredsCtrl.signal },
      { showToast: false },
    )
      .then(({ data }) => {
        if (
          initialCredsCtrl.signal.aborted ||
          initialCredsGen !== credentialsStateGeneration
        ) {
          return;
        }
        if (data && data.ok) {
          applyCredentialsStateToUI(data);
        } else if (data) {
          throw new Error(
            data.details?.reason ||
              data.error ||
              "認証設定の読み込みに失敗しました",
          );
        }
      })
      .catch((err) => {
        if (err?.name === "AbortError") return;
        logger.error("Failed to load credentials state:", err);
        if (
          initialCredsCtrl.signal.aborted ||
          initialCredsGen !== credentialsStateGeneration
        ) {
          return;
        }
        // Do not leave the model grid stuck on "読み込み中..." with no way to
        // recover. Keep an already rendered model list intact.
        if (
          !modelGrid ||
          modelGrid.querySelector('input[name="mistralModel"]')
        ) {
          return;
        }
        modelGrid.textContent = "";
        const errorBox = document.createElement("div");
        errorBox.className = "model-loading";
        errorBox.setAttribute("role", "alert");
        errorBox.textContent = "認証設定の読み込みに失敗しました。";
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "retry-btn";
        retryBtn.textContent = "再試行";
        retryBtn.addEventListener("click", () => {
          window.location.reload();
        });
        errorBox.appendChild(document.createTextNode(" "));
        errorBox.appendChild(retryBtn);
        modelGrid.appendChild(errorBox);
      });

    // Save prompt
    savePromptBtn.addEventListener("click", async () => {
      savePromptBtn.disabled = true;
      savePromptBtn.textContent = "保存中...";
      credentialsStateGeneration += 1;
      if (credentialsAbortController) {
        credentialsAbortController.abort();
        credentialsAbortController = null;
      }
      try {
        const res = await csrfFetch("/api/credentials", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ custom_ai_prompt: promptInput.value }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data?.ok)
          throw new Error(
            data?.details?.reason ||
              data?.error ||
              `保存に失敗しました (HTTP ${res.status})`,
          );

        applyCredentialsStateToUI(data);
        if (promptStatus) {
          promptStatus.textContent = "✓ 保存しました";
          _scheduleStatusClear(promptStatus);
        }
      } catch (err) {
        logger.error("Save prompt error:", err);
        showToast(`プロンプトの保存に失敗しました: ${err.message}`, "#ff7d7d");
      } finally {
        savePromptBtn.disabled = promptInput.value.length > 5000;
        savePromptBtn.textContent = "保存";
      }
    });
  }

  const mistralInput = document.getElementById("mistral-api-key-input");
  const tavilyInput = document.getElementById("tavily-api-key-input");
  const alphaInput = document.getElementById("alphavantage-api-key-input");
  const agentSettingsInput = document.getElementById("agent-id-settings-input");
  const saveAlphaBtn = document.getElementById("save-alpha-btn");
  const alphaStatus = document.getElementById("alpha-save-status");
  if (saveAlphaBtn) {
    saveAlphaBtn.addEventListener("click", async () => {
      const payload = {};
      const selectedProvider =
        document.querySelector('input[name="aiProvider"]:checked')?.value ||
        "mistral";

      if (selectedProvider === "openai_compatible") {
        const oaUrl = document
          .getElementById("openai-base-url-input")
          ?.value?.trim();
        const oaModel = document
          .getElementById("openai-model-input")
          ?.value?.trim();
        const oaEmb = document
          .getElementById("openai-embeddings-model-input")
          ?.value?.trim();
        const oaKey = document
          .getElementById("openai-api-key-input")
          ?.value?.trim();

        // Switching to the OpenAI-compatible provider without a base URL or
        // model persisted a provider that cannot serve any AI request; the
        // setup wizard already enforces this, settings did not.
        if (!oaUrl || !/^https?:\/\//i.test(oaUrl)) {
          showToast(
            "OpenAI互換のBase URLを http:// または https:// から入力してください",
            "#ff9800",
          );
          return;
        }
        if (!oaModel) {
          showToast("OpenAI互換のモデル名を入力してください", "#ff9800");
          return;
        }

        if (oaUrl) payload.openai_base_url = oaUrl;
        if (oaModel) payload.openai_model = oaModel;
        // Embeddings モデルは平文設定のため空文字送信でデフォルト値へリセットを許可する。
        payload.openai_embeddings_model = oaEmb;
        // APIキーの保存層は空文字を「変更なし」として既存値を保持するため入力時のみ送信する。
        if (oaKey) payload.openai_api_key = oaKey;
      } else {
        if (mistralInput && mistralInput.value.trim()) {
          payload.mistral_api_key = mistralInput.value.trim();
        }
        if (
          _currentCredentialsData?.api_mode === "agents" &&
          agentSettingsInput
        ) {
          const nextAgentId = agentSettingsInput.value.trim();
          const prevAgentId = String(_currentCredentialsData?.agent_id || "");
          if (nextAgentId || prevAgentId) {
            payload.mistral_agent_id = nextAgentId;
          }
        }
      }

      if (tavilyInput && tavilyInput.value.trim()) {
        payload.tavily_api_key = tavilyInput.value.trim();
      }
      if (alphaInput && alphaInput.value.trim()) {
        payload.alphavantage_api_key = alphaInput.value.trim();
      }

      // 「何も入力がない」判定は ai_provider 書き込み前に行う。無条件に先で
      // 書いてしまうと空判定が常に非空となり、警告パスが死にコードになる。
      // プロバイダ切替のみ(既存値と異なる)は保存対象として残す。
      // 初期読込未完了で _currentCredentialsData が未取得の場合は、
      // 既存プロバイダを誤って上書きしないよう providerChanged を false とする。
      const knownProvider = _currentCredentialsData?.ai_provider;
      const providerChanged =
        Boolean(knownProvider) && selectedProvider !== knownProvider;
      if (Object.keys(payload).length === 0 && !providerChanged) {
        showToast("変更する設定またはAPIキーを入力してください", "#ff9800");
        return;
      }
      if (providerChanged || Object.keys(payload).length > 0) {
        payload.ai_provider = selectedProvider;
      }

      credentialsStateGeneration += 1;
      if (credentialsAbortController) {
        credentialsAbortController.abort();
        credentialsAbortController = null;
      }
      saveAlphaBtn.disabled = true;
      saveAlphaBtn.textContent = "保存中...";
      try {
        const res = await csrfFetch("/api/credentials", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data?.ok)
          throw new Error(
            data?.details?.reason ||
              data?.error ||
              `保存に失敗しました (HTTP ${res.status})`,
          );

        _currentCredentialsData = data;
        updateConnectionModeDisplay(data);
        const headerBadge = document.querySelector(".model-badge");
        if (headerBadge && data.model_badge) {
          headerBadge.textContent = data.model_badge;
        }
        if (modelGrid) {
          renderModelOptions(
            modelGrid,
            data.available_models,
            data.mistral_model,
            {
              apiMode: data.api_mode,
              agentId: data.agent_id,
              modelSelectable: data.model_selectable,
              previewMode: data.preview_mode,
            },
          );
        }
        if (alphaStatus) alphaStatus.textContent = "✓ 保存しました";
        if (mistralInput) {
          mistralInput.value = "";
          if (data.has_mistral_api_key) {
            mistralInput.placeholder = "設定済み (変更する場合のみ入力)";
          }
        }
        if (tavilyInput) {
          tavilyInput.value = "";
          if (data.has_tavily_api_key) {
            tavilyInput.placeholder = "設定済み (変更する場合のみ入力)";
          }
        }
        if (alphaInput) {
          alphaInput.value = "";
          if (data.has_alphavantage_api_key) {
            alphaInput.placeholder = "設定済み (変更する場合のみ入力)";
          }
        }
        const oaKeyInput = document.getElementById("openai-api-key-input");
        if (oaKeyInput) {
          oaKeyInput.value = "";
          if (data.has_openai_api_key) {
            oaKeyInput.placeholder = "設定済み (変更する場合のみ入力)";
          }
        }
        if (alphaStatus) _scheduleStatusClear(alphaStatus);
        showToast("設定・APIキーを保存しました", "#10b981");
      } catch (err) {
        logger.error("Save credentials error:", err);
        showToast(`APIキーの保存に失敗しました: ${err.message}`, "#ff7d7d");
      } finally {
        saveAlphaBtn.disabled = false;
        saveAlphaBtn.textContent = "APIキーを保存";
      }
    });
  }

  // Allow pressing Enter in any API key / provider configuration field to submit
  const oaBaseUrlInput = document.getElementById("openai-base-url-input");
  const oaModelInput = document.getElementById("openai-model-input");
  const oaEmbInput = document.getElementById("openai-embeddings-model-input");
  const oaKeyInput = document.getElementById("openai-api-key-input");
  [
    mistralInput,
    agentSettingsInput,
    tavilyInput,
    alphaInput,
    oaBaseUrlInput,
    oaModelInput,
    oaEmbInput,
    oaKeyInput,
  ].forEach((input) => {
    input?.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") {
        e.preventDefault();
        saveAlphaBtn?.click();
      }
    });
  });

  // Password visibility toggles
  document.querySelectorAll(".password-toggle").forEach((btn) => {
    const targetId = btn.dataset.target;
    if (targetId) {
      btn.addEventListener("click", () => togglePasswordVisibility(targetId));
    }
  });

  // Initialize tabs navigation
  initSettingsTabs();
});

/**
 * Toggle password visibility for API key input fields
 * @param {string} inputId - ID of the password input field
 */
function togglePasswordVisibility(inputId) {
  const input = document.getElementById(inputId);
  const btn = document.querySelector(
    `.password-toggle[data-target="${inputId}"]`,
  );
  if (!input || !btn) return;
  const isPassword = input.type === "password";
  input.type = isPassword ? "text" : "password";
  btn.classList.toggle("visible", isPassword);
  btn.setAttribute("aria-pressed", isPassword ? "true" : "false");
  btn.setAttribute(
    "aria-label",
    isPassword ? "APIキーを非表示にする" : "APIキーを表示する",
  );
  const icon = btn.querySelector(".toggle-icon");
  if (icon) {
    icon.textContent = isPassword ? "\u{1F576}" : "\u{1F441}";
  }
}

function initSettingsTabs() {
  const tabBtns = document.querySelectorAll(".settings-tab-btn");
  const panels = document.querySelectorAll(".settings-tab-panel");
  if (!tabBtns.length) return;

  const activateTab = (activeBtn) => {
    const targetTab = activeBtn.dataset.tab;
    const targetPanelId = targetTab.replace("tab-", "panel-");
    tabBtns.forEach((b) => {
      const isActive = b === activeBtn;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-selected", String(isActive));
      b.setAttribute("tabindex", isActive ? "0" : "-1");
    });
    panels.forEach((p) => {
      const isActive = p.id === targetPanelId;
      p.classList.toggle("active", isActive);
      if (isActive) {
        p.removeAttribute("hidden");
        p.setAttribute("tabindex", "0");
      } else {
        p.setAttribute("hidden", "");
        p.removeAttribute("tabindex");
      }
    });
    activeBtn.focus();
  };

  tabBtns.forEach((btn, idx) => {
    btn.setAttribute("tabindex", btn.classList.contains("active") ? "0" : "-1");
    btn.addEventListener("click", () => activateTab(btn));
    btn.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      let targetIdx = null;
      if (e.key === "ArrowRight" || e.key === "ArrowDown")
        targetIdx = (idx + 1) % tabBtns.length;
      else if (e.key === "ArrowLeft" || e.key === "ArrowUp")
        targetIdx = (idx - 1 + tabBtns.length) % tabBtns.length;
      else if (e.key === "Home") targetIdx = 0;
      else if (e.key === "End") targetIdx = tabBtns.length - 1;
      if (targetIdx !== null) {
        e.preventDefault();
        activateTab(tabBtns[targetIdx]);
      }
    });
  });
}

// showToastはutils.jsで定義済み（全ページ共通）

const _settingsStatusClearTimers = new Map();

function _scheduleStatusClear(el, delayMs = 3000) {
  if (!el) return;
  const prevTimer = _settingsStatusClearTimers.get(el);
  if (prevTimer) {
    clearTimeout(prevTimer);
  }
  const timerId = setTimeout(() => {
    if (_settingsStatusClearTimers.get(el) === timerId) {
      _settingsStatusClearTimers.delete(el);
    }
    el.textContent = "";
  }, delayMs);
  _settingsStatusClearTimers.set(el, timerId);
}

// Cleanup pending timers and in-flight fetch requests on page unload/pagehide
if (
  typeof window !== "undefined" &&
  typeof window.addEventListener === "function"
) {
  const cleanupSettingsResources = (event) => {
    // A page entering the back/forward cache is not unloaded: it can be
    // restored as-is, and aborting its in-flight loads would leave the model
    // grid and stock lists stuck until a manual reload.
    if (event && event.persisted) {
      return;
    }
    if (typeof stocksLoadGeneration === "number") {
      stocksLoadGeneration += 1;
    }
    if (typeof credentialsStateGeneration === "number") {
      credentialsStateGeneration += 1;
    }
    if (stocksLoadRetryTimer) {
      clearTimeout(stocksLoadRetryTimer);
      stocksLoadRetryTimer = null;
    }
    if (stocksLoadAbortController) {
      stocksLoadAbortController.abort();
      stocksLoadAbortController = null;
    }
    if (credentialsAbortController) {
      credentialsAbortController.abort();
      credentialsAbortController = null;
    }
    if (verifyMistralAbortController) {
      verifyMistralAbortController.abort();
      verifyMistralAbortController = null;
    }
    if (verifyOpenAIAbortController) {
      verifyOpenAIAbortController.abort();
      verifyOpenAIAbortController = null;
    }
    if (typeof moveStock === "function" && moveStock._abortController) {
      moveStock._abortController.abort();
      moveStock._abortController = null;
    }
    for (const moveController of stocksMoveAbortControllers) {
      moveController.abort();
    }
    stocksMoveAbortControllers.clear();
    for (const timerId of _settingsStatusClearTimers.values()) {
      clearTimeout(timerId);
    }
    _settingsStatusClearTimers.clear();
    for (const timerId of _inlineDeleteRestoreTimers) {
      clearTimeout(timerId);
    }
    _inlineDeleteRestoreTimers.clear();
  };
  window.addEventListener("beforeunload", cleanupSettingsResources);
  window.addEventListener("pagehide", cleanupSettingsResources);
  window.addEventListener("pageshow", (event) => {
    if (event?.persisted && typeof loadStocks === "function") {
      void loadStocks();
    }
  });
}

// Alias for backward compatibility with existing code
const showSettingsMessage = (message, isError = true) => {
  showToast(message, isError ? "#ff7d7d" : "#6bb6ff");
};
