"""Regression tests for the 2027-01-01 config / shared-utility hardening pass (w3).

Covers environment parsing, logging format selection, error-code coercion and
cross-boundary sanitisation defects:

* utils.env_helpers: numeric env vars accept strict ASCII literals only; blank
  values are "unset" (no bogus warning); underscores / non-ASCII digits /
  infinity words fall back to the default with a warning.
* gunicorn.conf.py: local _env_int mirrors the same strict integer rule.
* logging_config: a blank LOG_FORMAT falls back to the tty/non-tty default
  (json on CI / containers) instead of silently forcing text; the optional
  python-json-logger import no longer needs type: ignore suppression.
* error_codes.resolve_error_code_int + utils.stock_payload.error_response:
  one coercion owner (lowercase member names resolve, booleans and non-finite
  floats fall back to UNKNOWN instead of leaking 1 or raising OverflowError).
* utils.text_utils._is_sensitive_log_key: camelCase / PascalCase credential
  keys (accessToken, clientSecret, privateKey, ...) are redacted.
* utils.networking.mask_sensitive_url: sensitive params after an embedded "?"
  inside a query value are still masked.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from error_codes import ErrorCode, get_error_message, resolve_error_code_int
from utils.env_helpers import _env_bool, _env_float, _env_int
from utils.networking import mask_sensitive_url
from utils.text_utils import _is_sensitive_log_key, sanitize_log_record_data

ROOT = Path(__file__).resolve().parent.parent


def _load_gunicorn_conf(env_overrides: dict[str, str]) -> Any:
    """Execute gunicorn.conf.py with a patched environment, like Gunicorn does."""
    spec = importlib.util.spec_from_file_location(
        "gunicorn_conf_under_test_w3", ROOT / "gunicorn.conf.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict("os.environ", env_overrides, clear=False):
        spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# utils.env_helpers: strict numeric spellings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["1_000", "1_0", "５０００", "5000.0", "5e3", "12abc", "0x10"])
def test_env_int_rejects_lenient_python_spellings(raw: str, caplog: pytest.LogCaptureFixture) -> None:
    """Python int() accepts underscores and non-ASCII digits; an env var must not."""
    with patch.dict("os.environ", {"MNS_TEST_INT": raw}, clear=False):
        with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
            assert _env_int("MNS_TEST_INT", 5, 1, 10) == 5
    assert any("Invalid integer env" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(("raw", "expected"), [("42", 10), (" 42 ", 10), ("+7", 7), ("-3", 1), ("10", 10)])
def test_env_int_accepts_ascii_integers_and_keeps_clamping(raw: str, expected: int) -> None:
    with patch.dict("os.environ", {"MNS_TEST_INT": raw}, clear=False):
        assert _env_int("MNS_TEST_INT", 5, 1, 10) == expected


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_env_int_blank_is_unset_without_warning(
    raw: str, caplog: pytest.LogCaptureFixture
) -> None:
    with patch.dict("os.environ", {"MNS_TEST_INT": raw}, clear=False):
        with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
            assert _env_int("MNS_TEST_INT", 5, 1, 10) == 5
    assert not any("Invalid integer env" in rec.message for rec in caplog.records)


@pytest.mark.parametrize("raw", ["1_35", "１.5", "infinity", "Infinity", "nan", "1,5", "1.3 5"])
def test_env_float_rejects_non_decimal_spellings(raw: str, caplog: pytest.LogCaptureFixture) -> None:
    with patch.dict("os.environ", {"MNS_TEST_FLOAT": raw}, clear=False):
        with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
            assert _env_float("MNS_TEST_FLOAT", 1.35, 0.0, 60.0) == 1.35
    assert any("Invalid float env" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2.5", 2.5), (" .5 ", 0.5), ("1e2", 60.0), ("+3.25", 3.25), ("1.", 1.0), ("0", 0.0), ("-2", 0.0)],
)
def test_env_float_accepts_ascii_decimal_literals(raw: str, expected: float) -> None:
    with patch.dict("os.environ", {"MNS_TEST_FLOAT": raw}, clear=False):
        assert _env_float("MNS_TEST_FLOAT", 1.35, 0.0, 60.0) == expected


def test_env_float_blank_is_unset_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    with patch.dict("os.environ", {"MNS_TEST_FLOAT": "   "}, clear=False):
        with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
            assert _env_float("MNS_TEST_FLOAT", 1.35, 0.0, 60.0) == 1.35
    assert not any("Invalid float env" in rec.message for rec in caplog.records)


def test_env_float_overflow_literal_falls_back_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch.dict("os.environ", {"MNS_TEST_FLOAT": "1e400"}, clear=False):
        with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
            assert _env_float("MNS_TEST_FLOAT", 1.35, 0.0, 60.0) == 1.35
    assert any("Invalid finite float env" in rec.message for rec in caplog.records)


def test_env_bool_invalid_value_warns_and_uses_default(caplog: pytest.LogCaptureFixture) -> None:
    with patch.dict("os.environ", {"MNS_TEST_BOOL": "maybe"}, clear=False):
        with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
            assert _env_bool("MNS_TEST_BOOL", True) is True
    assert any("Invalid boolean env" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# gunicorn.conf.py: same strict integer rule as the shared helper
# ---------------------------------------------------------------------------


def test_gunicorn_env_int_rejects_underscore_spelling() -> None:
    mod = _load_gunicorn_conf({"MNS_BACKEND_PORT": "5_001"})
    assert mod.bind == "127.0.0.1:5000"
    assert mod._backend_port == 5000


def test_gunicorn_env_int_accepts_trimmed_ascii_and_clamps() -> None:
    assert _load_gunicorn_conf({"MNS_BACKEND_PORT": " 5002 "}).bind == "127.0.0.1:5002"
    assert _load_gunicorn_conf({"MNS_BACKEND_PORT": "99999"}).bind == "127.0.0.1:65535"


def test_gunicorn_env_int_invalid_sse_limit_uses_default_threads() -> None:
    mod = _load_gunicorn_conf({"MNS_MAX_SSE_LISTENERS": "1_000"})
    assert mod.sse_listener_limit == 64
    assert mod.threads == 64 + mod.sse_non_stream_thread_reserve


# ---------------------------------------------------------------------------
# logging_config LOG_FORMAT blank handling (isolated subprocess)
# ---------------------------------------------------------------------------


def _probe_logging_config(env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("BACKEND_LOG_LEVEL", None)
    env.pop("LOG_FORMAT", None)
    env.update(env_overrides)
    code = (
        "import json, logging_config as m;"
        "print(json.dumps({'level': m.LOG_LEVEL,"
        " 'use_json': bool(m._use_json_format),"
        " 'has_json_formatter': m._JsonFormatter is not None}))"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _probe_payload(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_logging_blank_format_uses_non_tty_default(blank: str) -> None:
    """LOG_FORMAT= (empty) must behave like unset: json default on a pipe."""
    result = _probe_logging_config({"LOG_FORMAT": blank})
    payload = _probe_payload(result)
    assert payload["has_json_formatter"] is True
    assert payload["use_json"] is True
    assert "Invalid LOG_FORMAT" not in result.stderr


def test_logging_explicit_text_format_still_disables_json() -> None:
    payload = _probe_payload(_probe_logging_config({"LOG_FORMAT": " TEXT "}))
    assert payload["use_json"] is False


def test_logging_invalid_format_warns_and_keeps_text() -> None:
    result = _probe_logging_config({"LOG_FORMAT": "xml"})
    payload = _probe_payload(result)
    assert payload["use_json"] is False
    assert "Invalid LOG_FORMAT" in result.stderr


# ---------------------------------------------------------------------------
# error_codes.resolve_error_code_int / stock_payload.error_response
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (ErrorCode.INVALID_MARKET, int(ErrorCode.INVALID_MARKET)),
        ("invalid_market", int(ErrorCode.INVALID_MARKET)),
        (" INVALID_MARKET ", int(ErrorCode.INVALID_MARKET)),
        ("1002", 1002),
        (" 1002 ", 1002),
        (1002, 1002),
        (1002.0, 1002),
    ],
)
def test_resolve_error_code_int_accepts_every_supported_shape(value: object, expected: int) -> None:
    assert resolve_error_code_int(value) == expected


@pytest.mark.parametrize(
    "value",
    [None, True, False, "CUSTOM_CODE", "not-a-code", 1002.5, float("inf"), float("-inf"), float("nan"), [], {}],
)
def test_resolve_error_code_int_unmatchable_shapes_fall_back_to_unknown(value: object) -> None:
    assert resolve_error_code_int(value) == int(ErrorCode.UNKNOWN)


def test_resolve_error_code_int_preserves_unknown_numeric_code() -> None:
    assert resolve_error_code_int(999999) == 999999
    assert resolve_error_code_int("999999") == 999999


def test_resolve_error_code_int_does_not_raise_on_non_finite_float() -> None:
    # Regression: int(float("inf")) raised OverflowError in the old envelope coercion.
    assert resolve_error_code_int(float("inf")) == int(ErrorCode.UNKNOWN)
    assert resolve_error_code_int(float("nan")) == int(ErrorCode.UNKNOWN)


def _app_ctx():
    from flask import Flask

    app = Flask(__name__)
    return app.app_context()


def test_error_response_lowercase_member_name_resolves_like_get_error_message() -> None:
    from utils.stock_payload import error_response

    with _app_ctx():
        resp, status = error_response("invalid_market", 400)
    data = resp.get_json()
    assert status == 400
    assert data["error_code"] == int(ErrorCode.INVALID_MARKET)
    assert data["code"] == "invalid_market"
    assert data["message"] == get_error_message(int(ErrorCode.INVALID_MARKET))


def test_error_response_bool_and_non_finite_codes_fall_back_to_unknown() -> None:
    from utils.stock_payload import error_response

    with _app_ctx():
        bool_resp, _ = error_response(True, 400)
        inf_resp, inf_status = error_response(float("inf"), 400)
        nan_resp, _ = error_response(float("nan"), 400)
    assert bool_resp.get_json()["error_code"] == int(ErrorCode.UNKNOWN)
    assert inf_status == 400
    assert inf_resp.get_json()["error_code"] == int(ErrorCode.UNKNOWN)
    assert nan_resp.get_json()["error_code"] == int(ErrorCode.UNKNOWN)


def test_error_response_custom_string_and_none_contract_unchanged() -> None:
    from utils.stock_payload import error_response

    with _app_ctx():
        custom_resp, _ = error_response("CUSTOM_CODE", 400, message="custom")
        none_resp, _ = error_response(None, 500, message="oops")
        enum_resp, _ = error_response(ErrorCode.INVALID_INPUT, 400)
    custom = custom_resp.get_json()
    assert custom["code"] == "CUSTOM_CODE"
    assert custom["error_code"] == int(ErrorCode.UNKNOWN)
    assert custom["error"] == "custom"
    none_data = none_resp.get_json()
    assert none_data["code"] is None
    assert none_data["error_code"] == int(ErrorCode.UNKNOWN)
    assert enum_resp.get_json()["error_code"] == int(ErrorCode.INVALID_INPUT)


# ---------------------------------------------------------------------------
# utils.text_utils: camelCase secret keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "accessToken",
        "refreshToken",
        "clientSecret",
        "privateKey",
        "idToken",
        "sessionToken",
        "secretKey",
        "signingKey",
        "encryptionKey",
        "APIKey",
        "X-Api-Key",
        "access_token",
    ],
)
def test_is_sensitive_log_key_recognizes_camel_case_credentials(key: str) -> None:
    assert _is_sensitive_log_key(key) is True


@pytest.mark.parametrize(
    "key",
    ["hasAccessToken", "tokenCount", "accessTokenLength", "requestToken", "userId", "maxTokens", ""],
)
def test_is_sensitive_log_key_keeps_boolean_and_count_metadata(key: str) -> None:
    assert _is_sensitive_log_key(key) is False


def test_sanitize_log_record_data_redacts_camel_case_secret_values() -> None:
    payload = {
        "accessToken": "eyJhbGciOiJIUzI1NiJ9.payload.signature",
        "refreshToken": "rt-secret-1234567890",
        "clientSecret": "s3cr3t-client",
        "privateKey": "-----BEGIN PRIVATE KEY-----",
        "headers": {"X-Api-Key": "key-abcdef", "authorization": "Bearer abcdef0123456789"},
        "userId": "user-7",
        "tokenCount": 3,
    }
    sanitized = sanitize_log_record_data(payload)
    flat = json.dumps(sanitized)
    for secret in (
        "eyJhbGciOiJIUzI1NiJ9.payload.signature",
        "rt-secret-1234567890",
        "s3cr3t-client",
        "BEGIN PRIVATE KEY",
        "key-abcdef",
        "Bearer abcdef0123456789",
    ):
        assert secret not in flat
    assert sanitized["accessToken"] == "[REDACTED]"
    assert sanitized["clientSecret"] == "[REDACTED]"
    assert sanitized["headers"]["X-Api-Key"] == "[REDACTED]"
    assert sanitized["userId"] == "user-7"
    assert sanitized["tokenCount"] == 3


def test_sanitize_log_record_data_redacts_non_string_camel_case_secret() -> None:
    sanitized = sanitize_log_record_data({"accessToken": {"nested": "value"}})
    assert sanitized["accessToken"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# utils.networking.mask_sensitive_url: embedded "?" inside a query value
# ---------------------------------------------------------------------------


def test_mask_sensitive_url_masks_token_after_embedded_question_mark() -> None:
    result = mask_sensitive_url("/api/proxy?next=/q?token=tok-abc123")
    assert "tok-abc123" not in result
    assert "token=[REDACTED]" in result
    assert "next=/q?" in result


def test_mask_sensitive_url_masks_multiple_embedded_questions() -> None:
    result = mask_sensitive_url("/api/x?a=1?ADMIN_TOKEN=s1&b=2?token=s2?force=true")
    for secret in ("s1", "s2"):
        assert secret not in result
    assert "ADMIN_TOKEN=[REDACTED]" in result
    assert "token=[REDACTED]" in result
    assert "a=1" in result and "b=2" in result and "force=true" in result


def test_mask_sensitive_url_preserves_structure_and_existing_behavior() -> None:
    assert mask_sensitive_url("/api/stocks?force=true&market=us") == "/api/stocks?force=true&market=us"
    assert mask_sensitive_url("/api/x?a=1&&token=s") == "/api/x?a=1&&token=[REDACTED]"
    assert mask_sensitive_url("/api/x?token=a&token=b") == "/api/x?token=[REDACTED]&token=[REDACTED]"


def test_url_masking_filter_masks_nested_token_in_format_args() -> None:
    from logging_config import URLMaskingFilter

    record = logging.LogRecord(
        name="test_url_masking",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="proxied %s",
        args=("/api/proxy?next=/q?token=tok-abc123",),
        exc_info=None,
    )
    assert URLMaskingFilter().filter(record) is True
    rendered = record.getMessage()
    assert "tok-abc123" not in rendered
    assert "token=[REDACTED]" in rendered


# ---------------------------------------------------------------------------
# logging_config.WarningDeduplicationFilter: shared strict env parser
# ---------------------------------------------------------------------------


def test_warning_dedup_filter_invalid_env_warns_and_uses_default_window(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from logging_config import WarningDeduplicationFilter

    monkeypatch.setenv("MNS_LOG_WARNING_DEDUP_SEC", "1_0")
    with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
        filt = WarningDeduplicationFilter()
    assert filt.dedup_window_sec == 60.0
    assert any("MNS_LOG_WARNING_DEDUP_SEC" in rec.message for rec in caplog.records)


def test_warning_dedup_filter_valid_env_overrides_and_negative_disables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from logging_config import WarningDeduplicationFilter

    monkeypatch.setenv("MNS_LOG_WARNING_DEDUP_SEC", "30")
    assert WarningDeduplicationFilter().dedup_window_sec == 30.0
    monkeypatch.setenv("MNS_LOG_WARNING_DEDUP_SEC", "-5")
    assert WarningDeduplicationFilter().dedup_window_sec == 0.0


def test_warning_dedup_filter_blank_env_keeps_constructor_window(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from logging_config import WarningDeduplicationFilter

    monkeypatch.setenv("MNS_LOG_WARNING_DEDUP_SEC", "   ")
    with caplog.at_level(logging.WARNING, logger="utils.env_helpers"):
        filt = WarningDeduplicationFilter(dedup_window_sec=12.5)
    assert filt.dedup_window_sec == 12.5
    assert not any("MNS_LOG_WARNING_DEDUP_SEC" in rec.message for rec in caplog.records)
