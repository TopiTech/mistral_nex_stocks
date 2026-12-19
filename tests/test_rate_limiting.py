"""
Rate Limiting Tests - Mistral API and yfinance 429 handling

Tests cover:
- Mistral API 429 streak management (1-10 consecutive failures)
- yfinance 429 circuit breaker (3 consecutive timeout → 20s backoff)
- Retry-After header parsing (seconds, date format, epoch)
- LangSearch rate limiting (1.25s min interval)
"""

import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from datetime import UTC, datetime, timedelta
from email.utils import formatdate

from app import app_state


class MistralRateLimitingTestCase(unittest.TestCase):
    """Test Mistral API 429 streak/backoff via the real state helpers."""

    def setUp(self):
        """Reset app state before each test"""
        app_state.ai.mistral_429_streak = 0
        app_state.ai.mistral_next_allowed_ts = 0.0

    def tearDown(self):
        """Cleanup"""
        app_state.ai.mistral_429_streak = 0
        app_state.ai.mistral_next_allowed_ts = 0.0

    def test_mark_mistral_429_increments_streak(self):
        """mark_mistral_429() increments the streak counter."""
        app_state.ai.mark_mistral_429()
        self.assertEqual(app_state.ai.mistral_429_streak, 1)

    def test_backoff_grows_and_is_capped(self):
        """Backoff grows exponentially and is capped (300s max)."""
        previous = 0.0
        for _ in range(8):
            backoff = app_state.ai.mark_mistral_429()
            self.assertGreaterEqual(backoff, previous)
            previous = backoff
        self.assertLessEqual(previous, 300.0)
        self.assertLessEqual(app_state.ai.mistral_429_streak, 6)

    def test_reset_mistral_streak_clears_limit(self):
        """reset_mistral_streak() clears the streak but keeps the 429 cooldown (R3)."""
        app_state.ai.mark_mistral_429()
        app_state.ai.mark_mistral_429()
        cooldown = app_state.ai.mistral_next_allowed_ts
        self.assertGreater(cooldown, 0.0)
        app_state.ai.reset_mistral_streak()
        self.assertEqual(app_state.ai.mistral_429_streak, 0)
        self.assertEqual(app_state.ai.mistral_next_allowed_ts, cooldown)

    def test_retry_after_honored_as_floor(self):
        """An explicit Retry-After hint is used as a floor for the backoff."""
        before = time.time()
        backoff = app_state.ai.mark_mistral_429(retry_after_sec=200)
        self.assertGreaterEqual(backoff, 200.0)
        self.assertGreaterEqual(app_state.ai.mistral_next_allowed_ts, before + 200)

    def test_retry_after_too_large_for_float_does_not_escape(self):
        """A huge integer Retry-After must fall back to the exponential backoff."""
        app_state.ai.mistral_429_streak = 0
        before = time.time()
        backoff = app_state.ai.mark_mistral_429(retry_after_sec=10**400)
        self.assertGreaterEqual(backoff, 2.0)
        self.assertLessEqual(backoff, 300.0)
        self.assertGreaterEqual(app_state.ai.mistral_next_allowed_ts, before + backoff - 0.1)

    def test_call_slot_jitter_does_not_undercut_retry_after(self):
        from services import ai_service

        now = 1_000.0
        with (
            patch.object(ai_service.time, "time", return_value=now),
            patch.object(ai_service.random, "uniform", return_value=-1.0),
            patch.object(ai_service, "MISTRAL_JITTER_FACTOR", 0.1),
        ):
            app_state.ai.mistral_next_allowed_ts = now + 200.0
            app_state.ai.mistral_last_call_ts = 0.0
            wait = ai_service._acquire_mistral_call_slot(1.0)
        self.assertGreaterEqual(wait, 200.0)

    def test_semaphore_controls_concurrent_calls(self):
        """Semaphore should limit concurrent Mistral calls to 3."""
        sem = app_state.ai.mistral_call_semaphore
        acqs = []
        for i in range(3):
            acquired = sem.acquire(blocking=False)
            self.assertTrue(acquired, f"Should acquire semaphore at index {i}")
            acqs.append(acquired)
        # Try to acquire again (4th time - should fail with blocking=False)
        acquired_4th = sem.acquire(blocking=False)
        self.assertFalse(acquired_4th, "Should not acquire 4th time")
        # Release all acquired slots
        for _ in range(3):
            sem.release()


class YfinanceRateLimitingTestCase(unittest.TestCase):
    """Test yfinance 429 handling via the real market_state helper."""

    def setUp(self):
        """Reset yfinance rate limit state"""
        app_state.market.yfinance_rate_limit_until = 0.0
        app_state.market.yfinance_429_streak = 0
        app_state.market.is_yfinance_rate_limited = False

    def tearDown(self):
        app_state.market.yfinance_rate_limit_until = 0.0
        app_state.market.yfinance_429_streak = 0
        app_state.market.is_yfinance_rate_limited = False

    @patch("market_state.yf_session_manager.mark_rate_limited")
    def test_mark_yf_429_sets_exclusion_window(self, mock_mark):
        """mark_yf_429() records a graduated backoff and bumps the streak."""
        before = time.time()
        backoff = app_state.market.mark_yf_429()
        self.assertGreaterEqual(backoff, 5)
        self.assertGreaterEqual(app_state.market.yfinance_rate_limit_until, before + backoff - 1)
        self.assertEqual(app_state.market.yfinance_429_streak, 1)
        mock_mark.assert_called_once()

    @patch("market_state.yf_session_manager.mark_rate_limited")
    def test_mark_yf_429_window_is_monotonic(self, mock_mark):
        """A shorter subsequent backoff must NOT shrink the recorded window."""
        app_state.market.yfinance_rate_limit_until = time.time() + 600
        app_state.market.mark_yf_429()
        self.assertGreaterEqual(app_state.market.yfinance_rate_limit_until, time.time() + 599)

    @patch("market_state.yf_session_manager.mark_rate_limited")
    def test_mark_yf_429_extends_window(self, mock_mark):
        """A larger Retry-After hint extends the recorded window."""
        app_state.market.yfinance_rate_limit_until = time.time() + 5
        app_state.market.mark_yf_429(retry_after=200)
        self.assertGreaterEqual(app_state.market.yfinance_rate_limit_until, time.time() + 199)

    @patch("market_state.yf_session_manager.get_rate_limit_until", return_value=0.0)
    @patch("market_state.yf_session_manager.is_rate_limited", return_value=False)
    def test_local_backoff_survives_failed_session_manager_update(
        self, _mock_is_limited, _mock_until
    ):
        """A 429 must still block requests when the shared manager update fails."""
        with patch(
            "market_state.yf_session_manager.mark_rate_limited",
            side_effect=RuntimeError("session manager unavailable"),
        ):
            app_state.market.mark_yf_429()

        self.assertTrue(app_state.market.is_yf_rate_limited())
        self.assertGreater(app_state.market.get_yf_rate_limit_until(), time.time())

    @patch("market_state.yf_session_manager.is_rate_limited", return_value=False)
    def test_local_flag_clears_only_after_local_window(self, _mock_is_limited):
        """The local 429 flag remains authoritative until its own window expires."""
        app_state.market.is_yfinance_rate_limited = True
        app_state.market.yfinance_rate_limit_until = time.time() + 60

        self.assertTrue(app_state.market.is_yf_rate_limited())
        self.assertTrue(app_state.market.is_yfinance_rate_limited)

        app_state.market.yfinance_rate_limit_until = time.time() - 1
        self.assertFalse(app_state.market.is_yf_rate_limited())
        self.assertFalse(app_state.market.is_yfinance_rate_limited)

    @patch("market_state.yf_session_manager.get_rate_limit_until", return_value=0.0)
    @patch("market_state.yf_session_manager.is_rate_limited", return_value=False)
    def test_stale_local_timestamp_without_flag_does_not_limit(
        self, _mock_is_limited, _mock_until
    ):
        """A future timestamp left by older code must not block on its own (M29)."""
        app_state.market.yfinance_rate_limit_until = time.time() + 300

        self.assertFalse(app_state.market.is_yf_rate_limited())
        self.assertEqual(app_state.market.get_yf_rate_limit_until(), 0.0)


class RetryAfterParsingTestCase(unittest.TestCase):
    """Test the real parse_retry_after helper in seconds and HTTP-date formats."""

    @staticmethod
    def _resp(headers):
        from types import SimpleNamespace

        # SimpleNamespace (NOT MagicMock): a MagicMock auto-creates a
        # ``.response`` attribute, which routes parsing down the exception/
        # response-wrapper branch instead of the plain-response branch.
        return SimpleNamespace(headers=headers)

    def test_retry_after_seconds_format(self):
        """Retry-After: 120 (seconds) should be parsed correctly."""
        from utils.http_utils import parse_retry_after

        self.assertEqual(parse_retry_after(self._resp({"Retry-After": "120"})), 120)

    def test_retry_after_http_date_format(self):
        """Retry-After: <HTTP-date> should be parsed to a delay in seconds."""
        from utils.http_utils import parse_retry_after

        future_time = datetime.now(UTC) + timedelta(seconds=60)
        http_date = formatdate(timeval=future_time.timestamp(), localtime=False, usegmt=True)
        delay = parse_retry_after(self._resp({"Retry-After": http_date}))
        self.assertIsNotNone(delay)
        self.assertGreaterEqual(delay, 59)
        self.assertLess(delay, 61)

    def test_retry_after_exception_wrapper(self):
        """Exceptions carrying a response (e.g. requests.HTTPError) are unwrapped."""
        from types import SimpleNamespace

        from utils.http_utils import parse_retry_after

        exc = SimpleNamespace(response=SimpleNamespace(headers={"retry-after": "45"}))
        self.assertEqual(parse_retry_after(exc), 45)

    def test_retry_after_invalid_format_returns_none(self):
        """Invalid Retry-After should be ignored (return None)."""
        from utils.http_utils import parse_retry_after

        self.assertIsNone(parse_retry_after(self._resp({"Retry-After": "invalid-format"})))

    def test_retry_after_missing_header_returns_none(self):
        """Absent Retry-After header should return None."""
        from utils.http_utils import parse_retry_after

        self.assertIsNone(parse_retry_after(self._resp({})))
        self.assertIsNone(parse_retry_after(None))


class LangSearchRateLimitingTestCase(unittest.TestCase):
    """Test LangSearch rate limiting via the real slot/cooldown helpers."""

    def setUp(self):
        """Reset LangSearch state"""
        app_state.ai.langsearch_next_allowed_ts = 0.0
        app_state.ai.langsearch_min_interval_sec = 1.25
        app_state.ai.langsearch_429_cooldown_sec = 60.0

    def tearDown(self):
        app_state.ai.langsearch_next_allowed_ts = 0.0

    def test_langsearch_slot_wait_is_bounded(self):
        """A long cooldown must fail fast instead of sleeping for minutes."""
        from services.search.langsearch import (
            _LANGSEARCH_SLOT_MAX_WAIT_SEC,
            _langsearch_acquire_slot,
        )

        app_state.ai.langsearch_next_allowed_ts = time.time() + 90
        app_state.ai.langsearch_min_interval_sec = 1.25
        start = time.time()
        with self.assertRaises(RuntimeError):
            _langsearch_acquire_slot()
        # Must fail fast (far below the 90s cooldown).
        self.assertLess(time.time() - start, _LANGSEARCH_SLOT_MAX_WAIT_SEC + 2)

    def test_langsearch_slot_short_wait_is_respected(self):
        """A wait within the bound is applied (no error)."""
        from services.search.langsearch import _langsearch_acquire_slot

        app_state.ai.langsearch_next_allowed_ts = time.time() + 0.05
        start = time.time()
        _langsearch_acquire_slot()
        self.assertGreaterEqual(time.time() - start, 0.04)

    def test_langsearch_429_cooldown_recorded(self):
        """A 429 marks the next-allowed timestamp with the cooldown floor."""
        from services.search.langsearch import _langsearch_mark_retry_after_429

        before = time.time()
        _langsearch_mark_retry_after_429()
        self.assertGreaterEqual(app_state.ai.langsearch_next_allowed_ts, before + 59)

    def test_langsearch_429_retry_after_floor(self):
        """A server Retry-After hint is respected as a floor."""
        from services.search.langsearch import _langsearch_mark_retry_after_429

        before = time.time()
        _langsearch_mark_retry_after_429(retry_after_sec=30)
        self.assertGreaterEqual(app_state.ai.langsearch_next_allowed_ts, before + 29)


class CacheStampedePreventionTestCase(unittest.TestCase):
    """Test cache stampede prevention mechanism"""

    def _release_lock_if_held(self, lock):
        if lock.locked():
            try:
                lock.release()
            except RuntimeError:
                pass

    def setUp(self):
        """Reset fetch events"""
        with app_state.cache.fetch_events_lock:
            app_state.cache.fetch_events.clear()
        self._release_lock_if_held(app_state.cache.fetch_events_lock)

    def tearDown(self):
        """Clean up fetch events after test"""
        with app_state.cache.fetch_events_lock:
            app_state.cache.fetch_events.clear()
        self._release_lock_if_held(app_state.cache.fetch_events_lock)

    def test_fetch_event_created_per_key(self):
        """Each cache key should have its own distinct Event instance during fetch."""
        import threading

        from utils.caching import clear_cache_key, get_cached

        key1 = "stock:TESTEVENT1"
        key2 = "stock:TESTEVENT2"
        started = {key1: threading.Event(), key2: threading.Event()}
        release = threading.Event()
        seen_events = {}

        def make_fetcher(k):
            def _fetch():
                started[k].set()
                release.wait(timeout=5.0)
                return {"key": k}

            return _fetch

        t1 = threading.Thread(target=lambda: get_cached(key1, make_fetcher(key1), duration=60))
        t2 = threading.Thread(target=lambda: get_cached(key2, make_fetcher(key2), duration=60))
        t1.start()
        t2.start()
        try:
            self.assertTrue(started[key1].wait(timeout=3.0))
            self.assertTrue(started[key2].wait(timeout=3.0))
            with app_state.cache.fetch_events_lock:
                seen_events[key1] = app_state.cache.fetch_events.get((key1, 60))
                seen_events[key2] = app_state.cache.fetch_events.get((key2, 60))
            self.assertIsInstance(seen_events[key1], threading.Event)
            self.assertIsInstance(seen_events[key2], threading.Event)
            self.assertIsNot(seen_events[key1], seen_events[key2])
        finally:
            release.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            clear_cache_key(key1)
            clear_cache_key(key2)

    def test_concurrent_requests_block_on_same_key(self):
        """Concurrent requests for same key should serialize via Event wait"""
        import threading

        key = "stock:TESTSerialize"
        call_count = 0
        call_log = []
        first_call_done = threading.Event()

        def fetch_func():
            nonlocal call_count
            call_count += 1
            call_log.append(time.time())
            if call_count == 1:
                time.sleep(0.1)
                first_call_done.set()
                time.sleep(0.2)
            return {"price": 150.0}

        app_state.cache.fetch_events = {}

        results = []

        def worker():
            from utils.caching import get_cached

            results.append(get_cached(key, fetch_func, duration=60))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        first_call_done.wait(timeout=2)
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(call_count, 1, "fetch_func should be called only once")
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], {"price": 150.0})
        self.assertEqual(results[1], {"price": 150.0})


class TimeoutParametersTestCase(unittest.TestCase):
    """Test the real timeout/retry constants used by the fetchers."""

    def test_timeout_constants_load(self):
        from constants import (
            HISTORY_SEMAPHORE_TIMEOUT,
            YFINANCE_MAX_RETRIES,
            YFINANCE_TIMEOUT_BATCH,
            YFINANCE_TIMEOUT_SINGLE,
        )

        self.assertGreaterEqual(YFINANCE_TIMEOUT_BATCH, 1)
        self.assertGreaterEqual(YFINANCE_TIMEOUT_SINGLE, 1)
        self.assertGreaterEqual(HISTORY_SEMAPHORE_TIMEOUT, 1)
        self.assertGreaterEqual(YFINANCE_MAX_RETRIES, 0)

    def test_semaphore_allows_three_concurrent_mistral_calls(self):
        """Only 3 concurrent Mistral calls allowed."""
        sem = app_state.ai.mistral_call_semaphore
        acqs = []
        for i in range(3):
            acquired = sem.acquire(blocking=False)
            self.assertTrue(acquired, f"Should acquire at {i}")
            acqs.append(acquired)

        # Cannot acquire 4th
        acquired4 = sem.acquire(blocking=False)
        self.assertFalse(acquired4)

        for _ in range(3):
            sem.release()


class AdaptiveIntervalDecayTestCase(unittest.TestCase):
    """Test the adaptive spacing math in YFinanceSessionManager.

    The single source of truth for inter-request pacing is now
    ``YFinanceSessionManager._compute_wait`` (relaxes toward base after a quiet
    period) and ``_handle_block`` (grows on a Yahoo 401/402/429/439). The old
    double-throttle in ``acquire_yfinance_slot`` no longer exists, so these
    tests target the session manager directly.
    """

    def setUp(self):
        from session_manager import YFinanceSessionManager

        YFinanceSessionManager._reset_for_testing()
        # Patch the crumb reset so tests never touch the real yfinance singleton.
        self._reset_patch = patch("session_manager.reset_yfinance_auth", return_value=None)
        self._reset_patch.start()
        self.mgr = YFinanceSessionManager()
        self.mgr._adaptive_interval_sec = 3.0
        self.mgr._last_block_ts = 0.0
        self.mgr._last_request_ts = 0.0
        self.mgr._consecutive_401_count = 0
        self.mgr._excluded_until = {}

    def tearDown(self):
        self._reset_patch.stop()
        from session_manager import YFinanceSessionManager

        YFinanceSessionManager._reset_for_testing()

    def test_compute_wait_returns_zero_when_quiet_and_at_base(self):
        """When already at base interval and quiet, no extra wait is added."""
        from constants import YFINANCE_REQ_MIN_INTERVAL_BASE

        self.mgr._adaptive_interval_sec = YFINANCE_REQ_MIN_INTERVAL_BASE
        self.mgr._last_block_ts = 0.0  # long ago -> decay already settled
        self.mgr._last_request_ts = 0.0
        wait = self.mgr._compute_wait()
        self.assertAlmostEqual(wait, 0.0, places=3)

    def test_compute_wait_honours_spacing(self):
        """_compute_wait enforces the current adaptive interval between calls."""
        self.mgr._adaptive_interval_sec = 3.0
        self.mgr._last_request_ts = time.time()
        wait = self.mgr._compute_wait()
        self.assertGreaterEqual(wait, 2.0)  # ~3s minus the tiny elapsed

    def test_compute_wait_does_not_sleep_through_backward_clock_step(self):
        """A reservation left in the future must not become an hours-long sleep.

        ``_last_request_ts`` is wall-clock based. If the clock steps backwards
        after a request reserved the next slot, the naive ``min_interval -
        elapsed`` formula returns the full skew as sleep time, stalling every
        yfinance fetch in the process. The wait must be bounded by the current
        interval and the reservation re-anchored on the new clock.
        """
        self.mgr._adaptive_interval_sec = 3.0
        self.mgr._last_request_ts = time.time() + 3600.0
        wait = self.mgr._compute_wait()
        self.assertGreaterEqual(wait, 0.0)
        self.assertLessEqual(wait, 3.0)
        self.assertAlmostEqual(self.mgr._last_request_ts, time.time() + wait, delta=1.0)

    def test_compute_wait_handles_small_backward_clock_step(self):
        """A sub-minute clock step must not be slept through either."""
        self.mgr._adaptive_interval_sec = 3.0
        self.mgr._last_request_ts = time.time() + 30.0
        wait = self.mgr._compute_wait()
        self.assertGreaterEqual(wait, 0.0)
        self.assertLessEqual(wait, 3.0)

    def test_handle_block_grows_interval_and_uses_status_window(self):
        """A 429 block must grow the adaptive interval and set a ~300s exclusion."""
        before = self.mgr._adaptive_interval_sec
        fake_resp = MagicMock()
        fake_resp.url = "https://query1.finance.yahoo.com/v8/finance/chart/AAPL"
        fake_resp.headers = {}
        self.mgr._handle_block(429, fake_resp)
        self.assertGreater(self.mgr._adaptive_interval_sec, before)
        self.assertGreaterEqual(self.mgr._excluded_until.get("yfinance", 0) - time.time(), 250)

    def test_handle_block_401_window_is_short_but_nonzero(self):
        """401 (Invalid Crumb) does not set exclusion window and does not rate-limit."""
        fake_resp = MagicMock()
        fake_resp.url = "https://query1.finance.yahoo.com/v8/finance/chart/AAPL"
        fake_resp.headers = {}
        self.mgr._handle_block(401, fake_resp)
        self.assertFalse(self.mgr.is_rate_limited("yfinance"))

    def test_401_streak_accelerates_growth(self):
        """Consecutive 401s should rotate UA/epoch but not grow the pacing interval."""
        fake_resp = MagicMock()
        fake_resp.url = "https://query1.finance.yahoo.com/v8/finance/chart/AAPL"
        fake_resp.headers = {}
        before_epoch = self.mgr._session_epoch
        self.mgr._handle_block(401, fake_resp)
        after_first = self.mgr._adaptive_interval_sec
        self.mgr._handle_block(401, fake_resp)
        after_second = self.mgr._adaptive_interval_sec

        self.assertEqual(after_first, after_second)
        self.assertEqual(self.mgr._session_epoch, before_epoch + 2)

    def test_handle_block_invokes_crumb_reset(self):
        """Every block must force a yfinance crumb/cookie reset."""
        fake_resp = MagicMock()
        fake_resp.url = "https://query1.finance.yahoo.com/v8/finance/chart/AAPL"
        fake_resp.headers = {}
        with patch("session_manager.reset_yfinance_auth") as reset_mock:
            self.mgr._handle_block(429, fake_resp)
            reset_mock.assert_called_once()


class RateLimitSkipPollingDuplicatesTestCase(unittest.TestCase):
    """Test skip_polling_duplicates in the rate_limit decorator.

    Polling requests that repeat the same ``request_token`` must not consume
    the endpoint quota, while distinct tokens still count normally.
    """

    def setUp(self):
        from route_helpers import (
            _rate_limit_distinct_token_counts,
            _rate_limit_lock,
            _rate_limit_store,
            _rate_limit_window_by_key,
        )

        with _rate_limit_lock:
            _rate_limit_store.clear()
            _rate_limit_window_by_key.clear()
            _rate_limit_distinct_token_counts.clear()

    def tearDown(self):
        from route_helpers import (
            _rate_limit_distinct_token_counts,
            _rate_limit_lock,
            _rate_limit_store,
            _rate_limit_window_by_key,
        )

        with _rate_limit_lock:
            _rate_limit_store.clear()
            _rate_limit_window_by_key.clear()
            _rate_limit_distinct_token_counts.clear()

    def _build_decorated(self, max_requests=2, observed_content_limits=None):
        """Build a tiny Flask app with a rate-limited route."""
        from flask import Flask, jsonify, request

        from route_helpers import rate_limit

        app = Flask(__name__)
        app.config["TESTING"] = True

        @app.route("/api/chat", methods=["POST"])
        @rate_limit(max_requests=max_requests, window_seconds=60, skip_polling_duplicates=True)
        def chat():
            if observed_content_limits is not None:
                observed_content_limits.append(request.max_content_length)
            body = request.get_json(silent=True) or {}
            return jsonify({"ok": True, "token": body.get("request_token")})

        return app

    def test_same_token_polls_do_not_consume_quota(self):
        """Repeated requests with the same token must never hit 429."""
        app = self._build_decorated()
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.200"}

        token = "abcdefghijklmnopqrstuvwxyz123456"
        for _ in range(50):  # far beyond max_requests=2
            resp = client.post(
                "/api/chat",
                json={"request_token": token},
                environ_base=env,
            )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

    def test_polling_token_lookup_applies_json_limit_before_the_handler(self):
        """The decorator must not parse a chunked body under a broader limit first."""
        from constants import MAX_JSON_SIZE

        observed_content_limits = []
        app = self._build_decorated(observed_content_limits=observed_content_limits)
        response = app.test_client().post(
            "/api/chat",
            json={"request_token": "bounded-token-000000000000000000000000"},
            environ_base={"REMOTE_ADDR": "192.168.1.205"},
        )

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(observed_content_limits, [MAX_JSON_SIZE + 1])

    def test_skip_handler_runs_outside_the_global_lock(self):
        """A repeated-token poll must NOT run its handler while holding the global
        rate-limit lock (R1): a long-running poll (chat waits up to ~8s) would
        otherwise serialize every other rate-limited endpoint behind it."""
        from flask import Flask, jsonify

        from route_helpers import _rate_limit_lock, rate_limit

        app = Flask(__name__)
        app.config["TESTING"] = True

        @app.route("/api/chat", methods=["POST"])
        @rate_limit(max_requests=2, window_seconds=60, skip_polling_duplicates=True)
        def chat():
            # Regression: with the old implementation the handler ran inside
            # ``with _rate_limit_lock``, so the lock would be held here and a
            # concurrent request to any other rate-limited endpoint would block.
            assert not _rate_limit_lock.locked(), "global rate-limit lock held in handler"
            return jsonify({"ok": True})

        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.210"}
        token = "abcdefghijklmnopqrstuvwxyz123456"
        # First request records the token; subsequent polls take the skip path.
        for _ in range(3):
            resp = client.post(
                "/api/chat",
                json={"request_token": token},
                environ_base=env,
            )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

    def test_distinct_tokens_consume_quota(self):
        """Distinct request tokens must be counted toward the limit."""
        app = self._build_decorated()
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.201"}

        for i in range(2):
            resp = client.post(
                "/api/chat",
                json={"request_token": f"tok{i:040d}"},
                environ_base=env,
            )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

        # Third distinct token exceeds max_requests=2 -> 429
        resp = client.post(
            "/api/chat",
            json={"request_token": "tok2" + "0" * 38},
            environ_base=env,
        )
        self.assertEqual(resp.status_code, 429, resp.get_data(as_text=True))

    def test_quota_rejected_token_cannot_become_a_polling_skip_identity(self):
        """A token first rejected by quota must remain rejected on retry."""
        app = self._build_decorated(max_requests=1)
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.202"}

        accepted = client.post(
            "/api/chat",
            json={"request_token": "accepted-token-000000000000000000000000"},
            environ_base=env,
        )
        rejected = client.post(
            "/api/chat",
            json={"request_token": "rejected-token-000000000000000000000000"},
            environ_base=env,
        )
        retry = client.post(
            "/api/chat",
            json={"request_token": "rejected-token-000000000000000000000000"},
            environ_base=env,
        )

        self.assertEqual(accepted.status_code, 200, accepted.get_data(as_text=True))
        self.assertEqual(rejected.status_code, 429, rejected.get_data(as_text=True))
        self.assertEqual(retry.status_code, 429, retry.get_data(as_text=True))

    def test_simultaneous_first_polls_keep_one_token_identity(self):
        """Concurrent first polls of one token must not consume two quotas."""
        from route_helpers import _resolve_rate_limit

        app = self._build_decorated(max_requests=1)
        barrier = threading.Barrier(2)

        def synchronized_resolve(*args, **kwargs):
            barrier.wait(timeout=5)
            return _resolve_rate_limit(*args, **kwargs)

        def post_same_token():
            with app.test_client() as client:
                response = client.post(
                    "/api/chat",
                    json={"request_token": "simultaneous-token-000000000000000000000"},
                    environ_base={"REMOTE_ADDR": "192.168.1.203"},
                )
            return response.status_code

        with patch("route_helpers._resolve_rate_limit", side_effect=synchronized_resolve):
            with ThreadPoolExecutor(max_workers=2) as executor:
                statuses = list(executor.map(lambda _index: post_same_token(), range(2)))

        self.assertEqual(sorted(statuses), [200, 200])

    def test_same_token_polls_are_bounded_by_per_token_cap(self):
        """Reusing one request_token must NOT bypass the quota indefinitely.

        Regression (rate-limit bypass): the skip_polling_duplicates path used
        to let ANY number of same-token requests through without consuming the
        endpoint quota. After the short-lived result cache expires, every poll
        can start a NEW upstream (paid) AI job, so a single reused token could
        burn unlimited Mistral quota. The per-token poll budget bounds this:
        once exhausted, same-token requests are counted against the normal
        quota and receive 429.
        """
        app = self._build_decorated()
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.220"}
        token = "abcdefghijklmnopqrstuvwxyz123456"

        with patch("route_helpers._RATE_LIMIT_MAX_TOKEN_POLLS", 5):
            statuses = []
            for _ in range(10):
                resp = client.post(
                    "/api/chat",
                    json={"request_token": token},
                    environ_base=env,
                )
                statuses.append(resp.status_code)

        # Request 1 registers the token and is counted (200). Requests 2-6 use
        # the 5-poll skip budget (200). Request 7+ exceeds the budget, is
        # counted against max_requests=2 and must be rate limited.
        self.assertEqual(statuses[:6], [200] * 6)
        self.assertEqual(statuses[6:], [429] * 4)

    def test_expired_polling_token_rejoins_the_current_endpoint_quota(self):
        """An expired token cannot keep bypassing a later rate-limit window.

        A polling-token bucket is deliberately separate from the endpoint
        bucket.  It must nevertheless expire on the same effective window:
        otherwise a token first seen in a previous window skips the first
        request in every later window, leaving an upstream-capable request
        outside the endpoint quota.
        """
        from route_helpers import _rate_limit_lock, _rate_limit_store

        app = self._build_decorated(max_requests=1)
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.223"}
        first_token = "expired-polling-token-000000000000000000000"
        competing_token = "current-window-token-000000000000000000000"

        first = client.post(
            "/api/chat", json={"request_token": first_token}, environ_base=env
        )
        self.assertEqual(first.status_code, 200, first.get_data(as_text=True))

        # Age both the endpoint and polling-token entries beyond their
        # 60-second window without waiting in the test.
        with _rate_limit_lock:
            expired_at = time.monotonic() - 61
            for key in list(_rate_limit_store):
                _rate_limit_store[key] = [expired_at]

        with patch("route_helpers._is_polling_token_inflight", return_value=True):
            expired = client.post(
                "/api/chat", json={"request_token": first_token}, environ_base=env
            )
            competing = client.post(
                "/api/chat", json={"request_token": competing_token}, environ_base=env
            )

        self.assertEqual(expired.status_code, 200, expired.get_data(as_text=True))
        self.assertEqual(competing.status_code, 429, competing.get_data(as_text=True))

    def test_polling_token_uses_effective_endpoint_window(self):
        """A configured endpoint window must also expire its polling token bucket.

        The polling-duplicate entry used to retain the decorator's 60-second
        default even when MNS_RATE_LIMIT_CHAT_WINDOW overrode the endpoint to a
        shorter period. That made the bounded bypass last longer than the
        configured endpoint policy.
        """
        from route_helpers import _rate_limit_lock, _rate_limit_store, _rate_limit_window_by_key

        app = self._build_decorated()
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.222"}

        with patch.dict("os.environ", {"MNS_RATE_LIMIT_CHAT_WINDOW": "1"}, clear=False):
            response = client.post(
                "/api/chat",
                json={"request_token": "effective-window-token-000000000000000000"},
                environ_base=env,
            )

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        with _rate_limit_lock:
            token_windows = [
                window
                for key, window in _rate_limit_window_by_key.items()
                if ":token:" in key and key in _rate_limit_store
            ]
        self.assertEqual(token_windows, [1])

    def test_default_poll_cap_bounds_reused_token(self):
        """With the default cap (120) a reused token is still eventually 429.

        Legitimate UI polling never approaches the cap (the chat/analyze-v2
        clients poll at most ~8 times per job), so normal use is unaffected
        while the unbounded-bypass regression is closed even with defaults.
        """
        app = self._build_decorated()
        client = app.test_client()
        env = {"REMOTE_ADDR": "192.168.1.221"}
        token = "abcdefghijklmnopqrstuvwxyz123456"

        statuses = []
        for _ in range(125):
            resp = client.post(
                "/api/chat",
                json={"request_token": token},
                environ_base=env,
            )
            statuses.append(resp.status_code)

        # 1 (registration, counted) + 120 (skip budget) + 1 (first
        # fall-through, which pushes the count to max_requests=2 and passes)
        # -> 121x200; the remaining requests exceed max_requests=2 -> 429.
        self.assertEqual(statuses[:121], [200] * 121)
        self.assertEqual(statuses[121:], [429] * 4)


if __name__ == "__main__":
    unittest.main()
