"""Regression tests for Unit 2 fixes (2026-12-27 full review)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import bg.sync.control as sync_control
import bg.sync.process as sync_process
import bg.sync.state as sync_state
import trend_sources
from app_state import app_state
from services import embeddings_service, news_formatter, openai_service


def test_execution_state_rotate_sync_refresh_executor_replaces_pool() -> None:
    """rotate_sync_refresh_executor() swaps in a fresh working executor."""
    old_ex = app_state.execution.sync_refresh_executor
    try:
        new_ex = app_state.execution.rotate_sync_refresh_executor()
        assert new_ex is not old_ex
        assert app_state.execution.sync_refresh_executor is new_ex
        assert new_ex.submit(lambda: 42).result(timeout=2) == 42
    finally:
        app_state.execution.sync_refresh_executor = old_ex


def test_stale_queued_sync_rotates_executor_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """If sync_scheduled stays True while not syncing past stale timeout, rotate and recover."""
    orig_sched = app_state.market.sync_scheduled
    orig_sched_at = app_state.market._sync_scheduled_at
    orig_syncing = app_state.market.is_syncing
    orig_pending = app_state.market.sync_pending
    orig_exec = app_state.execution.sync_refresh_executor
    ran = threading.Event()
    rotated = {"count": 0}

    def fake_rotate():
        rotated["count"] += 1
        return orig_exec

    monkeypatch.setattr(app_state.execution, "rotate_sync_refresh_executor", fake_rotate)
    monkeypatch.setattr(sync_control, "_get_app_bg_attr", lambda _k, d=None: d)
    monkeypatch.setattr(sync_control, "SYNC_STALE_TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(sync_control, "_run_scheduled_sync_job", lambda: ran.set())
    monkeypatch.setattr(sync_state, "_is_wedged_sync_lock", lambda _l: False)

    try:
        with app_state.market.sync_schedule_lock, app_state.market.is_syncing_lock:
            app_state.market.is_syncing = False
            app_state.market.sync_scheduled = True
            app_state.market._sync_scheduled_at = time.monotonic() - 10.0
            app_state.market.sync_pending = False

        ok = sync_control.schedule_sync_all_stocks_now(
            facade_globals={
                "_recover_stale_sync_state_if_needed": lambda: False,
                "_run_scheduled_sync_job": lambda: ran.set(),
            }
        )
        assert ok is True
        assert rotated["count"] == 1
        assert ran.wait(timeout=3.0)
    finally:
        with app_state.market.sync_schedule_lock, app_state.market.is_syncing_lock:
            app_state.market.sync_scheduled = orig_sched
            app_state.market._sync_scheduled_at = orig_sched_at
            app_state.market.is_syncing = orig_syncing
            app_state.market.sync_pending = orig_pending
        app_state.execution.sync_refresh_executor = orig_exec


def test_auto_remove_invalid_symbols_serializes_with_user_stocks_mutation_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_auto_remove_invalid_symbols must wait for user_stocks_mutation_lock before mutating/saving."""
    events: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    container = {"BADSYM": {"symbol": "BADSYM", "name": "Bad"}}
    monkeypatch.setattr(app_state.market, "is_yf_rate_limited", lambda: False)
    monkeypatch.setattr(app_state.market, "get_symbols_to_remove", lambda _t: ["BADSYM"])
    monkeypatch.setattr(
        app_state.market,
        "invalid_symbol_streak",
        {"BADSYM": app_state.market.INVALID_SYMBOL_REMOVAL_THRESHOLD},
    )
    monkeypatch.setattr(
        sync_process,
        "_get_stock_container",
        lambda m: container if m == "us" else {},
    )
    monkeypatch.setattr(
        sync_process,
        "_get_app_bg_attr",
        lambda name, default=None: (
            (lambda: events.append("bg_save"))
            if name == "save_user_stocks"
            else (
                (lambda m: container if m == "us" else {})
                if name == "_get_stock_container"
                else default
            )
        ),
    )
    monkeypatch.setattr(sync_process, "invalidate_stock_caches", lambda _s: None)
    monkeypatch.setattr(sync_process, "remove_stock_from_caches", lambda _s, _m: None)
    monkeypatch.setattr(sync_process, "announce_real_market_state", lambda: None)
    monkeypatch.setattr(
        sync_process,
        "_shim",
        lambda: SimpleNamespace(schedule_sync_all_stocks_now=lambda: False),
    )

    def holder() -> None:
        with app_state.market.user_stocks_mutation_lock:
            entered.set()
            release.wait(timeout=3.0)
            events.append("route_done")

    t_holder = threading.Thread(target=holder)
    t_holder.start()
    assert entered.wait(timeout=2.0)

    t_bg = threading.Thread(
        target=sync_process._auto_remove_invalid_symbols,
        args=(
            [("BADSYM", "Bad", "us"), ("OKSYM", "Ok", "us")],
            [None, {"symbol": "OKSYM", "price": 100.0}],
        ),
    )
    t_bg.start()
    time.sleep(0.1)
    assert "bg_save" not in events
    release.set()
    t_holder.join(timeout=3.0)
    t_bg.join(timeout=3.0)
    assert events == ["route_done", "bg_save"]


def test_openai_extract_json_rejects_overflow_float_and_preserves_comma_in_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_extract_and_parse_openai_json rejects 1e999 and avoids corrupting quoted ', }'."""
    overflow_parsed, _raw = openai_service._extract_and_parse_openai_json(
        '{"v": 1e999}', pydantic_cls=None
    )
    assert overflow_parsed is None or "v" not in overflow_parsed

    monkeypatch.setattr(openai_service, "extract_json_payload", lambda _s: '{"v": 1e999}')
    direct_overflow, _raw_direct = openai_service._extract_and_parse_openai_json(
        '{"v": 1e999}', pydantic_cls=None
    )
    assert direct_overflow is None

    monkeypatch.undo()
    string_parsed, _raw2 = openai_service._extract_and_parse_openai_json(
        '{"summary": "増加, } ただし慎重", "x": 1,}', pydantic_cls=None
    )
    assert string_parsed == {"summary": "増加, } ただし慎重", "x": 1}


def test_openai_4xx_fallback_does_not_ping_pong_token_keys() -> None:
    """When both max_tokens and max_completion_tokens are rejected, drop instead of looping."""
    payload = {"model": "test", "max_tokens": 128}
    tried: set[str] = set()

    assert openai_service._apply_openai_4xx_payload_fallback(
        payload,
        "Unsupported parameter: max_tokens",
        model="test",
        status_code=400,
        tried_token_keys=tried,
    )
    assert "max_completion_tokens" in payload and "max_tokens" not in payload

    assert openai_service._apply_openai_4xx_payload_fallback(
        payload,
        "Unsupported parameter: max_completion_tokens",
        model="test",
        status_code=400,
        tried_token_keys=tried,
    )
    assert "max_tokens" not in payload and "max_completion_tokens" not in payload

    assert not openai_service._apply_openai_4xx_payload_fallback(
        payload,
        "Unsupported parameter: max_tokens",
        model="test",
        status_code=400,
        tried_token_keys=tried,
    )


def test_trend_validate_public_url_blocks_multicast_and_nat64() -> None:
    """_validate_public_http_url delegates to _is_non_global_ip and blocks multicast/NAT64."""
    with pytest.raises(ValueError):
        trend_sources._validate_public_http_url("http://224.0.0.1/", check_dns=False)
    with pytest.raises(ValueError):
        trend_sources._validate_public_http_url("http://[64:ff9b::169.254.169.254]/", check_dns=False)


def test_trend_pooled_httpx_client_reused_and_cleaned() -> None:
    """Thread-local pinned httpx client is reused across calls and closed on cleanup."""
    trend_sources._cleanup_trend_session()
    c1 = trend_sources._get_pooled_pinned_httpx_client()
    c2 = trend_sources._get_pooled_pinned_httpx_client()
    assert c1 is c2
    trend_sources._cleanup_trend_session()
    assert c1.is_closed


def test_news_formatter_flatten_handles_deeply_nested_json() -> None:
    """_flatten catches RecursionError on deeply nested JSON payloads."""
    payload = "[" * 5000 + "]" * 5000
    out = news_formatter._flatten(payload)
    assert isinstance(out, str)


def test_embeddings_mistral_circuit_check_short_circuits_when_open() -> None:
    """Skipped embeddings call must not call is_circuit_open() when status is OPEN."""
    with (
        patch.object(app_state.market, "get_circuit_state", return_value={"status": "OPEN"}),
        patch.object(app_state.market, "is_circuit_open") as mock_open,
    ):
        res = embeddings_service.get_mistral_embeddings_batch(["hello"], api_key="test-key-123456")
    assert res == [None]
    mock_open.assert_not_called()
