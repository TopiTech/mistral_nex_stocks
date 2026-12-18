# bg/sync/fetch.py
"""Single/batch/index fetching from yfinance with fallback and rate-limit handling.

Pure move from `bg.sync_worker`. `acquire_yfinance_slot` is resolved at call
time through the `bg.sync_worker` facade so `patch("bg.sync_worker.X")`
keeps working in tests.
"""

from __future__ import annotations

import concurrent.futures
import logging
import math
import queue
from typing import Any

import pandas as pd
from requests.exceptions import RequestException

from app_state import app_state
from bg.sync import _shim
from bg.sync.state import (
    _BATCH_INVALID_MARKER,
    _get_app_bg_attr,
    _get_logger,
)
from services.stock_provider import YFException, YFRateLimitError, YFTickerMissingError
from utils.http_utils import parse_retry_after
from utils.market_utils import is_market_open
from utils.normalization import (
    _fmt,
    _fmt_vol,
    normalize_history_frame,
)
from utils.stock_payload import (
    _strip_portfolio_fields,
    build_stock_payload,
)

logger = logging.getLogger("bg.sync_worker")



def _handle_yfinance_error(exc: Exception, symbol: str = "") -> None:
    # M39 (2026-11-07 review): use the canonical rate-limit classifier from
    # services/stock/errors.py instead of a drifted local subset — the local
    # list missed several documented markers ("rate limit", "access
    # forbidden", "your request was denied", "temporarily unavailable",
    # "thank you for your patience", 403) and its final else branch reset the
    # graduated 429 streak on unrecognized transient errors, silently
    # clearing the backoff.
    from services.stock.errors import _is_yfinance_rate_limit_error

    exc_str_lower = str(exc).lower()

    if _is_yfinance_rate_limit_error(exc):
        backoff_time = app_state.market.mark_yf_429(retry_after=parse_retry_after(exc))
        logger.warning(
            "yfinance rate limit / block hit for symbol=%s; backing off for %d seconds.",
            symbol,
            int(backoff_time),
        )
    elif "timeout" in exc_str_lower:
        logger.debug("yfinance timeout detected. symbol=%s", symbol)


def _reset_yfinance_streak_on_success() -> None:
    """Clear the graduated 429 streak only after a successful yfinance fetch."""
    with app_state.market.yfinance_lock:
        app_state.market.is_yf_rate_limited()
        if not app_state.market.is_yfinance_rate_limited:
            app_state.market.yfinance_429_streak = 0


def _invalid_tuple_if_applicable(symbol: str, exc: Exception) -> Any:
    from services.stock_provider import _is_yfinance_invalid_symbol_error

    if _is_yfinance_invalid_symbol_error(exc):
        return (_BATCH_INVALID_MARKER, symbol)
    return None


def _is_batch_result_invalid(result: Any) -> bool:
    return isinstance(result, tuple) and len(result) == 2 and result[0] == _BATCH_INVALID_MARKER


def fetch_stock(
    symbol: str,
    name_or_dict: Any,
    market: str,
    snapshot_ts_ms: int | None = None,
) -> dict[str, Any] | tuple[str, str] | None:
    """単一銘柄のデータを取得する"""
    if not _shim().acquire_yfinance_slot():
        if app_state.market.is_yf_rate_limited():
            logger.warning(
                "yfinance is currently rate-limited. Sourcing cached/stale data for symbol=%s",
                symbol,
            )
        try:
            cached_payload = app_state.payload_disk_cache.get(f"payload_{symbol}_{market}")
            if isinstance(cached_payload, dict) and cached_payload:
                return cached_payload
        except Exception:
            pass
        return None

    try:
        period = "3mo" if is_market_open(market) else "1mo"
        hist: pd.DataFrame | None = None
        try:
            hist = app_state.stock_provider.get_history(symbol, period=period)
        except (
            RequestException,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            OSError,
            YFException,
            YFTickerMissingError,
            YFRateLimitError,
        ) as e:
            _handle_yfinance_error(e, symbol)
            logger.debug("Fetch failed for %s with period %s: %s", symbol, period, e)
            invalid = _invalid_tuple_if_applicable(symbol, e)
            if invalid is not None:
                return invalid

        if hist is None or hist.empty or "Close" not in hist.columns or len(hist) < 1:
            if app_state.market.is_negative_cached_symbol(symbol):
                return (_BATCH_INVALID_MARKER, symbol)
            logger.warning(
                "No valid history data found for %s after period %s",
                symbol,
                period,
            )
            try:
                cached_payload = app_state.payload_disk_cache.get(f"payload_{symbol}_{market}")
                if isinstance(cached_payload, dict) and cached_payload:
                    return cached_payload
            except Exception:
                pass
            return None

        build_fn = _get_app_bg_attr("build_stock_payload", build_stock_payload)
        payload = build_fn(symbol, name_or_dict, market, hist, snapshot_ts_ms=snapshot_ts_ms)
        if isinstance(payload, dict):
            _reset_yfinance_streak_on_success()
            try:
                app_state.payload_disk_cache.set(
                    f"payload_{symbol}_{market}", _strip_portfolio_fields(payload)
                )
            except (OSError, TypeError):
                logger.debug("Failed to cache payload for %s", symbol)
            return payload
        return None
    except (
        RequestException,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        OSError,
        YFException,
        YFTickerMissingError,
        YFRateLimitError,
    ) as exc:
        _handle_yfinance_error(exc, symbol)
        logger.exception("Stock fetch failed (%s)", symbol)
        invalid = _invalid_tuple_if_applicable(symbol, exc)
        if invalid is not None:
            return invalid
        return None


def extract_batch_history(
    downloaded: Any, symbol: str, single_symbol: bool = False
) -> pd.DataFrame:
    """バッチ取得されたDataFrameから単一銘柄の履歴を抽出"""
    if downloaded is None or getattr(downloaded, "empty", True):
        return pd.DataFrame()
    try:
        if not isinstance(downloaded, pd.DataFrame):
            return pd.DataFrame()

        if isinstance(downloaded.columns, pd.MultiIndex):
            try:
                return normalize_history_frame(downloaded.xs(symbol, axis=1, level=1))
            except (KeyError, IndexError, ValueError):
                pass

            try:
                return normalize_history_frame(downloaded.xs(symbol, axis=1, level=0))
            except (KeyError, IndexError, ValueError):
                pass

            try:
                return normalize_history_frame(downloaded[symbol])
            except (KeyError, IndexError, ValueError):
                pass

            try:
                matching_cols = [
                    col for col in downloaded.columns if isinstance(col, tuple) and symbol in col
                ]
                if matching_cols:
                    extracted = downloaded[matching_cols].copy()
                    extracted.columns = [
                        next(part for part in col if part != symbol) for col in matching_cols
                    ]
                    return normalize_history_frame(extracted)
            except (KeyError, IndexError, TypeError, StopIteration, ValueError, OverflowError):
                pass

            return pd.DataFrame()
        elif single_symbol and ("Close" in downloaded.columns or "close" in downloaded.columns):
            return normalize_history_frame(downloaded)
        else:
            return pd.DataFrame()
    except (
        KeyError,
        IndexError,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
    ) as exc:
        logger.debug("extract_batch_history error for %s: %s", symbol, exc)
        return pd.DataFrame()


def _build_batch_results(
    items: list[tuple[str, str, str]],
    batch_items: list[tuple[str, str, str]],
    results_map: dict[tuple[str, str], Any],
    *,
    live_keys: set[tuple[str, str]] | None = None,
) -> list[Any]:
    """Assemble full-length result list matching *items* order (BG-002)."""
    batch_len = len(batch_items)
    results = [
        results_map.get((item[0], item[2])) if idx < batch_len else None
        for idx, item in enumerate(items)
    ]
    if live_keys is not None:
        if any(
            isinstance(results_map.get((item[0], item[2])), dict)
            and (item[0], item[2]) in live_keys
            for item in items[:batch_len]
        ):
            _reset_yfinance_streak_on_success()
    elif any(isinstance(entry, dict) for entry in results):
        _reset_yfinance_streak_on_success()
    return results


def fetch_stocks_batch(
    items: list[tuple[str, str, str]],
    snapshot_ts_ms: int | None = None,
    lightweight: bool = False,
    period: str = "3mo",
) -> list[Any]:
    """複数銘柄をバッチで取得。"""
    target = _get_app_bg_attr("fetch_stocks_batch", None)
    if target is not None and target is not fetch_stocks_batch:
        return target(items, snapshot_ts_ms=snapshot_ts_ms, lightweight=lightweight, period=period)

    if not items:
        return []

    from utils.disk_cache import is_disk_cache_degraded

    if is_disk_cache_degraded():
        logger.warning("Disk cache is in degraded state; skipping batch stock fetch")
        return [None] * len(items)

    batch_items = items
    symbols = [item[0] for item in batch_items]
    logger.info("Batch stock fetch starting: count=%d", len(symbols))

    if app_state.market.is_yf_rate_limited():
        max_batch_size = max(5, min(len(symbols), 10))
        if len(symbols) > max_batch_size:
            logger.info(
                "Rate limit active: reducing batch from %d to %d symbols",
                len(symbols),
                max_batch_size,
            )
            batch_items = items[:max_batch_size]
            symbols = [item[0] for item in batch_items]

    downloaded = None
    if _shim().acquire_yfinance_slot():
        try:
            downloaded = app_state.stock_provider.download_batch(
                symbols, period=period, lightweight=lightweight
            )
        except (
            RequestException,
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
            OSError,
            YFException,
            YFTickerMissingError,
            YFRateLimitError,
        ) as exc:
            _handle_yfinance_error(exc, "batch_fetch")
            logger.warning(
                "Batch fetch failed with exception: %s.",
                exc,
                exc_info=True,
            )
    else:
        if app_state.market.is_yf_rate_limited():
            logger.warning(
                "yfinance is currently rate-limited. Sourcing cached/stale data for batch fetch."
            )
        disk_results: list[Any] = []
        has_any_cached = False
        for symbol, _name, market in items:
            cached_payload = None
            try:
                candidate = app_state.payload_disk_cache.get(f"payload_{symbol}_{market}")
                if isinstance(candidate, dict) and candidate:
                    cached_payload = candidate
                    has_any_cached = True
            except Exception:
                pass
            disk_results.append(cached_payload)
        if has_any_cached:
            return disk_results
        return [None] * len(items)

    if downloaded is None or getattr(downloaded, "empty", True):
        logger.warning("Batch fetch completely failed or empty. Preserving previous state.")
        return [None] * len(items)

    # M24 (2026-11-07 review): key results by (symbol, market) — items are
    # (symbol, name, market) triples and the same symbol can legitimately be
    # scheduled under two markets (e.g. a JP holding and an idx watchlist
    # entry); a bare-symbol key silently dropped one market's payload.
    results_map: dict[tuple[str, str], Any] = {}
    live_keys: set[tuple[str, str]] = set()
    fallback_items = []
    max_fallbacks = 2
    unique_symbol_count = len(set(symbols))

    for symbol, name, market in batch_items:
        payload = None
        if downloaded is not None and not downloaded.empty:
            try:
                extract_fn = _get_app_bg_attr("extract_batch_history", extract_batch_history)
                hist = extract_fn(downloaded, symbol, single_symbol=(unique_symbol_count == 1))
                if not hist.empty and len(hist) >= 1:
                    build_fn = _get_app_bg_attr("build_stock_payload", build_stock_payload)
                    payload = build_fn(
                        symbol,
                        name,
                        market,
                        hist,
                        snapshot_ts_ms=snapshot_ts_ms,
                        lightweight=lightweight,
                    )
            except (
                KeyError,
                IndexError,
                ValueError,
                TypeError,
                OverflowError,
            ) as extract_exc:
                logger.debug("Failed to extract %s from batch: %s", symbol, extract_exc)

        if payload is not None:
            results_map[(symbol, market)] = payload
            live_keys.add((symbol, market))
            if isinstance(payload, dict) and not lightweight:
                try:
                    app_state.payload_disk_cache.set(
                        f"payload_{symbol}_{market}", _strip_portfolio_fields(payload)
                    )
                except (OSError, TypeError):
                    logger.debug("Failed to cache batch payload for %s", symbol)
        else:
            fallback_items.append((symbol, name, market))

    if lightweight:
        logger.debug("Lightweight mode: skipping all %d fallbacks", len(fallback_items))
        for symbol, _name, _market in fallback_items:
            results_map[(symbol, _market)] = None
        return _build_batch_results(items, batch_items, results_map, live_keys=live_keys)

    if app_state.market.is_yf_rate_limited():
        logger.warning(
            "yfinance rate-limited: skipping %d batch fallbacks.",
            len(fallback_items),
        )
        return _build_batch_results(items, batch_items, results_map, live_keys=live_keys)

    to_fetch = fallback_items[:max_fallbacks]
    skipped_items = fallback_items[max_fallbacks:]

    for symbol, _, _market in skipped_items:
        logger.debug("Skipping fallback for %s: limit reached", symbol)
        results_map[(symbol, _market)] = None

    if to_fetch:
        futures_map: dict[concurrent.futures.Future[Any], tuple[str, str]] = {}

        logger.info(
            "Fallback parallel single queries triggered for %d stocks (limit %d)",
            len(to_fetch),
            max_fallbacks,
        )

        for symbol, name, market in to_fetch:
            try:
                fut = app_state.execution.data_executor.submit(
                    fetch_stock, symbol, name, market, snapshot_ts_ms
                )
            except (queue.Full, RuntimeError) as submit_exc:
                logger.warning("Fallback fetch submission skipped for %s: %s", symbol, submit_exc)
                results_map[(symbol, market)] = None
                continue
            futures_map[fut] = (symbol, market)
        from utils.env_helpers import _env_float

        fallback_timeout = _env_float("MNS_FALLBACK_FETCH_TIMEOUT", 10.0, 1.0, 60.0)
        done, not_done = concurrent.futures.wait(
            futures_map.keys(),
            timeout=fallback_timeout,
        )

        for fut in done:
            sym_key = futures_map[fut]
            try:
                payload = fut.result()
                results_map[sym_key] = payload
            except (
                RequestException,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                OverflowError,
                OSError,
                AttributeError,
                RuntimeError,
                YFException,
                YFRateLimitError,
                YFTickerMissingError,
            ) as exc:
                logger.warning("Parallel fallback fetch failed for %s: %s", sym_key[0], exc)
                results_map[sym_key] = _invalid_tuple_if_applicable(sym_key[0], exc)
        for fut in not_done:
            sym_key = futures_map[fut]
            fut.cancel()
            logger.warning("Parallel fallback fetch timed out for %s", sym_key[0])
            results_map[sym_key] = None

            def _log_late_failure(f: Any, _sym: str = sym_key[0]) -> None:
                if f.cancelled():
                    return
                try:
                    exc = f.exception()
                except Exception as log_exc:
                    exc = log_exc
                if exc is not None:
                    _get_logger().warning(
                        "Parallel fallback fetch failed late for %s: %s", _sym, exc
                    )

            fut.add_done_callback(_log_late_failure)

    return _build_batch_results(items, batch_items, results_map, live_keys=live_keys)


def fetch_index_data(key: str, symbol: str) -> tuple[str, dict[str, Any]] | None:
    """指数データ取得（シングルピリオド、フォールバック無し）"""
    if not _shim().acquire_yfinance_slot():
        if app_state.market.is_yf_rate_limited():
            logger.warning(
                "yfinance is currently rate-limited. Sourcing cached/stale data for index=%s", key
            )
        return None

    try:
        hist = normalize_history_frame(app_state.stock_provider.get_history(symbol, period="1mo"))

        if hist.empty or len(hist) < 2:
            return None

        last_row = hist.iloc[-1]
        prev_close = hist["Close"].iloc[-2]

        price = float(last_row["Close"])
        prev_close_val = float(prev_close)
        if (
            not math.isfinite(price)
            or price <= 0
            or not math.isfinite(prev_close_val)
            or prev_close_val <= 0
        ):
            return None
        change = price - prev_close_val
        pct = (change / prev_close_val * 100) if prev_close_val else 0.0
        price_fmt = _fmt(price)
        if price_fmt is None or price_fmt <= 0:
            return None

        _reset_yfinance_streak_on_success()

        market_type = "jp" if key == "N225" else "us"
        is_open = is_market_open(market_type)
        market_state = "REGULAR" if is_open else "CLOSED"

        return key, {
            "price": price_fmt,
            "change": _fmt(change),
            "percent": _fmt(pct),
            "high": _fmt(last_row.get("High")),
            "low": _fmt(last_row.get("Low")),
            "open": _fmt(last_row.get("Open")),
            "volume": _fmt_vol(last_row.get("Volume")),
            "market_state": market_state,
        }
    except (
        RequestException,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        OSError,
        YFException,
        YFTickerMissingError,
        YFRateLimitError,
    ) as exc:
        _handle_yfinance_error(exc, key)
        logger.exception("Index fetch failed for %s", key)
        return None
