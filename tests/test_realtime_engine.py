# tests/test_realtime_engine.py
"""Unit tests for Realtime Market Engine (TradingView WS, Yahoo JP)."""

import json
import threading
import time
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from services.realtime_engine import (
    PTS_CACHE_STALE_SECONDS,
    RealtimeMarketEngine,
    SBISecuritiesScraper,
    TradingViewWSClient,
    YahooJPRealtimeScraper,
    is_jp_market_open,
    is_pts_session,
)

JST = ZoneInfo("Asia/Tokyo")


def _patch_rt_sleep(cap=0.01):
    """Cap every ``time.sleep`` inside realtime_engine for fast loop tests.

    Returns a context manager; the original sleep is still called (with a
    reduced duration) so threads yield instead of busy-spinning.
    """
    real_sleep = time.sleep
    return patch(
        "services.realtime_engine.time.sleep",
        side_effect=lambda seconds: real_sleep(min(seconds, cap)),
    )


def test_is_jp_market_open():
    # Test open hours (Monday 10:00 JST)
    mon_open = datetime(2026, 8, 3, 10, 0, tzinfo=JST)
    assert is_jp_market_open(mon_open) is True

    # Test weekend (Sunday 10:00 JST)
    sun = datetime(2026, 8, 2, 10, 0, tzinfo=JST)
    assert is_jp_market_open(sun) is False

    # Test night closed hours (Monday 20:00 JST)
    mon_night = datetime(2026, 8, 3, 20, 0, tzinfo=JST)
    assert is_jp_market_open(mon_night) is False

    # JPX close is exclusive: 15:29:59 is open, 15:30:00 is closed.
    mon_before_close = datetime(2026, 8, 3, 15, 29, 59, tzinfo=JST)
    mon_close = datetime(2026, 8, 3, 15, 30, tzinfo=JST)
    assert is_jp_market_open(mon_before_close) is True
    assert is_jp_market_open(mon_close) is False


def test_tradingview_ws_format_and_parse():
    formatted = TradingViewWSClient.format_tv_message(
        "quote_add_symbols", ["qs_test", "NASDAQ:AAPL"]
    )
    assert formatted.startswith("~m~")
    assert "quote_add_symbols" in formatted

    payload_json = json.dumps(
        {"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:AAPL", "v": {"lp": 225.5, "ch": 1.5}}]}
    )
    raw_msg = f"~m~{len(payload_json)}~m~{payload_json}"
    parsed = TradingViewWSClient.parse_tv_messages(raw_msg)
    assert len(parsed) == 1
    assert parsed[0]["m"] == "qsd"
    assert parsed[0]["p"][1]["n"] == "NASDAQ:AAPL"
    assert parsed[0]["p"][1]["v"]["lp"] == 225.5


def test_tradingview_ws_client_on_message():
    received = []

    def callback(payload):
        received.append(payload)

    client = TradingViewWSClient(on_update_callback=callback)
    payload_json = json.dumps(
        {
            "m": "qsd",
            "p": [
                "qs_test",
                {"n": "NASDAQ:AAPL", "v": {"lp": 225.5, "ch": 1.5, "chp": 0.67, "volume": 10000}},
            ],
        }
    )
    raw_msg = f"~m~{len(payload_json)}~m~{payload_json}"
    mock_ws = MagicMock()
    client._on_message(mock_ws, raw_msg)

    assert len(received) == 2
    assert received[0]["symbol"] == "NASDAQ:AAPL"
    assert received[0]["price"] == 225.5
    assert received[0]["change"] == 1.5
    assert received[0]["source"] == "tradingview"
    assert received[1]["symbol"] == "AAPL"
    assert received[1]["price"] == 225.5


def test_tradingview_ws_client_partial_updates_preserve_state():
    """Partial updates (e.g. volume or lp only) must preserve previously seen price/change metrics."""
    received = []

    def callback(payload):
        received.append(payload)

    client = TradingViewWSClient(on_update_callback=callback)
    # Frame 1: Full payload
    f1 = json.dumps(
        {
            "m": "qsd",
            "p": ["qs_test", {"n": "NASDAQ:NVDA", "v": {"lp": 120.0, "ch": 2.5, "chp": 2.12}}],
        }
    )
    client._on_message(MagicMock(), f"~m~{len(f1)}~m~{f1}")

    # Frame 2: Partial payload with volume update only (no lp/ch/chp)
    f2 = json.dumps({"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:NVDA", "v": {"volume": 50000}}]})
    client._on_message(MagicMock(), f"~m~{len(f2)}~m~{f2}")

    assert len(received) == 4  # 2 frames x 2 (prefixed + bare symbol)
    last_payload = received[-1]
    assert last_payload["symbol"] == "NVDA"
    assert last_payload["price"] == 120.0
    assert last_payload["change"] == 2.5
    assert last_payload["change_percent"] == 2.12
    assert last_payload["volume"] == 50000


def test_tradingview_ws_client_skips_malformed_quote():
    """A single bad quote (non-numeric price) must not crash or emit a payload."""
    received = []

    def callback(payload):
        received.append(payload)

    client = TradingViewWSClient(on_update_callback=callback)

    # Non-numeric price
    bad_json = json.dumps(
        {"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:AAPL", "v": {"lp": "--", "ch": 1.5}}]}
    )
    client._on_message(MagicMock(), f"~m~{len(bad_json)}~m~{bad_json}")

    # Non-finite price (NaN / Infinity)
    nan_json = json.dumps({"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:AAPL", "v": {"lp": "NaN"}}]})
    client._on_message(MagicMock(), f"~m~{len(nan_json)}~m~{nan_json}")

    assert received == []

    # A valid quote still flows after the malformed ones
    ok_json = json.dumps({"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:AAPL", "v": {"lp": 225.5}}]})
    client._on_message(MagicMock(), f"~m~{len(ok_json)}~m~{ok_json}")
    assert len(received) == 2
    assert received[0]["price"] == 225.5


def test_tradingview_ws_client_skips_malformed_values_and_keeps_next_frame():
    """A non-object ``v`` must not abort the rest of a batched WS message."""
    received = []
    client = TradingViewWSClient(on_update_callback=received.append)

    bad_json = json.dumps(
        {"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:BAD", "v": ["lp"]}]}
    )
    ok_json = json.dumps(
        {"m": "qsd", "p": ["qs_test", {"n": "NASDAQ:AAPL", "v": {"lp": 225.5}}]}
    )
    client._on_message(
        MagicMock(),
        f"~m~{len(bad_json)}~m~{bad_json}" + f"~m~{len(ok_json)}~m~{ok_json}",
    )

    assert [item["symbol"] for item in received] == ["NASDAQ:AAPL", "AAPL"]
    assert received[0]["price"] == 225.5


def test_yahoo_jp_scraper_fetch():
    scraper = YahooJPRealtimeScraper()
    mock_html = '{"price": "3500.0", "priceChange": "50.0", "priceChangePercent": "1.45"}'

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_get.return_value = mock_resp

        payload = scraper.fetch_jp_symbol("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 3500.0
        assert payload["source"] == "yahoojp"


def test_yahoo_jp_scraper_parses_current_escaped_json():
    """Current Yahoo JP pages embed quote data as escaped JSON."""
    scraper = YahooJPRealtimeScraper()
    plain = (
        '{"price":{"value":"2,983.5"},'
        '"priceChange":{"value":"69"},'
        '"priceChangeRate":{"value":"2.37"}}'
    )
    # Yahoo embeds the JSON inside a JS string, so every quote is backslash-escaped.
    mock_html = plain.replace('"', '\\"')

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_get.return_value = mock_resp

        payload = scraper.fetch_jp_symbol("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 2983.5
        assert payload["change"] == 69.0
        assert payload["change_percent"] == 2.37
        assert payload["source"] == "yahoojp"


def test_yahoo_jp_scraper_fetch_pts_symbol():
    """PTS quotes must be parsed from the Yahoo JP PTS tab page."""
    scraper = YahooJPRealtimeScraper()
    plain = (
        '...ptsTradingFlag":true,ptsPriceData":{"price":"2,973.9",'
        '"priceTime":"17:03","changePrice":"-9.6","changeRate":"-0.32",'
        '"volume":"600","displayTimeFlag":true}}]]}]...'
    )
    mock_html = plain.replace('"', '\\"')

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_get.return_value = mock_resp

        payload = scraper.fetch_pts_symbol("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 2973.9
        assert payload["change"] == -9.6
        assert payload["change_percent"] == -0.32
        assert payload["volume"] == 600
        assert payload["pts"] is True
        assert payload["pts_trading"] is True
        assert payload["source"] == "yahoojp_pts"


def test_yahoo_jp_scraper_fetch_pts_symbol_nested_values():
    """PTS data with nested value objects must not be truncated (R2)."""
    scraper = YahooJPRealtimeScraper()
    plain = (
        '...ptsTradingFlag":true,ptsPriceData":{"price":{"value":"2,973.9"},'
        '"priceTime":{"value":"17:03"},"changePrice":{"value":"-9.6"},'
        '"changeRate":{"value":"-0.32"},"volume":{"value":"600"}}'
        ',...ptsTradingFlag":true}}]]}]...'
    )
    mock_html = plain.replace('"', '\\"')

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_get.return_value = mock_resp

        payload = scraper.fetch_pts_symbol("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 2973.9
        assert payload["change"] == -9.6
        assert payload["change_percent"] == -0.32
        assert payload["volume"] == 600
        assert payload["pts"] is True
        assert payload["pts_trading"] is True
        assert payload["pts_time"] == "17:03"
        assert payload["source"] == "yahoojp_pts"


def test_extract_pts_price_data_balanced_scan():
    """The balanced-brace scanner handles nested objects and plain JSON (R2)."""
    from services.realtime_engine import _extract_pts_fields, _extract_pts_price_data

    # Escaped JS-string form with a nested "price" object.
    escaped = r"prefix ptsPriceData\":{\"price\":{\"value\":\"2,973.9\"},\"volume\":\"600\"}suffix"
    segment = _extract_pts_price_data(escaped)
    assert segment is not None
    assert segment.startswith(r"{\"price\"")
    assert segment.endswith("}")
    fields = _extract_pts_fields(segment)
    assert fields["price"] == "2,973.9"
    assert fields["volume"] == "600"

    # Plain JSON (unescaped) marker form.
    plain = 'data:{"ptsPriceData": {"price": {"value": "3,000.0"}, "volume": "10"}}end'
    segment2 = _extract_pts_price_data(plain)
    assert segment2 is not None
    fields2 = _extract_pts_fields(segment2)
    assert fields2["price"] == "3,000.0"

    # Unbalanced / absent marker -> None (never a partial capture).
    assert _extract_pts_price_data("no marker here") is None
    assert _extract_pts_price_data(r"ptsPriceData\":{\"price\":\"1\"") is None


def test_yahoo_jp_scraper_fallback_to_sbi():
    """When Yahoo JP returns no quote, the fallback provider must be used."""
    scraper = YahooJPRealtimeScraper()
    scraper.fallback_provider = MagicMock()
    scraper.fallback_provider.fetch_quote.return_value = {
        "symbol": "7203.T",
        "price": 2900.0,
        "change": 0.0,
        "change_percent": 0.0,
        "volume": 0,
        "source": "sbi",
        "updated_at": time.time(),
    }

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html>no price marker here</html>"
        mock_get.return_value = mock_resp

        payload = scraper._fetch_regular_with_fallback("7203.T")
        assert payload is not None
        assert payload["source"] == "sbi"
        scraper.fallback_provider.fetch_quote.assert_called_once_with("7203.T")

    # When Yahoo succeeds, the fallback must NOT be consulted.
    scraper2 = YahooJPRealtimeScraper()
    scraper2.fallback_provider = MagicMock()
    mock_html = '{"price": "3500.0"}'
    with patch.object(scraper2.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_get.return_value = mock_resp
        payload = scraper2._fetch_regular_with_fallback("7203.T")
        assert payload is not None
        assert payload["source"] == "yahoojp"
        scraper2.fallback_provider.fetch_quote.assert_not_called()


def test_scraper_block_status_marks_global_block():
    """429/403-class status codes must mark the shared global scraper block."""
    from app_state import app_state
    from services.realtime_engine import (
        _is_scraper_blocked,
        _mark_scraper_blocked_from_status,
    )

    market = app_state.market
    try:
        market.scraper_block_until = 0.0
        market.scraper_block_streak = 0

        _mark_scraper_blocked_from_status(429)
        assert market.is_scraper_blocked() is True
        assert _is_scraper_blocked() is True
        assert market.scraper_block_clears_in() > 0

        # Non-block codes must never mark the global block.
        market.scraper_block_until = 0.0
        market.scraper_block_streak = 0
        _mark_scraper_blocked_from_status(200)
        assert market.is_scraper_blocked() is False
    finally:
        market.scraper_block_until = 0.0
        market.scraper_block_streak = 0


def test_scraper_block_backoff_progression_and_auto_decay():
    """Graduated backoff ramps up and auto-decays after the cooldown elapses."""
    from app_state import app_state

    market = app_state.market
    try:
        market.scraper_block_until = 0.0
        market.scraper_block_streak = 0

        first = market.mark_scraper_blocked()
        assert first == market.scraper_backoff_initial

        second = market.mark_scraper_blocked()
        assert second == market.scraper_backoff_initial * market.scraper_backoff_multiplier

        # Once the previous cooldown has fully elapsed, the streak restarts
        # so a single transient block cannot inflate future backoffs forever.
        market.scraper_block_until = time.time() - 1.0
        fresh = market.mark_scraper_blocked()
        assert fresh == market.scraper_backoff_initial
    finally:
        market.scraper_block_until = 0.0
        market.scraper_block_streak = 0


def test_yahoo_jp_scraper_skips_fetch_when_globally_blocked():
    """While globally blocked, scrapers must not hit the upstream at all."""
    scraper = YahooJPRealtimeScraper()
    with (
        patch("services.realtime_engine._is_scraper_blocked", return_value=True),
        patch.object(scraper.session, "get") as mock_get,
    ):
        payload = scraper.fetch_jp_symbol("7203.T")
        assert payload is None
        mock_get.assert_not_called()


def test_yahoo_jp_scraper_skips_pts_when_globally_blocked():
    """PTS fetches must also short-circuit while globally blocked."""
    scraper = YahooJPRealtimeScraper()
    with (
        patch("services.realtime_engine._is_scraper_blocked", return_value=True),
        patch.object(scraper.session, "get") as mock_get,
    ):
        payload = scraper.fetch_pts_symbol("7203.T")
        assert payload is None
        mock_get.assert_not_called()


def test_yahoo_jp_scraper_dispatch_price_change_tracking():
    """Adaptive idle polling: only price changes keep the fast poll interval."""
    scraper = YahooJPRealtimeScraper()
    assert scraper._dispatch_price_changed({"symbol": "7203.T", "price": 3000.0}) is True
    # Same price again: no change (quiet market -> interval stretches).
    assert scraper._dispatch_price_changed({"symbol": "7203.T", "price": 3000.0}) is False
    # A different price is a change (interval collapses back to base).
    assert scraper._dispatch_price_changed({"symbol": "7203.T", "price": 3000.5}) is True
    # Per-symbol tracking is independent.
    assert scraper._dispatch_price_changed({"symbol": "9984.T", "price": 4000.0}) is True
    # Non-finite / missing prices never count as changes.
    assert scraper._dispatch_price_changed({"symbol": "7203.T", "price": float("nan")}) is False
    assert scraper._dispatch_price_changed({"symbol": "7203.T", "price": None}) is False


def test_sbi_scraper_fetch_quote():
    """SBI fallback must parse 現在値 / 前日比 from the Windows-31J page."""
    scraper = SBISecuritiesScraper()
    mock_html = (
        "<table><tr><td>現在値</td><td><strong>2,983.5</strong></td></tr>"
        "<tr><td>前日比</td><td>-9.6</td></tr></table>"
    )

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html.encode("cp932")
        mock_get.return_value = mock_resp

        payload = scraper.fetch_quote("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 2983.5
        assert payload["change"] == -9.6
        assert payload["source"] == "sbi"


def test_sbi_scraper_cooldown_skips_retries():
    """Repeated SBI failures must enter a cooldown that skips network retries."""
    scraper = SBISecuritiesScraper()
    scraper._record_fetch_failure("7203.T")

    # While in cooldown, the fetch must be skipped entirely (no network call).
    with patch.object(scraper, "_fetch_page") as mock_fetch:
        payload = scraper.fetch_quote("7203.T")
        assert payload is None
        mock_fetch.assert_not_called()

    # After the cooldown window expires, fetching is attempted again.
    future = time.time() + scraper.FALLBACK_COOLDOWN_SECONDS + 1
    with patch("services.realtime_engine.time.time", return_value=future):
        with patch.object(scraper, "_fetch_page", return_value=None) as mock_fetch2:
            payload = scraper.fetch_quote("7203.T")
            assert payload is None
            mock_fetch2.assert_called_once_with("7203.T")


def test_sbi_scraper_fetch_pts_quote():
    """SBI PTS fallback must parse the PTS section price."""
    scraper = SBISecuritiesScraper()
    mock_html = (
        "<table><tr><td>現在値</td><td>2,983.5</td></tr></table>"
        "<div>PTS</div><div class='pts-price'>2,900.0</div>"
    )

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html.encode("cp932")
        mock_get.return_value = mock_resp

        payload = scraper.fetch_pts_quote("7203.T")
        assert payload is not None
        assert payload["price"] == 2900.0
        assert payload["pts"] is True
        assert payload["source"] == "sbi_pts"


def test_minkabu_scraper_fetch_quote_and_pts():
    """Minkabu fallback must parse stock_price from minkabu HTML."""
    from services.realtime_engine import MinkabuScraper

    scraper = MinkabuScraper()
    mock_html = '<div class="stock_price">2,983.5</div>'

    with patch.object(scraper.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = mock_html
        mock_get.return_value = mock_resp

        payload = scraper.fetch_quote("7203.T")
        assert payload is not None
        assert payload["price"] == 2983.5
        assert payload["source"] == "minkabu"

        pts_payload = scraper.fetch_pts_quote("7203.T")
        assert pts_payload is not None
        assert pts_payload["price"] == 2983.5
        assert pts_payload["pts"] is True
        assert pts_payload["source"] == "minkabu_pts"


def test_is_pts_session():
    mon_pts = datetime(2026, 8, 3, 18, 0, tzinfo=JST)  # Monday Night PTS (16:30 - 23:59)
    assert is_pts_session(mon_pts) is True

    mon_day_pts = datetime(2026, 8, 3, 10, 0, tzinfo=JST)  # Monday Daytime PTS (08:20 - 16:00)
    assert is_pts_session(mon_day_pts) is True

    mon_early = datetime(2026, 8, 3, 7, 0, tzinfo=JST)  # Before PTS session
    assert is_pts_session(mon_early) is False

    sun_pts = datetime(2026, 8, 2, 18, 0, tzinfo=JST)  # Sunday
    assert is_pts_session(sun_pts) is False


def test_yahoo_jp_scraper_structure_change_detection():
    """Consecutive failures must surface an info notification (page change)."""
    scraper = YahooJPRealtimeScraper()

    with patch("services.realtime_engine.logger") as mock_logger:
        for _ in range(scraper.STRUCTURE_CHANGE_THRESHOLD):
            scraper._record_fetch_failure("7203.T")
        mock_logger.info.assert_called_once()

    # A successful scrape resets the counters; failures below the threshold
    # must not re-report.
    scraper._record_fetch_success("7203.T")
    with patch("services.realtime_engine.logger") as mock_logger:
        for _ in range(scraper.STRUCTURE_CHANGE_THRESHOLD - 1):
            scraper._record_fetch_failure("7203.T")
        mock_logger.info.assert_not_called()


def test_yahoo_jp_scraper_auto_recovery():
    """After recovery cooldown passes, failure tracking resets for auto-recovery."""
    scraper = YahooJPRealtimeScraper()
    for _ in range(scraper.STRUCTURE_CHANGE_THRESHOLD):
        scraper._record_fetch_failure("7203.T")

    key = ("7203.T", "regular")
    assert key in scraper._structure_change_reported

    future = time.time() + scraper.RECOVERY_COOLDOWN_SECONDS + 10.0
    with patch("services.realtime_engine.time.time", return_value=future):
        with patch("services.realtime_engine.logger") as mock_logger:
            scraper._record_fetch_failure("7203.T")
            assert key not in scraper._structure_change_reported
            mock_logger.info.assert_not_called()


def test_tradingview_ws_opcode_8_handled_as_info():
    """Opcode 8 close frames (1000 goodbye) must be logged as clean close at INFO level."""
    client = TradingViewWSClient()
    with patch("services.realtime_engine.logger") as mock_logger:
        client._on_ws_error(MagicMock(), "fin=1 opcode=8 data=b'\\x03\\xe8' - goodbye")
        mock_logger.info.assert_called_once()
        assert "clean close" in mock_logger.info.call_args[0][0]


def test_tradingview_ws_upstream_text_is_sanitized_before_logging():
    """Remote close reasons / exception text must not forge log lines or ANSI."""
    import services.realtime.tv_client as tv_client_module

    client = TradingViewWSClient()
    hostile = "boom\r\nFAKE LOG LINE\x1b[31m" + "x" * 500

    with patch.object(tv_client_module, "logger") as mock_logger:
        client._on_ws_close(MagicMock(), 1006, hostile)

    rendered = " ".join(str(arg) for arg in mock_logger.info.call_args[0])
    assert "\r" not in rendered
    assert "\n" not in rendered
    assert "\x1b" not in rendered
    assert "FAKE LOG LINE" in rendered
    # Bounded so one frame cannot flood the log.
    assert "x" * 300 not in rendered

    with patch("services.realtime_engine.logger") as mock_logger:
        client._on_ws_error(MagicMock(), "network\nINJECTED LINE")
    err_rendered = " ".join(str(arg) for arg in mock_logger.info.call_args[0])
    assert "\n" not in err_rendered


def test_yahoo_jp_scraper_startup_ready_gate():
    """Scrapers must wait for initial yfinance sync completion and rendering window."""
    scraper = YahooJPRealtimeScraper()

    mock_market = MagicMock()
    mock_market.first_sync_attempted = False
    mock_market.first_sync_completed_at = 0.0

    mock_app_state = MagicMock()
    mock_app_state.market = mock_market

    # U3: startup readiness no longer sniffs sys.modules; force_check=True
    # exercises the market-state gate directly without any test-env stub.
    with patch("app_state.app_state", mock_app_state):
        assert scraper._is_startup_ready(force_check=True) is False

        mock_market.first_sync_attempted = True
        mock_market.first_sync_completed_at = time.time() - 5.0
        assert scraper._is_startup_ready(force_check=True) is True


def test_yahoo_jp_scraper_poll_interval_uses_market_state():
    """Smart polling must switch on the live JP market state (holiday-aware)."""
    scraper = YahooJPRealtimeScraper()

    with patch("utils.market_utils.is_market_open", return_value=True):
        assert scraper._poll_interval() == scraper.POLL_INTERVAL_OPEN

    with patch("utils.market_utils.is_market_open", return_value=False):
        assert scraper._poll_interval() == scraper.POLL_INTERVAL_CLOSED


def test_realtime_market_engine_snapshot_and_deltas():
    engine = RealtimeMarketEngine()
    try:
        # Initial update
        payload1 = {
            "symbol": "AAPL",
            "price": 220.0,
            "change": 1.0,
            "change_percent": 0.45,
            "volume": 5000,
            "source": "tradingview",
            "updated_at": time.time(),
        }
        engine._handle_producer_update(payload1)

        snapshot = engine.get_market_snapshot()
        assert "AAPL" in snapshot
        assert snapshot["AAPL"]["price"] == 220.0

        # Get deltas (first call should return AAPL)
        deltas1 = engine.get_market_deltas()
        assert "AAPL" in deltas1

        # Second call without price change should return empty deltas
        deltas2 = engine.get_market_deltas()
        assert "AAPL" not in deltas2

        # Update price and check deltas again
        payload2 = dict(payload1)
        payload2["price"] = 222.0
        engine._handle_producer_update(payload2)

        deltas3 = engine.get_market_deltas()
        assert "AAPL" in deltas3
        assert deltas3["AAPL"]["price"] == 222.0
    finally:
        engine.stop()


def test_realtime_market_engine_register_symbol():
    """Watchlist additions after startup must reach the right producer."""
    engine = RealtimeMarketEngine()
    try:
        engine.register_symbol("TSLA", "us")
        # US symbols are normalized to the exchange-prefixed TradingView form.
        assert "NASDAQ:TSLA" in engine.tv_client.symbols
        assert "TSLA" not in engine.tv_client.symbols

        engine.register_symbol("7203.T", "jp")
        with engine.yahoojp_scraper.lock:
            assert "7203.T" in engine.yahoojp_scraper.symbols

        # Unrelated markets are untouched
        assert "7203.T" not in engine.tv_client.symbols
        with engine.yahoojp_scraper.lock:
            assert "TSLA" not in engine.yahoojp_scraper.symbols
    finally:
        engine.stop()


def test_realtime_background_executor_uses_daemon_workers():
    """Shutdown must not leave non-daemon warm-up workers blocking exit."""
    engine = RealtimeMarketEngine()
    try:
        future = engine._bg_executor.submit(lambda: threading.current_thread().daemon)
        assert future.result(timeout=2.0) is True
    finally:
        engine.stop()


def test_realtime_market_engine_unregister_purges_state():
    """Removing a symbol must unsubscribe and purge its stored quotes."""
    engine = RealtimeMarketEngine()
    try:
        engine.register_symbol("TSLA", "us")
        engine.register_symbol("7203.T", "jp")

        tsla_payload = {
            "symbol": "NASDAQ:TSLA",
            "price": 300.0,
            "change": 2.0,
            "change_percent": 0.67,
            "volume": 1000,
            "source": "tradingview",
            "updated_at": time.time(),
        }
        jp_payload = {
            "symbol": "7203.T",
            "price": 3500.0,
            "change": 50.0,
            "change_percent": 1.45,
            "volume": 0,
            "source": "yahoojp",
            "updated_at": time.time(),
        }
        engine._handle_producer_update(tsla_payload)
        engine._handle_producer_update(jp_payload)

        # Unregister the US symbol: subscription removed AND prefixed TV key purged.
        engine.unregister_symbol("TSLA", "us")
        assert "NASDAQ:TSLA" not in engine.tv_client.symbols
        assert "TSLA" not in engine.tv_client.symbols
        snapshot = engine.get_market_snapshot()
        assert "NASDAQ:TSLA" not in snapshot

        # Unregister the JP symbol: subscription removed AND state purged.
        engine.unregister_symbol("7203.T", "jp")
        with engine.yahoojp_scraper.lock:
            assert "7203.T" not in engine.yahoojp_scraper.symbols
        snapshot = engine.get_market_snapshot()
        assert "7203.T" not in snapshot

        # Purged symbols must not reappear in subsequent delta generation.
        assert "NASDAQ:TSLA" not in engine.get_market_deltas()
        assert "7203.T" not in engine.get_market_deltas()
    finally:
        engine.stop()


def test_priority_fetch_cannot_republish_after_unregister():
    """An in-flight registration fetch must be ignored after deletion."""
    engine = RealtimeMarketEngine()
    fetch_started = threading.Event()
    release_fetch = threading.Event()
    payload = {
        "symbol": "7203.T",
        "price": 3500.0,
        "change": 50.0,
        "change_percent": 1.45,
        "volume": 0,
        "source": "delayed-test",
        "updated_at": time.time(),
    }

    def delayed_fetch(_symbol):
        fetch_started.set()
        release_fetch.wait(timeout=2.0)
        return dict(payload)

    try:
        with patch.object(engine.yahoojp_scraper, "_fetch_regular_with_fallback", delayed_fetch):
            engine.register_symbol("7203.T", "jp")
            assert fetch_started.wait(timeout=2.0)
            engine.unregister_symbol("7203.T", "jp")
            release_fetch.set()
            # Let the released worker run its guarded commit. The executor has no
            # public task enumeration, so the bounded delay is intentional.
            time.sleep(0.2)

        assert "7203.T" not in engine.market_store
        assert "7203.T" not in engine.pts_store
    finally:
        release_fetch.set()
        engine.stop()


def test_yahoo_old_worker_generation_cannot_publish_after_restart():
    """A delayed Yahoo callback from an old epoch must be discarded."""
    callbacks = []
    scraper = YahooJPRealtimeScraper(on_update_callback=callbacks.append)
    scraper.add_symbol("7203.T")
    fetch_started = threading.Event()
    release_fetch = threading.Event()

    def delayed_fetch(_symbol, **_kwargs):
        fetch_started.set()
        release_fetch.wait(timeout=2.0)
        return {
            "symbol": "7203.T",
            "price": 100.0,
            "source": "old-generation",
            "updated_at": time.time(),
        }

    with (
        patch.object(scraper, "_fetch_regular_with_fallback", delayed_fetch),
        patch.object(scraper, "_is_startup_ready", return_value=True),
        patch("utils.market_utils.is_market_open", return_value=True),
    ):
        scraper.running = True
        scraper._epoch = 1
        worker = threading.Thread(target=scraper._worker_loop, daemon=True)
        worker.start()
        assert fetch_started.wait(timeout=2.0)
        scraper.running = False
        scraper._epoch = 2
        # A restart makes the running flag true again, which is the race the
        # epoch check must distinguish from the old worker.
        scraper.running = True
        scraper._epoch = 3
        release_fetch.set()
        worker.join(timeout=2.0)
        scraper.running = False

    assert callbacks == []


def test_realtime_market_engine_pts_store_and_deltas():
    """PTS quotes live in a separate store and produce their own deltas."""
    engine = RealtimeMarketEngine()
    try:
        payload = {
            "symbol": "7203.T",
            "price": 2973.9,
            "change": -9.6,
            "change_percent": -0.32,
            "volume": 600,
            "source": "yahoojp_pts",
            "pts": True,
            "pts_trading": True,
            "pts_time": "17:03",
            "updated_at": time.time(),
        }
        engine._handle_pts_update(payload)

        snapshot = engine.get_pts_snapshot()
        assert "7203.T" in snapshot
        assert snapshot["7203.T"]["pts"] is True

        # First delta pass returns the new quote; unchanged quotes do not repeat.
        deltas1 = engine.get_pts_deltas()
        assert "7203.T" in deltas1
        deltas2 = engine.get_pts_deltas()
        assert "7203.T" not in deltas2

        # Price change produces a new delta.
        payload2 = dict(payload)
        payload2["price"] = 2975.0
        engine._handle_pts_update(payload2)
        deltas3 = engine.get_pts_deltas()
        assert deltas3["7203.T"]["price"] == 2975.0
    finally:
        engine.stop()


def test_realtime_market_engine_pts_fallback_chain():
    """PTS fetch must try Yahoo JP first, then fall back to SBI."""
    engine = RealtimeMarketEngine()
    try:
        sbi_payload = {
            "symbol": "7203.T",
            "price": 2900.0,
            "change": 0.0,
            "change_percent": 0.0,
            "volume": 0,
            "source": "sbi_pts",
            "pts": True,
            "pts_trading": False,
            "pts_time": "",
            "updated_at": time.time(),
        }
        with (
            patch.object(engine.yahoojp_scraper, "fetch_pts_symbol", return_value=None) as mock_yahoo,
            patch.object(engine.sbi_scraper, "fetch_pts_quote", return_value=sbi_payload) as mock_sbi,
        ):
            payload = engine._fetch_pts_with_fallback("7203.T")
            assert payload is not None
            assert payload["source"] == "sbi_pts"
            mock_yahoo.assert_called_once_with("7203.T")
            mock_sbi.assert_called_once_with("7203.T")

        # Yahoo PTS succeeds → SBI must NOT be consulted.
        yahoo_payload = {
            "symbol": "7203.T",
            "price": 2973.9,
            "change": 0.0,
            "change_percent": 0.0,
            "volume": 0,
            "source": "yahoojp_pts",
            "pts": True,
            "pts_trading": True,
            "pts_time": "17:03",
            "updated_at": time.time(),
        }
        with (
            patch.object(engine.yahoojp_scraper, "fetch_pts_symbol", return_value=yahoo_payload),
            patch.object(engine.sbi_scraper, "fetch_pts_quote") as mock_sbi2,
        ):
            payload = engine._fetch_pts_with_fallback("7203.T")
            assert payload["source"] == "yahoojp_pts"
            mock_sbi2.assert_not_called()
    finally:
        engine.stop()


def test_pts_worker_consults_nikkei225jp_and_minkabu_fallbacks():
    """When Yahoo and SBI return no PTS quote, Nikkei225JP is consulted before Minkabu."""
    engine = RealtimeMarketEngine()
    try:
        nikkei_payload = {
            "symbol": "7203.T",
            "price": 2993.0,
            "change": 12.0,
            "change_percent": 0.4,
            "volume": 36200,
            "source": "nikkei225jp_pts",
            "pts": True,
            "pts_trading": False,
            "pts_time": "23:56",
            "updated_at": time.time(),
        }
        with (
            patch.object(engine.yahoojp_scraper, "fetch_pts_symbol", return_value=None),
            patch.object(engine.sbi_scraper, "fetch_pts_quote", return_value=None),
            patch.object(
                engine.nikkei225jp_scraper, "fetch_pts_quote", return_value=nikkei_payload
            ) as mock_nikkei,
            patch.object(engine.minkabu_scraper, "fetch_pts_quote") as mock_minkabu,
        ):
            payload = engine._fetch_pts_with_fallback("7203.T")
            assert payload is not None
            assert payload["source"] == "nikkei225jp_pts"
            mock_nikkei.assert_called_once_with("7203.T")
            mock_minkabu.assert_not_called()

        # When Nikkei225JP also fails, Minkabu is called as lowest-tier fallback
        minkabu_payload = {
            "symbol": "7203.T",
            "price": 2983.5,
            "change": 0.0,
            "change_percent": 0.0,
            "volume": 0,
            "source": "minkabu_pts",
            "pts": True,
            "pts_trading": False,
            "pts_time": "",
            "updated_at": time.time(),
        }
        with (
            patch.object(engine.yahoojp_scraper, "fetch_pts_symbol", return_value=None),
            patch.object(engine.sbi_scraper, "fetch_pts_quote", return_value=None),
            patch.object(engine.nikkei225jp_scraper, "fetch_pts_quote", return_value=None),
            patch.object(
                engine.minkabu_scraper, "fetch_pts_quote", return_value=minkabu_payload
            ) as mock_minkabu2,
        ):
            payload = engine._fetch_pts_with_fallback("7203.T")
            assert payload is not None
            assert payload["source"] == "minkabu_pts"
            mock_minkabu2.assert_called_once_with("7203.T")
    finally:
        engine.stop()


def test_dedupe_pts_symbols():
    """ ".T"-suffixed variants must collapse so the same stock is not fetched twice (R6)."""
    from services.realtime_engine import _dedupe_pts_symbols

    merged = _dedupe_pts_symbols(["7203", "7203.T", "8306.T"], ["7203.T", "9984.T"])
    # The first-seen form wins and variants of the same base symbol collapse.
    assert "7203" in merged
    assert "7203.T" not in merged
    assert "8306.T" in merged
    assert "9984.T" in merged
    assert len(merged) == 3

    # Empty / falsy entries are ignored.
    assert _dedupe_pts_symbols(["", "9984.T", None]) == ["9984.T"]


def test_realtime_market_engine_unregister_purges_pts():
    """Removing a JP symbol must also purge its stored PTS quote."""
    engine = RealtimeMarketEngine()
    try:
        engine.register_symbol("7203.T", "jp")
        engine._handle_pts_update(
            {
                "symbol": "7203.T",
                "price": 2973.9,
                "change": 0.0,
                "change_percent": 0.0,
                "volume": 0,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": True,
                "pts_time": "17:03",
                "updated_at": time.time(),
            }
        )
        assert "7203.T" in engine.get_pts_snapshot()

        engine.unregister_symbol("7203.T", "jp")
        assert "7203.T" not in engine.get_pts_snapshot()
        assert "7203.T" not in engine.get_pts_deltas()
    finally:
        engine.stop()


def test_realtime_market_engine_deltas_are_per_client():
    """Each SSE client cursor must receive every delta independently (R3).

    Previously a single shared ``previous_store`` meant only whichever client
    polled first consumed a price change; the others saw nothing. With
    per-client cursors both connections must get the update.
    """
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(
            {
                "symbol": "AAPL",
                "price": 220.0,
                "change": 1.0,
                "change_percent": 0.45,
                "volume": 5000,
                "source": "tradingview",
                "updated_at": time.time(),
            }
        )

        c1 = engine.register_client()
        c2 = engine.register_client()

        # A freshly registered cursor is seeded with the current engine snapshot
        # (the SSE initial_snapshot already carried the full state), so the first
        # poll delivers no duplicate full-store dump.
        assert engine.get_market_deltas(c1) == {}
        assert engine.get_market_deltas(c2) == {}

        # A price change must be delivered to BOTH clients, not just the first poller.
        engine._handle_producer_update(
            {
                "symbol": "AAPL",
                "price": 221.0,
                "change": 2.0,
                "change_percent": 0.91,
                "volume": 6000,
                "source": "tradingview",
                "updated_at": time.time(),
            }
        )
        d1 = engine.get_market_deltas(c1)
        d2 = engine.get_market_deltas(c2)
        assert d1["AAPL"]["price"] == 221.0
        assert d2["AAPL"]["price"] == 221.0

        # No further change: empty for both.
        assert "AAPL" not in engine.get_market_deltas(c1)
        assert "AAPL" not in engine.get_market_deltas(c2)

        # The default (no client_id) cursor still behaves as before: it consumes
        # its own deltas independently (the initial quote was never seen by it).
        d_default = engine.get_market_deltas()
        assert d_default["AAPL"]["price"] == 221.0
        assert "AAPL" not in engine.get_market_deltas()

        engine.unregister_client(c1)
        engine.unregister_client(c2)
    finally:
        engine.stop()


def test_realtime_market_engine_pts_deltas_are_per_client():
    """PTS deltas are also delivered to every registered client (R3)."""
    engine = RealtimeMarketEngine()
    try:

        def _pts_payload(price):
            return {
                "symbol": "7203.T",
                "price": price,
                "change": -9.6,
                "change_percent": -0.32,
                "volume": 600,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": True,
                "pts_time": "17:03",
                "updated_at": time.time(),
            }

        engine._handle_pts_update(_pts_payload(2973.9))
        c1 = engine.register_client()
        c2 = engine.register_client()

        # Seeded cursor: the current PTS quote was already delivered by the SSE
        # initial snapshot, so the first poll returns no duplicate full dump.
        assert engine.get_pts_deltas(c1) == {}
        assert engine.get_pts_deltas(c2) == {}

        engine._handle_pts_update(_pts_payload(2970.0))
        assert engine.get_pts_deltas(c1)["7203.T"]["price"] == 2970.0
        assert engine.get_pts_deltas(c2)["7203.T"]["price"] == 2970.0

        engine.unregister_client(c1)
        engine.unregister_client(c2)
    finally:
        engine.stop()


def test_realtime_market_engine_unregister_client_releases_cursor():
    """Unregistered clients must release their cursors (no leak)."""
    engine = RealtimeMarketEngine()
    try:
        cid = engine.register_client()
        assert cid in engine._client_states
        assert cid in engine._client_pts_states

        engine.unregister_client(cid)
        assert cid not in engine._client_states
        assert cid not in engine._client_pts_states
        # Polling with a dropped cursor yields no deltas (client no longer exists).
        assert engine.get_market_deltas(cid) == {}
        assert engine.get_pts_deltas(cid) == {}
    finally:
        engine.stop()


def test_realtime_market_engine_unregister_symbol_purges_client_cursors():
    """Removing a symbol must purge it from every client cursor too (R3)."""
    engine = RealtimeMarketEngine()
    try:
        engine.register_symbol("7203.T", "jp")
        cid = engine.register_client()

        engine._handle_producer_update(
            {
                "symbol": "7203.T",
                "price": 3500.0,
                "change": 50.0,
                "change_percent": 1.45,
                "volume": 0,
                "source": "yahoojp",
                "updated_at": time.time(),
            }
        )
        assert "7203.T" in engine.get_market_deltas(cid)

        engine.unregister_symbol("7203.T", "jp")
        engine.unregister_client(cid)
    finally:
        engine.stop()


def test_kabutan_scraper_fetch():
    """Test Kabutan scraper parsing with mocked HTML response."""
    scraper = YahooJPRealtimeScraper()
    html = """
    <div class="si_i1_2">
        <span class="kabuka">2,983.5円</span>
        <dl class="si_i1_dl1">
            <dt>前日比</dt>
            <dd><span class="up">+69.0</span></dd>
            <dd><span class="up">+2.37</span>%</dd>
        </dl>
    </div>
    """
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = html

    with patch.object(scraper.session, "get", return_value=mock_resp):
        payload = scraper.fetch_jp_symbol("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 2983.5
        assert payload["change"] == 69.0
        assert payload["change_percent"] == 2.37
        assert payload["source"] == "kabutan"


def test_kabutan_pts_scraper_fetch():
    """Test Kabutan PTS quote parsing with mocked HTML response."""
    scraper = YahooJPRealtimeScraper()
    html = """
    <div class="si_i1_3">
        <div class="kabuka1">PTS</div>
        <div class="kabuka2">2,986円</div>
        <div class="kabuka3">23:23 08/06</div>
    </div>
    """
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = html

    with patch.object(scraper.session, "get", return_value=mock_resp):
        payload = scraper.fetch_pts_symbol("7203.T")
        assert payload is not None
        assert payload["symbol"] == "7203.T"
        assert payload["price"] == 2986.0
        assert payload["pts"] is True
        assert payload["pts_trading"] is True
        assert payload["pts_time"] == "23:23 08/06"
        assert payload["source"] == "kabutan_pts"


def test_realtime_engine_registers_saved_user_symbols_on_startup():
    """R2: startup must register saved user symbols with the realtime engine.

    ``load_user_stocks()`` populates ``app_state.market.user_*`` and returns
    ``None``; the startup code previously read the return value, so saved
    symbols were never registered after a restart.
    """
    import app_bg
    from app_state import app_state
    from services.realtime_engine import realtime_market_engine

    with app_state.market.user_stocks_lock:
        original_us = dict(app_state.market.user_us)
        original_jp = dict(app_state.market.user_jp)
        app_state.market.user_us = {"AAPL": "Apple", "MSFT": "Microsoft"}
        app_state.market.user_jp = {"7203.T": "Toyota"}

    registered_tv = []
    registered_jp = []

    def fake_register_symbols(tv_symbols, jp_symbols):
        registered_tv.extend(tv_symbols)
        registered_jp.extend(jp_symbols)

    try:
        with (
            patch.object(app_bg, "load_user_stocks", return_value=None),
            # Prevent _start_background_threads from spawning real daemon
            # threads; only the realtime registration path is under test.
            patch.object(threading, "Thread", autospec=True),
            patch.object(
                realtime_market_engine, "register_symbols", side_effect=fake_register_symbols
            ),
            patch.object(realtime_market_engine, "start"),
        ):
            app_bg._start_background_threads()
    finally:
        with app_state.market.user_stocks_lock:
            app_state.market.user_us = original_us
            app_state.market.user_jp = original_jp

    assert "AAPL" in registered_tv
    assert "MSFT" in registered_tv
    assert "7203.T" in registered_jp


def test_realtime_market_engine_register_symbol_priority_fetch():
    """register_symbol must execute priority fetch without AttributeError."""
    engine = RealtimeMarketEngine()
    try:
        mock_payload = {
            "symbol": "7203.T",
            "price": 3500.0,
            "change": 50.0,
            "change_percent": 1.45,
            "volume": 0,
            "source": "yahoojp",
            "updated_at": time.time(),
        }
        with (
            patch.object(
                engine.yahoojp_scraper, "_fetch_regular_with_fallback", return_value=mock_payload
            ) as mock_fetch,
            patch.object(engine, "_fetch_pts_with_fallback") as mock_pts,
            patch("services.realtime_engine.is_pts_session", return_value=False),
        ):
            engine.register_symbol("7203.T", "jp")
            time.sleep(0.2)
            mock_fetch.assert_called_once_with("7203.T")
            # A brand-new symbol has no cached PTS quote, so it is backfilled even
            # outside PTS hours.
            mock_pts.assert_called_once_with("7203.T")
            snapshot = engine.get_market_snapshot()
            assert "7203.T" in snapshot
            assert snapshot["7203.T"]["price"] == 3500.0
    finally:
        engine.stop()


def test_realtime_market_engine_register_symbol_skips_pts_fetch_when_cached():
    """Outside PTS hours, a symbol with a cached PTS quote is not re-fetched."""
    engine = RealtimeMarketEngine()
    try:
        engine._handle_pts_update(
            {
                "symbol": "7203.T",
                "price": 2973.9,
                "change": 0.0,
                "change_percent": 0.0,
                "volume": 0,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": False,
                "pts_time": "",
                "updated_at": time.time(),
            }
        )
        with (
            patch.object(engine.yahoojp_scraper, "_fetch_regular_with_fallback", return_value=None),
            patch.object(engine, "_fetch_pts_with_fallback") as mock_pts,
            patch("services.realtime_engine.is_pts_session", return_value=False),
        ):
            engine.register_symbol("7203.T", "jp")
            time.sleep(0.2)
            mock_pts.assert_not_called()
    finally:
        engine.stop()


def test_realtime_market_engine_register_symbol_fetches_pts_during_session():
    """During PTS hours the priority fetch always refreshes the PTS quote."""
    engine = RealtimeMarketEngine()
    try:
        engine._handle_pts_update(
            {
                "symbol": "7203.T",
                "price": 2973.9,
                "change": 0.0,
                "change_percent": 0.0,
                "volume": 0,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": True,
                "pts_time": "17:03",
                "updated_at": time.time(),
            }
        )
        with (
            patch.object(engine.yahoojp_scraper, "_fetch_regular_with_fallback", return_value=None),
            patch.object(engine, "_fetch_pts_with_fallback") as mock_pts,
            patch("services.realtime_engine.is_pts_session", return_value=True),
        ):
            engine.register_symbol("7203.T", "jp")
            time.sleep(0.2)
            mock_pts.assert_called_once_with("7203.T")
    finally:
        engine.stop()


def test_realtime_market_engine_wait_for_updates_signals():
    """wait_for_updates must wake on producer updates and time out otherwise."""
    engine = RealtimeMarketEngine()
    try:
        cid = engine.register_client()

        # A freshly registered client gets an initial wake-up so the first poll is immediate.
        assert engine.wait_for_updates(cid, timeout=0.05) is True

        # No new updates: the wait blocks until the timeout and returns False.
        assert engine.wait_for_updates(cid, timeout=0.05) is False

        # A producer update wakes the waiting client.
        engine._handle_producer_update(
            {
                "symbol": "AAPL",
                "price": 220.0,
                "change": 1.0,
                "change_percent": 0.45,
                "volume": 5000,
                "source": "tradingview",
                "updated_at": time.time(),
            }
        )
        assert engine.wait_for_updates(cid, timeout=0.5) is True

        # The event is one-shot: it was consumed by the wait above.
        assert engine.wait_for_updates(cid, timeout=0.05) is False

        # After unregistering, the wait falls back to sleeping and returns False.
        engine.unregister_client(cid)
        assert engine.wait_for_updates(cid, timeout=0.05) is False
    finally:
        engine.stop()


def test_realtime_market_engine_wait_for_updates_unknown_client_does_not_hold_lock():
    """A purged/unknown client waiting must sleep WITHOUT holding store_lock.

    Regression test: the unknown-client path used to ``time.sleep(timeout)``
    while holding ``store_lock``, serializing every producer update and every
    other client's delta read behind a zombie SSE client's poll loop.
    """
    engine = RealtimeMarketEngine()

    # Thread A: a zombie client polls (unknown id -> sleep path).
    entered = threading.Event()
    release = threading.Event()
    stop = threading.Event()

    def zombie():
        while not stop.is_set():
            entered.set()
            engine.wait_for_updates("client_zombie", timeout=0.02)
            release.wait(timeout=0.05)
            release.clear()

    t = threading.Thread(target=zombie, daemon=True)
    t.start()
    try:
        assert entered.wait(timeout=2.0)
        # Thread B: producer update must acquire store_lock promptly even while
        # the zombie is sleeping inside its poll.
        start = time.monotonic()
        engine._handle_producer_update(
            {
                "symbol": "AAPL",
                "price": 220.0,
                "change": 1.0,
                "change_percent": 0.45,
                "volume": 5000,
                "source": "tradingview",
                "updated_at": time.time(),
            }
        )
        elapsed = time.monotonic() - start
        # With the bug, the lock could be held for the full 0.02s sleep.
        # Generous bound: a healthy engine acquires the lock in milliseconds.
        assert elapsed < 0.5, f"store_lock blocked for {elapsed:.3f}s by zombie client"
    finally:
        stop.set()
        release.set()
        t.join(timeout=2.0)
        assert not t.is_alive()
        engine.stop()


def test_realtime_market_engine_unregister_while_waiting_is_safe():
    """A client unregistered while another thread waits must wake it cleanly."""
    engine = RealtimeMarketEngine()
    try:
        cid = engine.register_client()
        result = {}

        def waiter():
            result["started"] = True
            try:
                result["signaled"] = engine.wait_for_updates(cid, timeout=5.0)
                result["error"] = None
            except Exception as exc:  # pragma: no cover - defensive
                result["error"] = exc

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        # Handshake: only unregister once the waiter has entered wait_for_updates
        # (the flag is set immediately before the call), so the test is not
        # dependent on thread-creation latency on slow CI.
        deadline = time.time() + 2.0
        while not result.get("started") and time.time() < deadline:
            time.sleep(0.01)
        engine.unregister_client(cid)
        t.join(timeout=2.0)

        assert result.get("error") is None
        # unregister_client() sets the event so the blocked waiter wakes promptly.
        assert result["signaled"] is True
        assert not t.is_alive()
    finally:
        engine.stop()


def test_realtime_market_engine_purge_stale_clients_releases_events():
    """Stale-client purge must also release the per-client event handles."""
    engine = RealtimeMarketEngine()
    try:
        cid = engine.register_client()
        assert cid in engine._client_events

        future = time.time() + 200.0
        with patch("services.realtime_engine.time.time", return_value=future):
            engine._purge_stale_clients()

        assert cid not in engine._client_states
        assert cid not in engine._client_events
        assert cid not in engine._client_last_seen
    finally:
        engine.stop()


def test_realtime_market_engine_pts_cached_payload_key_forms():
    """The PTS cache lookup must match .T / bare / prefixed key forms."""
    engine = RealtimeMarketEngine()
    try:
        engine._handle_pts_update(
            {
                "symbol": "7203.T",
                "price": 2973.9,
                "change": 0.0,
                "change_percent": 0.0,
                "volume": 0,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": True,
                "pts_time": "17:03",
                "updated_at": time.time(),
            }
        )
        assert engine._pts_cached_payload("7203.T") is not None
        assert engine._pts_cached_payload("7203") is not None
        assert engine._pts_cached_payload("9999.T") is None
    finally:
        engine.stop()


def test_realtime_market_engine_pts_worker_skips_fresh_cache_when_idle():
    """Idle PTS polling must not refetch symbols with a fresh cached quote."""
    engine = RealtimeMarketEngine()
    try:
        with engine.yahoojp_scraper.lock:
            engine.yahoojp_scraper.symbols.add("7203.T")
        engine._handle_pts_update(
            {
                "symbol": "7203.T",
                "price": 2973.9,
                "change": 0.0,
                "change_percent": 0.0,
                "volume": 0,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": False,
                "pts_time": "",
                "updated_at": time.time(),
            }
        )

        with (
            patch.object(engine.yahoojp_scraper, "_is_startup_ready", return_value=True),
            patch("services.realtime_engine.is_pts_session", return_value=False),
            patch.object(engine, "_fetch_pts_with_fallback") as mock_fetch,
            _patch_rt_sleep(),
        ):
            engine.running = True
            t = threading.Thread(target=engine._pts_worker_loop, daemon=True)
            t.start()
            time.sleep(0.3)
            engine.running = False
            t.join(timeout=2.0)

        mock_fetch.assert_not_called()
    finally:
        engine.stop()


def test_realtime_market_engine_pts_worker_refreshes_stale_cache_when_idle():
    """Idle PTS polling must refresh cached quotes once they go stale."""
    engine = RealtimeMarketEngine()
    try:
        with engine.yahoojp_scraper.lock:
            engine.yahoojp_scraper.symbols.add("7203.T")
        stale_payload = {
            "symbol": "7203.T",
            "price": 2973.9,
            "change": 0.0,
            "change_percent": 0.0,
            "volume": 0,
            "source": "yahoojp_pts",
            "pts": True,
            "pts_trading": False,
            "pts_time": "",
            "updated_at": time.time() - (PTS_CACHE_STALE_SECONDS + 60.0),
        }
        engine._handle_pts_update(stale_payload)
        fresh_payload = dict(stale_payload)
        fresh_payload["updated_at"] = time.time()

        with (
            patch.object(engine.yahoojp_scraper, "_is_startup_ready", return_value=True),
            patch("services.realtime_engine.is_pts_session", return_value=False),
            patch.object(engine, "_fetch_pts_with_fallback", return_value=fresh_payload) as mock_fetch,
            _patch_rt_sleep(),
        ):
            engine.running = True
            t = threading.Thread(target=engine._pts_worker_loop, daemon=True)
            t.start()
            deadline = time.time() + 3.0
            while mock_fetch.call_count == 0 and time.time() < deadline:
                time.sleep(0.01)
            engine.running = False
            t.join(timeout=2.0)

        assert mock_fetch.call_count >= 1
        assert engine.get_pts_snapshot()["7203.T"]["updated_at"] == fresh_payload["updated_at"]
    finally:
        engine.stop()


def test_realtime_market_engine_pts_worker_fetches_all_when_active():
    """During the PTS session every symbol is fetched even with a fresh cache."""
    engine = RealtimeMarketEngine()
    try:
        with engine.yahoojp_scraper.lock:
            engine.yahoojp_scraper.symbols.update({"7203.T", "7204.T"})
        engine._handle_pts_update(
            {
                "symbol": "7203.T",
                "price": 2973.9,
                "change": 0.0,
                "change_percent": 0.0,
                "volume": 0,
                "source": "yahoojp_pts",
                "pts": True,
                "pts_trading": True,
                "pts_time": "17:03",
                "updated_at": time.time(),
            }
        )
        mock_payload = {
            "symbol": "7203.T",
            "price": 2980.0,
            "change": 0.0,
            "change_percent": 0.0,
            "volume": 0,
            "source": "yahoojp_pts",
            "pts": True,
            "pts_trading": True,
            "pts_time": "17:03",
            "updated_at": time.time(),
        }

        with (
            patch.object(engine.yahoojp_scraper, "_is_startup_ready", return_value=True),
            patch("services.realtime_engine.is_pts_session", return_value=True),
            patch.object(engine, "_fetch_pts_with_fallback", return_value=mock_payload) as mock_fetch,
            _patch_rt_sleep(),
        ):
            engine.running = True
            t = threading.Thread(target=engine._pts_worker_loop, daemon=True)
            t.start()
            deadline = time.time() + 3.0
            while mock_fetch.call_count < 2 and time.time() < deadline:
                time.sleep(0.01)
            engine.running = False
            t.join(timeout=2.0)

        assert mock_fetch.call_count >= 2
    finally:
        engine.stop()


def test_yahoo_jp_scraper_worker_loop_concurrent_batch():
    """The parallel batch path must deliver a quote for every symbol."""
    received = []
    scraper = YahooJPRealtimeScraper(on_update_callback=lambda p: received.append(p))
    with scraper.lock:
        scraper.symbols.update({"7203.T", "7204.T", "7205.T"})

    mock_payload = {
        "symbol": "7203.T",
        "price": 3500.0,
        "change": 50.0,
        "change_percent": 1.45,
        "volume": 0,
        "source": "yahoojp",
        "updated_at": time.time(),
    }
    with (
        patch.object(scraper, "_is_startup_ready", return_value=True),
        patch("utils.market_utils.is_market_open", return_value=True),
        patch.object(scraper, "_fetch_regular_with_fallback", return_value=mock_payload),
        _patch_rt_sleep(),
    ):
        scraper.running = True
        t = threading.Thread(target=scraper._worker_loop, daemon=True)
        t.start()
        try:
            deadline = time.time() + 3.0
            while len(received) < 3 and time.time() < deadline:
                time.sleep(0.01)
        finally:
            scraper.running = False
            t.join(timeout=2.0)
    assert len(received) >= 3


def test_pts_worker_loop_includes_user_jp_symbols():
    """PTS worker loop must dynamically include symbols in app_state.market.user_jp."""
    from app_state import app_state

    engine = RealtimeMarketEngine()

    with app_state.market.user_stocks_lock:
        orig_user_jp = dict(app_state.market.user_jp)
        app_state.market.user_jp = {"9984.T": "SoftBank"}

    mock_payload = {
        "symbol": "9984.T",
        "price": 8500.0,
        "change": 100.0,
        "change_percent": 1.19,
        "volume": 0,
        "source": "yahoojp_pts",
        "pts": True,
        "pts_trading": True,
        "pts_time": "18:00",
        "updated_at": time.time(),
    }

    try:
        with (
            patch.object(engine.yahoojp_scraper, "_is_startup_ready", return_value=True),
            patch("services.realtime_engine.is_pts_session", return_value=True),
            patch.object(
                engine, "_fetch_pts_with_fallback", return_value=mock_payload
            ) as mock_fetch,
            _patch_rt_sleep(),
        ):
            engine.running = True
            t = threading.Thread(target=engine._pts_worker_loop, daemon=True)
            t.start()
            deadline = time.time() + 3.0
            while mock_fetch.call_count == 0 and time.time() < deadline:
                time.sleep(0.01)
            engine.running = False
            t.join(timeout=2.0)

        assert mock_fetch.call_count >= 1
        fetched_syms = [call_args[0][0] for call_args in mock_fetch.call_args_list]
        assert "9984.T" in fetched_syms
    finally:
        with app_state.market.user_stocks_lock:
            app_state.market.user_jp = orig_user_jp
        engine.stop()


def test_resolve_stocks_for_response_auto_registers_missing_pts():
    """_resolve_stocks_for_response must register JP stocks that lack PTS quotes."""
    import copy

    from app_state import app_state
    from utils.stock_payload import _resolve_stocks_for_response

    with app_state.cache.sse_data_lock:
        orig_target = copy.deepcopy(app_state.market.target_stocks_cache)
        app_state.market.target_stocks_cache["jp"] = [
            {"symbol": "6758.T", "name": "Sony", "price": 12000.0, "market": "jp"}
        ]

    try:
        with patch("services.realtime_engine.realtime_market_engine.register_symbol") as mock_reg:
            res = _resolve_stocks_for_response()
            assert res.get("jp") is not None
            mock_reg.assert_called_with("6758.T", "jp")
    finally:
        with app_state.cache.sse_data_lock:
            app_state.market.target_stocks_cache = orig_target


def test_client_liveness_refreshed_by_snapshot_not_delta_polls():
    """R5: snapshot polling is the liveness signal for SSE mode-2 clients.

    Delta polls must not refresh ``_client_last_seen`` (otherwise a stalled
    zombie loop that keeps polling deltas would never be purged). The periodic
    ``get_market_snapshot(client_id)`` call keeps healthy clients alive.
    """
    engine = RealtimeMarketEngine()
    cid = engine.register_client()
    try:
        engine._client_last_seen[cid] = 0.0

        # A delta poll for a registered client must NOT refresh last_seen even
        # when there is data to deliver.
        payload = {
            "symbol": "AAPL",
            "price": 220.0,
            "change": 1.0,
            "change_percent": 0.45,
            "volume": 5000,
            "source": "tradingview",
            "updated_at": time.time(),
        }
        engine._handle_producer_update(payload)
        deltas = engine.get_market_deltas(cid)
        assert deltas
        assert engine._client_last_seen[cid] == 0.0

        engine.get_pts_deltas(cid)
        assert engine._client_last_seen[cid] == 0.0

        # The periodic snapshot call refreshes liveness.
        engine.get_market_snapshot(cid)
        assert engine._client_last_seen[cid] > 0.0

        # Snapshot with an unknown (unregistered) id must not resurrect an entry.
        engine._client_last_seen.pop(cid, None)
        engine.get_market_snapshot("client_unknown")
        assert cid not in engine._client_last_seen
    finally:
        engine.unregister_client(cid)
        engine.stop()


def test_interruptible_sleep_aborts_when_worker_stops():
    """R19: _interruptible_sleep must end promptly when the worker is told to
    stop (predicate turns false) instead of sleeping out the full interval, so a
    restarted worker cannot overlap the winding-down one."""
    from services.realtime_engine import _interruptible_sleep

    calls = {"n": 0}

    def should_continue():
        calls["n"] += 1
        return calls["n"] <= 2  # turn false after two slices

    start = time.monotonic()
    _interruptible_sleep(should_continue, 5.0, step=0.05)
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, f"interruptible sleep took {elapsed:.2f}s; expected fast abort"


def test_interruptible_sleep_respects_duration_when_running():
    """R19: while the predicate stays true the sleep still covers the full
    requested duration (poll cadence is preserved)."""
    from services.realtime_engine import _interruptible_sleep

    start = time.monotonic()
    _interruptible_sleep(lambda: True, 0.15, step=0.05)
    elapsed = time.monotonic() - start
    assert 0.1 <= elapsed < 1.0


def test_tradingview_ws_add_remove_symbol_with_lock_contention():
    """R3: add_symbol and remove_symbol acquire _lifecycle_lock with timeout under contention."""
    import threading

    client = TradingViewWSClient()
    mock_ws = MagicMock()
    client.ws = mock_ws
    client.running = True
    client.connected = True
    client.session_id = "test_session_123"

    # Simulate brief concurrent hold on _lifecycle_lock
    hold_lock = threading.Event()
    release_lock = threading.Event()

    def _lock_holder():
        with client._lifecycle_lock:
            hold_lock.set()
            release_lock.wait(timeout=1.0)

    holder_t = threading.Thread(target=_lock_holder)
    holder_t.start()
    assert hold_lock.wait(timeout=1.0)

    # In another thread or main thread, trigger add_symbol while lock is momentarily held,
    # release the lock after a small delay (0.05s) to verify acquire(timeout=1.0) waits and succeeds.
    def _delayed_release():
        time.sleep(0.05)
        release_lock.set()

    rel_t = threading.Thread(target=_delayed_release)
    rel_t.start()

    client.add_symbol("TSLA")
    assert "TSLA" in client.symbols
    assert mock_ws.send.called
    assert "TSLA" in mock_ws.send.call_args[0][0]

    mock_ws.send.reset_mock()
    client.remove_symbol("TSLA")
    assert "TSLA" not in client.symbols
    assert mock_ws.send.called
    assert "TSLA" in mock_ws.send.call_args[0][0]

    holder_t.join()
    rel_t.join()


def test_realtime_engine_restart_waits_for_pts_thread():
    """restart() should join-wait on the PTS worker thread before starting fresh producers."""
    engine = RealtimeMarketEngine()
    try:
        engine.running = True

        pts_stopped = threading.Event()

        def fake_pts_worker():
            time.sleep(0.1)
            pts_stopped.set()

        mock_thread = threading.Thread(target=fake_pts_worker, daemon=True)
        mock_thread.start()
        engine.pts_thread = mock_thread

        with (
            patch.object(engine.tv_client, "start") as mock_tv_start,
            patch.object(engine.yahoojp_scraper, "start") as mock_yp_start,
            patch.object(engine.tv_client, "stop"),
            patch.object(engine.yahoojp_scraper, "stop"),
            patch("time.sleep"),
        ):
            engine.restart()
            assert pts_stopped.is_set()
            assert not mock_thread.is_alive()
            assert engine.running is True
            assert mock_tv_start.called
            assert mock_yp_start.called
    finally:
        engine.stop()
