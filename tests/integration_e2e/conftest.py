"""Fixtures shared by the w10 E2E / cross-layer integration tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from app import app
from constants import MAX_JSON_SIZE
from error_codes import ErrorCode
from tests.integration_e2e.e2e_support import (
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_ok_envelope,
    json_request,
    mute_portfolio_side_effects,
    mute_watchlist_side_effects,
    post_json,
    seed_market_cache,
)
from utils.storage import UserStocksPersistError


@pytest.fixture
def e2e_client() -> Iterator[Any]:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def real_envelopes(e2e_client: Any) -> dict[str, dict[str, Any]]:
    """Collect real wire envelopes from the Flask app for frontend VM tests."""
    env: dict[str, dict[str, Any]] = {}

    def record(name: str, response: Any) -> None:
        body = response.get_json()
        assert isinstance(body, dict), f"{name}: expected JSON object body"
        env[name] = {"status": response.status_code, "body": body}

    with mute_watchlist_side_effects():
        record(
            "add_ok",
            post_json(
                e2e_client,
                "/api/stocks/add",
                {"symbol": "UI1", "name": "Ui One", "market": "us"},
            ),
        )
        record(
            "duplicate",
            post_json(
                e2e_client,
                "/api/stocks/add",
                {"symbol": "UI1", "name": "Ui Duplicate", "market": "us"},
            ),
        )
        record(
            "name_too_long",
            post_json(
                e2e_client,
                "/api/stocks/add",
                {"symbol": "UI2", "name": "a" * 201, "market": "us"},
            ),
        )
        record(
            "jp_attribute_warning",
            post_json(
                e2e_client,
                "/api/stocks/add",
                {"symbol": "4444", "name": "JP UI", "market": "jp"},
            ),
        )

    with mute_portfolio_side_effects():
        record(
            "not_found",
            post_json(
                e2e_client,
                "/api/stocks/portfolio",
                {"symbol": "MISSINGUI", "market": "us", "shares": 1, "avg_price": 1},
            ),
        )
        record(
            "portfolio_warning_ok",
            post_json(
                e2e_client,
                "/api/stocks/portfolio",
                {
                    "symbol": "4444.T",
                    "market": "jp",
                    "shares": 1,
                    "avg_price": 2,
                    "avg_fx_rate": 150.0,
                },
            ),
        )

    record(
        "forbidden",
        post_json(
            e2e_client,
            "/api/stocks/add",
            {"symbol": "UI3", "name": "Ui Three", "market": "us"},
            headers={"Origin": "https://evil.example.com"},
        ),
    )
    record(
        "payload_too_large",
        json_request(
            e2e_client,
            "POST",
            "/api/stocks/add",
            raw_body="x" * (MAX_JSON_SIZE + 1),
        ),
    )
    with patch(
        "routes.stocks.views._parse_json_request",
        side_effect=RuntimeError("secret-stack-Traceback-boom"),
    ):
        record(
            "server_error",
            post_json(
                e2e_client, "/api/stocks/add", {"symbol": "UI4", "name": "Ui Four", "market": "us"}
            ),
        )
    with mute_watchlist_side_effects(), patch(
        "routes.stocks.views.save_user_stocks",
        side_effect=UserStocksPersistError("disk full"),
    ):
        record(
            "persist_failed",
            post_json(
                e2e_client, "/api/stocks/add", {"symbol": "UI5", "name": "Ui Five", "market": "us"}
            ),
        )
    with patch(
        "routes.stocks.quotes.resolve_stocks_for_response",
        side_effect=TimeoutError("upstream-secret-timeout"),
    ):
        record(
            "timeout",
            e2e_client.get("/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV),
        )

    app.config["WTF_CSRF_ENABLED"] = True
    try:
        with app.test_client() as csrf_client:
            record(
                "csrf",
                post_json(
                    csrf_client,
                    "/api/stocks/add",
                    {"symbol": "UI6", "name": "Ui Six", "market": "us"},
                ),
            )
    finally:
        app.config["WTF_CSRF_ENABLED"] = False

    seed_market_cache(
        {
            "us": [
                {
                    "symbol": "UI1",
                    "name": "Ui One",
                    "market": "us",
                    "price": 12.5,
                    "currency": "USD",
                }
            ],
            "jp": [],
            "idx": [],
        }
    )
    stocks_resp = e2e_client.get(
        "/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    assert assert_ok_envelope(stocks_resp)["fetching"] is False
    record("stocks_ok", stocks_resp)

    # Verify the canonical error codes that the UI classification depends on.
    assert env["duplicate"]["body"]["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert env["not_found"]["body"]["error_code"] == int(ErrorCode.SYMBOL_NOT_FOUND)
    assert env["forbidden"]["body"]["error_code"] == int(ErrorCode.FORBIDDEN)
    assert env["payload_too_large"]["body"]["error_code"] == int(ErrorCode.PAYLOAD_TOO_LARGE)
    assert env["server_error"]["body"]["error_code"] == int(ErrorCode.INTERNAL_SERVER_ERROR)
    assert env["persist_failed"]["body"]["error_code"] == int(ErrorCode.FILE_ERROR)
    assert env["timeout"]["body"]["error_code"] == int(ErrorCode.TIMEOUT_ERROR)
    assert env["csrf"]["body"]["error_code"] == int(ErrorCode.BAD_REQUEST)
    assert "secret-stack-Traceback-boom" not in json.dumps(env["server_error"])
    assert "upstream-secret-timeout" not in json.dumps(env["timeout"])
    return env
