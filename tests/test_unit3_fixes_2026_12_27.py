"""Regression tests for Unit 3 fixes (2026-12-27 full review)."""

from __future__ import annotations

import json
import threading
from concurrent.futures import Future
from unittest.mock import patch

import pytest
from flask import Flask

import route_helpers
import routes.stocks.views as views_mod
from app import app as main_app
from app_state import app_state
from routes import api_analysis


def test_is_polling_token_inflight_scopes_by_endpoint() -> None:
    """Completed token on /api/chat must not block legitimate /api/analyze-v2 polling."""
    tok = "unit3-scoped-token-abcdef1234"
    chat_key = f"chat:conv1:{tok}"
    analyze_key = f"analyze:conv1:{tok}"

    with api_analysis.chat_fetch_lock:
        api_analysis.chat_completed_tokens[chat_key] = True
    with api_analysis.analyze_fetch_lock:
        api_analysis.analyze_fetch_inflight[analyze_key] = {
            "result": None,
            "error": None,
            "done": threading.Event(),
        }
    try:
        with main_app.test_request_context("/api/analyze-v2", method="POST"):
            assert route_helpers._is_polling_token_inflight(tok) is True
        with main_app.test_request_context("/api/chat", method="POST"):
            assert route_helpers._is_polling_token_inflight(tok) is False
    finally:
        with api_analysis.chat_fetch_lock:
            api_analysis.chat_completed_tokens.pop(chat_key, None)
        with api_analysis.analyze_fetch_lock:
            api_analysis.analyze_fetch_inflight.pop(analyze_key, None)


def test_submit_in_app_context_invokes_on_cancel_for_cancelled_future() -> None:
    """When executor cancels a queued Future, on_cancel cleans up inflight state."""
    cancelled_called = threading.Event()
    fake_future: Future[None] = Future()
    fake_future.cancel()

    class CancellingExecutor:
        def submit(self, _fn):
            return fake_future

    app = Flask(__name__)
    fut = route_helpers._submit_in_app_context(
        CancellingExecutor(),
        lambda: None,
        app=app,
        on_cancel=cancelled_called.set,
    )
    assert fut is fake_future
    assert cancelled_called.wait(timeout=1.0)


def test_sensitive_endpoints_include_no_store_cache_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sensitive system, ticket, and portfolio snapshot endpoints set Cache-Control: no-store."""
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "z" * 32)
    monkeypatch.setitem(main_app.config, "WTF_CSRF_ENABLED", False)
    client = main_app.test_client()
    headers = {
        "Origin": "http://localhost:5000",
        "Host": "localhost:5000",
        "X-MNS-Admin-Token": "z" * 32,
    }

    ticket_resp = client.post("/api/stocks/stream/ticket", headers=headers)
    assert ticket_resp.status_code == 200
    assert "no-store" in ticket_resp.headers.get("Cache-Control", "")

    snap_resp = client.post("/api/stocks/portfolio/snapshot", headers=headers)
    assert snap_resp.status_code == 200
    assert "no-store" in snap_resp.headers.get("Cache-Control", "")

    for path in ("/api/health", "/api/metrics", "/api/cache-stats", "/api/system/ai-usage"):
        r = client.get(path, headers=headers)
        assert "no-store" in r.headers.get("Cache-Control", ""), f"{path} missing no-store"


def test_api_create_sse_ticket_respects_session_cookie_secure_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """api_create_sse_ticket uses app.config['SESSION_COOKIE_SECURE']."""
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "s" * 32)
    monkeypatch.setitem(main_app.config, "WTF_CSRF_ENABLED", False)
    monkeypatch.setitem(main_app.config, "SESSION_COOKIE_SECURE", True)
    client = main_app.test_client()
    resp = client.post(
        "/api/stocks/stream/ticket",
        headers={
            "Origin": "http://localhost:5000",
            "Host": "localhost:5000",
            "X-MNS-Admin-Token": "s" * 32,
        },
    )
    assert resp.status_code == 200
    set_cookie = resp.headers.get("Set-Cookie", "")
    assert "Secure" in set_cookie
    assert "Partitioned" in set_cookie
    assert "Path=/api/stocks" in set_cookie


def test_api_screener_sanitizes_non_finite_floats(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /api/screener must emit valid RFC 8259 JSON with no NaN/Infinity."""
    monkeypatch.setattr(
        views_mod,
        "build_screener_base_rows_dispatch",
        lambda *_a, **_kw: [
            {
                "symbol": "NANCO",
                "name": "NaN Corp",
                "market": "us",
                "price": float("nan"),
                "change_percent": float("inf"),
                "pe_ratio": float("-inf"),
                "market_cap": 1_000_000,
                "volume": 100,
            }
        ],
    )
    monkeypatch.setattr(
        views_mod,
        "build_screener_enrichment_dispatch",
        lambda *_a, **_kw: ({}, []),
    )
    resp = main_app.test_client().get("/api/screener?market=us")
    assert resp.status_code == 200

    def _reject(token: str):
        raise AssertionError(f"Non-finite JSON token emitted: {token}")

    parsed = json.loads(resp.get_data(as_text=True), parse_constant=_reject)
    assert parsed["ok"] is True


def test_api_delete_stock_rejects_mismatch_and_skips_noop_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DELETE /api/stocks/delete checks market_symbol_mismatch and skips disk write for missing symbols."""
    monkeypatch.setitem(main_app.config, "WTF_CSRF_ENABLED", False)
    client = main_app.test_client()
    headers = {"Origin": "http://localhost:5000", "Host": "localhost:5000"}

    mismatch_resp = client.delete(
        "/api/stocks/delete",
        json={"symbol": "7203.T", "market": "us"},
        headers=headers,
    )
    assert mismatch_resp.status_code == 400

    with (
        patch.object(views_mod, "save_user_stocks") as mock_save,
        patch.object(views_mod, "schedule_sync_all_stocks_now") as mock_sync,
    ):
        noop_resp = client.delete(
            "/api/stocks/delete",
            json={"symbol": "NOSUCHZZ", "market": "us"},
            headers=headers,
        )
    assert noop_resp.status_code == 200
    mock_save.assert_not_called()
    mock_sync.assert_not_called()


def test_api_credentials_verify_mistral_rejects_falsy_non_string_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/credentials/verify must reject false/0/[] instead of falling back to stored key."""
    monkeypatch.setitem(main_app.config, "WTF_CSRF_ENABLED", False)
    client = main_app.test_client()
    headers = {"Origin": "http://localhost:5000", "Host": "localhost:5000"}

    with patch("credential_manager.get_mistral_api_key", return_value="sk-stored-secret-key"):
        for bad_val in (False, 0, []):
            resp = client.post(
                "/api/credentials/verify",
                json={"provider": "mistral", "mistral_api_key": bad_val},
                headers=headers,
            )
            assert resp.status_code == 400, f"expected 400 for {bad_val!r}, got {resp.status_code}"


def test_api_stocks_stream_does_not_misclassify_runtime_error_at_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unrelated RuntimeError when sse_listener_limiter is full must be INTERNAL_SERVER_ERROR."""
    from types import SimpleNamespace

    from error_codes import ErrorCode

    monkeypatch.setattr(
        app_state.sse_listener_limiter, "listener_count", lambda: 999_999
    )
    monkeypatch.setattr(
        "routes.stocks.stream.require_sse_auth", lambda _req: (True, "")
    )
    monkeypatch.setattr(
        "routes.stocks.stream.app_state.sse_listener_limiter.reserve",
        lambda: SimpleNamespace(release=lambda: None),
    )
    monkeypatch.setattr(
        "routes.stocks.stream._initial_snapshot_for_mode",
        lambda _mode: (_ for _ in ()).throw(RuntimeError("unexpected engine failure")),
    )
    resp = main_app.test_client().get("/api/stocks/stream?mode=1")
    body = resp.get_data(as_text=True)
    assert f'"error_code": {int(ErrorCode.INTERNAL_SERVER_ERROR)}' in body
    assert "too many SSE connections" not in body
