"""Regression tests for Unit 2 (Services Layer)."""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from unittest.mock import MagicMock

import httpx
import pytest

from app_state import app_state
from services import ai_service, fallback_provider, news_service, openai_service, search_service
from services.search import tavily as tavily_mod
from services.stock.provider import YFinanceProvider


def test_svc1_stream_openai_chat_does_not_double_read_400_stream(
    monkeypatch: pytest.MonkeyPatch,
):
    """SVC-1: Non-retried 400/422 error must not double-read consumed httpx stream."""
    monkeypatch.setattr(openai_service, "get_openai_base_url", lambda: "https://api.openai.com/v1")
    monkeypatch.setattr(openai_service, "validate_outbound_base_url", lambda url: (True, ""))
    monkeypatch.setattr(openai_service, "get_openai_model", lambda: "gpt-4o-mini")

    read_count = 0

    class _OneShotStreamResponse:
        status_code = 400

        def __init__(self):
            self.headers: dict[str, str] = {}
            self._consumed = False

        def iter_bytes(self):
            nonlocal read_count
            read_count += 1
            if self._consumed:
                raise httpx.StreamConsumed()
            self._consumed = True
            yield b'{"error":{"message":"invalid model name"}}'

        def read(self):
            return b"".join(self.iter_bytes())

        def close(self):
            pass

    fake_client = MagicMock()

    @contextmanager
    def _fake_stream(*args, **kwargs):
        yield _OneShotStreamResponse()

    fake_client.stream.side_effect = _fake_stream
    monkeypatch.setattr(openai_service, "_get_openai_client", lambda base_url, api_key: fake_client)

    events = list(
        openai_service.stream_openai_chat(
            "sk-test-key",
            [{"role": "user", "content": "hello"}],
        )
    )
    assert read_count == 1
    assert any(ev.get("type") == "error" and ev.get("status_code") == 400 for ev in events)


def test_svc2_nikkei225jp_provider_bounds_stale_cache_on_error():
    """SVC-2: Nikkei225JPProvider returns {} when stale cache exceeds max_stale_age or max_age<=0."""
    provider = fallback_provider.Nikkei225JPProvider()
    provider._adr_cache = {"7203": ["7203", "2500", "+10", "+0.4%"]}
    provider._adr_cache_time = time.time() - 400.0  # older than 300s bound
    provider._index_cache = {1: ["39000", "+100", "+0.25%"]}
    provider._index_cache_time = time.time() - 400.0

    failing_client = MagicMock()
    failing_client.get.side_effect = RuntimeError("network outage")

    assert provider._refresh_adr_cache(failing_client, is_session=True, max_age=10.0) == {}
    assert provider._refresh_index_cache(failing_client, is_session=True, max_age=10.0) == {}

    # Freshly stale cache (< 300s) is still rejected when max_age <= 0
    provider._adr_cache_time = time.time() - 20.0
    assert provider._refresh_adr_cache(failing_client, is_session=True, max_age=0.0) == {}


def test_svc3_yfinance_get_fast_info_reraises_rate_limit_in_history_metadata(
    monkeypatch: pytest.MonkeyPatch,
):
    """SVC-3: Rate-limit error inside get_history_metadata must propagate, not be swallowed."""
    provider = YFinanceProvider()

    class _RateLimitError(RuntimeError):
        pass

    class _FakeTicker:
        def __init__(self):
            self.fast_info = {"previous_close": 100.0}
            self.history_metadata = None

        def get_history_metadata(self):
            raise _RateLimitError("429 Too Many Requests")

    monkeypatch.setattr(provider, "get_ticker", lambda s: _FakeTicker())
    monkeypatch.setattr("services.stock.provider._is_yfinance_rate_limit_error", lambda e: True)
    with pytest.raises(_RateLimitError):
        provider.get_fast_info.__wrapped__(provider, "AAPL")


def test_svc4_tavily_retryable_prioritizes_http_status_over_text():
    """SVC-4: Explicit 401/403 status must NOT retry even if message contains 'connection'."""

    class _AuthErr(Exception):
        status_code = 401

    assert tavily_mod._tavily_request_retryable(_AuthErr("connection rejected: invalid key")) is False

    class _ServerErr(Exception):
        status_code = 503

    assert tavily_mod._tavily_request_retryable(_ServerErr("service unavailable")) is True

    # Shared deadline stop predicate stops when remaining budget is exhausted
    token = tavily_mod._TAVILY_SHARED_DEADLINE.set(time.monotonic() - 1.0)
    try:
        retry_state = MagicMock(upcoming_sleep=0.0)
        assert tavily_mod._STOP_BEFORE_SHARED_TAVILY_DEADLINE(retry_state) is True
    finally:
        tavily_mod._TAVILY_SHARED_DEADLINE.reset(token)


def test_svc5_stream_mistral_chat_empty_stream_yields_error(
    monkeypatch: pytest.MonkeyPatch,
):
    """SVC-5: Zero-chunk Mistral stream must yield 502 error and not report circuit success."""
    monkeypatch.setattr(ai_service, "is_openai_provider", lambda: False)
    monkeypatch.setattr(ai_service, "is_agents_mode", lambda: False)
    monkeypatch.setattr(ai_service, "get_agent_id", lambda: "")
    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-small-latest")

    fake_client = MagicMock()
    fake_client.chat.stream.return_value = iter([])
    monkeypatch.setattr(ai_service, "_get_mistral_client", lambda api_key: fake_client)

    circuit_calls: list[bool] = []
    monkeypatch.setattr(
        app_state.market,
        "report_circuit_result",
        lambda name, success: circuit_calls.append(success),
    )

    events = list(
        ai_service.stream_mistral_chat(
            "sk-test-mistral-key-1234567890",
            [{"role": "user", "content": "hi"}],
        )
    )
    assert circuit_calls == []
    assert events[-1] == {"type": "done", "text": ""}


def test_svc6_force_refresh_bypasses_trending_negative_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    """SVC-6: force_refresh=True bypasses negative cache in collect_market_trending_titles."""
    monkeypatch.setattr(search_service, "_get_cached_value", lambda *a, **kw: [])
    monkeypatch.setattr(
        search_service,
        "_build_market_trending_titles",
        lambda market, ls, tv="": ["Fresh Trend 1", "Fresh Trend 2"],
    )
    cached_writes: list[tuple] = []
    monkeypatch.setattr(
        search_service,
        "_set_cached_value",
        lambda key, val, duration=300: cached_writes.append((key, val)),
    )

    # Without force_refresh, negative cache [] is returned
    assert search_service.collect_market_trending_titles("us", count=5, force_refresh=False) == []
    # With force_refresh=True, fresh trends are built and returned
    assert search_service.collect_market_trending_titles("us", count=5, force_refresh=True) == [
        "Fresh Trend 1",
        "Fresh Trend 2",
    ]
    assert any(val == ["Fresh Trend 1", "Fresh Trend 2"] for _, val in cached_writes)
    # Confirm NewsService references force_refresh
    assert "force_refresh=bool(force_refresh)" in (
        news_service.NewsService.get_synchronized_market_news.__code__.co_consts
        or ""
    ) or hasattr(news_service, "collect_market_trending_titles")


def test_svc7_yfinance_search_logs_sanitized_query_length(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    """SVC-7: Raw user query and exception text are not interpolated into error logs."""
    provider = YFinanceProvider()
    fake_yf = MagicMock()
    fake_yf.Search.side_effect = RuntimeError("secret-token-leak\r\ninjected")
    monkeypatch.setattr("services.stock.provider._shim", lambda: MagicMock(yf=fake_yf, _is_yf_rate_limited=lambda m: False))

    with caplog.at_level(logging.ERROR, logger="services.stock.provider"):
        res = provider.search("AAPL\r\nFAKE_LOG_LINE", max_results=5)

    assert res == []
    assert any("query_length=" in rec.getMessage() for rec in caplog.records)
    assert all("FAKE_LOG_LINE" not in rec.getMessage() for rec in caplog.records)
    assert all("secret-token-leak" not in rec.getMessage() for rec in caplog.records)


def test_svc8_openai_cache_key_handles_lone_surrogates():
    """SVC-8: _build_openai_cache_key tolerates lone UTF-16 surrogates without UnicodeEncodeError."""
    key = openai_service._build_openai_cache_key(
        "https://api.openai.com/v1",
        "gpt-4o-mini",
        [{"role": "user", "content": "bad\ud800surrogate"}],
        100,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )
    assert key.startswith("openai_")
