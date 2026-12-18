"""Regression tests for 2026-12-15 comprehensive code review — Unit 2."""

from __future__ import annotations

import datetime
import json
import threading
from concurrent.futures import Future
from typing import Any
from unittest.mock import patch

import pandas as pd


def test_g2_02_cache_invalidation_during_inflight_fetch_prevents_negative_cache_poisoning() -> None:
    """G2-02: Invalidating a key while an in-flight fetch is running must return CACHE_FETCHING to waiters."""
    from utils import caching

    key = "g2_02_test_key"
    duration = 60
    caching.clear_cache_key(key)

    entered_fetch = threading.Event()
    allow_finish = threading.Event()
    waiter_result: list[object] = []

    def slow_fetch() -> dict[str, str]:
        entered_fetch.set()
        assert allow_finish.wait(timeout=5.0)
        return {"value": "stale"}

    def run_fetcher() -> None:
        caching.get_cached(key, slow_fetch, duration=duration)

    def run_waiter() -> None:
        res = caching.get_cached(key, lambda: {"value": "unused"}, duration=duration)
        waiter_result.append(res)

    t1 = threading.Thread(target=run_fetcher)
    t1.start()
    assert entered_fetch.wait(timeout=5.0)

    t2 = threading.Thread(target=run_waiter)
    t2.start()

    # Wait briefly so t2 joins the fetch_events entry, then invalidate the key.
    deadline = threading.Event()
    deadline.wait(0.05)
    caching.clear_cache_key(key)

    # A new caller arriving after invalidation must start a fresh fetch rather than joining the stale one.
    fresh = caching.get_cached(key, lambda: {"value": "fresh"}, duration=duration)
    assert fresh == {"value": "fresh"}

    # Let the invalidated fetcher finish; waiter must NOT receive None (which poisons negative caches).
    allow_finish.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert len(waiter_result) == 1
    assert waiter_result[0] in ({"value": "fresh"}, caching.CACHE_FETCHING)

    # Also test when cache remains empty after invalidated fetcher completes -> must be CACHE_FETCHING.
    key2 = "g2_02_empty_waiter"
    caching.clear_cache_key(key2)
    entered2 = threading.Event()
    allow2 = threading.Event()
    waiter2: list[object] = []

    def slow_fetch2() -> dict[str, str]:
        entered2.set()
        assert allow2.wait(timeout=5.0)
        return {"value": "stale2"}

    tf = threading.Thread(target=lambda: caching.get_cached(key2, slow_fetch2, duration=duration))
    tf.start()
    assert entered2.wait(timeout=5.0)
    tw = threading.Thread(
        target=lambda: waiter2.append(caching.get_cached(key2, lambda: None, duration=duration))
    )
    tw.start()
    deadline.wait(0.05)
    caching.clear_cache_key(key2)
    allow2.set()
    tf.join(timeout=5.0)
    tw.join(timeout=5.0)
    assert waiter2 == [caching.CACHE_FETCHING]
    caching.clear_cache_key(key)
    caching.clear_cache_key(key2)


def test_g2_03_fetch_stocks_batch_handles_yfticker_missing_and_lookup_errors() -> None:
    """G2-03: Fallback futures raising YFTickerMissingError/KeyError/IndexError mark invalid instead of aborting batch."""
    from bg.sync import fetch as sync_fetch
    from services.stock.errors import YFTickerMissingError

    class FakeExec:
        def submit(self, fn: object, *args: object, **kwargs: object) -> Future[object]:
            fut: Future[object] = Future()
            if args and args[0] == "BAD.T":
                fut.set_exception(YFTickerMissingError("BAD.T", "missing"))
            else:
                fut.set_exception(KeyError("Close"))
            return fut

    items = [("BAD.T", "Bad", "jp"), ("KEY.T", "Key", "jp"), ("GOOD", "Good", "us")]
    downloaded_df = pd.DataFrame({"Close": [100.0]}, index=pd.date_range("2026-01-01", periods=1))
    fake_shim = type("Shim", (), {"acquire_yfinance_slot": staticmethod(lambda: True)})()

    def fake_extract(_df: object, sym: str, single_symbol: bool = False) -> pd.DataFrame:
        if sym == "GOOD":
            return downloaded_df
        return pd.DataFrame()

    def fake_build(sym: str, name: str, market: str, _hist: object, **_kw: object) -> dict[str, Any]:
        return {"symbol": sym, "name": name, "market": market, "price": 100.0}

    with (
        patch("utils.disk_cache.is_disk_cache_degraded", return_value=False),
        patch.object(sync_fetch, "_get_app_bg_attr", side_effect=lambda _name, default=None: default),
        patch.object(sync_fetch, "_shim", return_value=fake_shim),
        patch.object(sync_fetch.app_state.stock_provider, "download_batch", return_value=downloaded_df),
        patch.object(sync_fetch, "extract_batch_history", side_effect=fake_extract),
        patch.object(sync_fetch, "build_stock_payload", side_effect=fake_build),
        patch.object(sync_fetch.app_state.execution, "data_executor", FakeExec()),
        patch.object(sync_fetch.app_state.market, "is_yf_rate_limited", return_value=False),
    ):
        results = sync_fetch.fetch_stocks_batch(items)

    assert len(results) == 3
    assert results[0] == (sync_fetch._BATCH_INVALID_MARKER, "BAD.T")
    assert results[1] is None
    assert isinstance(results[2], dict) and results[2].get("symbol") == "GOOD"


def test_g2_04_normalize_history_frame_deduplicates_duplicate_close_columns() -> None:
    """G2-04: Duplicate 'Close' columns must not produce a 2D boolean mask that wipes columns to NaN."""
    from utils.normalization import normalize_history_frame

    idx = pd.date_range("2026-01-01", periods=3, freq="D", tz="UTC")
    df = pd.DataFrame(
        [[10.0, 100.0, 101.0], [11.0, 102.0, 103.0], [12.0, 104.0, 105.0]],
        index=idx,
        columns=["Open", "Close", "Close"],
    )
    normalized = normalize_history_frame(df)
    assert not normalized.empty
    assert list(normalized.columns).count("Close") == 1
    assert normalized["Open"].notna().all()
    assert normalized["Close"].tolist() == [101.0, 103.0, 105.0]


def test_g2_05_build_chart_ohlc_data_skips_nat_and_non_numeric_timestamps() -> None:
    """G2-05: _build_chart_ohlc_data skips NaT timestamps and omits non-numeric x entries from chart."""
    from utils.stock_payload import _build_chart_ohlc_data

    df = pd.DataFrame(
        {
            "Date": [pd.Timestamp("2026-01-02", tz="UTC"), pd.NaT],
            "Open": [100.0, 101.0],
            "High": [105.0, 106.0],
            "Low": [99.0, 100.0],
            "Close": [102.0, 103.0],
            "Volume": [1000, 1100],
        }
    )
    chart, ohlc = _build_chart_ohlc_data(df, chart_data_limit=30, ohlc_data_limit=30)
    assert len(chart) == 1
    assert len(ohlc) == 1
    assert isinstance(chart[0]["x"], float)

    df_str = pd.DataFrame(
        {
            "Date": ["not-a-timestamp"],
            "Open": [100.0],
            "High": [105.0],
            "Low": [99.0],
            "Close": [102.0],
            "Volume": [1000],
        }
    )
    chart2, ohlc2 = _build_chart_ohlc_data(df_str, chart_data_limit=30, ohlc_data_limit=30)
    assert chart2 == []
    assert ohlc2 == []


def test_g2_06_extract_json_payload_stage4_handles_unquoted_numbers_and_regex_chars() -> None:
    """G2-06: Stage 4 salvage extracts unquoted numeric fields and escapes regex metacharacters."""
    from utils.validators import extract_json_payload

    malformed = 'broken {"recommendation": "買い", "target_price_3m": 250.5, "a+b[0]": 42'
    salvaged = extract_json_payload(
        malformed,
        required_fields=["recommendation", "target_price_3m", "a+b[0]"],
    )
    parsed = json.loads(salvaged)
    assert parsed["recommendation"] == "買い"
    assert parsed["target_price_3m"] == 250.5
    assert parsed["a+b[0]"] == 42


def test_g2_07_fetch_index_data_rejects_non_positive_prev_close() -> None:
    """G2-07: fetch_index_data rejects prev_close <= 0 instead of computing negative % change."""
    from bg.sync import fetch as sync_fetch

    idx = pd.date_range("2026-01-01", periods=2, freq="D", tz="UTC")
    df = pd.DataFrame({"Close": [-10.0, 100.0]}, index=idx)
    fake_shim = type("Shim", (), {"acquire_yfinance_slot": staticmethod(lambda: True)})()
    with (
        patch.object(sync_fetch, "_shim", return_value=fake_shim),
        patch.object(sync_fetch.app_state.stock_provider, "get_history", return_value=df),
    ):
        assert sync_fetch.fetch_index_data("nk225", "^N225") is None


def test_fetch_index_data_isolates_yfdata_exception() -> None:
    """A yfinance data-layer outage is transient per symbol, not a cycle abort."""
    from bg.sync import fetch as sync_fetch
    from services.stock.errors import YFDataException

    fake_shim = type("Shim", (), {"acquire_yfinance_slot": staticmethod(lambda: True)})()
    with (
        patch.object(sync_fetch, "_shim", return_value=fake_shim),
        patch.object(
            sync_fetch.app_state.stock_provider,
            "get_history",
            side_effect=YFDataException("YAHOO! FINANCE IS CURRENTLY DOWN!"),
        ),
        patch.object(sync_fetch, "_handle_yfinance_error") as mock_err,
    ):
        assert sync_fetch.fetch_index_data("nk225", "^N225") is None
    mock_err.assert_called_once()


def test_g2_08_none_market_list_and_bool_price_guards() -> None:
    """G2-08: _build_sse_diff/_raw_announce handle None market slots; _attach_portfolio_fields ignores bool price."""
    from bg.common import _build_sse_diff
    from utils.stock_payload import _attach_portfolio_fields

    prev_stocks: dict[str, Any] = {"us": None, "jp": None, "idx": None}
    new_stocks: dict[str, Any] = {"us": None, "jp": None, "idx": None}
    diff = _build_sse_diff(prev_stocks, new_stocks)
    assert diff == {"us": [], "jp": [], "idx": []}

    merged = _attach_portfolio_fields(
        {"symbol": "AAPL", "price": True, "currency": "USD"},
        {"shares": 2, "avg_price": 100.0},
        market="us",
    )
    assert merged["portfolio_value"] == 0.0


def test_g2_09_parse_datetime_to_utc_accepts_float_epoch_timestamps() -> None:
    """G2-09: _parse_datetime_to_utc parses decimal epoch seconds and milliseconds."""
    from utils.formatting import _parse_datetime_to_utc

    dt_sec = _parse_datetime_to_utc("1700000000.5")
    assert dt_sec is not None
    assert dt_sec == datetime.datetime.fromtimestamp(1700000000.5, datetime.UTC)

    dt_ms = _parse_datetime_to_utc("1700000000500.0")
    assert dt_ms is not None
    assert dt_ms == datetime.datetime.fromtimestamp(1700000000.5, datetime.UTC)
