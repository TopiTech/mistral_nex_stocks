/**
 * orbit-state.js - State management for Market Observatory.
 *
 * Implements a reactive, encapsulated state store with subscription support
 * and History API synchronization.
 */

(function (global) {
  "use strict";

  class ObservatoryState {
    constructor() {
      // Parse URL parameters if present
      const urlParams = new URLSearchParams(window.location.search);
      const initialSymbol = urlParams.get("symbol")
        ? urlParams.get("symbol").trim().toUpperCase()
        : "";
      const rawMarketParam = (urlParams.get("market") || "")
        .trim()
        .toLowerCase();
      let initialMarket = rawMarketParam;
      if (!initialMarket && initialSymbol) {
        const inferred =
          typeof global.ObservatoryDataAdapter?.inferMarketFromSymbol ===
          "function"
            ? global.ObservatoryDataAdapter.inferMarketFromSymbol(initialSymbol)
            : /\.T$/i.test(initialSymbol) ||
                /^[0-9][A-Z0-9]{3}$/i.test(initialSymbol)
              ? "jp"
              : initialSymbol.startsWith("^") || initialSymbol.includes("=X")
                ? "idx"
                : "us";
        initialMarket = inferred === "idx" ? "all" : inferred;
      }
      if (!initialMarket) {
        initialMarket = "us";
      }

      // Check prefers-reduced-motion
      const prefersReduced =
        window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      let storedReduced = null;
      try {
        storedReduced = localStorage.getItem("mns_observatory_reduced_motion");
      } catch (_e) {
        // Storage can be unavailable in restricted browser contexts.
      }

      this.data = {
        market: ["us", "jp", "all"].includes(initialMarket)
          ? initialMarket
          : "us",
        stocks: new Map(),
        stockList: [],
        selectedSymbol: initialSymbol,
        hoveredSymbol: null,
        draggedSymbol: null,
        dragPos: null,
        isOverCenterDrop: false,
        timeCursor: 0, // 0 = latest/live, positive integer = historical steps back
        timeGranularity: "3mo", // 1d, 5d, 1mo, 3mo, 1y
        isConnectMode: false,
        connectedSymbols: [], // Max 3 symbols
        aiDiveOpen: false,
        aiDiveSymbol: null,
        aiAnalysisStatus: "idle", // idle, loading, complete, error, cancelled
        aiAnalysisResult: null,
        aiComparisonStatus: "idle",
        aiComparisonResult: null,
        reducedMotion:
          storedReduced !== null ? storedReduced === "true" : prefersReduced,
        paused: false,
        loading: true,
        error: null,
        historyMap: new Map(), // symbol:granularity -> normalized history array
        activeHistory: [],
      };

      this._listeners = new Set();
    }

    get state() {
      return this.data;
    }

    subscribe(listener) {
      if (typeof listener === "function") {
        this._listeners.add(listener);
      }
      return () => {
        this._listeners.delete(listener);
      };
    }

    notify(key, value) {
      for (const listener of this._listeners) {
        try {
          listener(key, value, this.data);
        } catch (e) {
          console.error("[ObservatoryState] Listener error:", e);
        }
      }
    }

    set(patch) {
      let changed = false;
      for (const [k, v] of Object.entries(patch)) {
        if (this.data[k] !== v) {
          this.data[k] = v;
          changed = true;
          this.notify(k, v);
        }
      }
      if (
        changed &&
        (patch.selectedSymbol !== undefined || patch.market !== undefined)
      ) {
        this.syncUrl();
      }
    }

    setStocks(stockList) {
      const map = new Map();
      const validList = [];
      for (const s of stockList) {
        if (s && s.symbol) {
          map.set(s.symbol, s);
          validList.push(s);
        }
      }
      const previousSelectedSymbol = this.data.selectedSymbol;
      this.data.stocks = map;
      this.data.stockList = validList;

      const prevConnected = this.data.connectedSymbols || [];
      const filteredConnected = prevConnected.filter((sym) => map.has(sym));
      const connectedChanged =
        filteredConnected.length !== prevConnected.length;
      if (connectedChanged) {
        this.data.connectedSymbols = filteredConnected;
      }

      // If no selected symbol or selected symbol not in list, pick the first or top stock
      if (!this.data.selectedSymbol || !map.has(this.data.selectedSymbol)) {
        if (validList.length > 0) {
          this.data.selectedSymbol = validList[0].symbol;
          // 参照銘柄が入れ替わったので、前の銘柄用に計算された timeCursor を
          // 引き継がない(setSelectedSymbol と同じ不変条件。放置すると
          // 新銘柄の履歴に無関係なカーソル位置が適用される)。
          if (this.data.timeCursor !== 0) {
            this.data.timeCursor = 0;
            this.notify("timeCursor", 0);
          }
        }
      }

      this.notify("stocks", validList);
      if (connectedChanged) {
        this.notify("connectedSymbols", filteredConnected);
      }
      // 変更通知の契約: selectedSymbol は実際に変わったときだけ通知する。
      // 毎分の市場データ更新でも無条件に通知していたため、購読側の
      // TemporalController がタイムラプス再生を停止し、履歴の再適用を
      // 繰り返していた(同じ銘柄のまま操作が中断される)。
      if (this.data.selectedSymbol !== previousSelectedSymbol) {
        this.notify("selectedSymbol", this.data.selectedSymbol);
      }
      // SCRUB 中(timeCursor > 0)は stocks 通知が中央カードを
      // live 値で描き換えるため、最後にカーソル状態を再通知して時系列
      // コントローラーに歴史値の再適用を行うさせる(FE-exp-4)。
      if (this.data.timeCursor > 0) {
        this.notify("timeCursor", this.data.timeCursor);
      }
      this.syncUrl();
    }

    setSelectedSymbol(symbol) {
      if (!symbol) return;
      const clean = String(symbol).trim().toUpperCase();
      if (this.data.selectedSymbol === clean) return;

      const prevCursor = this.data.timeCursor;
      this.data.selectedSymbol = clean;
      this.data.timeCursor = 0; // Reset time cursor to latest on symbol change
      if (prevCursor !== 0) {
        this.notify("timeCursor", 0);
      }
      this.notify("selectedSymbol", clean);
      this.syncUrl();
    }

    setHoveredSymbol(symbol) {
      const clean = symbol ? String(symbol).trim().toUpperCase() : null;
      if (this.data.hoveredSymbol === clean) return;
      this.data.hoveredSymbol = clean;
      this.notify("hoveredSymbol", clean);
    }

    setDraggedSymbol(symbol, pos, isOverCenter = false) {
      this.data.draggedSymbol = symbol;
      this.data.dragPos = pos;
      this.data.isOverCenterDrop = isOverCenter;
      this.notify("draggedSymbol", symbol);
      this.notify("dragPos", pos);
      this.notify("isOverCenterDrop", isOverCenter);
    }

    setTimeCursor(cursor) {
      const num = Number(cursor);
      const clamped = Number.isFinite(num) ? Math.max(num, 0) : 0;
      if (this.data.timeCursor === clamped) return;
      this.data.timeCursor = clamped;
      this.notify("timeCursor", clamped);
    }

    setTimeGranularity(granularity) {
      const valid = ["1d", "5d", "1mo", "3mo", "1y"];
      if (!valid.includes(granularity)) return;
      if (this.data.timeGranularity === granularity) return;
      const prevCursor = this.data.timeCursor;
      this.data.timeGranularity = granularity;
      this.data.timeCursor = 0;
      this.notify("timeGranularity", granularity);
      if (prevCursor !== 0) {
        this.notify("timeCursor", 0);
      }
    }

    toggleConnectMode(forceState) {
      const next =
        typeof forceState === "boolean" ? forceState : !this.data.isConnectMode;
      this.data.isConnectMode = next;
      if (!next) {
        this.data.connectedSymbols = [];
        this.data.aiComparisonStatus = "idle";
        this.data.aiComparisonResult = null;
      }
      this.notify("isConnectMode", next);
      this.notify("connectedSymbols", this.data.connectedSymbols);
    }

    toggleConnectedSymbol(symbol) {
      if (!symbol) return;
      const clean = String(symbol).trim().toUpperCase();
      const current = [...this.data.connectedSymbols];
      const idx = current.indexOf(clean);

      if (idx >= 0) {
        current.splice(idx, 1);
      } else {
        if (current.length >= 3) {
          current.shift(); // Keep max 3
        }
        current.push(clean);
      }

      this.data.connectedSymbols = current;
      this.data.aiComparisonStatus = "idle";
      this.data.aiComparisonResult = null;
      this.notify("connectedSymbols", current);
    }

    clearConnectedSymbols() {
      this.data.connectedSymbols = [];
      this.data.aiComparisonStatus = "idle";
      this.data.aiComparisonResult = null;
      this.notify("connectedSymbols", []);
    }

    openAiDive(symbol) {
      const targetSymbol = symbol
        ? String(symbol).trim().toUpperCase()
        : this.data.selectedSymbol;
      if (!targetSymbol) return;
      this.data.aiDiveOpen = true;
      this.data.aiDiveSymbol = targetSymbol;
      this.data.aiAnalysisStatus = "idle";
      this.data.aiAnalysisResult = null;
      this.notify("aiDiveOpen", true);
      this.notify("aiDiveSymbol", targetSymbol);
    }

    closeAiDive() {
      this.data.aiDiveOpen = false;
      this.data.aiDiveSymbol = null;
      this.data.aiAnalysisStatus = "idle";
      this.notify("aiDiveOpen", false);
      this.notify("aiDiveSymbol", null);
    }

    togglePause(force) {
      const next = typeof force === "boolean" ? force : !this.data.paused;
      this.data.paused = next;
      this.notify("paused", next);
    }

    toggleReducedMotion(force) {
      const next =
        typeof force === "boolean" ? force : !this.data.reducedMotion;
      this.data.reducedMotion = next;
      try {
        localStorage.setItem("mns_observatory_reduced_motion", String(next));
      } catch (_e) {
        // ignore
      }
      this.notify("reducedMotion", next);
    }

    syncUrl() {
      try {
        const url = new URL(window.location.href);
        if (this.data.selectedSymbol) {
          url.searchParams.set("symbol", this.data.selectedSymbol);
        }
        if (this.data.market && this.data.market !== "us") {
          url.searchParams.set("market", this.data.market);
        } else {
          url.searchParams.delete("market");
        }
        window.history.replaceState({}, "", url.toString());
      } catch (_e) {
        // ignore
      }
    }
  }

  global.ObservatoryState = ObservatoryState;
})(typeof window !== "undefined" ? window : this);
