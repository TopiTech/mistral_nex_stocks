# services/realtime/scrapers.py
"""Scrapers for Yahoo! Finance Japan, SBI Securities, Nikkei225JP, and Minkabu."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from typing import Any, ClassVar

from services.nikkei225jp_parser import (
    NIKKEI225JP_ADR_ALL_URL,
    NIKKEI225JP_ADR_URL,
    NIKKEI225JP_BASE_URL,
    NIKKEI225JP_INDEX_BTM_URL,
    NIKKEI225JP_INDEX_MAP,
    NIKKEI225JP_INDEX_MID_URL,
    NIKKEI225JP_INDEX_NDY_URL,
    extract_direct_adr_parts,
    parse_adr_all_js,
    parse_ajax_index_js,
    parse_ndy_min_js,
)
from services.realtime.utils import (
    _ESCAPED_QUOTE_RES,
    _PTS_TRADING_FLAG_RE,
    _PTS_TRADING_FLAG_UNESCAPED_RE,
    SCRAPER_BLOCK_STATUS_CODES,
    TickerPayload,
    _create_cffi_session,
    _extract_next_data_quotes,
    _extract_pts_fields,
    _extract_pts_price_data,
    _get_facade_attr,
    _interruptible_sleep,
    _is_scraper_blocked,
    _is_yf_rate_limited,
    _mark_scraper_blocked_from_status,
    _parse_quote_number,
    _scraper_market_state,
    extract_minkabu_price,
)
from utils.http_utils import bounded_session_get, close_response_quietly, decode_http_response_text
from utils.normalization import is_bool_like, is_jp_stock_code
from utils.threading import DaemonThreadPoolExecutor

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None  # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)


def _get_logger() -> Any:
    return _get_facade_attr("logger", logger)


def _get_or_create_weak_session(
    thread_local: threading.local,
    sessions_lock: threading.Lock,
    all_sessions: weakref.WeakSet[Any],
    epoch_ref: list[int] | None = None,
) -> Any:
    """Return a tracked thread-local HTTP session, safely handling non-weakref doubles."""
    session = getattr(thread_local, "session", None)
    local_epoch = getattr(thread_local, "session_epoch", None)
    with sessions_lock:
        current_epoch = epoch_ref[0] if epoch_ref is not None else 0
        if session is not None:
            if epoch_ref is not None and local_epoch is not None and local_epoch != current_epoch:
                still_active = False
            else:
                try:
                    still_active = session in all_sessions
                except TypeError:
                    still_active = (
                        True
                        if epoch_ref is None or local_epoch is None
                        else local_epoch == current_epoch
                    )
            if not still_active:
                session = None
                thread_local.session = None
                thread_local.session_epoch = None
        start_epoch = current_epoch
    if session is None:
        new_session = _create_cffi_session()
        with sessions_lock:
            current_epoch = epoch_ref[0] if epoch_ref is not None else 0
            if epoch_ref is not None and current_epoch != start_epoch:
                try:
                    new_session.close()
                except Exception as exc:
                    _get_logger().debug(
                        "Closed stale in-flight scraper session after close(): %s", exc
                    )
                return None
            session = new_session
            thread_local.session = session
            thread_local.session_epoch = current_epoch
            try:
                all_sessions.add(session)
            except TypeError:
                pass
    return session


def _is_session_closed_error(exc: Exception) -> bool:
    name_low = type(exc).__name__.lower()
    if "sessionclosed" in name_low:
        return True
    msg_low = str(exc).lower()
    return "sessionclosed" in msg_low or "session is closed" in msg_low


class _BaseFallbackScraper:
    """Shared failure-tracking / cooldown / session plumbing for fallback scrapers."""

    STRUCTURE_CHANGE_THRESHOLD = 3
    FALLBACK_COOLDOWN_SECONDS = 60.0
    RECOVERY_COOLDOWN_SECONDS = 600.0
    _SCRAPER_LABEL = "Fallback"

    def __init__(self) -> None:
        self._thread_local = threading.local()
        self._sessions_lock = threading.Lock()
        self._all_sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._session_epoch_ref: list[int] = [0]
        self.lock = threading.Lock()
        self._consecutive_failures: dict[str, int] = {}
        self._structure_change_reported: set[str] = set()
        self._structure_change_reported_time: dict[str, float] = {}
        self._last_failure_time: dict[str, float] = {}

    def remove_symbol(self, symbol: str) -> None:
        """Purge tracking state for an unregistered symbol."""
        with self.lock:
            for k in (symbol, f"{symbol}:regular", f"{symbol}:pts"):
                self._consecutive_failures.pop(k, None)
                self._structure_change_reported.discard(k)
                self._structure_change_reported_time.pop(k, None)
                self._last_failure_time.pop(k, None)

    def _get_session(self) -> Any:
        """Return a thread-local curl_cffi/requests session."""
        return _get_or_create_weak_session(
            self._thread_local,
            self._sessions_lock,
            self._all_sessions,
            self._session_epoch_ref,
        )

    @property
    def session(self) -> Any:
        return self._get_session()

    def close(self) -> None:
        """Close all allocated HTTP sessions."""
        with self._sessions_lock:
            self._session_epoch_ref[0] += 1
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception as exc:
                logger.debug("Failed closing fallback scraper session: %s", exc)
        self._thread_local.session = None
        self._thread_local.session_epoch = None

    def _is_in_cooldown(self, symbol: str, kind: str = "regular") -> bool:
        """True while this symbol/kind is in the fallback cooldown window."""
        with self.lock:
            ts = self._last_failure_time.get(f"{symbol}:{kind}")
            return ts is not None and (time.time() - ts) < self.FALLBACK_COOLDOWN_SECONDS

    def _record_fetch_failure(self, symbol: str, kind: str = "regular") -> None:
        key = f"{symbol}:{kind}"
        now = time.time()
        with self.lock:
            self._last_failure_time[key] = now
            last_rep = self._structure_change_reported_time.get(key, 0.0)
            if (
                key in self._structure_change_reported
                and (now - last_rep) > self.RECOVERY_COOLDOWN_SECONDS
            ):
                self._consecutive_failures.pop(key, None)
                self._structure_change_reported.discard(key)
                self._structure_change_reported_time.pop(key, None)

            count = self._consecutive_failures.get(key, 0) + 1
            self._consecutive_failures[key] = count
            if (
                count >= self.STRUCTURE_CHANGE_THRESHOLD
                and key not in self._structure_change_reported
            ):
                self._structure_change_reported.add(key)
                self._structure_change_reported_time[key] = now
                logger.info(
                    "[%s Scraper] %d consecutive %s failures for %s: the page structure "
                    "may have changed or the symbol may be invalid. Fallback paused "
                    "for %.0fs.",
                    self._SCRAPER_LABEL,
                    count,
                    kind,
                    symbol,
                    self.FALLBACK_COOLDOWN_SECONDS,
                )

    def _record_fetch_success(self, symbol: str, kind: str = "regular") -> None:
        key = f"{symbol}:{kind}"
        with self.lock:
            self._consecutive_failures.pop(key, None)
            self._structure_change_reported.discard(key)
            self._structure_change_reported_time.pop(key, None)
            self._last_failure_time.pop(key, None)


class SBISecuritiesScraper(_BaseFallbackScraper):
    """SBI Securities (sbisec.co.jp) quote scraper — fallback for Yahoo JP."""

    BASE_URL = "https://www.sbisec.co.jp/ETGate/"
    DETAIL_PARAMS: ClassVar[dict[str, str]] = {
        "_ControlID": "WPLETmgR001Control",
        "_PageID": "WPLETmgR001Dtll",
        "_DataStoreID": "DSWPLETmgR001Control",
        "_ActionID": "_Control",
    }
    _SCRAPER_LABEL = "SBI"

    def _fetch_page(self, symbol: str) -> str | None:
        """Return the decoded stock detail HTML for *symbol*, or None."""
        if _is_scraper_blocked():
            return None
        code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(code):
            return None
        params = {**self.DETAIL_PARAMS, "sIssue": code, "getFlg": "on"}
        call_epoch = self._session_epoch_ref[0]
        resp: Any = None
        try:
            sess = self._get_session()
            if sess is None or self._session_epoch_ref[0] != call_epoch:
                return None
            resp = bounded_session_get(sess, self.BASE_URL, params=params, timeout=6.0)
            _mark_scraper_blocked_from_status(
                resp.status_code, propagate_to_yfinance=False, response=resp
            )
            if resp.status_code != 200:
                logger.debug("[SBI Scraper] Non-200 response (%s) for %s", resp.status_code, symbol)
                return None
            html = resp.content.decode("cp932", errors="replace")
            if "現在値" not in html:
                logger.debug("[SBI Scraper] Page for %s lacks quote markers (blocked?)", symbol)
                return None
            return html
        except Exception as exc:
            if _is_session_closed_error(exc) or self._session_epoch_ref[0] != call_epoch:
                logger.debug("[SBI Scraper] Fetch aborted due to session close for %s: %s", symbol, exc)
                return None
            logger.info("[SBI Scraper] Failed fetch for %s: %s", symbol, exc)
            return None
        finally:
            close_response_quietly(resp)

    @staticmethod
    def _number_after_label(html: str, label: str, signed: bool = False) -> float | None:
        """Extract the first number after *label* within a 400-char window."""
        if not html:
            return None
        try:
            idx = html.find(label)
            if idx < 0:
                return None
            window = re.sub(r"<[^>]+>", " ", html[idx : idx + 400])
            window = window.replace("\u2212", "-").replace("\uff0d", "-")
            if signed:
                # M15 (2026-11-07 review): Japanese quotes on SBI render a
                # negative day-change with the ▲/▼ marks, which `[+-]` cannot
                # consume — the regex then matched the magnitude (or the next
                # number, e.g. the percentage), silently flipping the sign of
                # the displayed change. Normalize the marks (mirroring the
                # Kabutan parser in this same file) and merge a sign followed
                # by whitespace so "▲ 9.6" parses as -9.6, not +9.6.
                window = window.replace("▲", "-").replace("▼", "-")
                window = re.sub(r"([+-])\s+(?=[0-9])", r"\1", window)
            pattern = r"([+-]?[0-9][0-9,]*\.?[0-9]*)" if signed else r"([0-9][0-9,]*\.?[0-9]*)"
            m = re.search(pattern, window)
            if not m:
                return None
            num = _parse_quote_number(m.group(1))
            return num if math.isfinite(num) else None
        except Exception as exc:
            logger.warning("[SBI Scraper] Failed extracting number after label %s: %s", label, exc)
            return None

    def fetch_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch the regular session quote for *symbol* from SBI."""
        if self._is_in_cooldown(symbol):
            return None
        html = self._fetch_page(symbol)
        if html is None:
            if not _is_scraper_blocked():
                self._record_fetch_failure(symbol)
            return None
        price = self._number_after_label(html, "現在値")
        if price is None or price <= 0:
            self._record_fetch_failure(symbol)
            return None
        raw_change = self._number_after_label(html, "前日比", signed=True)
        change = raw_change if raw_change is not None else 0.0
        prev_close = price - change
        change_percent = (
            round((change / prev_close) * 100.0, 2)
            if raw_change is not None and prev_close > 0
            else 0.0
        )
        payload: TickerPayload = {
            "symbol": symbol,
            "price": price,
            "change": change,
            "change_percent": change_percent,
            "source": "sbi",
            "updated_at": time.time(),
        }
        logger.debug("[SBI Scraper] Quote for %s: price=%.2f", symbol, price)
        self._record_fetch_success(symbol)
        return payload

    def fetch_pts_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch the PTS (after-hours) quote for *symbol* from SBI."""
        if self._is_in_cooldown(symbol, kind="pts"):
            return None
        call_epoch = self._session_epoch_ref[0]
        html = self._fetch_page(symbol)
        if html is None:
            if self._session_epoch_ref[0] == call_epoch and not _is_scraper_blocked():
                self._record_fetch_failure(symbol, kind="pts")
            return None
        cleaned_html = re.sub(
            r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>",
            " ",
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        anchor_base = cleaned_html.find("現在値")
        search_slice = cleaned_html[anchor_base:] if anchor_base >= 0 else cleaned_html
        pts_match = re.search(
            r"(?:PTS(?:現在値|株価|価格|取引値)?\s*(?:</|[:：\s])|class=[\"'][^\"']*pts[-_]?(?:price|val|kabuka)[^\"']*[\"'])",
            search_slice,
            flags=re.IGNORECASE,
        )
        if not pts_match:
            self._record_fetch_failure(symbol, kind="pts")
            return None
        if pts_match.group(0).lower().startswith("class="):
            gt = search_slice.find(">", pts_match.end())
            idx = gt + 1 if gt >= 0 else pts_match.end()
        else:
            idx = pts_match.start()
        raw_window = re.sub(r"<[^>]+>", " ", search_slice[idx : idx + 600])
        time_match = re.search(r"\b(\d{1,2}:\d{2})\b", raw_window)
        pts_time = time_match.group(1) if time_match else ""
        # Strip calendar dates and clock times BEFORE price extraction so
        # layouts like "PTS 2026/12/13 17:05 2,500" never adopt year/month/hour
        # digits as the stock price.
        window = re.sub(r"\d{4}[/-年]\d{1,2}[/-月]\d{1,2}日?", " ", raw_window)
        window = re.sub(r"\b\d{1,2}/\d{1,2}\b", " ", window)
        window = re.sub(r"\d{1,2}:\d{2}(?::\d{2})?", " ", window)
        price = self._number_after_label(window, "PTS")
        if price is None or price <= 0:
            # Fallback: first bare number in the (time-stripped) window.
            m = re.search(r"([0-9][0-9,]*\.?[0-9]*)", window)
            if m:
                price = _parse_quote_number(m.group(1))
        if price is None or price <= 0:
            self._record_fetch_failure(symbol, kind="pts")
            return None
        payload: TickerPayload = {
            "symbol": symbol,
            "price": price,
            "change": 0.0,
            "change_percent": 0.0,
            "source": "sbi_pts",
            "pts": True,
            "pts_trading": False,
            "pts_time": pts_time,
            "updated_at": time.time(),
        }
        logger.debug("[SBI Scraper] PTS quote for %s: price=%.2f", symbol, price)
        self._record_fetch_success(symbol, kind="pts")
        return payload


class Nikkei225JPScraper(_BaseFallbackScraper):
    """Nikkei225JP (nikkei225jp.com) scraper — fallback provider for JP stocks, ADRs, PTS & indices."""

    BASE_URL = NIKKEI225JP_BASE_URL
    ADR_URL = NIKKEI225JP_ADR_URL
    ADR_ALL_URL = NIKKEI225JP_ADR_ALL_URL
    INDEX_MID_URL = NIKKEI225JP_INDEX_MID_URL
    INDEX_BTM_URL = NIKKEI225JP_INDEX_BTM_URL
    INDEX_NDY_URL = NIKKEI225JP_INDEX_NDY_URL
    _SCRAPER_LABEL = "Nikkei225JP"

    INDEX_MAP: ClassVar[dict[str, int]] = NIKKEI225JP_INDEX_MAP

    def __init__(self) -> None:
        super().__init__()
        self._adr_cache: dict[str, list[str]] = {}
        self._adr_cache_time: float = 0.0
        self._index_cache: dict[int, list[str]] = {}
        self._index_cache_time: float = 0.0
        self._index_cache_times: dict[int, float] = {}
        self._cache_lock = threading.Lock()
        self._adr_refresh_lock = threading.Lock()
        self._index_refresh_lock = threading.Lock()

    _MAX_STALE_ON_ERROR_SEC = 300.0

    def _stale_adr_cache_on_error(self, max_age: float) -> dict[str, list[str]]:
        if max_age <= 0:
            return {}
        with self._cache_lock:
            if (
                self._adr_cache
                and (time.time() - self._adr_cache_time) <= self._MAX_STALE_ON_ERROR_SEC
            ):
                return self._adr_cache
        return {}

    def _stale_index_cache_on_error(self, max_age: float) -> dict[int, list[str]]:
        if max_age <= 0:
            return {}
        now = time.time()
        with self._cache_lock:
            if not self._index_cache:
                return {}
            if self._index_cache_times:
                fresh = {
                    code: row
                    for code, row in self._index_cache.items()
                    if (now - self._index_cache_times.get(code, self._index_cache_time))
                    <= self._MAX_STALE_ON_ERROR_SEC
                }
                return fresh
            if (now - self._index_cache_time) <= self._MAX_STALE_ON_ERROR_SEC:
                return self._index_cache
        return {}

    def _refresh_adr_cache(self, max_age: float = 10.0) -> dict[str, list[str]]:
        now = time.time()
        with self._cache_lock:
            if self._adr_cache and (now - self._adr_cache_time) < max_age:
                return self._adr_cache

        if _is_scraper_blocked():
            return self._stale_adr_cache_on_error(max_age)

        with getattr(self, "_adr_refresh_lock", self._cache_lock):
            now = time.time()
            with self._cache_lock:
                if self._adr_cache and (now - self._adr_cache_time) < max_age:
                    return self._adr_cache

            call_epoch = self._session_epoch_ref[0]
            resp: Any = None
            refreshed = False
            try:
                sess = self._get_session()
                if sess is None or self._session_epoch_ref[0] != call_epoch:
                    return self._stale_adr_cache_on_error(max_age)
                resp = bounded_session_get(sess, self.ADR_ALL_URL, timeout=6.0)
                _mark_scraper_blocked_from_status(
                    resp.status_code, propagate_to_yfinance=False, response=resp
                )
                if resp.status_code == 200:
                    text = resp.content.decode("utf-8", errors="replace")
                    cache = parse_adr_all_js(text)
                    if cache:
                        with self._cache_lock:
                            self._adr_cache = cache
                            self._adr_cache_time = time.time()
                        refreshed = True
            except Exception as exc:
                logger.debug("[Nikkei225JP Scraper] Failed to fetch _adr_all.js: %s", exc)
            finally:
                close_response_quietly(resp)

            if refreshed:
                with self._cache_lock:
                    return self._adr_cache
            return self._stale_adr_cache_on_error(max_age)

    def _refresh_index_cache(self, max_age: float = 10.0) -> dict[int, list[str]]:
        now = time.time()
        with self._cache_lock:
            if self._index_cache and (now - self._index_cache_time) < max_age:
                return self._index_cache

        if _is_scraper_blocked():
            return self._stale_index_cache_on_error(max_age)

        with getattr(self, "_index_refresh_lock", self._cache_lock):
            now = time.time()
            with self._cache_lock:
                if self._index_cache and (now - self._index_cache_time) < max_age:
                    return self._index_cache

            cache: dict[int, list[str]] = {}
            call_epoch = self._session_epoch_ref[0]
            session = self._get_session()
            if session is None or self._session_epoch_ref[0] != call_epoch:
                return self._stale_index_cache_on_error(max_age)
            blocked_during_refresh = False
            partial_failure = False
            for url in (self.INDEX_MID_URL, self.INDEX_BTM_URL):
                resp: Any = None
                try:
                    # P-11: bounded read like every sibling fetch; a bare
                    # session.get would buffer an unbounded response body.
                    resp = bounded_session_get(session, url, timeout=6.0)
                    _mark_scraper_blocked_from_status(
                        resp.status_code, propagate_to_yfinance=False, response=resp
                    )
                    if resp.status_code in SCRAPER_BLOCK_STATUS_CODES:
                        blocked_during_refresh = True
                        partial_failure = True
                        break
                    if resp.status_code == 200:
                        text = resp.content.decode("utf-8", errors="replace")
                        parse_ajax_index_js(text, cache)
                    else:
                        partial_failure = True
                except Exception as exc:
                    partial_failure = True
                    logger.debug(
                        "[Nikkei225JP Scraper] Failed to fetch index url %s: %s", url, exc
                    )
                finally:
                    close_response_quietly(resp)

            if not blocked_during_refresh and not _is_scraper_blocked():
                resp_ndy: Any = None
                try:
                    resp_ndy = bounded_session_get(session, self.INDEX_NDY_URL, timeout=6.0)
                    _mark_scraper_blocked_from_status(
                        resp_ndy.status_code, propagate_to_yfinance=False, response=resp_ndy
                    )
                    if resp_ndy.status_code == 200:
                        text = resp_ndy.content.decode("utf-8", errors="replace")
                        parse_ndy_min_js(text, cache)
                    else:
                        partial_failure = True
                except Exception as exc:
                    partial_failure = True
                    logger.debug("[Nikkei225JP Scraper] Failed to fetch NDY min: %s", exc)
                finally:
                    close_response_quietly(resp_ndy)

            if cache:
                now_ts = time.time()
                with self._cache_lock:
                    if partial_failure and self._index_cache:
                        merged: dict[int, list[str]] = {}
                        merged_times: dict[int, float] = {}
                        for code, row in self._index_cache.items():
                            item_ts = self._index_cache_times.get(code, self._index_cache_time)
                            if (now_ts - item_ts) <= self._MAX_STALE_ON_ERROR_SEC:
                                merged[code] = row
                                merged_times[code] = item_ts
                        for code, row in cache.items():
                            merged[code] = row
                            merged_times[code] = now_ts
                        self._index_cache = merged
                        self._index_cache_times = merged_times
                    else:
                        self._index_cache = cache
                        self._index_cache_times = {code: now_ts for code in cache}
                    self._index_cache_time = now_ts
                    return self._index_cache

            return self._stale_index_cache_on_error(max_age)

    def fetch_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch regular session stock quote or index quote for *symbol* from nikkei225jp."""
        if self._is_in_cooldown(symbol):
            return None
        if _is_scraper_blocked():
            return None

        sym_upper = symbol.upper()
        if sym_upper.startswith("^") or "=" in sym_upper or sym_upper in self.INDEX_MAP:
            return self.fetch_index_quote(symbol)

        clean_code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        adr_cache = self._refresh_adr_cache()
        parts = adr_cache.get(clean_code)

        if not parts:
            call_epoch = self._session_epoch_ref[0]
            resp: Any = None
            try:
                sess = self._get_session()
                if sess is None or self._session_epoch_ref[0] != call_epoch:
                    return None
                resp = bounded_session_get(sess, self.ADR_URL, params={"a": clean_code}, timeout=6.0)
                _mark_scraper_blocked_from_status(
                    resp.status_code, propagate_to_yfinance=False, response=resp
                )
                body_html = decode_http_response_text(resp)
                if (
                    resp.status_code == 200
                    and f'var sno="{clean_code.lower()}"' in body_html.lower()
                ):
                    parts = extract_direct_adr_parts(body_html)
                    if not parts:
                        parts = self._refresh_adr_cache(max_age=0.0).get(clean_code)
            except Exception as exc:
                if _is_session_closed_error(exc) or self._session_epoch_ref[0] != call_epoch:
                    return None
                logger.debug(
                    "[Nikkei225JP Scraper] Direct adr.php fetch failed for %s: %s", symbol, exc
                )
            finally:
                close_response_quietly(resp)

        if not parts or len(parts) < 11:
            if not _is_scraper_blocked():
                self._record_fetch_failure(symbol)
            return None

        price = _parse_quote_number(parts[8])
        if not math.isfinite(price) or price <= 0:
            self._record_fetch_failure(symbol)
            return None

        change = _parse_quote_number(parts[9])
        if not math.isfinite(change):
            change = 0.0
        change_pct = _parse_quote_number(parts[10])
        if not math.isfinite(change_pct):
            change_pct = 0.0

        payload: TickerPayload = {
            "symbol": symbol,
            "price": price,
            "change": change,
            "change_percent": change_pct,
            "source": "nikkei225jp_adr",
            "updated_at": time.time(),
        }
        logger.debug("[Nikkei225JP Scraper] Quote for %s: price=%.2f", symbol, price)
        self._record_fetch_success(symbol)
        return payload

    def fetch_pts_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch PTS (after-hours) quote for *symbol* from nikkei225jp."""
        if self._is_in_cooldown(symbol, kind="pts"):
            return None
        if _is_scraper_blocked():
            return None

        clean_code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        adr_cache = self._refresh_adr_cache()
        parts = adr_cache.get(clean_code)
        if not parts or len(parts) < 21:
            self._record_fetch_failure(symbol, kind="pts")
            return None

        pts_price = _parse_quote_number(parts[20])
        if not math.isfinite(pts_price) or pts_price <= 0:
            self._record_fetch_failure(symbol, kind="pts")
            return None

        pts_vol = 0
        if len(parts) > 21:
            parsed_vol = _parse_quote_number(parts[21])
            if math.isfinite(parsed_vol) and parsed_vol > 0:
                pts_vol = int(parsed_vol)

        pts_time = parts[19] if len(parts) > 19 else ""
        tokyo_price = _parse_quote_number(parts[8]) if len(parts) > 8 else 0.0
        pts_change = (
            round(pts_price - tokyo_price, 2) if (math.isfinite(tokyo_price) and tokyo_price > 0) else 0.0
        )
        pts_change_pct = (
            round((pts_change / tokyo_price * 100.0), 2)
            if (math.isfinite(tokyo_price) and tokyo_price > 0)
            else 0.0
        )

        payload: TickerPayload = {
            "symbol": symbol,
            "price": pts_price,
            "change": pts_change,
            "change_percent": pts_change_pct,
            "volume": pts_vol,
            "source": "nikkei225jp_pts",
            "pts": True,
            "pts_trading": False,
            "pts_time": pts_time,
            "updated_at": time.time(),
        }
        logger.debug("[Nikkei225JP Scraper] PTS quote for %s: price=%.2f", symbol, pts_price)
        self._record_fetch_success(symbol, kind="pts")
        return payload

    def fetch_index_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch index or FX quote for *symbol* from nikkei225jp."""
        code = self.INDEX_MAP.get(symbol.upper())
        if not code:
            return None

        idx_cache = self._refresh_index_cache()
        parts = idx_cache.get(code)
        if not parts or len(parts) < 3:
            self._record_fetch_failure(symbol)
            return None

        price = _parse_quote_number(parts[0])
        if not math.isfinite(price) or price <= 0:
            self._record_fetch_failure(symbol)
            return None

        change = _parse_quote_number(parts[1]) if len(parts) > 1 else 0.0
        if not math.isfinite(change):
            change = 0.0
        change_pct = _parse_quote_number(parts[2]) if len(parts) > 2 else 0.0
        if not math.isfinite(change_pct):
            change_pct = 0.0

        payload: TickerPayload = {
            "symbol": symbol,
            "price": price,
            "change": change,
            "change_percent": change_pct,
            "source": "nikkei225jp",
            "updated_at": time.time(),
        }
        logger.debug("[Nikkei225JP Scraper] Index quote for %s: price=%.2f", symbol, price)
        self._record_fetch_success(symbol)
        return payload


class MinkabuScraper(_BaseFallbackScraper):
    """Minkabu (minkabu.jp) stock scraper — lowest-tier fallback provider for JP stocks & PTS."""

    BASE_URL = "https://minkabu.jp/stock/"
    _SCRAPER_LABEL = "Minkabu"

    def _scrape_minkabu_quote(self, symbol: str, kind: str = "regular") -> TickerPayload | None:
        if self._is_in_cooldown(symbol, kind=kind):
            return None
        if _is_scraper_blocked():
            return None
        code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(code):
            return None
        url = f"{self.BASE_URL}{code}"
        call_epoch = self._session_epoch_ref[0]
        resp: Any = None
        try:
            sess = self._get_session()
            if sess is None or self._session_epoch_ref[0] != call_epoch:
                return None
            resp = bounded_session_get(sess, url, timeout=5.0)
            _mark_scraper_blocked_from_status(
                resp.status_code, propagate_to_yfinance=False, response=resp
            )
            if resp.status_code == 200:
                try:
                    html = decode_http_response_text(resp)
                except Exception as exc:
                    logger.warning("[Minkabu Scraper] Failed reading HTML for %s: %s", symbol, exc)
                    html = ""
                if html:
                    # SVC-17: shared label-anchored extractor — the bare
                    # "...円" fallback matched unrelated figures (手数料290円)
                    # and streamed them as live quotes.
                    price = extract_minkabu_price(html)
                    if price is not None:
                        payload: TickerPayload = {
                            "symbol": symbol,
                            "price": price,
                            "change": 0.0,
                            "change_percent": 0.0,
                            "source": "minkabu",
                            "updated_at": time.time(),
                        }
                        logger.debug("[Minkabu Scraper] Quote for %s: price=%.2f", symbol, price)
                        self._record_fetch_success(symbol, kind=kind)
                        return payload
            if not _is_scraper_blocked():
                self._record_fetch_failure(symbol, kind=kind)
        except Exception as exc:
            if _is_session_closed_error(exc) or self._session_epoch_ref[0] != call_epoch:
                return None
            logger.warning("[Minkabu Scraper] Failed fetch for %s: %s", symbol, exc)
            if not _is_scraper_blocked():
                self._record_fetch_failure(symbol, kind=kind)
        finally:
            close_response_quietly(resp)
        return None

    def fetch_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch the regular session quote for *symbol* from Minkabu."""
        return self._scrape_minkabu_quote(symbol, kind="regular")

    def fetch_pts_quote(self, symbol: str) -> TickerPayload | None:
        """Fetch the PTS quote for *symbol* from Minkabu.

        SVC-18: ``fetch_quote`` scrapes the regular-session page
        (``minkabu.jp/stock/{code}``), so the price it returns is the daytime
        price, not a live after-hours print. The payload is still used as the
        lowest-tier PTS fallback, but it is explicitly marked
        ``pts_price_source="regular_session"`` so consumers can grey it out
        instead of presenting stale regular-session data as live PTS.
        """
        if self._is_in_cooldown(symbol, kind="pts"):
            return None
        if getattr(self.fetch_quote, "__func__", None) is _ORIG_MINKABU_FETCH_QUOTE:
            payload = self._scrape_minkabu_quote(symbol, kind="pts")
            if payload:
                payload["source"] = "minkabu_pts"
                payload["pts"] = True
                payload["pts_trading"] = False
                payload["pts_time"] = ""
                payload["pts_price_source"] = "regular_session"
                return payload
            return None
        payload = self.fetch_quote(symbol)
        if payload:
            payload["source"] = "minkabu_pts"
            payload["pts"] = True
            payload["pts_trading"] = False
            payload["pts_time"] = ""
            payload["pts_price_source"] = "regular_session"
            self._record_fetch_success(symbol, kind="pts")
            return payload
        self._record_fetch_failure(symbol, kind="pts")
        return None


_ORIG_MINKABU_FETCH_QUOTE = MinkabuScraper.fetch_quote


class YahooJPRealtimeScraper:
    """High-frequency scraper for Yahoo! Finance Japan with Smart Polling."""

    BASE_URL = "https://finance.yahoo.co.jp/quote/"
    USER_AGENTS = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15",
    )
    STRUCTURE_CHANGE_THRESHOLD = 5
    PAUSE_COOLDOWN_INITIAL = 15.0
    PAUSE_COOLDOWN_MAX = 120.0
    RECOVERY_COOLDOWN_SECONDS = 120.0
    POLL_INTERVAL_OPEN = 1.0
    POLL_INTERVAL_CLOSED = 15.0
    IDLE_POLL_EXTENSION = 2.0
    STOP_JOIN_TIMEOUT_SEC = 1.0

    def __init__(
        self,
        symbols: list[str] | None = None,
        on_update_callback: Callable[[TickerPayload], None] | None = None,
        fallback_provider: Any | None = None,
    ) -> None:
        self.symbols: set[str] = set(symbols or [])
        self.on_update_callback = on_update_callback
        self.fallback_provider = fallback_provider
        self.secondary_fallback_provider: Any | None = None
        self.tertiary_fallback_provider: Any | None = None
        self.fallback_providers: list[Any] = []
        self.running = False
        self.thread: threading.Thread | None = None
        self._epoch = 0
        self._thread_local = threading.local()
        self._lifecycle_lock = threading.Lock()
        self._sessions_lock = threading.Lock()
        self._all_sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._session_epoch_ref: list[int] = [0]
        self.lock = threading.Lock()
        self._consecutive_failures: dict[tuple[str, str], int] = {}
        self._structure_change_reported: set[tuple[str, str]] = set()
        self._structure_change_reported_time: dict[tuple[str, str], float] = {}
        self._pause_until: dict[tuple[str, str], float] = {}
        self._last_cycle_updates = 1
        self._last_dispatch_price: dict[str, float] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._symbol_tokens: dict[str, object] = {}
        self._subscriptions_managed = bool(self.symbols)

    def _all_fallback_providers(self) -> list[Any]:
        """Return list of active fallback providers in priority order."""
        providers: list[Any] = []
        if self.fallback_provider is not None:
            providers.append(self.fallback_provider)
        if self.secondary_fallback_provider is not None:
            providers.append(self.secondary_fallback_provider)
        if self.tertiary_fallback_provider is not None:
            providers.append(self.tertiary_fallback_provider)
        for p in self.fallback_providers:
            if p is not None and p not in providers:
                providers.append(p)
        return providers

    def add_symbol(self, symbol: str) -> object:
        """Register *symbol* and return its current subscription token."""
        alias = symbol[:-2] if symbol.endswith((".T", ".t")) else f"{symbol}.T"
        token = object()
        with self.lock:
            self._subscriptions_managed = True
            if symbol in self.symbols or alias in self.symbols:
                existing_key = symbol if symbol in self.symbols else alias
                existing_tok = self._symbol_tokens.get(existing_key)
                if existing_tok is not None:
                    return existing_tok
                self._symbol_tokens[existing_key] = token
                return token
            self.symbols.add(symbol)
            self._symbol_tokens[symbol] = token
        return token

    def remove_symbol(self, symbol: str) -> None:
        """Remove symbol from monitoring set and purge all associated tracking state."""
        alias = symbol[:-2] if symbol.endswith((".T", ".t")) else f"{symbol}.T"
        target_symbols = {symbol, alias}
        with self.lock:
            self._subscriptions_managed = True
            for s in target_symbols:
                self.symbols.discard(s)
                self._symbol_tokens.pop(s, None)
                self._last_dispatch_price.pop(s, None)
                for kind in ("regular", "pts"):
                    key = (s, kind)
                    self._consecutive_failures.pop(key, None)
                    self._structure_change_reported.discard(key)
                    self._structure_change_reported_time.pop(key, None)
                    self._pause_until.pop(key, None)
        for fb in self._all_fallback_providers():
            if hasattr(fb, "remove_symbol"):
                for s in target_symbols:
                    fb.remove_symbol(s)

    def _is_symbol_current(self, symbol: str, token: object | None = None) -> bool:
        """Return whether a fetch belongs to the current symbol registration."""
        with self.lock:
            if symbol in self.symbols:
                return token is None or self._symbol_tokens.get(symbol) is token
            alias = symbol[:-2] if symbol.endswith((".T", ".t")) else f"{symbol}.T"
            if alias in self.symbols:
                return token is None or self._symbol_tokens.get(alias) is token
            return False

    def _is_worker_current_locked(self, epoch: int) -> bool:
        return bool(self.running and self._epoch == epoch)

    def _is_worker_current(self, epoch: int) -> bool:
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is None:
            return self._is_worker_current_locked(epoch)
        with lock:
            return self._is_worker_current_locked(epoch)

    def _get_session(self) -> Any:
        """Return a thread-local curl_cffi/requests session."""
        return _get_or_create_weak_session(
            self._thread_local,
            self._sessions_lock,
            self._all_sessions,
            getattr(self, "_session_epoch_ref", None),
        )

    @property
    def session(self) -> Any:
        return self._get_session()

    def close(self) -> None:
        """Close all allocated HTTP sessions and child fallbacks."""
        with self._sessions_lock:
            epoch_ref = getattr(self, "_session_epoch_ref", None)
            if epoch_ref is not None:
                epoch_ref[0] += 1
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception as exc:
                logger.debug("Failed closing Yahoo JP scraper session: %s", exc)
        self._thread_local.session = None
        self._thread_local.session_epoch = None
        for fb in self._all_fallback_providers():
            if hasattr(fb, "close"):
                fb.close()

    def _record_fetch_failure(self, symbol: str, kind: str = "regular") -> None:
        key = (symbol, kind)
        now = time.time()
        with self.lock:
            last_rep = self._structure_change_reported_time.get(key, 0.0)
            if (
                key in self._structure_change_reported
                and (now - last_rep) > self.RECOVERY_COOLDOWN_SECONDS
            ):
                self._consecutive_failures.pop(key, None)
                self._structure_change_reported.discard(key)
                self._structure_change_reported_time.pop(key, None)

            count = self._consecutive_failures.get(key, 0) + 1
            self._consecutive_failures[key] = count
            if count >= self.STRUCTURE_CHANGE_THRESHOLD:
                if key not in self._structure_change_reported:
                    self._structure_change_reported.add(key)
                    self._structure_change_reported_time[key] = now
                    _get_logger().info(
                        "[Yahoo JP Scraper] %d consecutive %s scrape failures for %s: "
                        "pausing temporarily before automatic retry.",
                        count,
                        kind,
                        symbol,
                    )
                pause_mult = 2 ** min(count - self.STRUCTURE_CHANGE_THRESHOLD, 3)
                pause_duration = min(
                    self.PAUSE_COOLDOWN_INITIAL * pause_mult, self.PAUSE_COOLDOWN_MAX
                )
                self._pause_until[key] = now + pause_duration

    def _record_fetch_success(self, symbol: str, kind: str = "regular") -> None:
        key = (symbol, kind)
        with self.lock:
            self._consecutive_failures.pop(key, None)
            self._structure_change_reported.discard(key)
            self._structure_change_reported_time.pop(key, None)
            self._pause_until.pop(key, None)

    @staticmethod
    def _extract_quote_field(html: str, field: str) -> str | None:
        if not html:
            return None
        try:
            res = _ESCAPED_QUOTE_RES.get(field)
            if res is not None:
                m = res.search(html)
                if m:
                    return m.group(1)
            m = re.search(
                r'"' + re.escape(field) + r'":\s*(?:"([^"]*)"|([^",\s{}]+))',
                html,
            )
            if not m:
                return None
            val = m.group(1) if m.group(1) is not None else m.group(2)
            return val if val else None
        except Exception as exc:
            logger.warning("[Yahoo JP Scraper] Failed extracting quote field %s: %s", field, exc)
            return None

    def _is_startup_ready(self, force_check: bool = False) -> bool:
        try:
            from utils.env_helpers import _is_testing

            if not force_check and _is_testing():
                return True

            from app_state import app_state

            if not hasattr(app_state, "market") or app_state.market is None:
                return True

            if not getattr(app_state.market, "first_sync_attempted", False):
                return False

            first_sync_ts = getattr(app_state.market, "first_sync_completed_at", 0.0)
            return not (first_sync_ts > 0 and (time.time() - first_sync_ts) < 3.0)
        except Exception:
            return True

    def _poll_interval(self) -> float:
        from utils.market_utils import is_market_open

        return self.POLL_INTERVAL_OPEN if is_market_open("jp") else self.POLL_INTERVAL_CLOSED

    def _dispatch_price_changed(self, payload: TickerPayload) -> bool:
        symbol = payload.get("symbol")
        price = payload.get("price")
        if (
            symbol is None
            or is_bool_like(price)
            or not isinstance(price, (int, float))
            or not math.isfinite(price)
        ):
            return False
        price_f = float(price)
        with self.lock:
            prev = self._last_dispatch_price.get(symbol)
            self._last_dispatch_price[symbol] = price_f
        return prev is None or prev != price_f

    @staticmethod
    def _parse_positive_kabuka(raw_text: str) -> float:
        m = re.search(r"(\d[\d,]*(?:\.\d+)*)", raw_text or "")
        if not m:
            return 0.0
        try:
            val = float(m.group(1).replace(",", ""))
        except ValueError:
            return 0.0
        return val if math.isfinite(val) and val > 0 else 0.0

    @staticmethod
    def _parse_kabutan_signed_number(raw_text: str) -> float:
        normalized = (
            (raw_text or "")
            .replace("▲", "-")
            .replace("▼", "-")
            .replace("\u2212", "-")
            .replace("\uff0d", "-")
            .replace("+", "")
            .replace(",", "")
        )
        normalized = re.sub(r"([+-])\s+(?=[0-9])", r"\1", normalized)
        m = re.search(r"([+-]?\d+(?:\.\d+)?)", normalized)
        if not m:
            return 0.0
        try:
            parsed = float(m.group(1))
            return parsed if math.isfinite(parsed) else 0.0
        except ValueError:
            return 0.0

    def _fetch_kabutan_symbol(self, symbol: str) -> TickerPayload | None:
        if _is_scraper_blocked():
            return None
        clean_code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        url = f"https://kabutan.jp/stock/?code={clean_code}"
        call_epoch = self._session_epoch_ref[0]
        resp: Any = None
        try:
            sess = self._get_session()
            if sess is None or self._session_epoch_ref[0] != call_epoch:
                return None
            resp = bounded_session_get(sess, url, timeout=5.0)
            _mark_scraper_blocked_from_status(
                resp.status_code, propagate_to_yfinance=False, response=resp
            )
            if resp.status_code == 200 and BeautifulSoup is not None:
                try:
                    soup = BeautifulSoup(decode_http_response_text(resp), "html.parser")
                    price_el = soup.select_one(".si_i1_2 span.kabuka") or soup.select_one("span.kabuka")
                    if price_el:
                        price = self._parse_positive_kabuka(price_el.text)
                        if price > 0:
                            change = 0.0
                            pct = 0.0
                            dl_el = soup.select_one("dl.si_i1_dl1")
                            if dl_el:
                                dds = dl_el.find_all("dd")
                                if len(dds) >= 1:
                                    change = self._parse_kabutan_signed_number(dds[0].text)
                                if len(dds) >= 2:
                                    pct = self._parse_kabutan_signed_number(dds[1].text)
                            res_payload: TickerPayload = {
                                "symbol": f"{clean_code}.T",
                                "price": price,
                                "change": change,
                                "change_percent": pct,
                                "source": "kabutan",
                                "updated_at": time.time(),
                            }
                            logger.debug(
                                "[Kabutan Scraper] Quote success for %s.T: price=%.2f, change=%.2f, pct=%.2f%%",
                                clean_code,
                                price,
                                change,
                                pct,
                            )
                            self._record_fetch_success(symbol)
                            return res_payload
                except Exception as exc:
                    logger.warning("[Kabutan Scraper] HTML parsing error for %s: %s", symbol, exc)
        except Exception as e:
            if _is_session_closed_error(e) or self._session_epoch_ref[0] != call_epoch:
                return None
            logger.debug("[Kabutan Scraper] Fetch error for %s: %s", symbol, e)
        finally:
            close_response_quietly(resp)
        return None

    def _fetch_kabutan_pts_symbol(self, symbol: str) -> TickerPayload | None:
        if _is_scraper_blocked():
            return None
        clean_code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        url = f"https://kabutan.jp/stock/?code={clean_code}"
        call_epoch = self._session_epoch_ref[0]
        resp: Any = None
        try:
            sess = self._get_session()
            if sess is None or self._session_epoch_ref[0] != call_epoch:
                return None
            resp = bounded_session_get(sess, url, timeout=5.0)
            _mark_scraper_blocked_from_status(
                resp.status_code, propagate_to_yfinance=False, response=resp
            )
            if resp.status_code == 200 and BeautifulSoup is not None:
                try:
                    soup = BeautifulSoup(decode_http_response_text(resp), "html.parser")
                    pts_box = soup.select_one(".si_i1_3")
                    if pts_box:
                        pts_val_el = pts_box.select_one(".kabuka2")
                        if pts_val_el:
                            price = self._parse_positive_kabuka(pts_val_el.text)
                            if price > 0:
                                pts_time_el = pts_box.select_one(".kabuka3")
                                pts_time = pts_time_el.text.strip() if pts_time_el else ""
                                res_payload: TickerPayload = {
                                    "symbol": f"{clean_code}.T",
                                    "price": price,
                                    "change": 0.0,
                                    "change_percent": 0.0,
                                    "source": "kabutan_pts",
                                    "pts": True,
                                    "pts_trading": True,
                                    "pts_time": pts_time,
                                    "updated_at": time.time(),
                                }
                                self._record_fetch_success(symbol, kind="pts")
                                return res_payload
                except Exception as exc:
                    logger.warning("[Kabutan PTS Scraper] HTML parsing error for %s: %s", symbol, exc)
        except Exception as e:
            if _is_session_closed_error(e) or self._session_epoch_ref[0] != call_epoch:
                return None
            logger.debug("[Kabutan PTS Scraper] Fetch error for %s: %s", symbol, e)
        finally:
            close_response_quietly(resp)
        return None

    def fetch_jp_symbol(self, symbol: str) -> TickerPayload | None:
        """Scrape JP quote for a single symbol (Kabutan first, then Yahoo JP)."""
        if _is_scraper_blocked():
            return None
        clean_code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        payload = self._fetch_kabutan_symbol(symbol)
        if payload:
            return payload
        if _is_scraper_blocked():
            return None

        url = f"{self.BASE_URL}{clean_code}.T"
        call_epoch = self._session_epoch_ref[0]
        resp: Any = None
        aborted = False
        try:
            sess = self._get_session()
            if sess is None or self._session_epoch_ref[0] != call_epoch:
                return None
            resp = bounded_session_get(sess, url, timeout=5.0)
            _mark_scraper_blocked_from_status(
                resp.status_code, propagate_to_yfinance=True, response=resp
            )
            if resp.status_code == 200:
                try:
                    html = decode_http_response_text(resp)
                except Exception as exc:
                    logger.warning("[Yahoo JP Scraper] Failed reading HTML for %s: %s", symbol, exc)
                    html = ""
                if html:
                    try:
                        next_data = None
                        price_str = self._extract_quote_field(html, "price")
                        price = _parse_quote_number(price_str) if price_str else 0.0
                        if price <= 0:
                            next_data = _extract_next_data_quotes(html)
                            if next_data:
                                price_str = next_data.get("price")
                                price = _parse_quote_number(price_str) if price_str else 0.0
                                if price > 0:
                                    logger.debug(
                                        "[Yahoo JP Scraper] Quote parsed from __NEXT_DATA__ for %s",
                                        symbol,
                                    )
                        if price > 0:
                            change_str = self._extract_quote_field(html, "priceChange")
                            if change_str is None:
                                if next_data is None:
                                    next_data = _extract_next_data_quotes(html)
                                if next_data:
                                    change_str = next_data.get("priceChange")
                            change = _parse_quote_number(change_str)

                            change_pct_str = self._extract_quote_field(html, "priceChangeRate")
                            if change_pct_str is None:
                                change_pct_str = self._extract_quote_field(html, "priceChangePercent")
                            if change_pct_str is None:
                                if next_data is None:
                                    next_data = _extract_next_data_quotes(html)
                                if next_data:
                                    change_pct_str = (
                                        next_data.get("priceChangeRate")
                                        or next_data.get("priceChangePercent")
                                    )
                            # Volume is strictly sourced from yfinance, not from scrapers
                            res_payload = {
                                "symbol": f"{clean_code}.T",
                                "price": price,
                                "change": change,
                                "change_percent": _parse_quote_number(change_pct_str),
                                "source": "yahoojp",
                                "updated_at": time.time(),
                            }
                            logger.debug(
                                "[Yahoo JP Scraper] Scrape success for %s.T: price=%.2f, change=%.2f (source=yahoojp)",
                                clean_code,
                                price,
                                change,
                            )
                            self._record_fetch_success(symbol)
                            return res_payload
                        else:
                            logger.debug("[Yahoo JP Scraper] No price found on page for %s", symbol)
                    except Exception as exc:
                        logger.warning("[Yahoo JP Scraper] HTML parsing error for %s: %s", symbol, exc)
            else:
                logger.debug(
                    "[Yahoo JP Scraper] Non-200 response (%s) for %s", resp.status_code, symbol
                )
        except Exception as e:
            if _is_session_closed_error(e) or self._session_epoch_ref[0] != call_epoch:
                aborted = True
            else:
                logger.info("[Yahoo JP Scraper] Failed scrape for %s: %s", symbol, e)
        finally:
            close_response_quietly(resp)
        if not aborted and not _is_scraper_blocked():
            self._record_fetch_failure(symbol)
        return None

    def fetch_pts_symbol(self, symbol: str) -> TickerPayload | None:
        """Fetch the PTS (after-hours) quote for a JP symbol (Kabutan first, then Yahoo JP)."""
        if _is_scraper_blocked():
            return None
        clean_code = symbol.replace(".T", "").replace(".t", "").strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        payload = self._fetch_kabutan_pts_symbol(symbol)
        if payload:
            return payload
        if _is_scraper_blocked():
            return None

        url = f"{self.BASE_URL}{clean_code}.T?md=pts"
        call_epoch = self._session_epoch_ref[0]
        resp: Any = None
        aborted = False
        try:
            sess = self._get_session()
            if sess is None or self._session_epoch_ref[0] != call_epoch:
                return None
            resp = bounded_session_get(sess, url, timeout=5.0)
            _mark_scraper_blocked_from_status(
                resp.status_code, propagate_to_yfinance=True, response=resp
            )

            if resp.status_code == 200:
                try:
                    html = decode_http_response_text(resp)
                except Exception as exc:
                    logger.warning("[Yahoo JP Scraper] Failed reading PTS HTML for %s: %s", symbol, exc)
                    html = ""
                if html:
                    try:
                        segment = _extract_pts_price_data(html)
                        if segment:
                            fields = _extract_pts_fields(segment)
                            price = _parse_quote_number(fields.get("price"))
                            if price > 0:
                                flag_match = _PTS_TRADING_FLAG_RE.search(
                                    html
                                ) or _PTS_TRADING_FLAG_UNESCAPED_RE.search(html)
                                payload = {
                                    "symbol": f"{clean_code}.T",
                                    "price": price,
                                    "change": _parse_quote_number(fields.get("changePrice")),
                                    "change_percent": _parse_quote_number(fields.get("changeRate")),
                                    "volume": max(0, int(_parse_quote_number(fields.get("volume")))),
                                    "source": "yahoojp_pts",
                                    "pts": True,
                                    "pts_trading": bool(flag_match and flag_match.group(1) == "true"),
                                    "pts_time": fields.get("priceTime") or "",
                                    "updated_at": time.time(),
                                }
                                logger.debug(
                                    "[Yahoo JP Scraper] PTS quote for %s.T: price=%.2f (source=yahoojp_pts)",
                                    clean_code,
                                    price,
                                )
                                self._record_fetch_success(symbol, kind="pts")
                                return payload
                        else:
                            logger.debug("[Yahoo JP Scraper] No PTS data on page for %s", symbol)
                    except Exception as exc:
                        logger.warning("[Yahoo JP Scraper] PTS HTML parsing error for %s: %s", symbol, exc)
            else:
                logger.debug(
                    "[Yahoo JP Scraper] PTS non-200 response (%s) for %s", resp.status_code, symbol
                )
        except Exception as e:
            if _is_session_closed_error(e) or self._session_epoch_ref[0] != call_epoch:
                aborted = True
            else:
                logger.info("[Yahoo JP Scraper] Failed PTS scrape for %s: %s", symbol, e)
        finally:
            close_response_quietly(resp)
        if not aborted and not _is_scraper_blocked():
            self._record_fetch_failure(symbol, kind="pts")
        return None

    def _fetch_regular_with_fallback(
        self, symbol: str, *, use_primary: bool = True
    ) -> TickerPayload | None:
        """Fetch a regular quote: Yahoo JP first, then fallback providers.

        ``use_primary=False`` skips only the Yahoo JP primary (its per-symbol
        structure-change pause) and still runs the fallback chain. A pause must
        never remove the symbol from polling: that silently disabled every
        fallback source as well.
        """
        # Bound total fallback chain time (matching _fetch_pts_with_fallback) so
        # slow upstream providers cannot exhaust scraper or _bg_executor pools.
        deadline = time.monotonic() + 12.0
        try:
            payload = self.fetch_jp_symbol(symbol) if use_primary else None
        except Exception as exc:
            logger.warning("[Yahoo JP Scraper] fetch_jp_symbol raised for %s: %s", symbol, exc)
            payload = None
        if not payload:
            for idx, fb in enumerate(self._all_fallback_providers()):
                if (use_primary or idx > 0) and (deadline - time.monotonic()) <= 1.0:
                    logger.debug(
                        "[Yahoo JP Scraper] Fallback budget exhausted for %s; stopping chain",
                        symbol,
                    )
                    break
                try:
                    payload = fb.fetch_quote(symbol)
                    if payload:
                        lbl = getattr(fb, "_SCRAPER_LABEL", type(fb).__name__)
                        logger.debug(
                            "[Yahoo JP Scraper] Fallback provider (%s) quote for %s", lbl, symbol
                        )
                        break
                except Exception as exc:
                    lbl = getattr(fb, "_SCRAPER_LABEL", type(fb).__name__)
                    logger.warning("Fallback %s failed for %s: %s", lbl, symbol, exc)
        return payload

    def _active_symbols(self, symbols: Iterable[str], kind: str = "regular") -> list[str]:
        """Filter out symbols currently paused after a structure-change streak."""
        now_ts = time.time()
        with self.lock:
            return [sym for sym in symbols if self._pause_until.get((sym, kind), 0.0) <= now_ts]

    def _worker_loop(self, my_epoch: int | None = None) -> None:
        if my_epoch is None:
            lock = getattr(self, "_lifecycle_lock", None)
            if lock is None:
                my_epoch = self._epoch
            else:
                with lock:
                    my_epoch = self._epoch
        while self._is_worker_current(my_epoch):
            try:
                if not self._is_startup_ready():
                    _interruptible_sleep(lambda: self._is_worker_current(my_epoch), 1.0)
                    continue

                if _is_scraper_blocked() or _is_yf_rate_limited():
                    market = _scraper_market_state()
                    remains = (
                        market.scraper_block_clears_in()
                        if market and hasattr(market, "scraper_block_clears_in")
                        else 2.0
                    )
                    sleep_time = max(2.0, min(remains, 5.0)) if remains > 0 else 2.0
                    _interruptible_sleep(
                        lambda: self._is_worker_current(my_epoch), sleep_time
                    )
                    continue

                from utils.market_utils import is_market_open

                is_jp_open = is_market_open("jp")
                interval = self.POLL_INTERVAL_OPEN if is_jp_open else self.POLL_INTERVAL_CLOSED

                if self._last_cycle_updates == 0:
                    interval *= self.IDLE_POLL_EXTENSION
                cycle_updates = 0

                with self.lock:
                    subscribed_symbols = list(self.symbols)

                now_ts = time.time()
                with self.lock:
                    paused_count = sum(
                        1
                        for sym in subscribed_symbols
                        if self._pause_until.get((sym, "regular"), 0.0) > now_ts
                    )
                if paused_count and paused_count >= len(subscribed_symbols) * 0.5:
                    interval *= 2.0

                target_symbols = list(subscribed_symbols)
                # Pausing the primary source must not drop the symbol from the
                # cycle: the fallback providers still need to serve it.
                primary_active = set(self._active_symbols(target_symbols))
                with self.lock:
                    target_tokens = {sym: self._symbol_tokens.get(sym) for sym in target_symbols}

                if target_symbols:
                    target_set = {
                        s
                        for sym in target_symbols
                        for s in (sym, f"{sym.removesuffix('.T').removesuffix('.t')}.T")
                    }
                    with self.lock:
                        if len(self._last_dispatch_price) > len(target_symbols) * 2:
                            self._last_dispatch_price = {
                                k: v
                                for k, v in self._last_dispatch_price.items()
                                if k in target_set
                            }

                    from constants import SCRAPER_MAX_WORKERS, SCRAPER_REQUEST_STAGGER_SEC

                    workers = min(SCRAPER_MAX_WORKERS, len(target_symbols))
                    if workers >= 1:
                        with self._lifecycle_lock:
                            if not self._is_worker_current_locked(my_epoch):
                                break
                            if self._executor is None:
                                self._executor = DaemonThreadPoolExecutor(
                                    max_workers=SCRAPER_MAX_WORKERS,
                                    thread_name_prefix="YahooJPScraper",
                                )
                            executor = self._executor
                        future_to_sym = {}
                        for sym in target_symbols:
                            if not self._is_worker_current(my_epoch):
                                break
                            try:
                                fut = executor.submit(
                                    self._fetch_regular_with_fallback,
                                    sym,
                                    use_primary=sym in primary_active,
                                )
                                future_to_sym[fut] = sym
                            except (RuntimeError, AttributeError) as exc:
                                logger.debug(
                                    "[Yahoo JP Scraper] Task submission skipped on shutdown: %s",
                                    exc,
                                )
                                break
                            if workers > 1:
                                _interruptible_sleep(
                                    lambda: self._is_worker_current(my_epoch),
                                    SCRAPER_REQUEST_STAGGER_SEC,
                                )
                        pending = set(future_to_sym.keys())
                        while pending and self._is_worker_current(my_epoch):
                            done, pending = wait_futures(
                                pending, timeout=0.5, return_when=FIRST_COMPLETED
                            )
                            for future in done:
                                if not self._is_worker_current(my_epoch):
                                    break
                                sym = future_to_sym[future]
                                try:
                                    payload = future.result()
                                    if (
                                        payload
                                        and self._is_worker_current(my_epoch)
                                        and self._is_symbol_current(sym, target_tokens.get(sym))
                                    ):
                                        if self._dispatch_price_changed(payload):
                                            cycle_updates += 1
                                        if self.on_update_callback:
                                            self.on_update_callback(payload)
                                except Exception as exc:
                                    logger.debug(
                                        "[Yahoo JP Scraper] Async worker error for %s: %s", sym, exc
                                    )

                self._last_cycle_updates = cycle_updates
                _interruptible_sleep(lambda: self._is_worker_current(my_epoch), interval)
            except Exception as exc:
                logger.error("[Yahoo JP Scraper] Worker loop error: %s", exc)
                _interruptible_sleep(lambda: self._is_worker_current(my_epoch), 2.0)

    def start(self) -> None:
        with self._lifecycle_lock:
            prev_worker = self.thread if not self.running else None
        if prev_worker is not None and prev_worker.is_alive():
            prev_worker.join(timeout=1.0)
        with self._lifecycle_lock:
            if self.running:
                return
            if self.thread is not None and self.thread.is_alive():
                raise RuntimeError("previous YahooJP scraper worker is still running")
            self.running = True
            self._epoch += 1
            epoch = self._epoch
            self.thread = threading.Thread(
                target=self._worker_loop,
                args=(epoch,),
                daemon=True,
                name="YahooJPScraperWorker",
            )
            self.thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            worker = self.thread
            self.running = False
            self._epoch += 1
            executor = self._executor
            self._executor = None
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                logger.debug("Error shutting down YahooJPScraper executor: %s", exc)
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=self.STOP_JOIN_TIMEOUT_SEC)
        with self._lifecycle_lock:
            if self.thread is worker and (worker is None or not worker.is_alive()):
                self.thread = None
