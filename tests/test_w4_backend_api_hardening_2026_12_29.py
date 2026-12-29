"""Backend API / business-logic review regressions (Worker 4, 2026-12-29).

Covers the root-cause fixes landed for the API/service layer in this review:

* History candle x-coordinates are derived from a UTC-normalised epoch so a
  naive daily index no longer shifts with the server's local timezone.
* User-supplied AI-portfolio themes are sanitised before they are written to
  application logs (control characters cannot forge log lines).
* Every non-public API endpoint enforces the mandatory admin token in
  remote/proxy mode before touching its handler.
* Validation failures across the main POST/GET endpoints share the unified
  error envelope and carry an actionable reason.
"""

from __future__ import annotations

import calendar
import logging
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

PREVIEW_AUTH = {"Authorization": "Bearer mns-preview-mode-no-api-key"}
LOCAL_ORIGIN = {"Origin": "http://localhost:5000"}


def _candles_frame(index: pd.Index) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Open": [100.0, 101.0],
            "High": [102.0, 103.0],
            "Low": [99.0, 100.0],
            "Close": [101.0, 102.0],
            "Volume": [1000, 2000],
        },
        index=index,
    )


def _utc_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(calendar.timegm((year, month, day, hour, minute, 0, 0, 0, 0)) * 1000)


def _clear_history_caches(symbol: str, period: str, interval: str) -> None:
    from app_state import app_state
    from utils.caching import history_short_cache_key, history_short_payload_cache_key

    keys = (
        history_short_payload_cache_key(symbol, period, interval),
        history_short_cache_key(symbol, period, interval),
    )
    with app_state.yfinance_short_cache_lock:
        for key in keys:
            app_state.yfinance_short_cache.pop(key, None)


def test_fetch_history_naive_index_timestamps_are_utc() -> None:
    """A naive daily bar must map to 00:00 UTC on every host, not local midnight."""
    from services import stock_service

    symbol, period, interval = "W4TZ", "3mo", "1d"
    naive_index = pd.DatetimeIndex(pd.to_datetime(["2026-01-05", "2026-01-06"]))
    assert naive_index.tz is None
    _clear_history_caches(symbol, period, interval)
    try:
        with (
            patch.object(stock_service, "safe_get_ticker", return_value=MagicMock()),
            patch.object(
                stock_service,
                "_history_with_timeout",
                return_value=_candles_frame(naive_index),
            ),
        ):
            result = stock_service.fetch_history_sync_impl(symbol, "us", period, interval)
    finally:
        _clear_history_caches(symbol, period, interval)

    assert "error" not in result
    assert result["history"][0]["x"] == _utc_ms(2026, 1, 5)
    assert result["history"][1]["x"] == _utc_ms(2026, 1, 6)


def test_fetch_history_aware_index_preserves_the_instant() -> None:
    """A tz-aware index (e.g. Tokyo 09:00) keeps its true UTC instant."""
    from services import stock_service

    symbol, period, interval = "W4TZA", "3mo", "1d"
    tokyo_index = pd.DatetimeIndex(
        pd.to_datetime(["2026-01-05 09:00", "2026-01-06 09:00"]).tz_localize("Asia/Tokyo")
    )
    _clear_history_caches(symbol, period, interval)
    try:
        with (
            patch.object(stock_service, "safe_get_ticker", return_value=MagicMock()),
            patch.object(
                stock_service,
                "_history_with_timeout",
                return_value=_candles_frame(tokyo_index),
            ),
        ):
            result = stock_service.fetch_history_sync_impl(symbol, "us", period, interval)
    finally:
        _clear_history_caches(symbol, period, interval)

    assert "error" not in result
    assert result["history"][0]["x"] == _utc_ms(2026, 1, 5, 0, 0)
    assert result["history"][1]["x"] == _utc_ms(2026, 1, 6, 0, 0)


@pytest.mark.parametrize(
    ("endpoint", "body"),
    [
        (
            "/api/ai-portfolio/generate",
            {"theme": "tech\nFORGED-LOG-LINE\tX", "conversation_scope": "w4-log-scope-123456"},
        ),
        (
            "/api/ai-portfolio/rebalance",
            {"theme": "tech\nFORGED-LOG-LINE\tX", "conversation_scope": "w4-log-scope-123456"},
        ),
    ],
)
def test_ai_portfolio_theme_control_chars_are_sanitised_in_logs(
    client, caplog, endpoint: str, body: dict
) -> None:
    from routes.stocks import ai_portfolio as ap

    stub = {
        "id": "custom-w4",
        "title": "W4",
        "theme": "tech",
        "items": [{"symbol": "AAPL", "market": "us", "weight_pct": 100.0}],
    }
    with (
        caplog.at_level(logging.INFO, logger="app"),
        patch.object(ap, "generate_ai_portfolio_by_theme", return_value=stub),
        patch("routes.stocks.ai_portfolio.require_trusted_or_admin", return_value=(True, "")),
    ):
        resp = client.post(endpoint, json=body, headers=PREVIEW_AUTH)
    assert resp.status_code == 200

    job_logs = [
        record.getMessage()
        for record in caplog.records
        if "Starting background AI portfolio" in record.getMessage()
    ]
    assert job_logs, "expected the background job start log to be emitted"
    for message in job_logs:
        assert "\n" not in message and "\t" not in message
        assert "FORGED-LOG-LINE" in message


REMOTE_API_CALLS = [
    ("GET", "/api/health", None, True),
    ("GET", "/api/metrics", None, True),
    ("GET", "/api/cache-stats", None, True),
    ("GET", "/api/csrf-token", None, True),
    ("GET", "/api/system/ai-usage", None, True),
    ("GET", "/api/indices", None, True),
    ("GET", "/api/stocks", None, True),
    ("GET", "/api/stock-details?symbol=AAPL", None, True),
    ("GET", "/api/stock-history?symbol=AAPL", None, True),
    ("GET", "/api/search?q=apple", None, True),
    ("GET", "/api/screener", None, True),
    ("GET", "/api/heatmap", None, True),
    ("GET", "/api/trending", None, True),
    ("GET", "/api/ai-portfolio", None, True),
    ("GET", "/api/stocks/stream", None, True),
    ("GET", "/stocks/stream", None, True),
    ("POST", "/api/stocks/stream/ticket", {}, True),
    ("POST", "/api/chat", {"symbol": "AAPL", "message": "hi", "request_token": "w4-admin-token-123456"}, True),
    ("POST", "/api/news", {}, True),
    ("POST", "/api/analyze-v2", {"symbol": "AAPL", "request_token": "w4-admin-token-123456"}, True),
    ("POST", "/api/ai-technical-lines", {}, True),
    ("POST", "/api/analyze-chart-image", {}, True),
    ("POST", "/api/ai-portfolio/generate", {"theme": "tech"}, True),
    ("POST", "/api/ai-portfolio/rebalance", {"theme": "tech"}, True),
    ("POST", "/api/ai-portfolio/save", {"portfolio": {}}, True),
    ("DELETE", "/api/ai-portfolio/custom", {"id": "x"}, True),
    ("POST", "/api/ai-portfolio/copy-to-my", {"items": []}, True),
    ("GET", "/api/credentials", None, True),
    ("POST", "/api/credentials", {}, True),
    ("DELETE", "/api/credentials", None, True),
    ("POST", "/api/credentials/verify", {}, True),
    ("POST", "/api/stocks/add", {"symbol": "AAPL", "market": "us", "name": "Apple"}, True),
    ("POST", "/api/stocks/delete", {"symbol": "AAPL", "market": "us"}, True),
    ("POST", "/api/stocks/add_ext", {"symbol": "AAPL"}, False),
    ("POST", "/api/stocks/reset", {}, True),
    ("POST", "/api/stocks/portfolio", {"symbol": "AAPL", "market": "us", "shares": 1, "avg_price": 1}, True),
    ("POST", "/api/stocks/portfolio/snapshot", {}, True),
    ("POST", "/api/shutdown", {"confirm": True}, False),
]


@pytest.mark.parametrize(
    ("method", "path", "body", "mentions_admin_token"),
    [pytest.param(m, p, b, a, id=f"{m} {p}") for m, p, b, a in REMOTE_API_CALLS],
)
def test_remote_mode_requires_admin_token_for_every_api_endpoint(
    client,
    monkeypatch,
    method: str,
    path: str,
    body: dict | None,
    mentions_admin_token: bool,
) -> None:
    """No API handler may run in remote/proxy mode without the admin token."""
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_PROXY_FIX", "1")
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "w4-remote-admin-token-0123456789abcdef")
    headers = {"Host": "app.example.com"}
    if method == "GET":
        resp = client.get(path, headers=headers)
    else:
        resp = client.open(path, method=method, json=body, headers=headers)
    assert resp.status_code == 403, (
        method,
        path,
        resp.status_code,
        resp.get_data(as_text=True)[:300],
    )
    payload = resp.get_json(silent=True)
    if isinstance(payload, dict):
        assert payload.get("ok") is False
        if mentions_admin_token:
            reason = str(payload.get("details", {}).get("reason", ""))
            assert "admin token" in reason


def test_remote_mode_matrix_covers_every_api_route() -> None:
    """The auth matrix must include every registered API rule (except the public CSP sink)."""
    from app import app

    public_rules = {"/api/csp-report"}
    api_rules = {
        rule.rule
        for rule in app.url_map.iter_rules()
        if (rule.rule.startswith("/api/") or rule.rule == "/stocks/stream")
        and rule.rule not in public_rules
    }
    covered = {path.split("?", 1)[0] for _, path, _, _ in REMOTE_API_CALLS}
    missing = sorted(api_rules - covered)
    assert not missing, f"API routes missing from the remote-auth matrix: {missing}"


def test_remote_mode_admin_token_unlocks_read_endpoints(client, monkeypatch) -> None:
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_PROXY_FIX", "1")
    token = "w4-remote-admin-token-0123456789abcdef"
    monkeypatch.setenv("MNS_ADMIN_TOKEN", token)
    headers = {"Host": "app.example.com", "X-MNS-Admin-Token": token}
    resp = client.get("/api/health", headers=headers)
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


VALIDATION_CASES = [
    (
        "POST",
        "/api/chat",
        {"symbol": "AAPL", "request_token": "w4-validation-token-123456"},
    ),
    (
        "POST",
        "/api/analyze-v2",
        {"symbol": "AAPL", "request_token": "w4-validation-token-123456", "chart_data": ["bad"]},
    ),
    (
        "POST",
        "/api/ai-technical-lines",
        {"symbol": "AAPL", "period": "bogus"},
    ),
    (
        "POST",
        "/api/ai-portfolio/copy-to-my",
        {
            "items": [
                {"symbol": "AAPL", "market": "us", "weight_pct": 50, "target_price": 100},
                {"symbol": "AAPL", "market": "us", "weight_pct": 50, "target_price": 100},
            ]
        },
    ),
    (
        "POST",
        "/api/stocks/portfolio",
        {"symbol": "AAPL", "market": "us", "shares": "NaN", "avg_price": 10},
    ),
    ("GET", "/api/stock-history?symbol=AAPL&interval=bogus", None),
    ("GET", "/api/screener?market=mars", None),
    ("GET", "/api/stock-details", None),
]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [pytest.param(m, p, b, id=f"{m} {p}") for m, p, b in VALIDATION_CASES],
)
def test_validation_errors_use_unified_envelope(
    client, method: str, path: str, body: dict | None
) -> None:
    headers = {**PREVIEW_AUTH, **LOCAL_ORIGIN}
    with ExitStack() as stack:
        if path in ("/api/chat", "/api/analyze-v2"):
            stack.enter_context(
                patch("routes.api_analysis.extract_api_key", return_value="preview-test-key")
            )
        if path == "/api/ai-technical-lines":
            stack.enter_context(
                patch("routes.api_analysis.extract_api_key", return_value="preview-test-key")
            )
            stack.enter_context(
                patch("routes.api_analysis.is_medium_or_large_model", return_value=True)
            )
        if method == "GET":
            resp = client.get(path, headers=headers)
        else:
            resp = client.post(path, json=body, headers=headers)
    assert resp.status_code == 400, (path, resp.status_code, resp.get_data(as_text=True)[:300])
    payload = resp.get_json()
    assert set(payload) >= {
        "ok",
        "error",
        "error_flag",
        "code",
        "error_code",
        "message",
        "details",
    }
    assert payload["ok"] is False and payload["error_flag"] is True
    assert isinstance(payload["error_code"], int)
    assert isinstance(payload["details"], dict)


def test_copy_to_my_duplicate_reports_specific_duplicate_item(client) -> None:
    body = {
        "items": [
            {"symbol": "AAPL", "market": "us", "weight_pct": 50, "target_price": 100},
            {"symbol": "aapl", "market": "us", "weight_pct": 50, "target_price": 100},
        ]
    }
    resp = client.post(
        "/api/ai-portfolio/copy-to-my", json=body, headers={**PREVIEW_AUTH, **LOCAL_ORIGIN}
    )
    assert resp.status_code == 400
    payload = resp.get_json()
    assert "重複" in payload["details"]["reason"]
    assert "items[1]" in payload["details"]["reason"]


def test_stock_history_invalid_interval_lists_allowed_values(client) -> None:
    resp = client.get("/api/stock-history?symbol=AAPL&interval=bogus", headers=PREVIEW_AUTH)
    assert resp.status_code == 400
    payload = resp.get_json()
    allowed = payload["details"].get("allowed")
    assert isinstance(allowed, list) and "1d" in allowed
