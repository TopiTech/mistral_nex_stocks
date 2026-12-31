"""
session_manager.py - YFinance session management.

Extracted from app_state.py to reduce module complexity.
Manages yfinance sessions with user-agent rotation, curl_cffi impersonation,
and rate-limit detection.

2026-07 Rate-limit hardening (as actually implemented — keep docs in sync):
  - Fix 1 (superseded): the 401 path sets NO exclusion window today; a 401
    rotates the UA and resets auth only (tests pin this, so a transient
    Invalid Crumb never blocks all yfinance traffic). Non-401 blocks use
    status-specific windows (403/439: 180 s, 402/429: 300 s).
  - Fix 2: curl_cffi impersonate values rotated alongside UA index for broader fingerprint diversity.
  - Fix 3: _consecutive_401_count streak counter feeds the warning log and the
    reset APIs only; adaptive-interval growth applies to 402/403/429/439, not
    to 401 (pinned by tests/test_rate_limiting.py).
  - Fix 7: UA pool expanded from 5 → 10 entries (doubles time before cycling through all UAs).
  - crumb refresh: reset_yfinance_auth() clears yfinance internal cookie/crumb cache on 401/402/429/439.
"""

import logging
import math
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any, Protocol, runtime_checkable

from constants import (
    YFINANCE_BACKOFF_MAX,
    YFINANCE_MAX_CONCURRENT_REQUESTS,
    YFINANCE_REQ_INTERVAL_DECAY,
    YFINANCE_REQ_INTERVAL_DECAY_AFTER,
    YFINANCE_REQ_INTERVAL_GROWTH,
    YFINANCE_REQ_MIN_INTERVAL_BASE,
    YFINANCE_REQ_MIN_INTERVAL_MAX,
    YFINANCE_SESSION_IDLE_TTL_SEC,
    YFINANCE_SESSION_POOL_MAX,
    YFINANCE_SESSION_RECLAIM_INTERVAL_SEC,
)
from utils.http_utils import parse_retry_after
from utils.text_utils import sanitize_log_text

logger = logging.getLogger("backend")
_AUTH_RESET_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# User-Agent pool (expanded from 10 → 20 for longer rotation cycle)
# Mix of Chrome/Edge/Firefox/Safari on Windows/Mac/Linux to maximise diversity.
# ---------------------------------------------------------------------------
YFINANCE_USER_AGENTS = [
    # Chrome 135 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    # Chrome 134 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    # Firefox 137 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:137.0) Gecko/20100101 Firefox/137.0",
    # Chrome 135 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    # Safari 18 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15",
    # Edge 135 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0",
    # Chrome 133 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    # Firefox 136 Linux
    "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0",
    # Chrome 134 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    # Chrome 135 Linux
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    # Firefox 135 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
    # Edge 134 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0",
    # Safari 17.5 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    # Chrome 132 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
    # Firefox 136 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:136.0) Gecko/20100101 Firefox/136.0",
    # Chrome 133 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    # Edge 133 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0",
    # Chrome 134 Linux
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    # Safari 17.4 Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    # Firefox 134 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:134.0) Gecko/20100101 Firefox/134.0",
]

try:
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.exceptions import ImpersonateError
    from curl_cffi.requests.impersonate import BrowserType

    CURL_CFFI_AVAILABLE = True
except ImportError:
    curl_requests = None  # type: ignore
    BrowserType = None  # type: ignore

    class _FallbackImpersonateError(Exception):
        pass

    ImpersonateError = _FallbackImpersonateError  # type: ignore[misc,assignment]
    CURL_CFFI_AVAILABLE = False


def _build_supported_impersonate_targets() -> list[str]:
    """Return a list of valid curl_cffi impersonation targets supported by the installed version."""
    preferred = [
        "chrome120",
        "chrome124",
        "chrome131",
        "chrome133a",
        "chrome136",
        "chrome119",
        "safari18_0",
        "safari17_0",
        "safari15_5",
        "edge101",
        "edge99",
    ]
    if CURL_CFFI_AVAILABLE and BrowserType is not None:
        try:
            supported = {b.value for b in BrowserType}
            valid = [t for t in preferred if t in supported]
            if valid:
                return valid
            dynamic_targets = [
                b.value
                for b in BrowserType
                if any(prefix in b.value for prefix in ("chrome", "safari", "edge"))
            ]
            if dynamic_targets:
                return dynamic_targets
        except Exception:
            pass
    return ["chrome120", "chrome124", "chrome131", "safari18_0", "edge101"]


# ---------------------------------------------------------------------------
# curl_cffi impersonate targets (rotated alongside UA index to diversify TLS
# fingerprints across sessions). Length need not match UA pool — we use modulo.
# ---------------------------------------------------------------------------
_CURL_IMPERSONATE_TARGETS = _build_supported_impersonate_targets()

_CRUMB_RESET_DIAGNOSED = {"done": False, "path": "none"}


_AUTH_RESET_LISTENERS: list[Any] = []
_AUTH_RESET_LISTENERS_LOCK = threading.Lock()


def register_auth_reset_listener(callback: Callable[[], None]) -> None:
    """Register a callback to be invoked whenever yfinance authentication/cookies are reset."""
    with _AUTH_RESET_LISTENERS_LOCK:
        ref: Any
        if hasattr(callback, "__self__") and hasattr(callback, "__func__"):
            ref = weakref.WeakMethod(callback)
        else:
            try:
                ref = weakref.ref(callback)
            except TypeError:
                ref = callback
        if ref not in _AUTH_RESET_LISTENERS:
            _AUTH_RESET_LISTENERS.append(ref)


def unregister_auth_reset_listener(callback: Callable[[], None]) -> None:
    """Unregister an auth reset callback."""
    with _AUTH_RESET_LISTENERS_LOCK:
        to_remove = []
        for ref in _AUTH_RESET_LISTENERS:
            cb = ref() if isinstance(ref, (weakref.ReferenceType, weakref.WeakMethod)) else ref
            if cb is None or cb == callback:
                to_remove.append(ref)
        for r in to_remove:
            _AUTH_RESET_LISTENERS.remove(r)


def _notify_auth_reset_listeners() -> None:
    """Notify all registered listeners that yfinance authentication was reset."""
    with _AUTH_RESET_LISTENERS_LOCK:
        active_refs = []
        callbacks = []
        for ref in _AUTH_RESET_LISTENERS:
            cb = ref() if isinstance(ref, (weakref.ReferenceType, weakref.WeakMethod)) else ref
            if cb is not None:
                active_refs.append(ref)
                callbacks.append(cb)
        _AUTH_RESET_LISTENERS[:] = active_refs
    for cb in callbacks:
        try:
            cb()
        except Exception as exc:
            logger.debug(
                "Error in auth reset listener %s: %s", getattr(cb, "__name__", str(cb)), exc
            )


# ---------------------------------------------------------------------------
# yfinance cookie-cache boundary (reset_yfinance_auth step 2)
# ---------------------------------------------------------------------------
@runtime_checkable
class _CookieCacheWithStore(Protocol):
    """Structural boundary for a cookie cache exposing ``store`` eviction.

    yfinance 1.x ``_CookieCache`` has no ``clear()``; storing ``None``
    deletes the strategy row. ``isinstance`` against this protocol narrows
    the untyped ``get_cookie_cache()`` result (``None`` with missing-import
    stubs) to a typed ``store`` callable for both static checkers without
    casts. Runtime-checkable protocols only test attribute presence, so
    the ``db``/``close`` probe below keeps its own ``hasattr`` guard.
    """

    def store(self, strategy: str, cookie: Any) -> None: ...


@runtime_checkable
class _CookieCacheWithInitialise(Protocol):
    """Structural boundary for a cookie cache exposing ``initialise``."""

    def initialise(self) -> None: ...


def reset_yfinance_auth() -> None:
    """Force yfinance to re-authenticate on the next request.

    yfinance caches the crumb in the ``YfData`` singleton instance
    (``YfData()._crumb``) and the login cookie in its Cookie cache. After a
    401 ("Invalid Crumb") the cached crumb can be stale/bad ("Too Many
    Requests"); if we don't evict it, yfinance *reuses* the bad crumb forever
    and every subsequent request 401s -> instant, permanent rate-limit loop.

    IMPORTANT (2026-07): the older attribute paths this code used
    (``yfinance.utils._crumb_cache``, ``yfinance.data._yfdata``) do NOT exist in
    yfinance 1.x, so an implementation that only cleared those was a silent
    no-op. This version targets the real 1.x locations and is guarded so it
    keeps working if the internals move again. Verified against yfinance 1.5.1.
    """
    found = []

    with _AUTH_RESET_LOCK:
        # 1) Null the crumb/cookie on the YfData singleton so a fresh getcrumb
        #    fetch is forced before the next data request.
        try:
            import yfinance.data as yfd

            inst = yfd.YfData()
            if hasattr(inst, "_crumb"):
                inst._crumb = None
                found.append("YfData._crumb")
            if hasattr(inst, "_cookie"):
                inst._cookie = None
                found.append("YfData._cookie")
        except Exception as exc:
            logger.debug("crumb reset (YfData) failed (non-fatal): %s", exc)

        # 2) Evict the persisted cookie cache (SQLite-backed) so the stale A3
        #    cookie used by curl_cffi is dropped and re-fetched.
        #    yfinance 1.x _CookieCache has no ``clear()`` method: its only
        #    eviction path is ``store(strategy, None)``, which deletes that
        #    strategy row. Probing ``getattr(cc, "clear", None)`` therefore
        #    always misses on the real class (and its ``clear`` attribute is
        #    typed ``None``), which pylint flags as a non-callable call. Drop
        #    the dead probe and call the real eviction API directly.
        try:
            import yfinance.cache as yfc

            if hasattr(yfc, "get_cookie_cache"):
                cc = yfc.get_cookie_cache()
                if isinstance(cc, _CookieCacheWithStore):
                    # In yfinance 1.5.1, storing None deletes the strategy row from the SQLite database
                    cc.store("curlCffi", None)
                    cc.store("basic", None)
                    cc.store("csrf", None)
                    found.append("cookie_cache.store(None)")
                elif isinstance(cc, _CookieCacheWithInitialise):
                    # _CookieCache reinitialises its DB via initialise()
                    if hasattr(cc, "db") and cc.db is not None and hasattr(cc.db, "close"):
                        try:
                            cc.db.close()
                        except Exception:
                            pass
                    cc.initialise()
                    found.append("cookie_cache.initialise()")
        except Exception as exc:
            logger.debug("crumb reset (cookie cache) failed (non-fatal): %s", exc)

        # 3) Notify registered observers (e.g. StockProvider to clear Ticker caches)
        _notify_auth_reset_listeners()

        if not _CRUMB_RESET_DIAGNOSED["done"]:
            _CRUMB_RESET_DIAGNOSED["done"] = True
            _CRUMB_RESET_DIAGNOSED["path"] = ",".join(found) or "none"
            logger.info(
                "yfinance crumb/cookie reset path available on this version: %s",
                _CRUMB_RESET_DIAGNOSED["path"],
            )
        elif found:
            # occasional confirmation is harmless but keep logs quiet
            pass


class YFinanceSessionManager:
    """
    Manages yfinance HTTP sessions with UA rotation and browser fingerprint
    impersonation via curl_cffi. Singleton pattern.

    Rate-limit hardening (2026-07, as actually implemented):
      - 401 sets NO exclusion window: it rotates the UA and resets auth only
        (tests pin the no-window behavior; a transient Invalid Crumb must not
        block all yfinance traffic).
      - 402/439 windows are 300 s / 180 s respectively (unchanged from intent).
      - The consecutive-401 counter is observability state (warning streak
        log + reset APIs); adaptive-interval growth applies to
        402/403/429/439 blocks, not to 401.
      - UA pool doubled (5 → 10); curl_cffi impersonate target rotates in sync.
      - crumb cache cleared on every 401 to force fresh Yahoo authentication.
    """

    _instance = None
    _lock = threading.RLock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if not hasattr(self, "_initialized"):
            with self._lock:
                if not hasattr(self, "_initialized"):
                    self._excluded_until: dict[str, float] = {}
                    self._excluded_until_mono: dict[str, tuple[float, float]] = {}
                    # Each entry is a tuple (session, created_epoch, created_ts).
                    # Tracking created_epoch lets us sweep all sessions from a
                    # previous UA-rotation epoch (they carry the burnt crumb/
                    # cookie identity), and created_ts drives idle reclamation.
                    self._all_sessions: list[tuple[Any, int, float]] = []
                    self._session_mono_ts: dict[int, tuple[float, float]] = {}
                    self._local = threading.local()
                    self._ua_index = 0
                    self._session_epoch = 0
                    self._warned_curl_cffi_fallback = False
                    self._closed = False
                    # Set + refcount of id(session) currently inside a request.
                    # Tracking a per-sid count prevents one finished worker in
                    # a shared yf.download(..., session=sess) batch from
                    # clearing active tracking while sibling threads are still
                    # in flight.
                    self._active_sessions: set[int] = set()
                    self._active_session_counts: dict[int, int] = {}
                    self._closing_sessions: set[int] = set()
                    self._deferred_close_sessions: dict[int, Any] = {}
                    self._active_sessions_lock = threading.Lock()
                    # H-3: Removed separate _request_lock (threading.Lock) to avoid
                    # potential deadlock with _lock (RLock). All shared state is
                    # now protected by the single reentrant _lock.
                    from utils.env_helpers import _is_testing

                    is_testing = _is_testing()
                    self._last_request_ts = 0.0
                    self._request_min_interval_sec = (
                        0.0 if is_testing else YFINANCE_REQ_MIN_INTERVAL_BASE
                    )
                    # Adaptive spacing interval: grows on blocks, relaxes when quiet.
                    self._adaptive_interval_sec = (
                        0.0 if is_testing else YFINANCE_REQ_MIN_INTERVAL_BASE
                    )
                    self._last_block_ts = 0.0
                    self._last_decay_ts = 0.0
                    # Fix 3: consecutive 401 counter for accelerated interval growth.
                    self._consecutive_401_count = 0
                    self._last_401_ts = 0.0
                    # Thundering-herd guard: cap concurrent in-flight yfinance requests.
                    self._concurrency_semaphore = threading.Semaphore(
                        YFINANCE_MAX_CONCURRENT_REQUESTS
                    )
                    self._initialized = True

    @classmethod
    def _reset_for_testing(cls) -> None:
        """Reset singleton state for test isolation.

        TESTING ONLY: Clears the singleton instance so the next call to
        ``YFinanceSessionManager()`` creates a fresh instance. This prevents
        rate-limit state set in one test from leaking into subsequent tests.
        """
        with cls._lock:
            cls._instance = None

    def get_user_agent(self):
        with self._lock:
            return YFINANCE_USER_AGENTS[self._ua_index]

    def _get_impersonate_target(self, ua_index: int) -> str:
        """Return the curl_cffi impersonate target for the given UA index."""
        return _CURL_IMPERSONATE_TARGETS[ua_index % len(_CURL_IMPERSONATE_TARGETS)]

    def _is_app_shutting_down(self) -> bool:
        """Return True when the process-wide shutdown event has been signaled."""
        try:
            from app_state import app_state

            if (
                hasattr(app_state, "execution")
                and hasattr(app_state.execution, "shutdown_event")
                and app_state.execution.shutdown_event.is_set()
            ):
                return True
        except Exception:
            pass
        return False

    def _is_shutting_down(self) -> bool:
        """Check whether session manager has been closed or app is shutting down."""
        if getattr(self, "_closed", False):
            return True
        return self._is_app_shutting_down()

    @contextmanager
    def _acquire_concurrency(self):
        """Acquire concurrency semaphore with thread-local re-entrancy protection."""
        if getattr(self._local, "in_yfinance_request", False):
            yield
            return
        self._local.in_yfinance_request = True
        try:
            with self._concurrency_semaphore:
                yield
        finally:
            self._local.in_yfinance_request = False

    def _create_session(self, ua: str, ua_index: int = 0):
        """Create a session that mimics Chrome browser fingerprint.

        The curl_cffi impersonate target is chosen based on the UA index so
        that each UA rotation also cycles through different TLS fingerprints,
        making the traffic pattern harder for Yahoo to fingerprint as automated.
        """
        if CURL_CFFI_AVAILABLE and curl_requests is not None:
            impersonate = self._get_impersonate_target(ua_index)
            try:
                session: Any = curl_requests.Session(impersonate=impersonate)  # type: ignore[arg-type]
            except Exception:
                # Fallback if the target string is not recognized by this curl_cffi version.
                session = curl_requests.Session(impersonate="chrome120")
        else:
            if not getattr(self, "_warned_curl_cffi_fallback", False):
                logger.info(
                    "curl_cffi is not available; using standard requests.Session for yfinance requests"
                )
                self._warned_curl_cffi_fallback = True
            import requests
            from requests.adapters import HTTPAdapter

            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=50, pool_maxsize=50)
            session.mount("https://", adapter)
            session.mount("http://", adapter)

        # Apply proxy if configured
        import os

        proxy_url = os.environ.get("MNS_YFINANCE_PROXY")
        if proxy_url:
            if CURL_CFFI_AVAILABLE:
                session.proxies = {"http": proxy_url, "https": proxy_url}
            else:
                session.proxies.update({"http": proxy_url, "https": proxy_url})

        session.headers.update(
            {
                "User-Agent": ua,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Origin": "https://finance.yahoo.com",
                "Referer": "https://finance.yahoo.com",
            }
        )

        original_request = session.request

        def custom_request(*args, **kwargs):
            if self._is_shutting_down():
                raise RuntimeError("Application is shutting down; session request aborted")
            sid = id(session)
            session_closing = False
            with self._active_sessions_lock:
                if self._is_shutting_down():
                    raise RuntimeError("Application is shutting down; session request aborted")
                if sid in self._closing_sessions:
                    session_closing = True
                else:
                    self._active_session_counts[sid] = self._active_session_counts.get(sid, 0) + 1
                    self._active_sessions.add(sid)
            if session_closing:
                fresh_sess = self.get_session()
                if fresh_sess is not session:
                    return fresh_sess.request(*args, **kwargs)
                with self._active_sessions_lock:
                    if self._is_shutting_down():
                        raise RuntimeError("Application is shutting down; session request aborted")
                    self._active_session_counts[sid] = self._active_session_counts.get(sid, 0) + 1
                    self._active_sessions.add(sid)
            try:
                wait_time = self._compute_wait()
                if wait_time > 0.0:
                    shutdown_ev = None
                    try:
                        from app_state import app_state as _app_state

                        shutdown_ev = getattr(
                            getattr(_app_state, "execution", None), "shutdown_event", None
                        )
                    except Exception:
                        shutdown_ev = None
                    if shutdown_ev is not None:
                        shutdown_ev.wait(wait_time)
                    else:
                        time.sleep(wait_time)
                    if self._is_shutting_down():
                        raise RuntimeError(
                            "Application is shutting down; session request aborted"
                        )

                # Enforce a hard timeout ceiling of 15.0s to prevent sockets from hanging indefinitely
                def _cap_timeout_component(val: Any) -> float:
                    if val is None or isinstance(val, bool):
                        return 15.0
                    try:
                        parsed = float(val)
                    except (TypeError, ValueError, OverflowError):
                        return 15.0
                    if not math.isfinite(parsed) or parsed <= 0.0:
                        return 15.0
                    return min(parsed, 15.0)

                requested_timeout = kwargs.get("timeout")
                if isinstance(requested_timeout, tuple):
                    conn_raw = requested_timeout[0] if len(requested_timeout) > 0 else None
                    read_raw = requested_timeout[1] if len(requested_timeout) > 1 else None
                    kwargs["timeout"] = (
                        _cap_timeout_component(conn_raw),
                        _cap_timeout_component(read_raw),
                    )
                else:
                    kwargs["timeout"] = _cap_timeout_component(requested_timeout)

                retry_on_closed_session = False
                close_immediately = False
                resp: Any = None
                # Thundering-herd guard: cap concurrent in-flight yfinance HTTP requests.
                with self._acquire_concurrency():
                    try:
                        resp = original_request(*args, **kwargs)
                    except Exception as req_exc:
                        if self._is_shutting_down():
                            logger.debug(
                                "Request failed during shutdown (%s); not retrying: %s",
                                type(req_exc).__name__,
                                req_exc,
                            )
                            raise
                        is_closed_retry = bool(
                            getattr(self._local, "in_closed_session_retry", False)
                        )
                        exc_name_low = type(req_exc).__name__.lower()
                        exc_msg_low = str(req_exc).lower()
                        is_local_closed = (
                            "sessionclosed" in exc_name_low
                            or "session closed" in exc_msg_low
                            or "session is closed" in exc_msg_low
                            or "session already closed" in exc_msg_low
                            or "closed session" in exc_msg_low
                        )
                        if is_local_closed and not is_closed_retry:
                            logger.warning(
                                "Detected request on closed session; refreshing session and retrying: %s",
                                req_exc,
                            )
                            local_sessions = getattr(self._local, "sessions", None)
                            if isinstance(local_sessions, dict):
                                for sess_idx in [
                                    k
                                    for k, entry in local_sessions.items()
                                    if isinstance(entry, tuple) and entry and entry[0] is session
                                ]:
                                    local_sessions.pop(sess_idx, None)
                            with self._lock:
                                self._all_sessions = [
                                    entry for entry in self._all_sessions if entry[0] is not session
                                ]
                                self._session_mono_ts.pop(sid, None)
                            with self._active_sessions_lock:
                                if self._active_session_counts.get(sid, 0) <= 1:
                                    self._closing_sessions.add(sid)
                                    close_immediately = True
                                else:
                                    self._closing_sessions.add(sid)
                                    self._deferred_close_sessions[sid] = session
                            retry_on_closed_session = True
                        elif (
                            CURL_CFFI_AVAILABLE
                            and (
                                isinstance(req_exc, ImpersonateError)
                                or "impersonat" in str(req_exc).lower()
                            )
                            and hasattr(session, "impersonate")
                            and getattr(session, "impersonate", None) != "chrome120"
                        ):
                            logger.warning(
                                "Impersonate target '%s' failed at runtime; switching session to 'chrome120': %s",
                                getattr(session, "impersonate", None),
                                req_exc,
                            )
                            session.impersonate = "chrome120"  # type: ignore[attr-defined,missing-attribute]
                            resp = original_request(*args, **kwargs)
                        else:
                            raise

                if retry_on_closed_session:
                    if close_immediately:
                        try:
                            session.close()
                        except Exception:
                            pass
                    self._local.in_closed_session_retry = True
                    try:
                        fresh_sess = self.get_session()
                        return fresh_sess.request(*args, **kwargs)
                    finally:
                        self._local.in_closed_session_retry = False

                # Update the last-used timestamp so the idle reaper doesn't close it.
                self._update_session_timestamp(session)

                try:
                    status_code = getattr(resp, "status_code", None)
                    if status_code in (401, 402, 403, 429, 439):
                        self._handle_block(status_code, resp)

                    # Reset consecutive 401 counter on successful (non-block) responses
                    # so a single transient 401 does not permanently skew the streak.
                    if status_code is not None and status_code not in (401, 402, 403, 429, 439):
                        with self._lock:
                            self._consecutive_401_count = 0
                except Exception as e:
                    logger.debug("Error in session wrapper: %s", e)
                return resp
            finally:
                deferred_close: Any = None
                discard_closing = False
                with self._active_sessions_lock:
                    remaining = self._active_session_counts.get(sid, 0) - 1
                    if remaining > 0:
                        self._active_session_counts[sid] = remaining
                    else:
                        self._active_session_counts.pop(sid, None)
                        self._active_sessions.discard(sid)
                        if sid in self._closing_sessions:
                            deferred_close = self._deferred_close_sessions.pop(sid, None)
                            discard_closing = True
                if deferred_close is not None:
                    try:
                        deferred_close.close()
                    except Exception:
                        pass
                if discard_closing:
                    # Discard sid while session / deferred_close is still live in this
                    # frame so CPython cannot reuse its id() for a new session first.
                    with self._active_sessions_lock:
                        self._closing_sessions.discard(sid)

        session.request = custom_request  # type: ignore[assignment]
        wall_now = time.time()
        mono_now = time.monotonic()
        with self._lock:
            self._all_sessions.append((session, self._session_epoch, wall_now))
            self._session_mono_ts[id(session)] = (wall_now, mono_now)
        if not getattr(self._local, "defer_pool_cap", False):
            self._enforce_pool_cap(exclude_session=session)
        return session

    # -----------------------------------------------------------------------
    # Session pool bounding & reclamation
    # -----------------------------------------------------------------------

    def _close_session_entry(self, entry: tuple[Any, int, float]) -> None:
        """Close a single (session, epoch, ts) entry, guarding against errors."""
        sess = entry[0]
        try:
            sess.close()
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Failed to close stale yfinance session: %s", exc)

    def _close_reclaimed_entries(self, entries: list[tuple[Any, int, float]]) -> None:
        """Close reclaimed session entries outside locks and clear closing markers."""
        if not entries:
            return
        try:
            for entry in entries:
                self._close_session_entry(entry)
        finally:
            with self._active_sessions_lock:
                for entry in entries:
                    self._closing_sessions.discard(id(entry[0]))

    def _collect_pool_cap_evictions_locked(
        self, exclude_session: Any = None
    ) -> list[tuple[Any, int, float]]:
        """Collect oldest idle sessions over YFINANCE_SESSION_POOL_MAX (caller holds self._lock)."""
        max_sessions = YFINANCE_SESSION_POOL_MAX
        if len(self._all_sessions) <= max_sessions:
            return []
        # Sort by creation timestamp (oldest first) so we evict LRU.
        self._all_sessions.sort(key=lambda e: e[2])
        to_close: list[tuple[Any, int, float]] = []
        with self._active_sessions_lock:
            active = (
                set(self._active_sessions)
                | {sid for sid, cnt in self._active_session_counts.items() if cnt > 0}
                | set(self._closing_sessions)
            )
            removed = 0
            kept = []
            for entry in self._all_sessions:
                if len(self._all_sessions) - removed <= max_sessions:
                    kept.append(entry)
                    continue
                if exclude_session is not None and entry[0] is exclude_session:
                    kept.append(entry)
                    continue
                sid = id(entry[0])
                if sid in active:
                    kept.append(entry)
                    continue
                self._closing_sessions.add(sid)
                self._session_mono_ts.pop(sid, None)
                to_close.append(entry)
                removed += 1
        self._all_sessions = kept
        return to_close

    def _enforce_pool_cap(self, exclude_session: Any = None) -> None:
        """Close + drop the oldest idle sessions until under YFINANCE_SESSION_POOL_MAX.

        Only sessions that are NOT currently inside a request are reclaimed,
        preserving correctness under concurrency. Actual socket closure runs
        outside locks.
        """
        with self._lock:
            to_close = self._collect_pool_cap_evictions_locked(exclude_session=exclude_session)
        self._close_reclaimed_entries(to_close)

    def _reclaim_epoch_sessions(self, new_epoch: int) -> None:
        """Close + drop every session created in an epoch older than new_epoch.

        Called right after a UA rotation bumps _session_epoch. All prior-epoch
        sessions carry the now-burnt crumb/cookie identity, so we drop them
        process-wide — except any session currently inside a request, which is
        spared to avoid closing a socket mid-flight.
        """
        to_close: list[tuple[Any, int, float]] = []
        with self._lock:
            with self._active_sessions_lock:
                active = (
                    set(self._active_sessions)
                    | {sid for sid, cnt in self._active_session_counts.items() if cnt > 0}
                    | set(self._closing_sessions)
                )
                kept = []
                for entry in self._all_sessions:
                    sess, epoch, _ts = entry
                    sid = id(sess)
                    if epoch < new_epoch and sid not in active:
                        self._closing_sessions.add(sid)
                        self._session_mono_ts.pop(sid, None)
                        to_close.append(entry)
                    else:
                        kept.append(entry)
            self._all_sessions = kept
        self._close_reclaimed_entries(to_close)

    def _reclaim_idle_and_cap(self) -> None:
        """Reclaim idle sessions (beyond TTL) and enforce the hard pool cap.

        Invoked periodically by the background reaper thread. Skips any session
        currently inside a request.
        """
        wall_now = time.time()
        mono_now = time.monotonic()
        idle_ttl = YFINANCE_SESSION_IDLE_TTL_SEC
        to_close: list[tuple[Any, int, float]] = []
        with self._lock:
            with self._active_sessions_lock:
                active = (
                    set(self._active_sessions)
                    | {sid for sid, cnt in self._active_session_counts.items() if cnt > 0}
                    | set(self._closing_sessions)
                )
                kept = []
                for entry in self._all_sessions:
                    sess, _epoch, ts = entry
                    sid = id(sess)
                    if sid in active:
                        kept.append(entry)
                        continue
                    mono_rec = self._session_mono_ts.get(sid)
                    if mono_rec is not None and mono_rec[0] == ts:
                        is_idle = (mono_now - mono_rec[1]) > idle_ttl
                    else:
                        is_idle = (wall_now - ts) > idle_ttl
                    if is_idle:
                        self._closing_sessions.add(sid)
                        self._session_mono_ts.pop(sid, None)
                        to_close.append(entry)
                    else:
                        kept.append(entry)
            self._all_sessions = kept
        self._close_reclaimed_entries(to_close)
        # Enforce the cap after idle reclamation.
        self._enforce_pool_cap()

    def session_count(self) -> int:
        """Number of live sessions currently tracked (diagnostics/tests)."""
        with self._lock:
            return len(self._all_sessions)

    # -----------------------------------------------------------------------
    # Pacing + block math (extracted from custom_request so the core adaptive
    # interval behaviour is unit-testable without performing real network I/O).
    # -----------------------------------------------------------------------

    def _compute_wait(self) -> float:
        """Compute the sleep needed before the next yfinance request.

        Relaxes the adaptive interval toward the base value after a quiet period,
        then returns the gap required to honour the current spacing.
        """
        wait_time = 0.0
        with self._lock:
            now = time.time()
            # Relax the adaptive interval back toward base at most once per
            # decay interval after the latest block / decay step.
            decay_ref = max(self._last_block_ts, getattr(self, "_last_decay_ts", 0.0))
            if (
                self._adaptive_interval_sec > YFINANCE_REQ_MIN_INTERVAL_BASE
                and now - decay_ref > YFINANCE_REQ_INTERVAL_DECAY_AFTER
            ):
                self._adaptive_interval_sec = max(
                    YFINANCE_REQ_MIN_INTERVAL_BASE,
                    self._adaptive_interval_sec * YFINANCE_REQ_INTERVAL_DECAY,
                )
                self._last_decay_ts = now
            min_interval = self._adaptive_interval_sec
            # Stagger concurrent threads across future slots while still guarding
            # against backward wall-clock jumps (NTP/manual step). A legitimate
            # reservation is at most the concurrent stagger window ahead, so a
            # fixed 60 s tolerance would interpret a smaller backward step as a
            # real wait and stall the pipeline for the skew's duration.
            max_future_horizon = max(
                float(YFINANCE_MAX_CONCURRENT_REQUESTS) * float(min_interval) * 2.0,
                1.0,
            )
            if self._last_request_ts - now > max_future_horizon:
                wait_time = 0.0
                self._last_request_ts = now
            else:
                next_slot = max(now, self._last_request_ts + min_interval)
                wait_time = max(0.0, next_slot - now)
                self._last_request_ts = next_slot
        return wait_time

    def _handle_block(self, status_code: int, resp: Any) -> None:
        """Apply adaptive spacing growth + exclusion window for a Yahoo block.

        status_code must be one of 401/402/429/439. On every block we also force
        yfinance to discard its cached crumb/cookie so the next request
        re-authenticates instead of reusing a bad/stale crumb (the classic cause
        of instant, permanent 401 loops).
        """
        if status_code not in (401, 402, 403, 429, 439):
            return
        url = ""
        try:
            raw_url = getattr(resp, "url", "") or ""
            if raw_url:
                base_url, sep, _query = str(raw_url).partition("?")
                redacted = f"{base_url}?[REDACTED]" if sep else base_url
                url = sanitize_log_text(redacted)
        except Exception:
            url = ""
        label = {
            401: "401 (Invalid Crumb)",
            402: "402 (Payment Required)",
            403: "403 (Forbidden)",
            429: "429 (Too Many Requests)",
            439: "439 (Blocked)",
        }.get(status_code, str(status_code))

        retry_after = parse_retry_after(resp)

        if status_code == 401:
            with self._lock:
                self._consecutive_401_count += 1
                self._last_401_ts = time.time()
                streak_401 = self._consecutive_401_count
            self._rotate_user_agent()
            logger.warning(
                "yfinance session received 401 (Invalid Crumb) for url: %s (retry_after=%.0fs, resetting auth/rotating UA, streak=%d)",
                url,
                retry_after or 0.0,
                streak_401,
            )
            return

        with self._lock:
            now_block = time.time()
            self._consecutive_401_count = 0
            growth = YFINANCE_REQ_INTERVAL_GROWTH

            self._adaptive_interval_sec = min(
                self._adaptive_interval_sec * growth,
                YFINANCE_REQ_MIN_INTERVAL_MAX,
            )
            adaptive_interval = self._adaptive_interval_sec
            self._last_block_ts = now_block
            self._last_decay_ts = now_block

            # Status-specific default exclusion durations.
            # 403 (Forbidden) → 180s; 402 (Payment Required) → 300s; 429 (Too Many Requests) → 300s; 439 (Blocked) → 180s
            _default_durations = {403: 180, 429: 300, 402: 300, 439: 180}
            default_dur = _default_durations.get(status_code, 60)
            duration = max(default_dur, retry_after) if retry_after else default_dur
            duration = min(duration, YFINANCE_BACKOFF_MAX)

        self.mark_rate_limited("yfinance", duration=int(duration))

        logger.warning(
            "yfinance session received %s for url: %s (retry_after=%.0fs, interval=%.1fs)",
            label,
            url,
            retry_after or 0.0,
            adaptive_interval,
        )

    def get_session(self):
        """Get or create a session for the current thread and UA index.

        When a stale session is detected (reclaimed by idle reaper or epoch
        mismatch from a UA rotation), this method transparently creates a
        fresh session. It does NOT call ``reset_yfinance_auth()`` because:

        * ``mark_rate_limited()`` and ``_rotate_user_agent()`` already call
          ``reset_yfinance_auth()`` when they bump the epoch (UA rotation /
          rate-limit block), so doing it here would be redundant for epoch
          mismatches.
        * If the session was simply reclaimed by the idle reaper (epoch
          matches but the session was removed from the global pool after
          ``YFINANCE_SESSION_IDLE_TTL_SEC`` seconds of idleness), the Yahoo
          crumb/cookie may still be perfectly valid. Clearing them here would
          force an unnecessary re-authentication that risks being blocked by
          Yahoo, triggering a cascade of rate-limit failures.
        """
        sess_to_return = None
        stale_to_close: list[tuple[Any, int, float]] = []
        with self._lock:
            if self._is_app_shutting_down():
                raise RuntimeError("Application is shutting down; session creation aborted")
            self._closed = False
            idx = self._ua_index
            current_epoch = self._session_epoch
            if not hasattr(self._local, "sessions"):
                self._local.sessions = {}

            def _defer_stale_close(stale_sess: Any) -> None:
                sid = id(stale_sess)
                with self._active_sessions_lock:
                    is_active = sid in self._active_sessions or self._active_session_counts.get(sid, 0) > 0
                    already_closing = sid in self._closing_sessions
                    if not is_active and not already_closing:
                        self._closing_sessions.add(sid)
                        stale_to_close.append((stale_sess, current_epoch, 0.0))
                if not is_active:
                    self._all_sessions = [e for e in self._all_sessions if e[0] is not stale_sess]
                    self._session_mono_ts.pop(sid, None)

            # Close and remove any stale sessions for other UA indexes to prevent memory leaks.
            # _all_sessions now stores (session, epoch, ts) tuples, so we match on identity.
            for k in list(self._local.sessions.keys()):
                if k != idx:
                    sess, _ = self._local.sessions.pop(k)
                    _defer_stale_close(sess)

            if idx in self._local.sessions:
                sess, epoch = self._local.sessions[idx]
                if epoch == current_epoch:
                    # Verify the session still exists in the global pool.
                    # The idle reaper removes idle sessions from _all_sessions
                    # but leaves stale entries in per-thread local caches; we
                    # must not hand out a closed session.
                    _session_still_valid = any(e[0] is sess for e in self._all_sessions)
                    if _session_still_valid:
                        with self._active_sessions_lock:
                            _is_closing = id(sess) in self._closing_sessions
                    else:
                        _is_closing = True
                    if _session_still_valid and not _is_closing:
                        # Update timestamp so idle reaper does not close it before request starts
                        wall_now = time.time()
                        mono_now = time.monotonic()
                        for i, entry in enumerate(self._all_sessions):
                            if entry[0] is sess:
                                self._all_sessions[i] = (entry[0], entry[1], wall_now)
                                self._session_mono_ts[id(sess)] = (wall_now, mono_now)
                                break
                        sess_to_return = sess
                    else:
                        logger.debug(
                            "Discarding stale thread-local yfinance session"
                            " (epoch=%d, reclaimed by idle reaper)",
                            epoch,
                        )
                if sess_to_return is None:
                    self._local.sessions.pop(idx, None)
                    _defer_stale_close(sess)

            if sess_to_return is None:
                ua = YFINANCE_USER_AGENTS[idx]
                prev_defer = getattr(self._local, "defer_pool_cap", False)
                self._local.defer_pool_cap = True
                try:
                    sess_to_return = self._create_session(ua, ua_index=idx)
                finally:
                    self._local.defer_pool_cap = prev_defer
                self._local.sessions[idx] = (sess_to_return, current_epoch)
                stale_to_close.extend(
                    self._collect_pool_cap_evictions_locked(exclude_session=sess_to_return)
                )

        self._close_reclaimed_entries(stale_to_close)
        return sess_to_return

    def _update_session_timestamp(self, session: Any) -> None:
        """Update the last-used timestamp of the session to now.

        This converts pool capacity enforcement from FIFO to LRU and keeps
        actively-used sessions from being closed by the idle reaper.
        """
        wall_now = time.time()
        mono_now = time.monotonic()
        with self._lock:
            for i, entry in enumerate(self._all_sessions):
                if entry[0] is session:
                    self._all_sessions[i] = (entry[0], entry[1], wall_now)
                    self._session_mono_ts[id(session)] = (wall_now, mono_now)
                    break

    def mark_rate_limited(self, key="default", duration=300):
        """Mark a service as rate-limited until duration seconds from now.

        The exclusion window is monotonic: a shorter duration never shrinks an
        existing window. The session-pool rotation (UA index / epoch bump +
        crumb reset) only happens when the window actually extends, so multiple
        layers reporting the same block event (session-level ``_handle_block``,
        the retry wrapper, and caller-level ``mark_yf_429``) do not thrash the
        pool or shorten a deliberate longer backoff.
        """
        duration = min(max(1, duration), YFINANCE_BACKOFF_MAX)
        with self._lock:
            now = time.time()
            mono_now = time.monotonic()
            existing = self._excluded_until.get(key, 0.0)
            new_until = now + duration
            mono_rec = self._excluded_until_mono.get(key)
            if mono_rec is not None and mono_rec[0] == existing:
                if mono_now + duration <= mono_rec[1]:
                    # Already excluded for at least this long on the monotonic clock.
                    return
            elif new_until <= existing:
                # Already excluded for at least this long: nothing to do.
                return
            self._excluded_until[key] = new_until
            self._excluded_until_mono[key] = (new_until, mono_now + duration)
            self._ua_index = (self._ua_index + 1) % len(YFINANCE_USER_AGENTS)
            self._session_epoch += 1
            target_epoch = self._session_epoch
            logger.warning(
                "YFinanceSessionManager rotated due to limit. UA index: %d, epoch: %d",
                self._ua_index,
                target_epoch,
            )
        # Drop all prior-epoch sessions process-wide (they carry the burnt
        # crumb/cookie identity). Spares any session currently inside a request.
        self._reclaim_epoch_sessions(target_epoch)
        # A rate-limit means our current crumb/cookie identity is burnt. Force a
        # fresh authentication on the next request so we don't immediately
        # re-trigger the block with a stale crumb. (Called outside the lock to
        # avoid re-entrancy; reset_yfinance_auth guards all yfinance access.)
        reset_yfinance_auth()

    def _rotate_user_agent(self) -> None:
        """Rotate to the next User-Agent and invalidate existing sessions without marking rate-limited."""
        with self._lock:
            self._ua_index = (self._ua_index + 1) % len(YFINANCE_USER_AGENTS)
            self._session_epoch += 1
            target_epoch = self._session_epoch
            logger.warning(
                "YFinanceSessionManager rotated User-Agent due to session refresh/401. UA index: %d, epoch: %d",
                self._ua_index,
                target_epoch,
            )
        # Sweep prior-epoch sessions (burnt crumb/cookie identity). In-flight
        # sessions are spared.
        self._reclaim_epoch_sessions(target_epoch)
        reset_yfinance_auth()

    def is_session_alive(self, session) -> bool:
        """Return True when ``session`` is still tracked in the live session pool.

        Callers that hold a reference to a session (e.g. cached ``yf.Ticker``
        instances that embed one) use this to detect when the session was
        reclaimed by the idle reaper, closed by ``close_all()``, or dropped by
        a UA-rotation epoch sweep — in which case the cached object must be
        rebuilt with a fresh session.
        """
        with self._lock:
            return any(entry[0] is session for entry in self._all_sessions)

    def is_rate_limited(self, key="default"):
        """Check if a service is currently rate-limited."""
        with self._lock:
            if key in self._excluded_until:
                wall_until = self._excluded_until[key]
                mono_rec = self._excluded_until_mono.get(key)
                if mono_rec is not None and mono_rec[0] == wall_until:
                    return time.monotonic() < mono_rec[1]
                return time.time() < wall_until
            return False

    def get_rate_limit_until(self, key="default") -> float:
        """Return UNIX timestamp when rate limit expires, or 0.0 if not limited."""
        with self._lock:
            return self._excluded_until.get(key, 0.0)

    def get_request_interval(self) -> float:
        """Current adaptive spacing interval between yfinance requests (seconds)."""
        with self._lock:
            return self._adaptive_interval_sec

    def clear_rate_limit(self, key="default", expected_until: float | None = None) -> bool:
        """Clear rate limit state for a key.

        ``expected_until`` makes the clear conditional: when supplied, the
        window is cleared only if it still equals the value the caller
        observed.  A concurrent 429 that extended the window in the meantime
        is therefore never erased by a success from an older request.
        Returns ``True`` when the window was cleared.
        """
        with self._lock:
            if key not in self._excluded_until:
                return False
            if expected_until is not None and self._excluded_until[key] != expected_until:
                return False
            self._excluded_until[key] = 0
            self._excluded_until_mono.pop(key, None)
            return True

    def reset_consecutive_401_count(self):
        """Reset the consecutive 401 streak counter (e.g., after a successful request)."""
        with self._lock:
            self._consecutive_401_count = 0

    def close_all(self):
        """Clean up all sessions without blocking under _lock or tearing down active handles."""
        sessions_to_close: list[Any] = []
        closing_ids: list[int] = []
        with self._lock:
            self._closed = True
            entries = list(self._all_sessions)
            self._all_sessions.clear()
            self._session_mono_ts.clear()
            if hasattr(self._local, "sessions"):
                self._local.sessions.clear()
            self._excluded_until.clear()
            self._excluded_until_mono.clear()
            with self._active_sessions_lock:
                active = set(self._active_sessions) | {
                    sid for sid, cnt in self._active_session_counts.items() if cnt > 0
                }
                for entry in entries:
                    sess = entry[0]
                    sid = id(sess)
                    if sid in active:
                        self._closing_sessions.add(sid)
                        self._deferred_close_sessions[sid] = sess
                    else:
                        self._closing_sessions.add(sid)
                        closing_ids.append(sid)
                        sessions_to_close.append(sess)
            from utils.env_helpers import _is_testing

            is_testing = _is_testing()
            self._adaptive_interval_sec = 0.0 if is_testing else YFINANCE_REQ_MIN_INTERVAL_BASE
            self._last_block_ts = 0.0
            self._consecutive_401_count = 0
            self._last_401_ts = 0.0
            self._session_epoch += 1
        try:
            for sess in sessions_to_close:
                try:
                    sess.close()
                except Exception as exc:
                    logger.debug("Failed to close yfinance session: %s", exc)
        finally:
            if closing_ids:
                with self._active_sessions_lock:
                    for sid in closing_ids:
                        self._closing_sessions.discard(sid)


yf_session_manager = YFinanceSessionManager()


def bg_session_reap_loop():
    """Periodically reclaim idle yfinance sessions to bound the pool.

    Long-running processes leak curl_cffi/requests sessions (each holds a
    keep-alive connection pool = sockets/FDs) because UA rotations and many
    worker threads keep creating sessions that were never reclaimed. This loop
    closes idle sessions beyond YFINANCE_SESSION_IDLE_TTL_SEC and enforces the
    hard pool cap, preventing FD/memory exhaustion that makes the app slow and
    eventually unable to fetch data.
    """
    from app_state import app_state

    while not app_state.execution.shutdown_event.is_set():
        try:
            yf_session_manager._reclaim_idle_and_cap()
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Session reaper iteration failed: %s", exc)
        app_state.execution.shutdown_event.wait(YFINANCE_SESSION_RECLAIM_INTERVAL_SEC)
