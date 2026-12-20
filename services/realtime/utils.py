# services/realtime/utils.py
"""Helper utilities, constants, and parsing functions for realtime engine."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from datetime import time as dt_time
from typing import Any
from zoneinfo import ZoneInfo

import requests

try:
    from curl_cffi import requests as cffi_requests

    HAS_CURL_CFFI = True
except ImportError:
    cffi_requests = None  # type: ignore[assignment]
    HAS_CURL_CFFI = False

from utils.http_utils import parse_retry_after
from utils.normalization import is_bool_like, is_jp_stock_code

logger = logging.getLogger(__name__)


def _get_facade_attr(name: str, fallback: Any) -> Any:
    """Read a shared seam attribute from the ``services.realtime_engine`` facade.

    The facade re-exports this package, so the import must stay lazy to avoid
    a circular import. This replaces the previous ``sys.modules`` lookup with
    identical lookup semantics via a regular import.
    """
    try:
        from services import realtime_engine as facade
    except ImportError:
        return fallback
    return facade.__dict__.get(name, fallback)


def _rt_sleep(seconds: float) -> None:
    # The facade's ``time`` attribute is the stdlib ``time`` module itself, so
    # a direct call is identical (test patches on either namespace patch the
    # same module object).
    time.sleep(seconds)


def _rt_time() -> float:
    return time.time()


def _interruptible_sleep(
    should_continue: Callable[[], bool], seconds: float, step: float = 0.5
) -> None:
    """Sleep in short slices while ``should_continue()`` stays truthy."""
    deadline = time.monotonic() + seconds
    while should_continue():
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        _rt_sleep(min(step, remaining))


_SCRAPER_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    "Sec-Ch-Ua": '"Not/A)Brand";v="8", "Chromium";v="135", "Google Chrome";v="135"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


def _create_cffi_session() -> Any:
    """Create a curl_cffi session with Chrome TLS/JA3 impersonation and Chromium Client Hints."""
    if HAS_CURL_CFFI and cffi_requests is not None:
        for imp in ("chrome120", "chrome124", "chrome131", "chrome133a", "safari18_0", "edge101"):
            try:
                cffi_sess: Any = cffi_requests.Session(impersonate=imp)
                cffi_sess.headers.update(_SCRAPER_HEADERS)
                return cffi_sess
            except Exception as exc:
                logger.debug("Failed creating curl_cffi Session with %s: %s", imp, exc)
                continue
    fallback_sess: Any = requests.Session()
    fallback_sess.headers.update(_SCRAPER_HEADERS)
    return fallback_sess


# Attempt to import websocket-client for TradingView WS
try:
    import websocket

    HAS_WEBSOCKET_CLIENT = True
except ImportError:
    websocket = None  # type: ignore[assignment]
    HAS_WEBSOCKET_CLIENT = False
    logger.warning("websocket-client module not installed. TradingView WS fallback enabled.")


class WebSocketOpcode8Filter(logging.Filter):
    """Filter out opcode=8 close frames from websocket library logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        from utils.text_utils import safe_log_message

        msg = safe_log_message(record)
        return not ("opcode=8" in msg or "0x03e8" in msg or "goodbye" in msg.lower())


logging.getLogger("websocket").addFilter(WebSocketOpcode8Filter())

JST = ZoneInfo("Asia/Tokyo")
TickerPayload = dict[str, Any]

JP_MORNING_START = dt_time(9, 0)
JP_MORNING_END = dt_time(11, 30)
JP_AFTERNOON_START = dt_time(12, 30)
JP_AFTERNOON_END = dt_time(15, 30)

PTS_SESSION_START_DAY = dt_time(8, 20)
PTS_SESSION_END_DAY = dt_time(16, 0)
PTS_SESSION_START_NIGHT = dt_time(16, 30)
PTS_SESSION_END_NIGHT = dt_time(23, 59)
PTS_POLL_INTERVAL_ACTIVE = 10.0
PTS_POLL_INTERVAL_IDLE = 15.0
PTS_CACHE_STALE_SECONDS = 300.0


def _dedupe_pts_symbols(*symbol_collections: Iterable[str]) -> list[str]:
    """Merge symbol collections for PTS polling, keeping the first-seen form."""
    normalized: dict[str, str] = {}
    for collection in symbol_collections:
        for sym in collection:
            if not sym:
                continue
            base = sym[:-2] if sym.endswith((".T", ".t")) else sym
            normalized.setdefault(base, sym)
    return list(normalized.values())


def is_pts_session(now: datetime | None = None) -> bool:
    """Check whether the JP PTS (daytime or night after-hours) session is active."""
    target = _get_facade_attr("is_pts_session", is_pts_session)
    if target is not is_pts_session:
        return bool(target(now) if now is not None else target())

    if now is None:
        now = datetime.now(JST)
    elif now.tzinfo is not None:
        now = now.astimezone(JST)
    if now.weekday() >= 5:  # Saturday or Sunday
        return False
    try:
        from utils.market_utils import is_jp_market_holiday

        if is_jp_market_holiday(now.date()):
            return False
    except Exception:  # nosec B110
        pass
    t = now.time()
    night_end = (
        dt_time(23, 59, 59, 999999)
        if PTS_SESSION_END_NIGHT == dt_time(23, 59)
        else PTS_SESSION_END_NIGHT
    )
    return (PTS_SESSION_START_DAY <= t <= PTS_SESSION_END_DAY) or (
        PTS_SESSION_START_NIGHT <= t <= night_end
    )


def _parse_quote_number(value: Any, default: float = 0.0) -> float:
    """Parse a scraped number string (may contain commas, +, ▲/▼, %, quotes)."""
    if value is None or isinstance(value, bool):
        return default
    try:
        cleaned = (
            str(value)
            .replace("\u2212", "-")
            .replace("\uff0d", "-")
            .replace("▲", "-")
            .replace("▼", "-")
            .replace(",", "")
            .replace("+", "")
            .replace("%", "")
            .replace('"', "")
            .replace("'", "")
            .strip()
        )
        cleaned = re.sub(r"^([+-])\s+(?=[0-9])", r"\1", cleaned)
        num = float(cleaned)
        return num if math.isfinite(num) else default
    except (ValueError, TypeError, OverflowError):
        return default


# SVC-10 / SVC-17: the class-anchored selector is the primary price path; the
# fallback must require a price label (現在値/株価/終値) within a short window.
# A bare "...円" match anywhere on the page returned unrelated figures such as
# 手数料290円 as the stock price — a confidently wrong price is worse than no
# fallback.
_MINKABU_PRICE_CLASS_RE = re.compile(
    r"class=[\"']stock_price[\"'][^>]*>\s*([0-9][0-9,]*(?:\.[0-9]+)?)"
)
_MINKABU_PRICE_LABEL_RE = re.compile(
    r"(現在値|株価|終値)[^0-9]{0,20}([0-9][0-9,]*(?:\.[0-9]+)?)"
)


def extract_minkabu_price(html: str) -> float | None:
    """Extract the current stock price from a minkabu page (SVC-10/SVC-17).

    Shared by the request-time fallback (``services/fallback_provider``) and
    the realtime scraper (``services/realtime/scrapers``) so the two copies of
    the Minkabu parser cannot drift apart again. Returns a positive finite
    price, or ``None`` when no labelled/class-anchored price is present.
    """
    if not html:
        return None
    try:
        match = _MINKABU_PRICE_CLASS_RE.search(html)
        if match:
            token = match.group(1)
        else:
            visible_text = re.sub(r"<[^>]+>", " ", html)
            labelled = _MINKABU_PRICE_LABEL_RE.search(visible_text)
            if not labelled:
                return None
            token = labelled.group(2)
        price = _parse_quote_number(token)
        return price if price > 0 else None
    except Exception as exc:
        logger.warning("[Minkabu Scraper] Failed parsing Minkabu HTML: %s", exc)
        return None


SCRAPER_BLOCK_STATUS_CODES = (401, 402, 403, 429, 439)
_scraper_market_ref: Any | None = None


def _scraper_market_state() -> Any | None:
    """Return the shared MarketDataState (freshly resolved) or None.

    The module-level ref is a last-resort fallback for interpreter teardown,
    where the ``app_state`` import itself can fail. It is refreshed on every
    successful import and cleared as soon as the live ``app_state.market`` is
    gone, so a replaced (discarded) state object can never leak back in after
    a reset.
    """
    global _scraper_market_ref
    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is not None:
            _scraper_market_ref = market
            return market
        # The import succeeded but the live state is gone: the cached ref
        # belongs to a discarded app_state and must not be reused.
        _scraper_market_ref = None
        return None
    except Exception as exc:
        logger.debug("Failed to obtain scraper market state: %s", exc)
    return _scraper_market_ref


def _is_scraper_blocked() -> bool:
    """True while the web-scraper global block cooldown is active."""
    target = _get_facade_attr("_is_scraper_blocked", _is_scraper_blocked)
    if target is not _is_scraper_blocked:
        return bool(target())

    market = _scraper_market_state()
    if market is None or not hasattr(market, "is_scraper_blocked"):
        return False
    return bool(market.is_scraper_blocked())


def _mark_scraper_blocked_from_status(
    status_code: int | None,
    propagate_to_yfinance: bool = False,
    response: Any = None,
) -> None:
    """Record a global scraper block when an upstream returns a block code."""
    if status_code not in SCRAPER_BLOCK_STATUS_CODES:
        return
    market = _scraper_market_state()
    if market is None or not hasattr(market, "mark_scraper_blocked"):
        return
    try:
        retry_after = parse_retry_after(response) if response is not None else None
        market.mark_scraper_blocked(
            retry_after=retry_after, propagate_to_yfinance=propagate_to_yfinance
        )
    except Exception as exc:
        logger.debug("Failed to mark scraper blocked: %s", exc)


def _is_yf_rate_limited() -> bool:
    """True while yfinance is inside a rate-limit cooldown."""
    target = _get_facade_attr("_is_yf_rate_limited", _is_yf_rate_limited)
    if target is not _is_yf_rate_limited:
        return bool(target())

    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is None or not hasattr(market, "is_yf_rate_limited"):
            return False
        return bool(market.is_yf_rate_limited())
    except Exception as exc:
        logger.debug("Failed to read yfinance rate-limit state: %s", exc)
        return False


def _normalize_tv_symbol(symbol: str) -> str:
    """Normalize a watchlist ticker into the exchange-prefixed TradingView form."""
    if not symbol:
        return symbol
    if ":" in symbol:
        return symbol
    tv_symbol = symbol.replace("-", ".")
    from utils.tradingview_mapper import get_tradingview_symbol

    return get_tradingview_symbol(tv_symbol)


def _previous_close_cache_variants(symbol: str) -> list[str]:
    """Symbol variants to consult in the lock-free previous-close cache.

    Mirrors the variant expansion ``get_stock_previous_close`` applies on its
    cache-first step (bare/.T pairs, exchange prefix, dash form) so the
    producer fast path can resolve a cache hit without touching
    ``sse_data_lock`` (SVC-21).
    """
    variants: list[str] = []

    def _add(variant: str) -> None:
        if not variant or variant in variants:
            return
        variants.append(variant)
        pair = variant[:-2] if variant.endswith(".T") else f"{variant}.T"
        if pair not in variants:
            variants.append(pair)

    _add(symbol)
    if ":" in symbol:
        bare = symbol.split(":", 1)[-1]
        _add(bare)
        if "." in bare and not bare.endswith(".T"):
            _add(bare.replace(".", "-"))
    if "." in symbol and not symbol.endswith(".T"):
        _add(symbol.replace(".", "-"))
    return variants


def _previous_close_lock_free(symbol: str) -> float | None:
    """Cache-only previous-close lookup that never takes ``sse_data_lock``.

    The previous-close cache is guarded by its own dedicated lock, so producer
    threads resolve the common case even while the SSE serializer holds
    ``sse_data_lock`` (SVC-21; pinned by
    tests/test_sse_mode2_resilience.py::test_producer_update_not_blocked_by_sse_data_lock,
    which seeds the cache and holds ``sse_data_lock`` in another thread).
    """
    if not symbol:
        return None
    try:
        from app_state import app_state

        market = app_state.market
        for variant in _previous_close_cache_variants(symbol):
            cached = market.get_previous_close_cached(variant)
            if cached is not None and cached > 0:
                return float(cached)
    except Exception as exc:
        logger.debug("Failed reading previous_close cache for %s: %s", symbol, exc)
    return None


def _get_yfinance_previous_close(symbol: str) -> float | None:
    """Resolve yfinance previous close price for a symbol (JP, US, or index).

    SVC-21: this runs on the TradingView/scraper producer threads for every
    quote update. Order matters:
    1. Lock-free cache read — a cache hit (the common case, maintained by the
       sync path and by prior producer updates) must resolve while another
       thread holds ``sse_data_lock``.
    2. On a miss, probe ``sse_data_lock`` non-blocking before the cache-miss
       store scan inside ``get_stock_previous_close`` (which acquires the
       lock): a blocking acquire would queue quote ingestion behind SSE stream
       serialization. When the lock is busy, skip enrichment for this tick —
       the engine keeps the incoming value and the next update recomputes.
       ``sse_data_lock`` is an RLock, so the inner re-acquire by this same
       thread still succeeds once the probe wins.
    """
    if not symbol:
        return None
    cached = _previous_close_lock_free(symbol)
    if cached is not None:
        return cached
    # Bind the probe lock in a non-optional local: a guaranteed-non-None handle
    # at release() time (mypy/pyrefly union-attr clean) with a single failure
    # path (probe lost or lock unresolvable) that drops this tick's enrichment
    # instead of stalling the producer thread.
    try:
        from app_state import app_state

        candidate: threading.RLock = app_state.cache.sse_data_lock
        if not candidate.acquire(blocking=False):
            return None
    except Exception as exc:
        logger.debug("Failed probing sse_data_lock for previous close: %s", exc)
        return None
    try:
        try:
            from utils.stock_payload import get_stock_previous_close

            prev = get_stock_previous_close(symbol)
            if prev is not None and prev > 0:
                return prev
            if ":" in symbol:
                bare = symbol.split(":")[-1]
                prev = get_stock_previous_close(bare)
                if prev is not None and prev > 0:
                    return prev
                if "." in bare and not bare.endswith(".T"):
                    prev = get_stock_previous_close(bare.replace(".", "-"))
                    if prev is not None and prev > 0:
                        return prev
            if "." in symbol and not symbol.endswith(".T"):
                dash_sym = symbol.replace(".", "-")
                prev = get_stock_previous_close(dash_sym)
                if prev is not None and prev > 0:
                    return prev
        except Exception as exc:
            logger.debug("Failed getting stock previous close for %s: %s", symbol, exc)
        return None
    finally:
        candidate.release()


def _get_yfinance_volume(symbol: str) -> int | float | None:
    """Resolve yfinance volume for a symbol (JP, US, or index)."""
    if not symbol:
        return None
    try:
        from utils.stock_payload import get_stock_volume

        vol = get_stock_volume(symbol)
        if vol is not None and vol > 0:
            return vol
        if ":" in symbol:
            bare = symbol.split(":")[-1]
            vol = get_stock_volume(bare)
            if vol is not None and vol > 0:
                return vol
            if "." in bare and not bare.endswith(".T"):
                vol = get_stock_volume(bare.replace(".", "-"))
                if vol is not None and vol > 0:
                    return vol
        if "." in symbol and not symbol.endswith(".T"):
            dash_sym = symbol.replace(".", "-")
            vol = get_stock_volume(dash_sym)
            if vol is not None and vol > 0:
                return vol
    except Exception as exc:
        logger.debug("Failed getting stock volume for %s: %s", symbol, exc)
    return None


_SCRAPER_SOURCES = {
    "sbi",
    "sbi_pts",
    "nikkei225jp",
    "nikkei225jp_pts",
    "nikkei225jp_adr",
    "minkabu",
    "minkabu_pts",
    "kabutan",
    "kabutan_pts",
    "yahoojp",
    "yahoojp_pts",
}


def _is_scraper_source(source: str | None) -> bool:
    """Return True if source identifies a web scraper."""
    if not source:
        return False
    s_low = str(source).strip().lower()
    return s_low in _SCRAPER_SOURCES or s_low.startswith("scraper")


def _tv_purge_key_variants(symbol: str) -> list[str]:
    """Candidate ``market_store`` keys referring to the same ticker as *symbol*."""
    normalized = _normalize_tv_symbol(symbol)
    bare = normalized.split(":")[-1] if ":" in normalized else normalized
    variants = {
        symbol,
        bare,
        symbol.replace("-", "."),
        bare.replace("-", "."),
        symbol.replace(".", "-"),
        bare.replace(".", "-"),
    }
    if symbol.endswith((".T", ".t")):
        variants.add(symbol[:-2])
    elif is_jp_stock_code(symbol):
        variants.add(f"{symbol}.T")
    if bare.endswith((".T", ".t")):
        variants.add(bare[:-2])
    elif is_jp_stock_code(bare):
        variants.add(f"{bare}.T")
    if ":" in normalized:
        variants.add(normalized)
        variants.add(normalized.replace(".", "-"))
    return [v for v in variants if v]


_ESCAPED_QUOTE_FIELDS = ("price", "priceChange", "priceChangeRate", "priceChangePercent", "volume", "tradingVolume")
_ESCAPED_QUOTE_RES = {
    field: re.compile(r'\\"' + field + r'\\":{\\"value\\":\\"([^\\\\"]+)\\"')
    for field in _ESCAPED_QUOTE_FIELDS
}
_PTS_PRICE_DATA_MARKERS = (
    re.compile(r'ptsPriceData\\":\s*\{'),
    re.compile(r'"ptsPriceData"\s*:\s*\{'),
)
_PTS_TRADING_FLAG_RE = re.compile(r'ptsTradingFlag\\":(true|false)')
_PTS_TRADING_FLAG_UNESCAPED_RE = re.compile(r'"ptsTradingFlag"\s*:\s*(true|false)')
_NEXT_DATA_SCRIPT_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL
)


_MAX_PTS_PRICE_DATA_CHARS = 16_384


def _extract_pts_price_data(html: str) -> str | None:
    """Extract the balanced JSON object region of ``ptsPriceData`` from a Yahoo JP page."""
    if not html:
        return None
    try:
        html_len = len(html)
        for marker_idx, marker in enumerate(_PTS_PRICE_DATA_MARKERS):
            is_escaped_marker = marker_idx == 0
            for m in marker.finditer(html):
                start = m.end() - 1
                end_limit = min(html_len, start + _MAX_PTS_PRICE_DATA_CHARS)
                depth = 1
                in_string = False
                i = start + 1
                while i < end_limit:
                    ch = html[i]
                    if is_escaped_marker:
                        if ch == "\\":
                            # Count the whole backslash run. In the JS source every
                            # JSON quote is written as \", so a quote preceded by N
                            # backslashes is structural only when the JSON-level
                            # count (N-1) is even - i.e. N % 4 == 1. Treating every
                            # \" as a toggle inverted string state on an escaped
                            # quote inside a value (\\\"), losing the segment.
                            run_end = i
                            while run_end < end_limit and html[run_end] == "\\":
                                run_end += 1
                            run_len = run_end - i
                            if run_end < end_limit and html[run_end] == '"':
                                if run_len % 4 == 1:
                                    in_string = not in_string
                                i = run_end + 1
                            else:
                                i = run_end
                            continue
                        if ch == '"':
                            # Unescaped quote terminates the enclosing JS string literal.
                            break
                    else:
                        if in_string:
                            if ch == "\\":
                                i += 2
                                continue
                            if ch == '"':
                                in_string = False
                            i += 1
                            continue
                        if ch == '"':
                            in_string = True
                            i += 1
                            continue
                    if not in_string:
                        if ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1
                            if depth == 0:
                                return html[start : i + 1]
                    i += 1
    except Exception as exc:
        logger.warning("[Yahoo JP Scraper] Failed extracting ptsPriceData: %s", exc)
    return None


def _extract_pts_fields(segment: str) -> dict[str, str]:
    """Extract ``ptsPriceData`` field values from a raw segment."""
    if not segment:
        return {}
    try:
        unescaped = segment.replace('\\"', '"')
        try:
            data = json.loads(unescaped)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            fields: dict[str, str] = {}
            for key, val in data.items():
                if isinstance(val, dict):
                    for sub in ("value", "raw", "fmt"):
                        if val.get(sub) is not None:
                            val = val[sub]
                            break
                if is_bool_like(val):
                    fields[str(key)] = "true" if bool(val) else "false"
                elif isinstance(val, (str, int, float)):
                    fields[str(key)] = str(val)
            if fields:
                return fields
        fields = dict(re.findall(r'"([a-zA-Z]+)":"([^"]*)"', unescaped))
        for m in re.finditer(r'"([a-zA-Z]+)"\s*:\s*\{\s*"value"\s*:\s*"([^"]*)"', unescaped):
            fields.setdefault(m.group(1), m.group(2))
        return fields
    except Exception as exc:
        logger.warning("[Yahoo JP Scraper] Failed extracting PTS fields: %s", exc)
        return {}


def _extract_next_data_quotes(html: str) -> dict[str, str] | None:
    """Parse quote fields from the page's ``__NEXT_DATA__`` JSON blob."""
    if not html:
        return None
    try:
        m = _NEXT_DATA_SCRIPT_RE.search(html)
        if not m:
            return None
        import html as html_mod

        # Parse the raw JSON first: unconditionally unescaping HTML entities
        # corrupts valid JSON strings (e.g. ``&quot;`` becomes a bare quote),
        # losing the whole quote payload. Only fall back to unescaping for
        # genuinely entity-escaped documents.
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            data = json.loads(html_mod.unescape(m.group(1)))

        def _find_quote(node: Any, depth: int = 0) -> dict[str, Any] | None:
            if depth > 8:
                return None
            if isinstance(node, list):
                # Next.js page data nests quote blocks under lists; the
                # dict-only walk silently missed every one of them.
                for item in node:
                    found = _find_quote(item, depth + 1)
                    if found:
                        return found
                return None
            if not isinstance(node, dict):
                return None
            price_obj = node.get("price")
            if isinstance(price_obj, dict) and "value" in price_obj:
                return node
            for value in node.values():
                if isinstance(value, (dict, list)):
                    found = _find_quote(value, depth + 1)
                    if found:
                        return found
            return None

        quote_node = _find_quote(data)
        if not quote_node:
            return None

        def _num(field: str) -> str | None:
            obj = quote_node.get(field)
            if isinstance(obj, dict):
                val = obj.get("value")
                if val is not None:
                    return str(val)
                for candidate in ("raw", "fmt"):
                    if candidate in obj and obj[candidate] is not None:
                        return str(obj[candidate])
            return None

        result: dict[str, str] = {}
        for field in _ESCAPED_QUOTE_FIELDS:
            val = _num(field)
            if val is not None:
                # Values embedded in the page are HTML-escaped; decode them
                # individually instead of unescaping the whole JSON document
                # (which corrupts valid JSON strings).
                result[field] = html_mod.unescape(val)
        if "price" in result:
            return result
        return None
    except Exception as exc:
        logger.warning("[Yahoo JP Scraper] Failed extracting __NEXT_DATA__ quotes: %s", exc)
        return None


def is_jp_market_open(now: datetime | None = None) -> bool:
    """Check if Tokyo Stock Exchange (TSE) is open (weekday + session hours)."""
    if now is None:
        now = datetime.now(JST)
    elif now.tzinfo is not None:
        now = now.astimezone(JST)
    if now.weekday() >= 5:
        return False
    try:
        from utils.market_utils import is_jp_market_holiday

        if is_jp_market_holiday(now.date()):
            return False
    except Exception:  # nosec B110
        pass
    t = now.time()
    return (JP_MORNING_START <= t < JP_MORNING_END) or (JP_AFTERNOON_START <= t < JP_AFTERNOON_END)
