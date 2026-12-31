"""Regression tests for the 2026-12-31 common-foundation hardening pass (w2).

Covers configuration / shared-utility edge defects:

* utils.normalization.normalize_market: falsy non-string markets must not coerce to the default
* error_codes.get_error_message: language tag case/region normalisation and string codes
* utils.http_utils.decode_http_response_text: unknown default codec must not raise LookupError
* logging_config: BACKEND_LOG_LEVEL / LOG_FORMAT whitespace + invalid-value diagnostics
* security_config: a blank CSP_DEFAULT_POLICY env override falls back to the default policy
* utils.text_utils.sanitize_log_text: C1 controls and Unicode line separators
* utils.worker_validation: MNS_PROXY_FIX_X_FOR accepts strict ASCII digits only
* package.json / package-lock.json: Node engine floor covers the locked ESLint toolchain
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from error_codes import ERROR_MESSAGES_EN, ERROR_MESSAGES_JA, ErrorCode, get_error_message
from security_config import init_security
from utils.http_utils import decode_http_response_text
from utils.normalization import normalize_market
from utils.text_utils import sanitize_log_text
from utils.worker_validation import (
    RemoteApiConfigurationError,
    validate_remote_api_configuration,
)

ROOT = Path(__file__).resolve().parent.parent


class _FakeResponse:
    """Minimal response object understood by decode_http_response_text."""

    apparent_encoding = None

    def __init__(self, content: bytes, headers: dict[str, str] | None = None) -> None:
        self.content = content
        self.headers = headers or {}


# ---------------------------------------------------------------------------
# utils.normalization.normalize_market
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, 0.0, False, [], {}, ()])
def test_normalize_market_rejects_falsy_non_string_values(value: object) -> None:
    """Only None / blank strings may fall back to the default market."""
    assert normalize_market(value) is None
    assert normalize_market(value, default="jp") is None


def test_normalize_market_defaults_only_for_missing_or_blank_strings() -> None:
    assert normalize_market(None) == "us"
    assert normalize_market(None, default="jp") == "jp"
    assert normalize_market("") == "us"
    assert normalize_market("   ") == "us"
    assert normalize_market(" JP ") == "jp"
    assert normalize_market("US") == "us"
    assert normalize_market("idx") == "idx"
    assert normalize_market("xx") is None
    assert normalize_market(1) is None
    assert normalize_market(True) is None
    assert normalize_market(None, default="") is None
    assert normalize_market("", default="bogus") is None


# ---------------------------------------------------------------------------
# error_codes.get_error_message
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lang", ["ja", "JA", " ja ", "ja-JP", "ja_JP", "ja-JP-u-ca-japanese"])
def test_get_error_message_accepts_japanese_language_tag_variants(lang: str) -> None:
    assert get_error_message(ErrorCode.INVALID_SYMBOL, lang=lang) == ERROR_MESSAGES_JA[
        ErrorCode.INVALID_SYMBOL
    ]


@pytest.mark.parametrize("lang", ["en", "EN", "en-US", "fr", "", None])
def test_get_error_message_uses_english_for_non_japanese_language_tags(lang: object) -> None:
    assert get_error_message(ErrorCode.INVALID_SYMBOL, lang=lang) == ERROR_MESSAGES_EN[  # type: ignore[arg-type]
        ErrorCode.INVALID_SYMBOL
    ]


def test_get_error_message_resolves_numeric_and_name_strings() -> None:
    expected_ja = ERROR_MESSAGES_JA[ErrorCode.INVALID_MARKET]
    assert get_error_message("1002") == expected_ja  # type: ignore[arg-type]
    assert get_error_message(" 1002 ") == expected_ja  # type: ignore[arg-type]
    assert get_error_message("invalid_market") == expected_ja  # type: ignore[arg-type]
    assert get_error_message("INVALID_MARKET", lang="en") == ERROR_MESSAGES_EN[ErrorCode.INVALID_MARKET]


def test_get_error_message_invalid_codes_fall_back_to_unknown_without_raising() -> None:
    unknown_ja = ERROR_MESSAGES_JA[ErrorCode.UNKNOWN]
    unknown_en = ERROR_MESSAGES_EN[ErrorCode.UNKNOWN]
    assert get_error_message(999999) == unknown_ja
    assert get_error_message("not-a-code") == unknown_ja  # type: ignore[arg-type]
    assert get_error_message("999999") == unknown_ja  # type: ignore[arg-type]
    assert get_error_message([]) == unknown_ja  # type: ignore[arg-type]
    assert get_error_message(None) == unknown_ja  # type: ignore[arg-type]
    assert get_error_message(999999, lang="en") == unknown_en


# ---------------------------------------------------------------------------
# utils.http_utils.decode_http_response_text
# ---------------------------------------------------------------------------


def test_decode_http_response_text_unknown_default_encoding_falls_back_to_utf8() -> None:
    raw = b"\x81\xad\xff"  # not decodable as UTF-8, cp932 or euc_jp
    response = _FakeResponse(raw)
    decoded = decode_http_response_text(response, default_encoding="not-a-real-codec")
    assert decoded == raw.decode("utf-8", errors="replace")
    assert "\ufffd" in decoded


def test_decode_http_response_text_valid_default_encoding_is_honored() -> None:
    # 0x82 0xA0 is "あ" in Shift_JIS (cp932); it is not valid UTF-8.
    raw = "あ".encode("cp932")
    response = _FakeResponse(raw)
    assert decode_http_response_text(response, default_encoding="cp932") == "あ"


# ---------------------------------------------------------------------------
# logging_config env parsing (isolated subprocess: import-time env resolution)
# ---------------------------------------------------------------------------


def _probe_logging_config(env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Import logging_config in a clean interpreter with the given env overrides."""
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


def test_logging_env_values_are_stripped() -> None:
    result = _probe_logging_config({"BACKEND_LOG_LEVEL": " debug ", "LOG_FORMAT": " JSON "})
    payload = _probe_payload(result)
    assert payload["level"] == logging.DEBUG
    if payload["has_json_formatter"]:
        assert payload["use_json"] is True


def test_logging_unknown_level_and_format_emit_warnings() -> None:
    result = _probe_logging_config({"BACKEND_LOG_LEVEL": "verbose", "LOG_FORMAT": "xml"})
    payload = _probe_payload(result)
    assert payload["level"] == logging.INFO
    assert "Invalid BACKEND_LOG_LEVEL" in result.stderr
    assert "Invalid LOG_FORMAT" in result.stderr


def test_logging_blank_level_uses_default_without_warning() -> None:
    result = _probe_logging_config({"BACKEND_LOG_LEVEL": "   "})
    payload = _probe_payload(result)
    assert payload["level"] == logging.INFO
    assert "Invalid BACKEND_LOG_LEVEL" not in result.stderr


# ---------------------------------------------------------------------------
# security_config CSP_DEFAULT_POLICY blank override
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("blank_policy", ["", "   ", "\t\n"])
def test_blank_csp_override_falls_back_to_builtin_default(
    monkeypatch: pytest.MonkeyPatch, blank_policy: str
) -> None:
    from flask import Flask

    monkeypatch.setenv("CSP_DEFAULT_POLICY", blank_policy)
    monkeypatch.delenv("MNS_PROD", raising=False)
    app = Flask(__name__)
    app.secret_key = "x" * 40
    init_security(app)

    @app.route("/ping")
    def ping() -> str:
        return "ok"

    header = app.test_client().get("/ping").headers.get("Content-Security-Policy", "")
    assert header.startswith("default-src 'self'")
    assert "script-src 'self' 'strict-dynamic'" in header
    assert "object-src 'none'" in header
    assert "frame-ancestors 'none'" in header


# ---------------------------------------------------------------------------
# utils.text_utils.sanitize_log_text
# ---------------------------------------------------------------------------


def test_sanitize_log_text_strips_c1_controls_and_unicode_line_separators() -> None:
    raw = "a\x00b\x7fc\u0085d\u2028e\u2029f\u009bg"
    assert sanitize_log_text(raw) == "abcdefg"


def test_sanitize_log_text_preserves_printable_unicode_and_falsy_values() -> None:
    assert sanitize_log_text("日本語 🚀 résumé") == "日本語 🚀 résumé"
    assert sanitize_log_text(0) == "0"
    assert sanitize_log_text(False) == "False"
    assert sanitize_log_text(None) == ""


# ---------------------------------------------------------------------------
# utils.worker_validation MNS_PROXY_FIX_X_FOR strict digits
# ---------------------------------------------------------------------------


def _remote_env(**overrides: str) -> dict[str, str]:
    env = {
        "MNS_ALLOW_REMOTE_API": "1",
        "MNS_PROXY_FIX": "1",
        "MNS_ADMIN_TOKEN": "t" * 32,
    }
    env.update(overrides)
    return env


def test_remote_api_proxy_hops_accepts_digits_within_bounds() -> None:
    validate_remote_api_configuration(environ=_remote_env())
    validate_remote_api_configuration(environ=_remote_env(MNS_PROXY_FIX_X_FOR="1"))
    validate_remote_api_configuration(environ=_remote_env(MNS_PROXY_FIX_X_FOR=" 10 "))


@pytest.mark.parametrize("bad_hops", ["+2", "1_0", "-1", "0", "11", "abc", "２", "2.0"])
def test_remote_api_proxy_hops_rejects_non_digit_spellings(bad_hops: str) -> None:
    with pytest.raises(RemoteApiConfigurationError, match="MNS_PROXY_FIX_X_FOR"):
        validate_remote_api_configuration(environ=_remote_env(MNS_PROXY_FIX_X_FOR=bad_hops))


# ---------------------------------------------------------------------------
# package.json / package-lock.json Node engine floor
# ---------------------------------------------------------------------------


def test_node_engine_floor_covers_locked_eslint_requirements() -> None:
    manifest = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
    engines = manifest["engines"]["node"]
    # eslint 10.17.0 / @eslint/js 10.0.1 declare "^20.19.0 || ^22.13.0 || >=24":
    # the old ">=20.11" floor advertised Node versions where lint cannot run.
    assert tuple(int(part) for part in re.findall(r"\d+", engines)[:3]) >= (20, 19, 0)
    assert "^22.13.0" in engines
    assert ">=24" in engines
    assert lock["packages"][""]["engines"] == manifest["engines"]


# ---------------------------------------------------------------------------
# scripts/test_inventory.py cross-platform LF output
# ---------------------------------------------------------------------------


def test_test_inventory_update_writes_lf_line_endings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "test_inventory_under_test", ROOT / "scripts" / "test_inventory.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    readme = tmp_path / "README.md"
    readme.write_text(
        f"# t\n\n{module.START_MARKER}\nold\n{module.END_MARKER}\n\ntrailer\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(module, "README", readme)

    assert module.main(["--update"]) == 0
    raw = readme.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert module.START_MARKER in text and module.END_MARKER in text
    assert "old" not in text
    assert text.endswith("trailer\n")
    assert module.main(["--check"]) == 0
