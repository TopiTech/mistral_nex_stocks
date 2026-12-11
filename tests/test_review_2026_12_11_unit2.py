"""Regression tests for Unit 2 (Schemas, Validation, Networking, Disk Cache, Storage & Utilities)."""

from __future__ import annotations

import ipaddress
import json
import time
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError


def test_s3_01_s3_07_disk_cache_preserves_expired_entries_and_bounds_path(tmp_path: Path) -> None:
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=tmp_path, default_ttl=10, enable_cleanup=False)
    long_key = "payload_" + ("A" * 180)
    cache.set(long_key, {"price": 123.4})
    entry_path = cache._entry_path(long_key)
    assert len(entry_path.name) <= 105

    payload = json.loads(entry_path.read_text(encoding="utf-8"))
    payload["stored_at"] = time.time() - 600
    entry_path.write_text(json.dumps(payload), encoding="utf-8")

    # Short-TTL miss deletes expired entry per test_stored_at_takes_precedence_over_mtime,
    # while direct ignore_ttl=True callers still recover uncleaned entries.
    assert cache.get(long_key, ttl=5) is None
    assert not entry_path.exists()
    cache.set(long_key, {"price": 123.4})
    entry_path = cache._entry_path(long_key)
    payload = json.loads(entry_path.read_text(encoding="utf-8"))
    payload["stored_at"] = time.time() - 600
    entry_path.write_text(json.dumps(payload), encoding="utf-8")
    assert cache.get(long_key, ttl=5, ignore_ttl=True) == {"price": 123.4}

    # Lone surrogates must not crash _entry_path
    surrogate_path = cache._entry_path("bad\ud800key")
    assert surrogate_path.name.endswith(".json")


def test_s3_09_schemas_strip_whitespace_before_default() -> None:
    from pydantic import ValidationError as PydanticErr

    from schemas.stocks import StockDetailsQueryRequest, StockHistoryQueryRequest
    from utils.normalization import history_circuit_key, normalize_market

    h = StockHistoryQueryRequest(symbol="AAPL", market="   ", period="  ", interval="   ")  # type: ignore[arg-type]
    assert h.market == "us"
    assert h.interval is None

    d = StockDetailsQueryRequest(symbol="AAPL", market="  ")  # type: ignore[arg-type]
    assert d.market == "us"

    assert normalize_market("   ", default="us") == "us"
    assert history_circuit_key("7203", "jp") == "jp:7203.T"
    assert history_circuit_key("7203.t", None) == "jp:7203.T"
    assert history_circuit_key("aapl", "us") == "us:AAPL"
    with pytest.raises(PydanticErr):
        StockHistoryQueryRequest(symbol="   ")


def test_s3_05_s3_13_s3_14_schemas_and_validators() -> None:
    from schemas.ai_portfolio import AIPortfolioCopyToMyItem, AIPortfolioCopyToMyRequest
    from schemas.analysis import AIAnalyzeChartImageRequest
    from utils.networking import normalize_chart_image_url
    from utils.validators import ScreenerFilterSchema, StockAnalysis, TechnicalLineItem

    req = AIAnalyzeChartImageRequest(image_data="data:image/png;base64,QUFB\nQkJC\t")
    assert req.image_data == "data:image/png;base64,QUFBQkJC"
    url, err = normalize_chart_image_url("data:image/png;base64,QUFB\nQkJC\t")
    assert err is None
    assert url == "data:image/png;base64,QUFBQkJC"
    bad_url, bad_err = normalize_chart_image_url("data:image/png;base64,QUFB\x00QkJC")
    assert bad_url is None and bad_err is not None

    with pytest.raises(ValidationError):
        ScreenerFilterSchema(sector="x" * 101)
    with pytest.raises(ValidationError):
        StockAnalysis(
            recommendation="買い",
            sentiment="強気",
            target_price_3m=float("nan"),
            upside_3m="+10%",
            confidence="高",
            analysis_summary="s",
            key_catalysts=["a"],
            risk_factors=["r"],
            technical_analysis="t",
            fundamental_analysis="f",
            latest_news_impact="n",
        )
    with pytest.raises(ValidationError):
        TechnicalLineItem(
            id="l1",
            type="support",
            label="L",
            color="#00ff88",
            style="solid",
            start_date="2026-01-01",
            start_price=float("inf"),
            end_date="2026-02-01",
            end_price=10.0,
            description="d",
        )
    with pytest.raises(ValidationError):
        AIPortfolioCopyToMyRequest(
            items=[AIPortfolioCopyToMyItem(symbol="../../etc", market="us", weight_pct=50.0, target_price=10.0)]
        )


def test_s3_03_s3_08_s1_08_networking_hardening(monkeypatch) -> None:
    from utils import networking as net

    assert net._normalize_origin("extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/") == (
        "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )
    assert net._is_loopback_ip("[::1]:5000") is True
    assert net._is_loopback_ip("[::1].evil.com") is False
    assert net._is_loopback_ip("[::1]:99999") is False

    # RFC 6052 /48 NAT64 encoding of 169.254.169.254
    assert net._is_blocked_ip(ipaddress.IPv6Address("64:ff9b:1:a9fe:a9:fe00::")) is True

    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_PROXY_FIX", "1")
    monkeypatch.setenv("MNS_PROD", "1")
    assert net._is_local_request(SimpleNamespace(headers={"Host": ""})) is False
    assert net._is_local_request(SimpleNamespace(headers={"Host": "localhost@evil.com"})) is False

    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "0")
    monkeypatch.setenv("MNS_PROXY_FIX", "0")
    monkeypatch.setenv("MNS_PROD", "0")
    assert (
        net._is_local_request(
            SimpleNamespace(headers={"Host": "evil.com@127.0.0.1:5000"}, environ={"REMOTE_ADDR": "127.0.0.1"})
        )
        is False
    )


def test_s3_06_s3_11_s3_12_s3_15_s3_16_s3_17_misc_utilities(tmp_path: Path) -> None:
    from app_state import app_state
    from utils import chat_history as ch
    from utils import market_utils, stock_payload, storage, text_utils
    from utils.threading import DaemonThreadPoolExecutor

    # ReDoS regression: linear runtime on repeated colons
    t0 = time.monotonic()
    res = text_utils._sanitize_error_message("http://" + ":" * 8000 + "x")
    assert time.monotonic() - t0 < 0.25
    assert res.startswith("http://")

    # ZoneInfo fallback computes accurate DST/JST hours while keeping naive return per existing contract
    with patch.object(market_utils, "ZoneInfo", side_effect=OSError("no tzdata")):
        ny_dt = market_utils._to_ny_datetime(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
        jst_dt = market_utils._to_jst_datetime(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
        assert ny_dt.hour == 8
        assert jst_dt.hour == 21
        assert ny_dt.tzinfo is None
        assert jst_dt.tzinfo is None

    # NYSE Rule 7.2: Dec 31, 2027 (Friday before Sat Jan 1, 2028) is NOT a holiday
    assert market_utils.is_us_market_holiday(date(2027, 12, 31)) is False
    assert market_utils.is_us_market_holiday(date(2023, 1, 2)) is True

    # max_queue_size=0 disables semaphore per test_max_queue_size_zero_disables_semaphore
    with DaemonThreadPoolExecutor(max_workers=2, max_queue_size=0) as pool:
        assert pool._semaphore is None

    # load_user_stocks must not mark load error when concurrent save bumped rev
    orig_rev = app_state.market.user_stocks_rev
    orig_err = app_state.market.user_stocks_load_error
    try:
        app_state.market.user_stocks_load_error = False
        app_state.market.user_stocks_rev = 10
        storage._mark_user_stocks_load_failure("err", start_rev=9)
        assert app_state.market.user_stocks_load_error is False
    finally:
        app_state.market.user_stocks_rev = orig_rev
        app_state.market.user_stocks_load_error = orig_err

    # get_stock_info_cached does not let None in full overwrite fast
    with (
        patch.object(stock_payload, "_has_cached_key", return_value=False),
        patch.object(stock_payload, "_set_cached_value"),
        patch.object(app_state.market, "is_yf_rate_limited", return_value=False),
        patch("utils.market_utils.acquire_yfinance_slot", return_value=True),
        patch.object(app_state.stock_disk_cache, "get", return_value=None),
        patch.object(app_state.stock_disk_cache, "set"),
        patch.object(app_state.stock_provider, "get_fast_info", return_value={"regularMarketPrice": 200.0}),
        patch.object(app_state.stock_provider, "get_info", return_value={"regularMarketPrice": None, "shortName": "Co"}),
    ):
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache.pop("info_short_AAPL_NONE_TEST", None)
        info = stock_payload.get_stock_info_cached("AAPL_NONE_TEST")
        assert info["regularMarketPrice"] == 200.0
        assert info["shortName"] == "Co"
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache.pop("info_short_AAPL_NONE_TEST", None)

    # ChatHistoryStore trims repeated role='system' messages beyond max_msgs_per_session
    db_file = tmp_path / "chat.db"
    ch.SQLiteChatHistoryStore._reset_for_testing()
    with patch.object(ch, "DB_PATH", db_file), patch.object(ch, "_db_initialized", False):
        ch.init_db()
        with ch.SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=3) as store:
            store.add_message("s1", {"role": "system", "content": "first-system"})
            store.add_message("s1", {"role": "system", "content": "sys2"})
            store.add_message("s1", {"role": "system", "content": "sys3"})
            store.add_message("s1", {"role": "user", "content": "hi"})
            msgs = store["s1"]
            assert len(msgs) <= 3
            assert msgs[0]["content"] == "first-system"
        ch.SQLiteChatHistoryStore._reset_for_testing()
