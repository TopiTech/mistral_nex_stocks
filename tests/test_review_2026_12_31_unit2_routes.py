"""Regression tests for Unit 2 backend/API boundary fixes (2026-12-31).

Covers:
* Strict JSON at the Flask response boundary: non-finite floats from legacy
  caches or merged rows serialize as ``null``, never as non-standard
  ``NaN``/``Infinity`` literals the browser's JSON.parse rejects.
* News bundle publish ordering uses the producer's start stamp, so an older
  job that publishes while a newer job is running cannot block the newer
  bundle.
* Credential/model switches invalidate every provider-derived cache prefix
  (trending, warmup context, LLM bundle, research context), not only the
  latest-bundle entry.
* Chat schema validation errors on optional fields return a typed
  INVALID_INPUT envelope with the offending field, matching analyze-v2.
* Mode-2 periodic full snapshots carry a recorded SSE event id so reconnect
  replay skip already-folded deltas.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from unittest.mock import patch

import pytest

from app import app
from app_state import app_state
from error_codes import ErrorCode
from routes import api_analysis
from routes.stocks import stream as stream_mod
from utils.caching import _get_cached_value, _set_cached_value, clear_cache_key, peek_cached

PREVIEW_AUTH = {"Authorization": "Bearer mns-preview-mode-no-api-key", "Origin": "http://localhost:5000"}


def _reject_non_standard_constant(value: str) -> float:
    raise AssertionError(f"non-standard JSON constant in response: {value}")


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


def _sample_row(symbol: str) -> dict:
    return {
        "symbol": symbol,
        "name": "Probe Corp",
        "market": "us",
        "price": float("nan"),
        "change": float("inf"),
        "change_percent": -float("inf"),
        "volume": float("nan"),
        "market_cap": float("inf"),
        "pe_ratio": float("nan"),
        "sector": "Tech",
        "chart_data": [{"price": float("nan")}],
        "shares": float("nan"),
        "avg_price": float("inf"),
    }


def test_success_responses_serialize_non_finite_values_as_null(client) -> None:
    """Legacy cache rows with NaN/Inf must still produce strict JSON."""
    row = _sample_row("W4NAN")
    with app_state.cache.sse_data_lock:
        old_us = app_state.market.current_stocks_cache.get("us")
        old_target = app_state.market.target_stocks_cache.get("us")
        app_state.market.current_stocks_cache["us"] = [dict(row)]
        app_state.market.target_stocks_cache["us"] = [dict(row)]
    try:
        resp = client.get("/api/stocks", headers=PREVIEW_AUTH)
        assert resp.status_code == 200
        text = resp.get_data(as_text=True)
        body = json.loads(text, parse_constant=_reject_non_standard_constant)
        assert body["ok"] is True
        us_row = next(r for r in body["stocks"]["us"] if r.get("symbol") == "W4NAN")
        assert us_row["change"] is None
        assert us_row["change_percent"] is None
        assert us_row["chart_data"] == [{"price": None}]
        # Portfolio fields are stripped from the public response.
        assert "shares" not in us_row

        snap = client.post("/api/stocks/portfolio/snapshot", headers=PREVIEW_AUTH)
        assert snap.status_code == 200
        snap_body = json.loads(
            snap.get_data(as_text=True), parse_constant=_reject_non_standard_constant
        )
        snap_row = next(
            r for r in snap_body["stocks"]["us"] if r.get("symbol") == "W4NAN"
        )
        assert snap_row["change"] is None
        assert snap_row["chart_data"] == [{"price": None}]
    finally:
        with app_state.cache.sse_data_lock:
            if old_us is None:
                app_state.market.current_stocks_cache.pop("us", None)
            else:
                app_state.market.current_stocks_cache["us"] = old_us
            if old_target is None:
                app_state.market.target_stocks_cache.pop("us", None)
            else:
                app_state.market.target_stocks_cache["us"] = old_target


def test_indices_response_serializes_non_finite_values_as_null(client) -> None:
    with app_state.cache.sse_data_lock:
        old_indices = app_state.market.current_indices_cache
        app_state.market.current_indices_cache = {
            "N225": {"symbol": "^N225", "price": float("nan"), "percent": float("inf")}
        }
    try:
        resp = client.get("/api/indices", headers=PREVIEW_AUTH)
        assert resp.status_code == 200
        body = json.loads(
            resp.get_data(as_text=True), parse_constant=_reject_non_standard_constant
        )
        # /api/indices returns the resolved indices dict in the success envelope.
        assert body["ok"] is True
        assert "Infinity" not in resp.get_data(as_text=True)
    finally:
        with app_state.cache.sse_data_lock:
            app_state.market.current_indices_cache = old_indices


def test_newer_news_job_bundle_is_not_blocked_by_older_job_publishing_first() -> None:
    key = "news_bundle_latest_w4_ordering"
    keys = [key, f"{key}_ts", f"{key}_sig", f"{key}_started_at"]
    try:
        for cache_key in keys:
            clear_cache_key(cache_key)
        now = time.time()
        older_start = now - 20.0
        newer_start = now - 10.0
        # Older-started job publishes while the newer job is still running.
        assert api_analysis._publish_latest_news_bundle(
            key, {"v": "older"}, "sig-old", older_start
        ) is True
        # Newer job (started later, finishes later) must replace the bundle.
        assert api_analysis._publish_latest_news_bundle(
            key, {"v": "newer"}, "sig-new", newer_start
        ) is True
        assert _get_cached_value(key, duration=86400) == {"v": "newer"}
        assert _get_cached_value(f"{key}_sig", duration=86400) == "sig-new"
        # A straggler that started even earlier must not overwrite it.
        assert api_analysis._publish_latest_news_bundle(
            key, {"v": "straggler"}, "sig-old", older_start - 5.0
        ) is False
        assert _get_cached_value(key, duration=86400) == {"v": "newer"}
    finally:
        for cache_key in keys:
            clear_cache_key(cache_key)


def test_invalidate_news_caches_drops_inflight_news_holders() -> None:
    key = "news_ddgs_w4_inflight"
    holder = {
        "result": None,
        "error": None,
        "done": threading.Event(),
        "result_cache_keys": set(),
    }
    with api_analysis.news_fetch_lock:
        api_analysis.news_fetch_inflight[key] = holder
    try:
        api_analysis.invalidate_news_caches()
        with api_analysis.news_fetch_lock:
            assert key not in api_analysis.news_fetch_inflight
    finally:
        with api_analysis.news_fetch_lock:
            api_analysis.news_fetch_inflight.pop(key, None)


def test_invalidate_news_caches_clears_all_provider_derived_prefixes() -> None:
    derived = {
        "news_bundle_latest_w4_tavily": 86400,
        "news_bundle_llm_mistral_w4": 3600,
        "market_news_context_us_w4": 300,
        "market_trends_us_w4": 300,
        "trending_list_us_w4": 300,
        "research_context_AAPL_us_w4": 600,
    }
    unrelated = {"hist_W4_1mo": 300, "search_w4": 300}
    try:
        for key, duration in {**derived, **unrelated}.items():
            _set_cached_value(key, {"v": key}, duration=duration)
        api_analysis.invalidate_news_caches()
        for key, duration in derived.items():
            assert peek_cached(key, duration=duration) is None, key
        for key, duration in unrelated.items():
            assert peek_cached(key, duration=duration) == {"v": key}, key
    finally:
        for key in {**derived, **unrelated}:
            clear_cache_key(key)


@pytest.mark.parametrize(
    ("payload_patch", "expected_field"),
    [
        ({"market_cap": "abc"}, "market_cap"),
        ({"sector": "x" * 121}, "sector"),
        ({"conversation_scope": 5}, "conversation_scope"),
    ],
)
def test_chat_optional_field_validation_returns_typed_invalid_input(
    client, payload_patch: dict, expected_field: str
) -> None:
    body = {
        "symbol": "AAPL",
        "market": "us",
        "message": "hello",
        "request_token": "w4token_0123456789abcdef",
        **payload_patch,
    }
    resp = client.post("/api/chat", json=body, headers=PREVIEW_AUTH)
    assert resp.status_code == 400
    data = resp.get_json()
    assert data is not None
    assert data["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert data["details"].get("fields") == [expected_field]


def test_mode2_periodic_snapshot_frame_has_recorded_event_id(client, monkeypatch) -> None:
    """The periodic mode-2 full snapshot must advance Last-Event-ID."""
    sample = {
        "us": [
            {
                "symbol": "W4SSE",
                "name": "SSE Corp",
                "price": 100.0,
                "change": 1.0,
                "change_percent": 1.0,
            }
        ],
        "jp": [],
        "idx": [],
    }
    with app_state.cache.sse_data_lock:
        old_current = app_state.market.current_stocks_cache
        old_target = app_state.market.target_stocks_cache
        app_state.market.current_stocks_cache = json.loads(json.dumps(sample))
        app_state.market.target_stocks_cache = json.loads(json.dumps(sample))
    engine = stream_mod.realtime_market_engine
    snapshot = {"W4SSE": {"symbol": "W4SSE", "price": 101.0, "change": 1.0}}
    monkeypatch.setattr(stream_mod, "SSE_MODE2_FULL_SNAPSHOT_INTERVAL_SEC", 0)
    monkeypatch.setattr(engine, "client_context", lambda: nullcontext("w4-sse-client"))
    monkeypatch.setattr(engine, "get_market_deltas", lambda _cid: {})
    monkeypatch.setattr(engine, "get_pts_deltas", lambda _cid: {})
    monkeypatch.setattr(engine, "get_market_snapshot", lambda *_a, **_k: snapshot)
    monkeypatch.setattr(engine, "wait_for_updates", lambda *_a, **_k: None)
    response = None
    try:
        with patch(
            "routes.stocks.quotes._wait_for_initial_market_snapshot", return_value=True
        ):
            response = client.get("/api/stocks/stream?mode=2", headers=PREVIEW_AUTH)
            assert response.status_code == 200
            first = next(response.response).decode("utf-8")
            second = next(response.response).decode("utf-8")
        assert "initial_snapshot" in first
        assert "event: realtime_update" in second
        id_lines = [line for line in second.split("\n") if line.startswith("id: ")]
        assert id_lines, f"periodic snapshot lacks an SSE id: {second[:200]!r}"
        seq = int(id_lines[0].split(":", 1)[1].strip())
        assert stream_mod.sse_event_log.contains(seq, 2)
    finally:
        if response is not None:
            response.close()
        with app_state.cache.sse_data_lock:
            app_state.market.current_stocks_cache = old_current
            app_state.market.target_stocks_cache = old_target


def test_announce_watchlist_state_isolates_sse_failures(monkeypatch) -> None:
    """A failed SSE broadcast must not fail a persisted watchlist mutation."""
    import app_bg
    from routes.stocks import common as stock_common

    calls: list[str] = []

    def _boom(name: str):
        def _raise(*_args, **_kwargs):
            calls.append(name)
            raise RuntimeError(f"{name} failed")

        return _raise

    monkeypatch.setattr(app_bg, "_invalidate_sse_payload_cache", _boom("invalidate"))
    monkeypatch.setattr(app_bg, "announce_current_market_state", _boom("current"))
    monkeypatch.setattr(app_bg, "announce_real_market_state", _boom("real"))
    stock_common._announce_watchlist_state()
    assert calls == ["invalidate", "current", "real"]


def test_update_portfolio_persists_success_even_when_sse_announce_fails(client) -> None:
    """A post-persist SSE failure must not turn a saved holding into HTTP 500."""
    calls: list[str] = []

    def _boom(name: str):
        def _raise(*_args, **_kwargs):
            calls.append(name)
            raise RuntimeError(f"{name} failed")

        return _raise

    with (
        patch("routes.stocks.portfolio._invalidate_sse_payload_cache", _boom("invalidate")),
        patch("routes.stocks.portfolio.announce_current_market_state", _boom("current")),
        patch("routes.stocks.portfolio.announce_real_market_state", _boom("real")),
        patch("routes.stocks.portfolio.schedule_sync_all_stocks_now"),
    ):
        resp = client.post(
            "/api/stocks/portfolio",
            json={"symbol": "AAPL", "market": "us", "shares": 10.0, "avg_price": 150.0},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
            headers={"Origin": "http://localhost:5000"},
        )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body is not None
    assert body["ok"] is True
    assert calls == ["invalidate", "current", "real"]


def test_invalidate_all_ai_portfolio_caches_drops_inflight_and_marks_tokens() -> None:
    from routes.stocks import ai_portfolio as ap

    key = "generate:w4scope123456789:tech"
    token = "w4aitoken_0123456789abcdef"
    holder = {
        "result": None,
        "error": None,
        "done": threading.Event(),
        "step": "generating",
        "start_time": time.time(),
        "start_mono": time.monotonic(),
    }
    stale_token = "w4stale_0123456789abcdef01"
    with ap.ai_portfolio_fetch_lock:
        ap.ai_portfolio_fetch_inflight[key] = holder
        ap.ai_portfolio_result_cache[key] = (time.time(), {"title": "stale"}, None)
        ap.ai_portfolio_token_records[token] = (("generate", "w4scope123456789", "tech"), False)
        ap.ai_portfolio_token_records[stale_token] = (
            ("generate", "w4scope123456789", "energy"),
            False,
        )
    try:
        ap.invalidate_all_ai_portfolio_caches()
        with ap.ai_portfolio_fetch_lock:
            assert key not in ap.ai_portfolio_fetch_inflight
            assert key not in ap.ai_portfolio_result_cache
            # Active token keeps delivered=False (polling contract); a token
            # with no active holder is marked delivered.
            active_record = ap.ai_portfolio_token_records.get(token)
            assert active_record is not None and active_record[1] is False
            stale_record = ap.ai_portfolio_token_records.get(stale_token)
            assert stale_record is not None and stale_record[1] is True
    finally:
        with ap.ai_portfolio_fetch_lock:
            ap.ai_portfolio_fetch_inflight.pop(key, None)
            ap.ai_portfolio_result_cache.pop(key, None)
            ap.ai_portfolio_token_records.pop(token, None)
            ap.ai_portfolio_token_records.pop(stale_token, None)


def test_analyze_v2_result_error_lifts_retry_after_to_header() -> None:
    """A cached provider_error dict must keep its Retry-After on 429 envelopes."""
    with app.test_request_context("/api/analyze-v2"):
        result = api_analysis._analyze_v2_result_error_response(
            {
                "provider_error": {
                    "message": "rate limited",
                    "status_code": 429,
                    "retry_after": 7,
                }
            }
        )
    assert result is not None
    resp, status = result
    assert status == 429
    assert resp.headers.get("Retry-After") == "7"
    body = resp.get_json()
    assert body is not None
    assert body["details"].get("retry_after") == 7
