"""UI/backend boundary contract tests (w7, 2027-01-01).

Covers the shared request-shape and response-envelope contracts fixed at the
schema / adapter / serializer boundary:

* ``conversation_scope`` is validated against the *same* URL-safe token
  pattern the runtime resolver (``route_helpers.resolve_conversation_scope``)
  honours. Previously the schema only bounded the length, so a short or
  malformed scope passed validation and was then silently replaced by the
  session scope (accepted-then-ignored input). The pattern now lives in one
  place (``schemas.analysis.URL_SAFE_TOKEN_PATTERN``) and is shared by the
  request schemas, the rate limiter's pre-validation token check and the
  resolver.
* The response envelope owner (``ok_response`` / ``error_response``) owns its
  discriminator keys: a payload or an endpoint compat extra can add fields and
  keep the legacy ``code`` override, but can no longer flip ``ok``/``success``
  to a contradictory state or replace the sanitized message/details.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from flask import Flask
from pydantic import ValidationError

import route_helpers
from app import app
from error_codes import ErrorCode
from route_helpers import (
    _parse_ai_generate_request,
    _parse_ai_rebalance_request,
    _parse_analyze_v2_request,
    _parse_chat_request,
    resolve_conversation_scope,
)
from schemas.ai_portfolio import AIPortfolioGenerateRequest, AIPortfolioRebalanceRequest
from schemas.analysis import URL_SAFE_TOKEN_PATTERN, AIAnalyzeV2Request, AIChatRequest
from utils.stock_payload import error_response, ok_response

TOKEN = "w7token_0123456789abcdef"
VALID_SCOPE_16 = "scope_token_1234"  # 16 chars
VALID_SCOPE_128 = "s" * 128
CANONICAL_ERROR_KEYS = {
    "ok",
    "error",
    "error_flag",
    "code",
    "error_code",
    "message",
    "details",
}


@pytest.fixture()
def client():
    old_testing = app.config.get("TESTING")
    old_csrf = app.config.get("WTF_CSRF_ENABLED")
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    try:
        with app.test_client() as test_client:
            yield test_client
    finally:
        app.config["TESTING"] = old_testing
        app.config["WTF_CSRF_ENABLED"] = old_csrf


def _chat_body(**overrides):
    body = {
        "symbol": "AAPL",
        "market": "us",
        "message": "hello",
        "request_token": TOKEN,
    }
    body.update(overrides)
    return body


def _analyze_v2_body(**overrides):
    body = {"symbol": "AAPL", "market": "us", "request_token": TOKEN}
    body.update(overrides)
    return body


# --- single rule owner: pattern cannot drift between layers ----------------


def test_token_pattern_is_shared_between_schemas_and_route_helpers():
    assert route_helpers._CONVERSATION_SCOPE_TOKEN_RE.pattern == URL_SAFE_TOKEN_PATTERN
    assert route_helpers._REQUEST_TOKEN_RE.pattern == URL_SAFE_TOKEN_PATTERN
    # Both schema-level patterns must compile from the same literal.
    for model in (
        AIChatRequest,
        AIAnalyzeV2Request,
        AIPortfolioGenerateRequest,
        AIPortfolioRebalanceRequest,
    ):
        for field_name in ("request_token", "conversation_scope"):
            field = model.model_fields[field_name]
            patterns = [
                str(meta.pattern)
                for meta in field.metadata
                if getattr(meta, "pattern", None) is not None
            ]
            assert patterns == [URL_SAFE_TOKEN_PATTERN], (model.__name__, field_name)


# --- round-trip: accepted shape is exactly the shape the resolver honours ---


@pytest.mark.parametrize(
    "scope",
    [
        VALID_SCOPE_16,
        VALID_SCOPE_128,
        "A-Za-z0-9_-token",
        f"  {VALID_SCOPE_16}  ",
    ],
)
def test_valid_conversation_scope_round_trips_schema_to_resolver(scope):
    expected = scope.strip()
    chat = AIChatRequest.model_validate(_chat_body(conversation_scope=scope))
    assert chat.conversation_scope == expected
    v2 = AIAnalyzeV2Request.model_validate(_analyze_v2_body(conversation_scope=scope))
    assert v2.conversation_scope == expected
    gen = AIPortfolioGenerateRequest.model_validate(
        {"theme": "tech", "conversation_scope": scope}
    )
    assert gen.conversation_scope == expected
    reb = AIPortfolioRebalanceRequest.model_validate(
        {"theme": "tech", "conversation_scope": scope}
    )
    assert reb.conversation_scope == expected

    with app.test_request_context("/api/chat", method="POST"):
        # The resolver must return the schema-validated token unchanged; if
        # it fell back to a generated/session token the schema contract and
        # runtime would disagree again.
        assert resolve_conversation_scope({"conversation_scope": expected}) == expected


@pytest.mark.parametrize(
    "bad_scope",
    [
        "short",  # < 16 chars, previously accepted then silently dropped
        "has space in scope token",
        "tok!@#$%^&*()_+-=",  # disallowed punctuation
        "日本語のスコープトークンです",  # non-ASCII
        "   ",
        "s" * 129,
    ],
)
def test_malformed_conversation_scope_rejected_by_every_schema(bad_scope):
    for model, body in (
        (AIChatRequest, _chat_body(conversation_scope=bad_scope)),
        (AIAnalyzeV2Request, _analyze_v2_body(conversation_scope=bad_scope)),
        (AIPortfolioGenerateRequest, {"theme": "tech", "conversation_scope": bad_scope}),
        (AIPortfolioRebalanceRequest, {"theme": "tech", "conversation_scope": bad_scope}),
    ):
        with pytest.raises(ValidationError):
            model.model_validate(body)


def test_short_scope_that_resolver_would_ignore_is_a_typed_400():
    with app.app_context():
        parsed, err = _parse_chat_request(_chat_body(conversation_scope="short"))
        assert parsed is None
        assert err is not None
        body = err[0].get_json()
        assert err[1] == 400
        assert body["error_code"] == int(ErrorCode.INVALID_INPUT)
        assert body["details"]["fields"] == ["conversation_scope"]
        assert "16-128" in body["details"]["reason"]


@pytest.mark.parametrize(
    ("endpoint", "body_factory"),
    [
        ("/api/chat", _chat_body),
        ("/api/analyze-v2", _analyze_v2_body),
    ],
)
@pytest.mark.parametrize("bad_scope", ["short", "has space in scope token"])
def test_http_ai_endpoints_reject_scope_with_wrong_shape(
    client, endpoint, body_factory, bad_scope
):
    with patch("routes.api_analysis.extract_api_key", return_value="test-key-32-chars"):
        resp = client.post(endpoint, json=body_factory(conversation_scope=bad_scope))
    assert resp.status_code == 400
    data = resp.get_json()
    assert data is not None
    assert data["ok"] is False
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["details"]["fields"] == ["conversation_scope"]
    assert "16-128" in data["details"]["reason"]


@pytest.mark.parametrize(
    "endpoint",
    ["/api/ai-portfolio/generate", "/api/ai-portfolio/rebalance"],
)
def test_http_ai_portfolio_endpoints_reject_scope_with_wrong_shape(client, endpoint):
    resp = client.post(
        endpoint,
        json={"theme": "tech", "conversation_scope": "short"},
        headers={"Origin": "http://localhost:5000"},
    )
    assert resp.status_code == 400
    data = resp.get_json()
    assert data is not None
    assert data["ok"] is False
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["details"]["fields"] == ["conversation_scope"]
    assert "16-128" in data["details"]["reason"]


def test_scope_boundaries_accepted_at_16_and_128_chars():
    with app.app_context():
        for scope in (VALID_SCOPE_16, VALID_SCOPE_128):
            chat, chat_err = _parse_chat_request(_chat_body(conversation_scope=scope))
            assert chat_err is None and chat is not None
            assert chat.conversation_scope == scope
            v2, v2_err = _parse_analyze_v2_request(
                _analyze_v2_body(conversation_scope=scope)
            )
            assert v2_err is None and v2 is not None
            assert v2.conversation_scope == scope
            gen_theme, gen_err = _parse_ai_generate_request(
                {"theme": "tech", "conversation_scope": scope}
            )
            assert gen_err is None and gen_theme == "tech"
            reb_theme, reb_err = _parse_ai_rebalance_request(
                {"theme": "tech", "conversation_scope": scope}
            )
            assert reb_err is None and reb_theme == "tech"


def test_preexisting_scope_error_messages_are_preserved():
    """Regression: wrong type and over-length messages stay byte-stable."""
    with app.app_context():
        _, overly_long = _parse_chat_request(_chat_body(conversation_scope="s" * 129))
        body_long = overly_long[0].get_json()
        assert body_long["details"] == {
            "reason": "conversation_scope must be a string of at most 128 characters",
            "fields": ["conversation_scope"],
        }
        _, wrong_type = _parse_chat_request(_chat_body(conversation_scope=5))
        body_type = wrong_type[0].get_json()
        assert body_type["details"] == {
            "reason": "conversation_scope must be a string",
            "fields": ["conversation_scope"],
        }


# --- response envelope owner owns its discriminator keys --------------------


def test_ok_response_cannot_be_flipped_to_failure_by_payload():
    test_app = Flask(__name__)
    with test_app.test_request_context():
        data = ok_response({"ok": False, "success": False, "stocks": [1, 2]}).get_json()
    assert data["ok"] is True
    assert data["success"] is True
    assert data["stocks"] == [1, 2]


def test_error_response_cannot_be_flipped_to_success_by_extra_fields():
    test_app = Flask(__name__)
    with test_app.test_request_context():
        resp, status = error_response(
            ErrorCode.INVALID_INPUT,
            status_code=400,
            details={"reason": "original"},
            extra_fields={
                "ok": True,
                "success": True,
                "error_code": 9999,
                "message": "spoofed",
                "error": "spoofed",
                "details": {"reason": "spoofed"},
                "valid": False,
                "latency_ms": 12,
            },
        )
    assert status == 400
    data = resp.get_json()
    assert data["ok"] is False
    assert data["success"] is False
    assert data["error_flag"] is True
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["message"] == data["error"]
    assert "spoofed" not in str(data)
    assert data["details"] == {"reason": "original"}
    # Compat extras are still preserved.
    assert data["valid"] is False
    assert data["latency_ms"] == 12


def test_error_response_preserves_documented_code_override_and_key_set():
    test_app = Flask(__name__)
    with test_app.test_request_context():
        resp, _ = error_response(
            ErrorCode.INVALID_API_KEY,
            400,
            message="msg",
            extra_fields={"code": "INVALID_API_KEY", "valid": False},
        )
        data = resp.get_json()
        plain_resp, _ = error_response(ErrorCode.BAD_REQUEST, 400, message="Bad Request")
        plain = plain_resp.get_json()
    assert data["code"] == "INVALID_API_KEY"
    assert data["error_code"] == int(ErrorCode.INVALID_API_KEY)
    assert data["valid"] is False
    # Without compat extras the envelope stays exactly the canonical 7 keys.
    assert set(plain) == CANONICAL_ERROR_KEYS
    assert plain["code"] == str(ErrorCode.BAD_REQUEST)


def test_stock_history_error_route_keeps_envelope_after_extra_merge():
    """Route path: history error payload extras must not clobber the envelope."""
    test_app = Flask(__name__)
    with test_app.test_request_context():
        resp, status = error_response(
            ErrorCode.FETCH_FAILED,
            status_code=200,
            message="upstream failed",
            extra_fields={"ok": True, "code": "BOGUS", "symbol": "AAPL", "fetching": False},
        )
    assert status == 200
    data = resp.get_json()
    assert data["ok"] is False
    assert data["error_code"] == int(ErrorCode.FETCH_FAILED)
    assert data["symbol"] == "AAPL"
    assert data["fetching"] is False
    # A supplied compat code stays intact (documented escape hatch).
    assert data["code"] == "BOGUS"
