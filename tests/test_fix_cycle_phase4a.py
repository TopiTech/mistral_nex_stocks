"""Regression tests for Phase 4A fixes (REV-14 through REV-18)."""

from __future__ import annotations

import gzip
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import services.ai_portfolio_service as aps
import services.news_service as ns
import trend_sources as ts
from app_state import app_state
from services import ai_service, openai_service, search_service
from utils.caching import CACHE_FETCHING
from utils.networking import _resolve_safe_outbound_ips


def test_rev14_console_agent_id_routes_to_agents_api_not_sdk() -> None:
    """REV-14: ag_/ag: IDs route to client.agents API instead of the Agents SDK."""
    fake_client = MagicMock()
    fake_client.agents.complete.return_value = SimpleNamespace(
        model_dump=lambda: {
            "id": "ag-resp-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Console OK"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
    )

    with (
        patch.object(ai_service, "HAS_AGENTS_SDK", True),
        patch.object(ai_service, "mistral_agents", MagicMock()),
        patch.object(ai_service, "_resolve_agents_target", return_value=(True, "ag_console_123")),
        patch.object(
            ai_service,
            "load_sdk_agent",
            side_effect=AssertionError("ag_ console IDs must not enter load_sdk_agent"),
        ),
        patch.object(ai_service, "_get_mistral_client", return_value=fake_client),
        patch.object(app_state.market, "peek_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
    ):
        res = ai_service.call_mistral_chat(
            "real-key-1234", [{"role": "user", "content": "hello"}], use_cache=False
        )
    assert res["choices"][0]["message"]["content"] == "Console OK"
    fake_client.agents.complete.assert_called_once()
    assert fake_client.agents.complete.call_args.kwargs["agent_id"] == "ag_console_123"


def test_rev14_agents_sdk_errors_map_to_structured_envelope() -> None:
    """REV-14: AgentsError (SessionStartupTimeoutError) maps cleanly to a 504 envelope."""
    try:
        from mistralai.vibe_agents.sdk.authoring.errors import SessionStartupTimeoutError
    except ImportError:  # pragma: no cover - mistralai-agents SDK is Python >= 3.12 only
        pytest.skip("mistralai.vibe_agents SDK not installed; SDK error mapping not exercised")

    fake_client = MagicMock()
    sdk_agent = MagicMock()
    sdk_agent.run.side_effect = SessionStartupTimeoutError("sess-1", 5.0)
    with (
        patch.object(ai_service, "HAS_AGENTS_SDK", True),
        patch.object(ai_service, "mistral_agents", MagicMock()),
        patch.object(
            ai_service,
            "_resolve_agents_target",
            return_value=(True, "00000000-0000-0000-0000-000000000001"),
        ),
        patch.object(ai_service, "load_sdk_agent", return_value=sdk_agent),
        patch.object(ai_service, "_get_mistral_client", return_value=fake_client),
        patch.object(app_state.market, "peek_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
    ):
        err_res = ai_service.call_mistral_chat(
            "real-key-1234", [{"role": "user", "content": "hello"}], use_cache=False
        )
    assert err_res["error"]["status_code"] == 504


def test_rev15_bounded_httpx_request_strips_gzip_encoding_headers() -> None:
    """REV-15: _bounded_httpx_request strips content-encoding/content-length after decompression."""
    payload = b'{"choices":[{"message":{"content":"compressed ok"}}]}'
    gz_body = gzip.compress(payload)

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "Content-Length": str(len(gz_body)),
                "Transfer-Encoding": "chunked",
            },
            content=gz_body,
        )

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport) as client:
        resp = openai_service._bounded_httpx_request(
            client,
            "POST",
            "https://api.example.com/v1/chat/completions",
            max_bytes=1024 * 64,
            context="rev15-test",
            json={"test": True},
        )
    assert resp.status_code == 200
    assert "content-encoding" not in {k.lower() for k in resp.headers}
    assert resp.json() == {"choices": [{"message": {"content": "compressed ok"}}]}


def test_rev16_sdk_agent_non_completed_outcomes_and_invalid_output() -> None:
    """REV-16: Failed/Blocked/Interrupted/Busy return error; InvalidOutput unwraps raw."""
    try:
        import mistralai.agents as ma
    except ImportError:  # pragma: no cover - mistralai-agents SDK is Python >= 3.12 only
        pytest.skip("mistralai.agents SDK not installed; outcome mapping not exercised")

    # Failed outcome returns error and never treats empty text as success
    failed_obj = ma.Failed(
        session_id="s1",
        turn_id="t1",
        cursor="c1",
        text=None,
        error=ma.ProtocolError(message="refusal"),
    )
    ok_fail, _, _, err_fail = ai_service._extract_sdk_agent_result(failed_obj)
    assert ok_fail is False
    assert err_fail is not None

    blocked_obj = ma.Blocked(
        session_id="s1", turn_id="t1", cursor="c1", text=None, callbacks=()
    )
    ok_blk, _, _, _ = ai_service._extract_sdk_agent_result(blocked_obj)
    assert ok_blk is False

    interrupted_obj = ma.Interrupted(
        session_id="s1", turn_id="t1", cursor="c1", text=None, cause="interrupted"
    )
    ok_int, _, _, _ = ai_service._extract_sdk_agent_result(interrupted_obj)
    assert ok_int is False

    # InvalidOutput extracts raw value cleanly without dataclass repr pollution
    invalid_out = ma.InvalidOutput(raw='{"partial": 1}', error="validation failed")
    completed_invalid = SimpleNamespace(output=invalid_out, text="", stop_reason="stop")
    ok_inv, text_inv, parsed_inv, _ = ai_service._extract_sdk_agent_result(completed_invalid)
    assert ok_inv is True
    assert text_inv == '{"partial": 1}'
    assert parsed_inv is None
    assert "InvalidOutput(" not in text_inv


def test_rev17_agents_mode_bypassed_for_model_override_tools_and_vision() -> None:
    """REV-17: _model_override, tools, and image_url bypass Agents mode onto chat.complete."""
    fake_client = MagicMock()
    fake_client.chat.complete.return_value = SimpleNamespace(
        model_dump=lambda: {
            "id": "chat-bypass",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Chat OK"}}],
        }
    )

    base_patches = (
        patch.object(ai_service, "HAS_AGENTS_SDK", True),
        patch.object(ai_service, "mistral_agents", MagicMock()),
        patch.object(ai_service, "_resolve_agents_target", return_value=(True, "ag_console")),
        patch.object(ai_service, "_get_mistral_client", return_value=fake_client),
        patch.object(app_state.market, "peek_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
    )

    with base_patches[0], base_patches[1], base_patches[2], base_patches[3], base_patches[4], base_patches[5], base_patches[6]:
        # 1. _model_override
        ai_service.call_mistral_chat(
            "key", [{"role": "user", "content": "hi"}], use_cache=False, _model_override="mistral-small-2603"
        )
        assert fake_client.chat.complete.call_count == 1
        assert fake_client.chat.complete.call_args.kwargs["model"] == "mistral-small-2603"

        # 2. Local tools
        ai_service.call_mistral_chat(
            "key",
            [{"role": "user", "content": "hi"}],
            use_cache=False,
            tools=[{"type": "function", "function": {"name": "get_price"}}],
        )
        assert fake_client.chat.complete.call_count == 2

        # 3. Multimodal vision image_url
        ai_service.call_mistral_chat(
            "key",
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Analyze chart"},
                        {"type": "image_url", "image_url": "data:image/png;base64,AAA"},
                    ],
                }
            ],
            use_cache=False,
        )
        assert fake_client.chat.complete.call_count == 3
        fake_client.agents.complete.assert_not_called()


def test_rev18_news_cache_fetching_keyless_guard_sanitization_and_strict_ip() -> None:
    """REV-18: NewsService handles CACHE_FETCHING, portfolio skips search without key, strict IP blocks loopback."""
    # 1. Strict public IP pinning blocks loopback even though base outbound allows local Ollama
    with pytest.raises(ValueError):
        _resolve_safe_outbound_ips("127.0.0.1", strict_public_only=True)

    # 2. Search trending titles strip HTML tags & control characters
    titles = search_service._extract_trending_titles_from_items(
        [{"title": "<script>alert(1)</script>NVDA\x00\nRally"}], count=5
    )
    assert titles == ["alert(1) NVDA Rally"]

    # 3. Portfolio generation skips search/LLM in preview mode or when no LLM key is configured
    from credential_manager import PREVIEW_API_KEY

    with (
        patch.object(aps, "_load_saved_ai_portfolios_strict", return_value=[]),
        patch.object(aps, "collect_symbol_research_context") as mock_search,
        patch.object(aps, "_persist_generated_ai_portfolio"),
    ):
        res_preview = aps.generate_ai_portfolio_by_theme(
            "tech", force_rebalance=True, api_key=PREVIEW_API_KEY
        )
    assert res_preview["items"]
    mock_search.assert_not_called()

    with (
        patch.object(aps, "_load_saved_ai_portfolios_strict", return_value=[]),
        patch.object(aps, "get_mistral_api_key", return_value=""),
        patch.object(aps, "get_tavily_api_key", return_value="tvly-should-not-pass"),
        patch.object(aps, "get_langsearch_api_key", return_value="ls-should-not-pass"),
        patch("credential_manager.is_openai_provider", return_value=False),
        patch.object(aps, "collect_symbol_research_context") as mock_search_nokey,
        patch.object(aps, "_persist_generated_ai_portfolio"),
    ):
        res = aps.generate_ai_portfolio_by_theme("tech", force_rebalance=True, api_key="")
    assert res["items"]
    mock_search_nokey.assert_not_called()

    # 4. NewsService safely degrades CACHE_FETCHING futures and bundle to empty strings
    with (
        patch.object(ns, "get_cached_context_with_negative_cache", return_value=CACHE_FETCHING),
        patch.object(ns, "collect_market_trending_titles", return_value=[]),
        patch.object(ns, "get_cached", return_value=CACHE_FETCHING),
    ):
        bundle = ns.NewsService().get_synchronized_market_news(
            api_key="",
            langsearch_api_key="",
            tavily_api_key="",
            force_refresh=False,
        )
    assert bundle["us"]["content"] == ""
    assert bundle["retrieve_status"]["us"] == "empty"

    # 5. Trend client eviction pops under lock and closes outside lock
    dummy_client = MagicMock()
    with ts._GOOGLE_TRENDS_CLIENT_LOCK:
        ts._GOOGLE_TRENDS_CLIENTS["us"] = dummy_client
    ts._invalidate_google_trends_client("us")
    dummy_client.close.assert_called_once()
