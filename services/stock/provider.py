"""YFinance プロバイダ本体。`services.stock_provider` からの純粋な移動。

`yf_session_manager` と `_handle_yf_rate_limit` はテストで
`patch(\"services.stock_provider.X\")` (名前置換) されるため、呼び出し時に
`services.stock_provider` 属性として解決する。`yf` / `time` への patch は共有
モジュールオブジェクトに対するものなので直接 import でよい。
"""

from __future__ import annotations

import concurrent.futures
import inspect
import io
import logging
import math
import numbers
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, TypeVar
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from constants import CurlRequestsTimeout, RequestsTimeout
from services.stock import _shim
from services.stock.errors import (
    YFDataException,
    YFException,
    YFInvalidPeriodError,
    YFRateLimitError,
    YFTickerMissingError,
    _is_yfinance_invalid_symbol_error,
    _is_yfinance_rate_limit_error,
)
from services.stock.retry import (
    is_retriable_http_error,
    suppress_yfinance_retry_reset,
    with_yfinance_retry,
)
from services.stock.sanitize import _finite_float, sanitize_fundamental_dict
from session_manager import register_auth_reset_listener
from utils.caching import (
    history_frame_disk_key,
    history_short_cache_key,
    legacy_history_frame_disk_key,
)
from utils.http_utils import bounded_session_get, close_response_quietly
from utils.normalization import (
    coerce_datetime_index,
    is_bool_like,
    is_jp_stock_code,
    normalize_history_frame,
    normalize_search_limit,
)
from utils.threading import DaemonThreadPoolExecutor
from utils.tradingview_mapper import get_ticker_exchange, resolve_exchange_prefix

logger = logging.getLogger("services.stock_provider")

_YF_CONFIG_LOCK = threading.Lock()
_YF_DOWNLOAD_CHUNK_SIZE = 25


def ensure_yfinance_exceptions_visible() -> None:
    """Disable silent yfinance exception hiding once without per-call race or warnings."""
    with _YF_CONFIG_LOCK:
        for yf_mod in (yf, getattr(_shim(), "yf", None)):
            cfg = getattr(yf_mod, "config", None)
            if cfg is None:
                continue
            for section_name in ("debug", "network"):
                section = getattr(cfg, section_name, None)
                if section is not None and getattr(section, "hide_exceptions", None) is True:
                    try:
                        section.hide_exceptions = False
                    except (AttributeError, TypeError, RuntimeError):
                        pass


def clear_price_history_last_error(ticker: Any) -> None:
    """Clear any stale ``_price_history._last_error`` before reusing a cached ticker."""
    ph = getattr(ticker, "_price_history", None)
    if ph is None:
        return
    try:
        if getattr(ph, "_last_error", None) is not None:
            ph._last_error = None
    except (AttributeError, TypeError, RuntimeError):
        pass


def raise_on_price_history_last_error(
    ticker: Any, symbol: str, m_state: Any, context: str = ""
) -> bool:
    """Inspect ``ticker._price_history._last_error`` so soft-swallowed failures surface.

    Returns ``True`` when a non-raising soft error was observed (so callers do not
    treat the empty frame as a healthy probe/reset), ``False`` when clean.
    """
    ph = getattr(ticker, "_price_history", None)
    last_err = getattr(ph, "_last_error", None)
    if not last_err:
        return False
    if isinstance(last_err, Exception):
        err_exc: Exception = last_err
    else:
        err_exc = RuntimeError(str(last_err))
    if _is_yfinance_rate_limit_error(err_exc):
        raise YFRateLimitError()
    if is_retriable_http_error(err_exc):
        raise err_exc
    err_lower = str(last_err).lower()
    if "timeout" in err_lower or "timed out" in err_lower:
        raise TimeoutError(str(last_err))
    if "connection" in err_lower:
        raise ConnectionError(str(last_err))
    clear_price_history_last_error(ticker)
    if _is_yfinance_invalid_symbol_error(err_exc) and hasattr(
        m_state, "mark_negative_cached_symbol"
    ):
        m_state.mark_negative_cached_symbol(symbol, str(last_err))
    logger.debug("yfinance _last_error for %s (%s): %s", symbol, context or "history", last_err)
    return True


class _DownloadLogCaptureDispatcher(logging.Filter):
    """Thread-safe static dispatcher capturing yfinance ERROR logs per active thread.

    Registered once on the ``yfinance`` logger so concurrent downloads never
    mutate ``yf_logger.filters`` while another thread iterates it.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._buffers: dict[int, list[str]] = {}

    def register(self, thread_id: int) -> list[str]:
        buf: list[str] = []
        with self._lock:
            self._buffers[thread_id] = buf
        return buf

    def unregister(self, thread_id: int, buf: list[str]) -> None:
        with self._lock:
            if self._buffers.get(thread_id) is buf:
                self._buffers.pop(thread_id, None)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            tid = record.thread
            if tid is not None:
                with self._lock:
                    buf = self._buffers.get(tid)
                if buf is not None:
                    try:
                        buf.append(record.getMessage())
                    except Exception:
                        pass
        return True


_YF_DOWNLOAD_LOG_DISPATCHER = _DownloadLogCaptureDispatcher()
_YF_DOWNLOAD_LOG_DISPATCHER_INSTALLED = False


def _ensure_download_log_dispatcher_installed() -> None:
    global _YF_DOWNLOAD_LOG_DISPATCHER_INSTALLED
    if _YF_DOWNLOAD_LOG_DISPATCHER_INSTALLED:
        return
    with _YF_CONFIG_LOCK:
        if not _YF_DOWNLOAD_LOG_DISPATCHER_INSTALLED:
            yf_logger = logging.getLogger("yfinance")
            if _YF_DOWNLOAD_LOG_DISPATCHER not in yf_logger.filters:
                yf_logger.filters.insert(0, _YF_DOWNLOAD_LOG_DISPATCHER)
            _YF_DOWNLOAD_LOG_DISPATCHER_INSTALLED = True


def _normalize_major_holders_frame(df: pd.DataFrame) -> dict[str, Any]:
    """Flatten a yfinance ``get_major_holders`` frame to {attribute: value}.

    SVC-15: ``DataFrame.to_dict()`` defaults to the ``dict`` orient, producing
    ``{column: {index: value}}`` (e.g. ``{"Value": {...}}``) instead of the
    flat mapping the endpoint implies, and yfinance's frame shape drifted
    across versions. Two shapes are handled explicitly:

    * legacy two-column ``Label``/``Value`` frame, and
    * attribute-indexed single-column frame (index=attribute, column=Value).

    Anything else falls back to the first column keyed by index rather than
    fabricating nested dicts.
    """
    if "Label" in df.columns and "Value" in df.columns:
        result: dict[str, Any] = {}
        for label, value in zip(df["Label"], df["Value"], strict=False):
            if label is not None and value is not None:
                result[str(label)] = value
        return sanitize_fundamental_dict(result)
    if len(df.columns) >= 1:
        series = df.iloc[:, 0]
        return sanitize_fundamental_dict(
            {str(idx): val for idx, val in series.items() if val is not None}
        )
    return {}


# Bounded per-process cache of live ``yf.Ticker`` instances, keyed by symbol.
#
# Why this exists: ``yf.Ticker`` construction is cheap, but the *first* use of a
# fresh instance (``history()`` / ``fast_info`` / ``get_history_metadata()``)
# resolves the exchange timezone via a v8/finance/chart HTTP request that is
# memoized per instance. Recreating a Ticker for every call therefore costs an
# extra network round-trip per symbol per call. Reusing a live instance lets
# yfinance's own per-instance caches (``_tz``, ``PriceHistory._history_cache``,
# ``_history_metadata``) absorb repeat lookups within the TTL window.
#
# Entries are validated against the session manager on every hit: if the
# embedded session was reclaimed (idle reaper / UA-rotation epoch sweep /
# close_all) the ticker is rebuilt with a fresh session.
#
# Tunables live in the `services.stock_provider` facade (single owner) and
# are resolved via `_shim()` at call time so writes through the facade keep
# working.


_HistFn = TypeVar("_HistFn", bound=Callable[..., Any])


def _bind_unwrapped(target: Callable[..., Any]) -> Callable[[_HistFn], _HistFn]:
    """Attach ``__wrapped__`` for ``inspect.unwrap`` without distorting method typing."""

    def decorator(fn: _HistFn) -> _HistFn:
        fn.__dict__["__wrapped__"] = target
        return fn

    return decorator


class BaseStockProvider(ABC):
    """Abstract Base Class for Stock Providers."""

    @abstractmethod
    def get_ticker(self, symbol: str) -> Any | None:
        """Wrap ticker object instantiation with defensive validation."""

    @abstractmethod
    def get_history(self, symbol: str, period: str, interval: str = "1d") -> pd.DataFrame:
        """Fetch historical data for a specific stock ticker."""

    @abstractmethod
    def download_batch(
        self, symbols: list[str], period: str = "3mo", lightweight: bool = False
    ) -> pd.DataFrame:
        """Download historical series in batch for multiple tickers."""

    @abstractmethod
    def get_fast_info(self, symbol: str) -> dict:
        """Retrieve lightweight attributes for metadata caching."""

    @abstractmethod
    def get_info(self, symbol: str) -> dict:
        """Fetch full ticker info including fundamental data."""

    @abstractmethod
    def search(self, query: str, max_results: int = 10) -> list[dict]:
        """Search for stocks/instruments by query string."""


class YFinanceProvider(BaseStockProvider):
    """Yahoo Finance API provider implementation."""

    def __init__(self, market_state: Any | None = None):
        self._market_state = market_state
        self._ticker_cache: dict[str, tuple[Any, Any, float]] = {}
        self._ticker_cache_lock = threading.Lock()
        # Automatically drop ticker cache when yfinance sessions/cookies are reset
        register_auth_reset_listener(self.clear_ticker_cache)

    def _get_market_state(self) -> Any:
        if self._market_state is not None:
            return self._market_state
        from app_state import app_state

        return app_state.market

    def clear_ticker_cache(self) -> None:
        """Drop all cached Ticker instances (session rotations / test resets)."""
        with self._ticker_cache_lock:
            self._ticker_cache.clear()

    def get_ticker(self, symbol: str) -> Any | None:
        m_state = self._get_market_state()
        if (
            hasattr(m_state, "is_negative_cached_symbol")
            and m_state.is_negative_cached_symbol(symbol) is True
        ):
            logger.debug("symbol %s is in negative cache; skipping get_ticker", symbol)
            return None
        if m_state.is_yf_rate_limited():
            return None
        try:
            sess = _shim().yf_session_manager.get_session()
        except RuntimeError as exc:
            logger.debug("yf_session_manager.get_session() aborted for %s: %s", symbol, exc)
            return None
        now = time.monotonic()
        with self._ticker_cache_lock:
            entry = self._ticker_cache.get(symbol)
            if entry is not None:
                cached, cached_sess, ts = entry
                if (
                    (now - ts) < _shim()._TICKER_CACHE_TTL_SEC
                    and cached_sess is sess
                    and _shim().yf_session_manager.is_session_alive(cached_sess)
                ):
                    # Sliding TTL: refresh the timestamp on hit so hot symbols
                    # keep their live Ticker (and its per-instance caches)
                    # across sync cycles, and eviction order reflects usage.
                    self._ticker_cache.pop(symbol, None)
                    self._ticker_cache[symbol] = (cached, cached_sess, now)
                    return cached
                self._ticker_cache.pop(symbol, None)
        try:
            ticker = yf.Ticker(symbol, session=sess)
        except (ValueError, TypeError, AttributeError, RuntimeError, OSError) as exc:
            logger.debug("yf.Ticker creation failed for %s: %s", symbol, exc)
            return None
        with self._ticker_cache_lock:
            self._ticker_cache.pop(symbol, None)
            self._ticker_cache[symbol] = (ticker, sess, now)
            if len(self._ticker_cache) > _shim()._TICKER_CACHE_MAX:
                # Evict the oldest (insertion-ordered) entry to bound memory.
                for key in list(self._ticker_cache):
                    if key != symbol:
                        del self._ticker_cache[key]
                        break
        return ticker

    def _infer_exchange_from_symbol(self, symbol: str) -> str | None:
        """Resolve a TradingView exchange prefix from the symbol alone.

        Pure heuristic — never performs network I/O. Keeps Japanese stocks
        (``.T``) and index tickers (``^``) out of the network-backed exchange
        lookup path used by ``_pre_warm_caches_from_history`` /
        ``get_fast_info``, which is a frequent source of extra
        v8/finance/chart requests on a cold start.
        """
        if not isinstance(symbol, str):
            return None
        s = symbol.strip().upper()
        if not s:
            return None
        if s.endswith(".T"):
            return "TSE"
        if s.startswith("^"):
            return "INDEX"
        return None

    def _get_history_impl(
        self,
        symbol: str,
        period: str,
        interval: str = "1d",
        *,
        use_retry: bool = True,
    ) -> pd.DataFrame:
        from constants import (
            HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
            HISTORY_CIRCUIT_BREAKER_THRESHOLD,
        )
        from utils.normalization import history_circuit_key

        m_state = self._get_market_state()
        # The same canonical key the route/service layer reports. Deriving it
        # from the symbol keeps callers without an explicit market (the sync
        # worker) in the same failure bucket.
        circuit_key = history_circuit_key(symbol)

        # Speedup: serve a short-lived in-memory copy to avoid duplicate fetches
        # of the same (symbol, period, interval) within one sync cycle. This is
        # deliberately checked *before* the availability gates: a cache hit
        # performs no network I/O, so an open circuit or a 429 window must not
        # turn a known-good cached frame into an empty result. The gates still
        # protect the network fetch below, which is where they are meaningful.
        interval = interval or "1d"
        cache_key = history_short_cache_key(symbol, period, interval)
        try:
            with m_state.yfinance_short_cache_lock:
                cached_hist = m_state.yfinance_short_cache.get(cache_key)
            if cached_hist is not None:
                logger.debug(
                    "yfinance history cache hit symbol=%s period=%s interval=%s",
                    symbol,
                    period,
                    interval,
                )
                suppress_yfinance_retry_reset()
                if isinstance(cached_hist, pd.DataFrame):
                    return cached_hist.copy()
                return cached_hist
        except (AttributeError, KeyError, RuntimeError):
            cached_hist = None

        enter_fn = getattr(m_state, "enter_circuit_call", None)
        decision = enter_fn("yfinance_history", symbol=circuit_key) if callable(enter_fn) else None
        if isinstance(decision, tuple) and len(decision) == 3:
            allowed, probe_claimed, deny_reason = decision
        else:
            allowed = not m_state.is_circuit_open("yfinance_history", symbol=circuit_key)
            probe_claimed = False
            deny_reason = "open" if not allowed else ""
        if not allowed:
            logger.info("stock-history circuit %s symbol=%s", deny_reason or "open", circuit_key)
            suppress_yfinance_retry_reset()
            disk_hist = self._load_history_disk_fallback(symbol, period, interval)
            if disk_hist is not None and not disk_hist.empty:
                return disk_hist
            return pd.DataFrame()

        try:
            if m_state.is_yf_rate_limited():
                logger.info("yfinance is rate-limited; skipping history fetch symbol=%s", symbol)
                suppress_yfinance_retry_reset()
                disk_hist = self._load_history_disk_fallback(symbol, period, interval)
                if disk_hist is not None and not disk_hist.empty:
                    return disk_hist
                return pd.DataFrame()

            if use_retry:
                normalized, outcome = self._fetch_history_with_retry(
                    symbol, period, interval, cache_key, m_state
                )
            else:
                fetch_once = inspect.unwrap(self._fetch_history_with_retry)
                normalized, outcome = fetch_once(self, symbol, period, interval, cache_key, m_state)
            if outcome == "disk_fallback":
                disk_hist = self._load_history_disk_fallback(symbol, period, interval)
                if disk_hist is not None and not disk_hist.empty:
                    return disk_hist
                return pd.DataFrame()
            if outcome == "success":
                m_state.report_circuit_result("yfinance_history", success=True, symbol=circuit_key)
                probe_claimed = False
            return normalized
        except (TimeoutError, RequestsTimeout, CurlRequestsTimeout):
            m_state.report_circuit_result(
                "yfinance_history",
                success=False,
                symbol=circuit_key,
                threshold=HISTORY_CIRCUIT_BREAKER_THRESHOLD,
                open_sec=HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
            )
            probe_claimed = False
            raise
        except Exception as exc:
            exc_name = type(exc).__name__
            if not _is_yfinance_rate_limit_error(exc) and (
                is_retriable_http_error(exc)
                or "Timeout" in exc_name
                or "Connection" in exc_name
            ):
                m_state.report_circuit_result(
                    "yfinance_history",
                    success=False,
                    symbol=circuit_key,
                    threshold=HISTORY_CIRCUIT_BREAKER_THRESHOLD,
                    open_sec=HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
                )
                probe_claimed = False
            raise
        finally:
            if probe_claimed and hasattr(m_state, "release_circuit_probe"):
                m_state.release_circuit_probe("yfinance_history", symbol=circuit_key)

    def _get_history_no_retry(self, symbol: str, period: str, interval: str = "1d") -> pd.DataFrame:
        return self._get_history_impl(symbol, period, interval, use_retry=False)

    @_bind_unwrapped(_get_history_no_retry)
    def get_history(self, symbol: str, period: str, interval: str = "1d") -> pd.DataFrame:
        return self._get_history_impl(symbol, period, interval, use_retry=True)

    @with_yfinance_retry(max_retries=3, base_delay=1.0, backoff_factor=2.0)
    def _fetch_history_with_retry(
        self,
        symbol: str,
        period: str,
        interval: str,
        cache_key: str,
        m_state: Any,
    ) -> tuple[pd.DataFrame, str]:
        from constants import YFINANCE_TIMEOUT_SINGLE
        from utils.normalization import normalize_history_frame

        t = self.get_ticker(symbol)
        if not t:
            suppress_yfinance_retry_reset()
            return pd.DataFrame(), "disk_fallback"

        try:
            ensure_yfinance_exceptions_visible()
            result = t.history(
                period=period,
                interval=interval,
                auto_adjust=True,
                actions=False,
                timeout=YFINANCE_TIMEOUT_SINGLE,
            )
            if (
                result is None or (isinstance(result, pd.DataFrame) and result.empty)
            ) and raise_on_price_history_last_error(t, symbol, m_state, context="get_history"):
                suppress_yfinance_retry_reset()
                return pd.DataFrame(), "empty"
            try:
                _shim().yf_session_manager.reset_consecutive_401_count()
            except (AttributeError, RuntimeError):
                pass
            normalized = normalize_history_frame(result)
            if not normalized.empty:
                clear_price_history_last_error(t)
                try:
                    with m_state.yfinance_short_cache_lock:
                        m_state.yfinance_short_cache[cache_key] = normalized.copy()
                except (AttributeError, RuntimeError, TypeError) as cache_exc:
                    logger.debug("Failed to cache yfinance history for %s: %s", symbol, cache_exc)
            return normalized, "success"
        except (TimeoutError, RequestsTimeout, CurlRequestsTimeout) as timeout_exc:
            logger.debug("stock-history timeout symbol=%s err=%s", symbol, timeout_exc)
            raise
        except YFTickerMissingError as exc:
            logger.debug("yfinance ticker/prices missing for %s: %s", symbol, exc)
            if _is_yfinance_invalid_symbol_error(exc):
                m_state.mark_negative_cached_symbol(symbol, str(exc))
            suppress_yfinance_retry_reset()
            return pd.DataFrame(), "empty"
        except YFInvalidPeriodError as exc:
            logger.debug("yfinance invalid period for %s: %s", symbol, exc)
            suppress_yfinance_retry_reset()
            return pd.DataFrame(), "empty"
        except YFDataException:
            raise
        except (
            YFException,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            RuntimeError,
            OSError,
        ) as exc:
            logger.debug("stock-history error symbol=%s err=%s", symbol, exc, exc_info=True)
            # Rate-limit detection/recording is owned by @with_yfinance_retry:
            # re-raising here lets the decorator apply ONE graduated backoff
            # instead of double-counting the same 429 (streak grew 2x per
            # failure before this was consolidated).
            if _is_yfinance_rate_limit_error(exc):
                raise
            exc_name = type(exc).__name__
            if (
                is_retriable_http_error(exc)
                or "Timeout" in exc_name
                or "Connection" in exc_name
            ):
                raise
            suppress_yfinance_retry_reset()
            return pd.DataFrame(), "empty"

    def _derive_quote_from_history(self, df: pd.DataFrame, symbol: str) -> dict | None:
        """history DataFrame の末尾行から最新の quote 相当データを合成する。

        v7/finance/quote エンドポイントは Yahoo 側で厳しく制限・廃止されつつ
        あり 429/439 の直接的な原因となるため、quote 取得は行わず、もともと
        取得済みの history から price / previousClose / volume / marketTime を
        合成する。これにより yfinance リクエスト数を大幅に削減できる。
        """
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            return None
        try:
            last_row = df.iloc[-1]
            price = last_row.get("Close")
            prev_close = None
            if len(df) >= 2:
                prev_close = df["Close"].iloc[-2]
            volume = last_row.get("Volume")
            open_p = last_row.get("Open")
            high = last_row.get("High")
            low = last_row.get("Low")

            market_time_sec = None
            idx = df.index[-1]
            try:
                ts_attr = getattr(idx, "timestamp", None)
                if callable(ts_attr):
                    # pandas.Timestamp exposes timestamp() as a method.
                    market_time_sec = float(ts_attr())  # type: ignore[arg-type, operator]
                elif ts_attr is not None:
                    market_time_sec = float(ts_attr)
            except (AttributeError, TypeError, ValueError, OverflowError):
                market_time_sec = None

            price_value = _finite_float(price)
            if price_value is None or price_value <= 0.0:
                return None
            prev_close_value = _finite_float(prev_close)
            if prev_close_value is not None and prev_close_value <= 0.0:
                prev_close_value = None
            volume_value = _finite_float(volume, default=0.0)
            if volume_value is None or volume_value <= 0.0:
                volume_value = 0.0
                if "Volume" in df.columns:
                    numeric_vols = pd.to_numeric(
                        df["Volume"].where(~df["Volume"].map(is_bool_like)),
                        errors="coerce",
                    )
                    pos_vols = numeric_vols[numeric_vols > 0]
                    if not pos_vols.empty:
                        cand_vol = _finite_float(pos_vols.iloc[-1], default=0.0)
                        volume_value = cand_vol if cand_vol is not None and cand_vol > 0.0 else 0.0
            open_value = _finite_float(open_p)
            if open_value is not None and open_value <= 0.0:
                open_value = None
            high_value = _finite_float(high)
            if high_value is not None and high_value <= 0.0:
                high_value = None
            low_value = _finite_float(low)
            if low_value is not None and low_value <= 0.0:
                low_value = None
            market_time_value = _finite_float(market_time_sec)
            quote = {
                "symbol": symbol,
                "regularMarketPrice": price_value,
                "regularMarketPreviousClose": prev_close_value,
                "regularMarketVolume": max(0, int(volume_value)),
                "regularMarketOpen": open_value,
                "regularMarketDayHigh": high_value,
                "regularMarketDayLow": low_value,
                "regularMarketTime": market_time_value,
            }
            return quote
        except (KeyError, IndexError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            logger.debug("Failed to derive quote from history for %s: %s", symbol, exc)
            return None

    def _load_history_disk_fallback(
        self, symbol: str, period: str, interval: str
    ) -> pd.DataFrame | None:
        """Load a disk-cached frame produced for the exact requested interval.

        Legacy entries written before the interval became part of the key are
        valid daily bars only, so they are consulted exclusively when the
        caller asked for ``1d``.  Serving them for an intraday request would
        return daily candles while the payload still reported the intraday
        interval.
        """
        frame = self._load_history_from_disk_cache(
            history_frame_disk_key(symbol, period, interval)
        )
        if (frame is None or frame.empty) and interval == "1d":
            frame = self._load_history_from_disk_cache(
                legacy_history_frame_disk_key(symbol, period)
            )
        return frame

    def _fetch_single_history(self, symbol: str, period: str, m_state: Any) -> pd.DataFrame:
        """単一銘柄の履歴を yfinance から取得し、キャッシュを更新する"""
        disk_key = history_frame_disk_key(symbol, period, "1d")
        try:
            df = self.get_history(symbol, period=period)
            if df is not None and not df.empty:
                try:
                    data = {
                        "type": "dataframe",
                        "json_data": df.to_json(orient="split", date_format="iso"),
                    }
                    from app_state import app_state

                    app_state.stock_disk_cache.set(disk_key, data)
                except (OSError, TypeError, ValueError) as cache_exc:
                    logger.debug("Failed to save df to disk cache for %s: %s", symbol, cache_exc)
                return df
        except (
            YFRateLimitError,
            YFException,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            AttributeError,
            OSError,
        ) as exc:
            # @with_yfinance_retry owns rate-limit recording; re-marking here
            # would add a second strike for the same upstream 429.
            logger.warning("Failed to fetch history for %s: %s", symbol, exc)
        cached = self._load_history_disk_fallback(symbol, period, "1d")
        if cached is not None and not cached.empty:
            return cached
        return pd.DataFrame()

    @staticmethod
    def _load_history_from_disk_cache(disk_key: str) -> pd.DataFrame | None:
        """ディスクキャッシュから履歴DataFrameの読み出しを試みる"""
        try:
            from app_state import app_state

            data = app_state.stock_disk_cache.get(disk_key)
            if data and isinstance(data, dict) and data.get("type") == "dataframe":
                json_str = data.get("json_data")
                if json_str:
                    df = pd.read_json(io.StringIO(json_str), orient="split")
                    if not df.empty:
                        df.index = coerce_datetime_index(df.index)
                        return df
        except (OSError, ValueError, KeyError, TypeError) as disk_exc:
            logger.debug("Disk cache retrieval failed for %s: %s", disk_key, disk_exc)
        return None

    def _merge_quote_into_history(self, df: pd.DataFrame, quote: dict, symbol: str) -> pd.DataFrame:
        """最新の一括 quote 情報を履歴 DataFrame にマージする"""
        if df is None or df.empty:
            return pd.DataFrame()

        price = _finite_float(quote.get("regularMarketPrice"))
        if price is None or price <= 0:
            return df

        df = df.copy()

        volume_raw = _finite_float(quote.get("regularMarketVolume", 0), default=0.0)
        volume = int(max(0.0, volume_raw)) if volume_raw is not None else 0
        raw_open = _finite_float(quote.get("regularMarketOpen"), default=None)
        open_p = raw_open if (raw_open is not None and raw_open > 0) else price
        raw_high = _finite_float(quote.get("regularMarketDayHigh"), default=None)
        raw_low = _finite_float(quote.get("regularMarketDayLow"), default=None)
        high = (
            max(raw_high, open_p, price)
            if (raw_high is not None and raw_high > 0)
            else max(open_p, price)
        )
        low = (
            min(raw_low, open_p, price)
            if (raw_low is not None and raw_low > 0)
            else min(open_p, price)
        )

        market_time_sec = _finite_float(quote.get("regularMarketTime"))

        sym_upper = symbol.upper()
        is_jp = (
            sym_upper.endswith(".T")
            or is_jp_stock_code(sym_upper)
            or sym_upper in ("^N225", "^TOPX", "N225", "TOPX")
        )
        tz_str = "Asia/Tokyo" if is_jp else "America/New_York"
        local_tz: ZoneInfo | None = None
        try:
            local_tz = ZoneInfo(tz_str)
            dt = (
                datetime.fromtimestamp(market_time_sec, local_tz)
                if market_time_sec is not None
                else datetime.now(local_tz)
            )
        except (ValueError, KeyError, OSError, OverflowError):
            local_tz = None
            try:
                dt = (
                    datetime.fromtimestamp(market_time_sec, tz=UTC)
                    if market_time_sec is not None
                    else datetime.now(tz=UTC)
                )
            except (ValueError, OSError, OverflowError):
                dt = datetime.now(tz=UTC)

        date_str = dt.strftime("%Y-%m-%d")

        df_tz = getattr(df.index, "tz", None)
        if isinstance(df.index, pd.DatetimeIndex):
            new_ts = pd.to_datetime(date_str)
            if df_tz:
                try:
                    new_idx = new_ts.tz_localize(df_tz)
                except Exception:
                    try:
                        new_idx = new_ts.tz_convert(df_tz)
                    except Exception:
                        new_idx = pd.Timestamp(date_str, tz=df_tz)
            else:
                new_idx = new_ts.tz_localize(None) if getattr(new_ts, "tz", None) else new_ts
        else:
            new_idx = date_str

        last_idx = df.index[-1]
        if local_tz is not None and getattr(last_idx, "tzinfo", None) is not None:
            try:
                last_dt = last_idx.astimezone(local_tz)
            except Exception:
                last_dt = last_idx
        else:
            last_dt = last_idx
        last_date_str = (
            last_dt.strftime("%Y-%m-%d") if hasattr(last_dt, "strftime") else str(last_dt)
        )

        row_data = {
            "Open": open_p,
            "High": high,
            "Low": low,
            "Close": price,
            "Volume": volume,
        }

        for col in df.columns:
            if col not in row_data:
                if col in ("Dividends", "Stock Splits", "Capital Gains"):
                    row_data[col] = 0.0
                else:
                    row_data[col] = float(price)

        new_row = pd.Series(row_data, name=new_idx)

        if date_str == last_date_str:
            df.loc[last_idx] = new_row  # type: ignore[unsupported-operation]
        else:
            new_df = pd.DataFrame([new_row])
            df = pd.concat([df, new_df])
            df = df[~df.index.duplicated(keep="last")]  # type: ignore[unsupported-operation,bad-assignment]
            df = df.sort_index()

        return df

    def _pre_warm_caches_from_history(
        self,
        hist_by_symbol: dict[str, pd.DataFrame],
        m_state: Any,
        lightweight: bool = False,
    ) -> None:
        """取得済み history から price / currency 等を合成し、軽量キャッシュに注入する。

        v7/finance/quote 等の別エンドポイントは呼ばず、すでに取得済みの history
        DataFrame から前日終値・currency を合成する。これにより yfinance への
        リクエスト数を最小化する（429/439 の根本原因を排除）。
        """
        for symbol, df in hist_by_symbol.items():
            if df is None or not isinstance(df, pd.DataFrame) or df.empty:
                continue
            try:
                quote = self._derive_quote_from_history(df, symbol)
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("Failed to derive quote for %s: %s", symbol, exc)
                quote = None
            if not quote:
                continue

            prev_close = quote.get("regularMarketPreviousClose")
            currency = self._infer_currency_from_symbol(symbol)

            # Try to extract exchange metadata from history_metadata / fast_info.
            # The extraction is skipped entirely once the exchange is already
            # known (register_ticker_exchange keeps a process-wide cache), so
            # the per-symbol network calls below (history_metadata / fast_info)
            # happen at most once per symbol per process. This preserves the
            # "minimize yfinance requests to avoid 429/439" design contract of
            # this pre-warm pass.
            exchange = get_ticker_exchange(symbol)
            if exchange is None:
                # Zero-I/O heuristic first: .T -> TSE, ^ -> INDEX.
                exchange = self._infer_exchange_from_symbol(symbol)
            if exchange is None and not lightweight and not m_state.is_yf_rate_limited():
                try:
                    t = self.get_ticker(symbol)
                    if t:
                        if hasattr(t, "fast_info"):
                            exchange = getattr(t.fast_info, "exchange", None)
                        if not exchange:
                            metadata = getattr(t, "history_metadata", None)
                            if metadata is None and hasattr(t, "get_history_metadata"):
                                metadata = t.get_history_metadata()
                            if isinstance(metadata, (dict, Mapping)):
                                exchange = (
                                    metadata.get("exchangeName")
                                    or metadata.get("fullExchangeName")
                                    or metadata.get("exchange")
                                )
                except Exception as ex_exc:
                    if _is_yfinance_rate_limit_error(ex_exc):
                        _shim()._handle_yf_rate_limit(
                            ex_exc, m_state, context=f"pre-warm {symbol}"
                        )
                    logger.debug(
                        "Failed to extract exchange during pre-warm for %s: %s", symbol, ex_exc
                    )

            if exchange:
                from utils.tradingview_mapper import register_ticker_exchange

                register_ticker_exchange(symbol, exchange)

            # Normalize to the resolved TradingView prefix (e.g. "NasdaqGS" ->
            # "NASDAQ") so fastinfo_{symbol} and the payload exchange field are
            # consistent with the tv_symbol prefix.
            exchange = resolve_exchange_prefix(exchange)

            # fastinfo_{symbol} キャッシュの注入（get_fast_info の代替・補完）
            # Merge with any existing cached entry so already-fetched
            # marketCap/quoteType metadata is never overwritten by a pre-warm.
            fast_cache_key = f"fastinfo_{symbol}"
            fast_data = {
                "regularMarketPreviousClose": prev_close,
                "previousClose": prev_close,
                "currency": currency,
                "exchange": exchange,
                "symbol": symbol,
            }
            fast_data = {k: v for k, v in fast_data.items() if v is not None}
            try:
                with m_state.yfinance_short_cache_lock:
                    existing_fast = m_state.yfinance_short_cache.get(fast_cache_key)
                    if isinstance(existing_fast, dict):
                        merged_fast = dict(existing_fast)
                        for fk, fv in fast_data.items():
                            merged_fast.setdefault(fk, fv)
                        m_state.yfinance_short_cache[fast_cache_key] = merged_fast
                    else:
                        m_state.yfinance_short_cache[fast_cache_key] = fast_data
            except (AttributeError, RuntimeError, TypeError):
                pass

    @with_yfinance_retry(max_retries=2, base_delay=3.0, backoff_factor=3.0)
    def _yf_download_with_retry(
        self, cache_miss_symbols: list[str], period: str, timeout: float
    ) -> pd.DataFrame:
        """Run yf.download directly inside @with_yfinance_retry so transient errors retry."""
        if self._get_market_state().is_yf_rate_limited():
            suppress_yfinance_retry_reset()
            return pd.DataFrame()
        ensure_yfinance_exceptions_visible()
        sess = _shim().yf_session_manager.get_session()
        batch_workers = min(3, len(cache_miss_symbols))
        _ensure_download_log_dispatcher_installed()
        tid = threading.get_ident()
        captured_messages = _YF_DOWNLOAD_LOG_DISPATCHER.register(tid)
        try:
            batch_df = yf.download(
                tickers=cache_miss_symbols,
                period=period,
                interval="1d",
                group_by="column",
                session=sess,
                threads=batch_workers,
                auto_adjust=True,
                progress=False,
                timeout=timeout,
            )
        finally:
            _YF_DOWNLOAD_LOG_DISPATCHER.unregister(tid, captured_messages)
        captured_text = "\n".join(captured_messages).lower()
        if captured_text:
            if any(
                kw in captured_text
                for kw in ("yfratelimiterror", "too many requests", "rate limited", "429")
            ):
                raise YFRateLimitError()
            if (
                batch_df is None
                or (isinstance(batch_df, pd.DataFrame) and batch_df.empty)
            ) and any(kw in captured_text for kw in ("timeout", "timed out", "connection")):
                raise TimeoutError("yfinance batch download timed out")
        return batch_df

    @staticmethod
    def _concat_symbol_dataframes(dfs: list[pd.DataFrame]) -> pd.DataFrame:
        """Concatenate per-symbol MultiIndex DataFrames without dropping unaffected symbols."""
        if not dfs:
            return pd.DataFrame()
        normalized: list[pd.DataFrame] = []
        for df_col in dfs:
            if df_col.index.has_duplicates:
                df_col = df_col[~df_col.index.duplicated(keep="last")]
            normalized.append(df_col)
        if len(normalized) == 1:
            return normalized[0]
        has_dt = any(isinstance(df_col.index, pd.DatetimeIndex) for df_col in normalized)
        has_non_dt = any(not isinstance(df_col.index, pd.DatetimeIndex) for df_col in normalized)
        if has_dt and has_non_dt:
            coerced: list[pd.DataFrame] = []
            for df_col in normalized:
                if not isinstance(df_col.index, pd.DatetimeIndex):
                    try:
                        parsed_idx = pd.to_datetime(df_col.index, errors="raise")
                        if isinstance(parsed_idx, pd.DatetimeIndex):
                            df_copy = df_col.copy()
                            df_copy.index = parsed_idx
                            coerced.append(df_copy)
                            continue
                    except (ValueError, TypeError, OverflowError):
                        pass
                coerced.append(df_col)
            normalized = coerced
        tz_keys = {
            str(df_col.index.tz) if df_col.index.tz is not None else None
            for df_col in normalized
            if isinstance(df_col.index, pd.DatetimeIndex)
        }
        if len(tz_keys) > 1:
            aligned: list[pd.DataFrame] = []
            for df_col in normalized:
                idx = df_col.index
                if isinstance(idx, pd.DatetimeIndex):
                    df_copy = df_col.copy()
                    utc_idx = (
                        idx.tz_convert("UTC") if idx.tz is not None else idx.tz_localize("UTC")
                    )
                    df_copy.index = utc_idx
                    if df_copy.index.has_duplicates:
                        df_copy = df_copy[~df_copy.index.duplicated(keep="last")]
                    aligned.append(df_copy)
                else:
                    aligned.append(df_col)
            normalized = aligned
        try:
            return pd.concat(normalized, axis=1, sort=True)
        except (ValueError, TypeError, KeyError, pd.errors.InvalidIndexError) as exc:
            logger.warning(
                "Batch concat failed (%s); falling back to per-symbol incremental concat",
                exc,
            )
        merged = normalized[0]
        for df_col in normalized[1:]:
            try:
                merged = pd.concat([merged, df_col], axis=1)
            except (ValueError, TypeError, KeyError, pd.errors.InvalidIndexError) as item_exc:
                sym_label = (
                    list(df_col.columns.get_level_values(1))[:1]
                    if isinstance(df_col.columns, pd.MultiIndex)
                    else list(df_col.columns)[:1]
                )
                logger.warning("Skipping incompatible batch member %s: %s", sym_label, item_exc)
        return merged

    def download_batch(
        self, symbols: list[str], period: str = "3mo", lightweight: bool = False
    ) -> pd.DataFrame:
        from constants import YFINANCE_TIMEOUT_BATCH

        unique_symbols = list(dict.fromkeys(symbols))
        if not unique_symbols:
            return pd.DataFrame()

        m_state = self._get_market_state()

        # 各銘柄について、履歴データをキャッシュから引き出す、もしくは並行して取得する。
        # 注意: v7/finance/quote 等の別エンドポイントは使用しない。最新価格は
        # 取得済みの history から合成する（_derive_quote_from_history）。
        from app_state import app_state

        merged_dfs = []
        cache_miss_symbols = []
        hist_by_symbol = {}

        for symbol in unique_symbols:
            # a. インメモリキャッシュをチェック（レート制限中でも有効なキャッシュは活用する）
            cache_key = history_short_cache_key(symbol, period, "1d")
            try:
                with m_state.yfinance_short_cache_lock:
                    cached_hist = m_state.yfinance_short_cache.get(cache_key)
            except (AttributeError, RuntimeError):
                cached_hist = None

            if (
                cached_hist is not None
                and isinstance(cached_hist, pd.DataFrame)
                and not cached_hist.empty
            ):
                hist_by_symbol[symbol] = cached_hist.copy()
                continue

            # b. キャッシュにない場合はネガティブキャッシュを確認してからフェッチ対象にする
            if (
                hasattr(m_state, "is_negative_cached_symbol")
                and m_state.is_negative_cached_symbol(symbol) is True
            ):
                continue
            cache_miss_symbols.append(symbol)

        is_rate_limited = bool(m_state.is_yf_rate_limited())
        if cache_miss_symbols and is_rate_limited:
            logger.info(
                "yfinance is rate-limited; skipping network batch download for %d cache-miss symbols",
                len(cache_miss_symbols),
            )
            for sym in cache_miss_symbols:
                cached_disk = self._load_history_disk_fallback(sym, period, "1d")
                if cached_disk is not None and not cached_disk.empty:
                    hist_by_symbol[sym] = cached_disk
            cache_miss_symbols = []

        # キャッシュミスの銘柄を一括ダウンロード
        if cache_miss_symbols:
            logger.info(
                "Cache miss for %d symbols; fetching in batch via yf.download",
                len(cache_miss_symbols),
            )
            for chunk_start in range(0, len(cache_miss_symbols), _YF_DOWNLOAD_CHUNK_SIZE):
                if m_state.is_yf_rate_limited():
                    break
                chunk = cache_miss_symbols[chunk_start : chunk_start + _YF_DOWNLOAD_CHUNK_SIZE]
                try:
                    batch_downloaded = self._yf_download_with_retry(
                        chunk, period, YFINANCE_TIMEOUT_BATCH
                    )
                    if (
                        batch_downloaded is not None
                        and isinstance(batch_downloaded, pd.DataFrame)
                        and not batch_downloaded.empty
                    ):
                        for sym in chunk:
                            try:
                                if isinstance(batch_downloaded.columns, pd.MultiIndex):
                                    sym_upper = sym.upper()
                                    lvl1 = batch_downloaded.columns.get_level_values(1)
                                    lvl0 = batch_downloaded.columns.get_level_values(0)
                                    if sym in lvl1:
                                        sym_df = batch_downloaded.xs(sym, axis=1, level=1)
                                    elif sym_upper in lvl1:
                                        sym_df = batch_downloaded.xs(sym_upper, axis=1, level=1)
                                    elif sym in lvl0:
                                        sym_df = batch_downloaded.xs(sym, axis=1, level=0)
                                    elif sym_upper in lvl0:
                                        sym_df = batch_downloaded.xs(sym_upper, axis=1, level=0)
                                    else:
                                        continue
                                elif len(chunk) == 1:
                                    sym_df = batch_downloaded.copy()
                                else:
                                    continue
                                sym_df = normalize_history_frame(sym_df)
                                if not sym_df.empty:
                                    hist_by_symbol[sym] = sym_df
                                    # Cache it
                                    cache_key = history_short_cache_key(sym, period, "1d")
                                    disk_key = history_frame_disk_key(sym, period, "1d")
                                    with m_state.yfinance_short_cache_lock:
                                        m_state.yfinance_short_cache[cache_key] = sym_df.copy()
                                    try:
                                        data = {
                                            "type": "dataframe",
                                            "json_data": sym_df.to_json(
                                                orient="split", date_format="iso"
                                            ),
                                        }
                                        app_state.stock_disk_cache.set(disk_key, data)
                                    except Exception:
                                        logger.debug("Failed to cache history for %s", sym)
                            except Exception as e:
                                logger.debug("Failed to extract %s from yf.download: %s", sym, e)
                except Exception as exc:
                    logger.warning(
                        "Batch yf.download failed: %s. Falling back to parallel individual fetches.",
                        exc,
                    )
                    # @with_yfinance_retry owns rate-limit recording for the
                    # decorated batch call; re-marking here would double-count it.

            # Fallback for any symbols that still missed
            remaining_miss = [sym for sym in cache_miss_symbols if sym not in hist_by_symbol]
            if remaining_miss:
                if lightweight:
                    logger.info(
                        "Lightweight mode: skipping parallel fetches for %d missed symbols",
                        len(remaining_miss),
                    )
                elif m_state.is_yf_rate_limited():
                    # F-6: Skip parallel individual fetches when rate-limited to
                    # avoid a burst of requests that would worsen the 429 block.
                    logger.info(
                        "yfinance rate-limited; skipping parallel fallback fetches for %d symbols",
                        len(remaining_miss),
                    )
                else:
                    logger.info(
                        "Falling back to parallel fetches for %d remaining missed symbols",
                        len(remaining_miss),
                    )
                    with DaemonThreadPoolExecutor(
                        max_workers=3, thread_name_prefix="stock-parallel-hist"
                    ) as pool:
                        futures = {
                            pool.submit(self._fetch_single_history, sym, period, m_state): sym
                            for sym in remaining_miss
                        }
                        for future in concurrent.futures.as_completed(futures):
                            sym = futures[future]
                            try:
                                df = future.result()
                                if df is not None and not df.empty:
                                    hist_by_symbol[sym] = df
                            except (
                                YFRateLimitError,
                                ValueError,
                                TypeError,
                                RuntimeError,
                                AttributeError,
                                OSError,
                            ) as e:
                                logger.warning(
                                    "Failed to fetch single history in batch for %s: %s", sym, e
                                )

            # Fallback to disk cache for any symbols that still failed network fetch
            for sym in cache_miss_symbols:
                if sym not in hist_by_symbol:
                    cached_disk = self._load_history_disk_fallback(sym, period, "1d")
                    if cached_disk is not None:
                        hist_by_symbol[sym] = cached_disk

        # 3. 取得済み history から price / currency 等を合成し軽量キャッシュに注入。
        #    別エンドポイント(quote)は呼ばず、history から合成するため 429 を抑制。
        self._pre_warm_caches_from_history(
            hist_by_symbol, m_state, lightweight=(lightweight or is_rate_limited)
        )

        # 各銘柄の履歴 DataFrame を MultiIndex 列 (symbol レベル) で結合する
        for symbol in unique_symbols:
            df = hist_by_symbol.get(symbol)
            if df is None or not isinstance(df, pd.DataFrame) or df.empty:
                continue
            df_col = df.copy()
            df_col.columns = pd.MultiIndex.from_product([df_col.columns, [symbol]])
            merged_dfs.append(df_col)

        return self._concat_symbol_dataframes(merged_dfs)

    def _infer_currency_from_symbol(self, symbol: str) -> str | None:
        """Infer currency from symbol suffix — no yfinance call needed.

        Japanese stocks listed on TSE use the .T suffix and trade in JPY.
        Index tickers (^ prefix) are typically in USD.
        All others default to None (caller handles fallback).
        """
        sym_upper = symbol.upper()
        if sym_upper.endswith(".T"):
            return "JPY"
        if sym_upper.endswith("=X"):
            if len(sym_upper) >= 8:
                return sym_upper[-5:-2]
            if len(sym_upper) == 5:
                return sym_upper[:-2]

        INDEX_CURRENCY_MAP = {
            "^N225": "JPY",
            "^TOPX": "JPY",
            "^KS11": "KRW",
            "^HSI": "HKD",
            "^FTSE": "GBP",
            "^STOXX50E": "EUR",
            "^GDAXI": "EUR",
            "^FCHI": "EUR",
        }
        if sym_upper in INDEX_CURRENCY_MAP:
            return INDEX_CURRENCY_MAP[sym_upper]

        if sym_upper.startswith("^"):
            return "USD"
        if is_jp_stock_code(sym_upper):
            return "JPY"
        if "." not in sym_upper:
            return "USD"
        return None

    @with_yfinance_retry(max_retries=2, base_delay=1.0, backoff_factor=2.0)
    def get_fast_info(self, symbol: str) -> dict:
        m_state = self._get_market_state()
        # Speedup: reuse cached fast_info (previous close, currency, etc.) which
        # rarely changes within a sync cycle. Serve it before the rate-limit
        # gate: a cache hit is not a network call, so a 429 must not discard
        # known-good metadata. The gate below still blocks the network path.
        cache_key = f"fastinfo_{symbol}"
        cached_fast: dict[str, Any] | None = None
        is_rate_limited = m_state.is_yf_rate_limited()
        try:
            with m_state.yfinance_short_cache_lock:
                raw_cached = m_state.yfinance_short_cache.get(cache_key)
            if isinstance(raw_cached, dict):
                cached_fast = dict(raw_cached)
                if is_rate_limited or (
                    "marketCap" in cached_fast or "quoteType" in cached_fast
                ):
                    suppress_yfinance_retry_reset()
                    return cached_fast
        except (AttributeError, RuntimeError):
            cached_fast = None

        if is_rate_limited:
            suppress_yfinance_retry_reset()
            return cached_fast if isinstance(cached_fast, dict) else {}

        t = self.get_ticker(symbol)
        if not t:
            suppress_yfinance_retry_reset()
            return cached_fast if isinstance(cached_fast, dict) else {}
        try:
            fast = t.fast_info

            def _fast_get(field_names):
                for field_name in field_names:
                    try:
                        if isinstance(fast, dict) and field_name in fast:
                            value = fast.get(field_name)
                        else:
                            value = getattr(fast, field_name, None)
                    except (KeyError, ValueError, TypeError, AttributeError) as field_exc:
                        if _is_yfinance_rate_limit_error(field_exc) or is_retriable_http_error(
                            field_exc
                        ):
                            raise
                        exc_name = type(field_exc).__name__
                        if "Timeout" in exc_name or "Connection" in exc_name:
                            raise
                        logger.debug(
                            "fast_info field %s failed for %s: %s",
                            field_name,
                            symbol,
                            field_exc,
                        )
                        value = None
                    if value is not None:
                        return value
                return None

            prev_close = _fast_get(
                ["previous_close", "regular_market_previous_close", "previousClose"]
            )
            currency = _fast_get(["currency", "financial_currency"])
            if currency is None:
                try:
                    metadata = getattr(t, "history_metadata", None)
                    if metadata is None:
                        metadata = t.get_history_metadata()
                    if isinstance(metadata, (dict, Mapping)) and metadata.get("currency"):
                        currency = metadata.get("currency")
                except Exception as exc:
                    if _is_yfinance_rate_limit_error(exc) or is_retriable_http_error(exc):
                        raise
                    exc_name = type(exc).__name__
                    if "Timeout" in exc_name or "Connection" in exc_name:
                        raise
                    logger.debug("Failed to retrieve history metadata for %s: %s", symbol, exc)
            if currency is None:
                # quoteSummary (t.info) は呼ばず、シンボル suffix から推測する。
                # t.info は Yahoo に制限されたエンドポイントで 429/439 の原因となる。
                currency = self._infer_currency_from_symbol(symbol)

            exchange = _fast_get(["exchange"]) or get_ticker_exchange(symbol)
            if exchange is None:
                # Zero-I/O heuristic first: .T -> TSE, ^ -> INDEX.
                exchange = self._infer_exchange_from_symbol(symbol)
            if exchange is None:
                # Only fall back to history metadata (a potential yfinance
                # request on a fresh Ticker) when the exchange is not already
                # registered in the TradingView symbol cache.
                try:
                    metadata = getattr(t, "history_metadata", None)
                    if metadata is None and hasattr(t, "get_history_metadata"):
                        metadata = t.get_history_metadata()
                    if isinstance(metadata, (dict, Mapping)):
                        exchange = (
                            metadata.get("exchangeName")
                            or metadata.get("fullExchangeName")
                            or metadata.get("exchange")
                        )
                except Exception as exc:
                    if _is_yfinance_rate_limit_error(exc) or is_retriable_http_error(exc):
                        raise
                    exc_name = type(exc).__name__
                    if "Timeout" in exc_name or "Connection" in exc_name:
                        raise
                    logger.debug(
                        "Failed to retrieve history metadata exchange for %s: %s", symbol, exc
                    )
            # Normalize to the resolved TradingView prefix (e.g. "NasdaqGS" ->
            # "NASDAQ") so fastinfo_{symbol} and the payload exchange field are
            # consistent with the tv_symbol prefix.
            exchange = resolve_exchange_prefix(exchange)

            if exchange:
                from utils.tradingview_mapper import register_ticker_exchange

                register_ticker_exchange(symbol, exchange)

            mapped_info = {
                "shortName": None,
                "regularMarketPreviousClose": prev_close,
                "previousClose": prev_close,
                "currency": currency,
                "marketCap": _fast_get(["market_cap", "marketCap"]),
                "exchange": exchange,
                "quoteType": _fast_get(["quote_type", "quoteType"]),
                "symbol": symbol,
            }
            cleaned = sanitize_fundamental_dict(
                {k: v for k, v in mapped_info.items() if v is not None}
            )
            if cached_fast:
                cleaned = sanitize_fundamental_dict({**cached_fast, **cleaned})
            if cleaned:
                try:
                    with m_state.yfinance_short_cache_lock:
                        m_state.yfinance_short_cache[cache_key] = dict(cleaned)
                except Exception as cache_exc:
                    logger.debug("Failed to cache fast_info for %s: %s", symbol, cache_exc)
                return cleaned
        except (
            YFException,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            OSError,
            OverflowError,
        ) as exc:
            logger.debug("yfinance ticker.fast_info failed for %s: %s", symbol, exc)
            # @with_yfinance_retry owns rate-limit recording (single mark per 429).
            if _is_yfinance_rate_limit_error(exc):
                raise
            if is_retriable_http_error(exc):
                raise
            exc_name = type(exc).__name__
            if "Timeout" in exc_name or "Connection" in exc_name:
                raise
            suppress_yfinance_retry_reset()
        return cached_fast if isinstance(cached_fast, dict) else {}

    @with_yfinance_retry(max_retries=2, base_delay=2.0, backoff_factor=2.0)
    def get_info(self, symbol: str) -> dict:
        """Fetch full ticker info including fundamental data (P/E, dividend, etc.)."""
        m_state = self._get_market_state()
        if (
            hasattr(m_state, "is_negative_cached_symbol")
            and m_state.is_negative_cached_symbol(symbol) is True
        ):
            logger.debug("symbol %s is in negative cache; skipping get_info", symbol)
            suppress_yfinance_retry_reset()
            return {}

        t = self.get_ticker(symbol)
        if not t:
            suppress_yfinance_retry_reset()
            return {}
        try:
            info = t.info
            if not info or not isinstance(info, dict):
                return {}

            # Fields to extract from ticker.info for fundamental data
            fundamental_keys = [
                "trailingPE",
                "forwardPE",
                "priceToBook",
                "pegRatio",
                "dividendYield",
                "trailingAnnualDividendYield",
                "earningsPerShare",
                "epsForward",
                "revenuePerShare",
                "bookValue",
                "priceToSalesTrailing12Months",
                "enterpriseToEbitda",
                "enterpriseToRevenue",
                "profitMargins",
                "grossMargins",
                "operatingMargins",
                "returnOnEquity",
                "returnOnAssets",
                "totalRevenue",
                "revenueGrowth",
                "earningsGrowth",
                "totalCash",
                "totalDebt",
                "debtToEquity",
                "currentRatio",
                "quickRatio",
                "freeCashflow",
                "operatingCashflow",
                "targetMeanPrice",
                "targetHighPrice",
                "targetLowPrice",
                "recommendationMean",
                "recommendationKey",
                "numberOfAnalystOpinions",
                "beta",
                "fiftyTwoWeekHigh",
                "fiftyTwoWeekLow",
                "fiftyDayAverage",
                "twoHundredDayAverage",
                "shortName",
                "longName",
                "sector",
                "industry",
                "currency",
                "marketCap",
                "sharesOutstanding",
                "floatShares",
                "heldPercentInsiders",
                "heldPercentInstitutions",
                "shortRatio",
                "shortPercentOfFloat",
            ]

            result = {}
            for key in fundamental_keys:
                val = info.get(key)
                if val is not None:
                    result[key] = val

            return sanitize_fundamental_dict(result)
        except (
            YFException,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            OSError,
            OverflowError,
        ) as exc:
            logger.debug("yfinance ticker.info failed for %s: %s", symbol, exc)
            if _is_yfinance_invalid_symbol_error(exc):
                m_state.mark_negative_cached_symbol(symbol, str(exc))
            # @with_yfinance_retry owns rate-limit recording (single mark per 429).
            if _is_yfinance_rate_limit_error(exc):
                raise
            if is_retriable_http_error(exc):
                raise
            exc_name = type(exc).__name__
            if "Timeout" in exc_name or "Connection" in exc_name:
                raise
            suppress_yfinance_retry_reset()
        return {}

    def _df_to_records(self, df: pd.DataFrame | None, limit: int = 0) -> list[dict]:
        """Convert a DataFrame to a list of dicts, handling DatetimeIndex and NaT."""
        if df is None or (isinstance(df, pd.DataFrame) and df.empty):
            return []
        try:
            df = df.copy()
            if isinstance(df.index, pd.DatetimeIndex):
                df.index = df.index.strftime("%Y-%m-%d %H:%M:%S")  # type: ignore[attr-defined]
            df = df.reset_index()
            # Replace inf/-inf and NaN/NaT with None for JSON serialization safely in Pandas 2.x
            df = df.astype(object)
            df = df.where(pd.notna(df), None)  # type: ignore[arg-type,bad-argument-type]
            records = df.to_dict("records")
            cleaned_records: list[dict[str, Any]] = []
            for row in records:
                clean_row: dict[str, Any] = {}
                for k, v in row.items():
                    key_str = str(k)
                    if v is None or v is pd.NaT:
                        clean_row[key_str] = None
                    elif is_bool_like(v):
                        clean_row[key_str] = bool(v)
                    elif isinstance(v, numbers.Integral):
                        try:
                            clean_row[key_str] = int(v) if math.isfinite(float(v)) else None
                        except (OverflowError, ValueError, TypeError, ArithmeticError):
                            clean_row[key_str] = None
                    elif isinstance(v, (numbers.Real, Decimal)):
                        try:
                            num_val = float(v)
                        except (OverflowError, ValueError, TypeError, ArithmeticError):
                            clean_row[key_str] = None
                        else:
                            clean_row[key_str] = (
                                None if (math.isinf(num_val) or math.isnan(num_val)) else num_val
                            )
                    elif isinstance(v, (pd.Timestamp, datetime, date)):
                        clean_row[key_str] = v.isoformat()
                    else:
                        try:
                            is_na = bool(pd.isna(v))
                        except (TypeError, ValueError):
                            is_na = False
                        if is_na:
                            clean_row[key_str] = None
                        elif isinstance(v, str):
                            clean_row[key_str] = v
                        else:
                            clean_row[key_str] = str(v)
                cleaned_records.append(clean_row)
            if limit > 0:
                cleaned_records = cleaned_records[:limit]
            return cleaned_records
        except Exception as exc:
            logger.debug("DataFrame to records conversion failed: %s", exc)
            return []

    def get_earnings_dates(self, symbol: str, limit: int = 8) -> list[dict]:
        """Fetch upcoming and past earnings dates with EPS estimate/actual/surprise."""
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            df = t.get_earnings_dates(limit=limit)
            return self._df_to_records(df, limit)
        except Exception as exc:
            logger.debug("yfinance earnings_dates failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"earnings_dates symbol={symbol}"
                )
            return []

    def get_recommendations(self, symbol: str) -> list[dict]:
        """Fetch analyst recommendation summary (buy/hold/sell counts)."""
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            df = t.get_recommendations()
            return self._df_to_records(df)
        except Exception as exc:
            logger.debug("yfinance recommendations failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"recommendations symbol={symbol}"
                )
            return []

    def get_institutional_holders(self, symbol: str) -> list[dict]:
        """Fetch top institutional holders."""
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            df = t.get_institutional_holders()
            return self._df_to_records(df)
        except Exception as exc:
            logger.debug("yfinance institutional_holders failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"institutional_holders symbol={symbol}"
                )
            return []

    def get_major_holders(self, symbol: str) -> dict:
        """Fetch ownership breakdown (insiders, institutions, mutual funds)."""
        t = self.get_ticker(symbol)
        if not t:
            return {}
        try:
            df = t.get_major_holders()
            if df is None or (isinstance(df, pd.DataFrame) and df.empty):
                return {}
            if not isinstance(df, pd.DataFrame):
                # Non-frame payloads have no orient to normalize; fail closed
                # instead of returning an accidental nested shape.
                return {}
            # SVC-15: normalize orientation explicitly — the default
            # ``to_dict()`` orient returned nested column dicts instead of the
            # flat attribute→value mapping consumers expect.
            return _normalize_major_holders_frame(df)
        except Exception as exc:
            logger.debug("yfinance major_holders failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"major_holders symbol={symbol}"
                )
            return {}

    @staticmethod
    def _is_finite_value(val: Any) -> bool:
        if val is None or is_bool_like(val):
            return False
        if isinstance(val, (float, numbers.Real, Decimal)):
            try:
                return math.isfinite(float(val))
            except (TypeError, ValueError, OverflowError, ArithmeticError):
                return False
        return False

    @classmethod
    def _normalize_calendar_value(cls, val: Any) -> Any:
        if isinstance(val, dict):
            return {k: cls._normalize_calendar_value(v) for k, v in val.items()}
        if isinstance(val, (list, tuple)):
            return [cls._normalize_calendar_value(item) for item in val]
        if val is None or val is pd.NaT:
            return None
        if is_bool_like(val):
            return bool(val)
        if hasattr(val, "isoformat"):
            try:
                if bool(pd.isna(val)):
                    return None
            except (TypeError, ValueError):
                pass
            return val.isoformat()
        if isinstance(val, str):
            return val
        if isinstance(val, numbers.Integral):
            try:
                return int(val) if math.isfinite(float(val)) else None
            except (TypeError, ValueError, OverflowError):
                return None
        if isinstance(val, (float, numbers.Real, Decimal)):
            try:
                num_val = float(val)
                return num_val if math.isfinite(num_val) else None
            except (TypeError, ValueError, OverflowError, ArithmeticError):
                return None
        return None

    def get_analyst_targets(self, symbol: str) -> dict:
        """Fetch analyst price targets (mean, median, high, low)."""
        t = self.get_ticker(symbol)
        if not t:
            return {}
        try:
            targets = t.get_analyst_price_targets()
            if isinstance(targets, dict):
                return sanitize_fundamental_dict(targets)
            return {}
        except Exception as exc:
            logger.debug("yfinance analyst_targets failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"analyst_targets symbol={symbol}"
                )
            return {}

    def get_calendar(self, symbol: str) -> dict:
        """Fetch earnings/dividend calendar (next earnings date, dividend dates)."""
        t = self.get_ticker(symbol)
        if not t:
            return {}
        try:
            cal = t.get_calendar()
            if isinstance(cal, dict):
                # Convert date objects to strings and non-finite numbers to None for JSON
                return {k: self._normalize_calendar_value(v) for k, v in cal.items()}
            return {}
        except Exception as exc:
            logger.debug("yfinance calendar failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"calendar symbol={symbol}"
                )
                return {}
            return {}

    def get_news(self, symbol: str, limit: int = 10) -> list[dict]:
        """Fetch recent news for a stock ticker."""
        eff_limit = normalize_search_limit(limit)
        if eff_limit is None:
            return []
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            raw_news = t.get_news()
            if not isinstance(raw_news, list):
                return []
            results = []
            for item in raw_news[:eff_limit]:
                if not isinstance(item, dict):
                    continue
                content = item.get("content") or {}
                if not isinstance(content, dict) or not content:
                    continue
                provider = content.get("provider") or {}
                thumbnail = content.get("thumbnail") or {}
                canonical = content.get("canonicalUrl") or {}
                click = content.get("clickThroughUrl") or {}

                def _safe_http_url(raw_url: Any) -> str:
                    if not isinstance(raw_url, str):
                        return ""
                    cleaned = raw_url.strip()
                    if not cleaned or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
                        return ""
                    try:
                        parsed = urlparse(cleaned)
                    except ValueError:
                        return ""
                    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                        return ""
                    return cleaned

                raw_link = (
                    canonical.get("url")
                    if isinstance(canonical, dict) and canonical.get("url")
                    else click.get("url")
                    if isinstance(click, dict)
                    else ""
                )
                link = _safe_http_url(raw_link)
                raw_title = content.get("title")
                raw_summary = content.get("summary")
                raw_pub_date = content.get("pubDate") or content.get("displayTime")
                raw_provider_name = provider.get("displayName") if isinstance(provider, dict) else ""
                results.append(
                    {
                        "title": raw_title if isinstance(raw_title, str) else "",
                        "summary": (raw_summary.strip() if isinstance(raw_summary, str) else "")[
                            :2000
                        ],
                        "pubDate": raw_pub_date if isinstance(raw_pub_date, str) else "",
                        "provider": raw_provider_name if isinstance(raw_provider_name, str) else "",
                        "providerUrl": _safe_http_url(
                            provider.get("url") if isinstance(provider, dict) else ""
                        ),
                        "thumbnailUrl": _safe_http_url(
                            thumbnail.get("originalUrl") if isinstance(thumbnail, dict) else ""
                        ),
                        "link": link,
                    }
                )
            return results
        except Exception as exc:
            logger.debug("yfinance news failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"news symbol={symbol}"
                )
            return []

    def get_option_chain(self, symbol: str) -> dict:
        """Fetch options chain (puts and calls for nearest expiry)."""
        t = self.get_ticker(symbol)
        if not t:
            return {}
        try:
            options_dates = t.options
            if not options_dates:
                return {}
            nearest = options_dates[0]
            chain = t.option_chain(nearest)
            result = {"expiry": nearest}
            if (
                hasattr(chain, "calls")
                and isinstance(chain.calls, pd.DataFrame)
                and not chain.calls.empty
            ):
                result["calls"] = self._df_to_records(chain.calls)
            if (
                hasattr(chain, "puts")
                and isinstance(chain.puts, pd.DataFrame)
                and not chain.puts.empty
            ):
                result["puts"] = self._df_to_records(chain.puts)
            result["available_dates"] = list(options_dates[:12])
            return result
        except Exception as exc:
            logger.debug("yfinance option_chain failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"option_chain symbol={symbol}"
                )
            return {}

    def get_revenue_estimate(self, symbol: str) -> list[dict]:
        """Fetch analyst revenue estimates (quarterly/yearly)."""
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            df = t.get_revenue_estimate()
            return self._df_to_records(df)
        except Exception as exc:
            logger.debug("yfinance revenue_estimate failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"revenue_estimate symbol={symbol}"
                )
            return []

    def get_earnings_estimate(self, symbol: str) -> list[dict]:
        """Fetch analyst earnings estimates (quarterly/yearly)."""
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            df = t.get_earnings_estimate()
            return self._df_to_records(df)
        except Exception as exc:
            logger.debug("yfinance earnings_estimate failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"earnings_estimate symbol={symbol}"
                )
            return []

    def get_valuation_measures(self, symbol: str) -> list[dict]:
        """Fetch historical valuation measures (P/E, PEG, P/S, etc.)."""
        t = self.get_ticker(symbol)
        if not t:
            return []
        try:
            df = t.get_valuation_measures()
            return self._df_to_records(df)
        except Exception as exc:
            logger.debug("yfinance valuation_measures failed for %s: %s", symbol, exc)
            if _is_yfinance_rate_limit_error(exc):
                m_state = self._get_market_state()
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"valuation_measures symbol={symbol}"
                )
            return []

    def search(self, query: str, max_results: int = 10) -> list[dict]:
        """Search for stocks/instruments via yfinance Search."""
        if not query or len(query.strip()) < 2:
            return []
        eff_max = normalize_search_limit(max_results, max_value=50)
        if eff_max is None:
            return []
        m_state = self._get_market_state()
        if m_state.is_yf_rate_limited():
            return []

        # yfinance.Search was added in 0.2.51; fall back to direct API call
        # for older yfinance versions.
        # Use getattr with None check instead of hasattr so that
        # @patch.object(yf, "Search", None) in tests is correctly detected.
        if getattr(yf, "Search", None) is None:
            logger.warning(
                "yfinance.Search not available in yfinance %s, using fallback",
                getattr(yf, "__version__", "<unknown>"),
            )
            return self._search_fallback(query, eff_max, m_state)

        try:
            sess = _shim().yf_session_manager.get_session()
            # yfinance defaults to 8 quotes; forward the caller's normalized
            # limit (and skip the unused news payload) so /api/search actually
            # returns the requested number instead of silently truncating.
            s = yf.Search(query, max_results=eff_max, news_count=0, session=sess)
            quotes = getattr(s, "quotes", []) or []
            results = []
            for item in quotes[:eff_max]:
                # Provider JSON is not schema-checked: one malformed entry
                # must be skipped, not abort the whole batch.
                if not isinstance(item, dict):
                    continue
                sym = item.get("symbol")
                if not sym:
                    continue
                ex_val = item.get("exchange") or item.get("exchDisp") or ""
                if ex_val:
                    from utils.tradingview_mapper import register_ticker_exchange

                    register_ticker_exchange(sym, ex_val)
                results.append(
                    {
                        "symbol": sym,
                        # L-8: Return empty string rather than a hardcoded Japanese UI string.
                        # Display fallback ("名称不明" etc.) should be handled by the frontend.
                        "name": item.get("shortname") or item.get("longname") or "",
                        "exchange": ex_val,
                    }
                )
            return results
        except Exception as exc:
            logger.error(
                "yfinance Search failed query_length=%d error_type=%s",
                len(str(query)),
                type(exc).__name__,
            )
            if _is_yfinance_rate_limit_error(exc):
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"search query_length={len(str(query))}"
                )
                return []
            return []

    def _search_fallback(self, query: str, max_results: int, m_state: Any) -> list[dict]:
        """Fallback search when yfinance.Search is not available (yfinance < 0.2.51).

        Makes a direct HTTP request to the Yahoo Finance v1 search endpoint.
        This mirrors the internal implementation of yfinance.Search.
        """
        eff_max = normalize_search_limit(max_results, max_value=50)
        if eff_max is None:
            return []
        try:
            sess = _shim().yf_session_manager.get_session()
            url = "https://query2.finance.yahoo.com/v1/finance/search"
            params = {
                "q": query,
                "quotesCount": eff_max,
                "newsCount": 0,
            }
            resp = None
            try:
                resp = bounded_session_get(sess, url, params=params, timeout=10)
                resp.raise_for_status()
                data = resp.json()
            finally:
                close_response_quietly(resp)
            quotes = data.get("quotes", []) or []
            results = []
            for item in quotes[:eff_max]:
                if not isinstance(item, dict):
                    continue
                sym = item.get("symbol")
                if not sym:
                    continue
                ex_val = item.get("exchange") or item.get("exchDisp") or ""
                if ex_val:
                    from utils.tradingview_mapper import register_ticker_exchange

                    register_ticker_exchange(sym, ex_val)
                results.append(
                    {
                        "symbol": sym,
                        "name": item.get("shortname") or item.get("longname") or "",
                        "exchange": ex_val,
                    }
                )
            return results
        except Exception as exc:
            logger.error(
                "yfinance search fallback failed query_length=%d error_type=%s",
                len(str(query)),
                type(exc).__name__,
            )
            if _is_yfinance_rate_limit_error(exc):
                _shim()._handle_yf_rate_limit(
                    exc, m_state, context=f"search_fallback query_length={len(str(query))}"
                )
            return []
