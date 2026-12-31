"""
services/openai_service.py - OpenAI-compatible API LLM Provider (Beta).

Provides support for standard OpenAI REST API endpoints (/v1/chat/completions,
/v1/models, /v1/embeddings) for compatibility with OpenAI official, Ollama,
Groq, DeepSeek, OpenRouter, vLLM, LM Studio, etc.

Note:
  This is a BETA feature. The application is primarily optimized for Mistral AI API.
  Prompts and tool definitions are tuned for Mistral, though this compatibility
  layer ensures all AI features work reliably across compliant OpenAI endpoints.
"""

import copy
import hashlib
import json
import logging
import math
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from flask import current_app, g, has_app_context
from pydantic import BaseModel

from app_state import app_state
from constants import (
    MAX_TOOL_ITERATIONS,
    MISTRAL_API_TIMEOUT_SEC,
    OPENAI_MAX_TOKENS_CEIL,
    OPENAI_MAX_TOKENS_DEFAULT,
    OPENAI_REASONING_MIN_TOKENS,
)
from credential_manager import (
    get_openai_base_url,
    get_openai_embeddings_model,
    get_openai_model,
    is_preview_api_key,
)
from services.ai_tools import MISTRAL_FINANCIAL_TOOLS, execute_mistral_tool_call
from services.preview_responses import build_preview_chat_response, build_preview_stream_events
from utils.networking import normalize_chart_image_url, validate_outbound_base_url
from utils.normalization import is_bool_like
from utils.text_utils import _sanitize_error_message
from utils.text_utils import json_safe_tool_value as _json_safe_tool_value
from utils.text_utils import sanitize_prompt_text as _sanitize_prompt_text
from utils.threading import DaemonThreadPoolExecutor
from utils.validators import (
    _reject_nonfinite,
    _reject_nonfinite_float,
    build_assistant_text_message,
    extract_chat_content,
    extract_json_payload,
    strip_trailing_commas,
)

_REAL_TIME_SLEEP = time.sleep


def _sleep_interruptible(delay: float) -> bool:
    """Sleep for delay seconds, returning True if shutdown_event was set."""
    if time.sleep is not _REAL_TIME_SLEEP:
        time.sleep(delay)
        return app_state.execution.shutdown_event.is_set()
    return app_state.execution.shutdown_event.wait(delay)


def _safe_base_url_for_log(base_url: str) -> str:
    """Return scheme/host/path only; never log userinfo, query, or fragment."""
    try:
        raw = str(base_url or "")
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            try:
                hostname = parsed.hostname
                port = parsed.port
            except ValueError:
                hostname = None
                port = None
            if hostname:
                host = f"[{hostname}]" if ":" in hostname else hostname
                host_port = f"{host}:{port}" if port is not None else host
            else:
                host_port = parsed.netloc.rsplit("@", 1)[-1]
            return f"{parsed.scheme}://{host_port}{parsed.path}"
        clean = raw.split("?", 1)[0].split("#", 1)[0]
        return re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1", clean)
    except (TypeError, ValueError):
        return "[invalid-url]"


logger = logging.getLogger(__name__)

_OPENAI_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_OPENAI_MAX_ERROR_BYTES = 64 * 1024
_OPENAI_MAX_STREAM_BYTES = 10 * 1024 * 1024
_OPENAI_TRANSIENT_STATUS_CODES = frozenset({429, 502, 503, 504})
_OPENAI_TRANSIENT_MAX_RETRIES = 2
_OPENAI_RETRY_BASE_DELAY_SEC = 0.5
_OPENAI_RETRY_MAX_DELAY_SEC = 4.0
_OPENAI_4XX_FALLBACK_MAX_RETRIES = 4


def _parse_retry_after_seconds(headers: Any) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) bounded to retry max delay."""
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        raw = headers.get("retry-after")
    if not isinstance(raw, (int, float, str)) or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        sec = float(text)
        if math.isfinite(sec) and sec >= 0:
            return min(sec, _OPENAI_RETRY_MAX_DELAY_SEC)
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delta = (dt - datetime.now(UTC)).total_seconds()
            if math.isfinite(delta) and delta >= 0:
                return min(delta, _OPENAI_RETRY_MAX_DELAY_SEC)
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _compute_openai_retry_delay(attempt: int, headers: Any = None) -> float:
    """Compute bounded exponential backoff delay for transient OpenAI-compatible errors."""
    retry_after = _parse_retry_after_seconds(headers)
    if retry_after is not None:
        return retry_after
    base = _OPENAI_RETRY_BASE_DELAY_SEC * (2**attempt)
    return min(base, _OPENAI_RETRY_MAX_DELAY_SEC)


def _apply_openai_4xx_payload_fallback(
    payload: dict[str, Any],
    resp_text: str,
    *,
    model: str,
    status_code: int,
    allow_tools_drop: bool = True,
    has_tools: bool = False,
    tried_token_keys: set[str] | None = None,
) -> bool:
    """Mutate *payload* in-place to drop/swap a rejected parameter on HTTP 400/422.

    Returns True only when at least one parameter was actually modified so callers
    can safely loop up to ``_OPENAI_4XX_FALLBACK_MAX_RETRIES`` without spinning.
    """
    resp_text_lower = (resp_text[:_OPENAI_MAX_ERROR_BYTES]).lower()
    modified = False

    # 1. max_tokens / max_completion_tokens incompatibility
    token_reject_markers = (
        "unsupported",
        "not supported",
        "deprecated",
        "extra",
        "unknown",
        "not permitted",
        "unrecognized",
        "use 'max_completion_tokens'",
        'use "max_completion_tokens"',
        "use 'max_tokens'",
        'use "max_tokens"',
    )
    if (
        "max_tokens" in resp_text_lower or "max_completion_tokens" in resp_text_lower
    ) and any(marker in resp_text_lower for marker in token_reject_markers):
        if "max_tokens" in payload and (
            "max_completion_tokens" in resp_text_lower
            or "max_tokens" in resp_text_lower
        ):
            if tried_token_keys is not None:
                tried_token_keys.add("max_tokens")
            if tried_token_keys is not None and "max_completion_tokens" in tried_token_keys:
                logger.info(
                    "OpenAI model %s rejected both max_tokens and max_completion_tokens (HTTP %d). Dropping max_tokens.",
                    model,
                    status_code,
                )
                payload.pop("max_tokens", None)
            else:
                logger.info(
                    "OpenAI model %s rejected max_tokens (HTTP %d). Retrying with max_completion_tokens.",
                    model,
                    status_code,
                )
                payload["max_completion_tokens"] = payload.pop("max_tokens")
            modified = True
        elif "max_completion_tokens" in payload:
            if tried_token_keys is not None:
                tried_token_keys.add("max_completion_tokens")
            if tried_token_keys is not None and "max_tokens" in tried_token_keys:
                logger.info(
                    "OpenAI model %s rejected both max_completion_tokens and max_tokens (HTTP %d). Dropping max_completion_tokens.",
                    model,
                    status_code,
                )
                payload.pop("max_completion_tokens", None)
            else:
                logger.info(
                    "OpenAI model %s rejected max_completion_tokens (HTTP %d). Retrying with max_tokens.",
                    model,
                    status_code,
                )
                payload["max_tokens"] = payload.pop("max_completion_tokens")
            modified = True

    # 2. temperature rejected (e.g. o1/o3 only supports default temperature)
    if "temperature" in resp_text_lower and "temperature" in payload:
        logger.info(
            "OpenAI model %s rejected temperature (HTTP %d). Retrying without temperature.",
            model,
            status_code,
        )
        payload.pop("temperature", None)
        modified = True

    # 3. tool_choice / tools rejected
    if allow_tools_drop and has_tools:
        if "tool_choice" in resp_text_lower and "tool_choice" in payload and "tools" not in resp_text_lower.replace("tool_choice", ""):
            logger.info(
                "OpenAI model %s rejected tool_choice (HTTP %d). Retrying without tool_choice.",
                model,
                status_code,
            )
            payload.pop("tool_choice", None)
            modified = True
        elif "tool" in resp_text_lower and ("tools" in payload or "tool_choice" in payload):
            logger.info(
                "OpenAI model %s rejected tools (HTTP %d). Retrying without tools.",
                model,
                status_code,
            )
            payload.pop("tools", None)
            payload.pop("tool_choice", None)
            modified = True

    # 4. reasoning_effort rejected
    if "reasoning" in resp_text_lower and "reasoning_effort" in payload:
        logger.info(
            "OpenAI model %s rejected reasoning_effort (HTTP %d). Retrying without reasoning_effort.",
            model,
            status_code,
        )
        payload.pop("reasoning_effort", None)
        modified = True

    # 5. response_format rejected
    rf_reject_keywords = (
        "response_format",
        "response format",
        "json_schema",
        "json_object",
        "structured_output",
        "structured output",
        "json mode",
    )
    if (
        any(kw in resp_text_lower for kw in rf_reject_keywords)
        and "response_format" in payload
    ):
        logger.info(
            "OpenAI model %s rejected response_format (HTTP %d). Retrying without response_format.",
            model,
            status_code,
        )
        payload.pop("response_format", None)
        modified = True

    return modified


def _messages_contain_json_word(messages: list[Any]) -> bool:
    """Return True if any message text mentions 'json' (case-insensitive)."""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str) and "json" in content.lower():
            return True
        if isinstance(content, list):
            extracted = _extract_openai_delta_content(content)
            if "json" in extracted.lower():
                return True
    return False


def _ensure_json_word_in_messages(messages: list[Any]) -> list[Any]:
    """Ensure messages mention 'JSON' when response_format requests json_object.

    OpenAI and strict compatible gateways reject ``response_format={"type": "json_object"}``
    with HTTP 400 unless at least one message contains the word 'json'.
    """
    if _messages_contain_json_word(messages):
        return messages
    json_hint = "\n\n有効なJSONオブジェクト形式で回答してください。"
    updated: list[Any] = []
    injected = False
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "system" and not injected:
            new_m = dict(m)
            new_m["content"] = str(new_m.get("content", "")) + json_hint
            updated.append(new_m)
            injected = True
        else:
            updated.append(m)
    if not injected:
        updated.insert(
            0,
            {
                "role": "system",
                "content": "あなたは厳密なJSON出力アシスタントです。有効なJSONオブジェクト形式で回答してください。",
            },
        )
    return updated


class _InlineThinkingStreamSplitter:
    """Split inline ``<think>...</think>`` (and variants) from streamed content deltas.

    Handles tag boundaries split across arbitrary SSE chunks so reasoning models
    served via Ollama/vLLM/OpenRouter do not leak chain-of-thought into visible chat.
    """

    _OPEN_TAGS = ("<think>", "<thought>", "<thinking>", "<reasoning>")
    _CLOSE_TAGS = ("</think>", "</thought>", "</thinking>", "</reasoning>")
    _MAX_TAG_LEN = max(len(t) for t in _OPEN_TAGS + _CLOSE_TAGS)

    def __init__(self) -> None:
        self._in_thinking = False
        self._pending = ""

    def feed(self, text: str) -> list[tuple[str, str]]:
        """Consume a chunk and return ``[(kind, segment), ...]`` where kind is 'delta' or 'thinking'."""
        if not text:
            return []
        buf = self._pending + text
        self._pending = ""
        events: list[tuple[str, str]] = []

        while buf:
            lower_buf = buf.lower()
            tags = self._CLOSE_TAGS if self._in_thinking else self._OPEN_TAGS
            earliest_idx = -1
            matched_tag = ""
            for tag in tags:
                idx = lower_buf.find(tag)
                if idx != -1 and (earliest_idx == -1 or idx < earliest_idx):
                    earliest_idx = idx
                    matched_tag = tag

            if earliest_idx != -1:
                if earliest_idx > 0:
                    kind = "thinking" if self._in_thinking else "delta"
                    events.append((kind, buf[:earliest_idx]))
                self._in_thinking = not self._in_thinking
                buf = buf[earliest_idx + len(matched_tag) :]
                continue

            # Hold back a potential partial tag prefix at the tail (e.g. "<thi")
            hold = 0
            tail_limit = min(len(buf), self._MAX_TAG_LEN - 1)
            for size in range(tail_limit, 0, -1):
                suffix = lower_buf[-size:]
                if any(tag.startswith(suffix) for tag in tags):
                    hold = size
                    break
            if hold > 0:
                emit_part = buf[:-hold]
                self._pending = buf[-hold:]
            else:
                emit_part = buf
            if emit_part:
                kind = "thinking" if self._in_thinking else "delta"
                events.append((kind, emit_part))
            break

        return events

    def flush(self) -> list[tuple[str, str]]:
        """Flush any buffered partial tag text at stream end."""
        if not self._pending:
            return []
        rem = self._pending
        self._pending = ""
        kind = "thinking" if self._in_thinking else "delta"
        return [(kind, rem)]


def _enforce_openai_response_size(resp: Any, max_bytes: int, context: str) -> None:
    """Enforce bounded response bodies on real HTTP responses while staying mock-safe."""
    headers = getattr(resp, "headers", None)
    cl_raw = headers.get("Content-Length") if headers is not None and hasattr(headers, "get") else None
    if isinstance(cl_raw, (int, str)) and not isinstance(cl_raw, bool):
        try:
            if int(str(cl_raw).strip()) > max_bytes:
                raise ValueError(f"{context} response exceeds {max_bytes} bytes")
        except ValueError as exc:
            if "exceeds" in str(exc):
                raise
    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > max_bytes:
        raise ValueError(f"{context} response exceeds {max_bytes} bytes")


def _read_bounded_stream_error_text(stream: Any, max_bytes: int = _OPENAI_MAX_ERROR_BYTES) -> str:
    """Read an httpx error stream bounded by ``max_bytes``, staying mock-safe."""
    headers = getattr(stream, "headers", None)
    cl_raw = headers.get("Content-Length") if headers is not None and hasattr(headers, "get") else None
    if isinstance(cl_raw, (int, str)) and not isinstance(cl_raw, bool):
        try:
            if int(str(cl_raw).strip()) > max_bytes:
                return ""
        except ValueError:
            pass
    if isinstance(stream, httpx.Response) and hasattr(stream, "iter_bytes"):
        buf = bytearray()
        for chunk in stream.iter_bytes():
            if not isinstance(chunk, (bytes, bytearray)):
                continue
            remaining = max_bytes - len(buf)
            if remaining <= 0:
                break
            buf.extend(chunk[:remaining])
            if len(buf) >= max_bytes:
                break
        return buf.decode("utf-8", errors="replace")[:500]
    stream.read()
    raw_content = getattr(stream, "content", None)
    if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > max_bytes:
        return bytes(raw_content[:500]).decode("utf-8", errors="replace")
    raw_text = getattr(stream, "text", "")
    return raw_text[:500] if isinstance(raw_text, str) else ""


def _extract_openai_reasoning_text(value: Any) -> str:
    """Extract text from OpenAI-compatible reasoning fields (str, dict, or list)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "value", "content", "reasoning"):
            candidate = value.get(key)
            if candidate:
                extracted = _extract_openai_reasoning_text(candidate)
                if extracted:
                    return extracted
        return ""
    if isinstance(value, (list, tuple)):
        return "".join(_extract_openai_reasoning_text(item) for item in value)
    text_attr = getattr(value, "text", None)
    if isinstance(text_attr, str):
        return text_attr
    return ""


def _parse_stream_error_status(err_obj: Any) -> int:
    """Extract a valid HTTP error status (default 502) from an in-band SSE error object."""
    if isinstance(err_obj, dict):
        for key in ("status_code", "status", "code"):
            raw = err_obj.get(key)
            if isinstance(raw, int) and not isinstance(raw, bool) and 400 <= raw <= 599:
                return raw
            if isinstance(raw, str):
                stripped = raw.strip()
                # isdigit() accepts non-ASCII digits (e.g. superscript two)
                # that int() rejects, and int() refuses digit strings over
                # the interpreter's conversion limit, so guard the
                # conversion instead of letting ValueError escape.
                if stripped.isascii() and stripped.isdigit():
                    try:
                        parsed = int(stripped)
                    except ValueError:
                        continue
                    if 400 <= parsed <= 599:
                        return parsed
    return 502


def _normalize_openai_temperature(temperature: Any) -> float | None:
    """Validate and clamp OpenAI-compatible sampling temperature to [0.0, 2.0]."""
    if temperature is None:
        return None
    if is_bool_like(temperature):
        raise ValueError("temperature must be a finite number")
    try:
        temp_val = float(temperature)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("temperature must be a finite number") from exc
    if not math.isfinite(temp_val):
        raise ValueError("temperature must be finite (NaN/Inf rejected)")
    return max(0.0, min(temp_val, 2.0))


def _openai_response_has_content(data: Any) -> bool:
    """Return True when an OpenAI-compatible response contains usable content.

    Mirrors ``services.ai_service._response_has_content`` (A-1): empty
    responses must NOT be cached, otherwise a retry of the same request would
    hit the cache and replay the same empty result until the TTL expires.
    Defined locally because importing ai_service here would be circular
    (ai_service dispatches to this module).
    """
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return False
    # Provider bodies are untrusted: a 200 response may carry a string/list
    # where the Chat Completions schema requires an object. Treat that shape as
    # no content instead of raising AttributeError during post-processing.
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if isinstance(content, dict):
        return bool(content)
    if isinstance(content, list):
        return bool(_extract_openai_delta_content(content).strip())
    return bool(content and str(content).strip())


def _stream_error_event(message: str, status_code: int) -> dict[str, str | int]:
    """Build the only error envelope the streaming layer may emit.

    Provider response bodies are untrusted and may contain credentials or
    endpoint metadata.  Keeping the event construction here means a future
    stream path cannot attach a raw ``detail``/body field by accident: callers
    supply a public message and a status code, nothing else.
    """
    return {
        "type": "error",
        "message": message,
        "status_code": int(status_code or 0),
    }


def _public_openai_error_message(exc: BaseException, status_code: int = 0) -> str:
    """Return a clean, actionable user error message for OpenAI-compatible API calls."""
    if isinstance(exc, httpx.TimeoutException):
        return (
            "OpenAI互換APIがタイムアウトしました。サーバーの稼働状況を確認して再試行してください。"
        )
    if status_code == 400:
        return "OpenAI互換APIへのリクエスト形式が不正です。入力内容やモデル設定を確認してください。"
    if status_code == 401:
        return "OpenAI互換APIの認証に失敗しました。APIキーを確認してください。"
    if status_code == 403:
        return "OpenAI互換APIへのアクセスが拒否されました。権限とモデル設定を確認してください。"
    if status_code == 404:
        return "OpenAI互換APIのエンドポイントまたは指定されたモデルが見つかりません。Base URLとモデル名を確認してください。"
    if status_code == 429:
        return "OpenAI互換APIの利用上限またはレート制限に達しました。しばらく待ってから再試行してください。"
    if status_code >= 500:
        return f"OpenAI互換APIサーバーでエラーが発生しました (HTTP {status_code})。サーバーログを確認してください。"
    if isinstance(exc, (httpx.NetworkError, ConnectionError, OSError)):
        return "OpenAI互換APIサーバーに接続できませんでした。Base URL（ホスト名・ポート）を確認してください。"
    return "OpenAI互換APIの呼び出しに失敗しました。設定と接続を確認してください。"


def _is_openai_reasoning_model(model_name: str | None) -> bool:
    """Return True if model is an OpenAI or compatible reasoning model (e.g. o1, o3, DeepSeek-R1)."""
    if not model_name or not isinstance(model_name, str):
        return False
    name = model_name.strip().lower()
    return (
        name.startswith(("o1", "o3", "deepseek-reasoner"))
        or "reasoning" in name
        or "-r1" in name
        or name.endswith("-r1")
    )


def _create_httpx_client(**kwargs) -> httpx.Client:
    """Create an httpx.Client configured with OS trust store certs and SSRF IP pinning."""
    import ssl

    from utils.networking import create_pinned_outbound_httpx_transport

    if "verify" not in kwargs:
        try:
            ctx = ssl.create_default_context()
            ctx.load_default_certs()
            kwargs["verify"] = ctx
        except Exception as exc:
            logger.debug("Failed configuring OS trust store certs: %s", exc)
    follow_redirects = bool(kwargs.pop("follow_redirects", False))
    kwargs.pop("trust_env", None)
    verify_arg = kwargs.get("verify", True)
    limits_arg = kwargs.get("limits")
    created_transport = None
    if "transport" not in kwargs:
        created_transport = create_pinned_outbound_httpx_transport(
            verify=verify_arg if isinstance(verify_arg, (ssl.SSLContext, str, bool)) else True,
            limits=limits_arg if isinstance(limits_arg, httpx.Limits) else None,
        )
        kwargs["transport"] = created_transport
    try:
        return httpx.Client(follow_redirects=follow_redirects, trust_env=False, **kwargs)
    except Exception:
        if created_transport is not None:
            created_transport.close()
        raise


_CALL_OWNED_CLIENT_ATTR = "_mns_call_owned"


def _get_openai_client(base_url: str, api_key: str | None = None) -> httpx.Client:
    """Retrieve the pooled httpx.Client, or create a call-owned one as fallback.

    Ownership contract: a client returned from ``app_state.ai`` is shared and
    must NOT be closed by the caller. If pooling fails, the fallback client is
    marked as call-owned and the caller MUST release it through
    ``_close_call_owned_openai_client()`` on every exit path (success,
    exception, and generator close).
    """
    ok_url, reason = validate_outbound_base_url(base_url)
    if not ok_url:
        raise ValueError(f"Invalid outbound base URL: {reason}")
    try:
        return app_state.ai.get_or_create_openai_client(base_url, api_key)
    except ValueError:
        raise
    except Exception as exc:
        logger.debug("Failed getting pooled OpenAI client; using ephemeral client: %s", exc)
        fallback = _create_httpx_client(timeout=MISTRAL_API_TIMEOUT_SEC, follow_redirects=False)
        setattr(fallback, _CALL_OWNED_CLIENT_ATTR, True)
        return fallback


def _close_call_owned_openai_client(client: Any) -> None:
    """Release a client only when its lifetime belongs to this call.

    Pooled clients are owned by ``app_state.ai`` and stay open for reuse. The
    marker is set exclusively by ``_get_openai_client``'s fallback branch; an
    unmarked client (including test doubles) is never closed here.
    """
    if client is None or getattr(client, _CALL_OWNED_CLIENT_ATTR, False) is not True:
        return
    try:
        client.close()
    except Exception as exc:
        logger.debug("Failed closing call-owned OpenAI client: %s", exc)


def _build_openai_headers(api_key: str | None = None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "MistralNeXStocks/3.0 (OpenAI-Compat-Beta)",
        "HTTP-Referer": "http://localhost:5000",
        "X-Title": "MistralNeXStocks",
    }
    if api_key and api_key.strip() and not is_preview_api_key(api_key):
        clean_key = api_key.strip()
        if clean_key != "ollama-local":
            headers["Authorization"] = f"Bearer {clean_key}"
    return headers


def _is_redirect_status(status_code: Any) -> bool:
    """Return whether *status_code* is an HTTP 3xx redirect rejected by follow_redirects=False."""
    return (
        isinstance(status_code, int)
        and not isinstance(status_code, bool)
        and 300 <= status_code < 400
    )


def verify_openai_connection(
    base_url: str | None = None,
    api_key: str | None = None,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Verify connectivity with OpenAI-compatible endpoint and query available models."""
    target_url = (base_url or get_openai_base_url()).strip().rstrip("/")
    # ROUTES-02: the base URL is caller-supplied. Reject link-local / cloud
    # metadata targets before issuing any request, and never follow redirects
    # (a 302 to 169.254.169.254 would bypass the host check entirely).
    url_ok, url_reason = validate_outbound_base_url(target_url)
    if not url_ok:
        return {"ok": False, "valid": False, "error": url_reason, "latency_ms": 0}
    target_host = (urlparse(target_url).hostname or "").lower()
    models_endpoint = f"{target_url}/models"
    headers = _build_openai_headers(api_key)

    start_mono = time.monotonic()
    try:
        with _create_httpx_client(timeout=timeout_sec, follow_redirects=False) as client:
            resp = _bounded_httpx_request(
                client,
                "GET",
                models_endpoint,
                max_bytes=_OPENAI_MAX_RESPONSE_BYTES,
                context="OpenAI models",
                headers=headers,
            )
            latency_ms = max(0, int((time.monotonic() - start_mono) * 1000))

            if _is_redirect_status(resp.status_code):
                return {
                    "ok": False,
                    "valid": False,
                    "error": f"リダイレクト応答は許可されていません (HTTP {resp.status_code})",
                    "latency_ms": latency_ms,
                }
            if resp.status_code == 401:
                return {
                    "ok": False,
                    "valid": False,
                    "error": "認証エラー: APIキーが無効または未設定です (HTTP 401)",
                    "latency_ms": latency_ms,
                }
            if resp.status_code == 404:
                return {
                    "ok": False,
                    "valid": False,
                    "error": (
                        f"エンドポイントが見つかりません (HTTP 404: {_safe_base_url_for_log(models_endpoint)})"
                    ),
                    "latency_ms": latency_ms,
                }
            if resp.status_code >= 400:
                # ROUTES-02: do not reflect the target's error body. It turned
                # this endpoint into a read oracle for whatever internal service
                # the caller pointed the base URL at.
                return {
                    "ok": False,
                    "valid": False,
                    "error": f"接続テスト失敗 (HTTP {resp.status_code})",
                    "latency_ms": latency_ms,
                }

            # OpenRouter provides public unauthenticated access to /models.
            # If the target is OpenRouter, verify the API key with /auth/key.
            # Match the parsed hostname, not a substring of the whole URL: a
            # target like ``http://169.254.169.254/?openrouter.ai`` used to
            # satisfy the substring test and reach the /auth/key branch.
            if target_host == "openrouter.ai" or target_host.endswith(".openrouter.ai"):
                if not api_key or not api_key.strip():
                    return {
                        "ok": False,
                        "valid": False,
                        "error": "OpenRouterを利用するには有効なAPIキーが必要です (未入力)。",
                        "latency_ms": latency_ms,
                    }
                auth_resp = _bounded_httpx_request(
                    client,
                    "GET",
                    f"{target_url}/auth/key",
                    max_bytes=_OPENAI_MAX_ERROR_BYTES,
                    context="OpenRouter auth",
                    headers=headers,
                )
                if auth_resp.status_code == 401:
                    auth_err = "認証エラー: OpenRouterのAPIキーが無効です (HTTP 401)"
                    try:
                        auth_data = auth_resp.json()
                        msg = auth_data.get("error", {}).get("message")
                        if msg:
                            safe_msg = _sanitize_error_message(str(msg))
                            auth_err = f"OpenRouter認証エラー: {safe_msg} (HTTP 401)"
                    except Exception:
                        pass
                    if not api_key.strip().startswith("sk-or-"):
                        auth_err += "。OpenRouterのキーは通常 'sk-or-v1-' で始まります。キーと接続先Base URLを確認してください。"
                    return {
                        "ok": False,
                        "valid": False,
                        "error": auth_err,
                        "latency_ms": latency_ms,
                    }
                if _is_redirect_status(auth_resp.status_code):
                    return {
                        "ok": False,
                        "valid": False,
                        "error": f"OpenRouterリダイレクト応答は許可されていません (HTTP {auth_resp.status_code})",
                        "latency_ms": latency_ms,
                    }
                if auth_resp.status_code >= 400:
                    return {
                        "ok": False,
                        "valid": False,
                        "error": f"OpenRouter認証確認失敗 (HTTP {auth_resp.status_code})",
                        "latency_ms": latency_ms,
                    }

            data = resp.json()
            if isinstance(data, list):
                raw_models = data
            elif isinstance(data, dict):
                raw_data_val = data.get("data")
                if isinstance(raw_data_val, list):
                    raw_models = raw_data_val
                else:
                    alt_models = data.get("models")
                    raw_models = alt_models if isinstance(alt_models, list) else []
            else:
                raw_models = []
            model_ids: list[str] = []
            for item in raw_models:
                if isinstance(item, dict):
                    mid = item.get("id") or item.get("name") or item.get("model")
                    if mid:
                        model_ids.append(str(mid))
                elif isinstance(item, str) and item.strip():
                    model_ids.append(item.strip())

            model_ids = sorted(set(model_ids))
            configured_model = get_openai_model()
            has_configured = configured_model in model_ids if model_ids else True

            return {
                "ok": True,
                "valid": True,
                "provider": "openai_compatible",
                "tier_name": "OpenAI互換 (Beta)",
                "base_url": _safe_base_url_for_log(target_url),
                "model_count": len(model_ids),
                "models": model_ids[:100],  # cap for display
                "configured_model": configured_model,
                "configured_model_available": has_configured,
                "latency_ms": latency_ms,
                "message": f"接続成功 (応答: {latency_ms}ms, モデル数: {len(model_ids)}件)",
            }
    except Exception as exc:
        latency_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        logger.warning(
            "OpenAI verification failed url=%s error_type=%s: %s",
            _safe_base_url_for_log(models_endpoint),
            type(exc).__name__,
            _sanitize_error_message(str(exc)),
        )
        return {
            "ok": False,
            "valid": False,
            "error": _public_openai_error_message(exc),
            "latency_ms": latency_ms,
        }


def _extract_and_parse_openai_json(
    raw_content: Any,
    pydantic_cls: type[BaseModel] | None = None,
) -> tuple[dict[str, Any] | None, Any]:
    """Extract and parse/salvage JSON from OpenAI-compatible provider response.

    Handles:
      - raw_content already a dict / list
      - <think> / <thought> / <thinking> / <reasoning> tags
      - Markdown code blocks (```json ... ```)
      - Truncated or escaped JSON via extract_json_payload
      - Non-strict JSON decoding
      - Pydantic model validation and analysis alias normalization
    """
    if raw_content is None:
        return None, None

    parsed_dict: dict[str, Any] | None = None

    if isinstance(raw_content, dict):
        parsed_dict = raw_content
    elif isinstance(raw_content, list):
        is_part_list = any(
            isinstance(part, dict)
            and "type" in part
            and ("text" in part or "value" in part or "content" in part)
            for part in raw_content
        )
        if is_part_list:
            extracted_parts = _extract_openai_delta_content(raw_content).strip()
            if extracted_parts:
                return _extract_and_parse_openai_json(extracted_parts, pydantic_cls=pydantic_cls)
            return None, raw_content
        if pydantic_cls is not None:
            try:
                validated_model = pydantic_cls.model_validate(raw_content)
                dumped = validated_model.model_dump()
                if isinstance(dumped, dict):
                    return dumped, raw_content
                return {"root": dumped}, raw_content
            except Exception:
                pass
            for key in ("lines", "items", "data", "results"):
                try:
                    validated_model = pydantic_cls.model_validate({key: raw_content})
                    return validated_model.model_dump(), raw_content
                except Exception:
                    pass
        return None, raw_content
    else:
        text = str(raw_content).strip()
        if not text:
            return None, raw_content

        clean_text = text
        text_lower = text.lower()
        if any(tag in text_lower for tag in ("<thought>", "<thinking>", "<think>", "<reasoning>")):
            stripped = re.sub(
                r"<(?:thought|thinking|think|reasoning)>.*?(?:</(?:thought|thinking|think|reasoning)>|$)",
                "",
                text,
                flags=re.DOTALL | re.IGNORECASE,
            ).strip()
            if stripped:
                clean_text = stripped

        json_str: str | None = None
        try:
            json_str = extract_json_payload(clean_text)
        except Exception:
            pass

        if not json_str and clean_text != text:
            try:
                json_str = extract_json_payload(text)
            except Exception:
                pass

        if not json_str:
            json_str = clean_text

        if pydantic_cls is not None:
            try:
                parsed_model = pydantic_cls.model_validate_json(json_str)
                parsed_dict = parsed_model.model_dump()
            except Exception:
                pass

        if parsed_dict is None:
            # Salvage common LLM JSON syntax issue: trailing commas before } or ]
            json_no_trailing_commas = strip_trailing_commas(json_str)
            candidates = (
                [json_str]
                if json_no_trailing_commas == json_str
                else [json_str, json_no_trailing_commas]
            )
            for candidate in candidates:
                for parse_fn in (
                    lambda s: json.loads(
                        s,
                        parse_constant=_reject_nonfinite,
                        parse_float=_reject_nonfinite_float,
                    ),
                    lambda s: json.loads(
                        s,
                        strict=False,
                        parse_constant=_reject_nonfinite,
                        parse_float=_reject_nonfinite_float,
                    ),
                ):
                    try:
                        obj = parse_fn(candidate)
                        if isinstance(obj, dict):
                            parsed_dict = obj
                            break
                    except Exception:
                        pass
                if parsed_dict is not None:
                    break

    if parsed_dict is not None:
        if _is_stock_analysis_model(pydantic_cls):
            from utils.validators import _normalize_analysis_aliases

            normalized_parsed = _normalize_analysis_aliases(parsed_dict)
        else:
            normalized_parsed = parsed_dict
        if pydantic_cls is not None:
            try:
                validated_model = pydantic_cls.model_validate(normalized_parsed)
                return validated_model.model_dump(), raw_content
            except Exception:
                return normalized_parsed, raw_content
        return normalized_parsed, raw_content

    return None, raw_content


def _is_stock_analysis_model(pydantic_cls: Any) -> bool:
    """Return True only when ``pydantic_cls`` is ``StockAnalysis``."""
    return (
        isinstance(pydantic_cls, type)
        and issubclass(pydantic_cls, BaseModel)
        and pydantic_cls.__name__ == "StockAnalysis"
    )


def _normalize_openai_messages(messages: list[Any] | None) -> list[Any]:
    """Convert chat message dicts or SDK/Pydantic models to JSON-serializable copies."""
    normalized: list[Any] = []
    if not messages:
        return normalized
    for m in messages:
        if isinstance(m, dict):
            normalized.append(copy.deepcopy(m))
        elif hasattr(m, "model_dump") and callable(m.model_dump):
            normalized.append(m.model_dump())
        elif hasattr(m, "dict") and callable(m.dict):
            normalized.append(m.dict())
        elif hasattr(m, "role"):
            item: dict[str, Any] = {"role": getattr(m, "role", "user")}
            content = getattr(m, "content", None)
            if content is not None:
                item["content"] = content
            for extra_key in ("name", "tool_call_id", "tool_calls"):
                val = getattr(m, extra_key, None)
                if val is not None:
                    item[extra_key] = val
            normalized.append(item)
        else:
            normalized.append(m)
    return normalized


_VALID_OPENAI_REASONING_EFFORTS = frozenset(("low", "medium", "high"))


def _normalize_openai_reasoning_effort(reasoning_effort: Any) -> str | None:
    """Normalize reasoning_effort, returning None for disabled ('none') or unsupported values."""
    if not isinstance(reasoning_effort, str):
        return None
    normalized = reasoning_effort.strip().lower()
    if normalized in _VALID_OPENAI_REASONING_EFFORTS:
        return normalized
    return None


def _build_openai_cache_key(
    model: str,
    messages: list[Any],
    max_tokens: int,
    temperature: float | None,
    response_format: Any,
    tools: Any,
    tool_choice: Any = None,
    reasoning_effort: str | None = None,
    cache_key_override: str | None = None,
    base_url: str | None = None,
    credential_scope: str | None = None,
) -> str:
    serializable_msgs = _normalize_openai_messages(messages)

    serializable_tools: Any = None
    if tools:
        if isinstance(tools, list):
            serializable_tools = []
            for t in tools:
                if hasattr(t, "model_dump"):
                    serializable_tools.append(t.model_dump())
                elif hasattr(t, "dict") and callable(t.dict):
                    serializable_tools.append(t.dict())
                else:
                    serializable_tools.append(t)
        elif hasattr(tools, "model_dump"):
            serializable_tools = tools.model_dump()
        elif hasattr(tools, "dict") and callable(tools.dict):
            serializable_tools = tools.dict()
        else:
            serializable_tools = tools

    serializable_fmt = response_format
    if isinstance(response_format, type) and issubclass(response_format, BaseModel):
        try:
            serializable_fmt = f"{response_format.__module__}.{response_format.__qualname__}"
        except AttributeError:
            serializable_fmt = response_format.__name__
    elif response_format is not None:
        serializable_fmt = str(response_format)

    raw_key = {
        "provider": "openai_compatible",
        "base_url": base_url or get_openai_base_url(),
        "model": model,
        "messages": serializable_msgs,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "response_format": serializable_fmt,
        "tools": serializable_tools,
        "tool_choice": str(tool_choice) if tool_choice else None,
        "reasoning_effort": _normalize_openai_reasoning_effort(reasoning_effort),
        "cache_key_override": cache_key_override,
        "credential_scope": credential_scope,
    }
    dumped = json.dumps(raw_key, sort_keys=True, ensure_ascii=False, default=str)
    return f"openai_{hashlib.sha256(dumped.encode('utf-8', errors='ignore')).hexdigest()}"


def call_openai_chat(
    api_key: str,
    messages: list[Any],
    max_tokens: int | None = None,
    use_cache: bool = True,
    response_format: Any = None,
    tools: Any = None,
    tool_choice: Any = None,
    cache_key_override: str | None = None,
    reasoning_effort: str | None = None,
    temperature: float | None = None,
    _model_override: str | None = None,
    _is_fallback: bool = False,
) -> dict[str, Any]:
    """Execute Chat Completion using OpenAI-compatible REST API (Beta)."""
    if is_preview_api_key(api_key):
        return build_preview_chat_response(messages, response_format)

    base_url = get_openai_base_url()
    ok_url, url_reason = validate_outbound_base_url(base_url)
    if not ok_url:
        logger.warning(
            "Blocked OpenAI chat call to invalid base_url %r: %s",
            _safe_base_url_for_log(base_url),
            url_reason,
        )
        return {
            "error": {
                "message": f"OpenAI互換APIのベースURLが無効です: {url_reason}",
                "status_code": 400,
                "provider": "openai_compatible",
            }
        }
    model = _model_override if _model_override else get_openai_model()

    # Response format handling
    requires_pydantic_parse = False
    pydantic_cls = None
    if isinstance(response_format, type) and issubclass(response_format, BaseModel):
        requires_pydantic_parse = True
        pydantic_cls = response_format

    if max_tokens is None:
        if _is_openai_reasoning_model(model):
            token_limit = OPENAI_REASONING_MIN_TOKENS
        elif requires_pydantic_parse or (
            isinstance(response_format, dict)
            and response_format.get("type") in ("json_object", "json_schema")
        ):
            token_limit = max(3000, OPENAI_MAX_TOKENS_DEFAULT)
        else:
            token_limit = OPENAI_MAX_TOKENS_DEFAULT
    else:
        token_limit = min(max(16, max_tokens), OPENAI_MAX_TOKENS_CEIL)
        if requires_pydantic_parse or (
            isinstance(response_format, dict)
            and response_format.get("type") in ("json_object", "json_schema")
        ):
            token_limit = min(max(3000, token_limit), OPENAI_MAX_TOKENS_CEIL)

    cred_scope = (
        hashlib.sha256(api_key.strip().encode("utf-8", errors="ignore")).hexdigest()[:16]
        if api_key and api_key.strip()
        else None
    )

    try:
        norm_temp = _normalize_openai_temperature(temperature)
    except ValueError:
        return {
            "error": {
                "message": "temperature は 0.0〜2.0 の範囲の有限数値で指定してください。",
                "status_code": 400,
                "provider": "openai_compatible",
            }
        }
    cache_key = _build_openai_cache_key(
        model,
        messages,
        token_limit,
        norm_temp,
        response_format,
        tools,
        tool_choice=tool_choice,
        reasoning_effort=reasoning_effort,
        cache_key_override=cache_key_override,
        base_url=base_url,
        credential_scope=cred_scope,
    )
    if use_cache:
        with app_state.ai.mistral_response_lock:
            cached = app_state.ai.mistral_response_cache.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

    if app_state.market.is_circuit_open("openai_compatible"):
        logger.warning("OpenAI-compatible circuit is open. Skipping API call.")
        return {
            "error": {
                "message": "AIサービス（OpenAI互換）は一時的に利用できません（サーキットブレーカー発動中）",
                "status_code": 503,
                "provider": "openai_compatible",
            }
        }

    circuit_probe_claimed = False
    # M7 (2026-11-07 review): the HALF_OPEN probe is claiming only once the
    # call semaphore below is held — claiming before the semaphore made the
    # probe block for (slots x timeout) without a request, 503ing every
    # other AI call with a "probe in progress" that never reached the wire.
    endpoint = f"{base_url}/chat/completions"
    headers = _build_openai_headers(api_key)

    effective_messages = _normalize_openai_messages(messages)
    if requires_pydantic_parse and pydantic_cls is not None:
        schema_dict = pydantic_cls.model_json_schema()
        stock_analysis_hints = ""
        if _is_stock_analysis_model(pydantic_cls):
            stock_analysis_hints = (
                "【重要：推奨・センチメント・確信度・目標価格キーの指定値】\n"
                '- recommendation: "強い買い" | "買い" | "中立" | "売り" | "強い売り"\n'
                '- sentiment: "強気" | "中立" | "弱気"\n'
                '- confidence: "高" | "中" | "低"\n'
                "- target_price_3m: 数値 (例: 150.0)\n"
                '- upside_3m: 文字列 (例: "+10%")\n'
            )
        schema_instruction = (
            "\n\n【必須出力形式 (JSON)】\n"
            "必ず以下のJSONスキーマに厳密に準拠した有効な単一のJSONオブジェクト（json形式）のみを出力してください。\n"
            "マークダウンコードブロックや前置き・解説テキストは一切含めず、純粋なJSON文字列のみを出力してください。\n"
            f"{stock_analysis_hints}"
            f"スキーマ定義:\n{json.dumps(schema_dict, ensure_ascii=False)}"
        )
        has_system = False
        new_msgs = []
        for m in effective_messages:
            if isinstance(m, dict) and m.get("role") == "system" and not has_system:
                new_m = dict(m)
                new_m["content"] = str(new_m.get("content", "")) + schema_instruction
                new_msgs.append(new_m)
                has_system = True
            else:
                new_msgs.append(m)
        if not has_system:
            new_msgs.insert(
                0,
                {
                    "role": "system",
                    "content": "あなたは厳密なJSON出力アシスタントです。" + schema_instruction,
                },
            )
        effective_messages = new_msgs

    # Newer reasoning architectures (o1, o3, etc.) require max_completion_tokens instead of max_tokens
    normalized_reasoning_effort = _normalize_openai_reasoning_effort(reasoning_effort)
    use_max_completion_tokens = _is_openai_reasoning_model(model) or (
        normalized_reasoning_effort is not None
    )
    token_param_key = "max_completion_tokens" if use_max_completion_tokens else "max_tokens"

    payload: dict[str, Any] = {
        "model": model,
        "messages": effective_messages,
        token_param_key: token_limit,
    }
    if norm_temp is not None:
        payload["temperature"] = norm_temp
    if normalized_reasoning_effort is not None:
        payload["reasoning_effort"] = normalized_reasoning_effort

    if requires_pydantic_parse and pydantic_cls is not None:
        payload["response_format"] = {"type": "json_object"}
    elif isinstance(response_format, dict):
        if response_format.get("type") in ("json_object", "json_schema"):
            payload["response_format"] = {"type": "json_object"}
            payload["messages"] = _ensure_json_word_in_messages(payload["messages"])
        else:
            payload["response_format"] = response_format

    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice

    req_id = "-"
    try:
        if has_app_context():
            req_id = getattr(g, "request_id", "-")
    except Exception:
        pass

    logger.info(
        "OpenAI-compat call start id=%s model=%s base_url=%s",
        req_id,
        model,
        _safe_base_url_for_log(base_url),
    )

    client: Any = None
    try:
        with app_state.ai.openai_call_semaphore:
            allowed, circuit_probe_claimed, deny_reason = app_state.market.enter_circuit_call(
                "openai_compatible"
            )
            if not allowed:
                if deny_reason == "busy":
                    logger.warning(
                        "OpenAI-compatible circuit recovery probe already in progress. Skipping API call."
                    )
                    deny_msg = (
                        "AIサービス（OpenAI互換）は一時的に利用できません"
                        "（サーキット回復プローブ実行中）"
                    )
                else:
                    logger.warning("OpenAI-compatible circuit opened while waiting for semaphore.")
                    deny_msg = (
                        "AIサービス（OpenAI互換）は一時的に利用できません"
                        "（サーキットブレーカー発動中）"
                    )
                return {
                    "error": {
                        "message": deny_msg,
                        "status_code": 503,
                        "provider": "openai_compatible",
                    }
                }
            client = _get_openai_client(base_url, api_key)
            payload_modified = False

            def _send_chat_with_transient_retry() -> Any:
                last_resp: Any = None
                max_attempts = 1 if circuit_probe_claimed else _OPENAI_TRANSIENT_MAX_RETRIES + 1
                for attempt in range(max_attempts):
                    try:
                        last_resp = _bounded_httpx_request(
                            client,
                            "POST",
                            endpoint,
                            max_bytes=_OPENAI_MAX_RESPONSE_BYTES,
                            context="OpenAI chat",
                            json=payload,
                            headers=headers,
                        )
                    except (httpx.TimeoutException, httpx.TransportError) as transient_exc:
                        if attempt >= max_attempts - 1:
                            raise
                        delay = _compute_openai_retry_delay(attempt)
                        logger.warning(
                            "OpenAI-compat transient %s on attempt %d/%d model=%s; retrying in %.2fs",
                            type(transient_exc).__name__,
                            attempt + 1,
                            max_attempts,
                            model,
                            delay,
                        )
                        if _sleep_interruptible(delay):
                            return None
                        continue
                    if (
                        last_resp.status_code in _OPENAI_TRANSIENT_STATUS_CODES
                        and attempt < max_attempts - 1
                    ):
                        delay = _compute_openai_retry_delay(
                            attempt, getattr(last_resp, "headers", None)
                        )
                        logger.warning(
                            "OpenAI-compat transient HTTP %d on attempt %d/%d model=%s; retrying in %.2fs",
                            last_resp.status_code,
                            attempt + 1,
                            max_attempts,
                            model,
                            delay,
                        )
                        if _sleep_interruptible(delay):
                            return None
                        continue
                    return last_resp
                return last_resp

            def _shutdown_abort_result() -> dict[str, Any]:
                nonlocal circuit_probe_claimed
                if circuit_probe_claimed:
                    app_state.market.release_circuit_probe("openai_compatible")
                    circuit_probe_claimed = False
                return {
                    "error": {
                        "message": "サーバー終了処理中のためリクエストを中断しました。",
                        "status_code": 503,
                        "provider": "openai_compatible",
                    }
                }

            resp = _send_chat_with_transient_retry()
            if resp is None:
                return _shutdown_abort_result()

            # Multi-step retry handler for 400 / 422 parameter rejections across diverse OpenAI providers
            tried_token_keys: set[str] = set()
            for _fallback_step in range(_OPENAI_4XX_FALLBACK_MAX_RETRIES):
                if resp.status_code not in (400, 422):
                    break
                step_modified = _apply_openai_4xx_payload_fallback(
                    payload,
                    resp.text,
                    model=model,
                    status_code=resp.status_code,
                    allow_tools_drop=True,
                    has_tools=bool(tools),
                    tried_token_keys=tried_token_keys,
                )
                if not step_modified:
                    break
                payload_modified = True
                resp = _send_chat_with_transient_retry()
                if resp is None:
                    return _shutdown_abort_result()

            if _is_redirect_status(resp.status_code):
                logger.warning(
                    "OpenAI-compat redirect blocked id=%s model=%s status=%d url=%s",
                    req_id,
                    model,
                    resp.status_code,
                    _safe_base_url_for_log(endpoint),
                )
                if circuit_probe_claimed:
                    app_state.market.release_circuit_probe("openai_compatible")
                    circuit_probe_claimed = False
                return {
                    "error": {
                        "message": f"Redirects are not permitted from OpenAI provider (HTTP {resp.status_code})",
                        "status_code": resp.status_code,
                        "provider": "openai_compatible",
                    }
                }

            if resp.status_code >= 400:
                err_detail = resp.text[:500]
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict) and "error" in err_json:
                        err_obj = err_json["error"]
                        err_detail = (
                            err_obj.get("message", err_detail)
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                except Exception:
                    pass
                # Provider error bodies are untrusted and can echo the request
                # (prompt, portfolio/analysis content) for self-hosted
                # OpenAI-compatible servers. Log only the status; the message
                # is still used locally to choose the public error text.
                logger.error(
                    "OpenAI-compat error id=%s model=%s status=%d",
                    req_id,
                    model,
                    resp.status_code,
                )
                if resp.status_code >= 500:
                    app_state.market.report_circuit_result("openai_compatible", success=False)
                    circuit_probe_claimed = False
                elif circuit_probe_claimed:
                    app_state.market.release_circuit_probe("openai_compatible")
                    circuit_probe_claimed = False
                return {
                    "error": {
                        "message": _public_openai_error_message(
                            Exception(err_detail), resp.status_code
                        ),
                        "status_code": resp.status_code,
                        "provider": "openai_compatible",
                    }
                }

            # SVC-09: a 200 response with a broken/HTML body must surface as a
            # typed 502 instead of the generic app-side 500 the outer handler
            # would produce for JSONDecodeError. Circuit accounting deliberately
            # does NOT record a failure here: tests/test_code_review_u14_circuit_
            # and_scraper_fixes.py::test_call_openai_chat_invalid_json_body_does_
            # not_trip_circuit pins that a garbage 200 body must never open the
            # circuit (U14/K-10 decision — parse failures are not classified as
            # provider health). Release a claimed half-open probe instead so the
            # probing flag cannot stick.
            try:
                data = resp.json()
            except ValueError:
                logger.warning(
                    "OpenAI-compat 200 response has invalid JSON body id=%s model=%s url=%s",
                    req_id,
                    model,
                    _safe_base_url_for_log(endpoint),
                )
                if circuit_probe_claimed:
                    app_state.market.release_circuit_probe("openai_compatible")
                    circuit_probe_claimed = False
                return {
                    "error": {
                        "message": "Invalid JSON response from OpenAI provider",
                        "status_code": 502,
                        "provider": "openai_compatible",
                    }
                }
            if not isinstance(data, dict):
                # Same class of malformed 200 body (valid JSON, wrong shape):
                # typed 502 for the caller, but no circuit failure per the U14
                # pinned contract above.
                if circuit_probe_claimed:
                    app_state.market.release_circuit_probe("openai_compatible")
                    circuit_probe_claimed = False
                return {
                    "error": {
                        "message": "Invalid JSON response from OpenAI provider",
                        "status_code": 502,
                        "provider": "openai_compatible",
                    }
                }

            # Track successful circuit result & token usage
            app_state.market.report_circuit_result("openai_compatible", success=True)
            circuit_probe_claimed = False
            usage = data.get("usage")
            if isinstance(usage, dict):
                # AI-01: this is an OpenAI-compatible call. Recording it to the
                # Mistral counters too inflated the Mistral call/token/cost
                # panels by every OpenAI request.
                app_state.ai.record_openai_usage(usage, model=model)

            # Structured output & fallback post-processing
            choices = data.get("choices") or []
            if (
                choices
                and isinstance(choices, list)
                and isinstance(choices[0], dict)
                and isinstance(choices[0].get("message"), dict)
            ):
                msg = choices[0]["message"]
                reasoning_text = _extract_openai_reasoning_text(
                    msg.get("reasoning")
                    or msg.get("reasoning_content")
                    or msg.get("thinking")
                ).strip()
                raw_msg_content = msg.get("content")
                if isinstance(raw_msg_content, list):
                    normalized_text = _extract_openai_delta_content(raw_msg_content).strip()
                    raw_content: Any = normalized_text if normalized_text else raw_msg_content
                else:
                    raw_content = raw_msg_content if raw_msg_content else reasoning_text

                if requires_pydantic_parse and pydantic_cls is not None:
                    parsed_dict, orig_content = _extract_and_parse_openai_json(
                        raw_content, pydantic_cls=pydantic_cls
                    )
                    if parsed_dict is None and reasoning_text and raw_content != reasoning_text:
                        parsed_dict, _ = _extract_and_parse_openai_json(
                            reasoning_text, pydantic_cls=pydantic_cls
                        )
                    if parsed_dict is not None:
                        msg["parsed"] = parsed_dict
                        msg["content"] = parsed_dict
                    elif orig_content and not msg.get("content"):
                        msg["content"] = orig_content
                elif isinstance(response_format, dict) and response_format.get("type") in (
                    "json_object",
                    "json_schema",
                ):
                    parsed_dict, orig_content = _extract_and_parse_openai_json(
                        raw_content, pydantic_cls=None
                    )
                    if parsed_dict is None and reasoning_text and raw_content != reasoning_text:
                        parsed_dict, _ = _extract_and_parse_openai_json(
                            reasoning_text, pydantic_cls=None
                        )
                    if parsed_dict is not None:
                        msg["parsed"] = parsed_dict
                    if orig_content and not msg.get("content"):
                        msg["content"] = orig_content
                elif not msg.get("content") and reasoning_text:
                    msg["content"] = reasoning_text

            # AI-03: the 400/422 retry handler mutates ``payload`` (drops
            # tools/temperature/response_format, swaps the token field). The
            # cache key was built from the original request, so storing a
            # degraded answer under it would replay a tool-less or schema-less
            # response to a caller that asked for tools or a JSON schema.
            if use_cache and not payload_modified and _openai_response_has_content(data):
                with app_state.ai.mistral_response_lock:
                    app_state.ai.mistral_response_cache[cache_key] = copy.deepcopy(data)

            return copy.deepcopy(data)

    except Exception as exc:
        raw_status = getattr(getattr(exc, "response", None), "status_code", None)
        resp_status = (
            raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
        )
        # Circuit accounting mirrors the Mistral client: only provider-side
        # conditions may open the circuit — communication-class failures
        # (timeouts, connection resets, protocol errors, raw socket/OS errors)
        # and explicit 5xx responses. Application bugs (TypeError/KeyError/...
        # raised while building the payload or post-processing the response)
        # carry no HTTP response and defaulting them to 500 would count them
        # as provider failures: three in a row would open the circuit and
        # disable every OpenAI feature for the full window even though the
        # provider is healthy.
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            status_code = 504
        elif isinstance(exc, (httpx.TransportError, ConnectionError, OSError)):
            status_code = 503
        elif resp_status is not None:
            status_code = resp_status
        else:
            status_code = 500
        is_provider_failure = isinstance(
            exc, (httpx.TransportError, ConnectionError, TimeoutError, OSError)
        ) or (resp_status is not None and resp_status >= 500)
        if is_provider_failure:
            app_state.market.report_circuit_result("openai_compatible", success=False)
            circuit_probe_claimed = False
        elif circuit_probe_claimed:
            app_state.market.release_circuit_probe("openai_compatible")
            circuit_probe_claimed = False
        logger.error(
            "OpenAI-compat request failed model=%s url=%s error_type=%s status=%s: %s",
            model,
            _safe_base_url_for_log(endpoint),
            type(exc).__name__,
            status_code,
            _sanitize_error_message(str(exc)),
        )
        return {
            "error": {
                "message": _public_openai_error_message(exc, status_code),
                "status_code": status_code,
                "provider": "openai_compatible",
            }
        }
    finally:
        _close_call_owned_openai_client(client)
        if circuit_probe_claimed:
            app_state.market.release_circuit_probe("openai_compatible")
            circuit_probe_claimed = False


_ORIG_HTTPX_METHODS = {
    "GET": httpx.Client.get,
    "POST": httpx.Client.post,
}


def _decoded_response_headers(raw_headers: Any) -> httpx.Headers:
    """Strip transport/compression headers after httpx iter_bytes() decompression."""
    if raw_headers is None:
        return httpx.Headers()
    skip = {"content-encoding", "content-length", "transfer-encoding"}
    if hasattr(raw_headers, "multi_items"):
        items = raw_headers.multi_items()
    elif hasattr(raw_headers, "items"):
        items = raw_headers.items()
    else:
        return httpx.Headers()
    return httpx.Headers([(k, v) for k, v in items if str(k).lower() not in skip])


def _bounded_httpx_request(
    client: Any,
    method: str,
    url: str,
    *,
    max_bytes: int,
    context: str,
    **kwargs: Any,
) -> Any:
    """Issue a bounded HTTP request when using an unpatched real ``httpx.Client``.

    For mock/fake clients or tests that patch ``httpx.Client.get`` /
    ``httpx.Client.post`` directly, delegates to the configured method plus
    ``_enforce_openai_response_size`` so existing test doubles remain compatible.
    """
    method_upper = method.upper()
    method_lower = method.lower()
    orig_method = _ORIG_HTTPX_METHODS.get(method_upper)
    is_unpatched_real_client = (
        type(client) is httpx.Client
        and orig_method is not None
        and getattr(type(client), method_lower, None) is orig_method
        and method_lower not in getattr(client, "__dict__", {})
    )
    if is_unpatched_real_client:
        with client.stream(method, url, **kwargs) as stream_resp:
            if _is_redirect_status(stream_resp.status_code):
                return httpx.Response(
                    status_code=stream_resp.status_code,
                    headers=stream_resp.headers,
                    content=b"",
                    request=stream_resp.request,
                )
            headers_obj = getattr(stream_resp, "headers", None)
            cl_raw = (
                headers_obj.get("Content-Length")
                if headers_obj is not None and hasattr(headers_obj, "get")
                else None
            )
            if isinstance(cl_raw, (int, str)) and not isinstance(cl_raw, bool):
                try:
                    if int(str(cl_raw).strip()) > max_bytes:
                        raise ValueError(f"{context} response exceeds {max_bytes} byte limit")
                except ValueError as ve:
                    if "exceeds" in str(ve):
                        raise
            chunks: list[bytes] = []
            total = 0
            for raw_chunk in stream_resp.iter_bytes():
                if not raw_chunk:
                    continue
                total += len(raw_chunk)
                if total > max_bytes:
                    raise ValueError(f"{context} response exceeds {max_bytes} byte limit")
                chunks.append(bytes(raw_chunk))
            return httpx.Response(
                status_code=stream_resp.status_code,
                headers=_decoded_response_headers(stream_resp.headers),
                content=b"".join(chunks),
                request=stream_resp.request,
            )

    req_fn = getattr(client, method.lower())
    resp = req_fn(url, **kwargs)
    _enforce_openai_response_size(resp, max_bytes, context)
    return resp


def _extract_openai_delta_content(value: Any) -> str:
    """Extract visible text from string or structured-list OpenAI delta content."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        item_type = str(value.get("type") or "").strip().lower()
        if item_type in ("thinking", "reasoning"):
            return ""
        text_val = value.get("text")
        if text_val is None:
            text_val = value.get("value")
        if text_val is None:
            text_val = value.get("content")
        if isinstance(text_val, str):
            return text_val
        if isinstance(text_val, dict):
            nested = text_val.get("value") or text_val.get("text")
            if isinstance(nested, str):
                return nested
        return ""
    if isinstance(value, list):
        return "".join(_extract_openai_delta_content(item) for item in value)
    return ""


def _iter_bounded_sse_lines(stream: Any, max_bytes: int):
    """Yield stripped lines from a stream without unbounded newline buffering."""
    if isinstance(stream, httpx.Response):
        buf = bytearray()
        total_bytes = 0
        for raw_chunk in stream.iter_bytes():
            if not raw_chunk:
                continue
            chunk = bytes(raw_chunk)
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise ValueError("OpenAI stream response exceeds size limit")
            buf.extend(chunk)
            while True:
                nl_idx = buf.find(b"\n")
                if nl_idx < 0:
                    break
                line_bytes = bytes(buf[:nl_idx]).rstrip(b"\r")
                del buf[: nl_idx + 1]
                line_str = line_bytes.decode("utf-8", errors="replace").strip()
                if line_str:
                    yield line_str
        if buf:
            line_str = bytes(buf).rstrip(b"\r").decode("utf-8", errors="replace").strip()
            if line_str:
                yield line_str
        return

    stream_bytes = 0
    for line in stream.iter_lines():
        if not line:
            continue
        line_str = (
            line.decode("utf-8", errors="replace")
            if isinstance(line, (bytes, bytearray))
            else str(line)
        ).strip()
        stream_bytes += (
            len(line)
            if isinstance(line, (bytes, bytearray))
            else len(line_str.encode("utf-8", errors="replace"))
        )
        if stream_bytes > max_bytes:
            raise ValueError("OpenAI stream response exceeds size limit")
        if line_str:
            yield line_str


def _close_stream_context(stream_cm: Any, stream: Any = None) -> None:
    """Safely close an httpx streaming context manager and response on every exit path."""
    if stream is not None:
        try:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                close_fn()
        except Exception as exc:
            logger.debug("Failed closing stream response: %s", exc)
    if stream_cm is not None:
        try:
            exit_fn = getattr(stream_cm, "__exit__", None)
            if callable(exit_fn):
                exit_fn(None, None, None)
        except Exception as exc:
            logger.debug("Failed exiting stream context: %s", exc)


def stream_openai_chat(
    api_key: str,
    messages: list[Any],
    max_tokens: int | None = None,
    temperature: float | None = 0.7,
    reasoning_effort: str | None | bool = None,
    include_thinking: bool | None = None,
    _model_override: str | None = None,
    _is_fallback: bool = False,
):
    """Stream an OpenAI-compatible chat completion yielding SSE event dicts.

    When include_thinking=False (explicitly set by user-facing chat), reasoning/thinking
    deltas (DeepSeek-R1 / OpenRouter / o1) are separated and not leaked into the
    final text response.
    When include_thinking=True, yields separate {"type": "thinking", "text": ...} events.
    When include_thinking=None (default), maintains backward compatibility by emitting
    reasoning deltas as text if content is absent.
    """
    if is_preview_api_key(api_key):
        yield from build_preview_stream_events(messages)
        return

    if app_state.market.is_circuit_open("openai_compatible"):
        logger.warning("OpenAI-compatible circuit is open. Skipping stream call.")
        yield _stream_error_event(
            "AIサービス（OpenAI互換）は一時的に利用できません（サーキットブレーカー発動中）",
            503,
        )
        return

    circuit_probe_claimed = False
    # M7 (2026-11-07 review): claim the HALF_OPEN probe only after the stream
    # semaphore is held below — same ordering as call_openai_chat (see the
    # M7 note there).
    base_url = get_openai_base_url()
    ok_url, url_reason = validate_outbound_base_url(base_url)
    if not ok_url:
        logger.warning(
            "Blocked OpenAI stream call to invalid base_url %r: %s",
            _safe_base_url_for_log(base_url),
            url_reason,
        )
        yield _stream_error_event(f"OpenAI互換APIのベースURLが無効です: {url_reason}", 400)
        return
    model = _model_override if _model_override else get_openai_model()
    if max_tokens is None:
        token_limit = (
            OPENAI_REASONING_MIN_TOKENS
            if _is_openai_reasoning_model(model)
            else OPENAI_MAX_TOKENS_DEFAULT
        )
    else:
        token_limit = min(max(16, max_tokens), OPENAI_MAX_TOKENS_CEIL)
    endpoint = f"{base_url}/chat/completions"
    headers = _build_openai_headers(api_key)

    normalized_reasoning_effort = _normalize_openai_reasoning_effort(reasoning_effort)
    use_max_completion_tokens = _is_openai_reasoning_model(model) or (
        normalized_reasoning_effort is not None
    )
    token_param_key = "max_completion_tokens" if use_max_completion_tokens else "max_tokens"

    payload: dict[str, Any] = {
        "model": model,
        "messages": _normalize_openai_messages(messages),
        token_param_key: token_limit,
        "stream": True,
    }
    try:
        norm_temp = _normalize_openai_temperature(temperature)
    except ValueError:
        yield _stream_error_event(
            "temperature は 0.0〜2.0 の範囲の有限数値で指定してください。",
            400,
        )
        return
    if norm_temp is not None:
        payload["temperature"] = norm_temp
    if normalized_reasoning_effort is not None:
        payload["reasoning_effort"] = normalized_reasoning_effort

    full_parts: list[str] = []
    last_usage: dict[str, Any] | None = None
    logger.info(
        "OpenAI stream start model=%s base_url=%s",
        model,
        _safe_base_url_for_log(base_url),
    )

    client: Any = None
    saw_upstream_chunk = False
    stream_errored = False
    client_disconnected = False
    try:
        with app_state.ai.openai_stream_semaphore:
            allowed, circuit_probe_claimed, deny_reason = app_state.market.enter_circuit_call(
                "openai_compatible"
            )
            if not allowed:
                if deny_reason == "busy":
                    logger.warning(
                        "OpenAI-compatible circuit recovery probe already in progress. Skipping stream call."
                    )
                    yield _stream_error_event(
                        "AIサービス（OpenAI互換）は一時的に利用できません（サーキット回復プローブ実行中）",
                        503,
                    )
                else:
                    logger.warning(
                        "OpenAI-compatible circuit opened while waiting for stream semaphore."
                    )
                    yield _stream_error_event(
                        "AIサービス（OpenAI互換）は一時的に利用できません（サーキットブレーカー発動中）",
                        503,
                    )
                return
            client = _get_openai_client(base_url, api_key)

            def _open_stream(p: dict[str, Any]):
                return client.stream("POST", endpoint, json=p, headers=headers)

            stream_cm = None
            stream = None
            prefetched_err_detail: str | None = None
            try:
                def _enter_stream_with_transient_retry() -> bool:
                    nonlocal stream_cm, stream, prefetched_err_detail
                    max_attempts = 1 if circuit_probe_claimed else _OPENAI_TRANSIENT_MAX_RETRIES + 1
                    for attempt in range(max_attempts):
                        candidate_cm = _open_stream(payload)
                        try:
                            candidate_stream = candidate_cm.__enter__()
                        except (httpx.TimeoutException, httpx.TransportError) as transient_exc:
                            if attempt >= max_attempts - 1:
                                raise
                            delay = _compute_openai_retry_delay(attempt)
                            logger.warning(
                                "OpenAI stream transient %s on attempt %d/%d model=%s; retrying in %.2fs",
                                type(transient_exc).__name__,
                                attempt + 1,
                                max_attempts,
                                model,
                                delay,
                            )
                            if app_state.execution.shutdown_event.wait(delay):
                                return False
                            continue
                        stream_cm = candidate_cm
                        stream = candidate_stream
                        if (
                            stream.status_code in _OPENAI_TRANSIENT_STATUS_CODES
                            and attempt < max_attempts - 1
                        ):
                            delay = _compute_openai_retry_delay(
                                attempt, getattr(stream, "headers", None)
                            )
                            logger.warning(
                                "OpenAI stream transient HTTP %d on attempt %d/%d model=%s; retrying in %.2fs",
                                stream.status_code,
                                attempt + 1,
                                max_attempts,
                                model,
                                delay,
                            )
                            _close_stream_context(stream_cm, stream)
                            stream_cm = None
                            stream = None
                            prefetched_err_detail = None
                            if app_state.execution.shutdown_event.wait(delay):
                                return False
                            continue
                        return True
                    return True

                if not _enter_stream_with_transient_retry():
                    stream_errored = True
                    if circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    yield _stream_error_event(
                        "サーバー終了処理中のためストリームを中断しました。",
                        503,
                    )
                    return

                # Multi-step retry handler for 400 / 422 parameter rejections
                tried_token_keys: set[str] = set()
                for _fallback_step in range(_OPENAI_4XX_FALLBACK_MAX_RETRIES):
                    if stream is None or stream.status_code not in (400, 422):
                        break
                    err_detail = _read_bounded_stream_error_text(stream)
                    prefetched_err_detail = err_detail
                    modified = _apply_openai_4xx_payload_fallback(
                        payload,
                        err_detail,
                        model=model,
                        status_code=stream.status_code,
                        allow_tools_drop=False,
                        has_tools=False,
                        tried_token_keys=tried_token_keys,
                    )
                    if not modified:
                        break
                    _close_stream_context(stream_cm, stream)
                    stream_cm = None
                    stream = None
                    prefetched_err_detail = None
                    if not _enter_stream_with_transient_retry():
                        stream_errored = True
                        if circuit_probe_claimed:
                            app_state.market.release_circuit_probe("openai_compatible")
                            circuit_probe_claimed = False
                        yield _stream_error_event(
                            "サーバー終了処理中のためストリームを中断しました。",
                            503,
                        )
                        return

                if stream is None:
                    stream_errored = True
                    if circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    yield _stream_error_event(
                        "AIサービス（OpenAI互換）とのストリーム接続を確立できませんでした。",
                        502,
                    )
                    return

                if _is_redirect_status(stream.status_code):
                    stream_errored = True
                    logger.warning(
                        "OpenAI stream redirect blocked model=%s status=%d",
                        model,
                        stream.status_code,
                    )
                    if circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    yield _stream_error_event(
                        f"Redirects are not permitted from OpenAI provider (HTTP {stream.status_code})",
                        stream.status_code,
                    )
                    return

                if stream.status_code >= 400:
                    stream_errored = True
                    err_detail = (
                        prefetched_err_detail
                        if prefetched_err_detail is not None
                        else _read_bounded_stream_error_text(stream)
                    )
                    try:
                        err_json = json.loads(err_detail)
                        if isinstance(err_json, dict) and "error" in err_json:
                            err_obj = err_json["error"]
                            err_detail = (
                                err_obj.get("message", err_detail)
                                if isinstance(err_obj, dict)
                                else str(err_obj)
                            )
                    except Exception:
                        pass
                    logger.warning(
                        "OpenAI stream HTTP error model=%s status=%d",
                        model,
                        stream.status_code,
                    )
                    if stream.status_code >= 500:
                        app_state.market.report_circuit_result("openai_compatible", success=False)
                        circuit_probe_claimed = False
                    elif circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    err_msg = _public_openai_error_message(
                        Exception(err_detail), stream.status_code
                    )
                    yield _stream_error_event(err_msg, stream.status_code)
                    return

                _stream_deadline = time.monotonic() + max(
                    float(MISTRAL_API_TIMEOUT_SEC) * 3.0, 180.0
                )
                inline_splitter = (
                    _InlineThinkingStreamSplitter() if include_thinking is not None else None
                )
                for line_str in _iter_bounded_sse_lines(stream, _OPENAI_MAX_STREAM_BYTES):
                    if time.monotonic() > _stream_deadline:
                        stream_errored = True
                        logger.warning(
                            "OpenAI stream exceeded total duration deadline model=%s",
                            model,
                        )
                        if circuit_probe_claimed:
                            app_state.market.release_circuit_probe("openai_compatible")
                            circuit_probe_claimed = False
                        yield _stream_error_event(
                            "ストリーム応答がタイムアウトしました。",
                            504,
                        )
                        return
                    if line_str.startswith("data:"):
                        data_part = line_str.removeprefix("data:").strip()
                        if data_part == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_part)
                        except (ValueError, TypeError) as c_err:
                            logger.debug("Failed parsing SSE chunk: %s", c_err)
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        chunk_err = chunk.get("error")
                        if chunk_err is not None and chunk_err is not False:
                            stream_errored = True
                            err_status = _parse_stream_error_status(chunk_err)
                            raw_err_msg = (
                                chunk_err.get("message", "")
                                if isinstance(chunk_err, dict)
                                else str(chunk_err)
                            )
                            logger.warning(
                                "OpenAI stream in-band SSE error model=%s status=%d",
                                model,
                                err_status,
                            )
                            if err_status >= 500:
                                app_state.market.report_circuit_result(
                                    "openai_compatible", success=False
                                )
                                circuit_probe_claimed = False
                            elif circuit_probe_claimed:
                                app_state.market.release_circuit_probe("openai_compatible")
                                circuit_probe_claimed = False
                            yield _stream_error_event(
                                _public_openai_error_message(
                                    Exception(raw_err_msg), err_status
                                ),
                                err_status,
                            )
                            return
                        saw_upstream_chunk = True
                        chunk_usage = chunk.get("usage")
                        if isinstance(chunk_usage, dict) and chunk_usage:
                            last_usage = chunk_usage
                        choices = chunk.get("choices") or []
                        if (
                            choices
                            and isinstance(choices, list)
                            and isinstance(choices[0], dict)
                        ):
                            raw_delta = choices[0].get("delta")
                            delta = raw_delta if isinstance(raw_delta, dict) else {}
                            delta_text = _extract_openai_delta_content(delta.get("content"))
                            # Capture reasoning deltas separately
                            r_val = (
                                delta.get("reasoning_content")
                                or delta.get("reasoning")
                                or delta.get("thinking")
                            )

                            if delta_text:
                                if inline_splitter is not None:
                                    for ev_kind, ev_text in inline_splitter.feed(delta_text):
                                        if not ev_text:
                                            continue
                                        if ev_kind == "delta":
                                            full_parts.append(ev_text)
                                            yield {"type": "delta", "text": ev_text}
                                        elif include_thinking is True:
                                            yield {"type": "thinking", "text": ev_text}
                                else:
                                    full_parts.append(delta_text)
                                    yield {"type": "delta", "text": delta_text}
                            if r_val:
                                r_text = _extract_openai_reasoning_text(r_val)
                                if r_text:
                                    if include_thinking is True:
                                        yield {"type": "thinking", "text": r_text}
                                    elif include_thinking is None and not delta_text:
                                        full_parts.append(r_text)
                                        yield {"type": "delta", "text": r_text}

                if inline_splitter is not None:
                    for ev_kind, ev_text in inline_splitter.flush():
                        if not ev_text:
                            continue
                        if ev_kind == "delta":
                            full_parts.append(ev_text)
                            yield {"type": "delta", "text": ev_text}
                        elif include_thinking is True:
                            yield {"type": "thinking", "text": ev_text}

                if not saw_upstream_chunk:
                    stream_errored = True
                    logger.warning(
                        "OpenAI stream ended without any upstream JSON chunks model=%s",
                        model,
                    )
                    if circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    yield _stream_error_event(
                        "AIサービス（OpenAI互換）から有効なストリーム応答を受信できませんでした。",
                        502,
                    )
                    return

                app_state.market.report_circuit_result("openai_compatible", success=True)
                circuit_probe_claimed = False
                if isinstance(last_usage, dict) and last_usage:
                    app_state.ai.record_openai_usage(last_usage, model=model)
            finally:
                _close_stream_context(stream_cm, stream)

        yield {"type": "done", "text": "".join(full_parts)}

    except GeneratorExit:
        client_disconnected = True
        raise
    except Exception as exc:
        stream_errored = True
        raw_status = getattr(getattr(exc, "response", None), "status_code", None)
        resp_status = (
            raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
        )
        # Same rule as call_openai_chat: only communication-class failures and
        # explicit provider 5xx responses count against the circuit breaker.
        # Application bugs without an HTTP response must not open it.
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            status_code = 504
        elif isinstance(exc, (httpx.TransportError, ConnectionError, OSError)):
            status_code = 503
        elif resp_status is not None:
            status_code = resp_status
        else:
            status_code = 500
        is_provider_failure = isinstance(
            exc, (httpx.TransportError, ConnectionError, TimeoutError, OSError)
        ) or (resp_status is not None and resp_status >= 500)
        if is_provider_failure:
            app_state.market.report_circuit_result("openai_compatible", success=False)
            circuit_probe_claimed = False
        elif circuit_probe_claimed:
            app_state.market.release_circuit_probe("openai_compatible")
            circuit_probe_claimed = False
        logger.error(
            "OpenAI stream exception error_type=%s status=%d: %s",
            type(exc).__name__,
            status_code,
            _sanitize_error_message(str(exc)),
        )
        yield _stream_error_event(_public_openai_error_message(exc, status_code), status_code)
    finally:
        _close_call_owned_openai_client(client)
        if circuit_probe_claimed:
            if client_disconnected and saw_upstream_chunk and not stream_errored:
                app_state.market.report_circuit_result("openai_compatible", success=True)
            else:
                app_state.market.release_circuit_probe("openai_compatible")
            circuit_probe_claimed = False


def _gen_token() -> str:
    import secrets

    return secrets.token_hex(4)


def call_openai_chat_with_tools(
    api_key: str,
    messages: list[Any],
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int = 1000,
    max_tool_iterations: int = 5,
    temperature: float | None = None,
    reasoning_effort: str | None = None,
    response_format: Any = None,
    cache_key_override: str | None = None,
) -> dict[str, Any]:
    """Execute OpenAI Chat Completion with autonomous tool calling agent loop."""


    _proxy: Any = current_app
    flask_app: Any = _proxy._get_current_object() if has_app_context() else None

    max_tool_calls_per_turn = 8
    max_tool_argument_chars = 16_384
    max_tool_call_id_chars = 128
    max_tool_result_chars = 32_000

    def _tool_loop_error(message: str) -> dict[str, Any]:
        # Mirrors services/ai_service.py: a malformed provider payload must
        # surface as a graceful 502-shaped error, not an AttributeError.
        return {"error": {"message": message, "status_code": 502}}

    # SVC-07: a malformed ``messages`` payload is a caller bug that must fail
    # fast; silently coercing it to an empty conversation makes the model
    # answer unanchored and can burn the full tool-call budget on junk.
    if not isinstance(messages, list) or not messages:
        return _tool_loop_error("messages must be a non-empty list")


    def _serialize_tool_result(value: Any) -> str:
        try:
            serialized = json.dumps(
                _json_safe_tool_value(value), ensure_ascii=False, allow_nan=False
            )
        except (TypeError, ValueError, RecursionError):
            serialized = json.dumps(
                {"error": "ツール結果のシリアライズに失敗しました"}, ensure_ascii=False
            )
        if len(serialized) > max_tool_result_chars:
            return json.dumps(
                {"error": "ツール結果が大きすぎるため省略しました"}, ensure_ascii=False
            )
        return serialized

    active_tools = tools if tools is not None else MISTRAL_FINANCIAL_TOOLS
    # SVC-07: messages is guaranteed to be a non-empty list by the guard above;
    # no defensive coercion — a caller bug must not become an empty conversation.
    current_messages = list(messages)

    # SVC-08: mirror the Mistral twin's normalization — this public helper is
    # also used by tests/integrations, so a malformed value must not raise a
    # raw ValueError/TypeError out of the agent loop.
    try:
        normalized_iterations = int(max_tool_iterations)
    except (TypeError, ValueError, OverflowError):
        normalized_iterations = 5
    max_tool_iterations = max(1, min(normalized_iterations, MAX_TOOL_ITERATIONS))

    for iteration in range(max_tool_iterations):
        use_cache = iteration == 0 and not active_tools
        response = call_openai_chat(
            api_key,
            current_messages,
            max_tokens=max_tokens,
            use_cache=use_cache,
            response_format=response_format if not active_tools else None,
            tools=active_tools if active_tools else None,
            cache_key_override=f"{cache_key_override}_iter{iteration}"
            if cache_key_override
            else None,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
        )

        if "error" in response:
            return response

        choices = response.get("choices") or []
        if not choices or not isinstance(choices, list):
            return response

        # Mirror the Mistral path guard (services/ai_service.py): a broken
        # proxy can return non-dict choices, which would otherwise raise an
        # unhandled AttributeError on ``.get`` below.
        if not isinstance(choices[0], dict):
            return _tool_loop_error("AIサービスから不正な応答を受信しました")
        msg = choices[0].get("message") or {}
        if not isinstance(msg, dict):
            return _tool_loop_error("AIサービスから不正なメッセージを受信しました")
        tool_calls = msg.get("tool_calls")
        if not tool_calls or not isinstance(tool_calls, list):
            # Model gave final direct answer
            if response_format is not None and active_tools:
                # If the model already returned a valid structured JSON response
                # matching the requested schema, avoid an extra formatting round-trip.
                pydantic_target = (
                    response_format
                    if isinstance(response_format, type) and issubclass(response_format, BaseModel)
                    else None
                )
                direct_raw = msg.get("parsed") if isinstance(msg.get("parsed"), dict) else msg.get("content")
                if direct_raw:
                    parsed_direct, _ = _extract_and_parse_openai_json(
                        direct_raw, pydantic_cls=pydantic_target
                    )
                    if parsed_direct is not None:
                        if pydantic_target is not None:
                            try:
                                validated = pydantic_target.model_validate(parsed_direct).model_dump()
                                msg["parsed"] = validated
                                msg["content"] = validated
                                return response
                            except Exception:
                                pass
                        else:
                            msg["parsed"] = parsed_direct
                            return response
                current_messages.append(build_assistant_text_message(msg))
                current_messages.append(
                    {
                        "role": "user",
                        "content": "上記の分析結果を要求されたスキーマ形式のJSONで整形して出力してください。",
                    }
                )
                return call_openai_chat(
                    api_key,
                    current_messages,
                    max_tokens=max_tokens,
                    use_cache=False,
                    response_format=response_format,
                    reasoning_effort=reasoning_effort,
                    temperature=temperature,
                )
            return response

        logger.info(
            "OpenAI agent loop turn %d: model requested %d tool calls",
            iteration + 1,
            len(tool_calls),
        )

        # Truncate BEFORE building the assistant message: the assistant turn
        # must reference exactly the tool_call_ids that get executed below,
        # otherwise providers reject the next request with HTTP 400
        # ("An assistant message with 'tool_calls' must be followed by tool
        # messages ...").
        if len(tool_calls) > max_tool_calls_per_turn:
            logger.warning(
                "OpenAI agent loop truncated excessive tool calls: "
                "turn=%d count=%d limit=%d",
                iteration + 1,
                len(tool_calls),
                max_tool_calls_per_turn,
            )
            tool_calls = tool_calls[:max_tool_calls_per_turn]

        # Normalize each requested tool call once, before building the
        # assistant turn.  A provider/proxy can return a non-string ``id`` or a
        # non-object ``function``; the previous code sliced ``id`` and called
        # ``.get`` on ``function`` directly, so such a payload raised
        # TypeError/AttributeError and surfaced as an unhandled 500 instead of
        # the typed 502 envelope.  The assistant message must reference exactly
        # the sanitized ids the tool results below use, otherwise the next
        # provider request is rejected for a dangling tool_call_id.
        normalized_entries: list[tuple[dict[str, Any], bool]] = []
        seen_tc_ids: set[str] = set()
        for idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                logger.warning(
                    "OpenAI agent loop dropped a non-object tool call: turn=%d index=%d",
                    iteration + 1,
                    idx,
                )
                continue

            fn = tc.get("function")
            if not isinstance(fn, dict):
                logger.warning(
                    "OpenAI agent loop dropped a tool call without a function object: "
                    "turn=%d index=%d",
                    iteration + 1,
                    idx,
                )
                continue

            raw_id = tc.get("id")
            if isinstance(raw_id, str) and len(raw_id) > max_tool_call_id_chars:
                logger.warning("OpenAI agent loop rejected an oversized tool call id")
                return _tool_loop_error("AIツール呼び出しの引数が大きすぎます")
            tc_id = raw_id if isinstance(raw_id, str) and raw_id else ""
            if not tc_id:
                tc_id = f"call_{iteration}_{idx}_{_gen_token()}"
            if tc_id in seen_tc_ids:
                suffix = f"_{idx}_{_gen_token()}"
                prefix_len = max(1, max_tool_call_id_chars - len(suffix))
                tc_id = f"{tc_id[:prefix_len]}{suffix}"
            seen_tc_ids.add(tc_id)

            call_invalid = False
            raw_name = fn.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                fn_name = raw_name.strip()[:80]
            else:
                fn_name = "unknown_tool"
                call_invalid = True

            fn_args = fn.get("arguments")
            if fn_args is None:
                fn_args = "{}"
            if isinstance(fn_args, str) and len(fn_args) > max_tool_argument_chars:
                logger.warning("OpenAI agent loop rejected an oversized tool call payload")
                return _tool_loop_error("AIツール呼び出しの引数が大きすぎます")
            if isinstance(fn_args, dict):
                try:
                    serialized_args = json.dumps(fn_args, ensure_ascii=False, allow_nan=False)
                except (TypeError, ValueError, RecursionError):
                    logger.warning(
                        "OpenAI agent loop rejected unserializable tool arguments: tool=%s",
                        fn_name,
                    )
                    call_invalid = True
                    fn_args = "{}"
                else:
                    if len(serialized_args) > max_tool_argument_chars:
                        logger.warning(
                            "OpenAI agent loop rejected an oversized tool call payload"
                        )
                        return _tool_loop_error("AIツール呼び出しの引数が大きすぎます")
                    fn_args = serialized_args
            elif not isinstance(fn_args, str):
                logger.warning(
                    "OpenAI agent loop replaced a non-text tool argument payload: "
                    "tool=%s argument_type=%s",
                    fn_name,
                    type(fn_args).__name__,
                )
                call_invalid = True
                fn_args = "{}"

            normalized_entries.append(
                (
                    {
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": fn_name, "arguments": fn_args},
                    },
                    call_invalid,
                )
            )

        if not normalized_entries:
            return _tool_loop_error("AIサービスから不正なツール呼び出しを受信しました")

        normalized_tcs = [tc for tc, _ in normalized_entries]
        # Normalize assistant message for OpenAI/Ollama compatibility:
        # Some compatible servers reject 'content: None' while others accept it.
        # Ensure clean dict structure with role and tool_calls preserved.
        assistant_turn_msg = {
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": normalized_tcs,
        }
        current_messages.append(assistant_turn_msg)

        def _exec_single_tool(entry: tuple[dict[str, Any], bool]) -> dict[str, Any]:
            tc, is_invalid = entry

            def _execute() -> dict[str, Any]:
                tc_id = tc["id"]
                fn = tc["function"]
                fn_name = fn["name"]
                fn_args = fn["arguments"]
                try:
                    if is_invalid:
                        raise TypeError("tool function payload is malformed")
                    tool_output = execute_mistral_tool_call(fn_name, fn_args)
                    tool_content = _serialize_tool_result(tool_output)
                except Exception as tool_err:
                    # Mirror the Mistral twin: one failing tool must not abort
                    # the whole agent loop or leak implementation details into
                    # the model prompt.
                    logger.warning(
                        "OpenAI tool execution error for %s error_type=%s",
                        fn_name,
                        type(tool_err).__name__,
                    )
                    tool_content = _serialize_tool_result(
                        {"error": "ツールの実行に失敗しました"}
                    )
                return {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": fn_name,
                    "content": tool_content,
                }

            if flask_app is not None:
                with flask_app.app_context():
                    return _execute()
            return _execute()

        if len(normalized_entries) > 1:
            with DaemonThreadPoolExecutor(
                max_workers=min(len(normalized_entries), 4), thread_name_prefix="openai-tool-exec"
            ) as executor:
                tool_messages = list(executor.map(_exec_single_tool, normalized_entries))
            current_messages.extend(tool_messages)
        else:
            for entry in normalized_entries:
                current_messages.append(_exec_single_tool(entry))

    # If loop finishes without direct answer, call one last synthesis
    return call_openai_chat(
        api_key,
        current_messages,
        max_tokens=max_tokens,
        use_cache=False,
        response_format=response_format,
        reasoning_effort=reasoning_effort,
        temperature=temperature,
    )


def analyze_chart_image_with_openai(
    api_key: str,
    image_data: str,
    symbol: str = "",
    market: str = "",
    custom_prompt: str = "",
    model: str | None = None,
) -> dict[str, Any]:
    """Analyze a chart image using an OpenAI-compatible Vision API (multimodal)."""
    if not image_data or not isinstance(image_data, str) or not image_data.strip():
        return {"error": "画像データが不正です。"}

    target_model = model or get_openai_model()

    image_url, image_err = normalize_chart_image_url(image_data)
    if image_err or not image_url:
        return {"error": image_err or "画像データが不正です。"}

    if is_preview_api_key(api_key):
        preview_resp = build_preview_chat_response(
            [
                {
                    "role": "user",
                    "content": f"{symbol or '対象銘柄'} チャート画像分析 {custom_prompt}".strip(),
                }
            ]
        )
        return {
            "symbol": symbol,
            "market": market,
            "model": preview_resp.get("model", "preview-mode"),
            "analysis": extract_chat_content(preview_resp),
            "analyzed_at": datetime.now(UTC).isoformat(),
            "provider": "openai_compatible",
            "preview": True,
        }

    safe_sym = _sanitize_prompt_text(symbol, 16) if symbol else "対象銘柄"
    user_text = (
        f"{safe_sym} の株価チャート画像を視覚的に分析してください。\n"
        "【分析タスク】\n"
        "1. チャート上の主要なトレンド（上昇・下降・保ち合い）\n"
        "2. 視覚的に確認できるサポートライン・レジスタンスラインの水準\n"
        "3. チャートパターン（ダブルボトム/トップ、三尊天井、逆三尊、三角保ち合い等）の検出\n"
        "4. 移動平均線やオシレーター等のテクニカル指標の配置と示唆\n"
        "5. 短期・中期の見通しと注目すべき価格ブレイクアウトポイント\n"
    )
    if custom_prompt:
        user_text += f"\n【ユーザーからの追加指示】\n{_sanitize_prompt_text(custom_prompt, 500)}\n"

    messages = [
        {
            "role": "system",
            "content": (
                "あなたは高度なテクニカル・チャート分析の専門家です。提供されたチャート画像（ローソク足、"
                "テクニカル指標等）を視覚的に精密に読み取り、客観的で実践的な分析レポートを作成してください。"
            ),
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        },
    ]

    response = call_openai_chat(
        api_key,
        messages=messages,
        max_tokens=2048,
        temperature=0.2,
        _model_override=target_model,
        use_cache=False,
    )
    if not isinstance(response, dict):
        return {"error": "チャート画像の分析に失敗しました"}
    if "error" in response:
        err_obj = response["error"]
        if isinstance(err_obj, dict):
            err_msg = str(err_obj.get("message", ""))
            err_status = err_obj.get("status_code")
        else:
            err_msg = str(err_obj)
            err_status = None
        # Detect vision unsupported errors from provider
        err_lower = err_msg.lower()
        if (
            "image" in err_lower
            or "multimodal" in err_lower
            or "vision" in err_lower
            or (
                err_status == 400
                and "url" not in err_lower
                and "openai_base_url" not in err_lower
                and "api key" not in err_lower
                and "apiキー" not in err_msg
            )
        ):
            return {
                "error": {
                    "message": (
                        f"選択されたモデル ({target_model}) は画像認識（Vision）に対応していません。"
                        "gpt-4o等のマルチモーダルモデルを設定するか、Mistral（Pixtral）に切り替えてください。"
                    ),
                    "status_code": (
                        err_status
                        if isinstance(err_status, int) and not isinstance(err_status, bool)
                        else 400
                    ),
                }
            }
        return response

    content = extract_chat_content(response)
    return {
        "symbol": symbol,
        "market": market,
        "model": target_model,
        "analysis": content,
        "analyzed_at": datetime.now(UTC).isoformat(),
        "provider": "openai_compatible",
    }


def get_openai_embeddings_batch(
    texts: list[str],
    api_key: str | None = None,
    model: str | None = None,
    batch_size: int = 32,
) -> list[list[float] | None]:
    """Compute semantic embeddings using OpenAI-compatible /v1/embeddings API."""
    if not texts:
        return []

    if is_preview_api_key(api_key):
        return [None] * len(texts)

    if app_state.market.is_circuit_open("openai_compatible"):
        logger.warning("OpenAI-compatible circuit is open. Skipping embeddings call.")
        return [None] * len(texts)

    target_model = model or get_openai_embeddings_model()
    base_url = get_openai_base_url()
    ok_url, url_reason = validate_outbound_base_url(base_url)
    if not ok_url:
        logger.warning(
            "Blocked OpenAI embeddings call to invalid base_url %r: %s",
            _safe_base_url_for_log(base_url),
            url_reason,
        )
        return [None] * len(texts)
    endpoint = f"{base_url}/embeddings"
    headers = _build_openai_headers(api_key)

    results: list[list[float] | None] = [None] * len(texts)

    # Filter non-empty texts while tracking original indices to prevent HTTP 400
    valid_items: list[tuple[int, str]] = [
        (idx, t.strip()[:4000])
        for idx, t in enumerate(texts)
        if isinstance(t, str) and t.strip()
    ]

    if not valid_items:
        return results

    try:
        parsed_batch_size = int(batch_size)
    except (TypeError, ValueError, OverflowError):
        parsed_batch_size = 32
    effective_batch_size = max(1, min(parsed_batch_size, 128))

    for i in range(0, len(valid_items), effective_batch_size):
        chunk = valid_items[i : i + effective_batch_size]
        chunk_texts = [text for _, text in chunk]
        payload = {
            "model": target_model,
            "input": chunk_texts,
        }
        client: Any = None
        circuit_probe_claimed = False
        try:
            with app_state.ai.openai_call_semaphore:
                allowed, circuit_probe_claimed, deny_reason = app_state.market.enter_circuit_call(
                    "openai_compatible"
                )
                if not allowed:
                    logger.warning(
                        "OpenAI embeddings skipped (%s); remaining batches fall back to None.",
                        deny_reason or "unavailable",
                    )
                    break
                client = _get_openai_client(base_url, api_key)
                resp = _bounded_httpx_request(
                    client,
                    "POST",
                    endpoint,
                    max_bytes=_OPENAI_MAX_RESPONSE_BYTES,
                    context="OpenAI embeddings",
                    json=payload,
                    headers=headers,
                )
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as json_err:
                    if circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    logger.debug(
                        "OpenAI embeddings returned invalid JSON (graceful fallback): %s",
                        json_err,
                    )
                    break
                if not isinstance(data, dict):
                    if circuit_probe_claimed:
                        app_state.market.release_circuit_probe("openai_compatible")
                        circuit_probe_claimed = False
                    logger.debug(
                        "OpenAI embeddings returned non-object JSON payload (graceful fallback)"
                    )
                    break
                app_state.market.report_circuit_result("openai_compatible", success=True)
                circuit_probe_claimed = False
                # N20-01: account embedding token usage like the chat path
                # (call_openai_chat records usage; the embeddings path never
                # did, so OpenAI embedding spend stayed at zero). Usage is
                # best-effort: ignore missing/malformed bodies.
                usage = data.get("usage")
                if isinstance(usage, dict):
                    app_state.ai.record_openai_usage(usage, model=target_model)
                raw_data_val = data.get("data")
                raw_data = raw_data_val if isinstance(raw_data_val, list) else []
                for fallback_idx, item in enumerate(raw_data):
                    if not isinstance(item, dict):
                        continue
                    pos = item.get("index")
                    # bool is a subclass of int: ``index: true`` must not be
                    # accepted as position 1 and map an embedding to the wrong
                    # input text.
                    if (
                        isinstance(pos, bool)
                        or not isinstance(pos, int)
                        or pos < 0
                        or pos >= len(chunk)
                    ):
                        pos = fallback_idx
                    if 0 <= pos < len(chunk):
                        orig_idx = chunk[pos][0]
                        emb = item.get("embedding")
                        if isinstance(emb, list) and orig_idx < len(results):
                            results[orig_idx] = emb
            else:
                if resp.status_code >= 500:
                    app_state.market.report_circuit_result("openai_compatible", success=False)
                    circuit_probe_claimed = False
                elif circuit_probe_claimed:
                    app_state.market.release_circuit_probe("openai_compatible")
                    circuit_probe_claimed = False
                logger.debug(
                    "OpenAI embeddings returned HTTP %d: %s (graceful fallback)",
                    resp.status_code,
                    _sanitize_error_message(resp.text[:200]),
                )
                if _is_redirect_status(resp.status_code):
                    logger.warning(
                        "OpenAI embeddings aborted after redirect response (HTTP %d); "
                        "remaining batches fall back to None",
                        resp.status_code,
                    )
                    break
                if resp.status_code >= 500 and app_state.market.is_circuit_open(
                    "openai_compatible"
                ):
                    logger.warning(
                        "OpenAI embeddings aborted after server error (HTTP %d); "
                        "circuit breaker open, remaining batches fall back to None",
                        resp.status_code,
                    )
                    break
                # M8 (2026-11-07 review): permanent client errors (auth
                # failure, unknown model, malformed request) and explicit
                # 429 rate-limit responses cannot succeed on immediately
                # following batches; stop instead of flooding the provider.
                if resp.status_code == 429:
                    logger.warning(
                        "OpenAI embeddings aborted after rate limit (HTTP 429); "
                        "remaining batches fall back to None",
                    )
                    break
                if 400 <= resp.status_code < 500:
                    logger.warning(
                        "OpenAI embeddings aborted after client error (HTTP %d); "
                        "remaining batches fall back to None",
                        resp.status_code,
                    )
                    break
        except Exception as exc:
            raw_status = getattr(getattr(exc, "response", None), "status_code", None)
            if raw_status is None:
                raw_status = getattr(exc, "status_code", None)
            resp_status = (
                raw_status
                if isinstance(raw_status, int) and not isinstance(raw_status, bool)
                else None
            )
            is_provider_failure = isinstance(
                exc, (httpx.TransportError, ConnectionError, OSError)
            ) or (resp_status is not None and resp_status >= 500)
            if is_provider_failure:
                app_state.market.report_circuit_result("openai_compatible", success=False)
                circuit_probe_claimed = False
            elif circuit_probe_claimed:
                app_state.market.release_circuit_probe("openai_compatible")
                circuit_probe_claimed = False
            logger.debug(
                "OpenAI embeddings call failed (fallback to None): %s",
                _sanitize_error_message(str(exc)),
            )
            if resp_status == 429:
                logger.warning(
                    "OpenAI embeddings aborted after rate limit exception (HTTP 429); "
                    "remaining batches fall back to None",
                )
                break
            if resp_status is not None and 400 <= resp_status < 500:
                logger.warning(
                    "OpenAI embeddings aborted after client error exception (HTTP %d); "
                    "remaining batches fall back to None",
                    resp_status,
                )
                break
            if is_provider_failure and app_state.market.is_circuit_open("openai_compatible"):
                logger.warning(
                    "OpenAI embeddings aborted after provider failure; "
                    "circuit breaker open, remaining batches fall back to None",
                )
                break
        finally:
            if circuit_probe_claimed:
                app_state.market.release_circuit_probe("openai_compatible")
                circuit_probe_claimed = False
            _close_call_owned_openai_client(client)

    return results
