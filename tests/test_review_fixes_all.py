"""
Comprehensive test suite verifying fixes for Code Review findings (H-1..H-3, M-1..M-6, L-1..L-5).
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from native_host.native_host import _safe_float_env, _safe_int_env
from route_helpers import cleanup_history_circuit_state
from services.news_service import _wrap_cdata
from utils.disk_cache import StockDiskCache


def test_wrap_cdata_clean_and_escaped():
    """Verify H-2: _wrap_cdata produces clean, non-nested CDATA blocks with breakout protection."""
    assert _wrap_cdata(None) == "<![CDATA[データなし]]>"
    assert _wrap_cdata("") == "<![CDATA[データなし]]>"

    normal_text = "Sample market news headline"
    wrapped = _wrap_cdata(normal_text)
    assert wrapped == "<![CDATA[Sample market news headline]]>"
    assert wrapped.count("<![CDATA[") == 1
    assert wrapped.count("]]>") == 1

    injection_text = "Headline with ]]> breakout attempt"
    wrapped_inj = _wrap_cdata(injection_text)
    assert "]]]]><![CDATA[>" in wrapped_inj
    assert wrapped_inj.startswith("<![CDATA[")
    assert wrapped_inj.endswith("]]>")


def test_stock_disk_cache_lazy_initialization():
    """Verify H-3: StockDiskCache does not create directories at instantiation time."""
    with tempfile.TemporaryDirectory() as tmpdir:
        non_existent_dir = Path(tmpdir) / "sub_cache_dir"
        assert not non_existent_dir.exists()

        cache = StockDiskCache(cache_dir=non_existent_dir, enable_cleanup=False)
        # Directory should NOT exist immediately after instantiation
        assert not non_existent_dir.exists()

        # Operation triggers lazy directory creation
        cache.set("test_key", {"data": 123})
        assert non_existent_dir.exists()
        assert cache.get("test_key") == {"data": 123}


def test_native_host_safe_env_parsing():
    """Verify L-5: _safe_int_env and _safe_float_env handle invalid string values gracefully."""
    with patch.dict(os.environ, {"TEST_INT_KEY": "invalid_num", "TEST_FLOAT_KEY": "not_a_float"}):
        assert _safe_int_env("TEST_INT_KEY", 1024) == 1024
        assert _safe_float_env("TEST_FLOAT_KEY", 1.5) == 1.5

    with patch.dict(os.environ, {"TEST_INT_KEY": "2048", "TEST_FLOAT_KEY": "2.5"}):
        assert _safe_int_env("TEST_INT_KEY", 1024) == 2048
        assert _safe_float_env("TEST_FLOAT_KEY", 1.5) == 2.5


def test_native_host_rate_limit_env_rejects_unsafe_windows_and_counts():
    """R1: malformed rate-limit windows must not disable IPC throttling."""
    import native_host.native_host as native_host_module
    from tests.test_support.native_host_state import isolated_native_host_rate_limit

    for raw in ("nan", "inf", "-inf", "not-a-float"):
        with patch.dict(os.environ, {"TEST_RATE_WINDOW": raw}):
            assert _safe_float_env("TEST_RATE_WINDOW", 30.0, min_value=0.001) == 30.0
    for raw in ("0", "-1"):
        with patch.dict(os.environ, {"TEST_RATE_WINDOW": raw}):
            assert _safe_float_env("TEST_RATE_WINDOW", 30.0, min_value=0.001) == 0.001

    with patch.dict(os.environ, {"TEST_RATE_MAX": "0"}):
        assert _safe_int_env("TEST_RATE_MAX", 3, min_value=1) == 1
    with patch.dict(os.environ, {"TEST_RATE_MAX": "-1"}):
        assert _safe_int_env("TEST_RATE_MAX", 3, min_value=1) == 1

    old_rate_max = native_host_module._NATIVE_RATE_LIMIT_MAX
    old_rate_window = native_host_module._NATIVE_RATE_LIMIT_WINDOW
    old_token_max = native_host_module._NATIVE_TOKEN_ACTION_MAX
    old_token_window = native_host_module._NATIVE_TOKEN_ACTION_WINDOW
    try:
        with isolated_native_host_rate_limit(native_host_module):
            native_host_module._NATIVE_RATE_LIMIT_MAX = _safe_int_env(
                "TEST_RATE_MAX", 10, min_value=1
            )
            native_host_module._NATIVE_RATE_LIMIT_WINDOW = _safe_float_env(
                "TEST_RATE_WINDOW", 1.0, min_value=0.001
            )
            with patch.dict(os.environ, {"TEST_RATE_MAX": "0", "TEST_RATE_WINDOW": "0"}):
                native_host_module._NATIVE_RATE_LIMIT_MAX = _safe_int_env(
                    "TEST_RATE_MAX", 10, min_value=1
                )
                native_host_module._NATIVE_RATE_LIMIT_WINDOW = _safe_float_env(
                    "TEST_RATE_WINDOW", 1.0, min_value=0.001
                )
            assert native_host_module._NATIVE_RATE_LIMIT_MAX == 1
            assert native_host_module._NATIVE_RATE_LIMIT_WINDOW == 0.001
            # The clamp above is the contract under test. The behavioural check
            # needs a frozen clock: with a 1 ms window the two calls race the
            # wall clock (and the cross-process ledger's file I/O) instead of the
            # limiter, which made the assertion order- and machine-dependent.
            with patch("time.time", return_value=1_000_000.0):
                assert native_host_module._check_rate_limit() is True
                assert native_host_module._check_rate_limit() is False

        with isolated_native_host_rate_limit(native_host_module):
            native_host_module._NATIVE_TOKEN_ACTION_MAX = _safe_int_env(
                "TEST_RATE_MAX", 3, min_value=1
            )
            native_host_module._NATIVE_TOKEN_ACTION_WINDOW = _safe_float_env(
                "TEST_RATE_WINDOW", 30.0, min_value=0.001
            )
            with patch.dict(os.environ, {"TEST_RATE_MAX": "0", "TEST_RATE_WINDOW": "0"}):
                native_host_module._NATIVE_TOKEN_ACTION_MAX = _safe_int_env(
                    "TEST_RATE_MAX", 3, min_value=1
                )
                native_host_module._NATIVE_TOKEN_ACTION_WINDOW = _safe_float_env(
                    "TEST_RATE_WINDOW", 30.0, min_value=0.001
                )
            assert native_host_module._NATIVE_TOKEN_ACTION_MAX == 1
            assert native_host_module._NATIVE_TOKEN_ACTION_WINDOW == 0.001
            with patch("time.time", return_value=1_000_000.0):
                assert native_host_module._token_action_allowed() is True
                assert native_host_module._token_action_allowed() is False
    finally:
        native_host_module._NATIVE_RATE_LIMIT_MAX = old_rate_max
        native_host_module._NATIVE_RATE_LIMIT_WINDOW = old_rate_window
        native_host_module._NATIVE_TOKEN_ACTION_MAX = old_token_max
        native_host_module._NATIVE_TOKEN_ACTION_WINDOW = old_token_window


def test_cleanup_history_circuit_state_brackets():
    """Verify M-2: cleanup_history_circuit_state evaluates conditions correctly with explicit grouping."""
    from app_state import app_state
    from market_state import CircuitState

    try:
        with app_state.market.history_circuit_lock:
            app_state.market.history_circuit_state["SYM_OPEN_STALE"] = CircuitState(
                status="OPEN", open_until=10.0, timeout_streak=5
            )
            app_state.market.history_circuit_state["SYM_CLOSED_CLEAN"] = CircuitState(
                status="CLOSED", open_until=0.0, timeout_streak=0
            )
            app_state.market.history_circuit_state["SYM_CLOSED_STREAK"] = CircuitState(
                status="CLOSED", open_until=0.0, timeout_streak=2
            )

        # Run cleanup with now_ts = 1000.0 (stale_after_sec = 600)
        cleanup_history_circuit_state(now_ts=1000.0, stale_after_sec=600)

        with app_state.market.history_circuit_lock:
            # Open stale and closed clean should be removed
            assert "SYM_OPEN_STALE" not in app_state.market.history_circuit_state
            assert "SYM_CLOSED_CLEAN" not in app_state.market.history_circuit_state
            # Closed with active streak should remain
            assert "SYM_CLOSED_STREAK" in app_state.market.history_circuit_state
    finally:
        with app_state.market.history_circuit_lock:
            for key in ("SYM_OPEN_STALE", "SYM_CLOSED_CLEAN", "SYM_CLOSED_STREAK"):
                app_state.market.history_circuit_state.pop(key, None)


def test_native_host_safe_int_env_min_value_floor():
    """R18: _safe_int_env clamps values below min_value to the floor so a
    mis-set NATIVE_HOST_MAX_MESSAGE_BYTES cannot break framing/drain logic."""
    with patch.dict(os.environ, {"TEST_MIN_KEY": "1"}):
        assert _safe_int_env("TEST_MIN_KEY", 1024, min_value=4096) == 4096
        assert _safe_int_env("TEST_MIN_KEY", 1024, min_value=None) == 1
        # Invalid strings still fall back to the default (not the floor).
    with patch.dict(os.environ, {"TEST_MIN_KEY": "invalid"}):
        assert _safe_int_env("TEST_MIN_KEY", 1024, min_value=4096) == 1024
    with patch.dict(os.environ, {"TEST_MIN_KEY": "8192"}):
        assert _safe_int_env("TEST_MIN_KEY", 1024, min_value=4096) == 8192


def test_concurrent_cleanup_history_circuit_and_disk_cache(tmp_path: Path) -> None:
    """Concurrent cleanup_history_circuit_state and DiskCache._maybe_run_cleanup stay race-free."""
    import concurrent.futures
    import threading

    from app_state import app_state
    from market_state import CircuitState

    barrier = threading.Barrier(8)
    # The cleanup helper throttles repeated no-timestamp calls. Another test in
    # the same process may have just run it (e.g. through stock_service), so
    # reset the throttle to keep this concurrency test order-independent.
    import route_helpers

    previous_cleanup_ts = route_helpers._circuit_cleanup_ts
    route_helpers._circuit_cleanup_ts = 0.0
    try:
        with app_state.market.history_circuit_lock:
            for idx in range(20):
                app_state.market.history_circuit_state[f"CONC_STALE_{idx}"] = CircuitState(
                    status="OPEN", open_until=1.0, timeout_streak=3
                )
        cache = StockDiskCache(
            cache_dir=tmp_path / "conc_cache",
            default_ttl=60,
            max_entries=16,
            enable_cleanup=True,
        )

        def _worker(idx: int) -> None:
            barrier.wait(timeout=5.0)
            if idx % 2 == 0:
                cleanup_history_circuit_state(now_ts=None, stale_after_sec=60)
            else:
                cache._maybe_run_cleanup()

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_worker, i) for i in range(8)]
            for fut in futures:
                fut.result(timeout=5.0)

        with app_state.market.history_circuit_lock:
            for idx in range(20):
                assert f"CONC_STALE_{idx}" not in app_state.market.history_circuit_state
    finally:
        route_helpers._circuit_cleanup_ts = previous_cleanup_ts
        with app_state.market.history_circuit_lock:
            for idx in range(20):
                app_state.market.history_circuit_state.pop(f"CONC_STALE_{idx}", None)


    # The module-level constants carry the floor at import time.
    import native_host.native_host as nh

    assert nh.MAX_MESSAGE_BYTES >= 4096
    assert nh.MAX_DRAIN_BYTES >= 4096
