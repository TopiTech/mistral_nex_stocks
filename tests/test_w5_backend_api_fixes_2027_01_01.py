"""Worker 5 backend API regressions (2027-01-01).

Fixes covered:
* Chat/analyze result caches are invalidated on credential/model changes and
  background jobs that finish after the change cannot repopulate them with a
  result produced under the previous credentials (cache generation guard).
* SSE ticket consumption validates the session binding before removing the
  ticket, so a different session presenting the value cannot burn another
  session's still-valid single-use ticket.
* ``_parse_last_event_id`` accepts only bounded ASCII decimal digits
  (rejecting Python's underscore/sign/Unicode-digit int() spellings).
"""

from __future__ import annotations

import json
import time
from unittest.mock import patch

from flask import Flask, session
from flask import request as flask_request

from routes.api_analysis import (
    analyze_completed_tokens,
    analyze_result_cache,
    analyze_result_fingerprints,
    chat_completed_tokens,
    chat_result_cache,
    chat_result_fingerprints,
    chat_result_persisted,
    invalidate_chat_analyze_caches,
)
from routes.stocks.common import _parse_last_event_id
from routes.system.credentials import _invalidate_ai_caches_on_credential_change
from utils.networking import (
    _SSE_TICKETS,
    _SSE_TICKETS_LOCK,
    consume_sse_ticket,
    create_sse_ticket,
)


def _seed_ai_caches():
    chat_result_cache["chat:scope:tok"] = (time.time(), "reply", None)
    chat_result_fingerprints["chat:scope:tok"] = "fp"
    chat_result_persisted["chat:scope:tok"] = True
    chat_completed_tokens["chat:scope:tok"] = True
    analyze_result_cache["analyze:scope:tok"] = (time.time(), {"ok": 1}, None)
    analyze_result_fingerprints["analyze:scope:tok"] = "fp"
    analyze_completed_tokens["analyze:scope:tok"] = True


def _clear_ai_caches():
    invalidate_chat_analyze_caches()


def test_invalidate_chat_analyze_caches_clears_completed_state_but_keeps_inflight():
    from routes import api_analysis as ra

    _seed_ai_caches()
    sentinel_holder = {"result": None, "error": None}
    ra.chat_fetch_inflight["chat:scope:tok"] = sentinel_holder
    ra.analyze_fetch_inflight["analyze:scope:tok"] = sentinel_holder
    try:
        invalidate_chat_analyze_caches()
        assert len(chat_result_cache) == 0
        assert len(chat_result_fingerprints) == 0
        assert len(chat_result_persisted) == 0
        assert len(chat_completed_tokens) == 0
        assert len(analyze_result_cache) == 0
        assert len(analyze_result_fingerprints) == 0
        assert len(analyze_completed_tokens) == 0
        # In-flight holders remain joinable for their own waiters.
        assert ra.chat_fetch_inflight["chat:scope:tok"] is sentinel_holder
        assert ra.analyze_fetch_inflight["analyze:scope:tok"] is sentinel_holder
    finally:
        ra.chat_fetch_inflight.pop("chat:scope:tok", None)
        ra.analyze_fetch_inflight.pop("analyze:scope:tok", None)
        _clear_ai_caches()


def test_credential_change_hook_invalidates_chat_and_analyze_caches():
    _seed_ai_caches()
    try:
        _invalidate_ai_caches_on_credential_change()
        assert len(chat_result_cache) == 0
        assert len(chat_result_fingerprints) == 0
        assert len(chat_result_persisted) == 0
        assert len(chat_completed_tokens) == 0
        assert len(analyze_result_cache) == 0
        assert len(analyze_result_fingerprints) == 0
        assert len(analyze_completed_tokens) == 0
    finally:
        _clear_ai_caches()


def _chat_payload(symbol: str, token: str):
    return {
        "market": "us",
        "symbol": symbol,
        "message": "What is the outlook?",
        "request_token": token,
    }


def test_chat_job_finishing_after_credential_change_does_not_repopulate_cache(client):
    """A chat job that completes after the cache invalidation must not cache its
    old-credential answer; a re-poll with the same token runs against the new
    credentials instead of receiving the stale cached reply."""
    from app_state import app_state
    from routes import api_analysis as ra

    symbol = "W5CHG"
    token = "w5-credential-change-tok-01"
    replies = []

    def _old_provider_reply(*_args, **_kwargs):
        # Simulate a credential/model change landing while the AI call runs.
        ra.invalidate_chat_analyze_caches()
        replies.append("old-provider-reply")
        return "old-provider-reply"

    with patch("routes.api_analysis.extract_api_key", return_value="test-key-32-chars"), patch(
        "routes.api_analysis.get_stock_info_cached", return_value={}
    ), patch(
        "routes.api_analysis._call_mistral_chat_with_retry", side_effect=_old_provider_reply
    ):
        first = client.post(
            "/api/chat", json=_chat_payload(symbol, token), environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        assert first.status_code == 200
        assert json.loads(first.data)["reply"] == "old-provider-reply"
        assert not any(key.endswith(f":{token}") for key in chat_result_cache)
        assert not any(key.endswith(f":{token}") for key in chat_completed_tokens)

        with patch(
            "routes.api_analysis._call_mistral_chat_with_retry",
            side_effect=lambda *_a, **_k: replies.append("new-provider-reply") or "new-provider-reply",
        ):
            second = client.post(
                "/api/chat",
                json=_chat_payload(symbol, token),
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
        assert second.status_code == 200
        assert json.loads(second.data)["reply"] == "new-provider-reply"
        assert replies == ["old-provider-reply", "new-provider-reply"]
    app_state.ai.chat_history.close()
    _clear_ai_caches()


def test_chat_completed_cache_entry_is_dropped_on_invalidation(client):
    """After invalidation a reused token re-runs the model instead of serving the
    answer cached before the credential change."""
    from app_state import app_state

    symbol = "W5STALE"
    token = "w5-stale-cache-token-0001"
    calls = []

    def _reply(*_args, **_kwargs):
        calls.append(1)
        return f"reply-{len(calls)}"

    with patch("routes.api_analysis.extract_api_key", return_value="test-key-32-chars"), patch(
        "routes.api_analysis.get_stock_info_cached", return_value={}
    ), patch("routes.api_analysis._call_mistral_chat_with_retry", side_effect=_reply):
        first = client.post(
            "/api/chat", json=_chat_payload(symbol, token), environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        assert json.loads(first.data)["reply"] == "reply-1"
        assert any(key.endswith(f":{token}") for key in chat_result_cache)

        ra_result = client.post(
            "/api/chat", json=_chat_payload(symbol, token), environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        assert json.loads(ra_result.data)["reply"] == "reply-1"
        assert len(calls) == 1  # cache hit, no extra model call

        _invalidate_ai_caches_on_credential_change()
        assert not any(key.endswith(f":{token}") for key in chat_result_cache)

        second = client.post(
            "/api/chat", json=_chat_payload(symbol, token), environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        assert json.loads(second.data)["reply"] == "reply-2"
        assert len(calls) == 2
    app_state.ai.chat_history.close()
    _clear_ai_caches()


def _ticket_app() -> Flask:
    app = Flask("w5_sse_ticket_test")
    app.secret_key = "w5-test-secret-key"
    return app


def test_sse_ticket_wrong_session_does_not_burn_legitimate_ticket():
    app = _ticket_app()
    env = {"REMOTE_ADDR": "127.0.0.1"}
    with app.test_request_context("/", environ_base=env):
        session["_sse_sid"] = "victim-session"
        ticket = create_sse_ticket(flask_request)

    with app.test_request_context("/", environ_base=env):
        session["_sse_sid"] = "attacker-session"
        assert consume_sse_ticket(flask_request, ticket) is False

    with app.test_request_context("/", environ_base=env):
        session["_sse_sid"] = "victim-session"
        assert consume_sse_ticket(flask_request, ticket) is True
        # Single use still holds after the legitimate redemption.
        assert consume_sse_ticket(flask_request, ticket) is False


def test_sse_expired_ticket_is_rejected_and_removed():
    app = _ticket_app()
    env = {"REMOTE_ADDR": "127.0.0.1"}
    with app.test_request_context("/", environ_base=env):
        session["_sse_sid"] = "victim-session"
        ticket = create_sse_ticket(flask_request)
        with _SSE_TICKETS_LOCK:
            bound_session, _expires = _SSE_TICKETS[ticket]
            _SSE_TICKETS[ticket] = (bound_session, 0.0)
        assert consume_sse_ticket(flask_request, ticket) is False
        with _SSE_TICKETS_LOCK:
            assert ticket not in _SSE_TICKETS


def test_parse_last_event_id_accepts_only_bounded_ascii_digits():
    app = Flask("w5_last_event_id_test")
    cases = [
        ("42", None, 42),
        ("1_0", None, 0),
        ("+5", None, 0),
        ("\u0665\u0666", None, 0),  # Arabic-Indic digits accepted by int()
        ("9" * 21, None, 0),
        ("9" * 20, None, 99999999999999999999),
        ("bad", "17", 17),
        ("-3", "18", 18),
    ]
    for header_value, query_value, expected in cases:
        query = {"last_event_id": query_value} if query_value is not None else {}
        with app.test_request_context("/api/stocks/stream", headers={"Last-Event-ID": header_value}, query_string=query):
            assert _parse_last_event_id() == expected, (header_value, query_value)
