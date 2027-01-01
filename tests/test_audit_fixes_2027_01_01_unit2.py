"""Regression tests for Unit 2 (caching wakeup, SSE session mutation, formatting, validators, sync)."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime

from flask import Flask, request, session

from app_state import app_state
from utils.caching import (
    CACHE_FETCHING,
    clear_cache_key,
    clear_cache_key_in_bucket,
    clear_cache_prefix,
    get_cached,
)
from utils.formatting import _parse_datetime_to_utc
from utils.networking import consume_sse_ticket, create_sse_ticket
from utils.validators import safe_parse_analysis_result


def test_clear_cache_key_wakes_waiters_immediately() -> None:
    """Invalidating an inflight key must wake waiting threads without waiting for the 10s timeout."""
    fetch_started = threading.Event()
    release_fetch = threading.Event()
    waiter_result: list[object] = []
    waiter_elapsed: list[float] = []

    def slow_fetch() -> dict[str, int]:
        fetch_started.set()
        release_fetch.wait(timeout=5.0)
        return {"ok": 1}

    key = "audit_unit2_wakeup_key"
    t_owner = threading.Thread(target=lambda: get_cached(key, slow_fetch, 60))
    t_owner.start()
    assert fetch_started.wait(timeout=2.0)

    def run_waiter() -> None:
        t0 = time.monotonic()
        res = get_cached(key, slow_fetch, 60)
        waiter_elapsed.append(time.monotonic() - t0)
        waiter_result.append(res)

    t_waiter = threading.Thread(target=run_waiter)
    t_waiter.start()
    time.sleep(0.05)

    clear_cache_key(key)
    t_waiter.join(timeout=2.0)
    release_fetch.set()
    t_owner.join(timeout=2.0)

    assert not t_waiter.is_alive()
    assert waiter_result == [CACHE_FETCHING]
    assert waiter_elapsed and waiter_elapsed[0] < 1.5


def test_clear_cache_prefix_and_bucket_wake_waiters() -> None:
    """clear_cache_prefix and clear_cache_key_in_bucket must also wake waiting threads promptly."""
    for mode in ("prefix", "bucket"):
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        waiter_done = threading.Event()

        def slow_fetch(
            started: threading.Event = fetch_started,
            release: threading.Event = release_fetch,
        ) -> str:
            started.set()
            release.wait(timeout=5.0)
            return "v"

        key = f"audit_unit2_{mode}_wakeup"
        t_owner = threading.Thread(
            target=get_cached,
            args=(key, slow_fetch, 60),
        )
        t_owner.start()
        assert fetch_started.wait(timeout=2.0)

        def run_waiter(
            target_key: str = key,
            fetcher=slow_fetch,
            done_evt: threading.Event = waiter_done,
        ) -> None:
            get_cached(target_key, fetcher, 60)
            done_evt.set()

        t_waiter = threading.Thread(target=run_waiter)
        t_waiter.start()
        time.sleep(0.05)

        if mode == "prefix":
            clear_cache_prefix("audit_unit2_prefix_")
        else:
            clear_cache_key_in_bucket(key, 60)

        assert waiter_done.wait(timeout=2.0)
        release_fetch.set()
        t_owner.join(timeout=2.0)
        t_waiter.join(timeout=2.0)


def test_consume_sse_ticket_does_not_mutate_empty_session() -> None:
    """Unauthenticated GET with a ticket must not create session['_sse_sid'] on failure."""
    app = Flask(__name__)
    app.secret_key = "test-secret-key-unit2"

    with app.test_request_context("/api/stocks/stream/ticket", method="POST"):
        ticket = create_sse_ticket(request)
        assert "_sse_sid" in session

    # Fresh request with empty session (no cookie): consume must fail without mutating session.
    with app.test_request_context(f"/api/stocks/stream?sse_ticket={ticket}", method="GET"):
        assert "_sse_sid" not in session
        assert consume_sse_ticket(request, ticket) is False
        assert "_sse_sid" not in session
        assert session.modified is False


def test_parse_datetime_to_utc_supports_16_digit_microseconds() -> None:
    """16-digit microsecond epoch timestamps must parse cleanly to UTC."""
    expected = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    us_ts = str(int(expected.timestamp() * 1_000_000))
    assert len(us_ts) == 16
    assert _parse_datetime_to_utc(us_ts) == expected


def test_safe_parse_analysis_result_final_repair_uses_utf8_and_sanitizes_nan() -> None:
    """Final repair serialization must use ensure_ascii=False and sanitize NaN/Inf."""
    captured_payloads: list[str] = []

    def fake_repair(_api_key: str, raw_payload: str):
        captured_payloads.append(raw_payload)
        return (
            {
                "conclusion": "買い",
                "summary": "日本語の要約テスト",
                "confidence": 80,
                "bullish_factors": ["業績好調"],
                "bearish_factors": ["為替リスク"],
                "key_levels": {"support": 100.0, "resistance": 120.0},
            },
            None,
        )

    # Patch extract_json_from_text to return an invalid dict with Japanese text & NaN/Inf
    # so safe_parse_analysis_result reaches the final repair serialization path.
    from unittest.mock import patch

    bad_dict = {
        "summary": "日本語テスト",
        "confidence": float("nan"),
        "target_price": float("inf"),
    }
    bad_response = {"choices": [{"message": {"content": '{"summary": "日本語テスト"}'}}]}
    with patch("utils.validators.normalize_chat_parse_payload", return_value=bad_dict):
        safe_parse_analysis_result(bad_response, api_key="k", repair_func=fake_repair)
    assert len(captured_payloads) == 1
    payload = captured_payloads[0]
    assert "日本語テスト" in payload
    assert "NaN" not in payload
    assert "Infinity" not in payload
    json.loads(payload)


def test_update_indices_data_initializes_non_dict_current_indices_cache(monkeypatch) -> None:
    """_update_indices_data must recover when current_indices_cache is None."""
    from bg.sync import process as sync_process

    monkeypatch.setattr(app_state.market, "current_indices_cache", None)
    monkeypatch.setattr(app_state.market, "target_indices_cache", {})
    sync_process._update_indices_data(
        [
            {
                "symbol": "^GSPC",
                "price": 5000.0,
                "change": 10.0,
                "change_percent": 0.2,
                "market_state": "REGULAR",
            }
        ],
        [],
        [],
        sync_generation=0,
    )
    assert isinstance(app_state.market.current_indices_cache, dict)
    assert "SP500" in app_state.market.current_indices_cache
