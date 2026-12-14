"""Regression tests for 2026-12-15 comprehensive code review — Unit 3."""

from __future__ import annotations

import warnings
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests


def test_g4_01_pinned_trend_response_raise_for_status_attaches_response() -> None:
    """G4-01: _PinnedTrendResponse.raise_for_status attaches response=self so 429/503 handlers work."""
    import trend_sources as ts

    resp = ts._PinnedTrendResponse(
        status_code=429,
        url="https://www.reddit.com/r/stocks/hot.json",
        headers={"Retry-After": "1"},
        content=b'{"error": 429}',
    )
    with pytest.raises(requests.HTTPError) as exc_info:
        resp.raise_for_status()
    assert exc_info.value.response is resp
    assert exc_info.value.response.status_code == 429

    # Also verify _request_json_retry_on_429 retries when a 429 _PinnedTrendResponse is raised.
    ok_resp = ts._PinnedTrendResponse(
        status_code=200,
        url="https://www.reddit.com/r/stocks/hot.json",
        headers={},
        content=b'{"data": {"children": []}}',
    )
    with (
        patch.object(ts, "_trend_get_with_safe_redirects", side_effect=[resp, ok_resp]),
        patch.object(ts.time, "sleep") as mock_sleep,
    ):
        payload = ts._request_json_retry_on_429(
            "https://www.reddit.com/r/stocks/hot.json",
            headers={"User-Agent": "test"},
        )
    assert payload == {"data": {"children": []}}
    assert mock_sleep.called


def test_g4_02_langsearch_oversize_aborts_without_curl_cffi_warning() -> None:
    """G4-02: LangSearch content_callback returns CURL_WRITEFUNC_ERROR on oversize with zero CurlCffiWarning."""
    from curl_cffi.curl import CurlCffiWarning

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", CurlCffiWarning)
        from tests.test_review_2026_12_11_unit4 import (
            test_s5_03_bounded_http_and_sse_streaming_size_limits,
        )

        test_s5_03_bounded_http_and_sse_streaming_size_limits()

    cffi_warnings = [w for w in caught if issubclass(w.category, CurlCffiWarning)]
    assert cffi_warnings == []


def test_g4_03_and_g4_05_fallback_provider_stdlib_no_impersonate_and_bounded_responses() -> None:
    """G4-03/G4-05: Fallback providers avoid passing impersonate to stdlib requests and enforce size cap."""
    from services import fallback_provider as fp

    # G4-03: stdlib requests fallback must NOT receive impersonate=...
    calls: list[dict[str, object]] = []

    class FakeStdlibRequests:
        @staticmethod
        def get(url: str, **kwargs: object) -> object:
            calls.append({"url": url, "kwargs": kwargs})
            assert "impersonate" not in kwargs
            return SimpleNamespace(
                status_code=200,
                headers={"Content-Length": "32"},
                content=b"<html>ok</html>",
                text="<html>ok</html>",
                close=lambda: None,
            )

    provider = fp.YahooWebScraperProvider()
    provider.requests = None
    with patch.object(fp, "_requests_mod", FakeStdlibRequests):
        resp = provider._http_get(FakeStdlibRequests, False, "https://finance.yahoo.com/quote/AAPL/", timeout=5.0)
    assert resp.status_code == 200
    assert len(calls) == 1

    # G4-05: oversized response (Content-Length or body) is rejected cleanly by all fallback providers.
    oversized_cl_resp = SimpleNamespace(
        status_code=200,
        headers={"Content-Length": str(fp._MAX_FALLBACK_RESPONSE_BYTES + 1024)},
        content=b"x",
        close=lambda: None,
    )
    with pytest.raises(ValueError, match="Content-Length"):
        fp._validate_unbounded_response(oversized_cl_resp)

    oversized_body_resp = SimpleNamespace(
        status_code=200,
        headers={},
        content=b"x" * (fp._MAX_FALLBACK_RESPONSE_BYTES + 1),
        close=lambda: None,
    )
    with pytest.raises(ValueError, match="exceeds"):
        fp._validate_unbounded_response(oversized_body_resp)

    # End-to-end MinkabuProvider returns None rather than buffering oversized body.
    mk = fp.MinkabuProvider()
    with (
        patch.object(fp, "_is_scraper_blocked", return_value=False),
        patch.object(
            mk,
            "_get_client",
            return_value=(SimpleNamespace(get=lambda *_a, **_kw: oversized_body_resp), True),
        ),
    ):
        assert mk.get_latest_quote("7203.T") is None

    # End-to-end AlphaVantageProvider returns None when response exceeds size cap.
    av = fp.AlphaVantageProvider()
    with (
        patch.object(fp, "get_alphavantage_api_key", return_value="dummy-av-key"),
        patch.object(fp._requests_mod, "get", return_value=oversized_cl_resp),
    ):
        assert av.get_latest_quote("AAPL") is None


def test_g4_04_ai_service_sanitizes_non_completed_agent_outcome_errors() -> None:
    """G4-04: call_mistral_chat and stream_mistral_chat must not leak raw agent SDK outcome errors."""
    from services import ai_service

    secret_err = "Bearer secret-api-key-12345 upstream cause failure"
    failed_result = SimpleNamespace(status="Failed", error=secret_err, outputs=[])

    class FakeAgent:
        async def run(self, *_args: object, **_kwargs: object) -> object:
            return failed_result

    class FakeAgentsMod:
        TextDelta = type("TextDelta", (), {})

    with (
        patch.object(ai_service, "HAS_AGENTS_SDK", True),
        patch.object(ai_service, "mistral_agents", FakeAgentsMod),
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(ai_service, "is_preview_api_key", return_value=False),
        patch.object(ai_service, "_resolve_agents_target", return_value=(True, "")),
        patch.object(ai_service, "load_sdk_agent", return_value=FakeAgent()),
        patch.object(ai_service, "_get_mistral_client", return_value=object()),
        patch.object(ai_service.app_state.market, "peek_circuit_open", return_value=False),
        patch.object(ai_service.app_state.market, "enter_circuit_call", return_value=(True, False, "")),
    ):
        resp = ai_service.call_mistral_chat(
            "secret-api-key-12345", [{"role": "user", "content": "hi"}], use_cache=False
        )
        events = list(
            ai_service.stream_mistral_chat(
                "secret-api-key-12345", [{"role": "user", "content": "hi"}]
            )
        )

    assert "error" in resp
    assert secret_err not in resp["error"]["message"]
    assert "secret-api-key-12345" not in resp["error"]["message"]

    err_events = [e for e in events if e.get("type") == "error"]
    assert len(err_events) == 1
    assert secret_err not in err_events[0]["message"]
    assert "secret-api-key-12345" not in err_events[0]["message"]
