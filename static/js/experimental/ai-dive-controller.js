/**
 * ai-dive-controller.js - Layered AI Deep Dive controller for Market Observatory.
 *
 * Implements 5 structured information tiers:
 * Tier 1: Core Financials & Live Quote
 * Tier 2: Technicals & Historical Trends
 * Tier 3: Market News Headlines
 * Tier 4: Structured AI Analysis (on-demand explicit execution only)
 * Tier 5: Risk Factors, Contrarian Views, and Disclaimers
 */

(function (global) {
  "use strict";

  const RECOMMENDATION_CLASS_MAP = {
    STRONG_BUY: "rec-strong-buy",
    "STRONG BUY": "rec-strong-buy",
    強い買い: "rec-strong-buy",
    BUY: "rec-buy",
    買い: "rec-buy",
    HOLD: "rec-hold",
    中立: "rec-hold",
    SELL: "rec-sell",
    売り: "rec-sell",
    STRONG_SELL: "rec-sell",
    "STRONG SELL": "rec-sell",
    強い売り: "rec-sell",
  };

  /**
   * Read a string value from *own* map entries only.
   *
   * The recommendation text comes from the AI provider's JSON, so a value such
   * as "constructor" or "__proto__" would resolve through the prototype chain
   * to an inherited ``Object.prototype`` member (a function or object). The
   * truthy result then bypassed the fallback and was interpolated into the
   * badge's ``class`` attribute ("ai-rec-badge function Object() { [native
   * code] }"). Owning the lookup keeps external text out of the class list.
   * @param {Object} map
   * @param {unknown} key
   * @returns {string|null}
   */
  function ownStringEntry(map, key) {
    if (typeof key !== "string" || !key) return null;
    if (!Object.prototype.hasOwnProperty.call(map, key)) return null;
    const value = map[key];
    return typeof value === "string" ? value : null;
  }

  /**
   * Map a provider recommendation (exact or upper-cased key) to a badge class.
   * @param {unknown} value
   * @returns {string|null}
   */
  function lookupRecommendationClass(value) {
    if (typeof value !== "string" || !value) return null;
    return (
      ownStringEntry(RECOMMENDATION_CLASS_MAP, value) ||
      ownStringEntry(RECOMMENDATION_CLASS_MAP, value.toUpperCase())
    );
  }

  /**
   * Reduce arbitrary text to a single CSS class token (``a-z0-9-`` only).
   * Unmapped provider text previously reached ``className`` verbatim, so
   * brackets, spaces and punctuation produced invalid class tokens.
   * @param {unknown} value
   * @returns {string}
   */
  function toCssClassToken(value) {
    const token = String(value ?? "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
    return token || "hold";
  }

  class AiDiveController {
    constructor(state, elements) {
      this.state = state;
      this.els = elements || {};
      this._abortController = null;
      this._newsAbortController = null;
      this._returnFocusTarget = null;
      this._unsubState = null;
      this._hasAnalysisResult = false;

      this.bindEvents();
      this.bindState();
      this.syncProviderLabel();
    }

    _resolveProviderLabel() {
      if (typeof getAiProviderLabel === "function") {
        return getAiProviderLabel();
      }
      if (typeof global.getAiProviderLabel === "function") {
        return global.getAiProviderLabel();
      }
      const cfg =
        typeof APP_CONFIG !== "undefined" ? APP_CONFIG : global.APP_CONFIG;
      return cfg?.ai_provider === "openai_compatible"
        ? "OpenAI互換 AI"
        : "Mistral AI";
    }

    syncProviderLabel() {
      const labelEl =
        this.els.tier4ProviderLabel ||
        (typeof document !== "undefined" &&
        typeof document.getElementById === "function"
          ? document.getElementById("ai-dive-provider-label")
          : null);
      if (labelEl) {
        labelEl.textContent = this._resolveProviderLabel();
      }
    }

    bindEvents() {
      if (this.els.closeBtn) {
        this._onCloseClick = () => {
          this.state.closeAiDive();
        };
        this.els.closeBtn.addEventListener("click", this._onCloseClick);
      }

      if (this.els.overlay) {
        this._onOverlayClick = (e) => {
          if (e.target === this.els.overlay) {
            this.state.closeAiDive();
          }
        };
        this.els.overlay.addEventListener("click", this._onOverlayClick);
      }

      if (this.els.startAiBtn) {
        this._onStartAiClick = () => {
          this.runDeepAiAnalysis();
        };
        this.els.startAiBtn.addEventListener("click", this._onStartAiClick);
      }
    }

    bindState() {
      this._lastOpenKey = "closed";
      this._unsubState = this.state.subscribe((key, val, data) => {
        if (key === "aiDiveOpen" || key === "aiDiveSymbol") {
          // openAiDive()/closeAiDive() は 1 回のトランジションで 2 つのキーを
          // 個別に通知する。サブスクライバがどちらのキーでも full open 扱いに
          // すると openModal(→ POST /api/news)が 1 回のオープンに 2 回走り、
          // ニュースのレート制限を 2 倍消費していた。論理状態が変化した
          // ときだけ openModal/closeModal を呼ぶ。
          const openKey =
            data.aiDiveOpen && data.aiDiveSymbol
              ? `open:${data.aiDiveSymbol}`
              : "closed";
          if (openKey === this._lastOpenKey) return;
          this._lastOpenKey = openKey;
          if (openKey === "closed") {
            this.closeModal();
          } else {
            this.openModal(data.aiDiveSymbol, data);
          }
        } else if (key === "stocks" && data.aiDiveOpen && data.aiDiveSymbol) {
          const stock =
            data.stocks && typeof data.stocks.get === "function"
              ? data.stocks.get(data.aiDiveSymbol)
              : null;
          if (stock) {
            if (this.els.nameSubtitle) {
              this.els.nameSubtitle.textContent =
                stock.displayName || stock.name || stock.symbol;
            }
            this.renderTier1Financials(stock);
            this.renderTier2Technicals(stock);
          }
        }
      });
    }

    suspend() {
      const hadInFlightAi = Boolean(this._abortController);
      const hadInFlightNews = Boolean(this._newsAbortController);
      if (this._abortController) {
        this._abortController.abort();
        this._abortController = null;
      }
      if (this._newsAbortController) {
        this._newsAbortController.abort();
        this._newsAbortController = null;
      }
      if (hadInFlightNews) {
        const activeState = this.state?.state;
        this._suspendedNewsSymbol =
          activeState?.aiDiveOpen && activeState?.aiDiveSymbol
            ? activeState.aiDiveSymbol
            : null;
      }
      if (hadInFlightAi) {
        if (this.els.startAiBtn) {
          this.els.startAiBtn.disabled = false;
          this.els.startAiBtn.textContent = this._hasAnalysisResult
            ? "🔄 AI分析を再実行"
            : "✨ AI深層分析を開始";
        }
        if (this.els.tier4Container?.querySelector(".ai-loading-box")) {
          this.resetTier4Ai();
        }
      }
    }

    resume() {
      const symbol = this._suspendedNewsSymbol;
      this._suspendedNewsSymbol = null;
      if (!symbol) return;
      const activeState = this.state?.state;
      if (!activeState?.aiDiveOpen || activeState.aiDiveSymbol !== symbol) {
        return;
      }
      const foundStock =
        activeState.stocks && typeof activeState.stocks.get === "function"
          ? activeState.stocks.get(symbol)
          : null;
      const stock = foundStock || {
        symbol,
        name: symbol,
        price: 0,
        changePercent: 0,
      };
      this.fetchAndRenderNews(stock);
    }

    destroy() {
      if (typeof this._unsubState === "function") {
        this._unsubState();
        this._unsubState = null;
      }
      if (this.els.closeBtn && this._onCloseClick) {
        this.els.closeBtn.removeEventListener("click", this._onCloseClick);
        this._onCloseClick = null;
      }
      if (this.els.overlay && this._onOverlayClick) {
        this.els.overlay.removeEventListener("click", this._onOverlayClick);
        this._onOverlayClick = null;
      }
      if (this.els.startAiBtn && this._onStartAiClick) {
        this.els.startAiBtn.removeEventListener("click", this._onStartAiClick);
        this._onStartAiClick = null;
      }
      if (this._abortController) {
        this._abortController.abort();
      }
      if (this._newsAbortController) {
        this._newsAbortController.abort();
      }
    }

    openModal(symbol, data) {
      const modal = this.els.overlay;
      if (!modal) return;

      if (this._abortController) {
        this._abortController.abort();
        this._abortController = null;
      }

      if (!modal.contains(document.activeElement)) {
        this._returnFocusTarget = document.activeElement;
      }

      modal.classList.remove("hidden");
      modal.setAttribute("aria-hidden", "false");
      modal.removeAttribute("inert");
      const closeBtn =
        this.els.closeBtn || modal.querySelector("#ai-dive-close-btn");
      if (closeBtn) closeBtn.focus();

      const foundStock =
        data.stocks && typeof data.stocks.get === "function"
          ? data.stocks.get(symbol)
          : null;
      const stock = foundStock || {
        symbol,
        name: symbol,
        price: 0,
        changePercent: 0,
      };

      // Set header
      if (this.els.symbolTitle) {
        this.els.symbolTitle.textContent = stock.symbol;
      }
      if (this.els.nameSubtitle) {
        this.els.nameSubtitle.textContent =
          stock.displayName || stock.name || stock.symbol;
      }

      // Render Tier 1: Financials
      this.renderTier1Financials(stock);

      // Render Tier 2: Technicals
      this.renderTier2Technicals(stock);

      // Render Tier 3: News
      this.fetchAndRenderNews(stock);

      // Reset Tier 4: AI Analysis to idle
      this.syncProviderLabel();
      this.resetTier4Ai();
    }

    closeModal() {
      const modal = this.els.overlay;
      if (!modal) return;

      if (
        document.activeElement &&
        modal.contains(document.activeElement) &&
        typeof document.activeElement.blur === "function"
      ) {
        document.activeElement.blur();
      }
      modal.classList.add("hidden");
      modal.setAttribute("aria-hidden", "true");
      modal.setAttribute("inert", "");

      if (this._abortController) {
        this._abortController.abort();
        this._abortController = null;
      }
      if (this._newsAbortController) {
        this._newsAbortController.abort();
        this._newsAbortController = null;
      }
      this._suspendedNewsSymbol = null;
      const returnFocusTarget = this._returnFocusTarget;
      this._returnFocusTarget = null;
      if (returnFocusTarget && document.contains(returnFocusTarget)) {
        returnFocusTarget.focus();
      } else {
        const fallbackFocus = document.getElementById("orbit-canvas");
        if (fallbackFocus && typeof fallbackFocus.focus === "function") {
          fallbackFocus.focus();
        }
      }
    }

    renderTier1Financials(stock) {
      const container = this.els.tier1Container;
      if (!container) return;

      container.textContent = "";

      const grid = document.createElement("div");
      grid.className = "metric-stat-grid";

      const chg = Number.isFinite(stock.changePercent)
        ? stock.changePercent
        : 0;
      const chgSign = chg >= 0 ? "+" : "";
      const chgClass = chg >= 0 ? "text-pos" : "text-neg";
      const priceStr =
        stock.price > 0
          ? global.ObservatoryDataAdapter.formatPrice(stock.price, stock)
          : "--";

      const items = [
        { label: "現在株価", value: priceStr },
        {
          label: "前日比",
          value: `${chgSign}${chg.toFixed(2)}%`,
          cls: chgClass,
        },
        {
          label: "時価総額",
          value:
            stock.marketCap > 0
              ? global.ObservatoryDataAdapter.formatMarketCap(
                  stock.marketCap,
                  stock,
                )
              : "--",
        },
        {
          label: "PER (株価収益率)",
          value: stock.peRatio ? `${stock.peRatio.toFixed(1)}x` : "--",
        },
        {
          label: "52週レンジ",
          value:
            stock.high52 > 0 && stock.low52 > 0
              ? `${global.ObservatoryDataAdapter.formatPrice(stock.low52, stock)} - ${global.ObservatoryDataAdapter.formatPrice(stock.high52, stock)}`
              : "--",
        },
        { label: "セクター", value: stock.sector || "--" },
      ];

      for (const item of items) {
        const card = document.createElement("div");
        card.className = "stat-card";
        const lbl = document.createElement("span");
        lbl.className = "stat-label";
        lbl.textContent = item.label;
        const val = document.createElement("span");
        val.className = `stat-value ${item.cls || ""}`;
        val.textContent = item.value;
        card.appendChild(lbl);
        card.appendChild(val);
        grid.appendChild(card);
      }

      container.appendChild(grid);
    }

    renderTier2Technicals(stock) {
      const container = this.els.tier2Container;
      if (!container) return;

      container.textContent = "";

      const techDiv = document.createElement("div");
      techDiv.className = "technical-summary-card";

      const vol = (stock.volatility || 1.0).toFixed(1);
      const mom =
        stock.momentum !== undefined
          ? stock.momentum >= 0
            ? `+${stock.momentum.toFixed(1)}`
            : stock.momentum.toFixed(1)
          : "--";

      const p1 = document.createElement("p");
      p1.textContent = `📊 ボラティリティ係数: ${vol}x | 短期モメンタム: ${mom}`;
      const p2 = document.createElement("p");
      p2.className = "text-secondary";
      p2.textContent =
        stock.changePercent >= 0
          ? "📈 上昇基調: 移動平均線に対して堅調な買い圧力が観測されています。"
          : "📉 調整局面: 短期的な売り圧力が観測されています。";

      techDiv.appendChild(p1);
      techDiv.appendChild(p2);
      container.appendChild(techDiv);
    }

    async fetchAndRenderNews(stock) {
      const container = this.els.tier3Container;
      if (!container) return;

      container.textContent = "";
      const loading = document.createElement("div");
      loading.className = "news-loading";
      loading.textContent = "最新ニュースを取得中...";
      container.appendChild(loading);

      if (this._newsAbortController) {
        this._newsAbortController.abort();
      }
      this._newsAbortController = new AbortController();
      const newsAbortController = this._newsAbortController;

      try {
        let data = null;
        // One token for this news operation: the server's polling-skip
        // limiter recognises repeated tokens, so the 20 poll attempts below
        // do not consume the whole /api/news quota (20/min). Without it the
        // dashboard's own news refresh got a 429 after opening AI Dive.
        const newsRequestToken =
          typeof global.createRequestToken === "function"
            ? global.createRequestToken()
            : null;
        for (let attempt = 0; attempt < 20; attempt += 1) {
          const newsReqInit = {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            signal: newsAbortController.signal,
          };
          if (newsRequestToken) {
            newsReqInit.body = JSON.stringify({
              request_token: newsRequestToken,
            });
          }
          const res = global.apiFetch
            ? await global.apiFetch("/api/news", newsReqInit, {
                showToast: false,
              })
            : await (global.csrfFetch || fetch)("/api/news", newsReqInit);
          data =
            res && typeof res.json === "function"
              ? await res.json().catch(() => null)
              : (res?.data ?? res);
          if (
            newsAbortController !== this._newsAbortController ||
            !this.isCurrentAiDiveSymbol(stock.symbol)
          ) {
            return;
          }
          const resObj = res?.response ?? res;
          if (resObj && typeof resObj.ok === "boolean" && !resObj.ok) {
            throw new Error(
              data?.details?.reason ||
                data?.message ||
                data?.error ||
                `HTTP ${resObj.status}`,
            );
          }
          if (!data?.fetching) break;
          if (data?.message && loading) {
            const sec = data.elapsed_sec ? ` (${data.elapsed_sec}s)` : "";
            loading.textContent = `📡 ${data.message}${sec}`;
          }
          await this.waitForNewsRetry(1500, newsAbortController.signal);
        }

        if (
          newsAbortController !== this._newsAbortController ||
          !this.isCurrentAiDiveSymbol(stock.symbol)
        ) {
          return;
        }
        if (data?.fetching) {
          throw new Error(
            "市場ニュースの取得がタイムアウトしました。しばらくして再試行してください。",
          );
        }

        container.textContent = "";
        const newsList = this.getMarketNewsItems(data, stock);

        if (!newsList.length) {
          const empty = document.createElement("div");
          empty.className = "news-empty";
          empty.textContent = "市場ニュースはまだ利用できません。";
          container.appendChild(empty);
          return;
        }

        const ul = document.createElement("ul");
        ul.className = "news-list";

        for (const n of newsList) {
          const li = document.createElement("li");
          li.className = "news-item";

          const titleSpan = document.createElement("span");
          titleSpan.className = "news-title";
          titleSpan.textContent = n.title || "ニュース";

          const metaSpan = document.createElement("span");
          metaSpan.className = "news-meta";
          metaSpan.textContent = ` - ${n.source || "Market"} (${n.time || n.date || "最近"})`;

          const summary = document.createElement("p");
          summary.className = "news-summary";
          summary.textContent = n.summary || "要約は提供されていません。";

          li.appendChild(titleSpan);
          li.appendChild(metaSpan);
          li.appendChild(summary);
          ul.appendChild(li);
        }

        container.appendChild(ul);
      } catch (err) {
        if (
          err?.name !== "AbortError" &&
          newsAbortController === this._newsAbortController &&
          this.isCurrentAiDiveSymbol(stock.symbol)
        ) {
          container.textContent = "";
          const errDiv = document.createElement("div");
          errDiv.className = "news-empty";
          errDiv.textContent = `ニュースの取得に失敗しました（${
            err?.details?.reason ||
            err?.data?.details?.reason ||
            err?.message ||
            "通信に失敗しました"
          }）。`;
          container.appendChild(errDiv);
        }
      } finally {
        if (newsAbortController === this._newsAbortController) {
          this._newsAbortController = null;
        }
      }
    }

    isCurrentAiDiveSymbol(symbol) {
      return (
        this.state.state.aiDiveOpen && this.state.state.aiDiveSymbol === symbol
      );
    }

    waitForNewsRetry(delayMs, signal) {
      return new Promise((resolve, reject) => {
        if (signal?.aborted) {
          reject(new DOMException("Request cancelled", "AbortError"));
          return;
        }
        let timer = null;
        const onAbort = () => {
          cleanup();
          reject(new DOMException("Request cancelled", "AbortError"));
        };
        const cleanup = () => {
          if (timer !== null) {
            clearTimeout(timer);
            timer = null;
          }
          signal?.removeEventListener("abort", onAbort);
        };
        timer = setTimeout(() => {
          cleanup();
          resolve();
        }, delayMs);
        signal?.addEventListener("abort", onAbort, { once: true });
      });
    }

    getMarketNewsItems(data, stock) {
      if (!data || data.fetching) return [];
      const marketKey = stock.market === "jp" ? "jp" : "us";
      const marketLabel = marketKey === "jp" ? "日本市場" : "米国市場";
      const sections = [
        { key: marketKey, title: `${marketLabel}ニュース` },
        { key: "trends", title: "市場トレンド" },
      ];
      return sections
        .map(({ key, title }) => {
          const section = data[key];
          const summary = section?.content;
          if (typeof summary !== "string" || !summary.trim()) return null;
          return {
            title,
            summary,
            // セクション契約は {content, timestamp, status}。status は取得
            // 状態(success/empty/error)であり媒体名ではないため、媒体ラベル
            // は固定文言にする(FE-exp-14)。
            source: "Market",
            time: this.formatNewsTimestamp(section.timestamp),
          };
        })
        .filter(Boolean);
    }

    formatNewsTimestamp(timestamp) {
      if (!timestamp || typeof timestamp !== "string") return "最近";
      // ISO 文字列の生の時刻部分(T00:00:00)は出さず日付のみを表示する。
      const datePart = timestamp.split("T")[0];
      if (!datePart) return "最近";
      const parts = datePart.split("-");
      return parts.length === 3
        ? `${parts[0]}/${parts[1]}/${parts[2]}`
        : datePart;
    }

    resetTier4Ai() {
      const container = this.els.tier4Container;
      const startBtn = this.els.startAiBtn;
      this._hasAnalysisResult = false;
      if (startBtn) {
        startBtn.disabled = false;
        startBtn.textContent = "✨ AI深層分析を開始";
      }
      if (container) {
        container.textContent = "";
        const placeholder = document.createElement("div");
        placeholder.className = "ai-dive-placeholder";
        const providerLabel = this._resolveProviderLabel();
        placeholder.textContent = `上のボタンを押すと、${providerLabel} による構造化ファンダメンタル・テクニカル深層分析を実行します。`;
        container.appendChild(placeholder);
      }
    }

    async runDeepAiAnalysis() {
      const symbol = this.state.state.aiDiveSymbol;
      const stocksMap = this.state.state.stocks;
      const stock =
        stocksMap && typeof stocksMap.get === "function"
          ? stocksMap.get(symbol)
          : null;
      if (!symbol || !stock) return;

      const container = this.els.tier4Container;
      const startBtn = this.els.startAiBtn;

      if (startBtn) {
        startBtn.disabled = true;
        startBtn.textContent = "⏳ AI分析実行中...";
      }

      if (container) {
        this._hasAnalysisResult = false;
        container.textContent = "";
        const loadingDiv = document.createElement("div");
        loadingDiv.className = "ai-loading-box";
        const spinner = document.createElement("span");
        spinner.className = "loading-spinner";
        loadingDiv.appendChild(spinner);
        const providerLabel = this._resolveProviderLabel();
        loadingDiv.appendChild(
          document.createTextNode(
            ` ${providerLabel} が銘柄構造化データを分析中...`,
          ),
        );
        container.appendChild(loadingDiv);
      }

      if (this._abortController) {
        this._abortController.abort();
      }
      const abortController = new AbortController();
      this._abortController = abortController;
      const isCurrentRequest = () =>
        abortController === this._abortController &&
        !abortController.signal.aborted &&
        this.isCurrentAiDiveSymbol(stock.symbol);

      // payload 構築(= createRequestToken 呼び出し)も try 内に置く。トークン
      // 生成は Web Crypto 不在時に意図的に throw する(M-5)が、try 外だと
      // finally が走らずボタンが「実行中...」のまま固まる(FE-exp-9)。
      try {
        const safePrice =
          typeof stock.price === "number" &&
          Number.isFinite(stock.price) &&
          stock.price >= 0
            ? stock.price
            : null;
        const safeMarketCap =
          typeof stock.marketCap === "number" &&
          Number.isFinite(stock.marketCap) &&
          stock.marketCap >= 0
            ? stock.marketCap
            : null;
        const safePeRatio =
          typeof stock.peRatio === "number" && Number.isFinite(stock.peRatio)
            ? stock.peRatio
            : null;
        const safeChartData = Array.isArray(stock.chartData)
          ? stock.chartData
              .filter(
                (entry) =>
                  entry !== null &&
                  typeof entry === "object" &&
                  !Array.isArray(entry),
              )
              .slice(-5000)
          : [];
        const payload = {
          symbol: stock.symbol,
          name: stock.displayName || stock.name || stock.symbol,
          price: safePrice,
          chart_data: safeChartData,
          sector: stock.sector,
          industry: stock.industry,
          market_cap: safeMarketCap,
          pe_ratio: safePeRatio,
          market: stock.market || "us",
          // M-5: delegate to the single createRequestToken system; it throws
          // rather than fabricating a predictable Math.random()-based token.
          request_token: global.createRequestToken(),
        };
        let data = {};
        let resOk = false;
        const maxAttempts = 30;

        for (let attempt = 0; attempt <= maxAttempts; attempt++) {
          if (!isCurrentRequest()) return;
          const reqInit = {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
            signal: abortController.signal,
          };
          const res = global.apiFetch
            ? await global.apiFetch("/api/analyze-v2", reqInit, {
                showToast: false,
              })
            : await (global.csrfFetch || fetch)("/api/analyze-v2", reqInit);

          if (!isCurrentRequest()) return;

          data =
            (res && typeof res.json === "function"
              ? await res.json().catch(() => null)
              : (res?.data ?? res)) || {};
          const resObj = res?.response ?? res;
          if (resObj && typeof resObj.ok === "boolean" && !resObj.ok) {
            const detailMsg = data?.details?.reason
              ? `: ${data.details.reason}`
              : "";
            throw new Error(
              (data.error || `HTTP ${resObj.status}`) + detailMsg,
            );
          }
          if (!data.fetching) {
            resOk = true;
            break;
          }
          if (startBtn && isCurrentRequest()) {
            // 経過時間のフォールバックは実際のポーリング間隔(2 秒)に一致
            // させる(server が elapsed_sec を出す場合はそちらを優先)。
            const elapsed = data.elapsed_sec
              ? `${Math.round(data.elapsed_sec)}s`
              : `${attempt * 2}s`;
            const msg = data.message || "AI分析・思考中...";
            startBtn.textContent = `⏳ ${msg} (${elapsed})`;
          }
          if (attempt < maxAttempts) {
            await this.waitForNewsRetry(2000, abortController.signal);
          }
        }

        if (!isCurrentRequest()) {
          return;
        }

        if (!resOk) {
          throw new Error(
            "AI分析がタイムアウトしました。推論に時間がかかっています。しばらく待ってから再試行してください。",
          );
        }

        if (data.provider_error) {
          const errMsg =
            data.provider_error.message || JSON.stringify(data.provider_error);
          throw new Error(`AIサービスエラー: ${errMsg}`);
        }

        if (!data.recommendation && data.parsed === false) {
          throw new Error(data.error || "AIの応答を構造化できませんでした");
        }

        if (this._abortController?.signal.aborted || !isCurrentRequest()) {
          return;
        }
        this.renderAiAnalysisResult(data);
        this._hasAnalysisResult = true;
      } catch (err) {
        if (
          err?.name !== "AbortError" &&
          abortController === this._abortController &&
          this.isCurrentAiDiveSymbol(stock.symbol)
        ) {
          if (container) {
            container.textContent = "";
            const errDiv = document.createElement("div");
            errDiv.className = "ai-error-banner";
            const reason =
              err?.details?.reason ||
              err?.data?.details?.reason ||
              err?.message ||
              "分析に失敗しました";
            errDiv.textContent = `❌ AI分析エラー: ${reason}`;
            container.appendChild(errDiv);
          }
        }
      } finally {
        const isCurrentController = abortController === this._abortController;
        if (isCurrentController) {
          this._abortController = null;
        }
        if (
          startBtn &&
          isCurrentController &&
          this.isCurrentAiDiveSymbol(stock.symbol)
        ) {
          startBtn.disabled = false;
          startBtn.textContent = this._hasAnalysisResult
            ? "🔄 AI分析を再実行"
            : "✨ AI深層分析を開始";
        }
      }
    }

    renderAiAnalysisResult(data) {
      const container = this.els.tier4Container;
      if (!container) return;

      container.textContent = "";

      const resultBox = document.createElement("div");
      resultBox.className = "ai-analysis-result-box";

      // 1. Recommendation Header
      const recHeader = document.createElement("div");
      recHeader.className = "ai-rec-header";

      const recBadge = document.createElement("span");
      const rawRec = String(data.recommendation || "").trim();
      const rec = rawRec ? rawRec.toUpperCase() : "HOLD";
      const recClass =
        lookupRecommendationClass(rawRec) || `rec-${toCssClassToken(rec)}`;
      recBadge.className = `ai-rec-badge ${recClass}`;
      recBadge.textContent = rec;
      recHeader.appendChild(recBadge);

      if (data.sentiment) {
        const sentSpan = document.createElement("span");
        sentSpan.className = "ai-sent-tag";
        sentSpan.textContent = `センチメント: ${data.sentiment}`;
        recHeader.appendChild(sentSpan);
      }

      const stock = this.state?.state?.stocks?.get(
        this.state?.state?.aiDiveSymbol,
      );
      const targetPrice = data.target_price_3m ?? data.target_price;
      if (
        typeof targetPrice !== "boolean" &&
        Number.isFinite(Number(targetPrice)) &&
        Number(targetPrice) > 0
      ) {
        const tgtSpan = document.createElement("span");
        tgtSpan.className = "ai-target-tag";
        tgtSpan.textContent = `目標株価: ${global.ObservatoryDataAdapter.formatPrice(targetPrice, stock)}`;
        recHeader.appendChild(tgtSpan);
      }

      resultBox.appendChild(recHeader);

      // 2. Summary / Catalyst
      const summary = data.analysis_summary || data.summary || data.catalyst;
      if (summary) {
        const sumDiv = document.createElement("div");
        sumDiv.className = "ai-summary-text";
        const strong = document.createElement("strong");
        strong.textContent = "【主要カタリスト & 要約】: ";
        sumDiv.appendChild(strong);
        sumDiv.appendChild(document.createTextNode(summary));
        resultBox.appendChild(sumDiv);
      }

      // 3. Key Points / Factors
      const keyFactors = Array.isArray(data.key_catalysts)
        ? data.key_catalysts
        : Array.isArray(data.key_factors)
          ? data.key_factors
          : [];
      if (keyFactors.length) {
        const factorsUl = document.createElement("ul");
        factorsUl.className = "ai-factors-list";
        for (const factor of keyFactors) {
          const li = document.createElement("li");
          li.textContent = factor;
          factorsUl.appendChild(li);
        }
        resultBox.appendChild(factorsUl);
      }

      // 4. Risks & Uncertainties (Tier 5)
      const riskFactors = Array.isArray(data.risk_factors)
        ? data.risk_factors
        : data.risk_factors
          ? [data.risk_factors]
          : [];
      const riskText =
        riskFactors.filter(Boolean).join(" / ") || data.uncertainties || "";
      if (riskText) {
        const riskBox = document.createElement("div");
        riskBox.className = "ai-risk-box";
        const riskTitle = document.createElement("div");
        riskTitle.className = "risk-title";
        riskTitle.textContent = "⚠️ リスク & 不確実性要因";
        const riskBody = document.createElement("p");
        riskBody.textContent = riskText;
        riskBox.appendChild(riskTitle);
        riskBox.appendChild(riskBody);
        resultBox.appendChild(riskBox);
      }

      container.appendChild(resultBox);
    }
  }

  global.AiDiveController = AiDiveController;
})(typeof window !== "undefined" ? window : this);
