// #region Chart.js Plugins
// --- Chart.js Plugins ---
const domElements = {
  get apiStatus() {
    if (!this._apiStatus) {
      this._apiStatus = DOM.get("api-status-badge") || DOM.get("apiStatus");
    }
    return this._apiStatus;
  },
};

const crosshairPlugin = {
  id: "crosshair",
  afterDraw: (chart) => {
    if (chart.tooltip?._active?.length && chart.scales.y && chart.scales.x) {
      const activePoint = chart.tooltip._active[0];
      const ctx = chart.ctx;
      const x = activePoint.element.x;
      const y = activePoint.element.y;
      const leftX = chart.scales.x.left;
      const rightX = chart.scales.x.right;
      const topY = chart.scales.y.top;
      const bottomY = chart.scales.y.bottom;

      ctx.save();
      ctx.beginPath();
      ctx.moveTo(x, topY);
      ctx.lineTo(x, bottomY);
      ctx.moveTo(leftX, y);
      ctx.lineTo(rightX, y);
      ctx.lineWidth = 1;
      ctx.strokeStyle = "rgba(255, 255, 255, 0.35)";
      ctx.setLineDash([3, 3]);
      ctx.stroke();
      ctx.restore();
    }
  },
};

const aiTechnicalLinesPlugin = {
  id: "aiTechnicalLines",
  afterDatasetsDraw: (chart) => {
    const lines = chart.$aiTechnicalLines;
    if (!lines || !Array.isArray(lines) || lines.length === 0) return;
    const xScale = chart.scales.x;
    const yScale = chart.scales.y;
    if (!xScale || !yScale) return;

    const ctx = chart.ctx;
    ctx.save();

    lines.forEach((line) => {
      if (!line || line.start_price == null || line.end_price == null) return;

      let startX = xScale.left;
      let endX = xScale.right;

      if (line.start_date) {
        const startTs = new Date(line.start_date).getTime();
        if (Number.isFinite(startTs)) {
          const pixel = xScale.getPixelForValue(startTs);
          if (
            Number.isFinite(pixel) &&
            pixel >= xScale.left &&
            pixel <= xScale.right
          ) {
            startX = pixel;
          }
        }
      }

      if (line.end_date) {
        const endTs = new Date(line.end_date).getTime();
        if (Number.isFinite(endTs)) {
          const pixel = xScale.getPixelForValue(endTs);
          if (
            Number.isFinite(pixel) &&
            pixel >= xScale.left &&
            pixel <= xScale.right
          ) {
            endX = pixel;
          }
        }
      }

      const startY = yScale.getPixelForValue(line.start_price);
      const endY = yScale.getPixelForValue(line.end_price);

      if (!Number.isFinite(startY) || !Number.isFinite(endY)) return;

      const fallbackColor =
        line.type === "support"
          ? "#00ff88"
          : line.type === "resistance"
            ? "#ff3366"
            : line.type === "breakout"
              ? "#fbbf24"
              : "#3399ff";
      const rawColor = typeof line.color === "string" ? line.color.trim() : "";
      const lineColor =
        typeof sanitizeHexColor === "function"
          ? sanitizeHexColor(rawColor, fallbackColor)
          : /^#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$/.test(rawColor)
            ? rawColor
            : fallbackColor;
      ctx.beginPath();
      ctx.moveTo(startX, startY);
      ctx.lineTo(endX, endY);
      ctx.lineWidth = line.type === "trend" ? 2.5 : 2;
      ctx.strokeStyle = lineColor;

      if (line.style === "dashed") {
        ctx.setLineDash([6, 4]);
      } else if (line.style === "dotted") {
        ctx.setLineDash([2, 3]);
      } else {
        ctx.setLineDash([]);
      }
      ctx.stroke();

      // Label Badge
      const currencySymbol =
        chart.$currency === "JPY" || chart.$market === "jp" ? "¥" : "$";
      const labelText =
        line.label ||
        `${(line.type || "").toUpperCase()} (${currencySymbol}${line.end_price})`;
      ctx.font = "bold 10px 'Orbitron', 'Noto Sans JP', sans-serif";
      const metrics = ctx.measureText(labelText);
      const bgWidth = metrics.width + 12;
      const bgHeight = 18;
      const minBadgeX = Number.isFinite(xScale.left) ? xScale.left + 4 : 4;
      const maxBadgeX = Number.isFinite(xScale.right)
        ? Math.max(minBadgeX, xScale.right - bgWidth - 4)
        : Math.max(minBadgeX, endX - bgWidth);
      const badgeX = Math.max(minBadgeX, Math.min(endX - bgWidth, maxBadgeX));
      const rawBadgeY = endY - bgHeight / 2;
      const minBadgeY = Number.isFinite(yScale.top) ? yScale.top + 2 : 2;
      const maxBadgeY = Number.isFinite(yScale.bottom)
        ? Math.max(minBadgeY, yScale.bottom - bgHeight - 2)
        : rawBadgeY;
      const badgeY = Math.max(minBadgeY, Math.min(rawBadgeY, maxBadgeY));

      ctx.setLineDash([]);
      ctx.fillStyle = "rgba(13, 17, 30, 0.88)";
      ctx.strokeStyle = lineColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      if (typeof ctx.roundRect === "function") {
        ctx.roundRect(badgeX, badgeY, bgWidth, bgHeight, 4);
      } else {
        ctx.rect(badgeX, badgeY, bgWidth, bgHeight);
      }
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = lineColor;
      ctx.fillText(labelText, badgeX + 6, badgeY + 13);
    });

    ctx.restore();
  },
};

if (typeof Chart !== "undefined") {
  Chart.register(crosshairPlugin);
  Chart.register(aiTechnicalLinesPlugin);
}

// Technical Indicators Calculation Helpers
function calculateSMA(series, period) {
  if (!Array.isArray(series) || !Number.isInteger(period) || period <= 0) {
    return Array.isArray(series) ? series.map(() => null) : [];
  }
  // U-01 (completion): sliding window (prefix sums) instead of re-summing
  // each window — O(n) instead of O(n*period). Semantics are identical:
  // a window with any non-finite/missing value yields null.
  const getVal = (item) =>
    typeof item === "number" ? item : (item?.c ?? item?.price);
  const result = [];
  let sum = 0;
  let validCount = 0;
  for (let i = 0; i < series.length; i++) {
    const val = getVal(series[i]);
    if (Number.isFinite(val)) {
      sum += val;
      validCount += 1;
    }
    if (i >= period) {
      const out = getVal(series[i - period]);
      if (Number.isFinite(out)) {
        sum -= out;
        validCount -= 1;
      }
    }
    if (i < period - 1) {
      result.push(null);
    } else {
      result.push(validCount === period ? sum / period : null);
    }
  }
  return result;
}

function calculateEMA(series, period) {
  if (!Array.isArray(series) || !Number.isInteger(period) || period <= 0) {
    return Array.isArray(series) ? series.map(() => null) : [];
  }

  const result = [];
  const k = 2 / (period + 1);
  let prevEma = null;

  const getVal = (item) => {
    const value = typeof item === "number" ? item : (item?.c ?? item?.price);
    return Number.isFinite(value) ? value : null;
  };

  for (let i = 0; i < series.length; i++) {
    const val = getVal(series[i]);
    if (val === null) {
      result.push(null);
      continue;
    }
    if (prevEma === null) {
      if (i >= period - 1) {
        let sum = 0;
        let validWindow = true;
        for (let j = i - period + 1; j <= i; j++) {
          const v = getVal(series[j]);
          if (v === null) {
            validWindow = false;
            break;
          }
          sum += v;
        }
        if (!validWindow) {
          result.push(null);
          continue;
        }
        prevEma = sum / period;
        result.push(prevEma);
      } else {
        result.push(null);
      }
    } else {
      prevEma = val * k + prevEma * (1 - k);
      result.push(prevEma);
    }
  }
  return result;
}

function calculateBollingerBands(series, period = 20, multiplier = 2) {
  if (!Array.isArray(series)) {
    return { upper: [], middle: [], lower: [] };
  }
  if (
    !Number.isInteger(period) ||
    period <= 0 ||
    !Number.isFinite(multiplier)
  ) {
    const nulls = series.map(() => null);
    return { upper: [...nulls], middle: [...nulls], lower: [...nulls] };
  }
  const upper = [];
  const middle = [];
  const lower = [];
  const sma = calculateSMA(series, period);

  // Compute centered squared deviations around each window mean to avoid
  // floating-point catastrophic cancellation (E[X^2] - E[X]^2) on high-priced
  // tickers (e.g. ^N225, BRK.A, 6861.T) over long histories.
  const getVal = (item) =>
    typeof item === "number" ? item : (item?.c ?? item?.price);
  for (let i = 0; i < series.length; i++) {
    const avg = sma[i];
    if (avg === null || i < period - 1) {
      upper.push(null);
      middle.push(null);
      lower.push(null);
      continue;
    }
    let sumSqDiff = 0;
    let validCount = 0;
    for (let j = i - period + 1; j <= i; j++) {
      const val = getVal(series[j]);
      if (Number.isFinite(val)) {
        const diff = val - avg;
        sumSqDiff += diff * diff;
        validCount += 1;
      }
    }
    if (validCount !== period) {
      upper.push(null);
      middle.push(null);
      lower.push(null);
      continue;
    }
    const stdDev = Math.sqrt(sumSqDiff / period);
    middle.push(avg);
    upper.push(avg + multiplier * stdDev);
    lower.push(avg - multiplier * stdDev);
  }
  return { upper, middle, lower };
}

function calculateRSI(series, period = 14) {
  if (!Array.isArray(series)) return [];
  const result = series.map(() => null);
  if (!Number.isInteger(period) || period <= 0 || series.length < period + 1) {
    return result;
  }

  const getVal = (item) => {
    const v = typeof item === "number" ? item : (item?.c ?? item?.price);
    return Number.isFinite(v) ? v : null;
  };

  let seedGains = [];
  let seedLosses = [];
  let avgGain = null;
  let avgLoss = null;

  for (let i = 1; i < series.length; i++) {
    const prev = getVal(series[i - 1]);
    const curr = getVal(series[i]);
    if (prev === null || curr === null) {
      seedGains = [];
      seedLosses = [];
      avgGain = null;
      avgLoss = null;
      continue;
    }
    const change = curr - prev;
    const gain = change >= 0 ? change : 0;
    const loss = change < 0 ? -change : 0;

    if (avgGain === null || avgLoss === null) {
      seedGains.push(gain);
      seedLosses.push(loss);
      if (seedGains.length < period) continue;
      avgGain = seedGains.reduce((sum, value) => sum + value, 0) / period;
      avgLoss = seedLosses.reduce((sum, value) => sum + value, 0) / period;
    } else {
      avgGain = (avgGain * (period - 1) + gain) / period;
      avgLoss = (avgLoss * (period - 1) + loss) / period;
    }

    if (!Number.isFinite(avgGain) || !Number.isFinite(avgLoss)) {
      avgGain = null;
      avgLoss = null;
      seedGains = [];
      seedLosses = [];
      continue;
    }

    if (avgLoss === 0) {
      result[i] = avgGain === 0 ? 50 : 100;
    } else {
      const rs = avgGain / avgLoss;
      result[i] = 100 - 100 / (1 + rs);
    }
  }
  return result;
}

function calculateMACD(
  series,
  fastPeriod = 12,
  slowPeriod = 26,
  signalPeriod = 9,
) {
  if (!Array.isArray(series)) {
    return { macdLine: [], signalLine: [], histogram: [] };
  }
  if (
    !Number.isInteger(fastPeriod) ||
    fastPeriod <= 0 ||
    !Number.isInteger(slowPeriod) ||
    slowPeriod <= 0 ||
    !Number.isInteger(signalPeriod) ||
    signalPeriod <= 0
  ) {
    const nulls = series.map(() => null);
    return {
      macdLine: [...nulls],
      signalLine: [...nulls],
      histogram: [...nulls],
    };
  }
  const fastEma = calculateEMA(series, fastPeriod);
  const slowEma = calculateEMA(series, slowPeriod);
  const macdLine = [];

  for (let i = 0; i < series.length; i++) {
    if (fastEma[i] !== null && slowEma[i] !== null) {
      macdLine.push(fastEma[i] - slowEma[i]);
    } else {
      macdLine.push(null);
    }
  }

  const signalLine = calculateEMA(macdLine, signalPeriod);
  const histogram = macdLine.map((value, index) => {
    const signal = signalLine[index];
    return value !== null && signal !== null ? value - signal : null;
  });

  return { macdLine, signalLine, histogram };
}

function calculateHeikinAshi(ohlcData) {
  if (!Array.isArray(ohlcData) || ohlcData.length === 0) return [];
  const haData = [];
  let prevHaOpen = null;
  let prevHaClose = null;

  const firstFinite = (...values) =>
    values.find((value) => Number.isFinite(value)) ?? null;

  for (let i = 0; i < ohlcData.length; i++) {
    const d = ohlcData[i];
    if (!d || typeof d !== "object") continue;
    const ts = d.x || (d.date ? new Date(d.date).getTime() : 0);
    const c = firstFinite(d.c, d.price, d.o, d.h, d.l);
    if (c === null) continue;
    const o = firstFinite(d.o, d.price, d.c, c);
    const h = firstFinite(d.h, d.price, d.c, o, c);
    const l = firstFinite(d.l, d.price, d.c, o, c);

    const haClose = (o + h + l + c) / 4;
    const haOpen =
      prevHaOpen === null || prevHaClose === null
        ? (o + c) / 2
        : (prevHaOpen + prevHaClose) / 2;
    const haHigh = Math.max(h, haOpen, haClose);
    const haLow = Math.min(l, haOpen, haClose);

    haData.push({
      x: ts,
      o: haOpen,
      h: haHigh,
      l: haLow,
      c: haClose,
      v: Number.isFinite(d.v) ? d.v : 0,
    });

    prevHaOpen = haOpen;
    prevHaClose = haClose;
  }
  return haData;
}

// Global configs are now initialized early in state.js to resolve loading order dependencies

// #endregion Chart.js Plugins

// #region Stock History & Prefetch
function getFreshPrefetchedHistory(stockKey, period, interval = "auto") {
  const key = getHistoryPrefetchKey(stockKey, period, interval);
  const entry = historyPrefetchCache.get(key);
  if (!entry) return null;
  if (Date.now() - entry.ts > CONSTANTS.PREFETCH.CACHE_TTL_MS) {
    historyPrefetchCache.delete(key);
    return null;
  }
  return entry;
}

async function fetchStockHistoryPayload(
  symbol,
  market,
  period,
  interval = "auto",
  signal = null,
) {
  const cleanSymbol =
    symbol && typeof symbol === "string" && symbol.includes(":")
      ? symbol.split(":")[1]
      : symbol;
  const fetchUrl = `/api/stock-history?symbol=${encodeURIComponent(cleanSymbol)}&market=${encodeURIComponent(market)}&period=${encodeURIComponent(period)}&interval=${encodeURIComponent(interval || "auto")}`;

  const controller = new AbortController();
  const onExternalAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) {
      controller.abort();
    } else {
      signal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  // An internally-induced abort is a timeout, not a user cancellation. Track
  // why the controller was aborted so callers can still return silently for a
  // user abort while showing the timeout message for a slow server.
  let timedOut = false;
  let timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, CONSTANTS.TIMEOUT.STOCK_HISTORY);
  const resetActiveTimeout = () => {
    if (timeoutId !== null) clearTimeout(timeoutId);
    timeoutId = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, CONSTANTS.TIMEOUT.STOCK_HISTORY);
  };

  /**
   * Apply one history response in data-first order.
   *
   * `fetching` is only a status flag: the server can legitimately return a
   * populated (stale) history while a refresh is running. A payload is usable
   * whenever history is present; only an empty payload is pending. Returns
   * null when the caller should poll again.
   */
  const applyHistoryResponse = (data) => {
    if (data?.error) {
      throw new Error(data?.details?.reason || data?.message || data.error);
    }
    if (Array.isArray(data?.history) && data.history.length > 0) {
      return normalizeHistoryData(data.history);
    }
    if (data?.fetching) return null;
    throw new Error("表示可能なヒストリカルデータがありません。");
  };

  const doFetch = async () => {
    const waitWithAbort = (ms, sig) =>
      new Promise((resolve) => {
        if (sig?.aborted) {
          resolve();
          return;
        }
        let timerId = null;
        const onAbort = () => {
          if (timerId !== null) clearTimeout(timerId);
          sig?.removeEventListener("abort", onAbort);
          resolve();
        };
        timerId = setTimeout(() => {
          sig?.removeEventListener("abort", onAbort);
          resolve();
        }, ms);
        sig?.addEventListener("abort", onAbort, { once: true });
      });
    let attempts = 0;
    const maxAttempts = 6;
    const delay = 1500;
    while (attempts < maxAttempts) {
      if (controller.signal.aborted || signal?.aborted) {
        const err = new Error("Request aborted");
        err.name = "AbortError";
        throw err;
      }
      try {
        const { data } = await apiFetch(
          fetchUrl,
          { signal: controller.signal },
          { showToast: false },
        );
        const applied = applyHistoryResponse(data);
        if (applied) return applied;
        attempts++;
        if (attempts >= maxAttempts) {
          const timeoutErr = new Error(
            "履歴データの取得がタイムアウトしました。しばらくしてから再読み込みしてください。",
          );
          timeoutErr.name = "TimeoutError";
          throw timeoutErr;
        }
        await waitWithAbort(delay, controller.signal);
        continue;
      } catch (err) {
        if (
          err.name === "AbortError" ||
          signal?.aborted ||
          controller.signal.aborted
        ) {
          throw err;
        }
        // (L19, 2026-11-07 review) apiFetch wraps network TypeErrors into a
        // plain Error while preserving `name` ("TypeError") and setting
        // `type: "network"`; a bare instanceof check therefore never matched
        // in production and the coded retry stayed dead.
        if (
          err instanceof TypeError ||
          err?.name === "TypeError" ||
          err?.type === "network"
        ) {
          logger.warn(
            `Fetch failed for ${symbol} (${period}/${interval}), retrying...`,
          );
          if (timeoutId !== null) {
            clearTimeout(timeoutId);
            timeoutId = null;
          }
          const retryController = new AbortController();
          const abortRetry = () => retryController.abort();
          if (controller.signal.aborted) {
            retryController.abort();
          } else {
            controller.signal.addEventListener("abort", abortRetry, {
              once: true,
            });
          }
          const retryTimeoutId = setTimeout(() => {
            timedOut = true;
            retryController.abort();
          }, CONSTANTS.TIMEOUT.STOCK_HISTORY_RETRY);
          try {
            const { data: retryData } = await apiFetch(
              fetchUrl,
              {
                signal: retryController.signal,
              },
              { showToast: false },
            );
            const retried = applyHistoryResponse(retryData);
            if (retried) return retried;
            attempts++;
            if (attempts < maxAttempts) {
              resetActiveTimeout();
              await waitWithAbort(delay, controller.signal);
              continue;
            }
            const timeoutErr = new Error(
              "履歴データの取得がタイムアウトしました。しばらくしてから再読み込みしてください。",
              // (M36) 保持 outer catch の実例外を原因として保持する。
              { cause: err },
            );
            timeoutErr.name = "TimeoutError";
            throw timeoutErr;
          } finally {
            clearTimeout(retryTimeoutId);
            controller.signal.removeEventListener("abort", abortRetry);
          }
        }
        throw err;
      }
    }
  };

  try {
    return await doFetch();
  } catch (err) {
    if (timedOut && err.name === "AbortError") {
      // Same shape as fetchWithTimeout's timeout error so the caller can map
      // it to the existing timeout message instead of treating it as a user
      // cancellation (which is silent).
      const timeoutErr = new Error(
        "履歴データの取得がタイムアウトしました。しばらくしてから再読み込みしてください。",
      );
      timeoutErr.name = "TimeoutError";
      throw timeoutErr;
    }
    throw err;
  } finally {
    if (timeoutId !== null) {
      clearTimeout(timeoutId);
      timeoutId = null;
    }
    if (signal) {
      signal.removeEventListener("abort", onExternalAbort);
    }
  }
}

function _storePrefetchedHistory(cacheKey, formattedData, ohlcData) {
  if (!Array.isArray(formattedData) || formattedData.length === 0) return;
  if (!historyPrefetchCache.has(cacheKey)) _enforcePrefetchCacheLimit(1);
  historyPrefetchCache.set(cacheKey, {
    formattedData,
    ohlcData,
    ts: Date.now(),
  });
}

/**
 * 個別銘柄のヒストリカルデータを不揮発性/揮発性キャッシュから取得、またはAPIから取得します。
 * @param {HTMLElement} wrapper - 銘柄カードを包むDOM要素。
 * @param {string} period - 取得期間 (例: "3mo")。
 * @param {string} interval - 時間足 (例: "1d", "5m")。
 */
function prefetchStockHistory(
  wrapper,
  period = CONSTANTS.PREFETCH.PERIOD,
  interval,
) {
  if (!wrapper || wrapper.dataset.marketContext === "portfolio") return;
  const stockKey = wrapper.dataset.stockKey;
  const stock = wrapper.__stockData || getStockByKey(stockKey);
  if (!stock || !stock.symbol || !stock.market) return;
  const startedAt = Date.now();
  const effectiveInterval =
    interval || getChartPref(stockKey, "interval", "auto");
  // 先行取得完了時点のチャート取得IDを記録し、完了時に別の取得が
  // 進行中/完了済みなら適用しない(古い期間のデータで上書き防止)。
  const fetchIdAtStart = wrapper.dataset.chartFetchId;

  const cacheKey = getHistoryPrefetchKey(stockKey, period, effectiveInterval);
  if (getFreshPrefetchedHistory(stockKey, period, effectiveInterval)) return;
  if (historyPrefetchInFlight.has(cacheKey)) return;

  // A purge (symbol removed) deletes this entry before the fetch settles; if
  // the same symbol is re-added while the old request is still running, a new
  // prefetch registers under the same cacheKey. Comparing the map's entry
  // against this task's own token keeps the stale task from storing old
  // history over (or deleting the slot owned by) the newer prefetch.
  const taskToken = {};
  historyPrefetchInFlight.set(cacheKey, taskToken);
  fetchStockHistoryPayload(
    stock.symbol,
    stock.market,
    period,
    effectiveInterval,
  )
    .then(({ formattedData, ohlcData }) => {
      if (historyPrefetchInFlight.get(cacheKey) !== taskToken) return;
      _storePrefetchedHistory(cacheKey, formattedData, ohlcData);
      const latestRealtimeAt = stockRealtimeUpdateAt.get(stockKey) || 0;
      if (latestRealtimeAt > startedAt) return;
      if (!wrapper.isConnected) return;
      // この先行取得より後にrefreshStockChartが開始された場合
      // (chartFetchIdが変わっている)、またはユーザーが別の期間を選択
      // 中なら、キャッシュへの記録のみ行ってstock.chart_dataは更新しない。
      if (wrapper.dataset.chartFetchId !== fetchIdAtStart) return;
      if (getChartPref(stockKey, "period", "3mo") !== period) return;
      applyHistoryToStockAndWrapper(wrapper, formattedData, ohlcData);
    })
    .catch(() => {
      // 先読み失敗は無視し、通常の展開時取得にフォールバック
    })
    .finally(() => {
      if (historyPrefetchInFlight.get(cacheKey) === taskToken) {
        historyPrefetchInFlight.delete(cacheKey);
      }
    });
}

function scheduleHistoryPrefetchWarmup() {
  if (historyPrefetchTimer) clearTimeout(historyPrefetchTimer);
  historyPrefetchJobTimers.forEach((timerId) => clearTimeout(timerId));
  historyPrefetchJobTimers = [];
  historyPrefetchTimer = setTimeout(() => {
    const now = Date.now();
    const elapsed = now - historyPrefetchLastRunAt;
    if (elapsed < 400) {
      // スロットルに掛かった場合、実行を捨てずに残り時間後に再スケジュール
      // (先読みトリガが黙って失われるのを防ぐ)。
      historyPrefetchTimer = setTimeout(
        () => scheduleHistoryPrefetchWarmup(),
        400 - elapsed,
      );
      return;
    }
    historyPrefetchLastRunAt = now;

    for (const [key, entry] of historyPrefetchCache.entries()) {
      if (!entry || now - entry.ts > CONSTANTS.PREFETCH.CACHE_TTL_MS) {
        historyPrefetchCache.delete(key);
      }
    }

    const activeTabId = document.querySelector(".tab.active")?.id || "";
    const activeMarket = activeTabId.startsWith("tab-")
      ? activeTabId.slice(4)
      : "";
    if (!activeMarket || activeMarket === "portfolio") return;

    const activeContainer = document.getElementById(`${activeMarket}-stocks`);
    if (!activeContainer) return;

    const wrappers = Array.from(
      activeContainer.querySelectorAll(".stock-wrapper"),
    );
    if (!wrappers.length) return;
    const targets = wrappers.slice(0, CONSTANTS.PREFETCH.MAX_ITEMS);
    const stagger = CONSTANTS.PREFETCH.STAGGER_MS || 200;
    targets.forEach((wrapper, idx) => {
      const timerId = setTimeout(
        () => prefetchStockHistory(wrapper, CONSTANTS.PREFETCH.PERIOD),
        idx * stagger,
      );
      historyPrefetchJobTimers.push(timerId);
    });
  }, 250);
}

function clearStockCardMinHeights(container) {
  if (!container) return;
  container.querySelectorAll(".stock-wrapper").forEach((wrapper) => {
    // ハードリセット: transition中に残る minHeight の取り残しを防ぐ
    wrapper.style.minHeight = "0px";
    wrapper.style.height = "";
    requestAnimationFrame(() => {
      wrapper.style.minHeight = "";
    });
  });
}

function compactStockCardLayout(container) {
  if (!container) return;
  clearStockCardMinHeights(container);
}

/**
 * Check AI API connectivity and update the header status badge.
 * Dynamically reflects provider (Mistral API, OpenAI API, Preview) and status.
 * Falls back to "API Key Required" or "Disconnected" on failure.
 */
async function updateApiStatus() {
  const badge = domElements.apiStatus;
  if (!badge) return;
  const hasAi =
    typeof window !== "undefined" && typeof window.hasAiAccess === "function"
      ? window.hasAiAccess()
      : HAS_MISTRAL_API_KEY;
  if (!hasAi) {
    badge.textContent = "● API Key Required";
    badge.classList.add("inactive");
    badge.classList.remove("connected");
    return;
  }

  const isPreview = Boolean(
    (typeof IS_PREVIEW_MODE !== "undefined" && IS_PREVIEW_MODE) ||
    (typeof APP_CONFIG !== "undefined" &&
      APP_CONFIG &&
      APP_CONFIG.preview_mode),
  );
  const currentProvider =
    (typeof APP_CONFIG !== "undefined" &&
      APP_CONFIG &&
      APP_CONFIG.ai_provider) ||
    "mistral";
  const initialLabel = isPreview
    ? "Preview"
    : currentProvider === "openai_compatible"
      ? "OpenAI API"
      : "Mistral API";

  try {
    const result = await apiFetch("/api/health", {}, { showToast: false });
    const healthData = result && result.data ? result.data : null;
    const resolvedProvider = healthData?.ai_provider || currentProvider;
    const resolvedPreview = healthData?.preview_mode ?? isPreview;
    const resolvedLabel = resolvedPreview
      ? "Preview"
      : resolvedProvider === "openai_compatible"
        ? "OpenAI API"
        : "Mistral API";

    badge.textContent = `${resolvedLabel}: Connected`;
    badge.classList.remove("inactive");
    badge.classList.add("connected");
  } catch (_e) {
    badge.textContent = `${initialLabel}: Disconnected`;
    badge.classList.add("inactive");
    badge.classList.remove("connected");
  }
}

// escapeHtmlはutils.jsで定義済み（全ページ共通）

/**
 * Safely create a DOM element using textContent (not innerHTML).
 * Eliminates XSS risk from raw HTML string construction.
 *
 * @param {string} tag - HTML tag name (e.g., "div", "span", "button")
 * @param {string} [className] - CSS class string
 * @param {string} [text] - Text content (set via textContent, not innerHTML)
 * @returns {HTMLElement}
 */
function createEl(tag, className, text) {
  const el = document.createElement(tag);
  if (String(tag).toLowerCase() === "button") {
    el.type = "button";
  }
  if (className) el.className = className;
  if (text != null) el.textContent = text;
  return el;
}

function currencyPrefixFromCode(code) {
  switch ((code || "").toUpperCase()) {
    case "JPY":
      return "¥";
    case "USD":
      return "$";
    case "EUR":
      return "€";
    case "GBP":
      return "£";
    default:
      return code ? `${code} ` : "";
  }
}

function getCurrencySymbol(stock) {
  // Prefer the explicit currency; fall back on the market label so callers that
  // only carry a market string (e.g. the observatory's formatPrice(price,
  // market)) render ¥/$ instead of a raw "us "/"jp " prefix (R10).
  if (stock && typeof stock === "object") {
    if (stock.currency) return currencyPrefixFromCode(stock.currency);
    const m = String(stock.market || "").toLowerCase();
    if (m === "jp") return "¥";
    if (m === "us") return "$";
  } else if (typeof stock === "string") {
    const m = stock.toLowerCase();
    if (m === "jp" || m === "jpy") return "¥";
    if (m === "us" || m === "usd") return "$";
  }
  return "";
}

function formatPrice(value, stock) {
  const prefix = getCurrencySymbol(stock);
  if (
    value === null ||
    value === undefined ||
    value === "" ||
    typeof value === "boolean" ||
    typeof value === "object" ||
    (typeof value === "string" && value.trim() === "")
  ) {
    return `${prefix}--`;
  }
  const num = Number(value);
  if (Number.isFinite(num)) return `${prefix}${num.toLocaleString()}`;
  return `${prefix}--`;
}

// #region Chart Preferences Cache (in-memory + debounced localStorage persist)
//
// Performance: each getChartPref() call previously hit localStorage synchronously.
// With 3-4 calls per SSE tick per stock card, this caused measurable DOM I/O.
// The in-memory cache eliminates repeated reads; writes are debounced to batch
// consecutive preference changes into a single localStorage write.
//

const _chartPrefCache = new Map(); // key: "chart_${pref}_${stockKey}" -> value
const _chartPrefDirtyKeys = new Set();
let _chartPrefPersistTimer = null;
// (L25, 2026-11-07 review) 長時間セッションでは閲覧銘柄数に比例して
// _chartPrefCache が成長し続けていた(localStorage は半永続のため
// 本キャッシュと異なり問題外)。200 銘柄(≈12 設定/銘柄)分の上限で最古
// エントリから退避する。退避されたキーは次アクセス時に localStorage から
// 遅延再読込されるため、機能上の損失はない。
const _CHART_PREF_CACHE_MAX_STOCKS = 200;
const _CHART_PREFS_PER_STOCK = 12;

function _evictChartPrefCache() {
  const maxEntries = _CHART_PREF_CACHE_MAX_STOCKS * _CHART_PREFS_PER_STOCK;
  while (_chartPrefCache.size >= maxEntries) {
    const oldestKey = _chartPrefCache.keys().next().value;
    if (oldestKey === undefined) break;
    // 保留中の debounce 書き込みを持つキーは、退避して書き込みを失う
    // 代わりに今すぐ localStorage へ同期的に永続化する。
    if (_chartPrefDirtyKeys.has(oldestKey)) {
      try {
        const val = _chartPrefCache.get(oldestKey);
        if (val !== undefined) localStorage.setItem(oldestKey, val);
      } catch {
        // storage full or blocked — the entry is lost either way
      }
      _chartPrefDirtyKeys.delete(oldestKey);
    }
    _chartPrefCache.delete(oldestKey);
  }
}

// Single insertion point: the cap must hold no matter which call path adds an
// entry. Reads (getChartPref) lazily insert too, so eviction cannot live only
// in the write path.
function _storeChartPrefEntry(key, val) {
  if (!_chartPrefCache.has(key)) _evictChartPrefCache();
  _chartPrefCache.set(key, val);
}

function _loadChartPrefIntoCache(key, defaultValue) {
  try {
    const raw = localStorage.getItem(key);
    const val = raw !== null ? raw : defaultValue;
    _storeChartPrefEntry(key, val);
    return val;
  } catch {
    _storeChartPrefEntry(key, defaultValue);
    return defaultValue;
  }
}

function _flushChartPrefsToStorage() {
  if (_chartPrefPersistTimer) {
    clearTimeout(_chartPrefPersistTimer);
    _chartPrefPersistTimer = null;
  }
  if (_chartPrefDirtyKeys.size === 0) return;
  try {
    for (const key of _chartPrefDirtyKeys) {
      const val = _chartPrefCache.get(key);
      if (val !== undefined) {
        localStorage.setItem(key, val);
      }
    }
  } catch {
    // storage full or blocked — silently degrade
  }
  _chartPrefDirtyKeys.clear();
}

function _scheduleChartPrefPersist() {
  if (_chartPrefPersistTimer) clearTimeout(_chartPrefPersistTimer);
  _chartPrefPersistTimer = setTimeout(_flushChartPrefsToStorage, 300);
}

/**
 * Read a chart preference from the in-memory cache (lazy-populated from localStorage).
 * @param {string} stockKey
 * @param {string} pref - preference name ("type", "period", "volume")
 * @param {*} defaultVal
 * @returns {string}
 */
function getChartPref(stockKey, pref, defaultVal) {
  const key = `chart_${pref}_${stockKey}`;
  if (_chartPrefCache.has(key)) {
    return _chartPrefCache.get(key);
  }
  return _loadChartPrefIntoCache(key, defaultVal);
}

/**
 * Write a chart preference to the in-memory cache and schedule debounced persist.
 * @param {string} stockKey
 * @param {string} pref - preference name ("type", "period", "volume")
 * @param {string} val
 */
function setChartPref(stockKey, pref, val) {
  const key = `chart_${pref}_${stockKey}`;
  _storeChartPrefEntry(key, val);
  _chartPrefDirtyKeys.add(key);
  _scheduleChartPrefPersist();
}

// Same pattern for stock_colors (bulk JSON)
let _stockColorsCache = null;
let _stockColorsDirty = false;
let _stockColorsPersistTimer = null;

function _loadStockColors() {
  if (_stockColorsCache !== null) return _stockColorsCache;
  try {
    const raw = JSON.parse(localStorage.getItem("stock_colors") || "{}");
    _stockColorsCache =
      raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  } catch {
    _stockColorsCache = {};
  }
  return _stockColorsCache;
}

function _flushStockColors() {
  if (_stockColorsPersistTimer) {
    clearTimeout(_stockColorsPersistTimer);
    _stockColorsPersistTimer = null;
  }
  if (!_stockColorsDirty) return;
  try {
    localStorage.setItem("stock_colors", JSON.stringify(_stockColorsCache));
  } catch {
    // silently degrade
  }
  _stockColorsDirty = false;
}

function _scheduleStockColorsPersist() {
  if (_stockColorsPersistTimer) clearTimeout(_stockColorsPersistTimer);
  _stockColorsPersistTimer = setTimeout(_flushStockColors, 300);
}

// Flush pending cache writes and cancel timers on page unload (safety net for debounced operations)
if (
  typeof window !== "undefined" &&
  typeof window.addEventListener === "function"
) {
  const cleanupChartPersistence = () => {
    if (typeof historyPrefetchTimer !== "undefined" && historyPrefetchTimer) {
      clearTimeout(historyPrefetchTimer);
      historyPrefetchTimer = null;
    }
    if (
      typeof historyPrefetchJobTimers !== "undefined" &&
      Array.isArray(historyPrefetchJobTimers)
    ) {
      historyPrefetchJobTimers.forEach((timerId) => clearTimeout(timerId));
      historyPrefetchJobTimers = [];
    }
    if (
      typeof _chartPrefPersistTimer !== "undefined" &&
      _chartPrefPersistTimer
    ) {
      clearTimeout(_chartPrefPersistTimer);
      _chartPrefPersistTimer = null;
    }
    if (
      typeof _stockColorsPersistTimer !== "undefined" &&
      _stockColorsPersistTimer
    ) {
      clearTimeout(_stockColorsPersistTimer);
      _stockColorsPersistTimer = null;
    }
    _flushChartPrefsToStorage();
    _flushStockColors();
  };
  window.addEventListener("beforeunload", cleanupChartPersistence);
  window.addEventListener("pagehide", cleanupChartPersistence);
}

function getStockColor(stockKey) {
  const colors = _loadStockColors();
  return colors[stockKey] || null;
}

function saveStockColor(stockKey, color) {
  const normalized = isValidHexColor(color) ? color.trim() : null;
  if (!normalized) return;
  const colors = _loadStockColors();
  colors[stockKey] = normalized;
  _stockColorsCache = colors;
  _stockColorsDirty = true;
  _scheduleStockColorsPersist();
}

/**
 * Update the accent color for a stock card (border + symbol text).
 * Persists the color to localStorage.
 * @param {string} stockKey
 * @param {string} color - A valid 6-digit hex color.
 */
function updateStockColor(stockKey, color) {
  const normalized = isValidHexColor(color) ? color.trim() : null;
  if (!normalized) return;

  saveStockColor(stockKey, normalized);
  const wrappers = findAllWrappersByStockKey(stockKey);
  wrappers.forEach((wrapper) => {
    const card = wrapper.querySelector(".compact-card");
    const symbolEl = wrapper.querySelector(".compact-symbol");
    if (card) card.style.borderLeftColor = normalized;
    if (symbolEl) symbolEl.style.color = normalized;
  });
}

// getSortOrderはutils.jsで定義済み（全ページ共通）

function orderIndex(order, symbol) {
  const idx = order.indexOf(symbol);
  return idx === -1 ? Number.MAX_SAFE_INTEGER : idx;
}

function setActiveTab(tab) {
  [
    ["tab-us", "us"],
    ["tab-jp", "jp"],
    ["tab-idx", "idx"],
    ["tab-portfolio", "portfolio"],
  ].forEach(([id, value]) => {
    const tabElement = DOM.get(id);
    tabElement?.classList.toggle("active", tab === value);
    tabElement?.setAttribute("aria-selected", String(tab === value));
    tabElement?.setAttribute("tabindex", tab === value ? "0" : "-1");
  });

  const us = DOM.get("us-stocks");
  const jp = DOM.get("jp-stocks");
  const idx = DOM.get("idx-stocks");
  const pf = DOM.get("portfolio-wrapper");

  if (us) {
    const isHidden = tab !== "us";
    us.style.display = isHidden ? "none" : "grid";
    us.toggleAttribute("hidden", isHidden);
    us.classList.toggle("hidden", isHidden);
  }
  if (jp) {
    const isHidden = tab !== "jp";
    jp.style.display = isHidden ? "none" : "grid";
    jp.toggleAttribute("hidden", isHidden);
    jp.classList.toggle("hidden", isHidden);
  }
  if (idx) {
    const isHidden = tab !== "idx";
    idx.style.display = isHidden ? "none" : "grid";
    idx.toggleAttribute("hidden", isHidden);
    idx.classList.toggle("hidden", isHidden);
  }
  if (pf) {
    const isHidden = tab !== "portfolio";
    pf.style.display = isHidden ? "none" : "block";
    pf.toggleAttribute("hidden", isHidden);
    pf.classList.toggle("hidden", isHidden);
  }

  if (tab === "portfolio") {
    // ポートフォリオタブを開いた瞬間の為替レート・前日比を同時に固定する (視認性向上と基準整合のため)
    const rawPrice = state.indices?.USDJPY?.price;
    const hasPriceInput =
      rawPrice !== null &&
      rawPrice !== undefined &&
      typeof rawPrice !== "boolean" &&
      String(rawPrice).trim() !== "";
    const numPrice = hasPriceInput ? Number(rawPrice) : NaN;
    const validStateRate =
      state.hasLiveExchangeRate &&
      typeof state.exchangeRate === "number" &&
      Number.isFinite(state.exchangeRate) &&
      state.exchangeRate > 1.0
        ? state.exchangeRate
        : null;
    portfolioFixedExchangeRate =
      Number.isFinite(numPrice) && numPrice > 1.0 ? numPrice : validStateRate;
    const rawChange = state.indices?.USDJPY?.change;
    const hasChangeInput =
      rawChange !== null &&
      rawChange !== undefined &&
      typeof rawChange !== "boolean" &&
      String(rawChange).trim() !== "";
    const numChange = hasChangeInput ? Number(rawChange) : NaN;
    portfolioFixedExchangeChange =
      portfolioFixedExchangeRate !== null && Number.isFinite(numChange)
        ? numChange
        : null;
    renderPortfolio();
  }

  requestAnimationFrame(() => {
    scheduleHistoryPrefetchWarmup();
  });
}

// #region Stock Chart Rendering
function getDatasetHiddenStateByLabel(chart) {
  const hiddenByLabel = new Map();
  if (!chart?.data?.datasets) return hiddenByLabel;
  chart.data.datasets.forEach((ds, index) => {
    if (!ds?.label) return;
    hiddenByLabel.set(ds.label, !chart.isDatasetVisible(index));
  });
  return hiddenByLabel;
}

function applyDatasetHiddenStateByLabel(chart, hiddenByLabel) {
  if (!chart?.data?.datasets || !hiddenByLabel) return;
  chart.data.datasets.forEach((ds, index) => {
    if (!ds?.label) return;
    const isHidden =
      hiddenByLabel instanceof Map
        ? hiddenByLabel.get(ds.label)
        : hiddenByLabel[ds.label];
    if (typeof isHidden === "boolean") {
      if (typeof chart.setDatasetVisibility === "function") {
        chart.setDatasetVisibility(index, !isHidden);
      }
      ds.hidden = isHidden;
    }
  });
}
function createBaseChartOptions(animate, timeConfig, showVolume) {
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: animate ? undefined : false,
    interaction: { intersect: false, mode: "index" },
    scales: {
      x: {
        type: "time",
        time: timeConfig,
        ticks: {
          color: "#ccc",
          maxTicksLimit: 8,
          font: {
            family: "'Orbitron', 'Noto Sans JP', sans-serif",
            size: 10,
          },
        },
        grid: { color: "rgba(255,255,255,0.05)" },
      },
      y: {
        position: "left",
        ticks: {
          color: "#ccc",
          font: {
            family: "'Orbitron', 'Noto Sans JP', sans-serif",
            size: 10,
          },
          callback: function (value) {
            return Number(value).toLocaleString();
          },
        },
        grid: { color: "rgba(255,255,255,0.05)" },
      },
      yVolume: {
        display: showVolume,
        position: "right",
        beginAtZero: true,
        ticks: {
          color: "#ccc",
          maxTicksLimit: 4,
          font: {
            family: "'Orbitron', 'Noto Sans JP', sans-serif",
            size: 10,
          },
          callback: function (value) {
            return Number(value).toLocaleString();
          },
        },
        grid: { drawOnChartArea: false },
      },
    },
  };
}

function _safeDestroyChart(el) {
  if (typeof destroyChart === "function") {
    destroyChart(el);
    return;
  }
  if (!el) return;
  if (el.__destroyTimer) {
    clearTimeout(el.__destroyTimer);
    el.__destroyTimer = null;
  }
  if (typeof chartInstances !== "undefined" && chartInstances?.get) {
    const chart = chartInstances.get(el);
    if (chart) {
      try {
        chart.destroy();
      } catch (e) {
        console.warn("Chart destruction failed:", e);
      } finally {
        chartInstances.delete(el);
        if (el.__chart) el.__chart = null;
      }
    }
  }
}

function drawChart(wrapper, data, ohlcData, options = {}) {
  // U-01: record every full redraw on the shared cooldown timestamp.
  // updateStockUI throttles SSE ticks via wrapper.dataset.lastRefresh, but
  // only refreshStockChart used to stamp it — so after the first 800ms,
  // every SSE tick rebuilt the chart (and recomputed SMA/BB/RSI/MACD).
  if (wrapper && wrapper.dataset) {
    wrapper.dataset.lastRefresh = Date.now().toString();
  }
  // A fetch/rAF that resolves after the card was removed must not create a
  // Chart instance on a detached canvas (Chart.js keeps it in its registry).
  // ``=== false`` keeps non-DOM test harnesses (undefined) working.
  if (wrapper && wrapper.isConnected === false && !options.targetCanvas) return;
  const animate = getChartAnimationEnabled(options.animate);
  const wrapperStockKey = wrapper?.dataset?.stockKey || options.stockKey || "";
  const drawerEl =
    typeof document !== "undefined"
      ? document.getElementById("stock-detail-drawer")
      : null;
  const isDrawerActiveForWrapper = Boolean(
    wrapper &&
    ((typeof currentDrawerActiveWrapper !== "undefined" &&
      currentDrawerActiveWrapper === wrapper) ||
      (drawerEl?.classList?.contains("open") &&
        wrapperStockKey &&
        drawerEl.dataset?.stockKey === wrapperStockKey)),
  );
  const canvas =
    options.targetCanvas ||
    (wrapper ? wrapper.querySelector(".chart-canvas") : null) ||
    (isDrawerActiveForWrapper && typeof document !== "undefined"
      ? document.querySelector("#stock-detail-drawer .chart-canvas")
      : null);
  if (!canvas) return;

  const fsErrorHost = options.targetCanvas
    ? document.getElementById("fs-chart-canvas-wrapper") ||
      options.targetCanvas.parentElement
    : null;
  if (fsErrorHost) {
    fsErrorHost.querySelectorAll(".chart-error").forEach((el) => el.remove());
  }

  const showNoHistoryState = () => {
    _safeDestroyChart(canvas);
    if (options.targetCanvas && fsErrorHost) {
      fsErrorHost.appendChild(
        createEl("div", "chart-error info", NO_HISTORY_MSG),
      );
    } else if (wrapper && !options.targetCanvas) {
      showChartError(wrapper, NO_HISTORY_MSG, "info");
    }
  };

  const ctx = canvas.getContext("2d");
  if (!ctx) {
    _safeDestroyChart(canvas);
    return;
  }
  if (!data || data.length < 2) {
    // 描画不能データでは旧チャートを(新しい期間のチャートとして)残さず、
    // 破棄してから情報表示を出す(空データで旧チャートが残るのを防ぐ)。
    showNoHistoryState();
    return;
  }

  const stockKey = wrapper
    ? wrapper.dataset.stockKey
    : options.stockKey || "default";
  const type = options.type || getChartPref(stockKey, "type", "candlestick");
  const period =
    options.period ||
    (wrapper ? getChartPref(stockKey, "period", "3mo") : "3mo");
  const interval =
    options.interval ||
    (wrapper ? getChartPref(stockKey, "interval", "auto") : "auto");
  // options.volume は明示的な false/"off" のみ無効化にする(|| の偽値罠を回避)。
  const showVolume =
    options.volume !== undefined
      ? options.volume !== false && options.volume !== "off"
      : getChartPref(stockKey, "volume", "on") !== "off";

  // Indicator preferences
  const showMA5 = getChartPref(stockKey, "ind_ma5", "on") !== "off";
  const showMA25 = getChartPref(stockKey, "ind_ma25", "on") !== "off";
  const showMA75 = getChartPref(stockKey, "ind_ma75", "off") === "on";
  const showMA200 = getChartPref(stockKey, "ind_ma200", "off") === "on";
  const showBollinger = getChartPref(stockKey, "ind_bollinger", "off") === "on";
  const showRSI = getChartPref(stockKey, "ind_rsi", "off") === "on";
  const showMACD = getChartPref(stockKey, "ind_macd", "off") === "on";
  const showAILines = getChartPref(stockKey, "ind_ai", "on") !== "off";
  const isJpScheme =
    typeof getColorSchemePreference === "function" &&
    getColorSchemePreference() === "jp_standard";

  // (L20, 2026-11-07 review) drawChart destroys and re-creates the chart on
  // every refresh. Without carrying per-dataset legend visibility across the
  // destroy boundary, user-hidden datasets (legend clicks) silently reset to
  // visible on each SSE-triggered redraw.
  const previousChart = chartInstances.get(canvas);
  const hiddenByLabel = previousChart
    ? getDatasetHiddenStateByLabel(previousChart)
    : null;

  _safeDestroyChart(canvas);

  const isIntradayInterval =
    ["1m", "2m", "5m", "15m", "30m", "60m", "1h"].includes(interval) ||
    (interval === "auto" && (period === "1d" || period === "5d"));
  const timeConfig = isIntradayInterval
    ? {
        unit: ["1m", "2m", "5m", "15m"].includes(interval) ? "minute" : "hour",
        displayFormats: {
          minute: "HH:mm",
          hour: "MM/dd HH:mm",
          day: "MM/dd",
        },
      }
    : {
        unit:
          interval === "1mo" ? "month" : interval === "1wk" ? "week" : "day",
        displayFormats: {
          day: "MM/dd",
          week: "yyyy/MM/dd",
          month: "yyyy/MM",
          hour: "MM/dd HH:mm",
        },
      };

  const rawBaseData = (
    ohlcData && ohlcData.length > 0 ? ohlcData : data
  ).filter((d) => d && typeof d === "object");
  const _finiteOrNull = (val) => {
    if (
      val == null ||
      val === "" ||
      typeof val === "boolean" ||
      Array.isArray(val)
    )
      return null;
    const num = Number(val);
    return Number.isFinite(num) ? num : null;
  };
  const normalizedOhlc = rawBaseData
    .map((d) => {
      const rawX = d.x != null ? d.x : d.date;
      const numericX = _finiteOrNull(rawX);
      const ts =
        numericX !== null
          ? numericX
          : typeof rawX === "string" && rawX.trim()
            ? (_finiteOrNull(Date.parse(rawX)) ?? 0)
            : 0;
      const c = _finiteOrNull(d.c != null ? d.c : d.price);
      if (ts <= 0 || c === null) return null;
      const o = _finiteOrNull(d.o != null ? d.o : d.price) ?? c;
      const h = _finiteOrNull(d.h != null ? d.h : d.price) ?? c;
      const l = _finiteOrNull(d.l != null ? d.l : d.price) ?? c;
      const price = _finiteOrNull(d.price) ?? c;
      const v = _finiteOrNull(d.v != null ? d.v : d.y) ?? 0;
      return { x: ts, o, h, l, c, v, price };
    })
    .filter((d) => d !== null);

  // 正規化後に有効点が不足する場合(タイムスタンプ欠損等)、空データの
  // チャートを黙って描かず情報表示を出して中断する。
  if (normalizedOhlc.length < 2) {
    showNoHistoryState();
    return;
  }

  // Chart.js is an external CDN bundle. When it fails to load (offline / CDN
  // outage / CSP) `new Chart(...)` threw a ReferenceError that surfaced as a
  // misleading "通信エラー" or as an uncaught exception inside SSE rAF redraws.
  if (typeof Chart === "undefined") {
    _safeDestroyChart(canvas);
    const libraryErrorMsg =
      "チャートライブラリを読み込めませんでした。接続を確認して再読み込みしてください。";
    if (options.targetCanvas && fsErrorHost) {
      fsErrorHost.querySelectorAll(".chart-error").forEach((el) => el.remove());
      fsErrorHost.appendChild(
        createEl("div", "chart-error error", libraryErrorMsg),
      );
    } else if (wrapper && !options.targetCanvas) {
      showChartError(wrapper, libraryErrorMsg, "error");
    }
    return;
  }

  const closeSeries = normalizedOhlc.map((d) => ({ x: d.x, y: d.c }));
  const datasets = [];
  let heikinAshiState = null;

  // 1. Primary Stock Data Series
  if (type === "candlestick" || type === "heikin_ashi") {
    const chartOhlc =
      type === "heikin_ashi"
        ? calculateHeikinAshi(normalizedOhlc)
        : normalizedOhlc;
    if (type === "heikin_ashi" && chartOhlc.length > 0) {
      const rawLast = normalizedOhlc.at(-1);
      const prevHa = chartOhlc.length >= 2 ? chartOhlc.at(-2) : null;
      heikinAshiState = {
        rawLast: {
          o: rawLast.o,
          h: rawLast.h,
          l: rawLast.l,
          c: rawLast.c,
        },
        prevHa: prevHa ? { o: prevHa.o, c: prevHa.c } : null,
      };
    }
    const candleData = chartOhlc.map((d) => ({
      x: d.x,
      o: d.o,
      h: d.h,
      l: d.l,
      c: d.c,
    }));
    const candleUpColor = isJpScheme ? "#ff3366" : "#00ff88";
    const candleDownColor = isJpScheme ? "#00ff88" : "#ff3366";
    datasets.push({
      type: "candlestick",
      label: type === "heikin_ashi" ? "平均足" : "ローソク足",
      data: candleData,
      yAxisID: "y",
      color: { up: candleUpColor, down: candleDownColor, unchanged: "#999" },
      borderColor: {
        up: candleUpColor,
        down: candleDownColor,
        unchanged: "#999",
      },
    });
  } else if (type === "area") {
    const gradient = ctx.createLinearGradient(0, 0, 0, 300);
    gradient.addColorStop(0, "rgba(0, 229, 255, 0.4)");
    gradient.addColorStop(1, "rgba(0, 229, 255, 0.0)");
    datasets.push({
      type: "line",
      label: "株価 (エリア)",
      data: closeSeries,
      borderColor: "#00e5ff",
      borderWidth: 2,
      backgroundColor: gradient,
      fill: true,
      tension: 0.3,
      pointRadius: 0,
      yAxisID: "y",
    });
  } else {
    // Standard Line
    datasets.push({
      type: "line",
      label: "終値",
      data: closeSeries,
      borderColor: "#6bb6ff",
      borderWidth: 2,
      tension: 0.2,
      pointRadius: 0,
      yAxisID: "y",
    });
  }

  // 2. Moving Averages
  if (showMA5) {
    const ma5Values = calculateSMA(normalizedOhlc, 5);
    const ma5Data = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: ma5Values[i] }))
      .filter((d) => d.y !== null);
    if (ma5Data.length > 0) {
      datasets.push({
        type: "line",
        label: "MA5",
        data: ma5Data,
        borderColor: "#ffcc66",
        borderWidth: 1.2,
        borderDash: [3, 2],
        tension: 0.2,
        pointRadius: 0,
        fill: false,
        yAxisID: "y",
      });
    }
  }

  if (showMA25) {
    const ma25Values = calculateSMA(normalizedOhlc, 25);
    const ma25Data = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: ma25Values[i] }))
      .filter((d) => d.y !== null);
    if (ma25Data.length > 0) {
      datasets.push({
        type: "line",
        label: "MA25",
        data: ma25Data,
        borderColor: "#ff7daa",
        borderWidth: 1.2,
        borderDash: [5, 3],
        tension: 0.2,
        pointRadius: 0,
        fill: false,
        yAxisID: "y",
      });
    }
  }

  if (showMA75) {
    const ma75Values = calculateSMA(normalizedOhlc, 75);
    const ma75Data = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: ma75Values[i] }))
      .filter((d) => d.y !== null);
    if (ma75Data.length > 0) {
      datasets.push({
        type: "line",
        label: "MA75",
        data: ma75Data,
        borderColor: "#00e5ff",
        borderWidth: 1.5,
        tension: 0.2,
        pointRadius: 0,
        fill: false,
        yAxisID: "y",
      });
    }
  }

  if (showMA200) {
    const ma200Values = calculateSMA(normalizedOhlc, 200);
    const ma200Data = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: ma200Values[i] }))
      .filter((d) => d.y !== null);
    if (ma200Data.length > 0) {
      datasets.push({
        type: "line",
        label: "MA200",
        data: ma200Data,
        borderColor: "#b388ff",
        borderWidth: 1.5,
        tension: 0.2,
        pointRadius: 0,
        fill: false,
        yAxisID: "y",
      });
    }
  }

  // 3. Bollinger Bands (±2σ)
  if (showBollinger) {
    const bb = calculateBollingerBands(normalizedOhlc, 20, 2);
    const upperData = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: bb.upper[i] }))
      .filter((d) => d.y !== null);
    const lowerData = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: bb.lower[i] }))
      .filter((d) => d.y !== null);

    if (upperData.length > 0) {
      datasets.push({
        type: "line",
        label: "BB +2σ",
        data: upperData,
        borderColor: "rgba(255, 170, 0, 0.7)",
        borderWidth: 1,
        borderDash: [4, 4],
        pointRadius: 0,
        fill: false,
        yAxisID: "y",
      });
      datasets.push({
        type: "line",
        label: "BB -2σ",
        data: lowerData,
        borderColor: "rgba(255, 170, 0, 0.7)",
        borderWidth: 1,
        borderDash: [4, 4],
        backgroundColor: "rgba(255, 170, 0, 0.06)",
        fill: "-1",
        pointRadius: 0,
        yAxisID: "y",
      });
    }
  }

  // 4. Volume Series
  if (showVolume) {
    const volumeData = normalizedOhlc.map((d) => ({
      x: d.x,
      y: d.v || 0,
    }));
    const upBg = isJpScheme
      ? "rgba(255, 51, 102, 0.25)"
      : "rgba(0, 255, 136, 0.25)";
    const downBg = isJpScheme
      ? "rgba(0, 255, 136, 0.25)"
      : "rgba(255, 51, 102, 0.25)";
    const upBorder = isJpScheme
      ? "rgba(255, 51, 102, 0.5)"
      : "rgba(0, 255, 136, 0.5)";
    const downBorder = isJpScheme
      ? "rgba(0, 255, 136, 0.5)"
      : "rgba(255, 51, 102, 0.5)";

    datasets.push({
      type: "bar",
      label: "出来高",
      data: volumeData,
      yAxisID: "yVolume",
      backgroundColor: normalizedOhlc.map((d) => (d.c >= d.o ? upBg : downBg)),
      borderColor: normalizedOhlc.map((d) =>
        d.c >= d.o ? upBorder : downBorder,
      ),
      borderWidth: 1,
      barThickness: "flex",
    });
  }

  // 5. RSI Indicator Series (Sub-scale)
  if (showRSI) {
    const rsiValues = calculateRSI(normalizedOhlc, 14);
    const rsiData = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: rsiValues[i] }))
      .filter((d) => d.y !== null);
    if (rsiData.length > 0) {
      datasets.push({
        type: "line",
        label: "RSI(14)",
        data: rsiData,
        borderColor: "#e040fb",
        borderWidth: 1.5,
        pointRadius: 0,
        yAxisID: "yRSI",
      });
    }
  }

  // 6. MACD Indicator Series (Sub-scale)
  if (showMACD) {
    const macdObj = calculateMACD(normalizedOhlc, 12, 26, 9);
    const macdLineData = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: macdObj.macdLine[i] }))
      .filter((d) => d.y !== null);
    const signalLineData = normalizedOhlc
      .map((d, i) => ({ x: d.x, y: macdObj.signalLine[i] }))
      .filter((d) => d.y !== null);

    if (macdLineData.length > 0) {
      datasets.push({
        type: "line",
        label: "MACD",
        data: macdLineData,
        borderColor: "#00e5ff",
        borderWidth: 1.5,
        pointRadius: 0,
        yAxisID: "yMACD",
      });
      datasets.push({
        type: "line",
        label: "Signal",
        data: signalLineData,
        borderColor: "#ff9800",
        borderWidth: 1.5,
        pointRadius: 0,
        yAxisID: "yMACD",
      });
    }
  }

  const baseOptions = createBaseChartOptions(animate, timeConfig, showVolume);

  // Configure additional scales for RSI and MACD
  if (showRSI) {
    baseOptions.scales.yRSI = {
      display: true,
      position: "right",
      min: 0,
      max: 100,
      grid: { color: "rgba(224, 64, 251, 0.1)" },
      ticks: {
        color: "#e040fb",
        font: { size: 9 },
        stepSize: 30,
      },
    };
  }

  if (showMACD) {
    baseOptions.scales.yMACD = {
      display: true,
      position: "right",
      grid: { color: "rgba(0, 229, 255, 0.1)" },
      ticks: {
        color: "#00e5ff",
        font: { size: 9 },
        maxTicksLimit: 4,
      },
    };
  }

  const isFinancialChart = type === "candlestick" || type === "heikin_ashi";

  const chart = new Chart(ctx, {
    type: isFinancialChart ? "candlestick" : "line",
    data: { datasets },
    options: {
      ...baseOptions,
      parsing: false,
      plugins: {
        legend: {
          display: true,
          position: "top",
          labels: {
            color: "#ccc",
            boxWidth: 10,
            font: {
              family: "'Orbitron', 'Noto Sans JP', sans-serif",
              size: 10,
            },
          },
        },
        tooltip: {
          ...CHART_TOOLTIP_DEFAULTS,
          callbacks: {
            label: function (context) {
              const currSymbol = wrapper
                ? getCurrencySymbol(
                    wrapper.__stockData || getStockByKey(stockKey),
                  )
                : "";
              const fmt = (v) =>
                v == null || !Number.isFinite(Number(v))
                  ? "--"
                  : `${currSymbol}${Number(v).toLocaleString(undefined, {
                      maximumFractionDigits: 2,
                    })}`;
              if (context.dataset.yAxisID === "yVolume")
                return `出来高: ${context.raw.y?.toLocaleString() || "--"}`;
              if (context.dataset.yAxisID === "yRSI")
                return `RSI: ${context.raw.y != null ? context.raw.y.toFixed(2) : "--"}`;
              if (context.dataset.yAxisID === "yMACD")
                return `${context.dataset.label}: ${context.raw.y != null ? context.raw.y.toFixed(2) : "--"}`;
              if (context.raw.o != null) {
                const d = context.raw;
                return `始:${fmt(d.o)} 高:${fmt(d.h)} 安:${fmt(d.l)} 終:${fmt(d.c)}`;
              }
              return `${context.dataset.label}: ${fmt(context.raw.y)}`;
            },
          },
        },
      },
    },
  });

  chart.$period = period;
  chart.$market =
    options.market ||
    (wrapper ? wrapper.dataset.market : null) ||
    (stockKey && stockKey.endsWith(".T") ? "jp" : "us");
  chart.$currency =
    options.currency ||
    wrapper?.__stockData?.currency ||
    wrapper?.dataset?.currency ||
    (chart.$market === "jp" ? "JPY" : "USD");
  chart.$chartType = type;
  if (heikinAshiState) {
    chart.$rawLastCandle = heikinAshiState.rawLast;
    chart.$prevHeikinAshi = heikinAshiState.prevHa;
  }

  // (L20) Restore legend-hidden datasets carried over the destroy/recreate.
  if (hiddenByLabel && hiddenByLabel.size > 0) {
    applyDatasetHiddenStateByLabel(chart, hiddenByLabel);
    chart.update("none");
  }

  // Pass AI technical lines data to chart for the custom plugin if enabled
  if (showAILines) {
    const aiLines =
      options.aiTechnicalLines || (wrapper ? wrapper.__aiTechnicalLines : null);
    if (aiLines && Array.isArray(aiLines.lines)) {
      chart.$aiTechnicalLines = aiLines.lines;
      // With animation disabled Chart.js renders during construction, before
      // the plugin can see $aiTechnicalLines; redraw once so the lines appear
      // on the initial render instead of waiting for the next SSE update.
      chart.update("none");
    }
  }

  chartInstances.set(canvas, chart);
}

function drawPnLChart(canvas, data, avgPrice, options = {}) {
  const animate = getChartAnimationEnabled(options.animate);
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    _safeDestroyChart(canvas);
    return;
  }
  if (typeof Chart === "undefined") {
    _safeDestroyChart(canvas);
    return;
  }
  if (
    typeof avgPrice !== "number" ||
    !Number.isFinite(avgPrice) ||
    avgPrice <= 0 ||
    !Array.isArray(data) ||
    data.length < 2
  ) {
    _safeDestroyChart(canvas);
    return;
  }

  const isJpScheme =
    typeof getColorSchemePreference === "function" &&
    getColorSchemePreference() === "jp_standard";

  const pnlData = data
    .map((d) => {
      if (!d || typeof d !== "object" || d.x == null) return null;
      const rawPrice = d.c ?? d.price;
      if (
        rawPrice == null ||
        rawPrice === "" ||
        typeof rawPrice === "boolean" ||
        Array.isArray(rawPrice)
      )
        return null;
      const priceNum = Number(rawPrice);
      if (!Number.isFinite(priceNum)) return null;
      return {
        x: d.x,
        y: ((priceNum - avgPrice) / avgPrice) * 100,
      };
    })
    .filter((pt) => pt !== null && Number.isFinite(pt.y));

  if (pnlData.length < 2) {
    _safeDestroyChart(canvas);
    return;
  }

  const posColor = isJpScheme ? "#ff7d7d" : "#7dffb0";
  const negColor = isJpScheme ? "#7dffb0" : "#ff7d7d";
  const posFill = isJpScheme
    ? "rgba(255, 125, 125, 0.2)"
    : "rgba(125, 255, 176, 0.2)";
  const negFill = isJpScheme
    ? "rgba(125, 255, 176, 0.2)"
    : "rgba(255, 125, 125, 0.2)";

  const existingChart = chartInstances.get(canvas);
  if (existingChart && existingChart.config.type === "line") {
    existingChart.data.datasets[0].data = pnlData;
    // 最新の損益状態に合わせて色を動的に更新
    existingChart.data.datasets[0].borderColor = (ctx) => {
      if (!ctx.chart.chartArea) return "#6bb6ff";
      return pnlData[pnlData.length - 1].y >= 0 ? posColor : negColor;
    };
    if (existingChart.data.datasets[0].fill) {
      existingChart.data.datasets[0].fill.above = posFill;
      existingChart.data.datasets[0].fill.below = negFill;
    }
    existingChart.update(animate ? undefined : "none");
    return;
  }

  // 既存チャートがない、またはタイプが違う場合は再生成
  _safeDestroyChart(canvas);

  const chart = new Chart(ctx, {
    type: "line",
    data: {
      datasets: [
        {
          label: "損益率 (%)",
          data: pnlData,
          borderColor: (ctx) => {
            if (!ctx.chart.chartArea) return "#6bb6ff";
            return pnlData[pnlData.length - 1].y >= 0 ? posColor : negColor;
          },
          borderWidth: 1.5,
          fill: {
            target: "origin",
            below: negFill,
            above: posFill,
          },
          tension: 0.3,
          pointRadius: 0,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: animate ? undefined : false,
      interaction: { intersect: false, mode: "index" },
      plugins: {
        legend: { display: false },
        tooltip: {
          ...CHART_TOOLTIP_DEFAULTS,
          callbacks: {
            label: function (context) {
              const yVal = context.raw?.y;
              return `${context.dataset.label}: ${yVal != null && Number.isFinite(Number(yVal)) ? Number(yVal).toFixed(2) : "--"}%`;
            },
          },
        },
      },
      scales: {
        x: {
          type: "time",
          time: { unit: "day", displayFormats: { day: "MM/dd" } },
          ticks: {
            color: "#ccc",
            maxTicksLimit: 8,
            font: {
              family: "'Orbitron', 'Noto Sans JP', sans-serif",
              size: 10,
            },
          },
          grid: { color: "rgba(255,255,255,0.05)" },
        },
        y: {
          ticks: {
            color: "#ccc",
            font: {
              family: "'Orbitron', 'Noto Sans JP', sans-serif",
              size: 10,
            },
            callback: (val) =>
              val != null && Number.isFinite(Number(val))
                ? Number(val).toFixed(2) + "%"
                : "--%",
          },
          grid: { color: "rgba(255,255,255,0.05)" },
        },
      },
    },
  });
  chartInstances.set(canvas, chart);
}

const NO_HISTORY_MSG = "表示可能なヒストリカルデータがありません。";

// Reusable chart tooltip defaults to eliminate duplication across chart types
const CHART_TOOLTIP_DEFAULTS = {
  backgroundColor: "rgba(13, 17, 30, 0.88)",
  titleColor: "#9bc9ff",
  bodyColor: "#e8f0ff",
  borderColor: "rgba(107, 182, 255, 0.25)",
  borderWidth: 1,
  cornerRadius: 8,
  padding: 10,
  displayColors: false,
  titleFont: {
    family: "'Orbitron', 'Noto Sans JP', sans-serif",
    size: 11,
    weight: "bold",
  },
  bodyFont: {
    family: "'Noto Sans JP', sans-serif",
    size: 11,
  },
};

function drawFullscreenChartIfActive(
  wrapper,
  formattedData,
  ohlcData,
  period,
  interval,
) {
  if (!wrapper) return;
  const stockKey = wrapper.dataset.stockKey;
  if (!stockKey) return;
  const fsModal = document.getElementById("chart-fullscreen-modal");
  const fsCanvasWrapper = document.getElementById("fs-chart-canvas-wrapper");
  if (
    fsModal &&
    !fsModal.classList.contains("hidden") &&
    fsModal.dataset.stockKey === stockKey &&
    !fsCanvasWrapper?.classList.contains("hidden")
  ) {
    const fsCanvas = document.getElementById("fs-chart-canvas");
    if (fsCanvas) {
      drawChart(wrapper, formattedData, ohlcData, {
        targetCanvas: fsCanvas,
        aiTechnicalLines: wrapper.__aiTechnicalLines,
        period: period,
        interval: interval,
      });
    }
  }
}

async function refreshStockChart(wrapper, period, interval, options = {}) {
  if (!wrapper || wrapper.isConnected === false) return;
  const stockKey = wrapper.dataset.stockKey;
  const stock = getStockByKey(stockKey);
  if (!stock) return;

  const targetPeriod = period || getChartPref(stockKey, "period", "3mo");
  const targetInterval = interval || getChartPref(stockKey, "interval", "auto");

  // M-5: this is a client-side fetch-correlation id (compared only to detect
  // stale responses), so it needs guaranteed uniqueness rather than
  // unpredictability.  Prefer a crypto UUID; otherwise fall back to a monotonic
  // counter — never the previous Date.now()+Math.random() concatenation whose
  // Math.random() carried weak, predictable entropy for what is an identifier.
  const currentFetchId =
    globalThis.crypto?.randomUUID?.() ??
    `cf_${(globalThis.__chartFetchSeq = (globalThis.__chartFetchSeq || 0) + 1)}`;
  wrapper.dataset.chartFetchId = currentFetchId;

  const isDrawerOwnedByWrapper = () => {
    const detailDrawer =
      typeof document !== "undefined"
        ? document.getElementById("stock-detail-drawer")
        : null;
    return Boolean(
      (typeof currentDrawerActiveWrapper !== "undefined" &&
        currentDrawerActiveWrapper === wrapper) ||
      (detailDrawer?.classList?.contains("open") &&
        stockKey &&
        detailDrawer.dataset?.stockKey === stockKey),
    );
  };

  if (typeof window.updateIntervalControlsVisibility === "function") {
    window.updateIntervalControlsVisibility(wrapper, stockKey, targetPeriod);
    const detailDrawer = isDrawerOwnedByWrapper()
      ? document.getElementById("stock-detail-drawer")
      : null;
    if (detailDrawer)
      window.updateIntervalControlsVisibility(
        detailDrawer,
        stockKey,
        targetPeriod,
      );
  }

  // 先行する取得要求があれば直ちに中断
  if (wrapper._chartAbortController) {
    wrapper._chartAbortController.abort();
    wrapper._chartAbortController = null;
  }

  const prefetchEntry = getFreshPrefetchedHistory(
    stockKey,
    targetPeriod,
    targetInterval,
  );
  if (prefetchEntry) {
    clearChartError(wrapper);
    const { formattedData, ohlcData } = prefetchEntry;
    applyHistoryToStockAndWrapper(wrapper, formattedData, ohlcData);
    if (wrapper.dataset.marketContext !== "portfolio") {
      if (!options?.skipInlineDraw) {
        drawChart(wrapper, formattedData, ohlcData, {
          animate: true,
          period: targetPeriod,
          interval: targetInterval,
        });
      }
      if (!options?.skipFullscreenDraw) {
        drawFullscreenChartIfActive(
          wrapper,
          formattedData,
          ohlcData,
          targetPeriod,
          targetInterval,
        );
      }
    } else {
      const pnlCanvas =
        wrapper.querySelector(".chart-canvas-pnl") ||
        (isDrawerOwnedByWrapper()
          ? document.querySelector("#stock-detail-drawer .chart-canvas-pnl")
          : null);
      if (pnlCanvas)
        drawPnLChart(pnlCanvas, formattedData, stock.avg_price, {
          animate: true,
        });
    }
    wrapper.dataset.lastRefresh = Date.now().toString();
    return;
  }

  const isPortfolioContext = wrapper.dataset.marketContext === "portfolio";
  const containerSel = isPortfolioContext
    ? ".pnl-chart-container"
    : ".chart-container:not(.pnl-chart-container)";
  const container =
    wrapper.querySelector(containerSel) ||
    (isDrawerOwnedByWrapper()
      ? document.querySelector(`#stock-detail-drawer ${containerSel}`)
      : null);
  container?.classList?.add("loading");

  const chartAbortController = new AbortController();
  wrapper._chartAbortController = chartAbortController;
  const signal = chartAbortController.signal;

  try {
    let result;
    try {
      result = await fetchStockHistoryPayload(
        stock.symbol,
        stock.market,
        targetPeriod,
        targetInterval,
        signal,
      );
    } catch (firstErr) {
      if (
        firstErr.name === "AbortError" ||
        signal.aborted ||
        wrapper.dataset.chartFetchId !== currentFetchId
      ) {
        return;
      }
      // 初回読み込み時にバックエンドがデータ未キャッシュの場合、
      // 一時的に空の履歴が返る可能性がある。短い遅延後にリトライする。
      const firstMsg = firstErr?.message ?? "";
      if (firstMsg.includes(NO_HISTORY_MSG)) {
        logger.info(
          `History empty on first attempt for ${stock.symbol}, retrying after delay...`,
        );
        clearChartError(wrapper);
        showChartError(wrapper, "データを読み込み中です...", "info");
        await new Promise((resolve) => {
          if (signal.aborted) {
            resolve();
            return;
          }
          let timerId = null;
          const onAbort = () => {
            if (timerId !== null) clearTimeout(timerId);
            signal.removeEventListener("abort", onAbort);
            resolve();
          };
          timerId = setTimeout(() => {
            signal.removeEventListener("abort", onAbort);
            resolve();
          }, 3000);
          signal.addEventListener("abort", onAbort, { once: true });
        });
        if (signal.aborted || wrapper.dataset.chartFetchId !== currentFetchId)
          return;
        // 再試行前にプレフェッチキャッシュを再チェック
        const retryPrefetch = getFreshPrefetchedHistory(
          stockKey,
          targetPeriod,
          targetInterval,
        );
        if (retryPrefetch) {
          result = retryPrefetch;
        } else {
          result = await fetchStockHistoryPayload(
            stock.symbol,
            stock.market,
            targetPeriod,
            targetInterval,
            signal,
          );
        }
      } else {
        throw firstErr;
      }
    }

    if (signal.aborted || wrapper.dataset.chartFetchId !== currentFetchId) {
      logger.debug(
        `Stale chart data fetch resolved for ${stock.symbol}, discarding.`,
      );
      return;
    }

    const { formattedData, ohlcData } = result;
    wrapper.dataset.lastRefresh = Date.now().toString();

    // プレビュー経路と同様、キャッシュ上限を強制してから書き込む
    // (TTLスイープのみに依存して上限を超えたまま滞留しないように)。
    const prefetchKey = getHistoryPrefetchKey(
      stockKey,
      targetPeriod,
      targetInterval,
    );
    _storePrefetchedHistory(prefetchKey, formattedData, ohlcData);

    clearChartError(wrapper);
    applyHistoryToStockAndWrapper(wrapper, formattedData, ohlcData);

    if (wrapper.dataset.marketContext !== "portfolio") {
      if (!options?.skipInlineDraw) {
        drawChart(wrapper, formattedData, ohlcData, {
          period: targetPeriod,
          interval: targetInterval,
        });
      }
      if (!options?.skipFullscreenDraw) {
        drawFullscreenChartIfActive(
          wrapper,
          formattedData,
          ohlcData,
          targetPeriod,
          targetInterval,
        );
      }
    } else {
      const pnlCanvas =
        wrapper.querySelector(".chart-canvas-pnl") ||
        (isDrawerOwnedByWrapper()
          ? document.querySelector("#stock-detail-drawer .chart-canvas-pnl")
          : null);
      if (pnlCanvas)
        drawPnLChart(pnlCanvas, formattedData, stock.avg_price, {
          animate: true,
        });
    }
  } catch (e) {
    if (
      e.name === "AbortError" ||
      signal.aborted ||
      wrapper.dataset.chartFetchId !== currentFetchId
    ) {
      return;
    }
    if (e.name === "TimeoutError") {
      showChartError(wrapper, e.message, "error");
      return;
    }
    logger.error("History fetch error:", e);
    const msg = e?.message ?? "";
    const isInformational =
      msg.includes("データが見つかりませんでした") ||
      msg.includes("存在しない") ||
      msg.includes(NO_HISTORY_MSG);
    showChartError(
      wrapper,
      isInformational
        ? msg
        : "通信エラーが発生しました。接続を確認してください。",
      isInformational ? "info" : "error",
    );
  } finally {
    const isCurrentFetch =
      wrapper._chartAbortController === chartAbortController;
    if (isCurrentFetch) {
      wrapper._chartAbortController = null;
    }
    // 後続のrefreshStockChartが進行中の場合はローディング表示を消さない
    // (所有権のある要求のみが状態を解除する)。
    if (isCurrentFetch || wrapper._chartAbortController === null) {
      container?.classList?.remove("loading");
    }
  }
}

function renderDetailExtras(wrapper, detailData) {
  const stockKey = wrapper?.dataset?.stockKey;
  const drawerEl =
    typeof document !== "undefined"
      ? document.getElementById("stock-detail-drawer")
      : null;
  const isDrawerActiveForWrapper =
    (typeof currentDrawerActiveWrapper !== "undefined" &&
      currentDrawerActiveWrapper === wrapper) ||
    Boolean(
      drawerEl?.classList.contains("open") &&
      stockKey &&
      drawerEl.dataset.stockKey === stockKey,
    );
  const findEl = (sel) =>
    wrapper.querySelector(sel) ||
    (isDrawerActiveForWrapper
      ? document.querySelector(`#stock-detail-drawer ${sel}`)
      : null);
  const sectorEl = findEl(".detail-sector");
  const industryEl = findEl(".detail-industry");
  const mcapEl = findEl(".detail-mcap");
  const peEl = findEl(".detail-pe");

  if (sectorEl) sectorEl.textContent = detailData.sector || "--";
  if (industryEl) industryEl.textContent = detailData.industry || "--";
  if (mcapEl) mcapEl.textContent = formatMarketCap(detailData.market_cap);
  if (peEl) {
    const peNum =
      detailData.pe_ratio !== null &&
      detailData.pe_ratio !== undefined &&
      detailData.pe_ratio !== "" &&
      typeof detailData.pe_ratio !== "boolean"
        ? Number(detailData.pe_ratio)
        : NaN;
    peEl.textContent = Number.isFinite(peNum)
      ? peNum.toLocaleString(undefined, {
          minimumFractionDigits: 1,
          maximumFractionDigits: 1,
        })
      : "--";
  }

  setDetailItemVisibility(
    wrapper,
    "sector",
    !isBlankDetailValue(detailData.sector),
  );
  setDetailItemVisibility(
    wrapper,
    "industry",
    !isBlankDetailValue(detailData.industry),
  );
  setDetailItemVisibility(
    wrapper,
    "mcap",
    !isBlankDetailValue(detailData.market_cap, "market_cap"),
  );
  setDetailItemVisibility(
    wrapper,
    "pe",
    !isBlankDetailValue(detailData.pe_ratio, "pe_ratio"),
  );
}

// #endregion Stock Chart Rendering
