/* global showToast, fetchInitialStocks, loadPortfolioSnapshot, state, Chart, csrfFetch, createRequestToken */

(function () {
  "use strict";

  let currentAiPortfolio = null;
  let isLoadingPortfolio = false;
  let isSavingPortfolio = false;
  let isCopyingPortfolio = false;
  let activeAiPreset = "tech";
  let aiSummaryChartInstance = null;
  let aiSectorChartInstance = null;
  let aiPortfolioRequestGeneration = 0;
  let aiPortfolioAbortController = null;
  let savedAiPortfolios = [];
  let savedAiPortfoliosLoaded = false;
  let savedAiPortfoliosLoading = false;
  let savedAiPortfoliosError = "";
  let savedAiPortfoliosRequestGeneration = 0;
  let savedAiPortfoliosAbortController = null;
  // Action to replay after a persisted bfcache resume. pagehide aborts the
  // active generate/rebalance request (so nothing keeps running while frozen),
  // and without remembering what was interrupted the restored page shows an
  // empty panel with no request in flight.
  let activeAiPortfolioResume = null;
  let suspendedAiPortfolioResume = null;
  let suspendedSavedAiPortfoliosReload = false;
  const deletingSavedAiPortfolioIds = new Set();
  const AI_PORTFOLIO_PRESET_IDS = new Set(["tech", "dividend", "balanced"]);

  // Capital Baseline for virtual calculation
  const VIRTUAL_BASE_CAPITAL_JPY = 10000000;

  // Colors used across the AI portfolio charts (kept in sync with the CSS).
  const AI_CHART_COLORS = [
    "#a855f7",
    "#06b6d4",
    "#3b82f6",
    "#10b981",
    "#f59e0b",
    "#ec4899",
    "#6366f1",
  ];

  const RISK_LABELS = { low: "低リスク", mid: "中リスク", high: "高リスク" };

  document.addEventListener("DOMContentLoaded", () => {
    initAiPortfolio();
  });

  function initAiPortfolio() {
    setupModeSwitcher();
    setupPresetBar();
    setupCustomPanel();
    setupActionButtons();
    loadSavedAiPortfolios();
  }

  function setupModeSwitcher() {
    const myTab = document.getElementById("pf-mode-my");
    const aiTab = document.getElementById("pf-mode-ai");
    const myView = document.getElementById("my-portfolio-view");
    const aiView = document.getElementById("ai-portfolio-view");

    if (!myTab || !aiTab || !myView || !aiView) return;

    const switchToMy = () => {
      cancelAiPortfolioRequest();
      destroyAiPortfolioCharts();
      myTab.classList.add("active");
      myTab.setAttribute("aria-selected", "true");
      myTab.setAttribute("tabindex", "0");
      aiTab.classList.remove("active");
      aiTab.setAttribute("aria-selected", "false");
      aiTab.setAttribute("tabindex", "-1");

      myView.classList.remove("hidden");
      myView.removeAttribute("hidden");
      aiView.classList.add("hidden");
      aiView.setAttribute("hidden", "");
    };

    const switchToAi = () => {
      aiTab.classList.add("active");
      aiTab.setAttribute("aria-selected", "true");
      aiTab.setAttribute("tabindex", "0");
      myTab.classList.remove("active");
      myTab.setAttribute("aria-selected", "false");
      myTab.setAttribute("tabindex", "-1");

      aiView.classList.remove("hidden");
      aiView.removeAttribute("hidden");
      myView.classList.add("hidden");
      myView.setAttribute("hidden", "");

      if (!savedAiPortfoliosLoaded && !savedAiPortfoliosLoading) {
        loadSavedAiPortfolios();
      }
      if (!currentAiPortfolio && AI_PORTFOLIO_PRESET_IDS.has(activeAiPreset)) {
        loadAiPortfolio(activeAiPreset);
      } else if (currentAiPortfolio) {
        renderAiPortfolio(currentAiPortfolio);
      }
    };

    myTab.addEventListener("click", switchToMy);
    aiTab.addEventListener("click", switchToAi);

    [myTab, aiTab].forEach((tab) => {
      tab.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        const isHorizontal = e.key === "ArrowRight" || e.key === "ArrowLeft";
        if (isHorizontal || e.key === "ArrowDown" || e.key === "ArrowUp") {
          e.preventDefault();
          if (tab === myTab) {
            switchToAi();
            aiTab.focus();
          } else {
            switchToMy();
            myTab.focus();
          }
        } else if (e.key === "Home") {
          e.preventDefault();
          switchToMy();
          myTab.focus();
        } else if (e.key === "End") {
          e.preventDefault();
          switchToAi();
          aiTab.focus();
        }
      });
    });
  }

  function setupPresetBar() {
    const presetPills = Array.from(
      document.querySelectorAll(".ai-preset-pill"),
    );
    const customPanel = document.getElementById("ai-pf-custom-panel");

    const hasActive = presetPills.some((p) => p.classList.contains("active"));
    presetPills.forEach((pill, idx) => {
      const isActive =
        pill.classList.contains("active") || (!hasActive && idx === 0);
      if (!hasActive && idx === 0) {
        pill.classList.add("active");
      }
      pill.setAttribute("aria-pressed", String(isActive));
      pill.setAttribute("tabindex", isActive ? "0" : "-1");

      pill.addEventListener("click", () => {
        presetPills.forEach((p) => {
          p.classList.remove("active");
          p.setAttribute("aria-pressed", "false");
          p.setAttribute("tabindex", "-1");
        });
        pill.classList.add("active");
        pill.setAttribute("aria-pressed", "true");
        pill.setAttribute("tabindex", "0");

        const presetKey = pill.dataset.preset;
        activeAiPreset = presetKey;

        if (presetKey === "custom") {
          cancelAiPortfolioRequest();
          showLoadingState(false);
          if (customPanel) customPanel.classList.remove("hidden");
        } else {
          if (customPanel) customPanel.classList.add("hidden");
          loadAiPortfolio(presetKey);
        }
      });

      pill.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        let targetIdx = -1;
        if (e.key === "ArrowRight" || e.key === "ArrowDown") {
          targetIdx = (idx + 1) % presetPills.length;
        } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
          targetIdx = (idx - 1 + presetPills.length) % presetPills.length;
        } else if (e.key === "Home") {
          targetIdx = 0;
        } else if (e.key === "End") {
          targetIdx = presetPills.length - 1;
        }
        if (targetIdx >= 0) {
          e.preventDefault();
          const targetPill = presetPills[targetIdx];
          if (targetPill) {
            targetPill.focus();
            targetPill.click();
          }
        }
      });
    });
  }

  function setupCustomPanel() {
    const genBtn = document.getElementById("ai-theme-generate-btn");
    const themeInput = document.getElementById("ai-theme-input");
    const chips = document.querySelectorAll(".ai-theme-chip");

    // サーバー契約 (AIPortfolioGenerateRequest.theme max_length=120) に合わせ、
    // 長すぎる入力が往復後の400になる前にクライアント側で打ち切る。
    if (themeInput) {
      themeInput.maxLength = 120;
    }

    if (genBtn && themeInput) {
      genBtn.addEventListener("click", () => {
        const text = themeInput.value.trim();
        if (!text) {
          if (typeof showToast === "function") {
            showToast("⚠️ テーマを入力してください", "#ff9800");
          }
          return;
        }
        loadAiPortfolio(text);
      });

      themeInput.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === "Enter") {
          e.preventDefault();
          genBtn.click();
        }
      });
    }

    chips.forEach((chip) => {
      chip.addEventListener("click", () => {
        if (themeInput) {
          themeInput.value = chip.dataset.theme || chip.textContent;
          if (genBtn) genBtn.click();
        }
      });
    });
  }

  function setupActionButtons() {
    const rebalanceBtn = document.getElementById("ai-pf-rebalance-btn");
    const saveBtn = document.getElementById("ai-pf-save-btn");
    const copyBtn = document.getElementById("ai-pf-copy-btn");

    if (rebalanceBtn) {
      rebalanceBtn.addEventListener("click", () => {
        if (!currentAiPortfolio || rebalanceBtn.disabled || isLoadingPortfolio)
          return;
        // 保存済み選択時に activeAiPreset は "custom" になるが、これはUI状態
        // トークンであってテーマ名ではない。テーマ不明時は既定テーマへ落とす。
        const theme =
          currentAiPortfolio.theme ||
          (AI_PORTFOLIO_PRESET_IDS.has(activeAiPreset)
            ? activeAiPreset
            : "tech");
        rebalanceAiPortfolio(theme);
      });
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", () => {
        if (
          !currentAiPortfolio ||
          saveBtn.disabled ||
          isLoadingPortfolio ||
          isSavingPortfolio
        )
          return;
        isSavingPortfolio = true;
        saveBtn.disabled = true;
        void saveAiPortfolio(currentAiPortfolio).finally(() => {
          isSavingPortfolio = false;
          syncActionButtonStates();
        });
      });
    }

    if (copyBtn) {
      copyBtn.addEventListener("click", () => {
        if (!currentAiPortfolio || !currentAiPortfolio.items) return;
        if (copyBtn.disabled || isLoadingPortfolio || isCopyingPortfolio)
          return;
        isCopyingPortfolio = true;
        copyBtn.disabled = true;
        void copyAiPortfolioToMy(currentAiPortfolio.items).finally(() => {
          isCopyingPortfolio = false;
          syncActionButtonStates();
        });
      });
    }
  }

  function isCustomSavedAiPortfolio(portfolio) {
    const id = String(portfolio?.id || "").trim();
    return Boolean(id) && !AI_PORTFOLIO_PRESET_IDS.has(id);
  }

  function isCurrentSavedAiPortfolioRequest(
    requestGeneration,
    abortController,
  ) {
    return (
      requestGeneration === savedAiPortfoliosRequestGeneration &&
      abortController === savedAiPortfoliosAbortController &&
      !abortController.signal.aborted
    );
  }

  function setSavedAiPortfolioStatus(message) {
    const status = document.getElementById("ai-saved-portfolios-status");
    if (status) status.textContent = message;
  }

  function renderSavedAiPortfolios() {
    const container = document.getElementById("ai-saved-portfolios");
    if (!container) return;

    container.replaceChildren();
    container.setAttribute(
      "aria-busy",
      savedAiPortfoliosLoading ? "true" : "false",
    );
    container.removeAttribute("role");

    if (savedAiPortfoliosLoading && savedAiPortfolios.length === 0) {
      const loading = document.createElement("p");
      loading.className = "ai-saved-portfolio-empty";
      loading.textContent = "保存済みテーマを読み込み中...";
      container.appendChild(loading);
      return;
    }

    if (savedAiPortfoliosError && savedAiPortfolios.length === 0) {
      const box = document.createElement("div");
      box.className = "ai-saved-portfolio-error";
      box.setAttribute("role", "alert");
      const text = document.createElement("p");
      text.textContent = savedAiPortfoliosError;
      const retry = document.createElement("button");
      retry.type = "button";
      retry.textContent = "再試行";
      retry.addEventListener("click", loadSavedAiPortfolios);
      box.appendChild(text);
      box.appendChild(retry);
      container.appendChild(box);
      return;
    }

    if (savedAiPortfolios.length === 0) {
      const empty = document.createElement("p");
      empty.className = "ai-saved-portfolio-empty";
      empty.textContent = "保存済みのカスタムテーマはありません。";
      container.appendChild(empty);
      return;
    }

    // 子に role="listitem" を付与するため、items 描画時のみコンテナ側も
    // list セマンティクスを持たせる(Loading/エラー/空表示は list にしない)。
    container.setAttribute("role", "list");
    savedAiPortfolios.forEach((portfolio) => {
      const id = String(portfolio.id || "");
      const item = document.createElement("div");
      item.className = "ai-saved-portfolio-item";
      item.setAttribute("role", "listitem");

      const selectButton = document.createElement("button");
      selectButton.type = "button";
      selectButton.className = "ai-saved-portfolio-select";
      // 比較は正規化した文字列ID同士で行う(数値IDの保存レコードでも
      // アクティブ表示・削除ガードが機能するように)。
      selectButton.classList.toggle(
        "active",
        String(currentAiPortfolio?.id ?? "") === id,
      );
      selectButton.setAttribute(
        "aria-label",
        `${portfolio.title || portfolio.theme || "保存済みテーマ"} を開く`,
      );
      const title = document.createElement("strong");
      title.textContent =
        portfolio.title || portfolio.theme || "保存済みテーマ";
      const theme = document.createElement("span");
      theme.textContent = portfolio.theme || "カスタムテーマ";
      const meta = document.createElement("span");
      meta.className = "ai-saved-portfolio-meta";
      meta.textContent = `${portfolio.items ? portfolio.items.length : 0}銘柄・${
        portfolio.expected_return || "---"
      }`;
      selectButton.appendChild(title);
      selectButton.appendChild(theme);
      selectButton.appendChild(meta);
      selectButton.addEventListener("click", () => selectSavedAiPortfolio(id));

      const deleteButton = document.createElement("button");
      deleteButton.type = "button";
      deleteButton.className = "ai-saved-portfolio-delete";
      deleteButton.textContent = "削除";
      deleteButton.disabled = deletingSavedAiPortfolioIds.has(id);
      deleteButton.setAttribute(
        "aria-label",
        `${portfolio.title || portfolio.theme || "保存済みテーマ"} を削除`,
      );
      deleteButton.addEventListener("click", () => deleteSavedAiPortfolio(id));

      item.appendChild(selectButton);
      item.appendChild(deleteButton);
      container.appendChild(item);
    });
  }

  function showSavedAiPortfolioError(message) {
    setSavedAiPortfolioStatus(message);
    savedAiPortfoliosError = message;
    renderSavedAiPortfolios();
  }

  async function loadSavedAiPortfolios() {
    if (savedAiPortfoliosAbortController) {
      savedAiPortfoliosAbortController.abort();
    }
    const abortController = new AbortController();
    const requestGeneration = ++savedAiPortfoliosRequestGeneration;
    savedAiPortfoliosAbortController = abortController;
    savedAiPortfoliosLoading = true;
    savedAiPortfoliosError = "";
    setSavedAiPortfolioStatus("保存済みテーマを読み込み中...");
    renderSavedAiPortfolios();

    try {
      const resp = await csrfFetch("/api/ai-portfolio", {
        signal: abortController.signal,
      });
      const data = await resp.json().catch(() => ({}));
      if (
        !isCurrentSavedAiPortfolioRequest(requestGeneration, abortController)
      ) {
        return;
      }
      if (!resp.ok || !data?.ok) {
        throw new Error(
          getApiErrorMessage(
            data,
            `保存済みテーマの取得に失敗しました (${resp.status})`,
          ),
        );
      }
      savedAiPortfolios = (Array.isArray(data.saved) ? data.saved : []).filter(
        isCustomSavedAiPortfolio,
      );
      savedAiPortfoliosLoaded = true;
      savedAiPortfoliosError = "";
      setSavedAiPortfolioStatus(
        savedAiPortfolios.length > 0
          ? `${savedAiPortfolios.length}件の保存済みテーマ`
          : "保存済みのカスタムテーマはありません。",
      );
      renderSavedAiPortfolios();
    } catch (err) {
      if (
        !isCurrentSavedAiPortfolioRequest(requestGeneration, abortController) ||
        err?.name === "AbortError"
      ) {
        return;
      }
      console.error("loadSavedAiPortfolios error:", err);
      savedAiPortfoliosLoaded = false;
      showSavedAiPortfolioError("保存済みテーマの取得に失敗しました。");
    } finally {
      if (savedAiPortfoliosAbortController === abortController) {
        savedAiPortfoliosAbortController = null;
        savedAiPortfoliosLoading = false;
        renderSavedAiPortfolios();
      }
    }
  }

  function refreshSavedAiPortfolios() {
    void loadSavedAiPortfolios();
  }

  function upsertSavedAiPortfolio(portfolio) {
    if (!isCustomSavedAiPortfolio(portfolio)) return;
    const next = { ...portfolio };
    const nextId = String(next.id ?? "");
    const existingIndex = savedAiPortfolios.findIndex(
      (item) => String(item.id ?? "") === nextId,
    );
    if (existingIndex >= 0) {
      savedAiPortfolios.splice(existingIndex, 1, next);
    } else {
      savedAiPortfolios.push(next);
    }
    renderSavedAiPortfolios();
    refreshSavedAiPortfolios();
  }

  function selectSavedAiPortfolio(portfolioId) {
    const portfolio = savedAiPortfolios.find(
      (item) => String(item.id ?? "") === String(portfolioId ?? ""),
    );
    if (!portfolio) return;

    cancelAiPortfolioRequest();
    currentAiPortfolio = portfolio;
    activeAiPreset = "custom";
    document.querySelectorAll(".ai-preset-pill").forEach((pill) => {
      const isActive = pill.dataset.preset === "custom";
      pill.classList.toggle("active", isActive);
      pill.setAttribute("aria-pressed", String(isActive));
      pill.setAttribute("tabindex", isActive ? "0" : "-1");
    });
    document.getElementById("ai-pf-custom-panel")?.classList.remove("hidden");
    const themeInput = document.getElementById("ai-theme-input");
    if (themeInput) themeInput.value = portfolio.theme || "";
    renderAiPortfolio(currentAiPortfolio);
    renderSavedAiPortfolios();
    setSavedAiPortfolioStatus("保存済みテーマを表示しています。");
  }

  async function deleteSavedAiPortfolio(portfolioId) {
    const targetId = String(portfolioId ?? "");
    if (
      !targetId ||
      deletingSavedAiPortfolioIds.has(targetId) ||
      !savedAiPortfolios.some((item) => String(item.id ?? "") === targetId)
    ) {
      return;
    }

    deletingSavedAiPortfolioIds.add(targetId);
    renderSavedAiPortfolios();
    try {
      let resp = await csrfFetch("/api/ai-portfolio/custom", {
        method: "DELETE",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ id: targetId }),
      });
      if (resp.status === 405) {
        resp = await csrfFetch("/api/ai-portfolio/custom", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ id: targetId }),
        });
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data?.ok) {
        throw new Error(
          getApiErrorMessage(data, `削除に失敗しました (${resp.status})`),
        );
      }

      savedAiPortfolios = savedAiPortfolios.filter(
        (item) => String(item.id ?? "") !== targetId,
      );
      if (String(currentAiPortfolio?.id ?? "") === targetId) {
        currentAiPortfolio = null;
        activeAiPreset = "tech";
        document.querySelectorAll(".ai-preset-pill").forEach((pill) => {
          const isActive = pill.dataset.preset === "tech";
          pill.classList.toggle("active", isActive);
          pill.setAttribute("aria-pressed", String(isActive));
          pill.setAttribute("tabindex", isActive ? "0" : "-1");
        });
        document.getElementById("ai-pf-custom-panel")?.classList.add("hidden");
        loadAiPortfolio(activeAiPreset);
      }
      setSavedAiPortfolioStatus("保存済みテーマを削除しました。");
      if (typeof showToast === "function") {
        showToast("🗑️ 保存済みテーマを削除しました", "#7dffb0");
      }
      refreshSavedAiPortfolios();
    } catch (err) {
      console.error("deleteSavedAiPortfolio error:", err);
      const reason = err?.message || "保存済みテーマの削除に失敗しました。";
      setSavedAiPortfolioStatus(reason);
      showAiPortfolioFailure(
        err?.message || "保存済みテーマの削除に失敗しました",
      );
    } finally {
      deletingSavedAiPortfolioIds.delete(targetId);
      renderSavedAiPortfolios();
    }
  }

  function cancelAiPortfolioRequest() {
    aiPortfolioRequestGeneration += 1;
    activeAiPortfolioResume = null;
    if (aiPortfolioAbortController) aiPortfolioAbortController.abort();
    aiPortfolioAbortController = null;
    // The aborted request's finally() sees a stale generation and refuses to
    // clear the loading state, so cancellation must clear it here. Otherwise
    // isLoadingPortfolio stays true and the save/copy/rebalance buttons remain
    // disabled after switching views.
    showLoadingState(false);
  }

  function delayWithAbort(ms, signal) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(new DOMException("Aborted", "AbortError"));
        return;
      }
      let timer = null;
      const onAbort = () => {
        cleanup();
        reject(new DOMException("Aborted", "AbortError"));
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
      }, ms);
      signal?.addEventListener("abort", onAbort, { once: true });
    });
  }

  function beginAiPortfolioRequest() {
    if (aiPortfolioAbortController) aiPortfolioAbortController.abort();
    const requestGeneration = ++aiPortfolioRequestGeneration;
    aiPortfolioAbortController = new AbortController();
    return { requestGeneration, abortController: aiPortfolioAbortController };
  }

  function isCurrentAiPortfolioRequest(requestGeneration) {
    return requestGeneration === aiPortfolioRequestGeneration;
  }

  async function loadAiPortfolio(presetOrTheme) {
    const { requestGeneration, abortController } = beginAiPortfolioRequest();
    const resumeAction = () => {
      void loadAiPortfolio(presetOrTheme);
    };
    activeAiPortfolioResume = resumeAction;
    showLoadingState(true);
    try {
      // One operation token for the initial request and every poll. The server
      // treats repeated tokens as polls of the same job, so a long generation
      // cannot exhaust /api/ai-portfolio/generate's per-minute quota. Created
      // inside the try so a Web Crypto failure is reported by the normal error
      // path instead of escaping as an unhandled rejection.
      const requestToken = createRequestToken();
      const resp = await csrfFetch("/api/ai-portfolio/generate", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          theme: presetOrTheme,
          request_token: requestToken,
        }),
        signal: abortController.signal,
      });

      let data = await resp.json().catch(() => ({}));
      if (!isCurrentAiPortfolioRequest(requestGeneration)) return;
      if (!resp.ok) {
        throw new Error(
          getApiErrorMessage(data, `取得に失敗しました (${resp.status})`),
        );
      }

      if (data && data.fetching) {
        const maxAttempts = 30;
        let attempt = 0;
        let finished = false;
        let transientErrors = 0;
        while (attempt < maxAttempts) {
          if (!isCurrentAiPortfolioRequest(requestGeneration)) return;
          attempt += 1;
          const backoff = Math.min(1000 + attempt * 200, 3000);
          await delayWithAbort(backoff, abortController.signal);
          if (!isCurrentAiPortfolioRequest(requestGeneration)) return;

          let pollResp;
          try {
            pollResp = await csrfFetch("/api/ai-portfolio/generate", {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
              },
              body: JSON.stringify({
                theme: presetOrTheme,
                request_token: requestToken,
              }),
              signal: abortController.signal,
            });
          } catch (fetchErr) {
            if (fetchErr?.name === "AbortError") throw fetchErr;
            if (transientErrors < 3) {
              transientErrors += 1;
              await delayWithAbort(
                1500 * transientErrors,
                abortController.signal,
              );
              continue;
            }
            throw fetchErr;
          }
          if (!pollResp.ok) {
            const pollErrData = await pollResp.json().catch(() => ({}));
            if (pollResp.status === 429) {
              // レート制限: サーバー側の生成ジョブは継続中の可能性が高く、
              // ここで失敗扱いにすると本来成功したはずの生成がエラー表示に
              // なる。Retry-After(秒)を尊重して長めに待ち、再 polls 続行する。
              const retryAfterSec = Number(
                pollResp.headers?.get?.("Retry-After"),
              );
              const waitMs =
                Number.isFinite(retryAfterSec) && retryAfterSec > 0
                  ? Math.min(retryAfterSec * 1000, 10000)
                  : 5000;
              await delayWithAbort(waitMs, abortController.signal);
              continue;
            }
            if (
              (pollResp.status === 502 ||
                pollResp.status === 503 ||
                pollResp.status === 504) &&
              transientErrors < 3
            ) {
              transientErrors += 1;
              await delayWithAbort(
                1500 * transientErrors,
                abortController.signal,
              );
              continue;
            }
            throw new Error(
              getApiErrorMessage(
                pollErrData,
                `取得に失敗しました (${pollResp.status})`,
              ),
            );
          }
          transientErrors = 0;
          const pollData = await pollResp.json().catch(() => ({}));
          if (!isCurrentAiPortfolioRequest(requestGeneration)) return;
          if (pollData && !pollData.fetching) {
            data = pollData;
            finished = true;
            break;
          }
          if (pollData && pollData.fetching) {
            const loadingText = document.querySelector(".ai-loading-text");
            if (loadingText && pollData.message) {
              const sec =
                pollData.elapsed_sec != null
                  ? ` (${pollData.elapsed_sec}秒経過)`
                  : "";
              loadingText.textContent = `🤖 ${pollData.message}${sec}`;
            }
          }
        }
        if (!finished) {
          throw new Error(
            "AIポートフォリオの生成がタイムアウトしました。サーバーの負荷状況を確認して再試行してください。",
          );
        }
      }

      if (data.ok && data.portfolio) {
        currentAiPortfolio = data.portfolio;
        renderAiPortfolio(currentAiPortfolio);
        upsertSavedAiPortfolio(currentAiPortfolio);
        if (
          currentAiPortfolio.fallback_warning &&
          typeof showToast === "function"
        ) {
          showToast(`⚠️ ${currentAiPortfolio.fallback_warning}`, "#f59e0b");
        }
      } else {
        throw new Error(
          getApiErrorMessage(data, "AIポートフォリオの生成に失敗しました。"),
        );
      }
    } catch (err) {
      if (
        !isCurrentAiPortfolioRequest(requestGeneration) ||
        err?.name === "AbortError"
      ) {
        return;
      }
      console.error("loadAiPortfolio error:", err);
      const errorMsg = err?.message || "AIポートフォリオの取得に失敗しました。";
      showAiPortfolioError(errorMsg, () => loadAiPortfolio(presetOrTheme));
      showAiPortfolioFailure(errorMsg);
    } finally {
      if (isCurrentAiPortfolioRequest(requestGeneration)) {
        if (activeAiPortfolioResume === resumeAction) {
          activeAiPortfolioResume = null;
        }
        showLoadingState(false);
        if (aiPortfolioAbortController === abortController) {
          aiPortfolioAbortController = null;
        }
      }
    }
  }

  async function rebalanceAiPortfolio(theme) {
    const { requestGeneration, abortController } = beginAiPortfolioRequest();
    const resumeAction = () => {
      void rebalanceAiPortfolio(theme);
    };
    activeAiPortfolioResume = resumeAction;
    showLoadingState(true);
    try {
      // Same contract as generate: one token identifies this rebalance operation
      // across all of its polls (and a Web Crypto failure is catchable here).
      const requestToken = createRequestToken();
      const resp = await csrfFetch("/api/ai-portfolio/rebalance", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ theme: theme, request_token: requestToken }),
        signal: abortController.signal,
      });

      let data = await resp.json().catch(() => ({}));
      if (!isCurrentAiPortfolioRequest(requestGeneration)) return;
      if (!resp.ok) {
        throw new Error(
          getApiErrorMessage(data, `リバランスに失敗しました (${resp.status})`),
        );
      }

      if (data && data.fetching) {
        const maxAttempts = 30;
        let attempt = 0;
        let finished = false;
        let transientErrors = 0;
        while (attempt < maxAttempts) {
          if (!isCurrentAiPortfolioRequest(requestGeneration)) return;
          attempt += 1;
          const backoff = Math.min(1000 + attempt * 200, 3000);
          await delayWithAbort(backoff, abortController.signal);
          if (!isCurrentAiPortfolioRequest(requestGeneration)) return;

          let pollResp;
          try {
            pollResp = await csrfFetch("/api/ai-portfolio/rebalance", {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
              },
              body: JSON.stringify({
                theme: theme,
                request_token: requestToken,
              }),
              signal: abortController.signal,
            });
          } catch (fetchErr) {
            if (fetchErr?.name === "AbortError") throw fetchErr;
            if (transientErrors < 3) {
              transientErrors += 1;
              await delayWithAbort(
                1500 * transientErrors,
                abortController.signal,
              );
              continue;
            }
            throw fetchErr;
          }
          if (!pollResp.ok) {
            const pollErrData = await pollResp.json().catch(() => ({}));
            if (pollResp.status === 429) {
              // レート制限: ジョブ継続中の可能性が高いため Retry-After を
              // 尊重して待ち、失敗扱いにせず再 polls 続行する(生成ループと同一)。
              const retryAfterSec = Number(
                pollResp.headers?.get?.("Retry-After"),
              );
              const waitMs =
                Number.isFinite(retryAfterSec) && retryAfterSec > 0
                  ? Math.min(retryAfterSec * 1000, 10000)
                  : 5000;
              await delayWithAbort(waitMs, abortController.signal);
              continue;
            }
            if (
              (pollResp.status === 502 ||
                pollResp.status === 503 ||
                pollResp.status === 504) &&
              transientErrors < 3
            ) {
              transientErrors += 1;
              await delayWithAbort(
                1500 * transientErrors,
                abortController.signal,
              );
              continue;
            }
            throw new Error(
              getApiErrorMessage(
                pollErrData,
                `リバランスに失敗しました (${pollResp.status})`,
              ),
            );
          }
          transientErrors = 0;
          const pollData = await pollResp.json().catch(() => ({}));
          if (!isCurrentAiPortfolioRequest(requestGeneration)) return;
          if (pollData && !pollData.fetching) {
            data = pollData;
            finished = true;
            break;
          }
          if (pollData && pollData.fetching) {
            const loadingText = document.querySelector(".ai-loading-text");
            if (loadingText && pollData.message) {
              const sec =
                pollData.elapsed_sec != null
                  ? ` (${pollData.elapsed_sec}秒経過)`
                  : "";
              loadingText.textContent = `🤖 ${pollData.message}${sec}`;
            }
          }
        }
        if (!finished) {
          throw new Error(
            "AIリバランスがタイムアウトしました。サーバーの負荷状況を確認して再試行してください。",
          );
        }
      }

      if (data.ok && data.portfolio) {
        currentAiPortfolio = data.portfolio;
        renderAiPortfolio(currentAiPortfolio);
        upsertSavedAiPortfolio(currentAiPortfolio);
        if (typeof showToast === "function") {
          if (currentAiPortfolio.fallback_warning) {
            showToast(`⚠️ ${currentAiPortfolio.fallback_warning}`, "#f59e0b");
          } else {
            showToast("🤖 AIリバランスが完了しました！", "#7dffb0");
          }
        }
      } else {
        throw new Error(getApiErrorMessage(data, "リバランスに失敗しました"));
      }
    } catch (err) {
      if (
        !isCurrentAiPortfolioRequest(requestGeneration) ||
        err?.name === "AbortError"
      ) {
        return;
      }
      console.error("rebalanceAiPortfolio error:", err);
      const errorMsg = err?.message || "AIリバランスに失敗しました。";
      showAiPortfolioError(errorMsg, () => rebalanceAiPortfolio(theme));
      showAiPortfolioFailure(errorMsg);
    } finally {
      if (isCurrentAiPortfolioRequest(requestGeneration)) {
        if (activeAiPortfolioResume === resumeAction) {
          activeAiPortfolioResume = null;
        }
        showLoadingState(false);
        if (aiPortfolioAbortController === abortController) {
          aiPortfolioAbortController = null;
        }
      }
    }
  }

  async function saveAiPortfolio(portfolio) {
    const startGeneration = aiPortfolioRequestGeneration;
    const expectedId = String(portfolio?.id ?? "");
    try {
      const resp = await csrfFetch("/api/ai-portfolio/save", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ portfolio: portfolio }),
      });

      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(
          getApiErrorMessage(data, `保存に失敗しました (${resp.status})`),
        );
      }
      if (data.ok) {
        if (data.portfolio) {
          upsertSavedAiPortfolio(data.portfolio);
          const stillSamePortfolio =
            aiPortfolioRequestGeneration === startGeneration &&
            (currentAiPortfolio === portfolio ||
              (expectedId &&
                String(currentAiPortfolio?.id ?? "") === expectedId));
          if (stillSamePortfolio) {
            currentAiPortfolio = data.portfolio;
            // The saved response carries the id/title the pre-save object
            // lacked: repaint cards/KPIs and the saved-list active marker.
            renderAiPortfolio(currentAiPortfolio);
            renderSavedAiPortfolios();
          }
        }
        if (typeof showToast === "function") {
          showToast("💾 カスタムテーマを保存しました", "#7dffb0");
        }
      } else {
        throw new Error(getApiErrorMessage(data, "保存に失敗しました"));
      }
    } catch (err) {
      console.error("saveAiPortfolio error:", err);
      showAiPortfolioFailure(
        err?.message || "カスタムテーマの保存に失敗しました",
      );
    }
  }

  async function copyAiPortfolioToMy(items) {
    try {
      const sanitizedItems = (Array.isArray(items) ? items : []).map((item) => {
        if (!item || typeof item !== "object") return item;
        const itemCopy = { ...item };
        const rawTarget = itemCopy.target_price;
        const targetNum =
          rawTarget === null ||
          rawTarget === undefined ||
          rawTarget === "" ||
          typeof rawTarget === "boolean"
            ? NaN
            : Number(rawTarget);
        if (!Number.isFinite(targetNum) || targetNum <= 0) {
          itemCopy.target_price = 100.0;
        } else {
          itemCopy.target_price = targetNum;
        }
        // バックエンドの連続バリデーションは 0 < weight_pct <= 100 を要求
        // (schemas/ai_portfolio.py copy_bad_weight_range)。0%/不正値/booleanの1銘柄が
        // バッチ全体を400にしないよう、クライアント側で正の既定値へ補正する。
        const rawWeight = itemCopy.weight_pct;
        const weightNum =
          rawWeight === null ||
          rawWeight === undefined ||
          rawWeight === "" ||
          typeof rawWeight === "boolean"
            ? NaN
            : Number(rawWeight);
        if (!Number.isFinite(weightNum) || weightNum <= 0) {
          itemCopy.weight_pct = 20.0;
        } else if (weightNum > 100) {
          itemCopy.weight_pct = 100.0;
        } else {
          itemCopy.weight_pct = weightNum;
        }
        return itemCopy;
      });
      // 補正(0%/不正値→20%)で合計が100%を超える場合がある(6銘柄以上で顕著)。
      // バックエンドは合計>100%(許容100.5%)を400で拒否するため、超過分を
      // 最大の銘柄から比例縮小して合計<=100に収める。
      const totalWeight = sanitizedItems.reduce(
        (sum, it) =>
          sum +
          (it && Number.isFinite(Number(it.weight_pct))
            ? Number(it.weight_pct)
            : 0),
        0,
      );
      if (totalWeight > 100) {
        const scale = 100 / totalWeight;
        const scaledItems = [];
        for (const it of sanitizedItems) {
          if (it && Number.isFinite(Number(it.weight_pct))) {
            // Backend requires 0 < weight_pct, so a tiny holding must never
            // round down to 0%.
            it.weight_pct = Math.max(
              0.1,
              Math.round(Number(it.weight_pct) * scale * 10) / 10,
            );
            scaledItems.push(it);
          }
        }
        // Rounding each weight independently can push the total back over the
        // 100% limit (e.g. 19 items at 6% -> 5.3% each = 100.7%), and the
        // backend rejects totals above 100.5%. Reconcile the rounding excess
        // against the largest weights, never taking an item below 0.1%.
        let excess =
          Math.round(
            (scaledItems.reduce((sum, it) => sum + it.weight_pct, 0) - 100) *
              10,
          ) / 10;
        if (excess > 0) {
          scaledItems.sort((a, b) => b.weight_pct - a.weight_pct);
          for (const it of scaledItems) {
            if (excess <= 0) break;
            const reducible = Math.round((it.weight_pct - 0.1) * 10) / 10;
            if (reducible <= 0) continue;
            const cut = Math.min(reducible, excess);
            it.weight_pct = Math.round((it.weight_pct - cut) * 10) / 10;
            excess = Math.round((excess - cut) * 10) / 10;
          }
        }
      }
      const resp = await csrfFetch("/api/ai-portfolio/copy-to-my", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ items: sanitizedItems }),
      });

      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(
          getApiErrorMessage(data, `反映に失敗しました (${resp.status})`),
        );
      }
      if (data.ok) {
        if (typeof showToast === "function") {
          const toastMsg =
            data.message ||
            `${data.added_count ?? items.length} 銘柄をマイポートフォリオに反映しました`;
          showToast(
            toastMsg.startsWith("📥") ? toastMsg : `📥 ${toastMsg}`,
            "#7dffb0",
          );
          if (data.stale_warning) {
            showToast(`⚠️ ${data.stale_warning}`, "#ffd166");
          }
        }
        // GET /api/stocks intentionally omits portfolio fields. Refresh the
        // regular market list first, then restore holdings from the protected
        // snapshot endpoint so the active portfolio tab updates immediately.
        // Keep refresh failures separate so a completed server save does not
        // display a misleading "reflect failed" failure state.
        try {
          if (typeof fetchInitialStocks === "function") {
            await fetchInitialStocks();
          }
          if (typeof loadPortfolioSnapshot === "function") {
            await loadPortfolioSnapshot();
          }
        } catch (refreshErr) {
          console.warn(
            "copyAiPortfolioToMy post-save refresh failed:",
            refreshErr,
          );
          if (typeof showToast === "function") {
            showToast(
              "⚠️ 反映は完了しましたが、一覧の再読み込みに失敗しました",
              "#ffd166",
            );
          }
        }
      } else {
        throw new Error(
          getApiErrorMessage(data, "マイポートフォリオへの反映に失敗しました"),
        );
      }
    } catch (err) {
      console.error("copyAiPortfolioToMy error:", err);
      showAiPortfolioFailure(
        err?.message || "マイポートフォリオへの反映に失敗しました",
      );
    }
  }

  function renderAiPortfolio(portfolio) {
    if (!portfolio) return;

    const titleEl = document.getElementById("ai-pf-title");
    const descEl = document.getElementById("ai-pf-desc");
    const riskEl = document.getElementById("ai-pf-risk");
    const returnEl = document.getElementById("ai-pf-return");
    const commentaryEl = document.getElementById("ai-pf-commentary-text");
    const countEl = document.getElementById("ai-pf-count");

    if (titleEl) titleEl.textContent = portfolio.title || "🤖 AIポートフォリオ";
    if (descEl) descEl.textContent = portfolio.description || "";
    if (riskEl) riskEl.textContent = portfolio.risk_level || "中リスク";
    if (returnEl)
      returnEl.textContent = `期待年間リターン: ${portfolio.expected_return || "8-12%"}`;
    if (commentaryEl) {
      if (portfolio.fallback_warning) {
        commentaryEl.textContent =
          `【⚠️ 注意】${portfolio.fallback_warning} ${portfolio.commentary || ""}`.trim();
      } else {
        commentaryEl.textContent =
          portfolio.commentary || "AIによる最適化戦略を適用中。";
      }
    }
    // Count only entries the card renderer actually accepts (plain objects)
    // so a malformed null/primitive entry cannot inflate the displayed count.
    const portfolioItems = Array.isArray(portfolio.items)
      ? portfolio.items.filter((it) => it && typeof it === "object")
      : [];
    if (countEl) countEl.textContent = `${portfolioItems.length} 銘柄`;

    renderAiKpiGrid(portfolio);
    drawAiPortfolioCharts(portfolio);
    renderAiStockCards(portfolioItems);
  }

  // ---------------------------------------------------------------------------
  // Deterministic AI performance simulation
  //
  // The virtual performance curve used to be a hard-coded array, so every
  // portfolio rendered the exact same "AI simulation" chart. It is now derived
  // deterministically from the portfolio's own identity and composition: the
  // same portfolio always produces the same curve (stable across re-renders),
  // while different portfolios get visibly different trajectories driven by
  // their holdings, weights, target prices and live market data.
  // ---------------------------------------------------------------------------

  // FNV-1a 32-bit string hash (stable across JS engines).
  function hashString(str) {
    let hash = 0x811c9dc5;
    for (let i = 0; i < str.length; i += 1) {
      hash ^= str.charCodeAt(i);
      hash = Math.imul(hash, 0x01000193);
    }
    return hash >>> 0;
  }

  // Deterministic PRNG (mulberry32) seeded from a portfolio identity hash.
  function mulberry32(seed) {
    let a = seed >>> 0;
    return function next() {
      a |= 0;
      a = (a + 0x6d2b79f5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function toNumber(value) {
    if (value === null || value === undefined || typeof value === "boolean") {
      return null;
    }
    const cleaned = String(value).replace(/,/g, "").trim();
    if (!cleaned) return null;
    const n = Number(cleaned);
    return Number.isFinite(n) ? n : null;
  }

  function computeAiSimulation(portfolio) {
    const items = Array.isArray(portfolio?.items) ? portfolio.items : [];
    const identity = [
      String(portfolio?.id || ""),
      String(portfolio?.theme || ""),
      String(portfolio?.title || ""),
      ...items.map(
        (it) =>
          `${it?.market || "us"}:${String(it?.symbol || "")}:${toNumber(it?.weight_pct) ?? 0}:${toNumber(it?.target_price) ?? ""}`,
      ),
    ].join("|");
    const rng = mulberry32(hashString(identity));

    const weights = items.map((it) => {
      const w = toNumber(it?.weight_pct);
      return w !== null && w > 0 ? w : 0;
    });
    const totalWeight = weights.reduce((acc, w) => acc + w, 0) || 1;

    let weightedReturn = 0;
    items.forEach((it, index) => {
      if (!it || typeof it !== "object") return;
      const stock = findStockInState(it.symbol, it.market);
      const currentPrice = toNumber(stock?.price);
      const targetPrice = toNumber(it.target_price);

      // Stable per-symbol bias: the same ticker behaves similarly across
      // portfolios, so curves stay believable while still differing.
      const symbolHash = hashString(String(it.symbol || "").toLowerCase());
      const symbolBias = ((symbolHash % 2000) / 2000 - 0.5) * 0.03;

      // Portfolio-specific noise from the seeded PRNG.
      const portfolioNoise = (rng() - 0.5) * 0.04;

      // Gentle anchor toward the AI target price. Target prices are AI
      // estimates (often stale), so only a small, capped tilt is applied
      // instead of aggressively re-rating the position.
      let targetPull = 0;
      if (
        currentPrice !== null &&
        currentPrice > 0 &&
        targetPrice !== null &&
        targetPrice > 0
      ) {
        const gap = (targetPrice - currentPrice) / currentPrice;
        targetPull = Math.max(-0.04, Math.min(0.06, gap * 0.08));
      }

      // Today's real move nudges the month-end estimate slightly.
      const todayChange =
        toNumber(stock?.change_percent) !== null
          ? toNumber(stock?.change_percent) / 100
          : 0;

      // Small structural drift so simulations are not biased toward zero.
      const baseDrift = 0.005;

      const itemReturn =
        baseDrift +
        symbolBias +
        portfolioNoise +
        targetPull +
        todayChange * 0.15;
      weightedReturn += (weights[index] / totalWeight) * itemReturn;
    });

    // Clamp to a plausible monthly band (±15%) so the simulation stays credible.
    const monthlyReturn = Math.max(-0.15, Math.min(0.15, weightedReturn));

    // Build the 5-point curve ending exactly at the computed final value.
    const steps = 4;
    const points = [];
    for (let i = 0; i <= steps; i += 1) {
      const t = i / steps;
      // Ease-in-out so most movement happens mid-month (more natural than a
      // straight line).
      const eased = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
      const wobble = (rng() - 0.5) * 0.002 * (1 - t);
      points.push(
        Math.round(
          VIRTUAL_BASE_CAPITAL_JPY * (1 + monthlyReturn * eased + wobble),
        ),
      );
    }
    points[steps] = Math.round(VIRTUAL_BASE_CAPITAL_JPY * (1 + monthlyReturn));

    return { points, monthlyReturn };
  }

  function renderAiKpiGrid(portfolio) {
    const totalValueEl = document.getElementById("ai-pf-total-value");
    const totalPlEl = document.getElementById("ai-pf-total-pl");
    const todayPlEl = document.getElementById("ai-pf-today-pl");

    if (totalValueEl) totalValueEl.textContent = "¥10,000,000";

    // The total P&L is the same simulation that drives the chart, so the KPI
    // always matches the end point of the performance curve.
    const sim = computeAiSimulation(portfolio);
    const simulatedPlJpy = VIRTUAL_BASE_CAPITAL_JPY * sim.monthlyReturn;

    // Today's P&L comes from real per-stock moves weighted by allocation.
    let simulatedTodayPlJpy = 0;
    const items = Array.isArray(portfolio?.items) ? portfolio.items : [];
    items.forEach((item) => {
      if (!item || typeof item !== "object") return;
      const stock = findStockInState(item.symbol, item.market);
      // weight_pct は 0% が正当値(schema ge=0.0)。|| での既定値置換だと
      // 0% 銘柄が 20% 扱いになるため、パーサ経由の nullish 既定を使う。
      const itemWeightPct = toNumber(item.weight_pct);
      const allocJpy = VIRTUAL_BASE_CAPITAL_JPY * ((itemWeightPct ?? 20) / 100);
      const changePct = toNumber(stock?.change_percent);
      if (changePct !== null) {
        simulatedTodayPlJpy += allocJpy * (changePct / 100);
      }
    });

    if (totalPlEl) {
      const plPct = (simulatedPlJpy / VIRTUAL_BASE_CAPITAL_JPY) * 100;
      const sign = simulatedPlJpy >= 0 ? "+" : "-";
      const absAmount = Math.round(Math.abs(simulatedPlJpy)).toLocaleString();
      const absPct = Math.abs(plPct).toFixed(1);
      totalPlEl.textContent = `${sign}¥${absAmount} (${sign}${absPct}%)`;
      totalPlEl.classList.toggle("pos", simulatedPlJpy >= 0);
      totalPlEl.classList.toggle("neg", simulatedPlJpy < 0);
    }

    if (todayPlEl) {
      const sign = simulatedTodayPlJpy >= 0 ? "+" : "-";
      const absAmount = Math.round(
        Math.abs(simulatedTodayPlJpy),
      ).toLocaleString();
      todayPlEl.textContent = `${sign}¥${absAmount}`;
      todayPlEl.classList.toggle("pos", simulatedTodayPlJpy >= 0);
      todayPlEl.classList.toggle("neg", simulatedTodayPlJpy < 0);
    }
  }

  function renderAiStockCards(items) {
    const container = document.getElementById("ai-portfolio-stocks");
    if (!container) return;

    // Build cards with DOM APIs + textContent so AI-generated or user-saved
    // text (rationale, risk_level, symbol) is never parsed as HTML.
    container.textContent = "";

    const safeItems = Array.isArray(items) ? items : [];
    safeItems.forEach((item) => {
      if (!item || typeof item !== "object") return;
      // 現在値がstateに無い場合は捏造した擬似値(+0.50%等)ではなく
      // null センチネルを使い、既存の null 分岐が "--"/ "--%" を表示する。
      const normMarket = String(item.market || "")
        .trim()
        .toLowerCase();
      const stock = findStockInState(item.symbol, normMarket) || {
        symbol: item.symbol,
        name: item.symbol,
        price: null,
        change_percent: null,
      };

      const card = document.createElement("div");
      card.className = "ai-stock-card stock-card";

      // US quotes are priced in USD, JP quotes in JPY; label them with the
      // matching currency symbol instead of mislabeling USD as yen.
      const isJp = normMarket === "jp";
      const marketFlag = isJp ? "🇯🇵" : "🇺🇸";
      const currencySymbol = isJp ? "¥" : "$";
      const weightPct = toNumber(item.weight_pct) ?? 20;
      const allocJpy = VIRTUAL_BASE_CAPITAL_JPY * (weightPct / 100);

      const rawPrice = toNumber(stock.price);
      const priceText =
        rawPrice !== null
          ? `${currencySymbol}${rawPrice.toLocaleString()}`
          : "--";
      const changePct = toNumber(stock.change_percent);
      const changeText =
        changePct !== null
          ? `${changePct >= 0 ? "+" : ""}${changePct.toFixed(2)}%`
          : "--%";
      // (L22, 2026-11-07 review) missing data (null sentinel) is NOT a
      // decline — the old fallback colored "no data" cells red.
      const changeColor =
        changePct === null
          ? "var(--color-muted, inherit)"
          : changePct >= 0
            ? "var(--color-positive)"
            : "var(--color-negative)";
      const targetPrice = toNumber(item.target_price);
      const targetPriceText =
        targetPrice !== null && targetPrice > 0
          ? `${currencySymbol}${targetPrice.toLocaleString()}`
          : "--";
      const riskLevel = ["low", "mid", "high"].includes(item.risk_level)
        ? item.risk_level
        : "mid";
      const rationale =
        item.rationale || "業界成長性と財務基盤を評価して組み入れ。";

      // 目標株価との乖離 (upside): positive when current < target.
      let gapText = null;
      let gapPositive = true;
      if (
        rawPrice !== null &&
        rawPrice > 0 &&
        targetPrice !== null &&
        targetPrice > 0
      ) {
        const gapPct = ((targetPrice - rawPrice) / rawPrice) * 100;
        gapPositive = gapPct >= 0;
        gapText = `${gapPct >= 0 ? "+" : ""}${gapPct.toFixed(1)}%`;
      }

      // --- header ---
      const header = document.createElement("div");
      header.className = "ai-stock-header";

      const symbolBox = document.createElement("div");
      symbolBox.className = "ai-stock-symbol";
      const flagSpan = document.createElement("span");
      flagSpan.className = "ai-stock-flag";
      flagSpan.textContent = marketFlag;
      const strong = document.createElement("strong");
      strong.textContent = item.symbol;
      symbolBox.appendChild(flagSpan);
      symbolBox.appendChild(strong);

      const weightTag = document.createElement("span");
      weightTag.className = "ai-weight-tag";
      weightTag.textContent = `${weightPct}% 構成`;
      symbolBox.appendChild(weightTag);

      const priceBox = document.createElement("div");
      priceBox.className = "ai-stock-price";
      priceBox.style.color = changeColor;
      priceBox.textContent = priceText;
      const changeSpan = document.createElement("span");
      changeSpan.className = "ai-change";
      changeSpan.textContent = `(${changeText})`;
      priceBox.appendChild(changeSpan);

      header.appendChild(symbolBox);
      header.appendChild(priceBox);

      // --- weight progress bar ---
      const weightBar = document.createElement("div");
      weightBar.className = "ai-weight-bar";
      weightBar.setAttribute("role", "img");
      weightBar.setAttribute(
        "aria-label",
        `${item.symbol} の構成比率 ${weightPct}%`,
      );
      const weightFill = document.createElement("span");
      weightFill.className = "ai-weight-bar-fill";
      const safeWeightPct = Number.isFinite(weightPct)
        ? Math.max(0, Math.min(100, weightPct))
        : 0;
      weightFill.style.width = `${safeWeightPct}%`;
      weightBar.appendChild(weightFill);

      // --- body ---
      const body = document.createElement("div");
      body.className = "ai-stock-body";

      const metrics = document.createElement("div");
      metrics.className = "ai-stock-metrics";
      const metricRows = [
        ["仮想割当額", `¥${Math.round(allocJpy).toLocaleString()}`, ""],
        ["AI目標株価", targetPriceText, ""],
        [
          "リスク評価",
          RISK_LABELS[riskLevel] || riskLevel,
          `risk-pill ${riskLevel}`,
        ],
      ];
      if (gapText !== null) {
        metricRows.push([
          "目標株価乖離",
          gapText,
          gapPositive ? "gap-pos" : "gap-neg",
        ]);
      }
      metricRows.forEach(([label, value, valueClass]) => {
        const row = document.createElement("div");
        row.className = "ai-metric-row";
        const labelSpan = document.createElement("span");
        labelSpan.className = "label";
        labelSpan.textContent = `${label}:`;
        row.appendChild(labelSpan);
        const valueStrong = document.createElement("strong");
        valueStrong.textContent = value;
        if (valueClass) valueStrong.className = valueClass;
        row.appendChild(valueStrong);
        metrics.appendChild(row);
      });

      const rationaleBox = document.createElement("div");
      rationaleBox.className = "ai-rationale-box";
      const rationaleTitle = document.createElement("span");
      rationaleTitle.className = "ai-rationale-title";
      rationaleTitle.textContent = "🤖 AI選定理由";
      const rationaleText = document.createElement("p");
      rationaleText.className = "ai-rationale-text";
      rationaleText.textContent = rationale;
      rationaleBox.appendChild(rationaleTitle);
      rationaleBox.appendChild(rationaleText);

      body.appendChild(metrics);
      body.appendChild(rationaleBox);

      // --- footer ---
      const footer = document.createElement("div");
      footer.className = "ai-stock-footer";

      const favBtn = document.createElement("button");
      favBtn.type = "button";
      favBtn.className = "ai-card-btn fav-btn";
      favBtn.textContent = "★ お気に入り";
      favBtn.setAttribute("data-symbol", item.symbol);
      const favMarket = String(item.market || "us").toLowerCase();
      const favSymbol =
        typeof normalizeSymbolForMarketClient === "function"
          ? normalizeSymbolForMarketClient(item.symbol, favMarket)
          : favMarket === "jp" &&
              /^\d{3}[0-9A-Z]$/i.test(String(item.symbol || "").trim())
            ? `${String(item.symbol).trim().toUpperCase()}.T`
            : String(item.symbol || "")
                .trim()
                .toUpperCase();
      const favKey = `${favMarket}:${favSymbol}`;
      if (
        typeof state !== "undefined" &&
        typeof state.isFavorite === "function" &&
        state.isFavorite(favKey)
      ) {
        favBtn.classList.add("active");
        favBtn.textContent = "★ お気に入り済";
      }
      favBtn.addEventListener("click", () => {
        if (
          typeof state !== "undefined" &&
          typeof state.toggleFavorite === "function"
        ) {
          state.toggleFavorite(favKey);
          const isFav = state.isFavorite(favKey);
          favBtn.classList.toggle("active", isFav);
          favBtn.textContent = isFav ? "★ お気に入り済" : "★ お気に入り";
          if (typeof renderFavorites === "function") {
            renderFavorites();
          }
          if (typeof showToast === "function") {
            showToast(
              isFav
                ? `⭐ ${item.symbol} をお気に入りに追加しました`
                : `🗑️ ${item.symbol} をお気に入りから解除しました`,
              isFav ? "#7dffb0" : "#ffcc66",
            );
          }
        }
      });

      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "ai-card-btn add-btn";
      addBtn.textContent = "💼 マイポートフォリオへ追加";
      addBtn.setAttribute("data-symbol", item.symbol);
      addBtn.setAttribute("data-market", item.market);
      addBtn.setAttribute(
        "data-target",
        targetPrice !== null && targetPrice > 0 ? String(targetPrice) : "100",
      );
      addBtn.setAttribute("data-weight", String(weightPct));
      // (FE-08, 2026-11-08 review) the top-level copy button guards against
      // double submits but this per-card one did not: a double click queued
      // two POSTs and the second overwrote the first's target/weight.
      // Share the in-flight flag with the toolbar button so two cards (or a
      // card + toolbar) cannot POST copy-to-my concurrently.
      addBtn.addEventListener("click", () => {
        if (addBtn.disabled) return;
        if (isCopyingPortfolio) return;
        isCopyingPortfolio = true;
        addBtn.disabled = true;
        syncActionButtonStates();
        void copyAiPortfolioToMy([item]).finally(() => {
          isCopyingPortfolio = false;
          addBtn.disabled = false;
          syncActionButtonStates();
        });
      });

      footer.appendChild(favBtn);
      footer.appendChild(addBtn);

      card.appendChild(header);
      card.appendChild(weightBar);
      card.appendChild(body);
      card.appendChild(footer);
      container.appendChild(card);
    });
  }

  function destroyAiPortfolioCharts() {
    if (aiSectorChartInstance) {
      aiSectorChartInstance.destroy();
      aiSectorChartInstance = null;
    }
    if (aiSummaryChartInstance) {
      aiSummaryChartInstance.destroy();
      aiSummaryChartInstance = null;
    }
  }

  function drawAiPortfolioCharts(portfolio) {
    if (typeof Chart === "undefined") return;
    destroyAiPortfolioCharts();

    // 1. Sector/Stock Distribution Doughnut Chart
    const sectorCanvas = document.getElementById("ai-pf-sector-canvas");
    const sectorCtx = sectorCanvas ? sectorCanvas.getContext("2d") : null;
    if (sectorCanvas && sectorCtx) {
      const items = Array.isArray(portfolio?.items) ? portfolio.items : [];
      const labels = items.map((it) => (it && it.symbol) || "");
      const dataValues = items.map((it) => {
        const rawWeight = it && typeof it === "object" ? it.weight_pct : null;
        if (
          rawWeight === null ||
          rawWeight === undefined ||
          rawWeight === "" ||
          typeof rawWeight === "boolean" ||
          typeof rawWeight === "object"
        ) {
          return 0;
        }
        const weight = Number(rawWeight);
        return Number.isFinite(weight) && weight > 0 ? weight : 0;
      });
      const centerPlugin = {
        id: "aiSectorCenterText",
        afterDraw(chart) {
          const meta = chart.getDatasetMeta(0);
          if (!meta.data || meta.data.length === 0) return;
          const { ctx } = chart;
          const x = meta.data[0].x;
          const y = meta.data[0].y;
          ctx.save();
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillStyle = "#e2e8f0";
          ctx.font = "700 15px 'Segoe UI', sans-serif";
          ctx.fillText(`${items.length}銘柄`, x, y - 7);
          ctx.fillStyle = "#94a3b8";
          ctx.font = "500 10px 'Segoe UI', sans-serif";
          ctx.fillText("配分構成", x, y + 11);
          ctx.restore();
        },
      };

      aiSectorChartInstance = new Chart(sectorCtx, {
        type: "doughnut",
        data: {
          labels: labels,
          datasets: [
            {
              data: dataValues,
              backgroundColor: items.map(
                (_, i) => AI_CHART_COLORS[i % AI_CHART_COLORS.length],
              ),
              borderWidth: 2,
              borderColor: "rgba(11, 16, 32, 0.9)",
              hoverOffset: 6,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          cutout: "62%",
          plugins: {
            legend: {
              position: "right",
              labels: {
                color: "#cbd5e1",
                font: { size: 11 },
                boxWidth: 10,
                boxHeight: 10,
                usePointStyle: true,
                pointStyle: "circle",
                padding: 12,
              },
            },
            tooltip: {
              callbacks: {
                label: (tooltipCtx) => {
                  const value = tooltipCtx.raw || 0;
                  const total = tooltipCtx.dataset.data.reduce(
                    (acc, v) => acc + (Number(v) || 0),
                    0,
                  );
                  const pct =
                    total > 0 ? ((value / total) * 100).toFixed(1) : "0.0";
                  const weight = Number(value).toFixed(1);
                  return ` ${tooltipCtx.label}: ${weight}% (構成比 ${pct}%)`;
                },
              },
              backgroundColor: "rgba(15, 23, 42, 0.95)",
              borderColor: "rgba(168, 85, 247, 0.4)",
              borderWidth: 1,
              padding: 10,
              titleColor: "#e2e8f0",
              bodyColor: "#cbd5e1",
            },
          },
        },
        plugins: [centerPlugin],
      });
    }

    // 2. Performance Simulation Line Chart
    const summaryCanvas = document.getElementById("ai-pf-summary-canvas");
    const summaryCtx = summaryCanvas ? summaryCanvas.getContext("2d") : null;
    if (summaryCanvas && aiSummaryChartInstance) {
      aiSummaryChartInstance.destroy();
      aiSummaryChartInstance = null;
    }
    if (summaryCanvas && summaryCtx) {
      const sim = computeAiSimulation(portfolio);
      const labels = [
        "1ヶ月前",
        "3週間前",
        "2週間前",
        "1週間前",
        "現在 (シミュレーション)",
      ];
      const fillGradient = summaryCtx.createLinearGradient(
        0,
        0,
        0,
        summaryCanvas.clientHeight || 240,
      );
      fillGradient.addColorStop(0, "rgba(168, 85, 247, 0.35)");
      fillGradient.addColorStop(1, "rgba(168, 85, 247, 0.02)");

      const formatYen = (value) =>
        value == null ||
        typeof value === "boolean" ||
        !Number.isFinite(Number(value))
          ? "¥--"
          : `¥${Number(value).toLocaleString()}`;

      aiSummaryChartInstance = new Chart(summaryCtx, {
        type: "line",
        data: {
          labels: labels,
          datasets: [
            {
              label: "AI仮想運用評価額",
              data: sim.points,
              borderColor: "#a855f7",
              borderWidth: 2.5,
              backgroundColor: fillGradient,
              fill: true,
              tension: 0.4,
              pointRadius: 3,
              pointHoverRadius: 6,
              pointBackgroundColor: "#a855f7",
              pointBorderColor: "#fff",
              pointBorderWidth: 1.5,
            },
            {
              label: "投資元本 (ベース)",
              data: labels.map(() => VIRTUAL_BASE_CAPITAL_JPY),
              borderColor: "rgba(148, 163, 184, 0.45)",
              borderDash: [6, 6],
              borderWidth: 1.5,
              pointRadius: 0,
              fill: false,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { intersect: false, mode: "index" },
          plugins: {
            legend: {
              display: true,
              position: "top",
              align: "end",
              labels: {
                color: "#94a3b8",
                font: { size: 10 },
                boxWidth: 14,
                boxHeight: 2,
                usePointStyle: true,
                pointStyle: "line",
              },
            },
            tooltip: {
              backgroundColor: "rgba(15, 23, 42, 0.95)",
              borderColor: "rgba(168, 85, 247, 0.4)",
              borderWidth: 1,
              padding: 10,
              titleColor: "#e2e8f0",
              bodyColor: "#cbd5e1",
              callbacks: {
                label: (tooltipCtx) => {
                  const raw = tooltipCtx.raw;
                  const value =
                    typeof raw === "boolean" ? Number.NaN : Number(raw);
                  if (!Number.isFinite(value)) {
                    return ` ${tooltipCtx.dataset.label}: --`;
                  }
                  if (tooltipCtx.datasetIndex === 1) {
                    return ` ${tooltipCtx.dataset.label}: ${formatYen(value)}`;
                  }
                  const pl = value - VIRTUAL_BASE_CAPITAL_JPY;
                  const plPct = (pl / VIRTUAL_BASE_CAPITAL_JPY) * 100;
                  const yenSign = pl > 0 ? "+" : pl < 0 ? "-" : "";
                  const pctSign = pl > 0 ? "+" : "";
                  return ` ${tooltipCtx.dataset.label}: ${formatYen(value)} (${yenSign}¥${Math.abs(pl).toLocaleString()} / ${pctSign}${plPct.toFixed(1)}%)`;
                },
              },
            },
          },
          scales: {
            x: {
              ticks: { color: "#94a3b8", font: { size: 11 } },
              grid: { display: false },
            },
            y: {
              ticks: {
                color: "#94a3b8",
                font: { size: 11 },
                callback: (value) => `¥${(Number(value) / 10000).toFixed(0)}万`,
              },
              grid: { color: "rgba(255,255,255,0.05)" },
            },
          },
        },
      });
    }
  }

  function normalizePortfolioLookupSymbol(symbol, market) {
    if (typeof normalizeSymbolForMarketClient === "function") {
      return normalizeSymbolForMarketClient(symbol, market);
    }
    const s = String(symbol ?? "")
      .trim()
      .toUpperCase();
    if (market === "jp" && /^\d{3}[0-9A-Z]$/.test(s)) return `${s}.T`;
    return s;
  }

  function findStockInState(symbol, market) {
    if (typeof state === "undefined" || !state.stocks || !symbol) return null;
    const normMarket = String(market || "")
      .trim()
      .toLowerCase();
    const list = state.stocks[normMarket] || [];
    const target = normalizePortfolioLookupSymbol(symbol, normMarket);
    if (!target) return null;
    return (
      list.find((s) => {
        if (!s || !s.symbol) return false;
        if (s.symbol === symbol || s.symbol === target) return true;
        return normalizePortfolioLookupSymbol(s.symbol, normMarket) === target;
      }) || null
    );
  }

  function showLoadingState(loading, messageText = null) {
    if (typeof isLoadingPortfolio !== "undefined") {
      isLoadingPortfolio = Boolean(loading);
    }
    syncActionButtonStates(Boolean(loading));

    const container = document.getElementById("ai-portfolio-stocks");
    if (!container) return;
    if (loading) {
      container.replaceChildren();
      // Skeleton cards give a more polished loading experience than a bare
      // spinner while the AI portfolio is being generated.
      const skeletonCount = 3;
      for (let i = 0; i < skeletonCount; i += 1) {
        const skeleton = document.createElement("div");
        skeleton.className = "ai-stock-card ai-skeleton-card";
        skeleton.setAttribute("aria-hidden", "true");
        const header = document.createElement("div");
        header.className = "ai-skeleton ai-skeleton-header";
        const bar = document.createElement("div");
        bar.className = "ai-skeleton ai-skeleton-bar";
        const line1 = document.createElement("div");
        line1.className = "ai-skeleton ai-skeleton-line";
        const line2 = document.createElement("div");
        line2.className = "ai-skeleton ai-skeleton-line short";
        const line3 = document.createElement("div");
        line3.className = "ai-skeleton ai-skeleton-line";
        skeleton.appendChild(header);
        skeleton.appendChild(bar);
        skeleton.appendChild(line1);
        skeleton.appendChild(line2);
        skeleton.appendChild(line3);
        container.appendChild(skeleton);
      }
      const statusBox = document.createElement("div");
      statusBox.className = "ai-loading-box";
      const spinner = document.createElement("div");
      spinner.className = "ai-spinner";
      const text = document.createElement("p");
      text.className = "ai-loading-text";
      text.textContent =
        messageText ||
        "🤖 AIが市場データを分析して最適ポートフォリオを構成中...";
      statusBox.appendChild(spinner);
      statusBox.appendChild(text);
      container.appendChild(statusBox);
    } else {
      container
        .querySelectorAll(".ai-skeleton-card")
        .forEach((el) => el.remove());
      container.querySelector(".ai-loading-box")?.remove();
    }
  }

  function syncActionButtonStates(loadingOverride) {
    const isBusy =
      typeof loadingOverride === "boolean"
        ? loadingOverride
        : typeof isLoadingPortfolio !== "undefined" && isLoadingPortfolio;
    const rebalanceBtn = document.getElementById("ai-pf-rebalance-btn");
    const saveBtn = document.getElementById("ai-pf-save-btn");
    const copyBtn = document.getElementById("ai-pf-copy-btn");
    if (rebalanceBtn) {
      rebalanceBtn.disabled = isBusy || !currentAiPortfolio;
    }
    const isSaving =
      typeof isSavingPortfolio !== "undefined" && isSavingPortfolio;
    const isCopying =
      typeof isCopyingPortfolio !== "undefined" && isCopyingPortfolio;
    if (saveBtn) {
      saveBtn.disabled = isBusy || isSaving || !currentAiPortfolio;
    }
    if (copyBtn) {
      copyBtn.disabled =
        isBusy ||
        isCopying ||
        !currentAiPortfolio ||
        !Array.isArray(currentAiPortfolio.items) ||
        currentAiPortfolio.items.length === 0;
    }
  }

  function getApiErrorMessage(data, fallback) {
    const candidate =
      data?.details?.reason ||
      data?.message ||
      data?.error?.message ||
      data?.error;
    return typeof candidate === "string" && candidate.trim()
      ? candidate
      : fallback;
  }

  function showAiPortfolioFailure(message) {
    if (typeof showToast === "function") {
      showToast(`⚠️ ${message}`, "#ff4d4d");
    }
  }

  function showAiPortfolioError(message, retry) {
    const container = document.getElementById("ai-portfolio-stocks");
    if (!container) return;
    container.replaceChildren();

    const box = document.createElement("div");
    box.className = "ai-error-box";
    box.setAttribute("role", "alert");

    const icon = document.createElement("div");
    icon.className = "ai-error-icon";
    icon.textContent = "🤖";
    box.appendChild(icon);

    const text = document.createElement("p");
    text.textContent = message;
    box.appendChild(text);

    const retryButton = document.createElement("button");
    retryButton.type = "button";
    retryButton.textContent = "再試行";
    retryButton.addEventListener("click", retry);
    box.appendChild(retryButton);
    container.appendChild(box);
  }

  if (
    typeof window !== "undefined" &&
    typeof window.addEventListener === "function"
  ) {
    const cleanupAiPortfolioResources = () => {
      cancelAiPortfolioRequest();
      if (savedAiPortfoliosAbortController) {
        savedAiPortfoliosAbortController.abort();
        savedAiPortfoliosAbortController = null;
      }
      savedAiPortfoliosLoading = false;
      showLoadingState(false);
      renderSavedAiPortfolios();
    };
    window.addEventListener("beforeunload", () => {
      cleanupAiPortfolioResources();
      destroyAiPortfolioCharts();
    });
    window.addEventListener("pagehide", (event) => {
      const persisted = Boolean(event?.persisted);
      suspendedAiPortfolioResume =
        persisted && isLoadingPortfolio ? activeAiPortfolioResume : null;
      suspendedSavedAiPortfoliosReload = persisted && savedAiPortfoliosLoading;
      cleanupAiPortfolioResources();
      if (!persisted) {
        destroyAiPortfolioCharts();
      }
    });
    window.addEventListener("pageshow", (event) => {
      if (!event?.persisted) return;
      savedAiPortfoliosLoading = false;
      showLoadingState(false);
      renderSavedAiPortfolios();
      if (!savedAiPortfoliosLoaded || suspendedSavedAiPortfoliosReload) {
        suspendedSavedAiPortfoliosReload = false;
        void loadSavedAiPortfolios();
      }
      const resume = suspendedAiPortfolioResume;
      suspendedAiPortfolioResume = null;
      if (resume) {
        resume();
        return;
      }
      if (currentAiPortfolio) {
        const container = document.getElementById("ai-portfolio-stocks");
        if (container && container.childNodes.length === 0) {
          renderAiPortfolio(currentAiPortfolio);
        }
        return;
      }
      const aiView = document.getElementById("ai-portfolio-view");
      if (
        aiView &&
        !aiView.classList.contains("hidden") &&
        AI_PORTFOLIO_PRESET_IDS.has(activeAiPreset)
      ) {
        void loadAiPortfolio(activeAiPreset);
      }
    });
  }
})();
