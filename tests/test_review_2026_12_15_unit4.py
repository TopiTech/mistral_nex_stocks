"""Regression tests for 2026-12-15 comprehensive code review — Unit 4."""

from __future__ import annotations

import inspect
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def test_g5_01_register_and_unregister_symbol_serialization_prevents_resurrection() -> None:
    """G5-01: Concurrent unregister_symbol during register_symbol must not leave symbol subscribed."""
    from services.realtime.engine import RealtimeMarketEngine

    engine = RealtimeMarketEngine()
    entered_add = threading.Event()
    allow_add = threading.Event()
    subscribed: set[str] = set()

    class BlockingTVClient:
        def add_symbol(self, tv_sym: str) -> None:
            entered_add.set()
            assert allow_add.wait(timeout=5.0)
            subscribed.add(tv_sym)

        def remove_symbol(self, tv_sym: str) -> None:
            subscribed.discard(tv_sym)

        def is_symbol_subscribed(self, sym: str) -> bool:
            return sym in subscribed

    with patch.object(engine, "tv_client", BlockingTVClient()):
        t_reg = threading.Thread(target=engine.register_symbol, args=("AAPL", "us"))
        t_reg.start()
        assert entered_add.wait(timeout=5.0)

        t_unreg = threading.Thread(target=engine.unregister_symbol, args=("AAPL", "us"))
        t_unreg.start()
        # Unregister waits on _registration_op_lock until add completes, then removes AAPL.
        allow_add.set()
        t_reg.join(timeout=5.0)
        t_unreg.join(timeout=5.0)
    assert "AAPL" not in subscribed
    assert "NASDAQ:AAPL" not in subscribed
    assert ("us", "AAPL") not in engine._registration_tokens


def test_g5_02_pts_alias_lookup_and_unsubscribed_pts_drop() -> None:
    """G5-02: PTS update drops unsubscribed updates when _subscriptions_managed is True."""
    from services.realtime.engine import RealtimeMarketEngine

    engine = RealtimeMarketEngine()
    engine.yahoojp_scraper._subscriptions_managed = True
    # Not registered / not current in yahoojp_scraper -> must not insert into pts_store
    engine._handle_pts_update(
        {"symbol": "7203.T", "price": 2500.0, "pts": True, "source": "yahoojp"},
        registration=None,
    )
    assert "7203.T" not in engine.pts_store

    # Verify _jp_alias_keys finds "7203" when polling "7203.T"
    engine.register_symbol("7203", "jp")
    with engine.store_lock:
        found = [
            engine._registration_tokens.get(("jp", alias))
            for alias in engine._jp_alias_keys("7203.T")
            if engine._registration_tokens.get(("jp", alias)) is not None
        ]
    assert len(found) == 1
    engine.unregister_symbol("7203", "jp")


def test_g5_04_change_only_producer_update_preserves_existing_price() -> None:
    """G5-04: Change-only update merges into existing entry (preserving price) without breaking cold change-only ingestion."""
    from services.realtime.engine import RealtimeMarketEngine

    engine = RealtimeMarketEngine()
    # Cold symbol change-only payload remains accepted per pinned price-guard contract
    engine._handle_producer_update({"symbol": "MSFT", "change": 1.5, "source": "tv"})
    assert engine.market_store["MSFT"]["change"] == 1.5
    assert "price" not in engine.market_store["MSFT"]

    # Seeded symbol preserves price/previous_close on change-only update
    engine._handle_producer_update(
        {"symbol": "AAPL", "price": 200.0, "previous_close": 198.0, "source": "tv"}
    )
    engine._handle_producer_update({"symbol": "AAPL", "change": 2.5, "source": "tv"})
    stored = engine.market_store["AAPL"]
    assert stored["price"] == 200.0
    assert stored["previous_close"] == 198.0
    assert stored["change"] == 2.5


def test_g5_05_nikkei_scraper_per_code_timestamps_expire_stale_partial_entries() -> None:
    """G5-05: Partial refresh failures must not perpetually extend stale cache entry timestamps."""
    from services.realtime.scrapers import Nikkei225JPScraper

    scraper = Nikkei225JPScraper()
    old_ts = time.time() - (scraper._MAX_STALE_ON_ERROR_SEC + 30.0)
    with scraper._cache_lock:
        scraper._index_cache = {999: ["100", "90"], 111: ["200", "190"]}
        scraper._index_cache_time = time.time() - 5.0
        scraper._index_cache_times = {999: old_ts, 111: time.time() - 5.0}

    fake_resp_ok = SimpleNamespace(
        status_code=200,
        content=b"",
        headers={},
        close=lambda: None,
    )
    fake_resp_fail = SimpleNamespace(status_code=503, content=b"", headers={}, close=lambda: None)

    class FakeSess:
        def get(self, url: str, **_kw: object) -> object:
            if url == scraper.INDEX_MID_URL:
                return fake_resp_ok
            return fake_resp_fail

    def fake_parse_ajax(_text: str, out: dict[int, list[str]]) -> None:
        out[111] = ["205", "190"]

    with (
        patch.object(scraper, "_get_session", return_value=FakeSess()),
        patch("services.realtime.scrapers._is_scraper_blocked", return_value=False),
        patch("services.realtime.scrapers.parse_ajax_index_js", side_effect=fake_parse_ajax),
    ):
        result = scraper._refresh_index_cache(max_age=0.0)

    assert 111 in result
    assert 999 not in result


def test_g5_05_sibling_nikkei_provider_per_code_timestamps_expire_stale_entries() -> None:
    """G5-05 sibling: Nikkei225JPProvider partial failures must not extend stale entry timestamps."""
    from services.fallback_provider import Nikkei225JPProvider

    provider = Nikkei225JPProvider()
    old_ts = time.time() - (provider._MAX_STALE_ON_ERROR_SEC + 30.0)
    with provider._cache_lock:
        provider._index_cache = {999: ["100", "90"], 111: ["200", "190"]}
        provider._index_cache_time = time.time() - 5.0
        provider._index_cache_times = {999: old_ts, 111: time.time() - 5.0}

    class FakeHttpClient:
        pass

    ok_resp = SimpleNamespace(status_code=200, text="", content=b"", headers={}, close=lambda: None)
    fail_resp = SimpleNamespace(status_code=503, text="", content=b"", headers={}, close=lambda: None)

    def fake_http_get(_client: object, _is_session: bool, url: str, timeout: float = 6.0) -> object:
        assert timeout > 0
        if url == provider.INDEX_MID_URL:
            return ok_resp
        return fail_resp

    def fake_parse_ajax(_text: str, out: dict[int, list[str]]) -> None:
        out[111] = ["205", "190"]

    with (
        patch.object(provider, "_http_get", side_effect=fake_http_get),
        patch.object(provider, "_report_http_block", return_value=False),
        patch("services.fallback_provider.parse_ajax_index_js", side_effect=fake_parse_ajax),
    ):
        result = provider._refresh_index_cache(FakeHttpClient(), False, max_age=0.0)

    assert 111 in result
    assert 999 not in result


def test_g5_08_tv_client_closes_ws_on_handshake_send_failure() -> None:
    """G5-08: TradingViewWSClient closes ws before returning when handshake send fails."""
    from services.realtime.tv_client import TradingViewWSClient

    client = TradingViewWSClient(on_update_callback=lambda _p: None)
    client.running = True
    mock_ws = MagicMock()
    mock_ws.send.side_effect = RuntimeError("broken pipe")

    class FakeWSApp:
        def __init__(self, _url: str, **kwargs: object) -> None:
            self.on_open: object = kwargs.get("on_open")

        def run_forever(self, **_kw: object) -> None:
            assert callable(self.on_open)
            self.on_open(mock_ws)
            client.running = False

    fake_ws_mod = SimpleNamespace(WebSocketApp=FakeWSApp)
    with (
        patch(
            "services.realtime.tv_client._get_facade_attr",
            side_effect=lambda name, default=None: fake_ws_mod if name == "websocket" else default,
        ),
        patch("services.realtime.tv_client._interruptible_sleep", return_value=None),
    ):
        client._run_ws(client._worker_epoch)

    assert mock_ws.close.called
    assert client.connected is False


def test_g5_03_g5_06_g5_07_g5_09_stock_provider_and_service_fixes() -> None:
    """G5-03/06/07/09: currency inference, UTC->local merge alignment, 5xx circuit report, bad news URL."""
    from services import stock_service
    from services.stock.provider import YFinanceProvider

    provider = YFinanceProvider()

    # G5-03
    assert provider._infer_currency_from_symbol("JPY=X") == "JPY"
    assert provider._infer_currency_from_symbol("^TOPX") == "JPY"
    assert provider._infer_currency_from_symbol("7203") == "JPY"
    assert provider._infer_currency_from_symbol("130A") == "JPY"

    # G5-06: UTC 2026-03-08 15:00Z == 2026-03-09 00:00 JST -> must overwrite last bar, not append
    idx = pd.DatetimeIndex([pd.Timestamp("2026-03-08 15:00:00+00:00")])
    df = pd.DataFrame(
        {"Open": [100.0], "High": [105.0], "Low": [99.0], "Close": [102.0], "Volume": [1000]},
        index=idx,
    )
    jst_market_time = int(pd.Timestamp("2026-03-09 10:00:00+09:00").timestamp())
    merged = provider._merge_quote_into_history(
        df,
        {"regularMarketPrice": 110.0, "regularMarketTime": jst_market_time},
        "7203.T",
    )
    assert len(merged) == 1
    assert float(merged["Close"].iloc[-1]) == 110.0

    # G5-07: retriable 5xx / ConnectionError reports circuit breaker failure in both provider and service
    import requests as std_requests

    m_state = MagicMock()
    m_state.is_circuit_open.return_value = False
    m_state.is_yf_rate_limited.return_value = False
    m_state.yfinance_short_cache = {}
    m_state.yfinance_short_cache_lock = threading.Lock()
    http_502 = SimpleNamespace(status_code=502)

    class Err502(std_requests.HTTPError):
        pass

    err_502 = Err502("502 Bad Gateway")
    err_502.response = http_502

    fake_ticker_502 = SimpleNamespace(history=MagicMock(side_effect=err_502))
    unwrapped_get_history = inspect.unwrap(provider.get_history)
    with (
        patch.object(provider, "_get_market_state", return_value=m_state),
        patch.object(provider, "get_ticker", return_value=fake_ticker_502),
    ):
        with pytest.raises(Err502):
            unwrapped_get_history(provider, "AAPL", period="1mo")
    assert m_state.report_circuit_result.called

    with (
        patch.object(stock_service.app_state.market, "is_circuit_open", return_value=False),
        patch.object(stock_service.app_state.market, "yfinance_history_semaphore") as mock_sem,
        patch.object(stock_service.app_state.market, "report_circuit_result") as mock_report,
        patch.object(stock_service, "safe_get_ticker", return_value=fake_ticker_502),
    ):
        mock_sem.acquire.return_value = True
        with pytest.raises(Err502):
            stock_service._history_with_timeout("AAPL", "1mo", "1d", "AAPL")
    assert mock_report.called

    # G5-09: malformed IPv6 URL in one news item must not discard valid sibling news items
    fake_ticker = SimpleNamespace(
        get_news=lambda: [
            {
                "content": {
                    "title": "Bad URL item",
                    "canonicalUrl": {"url": "https://[::1"},
                }
            },
            {
                "content": {
                    "title": "Good URL item",
                    "canonicalUrl": {"url": "https://example.com/news/1"},
                }
            },
        ]
    )
    with (
        patch.object(provider, "_get_market_state", return_value=m_state),
        patch.object(provider, "get_ticker", return_value=fake_ticker),
    ):
        news = provider.get_news("AAPL")
    assert len(news) == 2
    assert news[0]["link"] == ""
    assert news[1]["link"] == "https://example.com/news/1"
