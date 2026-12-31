"""Regression tests for Unit 3 service-layer fixes (2026-12-31)."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from app_state import app_state
from services.search import langsearch


def test_langsearch_app_level_error_code_propagates_to_http_error_status() -> None:
    """HTTP 200 with JSON {"code": 429/503/401} must expose that status on HTTPError.response."""
    for app_code in (401, 403, 429, 500, 503):
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.ok = True
        fake_resp.headers = {"Content-Type": "application/json"}
        fake_resp.content = f'{{"code": {app_code}, "msg": "upstream err"}}'.encode()
        fake_resp.text = fake_resp.content.decode("utf-8")
        fake_resp.json.return_value = {"code": app_code, "msg": "upstream err"}

        with patch.object(langsearch.curl_requests, "post", return_value=fake_resp):
            with pytest.raises(requests.HTTPError) as exc_info:
                langsearch._request_json_post(
                    "https://api.langsearch.com/v1/web-search",
                    headers={},
                    payload={"query": "AAPL"},
                    timeout=(1.0, 2.0),
                )

        assert exc_info.value.response is not None
        assert exc_info.value.response.status_code == app_code
        if app_code in (429, 503):
            assert langsearch._langsearch_request_retryable(exc_info.value) is True
        else:
            assert langsearch._langsearch_request_retryable(exc_info.value) is False


def test_langsearch_acquire_slot_wakes_immediately_on_shutdown() -> None:
    """_langsearch_acquire_slot must interrupt its wait immediately when shutdown_event is set."""
    orig_next = app_state.ai.langsearch_next_allowed_ts
    app_state.execution.shutdown_event.clear()
    try:
        app_state.ai.langsearch_next_allowed_ts = time.time() + 10.0

        def trigger_shutdown() -> None:
            time.sleep(0.05)
            app_state.execution.shutdown_event.set()

        t = threading.Thread(target=trigger_shutdown, daemon=True)
        start = time.monotonic()
        t.start()
        with pytest.raises(langsearch._LangSearchDeadlineExceeded):
            langsearch._langsearch_acquire_slot()
        elapsed = time.monotonic() - start
        t.join(timeout=1.0)
        assert elapsed < 2.0, f"Slot wait did not wake on shutdown (elapsed={elapsed:.2f}s)"
    finally:
        app_state.execution.shutdown_event.clear()
        app_state.ai.langsearch_next_allowed_ts = orig_next
