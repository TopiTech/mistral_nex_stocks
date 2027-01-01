# routes/stocks/ai_portfolio.py
"""AI portfolio generation, rebalancing, persistence, and portfolio copy endpoints."""

from __future__ import annotations

import copy
import logging
import math
import queue
import threading
import time
from collections.abc import Callable
from decimal import ROUND_DOWN, Decimal
from typing import Any, TypedDict

import httpx
import requests
from cachetools import TTLCache
from flask import Blueprint, current_app, g, request

import credential_manager
from app_state import app_state
from constants import DEFAULT_USDJPY_RATE, MAX_STOCK_NAME_LENGTH, PORTFOLIO_SHARES_MAX
from error_codes import ErrorCode
from route_helpers import (
    _parse_ai_copy_to_my_request,
    _parse_ai_delete_request,
    _parse_ai_generate_request,
    _parse_ai_rebalance_request,
    _parse_ai_save_request,
    _stock_display_name,
    apply_upstream_retry_after_header,
    clamp_upstream_http_status,
    ensure_stock_placeholder_in_caches,
    extract_api_key,
    invalidate_stock_caches,
    rate_limit,
    resolve_conversation_scope,
    sanitize_client_upstream_text,
    sanitize_upstream_log_message,
)
from route_helpers import (
    safe_provider_error_details as _safe_provider_error_details,
)
from routes.stocks import common as _common
from routes.stocks.common import (
    _stored_symbol_aliases,
    _watchlist_capacity_error,
    _watchlist_has_capacity,
    require_trusted_or_admin,
    save_user_stocks,
    schedule_sync_all_stocks_now,
)
from services.ai_portfolio_service import (
    DEFAULT_PRESET_CONFIGS,
    VIRTUAL_INITIAL_CAPITAL_JPY,
    PortfolioStorageError,
    _strip_html_tags,
    delete_custom_ai_portfolio,
    generate_ai_portfolio_by_theme,
    load_saved_ai_portfolios,
    sanitize_ai_portfolio,
    save_custom_ai_portfolio,
)
from services.ai_service import ProviderAPIError
from utils.normalization import is_bool_like, normalize_symbol_for_market
from utils.security_guards import register_no_store_hook
from utils.stock_payload import (
    _default_stock_names,
    _get_stock_container,
    error_response,
    get_current_usdjpy_rate,
    ok_response,
)
from utils.storage import UserStocksPersistError, load_user_stocks
from utils.text_utils import _parse_json_request

logger = logging.getLogger(__name__)

ai_portfolio_bp = Blueprint("ai_portfolio", __name__)

# Saved/generated holdings are user-specific: never store them in a shared or
# browser cache (covers GET /api/ai-portfolio and every sub-route).
register_no_store_hook(ai_portfolio_bp)


class FetchJob(TypedDict, total=False):
    result: Any
    error: BaseException | None
    done: threading.Event
    step: str
    start_time: float
    start_mono: float
    message: str
    tokens: set[str]


def _ai_portfolio_job_elapsed_sec(job: FetchJob) -> float:
    """Return elapsed job runtime in seconds, preferring monotonic timing."""
    start_mono = job.get("start_mono")
    if isinstance(start_mono, (int, float)):
        return round(max(0.0, time.monotonic() - start_mono), 1)
    return round(max(0.0, time.time() - job.get("start_time", time.time())), 1)


def _submit_ai_portfolio_job(
    inflight_key: str,
    result_holder: FetchJob,
    req_token: str | None,
    job_fn: Callable[[], None],
    *,
    job_label: str,
) -> tuple[Any, int] | None:
    """Submit a background AI portfolio job, handling queue saturation and failure cleanup."""
    def _cancel_ai_portfolio_job() -> None:
        with ai_portfolio_fetch_lock:
            if ai_portfolio_fetch_inflight.get(inflight_key) is result_holder:
                ai_portfolio_fetch_inflight.pop(inflight_key, None)
                if req_token is not None:
                    ai_portfolio_token_records.pop(req_token, None)
        result_holder["error"] = RuntimeError(f"{job_label} job cancelled")
        result_holder["done"].set()

    try:
        import route_helpers

        _ap_fut = route_helpers._submit_in_app_context(
            app_state.execution.executor, job_fn
        )
        if _ap_fut is not None and hasattr(_ap_fut, "add_done_callback"):
            _ap_fut.add_done_callback(
                lambda f: _cancel_ai_portfolio_job() if f.cancelled() else None
            )
    except queue.Full as exc:
        current_app.logger.warning(
            "%s job queue is full id=%s: %s",
            job_label,
            getattr(g, "request_id", "-"),
            sanitize_upstream_log_message(exc),
        )
        with ai_portfolio_fetch_lock:
            if ai_portfolio_fetch_inflight.get(inflight_key) is result_holder:
                ai_portfolio_fetch_inflight.pop(inflight_key, None)
                if req_token is not None:
                    ai_portfolio_token_records.pop(req_token, None)
        result_holder["error"] = exc
        result_holder["done"].set()
        return error_response(
            ErrorCode.TOO_MANY_REQUESTS,
            details={
                "reason": "サーバーの処理容量を超えました。しばらくしてから再試行してください。"
            },
            status_code=503,
        )
    except Exception as exc:
        current_app.logger.error(
            "Failed to schedule %s job: %s",
            job_label,
            sanitize_upstream_log_message(exc),
        )
        with ai_portfolio_fetch_lock:
            if ai_portfolio_fetch_inflight.get(inflight_key) is result_holder:
                ai_portfolio_fetch_inflight.pop(inflight_key, None)
                if req_token is not None:
                    ai_portfolio_token_records.pop(req_token, None)
        result_holder["error"] = exc
        result_holder["done"].set()
        return error_response(ErrorCode.INTERNAL_SERVER_ERROR, status_code=500)
    return None


def _clean_copy_stock_name(raw_name: Any, *, max_len: int = MAX_STOCK_NAME_LENGTH) -> str:
    """Sanitize an optional caller-supplied stock display name."""
    if not isinstance(raw_name, str):
        return ""
    cleaned = _strip_html_tags(raw_name)
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    return cleaned.strip()[: min(max_len, MAX_STOCK_NAME_LENGTH)]


def _ai_portfolio_error_response(
    job_err: BaseException,
    flask_g: Any = None,
    default_reason: str = "AI ポートフォリオの生成に失敗しました",
) -> tuple[Any, int]:
    effective_g = flask_g if flask_g is not None else g
    req_id = getattr(effective_g, "request_id", "-")
    err_type = type(job_err).__name__
    safe_log_msg = sanitize_upstream_log_message(job_err)

    if isinstance(job_err, ProviderAPIError):
        current_app.logger.error(
            "AI portfolio provider error id=%s status=%d: %s",
            req_id,
            job_err.status_code,
            safe_log_msg,
        )
        safe_reason = sanitize_client_upstream_text(job_err, default_reason)
        safe_extra = _safe_provider_error_details(job_err.details)
        status_out = clamp_upstream_http_status(job_err.status_code)
        resp, code_out = error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={"reason": safe_reason, "error_type": err_type, **safe_extra},
            status_code=status_out,
        )
        apply_upstream_retry_after_header(resp, code_out, details=safe_extra, exc=job_err)
        return resp, code_out

    if isinstance(job_err, (httpx.TimeoutException, requests.Timeout)):
        current_app.logger.error(
            "AI portfolio timeout id=%s error_type=%s: %s", req_id, err_type, safe_log_msg
        )
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={
                "reason": "AIモデルの応答がタイムアウトしました。サーバーの負荷状況を確認して再試行してください。",
                "error_type": err_type,
            },
            status_code=504,
        )

    if isinstance(job_err, httpx.HTTPStatusError) and job_err.response is not None:
        status = job_err.response.status_code
        current_app.logger.error(
            "AI portfolio HTTP status error id=%s status=%d: %s", req_id, status, safe_log_msg
        )
        status_out = clamp_upstream_http_status(status)
        resp, code_out = error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={"reason": f"AIサービスエラー (HTTP {status_out})", "error_type": err_type},
            status_code=status_out,
        )
        apply_upstream_retry_after_header(resp, code_out, exc=job_err)
        return resp, code_out

    if isinstance(job_err, queue.Full):
        current_app.logger.warning(
            "AI portfolio executor queue saturated id=%s: %s", req_id, safe_log_msg
        )
        return error_response(
            ErrorCode.TOO_MANY_REQUESTS,
            details={
                "reason": "サーバーの処理容量を超えました。しばらくしてから再試行してください。",
                "error_type": err_type,
            },
            status_code=503,
        )

    if isinstance(job_err, (requests.ConnectionError, ConnectionError, OSError, httpx.HTTPError)):
        current_app.logger.error(
            "AI portfolio network error id=%s error_type=%s: %s", req_id, err_type, safe_log_msg
        )
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={
                "reason": "AIサービス通信エラーが発生しました。接続先やネットワーク状態を確認してください。",
                "error_type": err_type,
            },
            status_code=503,
        )

    if isinstance(job_err, PortfolioStorageError):
        current_app.logger.error(
            "AI portfolio storage error id=%s error_type=%s: %s", req_id, err_type, safe_log_msg
        )
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={
                "reason": "ポートフォリオの生成または保存処理が完了しませんでした。しばらくしてから再試行してください。",
                "error_type": err_type,
            },
            status_code=getattr(job_err, "status_code", 503),
        )

    current_app.logger.error(
        "AI portfolio unexpected error id=%s error_type=%s: %s", req_id, err_type, safe_log_msg
    )
    return error_response(
        ErrorCode.INTERNAL_SERVER_ERROR,
        details={"reason": default_reason, "error_type": err_type},
        status_code=500,
    )


def _portfolio_storage_error_response(
    exc: PortfolioStorageError, operation: str, reason: str
) -> tuple[Any, int]:
    """Single mapping for typed portfolio-storage failures (HTTP 503)."""
    current_app.logger.error("AI portfolio storage error during %s: %s", operation, exc)
    return error_response(
        ErrorCode.API_SERVICE_ERROR,
        details={"reason": reason, "error_type": type(exc).__name__},
        status_code=503,
    )


ai_portfolio_fetch_lock = threading.Lock()
ai_portfolio_fetch_inflight: dict[str, Any] = {}

AI_PORTFOLIO_RESULT_CACHE_TTL = 300.0
ai_portfolio_result_cache: TTLCache[str, tuple[float, Any, BaseException | None]] = TTLCache(
    maxsize=128, ttl=AI_PORTFOLIO_RESULT_CACHE_TTL
)
# Tracks validated request_token -> ((operation, conversation_scope, theme), delivered).
# Bound to ai_portfolio_fetch_lock so cross-payload reuse returns 409 Conflict and
# consumed /rebalance tokens stop bypassing rate limits.
ai_portfolio_token_records: TTLCache[str, tuple[tuple[str, str, str], bool]] = TTLCache(
    maxsize=256, ttl=AI_PORTFOLIO_RESULT_CACHE_TTL
)
ai_portfolio_token_results: TTLCache[str, tuple[float, Any, BaseException | None]] = TTLCache(
    maxsize=256, ttl=AI_PORTFOLIO_RESULT_CACHE_TTL
)
ai_portfolio_result_provider_sigs: TTLCache[str, str] = TTLCache(
    maxsize=128, ttl=AI_PORTFOLIO_RESULT_CACHE_TTL
)


def _current_ai_portfolio_provider_sig(api_key: str | None) -> str:
    """Return a provider/model/mode signature scoping cached AI portfolio outputs."""
    is_preview = bool(api_key and credential_manager.is_preview_api_key(api_key))
    if is_preview:
        return "preview"
    if credential_manager.is_openai_provider():
        o_model = str(credential_manager.get_openai_model() or "default").strip()
        o_url = str(credential_manager.get_openai_base_url() or "").strip()
        return f"openai:{o_model}:{o_url}"
    m_mode = str(credential_manager.get_api_mode() or "chat").strip()
    m_model = str(credential_manager.get_model_name() or "default").strip()
    m_agent = str(credential_manager.get_agent_id() or "").strip() if m_mode == "agents" else ""
    return f"mistral:{m_mode}:{m_model}:{m_agent}"


def invalidate_all_ai_portfolio_caches() -> None:
    """Clear all cached AI portfolio results (e.g. after credential or model updates)."""
    with ai_portfolio_fetch_lock:
        ai_portfolio_result_cache.clear()
        ai_portfolio_token_results.clear()
        ai_portfolio_result_provider_sigs.clear()
        # In-flight holders were started under the previous credentials/model;
        # drop them so a post-change request cannot join one and receive the
        # stale provider's portfolio. Each job only removes/caches its own
        # holder (identity-checked in its finally block). The pre-clear key set
        # still decides which tokens count as active for the delivered flag.
        active_inflight_keys = set(ai_portfolio_fetch_inflight)
        ai_portfolio_fetch_inflight.clear()
        for tok in list(ai_portfolio_token_records):
            record = ai_portfolio_token_records.get(tok)
            if record is None:
                continue
            fp, delivered = record
            if not delivered:
                tok_inflight_key = f"{fp[0]}:{fp[1]}:{fp[2]}" if len(fp) == 3 else ""
                if not tok_inflight_key or tok_inflight_key not in active_inflight_keys:
                    ai_portfolio_token_records[tok] = (fp, True)


def _extract_ai_request_token(data: dict[str, Any]) -> str | None:
    raw_token = data.get("request_token")
    if isinstance(raw_token, str):
        stripped = raw_token.strip()
        if stripped:
            return stripped
    return None


def _claim_ai_portfolio_token_locked(
    req_token: str | None, req_fingerprint: tuple[str, str, str]
) -> bool:
    """Record/validate ``req_token`` under ``ai_portfolio_fetch_lock``. Returns True on conflict."""
    if req_token is None:
        return False
    existing_record = ai_portfolio_token_records.get(req_token)
    if existing_record is not None and existing_record[0] != req_fingerprint:
        return True
    ai_portfolio_token_records[req_token] = (
        req_fingerprint,
        existing_record[1] if existing_record is not None else False,
    )
    return False


def _token_conflict_response() -> tuple[Any, int]:
    return error_response(
        ErrorCode.INVALID_INPUT,
        details={
            "reason": "request_token は別のリクエストで使用中です。新しいトークンで再試行してください。",
            "fields": ["request_token"],
        },
        status_code=409,
    )

def _get_conversation_scope(data: dict[str, Any] | None = None) -> str:
    """Return a validated conversation scope token for AI portfolio operations."""
    return resolve_conversation_scope(data)


def _invalidate_ai_portfolio_result_cache(*targets: Any) -> None:
    """Evict cached AI portfolio results whose target segment matches any token in *targets*."""
    tokens = {str(t) for t in targets if isinstance(t, str) and t}
    if not tokens:
        return
    with ai_portfolio_fetch_lock:
        keys_to_pop = []
        for k in list(ai_portfolio_result_cache):
            parts = k.split(":", 2)
            key_target = parts[2] if len(parts) == 3 else (parts[1] if len(parts) == 2 else "")
            if key_target in tokens:
                keys_to_pop.append(k)
        for k in keys_to_pop:
            ai_portfolio_result_cache.pop(k, None)
            ai_portfolio_result_provider_sigs.pop(k, None)
        for tk in list(ai_portfolio_token_results):
            parts = tk.split(":", 3)
            key_target = parts[2] if len(parts) >= 3 else ""
            if key_target in tokens:
                ai_portfolio_token_results.pop(tk, None)
        for tok in list(ai_portfolio_token_records):
            record = ai_portfolio_token_records.get(tok)
            if record is None:
                continue
            fp, delivered = record
            if not delivered and len(fp) == 3 and fp[2] in tokens:
                tok_inflight_key = f"{fp[0]}:{fp[1]}:{fp[2]}"
                if tok_inflight_key not in ai_portfolio_fetch_inflight:
                    ai_portfolio_token_records[tok] = (fp, True)


@ai_portfolio_bp.route("/api/ai-portfolio", methods=["GET"])
@rate_limit(max_requests=60, window_seconds=60)
def api_get_ai_portfolios() -> Any:
    """AIポートフォリオ一覧（プリセットおよび保存済みカスタムテーマ）を取得"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    try:
        saved = load_saved_ai_portfolios(strict=True)
    except PortfolioStorageError as exc:
        # P-09: a corrupt/undecryptable saved-portfolio store must surface as
        # an explicit 503, not as an empty list that looks like every saved
        # portfolio was deleted. Generation/deletion already fail closed.
        return _portfolio_storage_error_response(
            exc,
            "list_saved",
            "保存済みポートフォリオを読み込めませんでした。しばらくしてから再試行してください。",
        )
    return ok_response(
        {
            "presets": DEFAULT_PRESET_CONFIGS,
            "saved": saved,
        }
    )


# Polling a long-running generation must not be charged as new work: the UI
# re-POSTs the same operation every few seconds, which would otherwise exhaust
# this budget (20/min) while the job is still running and surface a 429 before
# the generation finishes. ``skip_polling_duplicates`` recognises repeated
# ``request_token`` values as polls of one operation (the same mechanism used by
# /api/chat and /api/analyze-v2).
@ai_portfolio_bp.route("/api/ai-portfolio/generate", methods=["POST"])
@rate_limit(max_requests=20, window_seconds=60, skip_polling_duplicates=True)
def api_generate_ai_portfolio() -> Any:
    """テーマに基づいてAIポートフォリオを生成"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    data = _parse_json_request()
    if data is None or not isinstance(data, dict):
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    theme, err = _parse_ai_generate_request(data)
    if err is not None:
        return err
    if theme is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "themeが無効です"}, status_code=400
        )

    api_key = extract_api_key(request)
    # A missing key intentionally falls through to the service's deterministic
    # fallback portfolio; AI-portfolio generation is usable without an LLM.

    conversation_scope = _get_conversation_scope(data)
    req_token = _extract_ai_request_token(data)
    req_fingerprint = ("generate", conversation_scope, theme)
    inflight_key = f"generate:{conversation_scope}:{theme}"
    current_sig = _current_ai_portfolio_provider_sig(api_key)
    # M28 sibling (2026-11-07 review): cache read + inflight claim in ONE
    # critical section — a poll landing between the job's inflight-pop and
    # cache-write otherwise launched a duplicate paid generation job.
    result_holder: FetchJob | None = None
    already_fetching = False
    token_conflict = False
    cached = None
    with ai_portfolio_fetch_lock:
        token_conflict = _claim_ai_portfolio_token_locked(req_token, req_fingerprint)
        if not token_conflict:
            cached = ai_portfolio_result_cache.get(inflight_key)
            stored_sig = ai_portfolio_result_provider_sigs.get(inflight_key)
            if cached is not None and stored_sig is not None and stored_sig != current_sig:
                ai_portfolio_result_cache.pop(inflight_key, None)
                ai_portfolio_result_provider_sigs.pop(inflight_key, None)
                cached = None
            if cached is not None:
                _cached_ts, cached_result, cached_err = cached
            if cached is None and inflight_key in ai_portfolio_fetch_inflight:
                result_holder = ai_portfolio_fetch_inflight[inflight_key]
                already_fetching = True
            elif cached is None:
                new_result_holder: FetchJob = {
                    "result": None,
                    "error": None,
                    "done": threading.Event(),
                    "step": "generating",
                    "start_time": time.time(),
                    "start_mono": time.monotonic(),
                    "message": f"AIポートフォリオ（テーマ: {theme}）を生成中...",
                }
                ai_portfolio_fetch_inflight[inflight_key] = new_result_holder
                result_holder = new_result_holder
                already_fetching = False
    if token_conflict:
        return _token_conflict_response()
    if cached is not None:
        _cached_ts2, cached_result, cached_err = cached
        if cached_err is not None:
            with ai_portfolio_fetch_lock:
                ai_portfolio_result_cache.pop(inflight_key, None)
                ai_portfolio_result_provider_sigs.pop(inflight_key, None)
                if req_token is not None:
                    ai_portfolio_token_records[req_token] = (req_fingerprint, True)
            return _ai_portfolio_error_response(cached_err, g)
        if cached_result is not None:
            return ok_response({"portfolio": cached_result})
        with ai_portfolio_fetch_lock:
            ai_portfolio_result_cache.pop(inflight_key, None)
            ai_portfolio_result_provider_sigs.pop(inflight_key, None)
            if req_token is not None:
                ai_portfolio_token_records[req_token] = (req_fingerprint, True)
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "AIポートフォリオの生成結果が空でした。再試行してください。"},
            status_code=500,
        )
    if result_holder is None:
        # Unreachable: every cached branch returned above and the miss paths
        # assigned a holder; fail honestly instead of de-referencing None.
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "AIポートフォリオ生成の状態を確認できませんでした。再試行してください。"},
            status_code=500,
        )

    req_id = getattr(g, "request_id", "-")
    if not already_fetching:

        def _run_ai_portfolio_job() -> None:
            current_app.logger.info(
                "Starting background AI portfolio generation job id=%s theme=%s",
                req_id,
                sanitize_upstream_log_message(theme),
            )
            try:
                res = generate_ai_portfolio_by_theme(theme, api_key=api_key)
                if not isinstance(res, dict) or not res:
                    raise ValueError("AIポートフォリオの生成結果が空でした")
                result_holder["result"] = res
                result_holder["step"] = "done"
                result_holder["message"] = "AIポートフォリオの生成が完了しました"
            except Exception as exc:
                current_app.logger.exception(
                    "AI portfolio generate job failed id=%s theme=%s",
                    req_id,
                    sanitize_upstream_log_message(theme),
                )
                result_holder["error"] = exc
                result_holder["step"] = "error"
                result_holder["message"] = "AIポートフォリオ生成中にエラーが発生しました"
            finally:
                with ai_portfolio_fetch_lock:
                    # Only the holder that still owns the inflight slot may
                    # pop it / write its result: a credential change clears
                    # the slot and a newer job may already own it.
                    owns_slot = ai_portfolio_fetch_inflight.get(inflight_key) is result_holder
                    if owns_slot:
                        ai_portfolio_fetch_inflight.pop(inflight_key, None)
                    # P-07: credentials/model may have changed while this job
                    # ran (which clears the caches). Re-check the provider
                    # signature before writing back, otherwise the stale
                    # result is resurrected for up to the cache TTL.
                    latest_sig = _current_ai_portfolio_provider_sig(api_key)
                    if owns_slot and latest_sig == current_sig:
                        ai_portfolio_result_cache[inflight_key] = (
                            time.time(),
                            result_holder["result"],
                            result_holder["error"],
                        )
                        ai_portfolio_result_provider_sigs[inflight_key] = current_sig
                result_holder["done"].set()

        submit_err = _submit_ai_portfolio_job(
            inflight_key,
            result_holder,
            req_token,
            _run_ai_portfolio_job,
            job_label="AI portfolio",
        )
        if submit_err is not None:
            return submit_err

    finished = result_holder["done"].wait(timeout=3.0)
    if not finished:
        elapsed = _ai_portfolio_job_elapsed_sec(result_holder)
        return ok_response({
            "fetching": True,
            "step": result_holder.get("step", "generating"),
            "message": result_holder.get("message", "AIポートフォリオを生成中..."),
            "elapsed_sec": elapsed,
        })

    if result_holder["error"] is not None:
        with ai_portfolio_fetch_lock:
            ai_portfolio_result_cache.pop(inflight_key, None)
            ai_portfolio_result_provider_sigs.pop(inflight_key, None)
            if req_token is not None:
                ai_portfolio_token_records[req_token] = (req_fingerprint, True)
        return _ai_portfolio_error_response(result_holder["error"], g)

    if result_holder["result"] is None:
        with ai_portfolio_fetch_lock:
            ai_portfolio_result_cache.pop(inflight_key, None)
            ai_portfolio_result_provider_sigs.pop(inflight_key, None)
            if req_token is not None:
                ai_portfolio_token_records[req_token] = (req_fingerprint, True)
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "AIポートフォリオの生成結果が空でした。再試行してください。"},
            status_code=500,
        )

    return ok_response({"portfolio": result_holder["result"]})


@ai_portfolio_bp.route("/api/ai-portfolio/rebalance", methods=["POST"])
@rate_limit(max_requests=20, window_seconds=60, skip_polling_duplicates=True)
def api_rebalance_ai_portfolio() -> Any:
    """指定されたAIポートフォリオのリバランス（再評価）を実行"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    data = _parse_json_request()
    if data is None or not isinstance(data, dict):
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    theme, err = _parse_ai_rebalance_request(data)
    if err is not None:
        return err
    if theme is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "themeが無効です"}, status_code=400
        )

    api_key = extract_api_key(request)
    # Missing key falls through to the service's fallback path (see generate).

    conversation_scope = _get_conversation_scope(data)
    req_token = _extract_ai_request_token(data)
    req_fingerprint = ("rebalance", conversation_scope, theme)
    inflight_key = f"rebalance:{conversation_scope}:{theme}"
    current_sig = _current_ai_portfolio_provider_sig(api_key)
    # M28 sibling: cache drain + inflight claim in ONE critical section (see
    # the generate path above).
    result_holder: FetchJob | None = None
    already_fetching = False
    token_conflict = False
    cached = None
    with ai_portfolio_fetch_lock:
        token_conflict = _claim_ai_portfolio_token_locked(req_token, req_fingerprint)
        if not token_conflict:
            stored_sig = ai_portfolio_result_provider_sigs.pop(inflight_key, None)
            raw_cached = ai_portfolio_result_cache.pop(inflight_key, None)
            token_cached = (
                ai_portfolio_token_results.pop(f"{inflight_key}:{req_token}", None)
                if req_token is not None
                else None
            )
            candidate_cached = token_cached if token_cached is not None else raw_cached
            if candidate_cached is not None and (stored_sig is None or stored_sig == current_sig):
                cached = candidate_cached
            if cached is not None and req_token is not None:
                ai_portfolio_token_records[req_token] = (req_fingerprint, True)
            if cached is None and inflight_key in ai_portfolio_fetch_inflight:
                existing_holder = ai_portfolio_fetch_inflight[inflight_key]
                result_holder = existing_holder
                already_fetching = True
                if existing_holder is not None and req_token is not None:
                    toks = existing_holder.get("tokens")
                    if isinstance(toks, set):
                        toks.add(req_token)
                    else:
                        existing_holder["tokens"] = {req_token}
            elif cached is None:
                new_result_holder: FetchJob = {
                    "result": None,
                    "error": None,
                    "done": threading.Event(),
                    "step": "rebalancing",
                    "start_time": time.time(),
                    "start_mono": time.monotonic(),
                    "message": f"AIポートフォリオ（テーマ: {theme}）をリバランス中...",
                    "tokens": {req_token} if req_token is not None else set(),
                }
                ai_portfolio_fetch_inflight[inflight_key] = new_result_holder
                result_holder = new_result_holder
                already_fetching = False
    if token_conflict:
        return _token_conflict_response()
    if cached is not None:
        _cached_ts, cached_result, cached_err = cached
        if cached_err is not None:
            return _ai_portfolio_error_response(
                cached_err, g, default_reason="AI ポートフォリオのリバランスに失敗しました"
            )
        if cached_result is not None:
            return ok_response(
                {"portfolio": cached_result, "message": "リバランスが完了しました"}
            )
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "AIポートフォリオリバランスの結果が空でした。再試行してください。"},
            status_code=500,
        )
    if result_holder is None:
        # Unreachable: every cached branch returned above; fail honestly.
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "AIポートフォリオリバランスの状態を確認できませんでした。再試行してください。"},
            status_code=500,
        )

    req_id = getattr(g, "request_id", "-")
    if not already_fetching:

        def _run_ai_rebalance_job() -> None:
            current_app.logger.info(
                "Starting background AI portfolio rebalance job id=%s theme=%s",
                req_id,
                sanitize_upstream_log_message(theme),
            )
            try:
                res = generate_ai_portfolio_by_theme(theme, force_rebalance=True, api_key=api_key)
                if not isinstance(res, dict) or not res:
                    raise ValueError("AIポートフォリオリバランスの結果が空でした")
                result_holder["result"] = res
                result_holder["step"] = "done"
                result_holder["message"] = "リバランスが完了しました"
            except Exception as exc:
                current_app.logger.exception(
                    "AI portfolio rebalance job failed id=%s theme=%s",
                    req_id,
                    sanitize_upstream_log_message(theme),
                )
                result_holder["error"] = exc
                result_holder["step"] = "error"
                result_holder["message"] = "AIリバランス中にエラーが発生しました"
            finally:
                with ai_portfolio_fetch_lock:
                    # P-07: see _run_ai_portfolio_job — do not resurrect a
                    # stale-signature result after a credential/model change
                    # cleared the caches while this job was running, and never
                    # clobber a newer holder that took the slot after it.
                    owns_slot = ai_portfolio_fetch_inflight.get(inflight_key) is result_holder
                    if owns_slot:
                        ai_portfolio_fetch_inflight.pop(inflight_key, None)
                    latest_sig = _current_ai_portfolio_provider_sig(api_key)
                    if owns_slot and latest_sig == current_sig:
                        entry_ts = time.time()
                        entry = (
                            entry_ts,
                            result_holder["result"],
                            result_holder["error"],
                        )
                        ai_portfolio_result_cache[inflight_key] = entry
                        ai_portfolio_result_provider_sigs[inflight_key] = current_sig
                        for tok in list(result_holder.get("tokens") or ()):
                            ai_portfolio_token_results[f"{inflight_key}:{tok}"] = entry
                        if result_holder["error"] is None and result_holder["result"] is not None:
                            generate_key = f"generate:{conversation_scope}:{theme}"
                            ai_portfolio_result_cache[generate_key] = (
                                entry_ts,
                                result_holder["result"],
                                None,
                            )
                            ai_portfolio_result_provider_sigs[generate_key] = current_sig
                result_holder["done"].set()

        submit_err = _submit_ai_portfolio_job(
            inflight_key,
            result_holder,
            req_token,
            _run_ai_rebalance_job,
            job_label="AI rebalance",
        )
        if submit_err is not None:
            return submit_err

    finished = result_holder["done"].wait(timeout=3.0)
    if not finished:
        elapsed = _ai_portfolio_job_elapsed_sec(result_holder)
        return ok_response({
            "fetching": True,
            "step": result_holder.get("step", "rebalancing"),
            "message": result_holder.get("message", "AIポートフォリオをリバランス中..."),
            "elapsed_sec": elapsed,
        })

    with ai_portfolio_fetch_lock:
        ai_portfolio_result_cache.pop(inflight_key, None)
        ai_portfolio_result_provider_sigs.pop(inflight_key, None)
        if req_token is not None:
            ai_portfolio_token_results.pop(f"{inflight_key}:{req_token}", None)
            ai_portfolio_token_records[req_token] = (req_fingerprint, True)

    if result_holder["error"] is not None:
        return _ai_portfolio_error_response(
            result_holder["error"], g, default_reason="AI ポートフォリオのリバランスに失敗しました"
        )

    if result_holder["result"] is None:
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "AIポートフォリオリバランスの結果が空でした。再試行してください。"},
            status_code=500,
        )

    return ok_response(
        {"portfolio": result_holder["result"], "message": "リバランスが完了しました"}
    )


@ai_portfolio_bp.route("/api/ai-portfolio/save", methods=["POST"])
@rate_limit(max_requests=20, window_seconds=60)
def api_save_ai_portfolio() -> Any:
    """カスタムAIポートフォリオを永続化保存"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    data = _parse_json_request()
    if data is None or not isinstance(data, dict):
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    save_req, err = _parse_ai_save_request(data)
    if err is not None:
        return err
    if save_req is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "無効なポートフォリオデータです"},
            status_code=400,
        )
    portfolio = dict(save_req.portfolio)
    if save_req.theme and not (
        isinstance(portfolio.get("theme"), str) and portfolio["theme"].strip()
    ):
        portfolio["theme"] = save_req.theme
    if save_req.name and not (
        isinstance(portfolio.get("title"), str) and portfolio["title"].strip()
    ):
        portfolio["title"] = save_req.name

    canonical_portfolio = sanitize_ai_portfolio(portfolio)
    if not canonical_portfolio.get("title"):
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "無効なポートフォリオデータです（タイトルがありません）"},
            status_code=400,
        )
    if not canonical_portfolio.get("items"):
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "有効な銘柄データがありません"},
            status_code=400,
        )

    try:
        success = save_custom_ai_portfolio(canonical_portfolio)
    except PortfolioStorageError as exc:
        return _portfolio_storage_error_response(
            exc,
            "save",
            "ポートフォリオの保存に失敗しました。しばらくしてから再試行してください。",
        )
    if not success:
        return error_response(
            ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": "保存に失敗しました"},
            status_code=500,
        )

    target_id = canonical_portfolio.get("id")
    target_theme = canonical_portfolio.get("theme")
    _invalidate_ai_portfolio_result_cache(target_id, target_theme)

    return ok_response({"portfolio": canonical_portfolio})


@ai_portfolio_bp.route("/api/ai-portfolio/custom", methods=["DELETE", "POST"])
@rate_limit(max_requests=20, window_seconds=60)
def api_delete_ai_portfolio() -> Any:
    """保存済みカスタムAIポートフォリオを削除"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    data = _parse_json_request()
    if data is None or not isinstance(data, dict):
        id_from_args = request.args.get("id")
        if id_from_args is not None:
            data = {"id": id_from_args}
        else:
            return error_response(
                ErrorCode.MALFORMED_INPUT,
                details={"reason": "JSON形式が不正です"},
                status_code=400,
            )
    elif "id" not in data or data.get("id") is None:
        id_from_args = request.args.get("id")
        if id_from_args is not None:
            data = dict(data)
            data["id"] = id_from_args

    portfolio_id, err = _parse_ai_delete_request(data)
    if err is not None:
        return err
    if portfolio_id is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "idが無効です"}, status_code=400
        )


    # Resolve the theme BEFORE deletion so the generate-result cache can be
    # invalidated for both the id-keyed and theme-keyed entries; after deletion
    # the theme would no longer be recoverable and a stale generate cache
    # (300s TTL) would resurrect the deleted portfolio.
    deleted_theme: str | None = None
    try:
        for saved in load_saved_ai_portfolios():
            if isinstance(saved, dict) and saved.get("id") == portfolio_id:
                theme_val = saved.get("theme")
                if isinstance(theme_val, str) and theme_val.strip():
                    deleted_theme = theme_val.strip()
                break
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Failed to resolve theme before AI portfolio delete: %s", exc)
    try:
        success = delete_custom_ai_portfolio(portfolio_id)
    except PortfolioStorageError as exc:
        return _portfolio_storage_error_response(
            exc,
            "delete",
            "ポートフォリオの削除に失敗しました。しばらくしてから再試行してください。",
        )
    if not success:
        return error_response(
            ErrorCode.NOT_FOUND,
            details={"reason": "対象ポートフォリオが見つかりません"},
            status_code=404,
        )

    _invalidate_ai_portfolio_result_cache(portfolio_id, deleted_theme)

    return ok_response({"id": portfolio_id})


@ai_portfolio_bp.route("/api/ai-portfolio/copy-to-my", methods=["POST"])
@rate_limit(max_requests=20, window_seconds=60)
def api_copy_ai_portfolio_to_my() -> Any:
    """AIポートフォリオの構成銘柄をユーザーのマイポートフォリオへ複製"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    data = _parse_json_request()
    if data is None or not isinstance(data, dict):
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    parsed_copy, copy_error = _parse_ai_copy_to_my_request(data)
    if copy_error is not None:
        return copy_error
    if parsed_copy is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "無効なポートフォリオデータです"},
            status_code=400,
        )

    custom_names: dict[tuple[str, str], str] = {}
    raw_items = data.get("items")
    if isinstance(raw_items, list):
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            item_market = str(raw_item.get("market") or "us").strip().lower() or "us"
            if item_market not in ("us", "jp"):
                continue
            item_symbol = normalize_symbol_for_market(raw_item.get("symbol"), item_market)
            cleaned_name = _clean_copy_stock_name(raw_item.get("name"), max_len=MAX_STOCK_NAME_LENGTH)
            if item_symbol and cleaned_name:
                custom_names[(item_symbol, item_market)] = cleaned_name

    parsed_items: list[tuple[str, str, float, float]] = []
    raw_validated_items: list[tuple[str, str, float, float]] = parsed_copy
    total_weight_pct = sum(weight for _, _, _, weight in raw_validated_items)
    stale_warning: str | None = None

    has_us_items = any(m == "us" for _, m, _, _ in raw_validated_items)
    resolved_usdjpy_rate = DEFAULT_USDJPY_RATE
    if has_us_items:
        rate_is_valid = True
        raw_rate, raw_ts = app_state.market.get_usdjpy_rate_snapshot()
        if is_bool_like(raw_rate):
            resolved_usdjpy_rate = DEFAULT_USDJPY_RATE
            rate_is_valid = False
        else:
            try:
                resolved_usdjpy_rate = float(raw_rate)
            except (TypeError, ValueError, OverflowError):
                resolved_usdjpy_rate = DEFAULT_USDJPY_RATE
                rate_is_valid = False
        if not math.isfinite(resolved_usdjpy_rate) or resolved_usdjpy_rate <= 0:
            resolved_usdjpy_rate = DEFAULT_USDJPY_RATE
            rate_is_valid = False
        if is_bool_like(raw_ts):
            usdjpy_rate_ts = 0.0
        else:
            try:
                usdjpy_rate_ts = float(raw_ts or 0.0)
            except (TypeError, ValueError, OverflowError):
                usdjpy_rate_ts = 0.0
        now = time.time()
        is_stale = (
            not rate_is_valid
            or not math.isfinite(usdjpy_rate_ts)
            or usdjpy_rate_ts <= 0.0
            or usdjpy_rate_ts > now + 300.0
            or (now - usdjpy_rate_ts) > 24 * 3600
        )

        if is_stale:
            try:
                resolved_fx, is_est = get_current_usdjpy_rate(default_rate=DEFAULT_USDJPY_RATE)
                valid_resolved = (
                    isinstance(resolved_fx, (int, float))
                    and not is_bool_like(resolved_fx)
                    and math.isfinite(resolved_fx)
                    and resolved_fx > 0
                )
                safe_fx = float(resolved_fx) if valid_resolved else DEFAULT_USDJPY_RATE
                if not is_est and valid_resolved:
                    is_stale = False
                    resolved_usdjpy_rate, usdjpy_rate_ts = app_state.market.update_usdjpy_rate(
                        safe_fx, ts=now
                    )
                else:
                    # Keep the rate visibly stale whenever resolution fell back to
                    # an estimate/default so subsequent requests do not treat it as
                    # a verified live FX timestamp and suppress stale_warning.
                    preserve_stale_ts = (
                        rate_is_valid
                        and math.isfinite(usdjpy_rate_ts)
                        and 0.0 < usdjpy_rate_ts <= now + 300.0
                        and (now - usdjpy_rate_ts) > 24 * 3600
                    )
                    fallback_ts = usdjpy_rate_ts if preserve_stale_ts else 0.0
                    resolved_usdjpy_rate, _ = app_state.market.update_usdjpy_rate(
                        safe_fx, ts=fallback_ts
                    )
            except Exception as fx_exc:
                current_app.logger.debug("Failed to dynamically resolve USDJPY rate: %s", fx_exc)

        if is_stale:
            stale_warning = (
                f"ドル円為替レートの更新日時が古いか確認できません（デフォルトレート 1ドル={resolved_usdjpy_rate:.1f}円 を適用しました）。"
                "最新データでの再計算をお勧めします。"
            )

    norm_divisor = max(100.0, total_weight_pct)
    for idx, (symbol, market, target_price, weight_pct) in enumerate(raw_validated_items):
        allocated_val = VIRTUAL_INITIAL_CAPITAL_JPY * (weight_pct / norm_divisor)
        if market == "us":
            allocated_val_usd = allocated_val / resolved_usdjpy_rate
            raw_shares = allocated_val_usd / target_price
        else:
            raw_shares = allocated_val / target_price

        if not math.isfinite(raw_shares) or raw_shares > PORTFOLIO_SHARES_MAX + 0.01:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": f"items[{idx}] の計算株数が上限（{PORTFOLIO_SHARES_MAX:,.0f}）を超過しています"
                },
                status_code=400,
            )

        shares = float(Decimal(str(raw_shares)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))
        if shares < 0.01:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": f"items[{idx}] の割当額では最小株数（0.01株）を購入できません"},
                status_code=400,
            )

        if shares > PORTFOLIO_SHARES_MAX:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": f"items[{idx}] の計算株数が上限（{PORTFOLIO_SHARES_MAX:,.0f}）を超過しています"
                },
                status_code=400,
            )
        parsed_items.append((symbol, market, target_price, shares))

    added_count = 0
    skipped_symbols: list[str] = []
    added_symbols: list[tuple[str, str, float, float, float | None, str]] = []
    # API-7: remember the exact holding dicts this request wrote so the
    # rollback below can be conditional on the write still being ours.
    written_entries: list[tuple[str, str, dict[str, Any]]] = []
    default_names_by_market = {mkt: _default_stock_names(mkt) for mkt in ("us", "jp")}
    with _common._user_stocks_mutation_lock():
        with app_state.market.user_stocks_lock:
            rev_before = app_state.market.user_stocks_rev
            new_by_market: dict[str, int] = {}
            for symbol, market, _target, _shares in parsed_items:
                capacity_container = _get_stock_container(market)
                if capacity_container is None:
                    continue
                aliases = _stored_symbol_aliases(symbol, market)
                if any(alias in capacity_container for alias in aliases):
                    continue
                defaults = default_names_by_market.get(market, {})
                if any(alias in defaults for alias in aliases):
                    continue
                new_by_market[market] = new_by_market.get(market, 0) + 1
            for market, new_count in new_by_market.items():
                if not _watchlist_has_capacity(market, extra=new_count):
                    return _watchlist_capacity_error(market)

            for symbol, market, target_price, shares in parsed_items:
                container = _get_stock_container(market)
                if container is None:
                    continue
                if any(alias in container for alias in _stored_symbol_aliases(symbol, market)):
                    skipped_symbols.append(f"{symbol} ({market})")
                    continue
                resolved_name = (
                    default_names_by_market.get(market, {}).get(symbol)
                    or custom_names.get((symbol, market))
                    or _stock_display_name(symbol, market)
                )
                holding_entry: dict[str, Any] = {
                    "name": resolved_name,
                    "shares": shares,
                    "avg_price": target_price,
                }
                avg_fx_val = resolved_usdjpy_rate if market == "us" else None
                if avg_fx_val is not None:
                    holding_entry["avg_fx_rate"] = avg_fx_val
                container[symbol] = holding_entry
                # Freeze the value this request wrote. A concurrent portfolio
                # update mutates the same holding dict in place, so comparing the
                # live object would still match and the rollback would delete the
                # other request's already-persisted update.
                written_entries.append((symbol, market, copy.deepcopy(holding_entry)))
                added_symbols.append((symbol, market, target_price, shares, avg_fx_val, resolved_name))
                added_count += 1

        if added_count > 0:
            try:
                save_user_stocks()
            except UserStocksPersistError as exc:
                logger.warning("save_user_stocks during copy-to-my: %s", exc)
                reload_persisted = False
                with app_state.market.user_stocks_lock:
                    # API-7: conditional rollback — only remove entries this
                    # request wrote that no concurrent mutation has replaced.
                    if app_state.market.user_stocks_rev == rev_before:
                        for sym, mkt, written_entry in written_entries:
                            container = _get_stock_container(mkt)
                            if container is not None and container.get(sym) == written_entry:
                                container.pop(sym, None)
                    else:
                        reload_persisted = True
                if reload_persisted:
                    try:
                        load_user_stocks(force=True)
                    except Exception as reload_exc:
                        logger.warning(
                            "Failed to reload user stocks after copy-to-my rollback: %s", reload_exc
                        )
                return error_response(
                    ErrorCode.FILE_ERROR,
                    details={"reason": "銘柄設定の保存に失敗しました。再試行してください。"},
                    status_code=503,
                )

        if added_symbols:
            for sym, mkt, target_price, shares, fx_rate, resolved_name in added_symbols:
                invalidate_stock_caches(sym)
                ensure_stock_placeholder_in_caches(
                    sym,
                    resolved_name,
                    mkt,
                    shares=shares,
                    avg_price=target_price,
                    avg_fx_rate=fx_rate,
                )

            for sym, mkt, *_rest in added_symbols:
                _common._sync_realtime_symbol(sym, mkt, register=True)

            _common._announce_watchlist_state()
    if added_symbols:
        schedule_sync_all_stocks_now()

    message = f"{added_count} 銘柄をマイポートフォリオに反映しました"
    if skipped_symbols:
        message += f"（既存保有のためスキップ: {', '.join(skipped_symbols[:5])}）"
    payload: dict = {
        "ok": True,
        "added_count": added_count,
        "skipped": skipped_symbols,
        "message": message,
    }
    if stale_warning:
        payload["stale_warning"] = stale_warning
    return ok_response(payload)
