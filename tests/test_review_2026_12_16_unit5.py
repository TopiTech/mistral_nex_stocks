"""Regression tests for 2026-12-16 comprehensive code review — Unit 5."""

from __future__ import annotations

import json
import threading
from typing import Any
from unittest.mock import patch

import app as app_module
import route_helpers
from routes.stocks import common as stock_common
from services.realtime_engine import realtime_market_engine


def test_d6_1_replay_frame_for_entry_snapshots_mutable_dicts_under_lock() -> None:
    """D6-1: _replay_frame_for_entry deep-copies stored payloads before JSON serialization."""
    sym = "UNIT5D61"
    with realtime_market_engine.store_lock:
        orig = realtime_market_engine.market_store.get(sym)
        entry: dict[str, Any] = {"symbol": sym, "price": 100.0, "meta": {"a": 1}}
        realtime_market_engine.market_store[sym] = entry

    entered_json = threading.Event()
    release_json = threading.Event()
    orig_json_safe = stock_common._json_safe

    def _racy_json_safe(obj: Any) -> Any:
        if not entered_json.is_set():
            entered_json.set()
            # Mutate original stored dict after store_lock was released
            with realtime_market_engine.store_lock:
                entry["meta"]["b"] = 2
                entry["price"] = 999.0
            release_json.set()
        return orig_json_safe(obj)

    try:
        with patch.object(stock_common, "_json_safe", side_effect=_racy_json_safe):
            frame = stock_common._replay_frame_for_entry(7, "delta", [sym], sse_mode=2)
        assert entered_json.wait(timeout=2.0) and release_json.wait(timeout=2.0)
        assert frame is not None
        payload_line = next(ln for ln in frame.splitlines() if ln.startswith("data:"))
        parsed = json.loads(payload_line[len("data:") :].strip())
        assert parsed["deltas"][sym]["price"] == 100.0
        assert parsed["deltas"][sym]["meta"] == {"a": 1}
    finally:
        with realtime_market_engine.store_lock:
            if orig is None:
                realtime_market_engine.market_store.pop(sym, None)
            else:
                realtime_market_engine.market_store[sym] = orig


def test_d6_2_screener_and_details_pe_fallback_skips_invalid_trailing_pe(monkeypatch: Any) -> None:
    """D6-2: Invalid/non-finite trailingPE falls back to forwardPE/pe_ratio/pe cleanly."""
    prev_testing = app_module.app.config.get("TESTING", False)
    app_module.app.config["TESTING"] = True
    try:
        items = [
            {
                "symbol": "NA_PE",
                "name": "NaCo",
                "market": "us",
                "price": 100.0,
                "change_percent": 1.0,
                "market_cap": 1_000_000,
                "pe_ratio": "N/A",
                "trailingPE": float("nan"),
                "forwardPE": 18.5,
            },
            {
                "symbol": "HI_PE",
                "name": "HiCo",
                "market": "us",
                "price": 100.0,
                "change_percent": 1.0,
                "market_cap": 1_000_000,
                "trailingPE": 30.0,
            },
        ]
        monkeypatch.setattr(
            "routes.stocks.views.require_trusted_or_admin", lambda *_a, **_kw: (True, "")
        )
        monkeypatch.setattr(
            "routes.stocks.views.resolve_stocks_for_response", lambda **_kw: {"us": items, "jp": []}
        )
        monkeypatch.setattr(
            "routes.stocks.views.build_screener_base_rows_dispatch", lambda *_a, **_kw: items
        )
        monkeypatch.setattr(
            "routes.stocks.views.build_popular_symbol_items_dispatch", lambda *_a, **_kw: []
        )
        with app_module.app.test_client() as client:
            resp = client.get("/api/screener?market=us&max_pe=20&sort_by=pe&sort_order=asc")
        assert resp.status_code == 200
        data = resp.get_json()
        assert [row["symbol"] for row in data["stocks"]] == ["NA_PE"]

        # Stock details fallback
        from app_state import app_state

        monkeypatch.setattr(
            "routes.stocks.quotes.require_trusted_or_admin", lambda *_a, **_kw: (True, "")
        )
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache["info_short_NAPE"] = {
                "symbol": "NAPE",
                "name": "NaCo",
                "trailingPE": "N/A",
                "forwardPE": 18.5,
            }
        try:
            with app_module.app.test_client() as client:
                det = client.get("/api/stock-details?symbol=NAPE&market=us")
            assert det.status_code == 200, det.get_json()
            assert det.get_json()["pe_ratio"] == 18.5
        finally:
            with app_state.yfinance_short_cache_lock:
                app_state.yfinance_short_cache.pop("info_short_NAPE", None)
    finally:
        app_module.app.config["TESTING"] = prev_testing


def test_d6_3_and_d6_4_ohlc_close_fallback_and_non_dict_rate_limit_body(monkeypatch: Any) -> None:
    """D6-3/D6-4: /api/analyze-v2 formats 'c' closes into prompt; non-dict JSON never breaks rate_limit."""
    prev_testing = app_module.app.config.get("TESTING", False)
    prev_csrf = app_module.app.config.get("WTF_CSRF_ENABLED", True)
    app_module.app.config["TESTING"] = True
    app_module.app.config["WTF_CSRF_ENABLED"] = False
    captured_prompts: list[str] = []

    def _fake_analyze_llm(*args: Any, **kwargs: Any) -> dict[str, Any]:
        msgs = args[1] if len(args) > 1 else kwargs.get("messages", [])
        for m in msgs:
            if isinstance(m, dict) and m.get("role") == "user":
                captured_prompts.append(str(m.get("content", "")))
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "parsed": {
                            "recommendation": "買い",
                            "sentiment": "強気",
                            "target_price_3m": 120.0,
                            "upside_3m": "+14%",
                            "confidence": "高",
                            "analysis_summary": "summary",
                            "key_catalysts": ["earnings"],
                            "risk_factors": ["fx"],
                            "technical_analysis": "uptrend",
                            "fundamental_analysis": "solid",
                            "latest_news_impact": "positive",
                        },
                    }
                }
            ]
        }

    try:
        ohlc = [{"t": "2026-12-10", "c": 100.0}, {"t": "2026-12-11", "c": 105.5}]
        monkeypatch.setattr("routes.api_analysis.require_trusted_or_admin", lambda *_a, **_kw: (True, ""))
        monkeypatch.setattr("routes.api_analysis.extract_api_key", lambda *_a, **_kw: "test-mistral-key-12345")
        monkeypatch.setattr("routes.api_analysis.extract_langsearch_api_key", lambda *_a, **_kw: "")
        monkeypatch.setattr("routes.api_analysis.extract_tavily_api_key", lambda *_a, **_kw: "")
        monkeypatch.setattr("routes.api_analysis.get_cached", lambda *_a, **_kw: None)
        monkeypatch.setattr("routes.api_analysis.CHAT_PREPARE_WAIT_SEC", 5.0)
        monkeypatch.setattr(
            "routes.api_analysis.fetch_stock",
            lambda *_a, **_kw: {"symbol": "TESTA", "price": 105.5, "chart_data": ohlc},
        )
        monkeypatch.setattr("routes.api_analysis.get_stock_info_cached", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            "routes.api_analysis.get_cached_context_with_negative_cache", lambda *_a, **_kw: ""
        )
        monkeypatch.setattr("routes.api_analysis.call_mistral_chat", _fake_analyze_llm)
        monkeypatch.setattr("routes.api_analysis._submit_in_app_context", lambda _ex, fn: fn())

        with app_module.app.test_client() as client:
            resp = client.post(
                "/api/analyze-v2",
                json={
                    "symbol": "TESTA",
                    "market": "us",
                    "name": "TestCo",
                    "price": 105.5,
                    "request_token": "unit5-d6-3-req-token-1234",
                },
            )
        assert resp.status_code == 200, resp.get_json()
        assert any("100.0" in p and "105.5" in p and "None" not in p for p in captured_prompts)
    finally:
        app_module.app.config["TESTING"] = prev_testing
        app_module.app.config["WTF_CSRF_ENABLED"] = prev_csrf

    # Non-dict JSON body on rate-limited endpoint with skip_polling_duplicates=True must not raise AttributeError
    @route_helpers.rate_limit(max_requests=5, window_seconds=60, skip_polling_duplicates=True)
    def _dummy_view() -> tuple[dict[str, bool], int]:
        return {"ok": True}, 200

    with app_module.app.test_request_context(
        "/api/dummy", method="POST", json=[1, 2, 3], content_type="application/json"
    ):
        monkeypatch.setattr(route_helpers, "_parse_json_request", lambda *_a, **_kw: [1, 2, 3])
        body, status = _dummy_view()
    assert status == 200 and body == {"ok": True}
