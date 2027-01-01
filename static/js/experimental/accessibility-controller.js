/**
 * accessibility-controller.js - Keyboard navigation, screen-reader mirror, and motion controls for Market Observatory.
 *
 * Provides full keyboard shortcuts, ARIA live region announcements,
 * an accessible DOM mirror table, and prefers-reduced-motion integration.
 */

(function (global) {
  "use strict";

  class AccessibilityController {
    constructor(state, elements) {
      this.state = state;
      this.els = elements || {};
      this._modalReturnFocusTarget = null;
      this._modalReturnFocusTargets = new WeakMap();
      this._unsubState = null;
      this._srTableCache = null;

      this.bindEvents();
      this.bindState();
      // subscribe() only fires on later changes, so the toggle UI would
      // contradict the renderer's initial (stored/OS) reduced-motion state.
      // Sync it once without announcing the initial state as a change.
      this.updateMotionUI(Boolean(this.state?.state?.reducedMotion), false);
    }

    bindEvents() {
      // Global keydown shortcuts
      this._keydownHandler = (e) => this.handleKeydown(e);
      window.addEventListener("keydown", this._keydownHandler);

      // Motion toggle button
      if (this.els.motionBtn) {
        this._onMotionClick = () => {
          this.state.toggleReducedMotion();
        };
        this.els.motionBtn.addEventListener("click", this._onMotionClick);
      }

      // Pause toggle button
      if (this.els.pauseBtn) {
        this._onPauseClick = () => {
          this.state.togglePause();
        };
        this.els.pauseBtn.addEventListener("click", this._onPauseClick);
      }

      // Help modal toggle button
      if (this.els.helpBtn) {
        this._onHelpClick = () => {
          this.openHelpModal();
        };
        this.els.helpBtn.addEventListener("click", this._onHelpClick);
      }

      if (this.els.helpCloseBtn) {
        this._onHelpCloseClick = () => {
          this.closeHelpModal();
        };
        this.els.helpCloseBtn.addEventListener("click", this._onHelpCloseClick);
      }

      // Listen for system prefers-reduced-motion changes
      if (window.matchMedia) {
        this._motionMediaQuery = window.matchMedia(
          "(prefers-reduced-motion: reduce)",
        );
        this._motionListener = (e) => {
          let hasStoredPreference = false;
          try {
            hasStoredPreference =
              localStorage.getItem("mns_observatory_reduced_motion") !== null;
          } catch (_e) {
            // Storage can be unavailable in restricted browser contexts.
          }
          if (!hasStoredPreference) {
            this.state.set({ reducedMotion: e.matches });
          }
        };
        try {
          this._motionMediaQuery.addEventListener(
            "change",
            this._motionListener,
          );
        } catch (_e) {
          this._motionMediaQuery.addListener(this._motionListener);
        }
      }
    }

    bindState() {
      this._unsubState = this.state.subscribe((key, val, data) => {
        if (key === "stocks" || key === "selectedSymbol") {
          this.updateScreenReaderTable(data);
          if (key === "selectedSymbol") {
            this.announce(`基準銘柄が ${val} に設定されました`);
          }
        } else if (key === "paused") {
          this.updatePauseUI(val);
        } else if (key === "reducedMotion") {
          this.updateMotionUI(val);
        }
      });
    }

    destroy() {
      if (typeof this._unsubState === "function") {
        this._unsubState();
        this._unsubState = null;
      }
      this._srTableCache = null;
      window.removeEventListener("keydown", this._keydownHandler);
      if (this.els.motionBtn && this._onMotionClick) {
        this.els.motionBtn.removeEventListener("click", this._onMotionClick);
        this._onMotionClick = null;
      }
      if (this.els.pauseBtn && this._onPauseClick) {
        this.els.pauseBtn.removeEventListener("click", this._onPauseClick);
        this._onPauseClick = null;
      }
      if (this.els.helpBtn && this._onHelpClick) {
        this.els.helpBtn.removeEventListener("click", this._onHelpClick);
        this._onHelpClick = null;
      }
      if (this.els.helpCloseBtn && this._onHelpCloseClick) {
        this.els.helpCloseBtn.removeEventListener(
          "click",
          this._onHelpCloseClick,
        );
        this._onHelpCloseClick = null;
      }
      if (this._announceRafId && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(this._announceRafId);
        this._announceRafId = null;
      }
      if (this._announceTimerId) {
        clearTimeout(this._announceTimerId);
        this._announceTimerId = null;
      }
      if (this._motionMediaQuery && this._motionListener) {
        try {
          this._motionMediaQuery.removeEventListener(
            "change",
            this._motionListener,
          );
        } catch (_e) {
          this._motionMediaQuery.removeListener(this._motionListener);
        }
      }
    }

    handleKeydown(e) {
      if (e.isComposing || e.keyCode === 229) return;
      const openModal = this.getOpenModal();
      if (openModal) {
        if (e.key === "Escape") {
          if (openModal === this.els.searchModal) {
            this.closeSearchModal();
          } else if (openModal === this.els.aiDiveOverlay) {
            this.state.closeAiDive();
          } else {
            this.closeHelpModal();
          }
          e.preventDefault();
          return;
        }
        if (e.key === "Tab") {
          this.trapModalFocus(e, openModal);
        }
        // While a modal is open, do not let page-level shortcuts affect
        // controls behind it (including when focus is in a text input).
        return;
      }

      // Don't intercept keyboard shortcuts when focus is in an editable
      // field, or on a natively interactive control where Space / Enter /
      // Arrow keys already have meaning (buttons, links, sliders, tabs).
      // Without this guard, pressing Space on a focused HUD button or
      // Arrow keys on the timeline slider would trigger the global shortcut
      // instead of activating the control. Editable roles are also excluded
      // so combobox / searchbox widgets keep their native behavior.
      const activeEl = document.activeElement;
      const tag = activeEl ? activeEl.tagName.toLowerCase() : "";
      const inputType =
        tag === "input" ? String(activeEl.type || "text").toLowerCase() : "";
      const isEditableField =
        tag === "textarea" ||
        tag === "select" ||
        (tag === "input" &&
          !["range", "button", "checkbox", "radio", "submit", "reset"].includes(
            inputType,
          ));
      if (isEditableField) {
        return;
      }
      if (activeEl && typeof activeEl.closest === "function") {
        if (
          activeEl.closest(
            'button, a[href], input, textarea, select, canvas, summary, [role="application"], [role="button"], [role="link"], [role="tab"], [role="combobox"], [role="searchbox"], [role="listbox"], [role="option"], [contenteditable="true"]',
          )
        ) {
          // Single-character shortcuts (Space/Enter/arrows/d/c/m/h//) must not
          // steal activation keys from focused controls. Explicit keyboard
          // shortcuts that require a modifier (Ctrl/⌘+K) and Escape when
          // canceling Connect Mode remain available even when canvas/toggle
          // buttons hold focus.
          const isModifierShortcut =
            (e.key === "k" || e.key === "K") && (e.ctrlKey || e.metaKey);
          const isConnectModeEscape =
            e.key === "Escape" &&
            (this.state.state.isConnectMode ||
              this.state.state.connectedSymbols.length > 0);
          if (!isModifierShortcut && !isConnectModeEscape) {
            return;
          }
        }
      }

      const isMetaK =
        (e.key === "k" || e.key === "K") &&
        (e.ctrlKey || e.metaKey) &&
        !e.altKey;
      if (!isMetaK && (e.ctrlKey || e.metaKey || e.altKey)) {
        return;
      }

      switch (e.key) {
        case "Escape":
          if (
            this.state.state.isConnectMode ||
            this.state.state.connectedSymbols.length > 0
          ) {
            this.state.clearConnectedSymbols();
            this.state.toggleConnectMode(false);
            e.preventDefault();
          }
          break;

        case "/":
          e.preventDefault();
          this.openSearchModal();
          break;

        case "k":
        case "K":
          if (e.ctrlKey || e.metaKey) {
            e.preventDefault();
            this.openSearchModal();
          }
          break;

        case " ":
          // Space: Pause/Resume animation
          e.preventDefault();
          this.state.togglePause();
          break;

        case "d":
        case "D":
          // Open AI Dive
          e.preventDefault();
          this.state.openAiDive();
          break;

        case "c":
        case "C":
          // Toggle Constellation mode
          e.preventDefault();
          this.state.toggleConnectMode();
          break;

        case "m":
        case "M":
          // Toggle Reduced Motion
          e.preventDefault();
          this.state.toggleReducedMotion();
          break;

        case "h":
        case "H":
        case "?":
          // Open Shortcuts Help
          e.preventDefault();
          this.openHelpModal();
          break;

        case "ArrowRight":
        case "ArrowDown":
          // Cycle to next stock
          e.preventDefault();
          this.cycleSelectedStock(1);
          break;

        case "ArrowLeft":
        case "ArrowUp":
          // Cycle to previous stock
          e.preventDefault();
          this.cycleSelectedStock(-1);
          break;

        case "Enter":
          // Keyboard equivalent of center-drop: focus current selected as center
          if (this.state.state.selectedSymbol) {
            e.preventDefault();
            this.state.setSelectedSymbol(this.state.state.selectedSymbol);
            this.announce(
              `基準銘柄 ${this.state.state.selectedSymbol} を中央に設定しました。Enterで再確定、DでAI Diveを開けます。`,
            );
          }
          break;

        default:
          break;
      }
    }

    getOpenModal() {
      return [
        this.els.searchModal,
        this.els.aiDiveOverlay,
        this.els.helpModal,
      ].find(
        (modal) =>
          modal &&
          !modal.classList.contains("hidden") &&
          modal.getAttribute("aria-hidden") !== "true",
      );
    }

    isModalFocusableVisible(element, modal) {
      if (!element) return false;
      if (
        element.hasAttribute?.("inert") ||
        element.hasAttribute?.("hidden") ||
        element.classList?.contains("hidden")
      ) {
        return false;
      }
      if (
        element.style?.display === "none" ||
        element.style?.visibility === "hidden"
      ) {
        return false;
      }
      if (typeof global.getComputedStyle === "function") {
        try {
          const computed = global.getComputedStyle(element);
          if (
            computed &&
            (computed.display === "none" || computed.visibility === "hidden")
          ) {
            return false;
          }
          if (
            "offsetParent" in element &&
            element.offsetParent === null &&
            computed?.position !== "fixed" &&
            element !== modal
          ) {
            return false;
          }
        } catch {
          // Ignore non-DOM mock elements that reject getComputedStyle
        }
      } else if ("offsetParent" in element && element.offsetParent === null) {
        return false;
      }
      let cur = element.parentElement;
      while (cur && cur !== modal) {
        if (
          cur.hasAttribute?.("hidden") ||
          cur.hasAttribute?.("inert") ||
          cur.classList?.contains("hidden") ||
          cur.getAttribute?.("aria-hidden") === "true" ||
          cur.style?.display === "none" ||
          cur.style?.visibility === "hidden"
        ) {
          return false;
        }
        cur = cur.parentElement;
      }
      return true;
    }

    trapModalFocus(event, modal) {
      const focusable = Array.from(
        modal.querySelectorAll(
          'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      ).filter((element) => this.isModalFocusableVisible(element, modal));
      if (!focusable.length) {
        event.preventDefault();
        modal.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;
      const isOutsideOrRoot =
        active === modal ||
        (typeof modal.contains === "function"
          ? !modal.contains(active)
          : !focusable.includes(active));
      if (isOutsideOrRoot) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
        return;
      }
      if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    }

    captureModalReturnFocus(modal) {
      if (modal && !modal.contains(document.activeElement)) {
        const target = document.activeElement;
        if (this._modalReturnFocusTargets) {
          this._modalReturnFocusTargets.set(modal, target);
        }
        this._modalReturnFocusTarget = target;
      }
    }

    restoreModalFocus(modal = null) {
      const perModalTarget =
        modal && this._modalReturnFocusTargets
          ? this._modalReturnFocusTargets.get(modal)
          : null;
      const returnFocusTarget = perModalTarget || this._modalReturnFocusTarget;
      if (modal && this._modalReturnFocusTargets) {
        this._modalReturnFocusTargets.delete(modal);
      }
      if (!modal || returnFocusTarget === this._modalReturnFocusTarget) {
        this._modalReturnFocusTarget = null;
      }
      if (returnFocusTarget && document.contains(returnFocusTarget)) {
        returnFocusTarget.focus();
      }
    }

    cycleSelectedStock(direction) {
      const stocks = this.state.state.stockList;
      if (!stocks || !stocks.length) return;

      const current = this.state.state.selectedSymbol;
      let idx = stocks.findIndex((s) => s.symbol === current);
      if (idx === -1) idx = 0;

      const nextIdx = (idx + direction + stocks.length) % stocks.length;
      this.state.setSelectedSymbol(stocks[nextIdx].symbol);
    }

    announce(message) {
      if (!this.els.liveRegion || !message) return;
      this.els.liveRegion.textContent = "";
      if (this._announceRafId && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(this._announceRafId);
        this._announceRafId = null;
      }
      if (this._announceTimerId) {
        clearTimeout(this._announceTimerId);
        this._announceTimerId = null;
      }
      const applyMessage = () => {
        this._announceRafId = null;
        this._announceTimerId = null;
        if (this.els.liveRegion) {
          this.els.liveRegion.textContent = message;
        }
      };
      if (typeof requestAnimationFrame === "function") {
        this._announceRafId = requestAnimationFrame(applyMessage);
      } else {
        this._announceTimerId = setTimeout(applyMessage, 16);
      }
    }

    updatePauseUI(isPaused) {
      if (!this.els.pauseBtn) return;
      this.els.pauseBtn.classList.toggle("active", isPaused);
      this.els.pauseBtn.setAttribute("aria-pressed", String(isPaused));
      this.els.pauseBtn.title = isPaused
        ? "アニメーションを再開 (Space)"
        : "アニメーションを一時停止 (Space)";
      const icon = this.els.pauseBtn.querySelector(".btn-icon");
      if (icon) icon.textContent = isPaused ? "▶️" : "⏸";
      this.announce(
        isPaused
          ? "アニメーションが一時停止されました"
          : "アニメーションが再開されました",
      );
    }

    updateMotionUI(isReduced, announceChange = true) {
      if (!this.els.motionBtn) return;
      this.els.motionBtn.classList.toggle("active", isReduced);
      this.els.motionBtn.setAttribute("aria-pressed", String(isReduced));
      this.els.motionBtn.title = isReduced
        ? "モーション効果を標準に戻す (M)"
        : "モーションを軽減する (M)";
      const icon = this.els.motionBtn.querySelector(".btn-icon");
      if (icon) icon.textContent = isReduced ? "⚡" : "✨";
      if (!announceChange) return;
      this.announce(
        isReduced
          ? "モーション軽減が有効になりました"
          : "標準アニメーションが有効になりました",
      );
    }

    updateScreenReaderTable(data) {
      const tableContainer = this.els.srTableContainer;
      if (!tableContainer) return;
      const stocks = data.stockList || [];
      const selectedSymbol = data.selectedSymbol || "";
      const cached = this._srTableCache;
      const cacheValid =
        cached &&
        cached.stockList === stocks &&
        cached.table.isConnected !== false &&
        (typeof tableContainer.contains !== "function" ||
          tableContainer.contains(cached.table));

      if (cacheValid) {
        // FE-04: arrow-key selection changes only move the highlight; rebuilding
        // the whole table per keypress churned thousands of nodes on the same
        // thread as the 60 fps orbit render loop. Patch caption/rows in place
        // and rebuild only when the stock list itself was replaced.
        cached.caption.textContent = `現在選択中の基準銘柄: ${selectedSymbol || "未選択"}`;
        for (const row of cached.rows) {
          const isSelected = row.symbol === selectedSymbol;
          row.tr.className = isSelected ? "sr-selected-row" : "";
          row.positionCell.textContent = isSelected
            ? "中央（基準銘柄）"
            : row.tierLabel;
        }
        return;
      }

      tableContainer.textContent = "";

      const table = document.createElement("table");
      table.setAttribute("role", "table");
      table.setAttribute("aria-label", "市場観測所 軌道銘柄一覧");

      const caption = document.createElement("caption");
      caption.textContent = `現在選択中の基準銘柄: ${selectedSymbol || "未選択"}`;
      table.appendChild(caption);

      const thead = document.createElement("thead");
      const hRow = document.createElement("tr");
      ["銘柄コード", "名称", "株価", "騰落率", "時価総額", "軌道位置"].forEach(
        (text) => {
          const th = document.createElement("th");
          th.setAttribute("scope", "col");
          th.textContent = text;
          hRow.appendChild(th);
        },
      );
      thead.appendChild(hRow);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      const rows = [];

      for (const st of stocks) {
        const tr = document.createElement("tr");
        if (st.symbol === selectedSymbol) {
          tr.className = "sr-selected-row";
        }

        const tdSym = document.createElement("td");
        tdSym.textContent = st.symbol;

        const tdName = document.createElement("td");
        tdName.textContent = st.displayName || st.name || st.symbol;

        const tdPrice = document.createElement("td");
        tdPrice.textContent =
          st.price > 0
            ? global.ObservatoryDataAdapter.formatPrice(st.price, st)
            : "--";

        const tdChg = document.createElement("td");
        const chg = Number.isFinite(st.changePercent) ? st.changePercent : 0;
        const sign = chg >= 0 ? "+" : "";
        tdChg.textContent = `${sign}${chg.toFixed(2)}%`;

        const tdCap = document.createElement("td");
        tdCap.textContent =
          st.marketCap > 0
            ? global.ObservatoryDataAdapter.formatMarketCap(st.marketCap, st)
            : "--";

        const tdPos = document.createElement("td");
        const tierLabel = st.tier || "軌道上";
        tdPos.textContent =
          st.symbol === selectedSymbol ? "中央（基準銘柄）" : tierLabel;

        tr.appendChild(tdSym);
        tr.appendChild(tdName);
        tr.appendChild(tdPrice);
        tr.appendChild(tdChg);
        tr.appendChild(tdCap);
        tr.appendChild(tdPos);
        tbody.appendChild(tr);
        rows.push({
          tr,
          symbol: st.symbol,
          positionCell: tdPos,
          tierLabel,
        });
      }

      table.appendChild(tbody);
      tableContainer.appendChild(table);
      this._srTableCache = { stockList: stocks, table, caption, rows };
    }

    openHelpModal() {
      if (!this.els.helpModal) return;
      this.captureModalReturnFocus(this.els.helpModal);
      this.els.helpModal.classList.remove("hidden");
      this.els.helpModal.setAttribute("aria-hidden", "false");
      this.els.helpModal.removeAttribute("inert");
      const closeBtn = this.els.helpModal.querySelector(
        "#shortcuts-help-close",
      );
      if (closeBtn) closeBtn.focus();
    }

    closeHelpModal() {
      if (!this.els.helpModal) return;
      if (
        document.activeElement &&
        this.els.helpModal.contains(document.activeElement) &&
        typeof document.activeElement.blur === "function"
      ) {
        document.activeElement.blur();
      }
      this.els.helpModal.classList.add("hidden");
      this.els.helpModal.setAttribute("aria-hidden", "true");
      this.els.helpModal.setAttribute("inert", "");
      this.restoreModalFocus(this.els.helpModal);
    }

    openSearchModal() {
      if (!this.els.searchModal) return;
      this.captureModalReturnFocus(this.els.searchModal);
      this.els.searchModal.classList.remove("hidden");
      this.els.searchModal.setAttribute("aria-hidden", "false");
      this.els.searchModal.removeAttribute("inert");
      if (this.els.searchInput) {
        this.els.searchInput.value = "";
        // 結果リスト(リストボックス)が開くことを combobox 契約で告知する。
        // onSearchInput("") がトップ候補を即描画するため、ここで展開済みに。
        this.els.searchInput.setAttribute("aria-expanded", "true");
        this.els.searchInput.focus();
        if (typeof this.els.onSearchInput === "function") {
          this.els.onSearchInput("");
        }
      }
    }

    closeSearchModal() {
      if (!this.els.searchModal) return;
      if (
        document.activeElement &&
        this.els.searchModal.contains(document.activeElement) &&
        typeof document.activeElement.blur === "function"
      ) {
        document.activeElement.blur();
      }
      this.els.searchModal.classList.add("hidden");
      this.els.searchModal.setAttribute("aria-hidden", "true");
      this.els.searchModal.setAttribute("inert", "");
      if (this.els.searchInput) {
        this.els.searchInput.setAttribute("aria-expanded", "false");
        this.els.searchInput.removeAttribute("aria-activedescendant");
      }
      this.restoreModalFocus(this.els.searchModal);
    }
  }

  global.AccessibilityController = AccessibilityController;
})(typeof window !== "undefined" ? window : this);
