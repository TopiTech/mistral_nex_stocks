"""Regression tests for Unit 4 (S5-01 .. S5-15) AI/Search/News/OpenAI/MarketData fixes."""

from __future__ import annotations

import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
import requests
from pydantic import BaseModel

from app_state import app_state
from credential_manager import PREVIEW_API_KEY


def test_s5_01_preview_mode_never_substitutes_openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import ai_service, openai_service

    monkeypatch.setattr(ai_service, "is_openai_provider", lambda: True)
    monkeypatch.setattr(ai_service, "get_openai_api_key", lambda: "sk-real-paid-key")

    with (
        patch.object(
            openai_service,
            "call_openai_chat_with_tools",
            side_effect=AssertionError("must not call OpenAI in preview mode"),
        ),
        patch.object(
            openai_service,
            "analyze_chart_image_with_openai",
            side_effect=AssertionError("must not call OpenAI vision in preview mode"),
        ),
    ):
        res_tools = ai_service.call_mistral_chat_with_tools(
            PREVIEW_API_KEY, [{"role": "user", "content": "Analyze AAPL"}]
        )
        assert res_tools.get("preview") is True

        res_vision = ai_service.analyze_chart_image_with_mistral(
            PREVIEW_API_KEY,
            "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
            symbol="AAPL",
            market="us",
        )
        assert res_vision.get("preview") is True
        assert "analysis" in res_vision


def test_s5_02_preview_skips_search_and_search_logs_are_sanitized(
    caplog: pytest.LogCaptureFixture, tmp_path: Any
) -> None:
    from services import ai_portfolio_service as aps
    from services import search_service

    storage_file = tmp_path / "pf.json"
    with (
        patch.object(aps, "AI_PORTFOLIO_STORAGE_FILE", storage_file),
        patch.object(aps, "collect_symbol_research_context") as mock_search,
    ):
        res = aps.generate_ai_portfolio_by_theme("AI Robotics", force_rebalance=True, api_key=PREVIEW_API_KEY)
    assert res.get("items")
    mock_search.assert_not_called()

    with caplog.at_level(logging.INFO, logger="services.search_service"):
        with (
            patch.object(search_service, "_collect_ddgs_items", return_value=[]),
            patch.object(search_service.ts, "collect_symbol_research_items", return_value=[]),
        ):
            search_service.collect_symbol_research_context(
                "AAPL\r\nFAKE_LOG_INJECTION",
                "Apple\nLine",
                market="us",
                context_label="ai_portfolio_theme\r\nINJECTED",
            )
    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "FAKE_LOG_INJECTION" not in joined_logs
    assert "\r" not in joined_logs
    assert "INJECTED" in joined_logs or "ai_portfolio_theme INJECTED" in joined_logs
    for rec in caplog.records:
        assert "\n" not in rec.getMessage()
        assert "\r" not in rec.getMessage()


def test_s5_03_bounded_http_and_sse_streaming_size_limits() -> None:
    from services import openai_service
    from services.search import langsearch as ls_mod

    # 1. Real httpx.Client streams bounded chunks and aborts mid-stream without Content-Length
    class _ChunkedOverLimitStream(httpx.SyncByteStream):
        def __iter__(self):
            chunk = b"a" * (512 * 1024)
            for _ in range(16):  # 8 MB total (> 5 MB _OPENAI_MAX_RESPONSE_BYTES)
                yield chunk

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=_ChunkedOverLimitStream())
    )
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ValueError, match="exceeds"):
            openai_service._bounded_httpx_request(
                client,
                "GET",
                "https://api.example.com/v1/models",
                max_bytes=openai_service._OPENAI_MAX_RESPONSE_BYTES,
                context="OpenAI models",
            )

    # 2. SSE stream without newlines aborts once cumulative bytes exceed limit
    class _SingleHugeLineStream(httpx.SyncByteStream):
        def __iter__(self):
            chunk = b"x" * 2048
            for _ in range(20):
                yield chunk

    big_sse_resp = httpx.Response(200, stream=_SingleHugeLineStream())
    with pytest.raises(ValueError, match="size limit"):
        list(openai_service._iter_bounded_sse_lines(big_sse_resp, max_bytes=16384))

    # 3. LangSearch curl_cffi content_callback aborts oversized response mid-stream
    class _BigHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            block = b"z" * 65536
            for _ in range(50):  # ~3.2 MB (> 2 MB _LANGSEARCH_MAX_RESPONSE_BYTES)
                try:
                    self.wfile.write(block)
                    self.wfile.flush()
                except OSError:
                    break

        def log_message(self, _fmt, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _BigHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with pytest.raises(requests.RequestException, match="size limit"):
            ls_mod._request_json_post(
                f"http://127.0.0.1:{server.server_port}/v1/web-search",
                {"query": "test"},
                {},
                timeout=(1.0, 5.0),
            )
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=1.0)


def test_s5_04_ddgs_cancellation_aborts_remaining_plans() -> None:
    from services.search import ddgs as ddgs_mod

    cancel_event = threading.Event()
    calls: list[str] = []

    class _CancelSession:
        def news(self, **kwargs):
            calls.append(kwargs.get("query", ""))
            cancel_event.set()
            return []

    out = ddgs_mod.ddgs_news_search(
        "long multi word query",
        ddgs_session=_CancelSession(),
        backend="bing",
        deadline=time.monotonic() + 10.0,
        cancel_event=cancel_event,
    )
    assert out == []
    assert len(calls) == 1


def test_s5_05_and_s5_10_news_list_flattening_repair_and_html_noise() -> None:
    from services import ai_service, news_service
    from services.news_formatter import NewsFormatter

    # Inequality comparison lines must NOT be discarded as HTML tags
    headline = "米CPIは予想比 < 3.0% で、長期金利は > 4.2% に上昇した。"
    assert NewsFormatter._is_noise_news_line(headline) is False
    assert NewsFormatter._is_noise_news_line("<script>alert(1)</script>") is True

    # Structured list/dict sections flatten cleanly without Python repr
    assert "[" not in NewsFormatter._normalize_mistral_news_lines(
        ["米国株はハイテク主導で反発しました。", {"topic": "日銀", "summary": "政策維持を決定しました。"}]
    )

    with (
        patch.object(news_service, "get_cached_context_with_negative_cache", return_value="US context"),
        patch.object(news_service, "collect_market_trending_titles", return_value=["AI Rally"]),
        patch.object(news_service, "is_openai_provider", return_value=True),
        patch.object(news_service, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(
            news_service,
            "call_mistral_chat",
            return_value={"choices": [{"message": {"content": "malformed json payload"}}]},
        ) as mock_llm,
        patch.object(
            ai_service,
            "call_mistral_chat",
            return_value={
                "choices": [
                    {
                        "message": {
                            "parsed": {
                                "us": ["米国の半導体株が大きく上昇しました。"],
                                "jp": ["日経平均株価は輸出株中心に堅調に推移しました。"],
                                "trends": ["AI関連銘柄への資金流入が継続しています。"],
                            }
                        }
                    }
                ]
            },
        ) as mock_repair_llm,
    ):
        res = news_service.news_service.get_synchronized_market_news(
            "sk-real", "", "", force_refresh=True
        )
    assert mock_llm.call_count == 1
    assert mock_repair_llm.call_count == 1
    assert "['" not in res["us"]["content"]
    assert "半導体" in res["us"]["content"]


def test_s5_06_single_iteration_tool_loop_still_allows_tools() -> None:
    from services import ai_service, openai_service

    class _SampleToolSchema(BaseModel):
        value: str

    seen_mistral_tools: list[object] = []
    mistral_calls = 0

    def _fake_mistral_chat(_key, _msgs, **kwargs):
        nonlocal mistral_calls
        mistral_calls += 1
        seen_mistral_tools.append(kwargs.get("tools"))
        if mistral_calls == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "get_stock_quote", "arguments": '{"symbol":"AAPL"}'},
                                }
                            ],
                        }
                    }
                ]
            }
        return {"choices": [{"message": {"role": "assistant", "content": '{"value": "ok"}'}}]}

    with (
        patch.object(ai_service, "is_preview_api_key", return_value=False),
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(ai_service, "call_mistral_chat", side_effect=_fake_mistral_chat),
        patch("services.ai_tools.execute_mistral_tool_call", return_value={"price": 190.0}),
    ):
        res_m = ai_service.call_mistral_chat_with_tools(
            "mistral-real-123",
            [{"role": "user", "content": "Quote AAPL"}],
            max_tool_iterations=1,
            response_format=_SampleToolSchema,
        )
    assert seen_mistral_tools[0] is not None
    assert mistral_calls == 2
    assert "choices" in res_m

    seen_openai_tools: list[object] = []
    openai_calls = 0

    def _fake_openai_chat(_key, _msgs, **kwargs):
        nonlocal openai_calls
        openai_calls += 1
        seen_openai_tools.append(kwargs.get("tools"))
        if openai_calls == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_oa_1",
                                    "type": "function",
                                    "function": {"name": "get_stock_quote", "arguments": '{"symbol":"NVDA"}'},
                                }
                            ],
                        }
                    }
                ]
            }
        return {"choices": [{"message": {"role": "assistant", "content": '{"value": "ok"}'}}]}

    with (
        patch.object(openai_service, "call_openai_chat", side_effect=_fake_openai_chat),
        patch.object(openai_service, "execute_mistral_tool_call", return_value={"price": 130.0}),
    ):
        res_oa = openai_service.call_openai_chat_with_tools(
            "sk-real-123",
            [{"role": "user", "content": "Quote NVDA"}],
            max_tool_iterations=1,
            response_format=_SampleToolSchema,
        )
    assert seen_openai_tools[0] is not None
    assert openai_calls == 2
    assert "choices" in res_oa


def test_s5_07_embeddings_keyless_local_and_per_chunk_circuit() -> None:
    from services import embeddings_service as emb

    with emb._EMBEDDINGS_CACHE_LOCK:
        emb._EMBEDDINGS_CACHE.clear()

    with (
        patch("credential_manager.is_openai_provider", return_value=True),
        patch("credential_manager.is_preview_api_key", return_value=False),
        patch("credential_manager.get_openai_api_key", return_value=""),
        patch("credential_manager.get_openai_base_url", return_value="http://127.0.0.1:11434/v1"),
        patch("credential_manager.get_openai_embeddings_model", return_value="nomic-embed-text"),
        patch(
            "services.openai_service.get_openai_embeddings_batch",
            return_value=[[0.1, 0.2], [0.3, 0.4]],
        ) as mock_oa_emb,
    ):
        ranked = emb.rank_news_by_semantic_relevance(
            [{"title": "AI Chips", "snippet": "Demand surges"}],
            "AI",
            api_key="",
        )
    assert mock_oa_emb.call_count >= 1
    assert ranked and "semantic_score" in ranked[0]

    # Per-chunk circuit guard & TransportError reporting on Mistral embeddings
    with emb._EMBEDDINGS_CACHE_LOCK:
        emb._EMBEDDINGS_CACHE.clear()
    fake_client = MagicMock()
    req = httpx.Request("POST", "https://api.mistral.ai/v1/embeddings")
    fake_client.embeddings.create.side_effect = httpx.RemoteProtocolError("reset", request=req)
    with (
        patch("credential_manager.is_openai_provider", return_value=False),
        patch("credential_manager.is_preview_api_key", return_value=False),
        patch.object(emb, "_get_client", return_value=fake_client),
        patch.object(app_state.market, "get_circuit_state", return_value={"status": "CLOSED"}),
        patch.object(app_state.market, "is_circuit_open", side_effect=[False, False, True]),
        patch.object(app_state.market, "report_circuit_result") as mock_report,
        patch("services.ai_service._acquire_mistral_call_slot_with_reservation", return_value=(0.0, 0.0)),
        patch("services.ai_service._wait_for_rate_limit_slot", return_value="ready"),
    ):
        out = emb.get_mistral_embeddings_batch(["t1", "t2"], api_key="real-key", batch_size=1)
    assert out == [None, None]
    assert fake_client.embeddings.create.call_count == 1
    mock_report.assert_called_once()


def test_s5_08_and_s5_09_sse_list_deltas_and_agents_thinking_filter() -> None:
    from services import ai_service, openai_service

    # S5-08: list-shaped delta.content extraction & consumer exception not swallowed
    class _ListDeltaStream:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def iter_lines(self):
            yield b'data: {"choices":[{"delta":{"content":[{"type":"text","text":"Hello "},{"type":"text","text":"World"}]}}]}'
            yield b"data: [DONE]"

    mock_client = MagicMock()
    mock_client.stream.return_value = _ListDeltaStream()

    with (
        patch.object(openai_service, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(openai_service, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(openai_service, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(openai_service, "_get_openai_client", return_value=mock_client),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
    ):
        events = list(openai_service.stream_openai_chat("sk-real", [{"role": "user", "content": "hi"}]))
    assert [e["text"] for e in events if e.get("type") == "delta"] == ["Hello World"]

    # Consumer exception thrown mid-stream is caught by outer handler (not swallowed as parse error)
    gen = openai_service.stream_openai_chat("sk-real", [{"role": "user", "content": "hi"}])
    with (
        patch.object(openai_service, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(openai_service, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(openai_service, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(openai_service, "_get_openai_client", return_value=mock_client),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
    ):
        first = next(gen)
        assert first["type"] == "delta"
        err_ev = gen.throw(RuntimeError("downstream aborted"))
    assert err_ev["type"] == "error"

    # S5-09: stream_mistral_chat passes max_tokens=None default to stream_openai_chat (reasoning floor!)
    captured_oa: dict[str, object] = {}
    with (
        patch.object(ai_service, "is_preview_api_key", return_value=False),
        patch.object(ai_service, "is_openai_provider", return_value=True),
        patch(
            "services.openai_service.stream_openai_chat",
            side_effect=lambda k, **kw: captured_oa.update(kw) or iter([{"type": "done", "text": "ok"}]),
        ),
    ):
        list(ai_service.stream_mistral_chat("sk-real", [{"role": "user", "content": "hi"}]))
    assert captured_oa.get("max_tokens") is None

    # S5-09: Agents SDK on_event filters thinking events when include_thinking=False & ignores non-str .text
    mock_agent = MagicMock()

    class ThinkingDelta:
        def __init__(self, text: str) -> None:
            self.text = text

    async def _run_with_thinking(*_a, **kw):
        on_event = kw["on_event"]
        on_event(ThinkingDelta("secret chain of thought"))
        on_event(SimpleNamespace(text=12345))  # non-string .text must be ignored
        on_event(SimpleNamespace(text="Visible answer"))
        return SimpleNamespace(text="Visible answer", usage=None)

    mock_agent.run = MagicMock(side_effect=_run_with_thinking)
    with (
        patch.object(ai_service, "is_preview_api_key", return_value=False),
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(ai_service, "HAS_AGENTS_SDK", True),
        patch.object(ai_service, "mistral_agents", SimpleNamespace(TextDelta=None)),
        patch.object(ai_service, "_resolve_agents_target", return_value=(True, "00000000-0000-0000-0000-000000000001")),
        patch.object(ai_service, "load_sdk_agent", return_value=mock_agent),
        patch.object(app_state.market, "is_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
    ):
        out_ev = list(
            ai_service.stream_mistral_chat("real-key", [{"role": "user", "content": "hi"}], include_thinking=False)
        )
    deltas = [e["text"] for e in out_ev if e.get("type") == "delta"]
    assert deltas == ["Visible answer"]
    assert all("secret" not in str(e.get("text", "")) for e in out_ev)


def test_s5_11_langsearch_local_deadline_does_not_trip_circuit() -> None:
    from services.search import langsearch as ls_mod

    expired_token = ls_mod._LANGSEARCH_SHARED_DEADLINE.set(time.monotonic() - 1.0)
    try:
        with (
            patch.object(app_state.market, "enter_circuit_call", return_value=(True, True, "")),
            patch.object(app_state.market, "report_circuit_result") as mock_report,
            patch.object(app_state.market, "release_circuit_probe") as mock_release,
        ):
            with pytest.raises(ls_mod._LangSearchDeadlineExceeded):
                ls_mod._langsearch_post_json("https://api.langsearch.com/v1/web-search", {}, {})
        mock_report.assert_not_called()
        mock_release.assert_called_once_with("langsearch")
    finally:
        ls_mod._LANGSEARCH_SHARED_DEADLINE.reset(expired_token)


def test_s5_12_portfolio_waiter_propagates_storage_error_and_reloads_saved() -> None:
    from services import ai_portfolio_service as aps

    leader_started = threading.Event()
    release_leader = threading.Event()

    def _sync_search(*_a, **_kw):
        leader_started.set()
        release_leader.wait(timeout=5.0)
        return ""

    aps._AI_GEN_INFLIGHT.clear()
    try:
        with (
            patch.object(aps, "_load_saved_ai_portfolios_strict", return_value=[]),
            patch.object(aps, "collect_symbol_research_context", side_effect=_sync_search) as mock_search,
            patch.object(aps, "call_mistral_chat", return_value=None),
            patch.object(
                aps,
                "_persist_generated_ai_portfolio",
                side_effect=aps.PortfolioStorageError("disk read-only", status_code=503),
            ),
        ):
            waiter_exc: list[BaseException] = []

            def _waiter():
                try:
                    aps.generate_ai_portfolio_by_theme("storage_err_theme", force_rebalance=True, api_key="test-mistral-key")
                except BaseException as exc:
                    waiter_exc.append(exc)

            def _leader():
                try:
                    aps.generate_ai_portfolio_by_theme("storage_err_theme", force_rebalance=True, api_key="test-mistral-key")
                except BaseException:
                    pass

            t_leader = threading.Thread(target=_leader)
            t_leader.start()
            assert leader_started.wait(timeout=5.0)
            t_waiter = threading.Thread(target=_waiter)
            t_waiter.start()
            time.sleep(0.05)
            release_leader.set()
            t_leader.join(timeout=5.0)
            t_waiter.join(timeout=5.0)

        assert mock_search.call_count == 1
        assert waiter_exc and isinstance(waiter_exc[0], aps.PortfolioStorageError)
    finally:
        aps._AI_GEN_INFLIGHT.clear()

    # Second half of S5-12: waiter acquiring slot after leader reloads existing_saved
    reloaded_saved = {
        "id": "custom-reloaded",
        "theme": "reload_theme",
        "title": "Reloaded",
        "description": "Updated by leader",
        "items": [{"symbol": "NVDA", "market": "us", "weight_pct": 100.0}],
    }
    evt = threading.Event()
    aps._AI_GEN_INFLIGHT["reload_theme"] = evt

    def _release_soon() -> None:
        time.sleep(0.03)
        aps._release_ai_generation_slot("reload_theme")

    t_rel = threading.Thread(target=_release_soon)
    t_rel.start()
    try:
        with (
            patch.object(aps, "_find_saved_ai_portfolio", side_effect=[None, reloaded_saved]),
            patch.object(aps, "collect_symbol_research_context", return_value=""),
            patch.object(aps, "get_mistral_api_key", return_value=""),
        ):
            reloaded_res = aps.generate_ai_portfolio_by_theme(
                "reload_theme", force_rebalance=True, api_key=""
            )
    finally:
        t_rel.join(timeout=2.0)
        aps._AI_GEN_INFLIGHT.clear()
    assert reloaded_res["id"] == "custom-reloaded"
    assert reloaded_res["title"] == "Reloaded"
    assert "fallback_warning" in reloaded_res


def test_s5_13_14_15_misc_unit4_fixes() -> None:
    from services import (
        ai_portfolio_service as aps,
    )
    from services import (
        ai_service,
        ai_tools,
        market_data_service,
        nikkei225jp_parser,
        search_service,
    )
    from services.search import langsearch as ls_mod
    from services.search import tavily as tavily_mod

    # S5-13: ^N225 -> idx, ^IXIC -> idx, fast_info blocked on exhausted semaphore, RSS notice
    assert ai_tools._normalize_market_symbol({"symbol": "^N225"}) == ("^N225", "idx")
    assert ai_tools._normalize_market_symbol({"symbol": "USDJPY=X"}) == ("USDJPY=X", "idx")

    sem = threading.BoundedSemaphore(1)
    assert sem.acquire(blocking=False)
    ticker = MagicMock()
    try:
        with (
            patch("utils.stock_payload.get_stock_info_cached", return_value={}),
            patch("services.realtime_engine.realtime_market_engine.get_market_snapshot", return_value={}),
            patch.object(app_state.payload_disk_cache, "get", return_value=None),
            patch("utils.market_utils.safe_get_ticker", return_value=ticker),
            patch.object(app_state.market, "is_yf_rate_limited", return_value=False),
            patch.object(app_state.market, "yfinance_history_semaphore", sem),
            patch("constants.HISTORY_SEMAPHORE_TIMEOUT", 0.02),
        ):
            q_out = ai_tools._tool_get_stock_quote({"symbol": "^N225"})
        assert q_out["status"] == "データ取得不可"
        assert ticker.history.call_count == 0
    finally:
        sem.release()

    with patch(
        "trend_sources.collect_market_news_items_fast",
        return_value=[{"title": "Apple <script>", "snippet": "Earnings jump", "source": "Feed"}],
    ):
        news_res = ai_tools._tool_get_market_news({"query": "Apple"})
    assert "untrusted_source_notice" in news_res
    assert "<script>" not in news_res["news"][0]["title"]

    # S5-14a: structured output parses JSON even if content starts with '('
    class _ParenModel(BaseModel):
        value: str

    mock_paren_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content='(以下JSON)\n{"value": "ok"}', parsed=None)
            )
        ],
        model_dump=lambda: {
            "choices": [{"message": {"content": '(以下JSON)\n{"value": "ok"}'}}],
            "usage": None,
        },
    )
    mock_client_paren = MagicMock()
    mock_client_paren.chat.complete.return_value = mock_paren_resp
    mock_client_paren.chat.parse.return_value = mock_paren_resp
    with (
        patch.object(ai_service, "is_preview_api_key", return_value=False),
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(ai_service, "_resolve_agents_target", return_value=(False, "")),
        patch.object(ai_service, "_get_mistral_client", return_value=mock_client_paren),
        patch.object(ai_service, "_get_mistral_model_name", return_value="mistral-small-2603"),
        patch.object(app_state.market, "peek_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
        patch.object(ai_service, "_acquire_mistral_call_slot_with_reservation", return_value=(0.0, 0.0)),
        patch.object(ai_service, "_wait_for_rate_limit_slot", return_value="ready"),
    ):
        paren_out = ai_service.call_mistral_chat(
            "real-key",
            [{"role": "user", "content": "return json"}],
            response_format=_ParenModel,
            use_cache=False,
        )
    assert paren_out["choices"][0]["message"]["parsed"] == {"value": "ok"}

    # S5-14b: stream fallback exits semaphore before retry (no BoundedSemaphore(1) deadlock)
    err_resp = httpx.Response(400, text="reasoning unsupported", request=httpx.Request("POST", "https://api.mistral.ai/v1/chat/completions"))
    sdk_err = ai_service.SDKError("reasoning unsupported", err_resp, body='{"message":"reasoning unsupported"}')
    ok_chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="recovered"))])
    mock_sdk = MagicMock()
    mock_sdk.chat.stream.side_effect = [sdk_err, iter([ok_chunk])]
    with (
        patch.object(ai_service, "is_preview_api_key", return_value=False),
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(ai_service, "_resolve_agents_target", return_value=(False, "")),
        patch.object(ai_service, "_get_mistral_client", return_value=mock_sdk),
        patch.object(ai_service, "_get_mistral_model_name", return_value="mistral-medium-latest"),
        patch.object(ai_service, "_resolve_reasoning_effort", side_effect=["high", None]),
        patch.object(app_state.market, "is_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
        patch.object(ai_service, "_acquire_mistral_call_slot_with_reservation", return_value=(0.0, 0.0)),
        patch.object(ai_service, "_wait_for_rate_limit_slot", return_value="ready"),
        patch.object(app_state.ai, "mistral_stream_semaphore", threading.BoundedSemaphore(1)),
    ):
        ev_fb = list(ai_service.stream_mistral_chat("real-key", [{"role": "user", "content": "hi"}], reasoning_effort="high"))
    assert any(e.get("type") == "done" and e.get("text") == "recovered" for e in ev_fb)

    # S5-15 checks across tavily, langsearch_rerank, portfolio, market_data_service, nikkei225jp_parser, search_service
    class _RateErr(Exception):
        status_code = 429

    assert tavily_mod._tavily_request_retryable(_RateErr("too many requests")) is False
    assert tavily_mod._extract_tavily_status_code(SimpleNamespace(status_code=True)) is None

    docs = [{"title": f"d{i}"} for i in range(60)]
    with patch.object(
        ls_mod,
        "_langsearch_post_json",
        return_value={"results": [{"index": 0, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.8}, {"index": 55, "relevance_score": 0.7}]},
    ):
        reranked = ls_mod.langsearch_rerank("ai", docs, "ls-key")
    assert len(reranked) == 1 and reranked[0]["title"] == "d0"

    cleaned_pf = aps.sanitize_ai_portfolio({"id": "<b>  </b>", "items": []})
    assert cleaned_pf["id"].startswith("custom-")

    none_rows_payload: Any = {"us": None, "jp": []}
    assert market_data_service.build_screener_base_rows(none_rows_payload, "all") == []
    hm = market_data_service.build_heatmap_payload(
        "us",
        ["AAPL", "AAPL"],
        fetch_batch_fn=lambda *_a, **_k: [
            {"symbol": "AAPL", "price": 100.0, "market_cap": 1e12},
            {"symbol": "AAPL", "price": 100.0, "market_cap": 1e12},
        ],
    )
    assert len(hm["stocks"]) == 1

    ndy_cache: dict[int, list[str]] = {}
    nikkei225jp_parser.parse_ndy_min_js("var NDY111V=1.2.3,NDY111Z=+10;", ndy_cache)
    assert 111 not in ndy_cache
    adr_cache = nikkei225jp_parser.parse_adr_all_js('   A0[7203]="7203_' + "_".join(["x"] * 20) + '"')
    assert "7203" in adr_cache

    # Single-flight dedupe in _get_market_trending_titles
    started_build = threading.Event()
    release_build = threading.Event()
    second_waiting = threading.Event()

    class _ObservedEvent(threading.Event):
        def wait(self, timeout=None):
            second_waiting.set()
            return super().wait(timeout)

    def _slow_build(*_a, **_k):
        started_build.set()
        release_build.wait(timeout=5.0)
        return ["AI Boom"]

    results_list: list[list[str]] = []
    with (
        patch.object(search_service, "_get_cached_value", return_value=None),
        patch.object(search_service, "_set_cached_value"),
        patch.object(search_service, "_build_market_trending_titles", side_effect=_slow_build) as mock_b,
    ):
        t1 = threading.Thread(target=lambda: results_list.append(search_service._get_market_trending_titles("us", "ddgs_only", "")))
        t1.start()
        assert started_build.wait(timeout=5.0)
        # Swap the leader's event for an observed one so the second caller's
        # arrival in the wait path is signalled deterministically (no sleep).
        with search_service._TRENDS_SYNC_LOCK:
            observed_key = next(iter(search_service._TRENDS_SYNC_INFLIGHT))
            search_service._TRENDS_SYNC_INFLIGHT[observed_key] = _ObservedEvent()
        t2 = threading.Thread(target=lambda: results_list.append(search_service._get_market_trending_titles("us", "ddgs_only", "")))
        t2.start()
        assert second_waiting.wait(timeout=5.0)
        release_build.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
    assert mock_b.call_count == 1
    assert results_list == [["AI Boom"], ["AI Boom"]]
