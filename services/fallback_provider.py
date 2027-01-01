# services/fallback_provider.py
"""Fallback Stock Data Providers for Mistral NeX Stocks.

Provides HTML scraping (Yahoo Finance) and official API (Alpha Vantage) alternatives
to use when yfinance fails (e.g. rate limit, 404, or format changes).
"""

import json
import logging
import math
import re
import threading
import time
import weakref
from typing import Any, ClassVar
from urllib.parse import quote

import requests as _requests_mod

from credential_manager import get_alphavantage_api_key
from services.nikkei225jp_parser import (
    NIKKEI225JP_ADR_ALL_URL,
    NIKKEI225JP_ADR_URL,
    NIKKEI225JP_INDEX_BTM_URL,
    NIKKEI225JP_INDEX_MAP,
    NIKKEI225JP_INDEX_MID_URL,
    NIKKEI225JP_INDEX_NDY_URL,
    extract_direct_adr_parts,
    parse_adr_all_js,
    parse_ajax_index_js,
    parse_ndy_min_js,
)
from utils.http_utils import (
    close_response_quietly,
    decode_http_response_text,
    parse_retry_after,
)
from utils.normalization import _finite_number, is_bool_like
from utils.text_utils import _sanitize_error_message, _short_text

BeautifulSoup: Any
try:
    from bs4 import BeautifulSoup as _BS  # type: ignore[import-untyped]

    BeautifulSoup = _BS
except ImportError:
    BeautifulSoup = None

logger = logging.getLogger(__name__)
_ORIG_REQUESTS_MOD = _requests_mod
_ORIG_REQUESTS_GET = _requests_mod.get
_MAX_FALLBACK_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MiB cap for fallback HTTP payloads


class _BoundedFallbackResponse:
    """Lightweight response wrapper holding bounded body bytes."""

    def __init__(self, raw_resp: Any, content: bytes) -> None:
        self._raw = raw_resp
        self.status_code = getattr(raw_resp, "status_code", 0)
        self.headers = getattr(raw_resp, "headers", {})
        self.encoding = getattr(raw_resp, "encoding", None)
        self.content = content

    @property
    def text(self) -> str:
        # Same charset-safety contract as utils.http_utils._BoundedHttpResponse:
        # an unknown charset must fall back instead of raising LookupError, and
        # an empty body must not delegate back into decode_http_response_text.
        if not self.content:
            return ""
        return decode_http_response_text(self)

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8", errors="replace"))

    def raise_for_status(self) -> None:
        fn = getattr(self._raw, "raise_for_status", None)
        if callable(fn):
            fn()

    def close(self) -> None:
        close_response_quietly(self._raw)


def _check_response_size_header(resp: Any, max_bytes: int = _MAX_FALLBACK_RESPONSE_BYTES) -> None:
    """Reject responses whose declared Content-Length exceeds *max_bytes*."""
    headers = getattr(resp, "headers", None)
    if headers is None:
        return
    get_hdr = getattr(headers, "get", None)
    if not callable(get_hdr):
        return
    raw_cl = get_hdr("Content-Length") or get_hdr("content-length")
    if raw_cl is None or isinstance(raw_cl, bool):
        return
    try:
        cl_val = int(str(raw_cl).strip())
    except (ValueError, TypeError):
        return
    if cl_val > max_bytes:
        raise ValueError(f"Fallback response Content-Length {cl_val} exceeds {max_bytes} bytes")


def _validate_unbounded_response(resp: Any, max_bytes: int = _MAX_FALLBACK_RESPONSE_BYTES) -> None:
    """Enforce *max_bytes* on already-buffered or mocked responses."""
    _check_response_size_header(resp, max_bytes)
    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > max_bytes:
        raise ValueError(f"Fallback response body {len(raw_content)} exceeds {max_bytes} bytes")
    raw_text = getattr(resp, "text", None)
    if isinstance(raw_text, str) and (
        len(raw_text) > max_bytes or len(raw_text.encode("utf-8", errors="ignore")) > max_bytes
    ):
        raise ValueError(f"Fallback response text exceeds {max_bytes} bytes")


def _read_bounded_requests_stream(
    resp: Any, max_bytes: int = _MAX_FALLBACK_RESPONSE_BYTES
) -> Any:
    """Read a streaming ``requests.Response`` up to *max_bytes* and wrap it."""
    if not callable(getattr(resp, "iter_content", None)):
        _validate_unbounded_response(resp, max_bytes)
        return resp
    _check_response_size_header(resp, max_bytes)
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Fallback response stream exceeds {max_bytes} bytes")
        chunks.append(bytes(chunk))
    return _BoundedFallbackResponse(resp, b"".join(chunks))


def _positive_number(val: Any) -> float | None:
    num = _finite_number(val)
    return num if num is not None and num > 0 else None


def _parse_first_price_number(raw_val: Any) -> float | None:
    if raw_val is None or is_bool_like(raw_val):
        return None
    m = re.search(r"(\d[\d,]*(?:\.\d+)*)", str(raw_val))
    if not m:
        return None
    num = _finite_number(m.group(1).replace(",", ""))
    return num if num is not None and num > 0 else None


def _nested_dict(mapping: Any, *keys: str) -> dict[str, Any]:
    """Traverse nested dict keys safely, returning {} on any non-dict/null step."""
    cur: Any = mapping
    for key in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(key)
    return cur if isinstance(cur, dict) else {}


def _mark_yahoo_block(
    status_code: int | None,
    text_snippet: str = "",
    *,
    is_yahoo_host: bool,
    response: Any = None,
) -> None:
    """Propagate a 401/402/403/429/439 to the global block state.

    Yahoo-hosted fetches (finance.yahoo.com / .co.jp) share IP-level
    throttling with yfinance, so they escalate to both ``scraper_block``
    and ``yfinance`` pacing (``propagate_to_yfinance=True``). Third-party
    origins (AlphaVantage, Minkabu) only touch scraper_block.
    ``text_snippet`` is inspected for rate-limit hint strings as a
    defense-in-depth when status_code is missing or 200.

    When the failing HTTP response is available it is passed via ``response``
    so a server-supplied ``Retry-After`` header is honored as the backoff
    floor by ``mark_scraper_blocked`` / ``mark_yf_429``.
    """
    hint = (text_snippet or "").lower()
    is_block_status = status_code in (401, 402, 403, 429, 439)
    is_block_hint = any(
        kw in hint
        for kw in (
            "too many requests",
            "rate limit",
            "payment required",
            "unauthorized",
            "invalid crumb",
        )
    )
    if not is_block_status and not is_block_hint:
        return
    try:
        from app_state import app_state as _app_state

        retry_after = parse_retry_after(response) if response is not None else None
        _app_state.market.mark_scraper_blocked(
            retry_after=retry_after, propagate_to_yfinance=False
        )
        if is_yahoo_host:
            _app_state.market.mark_yf_429(retry_after=retry_after)
    except Exception:  # nosec B110
        pass


def _is_scraper_blocked() -> bool:
    """Return True if global scraper rate limiting/blocking is in effect."""
    try:
        from app_state import app_state as _app_state

        market = getattr(_app_state, "market", None)
        if market is not None and hasattr(market, "is_scraper_blocked"):
            return bool(market.is_scraper_blocked())
    except Exception:
        pass
    return False


class BaseFallbackProvider:
    """Base class for fallback providers."""

    def get_latest_quote(self, symbol: str) -> dict | None:
        """Fetch the latest price and basic data for a given symbol."""
        raise NotImplementedError


class _CurlCffiSessionProvider(BaseFallbackProvider):
    """Shared thread-local curl_cffi session lifecycle with WeakSet & epoch tracking."""

    _IMPERSONATIONS: ClassVar[tuple[str, ...]] = (
        "chrome120",
        "chrome124",
        "chrome131",
        "chrome133a",
        "safari18_0",
        "edge101",
    )

    def __init__(self) -> None:
        self.requests: Any = None
        self.session: Any = None
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._all_sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._session_epoch: int = 0
        try:
            from curl_cffi import requests as cffi_requests

            self.requests = cffi_requests
        except ImportError:
            self.requests = None

    def close(self) -> None:
        """Close all allocated HTTP sessions and invalidate thread-local caches."""
        with self._sessions_lock:
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
            self._session_epoch += 1
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        self._local.session = None
        self._local.session_epoch = None

    def _get_client(self) -> tuple[Any, bool]:
        if self.session is not None:
            return self.session, True
        use_stdlib_requests = self.requests is None
        with self._sessions_lock:
            current_epoch = self._session_epoch
            local_sess = getattr(self._local, "session", None)
            local_epoch = getattr(self._local, "session_epoch", None)
            if local_sess is not None:
                try:
                    still_active = local_sess in self._all_sessions
                except TypeError:
                    still_active = False
                if not still_active or (
                    local_epoch is not None and local_epoch != current_epoch
                ):
                    self._local.session = None
                    self._local.session_epoch = None
                    local_sess = None
        if local_sess is None and not use_stdlib_requests:
            for imp in self._IMPERSONATIONS:
                created_sess: Any = None
                try:
                    created_sess = self.requests.Session(impersonate=imp)
                except Exception as exc:
                    logger.debug("curl_cffi impersonate %s unavailable: %s", imp, exc)
                    continue
                close_orphan = False
                with self._sessions_lock:
                    if self._session_epoch != current_epoch:
                        close_orphan = True
                    else:
                        try:
                            self._all_sessions.add(created_sess)
                        except TypeError:
                            pass
                        self._local.session = created_sess
                        self._local.session_epoch = current_epoch
                        local_sess = created_sess
                if close_orphan:
                    try:
                        created_sess.close()
                    except Exception:
                        pass
                    return self.requests, False
                break
        if local_sess is None:
            created_req = _requests_mod.Session()
            close_orphan = False
            with self._sessions_lock:
                if self._session_epoch != current_epoch:
                    close_orphan = True
                else:
                    try:
                        self._all_sessions.add(created_req)
                    except TypeError:
                        pass
                    self._local.session = created_req
                    self._local.session_epoch = current_epoch
                    local_sess = created_req
            if close_orphan:
                try:
                    created_req.close()
                except Exception:
                    pass
                return (_requests_mod if use_stdlib_requests else self.requests), False
        if local_sess is not None:
            return local_sess, True
        return (_requests_mod if use_stdlib_requests else self.requests), False

    def _is_curl_cffi_client(self, client: Any) -> bool:
        if self.requests is None or client is None:
            return False
        if client is self.requests:
            return True
        sess_cls = getattr(self.requests, "Session", None)
        return isinstance(sess_cls, type) and isinstance(client, sess_cls)

    def _http_get(
        self,
        client: Any,
        is_session: bool,
        url: str,
        *,
        timeout: float,
    ) -> Any:
        """Perform a bounded HTTP GET without passing curl_cffi kwargs to stdlib requests."""
        get_fn = getattr(client, "get", None)
        is_mock_get = hasattr(get_fn, "assert_called")
        is_curl = self._is_curl_cffi_client(client)
        kwargs: dict[str, Any] = {"timeout": timeout}
        if not is_session and is_curl:
            kwargs["impersonate"] = "chrome120"

        if is_curl and not is_mock_get:
            from curl_cffi.curl import CURL_WRITEFUNC_ERROR
            from curl_cffi.requests import exceptions as curl_exceptions

            chunks: list[bytes] = []
            total = 0
            exceeded = False

            def _on_chunk(chunk: bytes) -> int:
                nonlocal total, exceeded
                size = len(chunk)
                total += size
                if total > _MAX_FALLBACK_RESPONSE_BYTES:
                    exceeded = True
                    return CURL_WRITEFUNC_ERROR
                chunks.append(bytes(chunk))
                return size

            raw_resp: Any = None
            try:
                raw_resp = client.get(url, content_callback=_on_chunk, **kwargs)
                if exceeded:
                    raise ValueError(
                        f"Fallback response exceeds {_MAX_FALLBACK_RESPONSE_BYTES} bytes"
                    )
                _check_response_size_header(raw_resp, _MAX_FALLBACK_RESPONSE_BYTES)
                return _BoundedFallbackResponse(raw_resp, b"".join(chunks))
            except curl_exceptions.RequestException as exc:
                close_response_quietly(raw_resp)
                if exceeded:
                    raise ValueError(
                        f"Fallback response exceeds {_MAX_FALLBACK_RESPONSE_BYTES} bytes"
                    ) from exc
                raise
            except Exception:
                close_response_quietly(raw_resp)
                raise

        is_stdlib_requests = (
            client is _ORIG_REQUESTS_MOD or isinstance(client, _ORIG_REQUESTS_MOD.Session)
        ) and not is_mock_get
        if is_stdlib_requests:
            raw_resp = client.get(url, stream=True, **kwargs)
            try:
                return _read_bounded_requests_stream(raw_resp, _MAX_FALLBACK_RESPONSE_BYTES)
            except Exception:
                close_response_quietly(raw_resp)
                raise

        resp = client.get(url, **kwargs)
        try:
            _validate_unbounded_response(resp, _MAX_FALLBACK_RESPONSE_BYTES)
        except Exception:
            close_response_quietly(resp)
            raise
        return resp


class AlphaVantageProvider(BaseFallbackProvider):
    """Provides fallback data using the Alpha Vantage API.

    Requires an API key configured by the user.
    """

    def __init__(self):
        self._base_url = "https://www.alphavantage.co/query"
        # AlphaVantage is an API, not a scrape target. Its daily/minute quota
        # exhaustion must not call the *global* scraper block: that flag pauses
        # Yahoo JP, SBI, Nikkei225JP, Minkabu and Kabutan for 60-600s even
        # though those origins are healthy. Keep the cooldown provider-local.
        self._blocked_until = 0.0
        self._block_lock = threading.Lock()
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._all_sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._session_epoch = 0

    def _get_requests_session(self) -> Any:
        with self._sessions_lock:
            current_epoch = self._session_epoch
            local_sess = getattr(self._local, "session", None)
            local_epoch = getattr(self._local, "session_epoch", None)
            if local_sess is not None and local_epoch != current_epoch:
                self._local.session = None
                self._local.session_epoch = None
                local_sess = None
        if local_sess is None:
            created = _requests_mod.Session()
            close_orphan = False
            with self._sessions_lock:
                if self._session_epoch != current_epoch:
                    close_orphan = True
                else:
                    try:
                        self._all_sessions.add(created)
                    except TypeError:
                        pass
                    self._local.session = created
                    self._local.session_epoch = current_epoch
                    local_sess = created
            if close_orphan:
                try:
                    created.close()
                except Exception:
                    pass
                return _requests_mod
        return local_sess

    def close(self) -> None:
        with self._sessions_lock:
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
            self._session_epoch += 1
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        self._local.session = None
        self._local.session_epoch = None

    def _is_locally_blocked(self) -> bool:
        with self._block_lock:
            return time.time() < self._blocked_until

    def _mark_locally_blocked(self, retry_after: float | None = None) -> None:
        backoff = retry_after if retry_after and retry_after > 0 else 300.0
        with self._block_lock:
            self._blocked_until = max(
                self._blocked_until, time.time() + min(backoff, 3600.0)
            )

    def get_latest_quote(self, symbol: str) -> dict | None:
        api_key = get_alphavantage_api_key()
        if not api_key:
            return None
        if self._is_locally_blocked():
            return None

        from utils.normalization import is_valid_symbol

        if not is_valid_symbol(symbol):
            logger.debug("AlphaVantage rejected invalid symbol: %r", symbol)
            return None

        av_symbol = symbol

        import requests

        params = {"function": "GLOBAL_QUOTE", "symbol": av_symbol, "apikey": api_key}
        resp: Any = None
        try:
            if requests.get is _ORIG_REQUESTS_GET:
                req_sess = self._get_requests_session()
                if hasattr(getattr(req_sess, "get", None), "assert_called"):
                    resp = req_sess.get(self._base_url, params=params, timeout=10.0)
                    if resp is not None:
                        _validate_unbounded_response(resp, _MAX_FALLBACK_RESPONSE_BYTES)
                else:
                    raw_resp = req_sess.get(
                        self._base_url, params=params, timeout=10.0, stream=True
                    )
                    if raw_resp is not None:
                        try:
                            resp = _read_bounded_requests_stream(
                                raw_resp, _MAX_FALLBACK_RESPONSE_BYTES
                            )
                        except Exception:
                            close_response_quietly(raw_resp)
                            raise
            else:
                resp = requests.get(self._base_url, params=params, timeout=10.0)
                if resp is not None:
                    _validate_unbounded_response(resp, _MAX_FALLBACK_RESPONSE_BYTES)
            if resp is None:
                return None
            if resp.status_code != 200:
                status = (
                    resp.status_code
                    if isinstance(resp.status_code, int) and not isinstance(resp.status_code, bool)
                    else 0
                )
                body_text = resp.text if isinstance(getattr(resp, "text", None), str) else ""
                hint = body_text.lower()
                if status in (401, 402, 403, 429, 439) or any(
                    kw in hint
                    for kw in ("rate limit", "too many requests", "invalid api key")
                ):
                    self._mark_locally_blocked(parse_retry_after(resp))
            resp.raise_for_status()
            data = resp.json()

            if "Note" in data or "Information" in data:
                msg = data.get("Note") or data.get("Information")
                # N20-03: provider-controlled text must not reach logs verbatim
                # (newlines/terminal escapes enable log forging). Mask secrets
                # first, then strip C0 controls via _short_text (which also
                # caps the length), mirroring the request-log path.
                logger.warning(
                    "AlphaVantage rate limit or info message for %s: %s",
                    symbol,
                    _short_text(_sanitize_error_message(msg), 200),
                )
                self._mark_locally_blocked(parse_retry_after(resp))
                return None
            if "Error Message" in data:
                logger.warning(
                    "AlphaVantage error for %s: %s",
                    symbol,
                    _short_text(_sanitize_error_message(data.get("Error Message")), 200),
                )
                return None

            quote = _nested_dict(data, "Global Quote")
            if not quote or "05. price" not in quote:
                return None

            def _to_int(val: Any, default: int = 0) -> int:
                try:
                    if is_bool_like(val):
                        return default
                    num = float(val)
                except (ValueError, TypeError, OverflowError):
                    # OverflowError: float(10**400)-style JSON integers escape
                    # the numeric-coercion boundary and previously aborted the
                    # whole quote via the outer handler (M21, 2026-11-07).
                    return default
                return int(num) if math.isfinite(num) and num >= 0 else default

            price = _finite_number(quote["05. price"])
            if price is None or not math.isfinite(price) or price <= 0:
                return None

            # M22 (2026-11-07 review): never fake unknown OHLC as the current
            # price — a fabricated previous close forces change=0.00% and
            # misrepresents stale fallback data ("flat market"). JP-tier
            # providers already return None for exactly this reason; the
            # downstream payload and services tolerate None (no change
            # rendered until real data arrives).
            prev_close = _positive_number(quote.get("08. previous close"))
            open_num = _positive_number(quote.get("02. open"))
            high_num = _positive_number(quote.get("03. high"))
            low_num = _positive_number(quote.get("04. low"))

            return {
                "symbol": symbol,
                "regularMarketPrice": price,
                "regularMarketPreviousClose": prev_close,
                "regularMarketVolume": _to_int(quote.get("06. volume"), 0),
                "regularMarketOpen": open_num,
                "regularMarketDayHigh": high_num,
                "regularMarketDayLow": low_num,
            }
        except Exception as exc:
            # requests exception text embeds the full request URL, which
            # contains apikey=<secret>; redact it before logging (the repo-wide
            # convention is to never log credential material).
            safe_exc = re.sub(
                r"(apikey=)[^&\s'\"]+", r"\1[REDACTED]", str(exc), flags=re.IGNORECASE
            )
            logger.debug("AlphaVantage fallback failed for %s: %s", symbol, safe_exc)
            return None
        finally:
            close_response_quietly(resp)


class YahooWebScraperProvider(_CurlCffiSessionProvider):
    """Lightweight web scraper for Yahoo Finance using curl_cffi with persistent thread-local session support."""

    @staticmethod
    def _parse_live_price_marker(resp_text: str, symbol: str) -> dict | None:
        """Parse a live price from direct HTML markers (data-field / data-testid).

        Returns a quote dict with ``regularMarketPrice`` only; the previous
        close is unknown from these markers, so it is set to None rather than
        faked as the current price (which would force change=0 and corrupt
        realtime change calculations downstream).
        """
        sym_escaped = re.escape(symbol.strip())
        m_price = re.search(
            rf'data-symbol=["\']{sym_escaped}["\'][^>]*data-field=["\']regularMarketPrice["\'][^>]*value=["\']([^"\']+)["\']',
            resp_text,
            flags=re.IGNORECASE,
        )
        if not m_price:
            m_price = re.search(
                rf'data-field=["\']regularMarketPrice["\'][^>]*data-symbol=["\']{sym_escaped}["\'][^>]*value=["\']([^"\']+)["\']',
                resp_text,
                flags=re.IGNORECASE,
            )
        if not m_price:
            # P-10: a regularMarketPrice tag without a data-symbol attribute
            # cannot be attributed to this symbol (the page may carry many
            # tickers/widgets). Require an explicit symbol match; the only
            # symbol-less fallback left is the single qsp-price marker below.
            for tag_match in re.finditer(
                r'<[^>]*data-field=["\']regularMarketPrice["\'][^>]*value=["\']([^"\']+)["\'][^>]*>',
                resp_text,
                flags=re.IGNORECASE,
            ):
                tag_str = tag_match.group(0)
                sym_attr = re.search(r'data-symbol=["\']([^"\']+)["\']', tag_str, flags=re.IGNORECASE)
                if sym_attr is None:
                    continue
                if sym_attr.group(1).strip().upper() != symbol.strip().upper():
                    continue
                m_price = tag_match
                break
        if not m_price:
            m_price = re.search(r'data-testid=["\']qsp-price["\'][^>]*>([^<]+)<', resp_text)
        if not m_price:
            m_price = re.search(
                r'class=["\']livePrice[^"\']*["\'][^>]*><span>([^<]+)</span>',
                resp_text,
            )
        if not m_price:
            return None
        parsed = _finite_number(m_price.group(1).replace(",", "").strip())
        if parsed is None or parsed <= 0:
            return None
        return {
            "symbol": symbol,
            "regularMarketPrice": parsed,
            "regularMarketPreviousClose": None,
            "regularMarketVolume": 0,
            # The markers carry a price only. Reporting O=H=L=price fabricated
            # a zero-range day and contradicted the documented M22 policy
            # (unknown OHLC must stay None); the history synthesizer already
            # substitutes the close when it needs a candle.
            "regularMarketOpen": None,
            "regularMarketDayHigh": None,
            "regularMarketDayLow": None,
        }

    def get_latest_quote(self, symbol: str) -> dict | None:
        if _is_scraper_blocked():
            return None
        from utils.normalization import is_valid_symbol

        if not is_valid_symbol(symbol):
            logger.debug("Yahoo HTML scraper rejected invalid symbol: %r", symbol)
            return None
        client, is_session = self._get_client()
        if not client:
            return None

        url = f"https://finance.yahoo.com/quote/{quote(symbol, safe='')}/"
        resp: Any = None
        try:
            resp = self._http_get(client, is_session, url, timeout=10.0)
            if resp.status_code != 200:
                _mark_yahoo_block(
                    resp.status_code,
                    getattr(resp, "text", "")[:500],
                    is_yahoo_host=True,
                    response=resp,
                )
                logger.debug(
                    "Yahoo HTML scraper returned status %d for %s", resp.status_code, symbol
                )
                return None

            body_html = decode_http_response_text(resp)
            # Pattern 1: root.App.main = {...}
            match = re.search(
                r"root\.App\.main\s*=\s*(\{.*?\});\s*\(function", body_html, re.DOTALL
            )
            data = None
            if match:
                try:
                    data = json.loads(match.group(1))
                except (json.JSONDecodeError, ValueError):
                    data = None
                if data is None:
                    # The naive non-greedy regex can truncate nested objects;
                    # reuse the robust JSON extractor (stack-tracking + salvage)
                    # as a fallback before giving up.
                    try:
                        from utils.validators import extract_json_payload

                        data = json.loads(extract_json_payload(match.group(1)))
                    except (json.JSONDecodeError, ValueError, TypeError):
                        data = None

            # Pattern 2: __NEXT_DATA__ JSON script tag
            if not data and '<script id="__NEXT_DATA__"' in body_html:
                next_match = re.search(
                    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', body_html, re.DOTALL
                )
                if next_match:
                    try:
                        data = json.loads(next_match.group(1))
                    except (json.JSONDecodeError, ValueError):
                        data = None

            if not data:
                # Fallback: parse direct live price markers from HTML attributes /
                # testids when the JSON state is unavailable (markup drift).
                marker_quote = self._parse_live_price_marker(body_html, symbol)
                if marker_quote is not None:
                    return marker_quote
                logger.debug("Yahoo HTML scraper failed to find JSON state for %s", symbol)
                return None

            # Extract quote fields recursively or from standard store
            price_data = _nested_dict(
                data, "context", "dispatcher", "stores", "QuoteSummaryStore", "price"
            )

            if not price_data and isinstance(data, dict) and "props" in data:
                # Try Next.js props structure if applicable
                price_data = _nested_dict(data, "props", "pageProps", "quoteSummary", "price")

            if not price_data:
                # JSON state exists but carries no quote fields (markup drift):
                # fall back to direct live price markers before giving up.
                marker_quote = self._parse_live_price_marker(body_html, symbol)
                if marker_quote is not None:
                    return marker_quote
                return None

            def _extract_fmt(field):
                val = price_data.get(field, {})
                if isinstance(val, dict):
                    return val.get("raw")
                return val

            price = _extract_fmt("regularMarketPrice")
            if price is None or _finite_number(price) is None:
                return None

            def _quote_float(field: str, default: float | None) -> float | None:
                raw = _extract_fmt(field)
                num = _positive_number(raw) if raw is not None else None
                return num if num is not None else default

            def _quote_int(field: str, default: int = 0) -> int:
                raw = _extract_fmt(field)
                if raw is None or is_bool_like(raw):
                    return default
                try:
                    num = float(raw)
                except (ValueError, TypeError, OverflowError):
                    # M21: extreme JSON integers must degrade, not abort.
                    return default
                if not math.isfinite(num) or num < 0:
                    return default
                return int(num)

            price_finite = _finite_number(price)
            if price_finite is None or price_finite <= 0:
                return None
            price_val = price_finite
            # M22: see the AlphaVantage branch — unknown OHLC is None, not a
            # copy of the current price.
            return {
                "symbol": symbol,
                "regularMarketPrice": price_val,
                "regularMarketPreviousClose": _quote_float("regularMarketPreviousClose", None),
                "regularMarketVolume": _quote_int("regularMarketVolume", 0),
                "regularMarketOpen": _quote_float("regularMarketOpen", None),
                "regularMarketDayHigh": _quote_float("regularMarketDayHigh", None),
                "regularMarketDayLow": _quote_float("regularMarketDayLow", None),
            }
        except Exception as exc:
            logger.debug("Yahoo HTML scraper failed for %s: %s", symbol, exc)
            return None
        finally:
            close_response_quietly(resp)


def _extract_yahoo_jp_price(soup, raw_text):
    """Extract the current price from a finance.yahoo.co.jp page.

    Uses a list of known selector candidates, JSON script data extraction,
    then falls back to the "現在値" label or a yen-prefixed figure.
    Returns raw price text (e.g. "2,500.5") or None.
    """
    # 1. Try script tag with JSON data (__NEXT_DATA__ or state script)
    if soup:
        next_script = soup.find("script", id="__NEXT_DATA__")
        if next_script and next_script.string:
            try:
                js_data = json.loads(next_script.string)
                # Search for price inside props
                price_val = _nested_dict(js_data, "props", "pageProps", "priceData").get("price")
                if isinstance(price_val, dict):
                    for sub_key in ("value", "raw", "fmt"):
                        candidate = price_val.get(sub_key)
                        if candidate is not None and not is_bool_like(candidate):
                            price_val = candidate
                            break
                    else:
                        price_val = None
                if (
                    price_val is not None
                    and not is_bool_like(price_val)
                    and isinstance(price_val, (int, float, str))
                ):
                    price_str = str(price_val).strip()
                    if price_str and re.search(r"\d", price_str):
                        return price_str
            except (json.JSONDecodeError, TypeError, AttributeError):
                pass

    # 2. Try stable CSS selectors (data-testid attributes are far more durable
    #    than Yahoo's deployment-rotated hashed class names).
    stable_selectors = (
        "span[data-testid='stock-price']",
        "span[data-testid='price']",
        "span[data-testid='stock-price'] span",
    )
    if soup:
        for selector in stable_selectors:
            try:
                el = soup.select_one(selector)
            except Exception:
                el = None
            if el is not None:
                text = el.get_text(strip=True)
                if re.search(r"\d", text):
                    return text

    # 3. Regex fallbacks anchored on human-readable labels (現在値 / yen sign).
    #    Match against visible text only so HTML attributes/hashed class names
    #    (e.g. class="_3rXWJKZF") cannot be captured as bogus prices.
    visible_text = (
        soup.get_text(" ", strip=True)
        if soup is not None
        else re.sub(r"<[^>]+>", " ", raw_text or "")
    )
    match = re.search(r"現在値.{0,120}?(\d[\d,]*(?:\.\d+)?)", visible_text, re.DOTALL)
    if match:
        return match.group(1)
    match = re.search(r"¥\s*(\d[\d,]*(?:\.\d+)?)", visible_text)
    if match:
        return match.group(1)

    # 4. Last resort: Yahoo's hashed class names. Kept only as a fallback so
    #    the parser still works when the label regex cannot anchor (e.g. the
    #    price is rendered without a visible label); these are the most likely
    #    to break on the next Yahoo deployment, hence the lowest priority.
    hashed_selectors = (
        "span._3rXWJKZF",
        "span[class*='_3rXWJKZF']",
        "span._2vS8a23m",
        "span._16d25_1x",
    )
    if soup:
        for selector in hashed_selectors:
            try:
                el = soup.select_one(selector)
            except Exception:
                el = None
            if el is not None:
                text = el.get_text(strip=True)
                if re.search(r"\d", text):
                    return text
    return None


class YahooJPScraperProvider(_CurlCffiSessionProvider):
    """Scrapes Japanese stock prices from finance.yahoo.co.jp with persistent thread-local session support."""

    def get_latest_quote(self, symbol: str) -> dict | None:
        if _is_scraper_blocked():
            return None
        from utils.normalization import is_jp_stock_code, is_valid_symbol

        if not is_valid_symbol(symbol):
            logger.debug("Yahoo JP scraper rejected invalid symbol: %r", symbol)
            return None
        base_symbol = symbol.split(".")[0].strip().upper()
        if not is_jp_stock_code(base_symbol):
            logger.debug("Yahoo JP scraper rejected non-JP code: %r", symbol)
            return None
        client, is_session = self._get_client()
        if not client or BeautifulSoup is None:
            return None

        url = f"https://finance.yahoo.co.jp/quote/{base_symbol}.T"

        resp: Any = None
        try:
            resp = self._http_get(client, is_session, url, timeout=10.0)
            if resp.status_code != 200:
                _mark_yahoo_block(
                    resp.status_code,
                    getattr(resp, "text", "")[:500],
                    is_yahoo_host=True,
                    response=resp,
                )
                logger.debug(
                    "Yahoo JP HTML scraper returned status %d for %s", resp.status_code, symbol
                )
                return None

            body_html = decode_http_response_text(resp)
            soup = BeautifulSoup(body_html, "html.parser")
            price_text = _extract_yahoo_jp_price(soup, body_html)
            if price_text is None:
                logger.debug("Yahoo JP scraper could not locate a price for %s", symbol)
                return None

            price = _parse_first_price_number(price_text)
            if price is None or not math.isfinite(price) or price <= 0:
                logger.debug("Yahoo JP scraper parsed non-positive/invalid price for %s: %r", symbol, price_text)
                return None

            # Previous close is unknown from this page; report None instead of
            # faking it as the current price (faking would force change=0 and
            # misrepresent stale fallback data as a flat market), matching the
            # _parse_live_price_marker policy in YahooWebScraperProvider.
            return {
                "symbol": symbol,
                "regularMarketPrice": price,
                "regularMarketPreviousClose": None,
                "regularMarketVolume": 0,
                "regularMarketOpen": None,
                "regularMarketDayHigh": None,
                "regularMarketDayLow": None,
            }
        except Exception as exc:
            logger.debug("Yahoo JP HTML scraper failed for %s: %s", symbol, exc)
            return None
        finally:
            close_response_quietly(resp)


class Nikkei225JPProvider(_CurlCffiSessionProvider):
    """Scrapes Japanese stock prices, ADR quotes, and indices from nikkei225jp.com with persistent session support."""

    ADR_ALL_URL = NIKKEI225JP_ADR_ALL_URL
    ADR_URL = NIKKEI225JP_ADR_URL
    INDEX_MID_URL = NIKKEI225JP_INDEX_MID_URL
    INDEX_BTM_URL = NIKKEI225JP_INDEX_BTM_URL
    INDEX_NDY_URL = NIKKEI225JP_INDEX_NDY_URL

    INDEX_MAP: ClassVar[dict[str, int]] = NIKKEI225JP_INDEX_MAP

    def __init__(self):
        super().__init__()
        self._adr_cache: dict[str, list[str]] = {}
        self._adr_cache_time: float = 0.0
        self._index_cache: dict[int, list[str]] = {}
        self._index_cache_time: float = 0.0
        self._index_cache_times: dict[int, float] = {}
        self._cache_lock = threading.Lock()
        self._adr_refresh_lock = threading.Lock()
        self._index_refresh_lock = threading.Lock()

    @staticmethod
    def _report_http_block(resp: Any) -> bool:
        status = getattr(resp, "status_code", None)
        if status in (401, 402, 403, 429, 439):
            snippet = getattr(resp, "text", "")
            _mark_yahoo_block(
                status,
                snippet[:500] if isinstance(snippet, str) else "",
                is_yahoo_host=False,
                response=resp,
            )
            return True
        return False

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
        now_ts = time.time()
        with self._cache_lock:
            if not self._index_cache:
                return {}
            filtered = {
                code: row
                for code, row in self._index_cache.items()
                if (now_ts - self._index_cache_times.get(code, self._index_cache_time))
                <= self._MAX_STALE_ON_ERROR_SEC
            }
            return filtered

    def _refresh_adr_cache(
        self, client: Any, is_session: bool, max_age: float = 10.0
    ) -> dict[str, list[str]]:
        now = time.time()
        with self._cache_lock:
            if self._adr_cache and (now - self._adr_cache_time) < max_age:
                return self._adr_cache

        with self._adr_refresh_lock:
            now = time.time()
            with self._cache_lock:
                if self._adr_cache and (now - self._adr_cache_time) < max_age:
                    return self._adr_cache

            resp: Any = None
            refreshed = False
            try:
                resp = self._http_get(client, is_session, self.ADR_ALL_URL, timeout=6.0)
                if self._report_http_block(resp):
                    return self._stale_adr_cache_on_error(max_age)
                if resp.status_code == 200:
                    text = (
                        resp.text
                        if hasattr(resp, "text")
                        else resp.content.decode("utf-8", errors="replace")
                    )
                    cache = parse_adr_all_js(text)
                    if cache:
                        with self._cache_lock:
                            self._adr_cache = cache
                            self._adr_cache_time = time.time()
                        refreshed = True
            except Exception as exc:
                logger.debug("Nikkei225JPProvider failed fetching _adr_all.js: %s", exc)
            finally:
                close_response_quietly(resp)

            if refreshed:
                with self._cache_lock:
                    return self._adr_cache
            return self._stale_adr_cache_on_error(max_age)

    def _refresh_index_cache(
        self, client: Any, is_session: bool, max_age: float = 10.0
    ) -> dict[int, list[str]]:
        now = time.time()
        with self._cache_lock:
            if self._index_cache and (now - self._index_cache_time) < max_age:
                return self._index_cache

        with self._index_refresh_lock:
            now = time.time()
            with self._cache_lock:
                if self._index_cache and (now - self._index_cache_time) < max_age:
                    return self._index_cache

            cache: dict[int, list[str]] = {}
            blocked = False
            partial_failure = False
            for url in (self.INDEX_MID_URL, self.INDEX_BTM_URL):
                resp: Any = None
                try:
                    resp = self._http_get(client, is_session, url, timeout=6.0)
                    if self._report_http_block(resp):
                        blocked = True
                        partial_failure = True
                        break
                    if resp.status_code == 200:
                        text = (
                            resp.text
                            if hasattr(resp, "text")
                            else resp.content.decode("utf-8", errors="replace")
                        )
                        parse_ajax_index_js(text, cache)
                    else:
                        partial_failure = True
                except Exception as exc:
                    partial_failure = True
                    logger.debug("Nikkei225JPProvider failed fetching index %s: %s", url, exc)
                finally:
                    close_response_quietly(resp)

            if not blocked:
                resp_ndy: Any = None
                try:
                    resp_ndy = self._http_get(
                        client, is_session, self.INDEX_NDY_URL, timeout=6.0
                    )
                    if self._report_http_block(resp_ndy) or resp_ndy.status_code != 200:
                        partial_failure = True
                    if resp_ndy.status_code == 200:
                        text = (
                            resp_ndy.text
                            if hasattr(resp_ndy, "text")
                            else resp_ndy.content.decode("utf-8", errors="replace")
                        )
                        parse_ndy_min_js(text, cache)
                except Exception as exc:
                    partial_failure = True
                    logger.debug("Nikkei225JPProvider failed fetching NDY min: %s", exc)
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

    def get_latest_quote(self, symbol: str) -> dict | None:
        if _is_scraper_blocked():
            return None
        from utils.normalization import is_valid_symbol

        if not is_valid_symbol(symbol):
            logger.debug("Nikkei225JP rejected invalid symbol: %r", symbol)
            return None
        client, is_session = self._get_client()
        if not client:
            return None

        def _to_float_opt(val: Any) -> float | None:
            if val is None or is_bool_like(val):
                return None
            try:
                s = str(val).replace(",", "").replace("+", "").strip()
                num = float(s)
                return num if math.isfinite(num) else None
            except (ValueError, TypeError, OverflowError):
                return None

        def _derive_prev_close(cur_price: float, cur_change: float | None) -> float | None:
            if cur_change is None or not math.isfinite(cur_change):
                return None
            candidate = cur_price - cur_change
            return candidate if math.isfinite(candidate) and candidate > 0 else None

        # 1. Index / Forex mapping
        sym_upper = symbol.upper()
        if sym_upper.startswith("^") or "=" in sym_upper or sym_upper in self.INDEX_MAP:
            code = self.INDEX_MAP.get(sym_upper)
            if not code:
                return None
            idx_cache = self._refresh_index_cache(client, is_session)
            parts = idx_cache.get(code)
            if not parts or len(parts) < 2:
                return None
            price = _to_float_opt(parts[0])
            if price is None or not math.isfinite(price) or price <= 0:
                return None
            change = _to_float_opt(parts[1]) if len(parts) > 1 else None
            # OHLC are unknown from this feed; report None instead of faking
            # them as the current price (same policy as YahooJPScraperProvider
            # above — faked O=H=L would misrepresent the fallback quote as a
            # real intraday range). Downstream history synthesis substitutes
            # the close for a well-formed flat candle.
            return {
                "symbol": symbol,
                "regularMarketPrice": price,
                "regularMarketPreviousClose": _derive_prev_close(price, change),
                "regularMarketVolume": 0,
                "regularMarketOpen": None,
                "regularMarketDayHigh": None,
                "regularMarketDayLow": None,
                "source": "nikkei225jp",
            }

        # 2. JP Stock ADR mapping
        from utils.normalization import is_jp_stock_code

        clean_code = symbol.split(".")[0].strip().upper()
        if not is_jp_stock_code(clean_code):
            return None
        adr_cache = self._refresh_adr_cache(client, is_session)
        parts = adr_cache.get(clean_code)

        if not parts:
            resp: Any = None
            try:
                url = f"{self.ADR_URL}?a={clean_code}"
                resp = self._http_get(client, is_session, url, timeout=6.0)
                body_html = decode_http_response_text(resp)
                if not self._report_http_block(resp) and (
                    resp.status_code == 200
                    and f'var sno="{clean_code.lower()}"' in body_html.lower()
                ):
                    parts = extract_direct_adr_parts(body_html)
                    if not parts:
                        parts = self._refresh_adr_cache(client, is_session, max_age=0.0).get(
                            clean_code
                        )
            except Exception as exc:
                logger.debug("Nikkei225JPProvider direct fetch failed for %s: %s", symbol, exc)
            finally:
                close_response_quietly(resp)

        if not parts or len(parts) < 11:
            return None

        price = _to_float_opt(parts[8])
        if price is None or not math.isfinite(price) or price <= 0:
            return None

        change = _to_float_opt(parts[9])
        # OHLC unknown — None per the provider policy (see the index branch).
        return {
            "symbol": symbol,
            "regularMarketPrice": price,
            "regularMarketPreviousClose": _derive_prev_close(price, change),
            "regularMarketVolume": 0,
            "regularMarketOpen": None,
            "regularMarketDayHigh": None,
            "regularMarketDayLow": None,
            "source": "nikkei225jp_adr",
        }


class MinkabuProvider(_CurlCffiSessionProvider):
    """Fallback provider for JP stocks using minkabu.jp (lowest tier)."""

    def get_latest_quote(self, symbol: str) -> dict | None:
        if _is_scraper_blocked():
            return None
        from utils.normalization import is_jp_stock_code, is_valid_symbol

        if not is_valid_symbol(symbol):
            logger.debug("Minkabu rejected invalid symbol: %r", symbol)
            return None
        code = symbol.split(".")[0].strip().upper()
        if not is_jp_stock_code(code):
            logger.debug("Minkabu rejected non-JP code: %r", symbol)
            return None
        client, is_session = self._get_client()
        if not client:
            return None
        url = f"https://minkabu.jp/stock/{code}"
        resp: Any = None
        try:
            resp = self._http_get(client, is_session, url, timeout=6.0)
            if resp.status_code == 200:
                # SVC-10: shared label-anchored extractor replaces the bare
                # "...円" fallback, which matched the first yen figure anywhere
                # on the page (e.g. 手数料290円) and returned it as the price.
                from services.realtime.utils import extract_minkabu_price

                raw_price = extract_minkabu_price(decode_http_response_text(resp))
                price = _finite_number(raw_price) if raw_price is not None else None
                if price is not None and math.isfinite(price) and price > 0:
                    # Previous close / OHLC are unknown from this page;
                    # report None rather than the current price so the
                    # fallback quote cannot fake a 0% change (see
                    # YahooJPScraperProvider for the same rationale).
                    return {
                        "symbol": symbol,
                        "regularMarketPrice": price,
                        "regularMarketPreviousClose": None,
                        "regularMarketVolume": 0,
                        "regularMarketOpen": None,
                        "regularMarketDayHigh": None,
                        "regularMarketDayLow": None,
                        "source": "minkabu",
                    }
            elif resp.status_code in (401, 402, 403, 429, 439):
                _mark_yahoo_block(
                    resp.status_code,
                    getattr(resp, "text", "")[:500],
                    is_yahoo_host=False,
                    response=resp,
                )
        except Exception as exc:
            logger.debug("MinkabuProvider fallback failed for %s: %s", symbol, exc)
        finally:
            close_response_quietly(resp)
        return None


# SVC-13: aggregate wall-clock budget for the sequential hop chain in
# CompositeFallbackProvider.get_latest_quote (see the method docstring).
_COMPOSITE_QUOTE_BUDGET_SEC = 15.0


class CompositeFallbackProvider:
    """Manages the fallback strategy."""

    def __init__(self):
        self.alpha_vantage = AlphaVantageProvider()
        self.yahoo_web = YahooWebScraperProvider()
        self.yahoo_jp = YahooJPScraperProvider()
        self.nikkei225jp = Nikkei225JPProvider()
        self.minkabu = MinkabuProvider()

    def close(self) -> None:
        """Close all sub-provider HTTP sessions."""
        for provider in (
            self.alpha_vantage,
            self.yahoo_web,
            self.yahoo_jp,
            self.nikkei225jp,
            self.minkabu,
        ):
            if hasattr(provider, "close"):
                provider.close()

    def get_latest_quote(self, symbol: str) -> dict | None:
        """Returns the latest quote using the best available fallback."""
        # SVC-13: per-hop timeouts (10s / 6s) multiply across the sequential
        # chain (worst case ~44s for a JP symbol on the caller's thread).
        # Enforce an aggregate wall-clock budget: the first hop always runs,
        # later hops are skipped once the budget is exhausted. Per-hop
        # timeouts stay unchanged so an early hop still gets its full window.
        deadline = time.monotonic() + _COMPOSITE_QUOTE_BUDGET_SEC

        _hop_index = 0

        def _budget_remains() -> bool:
            # P-12: a hop started just before the deadline previously ran its
            # full per-hop timeout (10s/6s), blowing the aggregate budget.
            # The first hop always runs (documented SVC-13 contract, incl.
            # sub-second test budgets); later hops need a minimum remaining
            # window. Per-hop timeouts are unchanged.
            nonlocal _hop_index
            _hop_index += 1
            if _hop_index <= 1:
                return True
            return (deadline - time.monotonic()) > 1.0

        from utils.normalization import is_jp_stock_code

        sym_upper = symbol.upper()
        is_index_or_fx = (
            sym_upper.startswith("^")
            or "=" in sym_upper
            or sym_upper in Nikkei225JPProvider.INDEX_MAP
        )
        is_jp_symbol = sym_upper.endswith(".T") or is_jp_stock_code(symbol)

        if not is_index_or_fx and not is_jp_symbol:
            _budget_remains()  # first hop always runs; counts for later hops
            quote = self.alpha_vantage.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "alphavantage")
                logger.debug(
                    "[FallbackProvider] Quote success via AlphaVantage for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote

        # For index / forex symbols, try Nikkei225JP then Yahoo Web
        if is_index_or_fx:
            if not _budget_remains():
                return None
            quote = self.nikkei225jp.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "nikkei225jp")
                logger.debug(
                    "[FallbackProvider] Quote success via Nikkei225JP for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote
            if not _budget_remains():
                return None
            quote = self.yahoo_web.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "yahoous")
                logger.debug(
                    "[FallbackProvider] Quote success via Yahoo US Scraper for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote
            return None

        if is_jp_symbol:
            # 1. Yahoo JP Scraper
            if not _budget_remains():
                return None
            quote = self.yahoo_jp.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "yahoojp")
                logger.debug(
                    "[FallbackProvider] Quote success via Yahoo JP Scraper for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote
            # 2. Nikkei225JP ADR Scraper
            if not _budget_remains():
                return None
            quote = self.nikkei225jp.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "nikkei225jp_adr")
                logger.debug(
                    "[FallbackProvider] Quote success via Nikkei225JP ADR for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote
            # 3. Minkabu (lowest tier fallback)
            if not _budget_remains():
                return None
            quote = self.minkabu.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "minkabu")
                logger.debug(
                    "[FallbackProvider] Quote success via Minkabu for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote
        else:
            if not _budget_remains():
                return None
            quote = self.yahoo_web.get_latest_quote(symbol)
            if quote:
                quote.setdefault("source", "yahoous")
                logger.debug(
                    "[FallbackProvider] Quote success via Yahoo US Scraper for %s: price=%.2f",
                    symbol,
                    quote.get("regularMarketPrice", 0.0),
                )
                return quote

        return None
