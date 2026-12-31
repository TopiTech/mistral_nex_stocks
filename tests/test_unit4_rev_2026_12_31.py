"""Regression tests for Unit 4 review fixes (REV-08, REV-13..REV-17, REV-19)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pandas as pd
import pytest
import requests

from services import ai_service, news_service, nikkei225jp_parser, stock_service
from services.realtime import scrapers as rt_scrapers
from utils.caching import CACHE_FETCHING


def _make_mistral_http_error(status: int, message: str):
    return ai_service.MistralError(
        message,
        httpx.Response(status, request=httpx.Request("POST", "https://api.mistral.ai/v1/chat")),
    )


def test_rev08_requests_and_curl_connection_errors_are_transient_and_not_negative_cached(
    monkeypatch,
):
    """REV-08: requests/curl_cffi ConnectionError must be transient and skip negative cache."""
    err_classes: list[type[BaseException]] = [requests.exceptions.ConnectionError]
    try:
        from curl_cffi.requests.exceptions import ConnectionError as CurlConnError

        err_classes.append(CurlConnError)
    except ImportError:
        pass

    for err_cls in err_classes:
        fake_ticker = MagicMock()
        fake_ticker.history.side_effect = err_cls("upstream reset")
        monkeypatch.setattr(
            stock_service, "safe_get_ticker", lambda sym, _t=fake_ticker: _t
        )
        monkeypatch.setattr(stock_service.app_state.market, "is_yf_rate_limited", lambda: False)
        monkeypatch.setattr(
            stock_service.app_state.market, "is_circuit_open", lambda *a, **kw: False
        )
        monkeypatch.setattr(
            stock_service.app_state.market, "enter_circuit_call", lambda *a, **kw: (True, False, "")
        )
        monkeypatch.setattr(
            stock_service.app_state.market, "report_circuit_result", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            stock_service,
            "_history_attempt_with_retry",
            lambda *a, _err=err_cls, **kw: (_ for _ in ()).throw(_err("upstream reset")),
        )
        res = stock_service.fetch_history_sync_impl("AAPL", "us", "3mo", "1d")
        assert isinstance(res, dict)
        assert res.get("transient") is True

        set_cache_spy = MagicMock()
        monkeypatch.setattr(stock_service, "_set_cached_value", set_cache_spy)
        monkeypatch.setattr(
            stock_service, "fetch_history_sync_impl", lambda *a, _r=res, **kw: _r
        )
        stock_service.fetch_history_async_task("AAPL", "us", "3mo", "1d", "cache-key-rev08")
        set_cache_spy.assert_not_called()
        monkeypatch.undo()


def test_rev13_is_structural_schema_error_filters_non_schema_400s():
    """REV-13: non-schema 400s must not trigger json_schema/json_object fallback retries."""
    assert (
        ai_service._is_structural_schema_error(
            _make_mistral_http_error(400, "reasoning_effort is not supported for this model")
        )
        is False
    )
    assert (
        ai_service._is_structural_schema_error(
            _make_mistral_http_error(400, "context_length_exceeded: prompt too long")
        )
        is False
    )
    assert (
        ai_service._is_structural_schema_error(
            _make_mistral_http_error(400, "invalid temperature parameter")
        )
        is False
    )
    assert (
        ai_service._is_structural_schema_error(
            _make_mistral_http_error(422, "invalid json_schema in response_format")
        )
        is True
    )
    assert (
        ai_service._is_structural_schema_error(
            _make_mistral_http_error(422, "schema invalid")
        )
        is True
    )


def test_rev14_news_service_updates_status_on_cache_fetching_and_none(monkeypatch):
    """REV-14: CACHE_FETCHING -> timeout, None -> error (never success with empty content)."""
    svc = news_service.NewsService()
    monkeypatch.setattr(
        news_service,
        "get_cached_context_with_negative_cache",
        lambda *a, **kw: "sample market context",
    )
    monkeypatch.setattr(
        news_service,
        "collect_market_trending_titles",
        lambda market, *a, **kw: [{"title": f"{market} trend", "source": "x"}],
    )

    with patch.object(news_service, "get_cached", return_value=CACHE_FETCHING):
        res_fetching = svc.get_synchronized_market_news(
            api_key="sk-test-12345", langsearch_api_key="", tavily_api_key=""
        )
    for sec in ("us", "jp", "trends"):
        assert res_fetching[sec]["status"] == "timeout"
        assert res_fetching["retrieve_status"][sec] == "timeout"

    with patch.object(news_service, "get_cached", return_value=None):
        res_none = svc.get_synchronized_market_news(
            api_key="sk-test-12345", langsearch_api_key="", tavily_api_key=""
        )
    for sec in ("us", "jp", "trends"):
        assert res_none[sec]["status"] == "error"
        assert res_none["retrieve_status"][sec] == "error"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HIGH", "high"),
        (" high ", "high"),
        ("Medium", "high"),
        (" NONE ", "none"),
        ("low", "none"),
    ],
)
def test_rev15_resolve_reasoning_effort_normalizes_case_and_whitespace(raw, expected):
    assert ai_service._resolve_reasoning_effort("mistral-small-2603", raw) == expected


def test_rev16_nikkei225jp_parser_skips_oversized_digit_codes():
    """REV-16: >4300-digit code strings must not raise ValueError or abort parsing."""
    huge = "9" * 5000
    ajax_payload = f'A[{huge}]="1_2_3"\nA[111]="38000_100_0.26"\n'
    ajax_cache: dict[int, list[str]] = {}
    nikkei225jp_parser.parse_ajax_index_js(ajax_payload, ajax_cache)
    assert 111 in ajax_cache
    assert ajax_cache[111][0] == "38000"

    ndy_payload = f"var NDY{huge}V=100,NDY{huge}Z=1;var NDY222V=500.5,NDY222Z=-2.5;"
    ndy_cache: dict[int, list[str]] = {}
    nikkei225jp_parser.parse_ndy_min_js(ndy_payload, ndy_cache)
    assert 222 in ndy_cache
    assert ndy_cache[222][0] == "500.5"


def test_rev17_fetch_history_filters_bad_candles_and_sorts_before_ma(monkeypatch):
    """REV-17: Close <= 0 and descending rows must not poison MA5/MA25 or cutoff trimming."""
    dates = pd.date_range("2026-01-01", periods=10, freq="D", tz="UTC")
    closes = [100.0, 100.0, 0.0, -1000.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    df_desc = pd.DataFrame(
        {
            "Open": closes,
            "High": closes,
            "Low": closes,
            "Close": closes,
            "Volume": [1000] * 10,
        },
        index=dates,
    ).iloc[::-1]

    fake_ticker = MagicMock()
    fake_ticker.history.return_value = df_desc
    monkeypatch.setattr(stock_service, "safe_get_ticker", lambda sym: fake_ticker)
    monkeypatch.setattr(
        stock_service,
        "_history_attempt_with_retry",
        lambda *a, **kw: (df_desc, "success"),
    )
    monkeypatch.setattr(stock_service.app_state.market, "is_yf_rate_limited", lambda: False)
    monkeypatch.setattr(
        stock_service.app_state.market, "is_circuit_open", lambda *a, **kw: False
    )
    monkeypatch.setattr(
        stock_service.app_state.market, "enter_circuit_call", lambda *a, **kw: (True, False, "")
    )
    monkeypatch.setattr(
        stock_service.app_state.market, "report_circuit_result", lambda *a, **kw: None
    )

    res = stock_service.fetch_history_sync_impl("AAPL", "us", "1mo", "1d")
    history = res["history"]
    assert len(history) == 8
    xs = [bar["x"] for bar in history]
    assert xs == sorted(xs), "candles must be sorted ascending"
    ma5_vals = [bar["ma5"] for bar in history if "ma5" in bar]
    assert ma5_vals and all(val == 100.0 for val in ma5_vals)


def test_rev19_yahoojp_regular_fallback_respects_aggregate_deadline(monkeypatch):
    """REV-19: _fetch_regular_with_fallback skips remaining hops after 12s budget."""
    scraper = rt_scrapers.YahooJPRealtimeScraper(symbols=[], on_update_callback=lambda payload: None)
    clock = {"now": 100.0}
    monkeypatch.setattr(rt_scrapers.time, "monotonic", lambda: clock["now"])

    calls: list[str] = []

    def slow_primary(sym):
        calls.append("primary")
        clock["now"] += 11.5

    class _FB:
        def __init__(self, name: str):
            self._SCRAPER_LABEL = name

        def fetch_quote(self, sym):
            calls.append(self._SCRAPER_LABEL)

    monkeypatch.setattr(scraper, "fetch_jp_symbol", slow_primary)
    monkeypatch.setattr(scraper, "_all_fallback_providers", lambda: [_FB("fb1"), _FB("fb2")])

    result = scraper._fetch_regular_with_fallback("7203.T", use_primary=True)
    assert result is None
    assert calls == ["primary"]
