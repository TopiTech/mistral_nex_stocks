"""Regression tests for Phase 3 fixes (REV-08 through REV-13)."""

from __future__ import annotations

import ast
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

import constants
import credential_manager
import route_helpers
import routes.api_analysis as ra
import routes.stocks.ai_portfolio as ap
from schemas.ai_portfolio import (
    AIPortfolioDeleteRequest,
    AIPortfolioItemSchema,
    AIPortfolioResponseSchema,
)
from schemas.analysis import AIAnalyzeV2Request
from services import ai_portfolio_service as aps


def test_rev08_chat_non_stream_waiter_recovers_after_aborted_sse_stream(monkeypatch) -> None:
    """REV-08: A waiting stream=False request recovers cleanly if inflight SSE aborts."""
    monkeypatch.setenv("MISTRAL_API_KEY", "sk-test-1234567890")
    monkeypatch.setitem(ra.app_state.ai.chat_history, "unused", [])
    from app import app

    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)

    token = "rev08_waiter_abort_tok_123456"
    scope = "scope-rev08-waiter"
    inflight_key = f"chat:{scope}:{token}"
    aborted_holder = {
        "result": None,
        "error": None,
        "done": threading.Event(),
        "step": "streaming",
        "start_time": time.time(),
        "start_mono": time.monotonic(),
        "message": "streaming",
        "fingerprint": ra._request_fingerprint(
            {"symbol": "AAPL", "market": "us", "message": "fallback question"}
        ),
        "history_persisted": False,
    }
    with ra.chat_fetch_lock:
        ra.chat_result_cache.pop(inflight_key, None)
        ra.chat_fetch_inflight[inflight_key] = aborted_holder

    def _abort_soon() -> None:
        time.sleep(0.05)
        with ra.chat_fetch_lock:
            ra.chat_fetch_inflight.pop(inflight_key, None)
            err = ra._ChatStreamAbortedError("Chat stream closed before completion")
            ra.chat_result_cache[inflight_key] = (time.time(), None, err)
            ra.chat_result_fingerprints[inflight_key] = aborted_holder["fingerprint"]
            ra.chat_result_persisted[inflight_key] = False
        aborted_holder["error"] = err
        aborted_holder["done"].set()

    abort_thread = threading.Thread(target=_abort_soon, daemon=True)
    abort_thread.start()

    try:
        with (
            patch.object(ra, "_call_mistral_chat_with_retry", return_value="Recovered Answer") as mock_llm,
            app.test_client() as client,
        ):
            resp = client.post(
                "/api/chat",
                json={
                    "market": "us",
                    "symbol": "AAPL",
                    "message": "fallback question",
                    "request_token": token,
                    "conversation_scope": scope,
                    "stream": False,
                },
                headers={"Origin": "http://127.0.0.1:5000"},
            )
        abort_thread.join(timeout=2.0)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body is not None
        assert body["ok"] is True
        assert body["reply"] == "Recovered Answer"
        mock_llm.assert_called_once()
    finally:
        with ra.chat_fetch_lock:
            ra.chat_fetch_inflight.pop(inflight_key, None)
            ra.chat_result_cache.pop(inflight_key, None)
            ra.chat_result_fingerprints.pop(inflight_key, None)
            ra.chat_result_persisted.pop(inflight_key, None)


def test_rev09_sse_ticket_cookie_uses_scoped_path(client, monkeypatch) -> None:
    """REV-09: /api/stocks/stream/ticket issues least-privilege sse_ticket with path=/api/stocks."""
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "x" * 32)
    resp = client.post(
        "/api/stocks/stream/ticket",
        headers={
            "Origin": "http://localhost:5000",
            "Host": "localhost:5000",
            "X-MNS-Admin-Token": "x" * 32,
        },
    )
    assert resp.status_code == 200
    set_cookie = resp.headers.get("Set-Cookie", "")
    assert "sse_ticket=" in set_cookie
    assert "Path=/api/stocks" in set_cookie
    assert "Path=/api/stocks/stream" not in set_cookie


def test_rev10_ai_portfolio_generate_and_rebalance_token_tracking(monkeypatch) -> None:
    """REV-10: generate binds token fingerprint; rebalance preserves per-token result & marks error delivered."""
    from app import app

    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)
    gen_token = "rev10_gen_token_1234567890"
    reb_token = "rev10_reb_token_1234567890"
    reb_err_token = "rev10_reb_err_tok_123456"
    scope = "scope-rev10-test"

    with ap.ai_portfolio_fetch_lock:
        ap.ai_portfolio_result_cache.clear()
        ap.ai_portfolio_token_records.clear()
        ap.ai_portfolio_token_results.clear()
        ap.ai_portfolio_result_provider_sigs.clear()

    portfolio_stub = {"title": "OK", "items": [{"symbol": "AAPL", "market": "us", "weight_pct": 100.0}]}
    try:
        with (
            patch("routes.stocks.ai_portfolio.require_trusted_or_admin", return_value=(True, None)),
            patch("routes.stocks.ai_portfolio.generate_ai_portfolio_by_theme", return_value=portfolio_stub),
            app.test_client() as client,
        ):
            r1 = client.post(
                "/api/ai-portfolio/generate",
                json={"theme": "tech", "conversation_scope": scope, "request_token": gen_token},
            )
            assert r1.status_code == 200
            # Reusing same generate token for different theme is rejected with 409 Conflict
            r_conflict = client.post(
                "/api/ai-portfolio/generate",
                json={"theme": "other", "conversation_scope": scope, "request_token": gen_token},
            )
            assert r_conflict.status_code == 409

            # Shared cache pop race on rebalance while tokenized poller owns its token slot
            reb_key = f"rebalance:{scope}:ai_theme"
            with ap.ai_portfolio_fetch_lock:
                ap.ai_portfolio_result_cache[reb_key] = (time.time(), portfolio_stub, None)
                ap.ai_portfolio_token_results[f"{reb_key}:{reb_token}"] = (time.time(), portfolio_stub, None)
                ap.ai_portfolio_result_cache.pop(reb_key, None)

            r2 = client.post(
                "/api/ai-portfolio/rebalance",
                json={"theme": "ai_theme", "conversation_scope": scope, "request_token": reb_token},
            )
            assert r2.status_code == 200
            assert route_helpers._is_polling_token_inflight(reb_token) is False

        # Failed rebalance also marks token delivered=True
        with (
            patch("routes.stocks.ai_portfolio.require_trusted_or_admin", return_value=(True, None)),
            patch(
                "routes.stocks.ai_portfolio.generate_ai_portfolio_by_theme",
                side_effect=RuntimeError("boom"),
            ),
            app.test_client() as client,
        ):
            r_err = client.post(
                "/api/ai-portfolio/rebalance",
                json={"theme": "err_theme", "conversation_scope": scope, "request_token": reb_err_token},
            )
            assert r_err.status_code == 500
            assert route_helpers._is_polling_token_inflight(reb_err_token) is False

        # _is_polling_token_inflight fails closed on internal lookup exception
        with patch.object(ap, "ai_portfolio_token_records", new=None):
            assert route_helpers._is_polling_token_inflight("any-tok") is False
    finally:
        with ap.ai_portfolio_fetch_lock:
            ap.ai_portfolio_result_cache.clear()
            ap.ai_portfolio_token_records.clear()
            ap.ai_portfolio_token_results.clear()
            ap.ai_portfolio_result_provider_sigs.clear()


def test_rev11_news_scope_and_credential_update_invalidate_ai_caches(client, monkeypatch) -> None:
    """REV-11: /api/news invalidates stale cache on model change & /api/credentials clears AI caches."""
    from app import app

    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)
    calls: list[str] = []

    def _fake_news(**_kwargs):
        model_now = credential_manager.get_model_name()
        calls.append(model_now)
        return {"us": {"content": f"news:{model_now}", "status": "success"}}

    def _run_inline(_executor, fn):
        fut: Future = Future()
        fut.set_result(fn())
        return fut

    ra.invalidate_news_caches()
    with (
        patch.object(ra, "require_trusted_or_admin", return_value=(True, None)),
        patch.object(ra, "extract_api_key", return_value="real-mistral-key-123"),
        patch.object(ra, "extract_langsearch_api_key", return_value=""),
        patch.object(ra, "extract_tavily_api_key", return_value=""),
        patch.object(ra, "_submit_in_app_context", side_effect=_run_inline),
        patch.object(ra.news_service, "get_synchronized_market_news", side_effect=_fake_news),
        patch("routes.api_analysis.credential_manager.is_preview_api_key", return_value=False),
        patch("routes.api_analysis.credential_manager.is_openai_provider", return_value=False),
        patch("routes.api_analysis.credential_manager.get_api_mode", return_value="chat"),
        patch("routes.api_analysis._is_cacheable_news_bundle", return_value=True),
        patch("routes.api_analysis.credential_manager.get_model_name", return_value="mistral-small-2603"),
    ):
        r1 = client.post("/api/news", json={}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        assert r1.status_code == 200
        assert r1.get_json()["us"]["content"] == "news:mistral-small-2603"

    with (
        patch.object(ra, "require_trusted_or_admin", return_value=(True, None)),
        patch.object(ra, "extract_api_key", return_value="real-mistral-key-123"),
        patch.object(ra, "extract_langsearch_api_key", return_value=""),
        patch.object(ra, "extract_tavily_api_key", return_value=""),
        patch.object(ra, "_submit_in_app_context", side_effect=_run_inline),
        patch.object(ra.news_service, "get_synchronized_market_news", side_effect=_fake_news),
        patch("routes.api_analysis.credential_manager.is_preview_api_key", return_value=False),
        patch("routes.api_analysis.credential_manager.is_openai_provider", return_value=False),
        patch("routes.api_analysis.credential_manager.get_api_mode", return_value="chat"),
        patch("routes.api_analysis._is_cacheable_news_bundle", return_value=True),
        patch("routes.api_analysis.credential_manager.get_model_name", return_value="mistral-large-2512"),
    ):
        r2 = client.post("/api/news", json={}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        assert r2.status_code == 200
        assert r2.get_json()["us"]["content"] == "news:mistral-large-2512"

    assert calls == ["mistral-small-2603", "mistral-large-2512"]

    # Seed ai_portfolio_result_cache and confirm credential save clears shared caches
    with ap.ai_portfolio_fetch_lock:
        ap.ai_portfolio_result_cache["generate:scope:tech"] = (time.time(), {"title": "stale"}, None)
    r_save = client.post(
        "/api/credentials",
        json={"preview_mode": True},
        headers={"Origin": "http://localhost:5000", "Host": "localhost:5000"},
    )
    assert r_save.status_code == 200
    with ap.ai_portfolio_fetch_lock:
        assert "generate:scope:tech" not in ap.ai_portfolio_result_cache
    ra.invalidate_news_caches()


def test_rev12_no_store_headers_and_health_trusted_gate(client, monkeypatch) -> None:
    """REV-12: HTML/credentials/csrf set no-store and /api/health hides config info from untrusted callers."""
    for path in ("/", "/main", "/settings", "/api/credentials", "/api/csrf-token"):
        resp = client.get(path, headers={"Host": "localhost:5000"})
        assert resp.status_code == 200
        cc = resp.headers.get("Cache-Control", "").lower()
        assert "no-store" in cc, f"Missing no-store on {path}: {cc}"

    # Remote / untrusted caller sees health liveness only, not model/provider/preview
    remote_resp = client.get(
        "/api/health",
        headers={
            "Origin": "http://evil.example.com",
            "Host": "evil.example.com",
            "X-Forwarded-For": "203.0.113.10",
        },
    )
    assert remote_resp.status_code == 200
    remote_json = remote_resp.get_json()
    for sensitive_key in ("model", "badge", "ai_provider", "preview_mode", "has_mistral_api_key"):
        assert sensitive_key not in remote_json

    # Trusted admin caller on remote request still sees config metadata
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "y" * 32)
    admin_resp = client.get(
        "/api/health",
        headers={
            "Host": "evil.example.com",
            "X-Forwarded-For": "203.0.113.10",
            "X-MNS-Admin-Token": "y" * 32,
        },
    )
    assert admin_resp.status_code == 200
    admin_json = admin_resp.get_json()
    assert "model" in admin_json
    assert "ai_provider" in admin_json


def test_rev13_schemas_limits_fingerprint_and_no_assert_b101(client, monkeypatch) -> None:
    """REV-13: Analyze v2 optional fields validated & fingerprinted; SSOT lengths; views.py B101 free."""
    req_model = AIAnalyzeV2Request.model_validate(
        {
            "symbol": "AAPL",
            "market": "us",
            "request_token": "rev13_v2_token_123456",
            "sector": "Technology",
            "industry": "Consumer Electronics",
            "market_cap": 3_000_000_000_000.0,
            "pe_ratio": 28.5,
        }
    )
    assert req_model.sector == "Technology"
    assert req_model.pe_ratio == 28.5

    # SSOT portfolio limits
    assert AIPortfolioItemSchema.model_fields["rationale"].metadata[0].max_length == constants.MAX_AI_PORTFOLIO_RATIONALE_LENGTH
    assert AIPortfolioDeleteRequest.model_fields["id"].metadata[1].max_length == constants.MAX_AI_PORTFOLIO_ID_LENGTH
    assert AIPortfolioResponseSchema.model_fields["title"].metadata[1].max_length == constants.MAX_AI_PORTFOLIO_TEXT_LENGTH
    assert aps._MAX_ID_LEN == constants.MAX_AI_PORTFOLIO_ID_LENGTH
    assert aps._MAX_RATIONALE_LEN == constants.MAX_AI_PORTFOLIO_RATIONALE_LENGTH

    # _clean_copy_stock_name honors MAX_STOCK_NAME_LENGTH (200), not 100
    long_name = "N" * 150
    assert ap._clean_copy_stock_name(long_name) == long_name

    # HTTP analyze-v2 rejects invalid optional sector / boolean market_cap cleanly with 400
    monkeypatch.setitem(client.application.config, "WTF_CSRF_ENABLED", False)
    with patch("routes.api_analysis.extract_api_key", return_value="sk-test-123456"):
        bad_resp = client.post(
            "/api/analyze-v2",
            json={
                "symbol": "AAPL",
                "market": "us",
                "request_token": "rev13_v2_token_bad_1234",
                "market_cap": True,
            },
            headers={"Origin": "http://localhost:5000"},
        )
    assert bad_resp.status_code == 400

    # views.py contains zero assert statements (Bandit B101)
    views_src = Path("routes/stocks/views.py").read_text(encoding="utf-8")
    tree = ast.parse(views_src)
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))
