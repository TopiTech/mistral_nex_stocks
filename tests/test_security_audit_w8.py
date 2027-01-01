"""Security cross-cutting regression suite (workstream w8).

Covers the audit areas end to end:
* header redaction / log-secret masking / no-store response policy helpers
* authorization gates (loopback, trusted Origin, admin token, extension token,
  shutdown token, SSE ticket) and fail-closed remote mode
* CSRF enforcement and the documented exemptions
* CSP / hardening response headers and template output escaping
* error envelopes without stack-trace leakage
* SSRF / outbound URL and chart-image URL validation
* static XSS sink invariants (innerHTML/eval absent, no |safe templates)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from route_helpers import sanitize_client_upstream_text
from utils.networking import (
    _is_local_request,
    _is_loopback_ip,
    check_admin_token,
    inspect_outbound_base_url,
    is_allowed_trusted_origin,
    mask_sensitive_url,
    normalize_chart_image_url,
)
from utils.security_guards import (
    NO_STORE_CACHE_CONTROL,
    REDACTED,
    apply_no_store_headers,
    is_safe_http_url,
    is_secret_header_name,
    no_store_after_request,
    redact_headers,
    register_no_store_hook,
    response_requires_no_store,
)
from utils.text_utils import (
    _sanitize_error_message,
    _short_text,
    sanitize_log_record_data,
    sanitize_log_text,
)

ROOT = Path(__file__).resolve().parents[1]
TRUSTED_ORIGIN = "http://localhost:5000"


class _FakeResponse:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}


def _clear_rate_limit_bucket(fragment: str) -> None:
    from route_helpers import _rate_limit_lock, _rate_limit_store, _rate_limit_window_by_key

    with _rate_limit_lock:
        for key in [k for k in _rate_limit_store if fragment in k]:
            _rate_limit_store.pop(key, None)
            _rate_limit_window_by_key.pop(key, None)


# ---------------------------------------------------------------------------
# Header redaction / secret masking
# ---------------------------------------------------------------------------


def test_secret_header_classification():
    for name in (
        "Authorization",
        "Proxy-Authorization",
        "Cookie",
        "Set-Cookie",
        "X-API-Key",
        "X-LangSearch-Key",
        "X-Tavily-Key",
        "X-MNS-Admin-Token",
        "X-MNS-Shutdown-Token",
        "X-CSRFToken",
        "x_csrf_token",
        "X-MNS-Extension-Token",
    ):
        assert is_secret_header_name(name), name
    for name in ("Content-Type", "Accept", "Origin", "X-Request-Id", "User-Agent", ""):
        assert not is_secret_header_name(name), name


def test_redact_headers_masks_cookie_and_provider_key_headers():
    headers = {
        "Authorization": "Bearer super-secret-token",
        "Cookie": "session=abc123",
        "Set-Cookie": "session=abc123; HttpOnly",
        "X-LangSearch-Key": "ls-secret",
        "X-Tavily-Key": "tvly-secret",
        "X-MNS-Admin-Token": "admin-secret",
        "Content-Type": "application/json",
    }
    redacted = redact_headers(headers)
    for name in (
        "Authorization",
        "Cookie",
        "Set-Cookie",
        "X-LangSearch-Key",
        "X-Tavily-Key",
        "X-MNS-Admin-Token",
    ):
        assert redacted[name] == REDACTED, name
    assert redacted["Content-Type"] == "application/json"
    assert not any("secret" in str(v) or "abc123" in str(v) for v in redacted.values())


def test_redact_headers_strips_control_chars_from_benign_values():
    redacted = redact_headers({"Accept": "text/html\r\nX-Injected: 1", "X-Long": "a" * 900})
    assert "\r" not in redacted["Accept"] and "\n" not in redacted["Accept"]
    assert "X-Injected" in redacted["Accept"]  # value is flattened onto one line
    assert redacted["X-Long"].endswith("...")
    assert len(redacted["X-Long"]) <= 515


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("line1\r\nline2", "line1line2"),
        ("tab\there", "tabhere"),
        ("nel\u0085next", "nelnext"),
        ("sep\u2028here", "sephere"),
    ],
)
def test_sanitize_log_text_removes_line_breaks(text: str, expected: str):
    assert sanitize_log_text(text) == expected


def test_short_text_strips_newlines_and_truncates():
    short = _short_text("abc\r\ndef", 10)
    assert short == "abcdef"
    assert _short_text("abcdefghij", 3).endswith("...")


def test_mask_sensitive_url_masks_all_secret_params_case_insensitively():
    url = (
        "/api/stocks/stream?sse_ticket=ticketvalue&x=1&ADMIN_TOKEN=admintoken"
        "&shutdown_token=shutsecret99&api_key=sk-secret-value&ticket=another"
    )
    masked = mask_sensitive_url(url)
    for secret in ("ticketvalue", "admintoken", "shutsecret99", "sk-secret-value", "another"):
        assert secret not in masked
    assert "x=1" in masked
    assert masked.count("[REDACTED]") == 5


def test_error_message_sanitizer_redacts_common_credential_shapes():
    raw = (
        "upstream failed: Authorization: Bearer abcdefghijklmnop "
        "api_key=sk-abcdefghijklmnopqrstuvwxyz0123 "
        "tvly-abcdefghijklmnopqrstuvwxyz https://user:pass@example.com/x"
    )
    cleaned = _sanitize_error_message(raw)
    for secret in (
        "abcdefghijklmnop",
        "sk-abcdefghijklmnopqrstuvwxyz0123",
        "tvly-abcdefghijklmnopqrstuvwxyz",
        "user:pass",
    ):
        assert secret not in cleaned


def test_client_upstream_text_drops_tracebacks_and_urls():
    fallback = "upstream error"
    assert sanitize_client_upstream_text("Traceback (most recent call last): File \"x.py\"", fallback) == fallback
    assert "<!DOCTYPE html><html>" not in sanitize_client_upstream_text(
        "<!DOCTYPE html><html>boom</html>", fallback
    )
    cleaned = sanitize_client_upstream_text("request to https://internal.example/x failed", fallback)
    assert "internal.example" not in cleaned
    assert cleaned == "request to failed"


# ---------------------------------------------------------------------------
# No-store response policy
# ---------------------------------------------------------------------------


def test_no_store_policy_covers_private_endpoints():
    for path in (
        "/api/ai-portfolio",
        "/api/ai-portfolio/",
        "/api/ai-portfolio/generate",
        "/api/ai-portfolio/custom",
        "/api/credentials",
        "/api/csrf-token",
        "/api/health",
        "/api/system/ai-usage",
        "/api/stocks/stream/ticket",
        "/api/chat",
        "/api/analyze-chart-image",
    ):
        assert response_requires_no_store(path), path
    for path in ("/api/stocks", "/api/indices", "/api/search", "/", "/static/js/utils.js"):
        assert not response_requires_no_store(path), path


def test_apply_no_store_headers_sets_headers_only_for_sensitive_paths():
    sensitive = _FakeResponse()
    assert apply_no_store_headers(sensitive, "/api/ai-portfolio/generate?x=1") is sensitive
    assert sensitive.headers["Cache-Control"] == NO_STORE_CACHE_CONTROL
    assert sensitive.headers["Pragma"] == "no-cache"

    public = _FakeResponse()
    apply_no_store_headers(public, "/api/stocks")
    assert public.headers == {}


def test_ai_portfolio_endpoint_can_be_hardened_with_helper(client):
    resp = client.get("/api/ai-portfolio", headers={"Origin": TRUSTED_ORIGIN})
    assert resp.status_code == 200
    # Regression finding: the route itself does not send a cache directive.
    apply_no_store_headers(resp, "/api/ai-portfolio")
    assert "no-store" in resp.headers.get("Cache-Control", "")


def test_system_endpoints_already_emit_no_store(client):
    for path in ("/api/health", "/api/credentials", "/api/csrf-token", "/api/system/ai-usage"):
        resp = client.get(path, headers={"Origin": TRUSTED_ORIGIN})
        assert resp.status_code == 200, path
        assert "no-store" in resp.headers.get("Cache-Control", ""), path


# ---------------------------------------------------------------------------
# Safe external URL validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/news/1?q=a#b",
        "http://localhost:5000/main",
        "https://sub.example.jp/path",
    ],
)
def test_is_safe_http_url_accepts_absolute_http_urls(url: str):
    assert is_safe_http_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "//evil.example/x",
        "https://user:pass@example.com/",
        "https://example.com/\nheader: x",
        "https://example.com/a b",
        "https://example.com\\@evil.com/",
        "http:///nohost",
        "ftp://example.com/file",
        "",
        None,
        123,
        "https://example.com/" + "a" * 3000,
    ],
)
def test_is_safe_http_url_rejects_dangerous_values(url: Any):
    assert not is_safe_http_url(url)


# ---------------------------------------------------------------------------
# Authorization gates
# ---------------------------------------------------------------------------


def test_admin_token_constant_time_check_rejects_non_ascii_without_raising(monkeypatch):
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "A" * 32)
    assert check_admin_token("A" * 32) is True
    assert check_admin_token("B" * 32) is False
    assert check_admin_token("トークン" * 5) is False
    monkeypatch.delenv("MNS_ADMIN_TOKEN")
    assert check_admin_token("A" * 32) is False


def test_credentials_require_matching_admin_token_when_configured(client, monkeypatch):
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "M" * 32)
    assert client.get("/api/credentials").status_code == 403
    assert (
        client.get("/api/credentials", headers={"X-MNS-Admin-Token": "N" * 32}).status_code == 403
    )
    resp = client.get("/api/credentials", headers={"X-MNS-Admin-Token": "M" * 32})
    assert resp.status_code == 200


def test_remote_mode_without_long_admin_token_fails_closed(client, monkeypatch):
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_PROXY_FIX", "1")
    monkeypatch.delenv("MNS_ADMIN_TOKEN", raising=False)
    resp = client.get("/api/stocks", headers={"Host": "api.example.com"})
    assert resp.status_code == 403
    health = client.get("/api/health", headers={"Host": "api.example.com"})
    assert health.status_code == 403


def test_non_loopback_peer_is_denied_for_system_and_credentials(client):
    env = {"REMOTE_ADDR": "203.0.113.7"}
    assert client.get("/api/credentials", environ_base=env).status_code == 403
    assert client.get("/api/metrics", environ_base=env).status_code == 403
    health = client.get("/api/health", environ_base=env)
    assert health.status_code == 200
    payload = health.get_json()
    assert "model" not in payload and "has_mistral_api_key" not in payload


def test_health_hides_provider_metadata_for_untrusted_origin(client):
    resp = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload.get("ok") is True
    assert "model" not in payload and "ai_provider" not in payload


def test_loopback_and_host_parsing_rejects_spoofing():
    assert _is_loopback_ip("127.0.0.1") is True
    assert _is_loopback_ip("[::1]:5000") is True
    assert _is_loopback_ip("localhost") is True
    for bad in (
        "localhost.attacker.com",
        "127.0.0.1.evil.example",
        "127.0.0.1:99999",
        "10.0.0.1",
        "203.0.113.7",
        "",
    ):
        assert _is_loopback_ip(bad) is False, bad


def test_local_request_check_direct_listener_rules():
    def _req(remote: str, headers: dict[str, str] | None = None, host: str = "localhost:5000"):
        hdrs = {"Host": host}
        hdrs.update(headers or {})
        return SimpleNamespace(
            headers=hdrs,
            environ={"RAW_REMOTE_ADDR": remote, "REMOTE_ADDR": remote},
            remote_addr=remote,
        )

    assert _is_local_request(_req("127.0.0.1")) is True
    assert _is_local_request(_req("203.0.113.7")) is False
    # X-Forwarded-For on a direct listener is never trusted.
    assert _is_local_request(_req("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"})) is False
    # Host must be loopback or absent in direct mode.
    assert _is_local_request(_req("127.0.0.1", host="evil.example")) is False
    parsed = _req("127.0.0.1")
    assert _is_local_request(parsed) is True


def test_trusted_origin_normalization_and_rejection(client):
    with client.application.test_request_context(
        "/", headers={"Origin": "http://127.0.0.1:5000"}
    ):
        from flask import request as flask_request

        assert is_allowed_trusted_origin(flask_request) is True
    with client.application.test_request_context(
        "/", headers={"Origin": "http://localhost:5000"}
    ):
        from flask import request as flask_request

        assert is_allowed_trusted_origin(flask_request) is True
    for bad in ("http://evil.example", "null", "http://localhost.evil.example", ""):
        with client.application.test_request_context("/", headers={"Origin": bad}):
            from flask import request as flask_request

            assert is_allowed_trusted_origin(flask_request) is False, bad


def test_untrusted_origin_rejected_for_state_changing_endpoint(client):
    resp = client.post(
        "/api/credentials",
        json={"mistral_api_key": "sk-abcdefghijklmnopqrstuvwxyz"},
        headers={"Origin": "http://evil.example"},
    )
    assert resp.status_code == 403


def test_extension_add_stock_requires_marker_origin_and_token(client):
    resp = client.post("/api/stocks/add_ext", json={"symbol": "AAPL", "market": "us"})
    assert resp.status_code == 403
    # Presenting the marker but no Bearer token is still rejected.
    resp = client.post(
        "/api/stocks/add_ext",
        json={"symbol": "AAPL", "market": "us"},
        headers={
            "Origin": TRUSTED_ORIGIN,
            "X-MNS-Extension-Request": "true",
            "Authorization": "Bearer definitely-not-the-token",
        },
    )
    assert resp.status_code == 403


def test_shutdown_requires_confirm_and_one_time_token(client):
    app_state = __import__("app_state").app_state
    resp = client.post(
        "/api/shutdown", json={"confirm": False, "shutdown_token": "x"}, headers={"Origin": TRUSTED_ORIGIN}
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/shutdown", json={"confirm": True, "shutdown_token": "wrong"}, headers={"Origin": TRUSTED_ORIGIN}
    )
    assert resp.status_code == 403
    resp = client.post(
        "/api/shutdown",
        json={"confirm": True, "shutdown_token": "トークン"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert resp.status_code == 403
    assert app_state.shutdown_manager.shutdown_token_used is False


def test_sse_ticket_cookie_flags_and_no_store(client):
    resp = client.post("/api/stocks/stream/ticket", headers={"Origin": TRUSTED_ORIGIN})
    assert resp.status_code == 200
    body = resp.get_json()
    assert isinstance(body.get("ticket"), str)
    assert "no-store" in resp.headers.get("Cache-Control", "")
    set_cookie = resp.headers.get("Set-Cookie", "")
    assert "sse_ticket=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=Strict" in set_cookie
    assert "Path=/api/stocks" in set_cookie


# ---------------------------------------------------------------------------
# CSRF enforcement
# ---------------------------------------------------------------------------


def test_csrf_blocks_unprotected_post_and_exempt_report_still_works():
    from app import app

    had_csrf = "WTF_CSRF_ENABLED" in app.config
    original = app.config.get("WTF_CSRF_ENABLED")
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        with app.test_client() as csrf_client:
            blocked = csrf_client.post(
                "/api/credentials",
                json={"mistral_api_key": "sk-abcdefghijklmnopqrstuvwxyz"},
                headers={"Origin": TRUSTED_ORIGIN},
            )
            assert blocked.status_code == 400
            payload = blocked.get_json() or {}
            assert "csrf" in json.dumps(payload).lower()

            exempt = csrf_client.post(
                "/api/csp-report",
                data=json.dumps({"csp-report": {"violated-directive": "script-src"}}),
                content_type="application/csp-report",
                headers={"Origin": "http://evil.example"},
            )
            assert exempt.status_code == 204
    finally:
        if had_csrf:
            app.config["WTF_CSRF_ENABLED"] = original
        else:
            app.config.pop("WTF_CSRF_ENABLED", None)


def test_sec_fetch_site_cross_site_costly_get_is_blocked(client):
    resp = client.get(
        "/api/stocks",
        headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://evil.example"},
    )
    assert resp.status_code == 403
    resp = client.get("/api/stocks", headers={"Sec-Fetch-Site": "same-origin"})
    assert resp.status_code != 403


# ---------------------------------------------------------------------------
# Headers / CSP / templates
# ---------------------------------------------------------------------------


def test_security_headers_and_csp_on_html_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "script-src" in csp
    assert "strict-dynamic" in csp
    assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert "Referrer-Policy" in resp.headers
    assert "no-store" in resp.headers.get("Cache-Control", "")


def test_templates_have_no_safe_filter_and_embed_json_with_tojson():
    safe_pattern = re.compile(r"\|\s*safe\b")
    for template in (ROOT / "templates").glob("*.html"):
        text = template.read_text(encoding="utf-8")
        assert not safe_pattern.search(text), template.name
    base = (ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    assert "default_symbols | tojson" in base
    assert "app_config | tojson" in base


def test_static_js_has_no_dangerous_dom_xss_sinks():
    sink = re.compile(
        r"\.innerHTML\s*=|insertAdjacentHTML\s*\(|document\.write\s*\(|\beval\s*\(|new\s+Function\s*\("
    )
    hits: list[str] = []
    for folder in ("static/js", "chrome_extension"):
        for path in (ROOT / folder).rglob("*.js"):
            if "node_modules" in path.parts:
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                if sink.search(line):
                    hits.append(f"{path.relative_to(ROOT)}:{lineno}: {stripped[:80]}")
    assert hits == []


def test_chrome_extension_does_not_request_broad_host_access():
    manifest = json.loads((ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    host_permissions = manifest.get("host_permissions", [])
    assert host_permissions
    for entry in host_permissions:
        assert entry.startswith(("http://127.0.0.1/", "http://localhost/")), entry
        assert "<all_urls>" not in entry
    perms = manifest.get("permissions", [])
    assert "nativeMessaging" in perms
    csp = manifest.get("content_security_policy", {}).get("extension_pages", "")
    assert "script-src 'self'" in csp


# ---------------------------------------------------------------------------
# Error envelope / no traceback leakage
# ---------------------------------------------------------------------------


def test_error_responses_use_envelope_without_stack_traces(client):
    not_found = client.get("/api/does-not-exist")
    assert not_found.status_code == 404
    body = not_found.get_data(as_text=True)
    assert "Traceback" not in body and "File \"" not in body
    payload = not_found.get_json()
    assert payload.get("ok") is False

    method = client.delete("/api/health")
    assert method.status_code == 405
    assert "GET" in method.headers.get("Allow", "")

    bad_json = client.post(
        "/api/credentials",
        data="{not-json",
        content_type="application/json",
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert bad_json.status_code == 400
    bad_body = bad_json.get_data(as_text=True)
    assert "Traceback" not in bad_body and "Exception" not in bad_body


def test_csp_report_logs_sanitized_and_handles_bad_payload(client):
    resp = client.post(
        "/api/csp-report",
        data=json.dumps(
            {
                "csp-report": {
                    "document-uri": "https://evil.example/path?token=supersecret#frag",
                    "violated-directive": "script-src",
                    "line-number": 10**400,
                    "script-sample": "<script>alert(1)</script>",
                }
            }
        ),
        content_type="application/csp-report",
    )
    assert resp.status_code == 204
    resp = client.post("/api/csp-report", data="{not json", content_type="application/csp-report")
    assert resp.status_code == 204


# ---------------------------------------------------------------------------
# SSRF / URL validation
# ---------------------------------------------------------------------------


def test_outbound_base_url_rejects_ssrf_and_bad_shapes():
    assert inspect_outbound_base_url("http://127.0.0.1:11434/v1")[0] is True
    for raw in (
        "ftp://example.com",
        "http://user:pass@example.com/v1",
        "http://example.com/v1?x=1",
        "http://example.com/v1#frag",
        "http://169.254.169.254/latest/meta-data",
        "http://example.com/v1\nX: y",
        "",
    ):
        ok, _code, _reason = inspect_outbound_base_url(raw)
        assert ok is False, raw


def test_chart_image_url_validation_rejects_dangerous_schemes_and_metadata():
    ok_url, err = normalize_chart_image_url("https://127.0.0.1/chart.png")
    assert err is None and ok_url == "https://127.0.0.1/chart.png"
    data_url, err = normalize_chart_image_url("data:image/png;base64,AAAA")
    assert err is None and data_url == "data:image/png;base64,AAAA"
    for raw in (
        "data:text/html;base64,AAAA",
        "javascript:alert(1)",
        "http://169.254.169.254/latest/meta-data",
        "https://user:pass@example.com/x.png",
    ):
        value, error = normalize_chart_image_url(raw)
        assert value is None and error, raw


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


def test_rate_limit_env_override_returns_429_with_retry_after(client, monkeypatch):
    _clear_rate_limit_bucket(":api_csrf_token")
    monkeypatch.setenv("MNS_RATE_LIMIT_API_SYSTEM_API_CSRF_TOKEN_MAX", "2")
    monkeypatch.setenv("MNS_RATE_LIMIT_API_SYSTEM_API_CSRF_TOKEN_WINDOW", "60")
    monkeypatch.setenv("MNS_LOCAL_RATE_LIMIT_MULTIPLE", "1")
    try:
        codes = [client.get("/api/csrf-token").status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        blocked = client.get("/api/csrf-token")
        assert blocked.status_code == 429
        assert int(blocked.headers.get("Retry-After", "0")) >= 0
    finally:
        _clear_rate_limit_bucket(":api_csrf_token")


# ---------------------------------------------------------------------------
# w15 continuation coverage: generic provider key headers, no-store hook wiring
# ---------------------------------------------------------------------------


def test_secret_header_classification_covers_generic_api_key_suffixes():
    for name in (
        "X-OpenAI-API-Key",
        "X-Mistral-Api-Key",
        "x_provider_api_key",
        "X-Service-Apikey",
        "X-Refresh-Token",
    ):
        assert is_secret_header_name(name), name
    for name in ("X-Idempotency-Key", "Sec-WebSocket-Key", "X-RateLimit-Remaining"):
        assert not is_secret_header_name(name), name


def test_redact_headers_handles_generic_api_key_and_non_string_values():
    redacted = redact_headers(
        {
            "X-OpenAI-API-Key": "sk-provider-secret",
            "X-Mistral-Api-Key": "mistral-secret",
            "X-Correlation-Id": 12345,
            "X-Empty": None,
        }
    )
    assert redacted["X-OpenAI-API-Key"] == REDACTED
    assert redacted["X-Mistral-Api-Key"] == REDACTED
    assert redacted["X-Correlation-Id"] == "12345"
    assert redacted["X-Empty"] == ""
    assert not any("secret" in value for value in redacted.values())


def test_response_no_store_policy_does_not_match_lookalike_prefixes():
    assert response_requires_no_store("/api/ai-portfolio/generate/")
    assert response_requires_no_store("/api/ai-portfolio?tab=saved#top")
    assert not response_requires_no_store("/api/ai-portfolio-evil")
    assert not response_requires_no_store("/api/ai-portfolio2/generate")
    assert not response_requires_no_store("")


def test_register_no_store_hook_on_blueprint_sets_headers_and_is_idempotent():
    from flask import Blueprint, Flask, Response

    bp = Blueprint("w15_no_store_bp", __name__)

    @bp.route("/api/ai-portfolio/demo")
    def _sensitive_route() -> Response:
        return Response("sensitive")

    @bp.route("/api/stocks/demo")
    def _public_route() -> Response:
        return Response("public")

    app = Flask(__name__)
    # Register before the blueprint is attached: Flask snapshots after_request
    # handlers at blueprint registration time.
    assert register_no_store_hook(bp) is True
    assert register_no_store_hook(bp) is False
    app.register_blueprint(bp)
    client = app.test_client()

    sensitive = client.get("/api/ai-portfolio/demo")
    assert sensitive.status_code == 200
    assert sensitive.headers["Cache-Control"] == NO_STORE_CACHE_CONTROL
    assert sensitive.headers["Pragma"] == "no-cache"

    public = client.get("/api/stocks/demo")
    assert public.status_code == 200
    assert "Cache-Control" not in public.headers


def test_register_no_store_hook_rejects_objects_without_after_request():
    assert register_no_store_hook(object()) is False


def test_no_store_after_request_uses_current_request_path():
    from flask import Flask, Response

    app = Flask(__name__)
    with app.test_request_context("/api/credentials?x=1"):
        response = Response("ok")
        assert no_store_after_request(response) is response
        assert response.headers["Cache-Control"] == NO_STORE_CACHE_CONTROL
    with app.test_request_context("/api/stocks"):
        public = Response("ok")
        assert no_store_after_request(public) is public
        assert "Cache-Control" not in public.headers


def test_structured_log_sanitizer_redacts_camel_case_and_kebab_credential_keys():
    payload = {
        "accessToken": "access-secret",
        "clientSecret": "client-secret",
        "private-key": "private-key-secret",
        "apiKey": "api-key-secret",
        "nested": {"refreshToken": "refresh-secret", "tokenCount": 3},
    }
    sanitized = sanitize_log_record_data(payload)
    assert sanitized["accessToken"] == "[REDACTED]"
    assert sanitized["clientSecret"] == "[REDACTED]"
    assert sanitized["private-key"] == "[REDACTED]"
    assert sanitized["apiKey"] == "[REDACTED]"
    assert sanitized["nested"]["refreshToken"] == "[REDACTED]"
    assert sanitized["nested"]["tokenCount"] == 3
    rendered = json.dumps(sanitized, ensure_ascii=False)
    for secret in (
        "access-secret",
        "client-secret",
        "private-key-secret",
        "api-key-secret",
        "refresh-secret",
    ):
        assert secret not in rendered


def test_wired_ai_portfolio_endpoint_emits_no_store(client):
    resp = client.get("/api/ai-portfolio", headers={"Origin": TRUSTED_ORIGIN})
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("Cache-Control", "")
    assert resp.headers.get("Pragma") == "no-cache"


def test_wired_api_analysis_blueprint_emits_no_store_on_error(client):
    # Invalid market fails before any external search call; the blueprint's
    # registered after_request hook must still stamp the response no-store.
    resp = client.get("/api/trending?market=not-a-market!!", headers={"Origin": TRUSTED_ORIGIN})
    assert resp.status_code == 400
    assert "no-store" in resp.headers.get("Cache-Control", "")


def test_mask_sensitive_url_masks_nested_and_percent_encoded_secret_params():
    masked = mask_sensitive_url(
        "/api/x?next=/q?TOKEN=nested-secret&api_key=plain-secret&%74oken=encoded-secret&safe=1"
    )
    assert "nested-secret" not in masked
    assert "plain-secret" not in masked
    assert "encoded-secret" not in masked
    assert "safe=1" in masked
    assert masked.count("[REDACTED]") == 3
