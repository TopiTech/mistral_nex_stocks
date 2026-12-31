import copy
import logging
import math
import numbers
import re
import unicodedata
from datetime import UTC
from decimal import Decimal
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

VALID_MARKETS = {"us", "jp", "idx"}
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9^][A-Z0-9._\-^=]{0,14}$")


def is_bool_like(value: Any) -> bool:
    """Return True if value is a Python bool or NumPy/custom scalar bool.

    Standard ``isinstance(v, bool)`` returns False for NumPy's ``bool_``,
    which causes scalar booleans to leak past type guards and be implicitly
    coerced into 1 / 0 (e.g. via float() or int()).
    """
    return isinstance(value, bool) or type(value).__name__ in ("bool_", "bool")


def normalize_search_limit(
    value: Any,
    *,
    default: int | None = None,
    max_value: int | None = None,
    min_value: int = 1,
) -> int | None:
    """Normalize a search/list result limit, returning None when invalid or out of range.

    Returns ``default`` only when *value* is ``None``. Rejects booleans,
    non-finite floats, unparseable values, and values below ``min_value`` by
    returning ``None`` so callers avoid outbound requests or negative slice bugs.
    """
    if value is None:
        return default
    if is_bool_like(value):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        parsed = int(value)
    elif isinstance(value, int):
        parsed = int(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped)
        except ValueError:
            try:
                fval = float(stripped)
            except ValueError:
                return None
            if not math.isfinite(fval):
                return None
            parsed = int(fval)
    else:
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed < min_value:
        return None
    if max_value is not None:
        return min(parsed, max_value)
    return parsed


def normalize_market(market, default="us"):
    """Validates and normalizes market identifier.

    Only ``None`` and blank strings fall back to *default*. Every other
    non-string value — including falsy ``0`` / ``False`` / ``[]`` — is rejected
    as invalid instead of being coerced into the default market, so a client
    payload such as ``{"market": false}`` fails validation rather than being
    silently treated as the US market.
    """
    if market is None:
        raw_text = ""
    elif isinstance(market, str):
        raw_text = market.strip()
    else:
        return None
    value = (raw_text or str(default or "")).strip().lower()
    return value if value in VALID_MARKETS else None


def history_circuit_key(symbol: str, market: str | None = None) -> str:
    """Return the canonical circuit-breaker key for stock history.

    Every layer (route, async task, service, and provider) must derive the key
    through this function. When one layer used the bare symbol while another
    used ``market:symbol``, the two failure counters were independent and a
    failing upstream kept receiving requests instead of failing fast.
    """
    key_symbol = normalize_symbol(symbol)
    if not key_symbol:
        return ""
    normalized_market = normalize_market(market, default="")
    if normalized_market is not None:
        key_symbol = normalize_symbol_for_market(key_symbol, normalized_market)
    else:
        if key_symbol.endswith(".T"):
            normalized_market = "jp"
        elif key_symbol.startswith("^"):
            normalized_market = "idx"
        elif is_jp_stock_code(key_symbol):
            normalized_market = "jp"
        else:
            normalized_market = "us"
    return f"{normalized_market}:{key_symbol}"


def normalize_symbol(symbol):
    """Clean up stock symbol string and strip exchange prefixes if present."""
    if symbol is None:
        return ""
    if not isinstance(symbol, str):
        symbol = str(symbol)
    # NFKC-normalize BEFORE storing so the persisted key is exactly the form
    # that is_valid_symbol() validates (it NFKC-normalizes internally) and that
    # yfinance can resolve. Without this, fullwidth input such as ``ＡＡＰＬ`` or
    # ``７２０３`` passed is_valid_symbol() (which NFKC-normalizes before the
    # pattern check) but was stored unnormalized and could never be resolved by
    # the providers, leaving an unquotable watchlist entry.
    s = unicodedata.normalize("NFKC", symbol.strip()).upper()
    if ":" in s:
        from utils.tradingview_mapper import get_internal_symbol_from_tv_symbol

        return get_internal_symbol_from_tv_symbol(s)
    return s


def normalize_text(value, default=""):
    """テキスト値を正規化して返す。"""
    if value is None:
        return default
    return str(value).strip()


JP_ALPHANUM_CODE_RE = re.compile(r"^[0-9][A-Z0-9]{3}$")


def is_jp_stock_code(code: object) -> bool:
    """Return True if code is a 4-digit or 4-character alphanumeric Japanese securities code."""
    if not code or not isinstance(code, str):
        return False
    s = code.strip().upper()
    return bool(JP_ALPHANUM_CODE_RE.match(s))


def normalize_symbol_for_market(symbol, market):
    """Adjusts symbol formatting based on market rules (e.g., .T for JP)."""
    s = normalize_symbol(symbol)
    if market == "jp" and not s.endswith(".T") and is_jp_stock_code(s):
        return f"{s}.T"
    return s


def is_jp_market_symbol(symbol: object) -> bool:
    """Return True when *symbol* uses the JP-market ``*.T`` spelling.

    Mirrors the convention already enforced by ``/api/stocks/portfolio`` (which
    accepts any ``*.T`` JP holding and rejects ``*.T`` symbols in the US
    market). The bare numeric form is rewritten to ``*.T`` by
    ``normalize_symbol_for_market`` before this check runs, so callers see the
    persisted spelling. Symbol character validation stays in
    ``is_valid_symbol`` so synthetic/legacy ``*.T`` rows keep working.
    """
    if not isinstance(symbol, str):
        return False
    return symbol.strip().upper().endswith(".T")


def market_symbol_mismatch(symbol: object, market: object) -> str | None:
    """Return a reason when *symbol* cannot belong to *market*, else ``None``.

    A watchlist entry carries one ``market`` and that market decides how the
    payload is valued: ``build_stock_payload`` forces ``JPY`` for every ``jp``
    entry and portfolio updates reject non ``*.T`` JP holdings. Accepting a US
    ticker under the ``jp`` market therefore creates an entry whose price is
    displayed/valued in the wrong currency and whose holdings can never be set,
    so the write boundary must reject the pair instead of persisting it.

    ``idx`` intentionally accepts any symbol because indices/ETFs are quoted in
    mixed currencies and are resolved from provider metadata.
    """
    if not isinstance(symbol, str) or not symbol.strip():
        return None
    s = symbol.strip().upper()
    if market == "jp" and not is_jp_market_symbol(s):
        return "market/symbol mismatch: JP market requires JP symbol (e.g., 7203.T)"
    if market == "us" and s.endswith(".T"):
        return "market/symbol mismatch: US market cannot accept JP symbol (e.g., 7203.T)"
    return None


def is_valid_symbol(symbol):
    """強化されたシンボル検証（SQLインジェクションやパストラバーサル対策）"""
    # Coerce to str first: this validator's contract is "return bool", so a
    # non-string value (e.g. an int from a raw JSON body) must be rejected
    # with False, never raise TypeError.
    if symbol is None or is_bool_like(symbol):
        return False
    symbol_raw = str(symbol)
    symbol_normalized = unicodedata.normalize("NFKC", symbol_raw).upper()
    if (
        not symbol_raw
        or not symbol_normalized
        or len(symbol_raw) > 15
        or len(symbol_normalized) > 15
    ):
        return False
    dangerous_chars = ["/", "\\", "..", "\0", "%", "\x00", "\n", "\r"]
    if any(char in symbol_raw or char in symbol_normalized for char in dangerous_chars):
        return False
    return bool(SYMBOL_PATTERN.match(symbol_normalized))


def normalize_optional_number(value, allow_negative=False, allow_zero=False):
    """Noneや不正値を除外して数値に変換する"""
    try:
        if value is None or is_bool_like(value):
            return None
        num = float(value)
        if pd.isna(num) or not math.isfinite(num):
            return None
        if not allow_negative:
            if allow_zero:
                if num < 0:
                    return None
            elif num <= 0:
                return None
        return num
    except (ValueError, TypeError, OverflowError):
        return None


def _fmt(v):
    """Round to 2 decimal places; return None for NaN/Inf/None/bool.

    Rejects both NaN and Inf so a single non-finite value from the data source
    can never break ``json.dumps(..., allow_nan=False)`` in the SSE stream.
    """
    try:
        if (
            v is None
            or is_bool_like(v)
            or (isinstance(v, float) and pd.isna(v))
        ):
            return None
        num = float(v)
        if not math.isfinite(num):
            return None
        rounded = round(num, 2)
        # IEEE-754 negative zero: round(-0.001, 2) is -0.0, which json.dumps
        # emits as "-0.0" and the UI renders as "-0.00" for a flat value.
        # Normalize to positive zero so the wire value has one spelling.
        return 0.0 if rounded == 0 else rounded
    except (TypeError, ValueError, OverflowError):
        return None


def to_utc_epoch_ms(value: Any) -> float | None:
    """Return epoch milliseconds for a datetime-like value with naive = UTC.

    datetime.timestamp() interprets a naive value in the *server's local
    timezone*, so the same daily bar (naive exchange date 2026-01-02T00:00Z)
    produced 1767312000000 on a UTC host and 1767283200000 on a JST host.
    Naive market dates carry no zone, so pin them to UTC for a deterministic,
    host-independent x coordinate. Values without timestamp() (e.g. strings)
    return None for the caller to handle.
    """
    ts_method = getattr(value, "timestamp", None)
    if not callable(ts_method):
        return None
    try:
        is_naive = getattr(value, "tzinfo", None) is None and callable(
            getattr(value, "replace", None)
        )
        aware = value.replace(tzinfo=UTC) if is_naive else value
        ms = float(aware.timestamp()) * 1000.0
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return ms if math.isfinite(ms) else None


def _fmt_vol(v):
    """Convert to int volume; return None for NaN/Inf/None/bool."""
    try:
        if (
            v is None
            or is_bool_like(v)
            or (isinstance(v, float) and pd.isna(v))
        ):
            return None
        num = float(v)
        if not math.isfinite(num):
            return None
        return int(num)
    except (TypeError, ValueError, OverflowError):
        return None


def finite_float(value: Any, default: float | None = None) -> float | None:
    """Coerce a scalar numeric or string *value* to a finite float, or return *default*.

    Rejects booleans (Python/NumPy), mock objects defining ``__float__``, NaN/Inf,
    and non-scalar values.
    """
    if value is None or is_bool_like(value):
        return default
    if getattr(type(value), "__module__", "").startswith("unittest.mock"):
        return default
    if not isinstance(value, (numbers.Real, Decimal, str, bytes, bytearray)):
        return default
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return numeric if math.isfinite(numeric) else default


def _finite_number(value: Any) -> float | None:
    """Return a finite float, or None for missing/bool/NaN/Inf/unparseable."""
    return finite_float(value, None)


def normalize_history_candle(
    timestamp: object,
    open_value: object,
    high_value: object,
    low_value: object,
    close_value: object,
    volume: object = None,
    ma5: object = None,
    ma25: object = None,
) -> dict[str, float | int] | None:
    """Build one JSON-safe OHLCV candle, or return None when it is unusable.

    This is the single writer for the history-candle contract.  All producers
    (the yfinance serializer, fallback synthesis, and cache revalidation) must
    use it so a non-finite value can never become a fabricated ``0.0`` candle.

    Rules:
    - ``x`` and ``c`` must be finite; ``c`` must be positive.
    - ``o``/``h``/``l`` may be ``None`` (the source omitted the column); a
      missing leg is filled with the close, which keeps the candle well-formed.
    - A non-finite or non-positive ``o``/``h``/``l`` is corrupt data, not a
      missing value: the whole candle is dropped.  A high below max(open,
      close) or a low above min(open, close) is equally impossible and dropped.
    - Volume is optional; a negative/non-finite volume becomes 0.
    """
    ts = _finite_number(timestamp)
    close = _finite_number(close_value)
    if ts is None or close is None or close <= 0:
        return None

    def _ohlc(value: object) -> float | None:
        if value is None:
            return close
        numeric = _finite_number(value)
        return numeric if numeric is not None and numeric > 0 else None

    open_price = _ohlc(open_value)
    high_price = _ohlc(high_value)
    low_price = _ohlc(low_value)
    if open_price is None or high_price is None or low_price is None:
        return None
    if high_price < max(open_price, close) or low_price > min(open_price, close):
        return None

    volume_value = _finite_number(volume)
    candle: dict[str, float | int] = {
        "x": int(ts),
        "o": open_price,
        "h": high_price,
        "l": low_price,
        "c": close,
        "v": int(volume_value) if volume_value is not None and volume_value >= 0 else 0,
    }
    for key, value in (("ma5", ma5), ("ma25", ma25)):
        moving_average = _finite_number(value)
        if moving_average is not None:
            candle[key] = moving_average
    return candle


def sanitize_history_payload(payload: object) -> dict[str, Any] | None:
    """Return a copy of a history payload containing only valid candles.

    Used at every cache read and write boundary so a payload persisted by an
    older build (with non-finite OHLC collapsed to zero) cannot be served or
    crash a consumer.  ``None`` means the payload is not a usable success
    payload and the caller should refetch instead of serving it.
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("error"):
        return copy.deepcopy(payload)

    history = payload.get("history")
    if not isinstance(history, list) or not history:
        return None

    clean_history: list[dict[str, float | int]] = []
    for bar in history:
        if not isinstance(bar, dict):
            continue
        candle = normalize_history_candle(
            bar.get("x"),
            bar.get("o"),
            bar.get("h"),
            bar.get("l"),
            bar.get("c"),
            bar.get("v"),
            bar.get("ma5"),
            bar.get("ma25"),
        )
        if candle is not None:
            clean_history.append(candle)

    if not clean_history:
        return None
    sanitized = copy.deepcopy(payload)
    sanitized["history"] = clean_history
    return sanitized


def coerce_datetime_index(index: Any) -> pd.DatetimeIndex:
    """Convert an index to ``pd.DatetimeIndex``, falling back to ``utc=True`` on mixed offsets."""
    if isinstance(index, pd.DatetimeIndex):
        return index
    try:
        converted = pd.to_datetime(index)
        if isinstance(converted, pd.DatetimeIndex):
            return converted
    except ValueError:
        pass
    try:
        return pd.to_datetime(index, utc=True)
    except ValueError:
        return pd.to_datetime(index, utc=True, format="ISO8601")


def normalize_history_frame(hist, inplace=False):
    """
    データフレームを正規化：インデックスを DatetimeIndex に変換、Close 列をチェック
    入力検証：非 DataFrame/None 入力に対応
    """
    if hist is None or getattr(hist, "empty", True):
        return pd.DataFrame()

    if not isinstance(hist, pd.DataFrame):
        logger.warning(
            "normalize_history_frame: non-DataFrame input: type=%s",
            type(hist).__name__,
        )
        return pd.DataFrame()

    try:
        frame = hist if inplace else hist.copy()
        if not isinstance(frame.index, pd.DatetimeIndex):
            try:
                frame.index = coerce_datetime_index(frame.index)
            except (ValueError, TypeError, OverflowError) as exc:
                logger.warning("Failed to convert history index to DatetimeIndex: %s", exc)
                return pd.DataFrame()

        if "Close" not in frame.columns and "close" in frame.columns:
            lower_to_canonical = {
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
                "volume": "Volume",
                "adj close": "Adj Close",
            }
            rename_map = {
                col: lower_to_canonical[col]
                for col in frame.columns
                if isinstance(col, str)
                and col in lower_to_canonical
                and lower_to_canonical[col] not in frame.columns
            }
            if rename_map:
                frame = frame.copy() if inplace else frame
                frame = frame.rename(columns=rename_map)
        if frame.columns.duplicated().any():
            frame = frame.loc[:, ~frame.columns.duplicated(keep="last")]
        if "Close" not in frame.columns:
            logger.warning("normalize_history_frame: 'Close' column not found in DataFrame")
            return pd.DataFrame()

        # A NaT index reaches ``Timestamp.timestamp()`` in both the chart and
        # history serializers and can abort an otherwise usable response.
        # Treat it like a missing close value at the normalization boundary.
        # Non-finite closes (not just NaN) must also be removed here: the
        # candle writer rejects them, and a frame full of them would otherwise
        # look non-empty and defer the failure to the serializer.  Zero and
        # negative closes stay in the frame on purpose: ``build_stock_payload``
        # uses them to reject an unusable quote and its contract is tested.
        frame = frame[frame.index.notna()]
        return frame[frame["Close"].map(lambda value: _finite_number(value) is not None)]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        logger.exception("normalize_history_frame error")
        return pd.DataFrame()
