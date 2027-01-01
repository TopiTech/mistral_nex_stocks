"""
stock_payload.py - Stock payload building, portfolio metrics, chart helpers, and response utilities.

Extracted from app_helpers.py to reduce module complexity.
"""

import copy
import logging
import math
import time
from typing import Any

import pandas as pd
from flask import Response, jsonify

from app_state import app_state
from constants import DEFAULT_USDJPY_RATE
from error_codes import ErrorCode, get_error_message, resolve_error_code_int
from market_state import read_usdjpy_snapshot_from
from sectors import (
    PREDEFINED_INDUSTRIES,
    PREDEFINED_MARKET_CAPS,
    PREDEFINED_NAMES,
    PREDEFINED_SECTORS,
)
from utils.caching import _has_cached_key, _set_cached_value, get_cached, peek_cached
from utils.market_utils import is_market_open
from utils.normalization import (
    _fmt,
    _fmt_vol,
    finite_float,
    is_bool_like,
    normalize_history_candle,
    normalize_history_frame,
    to_utc_epoch_ms,
)
from utils.text_utils import _sanitize_error_message

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Default stock lists
# ---------------------------------------------------------------------------

DEFAULT_US = {
    "NVDA": "NVIDIA",
    "TSLA": "Tesla",
    "AAPL": "Apple",
    "MSFT": "Microsoft",
    "META": "Meta",
    "GOOGL": "Alphabet",
    "AMZN": "Amazon",
    "AMD": "AMD",
}

DEFAULT_JP = {
    "7203.T": "トヨタ自動車",
    "6758.T": "ソニーグループ",
    "9984.T": "ソフトバンクグループ",
    "8306.T": "三菱UFJ FG",
    "6861.T": "キーエンス",
    "6098.T": "リクルートHD",
    "9432.T": "NTT",
    "8035.T": "東京エレクトロン",
}

DEFAULT_IDX = {
    "^N225": "日経平均",
    "^DJI": "NYダウ",
    "^IXIC": "NASDAQ",
    "^GSPC": "S&P500",
    "USDJPY=X": "USDJPY",
    "EURJPY=X": "EURJPY",
    "^VIX": "VIX",
}

# Index holdings are valued in their listing currency. When the quote info
# cache is empty (rate-limited, negative-cached, cache_only miss) the payload
# builder must not guess USD for a JPY index: ``_build_portfolio_metrics``
# would multiply the position by the USD/JPY rate and inflate a Nikkei holding
# ~150x. Known US indices are USD; everything else defaults to the domestic
# (JPY) model used by storage._normalize_idx_holding_fields.
_USD_INDEX_SYMBOLS = frozenset(
    {"^DJI", "^IXIC", "^GSPC", "^NDX", "^RUT", "^VIX", "^SOX", "^TNX"}
)


def _default_index_currency(symbol: Any) -> str:
    """Return the listing currency for an index when quote info is missing."""
    return "USD" if str(symbol or "").strip().upper() in _USD_INDEX_SYMBOLS else "JPY"


def get_default_symbols():
    """Return default symbols grouped by market."""
    return {
        "us": list(DEFAULT_US.keys()),
        "jp": list(DEFAULT_JP.keys()),
        "idx": list(DEFAULT_IDX.keys()),
    }


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------


def clear_yfinance_short_cache_prefix(prefix: str) -> None:
    """Remove symbol-scoped short-cache entries for yfinance helpers."""
    if not prefix:
        return
    with app_state.yfinance_short_cache_lock:
        keys_to_delete = [
            key
            for key in list(app_state.yfinance_short_cache.keys())
            if isinstance(key, str) and key.startswith(prefix)
        ]
        for key in keys_to_delete:
            app_state.yfinance_short_cache.pop(key, None)


def clear_yfinance_short_cache_key(key: str) -> None:
    """Remove a specific key from yfinance_short_cache."""
    if not key:
        return
    with app_state.yfinance_short_cache_lock:
        app_state.yfinance_short_cache.pop(key, None)


# ---------------------------------------------------------------------------
# Stock container helpers
# ---------------------------------------------------------------------------


def _get_stock_container(market: str | None):
    """Return the mutable user-stock container for a normalized market."""
    norm = market.lower() if isinstance(market, str) else None
    if norm == "us":
        return app_state.market.user_us
    if norm == "jp":
        return app_state.market.user_jp
    if norm == "idx":
        return app_state.market.user_idx
    return None


def _default_stock_names(market: str) -> dict[str, str]:
    """Return default stock name mappings for a market."""
    norm = market.lower() if isinstance(market, str) else ""
    if norm == "us":
        return DEFAULT_US
    if norm == "jp":
        return DEFAULT_JP
    if norm == "idx":
        return DEFAULT_IDX
    return {}


def _stock_is_default_or_user(symbol: str, market: str) -> bool:
    """Check if symbol exists in user or default stock lists for the given market."""
    container = _get_stock_container(market)
    return container is not None and (symbol in container or symbol in _default_stock_names(market))


# ---------------------------------------------------------------------------
# Info helpers
# ---------------------------------------------------------------------------


def _get_stock_disk_cache_keep_expired(disk_key: str, *, ttl: float) -> Any:
    """Read an entry from ``stock_disk_cache`` without unlinking expired files."""
    from utils.disk_cache import StockDiskCache

    cache = app_state.stock_disk_cache
    ttl_int = int(ttl)
    if isinstance(cache, StockDiskCache):
        return cache.get(disk_key, ttl=ttl_int, unlink_expired=False)
    return cache.get(disk_key, ttl=ttl_int)


def get_stock_info_cached(symbol: str, *, cache_only: bool = False) -> dict:
    """Retrieve stock info including fundamentals with yfinance rate-limit protection and caching.

    When ``cache_only`` is True only the in-memory/disk caches are consulted and
    no network request is made (returns ``{}`` on cache miss). Request-thread
    fallback paths use this to avoid N+1 amplification when a batch download
    fails or yfinance is rate-limited.

    Strategy (2026-07 refactor):
      * ``fast_info`` (price, currency, market cap) is cheap and always refreshed
        when not rate-limited — it carries the live price we display.
      * ``t.info`` (quoteSummary) is the single most-flagged yfinance endpoint
        and is kept OUT of the per-sync hot path. It is only enriched when (a)
        not currently rate-limited AND (b) the stored result lacks fundamentals
        (i.e. we don't already have a merged fast+full result from the last 24h).
        Fundamentals therefore go ~24h stale instead of being re-fetched every
        cycle — cold-start bursts of quoteSummary calls were a primary 429/439
        driver.
    """
    short_cache_key = f"info_short_{symbol}"
    with app_state.yfinance_short_cache_lock:
        cached_short = app_state.yfinance_short_cache.get(short_cache_key)
    if isinstance(cached_short, dict):
        # M19 (2026-11-07 review): fetch_stock_info_async parks a failure
        # marker ({"failed": True, "error": True}) in this same slot; serving
        # it as "valid info" bypassed every downstream failure guard (e.g.
        # ai_tools fabricated fundamentals with "Unknown" sector from it for
        # the LLM prompt). Treat a failure marker as a miss and fall through
        # to the disk-cache / negative-cache paths instead.
        if cached_short.get("failed") or cached_short.get("error"):
            pass
        else:
            return dict(cached_short)

    disk_key = f"info_disk_{symbol}"
    # Try reading from disk cache first without unlinking expired entries so the
    # ignore_ttl fallback paths remain intact if rate-limited or fetch fails.
    cached_disk = None
    try:
        cached_disk = _get_stock_disk_cache_keep_expired(disk_key, ttl=86400)
    except (OSError, TypeError) as exc:
        logger.debug("Disk cache get failed for %s: %s", symbol, exc)

    # Fundamentals keys whose presence marks a "full" (fast+quoteSummary) result.
    # Exclude keys emitted by YFinanceProvider.get_fast_info() (such as
    # marketCap) so quote-only fast_info fallbacks cannot satisfy the gate,
    # poison the 24h disk cache, or suppress subsequent get_info() enrichment.
    _FUNDAMENTAL_KEYS = (
        "trailingPE",
        "dividendYield",
        "sector",
        "industry",
        "targetMeanPrice",
    )

    def _is_complete_info(payload: Any) -> bool:
        return isinstance(payload, dict) and bool(payload) and (
            symbol.startswith("^") or any(k in payload for k in _FUNDAMENTAL_KEYS)
        )

    if (
        isinstance(cached_disk, dict)
        and cached_disk
        and not cached_disk.get("failed")
        and not cached_disk.get("error")
        and (
            _is_complete_info(cached_disk)
            or cache_only
            or app_state.market.is_yf_rate_limited()
        )
    ):
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache[short_cache_key] = dict(cached_disk)
        if _is_complete_info(cached_disk):
            try:
                _set_cached_value(f"info_{symbol}", dict(cached_disk), 86400)
            except (OSError, TypeError, ValueError):
                pass
        return dict(cached_disk)

    if (
        hasattr(app_state.market, "is_negative_cached_symbol")
        and app_state.market.is_negative_cached_symbol(symbol) is True
    ):
        return {}

    # cache_only mode never fetches: after the in-memory/disk cache misses there
    # is nothing left to serve, so bail out before the negative-cache / network
    # paths (which would otherwise perform real yfinance I/O).
    if cache_only:
        return {}

    # 2026-07 Refactor: Only check negative cache (failure avoidance) if no valid
    # cache exists in memory or on disk. Use the configurable NEGATIVE_CACHE_TTL
    # instead of the hardcoded 600s to avoid keeping the UI blocked in a loop
    # for too long after transient failures.
    from constants import NEGATIVE_CACHE_TTL

    neg_key = f"info_{symbol}__failed"
    if _has_cached_key(neg_key, NEGATIVE_CACHE_TTL):
        return {}

    expired_disk_fallback: dict[str, Any] | None = None

    def _fetch() -> dict:
        nonlocal expired_disk_fallback
        try:
            from utils.market_utils import acquire_yfinance_slot

            # Fallback if rate limited or slot acquisition fails
            rate_limited = app_state.market.is_yf_rate_limited()
            if rate_limited or not acquire_yfinance_slot():
                try:
                    fallback_disk = app_state.stock_disk_cache.get(disk_key, ignore_ttl=True)
                    if (
                        isinstance(fallback_disk, dict)
                        and fallback_disk
                        and not fallback_disk.get("failed")
                        and not fallback_disk.get("error")
                    ):
                        logger.info(
                            "yfinance rate-limited/slot acquisition failed; serving expired disk cache without refreshing 24h TTL for %s",
                            symbol,
                        )
                        expired_disk_fallback = dict(fallback_disk)
                except (OSError, TypeError):
                    pass
                return {}

            fast: dict[str, Any] = {}
            try:
                fast = app_state.stock_provider.get_fast_info(symbol) or {}
            except Exception as fast_exc:
                logger.debug("yfinance fast_info failed for %s: %s", symbol, fast_exc)
            if app_state.market.is_yf_rate_limited() or not fast:
                fallback_quote = app_state.fallback_provider.get_latest_quote(symbol)
                if fallback_quote:
                    # 合成fast info
                    fast = {
                        "regularMarketPrice": fallback_quote.get("regularMarketPrice"),
                        "regularMarketPreviousClose": fallback_quote.get(
                            "regularMarketPreviousClose"
                        ),
                        "regularMarketOpen": fallback_quote.get("regularMarketOpen"),
                        "regularMarketDayHigh": fallback_quote.get("regularMarketDayHigh"),
                        "regularMarketDayLow": fallback_quote.get("regularMarketDayLow"),
                        "regularMarketVolume": fallback_quote.get("regularMarketVolume"),
                    }
                elif not fast:
                    from constants import NEGATIVE_CACHE_TTL

                    _set_cached_value(neg_key, True, NEGATIVE_CACHE_TTL)
                    return {}

            full: dict[str, Any] = {}
            # Only hit quoteSummary when not blocked AND we don't already have a
            # merged fundamentals result cached. If fundamentals are stale, the
            # 24h cache still serves them until refreshed lazily/on-demand.
            prior = peek_cached(f"info_{symbol}", duration=86400)
            disk_base: dict[str, Any] = {}
            if (
                isinstance(cached_disk, dict)
                and cached_disk
                and not cached_disk.get("failed")
                and not cached_disk.get("error")
            ):
                disk_base = cached_disk
            prior_is_full = _is_complete_info(prior)
            if (
                not symbol.startswith("^")
                and not app_state.market.is_yf_rate_limited()
                and not prior_is_full
            ):
                try:
                    full = app_state.stock_provider.get_info(symbol) or {}
                except Exception as exc:
                    logger.debug("yfinance ticker.info failed for %s: %s", symbol, exc)

            merged = {
                **disk_base,
                **(prior if isinstance(prior, dict) else {}),
                **{k: v for k, v in full.items() if v is not None},
                **{k: v for k, v in fast.items() if v is not None},
            }
            if not merged:
                from constants import NEGATIVE_CACHE_TTL

                _set_cached_value(neg_key, True, NEGATIVE_CACHE_TTL)
                return {}

            with app_state.yfinance_short_cache_lock:
                app_state.yfinance_short_cache[short_cache_key] = dict(merged)

            # Only persist to the 24-hour disk cache when we hold complete
            # fundamentals (or an index symbol). Writing partial fast-only
            # data into the 24h store would suppress quoteSummary enrichment for
            # an entire day after a transient get_info() failure.
            if _is_complete_info(merged):
                try:
                    app_state.stock_disk_cache.set(disk_key, dict(merged))
                except (OSError, TypeError) as disk_exc:
                    logger.debug("Disk cache set failed for %s: %s", symbol, disk_exc)

            return dict(merged)
        except Exception as exc:
            logger.debug("yfinance info fetch failed for %s: %s", symbol, exc)
            from constants import NEGATIVE_CACHE_TTL

            _set_cached_value(neg_key, True, NEGATIVE_CACHE_TTL)
            # Defer returning expired disk cache until outside get_cached() so
            # stale data is never re-cached under a fresh 24h global_cache TTL.
            try:
                fallback_disk = app_state.stock_disk_cache.get(disk_key, ignore_ttl=True)
                if (
                    isinstance(fallback_disk, dict)
                    and fallback_disk
                    and not fallback_disk.get("failed")
                    and not fallback_disk.get("error")
                ):
                    expired_disk_fallback = dict(fallback_disk)
            except (OSError, TypeError):
                pass
            return {}

    cached = get_cached(f"info_{symbol}", _fetch, duration=86400, valid_func=_is_complete_info)
    if isinstance(cached, dict) and cached:
        return dict(cached)
    with app_state.yfinance_short_cache_lock:
        partial = app_state.yfinance_short_cache.get(short_cache_key)
    if (
        isinstance(partial, dict)
        and partial
        and not partial.get("failed")
        and not partial.get("error")
    ):
        return dict(partial)
    if expired_disk_fallback:
        return dict(expired_disk_fallback)
    return {}


def fetch_stock_info_async(symbol: str) -> None:
    """Populate the stock-info short cache off the request thread.

    yfinance ``t.info`` / ``fast_info`` can block for seconds on a cache miss.
    Calling this from ``data_executor`` lets the request handler return
    ``fetching:True`` immediately (mirroring the history endpoint, H-2) instead
    of stalling a Flask worker. The result lands in ``info_short_{symbol}``,
    which ``get_stock_info_cached`` reads first, so the next poll returns it.
    """
    try:
        res = get_stock_info_cached(symbol)
        if not res:
            from utils.caching import global_cache, sanitize_cache_key

            fetch_key = (sanitize_cache_key(f"info_{symbol}"), 86400)
            with global_cache.fetch_events_lock:
                in_flight = fetch_key in global_cache.fetch_events
            if in_flight or peek_cached(f"info_{symbol}", duration=86400):
                return
            # Prevent client-side infinite polling when fetch fails (e.g. rate limit/outage).
            # Write a failed placeholder to short cache so subsequent polls return it and stop.
            short_cache_key = f"info_short_{symbol}"
            with app_state.yfinance_short_cache_lock:
                if short_cache_key not in app_state.yfinance_short_cache:
                    app_state.yfinance_short_cache[short_cache_key] = {
                        "failed": True,
                        "error": True,
                    }
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Async stock info fetch failed for %s: %s", symbol, exc)


# ---------------------------------------------------------------------------
# Stock payload building
# ---------------------------------------------------------------------------


def choose_display_name(symbol, fallback_name, info):
    """Choose display name with priority: shortName > longName > displayName > fallback > symbol."""
    if isinstance(fallback_name, dict):
        fallback_name = fallback_name.get("name", "")
    info = info or {}
    return (
        info.get("shortName")
        or info.get("longName")
        or info.get("displayName")
        or fallback_name
        or PREDEFINED_NAMES.get(symbol)
        or symbol
    )


def _extract_portfolio_fields(name_or_dict, market: str | None = None):
    """Extract portfolio-related fields from name_or_dict (dict or str).

    ``avg_fx_rate`` is meaningful only for US equities.  In particular, non-US
    holdings (JP equities and indices) may have been persisted by an older version
    with this field; the market-aware boundary must ignore it before calculating
    public metrics.
    """
    shares = 0.0
    avg_price = 0.0
    avg_fx_rate = None
    name = name_or_dict.get("name", "") if isinstance(name_or_dict, dict) else name_or_dict

    if isinstance(name_or_dict, dict):
        raw_sh = name_or_dict.get("shares", 0.0)
        if not is_bool_like(raw_sh):
            try:
                val = float(raw_sh)
                shares = val if math.isfinite(val) and val >= 0 else 0.0
            except (TypeError, ValueError, OverflowError):
                shares = 0.0
        raw_ap = name_or_dict.get("avg_price", 0.0)
        if not is_bool_like(raw_ap):
            try:
                val = float(raw_ap)
                avg_price = val if math.isfinite(val) and val >= 0 else 0.0
            except (TypeError, ValueError, OverflowError):
                avg_price = 0.0
        fx_val = name_or_dict.get("avg_fx_rate")
        if fx_val is not None and not is_bool_like(fx_val):
            try:
                val = float(fx_val)
                avg_fx_rate = val if math.isfinite(val) and val > 0 else None
            except (TypeError, ValueError, OverflowError):
                avg_fx_rate = None
    norm_market = market.lower() if isinstance(market, str) else None
    if norm_market in ("jp", "idx") or (norm_market is not None and norm_market != "us"):
        avg_fx_rate = None
    return name, shares, avg_price, avg_fx_rate


def _compute_price_metrics(hist, symbol, info=None):
    """Extract price, change, and percentage from history DataFrame and info dict."""
    try:
        if is_bool_like(hist["Close"].iloc[-1]):
            raise TypeError("bool close")
        price = float(hist["Close"].iloc[-1])
        if not math.isfinite(price):
            raise ValueError("non-finite close")
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        logger.warning("Stock %s: close price cannot be converted to a finite number", symbol)
        return None, None, None, None
    prev = None
    if isinstance(info, dict):
        raw_prev = info.get("previousClose")
        if raw_prev is None:
            raw_prev = info.get("regularMarketPreviousClose")
        if raw_prev is not None and not is_bool_like(raw_prev):
            try:
                p_val = float(raw_prev)
                if math.isfinite(p_val) and p_val > 0:
                    prev = p_val
            except (ValueError, TypeError, OverflowError):
                pass
    if prev is None:
        if len(hist) == 1:
            prev = price
        else:
            try:
                if is_bool_like(hist["Close"].iloc[-2]):
                    raise TypeError("bool previous close")
                prev = float(hist["Close"].iloc[-2])
                if not math.isfinite(prev):
                    raise ValueError("non-finite previous close")
            except (KeyError, IndexError, TypeError, ValueError, OverflowError):
                logger.warning("Stock %s: previous close cannot be converted", symbol)
                return None, None, None, None

    if pd.isna(price) or pd.isna(prev) or price <= 0 or prev <= 0:
        logger.warning(
            "Stock %s: invalid non-positive close price (price=%s, prev=%s)",
            symbol,
            price,
            prev,
        )
        return None, None, None, None

    change = price - prev
    pct = (change / prev) * 100 if prev else 0
    # Return the RAW previous close (4th element) so callers can surface the
    # true previous close instead of deriving it from rounded price/change
    # (which injects up to 0.005 of rounding error into displayed/realtime
    # change values). Preserve 4 decimals for positive sub-half-cent quotes
    # so they do not collapse to 0.0.
    rounded_price = _fmt(price)
    if rounded_price == 0.0:
        rounded_price = round(price, 4)
    return rounded_price, _fmt(change), _fmt(pct), prev


def _finite_or_none(value, *, allow_negative=True, decimals=None):
    """Return a finite number or None, rejecting NaN/Inf from data sources.

    yfinance returns NaN (and occasionally Inf) for missing fundamentals such as
    ``dividendYield`` / ``marketCap``. Those values pass ``is not None`` / truthy
    checks and would otherwise be serialized by the SSE JSON stream, which uses
    ``json.dumps(..., allow_nan=False)`` and raises ``ValueError`` on them.

    Args:
        value: Raw value (number, np float, string, None).
        allow_negative: Keep negative numbers (meaningful for cash-flow fields).
        decimals: Optional rounding precision (e.g. 4 for dividend yield).
    """
    if value is None or is_bool_like(value):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    if not allow_negative and num <= 0:
        return None
    if decimals is None:
        return num
    rounded = round(num, decimals)
    # Same negative-zero normalization as utils.normalization._fmt: a tiny
    # negative value rounded to 0 must not serialize as "-0.0".
    return 0.0 if rounded == 0 else rounded


def _build_chart_ohlc_data(df, chart_data_limit=100, ohlc_data_limit=365):
    """Build chart_data and ohlc_data arrays from a DataFrame with MA columns."""
    recent_df = df.reset_index()
    _DATE_COLUMN_CANDIDATES = ("Date", "date", "timestamp", "Time", "time", "Datetime")
    date_col = "Date"
    for col in recent_df.columns:
        col_str = str(col)
        if col_str in _DATE_COLUMN_CANDIDATES:
            date_col = col_str
            break
    else:
        for col in recent_df.columns:
            if hasattr(recent_df[col], "dtype") and "datetime" in str(recent_df[col].dtype).lower():
                date_col = col
                break
        else:
            date_col = recent_df.columns[0]

    chart = []
    ohlc_data = []
    # U12: slice rows before the record conversion so only the retained
    # tail is materialised as dicts. iloc positional slicing is identical
    # to the previous list-slice on the converted records.
    target_records = recent_df.iloc[-ohlc_data_limit:].to_dict("records")
    num_records = len(target_records)

    for i, rd in enumerate(target_records):
        dt = rd.get(date_col)
        if dt is None or pd.isna(dt):
            continue
        # Naive timestamps are exchange dates (no zone): pin them to UTC so the
        # epoch-ms x value does not shift with the server's local timezone.
        # A timestamp() failure (e.g. out-of-range date) degrades to str like
        # any other non-numeric timestamp and is dropped below.
        epoch_ms = to_utc_epoch_ms(dt)
        ts_ms: float | str = epoch_ms if epoch_ms is not None else str(dt)
        c_val = _finite_or_none(rd.get("Close"))

        try:
            raw_volume = rd.get("Volume", 0)
            if raw_volume is not None and not is_bool_like(raw_volume) and pd.notna(raw_volume):
                volume_float = float(raw_volume)
                vol = int(volume_float) if math.isfinite(volume_float) else 0
            else:
                vol = 0
        except (ValueError, TypeError, OverflowError):
            vol = 0

        # A missing OHLC leg is synthesized at the close by the shared writer;
        # a non-finite leg drops the candle rather than fabricating zeroes.
        candle = normalize_history_candle(
            ts_ms,
            rd.get("Open"),
            rd.get("High"),
            rd.get("Low"),
            c_val,
            vol,
            rd.get("MA5"),
            rd.get("MA25"),
        )
        if candle is not None:
            ohlc_data.append(candle)

        if (
            c_val is not None
            and c_val > 0
            and isinstance(ts_ms, (int, float))
            and not isinstance(ts_ms, bool)
            and math.isfinite(ts_ms)
            and num_records - i <= chart_data_limit
        ):
            label = dt.strftime("%m/%d") if hasattr(dt, "strftime") else str(dt)
            chart.append(
                {
                    "x": ts_ms,
                    "date": label,
                    "price": c_val,
                    "ma5": _finite_or_none(rd.get("MA5")),
                    "ma25": _finite_or_none(rd.get("MA25")),
                }
            )
    return chart, ohlc_data


def get_current_usdjpy_rate(
    default_rate: float = DEFAULT_USDJPY_RATE,
    max_age_sec: float = 24 * 3600,
) -> tuple[float, bool]:
    """Resolve the latest USDJPY FX rate with fallback chain (memory -> realtime -> disk -> default).

    Returns:
        (rate, is_estimated): Where is_estimated is True if resolved from default fallback or stale.
    """
    # 1. Check in-memory indices cache
    try:
        indices_cache = app_state.market.current_indices_cache
        usdjpy_info = (
            indices_cache.get("USDJPY", {})
            if isinstance(indices_cache, dict)
            else None
        )
        if (
            isinstance(usdjpy_info, dict)
            and usdjpy_info.get("price") not in (None, "--", "")
            and not is_bool_like(usdjpy_info.get("price"))
        ):
            fx = float(usdjpy_info["price"])
            if math.isfinite(fx) and fx > 0:
                return fx, False
    except (AttributeError, ValueError, TypeError, OverflowError):
        pass

    # 2. Check realtime market engine snapshot
    try:
        from services.realtime_engine import realtime_market_engine

        snapshot = realtime_market_engine.get_market_snapshot()
        rt_fx = snapshot.get("USDJPY") or snapshot.get("USDJPY=X")
        if (
            rt_fx
            and isinstance(rt_fx, dict)
            and rt_fx.get("price") is not None
            and not is_bool_like(rt_fx.get("price"))
        ):
            fx_p = float(rt_fx["price"])
            if math.isfinite(fx_p) and fx_p > 0:
                return fx_p, False
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError, KeyError) as exc:
        # R3: narrow + log
        logger.debug("Realtime FX snapshot lookup failed: %s", exc)

    # 3. Check app_state last known rate with freshness check
    now = time.time()
    try:
        last_rate, last_ts = _read_market_usdjpy_snapshot()
        if (
            math.isfinite(last_rate)
            and last_rate > 0
            and math.isfinite(last_ts)
            and 0.0 < last_ts <= now + 300.0
            and (now - last_ts) <= max_age_sec
        ):
            return last_rate, False
    except (ValueError, TypeError, OverflowError):
        pass

    # 4. Check disk cache for recent history / info
    try:
        for disk_key in ("info_disk_USDJPY=X", "info_disk_USDJPY"):
            cached_disk = _get_stock_disk_cache_keep_expired(disk_key, ttl=max_age_sec)
            if isinstance(cached_disk, dict):
                p_val = (
                    cached_disk.get("regularMarketPrice")
                    or cached_disk.get("previousClose")
                    or cached_disk.get("price")
                )
                if p_val is not None and not is_bool_like(p_val):
                    p_float = float(p_val)
                    if math.isfinite(p_float) and p_float > 0:
                        return p_float, False
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError, KeyError) as exc:
        # R3: narrow + log
        logger.debug("Disk cache FX lookup failed: %s", exc)

    # 5. Expired / fallback
    fallback_rate = default_rate
    try:
        last_rate, _ = _read_market_usdjpy_snapshot()
        if math.isfinite(last_rate) and last_rate > 0:
            fallback_rate = last_rate
    except (ValueError, TypeError, OverflowError):
        pass

    return fallback_rate, True


def _read_market_usdjpy_snapshot() -> tuple[float, float]:
    """Read ``(last_usdjpy_rate, last_usdjpy_rate_ts)`` atomically under lock."""
    market_state = app_state.market
    snapshot = read_usdjpy_snapshot_from(market_state)
    if snapshot is not None:
        return snapshot
    raw_rate = getattr(market_state, "last_usdjpy_rate", 0.0)
    raw_ts = getattr(market_state, "last_usdjpy_rate_ts", 0.0)
    if is_bool_like(raw_rate) or is_bool_like(raw_ts):
        raise TypeError("bool not allowed")
    rate_val = finite_float(raw_rate, 0.0)
    ts_val = finite_float(raw_ts, 0.0)
    return (
        0.0 if rate_val is None else rate_val,
        0.0 if ts_val is None else ts_val,
    )


def _is_finite_market_number(value: Any, *, positive: bool = False) -> bool:
    if (
        value is None
        or not isinstance(value, (int, float))
        or is_bool_like(value)
    ):
        return False
    num = float(value)
    if not math.isfinite(num):
        return False
    return num > 0 if positive else True


def _build_portfolio_metrics(
    shares,
    avg_price,
    avg_fx_rate,
    currency,
    current_price,
    *,
    usdjpy_rate: float | None = None,
):
    """Calculate portfolio value and P&L in JPY."""
    portfolio_val_raw = shares * current_price
    portfolio_pl_raw = (current_price - avg_price) * shares

    if currency == "USD":
        if usdjpy_rate is not None:
            current_fx = usdjpy_rate
        else:
            current_fx, _ = get_current_usdjpy_rate(default_rate=DEFAULT_USDJPY_RATE)
        value_jpy = portfolio_val_raw * current_fx
        cost_jpy = (shares * avg_price) * (avg_fx_rate if avg_fx_rate is not None else current_fx)
        pl_jpy = value_jpy - cost_jpy
    else:
        value_jpy = portfolio_val_raw
        pl_jpy = portfolio_pl_raw
    return _fmt(value_jpy), _fmt(pl_jpy)


def build_stock_payload(
    symbol: str,
    name_or_dict: Any,
    market: str,
    hist: pd.DataFrame,
    snapshot_ts_ms: int | None = None,
    lightweight: bool = False,
) -> dict[str, Any] | None:
    """Build a complete stock payload dictionary from historical data."""
    hist = normalize_history_frame(hist, inplace=True)
    if len(hist) < 1:
        logger.warning("Stock %s: insufficient historical data (len=%d)", symbol, len(hist))
        return None

    name, shares, avg_price, avg_fx_rate = _extract_portfolio_fields(name_or_dict, market=market)

    try:
        if lightweight:
            info = {}
            short_cache_key = f"info_short_{symbol}"
            with app_state.yfinance_short_cache_lock:
                cached_short = app_state.yfinance_short_cache.get(short_cache_key)
            if isinstance(cached_short, dict) and not (
                cached_short.get("failed") or cached_short.get("error")
            ):
                info = dict(cached_short)
            else:
                try:
                    cached_disk = _get_stock_disk_cache_keep_expired(
                        f"info_disk_{symbol}", ttl=86400
                    )
                    if (
                        isinstance(cached_disk, dict)
                        and cached_disk
                        and not cached_disk.get("failed")
                        and not cached_disk.get("error")
                    ):
                        info = dict(cached_disk)
                except (OSError, TypeError):
                    pass
        else:
            info = get_stock_info_cached(symbol) or {}

        price_fmt, change_fmt, pct_fmt, prev_close_raw = _compute_price_metrics(hist, symbol, info)
        if price_fmt is None:
            return None

        # Lightweight payloads (heatmap / screener rows) do not consume the
        # chart/OHLC series: building them converts the whole DataFrame into
        # Python dicts on every background sync cycle (365 rows x symbol count).
        # Skipping keeps the sync loop CPU-cheap while preserving the full
        # payload for the dashboard.
        if lightweight:
            chart, ohlc_data = [], []
        else:
            df = hist.copy()
            df["MA5"] = df["Close"].rolling(window=5, min_periods=1).mean()
            df["MA25"] = df["Close"].rolling(window=25, min_periods=1).mean()
            chart, ohlc_data = _build_chart_ohlc_data(df)

        market_state = "REGULAR" if is_market_open(market) else "CLOSED"
        if market == "us":
            currency = "USD"
        elif market == "jp":
            currency = "JPY"
        else:  # market == "idx"
            currency = info.get("currency") or _default_index_currency(symbol)

        # Retain schema field `next_earnings` without querying dead `cal_*` cache keys.
        next_earnings = None

        snapshot_value = int(snapshot_ts_ms if snapshot_ts_ms is not None else time.time() * 1000)

        current_price = float(price_fmt if price_fmt else 0)
        pf_value, pf_pl = _build_portfolio_metrics(
            shares, avg_price, avg_fx_rate, currency, current_price
        )

        from utils.tradingview_mapper import get_tradingview_symbol_meta, register_ticker_exchange

        exchange_raw = info.get("exchange") if isinstance(info, dict) else None
        tv_sym, is_fallback, resolved_prefix = get_tradingview_symbol_meta(
            symbol, exchange=exchange_raw
        )
        exchange_val = resolved_prefix or exchange_raw
        if not is_fallback and exchange_val:
            register_ticker_exchange(symbol, exchange_val)

        # Volume extraction with positive fallback (handles off-hours zero-volume bars)
        resolved_vol = None
        if "Volume" in hist.columns and not hist["Volume"].empty:
            last_vol = hist["Volume"].iloc[-1]
            if not is_bool_like(last_vol):
                try:
                    last_vol_f = float(last_vol)
                    if math.isfinite(last_vol_f) and last_vol_f > 0:
                        resolved_vol = _fmt_vol(last_vol_f)
                except (TypeError, ValueError, OverflowError):
                    pass
            if resolved_vol is None or resolved_vol <= 0:
                numeric_vols = pd.to_numeric(
                    hist["Volume"].where(~hist["Volume"].map(is_bool_like)),
                    errors="coerce",
                )
                pos_vols = numeric_vols[numeric_vols > 0]
                if not pos_vols.empty:
                    latest_pos = pos_vols.iloc[-1]
                    if not is_bool_like(latest_pos):
                        try:
                            latest_pos_f = float(latest_pos)
                            if math.isfinite(latest_pos_f) and latest_pos_f > 0:
                                resolved_vol = _fmt_vol(latest_pos_f)
                        except (TypeError, ValueError, OverflowError):
                            pass

        if (resolved_vol is None or resolved_vol <= 0) and isinstance(info, dict):
            for v_key in ("regularMarketVolume", "volume", "averageVolume", "averageVolume10days"):
                cand = info.get(v_key)
                if cand is not None and not is_bool_like(cand):
                    try:
                        cand_f = float(cand)
                        if math.isfinite(cand_f) and cand_f > 0:
                            resolved_vol = _fmt_vol(cand_f)
                            break
                    except (TypeError, ValueError, OverflowError):
                        pass

        return {
            "symbol": symbol,
            "name": choose_display_name(symbol, name, info),
            "market": market,
            "exchange": exchange_val,
            "tv_symbol": tv_sym,
            "snapshot_ts_ms": snapshot_value,
            "price": price_fmt,
            "change": change_fmt,
            "change_percent": pct_fmt,
            # Surface the true previous close (raw float, not 2-decimal rounded):
            # realtime producers derive change = price - previous_close, so
            # rounding here would inject up to 0.005 of error into live deltas.
            # ``prev_close_raw`` comes straight from ``_compute_price_metrics``
            # (the exchange-reported previousClose when available, else the prior
            # close), so it is the accurate basis for live change recomputation.
            "previous_close": prev_close_raw,
            "chart_data": chart,
            "ohlc_data": ohlc_data,
            "high": _fmt(hist["High"].iloc[-1]) if "High" in hist.columns else None,
            "low": _fmt(hist["Low"].iloc[-1]) if "Low" in hist.columns else None,
            "open": _fmt(hist["Open"].iloc[-1]) if "Open" in hist.columns else None,
            "volume": resolved_vol,
            "currency": currency,
            "market_state": market_state,
            "shares": shares,
            "avg_price": avg_price,
            "avg_fx_rate": avg_fx_rate,
            "portfolio_value": pf_value,
            "portfolio_pl": pf_pl,
            "sector": info.get("sector") or PREDEFINED_SECTORS.get(symbol, "Other"),
            "industry": info.get("industry") or PREDEFINED_INDUSTRIES.get(symbol, "Other"),
            "pe_ratio": _fmt(info.get("trailingPE")),
            "forward_pe": _fmt(info.get("forwardPE")),
            "price_to_book": _fmt(info.get("priceToBook")),
            "dividend_yield": _finite_or_none(info.get("dividendYield"), decimals=4),
            "eps": _fmt(info.get("earningsPerShare")),
            "market_cap": _finite_or_none(info.get("marketCap"))
            or PREDEFINED_MARKET_CAPS.get(symbol),
            "beta": _fmt(info.get("beta")),
            "fifty_two_week_high": _fmt(info.get("fiftyTwoWeekHigh")),
            "fifty_two_week_low": _fmt(info.get("fiftyTwoWeekLow")),
            "target_mean_price": _fmt(info.get("targetMeanPrice")),
            "recommendation": info.get("recommendationKey"),
            "next_earnings": next_earnings,
            "shares_outstanding": _finite_or_none(info.get("sharesOutstanding")),
            "float_shares": _finite_or_none(info.get("floatShares")),
            "held_percent_insiders": _fmt(info.get("heldPercentInsiders")),
            "held_percent_institutions": _fmt(info.get("heldPercentInstitutions")),
            "short_ratio": _fmt(info.get("shortRatio")),
            "short_percent_of_float": _fmt(info.get("shortPercentOfFloat")),
            "fifty_day_average": _fmt(info.get("fiftyDayAverage")),
            "two_hundred_day_average": _fmt(info.get("twoHundredDayAverage")),
            "price_to_sales": _fmt(info.get("priceToSalesTrailing12Months")),
            "enterprise_to_ebitda": _fmt(info.get("enterpriseToEbitda")),
            "profit_margins": _fmt(info.get("profitMargins")),
            "return_on_equity": _fmt(info.get("returnOnEquity")),
            "debt_to_equity": _fmt(info.get("debtToEquity")),
            "free_cashflow": _finite_or_none(info.get("freeCashflow"), allow_negative=True),
            "operating_cashflow": _finite_or_none(
                info.get("operatingCashflow"), allow_negative=True
            ),
        }
    except (
        KeyError,
        AttributeError,
        TypeError,
        ValueError,
        OverflowError,
        IndexError,
    ) as exc:
        # P-05: OverflowError (e.g. float(10**400) on provider data) and
        # IndexError must fold to a per-symbol None here. Letting them escape
        # aborts the whole sync batch for one bad symbol.
        logger.error("Stock payload build failed (%s): %s", symbol, exc)
        return None


# ---------------------------------------------------------------------------
# Cache snapshot helpers
# ---------------------------------------------------------------------------


# Portfolio fields that identify personal holdings. Stripped from public
# market-data responses so they only travel through the separate CSRF-protected
# snapshot path (which is not a native-process authentication boundary; see
# SECURITY.md).
_PORTFOLIO_RESPONSE_FIELDS = (
    "shares",
    "avg_price",
    "avg_fx_rate",
    "portfolio_value",
    "portfolio_pl",
)


def _strip_portfolio_fields(row: Any) -> Any:
    """Return a shallow copy of a stock row without portfolio-sensitive keys."""
    if not isinstance(row, dict):
        return row
    sanitized = dict(row)
    for key in _PORTFOLIO_RESPONSE_FIELDS:
        sanitized.pop(key, None)
    return sanitized


def _attach_portfolio_fields(
    row: Any,
    holding: Any,
    market: str | None = None,
    *,
    usdjpy_rate: float | None = None,
) -> Any:
    """Merge encrypted in-memory holdings into a market-data row."""
    if not isinstance(row, dict):
        return row
    merged = _strip_portfolio_fields(row)
    effective_market = market
    if effective_market is None:
        row_market = row.get("market")
        effective_market = row_market if isinstance(row_market, str) else None
    _, shares, avg_price, avg_fx_rate = _extract_portfolio_fields(holding, market=effective_market)
    merged["shares"] = shares
    merged["avg_price"] = avg_price
    if avg_fx_rate is not None:
        merged["avg_fx_rate"] = avg_fx_rate

    try:
        raw_price = merged.get("price")
        if raw_price is None or is_bool_like(raw_price):
            current_price = 0.0
        else:
            current_price = float(raw_price)
            if not math.isfinite(current_price):
                current_price = 0.0
    except (TypeError, ValueError, OverflowError):
        current_price = 0.0
    currency = str(merged.get("currency") or "JPY")
    portfolio_value, portfolio_pl = _build_portfolio_metrics(
        shares,
        avg_price,
        avg_fx_rate,
        currency,
        current_price,
        usdjpy_rate=usdjpy_rate,
    )
    merged["portfolio_value"] = portfolio_value
    merged["portfolio_pl"] = portfolio_pl
    return merged


def _realtime_lookup_keys(raw_symbol: Any, *, dash_variant: bool = True) -> tuple[str, ...]:
    """Return candidate realtime-snapshot keys for a stock row symbol.

    Cache rows are data, not trusted code: a malformed row can carry a null or
    non-string ``symbol``. Returning no keys for those rows keeps the merge
    per-row so one bad entry cannot abort realtime enrichment for every other
    stock in the response.
    """
    if not isinstance(raw_symbol, str):
        return ()
    symbol = raw_symbol.strip()
    if not symbol:
        return ()
    clean_symbol = symbol.replace(".T", "").replace(".t", "")
    keys = (symbol, f"{clean_symbol}.T", clean_symbol)
    if dash_variant:
        return (*keys, symbol.replace("-", "."))
    return keys


def _resolve_stocks_for_response(*, include_portfolio: bool = False, real_data_only: bool = False):
    """Resolve stock cache for API response (current > target > empty, or target > current if real_data_only=True).

    Args:
        include_portfolio: When False (default), strip shares/avg_price and related
            personal holding fields from every row. Set True only for the
            CSRF-protected handler that intentionally returns portfolio data.
        real_data_only: When True, prefer raw scraped target_stocks_cache over
            interpolated current_stocks_cache (used for Mode 2 TV-SSE).
    """
    empty: dict[str, list[Any]] = {"us": [], "jp": [], "idx": []}
    holdings: dict[str, dict[str, Any]] = {"us": {}, "jp": {}, "idx": {}}
    resolved_usdjpy_rate: float | None = None
    if include_portfolio:
        # Snapshot holdings and FX rate BEFORE taking sse_data_lock.
        # get_current_usdjpy_rate() may consult realtime_market_engine.store_lock
        # or stock_disk_cache; resolving it once here preserves lock ordering
        # and avoids disk I/O under sse_data_lock.
        with app_state.market.user_stocks_lock:
            holdings = {
                "us": copy.deepcopy(app_state.market.user_us),
                "jp": copy.deepcopy(app_state.market.user_jp),
                "idx": copy.deepcopy(app_state.market.user_idx),
            }
        resolved_usdjpy_rate, _ = get_current_usdjpy_rate(default_rate=DEFAULT_USDJPY_RATE)
    with app_state.cache.sse_data_lock:
        current = (
            app_state.market.current_stocks_cache
            if isinstance(app_state.market.current_stocks_cache, dict)
            else empty
        )
        target = (
            app_state.market.target_stocks_cache
            if isinstance(app_state.market.target_stocks_cache, dict)
            else empty
        )
        resolved = {}
        for market in ("us", "jp", "idx"):
            c_val = current.get(market)
            current_rows = list(c_val) if isinstance(c_val, list) else []
            t_val = target.get(market)
            target_rows = list(t_val) if isinstance(t_val, list) else []
            if real_data_only:
                rows = list(target_rows if target_rows else current_rows)
            else:
                rows = list(current_rows if current_rows else target_rows)
            if include_portfolio:
                market_holdings = holdings.get(market, {})
                portfolio_rows = []
                for row in rows:
                    holding = None
                    if isinstance(row, dict):
                        symbol = row.get("symbol")
                        if isinstance(symbol, str):
                            holding = market_holdings.get(symbol)
                    portfolio_rows.append(
                        _attach_portfolio_fields(
                            row,
                            holding,
                            market=market,
                            usdjpy_rate=resolved_usdjpy_rate,
                        )
                    )
                resolved[market] = portfolio_rows
            else:
                resolved[market] = [_strip_portfolio_fields(row) for row in rows]

    # Attach realtime market quotes and PTS quote data outside sse_data_lock
    # so SSE serialization never nests store_lock / scraper locks under it.
    try:
        from services.realtime_engine import realtime_market_engine

        market_snapshot = realtime_market_engine.get_market_snapshot()
        if market_snapshot:
            for m_key in ("us", "jp", "idx"):
                if not resolved.get(m_key):
                    continue
                m_rows = []
                for row in resolved[m_key]:
                    if not isinstance(row, dict):
                        # Preserve the row as-is instead of raising from
                        # dict(row) and losing the whole market's merge.
                        m_rows.append(row)
                        continue
                    r_copy = dict(row)
                    if include_portfolio and m_key in ("jp", "idx"):
                        # Defend the response boundary against stale rows
                        # produced by a pre-fix process or cache.
                        r_copy.pop("avg_fx_rate", None)
                    sym = r_copy.get("symbol")
                    rt_info = None
                    for lookup_key in _realtime_lookup_keys(sym):
                        rt_info = market_snapshot.get(lookup_key)
                        if rt_info:
                            break
                    if not isinstance(rt_info, dict):
                        rt_info = None
                    if rt_info and _is_finite_market_number(rt_info.get("price"), positive=True):
                        r_copy["price"] = rt_info["price"]
                        if _is_finite_market_number(rt_info.get("change")):
                            r_copy["change"] = rt_info["change"]
                        if _is_finite_market_number(rt_info.get("change_percent")):
                            r_copy["change_percent"] = rt_info["change_percent"]
                        # Volume is strictly sourced from yfinance, never from scrapers
                        if rt_info.get("source") == "tradingview" and _is_finite_market_number(
                            rt_info.get("volume"), positive=True
                        ):
                            r_copy["volume"] = rt_info["volume"]
                        cur_vol = r_copy.get("volume")
                        if not _is_finite_market_number(cur_vol, positive=True):
                            yf_vol = get_stock_volume(sym) if isinstance(sym, str) else None
                            if yf_vol is not None and yf_vol > 0:
                                r_copy["volume"] = yf_vol
                        if rt_info.get("source"):
                            r_copy["source"] = rt_info["source"]
                        if include_portfolio and r_copy.get("shares"):
                            raw_shares = r_copy.get("shares")
                            if raw_shares is not None and not is_bool_like(raw_shares):
                                try:
                                    sh = float(raw_shares)
                                    raw_ap = r_copy.get("avg_price")
                                    ap = 0.0 if is_bool_like(raw_ap) else float(raw_ap or 0.0)
                                    raw_afx = r_copy.get("avg_fx_rate")
                                    afx = (
                                        float(raw_afx)
                                        if (raw_afx is not None and not is_bool_like(raw_afx))
                                        else None
                                    )
                                    cur = str(r_copy.get("currency") or "JPY")
                                    p_val, p_pl = _build_portfolio_metrics(
                                        sh,
                                        ap,
                                        afx,
                                        cur,
                                        float(rt_info["price"]),
                                        usdjpy_rate=resolved_usdjpy_rate,
                                    )
                                    r_copy["portfolio_value"] = p_val
                                    r_copy["portfolio_pl"] = p_pl
                                except (TypeError, ValueError, OverflowError):
                                    pass
                    m_rows.append(r_copy)
                resolved[m_key] = m_rows

        pts_snapshot = realtime_market_engine.get_pts_snapshot()
        symbols_to_register: list[str] = []
        if resolved.get("jp"):
            jp_rows = []
            for row in resolved["jp"]:
                if not isinstance(row, dict):
                    jp_rows.append(row)
                    continue
                r_copy = dict(row)
                sym = r_copy.get("symbol")
                pts_info = None
                for lookup_key in _realtime_lookup_keys(sym, dash_variant=False):
                    pts_info = pts_snapshot.get(lookup_key)
                    if pts_info:
                        break
                if not isinstance(pts_info, dict):
                    pts_info = None
                pts_price = (
                    finite_float(pts_info.get("price")) if isinstance(pts_info, dict) else None
                )
                if pts_info and pts_price is not None and pts_price > 0:
                    r_copy["pts_price"] = pts_price
                    r_copy["pts_change"] = finite_float(pts_info.get("change"))
                    r_copy["pts_trading"] = bool(pts_info.get("pts_trading", False))
                    r_copy["pts_time"] = str(pts_info.get("pts_time") or "")
                elif isinstance(sym, str) and sym:
                    symbols_to_register.append(sym)
                jp_rows.append(r_copy)
            resolved["jp"] = jp_rows
        # R17-18 (contract-pinned): registration happens here (outside the
        # sse_data_lock) so a missing PTS subscription is healed on read.
        for _sym in symbols_to_register:
            realtime_market_engine.register_symbol(_sym, "jp")
    except Exception as exc:
        logger.debug("Failed to resolve PTS snapshot for response: %s", exc)
    return resolved


def _resolve_indices_for_response():
    """Resolve indices cache for API response (current > target > empty)."""
    with app_state.cache.sse_data_lock:
        current = (
            app_state.market.current_indices_cache
            if isinstance(app_state.market.current_indices_cache, dict)
            else {}
        )
        target = (
            app_state.market.target_indices_cache
            if isinstance(app_state.market.target_indices_cache, dict)
            else {}
        )
        source = current if current else target
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in source.items()}


def _has_ready_indices_snapshot() -> bool:
    """Check if indices cache has data ready."""
    with app_state.cache.sse_data_lock:
        current = (
            app_state.market.current_indices_cache
            if isinstance(app_state.market.current_indices_cache, dict)
            else {}
        )
        target = (
            app_state.market.target_indices_cache
            if isinstance(app_state.market.target_indices_cache, dict)
            else {}
        )
        return bool(current) or bool(target)


def _has_ready_stocks_snapshot() -> bool:
    """Check if stocks cache has data ready."""
    empty: dict[str, list] = {"us": [], "jp": [], "idx": []}
    with app_state.cache.sse_data_lock:
        current = (
            app_state.market.current_stocks_cache
            if isinstance(app_state.market.current_stocks_cache, dict)
            else empty
        )
        target = (
            app_state.market.target_stocks_cache
            if isinstance(app_state.market.target_stocks_cache, dict)
            else empty
        )
        for market in ("us", "jp", "idx"):
            c_val = current.get(market)
            current_rows = c_val if isinstance(c_val, list) else []
            t_val = target.get(market)
            target_rows = t_val if isinstance(t_val, list) else []
            if current_rows or target_rows:
                return True
    return False


def _wait_for_initial_market_snapshot(
    snapshot_type: str, timeout_sec: float = 6.0, poll_interval: float = 0.25
) -> bool:
    """Wait briefly for the first market snapshot so the initial page load does not look empty."""
    from app_bg import schedule_sync_all_stocks_now

    check_ready = (
        _has_ready_indices_snapshot if snapshot_type == "indices" else _has_ready_stocks_snapshot
    )
    if check_ready():
        return True

    schedule_sync_all_stocks_now()

    # If first sync has already been attempted (either failed or succeeded),
    # do not block the request thread at all. This prevents starvation (H-8).
    if getattr(app_state.market, "first_sync_attempted", False):
        return check_ready()

    # Elapsed-time budget: a backward wall-clock adjustment must not extend the
    # request thread's wait past ``timeout_sec``.
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while time.monotonic() < deadline:
        if check_ready():
            return True
        # If the background sync finished while we were waiting, stop waiting
        if getattr(app_state.market, "first_sync_attempted", False):
            break
        time.sleep(poll_interval)
    return check_ready()


# ---------------------------------------------------------------------------
# Error response
# ---------------------------------------------------------------------------


def ok_response(payload: dict | None = None, **kwargs: Any) -> Response:
    """Return the unified success envelope (A-06).

    Both ``ok`` and ``success`` are emitted for backward compatibility: the
    frontend reads ``data?.ok || data?.success`` and existing tests assert
    either key, so neither key may be dropped in this unit.
    """
    body: dict[str, Any] = {}
    if payload:
        body.update(payload)
    if kwargs:
        body.update(kwargs)
    # The envelope owner owns its discriminators: a cached legacy row or an
    # endpoint extra must never flip a 200 success body to ok:false or drop
    # the backward-compatible success key.
    body["ok"] = True
    body["success"] = True
    return jsonify(body)


_MAX_ERROR_SANITIZE_DEPTH = 32


def _sanitize_error_value(
    value: Any, *, _seen: set[int] | None = None, _depth: int = 0
) -> Any:
    """Recursively sanitize string leaves in an error-envelope payload.

    API-10: ``error_response`` previously sanitized only first-level strings,
    so nested provider-error dicts (e.g. ``details["provider_error"]``) were
    shipped verbatim while their sibling ``reason`` string was redacted.
    Walking dicts/lists here keeps the single-owner guarantee for every call
    site; numbers, booleans and ``None`` pass through untouched.
    """
    if isinstance(value, str):
        return _sanitize_error_message(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (dict, list, tuple)):
        if _depth >= _MAX_ERROR_SANITIZE_DEPTH:
            return "[max-depth]"
        if _seen is None:
            _seen = set()
        obj_id = id(value)
        if obj_id in _seen:
            return "[circular]"
        _seen.add(obj_id)
        try:
            if isinstance(value, dict):
                return {
                    k: _sanitize_error_value(v, _seen=_seen, _depth=_depth + 1)
                    for k, v in value.items()
                }
            return [
                _sanitize_error_value(item, _seen=_seen, _depth=_depth + 1) for item in value
            ]
        finally:
            _seen.discard(obj_id)
    return value


def error_response(
    error_code: ErrorCode | int | str | None,
    status_code: int = 400,
    details: dict | None = None,
    message: str | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> tuple[Response, int]:
    """Return a unified JSON error response.

    This is the **single owner** of the error envelope (H-3). The route-level
    helper ``error_response()`` and the exception handler
    ``error_handlers._build_error_response()`` both delegate here, so every
    error payload is constructed in exactly one place instead of being
    hand-written per route.

    ``message`` overrides the localized default (for routes that expose a
    caller-specific, already-safe message). ``extra_fields`` carries
    endpoint-specific compatibility keys that existing clients and contract
    tests depend on (e.g. ``valid``, a ``code`` name override, ``latency_ms``);
    they are merged over the standard envelope so the generation path is
    unified without breaking the established response contract.
    """
    # One coercion owner: lowercase member names ("invalid_market"), booleans
    # and non-finite floats resolve exactly as they do for get_error_message()
    # instead of drifting into UNKNOWN / a raw 1 / OverflowError.
    ec_int = resolve_error_code_int(error_code)
    if message is None:
        message = get_error_message(ec_int, lang="ja")
    # The envelope owner must sanitize every string leaf, including the
    # top-level message/error pair. Callers such as /api/stock-history pass an
    # upstream failure string here; sanitizing only details/extra_fields left
    # provider credentials in the primary error field.
    safe_message = _sanitize_error_message(message)
    sanitized_details: dict[str, Any] = {}
    if details:
        for k, v in details.items():
            sanitized_details[k] = _sanitize_error_value(v)
    body: dict[str, Any] = {}
    if extra_fields:
        # Endpoint-specific compat keys (e.g. 'valid', a 'code' name override,
        # 'latency_ms') are merged first; the discriminator keys below are
        # re-asserted afterwards so an extra field can never flip a failure
        # envelope to ok:true, replace the sanitized message/details, or
        # disagree with the typed error_code the client branches on.
        for k, v in extra_fields.items():
            body[k] = _sanitize_error_value(v)
    if "code" not in body:
        body["code"] = str(error_code) if error_code is not None else None
    body["ok"] = False
    if "success" in body:
        # Emitted only by callers that keep the legacy success flag; it must
        # never contradict ok:false.
        body["success"] = False
    body["error"] = safe_message
    body["error_flag"] = True
    body["error_code"] = ec_int
    body["message"] = safe_message
    body["details"] = sanitized_details
    return (jsonify(body), status_code)


def get_stock_volume(symbol: str) -> int | float | None:
    """Return the yfinance-derived volume for a symbol, if available."""
    if not symbol:
        return None
    from app_state import app_state

    # 1. Volume cache: maintained by the sync path (_process_fetched_stocks)
    #    and realtime updates. Read without sse_data_lock so realtime deltas
    #    never contend with SSE stream serialization.
    try:
        cached = app_state.market.get_volume_cached(symbol)
        if cached is not None:
            return cached
        if symbol.upper().endswith(".T"):
            cached = app_state.market.get_volume_cached(symbol[:-2])
        else:
            cached = app_state.market.get_volume_cached(f"{symbol}.T")
        if cached is not None:
            return cached
    except Exception as exc:
        logger.debug("Failed looking up volume cache for %s: %s", symbol, exc)

    # 2. Fall back to target_stocks_cache / current_stocks_cache (cache miss only).
    # Use non-blocking acquire so realtime producer updates never block on sse_data_lock.
    try:
        acquired = app_state.cache.sse_data_lock.acquire(blocking=False)
        if acquired:
            try:
                for store in (
                    app_state.market.target_stocks_cache,
                    app_state.market.current_stocks_cache,
                ):
                    if not isinstance(store, dict):
                        continue
                    for market in ("us", "jp", "idx"):
                        rows = store.get(market, [])
                        if isinstance(rows, list):
                            for row in rows:
                                if isinstance(row, dict) and row.get("symbol") in (
                                    symbol,
                                    f"{symbol}.T",
                                    symbol.replace(".T", ""),
                                ):
                                    vol = row.get("volume")
                                    if vol is not None and not is_bool_like(vol):
                                        try:
                                            vval = float(vol)
                                            if math.isfinite(vval) and vval > 0:
                                                return int(vval)
                                        except (TypeError, ValueError, OverflowError):
                                            pass
            finally:
                app_state.cache.sse_data_lock.release()
    except Exception as exc:
        logger.debug("Failed looking up volume from stocks cache for %s: %s", symbol, exc)

    # 3. Try yfinance short cache info
    try:
        short_cache_key = f"info_short_{symbol}"
        with app_state.yfinance_short_cache_lock:
            cached_info = app_state.yfinance_short_cache.get(short_cache_key)
        if isinstance(cached_info, dict):
            for v_key in ("regularMarketVolume", "volume", "averageVolume"):
                raw_vol = cached_info.get(v_key)
                if raw_vol is not None and not is_bool_like(raw_vol):
                    try:
                        vval = float(raw_vol)
                        if math.isfinite(vval) and vval > 0:
                            return int(vval)
                    except (TypeError, ValueError, OverflowError):
                        pass
    except Exception as exc:
        logger.debug("Failed looking up volume from short cache for %s: %s", symbol, exc)

    return None


def get_stock_previous_close(symbol: str) -> float | None:
    """Return the yfinance-derived previous close price for a symbol, if available."""
    if not symbol:
        return None
    from app_state import app_state

    # 1. Previous-close cache: maintained by the sync path (_process_fetched_stocks)
    #    and realtime producer updates. Read without sse_data_lock so TradingView
    #    WS deltas never contend with SSE stream serialization.
    try:
        cached = app_state.market.get_previous_close_cached(symbol)
        if cached is not None:
            return cached
        if symbol.upper().endswith(".T"):
            cached = app_state.market.get_previous_close_cached(symbol[:-2])
        else:
            cached = app_state.market.get_previous_close_cached(f"{symbol}.T")
        if cached is not None:
            return cached
    except Exception as exc:
        logger.debug("Failed looking up previous_close cache for %s: %s", symbol, exc)

    # 2. Fall back to target_stocks_cache / current_stocks_cache (cache miss only).
    # Use non-blocking acquire so realtime producer updates never block on sse_data_lock.
    try:
        acquired = app_state.cache.sse_data_lock.acquire(blocking=False)
        if acquired:
            try:
                for store in (
                    app_state.market.target_stocks_cache,
                    app_state.market.current_stocks_cache,
                ):
                    if not isinstance(store, dict):
                        continue
                    for market in ("us", "jp", "idx"):
                        rows = store.get(market, [])
                        if isinstance(rows, list):
                            for row in rows:
                                if isinstance(row, dict) and row.get("symbol") in (
                                    symbol,
                                    f"{symbol}.T",
                                    symbol.replace(".T", ""),
                                ):
                                    prev = row.get("previous_close")
                                    if prev is not None and not is_bool_like(prev):
                                        try:
                                            pval = float(prev)
                                            if math.isfinite(pval) and pval > 0:
                                                return pval
                                        except (TypeError, ValueError, OverflowError):
                                            pass
                                    p = row.get("price")
                                    c = row.get("change")
                                    if (
                                        p is not None
                                        and c is not None
                                        and not is_bool_like(p)
                                        and not is_bool_like(c)
                                    ):
                                        try:
                                            pval = float(p) - float(c)
                                            if math.isfinite(pval) and pval > 0:
                                                return pval
                                        except (TypeError, ValueError, OverflowError):
                                            pass
            finally:
                app_state.cache.sse_data_lock.release()
    except Exception as exc:
        logger.debug("Failed looking up previous_close from stocks cache for %s: %s", symbol, exc)

    # 3. Try yfinance short cache info
    try:
        short_cache_key = f"info_short_{symbol}"
        with app_state.yfinance_short_cache_lock:
            cached_info = app_state.yfinance_short_cache.get(short_cache_key)
        if isinstance(cached_info, dict):
            raw_prev = cached_info.get("previousClose") or cached_info.get(
                "regularMarketPreviousClose"
            )
            if raw_prev is not None and not is_bool_like(raw_prev):
                try:
                    pval = float(raw_prev)
                    if math.isfinite(pval) and pval > 0:
                        return pval
                except (TypeError, ValueError, OverflowError):
                    pass
    except Exception as exc:
        logger.debug("Failed looking up previous_close from short cache for %s: %s", symbol, exc)

    return None
