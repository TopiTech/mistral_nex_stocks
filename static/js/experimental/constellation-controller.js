/**
 * constellation-controller.js - Multi-stock comparison and AI comparative synthesis for Market Observatory.
 *
 * Links 2-3 stocks, displays a comparative metrics HUD, and provides
 * an on-demand AI comparative analysis via /api/chat.
 */

(function (global) {
  "use strict";

  class ConstellationController {
    constructor(state, elements) {
      this.state = state;
      this.els = elements || {};
      this._abortController = null;
      this._unsubState = null;
      // In-flight AI comparison state captured by suspend() so a persisted
      // bfcache restore can resume polling the SAME request_token (idempotent,
      // no second paid LLM call) instead of silently dropping the analysis.
      this._activeRequestToken = null;
      this._resumeRequestToken = null;
      this._suspendedAiToken = null;
      this._suspendedAiSymbols = null;

      this.bindEvents();
      this.bindState();
    }

    bindEvents() {
      if (this.els.toggleBtn) {
        this._onToggleClick = () => {
          this.state.toggleConnectMode();
        };
        this.els.toggleBtn.addEventListener("click", this._onToggleClick);
      }

      if (this.els.closeBtn) {
        this._onCloseClick = () => {
          this.clearAiComparisonResult();
          this.state.clearConnectedSymbols();
          this.state.toggleConnectMode(false);
        };
        this.els.closeBtn.addEventListener("click", this._onCloseClick);
      }

      if (this.els.aiCompareBtn) {
        this._onAiCompareClick = () => {
          this.runAiComparison();
        };
        this.els.aiCompareBtn.addEventListener("click", this._onAiCompareClick);
      }
    }

    _hideComparisonChart() {
      const wrapper =
        this.els.chartWrapper ||
        document.getElementById("constellation-chart-wrapper");
      const canvas =
        this.els.chartCanvas ||
        document.getElementById("constellation-chart-canvas");
      if (wrapper) {
        wrapper.classList.add("hidden");
      }
      if (canvas && typeof canvas.getContext === "function") {
        const ctx = canvas.getContext("2d");
        ctx?.clearRect(0, 0, canvas.width, canvas.height);
      }
    }

    clearAiComparisonResult() {
      if (this._abortController) {
        this._abortController.abort();
        this._abortController = null;
      }
      this._activeRequestToken = null;
      this._resumeRequestToken = null;
      this._suspendedAiToken = null;
      this._suspendedAiSymbols = null;
      if (this.els.aiResultContainer) {
        this.els.aiResultContainer.textContent = "";
        this.els.aiResultContainer.classList?.add("hidden");
      }
    }

    bindState() {
      this._unsubState = this.state.subscribe((key, val, data) => {
        if (key === "connectedSymbols") {
          this.clearAiComparisonResult();
          this.renderHUD(data);
          return;
        }
        if (key === "isConnectMode") {
          this.renderHUD(data);
          return;
        }
        if (
          key === "stocks" &&
          (data.isConnectMode || (data.connectedSymbols || []).length > 0)
        ) {
          this.renderHUD(data);
        }
      });
    }

    suspend() {
      const hadInFlightAi = Boolean(this._abortController);
      if (this._abortController) {
        const connected = this.state?.state?.connectedSymbols;
        this._suspendedAiToken = this._activeRequestToken;
        this._suspendedAiSymbols = Array.isArray(connected)
          ? connected.slice()
          : null;
        this._abortController.abort();
        this._abortController = null;
        this._activeRequestToken = null;
      }
      if (hadInFlightAi) {
        if (this.els.aiCompareBtn) {
          const currentSymbols = this.state?.state?.connectedSymbols || [];
          const stocksMap = this.state?.state?.stocks;
          const activeCount = currentSymbols.filter(
            (sym) =>
              stocksMap &&
              typeof stocksMap.has === "function" &&
              stocksMap.has(sym),
          ).length;
          this.els.aiCompareBtn.disabled = activeCount < 2;
        }
        if (this.els.aiResultContainer?.querySelector(".ai-loading-state")) {
          this.els.aiResultContainer.textContent = "";
          this.els.aiResultContainer.classList.add("hidden");
        }
      }
    }

    resume() {
      const token = this._suspendedAiToken;
      const symbols = this._suspendedAiSymbols;
      this._suspendedAiToken = null;
      this._suspendedAiSymbols = null;
      if (!token || !Array.isArray(symbols)) return;
      if (this._abortController) return;
      const current = this.state?.state?.connectedSymbols || [];
      if (
        current.length !== symbols.length ||
        symbols.some((sym, idx) => current[idx] !== sym)
      ) {
        return;
      }
      this._resumeRequestToken = token;
      this.runAiComparison();
    }

    destroy() {
      this._activeRequestToken = null;
      this._resumeRequestToken = null;
      this._suspendedAiToken = null;
      this._suspendedAiSymbols = null;
      if (typeof this._unsubState === "function") {
        this._unsubState();
        this._unsubState = null;
      }
      if (this.els.toggleBtn && this._onToggleClick) {
        this.els.toggleBtn.removeEventListener("click", this._onToggleClick);
        this._onToggleClick = null;
      }
      if (this.els.closeBtn && this._onCloseClick) {
        this.els.closeBtn.removeEventListener("click", this._onCloseClick);
        this._onCloseClick = null;
      }
      if (this.els.aiCompareBtn && this._onAiCompareClick) {
        this.els.aiCompareBtn.removeEventListener(
          "click",
          this._onAiCompareClick,
        );
        this._onAiCompareClick = null;
      }
      if (this._abortController) {
        this._abortController.abort();
        this._abortController = null;
      }
    }

    renderHUD(data) {
      const isConnect = data.isConnectMode;
      const symbols = data.connectedSymbols || [];
      const drawer = this.els.drawer;
      const toggleBtn = this.els.toggleBtn;

      if (toggleBtn) {
        toggleBtn.classList.toggle("active", isConnect);
        toggleBtn.setAttribute("aria-pressed", String(isConnect));
      }

      if (!drawer) return;

      if (!isConnect && symbols.length === 0) {
        this.clearAiComparisonResult();
        this._hideComparisonChart();
        if (drawer.contains(document.activeElement)) {
          if (toggleBtn && typeof toggleBtn.focus === "function") {
            toggleBtn.focus();
          } else {
            document.activeElement.blur();
          }
        }
        drawer.classList.add("hidden");
        drawer.setAttribute("aria-hidden", "true");
        drawer.setAttribute("inert", "");
        return;
      }

      drawer.classList.remove("hidden");
      drawer.setAttribute("aria-hidden", "false");
      drawer.removeAttribute("inert");

      const countEl = this.els.countText;
      if (countEl) {
        countEl.textContent = `${symbols.length} / 3 銘柄接続中`;
      }

      const listContainer = this.els.listContainer;
      if (!listContainer) return;

      listContainer.textContent = "";

      if (symbols.length === 0) {
        this._hideComparisonChart();
        const hint = document.createElement("div");
        hint.className = "constellation-hint";
        hint.textContent =
          "軌道上の銘柄ノードをクリックして、最大3つの比較ノードを接続してください。";
        listContainer.appendChild(hint);
        if (this.els.aiCompareBtn) this.els.aiCompareBtn.disabled = true;
        return;
      }

      const stockObjs = symbols.map((sym) => {
        const found =
          data.stocks && typeof data.stocks.get === "function"
            ? data.stocks.get(sym)
            : null;
        return found || { symbol: sym, price: 0, changePercent: 0 };
      });
      const activeStockCount = symbols.filter(
        (sym) =>
          data.stocks &&
          typeof data.stocks.has === "function" &&
          data.stocks.has(sym),
      ).length;

      if (this.els.aiCompareBtn) {
        this.els.aiCompareBtn.disabled = activeStockCount < 2;
        if (this._abortController) {
          this.els.aiCompareBtn.disabled = true;
        }
      }

      const table = document.createElement("table");
      table.className = "constellation-table";

      // Header row
      const thead = document.createElement("thead");
      const headRow = document.createElement("tr");
      const thMetric = document.createElement("th");
      thMetric.textContent = "指標";
      headRow.appendChild(thMetric);

      for (const st of stockObjs) {
        const th = document.createElement("th");
        th.textContent = st.symbol;
        headRow.appendChild(th);
      }
      thead.appendChild(headRow);
      table.appendChild(thead);

      // Body rows
      const tbody = document.createElement("tbody");

      const rows = [
        { label: "名称", get: (s) => s.displayName || s.name || s.symbol },
        {
          label: "株価",
          get: (s) =>
            s.price > 0
              ? global.ObservatoryDataAdapter.formatPrice(s.price, s)
              : "--",
        },
        {
          label: "騰落率",
          get: (s) => {
            const chg = Number.isFinite(s.changePercent) ? s.changePercent : 0;
            const sign = chg >= 0 ? "+" : "";
            return `${sign}${chg.toFixed(2)}%`;
          },
          isChange: true,
        },
        {
          label: "時価総額",
          get: (s) =>
            s.marketCap > 0
              ? global.ObservatoryDataAdapter.formatMarketCap(s.marketCap, s)
              : "--",
        },
        { label: "セクター", get: (s) => s.sector || "--" },
        {
          label: "PER",
          get: (s) => (s.peRatio ? `${s.peRatio.toFixed(1)}x` : "--"),
        },
        {
          label: "ボラティリティ",
          get: (s) => `${(s.volatility || 1.0).toFixed(1)}x`,
        },
      ];

      for (const r of rows) {
        const tr = document.createElement("tr");
        const tdLabel = document.createElement("td");
        tdLabel.className = "metric-label";
        tdLabel.textContent = r.label;
        tr.appendChild(tdLabel);

        for (const st of stockObjs) {
          const tdVal = document.createElement("td");
          tdVal.textContent = r.get(st);
          if (r.isChange) {
            const chgVal = Number.isFinite(st.changePercent)
              ? st.changePercent
              : 0;
            tdVal.className = chgVal >= 0 ? "text-pos" : "text-neg";
          }
          tr.appendChild(tdVal);
        }
        tbody.appendChild(tr);
      }

      table.appendChild(tbody);
      listContainer.appendChild(table);

      // Render relative performance mini chart if 2+ stocks connected
      this.renderRelativeReturnChart(symbols, data);
    }

    renderRelativeReturnChart(symbols, data) {
      const wrapper =
        this.els.chartWrapper ||
        document.getElementById("constellation-chart-wrapper");
      const canvas =
        this.els.chartCanvas ||
        document.getElementById("constellation-chart-canvas");
      if (!wrapper || !canvas) return;

      if (!symbols || symbols.length < 2) {
        this._hideComparisonChart();
        return;
      }

      const stockObjs = symbols
        .map((s) =>
          data.stocks && typeof data.stocks.get === "function"
            ? data.stocks.get(s)
            : null,
        )
        .filter(Boolean);
      const chartColors = ["#6366f1", "#38bdf8", "#f59e0b"];

      const extractPointX = (pt) => {
        const raw = pt !== null && typeof pt === "object" ? pt.x : undefined;
        if (raw === null || raw === undefined || raw === "") return NaN;
        const n = Number(raw);
        return Number.isFinite(n) ? n : NaN;
      };
      // A comparison chart must share one X axis: normalizing each series to
      // its own length maps the same X to different dates when histories have
      // different sizes. Use the global X range whenever points carry X.
      let globalMinX = Infinity;
      let globalMaxX = -Infinity;
      stockObjs.forEach((st) => {
        (st.chartData || []).forEach((pt) => {
          const xv = extractPointX(pt);
          if (!Number.isFinite(xv)) return;
          if (xv < globalMinX) globalMinX = xv;
          if (xv > globalMaxX) globalMaxX = xv;
        });
      });
      const hasGlobalX =
        Number.isFinite(globalMinX) &&
        Number.isFinite(globalMaxX) &&
        globalMaxX > globalMinX;

      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      // Baseline center line (0%)
      const midY = h / 2;
      ctx.strokeStyle = "rgba(255, 255, 255, 0.15)";
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(0, midY);
      ctx.lineTo(w, midY);
      ctx.stroke();
      ctx.setLineDash([]);

      let hasValidData = false;
      let legendX = 8;
      const extractPointPrice = (pt) => {
        const candidate =
          pt !== null && pt !== undefined && typeof pt === "object"
            ? pt.close !== undefined
              ? pt.close
              : pt.price !== undefined
                ? pt.price
                : pt.c
            : pt;
        if (
          candidate === null ||
          candidate === undefined ||
          typeof candidate === "boolean" ||
          (typeof candidate === "string" && candidate.trim() === "")
        ) {
          return NaN;
        }
        const n = Number(candidate);
        return Number.isFinite(n) && n > 0 ? n : NaN;
      };

      stockObjs.forEach((st, idx) => {
        const rawChart = st.chartData || [];
        if (!rawChart || rawChart.length < 2) return;

        let baseVal = NaN;
        let validPointCount = 0;
        for (let pIdx = 0; pIdx < rawChart.length; pIdx++) {
          const val = extractPointPrice(rawChart[pIdx]);
          if (Number.isFinite(val) && val > 0) {
            if (!Number.isFinite(baseVal)) baseVal = val;
            validPointCount += 1;
          }
        }
        if (!Number.isFinite(baseVal) || baseVal <= 0 || validPointCount < 2) {
          return;
        }

        const color = chartColors[idx % chartColors.length];
        const stepX = w / Math.max(1, rawChart.length - 1);

        ctx.strokeStyle = color;
        ctx.lineWidth = 2.0;
        ctx.beginPath();

        let started = false;
        rawChart.forEach((pt, pIdx) => {
          const val = extractPointPrice(pt);
          if (!Number.isFinite(val)) return;
          const ret = ((val - baseVal) / baseVal) * 100; // Return %
          if (!Number.isFinite(ret)) return;
          // Scale -20% to +20% to canvas height
          const clampedRet = Math.max(-25, Math.min(25, ret));
          const y = midY - (clampedRet / 25) * (h * 0.42);
          const xv = extractPointX(pt);
          const x =
            hasGlobalX && Number.isFinite(xv)
              ? ((xv - globalMinX) / (globalMaxX - globalMinX)) * w
              : pIdx * stepX;

          if (!started) {
            ctx.moveTo(x, y);
            started = true;
          } else {
            ctx.lineTo(x, y);
          }
        });

        if (!started) return;
        hasValidData = true;
        ctx.stroke();

        // Legend label with dynamic spacing to prevent label overlap
        const label = String(st.symbol || "");
        ctx.fillStyle = color;
        ctx.font = "bold 10px 'Orbitron', sans-serif";
        ctx.textAlign = "left";
        ctx.fillText(label, legendX, 14);
        const measuredWidth =
          typeof ctx.measureText === "function"
            ? ctx.measureText(label)?.width
            : 0;
        legendX +=
          Math.max(
            24,
            Number.isFinite(measuredWidth) && measuredWidth > 0
              ? measuredWidth
              : label.length * 7,
          ) + 12;
      });

      if (hasValidData) {
        wrapper.classList.remove("hidden");
      } else {
        wrapper.classList.add("hidden");
      }
    }

    async runAiComparison() {
      const resumeToken = this._resumeRequestToken;
      this._resumeRequestToken = null;
      const symbols = this.state.state.connectedSymbols;
      const stockObjs = (symbols || [])
        .map((s) => this.state.state.stocks?.get?.(s))
        .filter(Boolean);
      if (!symbols || stockObjs.length < 2) {
        if (typeof global.showToast === "function") {
          global.showToast(
            "⚠️ 比較には現在の市場に存在する2つ以上の銘柄を接続してください",
            "#f59e0b",
          );
        }
        return;
      }

      const aiResultContainer = this.els.aiResultContainer;
      const aiCompareBtn = this.els.aiCompareBtn;
      if (!aiResultContainer) return;

      aiResultContainer.classList.remove("hidden");
      aiResultContainer.textContent = "";

      const loadingDiv = document.createElement("div");
      loadingDiv.className = "ai-loading-state";
      const spinner = document.createElement("span");
      spinner.className = "loading-spinner";
      loadingDiv.appendChild(spinner);
      const providerLabel =
        typeof getAiProviderLabel === "function"
          ? getAiProviderLabel()
          : typeof APP_CONFIG !== "undefined" &&
              APP_CONFIG?.ai_provider === "openai_compatible"
            ? "OpenAI互換 AI"
            : "Mistral AI";
      loadingDiv.appendChild(
        document.createTextNode(` ${providerLabel} が星座比較分析を生成中...`),
      );
      aiResultContainer.appendChild(loadingDiv);

      if (aiCompareBtn) {
        aiCompareBtn.disabled = true;
      }

      if (this._abortController) {
        this._abortController.abort();
      }
      const abortController = new AbortController();
      this._abortController = abortController;

      try {
        const dataSummary = stockObjs
          .map((s) => {
            const chg = Number.isFinite(s.changePercent) ? s.changePercent : 0;
            const sign = chg >= 0 ? "+" : "";
            return `- ${s.symbol} (${s.name || ""}): 価格=${s.price}, 騰落率=${sign}${chg.toFixed(2)}%, セクター=${s.sector}, PER=${s.peRatio || "N/A"}, 時価総額=${s.marketCap}`;
          })
          .join("\n");

        const prompt = `以下の銘柄群の市場データに基づいて、相対的な強み・弱み・セクター内でのポジショニングを簡潔に比較分析してください。\n\n【対象銘柄データ】\n${dataSummary}\n\n投資助言ではなく、客観的な財務指標と市場パフォーマンスの違いに焦点を当てて200字程度でまとめてください。`;

        // primary の market は必ず stocks マップから解決する。接続リストは
        // 市場スイッチ後も残存しうるため、解決できなければ "us" を誤って
        // 送らずエラーにする(FE-exp-13: JP 銘柄を market:"us" で POST すると
        // 400 または別市場のチャット履歴汚染になる)。
        const primaryStock = stockObjs[0] || null;
        if (!primaryStock || !primaryStock.market) {
          throw new Error(
            "比較対象銘柄の市場を特定できません。銘柄リストを更新して再試行してください。",
          );
        }
        const requestToken = resumeToken || global.createRequestToken();
        this._activeRequestToken = requestToken;
        const payload = {
          symbol: primaryStock.symbol,
          market: primaryStock.market,
          message: prompt,
          // M-5: delegate to the single createRequestToken system; it throws
          // rather than fabricating a predictable Math.random()-based token.
          request_token: requestToken,
        };

        let data = null;
        for (let attempt = 0; attempt < 20; attempt += 1) {
          const reqInit = {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
            signal: abortController.signal,
          };
          const res = global.apiFetch
            ? await global.apiFetch("/api/chat", reqInit, { showToast: false })
            : await (global.csrfFetch || fetch)("/api/chat", reqInit);

          if (abortController !== this._abortController) return;

          data =
            res && typeof res.json === "function"
              ? await res.json().catch(() => null)
              : (res?.data ?? res);

          const resObj = res?.response ?? res;
          if (resObj && typeof resObj.ok === "boolean" && !resObj.ok) {
            const errorMsg =
              data?.details?.reason ||
              data?.message ||
              data?.error ||
              `HTTP ${resObj.status}`;
            throw new Error(errorMsg);
          }
          if (data && (data.ok === false || (data.error && !data.fetching))) {
            throw new Error(
              data?.details?.reason ||
                data.message ||
                data.error ||
                "AI分析エラーが発生しました",
            );
          }
          if (!data?.fetching) break;
          await this.waitForAiPoll(1500, abortController.signal);
        }
        if (abortController !== this._abortController) return;
        if (data?.fetching) {
          throw new Error(
            "AI分析の準備に時間がかかっています。しばらくして再試行してください。",
          );
        }
        if (data && (data.ok === false || data.error)) {
          throw new Error(
            data?.details?.reason ||
              data.message ||
              data.error ||
              "AI分析エラーが発生しました",
          );
        }
        aiResultContainer.textContent = "";

        if (data && data.reply) {
          const replyText = data.reply;
          const resultCard = document.createElement("div");
          resultCard.className = "ai-comparison-card";

          const title = document.createElement("h4");
          title.textContent = `✨ AI 星座比較分析 (${stockObjs.map((s) => s.symbol).join(" vs ")})`;
          resultCard.appendChild(title);

          const body = document.createElement("p");
          body.textContent = replyText;
          resultCard.appendChild(body);

          const disclaimer = document.createElement("div");
          disclaimer.className = "ai-disclaimer-note";
          // /api/chat の disclaimer は {ja, en} ローカライズオブジェクトを
          // 返すことがある(単一文字列のフォールバック付き)。オブジェクトを
          // そのまま textContent へ入れると "[object Object]" 表示になる。
          const rawDisclaimer = data.disclaimer;
          disclaimer.textContent =
            typeof rawDisclaimer === "string" && rawDisclaimer.trim()
              ? rawDisclaimer
              : (rawDisclaimer && (rawDisclaimer.ja || rawDisclaimer.en)) ||
                "※ AIによる比較分析は客観的データに基づく情報提供のみを目的としており、特定の投資行動を推奨するものではありません。";
          resultCard.appendChild(disclaimer);

          aiResultContainer.appendChild(resultCard);
        } else {
          throw new Error(
            data?.details?.reason ||
              data?.message ||
              data?.error ||
              "AI応答を取得できませんでした",
          );
        }
      } catch (err) {
        if (
          err?.name !== "AbortError" &&
          abortController === this._abortController
        ) {
          aiResultContainer.textContent = "";
          const errDiv = document.createElement("div");
          errDiv.className = "ai-error-banner";
          const reason =
            err?.details?.reason ||
            err?.data?.details?.reason ||
            err?.message ||
            "通信に失敗しました";
          errDiv.textContent = `❌ 比較分析エラー: ${reason}`;
          aiResultContainer.appendChild(errDiv);
        }
      } finally {
        if (abortController === this._abortController) {
          this._abortController = null;
          this._activeRequestToken = null;
          if (aiCompareBtn) {
            const currentSymbols = this.state?.state?.connectedSymbols || [];
            const stocksMap = this.state?.state?.stocks;
            const activeCount = currentSymbols.filter(
              (sym) =>
                stocksMap &&
                typeof stocksMap.has === "function" &&
                stocksMap.has(sym),
            ).length;
            aiCompareBtn.disabled = activeCount < 2;
          }
        }
      }
    }

    waitForAiPoll(delayMs, signal) {
      return new Promise((resolve, reject) => {
        if (signal?.aborted) {
          reject(new DOMException("AI comparison cancelled", "AbortError"));
          return;
        }
        let timer = null;
        const onAbort = () => {
          cleanup();
          reject(new DOMException("AI comparison cancelled", "AbortError"));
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
  }

  global.ConstellationController = ConstellationController;
})(typeof window !== "undefined" ? window : this);
