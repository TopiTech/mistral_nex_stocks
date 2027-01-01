"""
Validation utilities for the application.
"""

# pylint: disable=cyclic-import

import json
import logging
import math
import re
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from schemas.stocks import HeatmapQueryRequest, ScreenerQueryRequest
from utils.normalization import finite_float, is_bool_like

logger = logging.getLogger(__name__)


def strip_trailing_commas(text: str) -> str:
    r"""Remove commas before a closing brace/bracket, outside string literals only.

    A regex like ``re.sub(r",\s*([\]}])", r"\1", text)`` also rewrites text
    inside JSON string values: ``{"summary": "売上は増加, } ただし..."}``
    silently lost its `` , } `` sequence. Track string/escape state in one
    linear pass so only structural trailing commas are removed.

    Shared by every ad-hoc JSON repair path so the behaviour cannot drift.
    """
    out: list[str] = []
    in_str = False
    escape = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


_CHAT_CONTENT_PROVIDER_ERROR = "(AIサービスから有効な応答を取得できませんでした)"
# Deeply nested dict content raises RecursionError from json.dumps/str (the
# helpers must always return a str, never propagate that to the stream/repair
# pipeline), so it gets the same failure-sentinel treatment as other
# unextractable responses.
_CHAT_CONTENT_TOO_DEEP = "(応答構造が深すぎるため抽出できませんでした)"
_CHAT_CONTENT_FAILURE_PREFIXES = (
    _CHAT_CONTENT_PROVIDER_ERROR,
    "(空の応答が返されました)",
    "(テキストの抽出に失敗しました)",
    "(応答が返されませんでした)",
    "(不予期の応答形式:",
    # L4 (2026-11-07 review): the sixth sentinel emitted by extract_chat_content
    # — the thinking-only response — was missing from this list, so the repair
    # pipeline treated the sentinel string as usable content and burned a
    # provider call "repairing" it instead of failing fast to the fallback.
    "(思考プロセスのみの応答でした)",
    _CHAT_CONTENT_TOO_DEEP,
)


def _is_chat_content_failure(value: Any) -> bool:
    """Whether ``extract_chat_content`` returned one of its failure sentinels."""
    return isinstance(value, str) and (
        value == "応答が空です" or value.startswith(_CHAT_CONTENT_FAILURE_PREFIXES)
    )


class StockPayloadDict(TypedDict, total=False):
    """Type definition for normalized stock payload dictionary."""

    symbol: str
    name: str
    price: float | str
    change: float | str
    change_pct: float | str
    change_percent: float | str
    volume: int | str
    market_cap: float | str
    pe_ratio: float | str
    high_52w: float | str
    low_52w: float | str
    sector: str
    industry: str
    currency: str
    market: str
    is_open: bool
    sparkline: list[float]
    tv_symbol: str
    market_state: str
    previous_close: float | str | None
    chart_data: list[dict[str, Any]]
    ohlc_data: list[dict[str, Any]]
    high: float | str | None
    low: float | str | None
    open: float | str | None
    exchange: str | None
    snapshot_ts_ms: int
    shares: float | int | None
    avg_price: float | None
    avg_fx_rate: float | None
    portfolio_value: float | None
    portfolio_pl: float | None
    fifty_two_week_high: float | str | None
    fifty_two_week_low: float | str | None
    dividend_yield: float | None
    eps: float | str | None
    beta: float | str | None
    forward_pe: float | str | None
    price_to_book: float | str | None
    target_mean_price: float | str | None
    recommendation: str | None
    next_earnings: str | None
    shares_outstanding: float | int | None
    float_shares: float | int | None
    held_percent_insiders: float | str | None
    held_percent_institutions: float | str | None
    short_ratio: float | str | None
    short_percent_of_float: float | str | None
    fifty_day_average: float | str | None
    two_hundred_day_average: float | str | None
    price_to_sales: float | str | None
    enterprise_to_ebitda: float | str | None
    profit_margins: float | str | None
    return_on_equity: float | str | None
    debt_to_equity: float | str | None
    free_cashflow: float | str | None
    operating_cashflow: float | str | None


class ScreenerFilterSchema(ScreenerQueryRequest):
    """Schema for validating screener query parameters."""

    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    sector: str = Field(default="", max_length=100)


class HeatmapFilterSchema(HeatmapQueryRequest):
    """Schema for validating heatmap query parameters."""

    model_config = ConfigDict(str_strip_whitespace=True)

    group_by: Literal["sector", "industry", "market_cap"] = "sector"
    size_by: Literal["market_cap", "volume", "equal"] = "market_cap"
    color_by: Literal["change_pct", "pe_ratio"] = "change_pct"


class NewsSummaryModel(BaseModel):
    """ニュース要約用の3セクション構造化モデル"""

    us: str = Field(description="US市場の要約文 (複数行)")
    jp: str = Field(description="日本市場の要約文 (複数行)")
    trends: str = Field(description="トレンド情報の要約文 (複数行)")


class StockAnalysis(BaseModel):
    """個別銘柄のAI分析結果用の構造化モデル (2026仕様)"""

    model_config = ConfigDict(allow_inf_nan=False)

    recommendation: str = Field(
        description="Investment recommendation",
        pattern="^(強い買い|買い|中立|売り|強い売り)$",
    )
    sentiment: str = Field(description="Market sentiment", pattern="^(強気|中立|弱気)$")
    target_price_3m: float = Field(description="3-month target price")
    upside_3m: str = Field(description="3-month upside percentage, e.g. '+10%'")
    confidence: str = Field(description="Analysis confidence level", pattern="^(高|中|低)$")
    analysis_summary: str = Field(description="100-character summary of analysis")
    key_catalysts: list[str] = Field(description="Key catalysts (up to 3 items)", max_length=3)
    risk_factors: list[str] = Field(description="Risk factors (up to 2 items)", max_length=2)
    technical_analysis: str = Field(description="Technical analysis summary (50 chars max)")
    fundamental_analysis: str = Field(description="Fundamental analysis summary (50 chars max)")
    latest_news_impact: str = Field(description="Impact of latest news (90 chars max)")


class TechnicalLineItem(BaseModel):
    """テクニカル描画線の個別要素モデル"""

    model_config = ConfigDict(allow_inf_nan=False)

    id: str = Field(description="線の識別子 (例: line_1)")
    type: str = Field(description="線の種類 (support, resistance, trend, breakout)")
    label: str = Field(description="ラベル名 (例: 主要下値支持線)")
    color: str = Field(description="描画カラーコード (例: #00ff88, #ff4444)")
    style: str = Field(description="線のスタイル (solid, dashed, dotted)")
    start_date: str = Field(description="開始日 (YYYY-MM-DD)")
    start_price: float = Field(description="開始価格")
    end_date: str = Field(description="終了日 (YYYY-MM-DD)")
    end_price: float = Field(description="終了価格")
    description: str = Field(description="ラインの解説・根拠")


class TechnicalLinesResult(BaseModel):
    """テクニカル描画線データの全体モデル (Mistral chat.parse 用)"""

    summary: str = Field(description="テクニカル分析サマリー")
    trend_bias: str = Field(description="トレンド傾向 (Bullish, Bearish, Neutral)")
    lines: list[TechnicalLineItem] = Field(description="検出されたテクニカル線リスト")


class SearchServiceStatusSchema(BaseModel):
    """Schema for validating search service health status."""

    tavily_ok: bool
    ddgs_ok: bool
    news_cache_keys: int


class DefaultSymbolsSchema(BaseModel):
    """Schema for default symbols passed to templates."""

    us: list[str]
    jp: list[str]
    idx: list[str]


def _clean_reasoning_tags(text: str, preserve_for_history: bool = False) -> str:
    """Clean reasoning/thinking tags (XML or brackets) from output unless explicitly preserved."""
    if preserve_for_history or not text or not isinstance(text, str):
        return text
    cleaned = text
    had_tags = False
    if "<thought>" in cleaned or "<thinking>" in cleaned or "<think>" in cleaned:
        had_tags = True
        cleaned = re.sub(
            r"<(?:thought|thinking|think)>.*?(?:</(?:thought|thinking|think)>|$)", "", cleaned, flags=re.DOTALL
        )
    if "[THINK]" in cleaned or "[REASONING]" in cleaned:
        had_tags = True
        cleaned = re.sub(
            r"\[(?:THINK|REASONING)\].*?(?:\[/(?:THINK|REASONING)\]|$)", "", cleaned, flags=re.DOTALL
        )
    cleaned = cleaned.strip()
    if had_tags:
        return cleaned
    return cleaned if cleaned else text


def extract_chat_content(response, preserve_for_history: bool = False):
    """
    Chat Completions レスポンス用（/v1/chat/completions）。
    Mistral APIが返すcontentフォーマット:
    - string: 'text content here'
    - list: [{'type': 'text', 'text': '...'}, ...]

    preserve_for_history=True の場合、reasoning対応モデルで返却される
    thinkingチャンクも保持する。表示用途には従来どおり
    思考タグを除去した最終テキストのみを返す。
    """
    if not response:
        return "応答が空です"
    if isinstance(response, dict) and response.get("object") == "error":
        logger.warning(
            "extract_chat_content: provider returned an error object error_type=%s",
            type(response.get("message")).__name__,
        )
        return _CHAT_CONTENT_PROVIDER_ERROR
    if isinstance(response, dict) and "error" in response:
        err = response["error"]
        logger.warning(
            "extract_chat_content: provider returned an error payload error_type=%s",
            type(err).__name__,
        )
        return _CHAT_CONTENT_PROVIDER_ERROR

    try:
        # First, log the response structure for debugging
        logger.debug(
            "extract_chat_content: response type=%s, has_choices=%s",
            type(response).__name__,
            ("choices" in response if isinstance(response, dict) else hasattr(response, "choices")),
        )

        # Handle both dict and object responses
        if isinstance(response, dict):
            choices = response.get("choices")
        elif hasattr(response, "choices"):
            choices = response.choices
        else:
            choices = None

        if not choices:
            logger.warning(
                "extract_chat_content: response has no choices response_type=%s",
                type(response).__name__,
            )
            return _CHAT_CONTENT_PROVIDER_ERROR

        # Get message from choice
        first_choice = choices[0]
        if isinstance(first_choice, dict):
            message = first_choice.get("message", {})
        elif hasattr(first_choice, "message"):
            message = first_choice.message
        else:
            message = {}

        # Get content from message (with reasoning_content / reasoning / thinking fallback)
        if isinstance(message, dict):
            content = message.get("content")
            if content is None or (isinstance(content, str) and not content.strip()) or (
                isinstance(content, list) and len(content) == 0
            ):
                reasoning_alt = (
                    message.get("reasoning_content")
                    or message.get("reasoning")
                    or message.get("thinking")
                )
                if not reasoning_alt and isinstance(message.get("reasoning_details"), list):
                    parts = []
                    for rd in message["reasoning_details"]:
                        if isinstance(rd, dict) and "text" in rd:
                            parts.append(str(rd["text"]))
                        elif isinstance(rd, str):
                            parts.append(rd)
                    if parts:
                        reasoning_alt = "".join(parts)
                if reasoning_alt:
                    content = reasoning_alt
        elif hasattr(message, "content"):
            content = message.content
            if content is None or (isinstance(content, str) and not content.strip()) or (
                isinstance(content, list) and len(content) == 0
            ):
                reasoning_alt = (
                    getattr(message, "reasoning_content", None)
                    or getattr(message, "reasoning", None)
                    or getattr(message, "thinking", None)
                )
                if not reasoning_alt:
                    obj_rd = getattr(message, "reasoning_details", None)
                    if isinstance(obj_rd, list):
                        parts = []
                        for rd in obj_rd:
                            if isinstance(rd, dict) and "text" in rd:
                                parts.append(str(rd["text"]))
                            elif hasattr(rd, "text") and getattr(rd, "text", None) is not None:
                                parts.append(str(rd.text))
                            elif isinstance(rd, str):
                                parts.append(rd)
                        if parts:
                            reasoning_alt = "".join(parts)
                if reasoning_alt:
                    content = reasoning_alt
        else:
            content = None

        if content is None or (isinstance(content, str) and not content.strip()) or (
            isinstance(content, list) and len(content) == 0
        ):
            if isinstance(first_choice, dict) and first_choice.get("text"):
                content = first_choice["text"]
            elif hasattr(first_choice, "text") and getattr(first_choice, "text", None):
                content = first_choice.text

        # 2026 Structured Outputs: content might be a BaseModel instance
        if isinstance(content, BaseModel):
            return content.model_dump_json()

        logger.debug("extract_chat_content: content_type=%s", type(content).__name__)

        # Case 1: content is a string (most common)
        if isinstance(content, str):
            if content.strip():
                cleaned = _clean_reasoning_tags(content.strip(), preserve_for_history)
                return cleaned if (cleaned or preserve_for_history) else "(思考プロセスのみの応答でした)"
            logger.warning("extract_chat_content: empty string content")
            return "(空の応答が返されました)"

        # Case 2: content is a list of chunks
        if isinstance(content, list):
            text_chunks: list[str] = []
            thinking_chunks: list[str] = []
            logger.debug(
                "extract_chat_content: processing list with %d chunks",
                len(content),
            )
            for idx, chunk in enumerate(content):
                logger.debug(
                    "extract_chat_content: chunk[%d] type=%s, keys=%s",
                    idx,
                    type(chunk).__name__,
                    list(chunk.keys()) if isinstance(chunk, dict) else "N/A",
                )
                if isinstance(chunk, str):
                    if chunk:
                        text_chunks.append(chunk)
                elif isinstance(chunk, dict):
                    # Check if this chunk is a thinking/reasoning chunk without
                    # misclassifying explicit text chunks that carry null thinking keys.
                    raw_chunk_type = chunk.get("type")
                    chunk_type_norm = (
                        raw_chunk_type.strip().lower()
                        if isinstance(raw_chunk_type, str)
                        else ""
                    )
                    think_val = chunk.get("thinking")
                    r_val = chunk.get("reasoning_content") or chunk.get("reasoning")
                    has_think_val = (
                        isinstance(think_val, list) and len(think_val) > 0
                    ) or (isinstance(think_val, str) and bool(think_val))
                    has_r_val = isinstance(r_val, str) and bool(r_val)
                    is_thinking = (
                        chunk_type_norm in ("thinking", "reasoning")
                        or has_think_val
                        or has_r_val
                    )
                    if is_thinking:
                        # Extract thinking content
                        if isinstance(think_val, list):
                            for item in think_val:
                                if isinstance(item, dict):
                                    t = item.get("text") or item.get("value") or item.get("content")
                                    if isinstance(t, str) and t:
                                        thinking_chunks.append(t)
                                elif isinstance(item, str) and item:
                                    thinking_chunks.append(item)
                                elif hasattr(item, "text"):
                                    t = item.text
                                    if isinstance(t, str) and t:
                                        thinking_chunks.append(t)
                        elif isinstance(think_val, str) and think_val:
                            thinking_chunks.append(think_val)

                        if isinstance(r_val, str) and r_val:
                            thinking_chunks.append(r_val)

                        # Some thinking chunks might carry text directly
                        if not think_val and not r_val:
                            t_val = chunk.get("text") or chunk.get("value")
                            if isinstance(t_val, str) and t_val:
                                thinking_chunks.append(t_val)
                    else:
                        if chunk_type_norm in (
                            "citation",
                            "reference",
                            "document_url",
                            "tool_reference",
                            "file",
                        ):
                            # Skip non-text metadata chunks for chat content
                            pass
                        else:
                            # Standard text chunk
                            text_val = (
                                chunk.get("text") or chunk.get("value") or chunk.get("content")
                            )
                            if isinstance(text_val, str) and text_val:
                                text_chunks.append(text_val)
                else:
                    # Handle Python objects (from Mistral SDK: ThinkChunk, TextChunk, etc.)
                    try:
                        chunk_type_name = type(chunk).__name__.lower()
                        raw_obj_type = getattr(chunk, "type", None)
                        obj_type_norm = (
                            raw_obj_type.strip().lower()
                            if isinstance(raw_obj_type, str)
                            else ""
                        )
                        think_val = getattr(chunk, "thinking", None)
                        r_val = getattr(chunk, "reasoning_content", None) or getattr(
                            chunk, "reasoning", None
                        )
                        has_think_obj_val = (
                            isinstance(think_val, list) and len(think_val) > 0
                        ) or (isinstance(think_val, str) and bool(think_val))
                        has_r_obj_val = isinstance(r_val, str) and bool(r_val)
                        is_think_obj = (
                            obj_type_norm in ("thinking", "reasoning")
                            or has_think_obj_val
                            or has_r_obj_val
                            or ("think" in chunk_type_name and obj_type_norm != "text")
                        )
                        if is_think_obj:
                            if isinstance(think_val, list):
                                for item in think_val:
                                    if hasattr(item, "text"):
                                        t = item.text
                                        if isinstance(t, str) and t:
                                            thinking_chunks.append(t)
                                    elif isinstance(item, dict):
                                        t = (
                                            item.get("text")
                                            or item.get("value")
                                            or item.get("content")
                                        )
                                        if isinstance(t, str) and t:
                                            thinking_chunks.append(t)
                                    elif isinstance(item, str) and item:
                                        thinking_chunks.append(item)
                            elif isinstance(think_val, str) and think_val:
                                thinking_chunks.append(think_val)

                            if isinstance(r_val, str) and r_val:
                                thinking_chunks.append(r_val)

                            if not think_val and not r_val and hasattr(chunk, "text"):
                                t = chunk.text
                                if isinstance(t, str) and t:
                                    thinking_chunks.append(t)
                        else:
                            if obj_type_norm in (
                                "citation",
                                "reference",
                                "document_url",
                                "tool_reference",
                                "file",
                            ):
                                pass
                            else:
                                for attr in ["text", "value", "content"]:
                                    if hasattr(chunk, attr):
                                        val = getattr(chunk, attr)
                                        if isinstance(val, str) and val:
                                            text_chunks.append(val)
                                            break
                    except Exception as exc:
                        logger.debug(
                            "extract_chat_content: error processing object chunk error_type=%s",
                            type(exc).__name__,
                        )

            final_text = "".join(text_chunks).strip()
            final_thinking = "".join(thinking_chunks).strip()

            if preserve_for_history:
                if final_thinking and final_text:
                    return f"<thinking>\n{final_thinking}\n</thinking>\n{final_text}"
                elif final_thinking:
                    return f"<thinking>\n{final_thinking}\n</thinking>"
                elif final_text:
                    return final_text
            else:
                if final_text:
                    cleaned_text = _clean_reasoning_tags(final_text, preserve_for_history=False)
                    if cleaned_text:
                        return cleaned_text
                if final_thinking:
                    logger.info(
                        "extract_chat_content: list content contained only thinking chunks; using thinking content as fallback (%d chars)",
                        len(final_thinking),
                    )
                    cleaned_thinking = _clean_reasoning_tags(
                        final_thinking, preserve_for_history=False
                    )
                    if cleaned_thinking:
                        return cleaned_thinking
                if final_text:
                    return "(思考プロセスのみの応答でした)"

            logger.warning(
                "extract_chat_content: list chunks but no text extracted chunk_count=%d",
                len(content),
            )
            return "(テキストの抽出に失敗しました)"

        # Case 3: content is a dict (shouldn't happen in normal chat, but handle it)
        if isinstance(content, dict):
            # type が 'json_object' で value が辞書の場合、value の中身を抽出する
            if content.get("type") == "json_object" and isinstance(content.get("value"), dict):
                content = content["value"]

            # Try to extract text field
            elif "text" in content and isinstance(content.get("text"), str):
                text = content["text"].strip()
                if text:
                    return _clean_reasoning_tags(text, preserve_for_history)
            # Try json serialization as fallback
            try:
                return json.dumps(content, ensure_ascii=False, allow_nan=False)
            except RecursionError:
                logger.warning(
                    "extract_chat_content: dict content is too deeply nested to serialize"
                )
                return _CHAT_CONTENT_TOO_DEEP
            except (TypeError, ValueError):
                try:
                    return str(content)
                except RecursionError:
                    logger.warning(
                        "extract_chat_content: dict content is too deeply nested to stringify"
                    )
                    return _CHAT_CONTENT_TOO_DEEP

        # Case 4: content is None or missing
        if content is None:
            logger.warning(
                "extract_chat_content: content is None message_type=%s",
                type(message).__name__,
            )
            return "(応答が返されませんでした)"

        # Case 5: Unexpected type
        logger.warning(
            "extract_chat_content: unexpected content type: %s",
            type(content).__name__,
        )
        return f"(不予期の応答形式: {type(content).__name__})"

    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        logger.warning(
            "extract_chat_content: response parsing failed error_type=%s",
            type(exc).__name__,
        )
        return _CHAT_CONTENT_PROVIDER_ERROR


def normalize_chat_parse_payload(response: Any) -> dict[str, Any] | None:
    """Extract a structured payload dict from a chat.parse / structured response.

    Handles the shapes produced by the Mistral SDK and API (D-3):
      * ``message.parsed``  - Pydantic instance (chat.parse SDK v2)
      * ``message.content`` as dict (parsed object)
      * ``message.content`` as JSON string
      * object-style responses (``response.choices``)

    Returns ``None`` when no usable structured payload can be extracted (e.g.
    the response is an error dict or contains only free text). Callers decide
    whether to fall back to text extraction / repair.
    """
    if isinstance(response, dict):
        if response.get("error"):
            return None
        choices = response.get("choices") or []
    else:
        choices = getattr(response, "choices", None) or []

    if not choices:
        return None
    choice = choices[0]
    if isinstance(choice, dict):
        message = choice.get("message") or {}
    else:
        message = getattr(choice, "message", None) or {}

    if isinstance(message, dict):
        parsed = message.get("parsed")
        content = message.get("content")
    else:
        parsed = getattr(message, "parsed", None)
        content = getattr(message, "content", None)

    payload = parsed if parsed is not None else content
    if payload is None:
        # Fallback: check alternative reasoning fields in message if content is None
        alt_content = None
        if isinstance(message, dict):
            alt_content = (
                message.get("reasoning_content")
                or message.get("reasoning")
                or message.get("thinking")
            )
        elif (
            hasattr(message, "reasoning_content")
            or hasattr(message, "reasoning")
            or hasattr(message, "thinking")
        ):
            alt_content = (
                getattr(message, "reasoning_content", None)
                or getattr(message, "reasoning", None)
                or getattr(message, "thinking", None)
            )
        if alt_content and isinstance(alt_content, str):
            try:
                extracted = extract_json_payload(alt_content)
                if extracted:
                    parsed_payload = json.loads(
                        extracted,
                        parse_constant=_reject_nonfinite,
                        parse_float=_reject_nonfinite_float,
                    )
                    if isinstance(parsed_payload, dict):
                        return parsed_payload
            except Exception:
                pass
        return None
    if isinstance(payload, dict):
        return payload
    if hasattr(payload, "model_dump"):
        try:
            return payload.model_dump()
        except (ValueError, TypeError, RecursionError):
            return None
    if isinstance(payload, str):
        try:
            parsed_payload = json.loads(
                payload,
                parse_constant=_reject_nonfinite,
                parse_float=_reject_nonfinite_float,
            )
            if isinstance(parsed_payload, dict):
                return parsed_payload
        except (ValueError, TypeError, RecursionError):
            # RecursionError (RuntimeError subclass) escapes json.loads for
            # pathologically nested JSON; treat it like any other
            # unparseable content so callers fall back instead of crashing.
            pass
        # Fallback to local extract_json_payload for strings with thinking tags or markdown fences
        try:
            extracted = extract_json_payload(payload)
            if extracted:
                parsed_payload = json.loads(
                    extracted,
                    parse_constant=_reject_nonfinite,
                    parse_float=_reject_nonfinite_float,
                )
                if isinstance(parsed_payload, dict):
                    return parsed_payload
        except Exception:
            pass
        return None
    if isinstance(payload, list):
        try:
            extracted_text = extract_chat_content(response)
            if extracted_text and not extracted_text.startswith("("):
                extracted_json = extract_json_payload(extracted_text)
                if extracted_json:
                    parsed_payload = json.loads(
                        extracted_json,
                        parse_constant=_reject_nonfinite,
                        parse_float=_reject_nonfinite_float,
                    )
                    if isinstance(parsed_payload, dict):
                        return parsed_payload
        except Exception:
            pass
        return None
    return None


def _reject_nonfinite(const_str: str) -> Any:
    """Reject non-standard JSON constants such as ``NaN`` and ``Infinity``."""
    raise ValueError(f"Non-finite JSON constant not allowed: {const_str}")


def _reject_nonfinite_float(num_str: str) -> float:
    """Reject numeric literals that overflow to inf (e.g. ``1e999``).

    ``parse_constant`` only sees ``NaN``/``Infinity`` literals, so a finite-
    looking literal that overflows ``float`` would otherwise enter the
    payload as ``inf`` and later fail ``json.dumps(..., allow_nan=False)``
    (or reach a consumer as a non-finite number).
    """
    parsed = float(num_str)
    if not math.isfinite(parsed):
        raise ValueError(f"Non-finite JSON number not allowed: {num_str}")
    return parsed


def _trim_trailing_partial_token(chunk: str) -> str:
    """Trim a trailing partial JSON key/value fragment in O(n) time without ReDoS."""
    end = len(chunk)
    while end > 0 and chunk[end - 1].isspace():
        end -= 1
    if end > 0 and chunk[end - 1] == ":":
        end -= 1
    while end > 0 and chunk[end - 1].isspace():
        end -= 1
    if end > 0 and chunk[end - 1] == '"':
        end -= 1
    while end > 0 and (
        "0" <= chunk[end - 1] <= "9"
        or "a" <= chunk[end - 1] <= "z"
        or "A" <= chunk[end - 1] <= "Z"
        or chunk[end - 1] == "_"
    ):
        end -= 1
    if end > 0 and chunk[end - 1] == '"':
        end -= 1
    while end > 0 and chunk[end - 1].isspace():
        end -= 1
    if end > 0 and chunk[end - 1] == ",":
        end -= 1
    return chunk[:end].rstrip()


def extract_json_payload(content, required_fields=None):
    """
    AIの出力から最初の JSON オブジェクトを抽出・自動修復。
    1. Direct dict/list check
    2. Markdown fence (```json ... ```) から抽出試行
    3. 構造化スタック追跡（{ および [）による領域特定および文法修復
    4. 途切れ（Truncation）時の自動補完・末尾ゴミ切り落とし（Progressive Truncation Salvage）
    5. コントロール文字・改行・末尾カンマ・引用符の修復試行
    6. トークン/正規表現による必須フィールド救済 (Fallback)
    """
    if isinstance(content, (dict, list)):
        return json.dumps(content, ensure_ascii=False, allow_nan=False)
    text = (content or "").strip()
    if not text:
        raise ValueError("空の応答です")

    # Strip thinking / thought tags so internal reasoning braces do not mislead the structural parser
    if "<thought>" in text or "<thinking>" in text or "<think>" in text:
        clean_text = re.sub(
            r"<(?:thought|thinking|think)>.*?(?:</(?:thought|thinking|think)>|$)", "", text, flags=re.DOTALL
        ).strip()
        if clean_text:
            text = clean_text

    def _escape_newlines_linear(s: str) -> str:
        """Escape unescaped newlines inside JSON string literals.

        Linear-time single-pass scan that tracks string/escape state without
        regex backtracking. Safe for arbitrarily long inputs (R7).
        """
        result = []
        in_str = False
        escape = False
        for ch in s:
            if escape:
                result.append(ch)
                escape = False
                continue
            if ch == "\\" and in_str:
                result.append(ch)
                escape = True
                continue
            if ch == '"':
                in_str = not in_str
                result.append(ch)
                continue
            if in_str and ch in ("\n", "\r"):
                result.append("\\n" if ch == "\n" else "\\r")
            else:
                result.append(ch)
        return "".join(result)

    def _clean_json_str(s: str) -> str:
        s = s.strip()
        # 末尾カンマの削除 (..., } -> ... }, ..., ] -> ... ])
        s = strip_trailing_commas(s)
        # 制御文字コードの除去
        s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
        return s

    def _replace_single_quoted_keys(src: str) -> str:
        """Convert Python-dict style single-quoted keys and values to double-quoted JSON.

        Keys were converted before, but a single-quoted *value* ('key': 'v') left
        the document invalid, so the repair pipeline fell through to the
        progressive cutback and returned an empty object, discarding every field
        of an otherwise well-formed LLM response. A single-quoted literal is
        converted only when it occupies a JSON value position (after ':', ',' or
        '[') and is followed by a structural delimiter (',', '}', ']' or end),
        so apostrophes inside prose are left untouched.
        """
        out: list[str] = []
        in_dquote = False
        escape = False
        i = 0
        n = len(src)
        key_re = re.compile(r"'([a-zA-Z0-9_]+)'(\s*:)")
        value_re = re.compile(r"'((?:[^'\\\r\n]|\\.)*)'")
        while i < n:
            ch = src[i]
            if in_dquote:
                out.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_dquote = False
                i += 1
                continue
            if ch == '"':
                in_dquote = True
                out.append(ch)
                i += 1
                continue
            if ch == "'":
                m_key = key_re.match(src, i)
                if m_key:
                    out.append(f'"{m_key.group(1)}"{m_key.group(2)}')
                    i = m_key.end()
                    continue
                prev_idx = i - 1
                while prev_idx >= 0 and src[prev_idx].isspace():
                    prev_idx -= 1
                prev_char = src[prev_idx] if prev_idx >= 0 else ""
                if prev_char in (":", ",", "["):
                    m_val = value_re.match(src, i)
                    if m_val:
                        after = m_val.end()
                        while after < n and src[after].isspace():
                            after += 1
                        if after >= n or src[after] in ",}]":
                            inner = (
                                m_val.group(1)
                                .replace('\\"', '"')
                                .replace('"', '\\"')
                                .replace("\\'", "'")
                            )
                            out.append(f'"{inner}"')
                            i = m_val.end()
                            continue
            out.append(ch)
            i += 1
        return "".join(out)

    def _try_json_parse(s: str):
        if not s:
            return None, s
        s = _clean_json_str(s)
        # 1. Standard json.loads
        try:
            obj = json.loads(
                s,
                parse_constant=_reject_nonfinite,
                parse_float=_reject_nonfinite_float,
            )
            return obj, s
        except (ValueError, TypeError, RecursionError):
            pass

        # 2. strict=False (allows raw newlines inside string literals)
        try:
            obj = json.loads(
                s,
                strict=False,
                parse_constant=_reject_nonfinite,
                parse_float=_reject_nonfinite_float,
            )
            return obj, json.dumps(obj, ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            pass

        # 3. Single quote keys fix (string-aware to protect quotes inside double-quoted values)
        try:
            sq_fixed = _replace_single_quoted_keys(s)
            obj = json.loads(
                sq_fixed,
                strict=False,
                parse_constant=_reject_nonfinite,
                parse_float=_reject_nonfinite_float,
            )
            return obj, json.dumps(obj, ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            pass

        # 4. Escape unescaped newlines inside strings (R7: linear scan, no ReDoS)
        try:
            escaped = _escape_newlines_linear(s)
            obj = json.loads(
                escaped,
                strict=False,
                parse_constant=_reject_nonfinite,
                parse_float=_reject_nonfinite_float,
            )
            return obj, json.dumps(obj, ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            pass

        return None, s

    def _strip_unpaired_trailing_backslash(s: str) -> str:
        """Strip a trailing backslash only if the run of trailing backslashes is odd."""
        count = 0
        for ch in reversed(s):
            if ch == "\\":
                count += 1
            else:
                break
        if count % 2 == 1:
            return s[:-1]
        return s

    # Stage 0: Direct full text parse
    try:
        obj, fixed_s = _try_json_parse(text)
        if obj is not None:
            return fixed_s
    except RecursionError:
        pass

    # Stage 1: Markdown fence (O(n) linear scan to avoid regex backtracking on huge inputs)
    pos = 0
    text_len = len(text)
    while pos < text_len:
        fence_start = text.find("```", pos)
        if fence_start == -1:
            break
        content_start = fence_start + 3
        if text[content_start : content_start + 4].lower() == "json" and (
            content_start + 4 >= text_len
            or text[content_start + 4] in (" ", "\t", "\r", "\n", "{", "[")
        ):
            content_start += 4
        close_idx = text.find("```", content_start)
        if close_idx == -1:
            candidate = text[content_start:].strip()
            pos = text_len
        else:
            candidate = text[content_start:close_idx].strip()
            pos = close_idx + 3
        if not candidate:
            continue
        try:
            obj, fixed_s = _try_json_parse(candidate)
            if obj is not None:
                return fixed_s
        except RecursionError:
            pass

    # Truncate text only for progressive salvage stages if unusually large to avoid CPU exhaustion
    if len(text) > 100000:
        text = text[:100000]

    # Stage 2 & 3: Stack-based balance search & salvage
    first_idx = -1
    for idx, ch in enumerate(text):
        if ch in ("{", "["):
            first_idx = idx
            break

    if first_idx != -1:
        sub_text = text[first_idx:]

        # Fast path: try parsing the full sub_text. Works for valid JSON of
        # any size (nesting depth, not length, is what matters). Catches
        # RecursionError from pathological nesting so we can skip the
        # expensive stack-based salvage below.
        try:
            obj, fixed_s = _try_json_parse(sub_text)
            if obj is not None:
                return fixed_s
        except RecursionError:
            pass

        # Stack-based salvage is O(n) memory + O(n²) time in the worst case and
        # produces candidates that can hit Python's json.loads recursion limit
        # on deeply nested inputs. Skip it for oversized sub_text and fall
        # through to the regex-extraction stage, which is bounded.
        _STACK_SALVAGE_MAX_LEN = 8000
        if len(sub_text) > _STACK_SALVAGE_MAX_LEN:
            logger.debug(
                "Skipping stack-based JSON salvage: sub_text too large (%d > %d)",
                len(sub_text),
                _STACK_SALVAGE_MAX_LEN,
            )
        else:
            # Deep stack tracking
            stack = []
            in_str = False
            escape = False

            for i, ch in enumerate(sub_text):
                if escape:
                    escape = False
                    continue
                if ch == "\\" and in_str:
                    escape = True
                    continue
                if ch == '"':
                    in_str = not in_str
                    continue
                if not in_str:
                    if ch in ("{", "["):
                        stack.append("}" if ch == "{" else "]")
                    elif ch in ("}", "]") and stack and stack[-1] == ch:
                        stack.pop()
                        if not stack:
                            candidate = sub_text[: i + 1]
                            obj_c, fixed_c = _try_json_parse(candidate)
                            if obj_c is not None:
                                return fixed_c

            # Truncation & malformed boundary salvage
            working = sub_text.rstrip()

            # Step A: Direct closure of open string and stack delimiters
            if in_str:
                clean_working = _strip_unpaired_trailing_backslash(working)
                simple_salvage = clean_working + '"' + "".join(reversed(stack))
            else:
                simple_salvage = working + "".join(reversed(stack))

            obj_simple, fixed_simple = _try_json_parse(simple_salvage)
            if obj_simple is not None:
                logger.info("JSON salvaged by direct stack closure")
                return fixed_simple

            # Step B: Progressive cutback from the end to salvage complete elements.
            # Bounded to avoid O(n²) CPU exhaustion on pathological inputs.
            _SALVAGE_MAX_ATTEMPTS = 500
            if in_str:
                working = _strip_unpaired_trailing_backslash(working)
                working += '"'

            _attempts = 0
            for attempt_len in range(len(working) - 1, 0, -1):
                if _attempts >= _SALVAGE_MAX_ATTEMPTS:
                    break
                _attempts += 1
                chunk = working[:attempt_len].rstrip()
                chunk = _trim_trailing_partial_token(chunk)
                if not chunk:
                    break

                rem_stack = []
                st_in_str = False
                st_escape = False
                for ch in chunk:
                    if st_escape:
                        st_escape = False
                        continue
                    if ch == "\\" and st_in_str:
                        st_escape = True
                        continue
                    if ch == '"':
                        st_in_str = not st_in_str
                        continue
                    if not st_in_str:
                        if ch in ("{", "["):
                            rem_stack.append("}" if ch == "{" else "]")
                        elif ch in ("}", "]") and rem_stack and rem_stack[-1] == ch:
                            rem_stack.pop()

                salvaged = chunk
                if st_in_str:
                    salvaged += '"'
                salvaged += "".join(reversed(rem_stack))

                obj_s, fixed_s = _try_json_parse(salvaged)
                if obj_s is not None:
                    logger.info(
                        "JSON salvaged by progressive stack closure (removed %d trailing chars)",
                        len(working) - len(chunk),
                    )
                    return fixed_s

    # Stage 4: Token/Regex extraction fallback
    fields_to_check = list(required_fields or ["recommendation", "sentiment", "target_price_3m"])
    matched_fields = [f for f in fields_to_check if f'"{f}"' in text or f"'{f}'" in text]
    if matched_fields:
        try:
            recovered = {}
            for f in set(fields_to_check + ["summary", "trend_bias", "analysis_summary", "lines"]):
                escaped = re.escape(f)
                # Both quote styles: single-quoted (Python-dict style) fields are
                # listed by matched_fields above, so the extractor must be able
                # to read them or the salvage returns nothing.
                m = re.search(
                    rf"""["']{escaped}["']\s*:\s*(?:"([^"]*)"|'([^']*)')""", text
                )
                if m:
                    recovered[f] = (
                        m.group(1) if m.group(1) is not None else m.group(2)
                    )[:2000]
                else:
                    m_arr = re.search(
                        rf"""["']{escaped}["']\s*:\s*(\[[^\]]*\]|\{{[^\}}]*\}})""", text
                    )
                    if m_arr:
                        raw_arr = m_arr.group(1)
                        try:
                            try:
                                recovered[f] = json.loads(
                                    raw_arr,
                                    strict=False,
                                    parse_constant=_reject_nonfinite,
                                    parse_float=_reject_nonfinite_float,
                                )
                            except (json.JSONDecodeError, ValueError):
                                recovered[f] = json.loads(
                                    _replace_single_quoted_keys(raw_arr),
                                    strict=False,
                                    parse_constant=_reject_nonfinite,
                                    parse_float=_reject_nonfinite_float,
                                )
                        except (json.JSONDecodeError, ValueError, TypeError) as exc:
                            logger.debug(
                                "Failed to parse field '%s' JSON during salvage error_type=%s",
                                f,
                                type(exc).__name__,
                            )
                    else:
                        m_num = re.search(
                            rf"""["']{escaped}["']\s*:\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?=\s*[,}}\]])""",
                            text,
                        )
                        if m_num:
                            raw_num = m_num.group(1)
                            try:
                                parsed_num: int | float = (
                                    float(raw_num)
                                    if ("." in raw_num or "e" in raw_num.lower())
                                    else int(raw_num)
                                )
                                if math.isfinite(parsed_num):
                                    recovered[f] = parsed_num
                            except (ValueError, TypeError, OverflowError):
                                pass
            if recovered:
                logger.info("JSON salvaged by partial token/regex field extraction")
                return json.dumps(recovered, ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError, re.error) as exc:
            logger.debug("Failed to salvage JSON manually error_type=%s", type(exc).__name__)

    raise ValueError("JSONブロックの抽出に失敗しました (構文エラーの可能性あり)")


_RECOMMENDATION_NORM_MAP: dict[str, str] = {
    "強い買い": "強い買い",
    "強気買い": "強い買い",
    "strong buy": "強い買い",
    "strong_buy": "強い買い",
    "strongbuy": "強い買い",
    "買い": "買い",
    "買": "買い",
    "buy": "買い",
    "outperform": "買い",
    "positive": "買い",
    "中立": "中立",
    "hold": "中立",
    "neutral": "中立",
    "売り": "売り",
    "売": "売り",
    "sell": "売り",
    "underperform": "売り",
    "強い売り": "強い売り",
    "弱気売り": "強い売り",
    "strong sell": "強い売り",
    "strong_sell": "強い売り",
    "strongsell": "強い売り",
}

_SENTIMENT_NORM_MAP: dict[str, str] = {
    "強気": "強気",
    "bullish": "強気",
    "positive": "強気",
    "中立": "中立",
    "neutral": "中立",
    "弱気": "弱気",
    "bearish": "弱気",
    "negative": "弱気",
}

_CONFIDENCE_NORM_MAP: dict[str, str] = {
    "高": "高",
    "high": "高",
    "中": "中",
    "medium": "中",
    "mid": "中",
    "moderate": "中",
    "低": "低",
    "low": "低",
}


def _finite_float_or_none(val: Any) -> float | None:
    """Coerce an untrusted LLM value to a finite float, or return ``None``.

    ``float(10**400)`` raises ``OverflowError`` (not ``ValueError``); LLM JSON
    can legitimately contain such integers. Every numeric boundary in this
    module must treat that as "not a usable number" instead of letting the
    exception escape and turn a malformed analysis into a 500.
    """
    return finite_float(val, None)


def _clean_numeric_price(val: Any) -> float | None:
    """Safely parse and clean a numeric price from diverse LLM output shapes."""
    if val is None or is_bool_like(val):
        return None
    if isinstance(val, (int, float)):
        return _finite_float_or_none(val)
    if isinstance(val, str):
        cleaned = re.sub(r"[¥$€£,]", "", val.strip())
        # Leading-dot decimals (".5") and scientific notation ("1.5e2") are
        # valid numeric spellings: the old pattern matched "5" / "1.5" and
        # silently returned a value 10x / 100x off.
        m = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", cleaned)
        if m:
            try:
                num = float(m.group(0))
                return num if math.isfinite(num) else None
            except ValueError:
                return None
    return None


def _normalize_analysis_aliases(result: dict[str, Any]) -> dict[str, Any]:
    """Normalize common field name and value variations produced by diverse LLM providers."""
    if not isinstance(result, dict):
        return result
    res = dict(result)
    if "analysis_summary" not in res or not res["analysis_summary"]:
        for alias in ("summary", "overview", "analysis", "conclusion", "details"):
            if alias in res and isinstance(res[alias], str) and res[alias].strip():
                res["analysis_summary"] = res[alias]
                break
    if "recommendation" not in res or not res["recommendation"]:
        for alias in ("rating", "verdict", "action", "signal", "stance"):
            if alias in res and isinstance(res[alias], str) and res[alias].strip():
                res["recommendation"] = res[alias]
                break
    if "sentiment" not in res or not res["sentiment"]:
        for alias in ("market_sentiment", "tone"):
            if alias in res and isinstance(res[alias], str) and res[alias].strip():
                res["sentiment"] = res[alias]
                break
    if "target_price_3m" not in res or res["target_price_3m"] is None:
        for alias in ("target_price", "price_target", "target"):
            if alias in res and res[alias] is not None:
                res["target_price_3m"] = res[alias]
                break
    if (
        "upside_3m" not in res
        or res["upside_3m"] is None
        or (isinstance(res["upside_3m"], str) and not res["upside_3m"].strip())
    ):
        for alias in ("upside", "upside_percent", "expected_upside", "expected_return"):
            if alias in res and res[alias] is not None:
                val = res[alias]
                numeric_val = (
                    _finite_float_or_none(val) if isinstance(val, (int, float)) else None
                )
                if numeric_val is not None:
                    sign = "+" if numeric_val > 0 else ""
                    res["upside_3m"] = f"{sign}{numeric_val}%"
                else:
                    res["upside_3m"] = str(val)
                break

    # The analysis API contract declares upside_3m as a percentage string and
    # the detail UI calls String.prototype.includes on it. A model that returns
    # a bare number (e.g. {"upside_3m": 12.5}) previously passed validation and
    # normalization unchanged, so the browser threw instead of rendering the
    # analysis. Canonicalize every non-string, non-null value here, where all
    # upstream shapes (structured response, repaired JSON, aliases) converge.
    if (
        "upside_3m" in res
        and res["upside_3m"] is not None
        and not isinstance(res["upside_3m"], str)
    ):
        raw_upside = res["upside_3m"]
        if is_bool_like(raw_upside):
            res["upside_3m"] = str(raw_upside)
        else:
            try:
                numeric_upside = float(raw_upside)
            except (TypeError, ValueError, OverflowError):
                res["upside_3m"] = str(raw_upside)
            else:
                if math.isfinite(numeric_upside):
                    sign = "+" if numeric_upside > 0 else ""
                    res["upside_3m"] = f"{sign}{numeric_upside}%"
                else:
                    res["upside_3m"] = str(raw_upside)
    if "confidence" not in res or not res["confidence"]:
        for alias in ("confidence_level", "certainty", "conviction"):
            if alias in res and isinstance(res[alias], str) and res[alias].strip():
                res["confidence"] = res[alias]
                break
    if "key_catalysts" not in res or not res["key_catalysts"]:
        for alias in ("catalysts", "growth_catalysts", "positives"):
            if res.get(alias):
                res["key_catalysts"] = res[alias]
                break
    if "risk_factors" not in res or not res["risk_factors"]:
        for alias in ("risks", "risk", "negatives"):
            if res.get(alias):
                res["risk_factors"] = res[alias]
                break

    # Value normalization for recommendation (English -> Japanese standard)
    if "recommendation" in res and isinstance(res["recommendation"], str):
        rec_clean = res["recommendation"].strip().lower()
        if res["recommendation"] in _RECOMMENDATION_NORM_MAP:
            res["recommendation"] = _RECOMMENDATION_NORM_MAP[res["recommendation"]]
        elif rec_clean in _RECOMMENDATION_NORM_MAP:
            res["recommendation"] = _RECOMMENDATION_NORM_MAP[rec_clean]

    # Value normalization for sentiment (English -> Japanese standard)
    if "sentiment" in res and isinstance(res["sentiment"], str):
        sent_clean = res["sentiment"].strip().lower()
        if res["sentiment"] in _SENTIMENT_NORM_MAP:
            res["sentiment"] = _SENTIMENT_NORM_MAP[res["sentiment"]]
        elif sent_clean in _SENTIMENT_NORM_MAP:
            res["sentiment"] = _SENTIMENT_NORM_MAP[sent_clean]

    # Value normalization for confidence (English -> Japanese standard)
    if "confidence" in res and isinstance(res["confidence"], str):
        conf_clean = res["confidence"].strip().lower()
        if res["confidence"] in _CONFIDENCE_NORM_MAP:
            res["confidence"] = _CONFIDENCE_NORM_MAP[res["confidence"]]
        elif conf_clean in _CONFIDENCE_NORM_MAP:
            res["confidence"] = _CONFIDENCE_NORM_MAP[conf_clean]

    # Value normalization for target_price_3m (currency symbols / cleanable numbers only)
    if "target_price_3m" in res:
        val = res["target_price_3m"]
        if isinstance(val, str):
            # Only convert if it actually contains cleanable numeric digits
            parsed_p = _clean_numeric_price(val)
            if parsed_p is not None:
                res["target_price_3m"] = parsed_p

    # Value normalization for lists if given as multiline/bullet-separated strings
    for list_key in ("key_catalysts", "risk_factors"):
        if list_key in res and isinstance(res[list_key], str):
            val_s = res[list_key].strip()
            # Only auto-split if explicitly multiline or bulleted list
            if "\n" in val_s or any(val_s.startswith(b) for b in ("•", "-", "*")):
                items = []
                for it in re.split(r"[\n;]+", val_s):
                    stripped_it = it.strip()
                    if not stripped_it:
                        continue
                    cleaned = re.sub(
                        r"^\s*(?:(?:[•\*]+|-(?!\d)|\d{1,3}[.)．、](?!\d))\s*)+",
                        "",
                        stripped_it,
                    ).strip()
                    if cleaned:
                        items.append(cleaned)
                if items:
                    res[list_key] = items

    return res


def _sanitize_non_finite_numbers(value: Any) -> dict[str, Any]:
    """Return a copy of *value* with NaN/Inf floats replaced by ``None``.

    LLM JSON can carry ``NaN``/``Infinity`` literals (from a repaired parse) or
    numbers that overflow to infinity (e.g. ``10**400``) in fields the
    normalizer passes through untouched. The normalized analysis result is
    streamed through strict JSON (``allow_nan=False``), which raises on them and
    aborts the whole response, so every float leaf — including unknown extra
    keys and nested containers — is normalized here. Iterative so deeply
    nested extras cannot exhaust the interpreter stack; a repeated container
    reference (cycle) is kept as-is instead of looping forever.
    """
    holder: list[Any] = [None]
    # Maps a source container id to its cleaned copy. Repeated references
    # (shared or cyclic) reuse the same copy instead of the raw container, so
    # no unsanitized alias can slip back in.
    cleaned_copies: dict[int, Any] = {}
    stack: list[tuple[Any, Any, Any]] = [(holder, 0, value)]
    while stack:
        parent, key, node = stack.pop()
        if isinstance(node, float):
            parent[key] = node if math.isfinite(node) else None
        elif isinstance(node, dict):
            existing = cleaned_copies.get(id(node))
            if existing is not None:
                parent[key] = existing
                continue
            cleaned_dict: dict[Any, Any] = {}
            cleaned_copies[id(node)] = cleaned_dict
            parent[key] = cleaned_dict
            for k, item in node.items():
                if isinstance(item, (dict, list, tuple)):
                    stack.append((cleaned_dict, k, item))
                elif isinstance(item, float):
                    cleaned_dict[k] = item if math.isfinite(item) else None
                else:
                    cleaned_dict[k] = item
        elif isinstance(node, (list, tuple)):
            existing = cleaned_copies.get(id(node))
            if existing is not None:
                parent[key] = existing
                continue
            cleaned_list: list[Any] = [None] * len(node)
            cleaned_copies[id(node)] = cleaned_list
            parent[key] = cleaned_list
            for idx, item in enumerate(node):
                if isinstance(item, (dict, list, tuple)):
                    stack.append((cleaned_list, idx, item))
                elif isinstance(item, float):
                    cleaned_list[idx] = item if math.isfinite(item) else None
                else:
                    cleaned_list[idx] = item
        else:
            parent[key] = node
    sanitized = holder[0]
    return sanitized if isinstance(sanitized, dict) else {}


def normalize_analysis_result(result: Any) -> dict[str, Any]:
    """Ensures all expected keys are present in the AI analysis result dictionary."""
    normalized = _normalize_analysis_aliases(dict(result) if isinstance(result, Mapping) else {})
    defaults = {
        "recommendation": "中立",
        "sentiment": "中立",
        "target_price_3m": 0,
        "upside_3m": "0%",
        "confidence": "低",
        "analysis_summary": "データが不足しているため保守的に中立判定",
        "key_catalysts": [],
        "risk_factors": [],
        "technical_analysis": "データ不足",
        "fundamental_analysis": "データ不足",
        "latest_news_impact": "データ不足",
    }
    for key, value in defaults.items():
        if key not in normalized or normalized[key] in (None, ""):
            normalized[key] = value
        elif isinstance(value, str):
            raw_val = normalized[key]
            if not isinstance(raw_val, str) or not raw_val.strip():
                normalized[key] = value

    if not isinstance(normalized.get("key_catalysts"), list):
        normalized["key_catalysts"] = [str(normalized.get("key_catalysts"))]
    else:
        normalized["key_catalysts"] = [
            str(item) for item in normalized["key_catalysts"] if item is not None
        ]
    if not isinstance(normalized.get("risk_factors"), list):
        normalized["risk_factors"] = [str(normalized.get("risk_factors"))]
    else:
        normalized["risk_factors"] = [
            str(item) for item in normalized["risk_factors"] if item is not None
        ]

    tp_clean = _finite_float_or_none(normalized.get("target_price_3m"))
    if tp_clean is None:
        normalized["target_price_3m"] = 0
    else:
        normalized["target_price_3m"] = tp_clean

    # Ensure the fallback flag is always present so consumers can unambiguously
    # distinguish a real analysis from a generated fallback (the fallback path
    # sets fallback_used=True in build_fallback_analysis_result).
    normalized["fallback_used"] = bool(normalized.get("fallback_used", False))

    # Pass-through extras (and alias-sourced values) may still hold NaN/Inf
    # floats that would fail strict JSON serialization / JSON.parse.
    return _sanitize_non_finite_numbers(normalized)


def validate_analysis_result(result):
    """Lightweight validation for AI analysis results.

    Accepts partial results (LLM function-calling may return a subset). Returns
    (True, "") when the result is considered usable; otherwise (False, reason).
    """
    if not isinstance(result, dict):
        return False, "result is not an object"

    normalized = _normalize_analysis_aliases(result)
    # Require at least one core field with a non-empty value to consider the result usable.
    text_core_fields = ("analysis_summary", "recommendation", "sentiment")
    core_fields = (*text_core_fields, "target_price_3m")

    def _has_core_value(field: str, val: object) -> bool:
        if val is None:
            return False
        if field in text_core_fields:
            return isinstance(val, str) and bool(val.strip())
        if isinstance(val, str):
            return bool(val.strip())
        return not is_bool_like(val)

    if not any(_has_core_value(k, normalized.get(k)) for k in core_fields):
        return False, "missing core analysis fields"

    # If specific fields are present and non-null, sanity-check their types (non-blocking)
    tpm = normalized.get("target_price_3m")
    if tpm is not None:
        if is_bool_like(tpm):
            return False, "target_price_3m must be numeric"
        if not isinstance(tpm, (int, float)):
            try:
                tpm = float(str(tpm))
            except (ValueError, TypeError, OverflowError):
                return False, "target_price_3m must be numeric"
        if _finite_float_or_none(tpm) is None:
            return False, "target_price_3m must be finite"

    if (
        normalized.get("key_catalysts") is not None
        and not isinstance(normalized.get("key_catalysts"), list)
    ):
        return False, "key_catalysts must be an array"
    if (
        normalized.get("risk_factors") is not None
        and not isinstance(normalized.get("risk_factors"), list)
    ):
        return False, "risk_factors must be an array"

    return True, ""


_SENSITIVE_DIAGNOSTIC_KEYWORDS = (
    "secret",
    "private",
    "diagnostic",
    "api_key",
    "token",
    "password",
    "bearer",
    "credential",
    "traceback",
)


def _is_sensitive_diagnostic(msg: str) -> bool:
    msg_lower = msg.lower()
    return any(keyword in msg_lower for keyword in _SENSITIVE_DIAGNOSTIC_KEYWORDS)


_ALLOWED_PROVIDER_ERROR_KEYS = frozenset({"status_code", "code", "type", "retry_after"})
# R17-09's contract is "non-sensitive scalar diagnostics only". Copying an
# allowed key without checking its value type let a provider echo a nested
# dict/list (request body, headers, prompt) straight back to the client.
_ALLOWED_PROVIDER_ERROR_SCALAR_TYPES = (str, int, float, bool)
_MAX_PROVIDER_ERROR_SCALAR_LEN = 200


def _sanitize_provider_error_scalar(value: Any) -> Any:
    """Return a safe scalar diagnostic value, or ``None`` to drop it."""
    if isinstance(value, bool):
        return value
    if is_bool_like(value):
        return bool(value)
    if not isinstance(value, _ALLOWED_PROVIDER_ERROR_SCALAR_TYPES):
        return None
    if isinstance(value, str):
        if _is_sensitive_diagnostic(value):
            return None
        from utils.text_utils import _sanitize_error_message

        return _sanitize_error_message(value)[:_MAX_PROVIDER_ERROR_SCALAR_LEN]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def sanitize_provider_error_info(raw_err: Any) -> dict[str, Any]:
    """Sanitize a provider error payload for safe client/cache exposure."""
    raw_msg = (
        raw_err.get("message", "unknown provider error")
        if isinstance(raw_err, dict)
        else str(raw_err)
    )
    if _is_sensitive_diagnostic(str(raw_msg)):
        display_msg = _CHAT_CONTENT_PROVIDER_ERROR
        logger.error("sanitize_provider_error_info received sensitive provider error: [REDACTED]")
    else:
        from utils.text_utils import _sanitize_error_message

        display_msg = _sanitize_error_message(raw_msg)
        logger.error("sanitize_provider_error_info received provider error: %s", display_msg)

    sanitized_error: dict[str, Any] = {"message": display_msg}
    if isinstance(raw_err, dict):
        for k, v in raw_err.items():
            if k == "message" or k not in _ALLOWED_PROVIDER_ERROR_KEYS:
                continue
            safe_value = _sanitize_provider_error_scalar(v)
            if safe_value is None:
                continue
            sanitized_error[k] = safe_value
    return sanitized_error


def safe_parse_analysis_result(
    response: Any, api_key: str, repair_func: Any = None
) -> dict[str, Any]:
    """Safely extracts, repairs, validates, and normalizes AI stock analysis results."""
    if repair_func is None:
        from services.ai_service import repair_analysis_json_with_llm

        repair_func = repair_analysis_json_with_llm
    from utils.formatting import build_fallback_analysis_result

    if isinstance(response, dict) and "error" in response:
        # R17-09: allowlist (defence in depth). Previously every non-message
        # key was copied verbatim, so a nested dict/list carrying a prompt or
        # secret (e.g. provider request echo) was returned to the client.
        # Keep only non-sensitive scalar diagnostics.
        sanitized_error = sanitize_provider_error_info(response["error"])
        display_msg = sanitized_error["message"]

        fb = build_fallback_analysis_result(f"AI解析APIエラー: {display_msg}")
        fb["provider_error"] = sanitized_error
        fb["parsed"] = False
        return fb

    result = normalize_chat_parse_payload(response)
    if isinstance(result, dict):
        result = _normalize_analysis_aliases(result)
    if not isinstance(result, dict):
        # Fallback to local extraction from string content before remote LLM repair
        content = extract_chat_content(response)
        has_usable_content = bool(content) and not _is_chat_content_failure(content)
        if has_usable_content:
            try:
                extracted = extract_json_payload(content)
                if extracted:
                    parsed_local = json.loads(extracted)
                    if isinstance(parsed_local, dict):
                        parsed_local = _normalize_analysis_aliases(parsed_local)
                        is_valid_local, _ = validate_analysis_result(parsed_local)
                        if is_valid_local:
                            result = parsed_local
            except Exception as loc_err:
                logger.debug(
                    "safe_parse_analysis_result local extraction skipped error_type=%s",
                    type(loc_err).__name__,
                )

        if not isinstance(result, dict) and has_usable_content:
            try:
                repaired_result, _ = repair_func(api_key, content)
                if isinstance(repaired_result, dict):
                    result = _normalize_analysis_aliases(repaired_result)
            except Exception as exc:
                logger.warning(
                    "safe_parse_analysis_result extraction-repair failed error_type=%s",
                    type(exc).__name__,
                )

    if not result:
        from utils.text_utils import _sanitize_error_message as _san

        _preview = _san(str(response)[:300]) if response else "(empty response)"
        logger.error("safe_parse_analysis_result failed to extract result from response: %s", _preview)
        fb = build_fallback_analysis_result("AI解析の構造化抽出に失敗しました")
        fb["parsed"] = False
        return fb

    result = _normalize_analysis_aliases(result)
    valid, reason = validate_analysis_result(result)
    if not valid:
        logger.info(
            "safe_parse_analysis_result validation failed (%s); attempting final repair", reason
        )
        try:
            serialized_result = json.dumps(
                _sanitize_non_finite_numbers(result),
                ensure_ascii=False,
                allow_nan=False,
            )
            repaired_result, _ = repair_func(api_key, serialized_result)
            if isinstance(repaired_result, dict):
                result = _normalize_analysis_aliases(repaired_result)
        except Exception as exc:
            logger.warning(
                "safe_parse_analysis_result final validation-repair failed error_type=%s",
                type(exc).__name__,
            )

    valid, reason = validate_analysis_result(result)
    if not valid:
        logger.warning("safe_parse_analysis_result rejected result after repair: %s", reason)
        fb = build_fallback_analysis_result(f"AI解析の検証に失敗しました ({reason})")
        fb["parsed"] = False
        return fb

    normalized_res = normalize_analysis_result(result)
    normalized_res["parsed"] = True
    return normalized_res


def build_assistant_text_message(msg: Mapping[str, Any]) -> dict[str, Any]:
    """Return a normalized assistant message for schema-formatting follow-up turns.

    Strips provider response fields such as an empty ``tool_calls: []`` array
    or provider-specific metadata that strict OpenAI-compatible endpoints
    reject when submitting the next turn without active tools.
    """
    raw_content = msg.get("content")
    if isinstance(raw_content, str):
        content: Any = raw_content
    elif isinstance(raw_content, list):
        content = list(raw_content)
    elif raw_content is None:
        content = ""
    else:
        content = str(raw_content)
    return {
        "role": "assistant",
        "content": content,
    }


from schemas.ai_portfolio import (
    AIPortfolioItemSchema,
    AiPortfolioItemSchema,
    AIPortfolioResponseSchema,
    AiPortfolioResponseSchema,
)

__all__ = [
    "AIPortfolioItemSchema",
    "AIPortfolioResponseSchema",
    "AiPortfolioItemSchema",
    "AiPortfolioResponseSchema",
]
