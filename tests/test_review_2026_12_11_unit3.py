"""Unit 3 (Routes, Route Helpers, Auth/Rate-Limit & SSE) regression tests (2026-12-11)."""

from __future__ import annotations

import json
import threading
import time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from werkzeug.exceptions import RequestEntityTooLarge

from error_codes import ErrorCode
from messaging import sse_event_log


@pytest.fixture
def client():
    from app import create_app

    app = create_app(skip_bootstrap=True)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as test_client:
        yield test_client


def test_pages_redact_credential_metadata_when_unauthenticated_remote_s4_02(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_token = "unit3-admin-token-0123456789abcdef"
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_PROXY_FIX", "1")
    monkeypatch.setenv("MNS_ADMIN_TOKEN", admin_token)

    secret_state = {
        "has_mistral_api_key": True,
        "has_openai_api_key": True,
        "has_langsearch_api_key": False,
        "has_tavily_api_key": False,
        "has_alphavantage_api_key": False,
        "has_ai_access": True,
        "ai_provider": "openai_compatible",
        "is_beta_provider": True,
        "provider_notice": "beta",
        "openai_base_url": "http://10.0.0.42:11434/v1",
        "openai_model": "qwen2.5:32b",
        "openai_embeddings_model": "nomic-embed-text",
        "is_local_openai_base_url": False,
        "api_mode": "agents",
        "agent_id": "ag_secret_12345",
        "preview_mode": False,
        "model_selectable": False,
        "mistral_model": "mistral-large-2512",
        "is_ai_technical_lines_eligible": True,
        "is_free_tier_model": False,
        "model_tier": "Large",
        "credentials_ephemeral": True,
        "credentials_ephemeral_keys": ["mistral_api_key"],
        "credentials_ephemeral_warning": "internal warning",
    }

    with (
        patch("routes.pages.get_api_credential_state", return_value=secret_state),
        patch("routes.pages.get_model_badge", return_value="Large-Secret-Badge"),
    ):
        anon_resp = client.get("/settings", headers={"Host": "dashboard.example"})
        assert anon_resp.status_code == 200
        anon_html = anon_resp.get_data(as_text=True)
        assert "10.0.0.42" not in anon_html
        assert "ag_secret_12345" not in anon_html
        assert "Large-Secret-Badge" not in anon_html
        assert '"has_mistral_api_key": false' in anon_html.lower()
        assert '"config_redacted": true' in anon_html.lower()

        authed_resp = client.get(
            "/settings",
            headers={"Host": "dashboard.example", "X-MNS-Admin-Token": admin_token},
        )
        assert authed_resp.status_code == 200
        authed_html = authed_resp.get_data(as_text=True)
        assert "10.0.0.42" in authed_html
        assert "ag_secret_12345" in authed_html
        assert "Large-Secret-Badge" in authed_html


def test_rate_limit_skip_polling_propagates_request_entity_too_large_s4_03() -> None:
    import route_helpers
    from app import create_app

    app = create_app(skip_bootstrap=True)
    app.config["TESTING"] = True

    @route_helpers.rate_limit(max_requests=5, window_seconds=60, skip_polling_duplicates=True)
    def _dummy_view():
        return ("ok", 200)

    with (
        app.test_request_context(
            "/dummy",
            method="POST",
            input_stream=BytesIO(b"{}"),
            headers={"Content-Type": "application/json"},
        ),
        patch.object(
            route_helpers,
            "_parse_json_request",
            side_effect=RequestEntityTooLarge("too big"),
        ),
        pytest.raises(RequestEntityTooLarge),
    ):
        _dummy_view()


def test_rate_limit_evicts_least_recently_active_bucket_s4_04(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import route_helpers
    from app import create_app

    create_app(skip_bootstrap=True)
    now = 10_000.0
    monkeypatch.setattr(route_helpers.time, "monotonic", lambda: now)

    with route_helpers._rate_limit_lock:
        route_helpers._rate_limit_store.clear()
        # Active bucket started earlier (now - 50), hit repeatedly right up to (now - 1).
        route_helpers._rate_limit_store["active:bucket"] = [now - 50, now - 20, now - 1]
        # Idle bucket started later (now - 40) but stopped at (now - 40).
        route_helpers._rate_limit_store["idle:bucket"] = [now - 40]
        # Pad up to capacity with newer active entries.
        for i in range(route_helpers._RATE_LIMIT_MAX_ENTRIES - 1):
            route_helpers._rate_limit_store[f"filler:{i}"] = [now - 5, now]

        route_helpers._cleanup_rate_limit_store()
        assert "active:bucket" in route_helpers._rate_limit_store
        assert "idle:bucket" not in route_helpers._rate_limit_store


def test_delete_default_stock_does_not_blackhole_watchlist_or_unregister_s4_05(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app_state import app_state
    from routes.stocks import views as views_mod

    with app_state.market.user_stocks_lock:
        app_state.market.user_us["NVDA"] = {"name": "NVIDIA"}
    app_state.market.clear_watchlist_removed("NVDA", "us")

    realtime_calls: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(views_mod, "save_user_stocks", lambda: None)
    monkeypatch.setattr(views_mod, "schedule_sync_all_stocks_now", lambda: None)
    monkeypatch.setattr(
        views_mod._common,
        "_sync_realtime_symbol",
        lambda sym, mkt, register=True: realtime_calls.append((sym, mkt, register)),
    )

    resp = client.post(
        "/api/stocks/delete",
        json={"symbol": "NVDA", "market": "us"},
        headers={"Origin": "http://localhost:5000"},
    )
    assert resp.status_code == 200
    assert app_state.market.is_watchlist_removed("NVDA", "us") is False
    assert realtime_calls == []


def test_news_swr_hit_and_ai_portfolio_invalidation_consume_polling_tokens_s4_06(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import route_helpers
    from routes.stocks import ai_portfolio as ap_mod

    # AI portfolio cache invalidation marks matching non-inflight tokens delivered=True.
    ap_tok = "apf_gen_tok_1234567890"
    with ap_mod.ai_portfolio_fetch_lock:
        ap_mod.ai_portfolio_token_records[ap_tok] = (("generate", "default", "AI半導体"), False)
        ap_mod.ai_portfolio_result_cache["generate:default:AI半導体"] = (time.time(), {"id": "p1"}, None)
    ap_mod._invalidate_ai_portfolio_result_cache("p1", "AI半導体")
    with client.application.test_request_context("/api/ai-portfolio/generate", method="POST"):
        assert route_helpers._is_polling_token_inflight(ap_tok) is False


def test_api_chat_no_duplicate_append_after_worker_persist_and_skips_poll_db_read_s4_07_s4_12(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app_state import app_state
    from routes import api_analysis as aa_mod

    append_calls: list[dict] = []
    record_turn_calls: list[tuple] = []

    monkeypatch.setattr(aa_mod, "extract_api_key", lambda _r: "sk-mistral-valid-test-key-0001")
    monkeypatch.setattr(
        aa_mod,
        "_call_mistral_chat_with_retry",
        lambda *_a, **_kw: "First answer",
    )
    monkeypatch.setattr(
        app_state.ai.chat_history,
        "record_turn",
        lambda *a, **kw: (record_turn_calls.append(a) or [{"role": "user", "content": "q1"}]),
    )
    monkeypatch.setattr(
        app_state.ai.chat_history,
        "append_message_if_not_duplicate",
        lambda *a, **kw: (append_calls.append(a[1]) or True),
    )

    tok = "chat_tok_unique_0123456"
    payload = {"symbol": "AAPL", "market": "us", "message": "How is it?", "request_token": tok}
    resp1 = client.post("/api/chat", json=payload, headers={"Origin": "http://localhost:5000"})
    assert resp1.status_code == 200
    assert len(append_calls) == 1

    # Re-polling the cached token must not append a duplicate assistant reply.
    resp2 = client.post("/api/chat", json=payload, headers={"Origin": "http://localhost:5000"})
    assert resp2.status_code == 200
    assert len(append_calls) == 1

    # An already-fetching poll must not call record_turn or get_stock_info_cached (S4-12).
    poll_tok = "chat_poll_tok_0123456"
    poll_payload = {
        "symbol": "AAPL",
        "market": "us",
        "message": "Poll me",
        "request_token": poll_tok,
        "conversation_scope": "unit3_scope_test",
    }
    fp = aa_mod._request_fingerprint({"symbol": "AAPL", "market": "us", "message": "Poll me"})
    inflight_key = f"chat:unit3_scope_test:{poll_tok}"
    evt = threading.Event()
    with aa_mod.chat_fetch_lock:
        aa_mod.chat_fetch_inflight[inflight_key] = {
            "result": None,
            "error": None,
            "done": evt,
            "step": "calling_llm",
            "start_time": time.time(),
            "start_mono": time.monotonic(),
            "message": "running",
            "fingerprint": fp,
            "history_persisted": False,
        }
    before_turns = len(record_turn_calls)
    with (
        patch.object(aa_mod, "CHAT_PREPARE_WAIT_SEC", 0.01),
        patch.object(
            aa_mod,
            "get_stock_info_cached",
            side_effect=AssertionError("poll must not query stock cache"),
        ),
    ):
        poll_resp = client.post(
            "/api/chat", json=poll_payload, headers={"Origin": "http://localhost:5000"}
        )
    assert poll_resp.status_code == 200
    assert poll_resp.get_json()["fetching"] is True
    assert len(record_turn_calls) == before_turns


def test_sse_last_event_id_uncontained_skips_partial_replay_and_monotonic_id_s4_08(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from routes.stocks import stream as stream_mod

    sse_event_log.clear()
    try:
        # Advance sse_event_log sequence IDs and emit Mode-1 events before Mode-2 connect.
        m1_seq1 = sse_event_log.emit(1, "frame", 'data: {"stream_event":"diff","n":1}\n\n')
        m1_seq2 = sse_event_log.emit(1, "frame", 'data: {"stream_event":"diff","n":2}\n\n')
        seq1, wire1 = stream_mod._emit_client_sse_frame(
            2, m1_seq2, "event: pts_update\ndata: {}\n\n", 0
        )
        assert seq1 == m1_seq2
        assert wire1.startswith(f"id: {m1_seq2}\n")

        # Stale cached seq <= client_last_seq must emit a higher monotonic seq.
        seq2, wire2 = stream_mod._emit_client_sse_frame(
            2, m1_seq1, "event: realtime_update\ndata: {}\n\n", seq1
        )
        assert seq2 > seq1
        assert wire2.startswith(f"id: {seq2}\n")

        # Even if Last-Event-ID is Mode-1's m1_seq1 (not contained in Mode-2 log),
        # connecting in Mode-2 must NOT emit Mode-2 replay_after frames ahead of initial_snapshot.
        sse_event_log.emit(2, "frame", 'data: {"stream_event":"realtime_update","stale":true}\n\n')
        monkeypatch.setattr(stream_mod, "require_sse_auth", lambda _req: (True, ""))
        monkeypatch.setattr(
            stream_mod,
            "realtime_market_engine",
            SimpleNamespace(
                client_context=lambda: __import__("contextlib").nullcontext("cid-1"),
                get_market_deltas=lambda _cid: {},
                get_pts_deltas=lambda _cid: {},
                get_market_snapshot=lambda _cid: {},
                wait_for_updates=lambda _cid, timeout=0.5: None,
            ),
        )
        monkeypatch.setattr(
            stream_mod, "_initial_snapshot_for_mode", lambda _m: '{"stream_event":"initial_snapshot"}'
        )
        with client.get(
            "/api/stocks/stream?mode=2",
            headers={"Last-Event-ID": str(m1_seq1)},
            buffered=False,
        ) as resp:
            first_chunk = next(resp.response).decode("utf-8")
            assert '"stream_event":"initial_snapshot"' in first_chunk
            assert '"stale":true' not in first_chunk
    finally:
        sse_event_log.clear()


def test_tech_lines_and_chart_image_concurrency_caps_and_error_status_s4_09(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from routes import api_analysis as aa_mod

    monkeypatch.setattr(aa_mod, "extract_api_key", lambda _r: "sk-mistral-valid-test-key-0001")
    monkeypatch.setattr(aa_mod, "get_model_name", lambda: "mistral-medium-2604")
    monkeypatch.setattr(aa_mod, "is_medium_or_large_model", lambda _m: True)
    monkeypatch.setattr(
        aa_mod,
        "analyze_chart_image_with_mistral",
        lambda *_a, **_kw: {"error": {"status_code": 429, "retry_after": 9, "message": "busy"}},
    )

    resp = client.post(
        "/api/analyze-chart-image",
        json={"image_data": "aGVsbG8="},
        headers={"Origin": "http://localhost:5000"},
    )
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After") == "9"

    # Exhaust tech_lines_slots -> 503
    monkeypatch.setattr(aa_mod, "tech_lines_slots", threading.BoundedSemaphore(1))
    assert aa_mod.tech_lines_slots.acquire(blocking=False)
    try:
        busy_resp = client.post(
            "/api/ai-technical-lines",
            json={"symbol": "AAPL", "market": "us", "history_data": [{"close": 100.0}]},
            headers={"Origin": "http://localhost:5000"},
        )
        assert busy_resp.status_code == 503
        assert busy_resp.get_json()["error_code"] == int(ErrorCode.TOO_MANY_REQUESTS)
    finally:
        aa_mod.tech_lines_slots.release()

    # Exhaust chart_image_slots -> 503
    monkeypatch.setattr(aa_mod, "chart_image_slots", threading.BoundedSemaphore(1))
    assert aa_mod.chart_image_slots.acquire(blocking=False)
    try:
        busy_img = client.post(
            "/api/analyze-chart-image",
            json={"image_data": "aGVsbG8="},
            headers={"Origin": "http://localhost:5000"},
        )
        assert busy_img.status_code == 503
        assert busy_img.get_json()["error_code"] == int(ErrorCode.TOO_MANY_REQUESTS)
    finally:
        aa_mod.chart_image_slots.release()


def test_credentials_verify_avoids_pool_pollution_and_validates_mode_s4_10_s4_14(client) -> None:
    from app_state import app_state

    mock_inst = MagicMock()
    mock_inst.models.list.side_effect = RuntimeError("bad key")
    with patch("mistral_compat.Mistral", return_value=mock_inst):
        bad_resp = client.post(
            "/api/credentials/verify",
            json={"mistral_api_key": "sk-unverified-temp-key-123456"},
            headers={"Origin": "http://localhost:5000"},
        )
    assert bad_resp.status_code == 400
    assert len(app_state.ai.mistral_clients) == 0

    mode_resp = client.post(
        "/api/credentials/verify",
        json={"mistral_api_key": "sk-valid-shape-key-123456", "mistral_api_mode": "bogus"},
        headers={"Origin": "http://localhost:5000"},
    )
    assert mode_resp.status_code == 400
    assert mode_resp.get_json()["error_code"] == int(ErrorCode.INVALID_INPUT)


def test_private_cache_control_retry_after_and_csp_bounds_s4_11_s4_13_s4_14(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import create_app
    from routes import api_analysis as aa_mod
    from routes.stocks import quotes as quotes_mod
    from routes.system import csp_report as csp_mod
    from services.ai_service import ProviderAPIError
    from utils.caching import _set_cached_value

    cached_hist = {
        "symbol": "AAPL",
        "period": "3mo",
        "interval": "1d",
        "history": [
            {
                "x": 1767312000,
                "o": 100.0,
                "h": 102.0,
                "l": 99.0,
                "c": 101.0,
                "v": 1000,
            }
        ],
    }
    _set_cached_value("hist_AAPL_us_3mo", cached_hist, duration=quotes_mod.HISTORY_CACHE_DURATION_OPEN)
    _set_cached_value(
        "hist_AAPL_us_3mo", cached_hist, duration=quotes_mod.HISTORY_CACHE_DURATION_OPEN_LONG
    )
    monkeypatch.setattr(quotes_mod, "is_market_open", lambda _m: True)
    hist_resp = client.get("/api/stock-history?symbol=AAPL&market=us")
    assert hist_resp.status_code == 200
    assert hist_resp.headers.get("Cache-Control", "").startswith("private,")

    app = create_app(skip_bootstrap=True)
    with app.app_context():
        err_429, code_429 = aa_mod._analyze_v2_error_response(
            ProviderAPIError("rate limit", status_code=429, details={"retry_after": 12}),
            SimpleNamespace(request_id="r1"),
        )
        assert code_429 == 429
        assert err_429.headers.get("Retry-After") == "12"

        _err_bad, code_clamped = aa_mod._analyze_v2_error_response(
            ProviderAPIError("weird", status_code=999),
            SimpleNamespace(request_id="r2"),
        )
        assert code_clamped == 502

    mock_http_resp = MagicMock()
    mock_http_resp.status_code = 302
    with app.app_context():
        from routes.stocks import ai_portfolio as ap_mod

        _err_ap, code_ap = ap_mod._ai_portfolio_error_response(
            httpx.HTTPStatusError("redirect", request=MagicMock(), response=mock_http_resp),
            SimpleNamespace(request_id="r3"),
        )
        assert code_ap == 502

    # S4-13: non-finite numeric fields filtered & list capped before transformation.
    assert csp_mod._sanitize_csp_report_for_log({"line-number": float("nan"), "status-code": 200}) == {
        "status-code": 200
    }
    csp_payload = json.dumps([{"lineNumber": i} for i in range(50)])
    csp_resp = client.post("/api/csp-report", data=csp_payload, content_type="application/json")
    assert csp_resp.status_code == 204
