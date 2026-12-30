"""Regression tests for Unit 3 audit fixes (2026-12-30): services, realtime, trends, native."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, patch

import services.search.tavily as tavily_mod
import trend_sources
from app_state import app_state
from native_host import start_backend
from services import openai_service
from services.stock.errors import YFException
from services.stock.provider import YFinanceProvider


def test_fix07_get_info_and_fast_info_catch_yf_exception_and_negative_cache() -> None:
    """FIX-07: Non-rate-limit YFException must be caught and invalid symbols negative-cached."""
    provider = YFinanceProvider()
    m_state = MagicMock()
    m_state.is_symbol_negative_cached.return_value = False
    m_state.yfinance_short_cache = {}
    m_state.yfinance_short_cache_lock = threading.Lock()
    m_state.is_yf_rate_limited.return_value = False
    m_state.is_circuit_open.return_value = False

    class _FakeTickerMissing(YFException):
        pass

    bad_ticker = MagicMock()
    type(bad_ticker).info = property(
        lambda _self: (_ for _ in ()).throw(_FakeTickerMissing("Symbol not found"))
    )
    type(bad_ticker).fast_info = property(
        lambda _self: (_ for _ in ()).throw(_FakeTickerMissing("Symbol not found"))
    )

    with (
        patch.object(provider, "_get_market_state", return_value=m_state),
        patch.object(provider, "get_ticker", return_value=bad_ticker),
        patch("services.stock.provider._is_yfinance_rate_limit_error", return_value=False),
        patch("services.stock.provider._is_yfinance_invalid_symbol_error", return_value=True),
        patch("services.stock.provider.is_retriable_http_error", return_value=False),
    ):
        assert provider.get_info("BADSYM") == {}
        m_state.mark_negative_cached_symbol.assert_called_once()
        assert provider.get_fast_info("BADSYM") == {}


def test_fix08_call_openai_chat_limits_half_open_probe_and_interrupts_on_shutdown(
    monkeypatch,
) -> None:
    """FIX-08: HALF_OPEN probe runs once and retry sleep aborts immediately on shutdown_event."""
    monkeypatch.setattr(openai_service, "_OPENAI_TRANSIENT_MAX_RETRIES", 2)
    monkeypatch.setattr(openai_service, "_compute_openai_retry_delay", lambda *_a, **_kw: 5.0)
    monkeypatch.setattr(openai_service, "get_openai_base_url", lambda: "https://api.example.com/v1")
    monkeypatch.setattr(openai_service, "validate_outbound_base_url", lambda _url: (True, ""))
    monkeypatch.setattr(openai_service, "get_openai_model", lambda: "gpt-test")
    monkeypatch.setattr(
        openai_service,
        "_get_openai_client",
        lambda *_a, **_kw: MagicMock(),
    )
    monkeypatch.setattr(app_state.ai, "openai_call_semaphore", threading.Semaphore(2))
    monkeypatch.setattr(app_state.market, "is_circuit_open", lambda _svc: False)
    monkeypatch.setattr(
        app_state.market,
        "enter_circuit_call",
        lambda _svc: (True, True, None),
    )
    released: list[str] = []
    monkeypatch.setattr(
        app_state.market, "release_circuit_probe", lambda svc: released.append(svc)
    )
    monkeypatch.setattr(app_state.market, "report_circuit_result", lambda *_a, **_kw: None)

    calls = 0

    def _always_503(*_a, **_kw):
        nonlocal calls
        calls += 1
        resp = MagicMock()
        resp.status_code = 503
        resp.text = "busy"
        resp.headers = {}
        resp.json.return_value = {"error": {"message": "busy"}}
        return resp

    with patch.object(openai_service, "_bounded_httpx_request", side_effect=_always_503):
        result = openai_service.call_openai_chat(
            api_key="test-key-123",
            messages=[{"role": "user", "content": "hi"}],
            use_cache=False,
            _model_override="gpt-test",
        )
    assert calls == 1
    assert "error" in result

    # Shutdown interruption path (normal non-probe call):
    monkeypatch.setattr(
        app_state.market,
        "enter_circuit_call",
        lambda _svc: (True, False, None),
    )
    shutdown_ev = threading.Event()
    shutdown_ev.set()
    monkeypatch.setattr(app_state.execution, "shutdown_event", shutdown_ev)
    calls = 0
    with patch.object(openai_service, "_bounded_httpx_request", side_effect=_always_503):
        result = openai_service.call_openai_chat(
            api_key="test-key-123",
            messages=[{"role": "user", "content": "hi"}],
            use_cache=False,
            _model_override="gpt-test",
        )
    assert calls == 1
    assert result.get("error", {}).get("status_code") == 503


def test_fix08_stream_openai_chat_limits_half_open_probe_to_single_attempt(monkeypatch) -> None:
    """FIX-08: stream_openai_chat must not retry multiple times while holding HALF_OPEN probe."""
    monkeypatch.setattr(openai_service, "_OPENAI_TRANSIENT_MAX_RETRIES", 2)
    monkeypatch.setattr(openai_service, "_compute_openai_retry_delay", lambda *_a, **_kw: 5.0)
    monkeypatch.setattr(openai_service, "get_openai_base_url", lambda: "https://api.example.com/v1")
    monkeypatch.setattr(openai_service, "validate_outbound_base_url", lambda _url: (True, ""))
    monkeypatch.setattr(openai_service, "get_openai_model", lambda: "gpt-test")
    monkeypatch.setattr(app_state.ai, "openai_call_semaphore", threading.Semaphore(2))
    monkeypatch.setattr(app_state.market, "is_circuit_open", lambda _svc: False)
    monkeypatch.setattr(
        app_state.market,
        "enter_circuit_call",
        lambda _svc: (True, True, None),
    )
    monkeypatch.setattr(app_state.market, "release_circuit_probe", lambda _svc: None)
    monkeypatch.setattr(app_state.market, "report_circuit_result", lambda *_a, **_kw: None)

    attempts = 0

    class _FakeStreamResp:
        status_code = 503
        headers: ClassVar[dict[str, str]] = {}

        def read(self) -> bytes:
            return b"busy"

        def iter_bytes(self):
            return iter(())

        def iter_lines(self):
            return iter(())

    class _FakeStreamCM:
        def __enter__(self):
            nonlocal attempts
            attempts += 1
            return _FakeStreamResp()

        def __exit__(self, *_a):
            return False

    fake_client = MagicMock()
    fake_client.stream.side_effect = lambda *_a, **_kw: _FakeStreamCM()
    monkeypatch.setattr(openai_service, "_get_openai_client", lambda *_a, **_kw: fake_client)

    events = list(
        openai_service.stream_openai_chat(
            api_key="test-key-123",
            messages=[{"role": "user", "content": "hi"}],
            _model_override="gpt-test",
        )
    )
    assert attempts == 1
    assert any(ev.get("type") == "error" for ev in events if isinstance(ev, dict))


def test_fix09_tavily_search_single_attempt_during_half_open_probe(monkeypatch) -> None:
    """FIX-09: HALF_OPEN recovery probe in tavily_search must bypass tenacity retry wrapper."""
    fake_client = MagicMock()
    fake_client.search.side_effect = RuntimeError("503 upstream down")
    retry_wrapper = MagicMock()

    monkeypatch.setattr(tavily_mod, "_get_tavily_client", lambda _key: fake_client)
    monkeypatch.setattr(tavily_mod, "_is_tavily_circuit_open", lambda: False)
    monkeypatch.setattr(tavily_mod, "_is_tavily_circuit_half_open", lambda: True)
    monkeypatch.setattr(tavily_mod, "_try_claim_tavily_probe", lambda: True)
    monkeypatch.setattr(tavily_mod, "_report_tavily_circuit", lambda _ok: None)
    monkeypatch.setattr(tavily_mod, "_release_tavily_probe", lambda: None)
    monkeypatch.setattr(tavily_mod, "_tavily_client_search_retrying", retry_wrapper)

    results = tavily_mod.tavily_search("AAPL", api_key="tvly-test-key", max_results=3)
    assert results == []
    fake_client.search.assert_called_once()
    retry_wrapper.assert_not_called()


def test_fix11_google_trends_skips_empty_or_whitespace_keyword(monkeypatch) -> None:
    """FIX-11: Empty/whitespace keywords must return [] without acquiring Google Trends lock."""
    mock_lock = MagicMock()
    monkeypatch.setattr(trend_sources, "_GOOGLE_TRENDS_LOCK", mock_lock)
    assert trend_sources.collect_google_trends_keyword_items("") == []
    assert trend_sources.collect_google_trends_keyword_items("   \t\n") == []
    assert trend_sources._trend_queries_for_keyword("   ", "us") == []
    mock_lock.__enter__.assert_not_called()

    submitted: list[tuple] = []

    def _capture_submit(_tasks, fn, *args, **_kwargs):
        submitted.append((fn, args))

    monkeypatch.setattr(trend_sources, "_submit_trend_task", _capture_submit)
    monkeypatch.setattr(trend_sources, "symbol_queries", lambda *_a, **_kw: [])
    trend_sources.collect_symbol_research_items("AAPL", "   ", "us")
    gt_args = [args for fn, args in submitted if fn is trend_sources.collect_google_trends_keyword_items]
    assert gt_args == [("AAPL", "us", 3)]


def test_fix12_start_backend_tracks_detached_process_only_after_returncode_set(
    tmp_path: Path, monkeypatch
) -> None:
    """FIX-12: _track_detached_backend_process must not run on early crash or before returncode=0."""
    pid_file = tmp_path / "backend.pid"
    monkeypatch.setattr(start_backend, "PID_FILE", pid_file)
    monkeypatch.setattr(start_backend, "_LEGACY_PID_FILE", tmp_path / "legacy.pid")
    monkeypatch.setattr(start_backend, "is_port_in_use", lambda _port: False)
    monkeypatch.setattr(start_backend, "is_running", lambda _pid: False)
    monkeypatch.setattr(start_backend, "wait_for_backend_ready", lambda **_kw: False)
    monkeypatch.setattr(start_backend, "ROOT", tmp_path)
    (tmp_path / "app.py").write_text("# stub\n", encoding="utf-8")

    fake_proc = SimpleNamespace(pid=4242, returncode=None, poll=lambda: 1)
    tracked_returncodes: list[object] = []

    monkeypatch.setattr(start_backend.subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    monkeypatch.setattr(
        start_backend,
        "_track_detached_backend_process",
        lambda p: tracked_returncodes.append(p.returncode),
    )

    # Case 1: Early exit -> must NOT call _track_detached_backend_process.
    res = start_backend._start(None)
    assert res["ok"] is False
    assert tracked_returncodes == []

    # Case 2: Backend ready -> must track AFTER proc.returncode = 0.
    fake_proc.returncode = None
    monkeypatch.setattr(start_backend, "wait_for_backend_ready", lambda **_kw: True)
    res_ready = start_backend._start(None)
    assert res_ready["ok"] is True
    assert tracked_returncodes == [0]

    # Case 3: Still starting -> must track AFTER proc.returncode = 0.
    tracked_returncodes.clear()
    fake_proc.returncode = None
    monkeypatch.setattr(start_backend, "wait_for_backend_ready", lambda **_kw: False)
    monkeypatch.setattr(start_backend, "is_running", lambda _pid: True)
    res_starting = start_backend._start(None)
    assert res_starting["ok"] is True
    assert tracked_returncodes == [0]
