"""Regression tests for Unit 4 (Routes, Route Helpers & Schemas / API Boundary)."""

from __future__ import annotations

import threading

import pytest

import app as app_mod
import route_helpers
from app_state import app_state
from routes.stocks import quotes as quotes_route


def test_api1_skip_bootstrap_returns_503_when_not_explicit_test_mode(
    monkeypatch: pytest.MonkeyPatch,
):
    """API-1: MNS_SKIP_BOOTSTRAP=1 without TESTING/MNS_TESTING triggers bootstrap_skipped fast path."""
    monkeypatch.setenv("MNS_SKIP_BOOTSTRAP", "1")
    monkeypatch.delenv("TESTING", raising=False)
    monkeypatch.delenv("MNS_TESTING", raising=False)

    flask_app = app_mod.app
    saved_testing = flask_app.config.get("TESTING")
    saved_bootstrap = app_state.bootstrap_ready.is_set()
    try:
        flask_app.config["TESTING"] = False
        app_state.bootstrap_ready.clear()
        with flask_app.test_client() as client:
            resp_stocks = client.get("/api/stocks")
            assert resp_stocks.status_code == 503
            body_stocks = resp_stocks.get_json()
            assert body_stocks["bootstrap_skipped"] is True

            resp_idx = client.get("/api/indices")
            assert resp_idx.status_code == 200
            assert resp_idx.get_json()["fetching"] is True
    finally:
        flask_app.config["TESTING"] = saved_testing
        if saved_bootstrap:
            app_state.bootstrap_ready.set()
        else:
            app_state.bootstrap_ready.clear()

    # Verify helper distinguishes MNS_SKIP_BOOTSTRAP from TESTING
    assert quotes_route._stocks_is_testing() is bool(saved_testing)


def test_api4_user_stocks_mutation_lock_serializes_concurrent_mutations():
    """API-4: MarketDataState provides user_stocks_mutation_lock (RLock) for serializing mutations."""
    assert hasattr(app_state.market, "user_stocks_mutation_lock")
    lock = app_state.market.user_stocks_mutation_lock
    acquired = []
    ready = threading.Event()
    release = threading.Event()

    def holder():
        with lock:
            ready.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=holder)
    t.start()
    ready.wait(timeout=2.0)
    got = lock.acquire(blocking=False)
    acquired.append(got)
    if got:
        lock.release()
    release.set()
    t.join(timeout=2.0)

    assert acquired == [False]


def test_api5_safe_provider_error_details_preserves_wrapped_metadata():
    """API-5: Wrapped provider_error details from api_analyze_v2 survive safe_provider_error_details."""
    wrapped = {
        "provider_error": {
            "status_code": 429,
            "code": "rate_limit_exceeded",
            "type": "rate_limit",
            "provider": "mistral",
        },
        "retry_after": 15.0,
    }
    safe = route_helpers.safe_provider_error_details(wrapped)
    assert safe["retry_after"] == 15.0
    assert safe["provider_error"]["status_code"] == 429
    assert safe["provider_error"]["code"] == "rate_limit_exceeded"
