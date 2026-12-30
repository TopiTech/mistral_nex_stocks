"""Comprehensive regression tests for 2026-12-29 full-repository review fixes."""

from __future__ import annotations

import os
import threading
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

# ---------------------------------------------------------------------------
# Batch 1: Core & Utils
# ---------------------------------------------------------------------------


def test_core1_load_sdk_agent_does_not_resurrect_cleared_env_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORE-1: Concurrent credential deletion during load_sdk_agent must not be undone."""
    import mistral_compat

    monkeypatch.setenv("MISTRAL_API_KEY", "OLD-KEY")

    def fake_agent(**kwargs: Any) -> str:
        # Simulate another thread clearing credentials mid-construction.
        os.environ.pop("MISTRAL_API_KEY", None)
        return "agent-ok"

    fake_sdk = SimpleNamespace(Agent=fake_agent)
    monkeypatch.setattr(mistral_compat, "mistral_agents", fake_sdk)

    # Case 1: different api_key temporarily swapped in, then cleared concurrently.
    assert mistral_compat.load_sdk_agent(api_key="NEW-KEY", model="m1") == "agent-ok"
    assert "MISTRAL_API_KEY" not in os.environ

    # Case 2: previous == api_key must not write/restore at all.
    monkeypatch.setenv("MISTRAL_API_KEY", "SAME-KEY")
    assert mistral_compat.load_sdk_agent(api_key="SAME-KEY", model="m1") == "agent-ok"
    assert "MISTRAL_API_KEY" not in os.environ


def test_core2_mark_rate_limited_handles_wall_clock_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORE-2: Wall-clock rollback must not suppress rate-limit extension once monotonic window expired."""
    import session_manager as sm_mod

    mgr = sm_mod.YFinanceSessionManager()
    monkeypatch.setattr(sm_mod, "reset_yfinance_auth", lambda: None)

    wall = [1000.0]
    mono = [100.0]
    monkeypatch.setattr(sm_mod.time, "time", lambda: wall[0])
    monkeypatch.setattr(sm_mod.time, "monotonic", lambda: mono[0])

    mgr.mark_rate_limited("yfinance", duration=300)
    epoch_1 = mgr._session_epoch
    assert mgr.is_rate_limited("yfinance") is True

    # Monotonic expires (mono=500 > 400), wall clock jumps backwards to 900.
    mono[0] = 500.0
    wall[0] = 900.0
    assert mgr.is_rate_limited("yfinance") is False

    mgr.mark_rate_limited("yfinance", duration=300)
    assert mgr._session_epoch == epoch_1 + 1
    assert mgr.is_rate_limited("yfinance") is True


def test_core3_rotate_sync_refresh_executor_skips_after_shutdown() -> None:
    """CORE-3: rotate_sync_refresh_executor must not spawn a new executor after shutdown."""
    from execution_state import ExecutionState

    es = ExecutionState()
    try:
        before = es.sync_refresh_executor
        es.shutdown(wait=False, max_join_timeout=0.1)
        after = es.rotate_sync_refresh_executor()
        assert after is before
    finally:
        es.shutdown(wait=False, max_join_timeout=0.1)


def test_core4_mark_yf_429_and_scraper_blocked_call_session_manager_outside_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORE-4: market_state must release its local lock before calling yf_session_manager."""
    import market_state as ms_mod

    state = ms_mod.MarketDataState()
    lock_states: list[tuple[str, bool]] = []

    def _lock_held(lock: threading.RLock) -> bool:
        # threading.RLock has no locked() (unlike Lock). ``_is_owned()`` is
        # True only when the calling thread holds the lock, which is exactly
        # what distinguishes "called inside `with lock:`" from "called after
        # the lock was released" on this (single) thread.
        return bool(lock._is_owned())

    def fake_mark(key: str, duration: int) -> None:
        lock_states.append(("yf", _lock_held(state.yfinance_lock)))
        lock_states.append(("scraper", _lock_held(state.scraper_block_lock)))

    monkeypatch.setattr(ms_mod.yf_session_manager, "mark_rate_limited", fake_mark)
    state.mark_yf_429(retry_after=30.0)
    assert lock_states[:2] == [("yf", False), ("scraper", False)]

    lock_states.clear()
    state.mark_scraper_blocked(retry_after=60.0, propagate_to_yfinance=True)
    assert lock_states[:2] == [("yf", False), ("scraper", False)]


def test_util3_bounded_session_get_closes_raw_response_after_reading() -> None:
    """UTIL-3: bounded_session_get closes the underlying streaming response immediately."""
    from utils.http_utils import _BoundedHttpResponse, bounded_session_get

    closed = {"count": 0}

    class FakeRequestsResp:
        __module__ = "requests.models"
        status_code = 200
        headers: ClassVar[dict[str, str]] = {}
        encoding = "utf-8"

        def iter_content(self, chunk_size: int = 65536):
            yield b'{"ok": true}'

        def raise_for_status(self) -> None:
            return None

        def close(self) -> None:
            closed["count"] += 1

    class FakeRequestsSession:
        __module__ = "requests.sessions"

        def get(self, url: str, **kwargs: Any) -> FakeRequestsResp:
            return FakeRequestsResp()

    resp = bounded_session_get(FakeRequestsSession(), "https://example.com")
    assert isinstance(resp, _BoundedHttpResponse)
    assert resp.json() == {"ok": True}
    assert closed["count"] == 1
    with resp as ctx_resp:
        assert ctx_resp is resp
    assert closed["count"] == 2


def test_util4_normalize_chart_image_url_rejects_svg_and_non_base64() -> None:
    """UTIL-4: normalize_chart_image_url rejects SVG/non-base64 while preserving valid header casing."""
    from utils.networking import normalize_chart_image_url

    ok_url, ok_err = normalize_chart_image_url("data:image/PNG;base64,QUFB")
    assert ok_err is None
    assert ok_url == "data:image/PNG;base64,QUFB"

    for bad in (
        "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
        "data:image/svg+xml,<svg/>",
        "data:image/png,rawbytes",
        "data:image/bmp;base64,QUFB",
    ):
        url, err = normalize_chart_image_url(bad)
        assert url is None
        assert err is not None


def test_util6_analysis_validation_rejects_non_string_core_fields() -> None:
    """UTIL-6: Non-string core text fields must not pass validate_analysis_result."""
    from utils.validators import normalize_analysis_result, validate_analysis_result

    ok, _reason = validate_analysis_result({"analysis_summary": [], "recommendation": 123})
    assert ok is False

    normalized = normalize_analysis_result(
        {"analysis_summary": ["bad"], "recommendation": 42, "sentiment": {"x": 1}}
    )
    assert isinstance(normalized["analysis_summary"], str)
    assert isinstance(normalized["recommendation"], str)
    assert isinstance(normalized["sentiment"], str)


def test_util7_json_safe_tool_value_strips_surrogates_in_keys_and_fallback() -> None:
    """UTIL-7: json_safe_tool_value strips lone surrogates from dict keys and fallback strings."""
    from utils.text_utils import json_safe_tool_value

    class BadRepr:
        def __str__(self) -> str:
            return "bad\ud800value"

    out = json_safe_tool_value({"key\ud800": BadRepr()})
    assert isinstance(out, dict)
    for k, v in out.items():
        k.encode("utf-8")
        str(v).encode("utf-8")


# ---------------------------------------------------------------------------
# Batch 2: Services
# ---------------------------------------------------------------------------


def test_svc_stk1_and_stk3_price_history_last_error_clears_and_skips_delisted() -> None:
    """SVC-STK-1/3: raise_on_price_history_last_error clears _last_error and ignores generic 'delisted'."""
    from services.stock.provider import (
        clear_price_history_last_error,
        raise_on_price_history_last_error,
    )

    class DummyPH:
        def __init__(self, err: Any) -> None:
            self._last_error = err

    class DummyTicker:
        def __init__(self, err: Any) -> None:
            self._price_history = DummyPH(err)

    m_state = MagicMock()
    ticker = DummyTicker("possibly delisted; no price data found")
    had_err = raise_on_price_history_last_error(ticker, "AAPL", m_state)
    assert had_err is True
    assert ticker._price_history._last_error is None
    m_state.mark_negative_cached_symbol.assert_not_called()

    # Subsequent call sees clean state
    assert raise_on_price_history_last_error(ticker, "AAPL", m_state) is False

    # Explicit clear helper
    ticker._price_history._last_error = RuntimeError("stale")
    clear_price_history_last_error(ticker)
    assert ticker._price_history._last_error is None


def test_svc_stk4_download_batch_skips_negative_cached_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SVC-STK-4: download_batch skips symbols present in negative cache."""
    from services.stock.provider import YFinanceProvider

    provider = YFinanceProvider()
    m_state = MagicMock()
    m_state.yfinance_short_cache_lock = threading.Lock()
    m_state.yfinance_short_cache = {}
    m_state.is_negative_cached_symbol.side_effect = lambda sym: sym == "BADSYM"
    m_state.is_yf_rate_limited.return_value = False
    monkeypatch.setattr(provider, "_get_market_state", lambda: m_state)

    called_chunks: list[list[str]] = []

    def fake_dl(chunk: list[str], period: str = "3mo", timeout: Any = None) -> pd.DataFrame:
        called_chunks.append(list(chunk))
        return pd.DataFrame()

    monkeypatch.setattr(provider, "_yf_download_with_retry", fake_dl)
    monkeypatch.setattr(provider, "get_ticker", lambda sym: None)

    provider.download_batch(["BADSYM"], period="1mo", lightweight=True)
    assert called_chunks == []


def test_svc_ai2_and_ai3_langsearch_breaks_on_auth_error_and_reports_request_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SVC-AI-2/3: _collect_langsearch_items stops on 401; _langsearch_post_json counts RequestException."""
    import requests

    import services.search.langsearch as ls

    calls = 0

    def fake_search(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        resp = MagicMock(status_code=401)
        raise requests.HTTPError("401 Unauthorized", response=resp)

    monkeypatch.setattr(ls, "langsearch_search", fake_search)
    monkeypatch.setattr(ls.app_state.market, "is_circuit_open", lambda name: False)

    out = ls._collect_langsearch_items(["q1", "q2", "q3"], api_key="k", timelimit="d")
    assert out == []
    assert calls == 1

    # HALF_OPEN recovery probe runs once without retry amplification and reports RequestException
    probe_attempts = 0
    reported: list[bool] = []

    def fake_post(*args: Any, **kwargs: Any) -> Any:
        nonlocal probe_attempts
        probe_attempts += 1
        raise requests.RequestException("TLS handshake failed")

    monkeypatch.setattr(ls, "_request_json_post", fake_post)
    monkeypatch.setattr(ls, "_langsearch_acquire_slot", lambda _d: None)
    monkeypatch.setattr(
        ls.app_state.market,
        "enter_circuit_call",
        lambda name: (True, True, None),
    )
    monkeypatch.setattr(
        ls.app_state.market,
        "report_circuit_result",
        lambda name, success, **kw: reported.append(success),
    )
    with pytest.raises(requests.RequestException):
        ls._langsearch_post_json("https://api.langsearch.com/v1/web-search", {}, {})
    assert probe_attempts == 1
    assert reported == [False]


def test_svc_ai7_build_screener_enrichment_preserves_info_name() -> None:
    """SVC-AI-7: build_screener_enrichment retains info['name'] when shortName is absent."""
    from services.market_data_service import build_screener_enrichment

    rows = build_screener_enrichment(
        [("TESTSYM", "TESTSYM", "us")],
        full_fetch_symbol="TESTSYM",
        fetch_batch_fn=lambda items, **kwargs: [],
        get_info_fn=lambda sym, cache_only=True: {
            "name": "Test Corp",
            "regularMarketPrice": 150.0,
            "regularMarketPreviousClose": 145.0,
        },
    )
    assert rows["TESTSYM"]["name"] == "Test Corp"


# ---------------------------------------------------------------------------
# Batch 3: Background & Routes
# ---------------------------------------------------------------------------


def test_bg3_httpx_client_guard_untracks_and_closes_on_close() -> None:
    """BG-3: _ThreadHttpxClientGuard closes client and removes it from _TREND_HTTPX_CLIENTS."""
    import trend_sources as ts

    fake_client = MagicMock()
    fake_client.is_closed = False
    with ts._TREND_SESSION_LOCK:
        ts._TREND_HTTPX_CLIENTS.add(fake_client)
    guard = ts._ThreadHttpxClientGuard(fake_client)
    guard.close()
    assert fake_client not in ts._TREND_HTTPX_CLIENTS
    fake_client.close.assert_called_once()


def test_bg4_schedule_sync_blocks_stale_recovery_during_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BG-4: schedule_sync_all_stocks_now must not spawn recovery thread after shutdown."""
    import bg.sync.control as ctrl
    from app_state import app_state

    orig_set = app_state.execution.shutdown_event.is_set()
    app_state.execution.shutdown_event.set()
    try:
        monkeypatch.setattr(ctrl, "_is_wedged_sync_lock", lambda _lock: True)
        with patch.object(ctrl.threading, "Thread") as mock_thread:
            ok = ctrl.schedule_sync_all_stocks_now(force=True)
            assert ok is False
            mock_thread.assert_not_called()
    finally:
        if not orig_set:
            app_state.execution.shutdown_event.clear()


def test_route3_safe_provider_error_details_rejects_non_finite_retry_after() -> None:
    """ROUTE-3: NaN/Inf/negative retry_after must be stripped from provider error details."""
    from route_helpers import safe_provider_error_details

    assert safe_provider_error_details({"retry_after": float("nan")}) == {}
    assert safe_provider_error_details({"retry_after": float("inf")}) == {}
    assert safe_provider_error_details({"retry_after": -5}) == {}
    assert safe_provider_error_details({"retry_after": 12.5}) == {"retry_after": 12.5}


# ---------------------------------------------------------------------------
# Batch 5: Native Host
# ---------------------------------------------------------------------------


def test_ext2_powershell_single_quote_escapes_unicode_smart_quotes() -> None:
    """EXT-2: _ps_single_quote doubles ASCII and Unicode smart single-quote delimiters."""
    from native_host import native_host as nh

    tricky_path = "C:\\Users\\O\u2019Brien\u2018s\\chrome.exe"
    quoted = nh._ps_single_quote(tricky_path)
    assert quoted == "'C:\\Users\\O\u2019\u2019Brien\u2018\u2018s\\chrome.exe'"
