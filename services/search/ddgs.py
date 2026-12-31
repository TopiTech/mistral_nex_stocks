import logging
import math
import os
import queue
import random
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextvars import ContextVar
from typing import Any

from ddgs import DDGS

# Monkeypatch ddgs.engines.yahoo_news.extract_url to handle direct Yahoo News URLs
try:
    from urllib.parse import unquote_plus

    import ddgs.engines.yahoo_news

    def _extract_url_safe(u: str) -> str:
        """Sanitize URL safely without raising IndexError for direct Yahoo URLs."""
        if "/RU=" in u:
            try:
                url = u.split("/RU=", 1)[1].split("/RK=", 1)[0].split("/RS=", 1)[0]
                return unquote_plus(url)
            except Exception:  # nosec B110
                pass
        return u

    ddgs.engines.yahoo_news.extract_url = _extract_url_safe
except Exception as e:
    logging.getLogger(__name__).debug("Failed to patch ddgs yahoo news extract_url: %s", e)

import trend_sources as ts
from utils.env_helpers import _env_int
from utils.normalization import normalize_search_limit
from utils.threading import DaemonThreadPoolExecutor

logger = logging.getLogger(__name__)

_REAL_TIME_SLEEP = time.sleep


def _wait_retry_delay(delay: float, cancel_event: threading.Event | None) -> bool:
    """Sleep between DDGS attempts; return True when canceled or shutting down.

    W6-L3: the retry backoff used a bare time.sleep when no caller cancel_event
    was supplied, so process shutdown could not interrupt it. Prefer the
    caller's event, then the app shutdown event, while still honoring tests
    that monkeypatch time.sleep.
    """
    if cancel_event is not None:
        return cancel_event.wait(delay)
    shutdown_event = None
    try:
        from app_state import app_state

        shutdown_event = app_state.execution.shutdown_event
    except Exception:
        shutdown_event = None
    if isinstance(shutdown_event, threading.Event):
        if time.sleep is _REAL_TIME_SLEEP:
            return shutdown_event.wait(delay)
        time.sleep(delay)
        return shutdown_event.is_set()
    time.sleep(delay)
    return False


_DDGS_EXEC_CONTROL: ContextVar[tuple[float, threading.Event] | None] = ContextVar(
    "ddgs_exec_control", default=None
)
_DDGS_SEARCH_POOL_LOCK = threading.Lock()
_DDGS_SEARCH_MAX_WORKERS = 3
_DDGS_SEARCH_MAX_QUEUE_SIZE = 30


def _create_ddgs_search_pool() -> DaemonThreadPoolExecutor:
    return DaemonThreadPoolExecutor(
        max_workers=_DDGS_SEARCH_MAX_WORKERS,
        max_queue_size=_DDGS_SEARCH_MAX_QUEUE_SIZE,
        thread_name_prefix="ddgs_search",
    )


_DDGS_SEARCH_POOL: DaemonThreadPoolExecutor | None = _create_ddgs_search_pool()


def _get_ddgs_search_pool() -> DaemonThreadPoolExecutor:
    """Return the live process-wide pool, recreating it after app teardown or shutdown."""
    global _DDGS_SEARCH_POOL
    with _DDGS_SEARCH_POOL_LOCK:
        if _DDGS_SEARCH_POOL is None:
            _DDGS_SEARCH_POOL = _create_ddgs_search_pool()
        return _DDGS_SEARCH_POOL


def shutdown_ddgs_pool(wait: bool = False) -> None:
    """Shut down the module-level DDGS search thread pool during application shutdown."""
    global _DDGS_SEARCH_POOL
    with _DDGS_SEARCH_POOL_LOCK:
        pool = _DDGS_SEARCH_POOL
        _DDGS_SEARCH_POOL = None
    if pool is None:
        return
    try:
        pool.shutdown(wait=wait, cancel_futures=not wait)
    except TypeError:
        pool.shutdown(wait=wait)
    except Exception as exc:
        logger.debug("Failed to shut down ddgs search pool: %s", exc)

MAX_DDGS_QUERY_LEN = 500
MAX_DDGS_QUERY_BYTES = 1000

# Reliable default search backends:
# Text: prioritize yahoo, duckduckgo, brave (avoid grokipedia TLS issues and mojeek timeouts;
#       "google" was removed from ddgs 9.x text engines, so requesting it logs a warning)
# News: prioritize bing, yahoo, duckduckgo (bing is the most reliable news backend in ddgs)
DEFAULT_DDGS_BACKENDS_TEXT = "yahoo,duckduckgo,brave"
DEFAULT_DDGS_BACKENDS_NEWS = "bing,yahoo,duckduckgo"


class _DDGSAvailabilityTracker:
    """Thread-safe tracker for DDGS health and consecutive failure detection.

    Scraping failures are normal and expected, so they are logged as INFO.
    Only when failures consecutively exceed threshold (meaning DDGS is completely
    unavailable) does it emit an ERROR log.
    """

    def __init__(self, max_consecutive_failures: int = 10):
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._is_unavailable = False
        self._max_consecutive_failures = max_consecutive_failures

    def get_threshold(self) -> int:
        return _env_int("DDGS_MAX_CONSECUTIVE_FAILURES", self._max_consecutive_failures, 1, 100)

    def record_success(self) -> None:
        with self._lock:
            if self._is_unavailable:
                logger.info("DDGS service has recovered and is now functional.")
                self._is_unavailable = False
            self._consecutive_failures = 0

    def record_failure(self, context: str, exc: BaseException) -> None:
        with self._lock:
            self._consecutive_failures += 1
            threshold = self.get_threshold()
            if self._consecutive_failures >= threshold:
                if not self._is_unavailable:
                    self._is_unavailable = True
                    logger.error(
                        "DDGS is completely unavailable: %d consecutive failures context=%s error_type=%s",
                        self._consecutive_failures,
                        context,
                        type(exc).__name__,
                    )
                else:
                    logger.info(
                        "DDGS remains unavailable consecutive_failures=%d context=%s error_type=%s",
                        self._consecutive_failures,
                        context,
                        type(exc).__name__,
                    )
            else:
                logger.info(
                    "DDGS %s failed consecutive=%d/%d error_type=%s",
                    context,
                    self._consecutive_failures,
                    threshold,
                    type(exc).__name__,
                )

    @property
    def is_unavailable(self) -> bool:
        with self._lock:
            return self._is_unavailable

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    def reset_for_testing(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._is_unavailable = False


_availability_tracker = _DDGSAvailabilityTracker()


def _get_ddgs_timeout() -> int:
    """Read DDGS timeout with validation so malformed env values cannot crash search."""
    return _env_int("DDGS_TIMEOUT", 5, 1, 60)


def _available_ddgs_backends(category: str) -> set[str]:
    """Return the backend names the installed ddgs package supports for a category."""
    try:
        from ddgs.engines import ENGINES

        return set(ENGINES.get(category, {}).keys())
    except Exception:
        return set()


def _filter_known_backends(category: str, backends: str) -> str:
    """Drop backend names the installed ddgs no longer ships.

    ddgs logs a WARNING for every unknown name (e.g. "google" after it was
    removed from the text engines), so validate against the installed engine
    registry before passing the list to DDGS.
    """
    names = [name.strip() for name in str(backends or "").split(",") if name.strip()]
    if not names:
        return ""
    available = _available_ddgs_backends(category)
    if not available:
        return ",".join(names)
    valid: list[str] = []
    unknown: list[str] = []
    for name in names:
        if name in ("auto", "all") or name in available:
            valid.append(name)
        elif name not in unknown:
            unknown.append(name)
    if unknown:
        logger.debug(
            "Ignoring unsupported ddgs backends category=%s unsupported=%s",
            category,
            ",".join(unknown),
        )
    if not valid:
        return "auto"
    return ",".join(dict.fromkeys(valid))


def _get_ddgs_backends(category: str = "text") -> str:
    """Get comma-separated backend list from env or safe defaults.

    Excludes known problematic engines (like grokipedia which throws TLS
    IllegalParameter, and mojeek which times out) and any backend name the
    installed ddgs package does not provide.
    """
    if category == "news":
        val = os.environ.get("DDGS_BACKENDS_NEWS", "").strip()
        return _filter_known_backends(category, val or DEFAULT_DDGS_BACKENDS_NEWS)
    val = os.environ.get("DDGS_BACKENDS_TEXT", "").strip()
    return _filter_known_backends(category, val or DEFAULT_DDGS_BACKENDS_TEXT)


def _sanitize_ddgs_query(
    query: Any, max_chars: int = MAX_DDGS_QUERY_LEN, max_bytes: int = MAX_DDGS_QUERY_BYTES
) -> str:
    """Normalize and safely truncate DDGS query by character and UTF-8 byte length."""
    normalized = " ".join(str(query or "").split())
    if len(normalized) > max_chars:
        logger.warning(
            "DDGS query truncated from %d to %d chars",
            len(normalized),
            max_chars,
        )
        normalized = normalized[:max_chars]

    encoded = normalized.encode("utf-8")
    if len(encoded) > max_bytes:
        trimmed = encoded[:max_bytes].decode("utf-8", errors="ignore")
        logger.warning(
            "DDGS query byte length truncated from %d to %d bytes",
            len(encoded),
            len(trimmed.encode("utf-8")),
        )
        normalized = trimmed.rstrip()

    return normalized


def ddgs_news_search(
    query,
    region="us-en",
    timelimit="d",
    max_results=8,
    ddgs_session=None,
    backend=None,
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
):
    """DuckDuckGoでニュース検索を実行する。

    ddgs v9.x (deedy5/ddgs)対応版。
    - 安定したバックエンド（bing,yahoo,duckduckgo等）を優先指定
    - 短縮クエリおよびフォールバック試行
    - スクレイピング失敗時はINFOログに出力（完全利用不能時のみERROR）
    """
    normalized_query = _sanitize_ddgs_query(query)
    if not normalized_query:
        return []
    eff_max_results = normalize_search_limit(max_results, default=8, max_value=50)
    if eff_max_results is None:
        return []

    selected_backend = backend or _get_ddgs_backends("news")
    short_query = " ".join(normalized_query.split()[:3]).strip()
    ctx = _DDGS_EXEC_CONTROL.get()
    eff_deadline = deadline if deadline is not None else (ctx[0] if ctx is not None else None)
    eff_cancel = cancel_event if cancel_event is not None else (ctx[1] if ctx is not None else None)

    def _aborted() -> bool:
        if eff_cancel is not None and eff_cancel.is_set():
            return True
        return eff_deadline is not None and time.monotonic() >= eff_deadline

    if _aborted():
        return []

    def do_search(session, q, t, r, b):
        kwargs = {
            "query": q,
            "region": r,
            "safesearch": "moderate",
            "max_results": eff_max_results,
        }
        if t:
            kwargs["timelimit"] = t
        if b:
            kwargs["backend"] = b
        return session.news(**kwargs) or []

    def _execute_search(session):
        seen = set()
        last_exc = None

        # Fallback cascade:
        # 1. Primary query + preferred backend + timelimit
        # 2. Shortened query + preferred backend + no timelimit (only if shorter)
        # 3. Primary query + fallback backend ('auto') if preferred != 'auto'
        plans: list[tuple[str, str | None, str]] = [
            (normalized_query, timelimit, selected_backend),
        ]
        if short_query and short_query != normalized_query:
            plans.append((short_query, None, selected_backend))
        if selected_backend != "auto":
            plans.append((normalized_query, None, "auto"))

        active_plans: list[tuple[str, str | None, str]] = []
        for q, t, b in plans:
            key = (q, t, b)
            if key in seen or not q:
                continue
            seen.add(key)
            active_plans.append(key)

        for idx, (q, t, b) in enumerate(active_plans):
            if _aborted():
                return []
            try:
                results = do_search(session, q, t, region, b)
                if results:
                    _availability_tracker.record_success()
                    return results
            except Exception as exc:
                last_exc = exc
                message = str(exc)
                if "No results found" in message:
                    logger.debug(
                        "DDGS news no result query_length=%d region=%s timelimit=%s backend=%s",
                        len(q),
                        region,
                        t,
                        b,
                    )
                else:
                    logger.info(
                        "DDGS news search attempt failed query_length=%d region=%s timelimit=%s backend=%s error_type=%s",
                        len(q),
                        region,
                        t,
                        b,
                        type(exc).__name__,
                    )
                if idx < len(active_plans) - 1:
                    delay = random.uniform(0.1, 0.25)
                    if eff_deadline is not None:
                        delay = min(delay, max(0.0, eff_deadline - time.monotonic()))
                    if delay > 0 and _wait_retry_delay(delay, eff_cancel):
                        return []

        if last_exc:
            _availability_tracker.record_failure("news search", last_exc)
        return []

    try:
        if ddgs_session is not None:
            return _execute_search(ddgs_session)
        ddgs_timeout = float(_get_ddgs_timeout())
        if eff_deadline is not None:
            remaining = eff_deadline - time.monotonic()
            if remaining <= 0:
                return []
            ddgs_timeout = max(0.5, min(ddgs_timeout, remaining))
        with DDGS(timeout=max(1, math.ceil(ddgs_timeout))) as ddgs:
            return _execute_search(ddgs)
    except Exception as exc:
        _availability_tracker.record_failure("news session", exc)
        return []


def ddgs_text_search(
    query,
    region="us-en",
    timelimit="w",
    max_results=8,
    ddgs_session=None,
    backend=None,
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
):
    """DuckDuckGoでテキスト検索を実行する。

    ddgs v9.x (deedy5/ddgs)対応:
    - queryパラメータを使用
    - 戻り値はリスト形式
    - クエリ長は500文字に制限される
    - 安定したバックエンド（yahoo,google,duckduckgo等）を優先指定し、エラー時はフォールバック
    - スクレイピング失敗時はINFOログに出力（完全利用不能時のみERROR）
    """
    normalized_query = _sanitize_ddgs_query(query)
    if not normalized_query:
        return []
    eff_max_results = normalize_search_limit(max_results, default=8, max_value=50)
    if eff_max_results is None:
        return []

    selected_backend = backend or _get_ddgs_backends("text")
    short_query = " ".join(normalized_query.split()[:3]).strip()

    def do_search(session, q, t, b):
        kwargs = {
            "query": q,
            "region": region,
            "safesearch": "moderate",
            "max_results": eff_max_results,
        }
        if t:
            kwargs["timelimit"] = t
        if b:
            kwargs["backend"] = b
        return session.text(**kwargs) or []

    def _execute(session):
        ctx = _DDGS_EXEC_CONTROL.get()
        eff_deadline = deadline if deadline is not None else (ctx[0] if ctx is not None else None)
        eff_cancel = cancel_event if cancel_event is not None else (ctx[1] if ctx is not None else None)

        def _aborted() -> bool:
            if eff_cancel is not None and eff_cancel.is_set():
                return True
            return eff_deadline is not None and time.monotonic() >= eff_deadline

        plans = [(normalized_query, timelimit, selected_backend)]
        if timelimit:
            plans.append((normalized_query, None, selected_backend))
        if short_query and short_query != normalized_query:
            plans.append((short_query, None, selected_backend))
        if selected_backend != "auto":
            plans.append((normalized_query, None, "auto"))

        seen = set()
        last_exc = None
        active_plans: list[tuple[str, str | None, str]] = []
        for q, t, b in plans:
            key = (q, t, b)
            if key in seen or not q:
                continue
            seen.add(key)
            active_plans.append(key)

        for idx, (q, t, b) in enumerate(active_plans):
            if _aborted():
                return []
            try:
                results = do_search(session, q, t, b)
                if results:
                    _availability_tracker.record_success()
                    return results
            except Exception as exc:
                last_exc = exc
                message = str(exc)
                if "No results found" in message:
                    logger.debug(
                        "DDGS text no result query_length=%d region=%s backend=%s",
                        len(q),
                        region,
                        b,
                    )
                elif "DecodeError" in message:
                    logger.debug(
                        "DDGS text decode error query_length=%d region=%s backend=%s error_type=%s",
                        len(q),
                        region,
                        b,
                        type(exc).__name__,
                    )
                else:
                    logger.info(
                        "DDGS text search attempt failed query_length=%d region=%s backend=%s error_type=%s",
                        len(q),
                        region,
                        b,
                        type(exc).__name__,
                    )
                if idx < len(active_plans) - 1:
                    delay = random.uniform(0.1, 0.25)
                    if eff_deadline is not None:
                        delay = min(delay, max(0.0, eff_deadline - time.monotonic()))
                    if delay > 0 and _wait_retry_delay(delay, eff_cancel):
                        return []

        if last_exc:
            _availability_tracker.record_failure("text search", last_exc)
        return []

    ctx_top = _DDGS_EXEC_CONTROL.get()
    top_deadline = deadline if deadline is not None else (ctx_top[0] if ctx_top is not None else None)
    top_cancel = cancel_event if cancel_event is not None else (ctx_top[1] if ctx_top is not None else None)
    if (top_cancel is not None and top_cancel.is_set()) or (
        top_deadline is not None and time.monotonic() >= top_deadline
    ):
        return []

    try:
        if ddgs_session is not None:
            return _execute(ddgs_session)
        ddgs_timeout = float(_get_ddgs_timeout())
        if top_deadline is not None:
            remaining = top_deadline - time.monotonic()
            if remaining <= 0:
                return []
            ddgs_timeout = max(0.5, min(ddgs_timeout, remaining))
        with DDGS(timeout=max(1, math.ceil(ddgs_timeout))) as ddgs:
            return _execute(ddgs)
    except Exception as exc:
        _availability_tracker.record_failure("text session", exc)
        return []


def _format_ddgs_news_items(items):
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    for x in items:
        if not isinstance(x, dict):
            continue
        rows.append(
            {
                "title": x.get("title", ""),
                "summary": x.get("body", ""),
                "url": x.get("url", ""),
                "source": x.get("source", "ddgs_news"),
                "date": x.get("date", ""),
            }
        )
    return rows


def _format_ddgs_text_items(items):
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    for x in items:
        if not isinstance(x, dict):
            continue
        rows.append(
            {
                "title": x.get("title", ""),
                "summary": x.get("body", ""),
                "url": x.get("href", ""),
                "source": "ddgs_text",
                "date": "",
            }
        )
    return rows


def _collect_ddgs_items(queries, region, timelimit, news_n, text_n, limit=10, query_limit=3):
    """Uses DuckDuckGo Search to collect news and text snippets.

    Query fan-out is parallelised (each query gets its own DDGS session;
    ddgs sessions are not thread-safe for concurrent use). The per-query
    count is capped at ``limit * 2`` so the overall request volume stays
    bounded.
    """
    eff_limit = normalize_search_limit(limit)
    eff_query_limit = normalize_search_limit(query_limit)
    eff_news_n = normalize_search_limit(news_n, min_value=0, max_value=50)
    eff_text_n = normalize_search_limit(text_n, min_value=0, max_value=50)
    if (
        eff_limit is None
        or eff_query_limit is None
        or eff_news_n is None
        or eff_text_n is None
        or (eff_news_n <= 0 and eff_text_n <= 0)
    ):
        return []

    items: list[dict[str, Any]] = []
    try:
        target_queries = list(queries)[:eff_query_limit]
        if not target_queries:
            return []

        overall_timeout = max(2.0, float(_get_ddgs_timeout()) * 1.5 + 2.0)
        deadline = time.monotonic() + overall_timeout
        cancel_event = threading.Event()

        def _collect_one(idx: int, q: str) -> list[dict[str, Any]]:
            if cancel_event.is_set() or time.monotonic() >= deadline:
                return []
            if idx > 0:
                delay = min(idx * random.uniform(0.05, 0.15), max(0.0, deadline - time.monotonic()))
                if delay > 0 and cancel_event.wait(delay):
                    return []
            if cancel_event.is_set() or time.monotonic() >= deadline:
                return []
            out: list[dict[str, Any]] = []
            tok = _DDGS_EXEC_CONTROL.set((deadline, cancel_event))
            try:
                if eff_news_n > 0:
                    out.extend(
                        _format_ddgs_news_items(
                            ddgs_news_search(
                                q,
                                region=region,
                                timelimit=timelimit,
                                max_results=eff_news_n,
                                ddgs_session=None,
                            )
                        )
                    )
                if cancel_event.is_set() or time.monotonic() >= deadline:
                    return out
                if eff_text_n > 0:
                    out.extend(
                        _format_ddgs_text_items(
                            ddgs_text_search(
                                q,
                                region=region,
                                timelimit=timelimit,
                                max_results=eff_text_n,
                                ddgs_session=None,
                            )
                        )
                    )
                return out
            finally:
                _DDGS_EXEC_CONTROL.reset(tok)

        pool = _get_ddgs_search_pool()
        futures: list[tuple[int, Future[list[dict[str, Any]]]]] = []
        for idx, q in enumerate(target_queries):
            try:
                futures.append((idx, pool.submit(_collect_one, idx, q)))
            except (queue.Full, RuntimeError) as exc:
                logger.info(
                    "DDGS context collection query not scheduled error_type=%s",
                    type(exc).__name__,
                )
        # Wait with FIRST_COMPLETED so a slow/stalled earlier query does not
        # block fast subsequent queries from triggering early_exit, while
        # indexing into results_by_index keeps final merge order deterministic.
        future_to_idx: dict[Any, int] = {}
        for idx, fut in futures:
            future_to_idx[fut] = idx

        results_by_index: dict[int, list[dict[str, Any]]] = {}
        early_exit = False
        pending_futs: set[Any] = set(future_to_idx)

        if pending_futs and all(isinstance(fut, Future) for fut in pending_futs):
            while pending_futs:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.info(
                        "DDGS context collection deadline exceeded remaining=%d",
                        len(pending_futs),
                    )
                    break
                done, pending_futs = wait(
                    pending_futs, timeout=remaining, return_when=FIRST_COMPLETED
                )
                if not done:
                    break
                for fut in done:
                    idx = future_to_idx[fut]
                    try:
                        collected = fut.result()
                    except Exception as exc:
                        if "No results found" in str(exc):
                            logger.debug("DDGS context collection: no results for a query")
                        else:
                            logger.info(
                                "DDGS context collection query failed error_type=%s",
                                type(exc).__name__,
                            )
                        continue
                    results_by_index[idx] = collected
                    if sum(len(v) for v in results_by_index.values()) >= eff_limit * 2:
                        early_exit = True
                        break
                if early_exit:
                    break
        else:
            for fut, idx in future_to_idx.items():
                try:
                    collected = fut.result()
                except Exception as exc:
                    if "No results found" in str(exc):
                        logger.debug("DDGS context collection: no results for a query")
                    else:
                        logger.info(
                            "DDGS context collection query failed error_type=%s",
                            type(exc).__name__,
                        )
                    continue
                results_by_index[idx] = collected
                if sum(len(v) for v in results_by_index.values()) >= eff_limit * 2:
                    early_exit = True
                    break

        if early_exit or pending_futs:
            cancel_event.set()
            for _, pending in futures:
                pending.cancel()
        for idx in range(len(target_queries)):
            items.extend(results_by_index.get(idx, []))
    except Exception as exc:
        if "No results found" in str(exc):
            logger.debug("DDGS context collection: no results for queries")
        else:
            logger.info("DDGS context collection failed error_type=%s", type(exc).__name__)
    return ts.dedupe_items(items)[:eff_limit]


def _market_ddgs_queries(market="us"):
    """Returns search queries for market-wide news via DDGS."""
    key = "jp" if str(market).lower() == "jp" else "us"
    region = "jp-ja" if key == "jp" else "us-en"
    return region, ts.market_queries(key)


def _symbol_ddgs_queries(symbol, name, market="us"):
    """Returns search queries for specific stock research via DDGS."""
    key = "jp" if str(market).lower() == "jp" else "us"
    region = "jp-ja" if key == "jp" else "us-en"
    return region, ts.symbol_queries(symbol, name, key)
