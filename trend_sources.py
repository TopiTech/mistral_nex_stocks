# pylint: disable=missing-class-docstring,missing-function-docstring,too-many-branches,too-many-locals,too-many-statements,too-many-return-statements,too-many-arguments,too-many-positional-arguments
"""トレンド・ニュース収集モジュール"""

from __future__ import annotations

import atexit
import ipaddress
import json
import logging
import math
import os
import queue
import random
import re
import socket
import threading
import time

_REAL_TIME_SLEEP = time.sleep
from collections.abc import Iterable
from concurrent.futures import Future, wait
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar, Protocol, runtime_checkable
from urllib.parse import quote_plus, urljoin, urlsplit

import httpx
import requests
from requests.structures import CaseInsensitiveDict

from constants import (
    TREND_REDDIT_SEARCH_QUERY_LIMIT,
    TREND_REDDIT_SEARCH_SUBREDDIT_LIMIT,
    TREND_REQUEST_TIMEOUT,
    TREND_SOURCE_RESULT_TIMEOUT_SEC,
    TREND_SYMBOL_QUERY_LIMIT,
)
from utils.http_utils import close_response_quietly, decode_http_response_text
from utils.networking import _is_non_global_ip, create_pinned_outbound_httpx_transport
from utils.threading import DaemonThreadPoolExecutor

try:
    import feedparser
except ImportError:  # pragma: no cover - optional dependency
    feedparser = None

try:
    from pytrends_modern.request import TrendReq

    try:
        from pytrends_modern import BrowserConfig
    except ImportError:
        BrowserConfig = None  # type: ignore[misc,assignment,unused-ignore]
except ImportError:  # pragma: no cover - optional dependency
    TrendReq = None  # type: ignore[misc,assignment,unused-ignore]
    BrowserConfig = None  # type: ignore[misc,assignment,unused-ignore]

try:
    from pytrends_modern import exceptions as _pytrends_exceptions
except ImportError:  # pragma: no cover - optional dependency
    _pytrends_exceptions = None  # type: ignore[assignment,unused-ignore]

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)
REDDIT_USER_AGENT = "python:mistral_nex_stocks:v3.0 (by /u/local-app)"


# グローバルな executor（各ソースを並列取得）
# マージ元: _TRENDING_EXECUTOR(max_workers=4) + _SYMBOL_RESEARCH_EXECUTOR(max_workers=6)
_EXECUTOR = DaemonThreadPoolExecutor(max_workers=6, max_queue_size=24)
_DEADLINE_STATE = threading.local()


def _current_collection_deadline() -> float | None:
    return getattr(_DEADLINE_STATE, "deadline", None)


def _is_collection_deadline_exceeded() -> bool:
    deadline = _current_collection_deadline()
    return deadline is not None and time.monotonic() >= deadline


def _run_with_collection_deadline(deadline: float | None, fn: Any, *args: Any) -> Any:
    prev = getattr(_DEADLINE_STATE, "deadline", None)
    _DEADLINE_STATE.deadline = deadline
    try:
        return fn(*args)
    finally:
        _DEADLINE_STATE.deadline = prev


def _submit_trend_task(
    tasks: list[Future[Any]],
    fn: Any,
    *args: Any,
    deadline: float | None = None,
) -> None:
    """Submit a trend collection task cleanly, skipping cleanly if the queue is saturated."""
    try:
        if deadline is not None:
            tasks.append(_EXECUTOR.submit(_run_with_collection_deadline, deadline, fn, *args))
        else:
            tasks.append(_EXECUTOR.submit(fn, *args))
    except queue.Full:
        logger.debug("Trend executor queue full; skipping task %s", getattr(fn, "__name__", fn))

# Google Trends global rate limiter
_GOOGLE_TRENDS_LOCK = threading.Lock()
_GOOGLE_TRENDS_LAST_CALL = 0.0
_GOOGLE_TRENDS_MIN_INTERVAL = 1.5  # seconds between calls
# A wall-clock step backwards leaves the stored reservation in the future by
# the whole skew, and the unconditional ``sleep(delay)`` below would park the
# trend worker for hours. Only re-anchor a reservation that is implausibly far
# ahead (legitimate queued slots are a few intervals); smaller offsets keep the
# existing monotonic-reservation contract.
_GOOGLE_TRENDS_MAX_SKEW_SEC = 300.0
# M12 (2026-11-07 review): one client per market (keyed by resolved locale),
# cached instead of reconstructed per keyword — TrendReq.__init__ performs a
# live cookie fetch, which multiplied Google request pressure per keyword and
# (with retries=5/backoff 2.0) kept abandoned tasks on the 6 trend workers
# for minutes after the 12s collection window cancelled them. Invalidation on
# failure keeps the client honest: the next call rebuilds it fresh.
_GOOGLE_TRENDS_CLIENTS: dict[str, Any] = {}
_GOOGLE_TRENDS_CLIENT_LOCK = threading.Lock()
# pytrends' TrendReq keeps the current payload/related-query state on the
# client instance. ``_GOOGLE_TRENDS_LOCK`` only spaces request *start* times,
# so two keywords (name + symbol are submitted to the 6-worker trend executor)
# can overlap on the same cached client and overwrite each other's payload.
# Serialize the complete suggestions/build/related sequence per client.
_GOOGLE_TRENDS_CLIENT_CALL_LOCK = threading.Lock()


def _close_google_trends_client(client: Any) -> None:
    if client is None:
        return
    for method_name in ("close",):
        fn = getattr(client, method_name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
    for attr in ("session", "_session", "requests", "_requests"):
        sess = getattr(client, attr, None)
        if sess is not None and sess is not client:
            fn = getattr(sess, "close", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass


def _pop_google_trends_client(market_key: str) -> Any:
    """Pop cached Google Trends client for *market_key* under lock; caller closes it outside locks."""
    with _GOOGLE_TRENDS_CLIENT_LOCK:
        return _GOOGLE_TRENDS_CLIENTS.pop(market_key, None)


def _invalidate_google_trends_client(market_key: str) -> None:
    client = _pop_google_trends_client(market_key)
    _close_google_trends_client(client)


def _google_trends_client(market: str):
    if TrendReq is None:
        raise RuntimeError(
            "pytrends-modern is not available. "
            "Install pytrends-modern to enable Google Trends keyword lookup."
        )
    market_key = _market_key(market)

    with _GOOGLE_TRENDS_CLIENT_LOCK:
        cached_client = _GOOGLE_TRENDS_CLIENTS.get(market_key)
        if cached_client is not None:
            return cached_client

    # Use BrowserConfig if available and explicitly enabled via env (accept the
    # canonical boolean spellings documented in env_helpers, not only "1").
    browser_cfg = None
    if BrowserConfig is not None and os.environ.get("MNS_USE_BROWSER_TRENDS", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        try:
            browser_cfg = BrowserConfig(headless=True)
        except Exception as exc:
            logger.debug("Failed to initialize BrowserConfig: %s", exc)

    client = TrendReq(
        hl=GOOGLE_TRENDS_HL[market_key],
        tz=GOOGLE_TRENDS_TZ[market_key],
        # M12: bounded retry budget — with the caller's collective wait capped
        # at TREND_SOURCE_RESULT_TIMEOUT_SEC (12s), a 2-attempt budget with a
        # short backoff lets an abandoned task exit within the window instead
        # of minutes.
        timeout=(
            max(1, math.ceil(TREND_REQUEST_TIMEOUT[0])),
            max(1, math.ceil(TREND_REQUEST_TIMEOUT[1])),
        ),
        retries=2,
        backoff_factor=0.5,
        browser_config=browser_cfg,
    )
    superseded: Any = None
    with _GOOGLE_TRENDS_CLIENT_LOCK:
        existing_client = _GOOGLE_TRENDS_CLIENTS.get(market_key)
        if existing_client is not None:
            superseded = client
            client = existing_client
        else:
            _GOOGLE_TRENDS_CLIENTS[market_key] = client
    if superseded is not None:
        _close_google_trends_client(superseded)
    return client


class QueryTemplates:
    """クエリテンプレートを管理する定数クラス"""

    MARKET: ClassVar[dict[str, list[str]]] = {
        "jp": [
            "日本株 市場 最新ニュース",
            "日経平均 円相場 金利 日本市場",
            "東京証券取引所 主要ニュース",
            "日本企業 決算 市場インパクト",
            "日本株 site:minkabu.jp",
            "日本株 site:investing.com",
        ],
        "us": [
            "US stock market latest news",
            "S&P 500 Nasdaq Dow market movers",
            "Fed rates inflation earnings market news",
            "US equities sector rotation latest",
            "US stock market site:minkabu.jp",
            "US stock market site:investing.com",
        ],
    }
    SYMBOL: ClassVar[dict[str, list[str]]] = {
        "jp": [
            "{name} {symbol} 決算",
            "{name} {symbol} 業績 見通し",
            "{name} {symbol} 最新ニュース",
            "{name} {symbol} レーティング",
            "{name} {symbol} 新製品 提携",
            "{name} {symbol} 訴訟 規制",
            "{name} {symbol} site:minkabu.jp",
            "{name} {symbol} site:investing.com",
        ],
        "us": [
            "{name} {symbol} earnings guidance",
            "{name} {symbol} latest news",
            "{name} {symbol} analyst rating target",
            "{name} {symbol} product launch partnership",
            "{name} {symbol} lawsuit regulation",
            "{name} {symbol} quarterly results",
            "{name} {symbol} site:minkabu.jp",
            "{name} {symbol} site:investing.com",
        ],
    }

    @classmethod
    def get_market_queries(cls, market):
        """市場クエリを取得"""
        return cls.MARKET.get(market, [])

    @classmethod
    def get_symbol_queries(cls, symbol, name, market):
        """シンボルクエリを取得"""
        templates = cls.SYMBOL.get(market, [])
        safe_symbol = _safe_text(symbol)
        safe_name = _safe_text(name)
        return [t.replace("{symbol}", safe_symbol).replace("{name}", safe_name) for t in templates]


REDDIT_MARKET_SUBREDDITS = {
    "jp": ["japanstocks", "japan", "worldnews", "news", "technology"],
    "us": ["stocks", "investing", "wallstreetbets", "worldnews", "technology", "news"],
}

REDDIT_SEARCH_SUBREDDITS = {
    "jp": ["japanstocks", "japan", "worldnews", "news"],
    "us": ["stocks", "investing", "wallstreetbets", "worldnews", "news"],
}

WIKIPEDIA_PROJECT = {
    "jp": "ja.wikipedia.org",
    "us": "en.wikipedia.org",
}

GOOGLE_TRENDS_PN = {
    "jp": "japan",
    "us": "united_states",
}

GOOGLE_TRENDS_HL = {
    "jp": "ja-JP",
    "us": "en-US",
}

GOOGLE_TRENDS_TZ = {
    "jp": 540,
    "us": 360,
}

YAHOO_NEWS_RSS_FEEDS = {
    "jp": [
        "https://news.yahoo.co.jp/rss/topics/business.xml",
        "https://news.yahoo.co.jp/rss/topics/top-picks.xml",
    ],
    "us": [
        "https://news.yahoo.com/rss/",
        "https://news.yahoo.com/business/rss/",
    ],
}


_MAX_TREND_REDIRECTS = 3


def _validate_http_url_syntax(url: str | None) -> str:
    """Validate public http(s) URL syntax while preserving trailing slashes."""
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return ""
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return ""
    if port is not None and port <= 0:
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    return cleaned


def normalize_url(url: str | None) -> str:
    """Validate public http(s) URL syntax and normalize trailing slashes."""
    cleaned = _validate_http_url_syntax(url)
    return cleaned.rstrip("/") if cleaned else ""


def _validate_public_http_url(url: str, *, check_dns: bool = False) -> str:
    cleaned = _validate_http_url_syntax(url)
    if not cleaned:
        raise ValueError("Invalid or unsupported trend URL")
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if (
        not host
        or host == "localhost"
        or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
    ):
        raise ValueError(f"Blocked internal trend host: {host!r}")
    bare_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    bare_host = bare_host.split("%", 1)[0]

    try:
        ip_literal = ipaddress.ip_address(bare_host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if _is_non_global_ip(ip_literal):
            raise ValueError(f"Blocked non-public trend IP: {ip_literal}")
        return cleaned

    if check_dns:
        try:
            infos = socket.getaddrinfo(bare_host, parsed.port or None, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Failed resolving trend host {bare_host!r}") from exc
        if not infos:
            raise ValueError(f"No DNS records resolved for trend host {bare_host!r}")
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(raw_ip)
            except ValueError as exc:
                raise ValueError(f"Invalid resolved IP for trend host {bare_host!r}") from exc
            if _is_non_global_ip(resolved_ip):
                raise ValueError(f"Resolved non-public trend IP for {bare_host!r}: {resolved_ip}")
    return cleaned


def _safe_text(value) -> str:
    """値を安全に文字列化して前後空白を除去"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _sanitize_prompt_fragment(value: Any) -> str:
    text = _safe_text(value)
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def make_item(
    type_: str,
    title: str,
    summary: str = "",
    url: str = "",
    source: str = "",
    date: str = "",
    metadata: dict | None = None,
) -> dict:
    """収集アイテムの統一辞書を生成"""
    return {
        "type": type_,
        "title": _safe_text(title),
        "summary": _safe_text(summary),
        "url": normalize_url(url),
        "source": _safe_text(source),
        "date": _safe_text(date),
        "metadata": metadata or {},
    }


def dedupe_items(
    items: Iterable[dict], url_key: str = "url", title_key: str = "title"
) -> list[dict]:
    """URLとタイトルでアイテムを重複除去"""
    seen: set[str] = set()
    out: list[dict] = []
    for item in items:
        url = normalize_url(item.get(url_key, ""))
        title = _safe_text(item.get(title_key, "")).lower()
        key = url or title
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def compact_context(items: Iterable[dict], limit: int = 12) -> str:
    """アイテムリストをコンパクトなテキスト形式に整形"""
    rows = []
    for i, item in enumerate(dedupe_items(items)[:limit], start=1):
        title = _sanitize_prompt_fragment(item.get("title", ""))[:180]
        summary = _sanitize_prompt_fragment(item.get("summary", ""))[:320]
        source = _sanitize_prompt_fragment(item.get("source", ""))
        date = _sanitize_prompt_fragment(item.get("date", ""))
        url = normalize_url(item.get("url", ""))
        rows.append(
            f"[{i}] {title}\nsource: {source}\ndate: {date}\nsummary: {summary}\nurl: {url}"
        )
    return "\n\n".join(rows)


def extract_titles(items: Iterable[dict], limit: int = 15) -> list[str]:
    """アイテムリストからタイトル一覧を抽出"""
    titles: list[str] = []
    for item in dedupe_items(items)[:limit]:
        title = _sanitize_prompt_fragment(item.get("title", ""))[:200]
        if title:
            titles.append(title)
    return titles


from requests.adapters import HTTPAdapter

_TREND_SESSION_LOCAL = threading.local()
_TREND_SESSIONS: set[requests.Session] = set()
_TREND_SESSION_LOCK = threading.Lock()
_TREND_SESSION_EPOCH = 0


class _ThreadSessionGuard:
    """Close a thread-local requests.Session when its owning thread exits."""

    def __init__(self, session: requests.Session) -> None:
        self.session: requests.Session | None = session

    def close(self) -> None:
        sess = self.session
        if sess is None:
            return
        self.session = None
        try:
            with _TREND_SESSION_LOCK:
                _TREND_SESSIONS.discard(sess)
        except Exception:
            pass
        try:
            sess.close()
        except Exception:
            pass

    def __del__(self) -> None:
        self.close()


_MAX_TREND_RESPONSE_BYTES = 2 * 1024 * 1024


@runtime_checkable
class _ChunkedResponse(Protocol):
    """Structural boundary for responses exposing streaming ``iter_content``.

    ``isinstance`` against this runtime-checkable protocol narrows the
    response to its declared ``iter_content(...) -> Iterable[bytes]``
    signature for both static checkers, replacing the ``getattr`` +
    ``callable`` guard whose narrowed callable returns ``object``
    (not iterable). Runtime-checkable protocols only test attribute
    presence, so the existing mock exclusion on the resolved bound method
    is kept below to preserve the non-streaming test-double contract.
    """

    def iter_content(
        self, chunk_size: int = 1, decode_unicode: bool = False
    ) -> Iterable[bytes]: ...


def _trend_header_value(headers: Any, name: str) -> Any:
    """Return header *name* from *headers* regardless of mapping case rules.

    HTTP/1.1 header names are case-insensitive (RFC 7230 3.2), but the mapping
    handed to the callers below is not always normalising: ``requests`` exposes
    ``CaseInsensitiveDict``, while ``_pinned_http_get`` passes
    ``dict(httpx.Headers.items())`` — a plain ``dict`` whose keys are all
    lowercase. A direct ``headers.get("Content-Length")`` therefore returned
    ``None`` on the live pinned path and the declared-size pre-check never ran.
    Look the name up without assuming the mapping's own behaviour: try its
    ``get`` first (works for case-insensitive mappings and mocks), then fall
    back to a case-insensitive scan of ``items()``.
    """
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except (TypeError, ValueError):
            value = None
        if value is not None:
            return value
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    try:
        pairs = items()
    except (TypeError, ValueError):
        return None
    target = name.lower()
    try:
        for key, value in pairs:
            if isinstance(key, str) and key.lower() == target:
                return value
    except TypeError:
        return None
    return None


def _check_trend_header_size(response: Any, max_bytes: int | None = None) -> None:
    """Reject responses whose declared Content-Length exceeds *max_bytes*."""
    limit = _MAX_TREND_RESPONSE_BYTES if max_bytes is None else max_bytes
    headers = getattr(response, "headers", None)
    cl_raw = _trend_header_value(headers, "Content-Length")
    if isinstance(cl_raw, (int, str)) and not isinstance(cl_raw, bool):
        try:
            if int(str(cl_raw).strip()) > limit:
                raise ValueError("Trend response exceeds size limit")
        except ValueError as exc:
            if "exceeds size limit" in str(exc):
                raise


def _check_trend_response_size(response: Any, max_bytes: int | None = None) -> None:
    """Enforce bounded response size while preserving mock compatibility."""
    limit = _MAX_TREND_RESPONSE_BYTES if max_bytes is None else max_bytes
    _check_trend_header_size(response, max_bytes=limit)
    raw_content = getattr(response, "content", None)
    if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > limit:
        raise ValueError("Trend response exceeds size limit")


def _read_bounded_trend_bytes(
    response: Any, max_bytes: int | None = None
) -> bytes | None:
    """Read response body incrementally up to *max_bytes* when streaming is supported.

    Avoids touching ``response.content`` on unconsumed ``requests.Response``
    objects so oversized/chunked payloads abort immediately without buffering
    everything into memory. Returns ``None`` only for non-streaming test doubles.
    """
    limit = _MAX_TREND_RESPONSE_BYTES if max_bytes is None else max_bytes
    _check_trend_header_size(response, max_bytes=limit)
    # A spec'd MagicMock passes isinstance(..., requests.Response), so the
    # mock-type exclusion on the bound method must gate the "real" branch
    # too; otherwise a mock double is streamed (yielding b"") instead of
    # keeping the non-streaming contract.
    _iter_type_name = type(getattr(response, "iter_content", None)).__name__
    _is_mock_iter = _iter_type_name in {
        "MagicMock",
        "Mock",
        "NonCallableMagicMock",
        "AsyncMock",
    }
    is_real_response = isinstance(response, requests.Response) and not _is_mock_iter
    if not is_real_response:
        raw_content = getattr(response, "content", None)
        if isinstance(raw_content, (bytes, bytearray)):
            if len(raw_content) > limit:
                raise ValueError("Trend response exceeds size limit")
            return bytes(raw_content)
    elif getattr(response, "_content_consumed", False):
        raw_content = response.content
        if len(raw_content) > limit:
            raise ValueError("Trend response exceeds size limit")
        return raw_content

    iter_content = None
    has_explicit_iter = False
    if isinstance(response, _ChunkedResponse):
        iter_content = response.iter_content
        has_explicit_iter = callable(iter_content) and not _is_mock_iter
    if iter_content is not None and (is_real_response or has_explicit_iter):
        buf = bytearray()
        for chunk in iter_content(chunk_size=65536):
            if not chunk:
                continue
            if not isinstance(chunk, (bytes, bytearray)):
                return None
            buf.extend(chunk)
            if len(buf) > limit:
                raise ValueError("Trend response exceeds size limit")
        return bytes(buf)

    return None


def _get_trend_session() -> requests.Session:
    """Return a thread-local HTTP session for trend collection."""
    with _TREND_SESSION_LOCK:
        epoch = _TREND_SESSION_EPOCH
    session = getattr(_TREND_SESSION_LOCAL, "session", None)
    if session is not None and getattr(_TREND_SESSION_LOCAL, "epoch", -1) == epoch:
        return session
    prev_guard = getattr(_TREND_SESSION_LOCAL, "guard", None)
    if prev_guard is not None:
        prev_guard.close()
    s = requests.Session()
    s.trust_env = False
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    with _TREND_SESSION_LOCK:
        _TREND_SESSIONS.add(s)
    _TREND_SESSION_LOCAL.session = s
    _TREND_SESSION_LOCAL.epoch = epoch
    _TREND_SESSION_LOCAL.guard = _ThreadSessionGuard(s)
    return s


_ORIG_GET_TREND_SESSION = _get_trend_session
_ORIG_HTTPX_CLIENT = httpx.Client
_ORIG_CREATE_PINNED_TRANSPORT = create_pinned_outbound_httpx_transport
_TREND_HTTPX_CLIENTS: set[httpx.Client] = set()


class _ThreadHttpxClientGuard:
    """Close and untrack a thread-local httpx.Client when its owning thread exits."""

    def __init__(self, client: httpx.Client) -> None:
        self._client: httpx.Client | None = client

    def close(self) -> None:
        client = self._client
        self._client = None
        if client is None:
            return
        with _TREND_SESSION_LOCK:
            _TREND_HTTPX_CLIENTS.discard(client)
        try:
            if not client.is_closed:
                client.close()
        except Exception:
            pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def _get_pooled_pinned_httpx_client() -> httpx.Client:
    """Return a thread-local pinned httpx.Client reused across GET/redirect hops."""
    with _TREND_SESSION_LOCK:
        epoch = _TREND_SESSION_EPOCH
    client: httpx.Client | None = getattr(_TREND_SESSION_LOCAL, "httpx_client", None)
    if (
        client is not None
        and not client.is_closed
        and getattr(_TREND_SESSION_LOCAL, "httpx_epoch", -1) == epoch
    ):
        return client
    prev_guard = getattr(_TREND_SESSION_LOCAL, "httpx_guard", None)
    if prev_guard is not None:
        prev_guard.close()
    elif client is not None:
        with _TREND_SESSION_LOCK:
            _TREND_HTTPX_CLIENTS.discard(client)
        if not client.is_closed:
            try:
                client.close()
            except Exception:
                pass
    new_client = httpx.Client(
        transport=create_pinned_outbound_httpx_transport(strict_public_only=True),
        follow_redirects=False,
        trust_env=False,
    )
    with _TREND_SESSION_LOCK:
        _TREND_HTTPX_CLIENTS.add(new_client)
    _TREND_SESSION_LOCAL.httpx_client = new_client
    _TREND_SESSION_LOCAL.httpx_epoch = epoch
    _TREND_SESSION_LOCAL.httpx_guard = _ThreadHttpxClientGuard(new_client)
    return new_client


def _cleanup_trend_session() -> None:
    global _TREND_SESSION_EPOCH
    _TREND_SESSION_LOCAL.session = None
    _TREND_SESSION_LOCAL.guard = None
    _TREND_SESSION_LOCAL.httpx_client = None
    _TREND_SESSION_LOCAL.httpx_guard = None
    with _TREND_SESSION_LOCK:
        _TREND_SESSION_EPOCH += 1
        sessions = list(_TREND_SESSIONS)
        _TREND_SESSIONS.clear()
        httpx_clients = list(_TREND_HTTPX_CLIENTS)
        _TREND_HTTPX_CLIENTS.clear()
    for s in sessions:
        try:
            s.close()
        except Exception:
            pass
    for hc in httpx_clients:
        try:
            hc.close()
        except Exception:
            pass
    with _GOOGLE_TRENDS_CLIENT_LOCK:
        clients = list(_GOOGLE_TRENDS_CLIENTS.values())
        _GOOGLE_TRENDS_CLIENTS.clear()
    for client in clients:
        _close_google_trends_client(client)


def shutdown_trend_sources(*, wait: bool = False) -> None:
    """Idempotently shut down the trend worker pool before closing HTTP sessions."""
    try:
        _EXECUTOR.shutdown(wait=wait, cancel_futures=True)
    except Exception:
        pass
    _cleanup_trend_session()


atexit.register(shutdown_trend_sources)


class _PinnedTrendResponse(requests.Response):
    """Lightweight requests-compatible response wrapper backed by pinned httpx bytes."""

    def __init__(
        self,
        *,
        status_code: int,
        url: str,
        headers: dict[str, str],
        content: bytes,
        encoding: str | None = None,
    ) -> None:
        super().__init__()
        self.status_code = status_code
        self.url = url
        # ``httpx.Headers`` lowercases every name, and a plain ``dict`` of them
        # keeps that spelling. ``requests.Response.headers`` (the contract this
        # wrapper documents) is case-insensitive instead, so callers read
        # ``.get("Location")`` / ``.get("Content-Length")`` and got ``None``:
        # every pinned redirect failed with "Trend redirect missing Location
        # header" although the header was present, and the declared-size
        # pre-check never ran. Store the same case-insensitive mapping requests
        # exposes so both lookups work regardless of the wire spelling
        # (HTTP/1.1 names are case-insensitive per RFC 7230).
        self.headers = CaseInsensitiveDict(headers)
        self._content = content
        self._content_consumed = True
        self.encoding = encoding or "utf-8"

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"HTTP {self.status_code} error for {self.url}",
                response=self,
            )

    def json(self, **kwargs: Any) -> Any:
        return json.loads(self.text, **kwargs)

    @property
    def text(self) -> str:
        # The pinned transport copies the upstream charset into ``encoding``;
        # an unknown codec must fall back like normal requests responses rather
        # than raising LookupError (empty bodies must not recurse either).
        if not self.content:
            return ""
        return decode_http_response_text(self)

    def close(self) -> None:
        return None


def _pinned_http_get(
    url: str,
    *,
    headers: dict[str, str],
    params: dict | None,
    timeout_pair: tuple[float, float],
) -> _PinnedTrendResponse:
    """Issue a bounded non-redirecting HTTP GET via connect-time strict public IP pinning.

    Transport failures are re-raised as ``requests`` exceptions: every collector in
    this module (and the shared ``_request_json``/``_fetch_rss_feed`` helpers) is
    written against the ``requests`` hierarchy, so a raw ``httpx.ConnectTimeout``
    would slip past those ``except requests.RequestException`` handlers, abort the
    worker, and be reported as an unhandled background-task traceback whenever the
    network merely stalls.
    """
    req_timeout = httpx.Timeout(
        connect=timeout_pair[0],
        read=timeout_pair[1],
        write=timeout_pair[1],
        pool=timeout_pair[0],
    )
    use_pool = (
        httpx.Client is _ORIG_HTTPX_CLIENT
        and create_pinned_outbound_httpx_transport is _ORIG_CREATE_PINNED_TRANSPORT
    )
    try:
        if use_pool:
            client = _get_pooled_pinned_httpx_client()
            stream_ctx = client.stream(
                "GET", url, params=params, headers=headers, timeout=req_timeout
            )
            with stream_ctx as hresp:
                return _read_pinned_httpx_stream(hresp)
        with (
            httpx.Client(
                transport=create_pinned_outbound_httpx_transport(strict_public_only=True),
                timeout=req_timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client,
            client.stream("GET", url, params=params, headers=headers) as hresp,
        ):
            return _read_pinned_httpx_stream(hresp)
    except httpx.TimeoutException as exc:
        raise requests.Timeout(f"{type(exc).__name__}: {exc}") from exc
    except httpx.TransportError as exc:
        raise requests.ConnectionError(f"{type(exc).__name__}: {exc}") from exc
    except httpx.HTTPError as exc:
        raise requests.RequestException(f"{type(exc).__name__}: {exc}") from exc


def _read_pinned_httpx_stream(hresp: httpx.Response) -> _PinnedTrendResponse:
    status = hresp.status_code
    resp_headers = dict(hresp.headers.items())
    if status in (301, 302, 303, 307, 308):
        return _PinnedTrendResponse(
            status_code=status,
            url=str(hresp.url),
            headers=resp_headers,
            content=b"",
            encoding=hresp.encoding,
        )
    _check_trend_header_size(SimpleNamespace(headers=resp_headers))
    buf = bytearray()
    for chunk in hresp.iter_bytes():
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > _MAX_TREND_RESPONSE_BYTES:
            raise ValueError("Trend response exceeds size limit")
    return _PinnedTrendResponse(
        status_code=status,
        url=str(hresp.url),
        headers=resp_headers,
        content=bytes(buf),
        encoding=hresp.encoding,
    )


def _trend_get_with_safe_redirects(
    url: str,
    *,
    headers: dict[str, str],
    params: dict | None = None,
) -> Any:
    if _get_trend_session is _ORIG_GET_TREND_SESSION:
        session: Any = None
        is_real_session = True
    else:
        session = _get_trend_session()
        is_real_session = isinstance(session, requests.Session)
    current_url = _validate_public_http_url(url, check_dns=is_real_session)
    current_params = params
    timeout_pair = (float(TREND_REQUEST_TIMEOUT[0]), float(TREND_REQUEST_TIMEOUT[1]))
    for _hop in range(_MAX_TREND_REDIRECTS + 1):
        resp: Any
        if is_real_session:
            resp = _pinned_http_get(
                current_url,
                headers=headers,
                params=current_params,
                timeout_pair=timeout_pair,
            )
        else:
            resp = session.get(
                current_url,
                params=current_params,
                timeout=timeout_pair,
                headers=headers,
                stream=True,
                allow_redirects=False,
            )
        status = getattr(resp, "status_code", None)
        if isinstance(status, int) and status in (301, 302, 303, 307, 308):
            resp_headers = getattr(resp, "headers", None)
            location = _trend_header_value(resp_headers, "Location")
            close_response_quietly(resp)
            if not isinstance(location, str) or not location.strip():
                raise ValueError("Trend redirect missing Location header")
            if _hop >= _MAX_TREND_REDIRECTS:
                raise ValueError("Trend response exceeded redirect limit")
            current_url = _validate_public_http_url(
                urljoin(current_url, location.strip()),
                check_dns=is_real_session,
            )
            current_params = None
            continue
        return resp
    raise ValueError("Trend response exceeded redirect limit")


def _request_json(
    url: str, params: dict | None = None, headers: dict | None = None
) -> dict[str, Any]:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if isinstance(headers, dict):
        req_headers.update(headers)
    response = None
    try:
        response = _trend_get_with_safe_redirects(url, params=params, headers=req_headers)
        response.raise_for_status()
        body_bytes = _read_bounded_trend_bytes(response)
        if body_bytes is not None:
            try:
                decoded = body_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                encoding = getattr(response, "encoding", None)
                enc = encoding if isinstance(encoding, str) and encoding else "utf-8"
                try:
                    decoded = body_bytes.decode(enc, errors="replace")
                except LookupError:
                    decoded = body_bytes.decode("utf-8", errors="replace")
            data = json.loads(decoded)
        else:
            data = response.json()
        return data if isinstance(data, dict) else {}
    finally:
        close_response_quietly(response)


def _fetch_rss_feed(rss_url: str):
    if feedparser is None:
        raise RuntimeError("feedparser is not installed")
    # Fetch feed body with explicit timeout so one hung feed does not block the whole analysis.
    response = None
    try:
        response = _trend_get_with_safe_redirects(
            rss_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
            },
        )
        response.raise_for_status()
        body_bytes = _read_bounded_trend_bytes(response)
        if body_bytes is not None and (
            body_bytes or isinstance(response, (requests.Response, _PinnedTrendResponse))
        ):
            return feedparser.parse(body_bytes)
        resp_text = getattr(response, "text", "")
        if isinstance(resp_text, str) and (
            len(resp_text) > _MAX_TREND_RESPONSE_BYTES
            or len(resp_text.encode("utf-8", errors="replace")) > _MAX_TREND_RESPONSE_BYTES
        ):
            raise ValueError("Trend RSS response text exceeds size limit")
        return feedparser.parse(resp_text)
    finally:
        close_response_quietly(response)


def _market_key(market: str) -> str:
    return "jp" if market.lower() == "jp" else "us"


def _google_trends_rss_url(market: str) -> str:
    market_key = _market_key(market)
    geo = "JP" if market_key == "jp" else "US"
    return f"https://trends.google.com/trending/rss?geo={geo}"


def _collect_google_trends_rss_items(market: str = "us", limit: int = 10) -> list[dict]:
    """
    Google TrendsのRSSフィードから急上昇ワードを収集します。

    Args:
        market: 対象市場 ("us" または "jp")。
        limit: 収集する最大アイテム数。

    Returns:
        収集されたトレンド項目のリスト。
    """
    if feedparser is None:
        logger.warning("feedparser is not installed; Google Trends RSS collection is disabled")
        return []

    market_key = _market_key(market)
    items: list[dict] = []
    try:
        feed = _fetch_rss_feed(_google_trends_rss_url(market_key))
        feed_title = (
            _safe_text(getattr(feed.feed, "title", "Daily Search Trends")) or "Daily Search Trends"
        )
        for entry in getattr(feed, "entries", [])[:limit]:
            title = _safe_text(entry.get("title"))
            if not title:
                continue
            metadata = {}
            approx_traffic = _safe_text(
                entry.get("ht_approx_traffic") or entry.get("approx_traffic")
            )
            if approx_traffic:
                metadata["approx_traffic"] = approx_traffic
            news_item_title = _safe_text(
                entry.get("ht_news_item_title") or entry.get("news_item_title")
            )
            if news_item_title:
                metadata["news_item_title"] = news_item_title
            news_item_source = _safe_text(
                entry.get("ht_news_item_source") or entry.get("news_item_source")
            )
            if news_item_source:
                metadata["news_item_source"] = news_item_source
            news_item_url = _safe_text(entry.get("ht_news_item_url") or entry.get("news_item_url"))
            if news_item_url:
                metadata["news_item_url"] = news_item_url
            items.append(
                make_item(
                    "trend",
                    title,
                    summary=_safe_text(
                        entry.get("summary")
                        or entry.get("description")
                        or f"google_trends market={market_key}"
                    ),
                    url=news_item_url or _safe_text(entry.get("link")),
                    source=feed_title,
                    date=_safe_text(entry.get("published") or entry.get("updated")),
                    metadata=metadata,
                )
            )
    except (requests.RequestException, ValueError, AttributeError, RuntimeError) as exc:
        logger.warning("Google Trends RSS collection failed (%s): %s", market_key, exc)
    return dedupe_items(items)[:limit]


def collect_google_trends_rss_items(market: str = "us", count: int = 10) -> list[dict]:
    """
    Google TrendsのRSSフィードから急上昇ワードを収集する外部用関数。
    """
    return _collect_google_trends_rss_items(market, limit=count)


def _dataframe_first_column_values(df, limit: int = 10) -> list[str]:
    if df is None:
        return []
    try:
        if getattr(df, "empty", False):
            return []
        first_column = df.columns[0]
        values = []
        for value in df[first_column].tolist()[:limit]:
            text = _safe_text(value)
            if text:
                values.append(text)
        return values
    except (AttributeError, IndexError, TypeError):
        return []


def _trend_queries_for_keyword(keyword: str, market: str, limit: int = 5) -> list[str]:
    if not _safe_text(keyword):
        return []
    if TrendReq is None:
        return []

    global _GOOGLE_TRENDS_LAST_CALL

    try:
        delay = 0.0
        with _GOOGLE_TRENDS_LOCK:
            if _is_collection_deadline_exceeded():
                return []
            now = time.time()
            if _GOOGLE_TRENDS_LAST_CALL > now + _GOOGLE_TRENDS_MAX_SKEW_SEC:
                logger.warning(
                    "Google Trends pacing clock moved backwards; re-anchoring reservation"
                )
                _GOOGLE_TRENDS_LAST_CALL = now
            start_time = max(_GOOGLE_TRENDS_LAST_CALL + _GOOGLE_TRENDS_MIN_INTERVAL, now)
            delay = max(0.0, start_time - now)
            if delay > 0:
                deadline = _current_collection_deadline()
                if deadline is not None and (time.monotonic() + delay) >= deadline:
                    return []
            _GOOGLE_TRENDS_LAST_CALL = start_time

        if delay > 0:
            if time.sleep is not _REAL_TIME_SLEEP:
                time.sleep(delay)
            else:
                try:
                    from app_state import app_state as _app_state

                    shutdown_ev = getattr(
                        getattr(_app_state, "execution", None), "shutdown_event", None
                    )
                except Exception:
                    shutdown_ev = None
                if shutdown_ev is not None:
                    shutdown_ev.wait(delay)
                    if shutdown_ev.is_set():
                        return []
                else:
                    time.sleep(delay)

        deadline = _current_collection_deadline()
        lock_acquired = False
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return []
            lock_acquired = _GOOGLE_TRENDS_CLIENT_CALL_LOCK.acquire(timeout=rem)
            if not lock_acquired:
                return []
        else:
            lock_acquired = _GOOGLE_TRENDS_CLIENT_CALL_LOCK.acquire()

        evicted_client: Any = None
        try:
            try:
                if _is_collection_deadline_exceeded():
                    return []
                pytrends = _google_trends_client(market)
                suggestions = pytrends.suggestions(keyword) or []
                out: list[str] = []
                try:
                    for entry in suggestions:
                        title = _sanitize_prompt_fragment(entry.get("title"))[:200]
                        if title and title not in out:
                            out.append(title)
                        if len(out) >= limit:
                            return out

                    if _is_collection_deadline_exceeded():
                        return out[:limit]

                    try:
                        market_key = _market_key(market)
                        geo = "JP" if market_key == "jp" else "US"
                        pytrends.build_payload([keyword], geo=geo, timeframe="today 12-m")
                        related = pytrends.related_queries() or {}
                        related_data: dict[str, Any] = related.get(keyword) or next(
                            iter(related.values()), {}
                        )
                        for key in ("top", "rising"):
                            df = related_data.get(key)
                            if df is None or getattr(df, "empty", True):
                                continue
                            for value in df.iloc[:, 0].tolist():
                                text = _sanitize_prompt_fragment(value)[:200]
                                if text and text not in out:
                                    out.append(text)
                                if len(out) >= limit:
                                    return out
                    except (AttributeError, KeyError, TypeError, ValueError):
                        pass

                    return out[:limit]
                finally:
                    with _GOOGLE_TRENDS_LOCK:
                        _GOOGLE_TRENDS_LAST_CALL = max(_GOOGLE_TRENDS_LAST_CALL, time.time())
            except Exception:
                # Pop failing client while still holding CALL_LOCK so waiting threads
                # cannot acquire a broken session before replacement; close outside locks.
                evicted_client = _pop_google_trends_client(_market_key(market))
                raise
            finally:
                if lock_acquired:
                    _GOOGLE_TRENDS_CLIENT_CALL_LOCK.release()
        finally:
            if evicted_client is not None:
                _close_google_trends_client(evicted_client)
    except Exception as exc:
        is_expected = isinstance(
            exc,
            (RuntimeError, ValueError, KeyError, AttributeError, requests.RequestException),
        ) or (
            _pytrends_exceptions is not None
            and isinstance(
                exc,
                (
                    _pytrends_exceptions.ResponseError,
                    _pytrends_exceptions.TooManyRequestsError,
                ),
            )
        )
        if is_expected:
            with _GOOGLE_TRENDS_LOCK:
                _GOOGLE_TRENDS_LAST_CALL = max(_GOOGLE_TRENDS_LAST_CALL, time.time())
            logger.debug("Google Trends keyword lookup failed for %s: %s", keyword, exc)
            return []
        raise


def collect_google_trends_items(
    market: str = "us", count: int = 10, enabled: bool = False
) -> list[dict]:
    """
    市場全体のトレンドを収集します（現在はRSSソースのみ）。
    """
    market_key = _market_key(market)
    if not enabled:
        logger.info("Google Trends collection is disabled by default (market=%s)", market_key)
        return []
    return collect_google_trends_rss_items(market_key, count=count)


def collect_google_trends_keyword_items(
    keyword: str, market: str = "us", limit: int = 5
) -> list[dict]:
    """指定キーワードのGoogle Trends関連語を収集"""
    if int(limit) <= 0 or not _safe_text(keyword):
        return []
    items: list[dict] = []
    for title in _trend_queries_for_keyword(keyword, market, limit=limit):
        clean_title = _safe_text(title)
        if not clean_title:
            continue
        items.append(
            make_item(
                "trend",
                clean_title,
                summary=f"google_trends keyword={_safe_text(keyword)} market={_market_key(market)}",
                url=f"https://trends.google.com/trends/explore?q={quote_plus(clean_title)}",
                source="google_trends",
            )
        )
    return dedupe_items(items)[:limit]


def collect_rss_items(
    feed_urls: Iterable[str], feed_source: str = "rss", max_per_feed: int = 4
) -> list[dict]:
    """
    複数のRSSフィードからニュース記事を収集します。

    Args:
        feed_urls: フィードURLのリスト。
        feed_source: データソースの識別名。
        max_per_feed: フィードあたりの最大収集数。
    """
    if feedparser is None:
        logger.warning("feedparser is not installed; RSS collection is disabled")
        return []

    items: list[dict] = []
    for feed_url in list(feed_urls):
        try:
            feed = _fetch_rss_feed(feed_url)
            feed_title = _safe_text(getattr(feed.feed, "title", feed_source)) or feed_source
            for entry in getattr(feed, "entries", [])[:max_per_feed]:
                title = _safe_text(entry.get("title"))
                if not title:
                    continue
                items.append(
                    make_item(
                        "news",
                        title,
                        summary=_safe_text(
                            entry.get("summary") or entry.get("description") or feed_title
                        ),
                        url=_safe_text(entry.get("link")),
                        source=feed_title,
                        date=_safe_text(entry.get("published") or entry.get("updated")),
                        metadata={"feed_url": feed_url},
                    )
                )
        except (requests.RequestException, ValueError, AttributeError, RuntimeError) as exc:
            logger.debug("RSS fetch failed (%s): %s", feed_url, exc)
    return dedupe_items(items)


def collect_yahoo_news_rss_items(market: str = "us", count: int = 8) -> list[dict]:
    """
    Yahoo NewsのRSSから市場ニュースを収集します。
    """
    market_key = _market_key(market)
    feed_urls = YAHOO_NEWS_RSS_FEEDS.get(market_key) or YAHOO_NEWS_RSS_FEEDS["us"]
    max_per_feed = max(1, math.ceil(count / max(1, len(feed_urls))))
    items = collect_rss_items(
        feed_urls,
        feed_source="yahoo_news",
        max_per_feed=max_per_feed,
    )
    return dedupe_items(items)[:count]


def _iter_reddit_post_dicts(payload: Any, limit: int) -> list[dict]:
    """Extract dict entries from Reddit listing JSON, tolerating null/non-dict shapes."""
    data_obj = payload.get("data") if isinstance(payload, dict) else None
    children = data_obj.get("children") if isinstance(data_obj, dict) else None
    if not isinstance(children, list):
        return []
    posts: list[dict] = []
    for child in children[:limit]:
        data = child.get("data") if isinstance(child, dict) else None
        if isinstance(data, dict):
            posts.append(data)
    return posts


def collect_reddit_hot_items(market: str = "us", limit_per_subreddit: int = 5) -> list[dict]:
    """
    Redditの特定サブレディットからHotな投稿を収集します。
    """
    items: list[dict] = []
    subreddits = REDDIT_MARKET_SUBREDDITS[_market_key(market)]
    for subreddit in subreddits:
        if _is_collection_deadline_exceeded():
            break
        url = f"https://www.reddit.com/r/{subreddit}/hot.json?limit={limit_per_subreddit}"
        try:
            payload = _request_json_retry_on_429(url, headers={"User-Agent": REDDIT_USER_AGENT})
            for data in _iter_reddit_post_dicts(payload, limit_per_subreddit):
                title = _safe_text(data.get("title"))
                if not title:
                    continue
                permalink = _safe_text(data.get("permalink"))
                post_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else ""
                items.append(
                    make_item(
                        "social",
                        title,
                        summary=_safe_text(
                            data.get("selftext") or data.get("subreddit_name_prefixed")
                        ),
                        url=post_url,
                        source=f"reddit:{subreddit}",
                        date=str(data.get("created_utc", "")),
                        metadata={
                            "score": data.get("score"),
                            "comments": data.get("num_comments"),
                        },
                    )
                )
        except (requests.RequestException, ValueError, KeyError, RuntimeError) as exc:
            logger.debug("Reddit hot fetch failed (%s): %s", subreddit, exc)
    return dedupe_items(items)


def collect_reddit_search_items(
    queries: Iterable[str], market: str = "us", limit_per_query: int = 4
) -> list[dict]:
    """Redditでクエリ検索して投稿を収集"""
    items: list[dict] = []
    subreddits = REDDIT_SEARCH_SUBREDDITS[_market_key(market)][:TREND_REDDIT_SEARCH_SUBREDDIT_LIMIT]
    for query in list(queries)[:TREND_REDDIT_SEARCH_QUERY_LIMIT]:
        if _is_collection_deadline_exceeded():
            break
        for subreddit in subreddits:
            if _is_collection_deadline_exceeded():
                break
            url = (
                f"https://www.reddit.com/r/{subreddit}/search.json?"
                f"q={quote_plus(query)}&restrict_sr=1&sort=hot&t=month&limit={limit_per_query}"
            )
            try:
                payload = _request_json_retry_on_429(url, headers={"User-Agent": REDDIT_USER_AGENT})
                for data in _iter_reddit_post_dicts(payload, limit_per_query):
                    title = _safe_text(data.get("title"))
                    if not title:
                        continue
                    permalink = _safe_text(data.get("permalink"))
                    post_url = (
                        f"https://www.reddit.com{permalink}" if permalink.startswith("/") else ""
                    )
                    items.append(
                        make_item(
                            "social",
                            title,
                            summary=_safe_text(data.get("selftext") or query),
                            url=post_url,
                            source=f"reddit:{subreddit}",
                            date=str(data.get("created_utc", "")),
                            metadata={
                                "score": data.get("score"),
                                "comments": data.get("num_comments"),
                            },
                        )
                    )
            except (
                requests.RequestException,
                ValueError,
                KeyError,
                RuntimeError,
            ) as exc:
                logger.debug("Reddit search failed (%s / %s): %s", subreddit, query, exc)
    return dedupe_items(items)


def _request_json_retry_on_429(
    url: str, params: dict | None = None, headers: dict | None = None
) -> dict:
    try:
        return _request_json(url, params=params, headers=headers)
    except requests.HTTPError as exc:
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) != 429:
            raise

        # Second attempt with exponential backoff and jitter for rate limited requests
        backoff = 2.0 + random.SystemRandom().random()
        deadline = _current_collection_deadline()
        if deadline is not None and (time.monotonic() + backoff) >= deadline:
            raise
        logger.debug("Request rate limited (429); applying backoff. url=%s", url)
        time.sleep(backoff)
        try:
            return _request_json(url, params=params, headers=headers)
        except requests.HTTPError as exc2:
            if getattr(getattr(exc2, "response", None), "status_code", None) == 429:
                logger.warning("Rate limit persists after retry; skipping. url=%s", url)
                raise
            raise


def _wikipedia_project(market: str) -> str:
    """市場に応じたWikipediaプロジェクトドメインを返す"""
    return WIKIPEDIA_PROJECT[_market_key(market)]


def collect_wikipedia_top_items(market: str = "us", limit: int = 10) -> list[dict]:
    """Wikipediaのページビュー上位記事を収集する"""
    market_key = _market_key(market)
    project = _wikipedia_project(market_key)
    yesterday = datetime.now(UTC) - timedelta(days=1)
    url = (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
        f"{project}/all-access/{yesterday:%Y/%m/%d}"
    )
    items: list[dict] = []
    try:
        payload = _request_json(url)
        payload_items = payload.get("items") if isinstance(payload, dict) else None
        top_item = payload_items[0] if isinstance(payload_items, list) and payload_items else {}
        articles = top_item.get("articles", []) if isinstance(top_item, dict) else []
        if not isinstance(articles, list):
            articles = []
        for article in articles[:limit]:
            if not isinstance(article, dict):
                continue
            title = _safe_text(article.get("article"))
            if not title or title in (
                "Main_Page",
                "メインページ",
                "特別:検索",
                "Special:Search",
                "-",
            ):
                continue
            items.append(
                make_item(
                    "reference",
                    title.replace("_", " "),
                    summary=f"wikipedia pageviews project={project} views={article.get('views')}",
                    url=f"https://{project}/wiki/{quote_plus(title)}",
                    source="wikipedia_pageviews",
                    metadata={"views": article.get("views")},
                )
            )
    except (
        requests.RequestException,
        ValueError,
        KeyError,
        IndexError,
        AttributeError,
    ) as exc:
        logger.debug("Wikipedia top pageviews failed (%s): %s", market_key, exc)
    return dedupe_items(items)


def collect_wikipedia_search_items(
    queries: Iterable[str], market: str = "us", limit_per_query: int = 2
) -> list[dict]:
    """Wikipediaでクエリ検索して記事を収集"""
    market_key = _market_key(market)
    project = _wikipedia_project(market_key)
    items: list[dict] = []
    for query in queries:
        if _is_collection_deadline_exceeded():
            break
        try:
            search_payload = _request_json(
                f"https://{project}/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "format": "json",
                    "srlimit": limit_per_query,
                },
            )
            query_data = search_payload.get("query") if isinstance(search_payload, dict) else None
            search_results = query_data.get("search") if isinstance(query_data, dict) else None
            if not isinstance(search_results, list):
                continue
            for entry in search_results[:limit_per_query]:
                if not isinstance(entry, dict):
                    continue
                title = _safe_text(entry.get("title"))
                if not title:
                    continue
                summary = _safe_text(entry.get("snippet"))
                page_url = f"https://{project}/wiki/{quote_plus(title.replace(' ', '_'))}"
                items.append(
                    make_item(
                        "reference",
                        title,
                        summary=summary,
                        url=page_url,
                        source="wikipedia_search",
                    )
                )
        except (requests.RequestException, ValueError, KeyError, AttributeError) as exc:
            logger.debug("Wikipedia search failed (%s): %s", query, exc)
    return dedupe_items(items)


def _gdelt_query_url(query: str, market: str) -> str:
    """GDELT APIのクエリURLを生成"""
    market_key = _market_key(market)
    lang = "japanese" if market_key == "jp" else "english"
    return (
        "https://api.gdeltproject.org/api/v2/doc/doc?"
        f"query={quote_plus(query)}&mode=ArtList&maxrecords=10"
        f"&format=json&sort=HybridRel&lang={lang}"
    )


def collect_gdelt_items(
    queries: Iterable[str], market: str = "us", max_per_query: int = 4
) -> list[dict]:
    """GDELT APIからニュース記事を収集する"""
    items: list[dict] = []
    for query in queries:
        if _is_collection_deadline_exceeded():
            break
        try:
            payload = _request_json(_gdelt_query_url(query, market))
            raw_articles = payload.get("articles") if isinstance(payload, dict) else None
            articles = raw_articles if isinstance(raw_articles, list) else []
            for article in articles[:max_per_query]:
                if not isinstance(article, dict):
                    continue
                title = _safe_text(article.get("title"))
                url = _safe_text(article.get("url"))
                if not title and not url:
                    continue
                items.append(
                    make_item(
                        "news",
                        title or url,
                        summary=_safe_text(
                            article.get("seendate") or article.get("sourceCountry") or query
                        ),
                        url=url,
                        source=_safe_text(
                            article.get("domain") or article.get("sourceCountry") or "gdelt"
                        ),
                        date=_safe_text(article.get("seendate")),
                        metadata={
                            "language": article.get("language"),
                            "sourcecountry": article.get("sourceCountry"),
                        },
                    )
                )
        except (requests.Timeout, requests.ConnectionError) as exc:
            logger.debug(
                "GDELT fetch timed out or connection error (%s): %s; skipping remaining queries",
                query,
                exc,
            )
            break
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (429, 503, 504):
                logger.debug(
                    "GDELT fetch throttled/unavailable (%s, status=%s); skipping remaining queries",
                    query,
                    status,
                )
                break
            logger.debug("GDELT fetch failed (%s): %s", query, exc)
        except (requests.RequestException, ValueError, KeyError, AttributeError) as exc:
            logger.debug("GDELT fetch failed (%s): %s", query, exc)
    return dedupe_items(items)


def market_queries(market: str = "us") -> list[str]:
    """Get generalized search queries for a market."""
    return list(QueryTemplates.get_market_queries(market))


def symbol_queries(symbol: str, name: str, market: str = "us") -> list[str]:
    """Get specific search queries for a given stock symbol and name."""
    return list(QueryTemplates.get_symbol_queries(symbol, name, market))


def collect_market_trending_items(market: str = "us", count: int = 10) -> list[dict]:
    """Collect trending items for a market from various generic sources."""
    market_key = _market_key(market)
    queries = market_queries(market_key)[:4]
    items: list[dict] = []
    tasks: list[Future[Any]] = []

    try:
        deadline = time.monotonic() + TREND_SOURCE_RESULT_TIMEOUT_SEC
        _submit_trend_task(
            tasks, collect_google_trends_rss_items, market_key, count, deadline=deadline
        )
        _submit_trend_task(
            tasks,
            collect_reddit_hot_items,
            market_key,
            max(2, count // 3 or 1),
            deadline=deadline,
        )
        _submit_trend_task(
            tasks,
            collect_wikipedia_top_items,
            market_key,
            max(2, count // 2 or 1),
            deadline=deadline,
        )
        _submit_trend_task(
            tasks, collect_gdelt_items, queries, market_key, 2, deadline=deadline
        )

        done, not_done = wait(tasks, timeout=TREND_SOURCE_RESULT_TIMEOUT_SEC)
        for fut in not_done:
            fut.cancel()

        _exc_types = (Exception,)
        for fut in done:
            try:
                items.extend(fut.result() or [])
            except _exc_types as exc:
                logger.debug("Market trending source failed (market=%s): %s", market_key, exc)

        if not_done:
            logger.debug(
                "Market trending source timeout (market=%s, timed_out=%s)",
                market_key,
                len(not_done),
            )

    except Exception:
        logger.debug("Market trending collection aborted (market=%s)", market_key)

    return dedupe_items(items)


def collect_market_news_items(market: str = "us") -> list[dict]:
    """Collect broad market news items from various sources."""
    market_key = _market_key(market)
    queries = market_queries(market_key)[:4]
    items: list[dict] = []
    tasks: list[Future[Any]] = []
    try:
        deadline = time.monotonic() + TREND_SOURCE_RESULT_TIMEOUT_SEC
        _submit_trend_task(tasks, collect_yahoo_news_rss_items, market_key, 8, deadline=deadline)
        _submit_trend_task(tasks, collect_reddit_hot_items, market_key, 4, deadline=deadline)
        _submit_trend_task(tasks, collect_wikipedia_top_items, market_key, 4, deadline=deadline)
        _submit_trend_task(tasks, collect_gdelt_items, queries, market_key, 2, deadline=deadline)
        done, not_done = wait(tasks, timeout=TREND_SOURCE_RESULT_TIMEOUT_SEC)
        for fut in not_done:
            fut.cancel()
        for fut in done:
            try:
                items.extend(fut.result() or [])
            except Exception as exc:
                logger.debug("Market news source failed (market=%s): %s", market_key, exc)
    except Exception:
        logger.debug("Market news collection aborted (market=%s)", market_key)
    return dedupe_items(items)


def collect_market_news_items_fast(market: str = "us") -> list[dict]:
    """Quickly collect core market news items from limited sources."""
    market_key = _market_key(market)
    queries = market_queries(market_key)[:2]
    items: list[dict] = []
    tasks: list[Future[Any]] = []
    try:
        deadline = time.monotonic() + TREND_SOURCE_RESULT_TIMEOUT_SEC
        _submit_trend_task(tasks, collect_yahoo_news_rss_items, market_key, 4, deadline=deadline)
        _submit_trend_task(tasks, collect_gdelt_items, queries, market_key, 1, deadline=deadline)
        done, not_done = wait(tasks, timeout=TREND_SOURCE_RESULT_TIMEOUT_SEC)
        for fut in not_done:
            fut.cancel()
        for fut in done:
            try:
                items.extend(fut.result() or [])
            except Exception as exc:
                logger.debug("Fast market news source failed (market=%s): %s", market_key, exc)
    except Exception:
        logger.debug("Fast market news collection aborted (market=%s)", market_key)
    return dedupe_items(items)


def collect_symbol_research_items(symbol: str, name: str, market: str = "us") -> list[dict]:
    """Collect specific research items for a given symbol."""
    market_key = _market_key(market)
    queries = symbol_queries(symbol, name, market_key)[:TREND_SYMBOL_QUERY_LIMIT]
    items: list[dict] = []
    tasks: list[Future[Any]] = []
    try:
        deadline = time.monotonic() + TREND_SOURCE_RESULT_TIMEOUT_SEC
        if _safe_text(name):
            _submit_trend_task(
                tasks, collect_google_trends_keyword_items, name, market_key, 5, deadline=deadline
            )
        if symbol and symbol != name:
            _submit_trend_task(
                tasks,
                collect_google_trends_keyword_items,
                symbol,
                market_key,
                3,
                deadline=deadline,
            )

        _submit_trend_task(
            tasks, collect_reddit_search_items, queries, market_key, 2, deadline=deadline
        )
        wiki_keywords = [q for q in dict.fromkeys([_safe_text(name), _safe_text(symbol)]) if q]
        if wiki_keywords:
            _submit_trend_task(
                tasks,
                collect_wikipedia_search_items,
                wiki_keywords,
                market_key,
                2,
                deadline=deadline,
            )
        _submit_trend_task(tasks, collect_gdelt_items, queries, market_key, 2, deadline=deadline)

        done, not_done = wait(tasks, timeout=TREND_SOURCE_RESULT_TIMEOUT_SEC)
        for future in not_done:
            future.cancel()
        for future in done:
            try:
                items.extend(future.result() or [])
            except Exception as exc:
                is_expected = isinstance(
                    exc,
                    (RuntimeError, ValueError, KeyError, AttributeError, requests.RequestException),
                ) or (
                    _pytrends_exceptions is not None
                    and isinstance(
                        exc,
                        (
                            _pytrends_exceptions.ResponseError,
                            _pytrends_exceptions.TooManyRequestsError,
                        ),
                    )
                )
                if is_expected:
                    logger.debug("Symbol research source failed (%s): %s", symbol, exc)
                else:
                    # An unexpected source failure must not discard the items
                    # already collected from other sources for this symbol.
                    logger.warning(
                        "Unexpected symbol research source failure (%s): %s",
                        symbol,
                        exc,
                        exc_info=True,
                    )

        if not_done:
            logger.debug(
                "Symbol research source timeout (market=%s, symbol=%s, timed_out=%s)",
                market_key,
                symbol,
                len(not_done),
            )
    except Exception as exc:
        logger.debug(
            "Symbol research collection aborted (symbol=%s, market=%s): %s",
            symbol,
            market_key,
            exc,
        )
    return dedupe_items(items)


def collect_market_news_context(market: str = "us") -> str:
    """Format market news items into a compact context string."""
    return compact_context(collect_market_news_items(market), limit=14)


def collect_symbol_research_context(symbol: str, name: str, market: str = "us") -> str:
    """Format symbol research items into a compact context string."""
    return compact_context(collect_symbol_research_items(symbol, name, market), limit=14)


def collect_market_trending_titles(market: str = "us", count: int = 15) -> list[str]:
    """Extract titles of trending topics for a given market."""
    return extract_titles(collect_market_trending_items(market, count=count), limit=count)
