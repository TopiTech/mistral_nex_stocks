/**
 * tradingview_manager.js - TradingView Widget lifecycle and rendering manager.
 *
 * Manages TradingView Ticker Tape widget and Advanced Real-Time Chart widget.
 */

(function (window) {
  "use strict";

  // Exactly ONE window-level TradingView error handler is registered at a time
  // (R9). renderAdvancedChart() creates a fresh closure per render (each
  // fullscreen open / exchange switch), and registering them all would (a)
  // leak listeners on every open/close and (b) let a stale closure's
  // doExchangeFallbackSwitch re-render the OLD symbol over the current chart.
  // The previous handler is removed before the new one is installed, and
  // clearContainer() detaches it when clearing the owning chart container.
  let activeMessageHandler = null;
  let activeMessageHandlerOwner = null;
  let activeChartWidget = null;
  let _tickerTapeGeneration = 0;
  let _chartGeneration = 0;
  const _containerClearGenerations = new Map();
  // External CDN scripts can hang without firing load/error (blocked proxy,
  // stalled TCP). Without a bound the chart/ticker stay blank forever with
  // no retry surface, so treat a hung load like a load failure.
  const TV_SCRIPT_LOAD_TIMEOUT_MS = 15000;
  const _armScriptLoadTimeout = (scriptEl, onTimeout) => {
    if (typeof setTimeout !== "function") return;
    const timerId = setTimeout(() => {
      scriptEl._loadTimeoutId = null;
      onTimeout();
    }, TV_SCRIPT_LOAD_TIMEOUT_MS);
    if (timerId && typeof timerId.unref === "function") timerId.unref();
    scriptEl._loadTimeoutId = timerId;
  };
  const _clearScriptLoadTimeout = (scriptEl) => {
    if (scriptEl && scriptEl._loadTimeoutId) {
      if (typeof clearTimeout === "function") {
        clearTimeout(scriptEl._loadTimeoutId);
      }
      scriptEl._loadTimeoutId = null;
    }
  };

  const DEFAULT_TAPE_SYMBOLS = [
    { proName: "INDEX:NKY", title: "日経225", description: "日経225" },
    { proName: "FOREXCOM:DJI", title: "ダウ平均", description: "ダウ平均" },
    { proName: "FOREXCOM:SPXUSD", title: "S&P 500", description: "S&P 500" },
    {
      proName: "FOREXCOM:NSXUSD",
      title: "ナスダック総合",
      description: "ナスダック総合",
    },
    {
      proName: "CAPITALCOM:DXY",
      title: "ドルインデックス",
      description: "ドルインデックス",
    },
    { proName: "CAPITALCOM:VIX", title: "VIX指数", description: "VIX指数" },
    {
      proName: "OTC:SFTBY",
      title: "ソフトバンクG",
      description: "ソフトバンクG",
    },
    { proName: "NYSE:MUFG", title: "三菱UFJ", description: "三菱UFJ" },
    { proName: "NYSE:SONY", title: "ソニーG", description: "ソニーG" },
    { proName: "TVC:GOLD", title: "金", description: "金" },
    { proName: "TVC:USOIL", title: "原油", description: "原油" },
    {
      proName: "FOREXCOM:JP225",
      title: "日経225先物",
      description: "日経225先物",
    },
    { proName: "FRED:DGS10", title: "米10年債", description: "米10年債" },
    { proName: "FX:USDJPY", title: "ドル円", description: "ドル円" },
    { proName: "FX:EURUSD", title: "ユーロドル", description: "ユーロドル" },
    { proName: "FX:GBPJPY", title: "ポンド円", description: "ポンド円" },
    { proName: "BITSTAMP:BTCUSD", title: "BTC/USD", description: "BTC/USD" },
    { proName: "BITFLYER:BTCJPY", title: "BTC/JPY", description: "BTC/JPY" },
    { proName: "COINBASE:BTCUSD", title: "BTCUSD.P", description: "BTCUSD.P" },
  ];

  /**
   * Resolve an internal stock symbol (e.g., 7203.T, AAPL, ^GSPC) to TradingView symbol.
   * NOTE: mirrors the backend INDEX_MAP in utils/tradingview_mapper.py. The
   * server-provided tv_symbol (SSE mode 2) is preferred; this is only a fallback
   * for non-SSE paths (/api/stocks, modes 0/1). Keep both in sync.
   * @param {string} symbol
   * @returns {string}
   */
  /**
   * Helper to resolve exchange string to TradingView prefix on client side.
   * NOTE: mirrors utils/tradingview_mapper.py resolve_exchange_prefix. Keep
   * both in sync when exchange aliases are added or changed.
   * @param {string} exchange
   * @returns {string|null}
   */
  function resolveExchangePrefixJS(exchange) {
    if (!exchange || typeof exchange !== "string") return null;
    // Strip whitespace, hyphens, underscores and commas so aliases like
    // "NEW YORK STOCK EXCHANGE, INC." normalize to the same token the
    // server-side resolve_exchange_prefix matches.
    const ex = exchange
      .trim()
      .toUpperCase()
      .replace(/[\s\-_]/g, "")
      .replace(/,/g, "");
    if (
      [
        "NYQ",
        "NYSE",
        "NYS",
        "NYE",
        "PCX",
        "ARC",
        "ARCA",
        "NYSEARCA",
        "NYSEMKT",
        "NEWYORKSTOCKEXCHANGE",
        "NEWYORKSTOCKEXCHANGEINC",
      ].includes(ex)
    )
      return "NYSE";
    if (
      [
        "NMS",
        "NGM",
        "NCM",
        "NAS",
        "NASDAQ",
        "NASDAQGS",
        "NASDAQGM",
        "NASDAQCM",
        "NASDAQSTOCKMARKET",
      ].includes(ex)
    )
      return "NASDAQ";
    if (["ASE", "AMEX", "NYSEAMERICAN"].includes(ex)) return "AMEX";
    if (["TSE", "TYO", "JPX", "TOKYO"].includes(ex)) return "TSE";
    if (["PNK", "PINK", "OTC", "OTCMKTS", "OTCBB"].includes(ex)) return "OTC";
    if (["BAT", "BATS", "CBOE"].includes(ex)) return "BATS";
    if (["IEX"].includes(ex)) return "IEX";

    if (
      ex.includes("NYSE") ||
      ex.includes("NYQ") ||
      ex.includes("ARCA") ||
      ex.includes("PCX") ||
      ex.includes("NYE")
    )
      return "NYSE";
    if (
      ex.includes("NASDAQ") ||
      ex.includes("NMS") ||
      ex.includes("NGM") ||
      ex.includes("NCM") ||
      ex.includes("NAS")
    )
      return "NASDAQ";
    if (ex.includes("AMEX") || ex.includes("AMERICAN") || ex.includes("ASE"))
      return "AMEX";
    return null;
  }

  // Pre-populated safety dictionary for known NYSE/AMEX/NASDAQ stocks to prevent incorrect NASDAQ default
  const KNOWN_US_STOCK_TV_MAP = {
    IBM: "NYSE:IBM",
    IONQ: "NYSE:IONQ",
    "BRK.A": "NYSE:BRK.A",
    "BRK.B": "NYSE:BRK.B",
    JNJ: "NYSE:JNJ",
    JPM: "NYSE:JPM",
    V: "NYSE:V",
    MA: "NYSE:MA",
    UNH: "NYSE:UNH",
    PG: "NYSE:PG",
    HD: "NYSE:HD",
    BAC: "NYSE:BAC",
    XOM: "NYSE:XOM",
    CVX: "NYSE:CVX",
    KO: "NYSE:KO",
    NKE: "NYSE:NKE",
    DIS: "NYSE:DIS",
    WMT: "NYSE:WMT",
    LLY: "NYSE:LLY",
    ORCL: "NYSE:ORCL",
    PLTR: "NASDAQ:PLTR",
    PFE: "NYSE:PFE",
    ABBV: "NYSE:ABBV",
    MRK: "NYSE:MRK",
    CRM: "NYSE:CRM",
    BABA: "NYSE:BABA",
    SONY: "NYSE:SONY",
    MUFG: "NYSE:MUFG",
    SMFG: "NYSE:SMFG",
    TM: "NYSE:TM",
    HMC: "NYSE:HMC",
    GE: "NYSE:GE",
    T: "NYSE:T",
    C: "NYSE:C",
    F: "NYSE:F",
    X: "NYSE:X",
    CAT: "NYSE:CAT",
    MMM: "NYSE:MMM",
    LMT: "NYSE:LMT",
    RTX: "NYSE:RTX",
    BA: "NYSE:BA",
    GS: "NYSE:GS",
    MS: "NYSE:MS",
    WFC: "NYSE:WFC",
    SCHW: "NYSE:SCHW",
    AMT: "NYSE:AMT",
    SPG: "NYSE:SPG",
    LOW: "NYSE:LOW",
    DE: "NYSE:DE",
    SYK: "NYSE:SYK",
    MDT: "NYSE:MDT",
    EL: "NYSE:EL",
    CL: "NYSE:CL",
    KMB: "NYSE:KMB",
    MO: "NYSE:MO",
    PM: "NYSE:PM",
    M: "NYSE:M",
    L: "NYSE:L",
    W: "NYSE:W",
    K: "NYSE:K",
    U: "NYSE:U",
    AI: "NYSE:AI",
    UBER: "NYSE:UBER",
    LYFT: "NYSE:LYFT",
    RBLX: "NYSE:RBLX",
    COIN: "NASDAQ:COIN",
    NIO: "NYSE:NIO",
    XPEV: "NYSE:XPEV",
    LI: "NASDAQ:LI",
    TSM: "NYSE:TSM",
    ASML: "NASDAQ:ASML",
    RKT: "NYSE:RKT",
    SNOW: "NYSE:SNOW",
    NET: "NYSE:NET",
    PATH: "NYSE:PATH",
    SPOT: "NYSE:SPOT",
    SQ: "NYSE:SQ",
    SHOP: "NYSE:SHOP",
    SNAP: "NYSE:SNAP",
    TWLO: "NYSE:TWLO",
    // Popular NASDAQ stocks
    AAPL: "NASDAQ:AAPL",
    NVDA: "NASDAQ:NVDA",
    MSFT: "NASDAQ:MSFT",
    AMZN: "NASDAQ:AMZN",
    META: "NASDAQ:META",
    GOOGL: "NASDAQ:GOOGL",
    GOOG: "NASDAQ:GOOG",
    TSLA: "NASDAQ:TSLA",
    AMD: "NASDAQ:AMD",
    INTC: "NASDAQ:INTC",
    QCOM: "NASDAQ:QCOM",
    AVGO: "NASDAQ:AVGO",
    TXN: "NASDAQ:TXN",
    AMAT: "NASDAQ:AMAT",
    MU: "NASDAQ:MU",
    CSCO: "NASDAQ:CSCO",
    ADBE: "NASDAQ:ADBE",
    NFLX: "NASDAQ:NFLX",
    PYPL: "NASDAQ:PYPL",
    COST: "NASDAQ:COST",
    PEP: "NASDAQ:PEP",
  };

  /**
   * Resolve symbol metadata returning { tvSymbol, exchangePrefix, isFallback }.
   * @param {string} symbol
   * @param {string} [exchange]
   * @returns {{ tvSymbol: string, exchangePrefix: string, isFallback: boolean }}
   */
  function resolveTvSymbolMetaJS(symbol, exchange) {
    if (!symbol) return { tvSymbol: "", exchangePrefix: "", isFallback: false };
    const clean = String(symbol).trim().toUpperCase();

    // 1. If symbol already has exchange prefix (e.g., NYSE:IBM, NASDAQ:AAPL)
    if (clean.includes(":")) {
      const parts = clean.split(":");
      return {
        tvSymbol: clean,
        exchangePrefix: parts[0],
        isFallback: false,
      };
    }

    // 2. Check if exchange parameter was passed
    const prefixFromEx = resolveExchangePrefixJS(exchange);
    if (prefixFromEx) {
      return {
        tvSymbol: `${prefixFromEx}:${clean}`,
        exchangePrefix: prefixFromEx,
        isFallback: false,
      };
    }

    // 3. Dynamic lookup from the global state (window.state.stocks is keyed by
    //    market: {"us": [...], "jp": [...], "idx": [...]}). (R20: replaces the dead
    //    ``window.appState`` reference which was never assigned anywhere.)
    if (window.state && window.state.stocks) {
      const match = ["us", "jp", "idx"]
        .map((m) =>
          Array.isArray(window.state.stocks[m])
            ? window.state.stocks[m].find(
                (s) => s && (s.symbol === clean || s.ticker === clean),
              )
            : undefined,
        )
        .find(Boolean);
      if (match) {
        if (match.tv_symbol && match.tv_symbol.includes(":")) {
          const pref = match.tv_symbol.split(":")[0];
          return {
            tvSymbol: match.tv_symbol,
            exchangePrefix: pref,
            isFallback: false,
          };
        }
        if (match.exchange) {
          const exPref = resolveExchangePrefixJS(match.exchange);
          if (exPref) {
            return {
              tvSymbol: `${exPref}:${clean}`,
              exchangePrefix: exPref,
              isFallback: false,
            };
          }
        }
      }
    }

    // 4. Known index mappings & overrides
    if (clean === "9984" || clean === "9984.T")
      return {
        tvSymbol: "OTC:SFTBY",
        exchangePrefix: "OTC",
        isFallback: false,
      };
    if (clean === "8306" || clean === "8306.T")
      return {
        tvSymbol: "NYSE:MUFG",
        exchangePrefix: "NYSE",
        isFallback: false,
      };
    if (clean === "6758" || clean === "6758.T")
      return {
        tvSymbol: "NYSE:SONY",
        exchangePrefix: "NYSE",
        isFallback: false,
      };
    if (clean === "^GSPC" || clean === "SPX")
      return {
        tvSymbol: "FOREXCOM:SPXUSD",
        exchangePrefix: "FOREXCOM",
        isFallback: false,
      };
    if (clean === "^IXIC" || clean === "NASDAQ")
      return {
        tvSymbol: "FOREXCOM:NSXUSD",
        exchangePrefix: "FOREXCOM",
        isFallback: false,
      };
    if (clean === "^DJI" || clean === "DJI")
      return {
        tvSymbol: "FOREXCOM:DJI",
        exchangePrefix: "FOREXCOM",
        isFallback: false,
      };
    if (clean === "^N225" || clean === "NI225")
      return {
        tvSymbol: "INDEX:NKY",
        exchangePrefix: "INDEX",
        isFallback: false,
      };
    if (clean === "^TOPX" || clean === "TOPIX")
      return {
        tvSymbol: "TSE:TOPIX",
        exchangePrefix: "TSE",
        isFallback: false,
      };
    if (clean === "DXY")
      return {
        tvSymbol: "CAPITALCOM:DXY",
        exchangePrefix: "CAPITALCOM",
        isFallback: false,
      };
    if (clean === "^VIX" || clean === "VIX")
      return {
        tvSymbol: "CAPITALCOM:VIX",
        exchangePrefix: "CAPITALCOM",
        isFallback: false,
      };
    if (clean === "GOLD")
      return {
        tvSymbol: "TVC:GOLD",
        exchangePrefix: "TVC",
        isFallback: false,
      };
    if (clean === "USOIL")
      return {
        tvSymbol: "TVC:USOIL",
        exchangePrefix: "TVC",
        isFallback: false,
      };
    if (clean === "NK2251!")
      return {
        tvSymbol: "FOREXCOM:JP225",
        exchangePrefix: "FOREXCOM",
        isFallback: false,
      };
    if (clean === "US10Y")
      return {
        tvSymbol: "FRED:DGS10",
        exchangePrefix: "FRED",
        isFallback: false,
      };
    if (clean === "USDJPY" || clean === "USDJPY=X")
      return {
        tvSymbol: "FX:USDJPY",
        exchangePrefix: "FX",
        isFallback: false,
      };
    if (clean === "EURUSD" || clean === "EURUSD=X")
      return {
        tvSymbol: "FX:EURUSD",
        exchangePrefix: "FX",
        isFallback: false,
      };
    if (clean === "GBPJPY" || clean === "GBPJPY=X")
      return {
        tvSymbol: "FX:GBPJPY",
        exchangePrefix: "FX",
        isFallback: false,
      };
    if (clean === "EURJPY" || clean === "EURJPY=X")
      return {
        tvSymbol: "FX:EURJPY",
        exchangePrefix: "FX",
        isFallback: false,
      };
    if (clean === "BTCUSD")
      return {
        tvSymbol: "BITSTAMP:BTCUSD",
        exchangePrefix: "BITSTAMP",
        isFallback: false,
      };
    if (clean === "BTCJPY")
      return {
        tvSymbol: "BITFLYER:BTCJPY",
        exchangePrefix: "BITFLYER",
        isFallback: false,
      };
    if (clean === "BTCUSD.P")
      return {
        tvSymbol: "COINBASE:BTCUSD",
        exchangePrefix: "COINBASE",
        isFallback: false,
      };
    const cryptoMatch = /^([A-Z0-9]{2,})-([A-Z]+)$/.exec(clean);
    if (cryptoMatch) {
      const cryptoExchangeByQuote = {
        USD: "COINBASE",
        EUR: "COINBASE",
        GBP: "COINBASE",
        USDC: "COINBASE",
        JPY: "BITFLYER",
        USDT: "BINANCE",
        BTC: "BINANCE",
        ETH: "BINANCE",
      };
      const cryptoPrefix = cryptoExchangeByQuote[cryptoMatch[2]];
      if (cryptoPrefix) {
        return {
          tvSymbol: `${cryptoPrefix}:${cryptoMatch[1]}${cryptoMatch[2]}`,
          exchangePrefix: cryptoPrefix,
          isFallback: false,
        };
      }
    }
    if (clean.endsWith(".T"))
      return {
        tvSymbol: `TSE:${clean.slice(0, -2)}`,
        exchangePrefix: "TSE",
        isFallback: false,
      };
    if (/^\d{3}[0-9A-Z]$/.test(clean))
      return {
        tvSymbol: `TSE:${clean}`,
        exchangePrefix: "TSE",
        isFallback: false,
      };
    if (clean.startsWith("^"))
      return {
        tvSymbol: `INDEX:${clean.slice(1)}`,
        exchangePrefix: "INDEX",
        isFallback: false,
      };

    // 5. Known US stock dictionary lookup
    if (KNOWN_US_STOCK_TV_MAP[clean]) {
      const tvSym = KNOWN_US_STOCK_TV_MAP[clean];
      return {
        tvSymbol: tvSym,
        exchangePrefix: tvSym.split(":")[0],
        isFallback: false,
      };
    }

    // 6. Symbol heuristics (dot/dash class shares or 1-2 character tickers default to NYSE)
    // ヒューリスティック推定は的中保証がないため isFallback: true を返す
    // (自動リカバリの発動条件)。誤推定例: ON(ナスダック)→ NYSE:ON。
    // キャッシュにも書き込まず(確定値のみキャッシュ)、毎回フラグ付きで解決する。
    if (
      !clean.startsWith("^") &&
      !clean.endsWith(".T") &&
      !clean.includes(":")
    ) {
      if (clean.includes(".") || clean.includes("-")) {
        return {
          tvSymbol: `NYSE:${clean}`,
          exchangePrefix: "NYSE",
          isFallback: true,
        };
      }
      if (clean.length <= 2 && /^[A-Z]+$/.test(clean)) {
        return {
          tvSymbol: `NYSE:${clean}`,
          exchangePrefix: "NYSE",
          isFallback: true,
        };
      }
    }

    // Standard US stock symbol default fallback
    return {
      tvSymbol: `NASDAQ:${clean}`,
      exchangePrefix: "NASDAQ",
      isFallback: true,
    };
  }

  /**
   * Resolve an internal symbol to a TradingView formatted symbol (e.g. TSE:7203, NYSE:IBM, NASDAQ:AAPL).
   * @param {string} symbol
   * @param {string} [exchange]
   * @returns {string}
   */
  function mapTickerToTvSymbol(symbol, exchange) {
    const meta = resolveTvSymbolMetaJS(symbol, exchange);
    return meta.tvSymbol;
  }

  const TradingViewManager = {
    hasSwitched: false,
    currentSymbol: null,
    fallbackState: new Map(),
    mapTickerToTvSymbol,
    /**
     * Reset the fallback flag for a specific symbol or globally.
     * Ensures fallback state does not persist across symbol switches.
     * @param {string} [symbol] - Optional symbol to reset fallback for
     */
    resetFallbackFlag(symbol) {
      this.hasSwitched = false;
      if (symbol) {
        const clean = String(symbol).trim().toUpperCase();
        const base = clean.includes(":") ? clean.split(":")[1] : clean;
        this.fallbackState.delete(clean);
        this.fallbackState.delete(base);
      } else {
        this.fallbackState.clear();
      }
    },

    /**
     * Synchronize manual or automatic US exchange overrides across the client map,
     * global stock state, and any mounted card wrappers so reopening fullscreen
     * preserves the selected exchange.
     * @param {string} baseTicker
     * @param {string} newSymbol
     * @param {string} exchangePrefix
     */
    _syncStockExchangeState(baseTicker, newSymbol, exchangePrefix) {
      KNOWN_US_STOCK_TV_MAP[baseTicker] = newSymbol;
      if (window.state && window.state.stocks) {
        const markets = ["us", "jp", "idx"];
        for (const m of markets) {
          const list = window.state.stocks[m];
          if (!Array.isArray(list)) continue;
          const st = list.find(
            (s) => s && (s.symbol === baseTicker || s.ticker === baseTicker),
          );
          if (st) {
            st.tv_symbol = newSymbol;
            st.exchange = exchangePrefix;
            break;
          }
        }
      }
      if (typeof document !== "undefined" && document.querySelectorAll) {
        document.querySelectorAll(".stock-wrapper").forEach((wrapper) => {
          const sd = wrapper && wrapper.__stockData;
          if (sd && (sd.symbol === baseTicker || sd.ticker === baseTicker)) {
            sd.tv_symbol = newSymbol;
            sd.exchange = exchangePrefix;
          }
        });
      }
    },

    /**
     * Check if a symbol or current chart is in fallback state.
     * @param {string} [symbol]
     * @returns {boolean}
     */
    isFallbackActive(symbol) {
      if (symbol) {
        const clean = String(symbol).trim().toUpperCase();
        const base = clean.includes(":") ? clean.split(":")[1] : clean;
        return (
          this.fallbackState.get(clean) === true ||
          this.fallbackState.get(base) === true
        );
      }
      return this.hasSwitched;
    },

    /**
     * Load a new symbol into the TradingView chart, resetting the fallback flag
     * and fallback state so each symbol can independently attempt rendering.
     * Supports both loadSymbol(symbol, exchange, options) and
     * loadSymbol(containerId, symbol, exchange, options).
     *
     * @param {string} containerOrSymbol - Container ID or ticker symbol
     * @param {string} [tickerOrContainer] - Ticker symbol or container ID
     * @param {string} [exchange] - Exchange name
     * @param {object} [options] - Additional render options
     */
    loadSymbol(containerOrSymbol, tickerOrContainer, exchange, options = {}) {
      let targetContainer = "tradingview-chart-container";
      let targetTicker;
      let targetExchange = exchange;
      let targetOptions = options;

      const looksLikeContainerId = (value) => {
        if (typeof value !== "string") return false;
        if (value.toLowerCase().includes("container")) return true;
        const el = document.getElementById(value);
        return Boolean(
          el && (el.id === value || typeof el.tagName === "string"),
        );
      };

      const hasSecondStringArg =
        typeof tickerOrContainer === "string" &&
        tickerOrContainer.trim().length > 0;

      if (hasSecondStringArg && looksLikeContainerId(containerOrSymbol)) {
        targetContainer = containerOrSymbol;
        targetTicker = tickerOrContainer;
        if (typeof exchange === "object" && exchange !== null) {
          targetExchange = undefined;
          targetOptions = exchange;
        }
      } else if (
        hasSecondStringArg &&
        looksLikeContainerId(tickerOrContainer) &&
        !(typeof exchange === "string" && exchange.trim().length > 0)
      ) {
        targetTicker = containerOrSymbol;
        targetContainer = tickerOrContainer;
        if (typeof exchange === "object" && exchange !== null) {
          targetExchange = undefined;
          targetOptions = exchange;
        }
      } else if (
        typeof tickerOrContainer === "object" &&
        tickerOrContainer !== null
      ) {
        targetTicker = containerOrSymbol;
        targetExchange = undefined;
        targetOptions = tickerOrContainer;
      } else {
        targetTicker = containerOrSymbol;
        if (typeof tickerOrContainer === "string") {
          targetExchange = tickerOrContainer;
        }
        if (typeof exchange === "object" && exchange !== null) {
          targetOptions = exchange;
        }
      }

      this.resetFallbackFlag(targetTicker);
      this.currentSymbol = String(targetTicker).trim().toUpperCase();

      return this.renderAdvancedChart(
        targetContainer,
        targetTicker,
        targetExchange,
        targetOptions,
      );
    },

    /**
     * Clear container element safely.
     * @param {string|HTMLElement} container
     */
    clearContainer(container) {
      const el =
        typeof container === "string"
          ? document.getElementById(container)
          : container;
      const isChartContainer = Boolean(
        el &&
        (el === activeMessageHandlerOwner ||
          (typeof el.id === "string" && el.id.includes("chart"))),
      );
      if (isChartContainer) {
        // チャート用コンテナのクリア時に進行中の非同期ウィジェット生成も無効化する。
        _chartGeneration++;
        const clearedContainerId =
          typeof container === "string" ? container : el?.id || "";
        if (clearedContainerId) {
          _containerClearGenerations.set(
            clearedContainerId,
            (_containerClearGenerations.get(clearedContainerId) || 0) + 1,
          );
        }
        if (
          activeChartWidget &&
          typeof activeChartWidget.remove === "function"
        ) {
          try {
            activeChartWidget.remove();
          } catch (_widgetErr) {
            // ignore teardown error on detached widget
          }
        }
        activeChartWidget = null;
      } else {
        _tickerTapeGeneration++;
      }
      // メッセージハンドラは「チャート用コンテナ」の所有物。テープ用
      // コンテナのクリアではチャートのハンドラを解除しない(所有コンテナと
      // 一致する場合、または所有者が不明な場合のみ解除する)。
      if (
        activeMessageHandler &&
        (!activeMessageHandlerOwner ||
          activeMessageHandlerOwner === el ||
          activeMessageHandlerOwner.isConnected === false)
      ) {
        window.removeEventListener("message", activeMessageHandler);
        activeMessageHandler = null;
        activeMessageHandlerOwner = null;
        this.hasSwitched = false;
      }
      if (el) {
        el.replaceChildren();
      }
    },

    /**
     * Render or refresh TradingView Ticker Tape widget.
     * @param {string} containerId
     * @param {Array<{proName: string, title?: string}>} [customSymbols]
     */
    initTickerTape(containerId, customSymbols) {
      const container = document.getElementById(containerId);
      if (!container) return;

      this.clearContainer(container);
      const currentGen = _tickerTapeGeneration;

      const symbolsToUse =
        customSymbols && customSymbols.length > 0
          ? customSymbols
          : DEFAULT_TAPE_SYMBOLS;

      const widgetContainer = document.createElement("div");
      widgetContainer.className = "tradingview-widget-container";
      widgetContainer.style.width = "100%";
      widgetContainer.style.height = "48px";

      const widgetInner = document.createElement("div");
      widgetInner.className = "tradingview-widget-container__widget";
      widgetContainer.appendChild(widgetInner);

      const isDark = !document.body.classList.contains("light-mode");
      const config = {
        symbols: symbolsToUse,
        showSymbolLogo: true,
        isTransparent: true,
        displayMode: "adaptive",
        colorTheme: isDark ? "dark" : "light",
        locale: "ja",
      };

      const script = document.createElement("script");
      script.type = "text/javascript";
      script.src =
        "https://s3.tradingview.com/external-embedding/embed-widget-ticker-tape.js";
      script.async = true;
      // インラインスクリプトとして埋め込むため、JSON.stringifyの出力に
      // `</script>` 等のHTML断片が含まれるとHTMLパーサでタグが閉じられ
      // XSSになる。`<`/`>`/`&`をJSONエスケープ表記に置換して無害化する
      // (JSONパーサは \u003c 等を正しくデコードする)。
      script.text = JSON.stringify(config)
        .replace(/</g, "\\u003c")
        .replace(/>/g, "\\u003e")
        .replace(/&/g, "\\u0026");

      const nonce = document.querySelector("script[nonce]")?.nonce || "";
      if (nonce) {
        script.nonce = nonce;
      }

      script.onload = () => {
        _clearScriptLoadTimeout(script);
      };
      script.onerror = () => {
        _clearScriptLoadTimeout(script);
        if (currentGen !== _tickerTapeGeneration) return;
        this.clearContainer(container);
        container.classList.remove("active");
      };
      _armScriptLoadTimeout(script, () => {
        if (currentGen !== _tickerTapeGeneration) return;
        if (script.isConnected === false) return;
        script.onerror();
      });

      widgetContainer.appendChild(script);
      if (currentGen === _tickerTapeGeneration && container.isConnected) {
        container.appendChild(widgetContainer);
      }
    },

    /**
     * Render TradingView Advanced Real-Time Chart inside target container
     * with automatic NASDAQ -> NYSE fallback error recovery.
     * @param {string} containerId
     * @param {string} ticker
     * @param {string} [exchange]
     * @param {object} [options]
     */
    renderAdvancedChart(containerId, ticker, exchange, options = {}) {
      const container = document.getElementById(containerId);
      if (!container) return;
      this.clearContainer(container);
      // チャート描画毎に世代を進める。tv.js読み込み待ちの閉包が古い
      // シンボルでマウントしないよう、完了時に世代を照合する(R9相当)。
      const chartGen = ++_chartGeneration;

      const rawTicker = String(ticker ?? "");
      const baseTicker = rawTicker.includes(":")
        ? (rawTicker.split(":")[1] ?? "").trim().toUpperCase()
        : rawTicker.trim().toUpperCase();

      // Reset fallback flag for new symbol loads (unless this is an internal autoFallback re-render)
      if (!options.autoFallback) {
        this.resetFallbackFlag(baseTicker);
        this.currentSymbol = baseTicker;
      }

      const meta = resolveTvSymbolMetaJS(ticker, exchange);
      let currentTvSymbol = options.forceTvSymbol || meta.tvSymbol;
      const isDark = !document.body.classList.contains("light-mode");

      // Build Top Exchange Control / Notification Bar for full-screen modal
      const controlBar = document.createElement("div");
      controlBar.className = "tv-chart-control-bar";
      controlBar.style.display = "flex";
      controlBar.style.justifyContent = "space-between";
      controlBar.style.alignItems = "center";
      controlBar.style.padding = "6px 12px";
      controlBar.style.fontSize = "12px";
      controlBar.style.background = isDark ? "#131722" : "#e0e3eb";
      controlBar.style.color = isDark ? "#d1d4dc" : "#131722";
      controlBar.style.borderBottom = `1px solid ${isDark ? "#2a2e39" : "#cccccc"}`;

      const statusSpan = document.createElement("span");
      statusSpan.className = "tv-exchange-status";
      statusSpan.setAttribute("role", "status");

      const currentPrefix = currentTvSymbol.includes(":")
        ? currentTvSymbol.split(":")[0]
        : "NASDAQ";
      if (options.autoFallback) {
        // 自動リカバリのみ警告を出す(手動の取引所切替では出さない)。
        const fromExchange = options.autoFallbackFrom || "NASDAQ";
        statusSpan.textContent = `⚠️ ${fromExchange}でシンボルが見つからないため${currentPrefix}に自動切り替えしました`;
        statusSpan.style.color = "#f0a500";
      } else if (meta.isFallback && currentPrefix !== "TSE") {
        statusSpan.textContent = `市場: ${currentPrefix} (自動判定フォールバック)`;
      } else {
        statusSpan.textContent = `市場: ${currentPrefix}`;
      }

      const switchBtnGroup = document.createElement("div");
      switchBtnGroup.style.display = "flex";
      switchBtnGroup.style.gap = "6px";

      const createExchangeBtn = (exName) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = exName;
        btn.style.padding = "2px 8px";
        btn.style.fontSize = "11px";
        btn.style.borderRadius = "4px";
        btn.style.cursor = "pointer";
        btn.style.border = "none";
        const isActive = currentPrefix === exName;
        btn.setAttribute("aria-pressed", String(isActive));
        btn.style.background = isActive
          ? "#2962ff"
          : isDark
            ? "#2a2e39"
            : "#d1d4dc";
        btn.style.color = isActive ? "#ffffff" : isDark ? "#d1d4dc" : "#131722";
        btn.onclick = () => {
          const newTvSym = `${exName}:${baseTicker}`;
          this._syncStockExchangeState(baseTicker, newTvSym, exName);
          this.resetFallbackFlag(baseTicker);
          this.renderAdvancedChart(containerId, baseTicker, exName, {
            forceTvSymbol: newTvSym,
          });
        };
        return btn;
      };

      // Only show US exchange switches for US equities (exclude JP, indices, FX, crypto, bonds, commodities)
      const normalizedPrefix = String(currentPrefix || "").toUpperCase();
      const usSwitchablePrefixes = new Set([
        "NASDAQ",
        "NYSE",
        "AMEX",
        "NYSEARCA",
        "BATS",
        "IEX",
        "OTC",
      ]);
      if (
        !baseTicker.endsWith(".T") &&
        !baseTicker.startsWith("^") &&
        !baseTicker.endsWith("=X") &&
        !baseTicker.endsWith("=F") &&
        (!currentTvSymbol.includes(":") ||
          usSwitchablePrefixes.has(normalizedPrefix))
      ) {
        switchBtnGroup.appendChild(createExchangeBtn("NASDAQ"));
        switchBtnGroup.appendChild(createExchangeBtn("NYSE"));
        switchBtnGroup.appendChild(createExchangeBtn("AMEX"));
      }

      controlBar.appendChild(statusSpan);
      controlBar.appendChild(switchBtnGroup);
      container.appendChild(controlBar);

      const chartInnerContainer = document.createElement("div");
      const innerId = `${containerId}-inner`;
      chartInnerContainer.id = innerId;
      chartInnerContainer.style.width = "100%";
      // Height is delegated to flex layout (`.tradingview-chart-container` is a
      // column flex container): the control bar reserves its own height and
      // this widget div flexes to fill the remainder. Setting an explicit
      // height here would either override the bar reservation or overflow on
      // short viewports and be clipped by the modal body.
      chartInnerContainer.style.flex = "1";
      container.appendChild(chartInnerContainer);

      let hasSwitched = false;
      const doExchangeFallbackSwitch = (reason) => {
        if (hasSwitched) return;
        hasSwitched = true;
        this.hasSwitched = true;
        this.fallbackState.set(baseTicker, true);
        // 現在のプレフィックスから見て自動リカバリ先を決める
        // (NYSE推定の誤り → NASDAQ へ、それ以外 → NYSE へ)。
        const targetPrefix = currentPrefix === "NYSE" ? "NASDAQ" : "NYSE";
        const newSymbol = `${targetPrefix}:${baseTicker}`;
        console.warn(
          `TradingView symbol fallback triggered for ${baseTicker} (${reason}). Switching to ${newSymbol}`,
        );

        // Register in client-side map and sync tracked stock state / card wrappers
        this._syncStockExchangeState(baseTicker, newSymbol, targetPrefix);

        // Re-render with the fallback exchange forced
        this.renderAdvancedChart(containerId, baseTicker, targetPrefix, {
          forceTvSymbol: newSymbol,
          autoFallback: true,
          autoFallbackFrom: currentPrefix,
        });
      };

      // Listen to TradingView postMessage events for symbol error detection.
      // Swap in the new handler and detach the previous one so only a single
      // window-level listener exists at any time (R9).
      const messageHandler = (event) => {
        try {
          // The handler lives on window while its closure owns the chart
          // container. If that container was removed from the DOM without a
          // clearContainer() call (e.g. markup swap), detach instead of
          // keeping a dead listener alive for the rest of the page lifetime.
          if (!container || container.isConnected === false) {
            window.removeEventListener("message", messageHandler);
            if (activeMessageHandler === messageHandler) {
              activeMessageHandler = null;
              activeMessageHandlerOwner = null;
            }
            return;
          }
          const trustedOrigins = new Set([
            "https://www.tradingview.com",
            "https://s.tradingview.com",
            "https://www.tradingview-widget.com",
          ]);
          if (!trustedOrigins.has(event.origin)) return;
          const widgetFrame = container?.querySelector("iframe");
          if (
            !widgetFrame?.contentWindow ||
            event.source !== widgetFrame.contentWindow
          ) {
            return;
          }
          if (!event.data) return;
          const dataStr =
            typeof event.data === "string"
              ? event.data
              : JSON.stringify(event.data);
          // 自動リカバリ後の再レンダー(autoFallback)では再度の自動切替を
          // 許さない(NASDAQ⇄NYSE の無限ピングポングを防ぐ)。
          if (
            (meta.isFallback || options.forceTvSymbol) &&
            !options.autoFallback
          ) {
            if (
              dataStr.includes("invalid-symbol") ||
              dataStr.includes("quote-error") ||
              dataStr.includes("symbol_not_found") ||
              dataStr.includes("symbol_error") ||
              dataStr.includes("Invalid symbol") ||
              dataStr.includes("Symbol not found")
            ) {
              window.removeEventListener("message", messageHandler);
              if (activeMessageHandler === messageHandler) {
                activeMessageHandler = null;
                activeMessageHandlerOwner = null;
              }
              doExchangeFallbackSwitch("postMessage error event");
            }
          }
        } catch (_err) {
          // ignore postMessage parse errors
        }
      };

      if (activeMessageHandler) {
        window.removeEventListener("message", activeMessageHandler);
      }
      activeMessageHandler = messageHandler;
      activeMessageHandlerOwner = container;
      window.addEventListener("message", messageHandler);

      const mountWidget = () => {
        // 世代が変わっていたら(より新しいrenderAdvancedChartが呼ばれた)、
        // 古い閉包はマウントしない。重複ウィジェット/旧シンボル描画を防ぐ。
        if (chartGen !== _chartGeneration) return;
        if (!container.isConnected || !document.getElementById(innerId)) {
          // No widget will ever mount for this render, so its message
          // listener must not outlive the aborted mount.
          if (activeMessageHandler === messageHandler) {
            window.removeEventListener("message", messageHandler);
            activeMessageHandler = null;
            activeMessageHandlerOwner = null;
          }
          return;
        }
        if (window.TradingView && window.TradingView.widget) {
          try {
            if (
              activeChartWidget &&
              typeof activeChartWidget.remove === "function"
            ) {
              try {
                activeChartWidget.remove();
              } catch (_widgetErr) {
                // ignore stale widget cleanup errors
              }
            }
            activeChartWidget = new window.TradingView.widget({
              container_id: innerId,
              symbol: currentTvSymbol,
              interval: "D",
              timezone: "Asia/Tokyo",
              theme: isDark ? "dark" : "light",
              style: "1",
              locale: "ja",
              toolbar_bg: isDark ? "#1e222d" : "#f1f3f6",
              enable_publishing: false,
              allow_symbol_change: true,
              save_image: false,
              autosize: true,
              hide_side_toolbar: false,
            });
          } catch (e) {
            console.error("TradingView Advanced Chart render error:", e);
            if (meta.isFallback && !options.autoFallback) {
              doExchangeFallbackSwitch("widget constructor exception");
            }
          }
        }
      };

      if (window.TradingView && window.TradingView.widget) {
        mountWidget();
      } else {
        let tvScript = document.getElementById("tv-script-js");
        if (
          tvScript &&
          (tvScript.dataset?.loadFailed === "true" ||
            tvScript.dataset?.loaded === "true")
        ) {
          // Failed or already finished loading without exposing
          // TradingView.widget — remove the stale tag so we recreate a fresh
          // <script> instead of attaching a load listener that will never fire.
          _clearScriptLoadTimeout(tvScript);
          tvScript.remove();
          tvScript = null;
        }
        const clearGenAtStart =
          _containerClearGenerations.get(containerId) || 0;
        const pendingTarget = {
          clearGen: clearGenAtStart,
          containerId,
          container,
        };
        const registerErrorTarget = (scriptEl) => {
          if (!scriptEl) return;
          if (!scriptEl._pendingErrorTargets) {
            scriptEl._pendingErrorTargets = new Map();
          }
          scriptEl._pendingErrorTargets.set(containerId, pendingTarget);
        };
        const handleLoaded = (scriptEl) => {
          if (scriptEl?.dataset) {
            scriptEl.dataset.loaded = "true";
          }
          if (window.TradingView && window.TradingView.widget) {
            mountWidget();
          } else if (typeof scriptEl?.onerror === "function") {
            scriptEl.onerror();
          }
        };
        if (!tvScript) {
          tvScript = document.createElement("script");
          tvScript.id = "tv-script-js";
          tvScript.src = "https://s3.tradingview.com/tv.js";
          tvScript.async = true;
          const nonce = document.querySelector("script[nonce]")?.nonce || "";
          if (nonce) tvScript.nonce = nonce;
          tvScript.onload = () => {
            _clearScriptLoadTimeout(tvScript);
            handleLoaded(tvScript);
          };
          registerErrorTarget(tvScript);
          // (L15, 2026-11-07 review) a failed CDN load left a dead script
          // element in the DOM forever: every retry re-attached a `load`
          // listener to an element that can never fire, so the fullscreen
          // chart silently stayed blank. Surface the failure and remove the
          // element so the next renderAdvancedChart creates a fresh one.
          tvScript.onerror = () => {
            _clearScriptLoadTimeout(tvScript);
            console.error("TradingView: Failed to load the tv.js script");
            if (tvScript.dataset) {
              tvScript.dataset.loadFailed = "true";
            }
            const stale = document.getElementById("tv-script-js");
            if (stale) {
              if (stale.dataset) {
                stale.dataset.loadFailed = "true";
              }
              stale.remove();
            } else if (tvScript.parentNode) {
              tvScript.remove();
            }
            const targets = tvScript._pendingErrorTargets
              ? Array.from(tvScript._pendingErrorTargets.values())
              : [pendingTarget];
            for (const target of targets) {
              const curClearGen =
                _containerClearGenerations.get(target.containerId) || 0;
              if (
                target.clearGen !== curClearGen ||
                target.container?.isConnected === false
              ) {
                continue;
              }
              // A failed tv.js load means no tradingview iframe will exist in
              // this container; drop the render's window message listener.
              if (
                activeMessageHandler &&
                activeMessageHandlerOwner === target.container
              ) {
                window.removeEventListener("message", activeMessageHandler);
                activeMessageHandler = null;
                activeMessageHandlerOwner = null;
              }
              const chartHost =
                document.getElementById(target.containerId) ||
                target.container ||
                document.getElementById("tradingview-chart-container");
              if (chartHost) {
                const innerEl = document.getElementById(
                  `${target.containerId}-inner`,
                );
                if (innerEl) innerEl.style.display = "none";
                if (!chartHost.querySelector(".tv-load-error")) {
                  const msg = document.createElement("div");
                  msg.className = "tv-load-error";
                  msg.setAttribute("role", "alert");
                  msg.textContent =
                    "チャートの読み込みに失敗しました。再試行してください。";
                  chartHost.appendChild(msg);
                }
              }
            }
          };
          _armScriptLoadTimeout(tvScript, () => {
            if (tvScript.dataset?.loaded === "true") return;
            if (window.TradingView && window.TradingView.widget) return;
            if (typeof tvScript.onerror === "function") tvScript.onerror();
          });
          document.head.appendChild(tvScript);
        } else if (tvScript.dataset?.loadFailed !== "true") {
          // 読み込み中スクリプトへの古い待ち閉包を除去してから積む
          // (同一要素に複数のloadリスナーが溜まるのを防ぐ)。
          if (tvScript._pendingMountHandler) {
            tvScript.removeEventListener("load", tvScript._pendingMountHandler);
          }
          const onPendingLoad = () => handleLoaded(tvScript);
          tvScript._pendingMountHandler = onPendingLoad;
          registerErrorTarget(tvScript);
          tvScript.addEventListener("load", onPendingLoad);
        }
      }
    },
  };

  window.TradingViewManager = TradingViewManager;
})(window);
