// Mistral NeX Stocks - Simple Screener Logic

(function () {
  "use strict";

  let currentMarket = "all";
  let currentSector = "all";
  let currentPreset = "all";
  let searchQuery = "";
  let sortBy = "market_cap";
  let sortOrder = "desc";

  let fetchTimeout = null;
  let screenerRequestGeneration = 0;
  let screenerAbortController = null;
  // Row-level "revert label" timers. Rows are discarded by replaceChildren()
  // long before these fire, so they must be cleared together with the rows.
  const pendingScreenerRevertTimers = new Set();

  function clearPendingScreenerRevertTimers() {
    pendingScreenerRevertTimers.forEach((timerId) => clearTimeout(timerId));
    pendingScreenerRevertTimers.clear();
  }

  function syncStaticColspanPlaceholders() {
    const expected = getVisibleColSpan();
    document.querySelectorAll('td[data-colspan-full="8"]').forEach((cell) => {
      cell.colSpan = expected;
    });
  }

  function createPlaceholderRowCell(className, text) {
    const td = document.createElement("td");
    td.colSpan = getVisibleColSpan();
    td.setAttribute("data-colspan-full", "8");
    td.className = className;
    td.textContent = text;
    return td;
  }

  function initScreener() {
    function setupButtonGroupKeyboardNav(buttons, onSelect) {
      const validButtons = Array.from(buttons).filter(Boolean);
      validButtons.forEach((btn, index) => {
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
                  ? validButtons.length - 1
                  : (index + direction + validButtons.length) %
                    validButtons.length;
            const nextBtn = validButtons[nextIndex];
            validButtons.forEach((b, i) => {
              b.setAttribute("tabindex", i === nextIndex ? "0" : "-1");
            });
            nextBtn?.focus();
            if (onSelect) {
              onSelect(nextBtn, nextIndex);
            } else {
              nextBtn?.click();
            }
          }
        });
      });
    }

    // Market Toggle Buttons
    const marketBtns = document.querySelectorAll(
      "#screenerMarketToggle .screener-pill",
    );
    marketBtns.forEach((btn) => {
      const isActive =
        btn.classList.contains("active") || btn.dataset.market === "all";
      btn.setAttribute("tabindex", isActive ? "0" : "-1");
      btn.addEventListener("click", () => {
        marketBtns.forEach((b) => {
          const active = b === btn;
          b.classList.toggle("active", active);
          b.setAttribute("aria-pressed", String(active));
          b.setAttribute("tabindex", active ? "0" : "-1");
        });
        currentMarket = btn.dataset.market || "all";
        triggerFetch();
      });
    });
    setupButtonGroupKeyboardNav(marketBtns, (btn) => {
      btn.click();
    });

    // Preset Toggle Buttons
    const presetBtns = document.querySelectorAll(
      "#screenerChangePreset .preset-btn",
    );
    presetBtns.forEach((btn) => {
      const isActive =
        btn.classList.contains("active") || btn.dataset.preset === "all";
      btn.setAttribute("tabindex", isActive ? "0" : "-1");
      btn.addEventListener("click", () => {
        presetBtns.forEach((b) => {
          const active = b === btn;
          b.classList.toggle("active", active);
          b.setAttribute("aria-pressed", String(active));
          b.setAttribute("tabindex", active ? "0" : "-1");
        });
        currentPreset = btn.dataset.preset || "all";
        triggerFetch();
      });
    });
    setupButtonGroupKeyboardNav(presetBtns, (btn) => {
      btn.click();
    });

    // Sector Filter
    const sectorEl = document.getElementById("screenerSector");
    if (sectorEl) {
      sectorEl.addEventListener("change", (e) => {
        currentSector = e.target.value;
        triggerFetch();
      });
    }

    // Search Input (Debounced)
    const searchEl = document.getElementById("screenerSearch");
    if (searchEl) {
      // サーバー契約(ScreenerQueryRequest.q max_length=200)をクライアント側
      // でも満たし、長すぎる入力が400で全結果をエラー表示にしないよう打ち切る。
      const MAX_SEARCH_QUERY_LENGTH = 200;
      searchEl.addEventListener("input", (e) => {
        let raw = e.target.value;
        if (raw.length > MAX_SEARCH_QUERY_LENGTH) {
          raw = raw.slice(0, MAX_SEARCH_QUERY_LENGTH);
          e.target.value = raw;
        }
        searchQuery = raw.trim();
        triggerFetchDebounced();
      });
    }

    // Sort Dropdown
    const sortEl = document.getElementById("screenerSort");
    if (sortEl) {
      sortEl.addEventListener("change", (e) => {
        sortBy = e.target.value;
        updateTableSortIndicators();
        triggerFetch();
      });
    }

    // Sort Order Toggle Button
    const sortOrderBtn = document.getElementById("screenerSortOrderBtn");
    function updateSortOrderBtn() {
      if (!sortOrderBtn) return;
      sortOrderBtn.textContent = sortOrder === "desc" ? "⬇️" : "⬆️";
      sortOrderBtn.setAttribute(
        "aria-label",
        sortOrder === "desc"
          ? "降順（クリックで昇順に切り替え）"
          : "昇順（クリックで降順に切り替え）",
      );
    }

    if (sortOrderBtn) {
      sortOrderBtn.addEventListener("click", () => {
        sortOrder = sortOrder === "desc" ? "asc" : "desc";
        updateSortOrderBtn();
        updateTableSortIndicators();
        triggerFetch();
      });
    }

    function handleSortableHeader(th) {
      const col = th.dataset.sort;
      if (!col) return;
      if (sortBy === col) {
        sortOrder = sortOrder === "desc" ? "asc" : "desc";
      } else {
        sortBy = col;
        sortOrder = "desc";
      }
      if (sortEl) sortEl.value = sortBy;
      updateSortOrderBtn();
      updateTableSortIndicators();
      triggerFetch();
    }

    // Table Header Click-to-Sort (mouse + keyboard)
    const sortBtns = document.querySelectorAll(".th-sort-btn");
    sortBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        const th = btn.closest(".sortable-th");
        handleSortableHeader(th || btn);
      });
    });
    // Fallback: th-level click for older markup (no inner button)
    const sortableHeaders = document.querySelectorAll(".sortable-th");
    sortableHeaders.forEach((th) => {
      th.addEventListener("click", (e) => {
        if (e.target.closest(".th-sort-btn")) return;
        handleSortableHeader(th);
      });
    });

    // Reset Button
    const resetBtn = document.getElementById("screenerResetBtn");
    if (resetBtn) {
      resetBtn.addEventListener("click", () => {
        currentMarket = "all";
        currentSector = "all";
        currentPreset = "all";
        searchQuery = "";
        sortBy = "market_cap";
        sortOrder = "desc";

        marketBtns.forEach((b) => {
          const isActive = b.dataset.market === "all";
          b.classList.toggle("active", isActive);
          b.setAttribute("aria-pressed", String(isActive));
          b.setAttribute("tabindex", isActive ? "0" : "-1");
        });
        presetBtns.forEach((b) => {
          const isActive = b.dataset.preset === "all";
          b.classList.toggle("active", isActive);
          b.setAttribute("aria-pressed", String(isActive));
          b.setAttribute("tabindex", isActive ? "0" : "-1");
        });
        if (sectorEl) sectorEl.value = "all";
        if (searchEl) searchEl.value = "";
        if (sortEl) sortEl.value = "market_cap";
        updateSortOrderBtn();
        updateTableSortIndicators();

        triggerFetch();
      });
    }

    // Initial Fetch
    updateTableSortIndicators();
    fetchScreenerResults();
  }

  function updateTableSortIndicators() {
    document.querySelectorAll(".sortable-th").forEach((th) => {
      const col = th.dataset.sort;
      const indicator = th.querySelector(".sort-indicator");
      if (!indicator) return;
      if (col === sortBy) {
        th.classList.add("active-sort");
        th.setAttribute(
          "aria-sort",
          sortOrder === "desc" ? "descending" : "ascending",
        );
        indicator.textContent = sortOrder === "desc" ? " ▼" : " ▲";
      } else {
        th.classList.remove("active-sort");
        th.setAttribute("aria-sort", "none");
        indicator.textContent = "";
      }
    });
  }

  function renderActiveChips() {
    const chipsContainer = document.getElementById("screenerActiveChips");
    if (!chipsContainer) return;
    let pendingChipFocusIdx = null;
    chipsContainer.textContent = "";

    const chips = [];
    if (currentMarket !== "all") {
      const label = currentMarket === "us" ? "🇺🇸 米国株" : "🇯🇵 日本株";
      chips.push({ key: "market", label: `市場: ${label}` });
    }
    if (currentSector !== "all") {
      chips.push({ key: "sector", label: `セクター: ${currentSector}` });
    }
    if (currentPreset !== "all") {
      const presetLabels = {
        gainers: "上昇 (>0%)",
        hot: "大幅高 (>3%)",
        losers: "下落 (<0%)",
      };
      chips.push({
        key: "preset",
        label: `条件: ${presetLabels[currentPreset] || currentPreset}`,
      });
    }
    if (searchQuery) {
      chips.push({ key: "search", label: `検索: "${searchQuery}"` });
    }

    if (chips.length === 0) {
      chipsContainer.classList.add("hidden");
      return;
    }

    chipsContainer.classList.remove("hidden");
    chips.forEach((c, chipIdx) => {
      const chipEl = document.createElement("span");
      chipEl.className = "screener-chip";
      chipEl.textContent = `${c.label} ×`;
      chipEl.setAttribute("tabindex", "0");
      chipEl.setAttribute("role", "button");
      chipEl.setAttribute("aria-label", `${c.label} フィルターを解除`);
      chipEl.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          pendingChipFocusIdx = chipIdx;
          chipEl.click();
        }
      });
      chipEl.addEventListener("click", () => {
        if (c.key === "market") {
          currentMarket = "all";
          document
            .querySelectorAll("#screenerMarketToggle .screener-pill")
            .forEach((b) => {
              const isActive = b.dataset.market === "all";
              b.classList.toggle("active", isActive);
              b.setAttribute("aria-pressed", String(isActive));
              b.setAttribute("tabindex", isActive ? "0" : "-1");
            });
        } else if (c.key === "sector") {
          currentSector = "all";
          const s = document.getElementById("screenerSector");
          if (s) s.value = "all";
        } else if (c.key === "preset") {
          currentPreset = "all";
          document
            .querySelectorAll("#screenerChangePreset .preset-btn")
            .forEach((b) => {
              const isActive = b.dataset.preset === "all";
              b.classList.toggle("active", isActive);
              b.setAttribute("aria-pressed", String(isActive));
              b.setAttribute("tabindex", isActive ? "0" : "-1");
            });
        } else if (c.key === "search") {
          searchQuery = "";
          const input = document.getElementById("screenerSearch");
          if (input) input.value = "";
        }
        triggerFetch();
        if (pendingChipFocusIdx !== null) {
          const remainingChips =
            chipsContainer.querySelectorAll(".screener-chip");
          if (remainingChips.length > 0) {
            remainingChips[
              Math.min(pendingChipFocusIdx, remainingChips.length - 1)
            ].focus();
          } else {
            document.getElementById("screenerSearch")?.focus();
          }
          pendingChipFocusIdx = null;
        }
      });
      chipsContainer.appendChild(chipEl);
    });
  }

  function triggerFetchDebounced() {
    if (fetchTimeout) clearTimeout(fetchTimeout);
    fetchTimeout = setTimeout(fetchScreenerResults, 300);
  }

  function triggerFetch() {
    if (fetchTimeout) clearTimeout(fetchTimeout);
    fetchScreenerResults();
  }

  function getVisibleColSpan() {
    const thead = document.querySelector(".screener-table thead tr");
    if (!thead) return 8;
    const count = Array.from(thead.children).filter(
      (th) => window.getComputedStyle(th).display !== "none",
    ).length;
    return count || 8;
  }

  async function fetchScreenerResults() {
    const requestGeneration = ++screenerRequestGeneration;
    if (screenerAbortController) screenerAbortController.abort();
    const abortController = new AbortController();
    screenerAbortController = abortController;
    renderActiveChips();
    const tbody = document.getElementById("screenerTableBody");
    const countEl = document.getElementById("screenerResultsCount");
    if (!tbody) return;

    clearPendingScreenerRevertTimers();
    tbody.replaceChildren();
    const trLoading = document.createElement("tr");
    const tdLoading = createPlaceholderRowCell(
      "text-center loading-cell",
      "データをロード中...",
    );
    trLoading.appendChild(tdLoading);
    tbody.appendChild(trLoading);
    const params = new URLSearchParams({
      market: currentMarket,
      sector: currentSector,
      sort_by: sortBy,
      sort_order: sortOrder,
    });

    if (searchQuery) {
      params.append("q", searchQuery);
    }

    // Preset mapping to change_percent bounds
    if (currentPreset === "gainers") {
      params.append("min_change", "0.01");
    } else if (currentPreset === "hot") {
      params.append("min_change", "3.0");
    } else if (currentPreset === "losers") {
      params.append("max_change", "-0.01");
    }

    try {
      const { data } = await apiFetch(
        `/api/screener?${params.toString()}`,
        { signal: abortController.signal },
        { showToast: false },
      );
      if (requestGeneration !== screenerRequestGeneration) return;
      if (!data || !data.ok) {
        throw new Error(
          data?.details?.reason ||
            data?.message ||
            data?.error ||
            "データの取得に失敗しました",
        );
      }

      if (countEl) {
        // totalFiltered は上限で切られる前の真のマッチ数(totalは表示行数に
        // 丸められる)。古いバックエンド互換のため total をフォールバックに残す。
        countEl.textContent = data.totalFiltered ?? data.total ?? 0;
      }
      renderTableRows(data.stocks || [], requestGeneration);
    } catch (err) {
      if (requestGeneration !== screenerRequestGeneration) {
        return;
      }
      if (err?.name === "AbortError") {
        if (tbody && tbody.querySelector(".loading-cell")) {
          tbody.replaceChildren();
          const trAborted = document.createElement("tr");
          const tdAborted = createPlaceholderRowCell(
            "text-center empty-cell",
            "読み込みが中断されました。再試行してください。",
          );
          trAborted.appendChild(tdAborted);
          tbody.appendChild(trAborted);
        }
        return;
      }
      console.error("Screener fetch error:", err);
      if (countEl) {
        countEl.textContent = "0";
      }
      if (tbody) {
        tbody.replaceChildren();
        const trError = document.createElement("tr");
        const tdError = createPlaceholderRowCell(
          "text-center error-cell",
          `エラーが発生しました: ${err.message || String(err)}`,
        );
        trError.appendChild(tdError);
        tbody.appendChild(trError);
      }
    }
  }

  function parseFiniteScreenerNumber(val) {
    // Number() は " "(空白文字列)や [] を 0 に変換してしまうため、
    // 生値の形を先に検証してから数値化する。
    if (val == null || typeof val === "boolean" || Array.isArray(val))
      return null;
    const raw = typeof val === "string" ? val.trim() : val;
    if (raw === "") return null;
    const num = Number(raw);
    return Number.isFinite(num) ? num : null;
  }

  function formatCurrency(val, market) {
    const num = parseFiniteScreenerNumber(val);
    if (num === null) return "--";
    if (market === "jp") {
      return `¥${Math.round(num).toLocaleString("ja-JP")}`;
    }
    return `$${num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function formatMarketCap(val, market) {
    const num = parseFiniteScreenerNumber(val);
    if (num === null || num <= 0) return "--";
    if (market === "jp") {
      if (num >= 1e12) return `¥${(num / 1e12).toFixed(1)}兆`;
      if (num >= 1e8) return `¥${(num / 1e8).toFixed(0)}億`;
      return `¥${num.toLocaleString()}`;
    }
    if (num >= 1e12) return `$${(num / 1e12).toFixed(2)}T`;
    if (num >= 1e9) return `$${(num / 1e9).toFixed(2)}B`;
    if (num >= 1e6) return `$${(num / 1e6).toFixed(1)}M`;
    return `$${num.toLocaleString()}`;
  }

  function renderTableRows(stocks, requestGeneration) {
    const parseRangeFallback = (val) => {
      if (val == null || typeof val === "boolean" || Array.isArray(val))
        return null;
      const raw = typeof val === "string" ? val.trim() : val;
      if (raw === "") return null;
      const num = Number(raw);
      return Number.isFinite(num) ? num : null;
    };
    const tbody = document.getElementById("screenerTableBody");
    if (!tbody || requestGeneration !== screenerRequestGeneration) return;

    const safeStocks = Array.isArray(stocks)
      ? stocks.filter((s) => s && typeof s === "object")
      : [];

    if (safeStocks.length === 0) {
      clearPendingScreenerRevertTimers();
      tbody.replaceChildren();
      const trEmpty = document.createElement("tr");
      const tdEmpty = createPlaceholderRowCell(
        "text-center empty-cell",
        "指定した条件に該当する銘柄はありません。",
      );
      trEmpty.appendChild(tdEmpty);
      tbody.appendChild(trEmpty);
      return;
    }

    const fragment = document.createDocumentFragment();
    safeStocks.forEach((stock, idx) => {
      const tr = document.createElement("tr");
      tr.setAttribute("tabindex", idx === 0 ? "0" : "-1");
      tr.setAttribute("role", "row");
      tr.style.cursor = "pointer";
      tr.addEventListener("click", () => {
        if (stock.symbol) {
          const marketPart = stock.market
            ? `&market=${encodeURIComponent(stock.market)}`
            : "";
          window.location.href = `/main?q=${encodeURIComponent(stock.symbol)}${marketPart}`;
        }
      });
      tr.addEventListener("keydown", (e) => {
        if (e.target !== tr) return;
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          tr.click();
        } else if (e.key === "ArrowDown") {
          e.preventDefault();
          const next = tr.nextElementSibling;
          if (next && next.getAttribute("role") === "row") {
            tr.setAttribute("tabindex", "-1");
            next.setAttribute("tabindex", "0");
            next.focus();
          }
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          const prev = tr.previousElementSibling;
          if (prev && prev.getAttribute("role") === "row") {
            tr.setAttribute("tabindex", "-1");
            prev.setAttribute("tabindex", "0");
            prev.focus();
          }
        } else if (e.key === "Home") {
          e.preventDefault();
          const parent = tr.parentElement || tbody;
          const first = parent.querySelector('tr[role="row"]');
          if (first && first !== tr) {
            tr.setAttribute("tabindex", "-1");
            first.setAttribute("tabindex", "0");
            first.focus();
          }
        } else if (e.key === "End") {
          e.preventDefault();
          const parent = tr.parentElement || tbody;
          const rows = parent.querySelectorAll('tr[role="row"]');
          const last = rows.length > 0 ? rows[rows.length - 1] : null;
          if (last && last !== tr) {
            tr.setAttribute("tabindex", "-1");
            last.setAttribute("tabindex", "0");
            last.focus();
          }
        }
      });

      const parsedChangeVal = parseRangeFallback(stock.change_percent);
      const changeVal = parsedChangeVal === null ? NaN : parsedChangeVal;
      let changeClass = "neutral";
      let changeSign = "";
      if (Number.isFinite(changeVal)) {
        if (changeVal > 0) {
          changeClass = "plus";
          changeSign = "+";
        } else if (changeVal < 0) {
          changeClass = "minus";
        }
      }
      const pctStr = Number.isFinite(changeVal)
        ? `${changeSign}${changeVal.toFixed(2)}%`
        : "--%";

      // Symbol & Name Cell
      const nameTd = document.createElement("td");
      nameTd.className = "stock-symbol-cell";
      const flexDiv = document.createElement("div");
      flexDiv.className = "symbol-name-flex";
      const symCode = document.createElement("strong");
      symCode.className = "sym-code";
      symCode.textContent = stock.symbol;
      const symName = document.createElement("span");
      symName.className = "sym-name";
      symName.textContent = stock.name || "";
      flexDiv.appendChild(symCode);
      flexDiv.appendChild(symName);
      nameTd.appendChild(flexDiv);
      tr.appendChild(nameTd);

      // Market Badge Cell
      const mktTd = document.createElement("td");
      const mktBadge = document.createElement("span");
      // ペイロードの market は us/jp のみを想定。想定外値でもクラス名に
      // そのまま展開せず正規化する。
      const normalizedMarket = stock.market === "jp" ? "jp" : "us";
      mktBadge.className = `mkt-badge ${normalizedMarket}`;
      mktBadge.textContent = normalizedMarket === "jp" ? "🇯🇵 JP" : "🇺🇸 US";
      mktTd.appendChild(mktBadge);
      tr.appendChild(mktTd);

      // Sector Cell
      const sectorTd = document.createElement("td");
      sectorTd.className = "sector-cell";
      sectorTd.textContent = stock.sector || "Other";
      tr.appendChild(sectorTd);

      // Price Cell
      const priceTd = document.createElement("td");
      priceTd.className = "text-right price-cell";
      priceTd.textContent = formatCurrency(stock.price, normalizedMarket);
      tr.appendChild(priceTd);

      // Change Cell
      const changeTd = document.createElement("td");
      changeTd.className = `text-right change-cell ${changeClass}`;
      changeTd.textContent = pctStr;
      tr.appendChild(changeTd);

      // High / Low Range Cell
      const rangeTd = document.createElement("td");
      rangeTd.className = "text-right range-cell";
      const isJp = normalizedMarket === "jp";
      const highNum =
        typeof parseFiniteScreenerNumber === "function"
          ? parseFiniteScreenerNumber(stock.high)
          : parseRangeFallback(stock.high);
      const lowNum =
        typeof parseFiniteScreenerNumber === "function"
          ? parseFiniteScreenerNumber(stock.low)
          : parseRangeFallback(stock.low);
      const highStr =
        highNum !== null && highNum > 0
          ? isJp
            ? Math.round(highNum).toLocaleString()
            : highNum.toFixed(2)
          : "--";
      const lowStr =
        lowNum !== null && lowNum > 0
          ? isJp
            ? Math.round(lowNum).toLocaleString()
            : lowNum.toFixed(2)
          : "--";
      rangeTd.textContent = `${highStr} / ${lowStr}`;
      tr.appendChild(rangeTd);

      // Market Cap Cell
      const capTd = document.createElement("td");
      capTd.className = "text-right cap-cell";
      capTd.textContent = formatMarketCap(stock.market_cap, normalizedMarket);
      tr.appendChild(capTd);

      // Action Cell
      const actTd = document.createElement("td");
      actTd.className = "text-center action-cell";

      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "screener-add-btn";
      addBtn.textContent = "➕ 追加";
      addBtn.setAttribute(
        "aria-label",
        `${stock.name || stock.symbol} をウォッチリストに追加`,
      );
      let revertTimerId = null;
      const clearRevertTimer = () => {
        if (revertTimerId !== null) {
          pendingScreenerRevertTimers.delete(revertTimerId);
          clearTimeout(revertTimerId);
          revertTimerId = null;
        }
      };
      const scheduleRevertLabel = () => {
        clearRevertTimer();
        const timerId = setTimeout(() => {
          pendingScreenerRevertTimers.delete(timerId);
          if (revertTimerId === timerId) revertTimerId = null;
          if (
            addBtn.dataset.inFlight !== "true" &&
            !addBtn.classList.contains("added")
          ) {
            addBtn.textContent = "➕ 追加";
          }
        }, 2500);
        revertTimerId = timerId;
        pendingScreenerRevertTimers.add(timerId);
      };
      addBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (addBtn.dataset.inFlight === "true") return;
        clearRevertTimer();
        addBtn.dataset.inFlight = "true";
        addBtn.disabled = true;
        addBtn.textContent = "追加中...";
        try {
          const fetchFn = typeof csrfFetch === "function" ? csrfFetch : fetch;
          const res = await fetchFn("/api/stocks/add", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
            },
            body: JSON.stringify({
              symbol: stock.symbol,
              market: normalizedMarket,
              name: stock.name || stock.symbol,
            }),
          });
          const data = await res.json().catch(() => ({}));
          if (res.ok && (data?.ok || data?.success)) {
            addBtn.textContent = "✓ 追加済";
            addBtn.className = "screener-add-btn added";
            if (typeof showToast === "function") {
              showToast(
                "✓ " +
                  (stock.name || stock.symbol) +
                  " をウォッチリストに追加しました",
                "#7dffb0",
              );
            }
          } else if (data?.details?.reason === "既に追加済み") {
            addBtn.textContent = "✓ 追加済";
            addBtn.className = "screener-add-btn added";
            if (typeof showToast === "function") {
              showToast(stock.symbol + " は既に追加されています", "#ffb86c");
            }
          } else {
            const reason =
              data?.details?.reason ||
              data?.error ||
              "銘柄の追加に失敗しました";
            addBtn.textContent = "再試行";
            addBtn.title = reason;
            addBtn.disabled = false;
            scheduleRevertLabel();
            if (typeof showToast === "function") {
              showToast(reason, "#ff5555");
            }
          }
        } catch (_err) {
          addBtn.textContent = "エラー";
          addBtn.disabled = false;
          scheduleRevertLabel();
          if (typeof showToast === "function") {
            showToast("通信エラーが発生しました", "#ff5555");
          }
        } finally {
          delete addBtn.dataset.inFlight;
        }
      });

      actTd.appendChild(addBtn);
      tr.appendChild(actTd);

      fragment.appendChild(tr);
    });

    requestAnimationFrame(() => {
      if (requestGeneration !== screenerRequestGeneration) return;
      // The old rows (and their pending label-revert timers) are about to be
      // discarded; clear the timers so they cannot fire against detached nodes.
      clearPendingScreenerRevertTimers();
      tbody.replaceChildren();
      tbody.appendChild(fragment);
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initScreener();
    syncStaticColspanPlaceholders();
  });
  if (
    typeof window !== "undefined" &&
    typeof window.addEventListener === "function"
  ) {
    window.addEventListener("resize", syncStaticColspanPlaceholders);
    const cleanupScreenerResources = () => {
      if (typeof screenerRequestGeneration === "number") {
        screenerRequestGeneration += 1;
      }
      window.removeEventListener?.("resize", syncStaticColspanPlaceholders);
      if (fetchTimeout) {
        clearTimeout(fetchTimeout);
        fetchTimeout = null;
      }
      if (screenerAbortController) {
        screenerAbortController.abort();
        screenerAbortController = null;
      }
      if (typeof clearPendingScreenerRevertTimers === "function") {
        clearPendingScreenerRevertTimers();
      }
    };
    window.addEventListener("beforeunload", cleanupScreenerResources);
    window.addEventListener("pagehide", cleanupScreenerResources);
    window.addEventListener("pageshow", (event) => {
      if (!event?.persisted) return;
      window.removeEventListener?.("resize", syncStaticColspanPlaceholders);
      window.addEventListener("resize", syncStaticColspanPlaceholders);
      syncStaticColspanPlaceholders();
      fetchScreenerResults();
    });
  }
})();
