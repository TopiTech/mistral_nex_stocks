"""Tests for OpenAI-compatible API stability improvements."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
from pydantic import BaseModel

from app_state import app_state
from services import openai_service as os_mod


def _reset_openai_circuit() -> None:
    app_state.market.report_circuit_result("openai_compatible", success=True)
    app_state.market.release_circuit_probe("openai_compatible")


class _DummyAnalysis(BaseModel):
    summary: str
    score: int


def test_call_openai_chat_retries_transient_429_and_503_with_backoff() -> None:
    """call_openai_chat retries transient 429/503 responses and succeeds on recovery."""
    _reset_openai_circuit()
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    resp_429 = httpx.Response(429, request=req, headers={"Retry-After": "1"}, text="rate limit")
    resp_503 = httpx.Response(503, request=req, text="overloaded")
    resp_200 = httpx.Response(
        200,
        request=req,
        json={"choices": [{"message": {"role": "assistant", "content": "recovered"}}]},
    )

    fake_client = MagicMock()
    fake_client.post.side_effect = [resp_429, resp_503, resp_200]
    sleeps: list[float] = []

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
        patch.object(os_mod.time, "sleep", side_effect=sleeps.append),
    ):
        res = os_mod.call_openai_chat(
            "sk-test",
            [{"role": "user", "content": "hello"}],
            use_cache=False,
        )

    assert "error" not in res
    assert res["choices"][0]["message"]["content"] == "recovered"
    assert fake_client.post.call_count == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 1.0
    _reset_openai_circuit()


def test_call_openai_chat_retries_transient_timeout_and_records_single_circuit_failure() -> None:
    """Exhausted timeout retries report only a single circuit failure."""
    _reset_openai_circuit()
    fake_client = MagicMock()
    fake_client.post.side_effect = httpx.ConnectTimeout("timed out")

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
        patch.object(os_mod.time, "sleep"),
        patch.object(app_state.market, "report_circuit_result") as mock_circuit,
    ):
        res = os_mod.call_openai_chat(
            "sk-test",
            [{"role": "user", "content": "hello"}],
            use_cache=False,
        )

    assert res["error"]["status_code"] == 504
    assert fake_client.post.call_count == os_mod._OPENAI_TRANSIENT_MAX_RETRIES + 1
    mock_circuit.assert_called_once_with("openai_compatible", success=False)
    _reset_openai_circuit()


def test_call_openai_chat_multi_step_400_parameter_fallback() -> None:
    """Sequential 400 rejections (tools -> response_format -> temperature) are stripped cleanly."""
    _reset_openai_circuit()
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    resp_err_tools = httpx.Response(400, request=req, text="tools are not supported by this model")
    resp_err_rf = httpx.Response(400, request=req, text="response_format json_object unsupported")
    resp_err_temp = httpx.Response(400, request=req, text="temperature is not supported")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={"choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}]},
    )

    sent_payloads: list[dict] = []

    def _fake_post(url, json=None, headers=None):
        sent_payloads.append(dict(json or {}))
        return [resp_err_tools, resp_err_rf, resp_err_temp, resp_ok][len(sent_payloads) - 1]

    fake_client = MagicMock()
    fake_client.post.side_effect = _fake_post

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="custom-model"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
    ):
        res = os_mod.call_openai_chat(
            "sk-test",
            [{"role": "user", "content": "analyze AAPL"}],
            tools=[{"type": "function", "function": {"name": "noop", "parameters": {}}}],
            tool_choice="auto",
            response_format={"type": "json_object"},
            temperature=0.3,
            use_cache=False,
        )

    assert "error" not in res
    assert len(sent_payloads) == 4
    assert "tools" in sent_payloads[0]
    assert "tools" not in sent_payloads[1] and "response_format" in sent_payloads[1]
    assert "response_format" not in sent_payloads[2] and "temperature" in sent_payloads[2]
    assert "temperature" not in sent_payloads[3]
    # Also verify "json" word was injected into messages for json_object response_format
    assert any("json" in str(m.get("content", "")).lower() for m in sent_payloads[0]["messages"])
    _reset_openai_circuit()


def test_call_openai_chat_tool_choice_only_fallback_keeps_tools() -> None:
    """When provider rejects only tool_choice, tools remain attached on retry."""
    _reset_openai_circuit()
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    resp_err = httpx.Response(400, request=req, text="tool_choice parameter is not supported")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={"choices": [{"message": {"role": "assistant", "content": "done"}}]},
    )
    sent_payloads: list[dict] = []

    def _fake_post(url, json=None, headers=None):
        sent_payloads.append(dict(json or {}))
        return [resp_err, resp_ok][len(sent_payloads) - 1]

    fake_client = MagicMock()
    fake_client.post.side_effect = _fake_post

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="custom-model"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
    ):
        res = os_mod.call_openai_chat(
            "sk-test",
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "noop", "parameters": {}}}],
            tool_choice="auto",
            use_cache=False,
        )

    assert "error" not in res
    assert len(sent_payloads) == 2
    assert "tool_choice" not in sent_payloads[1]
    assert "tools" in sent_payloads[1]
    _reset_openai_circuit()


def test_extract_and_parse_openai_json_handles_uppercase_think_and_trailing_comma() -> None:
    """JSON extraction strips case-insensitive thinking tags and salvages trailing commas."""
    raw = '<THINK>internal chain of thought</THINK>\n```JSON\n{"summary": "bullish", "score": 85,}\n```'
    parsed, _ = os_mod._extract_and_parse_openai_json(raw, pydantic_cls=_DummyAnalysis)
    assert parsed == {"summary": "bullish", "score": 85}


def test_call_openai_chat_normalizes_structured_reasoning_fallback() -> None:
    """Structured list/dict reasoning fallback is normalized to plain text in msg['content']."""
    _reset_openai_circuit()
    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    resp_ok = httpx.Response(
        200,
        request=req,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning": [{"type": "text", "text": "Fallback answer"}],
                    }
                }
            ]
        },
    )
    fake_client = MagicMock()
    fake_client.post.return_value = resp_ok

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="deepseek-reasoner"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
    ):
        res = os_mod.call_openai_chat(
            "sk-test",
            [{"role": "user", "content": "hi"}],
            use_cache=False,
        )

    assert res["choices"][0]["message"]["content"] == "Fallback answer"
    _reset_openai_circuit()


def test_stream_openai_chat_splits_inline_think_tags_across_chunk_boundaries() -> None:
    """Inline <think>...</think> tags split across SSE chunks are hidden when include_thinking=False
    and emitted as thinking events when include_thinking=True."""
    _reset_openai_circuit()
    sse_lines = [
        'data: {"choices":[{"delta":{"content":"<thi"}}]}',
        'data: {"choices":[{"delta":{"content":"nk>secret thought</th"}}]}',
        'data: {"choices":[{"delta":{"content":"ink>Visible answer"}}]}',
        "data: [DONE]",
    ]

    class _FakeStream:
        def __init__(self) -> None:
            self.status_code = 200
            self.headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_lines(self):
            yield from sse_lines

        def close(self):
            pass

    fake_client = MagicMock()
    fake_client.stream.side_effect = lambda *a, **kw: _FakeStream()

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="deepseek-r1"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
    ):
        events_hidden = list(
            os_mod.stream_openai_chat(
                "sk-test",
                [{"role": "user", "content": "hi"}],
                include_thinking=False,
            )
        )
        events_shown = list(
            os_mod.stream_openai_chat(
                "sk-test",
                [{"role": "user", "content": "hi"}],
                include_thinking=True,
            )
        )

    hidden_text = "".join(e["text"] for e in events_hidden if e["type"] == "delta")
    assert hidden_text == "Visible answer"
    assert not any(e["type"] == "thinking" for e in events_hidden)

    shown_thinking = "".join(e["text"] for e in events_shown if e["type"] == "thinking")
    shown_delta = "".join(e["text"] for e in events_shown if e["type"] == "delta")
    assert shown_thinking == "secret thought"
    assert shown_delta == "Visible answer"
    _reset_openai_circuit()


def test_stream_openai_chat_retries_pre_stream_503() -> None:
    """stream_openai_chat retries transient 503 before any SSE chunks are emitted."""
    _reset_openai_circuit()

    class _FakeStream:
        def __init__(self, status_code: int, lines: list[str] | None = None):
            self.status_code = status_code
            self.headers: dict[str, str] = {}
            self._lines = lines or []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_lines(self):
            yield from self._lines

        def close(self):
            pass

    attempts = [
        _FakeStream(503),
        _FakeStream(
            200,
            [
                'data: {"choices":[{"delta":{"content":"OK"}}]}',
                "data: [DONE]",
            ],
        ),
    ]
    fake_client = MagicMock()
    fake_client.stream.side_effect = attempts

    with (
        patch.object(os_mod, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(os_mod, "_get_openai_client", return_value=fake_client),
        patch.object(os_mod.time, "sleep"),
    ):
        events = list(os_mod.stream_openai_chat("sk-test", [{"role": "user", "content": "hi"}]))

    assert fake_client.stream.call_count == 2
    assert any(e["type"] == "done" and e["text"] == "OK" for e in events)
    _reset_openai_circuit()


def test_call_openai_chat_with_tools_skips_extra_roundtrip_when_already_valid_json() -> None:
    """When direct answer already satisfies Pydantic response_format, avoid extra formatting call."""
    direct_resp = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps({"summary": "strong", "score": 90}),
                }
            }
        ]
    }
    with patch.object(os_mod, "call_openai_chat", return_value=direct_resp) as mock_chat:
        res = os_mod.call_openai_chat_with_tools(
            "sk-test",
            [{"role": "user", "content": "analyze"}],
            response_format=_DummyAnalysis,
        )

    assert mock_chat.call_count == 1
    assert res["choices"][0]["message"]["parsed"] == {"summary": "strong", "score": 90}


def test_verify_openai_connection_accepts_models_key_and_root_list() -> None:
    """verify_openai_connection handles Ollama-style {'models': [...]} and root list payloads."""
    req = httpx.Request("GET", "https://api.example.com/v1/models")
    resp_ollama = httpx.Response(
        200,
        request=req,
        json={"models": [{"name": "qwen2.5:14b"}, {"model": "llama3.2"}]},
    )
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = resp_ollama

    with (
        patch.object(os_mod, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(os_mod, "_create_httpx_client", return_value=fake_client),
        patch.object(os_mod, "get_openai_model", return_value="qwen2.5:14b"),
    ):
        res = os_mod.verify_openai_connection("https://api.example.com/v1", "sk-test")

    assert res["ok"] is True
    assert res["models"] == ["llama3.2", "qwen2.5:14b"]
    assert res["configured_model_available"] is True


def test_parse_stream_error_status_accepts_numeric_strings_and_never_raises() -> None:
    """In-band stream error statuses: valid strings parse, hostile ones fall back.

    str.isdigit() is True for non-ASCII digits such as the superscript two,
    which int() rejects, and int() itself raises on digit strings beyond the
    conversion limit; this helper is called directly in the stream loop, so a
    ValueError would abort the whole SSE response.
    """
    assert os_mod._parse_stream_error_status({"status": " 503 "}) == 503
    assert os_mod._parse_stream_error_status({"status_code": "400"}) == 400
    assert os_mod._parse_stream_error_status({"status": 429}) == 429
    assert os_mod._parse_stream_error_status({"status": "\u00b2"}) == 502
    assert os_mod._parse_stream_error_status({"status": "9" * 5000}) == 502
    assert os_mod._parse_stream_error_status({"status": "200"}) == 502
    assert os_mod._parse_stream_error_status({"status": True}) == 502
