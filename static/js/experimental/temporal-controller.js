/**
 * temporal-controller.js - Timeline scrubbing and historical data controller for Market Observatory.
 *
 * Supports intuitive timeline range scrubbing (Left = Oldest, Right = Live),
 * Shift+wheel granularity switching, client-side historical caching,
 * automated timelapse playback, and central reference card historical price updating.
 */

(function (global) {
  "use strict";

  const GRANULARITY_PERIODS = ["1d", "5d", "1mo", "3mo", "1y"];
  // (L25) 1 銘柄あたり最大 5 粒度 + LIVE/タイムラプス参照の余裕を見込み、
  // セッション内の履歴キャッシュを 16 銘柄分に制限する。
  const HISTORY_CACHE_MAX_ENTRIES = GRANULARITY_PERIODS.length * 16;

  class TemporalController {
    constructor(state, elements) {
      this.state = state;
      this.els = elements || {};
      this.historyCache = new Map(); // key: symbol:granularity -> array of normalized history
      this.inFlightRequests = new Map();
      this.activeHistoryKey = null;
      this.isPlaying = false;
      this.isProcessingFrame = false;
      this.playTimer = null;
      this.retryTimers = new Set();
      this._unsubState = null;

      this.bindEvents();
      this.bindState();
    }

    bindEvents() {
      // 1. Wheel on canvas & viewport
      if (this.els.canvas) {
        this._wheelHandler = (e) => this.handleWheel(e);
        this.els.canvas.addEventListener("wheel", this._wheelHandler, {
          passive: false,
        });
      }

      // 2. Timeline slider UI
      if (this.els.timeSlider) {
        this._sliderHandler = (e) => {
          this.stopTimelapse();
          const val = parseInt(e.target.value, 10);
          const historyKey = `${this.state.state.selectedSymbol}:${this.state.state.timeGranularity}`;
          const history = this.historyCache.get(historyKey) || [];
          if (!history.length) return;

          const maxIdx = history.length - 1;
          const cursor = Math.max(0, maxIdx - val);
          this.state.setTimeCursor(cursor);
        };

        this.els.timeSlider.addEventListener("input", this._sliderHandler);
        this.els.timeSlider.addEventListener("change", this._sliderHandler);
      }

      // 3. Granularity button pills
      if (this.els.granularityGroup) {
        this.syncGranularityUI(this.state.state.timeGranularity);

        this._granularityHandler = (e) => {
          const btn = e.target.closest("[data-granularity]");
          if (btn) {
            const gran = btn.getAttribute("data-granularity");
            this.stopTimelapse();
            this.state.setTimeGranularity(gran);
          }
        };
        this.els.granularityGroup.addEventListener(
          "click",
          this._granularityHandler,
        );

        this._granularityKeydownHandler = (e) => {
          if (e.isComposing || e.keyCode === 229) return;
          const btns = Array.from(
            this.els.granularityGroup.querySelectorAll("[data-granularity]"),
          );
          if (!btns.length) return;
          const currentBtn = e.target.closest("[data-granularity]");
          const index = btns.indexOf(currentBtn);
          if (index === -1) return;

          if (
            [
              "ArrowLeft",
              "ArrowRight",
              "ArrowUp",
              "ArrowDown",
              "Home",
              "End",
            ].includes(e.key)
          ) {
            e.preventDefault();
            const direction =
              e.key === "ArrowLeft" || e.key === "ArrowUp" ? -1 : 1;
            const nextIndex =
              e.key === "Home"
                ? 0
                : e.key === "End"
                  ? btns.length - 1
                  : (index + direction + btns.length) % btns.length;
            const nextBtn = btns[nextIndex];
            if (nextBtn) {
              nextBtn.focus();
              nextBtn.click();
            }
          }
        };
        this.els.granularityGroup.addEventListener(
          "keydown",
          this._granularityKeydownHandler,
        );
      }

      // 4. Quick jump button (Return to Live)
      if (this.els.timeNowBtn) {
        this._onTimeNowClick = () => {
          this.stopTimelapse();
          this.state.setTimeCursor(0);
        };
        this.els.timeNowBtn.addEventListener("click", this._onTimeNowClick);
      }

      // 5. Timelapse Play/Pause button
      if (this.els.timePlayBtn) {
        this._onTimePlayClick = () => {
          this.toggleTimelapse();
        };
        this.els.timePlayBtn.addEventListener("click", this._onTimePlayClick);
      }
    }

    toggleTimelapse() {
      if (this.isPlaying) {
        this.stopTimelapse();
      } else {
        this.startTimelapse();
      }
    }

    startTimelapse() {
      const historyKey = `${this.state.state.selectedSymbol}:${this.state.state.timeGranularity}`;
      const history = this.historyCache.get(historyKey) || [];
      if (!history.length) return;

      const maxIdx = history.length - 1;
      const currentCursor = this.state.state.timeCursor;

      if (currentCursor === 0) {
        // If currently at Live, restart from oldest point on far left (cursor = maxIdx)
        this.state.setTimeCursor(maxIdx);
      }

      this.isPlaying = true;
      this.isProcessingFrame = false;
      if (this.els.timePlayBtn) {
        this.els.timePlayBtn.textContent = "⏸ 一時停止";
      }

      const scheduleNextFrame = () => {
        if (!this.isPlaying) return;
        this.playTimer = setTimeout(async () => {
          if (!this.isPlaying) return;
          if (this.isProcessingFrame) {
            scheduleNextFrame();
            return;
          }
          this.isProcessingFrame = true;
          try {
            const cursor = this.state.state.timeCursor;
            if (cursor <= 0) {
              this.stopTimelapse();
              return;
            }
            await this.state.setTimeCursor(cursor - 1);
          } finally {
            this.isProcessingFrame = false;
          }
          if (this.isPlaying) {
            scheduleNextFrame();
          }
        }, 250);
      };

      scheduleNextFrame();
    }

    stopTimelapse() {
      this.isPlaying = false;
      this.isProcessingFrame = false;
      if (this.playTimer) {
        clearTimeout(this.playTimer);
        this.playTimer = null;
      }
      if (this.els.timePlayBtn) {
        this.els.timePlayBtn.textContent = "▶️ 再生";
      }
    }

    bindState() {
      this._unsubState = this.state.subscribe((key, val, data) => {
        if (key === "selectedSymbol" || key === "timeGranularity") {
          this.stopTimelapse();
          this.fetchHistoryForSymbol(data.selectedSymbol, data.timeGranularity);
        } else if (key === "timeCursor") {
          this.updateTimelineUI(data);
        }
      });

      // Initial history fetch for default or existing selected symbol
      if (this.state.state.selectedSymbol) {
        this.fetchHistoryForSymbol(
          this.state.state.selectedSymbol,
          this.state.state.timeGranularity,
        );
      }
    }

    suspend() {
      this.stopTimelapse();
      this.clearRetryTimers();
      for (const controller of this.inFlightRequests.values()) {
        controller.abort();
      }
      this.inFlightRequests.clear();
    }

    resume() {
      const symbol = this.state?.state?.selectedSymbol;
      const granularity = this.state?.state?.timeGranularity;
      if (!symbol || !granularity) return;
      const key = `${symbol}:${granularity}`;
      if (!this.historyCache.has(key) && !this.inFlightRequests.has(key)) {
        this.fetchHistoryForSymbol(symbol, granularity);
      }
    }

    destroy() {
      if (typeof this._unsubState === "function") {
        this._unsubState();
        this._unsubState = null;
      }
      this.stopTimelapse();
      this.clearRetryTimers();
      for (const controller of this.inFlightRequests.values()) {
        controller.abort();
      }
      this.inFlightRequests.clear();
      if (this.els.canvas && this._wheelHandler) {
        this.els.canvas.removeEventListener("wheel", this._wheelHandler);
      }
      if (this.els.timeSlider && this._sliderHandler) {
        this.els.timeSlider.removeEventListener("input", this._sliderHandler);
        this.els.timeSlider.removeEventListener("change", this._sliderHandler);
      }
      if (this.els.granularityGroup && this._granularityHandler) {
        this.els.granularityGroup.removeEventListener(
          "click",
          this._granularityHandler,
        );
      }
      if (this.els.granularityGroup && this._granularityKeydownHandler) {
        this.els.granularityGroup.removeEventListener(
          "keydown",
          this._granularityKeydownHandler,
        );
      }
      if (this.els.timeNowBtn && this._onTimeNowClick) {
        this.els.timeNowBtn.removeEventListener("click", this._onTimeNowClick);
        this._onTimeNowClick = null;
      }
      if (this.els.timePlayBtn && this._onTimePlayClick) {
        this.els.timePlayBtn.removeEventListener(
          "click",
          this._onTimePlayClick,
        );
        this._onTimePlayClick = null;
      }
    }

    handleWheel(e) {
      // Prevent hijacking scroll inside open modals or drawers
      if (
        e.target.closest &&
        e.target.closest(
          ".ai-dive-modal, .constellation-drawer, .shortcuts-modal, .orbit-search-container",
        )
      ) {
        return;
      }

      if (e.ctrlKey || e.metaKey) return;

      e.preventDefault();

      if (e.shiftKey) {
        // Shift + Wheel: Cycle time granularity
        const currentGran = this.state.state.timeGranularity;
        let idx = GRANULARITY_PERIODS.indexOf(currentGran);
        if (idx === -1) idx = 3; // default 3mo

        if (e.deltaY > 0) {
          idx = (idx + 1) % GRANULARITY_PERIODS.length;
        } else {
          idx =
            (idx - 1 + GRANULARITY_PERIODS.length) % GRANULARITY_PERIODS.length;
        }
        this.state.setTimeGranularity(GRANULARITY_PERIODS[idx]);
        if (typeof global.showToast === "function") {
          global.showToast(
            `⏱ 時間粒度: ${GRANULARITY_PERIODS[idx].toUpperCase()}`,
            "#38bdf8",
          );
        }
      } else {
        // Normal Wheel: Scrub time cursor
        this.stopTimelapse();
        const historyKey = `${this.state.state.selectedSymbol}:${this.state.state.timeGranularity}`;
        const history = this.historyCache.get(historyKey) || [];
        if (!history.length) return;

        const maxCursor = Math.max(0, history.length - 1);
        const delta = e.deltaY > 0 ? 1 : -1; // Positive = older in time, Negative = newer
        const currentCursor = this.state.state.timeCursor;
        const newCursor = Math.max(
          0,
          Math.min(currentCursor + delta, maxCursor),
        );

        this.state.setTimeCursor(newCursor);
      }
    }

    async fetchHistoryForSymbol(symbol, granularity, attempt = 0) {
      if (!symbol) return;
      const cleanSymbol = String(symbol).trim().toUpperCase();
      const period = granularity || "3mo";
      const cacheKey = `${cleanSymbol}:${period}`;
      if (this.activeHistoryKey !== cacheKey) {
        this.clearRetryTimers();
      }
      this.activeHistoryKey = cacheKey;

      // A new symbol/period supersedes every other pending history request.
      // Abort them rather than allowing an old response to repaint the current
      // timeline after the user has moved on.
      for (const [pendingKey, pendingController] of this.inFlightRequests) {
        if (pendingKey !== cacheKey) {
          pendingController.abort();
          this.inFlightRequests.delete(pendingKey);
        }
      }

      if (this.historyCache.has(cacheKey)) {
        if (this.isCurrentHistoryContext(cleanSymbol, period)) {
          this.applyHistoricalData(
            cleanSymbol,
            period,
            this.historyCache.get(cacheKey),
          );
        }
        return;
      }

      if (this.inFlightRequests.has(cacheKey)) {
        return;
      }

      if (attempt === 0) {
        if (this.state && this.state.data) {
          this.state.data.activeHistory = [];
        }
        if (typeof this.syncGranularityUI === "function") {
          this.syncGranularityUI(period);
        }
        if (this.els?.timeSlider) {
          this.els.timeSlider.disabled = true;
        }
        if (this.els?.timeDisplay) {
          this.els.timeDisplay.textContent = "リアルタイム (最新)";
        }
        if (this.els?.timeBadge) {
          this.els.timeBadge.textContent = "LIVE";
          this.els.timeBadge.className = "time-badge live";
        }
      }

      const controller = new AbortController();
      this.inFlightRequests.set(cacheKey, controller);

      try {
        const stock = this.state.state.stocks.get(cleanSymbol);
        const candidateMarket = String(
          stock?.market || this.state.state.market || "",
        ).toLowerCase();
        const market =
          candidateMarket === "us" ||
          candidateMarket === "jp" ||
          candidateMarket === "idx"
            ? candidateMarket
            : typeof global.ObservatoryDataAdapter?.inferMarketFromSymbol ===
                "function"
              ? global.ObservatoryDataAdapter.inferMarketFromSymbol(cleanSymbol)
              : /\.T$/i.test(cleanSymbol) ||
                  /^[0-9][A-Z0-9]{3}$/i.test(cleanSymbol)
                ? "jp"
                : cleanSymbol.startsWith("^") || cleanSymbol.includes("=X")
                  ? "idx"
                  : "us";
        const url = `/api/stock-history?symbol=${encodeURIComponent(cleanSymbol)}&market=${encodeURIComponent(market)}&period=${encodeURIComponent(period)}`;

        const res = global.apiFetch
          ? await global.apiFetch(
              url,
              { signal: controller.signal },
              { showToast: false },
            )
          : await fetch(url, { signal: controller.signal });
        const data =
          res && typeof res.json === "function"
            ? await res.json().catch(() => null)
            : (res?.data ?? res);

        if (!this.isCurrentHistoryContext(cleanSymbol, period)) return;

        const resObj = res?.response ?? res;
        if (resObj && typeof resObj.ok === "boolean" && !resObj.ok) {
          throw new Error(
            data?.details?.reason ||
              data?.message ||
              data?.error ||
              `HTTP ${resObj.status}`,
          );
        }

        if (data && data.fetching) {
          // 上限付きリトライ(他ループと同じ ~20 回)。サーバーが fetching を
          // 亜空返し続ける場合に無制限ポーリングを続行しない(FE-exp-8)。
          if (attempt >= 20) {
            this.showHistoryError();
            return;
          }
          // Data is currently being retrieved on server, retry in 1.5 seconds
          const timerId = setTimeout(() => {
            this.retryTimers.delete(timerId);
            if (this.isCurrentHistoryContext(cleanSymbol, period)) {
              this.fetchHistoryForSymbol(cleanSymbol, period, attempt + 1);
            }
          }, 1500);
          this.retryTimers.add(timerId);
          this.updateTimelineUI(this.state.state, false);
          return;
        }

        if (data && Array.isArray(data.history) && data.history.length) {
          const normalized = global.ObservatoryDataAdapter
            ? global.ObservatoryDataAdapter.normalizeHistory(data.history)
            : data.history;

          // (L25, 2026-11-07 review) historyCache は銘柄×粒度の組み合わせで
          // 無制限に成長していた。FIFO 上限に合わせて最古エントリを退避
          // する (state.js historyPrefetchCache と同じ契約)。挿入は
          // 「別銘柄への切替(=表示銘柄の交代)」時のみ発生し、各 fetch は
          // activeHistoryKey を自分自身に再設定するため、退避されるのは
          // 常時「もう表示されていない」エントリに限られる。
          if (this.historyCache.has(cacheKey)) {
            this.historyCache.delete(cacheKey);
          }
          while (this.historyCache.size >= HISTORY_CACHE_MAX_ENTRIES) {
            const oldestKey = this.historyCache.keys().next().value;
            if (oldestKey === undefined) break;
            this.historyCache.delete(oldestKey);
            this.state?.data?.historyMap?.delete?.(oldestKey);
          }
          this.historyCache.set(cacheKey, normalized);
          if (this.isCurrentHistoryContext(cleanSymbol, period)) {
            this.applyHistoricalData(cleanSymbol, period, normalized);
          }
        } else if (this.isCurrentHistoryContext(cleanSymbol, period)) {
          if (data && data.error) {
            // レガシー契約: /api/stock-history は HTTP 200 + error ボディを
            // 返しうる。LIVE 表示と区別してエラー状態を出す(FE-exp-10)。
            this.showHistoryError();
          } else {
            this.updateTimelineUI(this.state.state, false);
          }
        }
      } catch (err) {
        if (
          err.name !== "AbortError" &&
          this.isCurrentHistoryContext(cleanSymbol, period)
        ) {
          console.warn("[TemporalController] History fetch error:", err);
          // 取得失敗を「LIVE 表示」に見えさせない(FE-exp-10)。
          const reason =
            err?.details?.reason ||
            err?.data?.details?.reason ||
            err?.message ||
            "";
          if (this.els.timeDisplay) {
            this.els.timeDisplay.textContent = reason
              ? `履歴取得に失敗しました（${reason}）`
              : "履歴取得に失敗しました";
          }
          if (this.els.timeBadge) {
            this.els.timeBadge.textContent = "ERROR";
            this.els.timeBadge.className = "time-badge error";
          }
          if (this.els.timeSlider) {
            this.els.timeSlider.disabled = true;
          }
          this.syncGranularityUI(this.state.state.timeGranularity);
        }
      } finally {
        if (this.inFlightRequests.get(cacheKey) === controller) {
          this.inFlightRequests.delete(cacheKey);
        }
      }
    }

    clearRetryTimers() {
      for (const timerId of this.retryTimers) {
        clearTimeout(timerId);
      }
      this.retryTimers.clear();
    }

    syncGranularityUI(granularity) {
      if (!this.els.granularityGroup) return;
      const btns =
        this.els.granularityGroup.querySelectorAll("[data-granularity]");
      btns.forEach((btn) => {
        const gran = btn.getAttribute("data-granularity");
        const isActive = gran === granularity;
        btn.classList.toggle("active", isActive);
        btn.setAttribute("aria-pressed", String(isActive));
        btn.setAttribute("tabindex", isActive ? "0" : "-1");
      });
    }

    isCurrentHistoryContext(symbol, period) {
      return (
        this.activeHistoryKey === `${symbol}:${period}` &&
        String(this.state.state.selectedSymbol || "")
          .trim()
          .toUpperCase() === symbol &&
        this.state.state.timeGranularity === period
      );
    }

    showHistoryError() {
      // 履歴取得失敗は「LIVE」表示と区別し、スライダーを無効のまま
      // エラーであることを明示する(FE-exp-8/10)。
      if (this.els.timeDisplay) {
        this.els.timeDisplay.textContent = "履歴取得に失敗しました";
      }
      if (this.els.timeBadge) {
        this.els.timeBadge.textContent = "ERROR";
        this.els.timeBadge.className = "time-badge error";
      }
      if (this.els.timeSlider) {
        this.els.timeSlider.disabled = true;
      }
      this.syncGranularityUI(this.state.state.timeGranularity);
    }

    applyHistoricalData(symbol, period, history) {
      if (!this.isCurrentHistoryContext(symbol, period)) return;
      if (!history || !history.length) {
        if (this.state && this.state.data) {
          this.state.data.activeHistory = [];
        }
        this.updateTimelineUI(this.state.state, false);
        return;
      }

      if (this.state && this.state.data) {
        this.state.data.activeHistory = history;
        const hMap = this.state.data.historyMap;
        if (hMap && typeof hMap.set === "function") {
          const historyKey = `${symbol}:${period}`;
          if (hMap.has(historyKey)) {
            hMap.delete(historyKey);
          }
          while (hMap.size >= HISTORY_CACHE_MAX_ENTRIES) {
            const oldestKey = hMap.keys().next().value;
            if (oldestKey === undefined) break;
            hMap.delete(oldestKey);
          }
          hMap.set(historyKey, history);
        }
      }

      const maxIdx = history.length - 1;

      // Update slider bounds: min = 0 (oldest), max = maxIdx (latest)
      if (this.els.timeSlider) {
        this.els.timeSlider.disabled = false;
        this.els.timeSlider.min = "0";
        this.els.timeSlider.max = String(maxIdx);
        // Slider value: maxIdx - timeCursor (far right when timeCursor == 0)
        const sliderVal = Math.max(0, maxIdx - this.state.state.timeCursor);
        this.els.timeSlider.value = String(sliderVal);
        this.els.timeSlider.setAttribute("aria-valuemin", "0");
        this.els.timeSlider.setAttribute("aria-valuemax", String(maxIdx));
        this.els.timeSlider.setAttribute("aria-valuenow", String(sliderVal));
        const point0 =
          history[Math.max(0, maxIdx - this.state.state.timeCursor)];
        this.els.timeSlider.setAttribute(
          "aria-valuetext",
          point0
            ? `${point0.dateStr} (${this.state.state.timeCursor === 0 ? "LIVE" : `${this.state.state.timeCursor}段階前`})`
            : "LIVE",
        );
      }

      this.updateTimelineUI(this.state.state, true, history);
    }

    _restoreLiveCenterHud(stateData) {
      const centerPriceEl = document.getElementById("center-stock-price");
      const centerChangeEl = document.getElementById("center-stock-change");
      const currentStock =
        stateData.stocks && typeof stateData.stocks.get === "function"
          ? stateData.stocks.get(stateData.selectedSymbol)
          : null;
      if (!currentStock) return;
      if (centerPriceEl) {
        centerPriceEl.textContent =
          currentStock.price > 0
            ? global.ObservatoryDataAdapter.formatPrice(
                currentStock.price,
                currentStock,
              )
            : "--";
      }
      if (centerChangeEl) {
        const liveChg = currentStock.changePercent || 0;
        const sign = liveChg >= 0 ? "+" : "";
        centerChangeEl.textContent = `${sign}${liveChg.toFixed(2)}%`;
        centerChangeEl.className = `center-stat-change ${liveChg >= 0 ? "text-pos" : "text-neg"}`;
      }
    }

    updateTimelineUI(stateData, hasHistory = true, activeHistory = null) {
      this.syncGranularityUI(stateData.timeGranularity);
      const historyKey = `${stateData.selectedSymbol}:${stateData.timeGranularity}`;
      const history = activeHistory || this.historyCache.get(historyKey) || [];

      if (!hasHistory || !history.length) {
        if (this.els.timeDisplay) {
          this.els.timeDisplay.textContent = "リアルタイム (最新)";
        }
        if (this.els.timeBadge) {
          this.els.timeBadge.textContent = "LIVE";
          this.els.timeBadge.className = "time-badge live";
        }
        if (this.els.timeSlider) {
          this.els.timeSlider.disabled = true;
        }
        if (stateData.timeCursor === 0) {
          this._restoreLiveCenterHud(stateData);
        }
        return;
      }

      const maxIdx = history.length - 1;
      const cursor = Math.min(stateData.timeCursor, maxIdx);
      const sliderVal = Math.max(0, maxIdx - cursor);

      if (this.els.timeSlider) {
        this.els.timeSlider.disabled = false;
        this.els.timeSlider.min = "0";
        this.els.timeSlider.max = String(maxIdx);
        this.els.timeSlider.value = String(sliderVal);
        this.els.timeSlider.setAttribute("aria-valuemin", "0");
        this.els.timeSlider.setAttribute("aria-valuemax", String(maxIdx));
        this.els.timeSlider.setAttribute("aria-valuenow", String(sliderVal));
      }

      // Time cursor calculation: 0 = latest (last index of history), n = n steps back
      const historyIndex = Math.max(0, maxIdx - cursor);
      const point = history[historyIndex];

      if (this.els.timeDisplay && point) {
        if (cursor === 0) {
          this.els.timeDisplay.textContent = `最新: ${point.dateStr}`;
        } else {
          this.els.timeDisplay.textContent = `観測日時: ${point.dateStr} (${cursor}段階前)`;
        }
      }

      if (this.els.timeBadge) {
        if (cursor === 0) {
          this.els.timeBadge.textContent = "LIVE";
          this.els.timeBadge.className = "time-badge live";
        } else {
          this.els.timeBadge.textContent = "SCRUB";
          this.els.timeBadge.className = "time-badge scrubbed";
        }
      }

      // Update central card reference stock HUD with scrubbed historical price
      const centerPriceEl = document.getElementById("center-stock-price");
      const centerChangeEl = document.getElementById("center-stock-change");
      const currentStock =
        stateData.stocks && typeof stateData.stocks.get === "function"
          ? stateData.stocks.get(stateData.selectedSymbol)
          : null;

      if (this.els.timeSlider && point) {
        this.els.timeSlider.setAttribute(
          "aria-valuetext",
          cursor === 0
            ? `${point.dateStr} (LIVE)`
            : `${point.dateStr} (${cursor}段階前)`,
        );
      }

      if (point && cursor > 0) {
        const histPrice = point.close || point.price || 0;
        const histChg = point.changePercent || 0;
        const sign = histChg >= 0 ? "+" : "";

        if (centerPriceEl) {
          centerPriceEl.textContent =
            histPrice > 0
              ? global.ObservatoryDataAdapter.formatPrice(
                  histPrice,
                  currentStock,
                )
              : "--";
        }
        if (centerChangeEl) {
          centerChangeEl.textContent = `${sign}${histChg.toFixed(2)}%`;
          centerChangeEl.className = `center-stat-change ${histChg >= 0 ? "text-pos" : "text-neg"}`;
        }
      } else if (cursor === 0) {
        this._restoreLiveCenterHud(stateData);
      }
    }
  }

  global.TemporalController = TemporalController;
})(typeof window !== "undefined" ? window : this);
