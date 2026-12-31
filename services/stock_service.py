import copy
import logging
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

import pandas as pd
from requests.exceptions import ConnectionError as RequestsConnectionError

from app_state import app_state
from constants import (
    HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
    HISTORY_CIRCUIT_BREAKER_THRESHOLD,
    HISTORY_SEMAPHORE_TIMEOUT,
    NEGATIVE_CACHE_TTL,
    YFINANCE_TIMEOUT_SINGLE,
    CurlRequestsTimeout,
    RequestsTimeout,
)
from error_codes import ErrorCode, get_error_message
from route_helpers import cleanup_history_circuit_state
from services.stock.errors import (
    YFDataException,
    YFException,
    YFInvalidPeriodError,
    YFTickerMissingError,
    _is_yfinance_invalid_symbol_error,
)
from services.stock.provider import (
    clear_price_history_last_error,
    ensure_yfinance_exceptions_visible,
    raise_on_price_history_last_error,
)
from services.stock.retry import is_retriable_http_error, suppress_yfinance_retry_reset
from services.stock_provider import is_yfinance_rate_limit_error, with_yfinance_retry
from utils.caching import (
    _set_cached_value,
    clear_cache_key_in_bucket,
    history_short_cache_key,
    history_short_payload_cache_key,
)
from utils.market_utils import safe_get_ticker
from utils.normalization import (
    finite_float,
    history_circuit_key,
    normalize_history_candle,
    normalize_history_frame,
    sanitize_history_payload,
    to_utc_epoch_ms,
)

logger = logging.getLogger(__name__)

_TRANSIENT_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    TimeoutError,
    RequestsTimeout,
    CurlRequestsTimeout,
    ConnectionError,
    RequestsConnectionError,
)
try:
    from curl_cffi.requests.exceptions import (
        ConnectionError as _CurlRequestsConnectionError,
    )

    _TRANSIENT_NETWORK_ERRORS = (*_TRANSIENT_NETWORK_ERRORS, _CurlRequestsConnectionError)
except ImportError:
    pass


class _HistorySemaphoreTimeoutError(TimeoutError):
    """Raised when local history concurrency slots are saturated (non-upstream failure)."""


def _finite_float(value, default: float | None = None) -> float | None:
    """Convert an external numeric value without allowing NaN/Inf downstream.

    The default is ``None`` on purpose: a missing/non-finite number must never
    silently become ``0.0``.  Callers that have a documented fallback (for
    example the synthetic close price) pass it explicitly.
    """
    return finite_float(value, default)


def _history_payload_short_cache_key(symbol: str, period: str, interval: str = "auto") -> str:
    """Backward-compatible alias for :func:`utils.caching.history_short_payload_cache_key`."""
    return history_short_payload_cache_key(symbol, period, interval)


def _history_short_cache_key(symbol: str, period: str, interval: str) -> str:
    """Backward-compatible alias for :func:`utils.caching.history_short_cache_key`."""
    return history_short_cache_key(symbol, period, interval)


def _history_unavailable_payload(
    symbol: str, market: str, period: str, fetch_interval: str
) -> dict:
    """Return the canonical "no usable bars" payload.

    Used both when the upstream frame is empty and when every bar is rejected
    by :func:`normalize_history_candle`; the two cases are indistinguishable to
    the client, and a filtered-to-empty series must not be cached as success.
    """
    circuit_key = history_circuit_key(symbol, market)
    is_rate_limited = app_state.market.is_yf_rate_limited()
    is_circuit_open = app_state.market.is_circuit_open("yfinance_history", symbol=circuit_key)
    is_transient = is_rate_limited or is_circuit_open
    err_code = (
        int(ErrorCode.API_RATE_LIMITED)
        if is_rate_limited
        else (int(ErrorCode.CIRCUIT_BREAKER_OPEN) if is_circuit_open else int(ErrorCode.NO_DATA_AVAILABLE))
    )
    return {
        "error": "データが見つかりませんでした。銘柄が上場廃止されているか、選択した期間のデータが存在しない可能性があります。",
        "error_code": err_code,
        "symbol": symbol,
        "interval_used": fetch_interval,
        "period_requested": period,
        "transient": is_transient,
    }


_OWNED_HISTORY_PROBES = threading.local()


def _is_history_probe_owned(circuit_key: str) -> bool:
    owned = getattr(_OWNED_HISTORY_PROBES, "keys", None)
    return isinstance(owned, set) and circuit_key in owned


@contextmanager
def _owned_history_probe(circuit_key: str, *, active: bool):
    if not active:
        yield
        return
    owned = getattr(_OWNED_HISTORY_PROBES, "keys", None)
    if not isinstance(owned, set):
        owned = set()
        _OWNED_HISTORY_PROBES.keys = owned
    added = circuit_key not in owned
    if added:
        owned.add(circuit_key)
    try:
        yield
    finally:
        if added:
            owned.discard(circuit_key)


@with_yfinance_retry(max_retries=3, base_delay=1.0, backoff_factor=2.0)
def _history_attempt_with_retry(
    period_value, interval_value, symbol, market, short_cache_key
):
    # Acquire semaphore with timeout to protect Web threads from blocking
    acquired = app_state.market.yfinance_history_semaphore.acquire(
        blocking=True, timeout=HISTORY_SEMAPHORE_TIMEOUT
    )
    if not acquired:
        logger.warning(
            "Timed out waiting for history semaphore symbol=%s period=%s",
            symbol,
            period_value,
        )
        raise _HistorySemaphoreTimeoutError(
            "Timed out waiting for history semaphore (server overloaded)"
        )

    try:
        t = safe_get_ticker(symbol)
        if not t:
            suppress_yfinance_retry_reset()
            return pd.DataFrame(), "empty"
        ensure_yfinance_exceptions_visible()
        hist = t.history(
            period=period_value,
            interval=interval_value,
            auto_adjust=True,
            actions=False,
            timeout=YFINANCE_TIMEOUT_SINGLE,
        )
        if (
            hist is None or (isinstance(hist, pd.DataFrame) and hist.empty)
        ) and raise_on_price_history_last_error(
            t, symbol, app_state.market, context="_history_with_timeout"
        ):
            suppress_yfinance_retry_reset()
            return pd.DataFrame(), "empty"
        normalized = normalize_history_frame(hist)
        if not normalized.empty:
            clear_price_history_last_error(t)
            with app_state.yfinance_short_cache_lock:
                app_state.yfinance_short_cache[short_cache_key] = normalized.copy()
        return normalized, "success"
    except (TimeoutError, RequestsTimeout, CurlRequestsTimeout) as timeout_exc:
        logger.debug("stock-history timeout symbol=%s err=%s", symbol, timeout_exc)
        raise
    except YFTickerMissingError as exc:
        logger.debug("stock-history ticker missing symbol=%s err=%s", symbol, exc)
        if _is_yfinance_invalid_symbol_error(exc):
            app_state.market.mark_negative_cached_symbol(symbol, str(exc))
        suppress_yfinance_retry_reset()
        return pd.DataFrame(), "empty"
    except YFInvalidPeriodError as exc:
        logger.debug("stock-history invalid period symbol=%s err=%s", symbol, exc)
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
        # @with_yfinance_retry owns rate-limit detection/recording; re-raising
        # here avoids double-counting the same 429 (mark_yf_429 was previously
        # called both here and inside the retry decorator).
        if is_yfinance_rate_limit_error(exc):
            logger.warning(
                "yfinance rate-limit (429/Too Many Requests) detected in _history_with_timeout symbol=%s: %s",
                symbol,
                exc,
            )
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
    finally:
        if acquired:
            app_state.market.yfinance_history_semaphore.release()


def _history_with_timeout(period_value, interval_value, symbol, market=None):
    # Clean up old circuit states occasionally. No explicit timestamp: the
    # helper's own 120 s throttle applies only to that form, and passing one
    # on every call bypassed it (full 2048-entry scan under the circuit lock).
    cleanup_history_circuit_state()

    # Derive the key through the shared helper so the route, async task,
    # service, and provider all count failures in the same breaker bucket.
    circuit_key = history_circuit_key(symbol, market)

    short_cache_key = _history_short_cache_key(symbol, period_value, interval_value)
    with app_state.yfinance_short_cache_lock:
        cached_short = app_state.yfinance_short_cache.get(short_cache_key)
    if isinstance(cached_short, pd.DataFrame):
        suppress_yfinance_retry_reset()
        return cached_short.copy()

    if app_state.market.is_yf_rate_limited():
        logger.info("yfinance is currently rate-limited; skipping history fetch symbol=%s", symbol)
        suppress_yfinance_retry_reset()
        return pd.DataFrame()

    if _is_history_probe_owned(circuit_key):
        if app_state.market.is_circuit_open("yfinance_history", symbol=circuit_key):
            logger.info("stock-history circuit open symbol=%s", circuit_key)
            suppress_yfinance_retry_reset()
            return pd.DataFrame()
        probe_claimed = False
    else:
        allowed, probe_claimed, deny_reason = app_state.market.enter_circuit_call(
            "yfinance_history", symbol=circuit_key
        )
        if not allowed:
            logger.info("stock-history circuit %s symbol=%s", deny_reason or "open", circuit_key)
            suppress_yfinance_retry_reset()
            return pd.DataFrame()

    try:
        normalized, outcome = _history_attempt_with_retry(
            period_value,
            interval_value,
            symbol=symbol,
            market=market,
            short_cache_key=short_cache_key,
        )
        if outcome == "success":
            app_state.market.report_circuit_result(
                "yfinance_history", success=True, symbol=circuit_key
            )
            probe_claimed = False
        return normalized
    except (TimeoutError, RequestsTimeout, CurlRequestsTimeout) as timeout_exc:
        if (
            not isinstance(timeout_exc, _HistorySemaphoreTimeoutError)
            and "server overloaded" not in str(timeout_exc)
        ):
            app_state.market.report_circuit_result(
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
        if not is_yfinance_rate_limit_error(exc) and (
            is_retriable_http_error(exc)
            or "Timeout" in exc_name
            or "Connection" in exc_name
        ):
            app_state.market.report_circuit_result(
                "yfinance_history",
                success=False,
                symbol=circuit_key,
                threshold=HISTORY_CIRCUIT_BREAKER_THRESHOLD,
                open_sec=HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
            )
            probe_claimed = False
        raise
    finally:
        if probe_claimed:
            app_state.market.release_circuit_probe("yfinance_history", symbol=circuit_key)


def fetch_history_sync_impl(symbol, market, period, interval="auto"):
    try:
        if not interval or interval == "auto":
            requested_interval = "5m" if period == "1d" else ("15m" if period == "5d" else "1d")
        else:
            requested_interval = interval.lower()

        payload_cache_key = _history_payload_short_cache_key(symbol, period, requested_interval)
        with app_state.yfinance_short_cache_lock:
            cached_short = app_state.yfinance_short_cache.get(payload_cache_key)
        if isinstance(cached_short, dict):
            # Revalidate on read: entries written by an older build may contain
            # the former 0.0-OHLC candles.  On a hit, ``sanitize_history_payload``
            # already returns an isolated deep copy (no shared history list).
            sanitized_cached = sanitize_history_payload(cached_short)
            if sanitized_cached is not None:
                # The response field reports the caller's request, not the
                # adjusted period used internally; an entry written by an
                # older build may still carry the adjusted value.
                sanitized_cached["period_requested"] = period
                return sanitized_cached
            logger.warning(
                "Discarding unusable cached history payload key=%s symbol=%s",
                payload_cache_key,
                symbol,
            )
            with app_state.yfinance_short_cache_lock:
                app_state.yfinance_short_cache.pop(payload_cache_key, None)

        fetch_interval = requested_interval
        orig_period = period
        orig_interval = requested_interval
        # The period passed to yfinance may be adjusted for interval
        # compatibility. Keep the caller's value in ``period`` so
        # ``period_requested``, the payload cache key, and error payloads all
        # describe the request; only the fetch uses ``fetch_period``.
        fetch_period = period
        # yfinance period vs interval compatibility adjustments
        if fetch_interval in ["1m", "2m"] and period not in ["1d", "5d"]:
            fetch_period = "5d"
        elif fetch_interval in ["5m", "15m", "30m"] and period in ["1y", "2y", "5y", "max"]:
            fetch_period = "1mo"
        elif fetch_interval in ["60m", "1h"] and period in ["5y", "max"]:
            fetch_period = "2y"

        # MA25 計算のために日足では十分な期間を拡張して取得する
        extended_period_map = {
            "1mo": "6mo",
            "3mo": "6mo",
            "6mo": "1y",
            "1y": "2y",
            "2y": "5y",
            "5y": "10y",
        }
        extended_period = fetch_period
        if fetch_interval == "1d" and fetch_period in extended_period_map:
            extended_period = extended_period_map[fetch_period]

        # Short-lived frame cache hit does not need a fresh Ticker handle.
        warm_frame_key = _history_short_cache_key(symbol, extended_period, fetch_interval)
        with app_state.yfinance_short_cache_lock:
            warm_frame = app_state.yfinance_short_cache.get(warm_frame_key)
        has_warm_frame = isinstance(warm_frame, pd.DataFrame) and not warm_frame.empty

        if not has_warm_frame:
            t = safe_get_ticker(symbol)
            if not t:
                is_negative = hasattr(
                    app_state.market, "is_negative_cached_symbol"
                ) and app_state.market.is_negative_cached_symbol(symbol)
                is_rate_limited = app_state.market.is_yf_rate_limited()
                if is_negative or not is_rate_limited:
                    return {
                        "error": "銘柄情報が取得できませんでした。",
                        "error_code": int(
                            ErrorCode.SYMBOL_NOT_FOUND if is_negative else ErrorCode.FETCH_FAILED
                        ),
                        "symbol": symbol,
                        "interval_used": fetch_interval,
                        "period_requested": period,
                        "transient": not is_negative,
                    }

        attempted_intervals: set[tuple[str, str]] = {(extended_period, fetch_interval)}
        hist = _history_with_timeout(extended_period, fetch_interval, symbol, market)

        # フォールバック 1: 1d/5m または指定足が失敗した場合、日足へフォールバック
        if hist.empty and fetch_interval != "1d":
            if fetch_period == "1d":
                logger.info(
                    "Fallback 1 for %s: %s/%s failed, trying 1d/1d",
                    symbol,
                    fetch_period,
                    fetch_interval,
                )
                attempted_intervals.add(("1d", "1d"))
                hist = _history_with_timeout("1d", "1d", symbol, market)
                fetch_interval = "1d"
            elif fetch_period not in ("5d",) and (fetch_period, "1d") not in attempted_intervals:
                logger.info(
                    "Fallback 1 for %s: %s/%s failed, trying %s/1d",
                    symbol,
                    fetch_period,
                    fetch_interval,
                    fetch_period,
                )
                attempted_intervals.add((fetch_period, "1d"))
                hist = _history_with_timeout(fetch_period, "1d", symbol, market)
                fetch_interval = "1d"

        # フォールバック 2: 空またはデータが少なすぎる場合 → 5d/1d を試す（既試行は除く）
        if (
            (hist.empty or len(hist) < 1)
            and fetch_period in ["1d", "5d"]
            and ("5d", "1d") not in attempted_intervals
        ):
            logger.info("%s: trying 5d/1d", symbol)
            attempted_intervals.add(("5d", "1d"))
            hist = _history_with_timeout("5d", "1d", symbol, market)
            fetch_interval = "1d"

        # フォールバック 3: スクレイピング / API 代替手段
        if hist.empty and fetch_period == "1d":
            logger.info("%s: all yfinance history fetches failed, trying fallback provider", symbol)
            fallback_quote = app_state.fallback_provider.get_latest_quote(symbol)
            if fallback_quote:
                close_px = _finite_float(fallback_quote.get("regularMarketPrice"), default=None)
                if close_px is not None and close_px > 0:
                    # Scrapers return OHLC=None when unknown (they never fake a
                    # previous close). Any missing, <=0, or internally
                    # inconsistent OHLC leg falls back to the close price so a
                    # valid live price is not discarded by candle validation.
                    open_px = _finite_float(fallback_quote.get("regularMarketOpen"), default=None)
                    high_px = _finite_float(fallback_quote.get("regularMarketDayHigh"), default=None)
                    low_px = _finite_float(fallback_quote.get("regularMarketDayLow"), default=None)
                    ohlc_valid = (
                        open_px is not None
                        and high_px is not None
                        and low_px is not None
                        and open_px > 0
                        and high_px > 0
                        and low_px > 0
                        and high_px >= max(open_px, close_px)
                        and low_px <= min(open_px, close_px)
                    )
                    bar = (
                        [open_px, high_px, low_px] if ohlc_valid else [close_px, close_px, close_px]
                    )
                    raw_vol = _finite_float(fallback_quote.get("regularMarketVolume"), default=None)
                    safe_vol = int(raw_vol) if raw_vol is not None and raw_vol >= 0 else None
                    now_dt = datetime.now(UTC)
                    hist = pd.DataFrame(
                        [
                            {
                                "Open": bar[0],
                                "High": bar[1],
                                "Low": bar[2],
                                "Close": close_px,
                                "Volume": safe_vol,
                            }
                        ],
                        # tz-aware UTC index: the synthetic candle must anchor to
                        # UTC midnight, otherwise ``Timestamp.timestamp()`` below
                        # interprets the naive date in the server's local timezone
                        # and the chart x-axis drifts by the TZ offset.
                        index=[pd.Timestamp(now_dt.date(), tz=UTC)],
                    )
                    fetch_interval = "1d"

        if hist.empty:
            return _history_unavailable_payload(symbol, market, period, fetch_interval)

        # Sort ascending and drop unusable candles before computing rolling MAs
        # or trimming by cutoff so corrupt/out-of-order bars never poison MA5/MA25.
        hist = hist.sort_index()
        pre_opens = hist["Open"].tolist() if "Open" in hist.columns else [None] * len(hist)
        pre_highs = hist["High"].tolist() if "High" in hist.columns else [None] * len(hist)
        pre_lows = hist["Low"].tolist() if "Low" in hist.columns else [None] * len(hist)
        pre_closes = hist["Close"].tolist() if "Close" in hist.columns else [None] * len(hist)
        pre_volumes = hist["Volume"].tolist() if "Volume" in hist.columns else [None] * len(hist)
        valid_positions: list[int] = []
        for idx, (dt, o, h, low_val, c, v) in enumerate(
            zip(hist.index, pre_opens, pre_highs, pre_lows, pre_closes, pre_volumes, strict=True)
        ):
            ts_ms = to_utc_epoch_ms(dt)
            if normalize_history_candle(ts_ms, o, h, low_val, c, v) is not None:
                valid_positions.append(idx)
            else:
                logger.warning(
                    "Dropping unusable history candle symbol=%s x=%s o=%r h=%r l=%r c=%r",
                    symbol,
                    ts_ms,
                    o,
                    h,
                    low_val,
                    c,
                )
        if not valid_positions:
            logger.warning(
                "All history candles were unusable symbol=%s period=%s interval=%s",
                symbol,
                fetch_period,
                fetch_interval,
            )
            return _history_unavailable_payload(symbol, market, period, fetch_interval)
        if len(valid_positions) < len(hist):
            hist = hist.iloc[valid_positions].copy()

        # MA計算 (日足の場合のみ)
        # 拡張取得した全データで MA を計算するため NaN になる先頭行が減る
        if fetch_interval == "1d":
            close_numeric = pd.to_numeric(hist["Close"], errors="coerce")
            if len(hist) >= 5:
                hist["MA5"] = close_numeric.rolling(window=5).mean()
            if len(hist) >= 25:
                hist["MA25"] = close_numeric.rolling(window=25).mean()

            # 元のピリオドに対応するカレンダー期間でデータをトリミング
            period_offset_map = {
                "1mo": pd.DateOffset(months=1),
                "3mo": pd.DateOffset(months=3),
                "6mo": pd.DateOffset(months=6),
                "1y": pd.DateOffset(years=1),
                "2y": pd.DateOffset(years=2),
                "5y": pd.DateOffset(years=5),
            }
            if extended_period != fetch_period and fetch_period in period_offset_map:
                cutoff = hist.index[-1] - period_offset_map[fetch_period]
                hist = hist[hist.index >= cutoff]

        # Naive daily bars carry the exchange date without a zone. datetime.timestamp()
        # would interpret them in the server's local timezone, shifting the same bar by
        # the UTC offset between hosts; to_utc_epoch_ms pins naive values to UTC.
        timestamps: list[int | None] = []
        for dt in hist.index:
            ts_ms = to_utc_epoch_ms(dt)
            timestamps.append(int(ts_ms) if ts_ms is not None else None)
        # A missing OHLC column is passed as None and becomes a flat bar at the
        # close.  A present-but-non-finite value stays NaN/Inf and is rejected
        # by the candle writer, so corrupt market data is dropped rather than
        # converted into a fabricated 0.0 candle.
        opens = hist["Open"].tolist() if "Open" in hist.columns else [None] * len(hist)
        highs = hist["High"].tolist() if "High" in hist.columns else [None] * len(hist)
        lows = hist["Low"].tolist() if "Low" in hist.columns else [None] * len(hist)
        closes = hist["Close"].tolist() if "Close" in hist.columns else [None] * len(hist)
        volumes = hist["Volume"].tolist() if "Volume" in hist.columns else [None] * len(hist)

        ma5s = hist["MA5"].tolist() if "MA5" in hist.columns else [None] * len(hist)
        ma25s = hist["MA25"].tolist() if "MA25" in hist.columns else [None] * len(hist)

        data_list = []
        for ts, o, h, low_val, c, v, ma5, ma25 in zip(
            timestamps, opens, highs, lows, closes, volumes, ma5s, ma25s, strict=True
        ):
            candle = normalize_history_candle(ts, o, h, low_val, c, v, ma5, ma25)
            if candle is None:
                logger.warning(
                    "Dropping unusable history candle symbol=%s x=%s o=%r h=%r l=%r c=%r",
                    symbol,
                    ts,
                    o,
                    h,
                    low_val,
                    c,
                )
                continue
            data_list.append(candle)

        if not data_list:
            logger.warning(
                "All history candles were unusable symbol=%s period=%s interval=%s",
                symbol,
                fetch_period,
                fetch_interval,
            )
            return _history_unavailable_payload(symbol, market, period, fetch_interval)

        # Build the result payload from data_list
        result = {
            "symbol": symbol,
            "history": data_list,
            "interval_used": fetch_interval,
            "period_requested": period,
        }

        # Cache the successful payload so subsequent requests with the same
        # (symbol, period, interval) skip the entire yfinance fetch path entirely.
        # Key is based on the ORIGINAL request parameters, not adjusted ones.
        corrected_cache_key = _history_payload_short_cache_key(symbol, orig_period, orig_interval)
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache[corrected_cache_key] = copy.deepcopy(result)

        return result
    except Exception as exc:
        logger.error("Stock history fetch failed (%s, %s, %s): %s", symbol, period, interval, exc)
        is_local_overload = isinstance(exc, _HistorySemaphoreTimeoutError) or (
            isinstance(exc, TimeoutError) and "server overloaded" in str(exc)
        )
        is_rate_limited = is_yfinance_rate_limit_error(exc) or app_state.market.is_yf_rate_limited()
        is_transient = bool(
            is_rate_limited
            or isinstance(exc, _TRANSIENT_NETWORK_ERRORS)
            or is_retriable_http_error(exc)
        )
        err_code = int(ErrorCode.API_RATE_LIMITED) if is_rate_limited else int(ErrorCode.FETCH_FAILED)
        payload: dict = {
            "error": get_error_message(err_code, lang="ja"),
            "error_code": err_code,
            "symbol": symbol,
            "transient": is_transient,
        }
        if is_local_overload:
            payload["local_overload"] = True
        return payload


def fetch_history_async_task(
    symbol, market, period, cache_key, duration, interval="auto", probe=False
):
    probe_success = False
    probe_local_overload = False
    probe_rate_limited = False
    circuit_key = history_circuit_key(symbol, market)
    try:
        with _owned_history_probe(circuit_key, active=bool(probe)):
            res = fetch_history_sync_impl(symbol, market, period, interval=interval)
        if isinstance(res, dict) and res.pop("local_overload", False):
            probe_local_overload = True
        if isinstance(res, dict) and res.get("error_code") == int(ErrorCode.API_RATE_LIMITED):
            probe_rate_limited = True
        if isinstance(res, dict) and "error" not in res:
            # Final choke point before both the short-lived and persistent
            # caches: a producer added later cannot persist an invalid candle.
            sanitized = sanitize_history_payload(res)
            if sanitized is None:
                logger.warning(
                    "History produced no usable candles; refusing to cache symbol=%s period=%s",
                    symbol,
                    period,
                )
                resolved_interval = str(res.get("interval_used") or interval)
                res = _history_unavailable_payload(symbol, market, period, resolved_interval)
            else:
                res = sanitized
        probe_success = isinstance(res, dict) and "error" not in res
        if not probe_success and app_state.market.is_yf_rate_limited():
            probe_rate_limited = True
        neg_duration = min(duration, NEGATIVE_CACHE_TTL)
        if isinstance(res, dict) and "error" not in res:
            if neg_duration != duration:
                clear_cache_key_in_bucket(cache_key, neg_duration)
            _set_cached_value(cache_key, res, duration)
        # Persist successful history to disk cache for cold-start recovery
        if isinstance(res, dict) and "error" not in res:
            try:
                app_state.stock_disk_cache.set(cache_key, res)
            except Exception as exc:
                logger.debug("Failed to persist history to disk cache: %s", exc)
        elif isinstance(res, dict) and not res.get("transient"):
            # Negative cache: error responses use the short NEGATIVE_CACHE_TTL
            # (not the success duration) so a transient failure does not stick
            # for 3600s on closed-market TTL (R2).
            # Transient failures (e.g. semaphore timeout / server overloaded)
            # must not be cached; doing so would poison the endpoint for
            # NEGATIVE_CACHE_TTL and prevent polling from recovering.
            _set_cached_value(cache_key, res, neg_duration)
    except Exception as e:
        logger.error("Async background history fetch failed for %s: %s", symbol, e)
    finally:
        if probe:
            with app_state.market.history_circuit_lock:
                state = app_state.market.history_circuit_state.get(circuit_key)
                unresolved = (
                    state is not None
                    and state.get("status") == "HALF_OPEN"
                    and state.get("probing")
                )
            if unresolved:
                if probe_success:
                    app_state.market.report_circuit_result(
                        "yfinance_history", success=True, symbol=circuit_key
                    )
                elif probe_local_overload or probe_rate_limited:
                    app_state.market.release_circuit_probe(
                        "yfinance_history", symbol=circuit_key
                    )
                else:
                    app_state.market.report_circuit_result(
                        "yfinance_history",
                        success=False,
                        symbol=circuit_key,
                        threshold=HISTORY_CIRCUIT_BREAKER_THRESHOLD,
                        open_sec=HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
                    )
        with app_state.history_fetch_lock:
            app_state.history_fetch_inflight.discard(cache_key)
