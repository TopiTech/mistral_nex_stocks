"""w14 (2027-01-01) — API-layer regressions.

Covers two backend API boundary defects fixed in this pass:

* AI endpoints return per-request output or saved holdings but had no
  `Cache-Control: no-store` directive, so a browser or intermediate proxy could
  retain credential-scoped data. The shared `utils.security_guards` hook is now
  wired on the `api_analysis` and `ai_portfolio` blueprints only for the
  sensitive paths.
* The TradingView WebSocket client logged upstream-controlled symbols and
  exception text verbatim at WARNING/INFO, allowing a crafted frame or callback
  error to inject extra log lines. Both paths now pass through
  `_safe_upstream_log_text`.
"""

from __future__ import annotations

import json
import logging
import types
from unittest.mock import patch

import pytest

from app import app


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


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", "/api/ai-portfolio", {}),
        ("POST", "/api/ai-portfolio/generate", {"json": {}}),
        ("POST", "/api/ai-portfolio/rebalance", {"json": {}}),
        ("POST", "/api/ai-portfolio/save", {"json": {}}),
        ("POST", "/api/chat", {"json": {}}),
        ("POST", "/api/news", {"json": {}}),
        ("POST", "/api/analyze-v2", {"json": {}}),
        ("POST", "/api/ai-technical-lines", {"json": {}}),
        ("POST", "/api/analyze-chart-image", {"json": {}}),
    ],
)
def test_sensitive_ai_endpoints_send_no_store_cache_headers(client, method, path, kwargs):
    with patch("routes.stocks.ai_portfolio.load_saved_ai_portfolios", return_value=[]):
        resp = client.open(path, method=method, **kwargs)
        # The hook is added on the blueprint after_request chain, independent of
        # whether the handler itself succeeds or rejects the request.
        assert resp.status_code < 500
    cache_control = resp.headers.get("Cache-Control", "")
    assert "no-store" in cache_control.lower()
    assert "no-cache" in cache_control.lower()
    assert resp.headers.get("Pragma") == "no-cache"


def test_no_store_hook_registration_is_idempotent_on_ai_blueprints():
    from routes.api_analysis import api_analysis_bp
    from routes.stocks.ai_portfolio import ai_portfolio_bp
    from utils.security_guards import no_store_after_request, register_no_store_hook

    for blueprint in (api_analysis_bp, ai_portfolio_bp):
        registered = blueprint.after_request_funcs[None]
        assert registered.count(no_store_after_request) == 1
        assert register_no_store_hook(blueprint) is False
        assert registered.count(no_store_after_request) == 1


def _qsd_frame(symbol: str) -> str:
    body = json.dumps(
        {
            "m": "qsd",
            "p": [
                "qs_test",
                {"n": symbol, "v": {"lp": 101.5, "ch": 1.0, "chp": 1.0, "volume": 10}},
            ],
        }
    )
    return f"~m~{len(body)}~m~{body}"


def test_tv_ws_callback_error_log_sanitizes_upstream_symbol_and_exception(caplog):
    from services.realtime.tv_client import TradingViewWSClient

    def _boom(_payload):
        raise RuntimeError("callback exploded\nFORGED CALLBACK LINE")

    ws_client = TradingViewWSClient(on_update_callback=_boom)
    with caplog.at_level(logging.WARNING, logger="services.realtime.tv_client"):
        ws_client._on_message(None, _qsd_frame("NASDAQ:AAPL\nFORGED SYMBOL LINE"))

    records = [r for r in caplog.records if r.name == "services.realtime.tv_client"]
    messages = [r.getMessage() for r in records]
    assert messages
    assert all("\n" not in message for message in messages)
    assert any("FORGED SYMBOL LINE" in message for message in messages)
    assert any("FORGED CALLBACK LINE" in message for message in messages)


def test_tv_ws_run_loop_exception_log_is_sanitized(monkeypatch, caplog):
    from services import realtime_engine as facade
    from services.realtime.tv_client import TradingViewWSClient

    ws_client = TradingViewWSClient()
    ws_client.running = True
    ws_client._worker_epoch = 0

    class _BoomWebSocketApp:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("connect failed\nFORGED WS EXCEPTION LINE")

    monkeypatch.setattr(
        facade,
        "websocket",
        types.SimpleNamespace(WebSocketApp=_BoomWebSocketApp),
        raising=False,
    )
    monkeypatch.setattr(
        facade,
        "_interruptible_sleep",
        lambda *args, **kwargs: setattr(ws_client, "running", False),
        raising=False,
    )

    with caplog.at_level(logging.INFO, logger="services.realtime.tv_client"):
        ws_client._run_ws(0)

    messages = [r.getMessage() for r in caplog.records if r.name == "services.realtime.tv_client"]
    exception_lines = [m for m in messages if "TradingView WS Exception" in m]
    assert exception_lines
    assert all("\n" not in message for message in messages)
    assert any("FORGED WS EXCEPTION LINE" in line for line in exception_lines)
