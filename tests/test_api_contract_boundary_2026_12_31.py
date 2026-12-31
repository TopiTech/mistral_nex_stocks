"""API-boundary contract tests (w5, 2026-12-31).

Covers the request-contract asymmetries fixed at the shared schema/adapter
layer:

* ``conversation_scope`` is a bounded optional field on the AI request DTOs
  (``AIChatRequest``, ``AIAnalyzeV2Request``, ``AIPortfolioGenerateRequest``,
  ``AIPortfolioRebalanceRequest``) and its validation failures map to the same
  typed INVALID_INPUT envelope on every endpoint.
* Provider API keys accepted by ``CredentialsSaveRequest`` are bounded in
  length, so a request cannot persist an arbitrarily large "key".
* Unknown additive fields stay ignored by the request schemas (forward
  compatibility for older/newer clients).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app import app
from error_codes import ErrorCode
from route_helpers import (
    _parse_ai_generate_request,
    _parse_ai_rebalance_request,
    _parse_analyze_v2_request,
    _parse_chat_request,
    _parse_credentials_save_request,
)
from schemas.analysis import AIAnalyzeV2Request, AIChatRequest
from schemas.config import CredentialsSaveRequest
from utils.text_utils import API_KEY_MAX_LENGTH, _is_valid_api_key

TOKEN = "w5token_0123456789abcdef"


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
    body = {
        "symbol": "AAPL",
        "market": "us",
        "request_token": TOKEN,
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize(
    ("endpoint", "body_factory"),
    [
        ("/api/chat", _chat_body),
        ("/api/analyze-v2", _analyze_v2_body),
    ],
)
def test_conversation_scope_over_128_chars_returns_typed_invalid_input(
    client, endpoint, body_factory
):
    with patch("routes.api_analysis.extract_api_key", return_value="test-key-32-chars"):
        resp = client.post(
            endpoint, json=body_factory(conversation_scope="s" * 129)
        )
    assert resp.status_code == 400
    data = resp.get_json()
    assert data is not None
    assert set(data) == {
        "ok",
        "error",
        "error_flag",
        "code",
        "error_code",
        "message",
        "details",
    }
    assert data["ok"] is False
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["details"]["fields"] == ["conversation_scope"]
    assert "conversation_scope" in data["details"]["reason"]
    assert "128" in data["details"]["reason"]


@pytest.mark.parametrize(
    ("endpoint", "body_factory"),
    [
        ("/api/chat", _chat_body),
        ("/api/analyze-v2", _analyze_v2_body),
    ],
)
@pytest.mark.parametrize("bad_scope", [5, ["scope"], {"id": "x"}])
def test_conversation_scope_wrong_type_matches_across_ai_endpoints(
    client, endpoint, body_factory, bad_scope
):
    with patch("routes.api_analysis.extract_api_key", return_value="test-key-32-chars"):
        resp = client.post(endpoint, json=body_factory(conversation_scope=bad_scope))
    assert resp.status_code == 400
    data = resp.get_json()
    assert data is not None
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["details"] == {
        "reason": "conversation_scope must be a string",
        "fields": ["conversation_scope"],
    }


def test_conversation_scope_at_bound_is_accepted_by_both_parsers():
    scope = "s" * 128
    with app.app_context():
        chat, chat_err = _parse_chat_request(_chat_body(conversation_scope=scope))
        assert chat_err is None
        assert chat is not None
        assert chat.conversation_scope == scope

        v2, v2_err = _parse_analyze_v2_request(
            _analyze_v2_body(conversation_scope=scope)
        )
        assert v2_err is None
        assert v2 is not None
        assert v2.conversation_scope == scope


def test_conversation_scope_absent_stays_optional():
    chat = AIChatRequest.model_validate(_chat_body())
    assert chat.conversation_scope is None
    v2 = AIAnalyzeV2Request.model_validate(_analyze_v2_body())
    assert v2.conversation_scope is None


def test_api_key_validator_enforces_upper_bound():
    assert _is_valid_api_key("k" * 32) is True
    assert _is_valid_api_key("k" * API_KEY_MAX_LENGTH) is True
    assert _is_valid_api_key("k" * (API_KEY_MAX_LENGTH + 1)) is False
    # Boundary must not weaken the pre-existing min/no-whitespace rules.
    assert _is_valid_api_key("short") is False
    assert _is_valid_api_key("has space12") is False


@pytest.mark.parametrize(
    ("field", "expected_code"),
    [
        ("mistral_api_key", ErrorCode.INVALID_API_KEY),
        ("openai_api_key", ErrorCode.UNSAFE_INPUT),
        ("langsearch_api_key", ErrorCode.UNSAFE_INPUT),
        ("tavily_api_key", ErrorCode.UNSAFE_INPUT),
        ("alphavantage_api_key", ErrorCode.UNSAFE_INPUT),
    ],
)
def test_credentials_save_rejects_overlong_api_key(field, expected_code):
    oversized = "k" * (API_KEY_MAX_LENGTH + 1)
    with app.app_context():
        parsed, err = _parse_credentials_save_request({field: oversized})
        assert parsed is None
        assert err is not None
    resp, status = err
    assert status == 400
    body = resp.get_json()
    assert body is not None
    assert body["ok"] is False
    assert body["error_code"] == int(expected_code)
    assert body["details"]["fields"] == [field]
    assert oversized not in str(body)


def test_credentials_save_accepts_normal_key_and_keeps_whitespace_stripping():
    with app.app_context():
        parsed, err = _parse_credentials_save_request(
            {"mistral_api_key": "  key-0123456789abcdef0123456789abcdeZ  "}
        )
    assert err is None
    assert parsed is not None
    assert parsed.mistral_api_key == "key-0123456789abcdef0123456789abcdeZ"


def test_credentials_save_rejects_currently_stored_length_boundary():
    at_limit = "k" * API_KEY_MAX_LENGTH
    with app.app_context():
        parsed, err = _parse_credentials_save_request({"mistral_api_key": at_limit})
    assert err is None
    assert parsed is not None
    assert len(parsed.mistral_api_key or "") == API_KEY_MAX_LENGTH
    with pytest.raises(ValidationError):
        CredentialsSaveRequest.model_validate(
            {"mistral_api_key": "k" * (API_KEY_MAX_LENGTH + 1)}
        )


def test_unknown_fields_are_ignored_for_forward_compat():
    body = _chat_body(future_additive_field={"anything": [1, 2, 3]})
    with app.app_context():
        parsed, err = _parse_chat_request(body)
    assert err is None
    assert parsed is not None
    assert parsed.symbol == "AAPL"


def test_analyze_v2_and_chat_share_optional_metric_error_envelope(client):
    responses = []
    with patch("routes.api_analysis.extract_api_key", return_value="test-key-32-chars"):
        for endpoint, factory in (
            ("/api/chat", _chat_body),
            ("/api/analyze-v2", _analyze_v2_body),
        ):
            resp = client.post(endpoint, json=factory(market_cap="abc"))
            assert resp.status_code == 400
            responses.append(resp.get_json())
    assert responses[0] == responses[1]
    assert responses[0]["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert responses[0]["details"]["fields"] == ["market_cap"]


@pytest.mark.parametrize(
    ("endpoint", "body"),
    [
        ("/api/ai-portfolio/generate", {"theme": "tech", "conversation_scope": "s" * 129}),
        ("/api/ai-portfolio/rebalance", {"theme": "tech", "conversation_scope": "s" * 129}),
        ("/api/ai-portfolio/generate", {"theme": "tech", "conversation_scope": 5}),
        ("/api/ai-portfolio/rebalance", {"theme": "tech", "conversation_scope": 5}),
    ],
)
def test_ai_portfolio_conversation_scope_shares_typed_error_envelope(
    client, endpoint, body
):
    resp = client.post(
        endpoint, json=body, headers={"Origin": "http://localhost:5000"}
    )
    assert resp.status_code == 400
    data = resp.get_json()
    assert data is not None
    assert data["ok"] is False
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["details"]["fields"] == ["conversation_scope"]
    assert data["details"]["reason"].startswith("conversation_scope must be a string")


def test_ai_portfolio_generate_and_rebalance_accept_valid_scope_and_token():
    body = {
        "theme": "tech",
        "request_token": TOKEN,
        "conversation_scope": "s" * 128,
    }
    with app.app_context():
        theme, err = _parse_ai_generate_request(dict(body))
        assert err is None
        assert theme == "tech"
        rebalance_theme, rebalance_err = _parse_ai_rebalance_request(
            {**body, "theme": ""}
        )
        assert rebalance_err is None
        assert rebalance_theme == "tech"
