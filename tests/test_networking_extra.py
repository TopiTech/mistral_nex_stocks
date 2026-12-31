"""Additional coverage tests for utils/networking.py.

Tests edge cases not already covered by test_security_hardening.py.
"""

from utils.networking import (
    _is_loopback_ip,
    _normalize_extension_origin,
    mask_sensitive_url,
)

# ---------------------------------------------------------------------------
# _normalize_extension_origin
# ---------------------------------------------------------------------------


def test_normalize_extension_origin_none():
    assert _normalize_extension_origin(None) is None


def test_normalize_extension_origin_empty():
    assert _normalize_extension_origin("") is None


def test_normalize_extension_origin_whitespace():
    assert _normalize_extension_origin("  ") is None


def test_normalize_extension_origin_invalid_chrome():
    # Less than 32 hex chars
    result = _normalize_extension_origin("chrome-extension://tooshort")
    assert result is None


def test_normalize_extension_origin_valid_chrome():
    valid_id = "a" * 32
    result = _normalize_extension_origin(f"chrome-extension://{valid_id}")
    assert result == f"chrome-extension://{valid_id}"


def test_normalize_extension_origin_raw_id():
    valid_id = "b" * 32
    result = _normalize_extension_origin(valid_id)
    assert result == f"chrome-extension://{valid_id}"


def test_normalize_extension_origin_trailing_slash_stripped():
    valid_id = "c" * 32
    result = _normalize_extension_origin(f"chrome-extension://{valid_id}/")
    assert result == f"chrome-extension://{valid_id}"


def test_normalize_extension_origin_random_string():
    """A non-hex string that doesn't match should return None."""
    assert _normalize_extension_origin("not-a-valid-origin") is None


def test_normalize_extension_origin_firefox_moz_extension():
    uuid_id = "12345678-1234-1234-1234-123456789abc"
    result = _normalize_extension_origin(f"moz-extension://{uuid_id}")
    assert result == f"moz-extension://{uuid_id}"


def test_normalize_extension_origin_firefox_raw_uuid():
    uuid_id = "87654321-4321-4321-4321-cba987654321"
    result = _normalize_extension_origin(uuid_id)
    assert result == f"moz-extension://{uuid_id}"


# ---------------------------------------------------------------------------
# _is_loopback_ip
# ---------------------------------------------------------------------------


def test_is_loopback_ip_empty():
    assert not _is_loopback_ip("")


def test_is_loopback_ip_localhost():
    assert _is_loopback_ip("localhost")


def test_is_loopback_ip_localhost_with_port():
    assert _is_loopback_ip("localhost:5000")


def test_is_loopback_ip_127():
    assert _is_loopback_ip("127.0.0.1")


def test_is_loopback_ip_127_with_port():
    assert _is_loopback_ip("127.0.0.1:5000")


def test_is_loopback_ip_ipv6():
    assert _is_loopback_ip("::1")


def test_is_loopback_ip_ipv6_brackets():
    assert _is_loopback_ip("[::1]")


def test_is_loopback_ip_ipv6_brackets_with_port():
    assert _is_loopback_ip("[::1]:5000")


def test_is_loopback_ip_external():
    assert not _is_loopback_ip("192.168.1.1")


def test_is_loopback_ip_external_ipv6():
    assert not _is_loopback_ip("2001:db8::1")


def test_is_loopback_ip_garbage():
    assert not _is_loopback_ip("not-an-ip")


def test_is_loopback_ip_multiple_ports():
    """If ip:port has more than 2 parts, not parsed as ip:port."""
    assert not _is_loopback_ip("127.0.0.1:5000:extra")


# ---------------------------------------------------------------------------
# mask_sensitive_url
# ---------------------------------------------------------------------------


def test_mask_sensitive_url_none():
    assert mask_sensitive_url("") == ""


def test_mask_sensitive_url_no_query():
    assert mask_sensitive_url("/api/stocks") == "/api/stocks"


def test_mask_sensitive_url_no_query_question_mark():
    assert mask_sensitive_url("/api/stocks?") == "/api/stocks?"


def test_mask_sensitive_url_masks_admin_token():
    result = mask_sensitive_url("/api/stocks?admin_token=supersecret")
    assert "supersecret" not in result
    assert "admin_token=[REDACTED]" in result


def test_mask_sensitive_url_masks_token():
    result = mask_sensitive_url("/api/stream?token=mykey123")
    assert "mykey123" not in result
    assert "token=[REDACTED]" in result


def test_mask_sensitive_url_masks_shutdown_token():
    result = mask_sensitive_url("/api/admin?shutdown_token=abc")
    assert "abc" not in result
    assert "shutdown_token=[REDACTED]" in result


def test_mask_sensitive_url_preserves_other_params():
    result = mask_sensitive_url("/api/stocks?force=true&market=us")
    assert result == "/api/stocks?force=true&market=us"


def test_mask_sensitive_url_mixed_params():
    result = mask_sensitive_url("/api/stocks?force=true&token=secret&market=us")
    assert "secret" not in result
    assert "force=true" in result
    assert "market=us" in result
    assert "token=[REDACTED]" in result


def test_mask_sensitive_url_empty_param():
    result = mask_sensitive_url("/api/stream?token=")
    assert "token=[REDACTED]" in result


def test_mask_sensitive_url_multiple_sensitive():
    result = mask_sensitive_url("/api/admin?admin_token=a&shutdown_token=b&token=c")
    assert "admin_token=[REDACTED]" in result
    assert "shutdown_token=[REDACTED]" in result
    assert "token=[REDACTED]" in result


def test_mask_sensitive_url_masks_ticket():
    result = mask_sensitive_url("/api/stocks/stream?mode=2&ticket=abc123xyz")
    assert "abc123xyz" not in result
    assert "ticket=[REDACTED]" in result
    assert "mode=2" in result


def test_mask_sensitive_url_masks_url_encoded_sensitive_parameter_name():
    result = mask_sensitive_url("/api/stocks/stream?sse_%74icket=example-value")
    assert "example-value" not in result
    assert "sse_%74icket=[REDACTED]" in result


def test_mask_sensitive_url_masks_defense_in_depth_params():
    result = mask_sensitive_url("/api?key=secret123&api_key=key456&password=pw789&secret=s0")
    assert "secret123" not in result
    assert "key456" not in result
    assert "pw789" not in result
    assert "key=[REDACTED]" in result
    assert "api_key=[REDACTED]" in result
    assert "password=[REDACTED]" in result
    assert "secret=[REDACTED]" in result


def test_url_masking_filter():
    """Verify that URLMaskingFilter masks sensitive tokens in log records."""
    import logging

    from logging_config import URLMaskingFilter

    log_filter = URLMaskingFilter()

    # Test record.msg masking
    record = logging.LogRecord(
        name="test_url_masking",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Request received for /api/stocks/stream?token=mysecretkey",
        args=(),
        exc_info=None,
    )
    assert log_filter.filter(record)
    assert "mysecretkey" not in record.msg
    assert "token=[REDACTED]" in record.msg

    # Test record.args masking (tuple)
    record_args_tuple = logging.LogRecord(
        name="test_url_masking",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="GET %s HTTP/1.1",
        args=("/api/stocks/stream?admin_token=adminsecret",),
        exc_info=None,
    )
    assert log_filter.filter(record_args_tuple)
    assert "adminsecret" not in record_args_tuple.args[0]
    assert "admin_token=[REDACTED]" in record_args_tuple.args[0]

    # Test record.args masking (dict inside tuple)
    record_args_dict = logging.LogRecord(
        name="test_url_masking",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Request detail: %(url)s",
        args=({"url": "/api/shutdown?shutdown_token=shutdownsecret"},),
        exc_info=None,
    )
    assert log_filter.filter(record_args_dict)
    assert "shutdownsecret" not in record_args_dict.args["url"]
    assert "shutdown_token=[REDACTED]" in record_args_dict.args["url"]


# ---------------------------------------------------------------------------
# Review fixes: case-insensitive masking (R6), sse_ticket (R2), localhost port (R7)
# ---------------------------------------------------------------------------


def test_mask_sensitive_url_masks_sse_ticket():
    """R2: the SSE endpoint uses ?sse_ticket=, which must not reach the logs."""
    result = mask_sensitive_url("/api/stocks/stream?mode=2&sse_ticket=tkt-abc123")
    assert "tkt-abc123" not in result
    assert "sse_ticket=[REDACTED]" in result
    assert "mode=2" in result


def test_mask_sensitive_url_is_case_insensitive():
    """R6: werkzeug access logs carry arbitrary caller-supplied casing."""
    result = mask_sensitive_url("/api/x?ADMIN_TOKEN=a1&Token=b2&Sse_Ticket=c3&force=true")
    for secret in ("a1", "b2", "c3"):
        assert secret not in result
    # Original key spelling is preserved; only the value is masked.
    assert "ADMIN_TOKEN=[REDACTED]" in result
    assert "Token=[REDACTED]" in result
    assert "Sse_Ticket=[REDACTED]" in result
    assert "force=true" in result


def test_is_loopback_ip_localhost_non_default_port():
    """R7: MNS_BACKEND_PORT is configurable, so any port must resolve."""
    assert _is_loopback_ip("localhost:8080")
    assert _is_loopback_ip("localhost:31337")
    assert _is_loopback_ip("LOCALHOST:8080")
    assert _is_loopback_ip("localhost:80")
    assert _is_loopback_ip("localhost:443")


def test_is_loopback_ip_rejects_localhost_lookalikes():
    """R7 must not widen matching: lookalike hosts stay rejected."""
    assert not _is_loopback_ip("localhost.attacker.com")
    assert not _is_loopback_ip("localhost.attacker.com:8080")
    assert not _is_loopback_ip("evil-localhost")
    assert not _is_loopback_ip("notlocalhost")
    assert not _is_loopback_ip("localhost:8080:extra")


def test_is_loopback_ip_port_parsing_is_total():
    """Non-ASCII / oversized port digits must return False, never raise.

    str.isdigit() accepts characters such as the superscript two that int()
    rejects, and int() refuses digit strings beyond its conversion limit; both
    used to raise ValueError out of this boolean helper.
    """
    assert _is_loopback_ip("[::1]:\u00b2") is False
    assert _is_loopback_ip("[::1]:" + "9" * 5000) is False
    assert _is_loopback_ip("[::1]:0") is False
    assert _is_loopback_ip("[::1]:65536") is False
    assert _is_loopback_ip("[::1]:65535") is True
    assert _is_loopback_ip("[::1]:5000") is True


def test_is_loopback_ip_non_string_values_return_false():
    """The helper's contract is boolean: non-string input is simply not loopback."""
    assert _is_loopback_ip(None) is False
    assert _is_loopback_ip(123) is False
    assert _is_loopback_ip(["127.0.0.1"]) is False
