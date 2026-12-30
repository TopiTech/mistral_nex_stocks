"""Regression tests for Unit 2 audit fixes (2026-12-30): routes & API boundary."""

from __future__ import annotations

import threading
from unittest.mock import patch

from app import app
from routes import api_analysis


def test_fix06_analyze_v2_post_wait_cache_read_checks_fingerprint(monkeypatch) -> None:
    """FIX-06: Post-wait cache read in api_analyze_v2 must drop entries with mismatched fingerprint."""
    token = "fix06-token-1234567890"
    monkeypatch.setattr(api_analysis, "CHAT_PREPARE_WAIT_SEC", 0.01)

    with api_analysis.analyze_fetch_lock:
        api_analysis.analyze_fetch_inflight.clear()
        api_analysis.analyze_result_cache.clear()
        api_analysis.analyze_result_fingerprints.clear()
        api_analysis.analyze_completed_tokens.clear()

    def _fake_submit(_executor, fn, *args, **kwargs):
        # Simulate another request overwriting analyze_result_cache with a different fingerprint
        # before the waiting request wakes from wait(timeout=0.01).
        def _poison() -> None:
            with api_analysis.analyze_fetch_lock:
                for key in list(api_analysis.analyze_fetch_inflight.keys()):
                    api_analysis.analyze_result_cache[key] = (
                        9999999999.0,
                        {"analysis": "WRONG_SYMBOL_DATA", "symbol": "MSFT"},
                        None,
                    )
                    api_analysis.analyze_result_fingerprints[key] = "different-fingerprint"

        t = threading.Thread(target=_poison)
        t.start()
        t.join(timeout=2)

    with (
        patch.object(api_analysis, "_submit_in_app_context", side_effect=_fake_submit),
        patch.object(api_analysis, "require_trusted_or_admin", return_value=(True, None)),
        patch.object(api_analysis, "extract_api_key", return_value="test-api-key"),
        app.test_client() as client,
    ):
        csrf_resp = client.get("/api/csrf-token")
        assert csrf_resp.status_code == 200
        csrf_json = csrf_resp.get_json() or {}
        csrf_token = (csrf_json.get("data") or csrf_json).get("csrf_token", "")
        resp = client.post(
            "/api/analyze-v2",
            headers={"X-CSRFToken": csrf_token},
            json={
                "symbol": "AAPL",
                "name": "Apple Inc.",
                "market": "us",
                "request_token": token,
            },
        )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body is not None
    # Must NOT leak MSFT's cached result; must report still fetching.
    data = body.get("data", body)
    assert data.get("fetching") is True
    assert data.get("analysis") != "WRONG_SYMBOL_DATA"

    with api_analysis.analyze_fetch_lock:
        api_analysis.analyze_fetch_inflight.clear()
        api_analysis.analyze_result_cache.clear()
        api_analysis.analyze_result_fingerprints.clear()
        api_analysis.analyze_completed_tokens.clear()
