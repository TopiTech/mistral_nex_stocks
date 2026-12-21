"""Regression tests for Unit 3 (REV-11..REV-14) fixes."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import trend_sources
from app_state import app_state
from services import ai_tools, stock_service
from services.realtime.engine import RealtimeMarketEngine
from services.stock.provider import YFinanceProvider


def test_rev11_provider_get_history_does_not_release_after_reporting_result():
    provider = YFinanceProvider()
    m_state = MagicMock()
    m_state.yfinance_short_cache.get.return_value = None
    m_state.is_yf_rate_limited.return_value = False
    m_state.enter_circuit_call.return_value = (True, True, "")  # probe_claimed=True

    sample_df = pd.DataFrame(
        {"Close": [100.0]}, index=pd.date_range("2026-12-18", periods=1, freq="D")
    )
    with (
        patch.object(provider, "_fetch_history_with_retry", return_value=(sample_df, "success")),
        patch.object(provider, "_get_market_state", return_value=m_state),
    ):
        result = provider._get_history_impl("AAPL", "1mo", "1d", use_retry=True)

    assert not result.empty
    m_state.report_circuit_result.assert_called_once()
    m_state.release_circuit_probe.assert_not_called()


def test_rev11_stock_service_history_does_not_release_after_reporting_result():
    sample_df = pd.DataFrame(
        {"Close": [100.0]}, index=pd.date_range("2026-12-18", periods=1, freq="D")
    )
    with (
        patch.object(app_state.market, "is_yf_rate_limited", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, True, "")),
        patch.object(app_state.market, "report_circuit_result") as report_mock,
        patch.object(app_state.market, "release_circuit_probe") as release_mock,
        patch.object(
            stock_service, "_history_attempt_with_retry", return_value=(sample_df, "success")
        ),
    ):
        result = stock_service._history_with_timeout("1mo", "1d", "AAPL", "us")

    assert not result.empty
    report_mock.assert_called_once()
    release_mock.assert_not_called()


def test_rev12_trend_validate_public_http_url_preserves_trailing_slash():
    validated = trend_sources._validate_public_http_url(
        "https://news.yahoo.com/rss/", check_dns=False
    )
    assert validated == "https://news.yahoo.com/rss/"
    assert trend_sources.normalize_url("https://news.yahoo.com/rss/") == "https://news.yahoo.com/rss"


def test_rev12_trend_redirect_canonical_trailing_slash_does_not_loop():
    requested_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str], body: bytes = b"ok"):
            self.status_code = status_code
            self.headers = headers
            self._body = body

        def close(self) -> None:
            pass

    def _fake_get(url: str, **_kwargs):
        requested_urls.append(url)
        if url == "https://example.com/rss":
            return _FakeResp(301, {"Location": "https://example.com/rss/"})
        if url == "https://example.com/rss/":
            return _FakeResp(200, {"Content-Type": "application/xml"})
        if url == "https://example.com/dir/":
            return _FakeResp(302, {"Location": "feed.xml"})
        if url == "https://example.com/dir/feed.xml":
            return _FakeResp(200, {"Content-Type": "application/xml"})
        raise AssertionError(f"unexpected URL {url}")

    fake_session = MagicMock()
    fake_session.get.side_effect = _fake_get
    with patch.object(trend_sources, "_get_trend_session", return_value=fake_session):
        resp1 = trend_sources._trend_get_with_safe_redirects(
            "https://example.com/rss", headers={}
        )
        assert resp1.status_code == 200
        resp2 = trend_sources._trend_get_with_safe_redirects(
            "https://example.com/dir/", headers={}
        )
        assert resp2.status_code == 200

    assert requested_urls == [
        "https://example.com/rss",
        "https://example.com/rss/",
        "https://example.com/dir/",
        "https://example.com/dir/feed.xml",
    ]


def test_rev13_execute_mistral_tool_call_sanitizes_tool_name_in_logs(caplog):
    with caplog.at_level(logging.INFO, logger=ai_tools.logger.name):
        res = ai_tools.execute_mistral_tool_call("bad_tool\r\nFAKE\x1b[31m", {})
    assert "error" in res
    combined = "\n".join(record.getMessage() for record in caplog.records)
    assert "\r" not in combined
    assert "\n" not in combined
    assert "\x1b" not in combined


@pytest.mark.parametrize("price", [1e307])
def test_rev14_realtime_engine_guards_nonfinite_derived_change_pct(price: float):
    engine = RealtimeMarketEngine()
    engine.register_symbol("TEST", "us")
    with patch("services.realtime.engine._get_yfinance_previous_close", return_value=0.01):
        engine._handle_producer_update({"symbol": "TEST", "price": price, "source": "test"})
        engine._handle_pts_update({"symbol": "TEST", "price": price})
    snap = engine.get_market_snapshot()
    if "TEST" in snap:
        assert "change_percent" not in snap["TEST"] or (
            isinstance(snap["TEST"]["change_percent"], (int, float))
            and abs(snap["TEST"]["change_percent"]) < float("inf")
        )
