"""E2E flow: authentication / authorization boundaries from browser to API.

Exercises the real Flask stack for the full CSRF token round-trip, admin-token
gating (local + fail-closed remote mode), credentials CRUD (no secret leak in
response or logs), the browser-extension bearer-token flow, and the
session-bound single-use SSE ticket flow including expiry.
"""

from __future__ import annotations

import logging
import time
import types
from collections.abc import Iterator
from unittest.mock import patch

import pytest

import credential_manager
from app import app
from error_codes import ErrorCode
from tests.integration_e2e.e2e_support import (
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_error_envelope,
    assert_ok_envelope,
    holding,
    json_request,
    mute_portfolio_side_effects,
    mute_watchlist_side_effects,
    post_json,
    read_user_stocks_bytes,
)
from utils import networking


@pytest.fixture
def e2e_client() -> Iterator[object]:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as test_client:
        yield test_client


def test_csrf_token_roundtrip_gates_mutations_and_not_plain_400s() -> None:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        with app.test_client() as client:
            token_resp = client.get("/api/csrf-token", environ_base=LOOPBACK_ENV)
            token_body = assert_ok_envelope(token_resp)
            token = token_body["csrf_token"]
            assert isinstance(token, str) and len(token) > 20
            assert "no-store" in token_resp.headers["Cache-Control"]

            missing = post_json(
                client,
                "/api/stocks/add",
                {"symbol": "CSRF1", "name": "Csrf One", "market": "us"},
            )
            missing_body = assert_error_envelope(
                missing, status=400, error_code=ErrorCode.BAD_REQUEST
            )
            assert "csrf token" in missing_body["details"]["reason"].lower()
            assert holding("us", "CSRF1") is None
            assert read_user_stocks_bytes() == b""

            with mute_watchlist_side_effects():
                created = client.post(
                    "/api/stocks/add",
                    json={"symbol": "CSRF1", "name": "Csrf One", "market": "us"},
                    headers={**ORIGIN_HEADERS, "X-CSRFToken": token},
                    environ_base=LOOPBACK_ENV,
                )
            assert_ok_envelope(created)
            assert holding("us", "CSRF1") == "Csrf One"

            # The same token is accepted for a second mutating endpoint.
            portfolio_without_token = post_json(
                client,
                "/api/stocks/portfolio",
                {"symbol": "CSRF1", "market": "us", "shares": 2, "avg_price": 3},
            )
            assert_error_envelope(
                portfolio_without_token, status=400, error_code=ErrorCode.BAD_REQUEST
            )
            with mute_portfolio_side_effects():
                portfolio_with_token = client.post(
                    "/api/stocks/portfolio",
                    json={"symbol": "CSRF1", "market": "us", "shares": 2, "avg_price": 3},
                    headers={**ORIGIN_HEADERS, "X-CSRFToken": token},
                    environ_base=LOOPBACK_ENV,
                )
            assert_ok_envelope(portfolio_with_token)
            assert holding("us", "CSRF1")["shares"] == 2

            # A business 400 (duplicate) must not masquerade as a CSRF failure.
            with mute_watchlist_side_effects():
                duplicate = client.post(
                    "/api/stocks/add",
                    json={"symbol": "CSRF1", "name": "Again", "market": "us"},
                    headers={**ORIGIN_HEADERS, "X-CSRFToken": token},
                    environ_base=LOOPBACK_ENV,
                )
            duplicate_body = assert_error_envelope(
                duplicate, status=400, error_code=ErrorCode.INVALID_INPUT
            )
            assert duplicate_body["details"]["reason"] == "既に追加済み"
            assert "csrf token" not in str(duplicate_body["details"]["reason"]).lower()
    finally:
        app.config["WTF_CSRF_ENABLED"] = False


def test_csrf_token_endpoint_rejects_untrusted_origin() -> None:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as client:
        denied = client.get(
            "/api/csrf-token",
            headers={"Origin": "https://evil.example.com"},
            environ_base=LOOPBACK_ENV,
        )
        body = assert_error_envelope(denied, status=403, error_code=ErrorCode.FORBIDDEN)
        assert body["details"]["reason"] == "untrusted origin"
        allowed = client.get(
            "/api/csrf-token", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
        )
        assert_ok_envelope(allowed)
        creds_untrusted = client.get(
            "/api/credentials",
            headers={"Origin": "https://evil.example.com"},
            environ_base=LOOPBACK_ENV,
        )
        creds_body = assert_error_envelope(
            creds_untrusted, status=403, error_code=ErrorCode.FORBIDDEN
        )
        assert creds_body["details"]["reason"] == "untrusted origin"


def test_admin_token_gates_reads_writes_and_health_with_same_policy(
    e2e_client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = "T" * 40
    monkeypatch.setenv("MNS_ADMIN_TOKEN", admin)
    authorized = {**ORIGIN_HEADERS, "X-MNS-Admin-Token": admin}

    for path in ("/api/stocks", "/api/credentials", "/api/health"):
        denied = e2e_client.get(path, headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
        body = assert_error_envelope(denied, status=403, error_code=ErrorCode.FORBIDDEN)
        assert body["details"]["reason"] == "invalid admin token"
        wrong = e2e_client.get(
            path,
            headers={**ORIGIN_HEADERS, "X-MNS-Admin-Token": "x" * 40},
            environ_base=LOOPBACK_ENV,
        )
        assert_error_envelope(wrong, status=403, error_code=ErrorCode.FORBIDDEN)

    stocks_ok = e2e_client.get(
        "/api/stocks", headers=authorized, environ_base=LOOPBACK_ENV
    )
    stocks_body = assert_ok_envelope(stocks_ok)
    assert set(stocks_body["stocks"]) == {"us", "jp", "idx"}

    health_ok = e2e_client.get(
        "/api/health", headers=authorized, environ_base=LOOPBACK_ENV
    )
    assert assert_ok_envelope(health_ok)["ok"] is True

    creds_ok = e2e_client.get(
        "/api/credentials", headers=authorized, environ_base=LOOPBACK_ENV
    )
    creds_body = assert_ok_envelope(creds_ok)
    assert creds_body["has_mistral_api_key"] is False
    assert "mistral_api_key" not in creds_body
    assert admin not in creds_ok.get_data(as_text=True)

    csrf_denied = e2e_client.get("/api/csrf-token", environ_base=LOOPBACK_ENV)
    assert_error_envelope(csrf_denied, status=403, error_code=ErrorCode.FORBIDDEN)
    csrf_ok = e2e_client.get(
        "/api/csrf-token", headers=authorized, environ_base=LOOPBACK_ENV
    )
    assert isinstance(assert_ok_envelope(csrf_ok)["csrf_token"], str)

    with mute_watchlist_side_effects():
        add_denied = post_json(
            e2e_client,
            "/api/stocks/add",
            {"symbol": "ADMIN1", "name": "Admin", "market": "us"},
        )
    assert_error_envelope(add_denied, status=403, error_code=ErrorCode.FORBIDDEN)
    with mute_watchlist_side_effects():
        add_ok = post_json(
            e2e_client,
            "/api/stocks/add",
            {"symbol": "ADMIN1", "name": "Admin", "market": "us"},
            headers={"X-MNS-Admin-Token": admin},
        )
    assert_ok_envelope(add_ok)
    assert holding("us", "ADMIN1") == "Admin"


def test_remote_mode_fails_closed_when_admin_token_is_short(
    e2e_client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "too-short-token")
    headers = {**ORIGIN_HEADERS, "X-MNS-Admin-Token": "too-short-token"}

    creds = e2e_client.get("/api/credentials", headers=headers, environ_base=LOOPBACK_ENV)
    creds_body = assert_error_envelope(creds, status=403, error_code=ErrorCode.FORBIDDEN)
    assert creds_body["details"]["reason"] == "admin token required for remote mode"

    stocks = e2e_client.get("/api/stocks", headers=headers, environ_base=LOOPBACK_ENV)
    stocks_body = assert_error_envelope(stocks, status=403, error_code=ErrorCode.FORBIDDEN)
    assert "32" in stocks_body["details"]["reason"]

    health = e2e_client.get("/api/health", headers=headers, environ_base=LOOPBACK_ENV)
    health_body = assert_error_envelope(health, status=403, error_code=ErrorCode.FORBIDDEN)
    assert health_body["details"]["reason"] == "admin token required for remote mode"


def test_credentials_crud_roundtrip_never_echoes_or_logs_secret(
    e2e_client: object, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "w10-secret-key-" + "Z" * 25
    assert len(secret) == 40

    bad = post_json(e2e_client, "/api/credentials", {"mistral_api_key": "short"})
    bad_body = assert_error_envelope(bad, status=400, error_code=ErrorCode.INVALID_API_KEY)
    assert bad_body["details"]["fields"] == ["mistral_api_key"]
    assert bad_body["details"]["min_length"] == 32

    bad_provider = post_json(
        e2e_client, "/api/credentials", {"ai_provider": "not-a-provider"}
    )
    assert_error_envelope(bad_provider, status=400, error_code=ErrorCode.INVALID_INPUT)

    bad_model = post_json(e2e_client, "/api/credentials", {"mistral_model": "no-such-model"})
    bad_model_body = assert_error_envelope(
        bad_model, status=400, error_code=ErrorCode.INVALID_INPUT
    )
    assert "未対応のMistralモデル" in bad_model_body["details"]["reason"]

    malformed = e2e_client.post(
        "/api/credentials",
        data="{not json",
        content_type="application/json",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    assert_error_envelope(malformed, status=400, error_code=ErrorCode.MALFORMED_INPUT)

    with caplog.at_level(logging.INFO):
        saved = post_json(
            e2e_client,
            "/api/credentials",
            {"mistral_api_key": secret, "custom_ai_prompt": "日本語プロンプト <tag>"},
        )
    saved_body = assert_ok_envelope(saved)
    assert saved_body["has_mistral_api_key"] is True
    assert secret not in saved.get_data(as_text=True)
    assert secret not in caplog.text

    fetched = e2e_client.get("/api/credentials", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    fetched_body = assert_ok_envelope(fetched)
    assert fetched_body["has_mistral_api_key"] is True
    assert fetched_body["custom_ai_prompt"] == "日本語プロンプト <tag>"
    assert secret not in fetched.get_data(as_text=True)

    cleared = e2e_client.delete(
        "/api/credentials", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    cleared_body = assert_ok_envelope(cleared)
    assert cleared_body["has_mistral_api_key"] is False
    assert secret not in cleared.get_data(as_text=True)

    cleared_again = e2e_client.delete(
        "/api/credentials", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    assert assert_ok_envelope(cleared_again)["has_mistral_api_key"] is False
    assert secret not in caplog.text


def test_credentials_delete_partial_failure_reports_failed_keys(
    e2e_client: object,
) -> None:
    secret = "w10-partial-" + "Y" * 28
    saved = post_json(e2e_client, "/api/credentials", {"mistral_api_key": secret})
    assert assert_ok_envelope(saved)["has_mistral_api_key"] is True

    from routes import api_system as api_system_module

    real_clear = api_system_module.clear_api_credentials

    def _clear_then_report_keyring_failure() -> list[str]:
        real_clear()
        return ["mistral_api_key"]

    with patch(
        "routes.api_system.clear_api_credentials",
        side_effect=_clear_then_report_keyring_failure,
    ):
        partial = e2e_client.delete(
            "/api/credentials", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
        )
    body = assert_error_envelope(partial, status=500, error_code=ErrorCode.SYSTEM_ERROR)
    assert body["details"]["failed_keys"] == ["mistral_api_key"]
    assert body["details"]["has_mistral_api_key"] is False
    assert "Keyring" in body["details"]["reason"]
    assert secret not in partial.get_data(as_text=True)

    retry = e2e_client.delete(
        "/api/credentials", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    assert assert_ok_envelope(retry)["has_mistral_api_key"] is False


def test_sse_ticket_is_bound_to_the_issuing_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    admin = "B" * 40
    monkeypatch.setenv("MNS_ADMIN_TOKEN", admin)
    authorized = {**ORIGIN_HEADERS, "X-MNS-Admin-Token": admin}
    issuer = app.test_client()
    attacker = app.test_client()

    issued = issuer.post(
        "/api/stocks/stream/ticket", headers=authorized, environ_base=LOOPBACK_ENV
    )
    ticket = assert_ok_envelope(issued)["ticket"]

    stolen = attacker.get(
        f"/api/stocks/stream?ticket={ticket}",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    stolen_body = assert_error_envelope(
        stolen, status=403, error_code=ErrorCode.FORBIDDEN
    )
    assert stolen_body["details"]["reason"] == "invalid SSE ticket or admin token"

    # A ticket issued and redeemed by the same session still works.
    fresh = issuer.post(
        "/api/stocks/stream/ticket", headers=authorized, environ_base=LOOPBACK_ENV
    )
    fresh_ticket = assert_ok_envelope(fresh)["ticket"]
    with issuer.get(
        f"/api/stocks/stream?ticket={fresh_ticket}",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
        buffered=False,
    ) as stream_resp:
        assert stream_resp.status_code == 200
        first = next(iter(stream_resp.response)).decode("utf-8")
        assert '"stream_event": "initial_snapshot"' in first


def test_extension_token_flow_is_authenticated_and_idempotent(e2e_client: object) -> None:
    token = credential_manager.get_or_create_extension_api_token()
    assert isinstance(token, str) and len(token) > 20
    payload = {"symbol": "EXT10", "name": "Ext Ten", "market": "us"}
    marker = {
        **ORIGIN_HEADERS,
        "X-MNS-Extension-Request": "true",
        "Authorization": f"Bearer {token}",
    }

    no_auth = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add_ext",
        payload,
        headers={**ORIGIN_HEADERS, "X-MNS-Extension-Request": "true"},
    )
    no_auth_body = assert_error_envelope(
        no_auth, status=403, error_code=ErrorCode.UNSAFE_INPUT
    )
    assert no_auth_body["details"]["reason"] == "invalid or missing extension token"
    assert holding("us", "EXT10") is None

    bad_token = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add_ext",
        payload,
        headers={**ORIGIN_HEADERS, "X-MNS-Extension-Request": "true", "Authorization": "Bearer wrong"},
    )
    assert_error_envelope(bad_token, status=403, error_code=ErrorCode.UNSAFE_INPUT)

    no_marker = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add_ext",
        payload,
        headers={**ORIGIN_HEADERS, "Authorization": f"Bearer {token}"},
    )
    no_marker_body = assert_error_envelope(
        no_marker, status=403, error_code=ErrorCode.UNSAFE_INPUT
    )
    assert no_marker_body["details"]["reason"] == "invalid or missing extension marker"

    untrusted = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add_ext",
        payload,
        headers={
            "Origin": "https://evil.example.com",
            "X-MNS-Extension-Request": "true",
            "Authorization": f"Bearer {token}",
        },
    )
    untrusted_body = assert_error_envelope(
        untrusted, status=403, error_code=ErrorCode.UNSAFE_INPUT
    )
    assert untrusted_body["details"]["reason"] == "untrusted origin"

    with mute_watchlist_side_effects():
        first = json_request(e2e_client, "POST", "/api/stocks/add_ext", payload, headers=marker)
    first_body = assert_ok_envelope(first)
    assert first_body["message"] == "Added EXT10 to us"
    assert holding("us", "EXT10") == "Ext Ten"
    store_after_first = read_user_stocks_bytes()

    with mute_watchlist_side_effects():
        second = json_request(
            e2e_client,
            "POST",
            "/api/stocks/add_ext",
            {**payload, "name": "Changed Name"},
            headers=marker,
        )
    second_body = assert_ok_envelope(second)
    assert second_body["already_exists"] is True
    assert second_body["message"] == "EXT10 already exists in us"
    assert holding("us", "EXT10") == "Ext Ten"
    assert read_user_stocks_bytes() == store_after_first


def test_sse_ticket_issue_redeem_single_use_and_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    admin = "S" * 40
    monkeypatch.setenv("MNS_ADMIN_TOKEN", admin)
    authorized = {**ORIGIN_HEADERS, "X-MNS-Admin-Token": admin}

    with app.test_client() as anonymous:
        denied = anonymous.get(
            "/api/stocks/stream", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
        )
        denied_body = assert_error_envelope(denied, status=403, error_code=ErrorCode.FORBIDDEN)
        assert denied_body["details"]["reason"] == "invalid SSE ticket or admin token"

    with app.test_client() as client:
        issued = client.post("/api/stocks/stream/ticket", headers=authorized, environ_base=LOOPBACK_ENV)
        issued_body = assert_ok_envelope(issued)
        ticket = issued_body["ticket"]
        assert isinstance(ticket, str) and len(ticket) > 20
        assert issued_body["expires_in"] == 120.0
        cookie = issued.headers.get("Set-Cookie", "")
        assert "sse_ticket=" in cookie
        assert "HttpOnly" in cookie
        assert "SameSite=Strict" in cookie
        assert "Path=/api/stocks" in cookie
        assert "Max-Age=120" in cookie
        assert "no-store" in issued.headers["Cache-Control"]

        with client.get(
            f"/api/stocks/stream?ticket={ticket}",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
            buffered=False,
        ) as stream_resp:
            assert stream_resp.status_code == 200
            assert stream_resp.headers["Content-Type"].startswith("text/event-stream")
            first_chunk = next(iter(stream_resp.response)).decode("utf-8")
            assert first_chunk.startswith("id: ")
            assert '"stream_event": "initial_snapshot"' in first_chunk
            assert '"sse_mode": 2' in first_chunk

        replayed = client.get(
            f"/api/stocks/stream?ticket={ticket}",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        replay_body = assert_error_envelope(replayed, status=403, error_code=ErrorCode.FORBIDDEN)
        assert replay_body["details"]["reason"] == "invalid SSE ticket or admin token"

        bogus = client.get(
            "/api/stocks/stream?ticket=not-a-real-ticket",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        assert_error_envelope(bogus, status=403, error_code=ErrorCode.FORBIDDEN)

    fake_now = 1_800_000_000.0
    fake_time = types.SimpleNamespace(
        time=lambda: fake_now, monotonic=time.monotonic, sleep=time.sleep
    )
    monkeypatch.setattr(networking, "time", fake_time)
    with app.test_client() as expiring_client:
        issued = expiring_client.post(
            "/api/stocks/stream/ticket", headers=authorized, environ_base=LOOPBACK_ENV
        )
        ticket = assert_ok_envelope(issued)["ticket"]
        fake_now += 120.0
        # Exactly at the TTL boundary the ticket is still redeemable (expiry is strict >).
        with expiring_client.get(
            f"/api/stocks/stream?ticket={ticket}",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
            buffered=False,
        ) as boundary_resp:
            assert boundary_resp.status_code == 200
            first = next(iter(boundary_resp.response)).decode("utf-8")
            assert '"stream_event": "initial_snapshot"' in first

        issued_late = expiring_client.post(
            "/api/stocks/stream/ticket", headers=authorized, environ_base=LOOPBACK_ENV
        )
        late_ticket = assert_ok_envelope(issued_late)["ticket"]
        fake_now += 121.0
        expired = expiring_client.get(
            f"/api/stocks/stream?ticket={late_ticket}",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        expired_body = assert_error_envelope(expired, status=403, error_code=ErrorCode.FORBIDDEN)
        assert expired_body["details"]["reason"] == "invalid SSE ticket or admin token"

    app.config["WTF_CSRF_ENABLED"] = False
