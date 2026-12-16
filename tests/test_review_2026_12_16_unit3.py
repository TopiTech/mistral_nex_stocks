"""Regression tests for 2026-12-16 comprehensive code review — Unit 3."""

from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

import bg.sync.fetch as sync_fetch
import bg.sync.process as sync_process
from app_state import app_state
from bg.sse_interpolator import _interpolate_and_fluctuate_market
from bg.sync.control import _watchdog_restart_dead_realtime_engine
from bg.sync.state import _BATCH_INVALID_MARKER
from market_state import CircuitState
from services import stock_service
from services.fallback_provider import Nikkei225JPProvider
from services.realtime.engine import RealtimeMarketEngine
from services.stock.provider import YFinanceProvider
from utils.http_utils import bounded_session_get


def test_d4_1_fetch_stock_surfaces_negative_cached_invalid_symbol_and_none_preserves_streak() -> None:
    """D4-1: Empty history with active negative cache yields invalid marker; None keeps streak."""
    sym = "UNIT3D41.T"
    with app_state.market.negative_symbol_cache_lock:
        orig_neg = dict(app_state.market.negative_symbol_cache)
    with app_state.market.invalid_symbol_lock:
        orig_streak = dict(app_state.market.invalid_symbol_streak)
    try:
        app_state.market.mark_negative_cached_symbol(sym, "delisted")
        with (
            patch("app_bg.acquire_yfinance_slot", return_value=True),
            patch.object(app_state.stock_provider, "get_history", return_value=pd.DataFrame()),
        ):
            res = sync_fetch.fetch_stock(sym, "DeadCo", "jp")
        assert res == (_BATCH_INVALID_MARKER, sym)

        with app_state.market.invalid_symbol_lock:
            app_state.market.invalid_symbol_streak[sym] = 2
        with patch.object(sync_process, "save_user_stocks"):
            sync_process._auto_remove_invalid_symbols([(sym, "DeadCo", "jp")], [None])
        with app_state.market.invalid_symbol_lock:
            assert app_state.market.invalid_symbol_streak[sym] == 2
    finally:
        with app_state.market.negative_symbol_cache_lock:
            app_state.market.negative_symbol_cache.clear()
            app_state.market.negative_symbol_cache.update(orig_neg)
        with app_state.market.invalid_symbol_lock:
            app_state.market.invalid_symbol_streak.clear()
            app_state.market.invalid_symbol_streak.update(orig_streak)


def test_d4_2_provider_and_service_record_single_failure_after_retries_and_gate_half_open() -> None:
    """D4-2: Retried timeouts report circuit failure once and gate concurrent HALF_OPEN probes."""
    sym = "UNIT3D42"
    circuit_key = f"us:{sym}"
    provider = YFinanceProvider()

    with app_state.market.history_circuit_lock:
        orig_state = app_state.market.history_circuit_states.pop(circuit_key, None)
    try:
        # 1. Provider get_history: 4 timeout attempts inside retry -> 1 circuit failure recorded
        failing_ticker = MagicMock()
        failing_ticker.history.side_effect = TimeoutError("upstream timeout")
        report_calls: list[bool] = []
        orig_report = app_state.market.report_circuit_result

        def _spy_report(service: str, success: bool, **kwargs: Any) -> Any:
            if service == "yfinance_history" and kwargs.get("symbol") == circuit_key:
                report_calls.append(success)
            return orig_report(service, success=success, **kwargs)

        with (
            patch.object(provider, "get_ticker", return_value=failing_ticker),
            patch.object(app_state.market, "report_circuit_result", side_effect=_spy_report),
            patch("services.stock.retry._get_app_state_cached", return_value=app_state),
            pytest.raises(TimeoutError),
        ):
            provider.get_history(sym, "1mo", "1d")

        assert report_calls == [False]
        assert failing_ticker.history.call_count == 4

        # 2. _history_with_timeout: HALF_OPEN allows one probe and blocks concurrent caller as busy
        with app_state.market.history_circuit_lock:
            app_state.market.history_circuit_states[circuit_key] = CircuitState(
                status="HALF_OPEN",
                timeout_streak=3,
                open_until=0.0,
                probing=False,
                probing_since=0.0,
            )

        entered = threading.Event()
        release = threading.Event()
        probe_hist = pd.DataFrame(
            {"Close": [101.0], "Open": [100.0], "High": [102.0], "Low": [99.0], "Volume": [10]},
            index=pd.to_datetime(["2026-12-15"], utc=True),
        )

        def _slow_history(*_args: Any, **_kwargs: Any) -> pd.DataFrame:
            entered.set()
            assert release.wait(timeout=5.0)
            return probe_hist

        slow_ticker = MagicMock()
        slow_ticker.history.side_effect = _slow_history
        concurrent_res: list[pd.DataFrame] = []

        with (
            patch.object(stock_service, "safe_get_ticker", return_value=slow_ticker),
            patch.object(app_state.market, "yfinance_short_cache_lock", threading.Lock()),
            patch.object(app_state.market, "yfinance_short_cache", {}),
        ):
            t1 = threading.Thread(
                target=lambda: stock_service._history_with_timeout("1mo", "1d", sym, market="us")
            )
            t1.start()
            assert entered.wait(timeout=5.0)

            # Concurrent call during HALF_OPEN probe must be blocked cleanly.
            concurrent_res.append(
                stock_service._history_with_timeout("1mo", "1d", sym, market="us")
            )
            release.set()
            t1.join(timeout=5.0)

        assert not t1.is_alive()
        assert concurrent_res[0].empty
        assert slow_ticker.history.call_count == 1
        with app_state.market.history_circuit_lock:
            assert app_state.market.history_circuit_states[circuit_key]["status"] == "CLOSED"

        # 3. _owned_history_probe lets fetch_history_async_task(probe=True) run with route-claimed probe
        with app_state.market.history_circuit_lock:
            app_state.market.history_circuit_states[circuit_key] = CircuitState(
                status="HALF_OPEN",
                timeout_streak=3,
                open_until=0.0,
                probing=True,
                probing_since=time.monotonic(),
            )
        probe_ticker = MagicMock()
        probe_ticker.history.return_value = probe_hist
        with (
            patch.object(stock_service, "safe_get_ticker", return_value=probe_ticker),
            patch.object(app_state.market, "yfinance_short_cache", {}),
        ):
            with stock_service._owned_history_probe(circuit_key, active=True):
                out = stock_service._history_with_timeout("1mo", "1d", sym, market="us")
        assert not out.empty
    finally:
        with app_state.market.history_circuit_lock:
            if orig_state is None:
                app_state.market.history_circuit_states.pop(circuit_key, None)
            else:
                app_state.market.history_circuit_states[circuit_key] = orig_state


def test_d4_3_and_d4_5_realtime_engine_restart_and_queue() -> None:
    """D4-3/D4-5: Deferred restart flag survives stop(_for_restart) and bounded executor queue."""
    engine = RealtimeMarketEngine()
    assert getattr(engine._bg_executor, "_max_queue_size", None) == 64

    # D4-3: Deferred restart flag preserved when running=True stops with slow worker -> watchdog restarts
    busy_thread = MagicMock(spec=threading.Thread)
    busy_thread.is_alive.return_value = True
    with engine.store_lock:
        engine.running = True
        engine.pts_thread = busy_thread
    started_calls: list[str] = []
    with (
        patch.object(engine, "_drain_pts_fetch", return_value=False),
        patch.object(engine, "start", side_effect=lambda: started_calls.append("start")),
    ):
        engine.restart()
    assert started_calls == []
    assert engine.running is False
    assert engine._restart_pending is True

    engine.pts_thread = None
    restarted_by_watchdog: list[str] = []

    def _watchdog_start() -> None:
        engine._restart_pending = False
        restarted_by_watchdog.append("started")

    with (
        patch.object(app_state.execution.shutdown_event, "is_set", return_value=False),
        patch.object(engine, "start", side_effect=_watchdog_start),
    ):
        restarted = _watchdog_restart_dead_realtime_engine(engine=engine)
    assert restarted == ["RealtimeEngineRestartPending"]
    assert restarted_by_watchdog == ["started"]
    assert engine._restart_pending is False

    # Explicit user stop() clears _restart_pending
    engine._restart_pending = True
    with patch.object(engine, "_drain_pts_fetch", return_value=True):
        engine.stop()
    assert engine._restart_pending is False


def test_d4_4_bounded_session_get_and_search_fallback_cap_response_size() -> None:
    """D4-4: bounded_session_get enforces Content-Length and streaming size caps and closes responses."""
    # 1. Mock/non-real client path closes oversized responses on failure
    mock_sess = MagicMock()
    oversized_resp = MagicMock()
    oversized_resp.headers = {"Content-Length": str(6 * 1024 * 1024)}
    oversized_resp.content = b""
    oversized_resp.text = ""
    oversized_resp.close = MagicMock()
    mock_sess.get.return_value = oversized_resp
    with pytest.raises(ValueError, match="Content-Length"):
        bounded_session_get(mock_sess, "https://example.com")
    oversized_resp.close.assert_called_once()

    # 2. Real Session streaming branch enforces chunk overflow and closes raw_resp cleanly
    sess = requests.Session()
    try:
        chunk_resp = MagicMock()
        chunk_resp.headers = {}
        chunk_resp.iter_content.return_value = [b"x" * 100, b"y" * 100]
        chunk_resp.close = MagicMock()

        def _fake_stream_get(_url: str, **_kw: Any) -> MagicMock:
            return chunk_resp

        with patch.object(sess, "get", new=_fake_stream_get):
            with pytest.raises(ValueError, match="exceeds 150 bytes"):
                bounded_session_get(sess, "https://example.com", max_bytes=150)
        chunk_resp.close.assert_called_once()

        # YFinanceProvider._search_fallback delegates through bounded_session_get
        provider = YFinanceProvider()
        ok_resp = MagicMock()
        ok_resp.headers = {}
        ok_resp.content = b'{"quotes": []}'
        ok_resp.text = '{"quotes": []}'
        ok_resp.json.return_value = {"quotes": []}
        with patch("services.stock.provider.bounded_session_get", return_value=ok_resp) as m_get:
            res = provider._search_fallback("AAPL", 5, app_state.market)
        assert res == []
        m_get.assert_called_once()
    finally:
        sess.close()


def test_d4_6_download_batch_rate_limit_uses_disk_fallback_without_streak_reset() -> None:
    """D4-6: Rate-limited batch skips upstream without resetting 429 streak and uses disk fallback."""
    sym = "UNIT3D46"
    with app_state.market.yfinance_lock:
        orig_rl = app_state.market.is_yfinance_rate_limited
        orig_streak = app_state.market.yfinance_429_streak
        orig_rl_until = app_state.market.yfinance_rate_limit_until
        app_state.market.is_yfinance_rate_limited = True
        app_state.market.yfinance_429_streak = 5
        app_state.market.yfinance_rate_limit_until = time.time() + 120.0
    try:
        disk_payload = {
            "symbol": sym,
            "name": "DiskCo",
            "market": "us",
            "price": 123.45,
            "history": [],
        }
        with (
            patch("app_bg.fetch_stocks_batch", sync_fetch.fetch_stocks_batch),
            patch("app_bg.acquire_yfinance_slot", return_value=False),
            patch.object(app_state.payload_disk_cache, "get", return_value=disk_payload),
        ):
            out = sync_fetch.fetch_stocks_batch([(sym, "DiskCo", "us")])
        assert len(out) == 1
        assert isinstance(out[0], dict)
        assert out[0]["symbol"] == sym
        assert out[0]["price"] == 123.45
        assert app_state.market.yfinance_429_streak == 5
    finally:
        with app_state.market.yfinance_lock:
            app_state.market.is_yfinance_rate_limited = orig_rl
            app_state.market.yfinance_429_streak = orig_streak
            app_state.market.yfinance_rate_limit_until = orig_rl_until


def test_d4_9_and_d4_10_stale_index_cache_and_interpolator_snap() -> None:
    """D4-9/D4-10: Per-code stale index filtering and target-price snapping within 10**-decimals."""
    provider = Nikkei225JPProvider()
    now_ts = time.time()
    provider._index_cache = {1: ["7203.T"], 2: ["6758.T"]}
    provider._index_cache_time = now_ts - 99999.0  # stale coarse timestamp
    provider._index_cache_times = {1: now_ts - 10.0, 2: now_ts - 99999.0}
    stale = provider._stale_index_cache_on_error(max_age=3600.0)
    assert stale == {1: ["7203.T"]}

    # JP market -> 2 decimals -> snap threshold 0.01 -> 99.995 snaps to 100.0
    target_jp = [{"symbol": "7203.T", "price": 100.00, "previous_close": 99.0, "change": 1.0}]
    current_jp = [{"symbol": "7203.T", "price": 99.995, "previous_close": 99.0, "change": 0.995}]
    updated_jp = _interpolate_and_fluctuate_market(target_jp, current_jp, is_open=False, market="jp")
    assert len(updated_jp) == 1
    assert updated_jp[0]["price"] == 100.00

    # US market -> 4 decimals -> snap threshold 0.0001 -> 99.99995 snaps to 100.0
    target_us = [{"symbol": "SNAP", "price": 100.00, "previous_close": 99.0, "change": 1.0}]
    current_us = [{"symbol": "SNAP", "price": 99.99995, "previous_close": 99.0, "change": 0.99995}]
    updated_us = _interpolate_and_fluctuate_market(target_us, current_us, is_open=False, market="us")
    assert len(updated_us) == 1
    assert updated_us[0]["price"] == 100.00

    # Open market still fluctuates at target_price instead of snapping back to target_price
    with (
        patch("app_bg.SIMULATE_FLUCTUATION", True),
        patch("random.random", return_value=0.1),
        patch("random.uniform", return_value=0.0002),
    ):
        open_fluct = _interpolate_and_fluctuate_market(
            [{"symbol": "AAPL", "price": 100.0, "previous_close": 98.0, "change": 2.0}],
            [{"symbol": "AAPL", "price": 100.0, "previous_close": 98.0, "change": 2.0}],
            is_open=True,
            market="us",
        )
    assert open_fluct[0]["price"] == 100.02
