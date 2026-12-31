"""Worker 4 backend/API edge-case regressions (2026-12-31).

Fixes covered:
* ``_parse_last_event_id`` parses the ``Last-Event-ID`` header and the
  ``last_event_id`` query parameter independently, so a malformed/negative
  header no longer discards a valid query fallback.
* The SSE stream's ``RuntimeError`` handler classifies capacity errors by
  explicit listener-limit markers instead of the generic word "limit":
  unrelated runtime failures (e.g. an upstream "rate limit exceeded" while
  building the snapshot) must surface as INTERNAL_SERVER_ERROR, not as
  "too many SSE connections".
* A blank ``?mode=`` query parameter behaves like an omitted one and keeps
  the documented default mode 2 instead of switching the client to mode 1.
"""

from __future__ import annotations

import json
import queue
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

from error_codes import ErrorCode


def _collect_sse_error_payload(error_factory) -> dict:
    from routes.stocks.stream import api_stocks_stream

    app = Flask("test_sse_classification")
    app.secret_key = "test-secret"
    with app.test_request_context("/api/stocks/stream?mode=1"):
        g.request_id = "req-sse-classification"
        mock_state = MagicMock()
        mock_limiter = MagicMock()
        mock_limiter.reserve.return_value = MagicMock()
        mock_limiter.listener_count.return_value = 0
        mock_state.sse_listener_limiter = mock_limiter
        mock_announcer = MagicMock()
        mock_announcer.listener_context.side_effect = error_factory()
        mock_state.sse_announcer_mode1 = mock_announcer
        with (
            patch("routes.stocks.stream.require_sse_auth", return_value=(True, "")),
            patch("routes.stocks.stream.app_state", mock_state),
        ):
            response = api_stocks_stream()
            try:
                joined = "".join(
                    chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                    for chunk in response.response
                )
            finally:
                response.close()
    for line in joined.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:].strip())
    raise AssertionError(f"No data line found in SSE error frame: {joined!r}")


def test_sse_runtime_error_with_limit_word_is_internal_error():
    """A RuntimeError merely containing "limit" must not be reported as 429 capacity."""
    payload = _collect_sse_error_payload(
        lambda: RuntimeError("rate limit exceeded while resolving stocks")
    )
    assert payload["ok"] is False
    assert payload["error_code"] == int(ErrorCode.INTERNAL_SERVER_ERROR)
    assert payload["code"] == str(ErrorCode.INTERNAL_SERVER_ERROR)
    assert payload["error"] == "stream error"
    assert "too many SSE connections" not in json.dumps(payload)


def test_sse_capacity_runtime_error_keeps_too_many_requests_envelope():
    """The announcer's real capacity error message still maps to TOO_MANY_REQUESTS."""
    payload = _collect_sse_error_payload(lambda: RuntimeError("too many SSE listeners"))
    assert payload["ok"] is False
    assert payload["error_code"] == int(ErrorCode.TOO_MANY_REQUESTS)
    assert payload["error"] == "too many SSE connections"
    assert payload["details"] == {"reason": "too many SSE connections"}


@pytest.mark.parametrize(
    ("header_value", "query_value", "expected"),
    [
        ("garbage", "42", 42),
        ("7", "42", 7),
        ("-5", "9", 9),
        ("", "12", 12),
        ("not-a-number", "also-bad", 0),
        ("-1", None, 0),
        (None, "-3", 0),
        (None, None, 0),
        ("0", "99", 0),
    ],
)
def test_parse_last_event_id_parses_sources_independently(header_value, query_value, expected):
    from routes.stocks.common import _parse_last_event_id

    app = Flask("test_last_event_id")
    headers = {"Last-Event-ID": header_value} if header_value is not None else None
    query_string = {"last_event_id": query_value} if query_value is not None else None
    with app.test_request_context(
        "/api/stocks/stream", headers=headers, query_string=query_string
    ):
        assert _parse_last_event_id() == expected


def test_parse_last_event_id_overlong_header_falls_back_to_query():
    """An int()-overflowing header (Python 3.11 digit limit) must not mask the query."""
    from routes.stocks.common import _parse_last_event_id

    app = Flask("test_last_event_id_huge")
    with app.test_request_context(
        "/api/stocks/stream?last_event_id=321",
        headers={"Last-Event-ID": "9" * 5000},
    ):
        assert _parse_last_event_id() == 321


@pytest.mark.parametrize("mode_query", ["", "%20%20"])
def test_blank_mode_query_defaults_to_mode2(mode_query):
    """``?mode=`` must behave like an omitted mode (default 2), not mode 1."""
    from routes.stocks.stream import api_stocks_stream

    app = Flask("test_sse_blank_mode")
    app.secret_key = "test-secret"
    with app.test_request_context(f"/api/stocks/stream?mode={mode_query}"):
        g.request_id = "req-sse-blank-mode"
        mock_state = MagicMock()
        mock_limiter = MagicMock()
        mock_limiter.reserve.return_value = MagicMock()
        mock_state.sse_listener_limiter = mock_limiter

        def _listener_context(**kwargs):
            return nullcontext(queue.Queue())

        mock_state.sse_announcer_mode2.listener_context.side_effect = _listener_context
        mock_state.sse_announcer_mode1.listener_context.side_effect = _listener_context

        engine = MagicMock()
        engine.client_context.return_value = nullcontext("client-test")
        engine.get_market_deltas.return_value = {}
        engine.get_pts_deltas.return_value = {}
        engine.get_market_snapshot.return_value = {}
        engine.wait_for_updates.return_value = False

        seen_modes: list[int] = []

        def fake_initial(mode: int) -> str:
            seen_modes.append(mode)
            return json.dumps({"stream_event": "initial_snapshot", "sse_mode": mode})

        logger_mock = MagicMock()
        with (
            patch("routes.stocks.stream.require_sse_auth", return_value=(True, "")),
            patch("routes.stocks.stream.current_app") as app_mock,
            patch("routes.stocks.stream.app_state", mock_state),
            patch("routes.stocks.stream.realtime_market_engine", engine),
            patch("routes.stocks.stream._initial_snapshot_for_mode", side_effect=fake_initial),
            patch("routes.stocks.stream.is_market_open", return_value=False),
            patch(
                "routes.stocks.stream.sse_event_log",
                MagicMock(emit=MagicMock(return_value=1), contains=MagicMock(return_value=False)),
            ),
        ):
            app_mock.logger = logger_mock
            response = api_stocks_stream()
            try:
                first = next(iter(response.response))
            finally:
                close_fn = getattr(response, "close", None)
                if callable(close_fn):
                    close_fn()
    text = first.decode("utf-8") if isinstance(first, bytes) else first
    assert seen_modes == [2]
    assert '"sse_mode": 2' in text


# ---------------------------------------------------------------------------
# /api/credentials/verify — field validation must precede the preview shortcut
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("body", "expected_field"),
    [
        ({"mistral_api_mode": "bogus"}, "mistral_api_mode"),
        ({"mistral_api_mode": 5}, "mistral_api_mode"),
        (
            {"mistral_api_mode": "agents", "mistral_agent_id": "bad id!"},
            None,
        ),
        (
            {"mistral_api_mode": "agents", "mistral_agent_id": 123},
            None,
        ),
    ],
)
def test_credentials_verify_validates_fields_even_for_preview_key(
    client, body, expected_field
):
    """A preview key must not turn an invalid verify body into 200 valid."""
    from credential_manager import PREVIEW_API_KEY

    resp = client.post(
        "/api/credentials/verify",
        json={"mistral_api_key": PREVIEW_API_KEY, **body},
        headers={"Origin": "http://localhost:5000"},
    )
    assert resp.status_code == 400, resp.get_data(as_text=True)[:300]
    payload = resp.get_json()
    assert payload["ok"] is False
    assert payload["error_code"] == int(ErrorCode.INVALID_INPUT)
    if expected_field is not None:
        assert payload["details"]["fields"] == [expected_field]
    else:
        assert "mistral_agent_id" in payload["details"]["reason"]


def test_credentials_verify_preview_key_still_succeeds_for_valid_body(client):
    from credential_manager import PREVIEW_API_KEY

    for body in (
        {"mistral_api_key": PREVIEW_API_KEY},
        {"mistral_api_key": PREVIEW_API_KEY, "mistral_api_mode": "chat"},
        {"mistral_api_key": PREVIEW_API_KEY, "mistral_api_mode": "agents"},
    ):
        resp = client.post(
            "/api/credentials/verify",
            json=body,
            headers={"Origin": "http://localhost:5000"},
        )
        assert resp.status_code == 200, (body, resp.get_data(as_text=True)[:300])
        payload = resp.get_json()
        assert payload["ok"] is True
        assert payload["valid"] is True
        assert payload["preview"] is True
