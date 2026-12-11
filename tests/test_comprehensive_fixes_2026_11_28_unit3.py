"""Unit 3 comprehensive review fixes regression tests (2026-11-28)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def test_stock_service_allows_raw_cache_and_fallback_during_yf_rate_limit() -> None:
    from app_state import app_state
    from services import stock_service

    # 1) Raw DataFrame in yfinance_short_cache is served during rate-limit cooldown
    df = pd.DataFrame(
        {
            "Open": [100.0, 102.0],
            "High": [103.0, 105.0],
            "Low": [99.0, 101.0],
            "Close": [102.0, 104.0],
            "Volume": [1000, 1200],
        },
        index=pd.to_datetime(["2026-11-26", "2026-11-27"], utc=True),
    )
    raw_key = stock_service._history_short_cache_key("AAPL", "1d", "5m")
    with app_state.yfinance_short_cache_lock:
        app_state.yfinance_short_cache.clear()
        app_state.yfinance_short_cache[raw_key] = df

    try:
        with (
            patch.object(stock_service, "safe_get_ticker", return_value=None),
            patch.object(app_state.market, "is_negative_cached_symbol", return_value=False),
            patch.object(app_state.market, "is_yf_rate_limited", return_value=True),
            patch.object(app_state.market, "is_circuit_open", return_value=False),
        ):
            res = stock_service.fetch_history_sync_impl("AAPL", "us", "1d", "5m")
        assert "error" not in res
        assert res["symbol"] == "AAPL"
        assert len(res["history"]) == 2
        assert res["history"][-1]["c"] == 104.0
    finally:
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache.clear()

    # 2) Cache miss during rate limit falls through to fallback_provider.get_latest_quote for 1d
    with (
        patch.object(stock_service, "safe_get_ticker", return_value=None),
        patch.object(app_state.market, "is_negative_cached_symbol", return_value=False),
        patch.object(app_state.market, "is_yf_rate_limited", return_value=True),
        patch.object(
            app_state.fallback_provider,
            "get_latest_quote",
            return_value={
                "regularMarketPrice": 150.25,
                "regularMarketOpen": 149.0,
                "regularMarketDayHigh": 151.0,
                "regularMarketDayLow": 148.5,
                "regularMarketVolume": 5000,
            },
        ),
    ):
        res_fb = stock_service.fetch_history_sync_impl("MSFT", "us", "1d", "auto")
    assert "error" not in res_fb
    assert res_fb["symbol"] == "MSFT"
    assert res_fb["history"][-1]["c"] == 150.25


def test_stock_provider_imports_survive_missing_yfinance_exceptions() -> None:
    # C-01 (2026-12-11): this check previously popped services.stock.errors
    # and services.stock_provider out of sys.modules and re-imported them
    # under a fake yfinance.exceptions, then restored the old module
    # objects. The re-imported facade kept referencing freshly created
    # submodule objects, so after the test sys.modules["services.stock_provider"]
    # (restored) and the facade resolved through services.stock._shim()
    # (left behind by the re-import) were different module objects. Writes
    # to _TICKER_CACHE_MAX through one identity were invisible to the other
    # (test_get_ticker_cache_is_bounded failed) and services.stock.errors
    # was left absent from sys.modules (reload() raised ImportError).
    # Run the missing-exceptions import in a child process instead: the
    # parent's module identities stay untouched and nothing is left behind.
    child_code = textwrap.dedent(
        """
        import builtins
        import sys
        import types

        # Import yfinance fully first so yfinance's own modules keep the real
        # yfinance.exceptions; then simulate an older build in which the
        # three provider-facing exception classes are absent by presenting
        # an attribute-free stand-in only to the modules under test.
        import yfinance  # noqa: F401

        real_exc_mod = sys.modules["yfinance.exceptions"]
        fake_exc_mod = types.ModuleType("yfinance.exceptions")
        for _name in dir(real_exc_mod):
            if _name not in ("YFRateLimitError", "YFPricesMissingError", "YFTickerMissingError"):
                setattr(fake_exc_mod, _name, getattr(real_exc_mod, _name))
        sys.modules["yfinance.exceptions"] = fake_exc_mod

        import services.stock.errors as errors_mod
        import services.stock_provider as provider_mod

        assert provider_mod.YFPricesMissingError is errors_mod.YFPricesMissingError
        assert provider_mod.YFTickerMissingError is errors_mod.YFTickerMissingError
        assert provider_mod.YFRateLimitError is errors_mod.YFRateLimitError
        assert errors_mod._is_yfinance_rate_limit_error(
            RuntimeError("429 Too Many Requests")
        )
        print("OK")
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env.setdefault("MNS_SKIP_BOOTSTRAP", "1")
    result = subprocess.run(
        [sys.executable, "-c", child_code],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def test_fallback_provider_yahoo_block_marks_session_manager_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import session_manager as sm
    from app_state import app_state
    from services.fallback_provider import _mark_yahoo_block

    mark_calls: list[str] = []
    monkeypatch.setattr(
        sm.yf_session_manager,
        "mark_rate_limited",
        lambda *_a, **_kw: mark_calls.append("rate_limited"),
    )
    with app_state.market.scraper_block_lock:
        app_state.market.scraper_block_until = 0.0
        app_state.market.scraper_block_streak = 0
    with app_state.market.yfinance_lock:
        app_state.market.yfinance_rate_limit_until = 0.0
        app_state.market.yfinance_429_streak = 0

    resp = SimpleNamespace(headers={"Retry-After": "12"})
    _mark_yahoo_block(429, "Too Many Requests", is_yahoo_host=True, response=resp)
    assert len(mark_calls) == 1

    with app_state.market.scraper_block_lock:
        app_state.market.scraper_block_until = 0.0
        app_state.market.scraper_block_streak = 0
    with app_state.market.yfinance_lock:
        app_state.market.yfinance_rate_limit_until = 0.0
        app_state.market.yfinance_429_streak = 0


def test_realtime_scrapers_forward_response_for_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.realtime import scrapers

    recorded_responses: list[object] = []

    def _capture_block(*_args, **kwargs):
        recorded_responses.append(kwargs.get("response"))

    monkeypatch.setattr(scrapers, "_mark_scraper_blocked_from_status", _capture_block)
    monkeypatch.setattr(scrapers, "_is_scraper_blocked", lambda: False)

    fake_resp = MagicMock()
    fake_resp.status_code = 429
    fake_resp.headers = {"Retry-After": "90"}
    fake_sess = SimpleNamespace(get=lambda *_a, **_kw: fake_resp)

    sbi = scrapers.SBISecuritiesScraper()
    monkeypatch.setattr(sbi, "_get_session", lambda: fake_sess)
    assert sbi._fetch_page("7203.T") is None

    nikkei = scrapers.Nikkei225JPScraper()
    monkeypatch.setattr(nikkei, "_get_session", lambda: fake_sess)
    nikkei._adr_cache_time = 0.0
    nikkei._refresh_adr_cache()
    monkeypatch.setattr(nikkei, "_refresh_adr_cache", lambda max_age=10.0: {})
    assert nikkei.fetch_quote("7203.T") is None

    minkabu = scrapers.MinkabuScraper()
    monkeypatch.setattr(minkabu, "_get_session", lambda: fake_sess)
    assert minkabu.fetch_quote("7203.T") is None

    yahoo_jp = scrapers.YahooJPRealtimeScraper()
    monkeypatch.setattr(yahoo_jp, "_get_session", lambda: fake_sess)
    assert yahoo_jp._fetch_kabutan_symbol("7203.T") is None
    assert yahoo_jp._fetch_kabutan_pts_symbol("7203.T") is None

    assert len(recorded_responses) == 6
    assert all(r is fake_resp for r in recorded_responses)
