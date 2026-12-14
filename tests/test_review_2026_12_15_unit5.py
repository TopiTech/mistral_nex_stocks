"""Regression tests for 2026-12-15 comprehensive code review — Unit 5."""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from pydantic import ValidationError

if TYPE_CHECKING:
    from flask.testing import FlaskClient


def test_g3_01_invalidate_all_ai_portfolio_caches_marks_non_inflight_tokens(
    client: FlaskClient,
) -> None:
    """G3-01: invalidate_all_ai_portfolio_caches marks non-inflight undelivered tokens delivered while keeping active /generate polling intact."""
    import routes.stocks.ai_portfolio as aip

    with aip.ai_portfolio_fetch_lock:
        aip.ai_portfolio_result_cache.clear()
        aip.ai_portfolio_token_records.clear()
        aip.ai_portfolio_result_provider_sigs.clear()
        aip.ai_portfolio_fetch_inflight.clear()
        aip.ai_portfolio_token_records["stale-tok"] = (("generate", "anon", "tech"), False)
        aip.ai_portfolio_token_records["active-tok"] = (("generate", "anon", "bio"), False)
        aip.ai_portfolio_fetch_inflight["generate:anon:bio"] = {"done": False}

    aip.invalidate_all_ai_portfolio_caches()
    with aip.ai_portfolio_fetch_lock:
        assert aip.ai_portfolio_token_records["stale-tok"][1] is True
        assert aip.ai_portfolio_token_records["active-tok"][1] is False
        aip.ai_portfolio_fetch_inflight.clear()

    # Pinned contract: /generate keeps delivered=False so repeated polling never triggers 429
    with (
        patch("routes.stocks.ai_portfolio.require_trusted_or_admin", return_value=(True, "")),
        patch(
            "routes.stocks.ai_portfolio.generate_ai_portfolio_by_theme",
            return_value={"theme": "tech", "items": [{"symbol": "AAPL", "weight": 100}]},
        ),
    ):
        resp = client.post(
            "/api/ai-portfolio/generate",
            json={"theme": "tech", "request_token": "tok_g3_01_poll_12345"},
        )
        assert resp.status_code == 200
        assert aip.ai_portfolio_token_records["tok_g3_01_poll_12345"][1] is False


def test_g3_03_is_authorized_page_request_rejects_short_remote_admin_token(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G3-03: Remote mode with MNS_ADMIN_TOKEN < 32 chars must fail closed in _is_authorized_page_request."""
    from routes.pages import _is_authorized_page_request

    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "short-token")
    with client.application.test_request_context(
        "/", headers={"X-MNS-Admin-Token": "short-token"}
    ):
        assert _is_authorized_page_request() is False

    long_token = "a" * 32
    monkeypatch.setenv("MNS_ADMIN_TOKEN", long_token)
    with client.application.test_request_context(
        "/", headers={"X-MNS-Admin-Token": long_token}
    ):
        assert _is_authorized_page_request() is True


def test_g3_04_sse_reconnect_with_empty_replay_preserves_client_last_seq(
    client: FlaskClient,
) -> None:
    """G3-04: Reconnecting with Last-Event-ID=N and empty replay keeps client_last_seq >= N."""
    import routes.stocks.stream as stream_mod

    stream_mod.sse_event_log.clear()
    with stream_mod._sse_frame_dedup_lock:
        stream_mod._mode2_frame_log_seqs.clear()
        stream_mod._initial_snapshot_log_seqs.clear()

    # Emit older seq1 (cached deduped frame) and newer seq2 (client's Last-Event-ID)
    old_frame = f"data: {json.dumps({'type': 'realtime_update', 'us': []})}\n\n"
    seq_old = stream_mod._emit_deduped_mode2_frame("realtime_update", old_frame)
    seq_latest = stream_mod.sse_event_log.emit(2, "frame", "data: {}\n\n")
    assert seq_latest > seq_old

    wait_calls = {"n": 0}

    def stop_after_one_cycle(_cid: str, timeout: float = 0.5) -> bool:
        wait_calls["n"] += 1
        return wait_calls["n"] == 1

    fake_engine = SimpleNamespace(
        client_context=lambda: contextlib.nullcontext("rt-test-client"),
        wait_for_updates=stop_after_one_cycle,
        get_market_deltas=lambda _cid: {
            "us": [{"symbol": "AAPL", "price": 200.0}],
            "jp": [],
            "idx": [],
        },
        get_pts_deltas=lambda _cid: {},
    )

    class ShutdownAfterFirstDelta:
        def __init__(self) -> None:
            self.calls = 0

        def is_set(self) -> bool:
            self.calls += 1
            return self.calls > 3

        def wait(self, _timeout: float = 0.0) -> bool:
            return True

    with (
        patch("routes.stocks.stream.realtime_market_engine", fake_engine),
        patch.object(
            stream_mod.app_state.execution, "shutdown_event", ShutdownAfterFirstDelta()
        ),
    ):
        resp = client.get(
            "/api/stocks/stream?mode=2",
            headers={"Last-Event-ID": str(seq_latest)},
        )
        try:
            first_chunk = next(iter(resp.response))
            body = first_chunk.decode("utf-8") if isinstance(first_chunk, bytes) else str(first_chunk)
        finally:
            resp.close()

    # First emitted event id must strictly exceed seq_latest (never regress to seq_old)
    id_lines = [line for line in body.splitlines() if line.startswith("id: ")]
    assert id_lines, f"Expected emitted SSE id frame, got: {body!r}"
    emitted_id = int(id_lines[0].split(": ", 1)[1])
    assert emitted_id > seq_latest


def test_g3_05_analyze_v2_oversized_invalid_symbol_reports_symbol_bad_shape() -> None:
    """G3-05: Oversized invalid symbol without name raises symbol_bad_shape, not name_too_long."""
    from constants import MAX_STOCK_NAME_LENGTH
    from schemas.analysis import AIAnalyzeV2Request

    oversized_bad_symbol = "BAD$SYMBOL!" * 20
    with pytest.raises(ValidationError) as exc_info:
        AIAnalyzeV2Request.model_validate(
            {"symbol": oversized_bad_symbol, "market": "us", "request_token": "tok_g3_05_valid_1234"}
        )
    assert "symbol_bad_shape" in str(exc_info.value)

    with pytest.raises(ValidationError) as exc_name:
        AIAnalyzeV2Request.model_validate(
            {
                "symbol": "AAPL",
                "market": "us",
                "name": "x" * (MAX_STOCK_NAME_LENGTH + 1),
                "request_token": "tok_g3_05_valid_1234",
            }
        )
    assert "name_too_long" in str(exc_name.value)
