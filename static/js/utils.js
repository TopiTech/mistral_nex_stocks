// #region Security Utilities

// --- DOM Cache Helper ---
const DOM = {
  get(id) {
    // Directly retrieve element without caching to avoid stale references
    return document.getElementById(id);
  },
};
window.DOM = DOM;

// --- Security Utilities ---
// sanitizeHTML removed due to potential XSS vulnerability if misused. DOM API (textContent) is preferred.

/**
 * シンボル入力を検証
 * @param {string} symbol - 検証対象のシンボル
 * @returns {Object} {valid: boolean, value?: string, error?: string}
 */
function validateSymbol(symbol) {
  if (!symbol || typeof symbol !== "string") {
    return { valid: false, error: "シンボルを入力してください" };
  }

  const trimmed = symbol.trim().toUpperCase();

  if (trimmed.length < 1 || trimmed.length > 15) {
    return { valid: false, error: "シンボルは1-15文字である必要があります" };
  }

  if (!/^[A-Z0-9^][A-Z0-9._\-^=]{0,14}$/.test(trimmed)) {
    return { valid: false, error: "無効なシンボル形式です" };
  }

  // 安全でない文字のチェック
  if (/[/\\\0]|\.\./.test(trimmed)) {
    return { valid: false, error: "安全でない文字が含まれています" };
  }

  return { valid: true, value: trimmed };
}

/**
 * 数値入力を検証
 * @param {string|number} value - 検証対象の値
 * @param {number} min - 最小値
 * @param {number} max - 最大値
 * @returns {Object} {valid: boolean, value?: number, error?: string}
 */
function validateNumberInput(value, min, max) {
  // parseFloat の前方一致許容("10abc"→10)を排除し、完全一致の数値文字列
  // のみ受理する。min/max が数値で与えられない場合は範囲検証が不能なので
  // 不正扱いにする。
  const raw = typeof value === "number" ? value : String(value ?? "").trim();
  const num = typeof raw === "number" ? raw : raw === "" ? NaN : Number(raw);

  if (!Number.isFinite(num)) {
    return { valid: false, error: "有効な数値を入力してください" };
  }

  if (typeof min !== "number" || typeof max !== "number" || min > max) {
    return { valid: false, error: "有効な数値を入力してください" };
  }

  if (num < min || num > max) {
    return { valid: false, error: `${min}から${max}の間で入力してください` };
  }

  return { valid: true, value: num };
}

/**
 * テキスト入力をサニタイズ（制御文字の除去およびトリム・長さを制限）
 * NOTE: HTMLエスケープは行わないため、DOM挿入時は textContent を使用してください。
 * @param {string} text - サニタイズ対象のテキスト
 * @param {number} maxLength - 最大長
 * @returns {string} サニタイズされたテキスト
 */
function sanitizeTextInput(text, maxLength = 1000) {
  if (!text || typeof text !== "string") {
    return "";
  }

  // 制御文字の削除（改行とタブは許可）
  // (M36) このサニタイザーは制御文字の「除去」自体が目的であるため、
  // no-control-regex は意図した検出として本行のみ無効化する。文字クラスは
  // 制御文字を含まなければ本 goal の契約を満たせない。
  // eslint-disable-next-line no-control-regex
  const controlChars = /[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/g;
  const withoutControlChars = text.replace(controlChars, "");

  // 除去してからトリム・切り詰めを行う。先に長さで切ると、制御文字だけの
  // 前方部分が長さ予算を消費し、後続の有効なテキストが失われる。
  const trimmed = withoutControlChars.trim();
  if (trimmed.length <= maxLength) {
    return trimmed;
  }

  // UTF-16 コードユニットではなくコードポイント単位で切り詰める。
  // ユニット単位の cut はサロゲートペアを分割し、単独サロゲート
  // (Unicode スカラー値ではない) を生成する。JSON.stringify はそれを
  // そのまま送信でき、下流の UTF-8 エンコーダはすべて拒否する。
  const kept = [];
  for (const char of trimmed) {
    if (kept.length >= maxLength) break;
    kept.push(char);
  }
  return kept.join("");
}

function _normalizeHexColor(value) {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  if (/^#[0-9A-Fa-f]{6}$/.test(trimmed)) return trimmed.toLowerCase();
  const shortMatch = /^#([0-9A-Fa-f]{3})$/.exec(trimmed);
  if (shortMatch) {
    const [r, g, b] = shortMatch[1];
    return `#${r}${r}${g}${g}${b}${b}`.toLowerCase();
  }
  return "";
}

function isValidHexColor(value) {
  return typeof value === "string" && /^#[0-9A-Fa-f]{6}$/.test(value.trim());
}

function sanitizeHexColor(value, fallback = "#6bb6ff") {
  return _normalizeHexColor(value) || fallback;
}

/**
 * Formats PTS price values only when positive and finite; non-numeric,
 * non-positive, or placeholder values return "" so callers hide the badge.
 */
function formatPtsPriceText(rawPrice, stockCtx) {
  if (
    rawPrice === null ||
    rawPrice === undefined ||
    typeof rawPrice === "boolean"
  ) {
    return "";
  }
  let num;
  if (typeof rawPrice === "number") {
    num = rawPrice;
  } else if (typeof rawPrice === "string") {
    const trimmed = rawPrice.trim();
    if (!trimmed || !DECIMAL_NUMBER_PATTERN.test(trimmed)) return "";
    num = Number(trimmed);
  } else {
    return "";
  }
  if (!Number.isFinite(num) || num <= 0) return "";
  return typeof formatPrice === "function"
    ? `PTS ${formatPrice(num, stockCtx)}`
    : `PTS ${num}`;
}

function clearLegacyApiKeyStorage() {
  ["MISTRAL_API_KEY", "LANGSEARCH_API_KEY", "TAVILY_API_KEY"].forEach((key) => {
    try {
      sessionStorage.removeItem(key);
    } catch {
      // Ignore storage access failures in restricted browser contexts.
    }
    try {
      localStorage.removeItem(key);
    } catch {
      // Ignore storage access failures in restricted browser contexts.
    }
  });
}

const toFiniteNumber = (value, fallback = 0) => {
  if (
    value === null ||
    value === undefined ||
    typeof value === "boolean" ||
    (typeof value === "string" && value.trim() === "")
  ) {
    return fallback;
  }
  const num = Number(value);
  return Number.isFinite(num) ? num : fallback;
};

// ユーザー入力専用: Number() は "0x10"/"0b1"/"1e3" など JS リテラル文法も
// 受け付けてしまうため、十進数の形をしていることを先に検証する。
const DECIMAL_NUMBER_PATTERN = /^[+-]?(?:\d+(?:\.\d*)?|\.?\d+)$/;

function parseRequiredNonNegativeNumber(value, label) {
  const raw = String(value ?? "").trim();
  if (!raw) return { ok: false, error: `${label}を入力してください` };
  if (!DECIMAL_NUMBER_PATTERN.test(raw)) {
    return { ok: false, error: `${label}は数値で入力してください` };
  }
  const num = Number(raw);
  if (!Number.isFinite(num))
    return { ok: false, error: `${label}は数値で入力してください` };
  if (num < 0) return { ok: false, error: `${label}は0以上で入力してください` };
  return { ok: true, value: num };
}

function parseOptionalNonNegativeNumber(value, label) {
  const raw = String(value ?? "").trim();
  if (!raw) return { ok: true, value: null };
  if (!DECIMAL_NUMBER_PATTERN.test(raw)) {
    return { ok: false, error: `${label}は数値で入力してください` };
  }
  const num = Number(raw);
  if (!Number.isFinite(num))
    return { ok: false, error: `${label}は数値で入力してください` };
  if (num < 0) return { ok: false, error: `${label}は0以上で入力してください` };
  return { ok: true, value: num };
}

/* --- Button Loading Helpers (Prevent XSS) --- */
function setButtonLoading(btn, loadingText) {
  if (!btn) return;
  // dataset は空文字も正当な保存値なので、truthiness でなく存在で判定する
  // (2回目の呼出でスピナーテキストを original として上書きするのを防ぐ)。
  if (!("originalText" in btn.dataset)) {
    btn.dataset.originalText = btn.textContent || "";
    // textContent で消すとアイコン span 等の子ノードが失われるため、実ノード
    // を保持して resetButton でそのまま復元する(例: newsRefreshBtn の更新アイコン)。
    btn._originalChildNodes = Array.from(btn.childNodes || []);
  }
  btn.disabled = true;
  btn.textContent = "";
  const spinner = document.createElement("span");
  spinner.className = "loading-spinner";
  btn.appendChild(spinner);
  const textNode = document.createTextNode(loadingText);
  btn.appendChild(textNode);
}

function resetButton(btn) {
  if (!btn) return;
  btn.disabled = false;
  if (
    Array.isArray(btn._originalChildNodes) &&
    typeof btn.replaceChildren === "function"
  ) {
    const originalNodes = btn._originalChildNodes;
    btn._originalChildNodes = null;
    btn.replaceChildren(...originalNodes);
    delete btn.dataset.originalText;
    return;
  }
  // setButtonLoading を通っていないボタンは既存ラベルを消さない。
  if ("originalText" in btn.dataset) {
    btn.textContent = btn.dataset.originalText || "";
    delete btn.dataset.originalText;
  }
}

/* --- Modal & Drawer Scroll Lock Helpers --- */
// offsetParent is null for position:fixed descendants, so visibility must be
// resolved via computed style + bounding rect instead.
function isEffectivelyVisible(el) {
  if (!el || typeof el.getBoundingClientRect !== "function") return false;
  if (el.hasAttribute?.("hidden") || el.closest?.("[hidden]")) return false;
  if (
    typeof window !== "undefined" &&
    typeof window.getComputedStyle === "function"
  ) {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
  } else if (el.offsetParent === null && el !== document.body) {
    return false;
  }
  const rect = el.getBoundingClientRect();
  return rect.width > 0 || rect.height > 0;
}

function lockBodyScroll() {
  if (!document.body._modalOpenCount) document.body._modalOpenCount = 0;
  document.body._modalOpenCount++;
  document.body.style.overflow = "hidden";
}

function unlockBodyScroll() {
  if (document.body._modalOpenCount) {
    document.body._modalOpenCount--;
    if (document.body._modalOpenCount <= 0) {
      document.body._modalOpenCount = 0;
      document.body.style.overflow = "";
    }
  } else {
    document.body.style.overflow = "";
  }
}

/* --- Modal Helpers --- */
function openModal(modalId, onOpenCallback) {
  const modal = DOM.get(modalId);
  if (!modal) return;
  // 既に開いているモーダルの再オープンではスクロールロックを重複取得しない
  // (参照カウントが過剰加算され、単一クローズで解除しきれなくなるのを防ぐ)。
  const wasOpen = modal.classList.contains("show");
  if (modal._keydownHandler) {
    modal.removeEventListener("keydown", modal._keydownHandler);
    modal._keydownHandler = null;
  }
  if (
    !wasOpen &&
    document.activeElement &&
    !modal.contains?.(document.activeElement)
  ) {
    modal._previousFocus = document.activeElement;
  }
  modal.removeAttribute("inert");
  modal.setAttribute("aria-hidden", "false");
  modal.classList.remove("hidden");
  modal.classList.add("show");
  modal.style.display = "flex";
  if (!wasOpen) lockBodyScroll();
  if (typeof onOpenCallback === "function") {
    onOpenCallback(modal);
  }
  const getFocusableElements = () =>
    Array.from(
      modal.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ),
    ).filter(
      (el) =>
        isEffectivelyVisible(el) &&
        !el.hasAttribute?.("inert") &&
        !el.closest?.("[inert]"),
    );

  if (!modal.hasAttribute("tabindex")) {
    modal.setAttribute("tabindex", "-1");
  }
  const focusable = getFocusableElements();
  if (focusable.length > 0) {
    focusable[0].focus();
  } else {
    modal.focus();
  }
  modal._keydownHandler = (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") {
      if (typeof window.closeTopmostOverlayOnEscape === "function") {
        window.closeTopmostOverlayOnEscape(event);
      } else {
        event.preventDefault();
        event.stopPropagation();
        closeModal(modalId);
      }
      return;
    }
    if (event.key !== "Tab") return;
    const elements = getFocusableElements();
    if (!elements.length) return;
    const first = elements[0];
    const last = elements[elements.length - 1];
    const isOutsideOrContainer =
      !modal.contains(document.activeElement) ||
      document.activeElement === modal;
    if (
      event.shiftKey &&
      (document.activeElement === first || isOutsideOrContainer)
    ) {
      event.preventDefault();
      last.focus();
    } else if (
      !event.shiftKey &&
      (document.activeElement === last || isOutsideOrContainer)
    ) {
      event.preventDefault();
      first.focus();
    }
  };
  modal.addEventListener("keydown", modal._keydownHandler);
}

function closeModal(modalId) {
  const modal = DOM.get(modalId);
  if (!modal) return;
  // 開いていないモーダルのクローズではロックを解放しない(他モーダルの
  // 参照カウントを誤って減らしてスクロールロックを外すのを防ぐ)。
  const wasOpen = modal.classList.contains("show");
  if (modal._keydownHandler) {
    modal.removeEventListener("keydown", modal._keydownHandler);
    modal._keydownHandler = null;
  }
  if (modal.contains(document.activeElement)) {
    document.activeElement.blur();
  }
  modal.classList.remove("show");
  modal.classList.add("hidden");
  modal.style.display = "none";
  modal.setAttribute("aria-hidden", "true");
  modal.setAttribute("inert", "");
  if (wasOpen) unlockBodyScroll();
  const prevFocus = modal._previousFocus;
  if (
    prevFocus &&
    typeof prevFocus.focus === "function" &&
    prevFocus.isConnected !== false
  ) {
    prevFocus.focus();
  } else if (wasOpen && typeof document !== "undefined") {
    const fallback = document.querySelector?.(
      "#searchInput, .main-header a, .main-header button, main a, main button",
    );
    if (fallback && typeof fallback.focus === "function") {
      fallback.focus();
    }
  }
  modal._previousFocus = null;
}

// #endregion Security Utilities

// #region Logger
// --- Logger ---
class Logger {
  constructor(module) {
    this.module = module;
    this.enabled = false;
    try {
      this.enabled = localStorage.getItem("debugEnabled") === "true";
    } catch (_e) {
      // Storage can be unavailable in restricted browser contexts.
    }
    // 機密情報を検出するパターン
    this.sensitivePatterns = [
      /api[_-]?key['"]?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s'"]+)/gi,
      /token['"]?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s'"]+)/gi,
      /password['"]?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s'"]+)/gi,
      /authorization['"]?\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?(?:"[^"]*"|'[^']*'|[^\s'"]+)/gi,
      /secret['"]?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s'"]+)/gi,
    ];
  }

  _sanitizeString(str) {
    let sanitized = str.replace(
      /\b((?:bearer|basic)\s+)[^\s'",;]+/gi,
      "$1[REDACTED]",
    );
    this.sensitivePatterns.forEach((pattern) => {
      sanitized = sanitized.replace(pattern, "[REDACTED]");
    });
    return sanitized;
  }

  _isSensitiveKey(key) {
    if (typeof key !== "string") return false;
    const normalized = key.trim().toLowerCase().replace(/-/g, "_");
    if (!normalized) return false;
    if (
      normalized.startsWith("has_") ||
      normalized.startsWith("is_") ||
      normalized === "request_token" ||
      normalized.endsWith("_len") ||
      normalized.endsWith("_length") ||
      normalized.endsWith("_count") ||
      normalized.endsWith("_timeout") ||
      normalized.endsWith("_ms")
    ) {
      return false;
    }
    if (
      /^(?:api_?key|x_api_key|authorization|auth_header|password|passwd|pwd|secret(?:_key)?|access_token|refresh_token|id_token|client_secret|session_secret|private_key|csrf_token|shutdown_token|extension_token|x_mns_(?:shutdown|extension)_token|token|credential|credentials|mistral_api_key|tavily_api_key|langsearch_api_key)$/.test(
        normalized,
      )
    ) {
      return true;
    }
    return /(?:^|_)(?:api_?key|secret|password|passwd|pwd|token|credential|authorization)$/.test(
      normalized,
    );
  }

  _sanitizeValue(value, seen, depth = 0) {
    if (value === null || value === undefined) return value;
    if (typeof value === "string") return this._sanitizeString(value);
    if (typeof value === "bigint") return String(value);
    if (typeof value !== "object") return value;
    if (seen.has(value)) return "[Circular]";
    if (depth >= 12) return "[MaxDepth]";
    seen.add(value);
    try {
      if (value instanceof Error) {
        const sanitizedError = {
          name: value.name,
          message:
            typeof value.message === "string"
              ? this._sanitizeString(value.message)
              : value.message,
          stack:
            typeof value.stack === "string"
              ? this._sanitizeString(value.stack)
              : value.stack,
        };
        if ("cause" in value && value.cause !== undefined) {
          sanitizedError.cause = this._sanitizeValue(
            value.cause,
            seen,
            depth + 1,
          );
        }
        for (const key of Object.keys(value)) {
          sanitizedError[key] = this._isSensitiveKey(key)
            ? "[REDACTED]"
            : this._sanitizeValue(value[key], seen, depth + 1);
        }
        return sanitizedError;
      }
      if (value instanceof Date) {
        return Number.isNaN(value.getTime())
          ? "[Invalid Date]"
          : value.toISOString();
      }
      if (value instanceof RegExp) {
        return String(value);
      }
      if (Array.isArray(value)) {
        return value.map((item) => this._sanitizeValue(item, seen, depth + 1));
      }
      const out = {};
      for (const [k, v] of Object.entries(value)) {
        if (
          this._isSensitiveKey(k) &&
          v !== null &&
          v !== undefined &&
          typeof v !== "boolean"
        ) {
          out[k] =
            typeof v === "object"
              ? this._sanitizeValue(v, seen, depth + 1)
              : "[REDACTED]";
        } else {
          out[k] = this._sanitizeValue(v, seen, depth + 1);
        }
      }
      return out;
    } catch {
      return "[unserializable object]";
    } finally {
      seen.delete(value);
    }
  }

  /**
   * 機密情報をマスクしてログ出力
   */
  _sanitize(args) {
    const seen = new WeakSet();
    return args.map((arg) => this._sanitizeValue(arg, seen, 0));
  }

  debug(...args) {
    if (this.enabled)
      console.debug(`[${this.module}]`, ...this._sanitize(args));
  }

  info(...args) {
    console.info(`[${this.module}]`, ...this._sanitize(args));
  }

  warn(...args) {
    console.warn(`[${this.module}]`, ...this._sanitize(args));
  }

  error(...args) {
    console.error(`[${this.module}]`, ...this._sanitize(args));
  }
}

const logger = new Logger("Frontend");

// #endregion Logger

/* global closeAiDrawer, closeStockDetailDrawer */
// #region Shared UI Utilities

/**
 * Display a toast notification.
 * Creates the toast container if it doesn't exist.
 * Auto-dismisses after 5 seconds with fade-out animation.
 *
 * @param {string} message - Notification text
 * @param {string} [color="#fff"] - Accent color for the toast border/text
 */
const _toastHistory = new Map();
const _TOAST_COLOR_MAP = {
  warning: "#ffcc66",
  error: "#ff7d7d",
  success: "#7dffb0",
  info: "#6bb6ff",
};

function showToast(message, color = "#fff", duration = 5000) {
  const now = Date.now();
  const rawColor = typeof color === "string" ? color : "";
  const resolvedColor =
    rawColor && _TOAST_COLOR_MAP[rawColor.toLowerCase()]
      ? _TOAST_COLOR_MAP[rawColor.toLowerCase()]
      : rawColor || "#fff";
  const isErrorColor =
    rawColor.toLowerCase() === "error" ||
    ["#ff7d7d", "#f43f5e", "#ef4444", "red"].some((c) =>
      resolvedColor.toLowerCase().includes(c.toLowerCase()),
    );
  if (!isErrorColor && _toastHistory.has(message)) {
    const lastTime = _toastHistory.get(message);
    if (now - lastTime < 3000) {
      return;
    }
  }
  _toastHistory.set(message, now);
  if (_toastHistory.size > 50) {
    for (const [msg, ts] of _toastHistory.entries()) {
      if (now - ts > 10000) {
        _toastHistory.delete(msg);
      }
    }
  }

  const resolvedDuration =
    typeof duration === "number" && duration > 0 ? duration : 5000;

  const containerId = "toast-container";
  let container = document.getElementById(containerId);
  if (!container) {
    container = document.createElement("div");
    container.id = containerId;
    container.setAttribute("role", "status");
    container.setAttribute("aria-live", "polite");
    // Container styling is defined in CSS (#toast-container)
    // No inline styles needed — CSS handles positioning and z-index
    document.body.appendChild(container);
  }
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.style.setProperty("--toast-accent", resolvedColor);
  toast.textContent = message;
  container.appendChild(toast);

  requestAnimationFrame(() => {
    toast.classList.add("show");
  });

  setTimeout(() => {
    if (!toast.isConnected) return;
    toast.classList.remove("show");
    toast.classList.add("hide");
    const onTransitionEnd = () => {
      toast.removeEventListener("transitionend", onTransitionEnd);
      if (toast.isConnected) toast.remove();
    };
    toast.addEventListener("transitionend", onTransitionEnd);
    setTimeout(() => {
      toast.removeEventListener("transitionend", onTransitionEnd);
      if (toast.isConnected) toast.remove();
    }, 350);
  }, resolvedDuration);
}

/**
 * localStorageからソート順を取得（全ページ共通）
 * @param {string} market - 市場識別子
 * @returns {string[]}
 */
function getSortOrder(market) {
  try {
    const parsed = JSON.parse(localStorage.getItem(`sort_${market}`) || "[]");
    return Array.isArray(parsed)
      ? parsed.filter((s) => typeof s === "string")
      : [];
  } catch {
    return [];
  }
}

/**
 * 銘柄カードの描画対象フィールドから変更検知ハッシュを作る。
 *
 * SSE 差分ゲート(api.js)と DOM スロットリング(ui.js)は同じ入力に対して
 * 同じハッシュを算出しなければならない。片方だけフィールドが狭いと、
 * 安値・高値・出来高・保有株数だけが動いたフレームが「変化なし」と
 * 誤判定されて描画から落ちる。
 * @param {Object} stock - 銘柄スナップショット
 * @returns {string}
 */
function stockRenderHash(stock) {
  if (!stock || typeof stock !== "object") return "";
  const chartData = Array.isArray(stock.chart_data) ? stock.chart_data : [];
  const lastPoint =
    chartData.length > 0 ? chartData[chartData.length - 1] : null;
  const lastChartTs =
    lastPoint && typeof lastPoint === "object" ? (lastPoint.x ?? "") : "";
  // Cover the whole series, not only its last timestamp: a corrected history
  // or a lightweight payload swap can change values while the last x and the
  // quote fields stay identical, which used to suppress the redraw entirely.
  // Accept the same point shapes and precedence (numeric, then price, then c)
  // as drawSparkline(); malformed points contribute nothing so a broken
  // payload stays equivalent to an empty one.
  let validChartPoints = 0;
  let chartChecksum = 0;
  for (const point of chartData) {
    const raw = typeof point === "number" ? point : (point?.price ?? point?.c);
    if (typeof raw !== "number" || !Number.isFinite(raw)) continue;
    validChartPoints += 1;
    chartChecksum = (chartChecksum * 31 + raw) | 0;
  }
  return `${stock.price}|${stock.change}|${stock.change_percent}|${stock.shares}|${stock.avg_price}|${lastChartTs}|${stock.volume}|${stock.high}|${stock.low}|${stock.pts_price}|${validChartPoints}:${chartChecksum}|${stock.name ?? ""}`;
}

/**
 * SSE 差分ゲート用のシグネチャ。
 *
 * リアルタイム delta フレームは snapshot_ts_ms を含まないことがあるため、
 * タイムスタンプだけに依存すると更新を取りこぼす。描画ハッシュと併記し、
 * どちらか一方でも変化していれば描画対象として扱う。
 * @param {Object} stock - 銘柄スナップショット
 * @returns {string}
 */
function stockUpdateSignature(stock) {
  if (!stock || typeof stock !== "object") return "";
  const ts = stock.snapshot_ts_ms;
  const tsPart = ts === undefined || ts === null ? "" : String(ts);
  return `${tsPart}|${stockRenderHash(stock)}`;
}

/**
 * ブラウザに保存されているレガシーAPI認証情報を消去する
 * @param {{mistral?: boolean, langsearch?: boolean, tavily?: boolean}} options - 削除するキーの種類
 */
function clearLegacyBrowserCredentials(options = {}) {
  const mistral = options.mistral !== false;
  const langsearch = options.langsearch !== false;
  const tavily = options.tavily !== false;
  if (mistral || langsearch || tavily) {
    clearLegacyApiKeyStorage();
  }
}

function getColorSchemePreference() {
  try {
    return localStorage.getItem("mns_color_scheme") || "us_standard";
  } catch (_e) {
    return "us_standard";
  }
}

function getDefaultViewModePreference() {
  try {
    return localStorage.getItem("mns_default_view_mode") || "dashboard";
  } catch (_e) {
    return "dashboard";
  }
}

function initThemeColorScheme() {
  const scheme = getColorSchemePreference();
  if (scheme === "jp_standard") {
    document.body.classList.add("theme-color-jp");
  } else {
    document.body.classList.remove("theme-color-jp");
  }
  if (typeof window !== "undefined") {
    window.CONSTANTS?.refreshColors?.();
  }
}

/**
 * Close the highest z-index active overlay on Escape key press.
 * Returns true if an overlay was closed (and calls preventDefault + stopPropagation).
 */
function closeTopmostOverlayOnEscape(e) {
  if (!e || e.isComposing || e.keyCode === 229 || e.defaultPrevented) {
    return false;
  }
  if (e.key !== "Escape") return false;

  const consumeEscape = () => {
    e.preventDefault();
    if (typeof e.stopPropagation === "function") e.stopPropagation();
  };

  // Priority order (topmost z-index -> lowest):
  // 1. #chart-fullscreen-modal (z-index: 2000)
  const fsModal = document.getElementById("chart-fullscreen-modal");
  if (
    fsModal &&
    !fsModal.classList.contains("hidden") &&
    fsModal.style.display !== "none"
  ) {
    consumeEscape();
    if (typeof window.closeFsChartModal === "function") {
      window.closeFsChartModal();
    } else if (typeof closeFsChartModal === "function") {
      closeFsChartModal();
    } else {
      fsModal.classList.add("hidden");
    }
    return true;
  }

  // 2. AI portfolio: legacy #ai-portfolio-modal overlay if present, else the
  // #ai-portfolio-view inline panel (N20-04). templates/index.html has no
  // #ai-portfolio-modal element, so the old branch never fired in production
  // and fell through. Keep the legacy branch for callers/tests that provide
  // the modal overlay, and blur out of the inline view as a fallback.
  const aiPortfolioModal = document.getElementById("ai-portfolio-modal");
  if (
    aiPortfolioModal &&
    !aiPortfolioModal.classList.contains("hidden") &&
    (aiPortfolioModal.classList.contains("show") ||
      (aiPortfolioModal.style.display &&
        aiPortfolioModal.style.display !== "none"))
  ) {
    consumeEscape();
    if (typeof window.closeAiPortfolioModal === "function") {
      window.closeAiPortfolioModal();
    } else {
      closeModal("ai-portfolio-modal");
    }
    return true;
  }
  const aiPortfolioView = document.getElementById("ai-portfolio-view");
  if (
    aiPortfolioView &&
    !aiPortfolioView.classList.contains("hidden") &&
    aiPortfolioView.contains(document.activeElement) &&
    document.activeElement !== document.body
  ) {
    consumeEscape();
    if (typeof document.activeElement.blur === "function") {
      document.activeElement.blur();
    }
    return true;
  }

  // 3. #alertModal / #portfolioModal (z-index: 1600)
  const isModalOpen = (el) =>
    Boolean(
      el &&
      !el.classList.contains("hidden") &&
      (el.classList.contains("show") || el.style.display === "flex"),
    );
  const alertModal = document.getElementById("alertModal");
  const portfolioModal = document.getElementById("portfolioModal");
  const activeEl =
    typeof document !== "undefined" ? document.activeElement : null;
  const modalOrder =
    portfolioModal &&
    isModalOpen(portfolioModal) &&
    activeEl &&
    portfolioModal.contains(activeEl)
      ? [
          ["portfolioModal", portfolioModal],
          ["alertModal", alertModal],
        ]
      : [
          ["alertModal", alertModal],
          ["portfolioModal", portfolioModal],
        ];
  for (const [id, modalEl] of modalOrder) {
    if (isModalOpen(modalEl)) {
      consumeEscape();
      closeModal(id);
      return true;
    }
  }

  // 4. #ai-drawer-overlay (z-index: 1500)
  const aiDrawerOverlay = document.getElementById("ai-drawer-overlay");
  if (aiDrawerOverlay && !aiDrawerOverlay.classList.contains("hidden")) {
    consumeEscape();
    if (typeof window.closeAiDrawer === "function") {
      window.closeAiDrawer();
    } else if (typeof closeAiDrawer === "function") {
      closeAiDrawer();
    } else {
      aiDrawerOverlay.classList.add("hidden");
    }
    return true;
  }

  // 5. #stock-detail-drawer-overlay (z-index: 1300)
  const detailDrawerOverlay = document.getElementById(
    "stock-detail-drawer-overlay",
  );
  if (
    detailDrawerOverlay &&
    !detailDrawerOverlay.classList.contains("hidden")
  ) {
    consumeEscape();
    if (typeof window.closeStockDetailDrawer === "function") {
      window.closeStockDetailDrawer();
    } else if (typeof closeStockDetailDrawer === "function") {
      closeStockDetailDrawer();
    } else {
      detailDrawerOverlay.classList.add("hidden");
    }
    return true;
  }

  // 6. #search-results dropdown
  const searchResults = document.getElementById("search-results");
  const isSearchVisible =
    searchResults &&
    (typeof window.getComputedStyle === "function"
      ? window.getComputedStyle(searchResults).display !== "none"
      : Boolean(
          searchResults.style.display && searchResults.style.display !== "none",
        ));
  if (isSearchVisible) {
    consumeEscape();
    searchResults.style.display = "none";
    const searchInput = document.getElementById("searchInput");
    if (searchInput) {
      searchInput.setAttribute?.("aria-expanded", "false");
      searchInput.removeAttribute?.("aria-activedescendant");
      if (
        typeof CustomEvent === "function" &&
        typeof searchInput.dispatchEvent === "function"
      ) {
        searchInput.dispatchEvent(new CustomEvent("searchresultschange"));
      }
    }
    return true;
  }

  return false;
}

if (typeof window !== "undefined") {
  window.closeTopmostOverlayOnEscape = closeTopmostOverlayOnEscape;
}

document.addEventListener("DOMContentLoaded", () => {
  initThemeColorScheme();

  // If user set default view mode to 'observatory' and is accessing main dashboard directly without override parameter
  const path = window.location.pathname;
  const urlParams = new URLSearchParams(window.location.search);
  // クエリ文字列(main?q=SYM 等のディープリンク)はリダイレクト先へ引き継ぐ。
  // さらに q パラメータが在る場合はダッシュボード側で株式選択を処理できる
  // よう、リダイレクト自体を見送る(orbit ページは q を読まないため)。
  if (
    (path === "/" || path === "/main") &&
    getDefaultViewModePreference() === "observatory" &&
    !urlParams.has("view") &&
    !urlParams.has("q")
  ) {
    window.location.replace(`/experimental/orbit${window.location.search}`);
    return;
  }

  // Keep the page's CSRF token fresh so long-lived dashboard tabs do not start
  // failing mutating requests after the 1h token TTL (R2).
  startCsrfAutoRefresh();

  // Single unified Escape key handler respecting z-index stacking order
  document.addEventListener("keydown", (e) => {
    closeTopmostOverlayOnEscape(e);
  });
});

// #endregion Shared UI Utilities

// #region CSRF-aware fetch
// Note: api.js defines its own apiFetch wrapper that injects the CSRF token
// for unsafe methods. This shared helper covers pages that do not load api.js
// (settings, setup) and raw calls elsewhere. All mutating requests must send
// the token so Flask-WTF CSRFProtect accepts them.

const _CSRF_SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS", "TRACE"]);

// Matches gunicorn.conf.py's request timeout so a client-side wait is never
// shorter than the backend's own limit. Quick control-plane calls override it.
const DEFAULT_FETCH_TIMEOUT_MS = 120000;
const FAST_FETCH_TIMEOUT_MS = 10000;

/**
 * fetch with a bounded wait for the backend to answer, preserving the caller's
 * cancellation signal. The timer stops once the response arrives so streaming
 * bodies are not cut off. A timeout rejects with name "TimeoutError" (not
 * "AbortError") so callers can distinguish it from a deliberate cancellation.
 * @param {string} url
 * @param {RequestInit} [options]
 * @param {number} [timeoutMs]
 * @returns {Promise<Response>}
 */
function fetchWithTimeout(
  url,
  options = {},
  timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
) {
  const callerSignal = options.signal;
  if (!timeoutMs || timeoutMs <= 0) return fetch(url, options);

  const controller = new AbortController();
  let timedOut = false;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  const abortFromCaller = () => controller.abort();
  if (callerSignal) {
    if (callerSignal.aborted) controller.abort();
    else
      callerSignal.addEventListener("abort", abortFromCaller, { once: true });
  }
  const cleanup = () => {
    clearTimeout(timeoutId);
    callerSignal?.removeEventListener("abort", abortFromCaller);
  };
  return fetch(url, { ...options, signal: controller.signal })
    .catch((error) => {
      if (timedOut) {
        const timeoutError = new Error("リクエストがタイムアウトしました");
        timeoutError.name = "TimeoutError";
        throw timeoutError;
      }
      throw error;
    })
    .finally(cleanup);
}

/**
 * Read a JSON body under a bounded wait and release the stream on timeout.
 *
 * fetchWithTimeout stops its timer when the headers arrive (so streaming
 * bodies are not cut off), which left ordinary JSON responses able to wait
 * forever on a stalled body. This bounds that phase and cancels the body so
 * the connection is not leaked.
 * @param {Response} response
 * @param {number} [timeoutMs]
 * @returns {Promise<any>}
 */
/**
 * Read a response body under a bounded wait and release the stream on timeout.
 *
 * fetchWithTimeout stops its timer when the headers arrive (so streaming
 * bodies are not cut off), which left ordinary JSON responses able to wait
 * forever on a stalled body. This bounds that phase and cancels the body so
 * the connection is not leaked.
 * @param {Response} response
 * @param {(response: Response) => Promise<any>} read
 * @param {number} [timeoutMs]
 * @returns {Promise<any>}
 */
async function readResponseBodyWithTimeout(
  response,
  read,
  timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
  signal = null,
) {
  const hasTimeout = Boolean(timeoutMs && timeoutMs > 0);
  if (!hasTimeout && !signal) return read(response);
  if (signal?.aborted) {
    try {
      await response?.body?.cancel?.();
    } catch {
      // Stream already released or not cancellable.
    }
    throw callerAbortError();
  }
  let timeoutId;
  let onAbort;
  const racers = [read(response)];
  if (hasTimeout) {
    racers.push(
      new Promise((_, reject) => {
        timeoutId = setTimeout(() => {
          const timeoutError = new Error(
            "レスポンス本文の読み取りがタイムアウトしました",
          );
          timeoutError.name = "TimeoutError";
          reject(timeoutError);
        }, timeoutMs);
      }),
    );
  }
  if (signal) {
    racers.push(
      new Promise((_, reject) => {
        onAbort = () => reject(callerAbortError());
        signal.addEventListener("abort", onAbort, { once: true });
      }),
    );
  }
  try {
    return await Promise.race(racers);
  } catch (error) {
    if (error?.name === "TimeoutError" || error?.name === "AbortError") {
      try {
        await response?.body?.cancel?.();
      } catch {
        // The stream is already released or not cancellable; nothing to do.
      }
    }
    throw error;
  } finally {
    if (timeoutId !== undefined) clearTimeout(timeoutId);
    if (signal && onAbort) {
      signal.removeEventListener("abort", onAbort);
    }
  }
}

function readJsonWithTimeout(
  response,
  timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
  signal = null,
) {
  return readResponseBodyWithTimeout(
    response,
    (res) => res.json(),
    timeoutMs,
    signal,
  );
}

function readTextWithTimeout(
  response,
  timeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
  signal = null,
) {
  return readResponseBodyWithTimeout(
    response,
    (res) => res.text(),
    timeoutMs,
    signal,
  );
}

/**
 * Bind json()/text() readers of a csrfFetch response to the same timeout and
 * caller AbortSignal as the request, so callers that read a Response directly
 * (settings, setup, AI portfolio, screener, etc.) cannot hang forever on a
 * stalled body or ignore cancellation after headers arrive.
 * @param {Response} response
 * @param {number} timeoutMs
 * @param {AbortSignal | null} [signal]
 * @returns {Response}
 */
const _responseAbortSignals =
  typeof WeakMap !== "undefined" ? new WeakMap() : null;

function _bindResponseBodyTimeout(response, timeoutMs, signal = null) {
  if (!response || typeof response !== "object") return response;
  const effSignal =
    signal ||
    (typeof _responseAbortSignals !== "undefined" && _responseAbortSignals
      ? _responseAbortSignals.get(response) || null
      : null);
  if ((!timeoutMs || timeoutMs <= 0) && !effSignal) return response;
  for (const method of ["json", "text"]) {
    const original = response[method];
    if (typeof original !== "function") continue;
    const bound = original.bind(response);
    try {
      Object.defineProperty(response, method, {
        configurable: true,
        value: () =>
          readResponseBodyWithTimeout(
            response,
            () => bound(),
            timeoutMs,
            effSignal,
          ),
      });
    } catch {
      // Non-extensible Response objects keep their native reader.
    }
  }
  return response;
}

/** Read the CSRF token from the <meta name="csrf-token"> tag. */
function readCsrfToken() {
  try {
    return (
      document
        .querySelector('meta[name="csrf-token"]')
        ?.getAttribute("content") || ""
    );
  } catch {
    return "";
  }
}

/**
 * Detect a Flask-WTF CSRF rejection (400 with a CSRF-flavoured reason) so the
 * auto-refresh retry only triggers for expired/missing tokens, not for normal
 * business-logic 400 responses.
 * @param {Response} response
 * @returns {Promise<boolean>}
 */
function isCsrfRejection(response) {
  const contentType = response.headers.get("Content-Type") || "";
  if (!contentType.includes("application/json")) return Promise.resolve(false);
  return readJsonWithTimeout(response.clone(), FAST_FETCH_TIMEOUT_MS)
    .then((data) => {
      const reason = String(
        (data && data.details && data.details.reason) ||
          (data && data.error) ||
          "",
      );
      // Flask-WTF rejection messages all read "The CSRF token ..." (missing /
      // has expired / invalid). Match that phrase specifically so a business
      // 400 whose body merely mentions "csrf" cannot trigger a re-send of a
      // state-changing request.
      return /csrf token/i.test(reason);
    })
    .catch(() => false);
}

// Concurrent state-changing requests can all observe an expired token. Keep
// one shared refresh promise so each rejected request waits for the same token
// rather than allowing every request except the first one to fail unretried.
let _csrfRefreshPromise = null;

/**
 * Fetch a fresh CSRF token from the backend and swap it into the meta tag.
 * @returns {Promise<boolean>} true when the meta tag was refreshed.
 */
function refreshCsrfToken() {
  if (_csrfRefreshPromise) return _csrfRefreshPromise;

  const refreshPromise = (async () => {
    try {
      const res = await fetchWithTimeout(
        "/api/csrf-token",
        {
          method: "GET",
          credentials: "same-origin",
          headers: { "Cache-Control": "no-store" },
        },
        FAST_FETCH_TIMEOUT_MS,
      );
      if (!res.ok) return false;
      const data = await readJsonWithTimeout(res, FAST_FETCH_TIMEOUT_MS).catch(
        () => null,
      );
      const token =
        data && typeof data.csrf_token === "string" ? data.csrf_token : "";
      if (!token) return false;
      const meta = document.querySelector('meta[name="csrf-token"]');
      if (!meta) return false;
      meta.setAttribute("content", token);
      return true;
    } catch {
      return false;
    }
  })();

  _csrfRefreshPromise = refreshPromise;
  const clearRefreshPromise = () => {
    if (_csrfRefreshPromise === refreshPromise) {
      _csrfRefreshPromise = null;
    }
  };
  void refreshPromise.then(clearRefreshPromise, clearRefreshPromise);
  return refreshPromise;
}

/**
 * Schedule periodic CSRF token refreshes well before the 30m expiry.
 * No-op when the page has no CSRF meta tag or a timer already runs.
 */
function startCsrfAutoRefresh() {
  if (window.__mnsCsrfRefreshTimer) return;
  if (!document.querySelector('meta[name="csrf-token"]')) return;
  const REFRESH_INTERVAL_MS = 15 * 60 * 1000; // 15 min < 30 min token TTL (WTF_CSRF_TIME_LIMIT=1800)
  window.__mnsCsrfRefreshTimer = setInterval(
    refreshCsrfToken,
    REFRESH_INTERVAL_MS,
  );
}

/**
 * Stop periodic CSRF token refreshes and clean up the active timer.
 */
function stopCsrfAutoRefresh() {
  if (typeof window !== "undefined" && window.__mnsCsrfRefreshTimer) {
    clearInterval(window.__mnsCsrfRefreshTimer);
    window.__mnsCsrfRefreshTimer = null;
  }
}

if (typeof window !== "undefined") {
  window.startCsrfAutoRefresh = startCsrfAutoRefresh;
  window.stopCsrfAutoRefresh = stopCsrfAutoRefresh;
  if (typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", stopCsrfAutoRefresh);
    window.addEventListener("pageshow", (event) => {
      if (event?.persisted) startCsrfAutoRefresh();
    });
  }
}

/**
 * fetch wrapper that attaches the CSRF token header for unsafe methods.
 * When a request is rejected because the token expired (e.g. the tab was
 * backgrounded past the 1h TTL), refresh the token once and retry.
 * @param {string} url
 * @param {RequestInit} [options]
 * @returns {Promise<Response>}
 */
function callerAbortError() {
  const error = new Error("リクエストがキャンセルされました");
  error.name = "AbortError";
  return error;
}

/**
 * Wait for a shared promise without losing the caller's cancellation.
 *
 * The CSRF refresh itself is shared by all concurrent requests, so aborting it
 * would cancel the refresh for everyone. Race only this caller's wait; the
 * refresh continues for the other waiters.
 * @param {Promise<unknown>} promise
 * @param {AbortSignal} [signal]
 * @returns {Promise<unknown>}
 */
function raceWithCallerAbort(promise, signal) {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(callerAbortError());
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      signal.removeEventListener("abort", onAbort);
      reject(callerAbortError());
    };
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener("abort", onAbort);
        reject(error);
      },
    );
  });
}

async function csrfFetch(url, options = {}) {
  const opts = { ...options };
  const timeoutMs =
    typeof opts.timeoutMs === "number"
      ? opts.timeoutMs
      : DEFAULT_FETCH_TIMEOUT_MS;
  delete opts.timeoutMs;
  let headersObj = {};
  if (typeof Headers !== "undefined" && opts.headers instanceof Headers) {
    opts.headers.forEach((val, key) => {
      headersObj[key] = val;
    });
  } else if (Array.isArray(opts.headers)) {
    opts.headers.forEach((entry) => {
      if (Array.isArray(entry) && entry.length >= 2) {
        headersObj[String(entry[0])] = String(entry[1]);
      }
    });
  } else if (opts.headers && typeof opts.headers === "object") {
    headersObj = { ...opts.headers };
  }
  opts.headers = headersObj;
  const method = String(opts.method || "GET").toUpperCase();
  const unsafe = !_CSRF_SAFE_METHODS.has(method);
  // HTTPヘッダー名は大文字小文字を区別しない。呼び出し側が任意のケーシング
  // でトークンを渡していても重複ヘッダー(値が "a, b" に結合され Flask-WTF
  // が400を返す)を作らないよう、既存キーを大文字小文字非依存で探す。
  // "X-CSRF-Token"(ハイフン表記)も従来どおり尊重する。
  const findCsrfHeaderKey = (headers) =>
    Object.keys(headers).find((key) => {
      const lower = key.toLowerCase();
      return lower === "x-csrftoken" || lower === "x-csrf-token";
    });
  if (unsafe) {
    const token = readCsrfToken();
    const existingCsrfKey = findCsrfHeaderKey(opts.headers);
    if (token && !existingCsrfKey) {
      opts.headers["X-CSRFToken"] = token;
    }
    if (!Object.prototype.hasOwnProperty.call(opts, "credentials")) {
      opts.credentials = "same-origin";
    }
  }
  let response = await fetchWithTimeout(url, opts, timeoutMs);
  if (unsafe && response.status === 400 && (await isCsrfRejection(response))) {
    const refreshed = await raceWithCallerAbort(
      refreshCsrfToken(),
      opts.signal,
    );
    const hasReadableStream =
      typeof globalThis !== "undefined" &&
      typeof globalThis.ReadableStream !== "undefined";
    const isStream =
      hasReadableStream && opts.body instanceof globalThis.ReadableStream;
    if (refreshed && (!opts.body || !isStream)) {
      // 更新トークンは正規化したキーに統一して書き込む(古いケーシングの
      // キーが残って再送でも400が続くのを防ぐ)。
      const staleKey = findCsrfHeaderKey(opts.headers);
      if (staleKey && staleKey !== "X-CSRFToken") {
        delete opts.headers[staleKey];
      }
      opts.headers["X-CSRFToken"] = readCsrfToken();
      response = await fetchWithTimeout(url, opts, timeoutMs);
    }
  }
  if (
    opts.signal &&
    response &&
    typeof response === "object" &&
    _responseAbortSignals
  ) {
    _responseAbortSignals.set(response, opts.signal);
  }
  return _bindResponseBodyTimeout(response, timeoutMs);
}

// #region Global Error Handler (window.onerror + unhandledrejection)

/**
 * Global error handler that catches uncaught JS errors and unhandled
 * promise rejections, logging them to the console and optionally showing
 * a toast for critical failures.
 *
 * This is registered once on page load from base.html (utils.js is
 * included on every page).
 */
(function installGlobalErrorHandler() {
  if (window.__mnsErrorHandlerInstalled) return;
  window.__mnsErrorHandlerInstalled = true;

  window.addEventListener("error", function (event) {
    // Ignore errors from browser extensions and third-party scripts.
    // Only suppress known extension/plugin noise; keep all other errors.
    try {
      const filename = String(event.filename || "").toLowerCase();
      if (
        filename.includes("chrome-extension://") ||
        filename.includes("moz-extension://") ||
        filename.includes("ms-browser-extension://")
      ) {
        return;
      }
    } catch (_e) {
      // ignore
    }

    console.error(
      "[MNS Global Error]",
      event.message || "Unknown error",
      "at",
      event.filename || "unknown",
      ":",
      event.lineno || "?",
      ":",
      event.colno || "?",
    );
  });

  /* Track unhandled promise rejections */
  window.addEventListener("unhandledrejection", function (event) {
    const reason = event.reason;
    let message = "Unhandled Promise rejection";

    if (reason instanceof Error) {
      message = `${reason.name}: ${reason.message}`;
    } else if (typeof reason === "string") {
      message = reason;
    } else if (reason && typeof reason.message === "string") {
      message = reason.message;
    }

    // Suppress common noise from browser extensions
    if (
      message.includes("ResizeObserver loop") ||
      message.includes("chrome-extension://")
    ) {
      event.preventDefault();
      return;
    }

    console.error("[MNS Unhandled Rejection]", message, reason);
  });
})();

// #endregion Global Error Handler

// #region AI Provider Helpers

/**
 * 現在設定されているAIプロバイダーを取得 ('mistral' | 'openai_compatible')
 * @returns {string}
 */
function getAppAiProvider() {
  if (
    typeof APP_CONFIG !== "undefined" &&
    APP_CONFIG &&
    APP_CONFIG.ai_provider
  ) {
    return APP_CONFIG.ai_provider;
  }
  return "mistral";
}

/**
 * OpenAI互換プロバイダーが選択されているか判定
 * @returns {boolean}
 */
function isOpenAiCompatibleProvider() {
  return getAppAiProvider() === "openai_compatible";
}

/**
 * UI表示用のAIプロバイダー表示名を取得
 * @param {"full"|"short"} [variant="full"]
 *   - "full": "Mistral AI" / "OpenAI互換 AI" / "AI (プレビュー)"
 *   - "short": "Mistral" / "OpenAI互換" / "AI"
 * @returns {string}
 */
function getAiProviderLabel(variant = "full") {
  const isPreview = Boolean(
    (typeof IS_PREVIEW_MODE !== "undefined" && IS_PREVIEW_MODE) ||
    (typeof APP_CONFIG !== "undefined" &&
      APP_CONFIG &&
      APP_CONFIG.preview_mode),
  );
  if (isPreview) {
    return variant === "short" ? "AI" : "AI (プレビュー)";
  }
  if (isOpenAiCompatibleProvider()) {
    return variant === "short" ? "OpenAI互換" : "OpenAI互換 AI";
  }
  return variant === "short" ? "Mistral" : "Mistral AI";
}

window.getAppAiProvider = getAppAiProvider;
window.isOpenAiCompatibleProvider = isOpenAiCompatibleProvider;
window.getAiProviderLabel = getAiProviderLabel;
window.formatPtsPriceText = formatPtsPriceText;
window.FAST_FETCH_TIMEOUT_MS = FAST_FETCH_TIMEOUT_MS;
window.DEFAULT_FETCH_TIMEOUT_MS = DEFAULT_FETCH_TIMEOUT_MS;

// #endregion AI Provider Helpers
