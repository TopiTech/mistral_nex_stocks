"""Regression tests for Unit 3 review fixes (REV-11, REV-12)."""

from __future__ import annotations

import threading
import time

import app as app_module
import route_helpers
from app_state import app_state
from routes import api_analysis


def _reset_rate_limit() -> None:
    with route_helpers._rate_limit_lock:
        route_helpers._rate_limit_store.clear()


def test_rev11_credentials_mistral_model_length_and_control_char_bounds(monkeypatch):
    """REV-11: mistral_model rejects control chars and >200 chars, and 400 reason is truncated."""
    _reset_rate_limit()
    client = app_module.app.test_client()
    headers = {"Origin": "http://127.0.0.1:5000"}

    resp_long = client.post(
        "/api/credentials",
        json={"mistral_model": "A" * 250},
        headers=headers,
    )
    assert resp_long.status_code == 400
    body_long = resp_long.get_json()
    assert "A" * 200 not in str(body_long)

    resp_ctrl = client.post(
        "/api/credentials",
        json={"mistral_model": "bad\r\nmodel"},
        headers=headers,
    )
    assert resp_ctrl.status_code == 400
    body_ctrl = resp_ctrl.get_json()
    assert "\r" not in str(body_ctrl) and "\n" not in str(body_ctrl)

    # Unknown model within schema length limit is truncated cleanly in the error reason.
    resp_unknown = client.post(
        "/api/credentials",
        json={"mistral_model": "x" * 150},
        headers=headers,
    )
    assert resp_unknown.status_code == 400
    reason = str(resp_unknown.get_json().get("details", {}).get("reason", ""))
    assert len(reason) < 120
    assert "x" * 100 not in reason
    _reset_rate_limit()


def test_rev12_cancel_chat_job_closes_thread_local_chat_history(client, monkeypatch):
    """REV-12: cancelling a queued chat job closes chat_history after rollback."""
    _reset_rate_limit()
    headers = {"Origin": "http://127.0.0.1:5000"}

    monkeypatch.setattr("routes.api_analysis.require_trusted_or_admin", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr("routes.api_analysis.extract_api_key", lambda *_a, **_kw: "sk-test-mistral-key-12345")
    monkeypatch.setattr("routes.api_analysis.extract_langsearch_api_key", lambda *_a, **_kw: "")
    monkeypatch.setattr("routes.api_analysis.extract_tavily_api_key", lambda *_a, **_kw: "")
    monkeypatch.setattr(
        api_analysis.credential_manager, "is_openai_provider", lambda: False, raising=False
    )
    monkeypatch.setattr(
        api_analysis.credential_manager, "is_preview_mode", lambda: False, raising=False
    )

    close_thread_ids: list[int] = []
    orig_close = app_state.ai.chat_history.close

    def tracked_close():
        close_thread_ids.append(threading.get_ident())
        return orig_close()

    monkeypatch.setattr(app_state.ai.chat_history, "close", tracked_close)
    monkeypatch.setattr(
        app_state.ai.chat_history,
        "pop_last_user_message_if_matches",
        lambda key, msg: None,
    )

    class _FakeFuture:
        def __init__(self):
            self._cancelled = True

        def cancelled(self) -> bool:
            return self._cancelled

        def add_done_callback(self, fn):
            callbacks.append(fn)
            captured_future.append(self)

    captured_future: list[_FakeFuture] = []
    callbacks: list = []

    monkeypatch.setattr(
        api_analysis,
        "_submit_in_app_context",
        lambda executor, fn: _FakeFuture(),
    )

    with api_analysis.chat_fetch_lock:
        api_analysis.chat_fetch_inflight.clear()
        api_analysis.chat_result_cache.clear()
        api_analysis.chat_completed_tokens.clear()

    cb_tid: list[int] = []

    def _fire_callback_soon():
        cb_tid.append(threading.get_ident())
        for _ in range(50):
            if callbacks:
                callbacks[0](captured_future[0])
                return
            time.sleep(0.02)

    cb_thread = threading.Thread(target=_fire_callback_soon)
    cb_thread.start()
    try:
        resp = client.post(
            "/api/chat",
            json={
                "symbol": "AAPL",
                "market": "us",
                "message": "hello",
                "request_token": "rev12_chat_token_1234567890",
            },
            headers=headers,
        )
        assert resp.status_code in (200, 500, 503)
    finally:
        cb_thread.join(timeout=5.0)

    assert callbacks, "expected cancel done callback to be registered"
    assert cb_tid and cb_tid[0] in close_thread_ids, (
        "expected chat_history.close() to be called on cancel callback thread"
    )
    _reset_rate_limit()
