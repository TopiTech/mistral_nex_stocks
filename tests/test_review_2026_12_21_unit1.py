"""Regression tests for Unit 1 (REV-01..REV-06) fixes."""

from __future__ import annotations

import errno
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from app_state import app_state
from config import atomic_write
from routes.system.csp_report import _clean_csp_log_text, _sanitize_csp_report_for_log
from services import ai_service
from utils import stock_payload
from utils.disk_cache import StockDiskCache
from utils.text_utils import _sanitize_error_message, json_safe_tool_value
from utils.validators import extract_json_payload, normalize_chat_parse_payload


def test_rev01_json_safe_tool_value_strips_lone_surrogates():
    payload = {"name": "ACME\ud800Corp\udfff", "nested": ["ok\ud800"]}
    safe = json_safe_tool_value(payload)
    encoded = json.dumps(safe, ensure_ascii=False, allow_nan=False).encode("utf-8")
    decoded = json.loads(encoded.decode("utf-8"))
    assert "\ud800" not in decoded["name"]
    assert "\udfff" not in decoded["name"]
    assert "\ud800" not in decoded["nested"][0]


def test_rev01_csp_report_log_text_strips_lone_surrogates():
    cleaned = _clean_csp_log_text("https://\ud800.example.com\x00/a", 200)
    assert cleaned is not None
    cleaned.encode("utf-8")
    assert "\ud800" not in cleaned
    assert "\x00" not in cleaned

    report = _sanitize_csp_report_for_log(
        {"blocked-uri": "https://\ud800.example.com/path", "violated-directive": "img-src\udfff"}
    )
    json.dumps(report, ensure_ascii=False).encode("utf-8")


def test_rev02_normalize_chat_parse_payload_rejects_nonfinite_literals():
    for raw in (
        '{"recommendation": "買い", "target_price_3m": 150, "extra": NaN}',
        '{"recommendation": "買い", "target_price_3m": 150, "extra": Infinity}',
        '{"recommendation": "買い", "target_price_3m": 150, "extra": 1e999}',
    ):
        assert normalize_chat_parse_payload({"parsed": raw}) is None


def test_rev02_extract_json_payload_stage4_ignores_nonfinite_array_only():
    # Craft text that bypasses Stages 0-3 (trailing unclosed outer brace + prose
    # around separate fields) so Stage 4 regex salvage runs on `lines`.
    text = (
        'broken {"recommendation": "買い", "junk": ???, '
        '"lines": [1, NaN, 3]} trailing'
    )
    extracted = extract_json_payload(text, required_fields=["recommendation"])
    parsed = json.loads(extracted)
    assert parsed["recommendation"] == "買い"
    assert "lines" not in parsed


def test_rev02_ai_service_repair_rejects_nonfinite_json():
    fake_resp = {
        "choices": [{"message": {"content": '{"recommendation": "買い", "extra": NaN}'}}]
    }
    fallback = {"recommendation": "fallback"}
    with (
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(app_state.market, "is_circuit_open", return_value=False),
        patch.object(ai_service, "call_mistral_chat", return_value=fake_resp),
        patch(
            "utils.validators.normalize_chat_parse_payload",
            return_value=None,
        ),
        patch.object(
            ai_service,
            "extract_json_payload",
            return_value='{"recommendation": "買い", "extra": NaN}',
        ),
    ):
        parsed, _raw = ai_service._repair_json_with_llm(
            api_key="k",
            raw_content="bad",
            schema_name="analysis",
            schema={"type": "object", "properties": {"recommendation": {"type": "string"}}},
            required_fields=["recommendation"],
            max_tokens=200,
            cache_key_override="test-repair-key",
            fallback=fallback,
        )
    assert parsed == fallback


def test_rev02_call_mistral_chat_fallback_rejects_nonfinite_json():
    from pydantic import BaseModel

    class _Schema(BaseModel):
        recommendation: str

    raw_response = {
        "choices": [
            {"message": {"content": '{"extra": Infinity}'}}
        ],
        "usage": {},
    }
    fake_client = MagicMock()
    fake_client.chat.parse.return_value = raw_response

    with (
        patch.object(ai_service, "is_openai_provider", return_value=False),
        patch.object(app_state.ai, "get_or_create_mistral_client", return_value=fake_client),
        patch.object(app_state.ai, "record_mistral_usage"),
        patch.object(app_state.market, "is_circuit_open", return_value=False),
        patch.object(app_state.market, "enter_circuit_call", return_value=(True, False, "")),
        patch.object(app_state.market, "report_circuit_result"),
        patch.object(app_state.market, "release_circuit_probe"),
        patch(
            "utils.validators.extract_json_payload",
            return_value='{"extra": Infinity}',
        ),
    ):
        res = ai_service.call_mistral_chat(
            api_key="test-key",
            messages=[{"role": "user", "content": "hi"}],
            response_format=_Schema,
            use_cache=False,
        )
    msg = res["choices"][0]["message"]
    assert "parsed" not in msg


def test_rev03_sanitize_error_message_redacts_base64_bearer_token():
    msg = "Upstream rejected Bearer abcdefghij+Secret/Payload== due to auth"
    sanitized = _sanitize_error_message(msg)
    assert "Secret" not in sanitized
    assert "Payload" not in sanitized
    assert "[REDACTED]" in sanitized


def test_rev05_lightweight_and_fx_reads_keep_expired_disk_cache(tmp_path: Path):
    cache = StockDiskCache(cache_dir=tmp_path / "cache")
    cache.set("info_disk_USDJPY=X", {"regularMarketPrice": 152.5})
    cache.set(
        "info_disk_AAPL",
        {"regularMarketPrice": 200.0, "previousClose": 198.0, "shortName": "Apple"},
    )
    # Age both files past 24h TTL.
    for path in (tmp_path / "cache").glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["stored_at"] = 1.0
        path.write_text(json.dumps(data), encoding="utf-8")

    orig_cache = app_state.stock_disk_cache
    try:
        app_state.stock_disk_cache = cache
        with (
            patch.object(app_state.market, "current_indices_cache", {}),
            patch.object(stock_payload, "_read_market_usdjpy_snapshot", return_value=(0.0, 0.0)),
        ):
            stock_payload.get_current_usdjpy_rate(max_age_sec=60)
        assert cache.get("info_disk_USDJPY=X", ignore_ttl=True) == {
            "regularMarketPrice": 152.5
        }

        hist = pd.DataFrame(
            {"Close": [198.0, 200.0], "Open": [199.0, 199.5], "High": [201.0, 201.0],
             "Low": [197.0, 198.0], "Volume": [100, 200]},
            index=pd.date_range("2026-12-18", periods=2, freq="D"),
        )
        with patch.object(app_state.yfinance_short_cache, "get", return_value=None):
            stock_payload.build_stock_payload("AAPL", "Apple", "us", hist, lightweight=True)
        assert cache.get("info_disk_AAPL", ignore_ttl=True)["regularMarketPrice"] == 200.0
    finally:
        app_state.stock_disk_cache = orig_cache


def test_rev06_atomic_write_unix_does_not_unlock_failed_flock(tmp_path: Path):
    calls: list[int] = []

    def _fake_flock(_fd: int, op: int) -> None:
        calls.append(op)
        if op == (2 | 4):  # LOCK_EX | LOCK_NB
            raise OSError(errno.EAGAIN, "busy")

    fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=_fake_flock)
    with (
        patch.dict(sys.modules, {"fcntl": fake_fcntl}),
        patch.object(atomic_write, "_FCNTL_LOCK_MAX_RETRIES", 2),
        patch.object(atomic_write, "_FCNTL_LOCK_RETRY_DELAY_SEC", 0.0),
    ):
        with pytest.raises(RuntimeError, match="config write lock busy"):
            atomic_write._write_and_replace_with_fcntl_lock(
                {"a": 1},
                tmp_path / "cfg.tmp",
                tmp_path / "cfg.json",
                tmp_path / "cfg.lock",
            )
    assert 8 not in calls
