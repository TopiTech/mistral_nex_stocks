"""Regression tests for Phase 4B fixes (REV-19 through REV-24)."""

from __future__ import annotations

import math
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import app_bg
import bg
from app_state import app_state
from bg import common as bg_common
from bg import sync_worker
from bg.sync import control as sync_control
from bg.sync import process as sync_process
from bg.sync import state as sync_state
from error_codes import ErrorCode
from services import market_data_service, stock_service
from services.fallback_provider import (
    CompositeFallbackProvider,
    Nikkei225JPProvider,
    YahooWebScraperProvider,
    _CurlCffiSessionProvider,
)
from services.realtime import scrapers
from services.realtime.engine import RealtimeMarketEngine
from services.realtime.tv_client import TradingViewWSClient
from services.realtime.utils import _parse_quote_number
from services.stock import retry as stock_retry
from services.stock.errors import YFRateLimitError, _handle_yf_rate_limit
from services.stock.provider import YFinanceProvider, ensure_yfinance_exceptions_visible


def test_rev19_last_error_and_batch_log_rate_limit_surface_cleanly() -> None:
    """REV-19: hide_exceptions is disabled safely and batch 429/last_error surface."""
    ensure_yfinance_exceptions_visible()
    import yfinance as yf

    assert getattr(yf.config.debug, "hide_exceptions", None) is False

    # Soft-swallowed _last_error in Ticker._price_history raises YFRateLimitError
    provider = YFinanceProvider()
    fake_ticker = SimpleNamespace(
        history=lambda **_kw: pd.DataFrame(),
        _price_history=SimpleNamespace(_last_error="Too Many Requests (429)"),
    )
    mock_state = MagicMock()
    mock_state.is_circuit_open.return_value = False
    mock_state.is_yf_rate_limited.return_value = False
    mock_state.yfinance_short_cache = {}
    mock_state.yfinance_short_cache_lock = threading.Lock()
    with (
        patch.object(provider, "_get_market_state", return_value=mock_state),
        patch.object(provider, "get_ticker", return_value=fake_ticker),
        patch.object(stock_retry, "_sleep_transient_retry"),
        pytest.raises(YFRateLimitError),
    ):
        provider.get_history("AAPL", "1mo", "1d")
    mock_state.mark_yf_429.assert_called_once()

    # Batch yf.download logging YFRateLimitError escalates instead of triggering Pool(3) burst
    import logging

    def _logging_download(*_args: object, **_kwargs: object) -> pd.DataFrame:
        logging.getLogger("yfinance").error("['AAPL']: YFRateLimitError('Too Many Requests')")
        return pd.DataFrame()

    mock_state2 = MagicMock()
    rl_active = [False]
    mock_state2.is_yf_rate_limited.side_effect = lambda: rl_active[0]
    mock_state2.mark_yf_429.side_effect = lambda **_kw: rl_active.__setitem__(0, True) or 15.0
    mock_state2.yfinance_short_cache = {}
    mock_state2.yfinance_short_cache_lock = threading.Lock()
    provider2 = YFinanceProvider(market_state=mock_state2)
    with (
        patch("services.stock.provider.yf.download", side_effect=_logging_download),
        patch.object(provider2, "_fetch_single_history") as mock_single,
        patch.object(stock_retry, "_sleep_transient_retry"),
        patch.object(provider2, "_pre_warm_caches_from_history"),
    ):
        provider2.download_batch(["AAPL"], period="3mo")
    mock_state2.mark_yf_429.assert_called_once()
    mock_single.assert_not_called()


def test_rev20_concat_distinct_timezones_history_fallback_and_screener_prev_close() -> None:
    """REV-20: cross-timezone concat aligns to UTC; history fallback & screener prevClose work."""
    idx_ny = pd.DatetimeIndex(["2026-12-10 09:30"], tz="America/New_York")
    idx_tokyo = pd.DatetimeIndex(["2026-12-10 09:00"], tz="Asia/Tokyo")
    df_us = pd.DataFrame({"Close": [190.0]}, index=idx_ny)
    df_us.columns = pd.MultiIndex.from_product([df_us.columns, ["AAPL"]])
    df_jp = pd.DataFrame({"Close": [2500.0]}, index=idx_tokyo)
    df_jp.columns = pd.MultiIndex.from_product([df_jp.columns, ["7203.T"]])
    merged = YFinanceProvider._concat_symbol_dataframes([df_us, df_jp])
    assert isinstance(merged.index, pd.DatetimeIndex)
    assert str(merged.index.tz) == "UTC"
    assert set(merged.columns.get_level_values(1)) == {"AAPL", "7203.T"}

    # Missing ticker returns explicit error_code + interval_used + period_requested
    with (
        patch.object(stock_service, "safe_get_ticker", return_value=None),
        patch.object(app_state.market, "is_negative_cached_symbol", return_value=True),
    ):
        err_payload = stock_service.fetch_history_sync_impl("DEAD", "us", "3mo", "1d")
    assert err_payload["error_code"] == int(ErrorCode.SYMBOL_NOT_FOUND)
    assert err_payload["period_requested"] == "3mo"
    assert err_payload["interval_used"] == "1d"

    # Sub-daily 1mo/5m falls back to 1mo/1d when intraday is empty
    daily_df = pd.DataFrame(
        {"Open": [100.0], "High": [105.0], "Low": [99.0], "Close": [104.0], "Volume": [1000]},
        index=pd.to_datetime(["2026-12-10"], utc=True),
    )

    def _hist_side_effect(period_v: str, interval_v: str, _sym: str, _mkt: str | None = None) -> pd.DataFrame:
        return daily_df if interval_v == "1d" else pd.DataFrame()

    with (
        patch.object(stock_service, "safe_get_ticker", return_value=MagicMock()),
        patch.object(stock_service, "_history_with_timeout", side_effect=_hist_side_effect),
    ):
        fb_res = stock_service.fetch_history_sync_impl("NVDA", "us", "1y", "5m")
    assert fb_res["interval_used"] == "1d"
    assert fb_res["period_requested"] == "1y"
    assert fb_res["history"][0]["c"] == 104.0

    # Screener falls back to previousClose when live price is absent
    with patch.object(app_state.payload_disk_cache, "get", return_value=None):
        rows = market_data_service.build_screener_enrichment(
            [("MSFT", "Microsoft", "us")],
            full_fetch_symbol="MSFT",
            fetch_batch_fn=lambda _items, **_kw: [],
            get_info_fn=lambda _sym, cache_only=False: {"previousClose": 425.5, "shortName": "Microsoft"},
        )
    assert rows["MSFT"]["price"] == 425.5


def test_rev21_weak_session_epoch_sbi_pts_date_parsing_and_block_guard() -> None:
    """REV-21: closed session returns None, SBI ignores dates/extracts HH:MM, 429 skips symbol cooldown."""
    tl = threading.local()
    lock = threading.Lock()
    epoch = [0]
    created_sess = MagicMock()

    def _bumping_factory() -> MagicMock:
        epoch[0] += 1
        return created_sess

    import weakref

    with patch.object(scrapers, "_create_cffi_session", side_effect=_bumping_factory):
        res_sess = scrapers._get_or_create_weak_session(tl, lock, weakref.WeakSet(), epoch)
    assert res_sess is None
    created_sess.close.assert_called_once()

    # SBI PTS skips YYYY/MM/DD dates and records HH:MM
    sbi = scrapers.SBISecuritiesScraper()
    html = (
        "<div>現在値 2,400</div>"
        "<div>PTS 2026/12/13 18:45 <span>2,510.5</span></div>"
    )
    with (
        patch.object(sbi, "_fetch_page", return_value=html),
        patch.object(scrapers, "_is_scraper_blocked", return_value=False),
    ):
        pts = sbi.fetch_pts_quote("7203.T")
    assert pts is not None
    assert pts["price"] == 2510.5
    assert pts["pts_time"] == "18:45"

    # Global 429 block must not increment per-symbol failure streak
    assert _parse_quote_number("▲ 12.5") == -12.5
    with (
        patch.object(sbi, "_fetch_page", return_value=None),
        patch.object(scrapers, "_is_scraper_blocked", return_value=True),
    ):
        assert sbi.fetch_quote("9999.T") is None
    assert ("9999.T", "regular") not in sbi._consecutive_failures


def test_rev22_fallback_nikkei_partial_merge_ohlc_clamp_and_sync_guards() -> None:
    """REV-22: partial index merge, symbol-scoped marker, Composite routing, OHLC clamp, lock safety."""
    # 1. Partial failure merges rather than wiping Nikkei225JP index cache
    np_prov = Nikkei225JPProvider()
    np_prov._index_cache = {101: ["38000", "+100", "+0.2"]}
    np_prov._index_cache_time = time.time() - 60.0
    fake_client = MagicMock()
    fake_client.get.side_effect = [
        SimpleNamespace(status_code=500, text="err"),
        SimpleNamespace(status_code=200, text='A[511]="152.0_+0.5_+0.3"', content=b""),
        SimpleNamespace(status_code=200, text="", content=b""),
    ]
    merged_idx = np_prov._refresh_index_cache(fake_client, is_session=True, max_age=0.0)
    assert 101 in merged_idx and 511 in merged_idx

    # 2. _CurlCffiSessionProvider falls back cleanly to requests.Session when curl_cffi absent
    prov = _CurlCffiSessionProvider()
    prov.requests = None
    sess_client, is_sess = prov._get_client()
    assert sess_client is not None and is_sess is True
    prov.close()

    # 3. YahooWebScraperProvider ignores conflicting sidebar data-symbol prices
    html_sidebar = (
        '<fin-streamer data-symbol="MSFT" data-field="regularMarketPrice" value="999.0"></fin-streamer>'
        '<fin-streamer data-symbol="AAPL" data-field="regularMarketPrice" value="195.25"></fin-streamer>'
    )
    q = YahooWebScraperProvider._parse_live_price_marker(html_sidebar, "AAPL")
    assert q is not None and q["regularMarketPrice"] == 195.25

    # 4. CompositeFallbackProvider skips AlphaVantage for .T JP tickers and ^ indices
    comp = CompositeFallbackProvider()
    with (
        patch.object(comp.alpha_vantage, "get_latest_quote", side_effect=AssertionError("AV skipped")),
        patch.object(comp.yahoo_jp, "get_latest_quote", return_value={"regularMarketPrice": 3100.0}),
    ):
        res_comp = comp.get_latest_quote("7203.T")
        assert res_comp is not None and res_comp["regularMarketPrice"] == 3100.0

    # 5. _merge_quote_into_history rejects <=0 price & clamps inconsistent OHLC
    yf_prov = YFinanceProvider()
    base_df = pd.DataFrame(
        {"Open": [10.0], "High": [11.0], "Low": [9.5], "Close": [10.5], "Volume": [100]},
        index=pd.to_datetime(["2026-12-09"], utc=True),
    )
    unchanged = yf_prov._merge_quote_into_history(base_df, {"regularMarketPrice": 0.0}, "AAPL")
    assert len(unchanged) == 1
    clamped = yf_prov._merge_quote_into_history(
        base_df,
        {"regularMarketPrice": 12.0, "regularMarketDayHigh": 11.0, "regularMarketDayLow": 15.0, "regularMarketVolume": -5},
        "AAPL",
    )
    assert clamped["High"].iloc[-1] >= clamped["Close"].iloc[-1]
    assert clamped["Low"].iloc[-1] <= clamped["Close"].iloc[-1]
    assert clamped["Volume"].iloc[-1] == 0

    # 6. _handle_yf_rate_limit tolerates m_state=None
    assert _handle_yf_rate_limit(RuntimeError("429"), None, context="test") == 0.0

    # 7. TradingViewWSClient serializes subscription frames under _subscription_op_lock
    tv = TradingViewWSClient()
    tv.ws = MagicMock()
    tv.running = True
    tv.connected = True
    tv.add_symbol("NASDAQ:AAPL")
    tv.remove_symbol("NASDAQ:AAPL")
    assert "quote_add_symbols" in tv.ws.send.call_args_list[0].args[0]
    assert "quote_remove_symbols" in tv.ws.send.call_args_list[1].args[0]

    # 8. Engine JP .T alias deduplication
    eng = RealtimeMarketEngine()
    eng.register_symbols([], ["7203", "7203.T"])
    assert len(eng.yahoojp_scraper.symbols) == 1
    eng.yahoojp_scraper.close()


def test_rev23_rev24_sync_fresh_indices_stale_schedule_and_dynamic_lock() -> None:
    """REV-23/24: no stale index publish, all-None sync stays incomplete, stale schedule recovers, mode2 JSON-safe."""
    orig_sync_lock = sync_state._sync_execution_lock
    orig_app_lock = app_bg._sync_execution_lock
    orig_target = app_state.market.target_stocks_cache
    orig_current = app_state.market.current_stocks_cache
    orig_indices = dict(app_state.market.current_indices_cache)
    orig_t_indices = dict(app_state.market.target_indices_cache)
    try:
        # 1. Stale preserved index rows are excluded from _update_indices_data
        with app_state.cache.sse_data_lock:
            app_state.market.target_stocks_cache = {
                "us": [],
                "jp": [],
                "idx": [{"symbol": "^N225", "market": "idx", "price": 11111.0}],
            }
            app_state.market.current_indices_cache = {"N225": {"price": 11111.0}}
        captured_idx: list[list[dict]] = []
        with (
            patch.object(app_bg, "_is_sync_leader", True),
            patch.object(app_bg, "_warm_payload_cache_from_disk", lambda: None),
            patch.object(app_bg, "_prepare_sync_items", return_value=[("AAPL", "Apple", "us")]),
            patch.object(app_bg, "_auto_remove_invalid_symbols", lambda *_: None),
            patch.object(
                app_bg,
                "fetch_stocks_batch",
                return_value=[{"symbol": "AAPL", "market": "us", "price": 200.0}],
            ),
            patch.object(
                app_bg,
                "_update_indices_data",
                side_effect=lambda idx_r, us_r, jp_r, **_kw: captured_idx.append(idx_r),
            ),
            patch.object(app_bg, "announce_current_market_state", lambda: None),
            patch.object(sync_process, "announce_real_market_state", lambda: None),
        ):
            sync_control.sync_all_stocks_now()
        assert captured_idx == [[]]  # Stale ^N225 row was NOT passed as live index update!

        # 2. All-None batch fetch does NOT advance first_sync_completed_at even when prev target cache exists
        app_state.market.first_sync_completed_at = 0.0
        with (
            patch.object(app_bg, "_is_sync_leader", True),
            patch.object(app_bg, "_warm_payload_cache_from_disk", lambda: None),
            patch.object(app_bg, "_prepare_sync_items", return_value=[("AAPL", "Apple", "us")]),
            patch.object(app_bg, "_auto_remove_invalid_symbols", lambda *_: None),
            patch.object(app_bg, "fetch_stocks_batch", return_value=[None]),
            patch.object(app_bg, "announce_current_market_state", lambda: None),
            patch.object(sync_process, "announce_real_market_state", lambda: None),
        ):
            sync_control.sync_all_stocks_now()
        assert app_state.market.first_sync_completed_at == 0.0

        # 3. Dynamic _sync_execution_lock across bg and bg.sync_worker
        sentinel = threading.Lock()
        sync_state._rotate_sync_execution_lock_if_default(sync_state._sync_execution_lock)
        assert sync_worker._sync_execution_lock is sync_state._sync_execution_lock
        assert bg._sync_execution_lock is sync_state._sync_execution_lock
        assert sentinel is not None

        # 4. Stale recovery clears wedged sync_scheduled and runs recovery cleanly
        with app_state.market.sync_schedule_lock:
            app_state.market.sync_scheduled = True
            app_state.market.sync_pending = False
        with app_state.market.is_syncing_lock:
            app_state.market.is_syncing = True
        sync_state._set_sync_start_time(time.monotonic() - (sync_state.SYNC_STALE_TIMEOUT_SEC + 30.0))
        app_bg._sync_start_time = sync_state._get_sync_start_time()
        ran = threading.Event()
        real_exec = MagicMock()
        with (
            patch.object(app_state.execution, "sync_refresh_executor", real_exec),
            patch.object(app_bg, "schedule_sync_all_stocks_now", sync_control.schedule_sync_all_stocks_now),
            patch.object(app_bg, "_run_scheduled_sync_job", side_effect=lambda **_kw: ran.set()),
            patch.object(sync_control, "_run_scheduled_sync_job", side_effect=lambda **_kw: ran.set()),
        ):
            scheduled = sync_control.schedule_sync_all_stocks_now()
        assert scheduled is True
        real_exec.submit.assert_called_once()

        # 5. announce_real_market_state reads target_indices_cache & handles NaN safely
        mock_announcer = MagicMock()
        mock_announcer.listener_count.return_value = 1
        with app_state.cache.sse_data_lock:
            app_state.market.target_stocks_cache = {"us": [], "jp": [], "idx": []}
            app_state.market.target_indices_cache = {"N225": {"price": 39123.0}}
            app_state.market.current_indices_cache = {"N225": {"price": math.nan}}
        with (
            patch.object(app_state, "sse_announcer_mode2", mock_announcer),
            patch.object(bg_common, "sse_event_log", MagicMock(emit=lambda *_a: 1)),
        ):
            bg_common.announce_real_market_state()
        emitted_frame = mock_announcer.announce.call_args.args[0][1]
        assert "39123.0" in emitted_frame
        assert "NaN" not in emitted_frame

        # 6. Mode 1 full_snapshot & diff paths also sanitize NaN safely
        mock_announcer1 = MagicMock()
        mock_announcer1.listener_count.return_value = 1
        with app_state.cache.sse_data_lock:
            app_state.market.current_stocks_cache = {
                "us": [{"symbol": "AAPL", "market": "us", "price": math.nan}],
                "jp": [],
                "idx": [],
            }
            app_state.market.current_indices_cache = {"N225": {"price": math.nan}}
        with (
            patch.object(app_state, "sse_announcer", mock_announcer1),
            patch.object(app_state, "sse_announcer_mode1", mock_announcer1),
            patch.object(bg_common, "sse_event_log", MagicMock(emit=lambda *_a: 1)),
            patch.object(bg_common, "_sse_prev_stocks", {}),
            patch.object(bg_common, "_sse_prev_indices", {}),
            patch.object(app_bg, "_sse_prev_stocks", {}),
            patch.object(app_bg, "_sse_prev_indices", {}),
            patch.object(app_bg, "_sse_full_snapshot_counter", bg_common.FULL_SNAPSHOT_INTERVAL - 1),
            patch.object(bg_common, "_sse_full_snapshot_counter", bg_common.FULL_SNAPSHOT_INTERVAL - 1),
        ):
            # First call hits full_snapshot; second call hits diff path
            bg_common._raw_announce_current_market_state()
            snap_frame = mock_announcer1.announce.call_args_list[-1].args[0][1]
            assert "full_snapshot" in snap_frame
            assert "NaN" not in snap_frame

            with app_state.cache.sse_data_lock:
                app_state.market.current_stocks_cache["us"][0]["price"] = float("inf")
            bg_common._raw_announce_current_market_state()
            diff_frame = mock_announcer1.announce.call_args_list[-1].args[0][1]
            assert "diff" in diff_frame
            assert "Infinity" not in diff_frame
            assert "NaN" not in diff_frame

        # 7. download_batch matches uppercase yf.download MultiIndex columns for lowercase requests
        idx_dt = pd.DatetimeIndex(["2026-12-10"], tz="UTC")
        mi_cols = pd.MultiIndex.from_product(
            [["Open", "High", "Low", "Close", "Volume"], ["AAPL", "MSFT"]]
        )
        upper_df = pd.DataFrame(
            [[100.0, 200.0, 101.0, 201.0, 99.0, 199.0, 100.5, 200.5, 1000, 2000]],
            index=idx_dt,
            columns=mi_cols,
        )
        mock_state_lower = MagicMock()
        mock_state_lower.is_yf_rate_limited.return_value = False
        mock_state_lower.yfinance_short_cache = {}
        mock_state_lower.yfinance_short_cache_lock = threading.Lock()
        lower_prov = YFinanceProvider(market_state=mock_state_lower)
        with (
            patch.object(lower_prov, "_yf_download_with_retry", return_value=upper_df),
            patch.object(lower_prov, "_fetch_single_history") as mock_single_lower,
            patch.object(lower_prov, "_pre_warm_caches_from_history"),
        ):
            batched = lower_prov.download_batch(["aapl", "msft"], period="3mo")
        assert not batched.empty
        mock_single_lower.assert_not_called()
    finally:
        sync_state._sync_execution_lock = orig_sync_lock
        app_bg._sync_execution_lock = orig_app_lock
        with app_state.market.sync_schedule_lock:
            app_state.market.sync_scheduled = False
            app_state.market.sync_pending = False
        with app_state.market.is_syncing_lock:
            app_state.market.is_syncing = False
        sync_state._set_sync_start_time(0.0)
        with app_state.cache.sse_data_lock:
            app_state.market.target_stocks_cache = orig_target
            app_state.market.current_stocks_cache = orig_current
            app_state.market.current_indices_cache = orig_indices
            app_state.market.target_indices_cache = orig_t_indices
