/**
 * realtime_client.js - Realtime Stock Data Stream & UI Flash Highlighter
 *
 * Handles ``realtime_update`` deltas pushed over the main SSE stream.
 *
 * The SSE connection itself is owned exclusively by api.js ``connectSSE()``
 * (APIClient with heartbeat monitoring + exponential-backoff reconnection).
 * This module does NOT open its own EventSource — it only exposes
 * ``window.handleRealtimeDeltas`` which api.js invokes when a
 * ``realtime_update`` event arrives. This keeps a single stream per page and
 * avoids duplicate connections / delta-consumption races.
 */

(function () {
  "use strict";

  function isJpSymbol(symbol, market) {
    if (market === "jp") return true;
    if (typeof symbol !== "string") return false;
    const upper = symbol.toUpperCase();
    if (upper.endsWith(".T")) return true;
    const bare = upper.includes(":")
      ? upper.slice(upper.lastIndexOf(":") + 1)
      : upper;
    const code = bare.endsWith(".T") ? bare.slice(0, -2) : bare;
    return /^[0-9][A-Z0-9]{3}$/.test(code);
  }

  function roundChange(value, symbol, market) {
    const decimals = isJpSymbol(symbol, market) ? 2 : 4;
    const factor = 10 ** decimals;
    let rounded = Math.round((value + Number.EPSILON) * factor) / factor;
    if (Object.is(rounded, -0)) rounded = 0;
    return rounded;
  }

  function roundPercent(value) {
    let rounded = Math.round((value + Number.EPSILON) * 100) / 100;
    if (Object.is(rounded, -0)) rounded = 0;
    return rounded;
  }

  /**
   * Calculate exponential backoff delay with full jitter for reconnection.
   * Prevents thundering herd when server recovers or network reconnects.
   *
   * @param {number} [attempt=0] - Reconnect attempt count (0-based)
   * @param {number} [baseDelay=1000] - Base delay in milliseconds
   * @param {number} [maxDelay=30000] - Maximum delay cap in milliseconds
   * @returns {number} Delay in milliseconds with jitter applied
   */
  function calculateReconnectDelay(
    attempt = 0,
    baseDelay = 1000,
    maxDelay = 30000,
  ) {
    const safeAttempt = Math.max(
      0,
      Number.isFinite(attempt) ? Math.floor(attempt) : 0,
    );
    const safeBase = Math.max(
      50,
      Number.isFinite(baseDelay) ? baseDelay : 1000,
    );
    const safeMax = Math.max(
      safeBase,
      Number.isFinite(maxDelay) ? maxDelay : 30000,
    );

    const calculatedDelay = Math.min(
      safeBase * Math.pow(2, safeAttempt),
      safeMax,
    );
    const jitter = 0.5 + Math.random() * 0.5;
    return Math.round(calculatedDelay * jitter);
  }

  class RealtimeStockClient {
    constructor() {
      // Previous prices are per-card UI state, not a symbol registry. They are
      // kept on the card element (__realtimePrevPrice) so their lifetime is the
      // card's lifetime: removing a watchlist entry/card releases the value
      // instead of leaving it in a map that grows for the whole session and
      // makes a re-added card flash against a price it never displayed.
      this.domCache = new Map();
      // Pending rAF batches. A snapshot is applied synchronously by api.js;
      // without flushing these first, a replayed delta queued before the
      // snapshot could run afterwards and regress the displayed price.
      this._pendingDeltaFrames = [];
      this.reconnectAttempt = 0;
      this.reconnectTimer = null;
      this.baseReconnectDelay = 1000;
      this.maxReconnectDelay = 30000;
    }

    /**
     * Compute reconnection backoff with full jitter for the given attempt.
     * @param {number} [attempt] - Reconnection attempt (defaults to internal counter)
     * @param {number} [baseDelay] - Base delay in milliseconds
     * @param {number} [maxDelay] - Maximum delay in milliseconds
     * @returns {number} Reconnection delay in ms with jitter applied
     */
    calculateReconnectDelay(attempt, baseDelay, maxDelay) {
      const att = attempt !== undefined ? attempt : this.reconnectAttempt;
      const base =
        baseDelay !== undefined ? baseDelay : this.baseReconnectDelay;
      const max = maxDelay !== undefined ? maxDelay : this.maxReconnectDelay;
      return calculateReconnectDelay(att, base, max);
    }

    /**
     * Get next reconnection delay with jitter and increment internal attempt counter.
     * @param {number} [baseDelay]
     * @param {number} [maxDelay]
     * @returns {number}
     */
    getNextReconnectDelay(baseDelay, maxDelay) {
      const delay = this.calculateReconnectDelay(
        this.reconnectAttempt,
        baseDelay,
        maxDelay,
      );
      this.reconnectAttempt++;
      return delay;
    }

    /**
     * Reset reconnection state and clear any pending reconnection timer.
     */
    resetReconnect() {
      this.reconnectAttempt = 0;
      if (this.reconnectTimer) {
        clearTimeout(this.reconnectTimer);
        this.reconnectTimer = null;
      }
    }

    destroy() {
      this.resetReconnect();
      const pending = this._pendingDeltaFrames || [];
      this._pendingDeltaFrames = [];
      pending.forEach((entry) => {
        try {
          if (
            typeof window !== "undefined" &&
            typeof window.cancelAnimationFrame === "function"
          ) {
            window.cancelAnimationFrame(entry.frame);
          }
        } catch {
          // no-op: the frame may already have run
        }
      });
      this.domCache.clear();
    }

    /**
     * Schedule a reconnection callback with full jitter exponential backoff.
     * @param {Function} reconnectFn - Function to execute on reconnect
     * @param {Function} [onScheduled] - Optional callback receiving the calculated delay
     * @returns {number} The scheduled delay in ms
     */
    scheduleReconnect(reconnectFn, onScheduled) {
      if (this.reconnectTimer) {
        clearTimeout(this.reconnectTimer);
        this.reconnectTimer = null;
      }
      const delay = this.getNextReconnectDelay();
      if (typeof onScheduled === "function") {
        onScheduled(delay, this.reconnectAttempt);
      }
      this.reconnectTimer = setTimeout(() => {
        this.reconnectTimer = null;
        if (typeof reconnectFn === "function") {
          reconnectFn();
        }
      }, delay);
      return delay;
    }

    _getElements(symbol) {
      const registryVersion =
        typeof window.getWrapperRegistryVersion === "function"
          ? window.getWrapperRegistryVersion()
          : 0;
      let cached = this.domCache.get(symbol);
      const isStale =
        !cached ||
        cached.registryVersion !== registryVersion ||
        cached.wrappers.length === 0 ||
        cached.wrappers.some((el) => !el.isConnected) ||
        cached.ptsElements.some((el) => !el.isConnected);

      if (isStale) {
        // Bound the cache: prune entries whose elements no longer exist so a
        // long session with many add/remove cycles cannot grow it unboundedly.
        if (this.domCache.size > 500) {
          for (const [key, entry] of this.domCache) {
            const detached =
              !entry.wrappers.some((el) => el.isConnected) &&
              !entry.ptsElements.some((el) => el.isConnected);
            if (detached) this.domCache.delete(key);
          }
          if (this.domCache.size > 500) this.domCache.clear();
        }

        const bareSymbol = symbol.includes(":")
          ? symbol.slice(symbol.lastIndexOf(":") + 1)
          : symbol;
        const cleanCode = bareSymbol.replace(/\.T$/i, "");

        const esc =
          typeof CSS !== "undefined" && typeof CSS.escape === "function"
            ? CSS.escape
            : function (s) {
                return String(s).replace(/[^a-zA-Z0-9_-]/g, function (c) {
                  return "\\" + c;
                });
              };
        const wrapperSelectors = [
          `.stock-wrapper[data-symbol="${esc(symbol)}"]`,
          `.stock-wrapper[data-symbol="${esc(bareSymbol)}"]`,
          `.stock-wrapper[data-symbol="${esc(cleanCode + ".T")}"]`,
          `.stock-wrapper[data-symbol="${esc(cleanCode)}"]`,
        ];
        const wrappers = Array.from(
          document.querySelectorAll(wrapperSelectors.join(",")),
        );

        const ptsSelectors = [
          `.stock-wrapper[data-symbol="${esc(symbol)}"] .compact-pts`,
          `.stock-wrapper[data-symbol="${esc(bareSymbol)}"] .compact-pts`,
          `.stock-wrapper[data-symbol="${esc(cleanCode + ".T")}"] .compact-pts`,
          `.stock-wrapper[data-symbol="${esc(cleanCode)}"] .compact-pts`,
        ];
        const ptsElements = Array.from(
          document.querySelectorAll(ptsSelectors.join(",")),
        );

        cached = {
          bareSymbol,
          cleanCode,
          wrappers,
          ptsElements,
          registryVersion,
        };
        this.domCache.set(symbol, cached);
      }
      return cached;
    }

    /**
     * Queue one delta batch for the next animation frame and remember it so a
     * synchronous snapshot can flush (and thereby order) it first.
     * @param {Function} apply
     */
    _scheduleDelta(apply) {
      const entry = { frame: 0, apply };
      entry.frame = window.requestAnimationFrame(() => {
        const index = this._pendingDeltaFrames.indexOf(entry);
        if (index !== -1) this._pendingDeltaFrames.splice(index, 1);
        apply();
      });
      this._pendingDeltaFrames.push(entry);
    }

    /**
     * Apply every queued delta batch immediately, in arrival order, and cancel
     * its pending animation frame. Called by api.js before a snapshot/diff is
     * applied so an older queued delta cannot overwrite newer snapshot data.
     */
    flushPendingDeltas() {
      const pending = this._pendingDeltaFrames;
      this._pendingDeltaFrames = [];
      pending.forEach((entry) => {
        try {
          window.cancelAnimationFrame(entry.frame);
        } catch {
          // no-op: the frame may already have run
        }
        entry.apply();
      });
    }

    /**
     * Apply PTS (after-hours) quote deltas to matching stock cards.
     * @param {Object} deltas - Map of symbol -> { price, pts_trading, ... }
     */
    handlePtsDeltas(deltas) {
      if (document.hidden) {
        // Flush any pre-hide rAF delta batch first so paused animation frames
        // cannot fire upon tab restore and overwrite newer hidden-tab state.
        this.flushPendingDeltas();
        // (L14, 2026-11-07 review) rAF callbacks never fire while the tab
        // is hidden: the deltas (and their payload closures) piled up and
        // flushed in one burst on return — and a queued OLDER delta could
        // apply after a newer snapshot, regressing displayed prices for one
        // update cycle. Apply synchronously instead (mirrors processSseData).
        this._applyPtsDeltasNow(deltas);
        return;
      }
      this._scheduleDelta(() => this._applyPtsDeltasNow(deltas));
    }

    _parsePositivePrice(val) {
      if (val === null || val === undefined || typeof val === "boolean") {
        return null;
      }
      if (typeof val === "number") {
        return Number.isFinite(val) && val > 0 ? val : null;
      }
      if (typeof val === "string") {
        const trimmed = val.trim();
        if (trimmed && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(trimmed)) {
          const num = Number(trimmed);
          return Number.isFinite(num) && num > 0 ? num : null;
        }
      }
      return null;
    }

    _forEachMatchingStateStock(symbol, cached, preferredMarket, callback) {
      if (!window.state || !window.state.stocks) return;
      const normalized =
        typeof preferredMarket === "string"
          ? preferredMarket.trim().toLowerCase()
          : "";
      const explicitMarket =
        normalized === "us" || normalized === "jp" || normalized === "idx"
          ? normalized
          : null;
      ["us", "jp", "idx"].forEach((m) => {
        if (explicitMarket && m !== explicitMarket) return;
        const list = window.state.stocks[m];
        if (!Array.isArray(list)) return;
        const sItem = list.find(
          (st) =>
            st &&
            (st.symbol === symbol ||
              st.symbol === cached.bareSymbol ||
              st.symbol === `${cached.cleanCode}.T` ||
              st.symbol === cached.cleanCode),
        );
        if (sItem) {
          callback(sItem, m);
        }
      });
    }

    _syncStatePtsPrice(symbol, cached, ptsPrice, preferredMarket = null) {
      this._forEachMatchingStateStock(
        symbol,
        cached,
        preferredMarket,
        (sItem) => {
          sItem.pts_price = ptsPrice;
          sItem.__live_update = true;
        },
      );
    }

    /**
     * Tombstone row sent by the engine when a symbol was unregistered: it
     * carries no usable price, only the removal marker. A row is a removal
     * iff it is a plain object with ``_removed === true`` and no price — a
     * genuine quote always carries a positive price, so a producer payload
     * can never be misread as a removal. Malformed/absent values are not
     * tombstones (they fall through to the existing invalid-price guards).
     * @param {Object} data - One delta row.
     * @returns {boolean}
     */
    _isRemovalTombstone(data) {
      return (
        data !== null &&
        typeof data === "object" &&
        !Array.isArray(data) &&
        data._removed === true &&
        this._parsePositivePrice(data.price) === null
      );
    }

    /**
     * Remove every DOM card and state entry for a removed symbol, reusing
     * the single-owner teardown/purge helpers the mode-1 `_removed` diff
     * path already uses, so a mode-2 removal leaves no residue either:
     * chart/abort-controller teardown, wrapper unregistration, per-stockKey
     * cache purge, and the `window.state.stocks` entry. DOM-cache entries
     * are evicted (they would otherwise keep returning the detached
     * wrappers until the registry version changes). Card counting and the
     * portfolio tab are refreshed when the helpers exist.
     * @param {string} symbol - Delta key (any market_store spelling).
     * @param {Object} data - Tombstone row (may carry a market hint).
     */
    _applyRemovalTombstone(symbol, data) {
      const cached = this._getElements(symbol);
      const marketHint =
        data && typeof data.market === "string" ? data.market : null;

      // Drop the state entries through the state manager so every
      // subscribe("stocks") listener (not only the ad-hoc updateTabCounts
      // call below) observes the removal. Splicing state.stocks[m] in place
      // skipped _notify entirely and left listeners blind to the removal.
      if (window.state && window.state.stocks) {
        const currentStocks = window.state.stocks;
        const nextStocks = { ...currentStocks };
        let removedAny = false;
        ["us", "jp", "idx"].forEach((m) => {
          if (marketHint && m !== marketHint) return;
          const list = currentStocks[m];
          if (!Array.isArray(list)) return;
          const remaining = list.filter(
            (st) =>
              !(
                st &&
                (st.symbol === symbol ||
                  st.symbol === cached.bareSymbol ||
                  st.symbol === `${cached.cleanCode}.T` ||
                  st.symbol === cached.cleanCode)
              ),
          );
          if (remaining.length !== list.length) {
            nextStocks[m] = remaining;
            removedAny = true;
          }
        });
        if (removedAny && typeof window.state.updateStocks === "function") {
          window.state.updateStocks(nextStocks);
        } else {
          if (removedAny) {
            // Minimal state stubs (tests / embedded consumers) may not expose
            // the state manager's updateStocks; keep the previous in-place
            // contract for those while the real StateManager path notifies.
            ["us", "jp", "idx"].forEach((m) => {
              if (nextStocks[m] === currentStocks[m]) return;
              const list = currentStocks[m];
              if (Array.isArray(list)) {
                list.length = 0;
                list.push(...nextStocks[m]);
              } else {
                currentStocks[m] = nextStocks[m];
              }
            });
          }
          if (typeof window.state.invalidateStockKeyIndex === "function") {
            window.state.invalidateStockKeyIndex();
          } else if (typeof window.invalidateStockKeyIndex === "function") {
            window.invalidateStockKeyIndex();
          }
        }
      }

      const seenWrappers = new Set();
      const seenStockKeys = new Set();
      const teardownWrapper = (wrapper) => {
        if (!wrapper || seenWrappers.has(wrapper)) return;
        if (
          marketHint &&
          wrapper.dataset &&
          typeof wrapper.dataset.market === "string" &&
          wrapper.dataset.market &&
          wrapper.dataset.market !== marketHint
        ) {
          return;
        }
        seenWrappers.add(wrapper);
        const stockKey =
          wrapper.dataset && wrapper.dataset.stockKey
            ? wrapper.dataset.stockKey
            : null;
        if (typeof window._teardownStockWrapper === "function" && stockKey) {
          window._teardownStockWrapper(wrapper, {
            purgeCaches: true,
            removeNode: true,
          });
        } else {
          if (stockKey) seenStockKeys.add(stockKey);
          if (typeof wrapper.remove === "function") wrapper.remove();
        }
      };
      (cached.wrappers || []).forEach(teardownWrapper);
      // Also catch cards the domCache did not know about (e.g. created after
      // the last lookup): query by every spelling the cache lookup uses.
      if (typeof document !== "undefined") {
        const esc =
          typeof CSS !== "undefined" && typeof CSS.escape === "function"
            ? CSS.escape
            : function (s) {
                return String(s).replace(/[^a-zA-Z0-9_-]/g, function (c) {
                  return "\\" + c;
                });
              };
        const selectors = [
          `.stock-wrapper[data-symbol="${esc(symbol)}"]`,
          `.stock-wrapper[data-symbol="${esc(cached.bareSymbol)}"]`,
          `.stock-wrapper[data-symbol="${esc(`${cached.cleanCode}.T`)}"]`,
          `.stock-wrapper[data-symbol="${esc(cached.cleanCode)}"]`,
        ];
        document.querySelectorAll(selectors.join(",")).forEach(teardownWrapper);
      }
      const candidateMarkets = marketHint
        ? [marketHint]
        : ["us", "jp", "idx", "portfolio"];
      const candidateSymbols = [
        symbol,
        cached.bareSymbol,
        cached.cleanCode ? `${cached.cleanCode}.T` : "",
        cached.cleanCode,
      ].filter((s) => typeof s === "string" && s);
      candidateMarkets.forEach((mkt) => {
        candidateSymbols.forEach((cand) => {
          seenStockKeys.add(`${mkt}:${cand}`);
        });
      });
      seenStockKeys.forEach((stockKey) => {
        if (typeof window.purgeStockKeyCaches === "function") {
          window.purgeStockKeyCaches(stockKey);
        }
      });
      // Evict every domCache spelling so a later lookup cannot resurrect
      // the detached wrappers.
      [
        symbol,
        cached.bareSymbol,
        `${cached.cleanCode}.T`,
        cached.cleanCode,
      ].forEach((key) => {
        if (typeof key === "string" && key) this.domCache.delete(key);
      });

      if (typeof window !== "undefined") {
        if (typeof window.updateTabCounts === "function") {
          window.updateTabCounts();
        }
        if (
          document.querySelector?.(".tab.active")?.id === "tab-portfolio" &&
          typeof window.debouncedRenderPortfolio === "function"
        ) {
          window.debouncedRenderPortfolio();
        }
      }
    }

    _applyPtsDeltasNow(deltas) {
      Object.keys(deltas).forEach((symbol) => {
        const rawData = deltas[symbol];
        if (!rawData) return;
        if (this._isRemovalTombstone(rawData)) {
          this._applyRemovalTombstone(symbol, rawData);
          return;
        }
        // U-05 (complete): while hidden, sync state only. DOM text updates
        // are deferred to the visibility-restore reconciliation
        // (index_main renderStocks from state), matching api.js hidden
        // snapshot handling. Tombstones above still apply (card removal
        // must not leave a stale card on return).

        const rawPrice = rawData.price;
        const isExplicitClear =
          rawPrice === null ||
          rawPrice === undefined ||
          rawPrice === "" ||
          rawPrice === "--" ||
          rawPrice === 0 ||
          rawPrice === "0";
        const validPtsPrice = this._parsePositivePrice(rawPrice);
        if (!isExplicitClear && validPtsPrice === null) {
          return;
        }

        const normalizedPtsPrice = validPtsPrice;
        const cached = this._getElements(symbol);
        this._syncStatePtsPrice(
          symbol,
          cached,
          normalizedPtsPrice,
          rawData.market,
        );
        if (document.hidden) {
          // U-05: state is synced; PTS element text/hash updates wait for
          // the visibility-restore full re-render from state.
          this._markHiddenUpdatesPending();
          return;
        }
        const targetMarket =
          rawData.market === "us" ||
          rawData.market === "jp" ||
          rawData.market === "idx"
            ? rawData.market
            : null;
        const syncedWrappers = new Set(
          (Array.isArray(cached.wrappers) ? cached.wrappers : []).filter(
            (w) =>
              !targetMarket ||
              !w?.dataset?.market ||
              w.dataset.market === targetMarket,
          ),
        );

        cached.ptsElements.forEach((el) => {
          const wrapper = el.closest(".stock-wrapper");
          if (
            targetMarket &&
            wrapper?.dataset?.market &&
            wrapper.dataset.market !== targetMarket
          ) {
            return;
          }
          if (wrapper) syncedWrappers.add(wrapper);
          const stockCtx = (wrapper && wrapper.__stockData) || rawData;
          let txt = "";
          if (normalizedPtsPrice !== null) {
            if (typeof window.formatPtsPriceText === "function") {
              txt = window.formatPtsPriceText(normalizedPtsPrice, stockCtx);
            } else {
              txt =
                typeof window.formatPrice === "function"
                  ? `PTS ${window.formatPrice(normalizedPtsPrice, stockCtx)}`
                  : `PTS ${normalizedPtsPrice}`;
            }
          }
          if (el.textContent !== txt) el.textContent = txt;
          if (txt) {
            el.hidden = false;
            if (typeof el.removeAttribute === "function") {
              el.removeAttribute("aria-hidden");
            }
          } else {
            el.hidden = true;
            if (typeof el.setAttribute === "function") {
              el.setAttribute("aria-hidden", "true");
            }
          }
        });

        syncedWrappers.forEach((wrapper) => {
          if (wrapper && wrapper.__stockData) {
            wrapper.__stockData.pts_price = normalizedPtsPrice;
            if (
              wrapper.dataset &&
              typeof window.stockRenderHash === "function"
            ) {
              wrapper.dataset.lastDataHash = window.stockRenderHash(
                wrapper.__stockData,
              );
            }
          }
        });
      });
    }
    /**
     * Mark that hidden-tab updates skipped DOM writes.
     *
     * The visibility-restore reconciliation in index_main is gated on
     * ``sseState.hiddenUpdatesPending``, which the api.js snapshot/diff path
     * sets. The realtime hidden branches below also skip DOM writes, so they
     * must mark it too; otherwise a quiet or closed market leaves stale cards
     * until the next stream frame.
     */
    _markHiddenUpdatesPending() {
      if (typeof sseState !== "undefined" && sseState) {
        sseState.hiddenUpdatesPending = true;
      }
    }

    /**
     * Apply realtime price deltas to matching DOM elements.
     * @param {Object} deltas - Map of symbol -> { price, change, ... }
     */
    handleDeltas(deltas) {
      if (document.hidden) {
        this.flushPendingDeltas();
        // (L14) see handlePtsDeltas.
        this._applyDeltasNow(deltas);
        return;
      }
      this._scheduleDelta(() => this._applyDeltasNow(deltas));
    }

    _applyDeltasNow(deltas) {
      let hasStockUpdate = false;
      Object.keys(deltas).forEach((symbol) => {
        const data = deltas[symbol];
        if (!data) return;
        if (this._isRemovalTombstone(data)) {
          this._applyRemovalTombstone(symbol, data);
          hasStockUpdate = true;
          return;
        }

        const validPrice = this._parsePositivePrice(data.price);
        const newPrice = validPrice;

        const cached = this._getElements(symbol);

        // 1. Sync delta with global window.state.stocks & compute change from yfinance previous_close
        const toStrictFinite = (v) => {
          if (
            v === null ||
            v === undefined ||
            typeof v === "boolean" ||
            (typeof v === "string" && v.trim() === "")
          ) {
            return NaN;
          }
          const n = Number(v);
          return Number.isFinite(n) ? n : NaN;
        };
        const rawIncomingPrevClose = toStrictFinite(data.previous_close);
        const incomingPrevClose =
          Number.isFinite(rawIncomingPrevClose) && rawIncomingPrevClose > 0
            ? rawIncomingPrevClose
            : null;
        let yfPrevClose = incomingPrevClose;
        let hasResolvedFromState = false;
        const rawDataChange = toStrictFinite(data.change);
        const rawDataPct = toStrictFinite(data.change_percent);
        let resolvedDeltaChange = Number.isFinite(rawDataChange)
          ? rawDataChange
          : undefined;
        let resolvedDeltaPct = Number.isFinite(rawDataPct)
          ? rawDataPct
          : undefined;
        let foundStock = null;
        let foundMarket = null;

        this._forEachMatchingStateStock(
          symbol,
          cached,
          data.market,
          (sItem, m) => {
            hasStockUpdate = true;
            foundStock = sItem;
            foundMarket = sItem.market || m;
            // Resolve yfinance previous close per matched stock item so one
            // market bucket never leaks into another.
            let itemPrevClose = incomingPrevClose;
            if (!itemPrevClose) {
              const statePrevClose = toStrictFinite(sItem.previous_close);
              if (Number.isFinite(statePrevClose) && statePrevClose > 0) {
                itemPrevClose = statePrevClose;
              } else {
                const p = toStrictFinite(sItem.price);
                const c = toStrictFinite(sItem.change);
                if (Number.isFinite(p) && Number.isFinite(c) && p - c > 0) {
                  itemPrevClose = p - c;
                  sItem.previous_close = itemPrevClose;
                }
              }
            }

            let effectiveChange = Number.isFinite(rawDataChange)
              ? rawDataChange
              : data.change;
            let effectivePct = Number.isFinite(rawDataPct)
              ? rawDataPct
              : data.change_percent;
            if (itemPrevClose && itemPrevClose > 0 && validPrice !== null) {
              const diff = validPrice - itemPrevClose;
              const itemMarket = sItem.market || m;
              effectiveChange = roundChange(diff, symbol, itemMarket);
              effectivePct = roundPercent((diff / itemPrevClose) * 100);
            }
            if (!hasResolvedFromState && itemPrevClose) {
              hasResolvedFromState = true;
              yfPrevClose = itemPrevClose;
              resolvedDeltaChange = effectiveChange;
              resolvedDeltaPct = effectivePct;
            }

            if (validPrice !== null) {
              sItem.price = validPrice;
              sItem.__live_update = true;
            }
            if (
              effectiveChange != null &&
              typeof effectiveChange === "number" &&
              Number.isFinite(effectiveChange)
            ) {
              sItem.change = effectiveChange;
              sItem.__live_update = true;
            }
            if (
              effectivePct != null &&
              typeof effectivePct === "number" &&
              Number.isFinite(effectivePct)
            ) {
              sItem.change_percent = effectivePct;
              sItem.__live_update = true;
            }
            if (
              data.volume != null &&
              typeof data.volume !== "boolean" &&
              Number.isFinite(Number(data.volume)) &&
              Number(data.volume) > 0
            ) {
              sItem.volume = Number(data.volume);
              sItem.__live_update = true;
            }
          },
        );

        const effectiveMarket =
          data.market || (foundStock ? foundStock.market || foundMarket : null);

        // If not resolved from state, check if delta had calculated change/pct
        if (resolvedDeltaChange != null) {
          data.change = resolvedDeltaChange;
          data.change_percent = resolvedDeltaPct;
          if (yfPrevClose) {
            data.previous_close = yfPrevClose;
          }
        } else if (
          data.change == null &&
          yfPrevClose &&
          yfPrevClose > 0 &&
          validPrice !== null
        ) {
          const diff = validPrice - yfPrevClose;
          data.change = roundChange(diff, symbol, effectiveMarket);
          data.change_percent = roundPercent((diff / yfPrevClose) * 100);
          data.previous_close = yfPrevClose;
        }

        if (typeof data.change === "number" && Number.isFinite(data.change)) {
          data.change = roundChange(data.change, symbol, effectiveMarket);
        }
        if (
          typeof data.change_percent === "number" &&
          Number.isFinite(data.change_percent)
        ) {
          data.change_percent = roundPercent(data.change_percent);
        }

        const sanitizedDelta = { ...data };
        delete sanitizedDelta.symbol;
        delete sanitizedDelta.market;
        delete sanitizedDelta.name;
        delete sanitizedDelta.currency;
        delete sanitizedDelta.tv_symbol;
        if (validPrice !== null) {
          sanitizedDelta.price = validPrice;
        } else {
          delete sanitizedDelta.price;
        }
        if (
          sanitizedDelta.change != null &&
          (typeof sanitizedDelta.change !== "number" ||
            !Number.isFinite(sanitizedDelta.change))
        ) {
          delete sanitizedDelta.change;
        }
        if (
          sanitizedDelta.change_percent != null &&
          (typeof sanitizedDelta.change_percent !== "number" ||
            !Number.isFinite(sanitizedDelta.change_percent))
        ) {
          delete sanitizedDelta.change_percent;
        }
        if (
          sanitizedDelta.previous_close != null &&
          (typeof sanitizedDelta.previous_close !== "number" ||
            !Number.isFinite(sanitizedDelta.previous_close) ||
            sanitizedDelta.previous_close <= 0)
        ) {
          delete sanitizedDelta.previous_close;
        }

        // 2. Stock card wrappers
        // U-05 (complete): while hidden, window.state was merged above;
        // skip card DOM writes and portfolio re-render. On return,
        // index_main re-renders from state once (hiddenUpdatesPending
        // path), so no stale prices survive. Tombstones were handled
        // earlier in this loop iteration.
        if (document.hidden) {
          if (cached.wrappers.length > 0) {
            hasStockUpdate = true;
          }
          this._markHiddenUpdatesPending();
          return;
        }
        const targetMarket =
          data.market === "us" || data.market === "jp" || data.market === "idx"
            ? data.market
            : null;
        cached.wrappers.forEach((wrapper) => {
          if (
            targetMarket &&
            wrapper?.dataset?.market &&
            wrapper.dataset.market !== targetMarket
          ) {
            return;
          }
          const currentStock = wrapper.__stockData
            ? { ...wrapper.__stockData, ...sanitizedDelta, is_realtime: true }
            : {
                ...sanitizedDelta,
                ...(wrapper.dataset.symbol
                  ? { symbol: wrapper.dataset.symbol }
                  : {}),
                ...(wrapper.dataset.market
                  ? { market: wrapper.dataset.market }
                  : {}),
                is_realtime: true,
              };

          // Preserve existing positive volume when scraper/partial deltas omit
          // volume or report 0/null, while allowing newer positive volume updates.
          const incomingVol =
            data.volume != null && typeof data.volume !== "boolean"
              ? Number(data.volume)
              : NaN;
          const stockVol =
            foundStock?.volume != null && typeof foundStock.volume !== "boolean"
              ? Number(foundStock.volume)
              : NaN;
          const wrapperVol =
            wrapper.__stockData?.volume != null &&
            typeof wrapper.__stockData.volume !== "boolean"
              ? Number(wrapper.__stockData.volume)
              : NaN;
          if (Number.isFinite(incomingVol) && incomingVol > 0) {
            currentStock.volume = incomingVol;
          } else if (Number.isFinite(stockVol) && stockVol > 0) {
            currentStock.volume = stockVol;
          } else if (Number.isFinite(wrapperVol) && wrapperVol > 0) {
            currentStock.volume = wrapperVol;
          }

          if (typeof window.updateExistingCard === "function") {
            window.updateExistingCard(wrapper, currentStock);
          } else if (typeof window.updateStockUI === "function") {
            window.updateStockUI(wrapper, currentStock);
          } else if (newPrice !== null) {
            // Fallback: update .compact-price inside wrapper ONLY
            const prevPrice = wrapper.__realtimePrevPrice;
            wrapper.__realtimePrevPrice = newPrice;
            const priceEl = wrapper.querySelector(".compact-price");
            if (priceEl) {
              priceEl.classList.add("scraping-success", "updating");
              if (priceEl.__updatingTimer) {
                clearTimeout(priceEl.__updatingTimer);
              }
              priceEl.__updatingTimer = setTimeout(() => {
                priceEl.classList.remove("updating");
                priceEl.__updatingTimer = null;
              }, 1200);
              const formatted =
                typeof window.formatPrice === "function"
                  ? window.formatPrice(newPrice, data)
                  : newPrice.toLocaleString(undefined, {
                      minimumFractionDigits: 2,
                      maximumFractionDigits: 2,
                    });
              if (priceEl.textContent !== formatted) {
                priceEl.textContent = formatted;
              }
              if (prevPrice !== undefined && prevPrice !== newPrice) {
                if (priceEl.__flashTimer) {
                  clearTimeout(priceEl.__flashTimer);
                  priceEl.__flashTimer = null;
                }
                priceEl.classList.remove("flash-up", "flash-down");
                const flashClass =
                  newPrice > prevPrice ? "flash-up" : "flash-down";
                priceEl.classList.add(flashClass);
                priceEl.__flashTimer = setTimeout(() => {
                  priceEl.classList.remove(flashClass);
                  priceEl.__flashTimer = null;
                }, 1200);
              }
            }
          }
          if (cached.wrappers.length > 0) {
            hasStockUpdate = true;
          }
        });
      });
      if (
        hasStockUpdate &&
        typeof document !== "undefined" &&
        !document.hidden &&
        document.querySelector?.(".tab.active")?.id === "tab-portfolio" &&
        typeof window !== "undefined" &&
        typeof window.debouncedRenderPortfolio === "function"
      ) {
        window.debouncedRenderPortfolio();
      }
    }
  }

  const initRealtimeStockClient = () => {
    if (typeof window !== "undefined") {
      window.RealtimeStockClient = RealtimeStockClient;
      window.calculateReconnectDelay = calculateReconnectDelay;
    }
    if (window.realtimeClient) return;
    window.realtimeClient = new RealtimeStockClient();
    // Single-entry dispatch used by api.js (connectSSE) for realtime_update events.
    window.handleRealtimeDeltas = (deltas) => {
      if (window.realtimeClient && deltas) {
        window.realtimeClient.handleDeltas(deltas);
      }
    };
    window.handlePtsDeltas = (deltas) => {
      if (window.realtimeClient && deltas) {
        window.realtimeClient.handlePtsDeltas(deltas);
      }
    };
    window.flushPendingRealtimeDeltas = () => {
      if (window.realtimeClient) {
        window.realtimeClient.flushPendingDeltas();
      }
    };
    if (
      typeof window !== "undefined" &&
      typeof window.addEventListener === "function" &&
      !window.__realtimeClientCleanupBound
    ) {
      window.__realtimeClientCleanupBound = true;
      const cleanupRealtimeClient = () => {
        if (
          window.realtimeClient &&
          typeof window.realtimeClient.destroy === "function"
        ) {
          window.realtimeClient.destroy();
        }
      };
      window.addEventListener("pagehide", cleanupRealtimeClient);
      window.addEventListener("beforeunload", cleanupRealtimeClient);
    }
  };

  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("DOMContentLoaded", initRealtimeStockClient);
  }
  if (
    typeof document !== "undefined" &&
    document.readyState &&
    document.readyState !== "loading"
  ) {
    initRealtimeStockClient();
  }
})();
