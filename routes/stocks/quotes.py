# routes/stocks/quotes.py
"""Stock quotes, indices, history, search, and details endpoints."""

from __future__ import annotations

import logging
import queue
from datetime import UTC, datetime
from typing import Any

import requests
from flask import Blueprint, current_app, jsonify, request

from app_bg import schedule_sync_all_stocks_now
from app_state import app_state
from constants import (
    CACHE_DURATION_SEARCH,
    HISTORY_CACHE_DURATION_CLOSED,
    HISTORY_CACHE_DURATION_CLOSED_LONG,
    HISTORY_CACHE_DURATION_OPEN,
    HISTORY_CACHE_DURATION_OPEN_LONG,
    HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
    HISTORY_CIRCUIT_BREAKER_THRESHOLD,
    NEGATIVE_CACHE_TTL,
)
from error_codes import ErrorCode, get_error_message
from route_helpers import (
    _parse_stock_details_request,
    _parse_stock_history_request,
    rate_limit,
    sanitize_client_upstream_text,
    sanitize_upstream_log_message,
)
from routes.stocks.common import (
    is_market_open,
    require_trusted_or_admin,
    resolve_indices_for_response,
    resolve_stocks_for_response,
)
from services.stock_service import fetch_history_async_task
from utils.caching import (
    CACHE_FETCHING,
    _get_cached_value_if_present,
    clear_cache_key,
    get_cached,
)
from utils.env_helpers import _env_bool as _stocks_env_bool
from utils.normalization import (
    history_circuit_key,
    normalize_optional_number,
    sanitize_history_payload,
)
from utils.stock_payload import (
    _wait_for_initial_market_snapshot,
    error_response,
    fetch_stock_info_async,
    ok_response,
)
from utils.text_utils import _short_text

logger = logging.getLogger(__name__)

# Standard envelope keys owned by ``error_response()``. A cached history
# payload is merged into ``extra_fields`` for backward compatibility, but it
# must not overwrite the canonical error envelope: when the stored
# ``error_code`` is not a valid ErrorCode the route falls back to
# FETCH_FAILED/API_RATE_LIMITED, and re-merging the raw value made ``code``
# and ``error_code`` disagree (and exposed a non-enum numeric code).
_HISTORY_ENVELOPE_RESERVED_KEYS = frozenset(
    {"error", "ok", "error_flag", "success", "code", "error_code", "message", "details"}
)

quotes_bp = Blueprint("quotes", __name__)


def _submit_async_info_fetch(symbol: str) -> str:
    """Offload a stock-info fetch to data_executor (see H-2).

    Returns ``"submitted"``, ``"inflight"``, or ``"failed"``.
    """
    info_key = f"info_{symbol}"
    with app_state.info_fetch_lock:
        if info_key in app_state.info_fetch_inflight:
            return "inflight"
        app_state.info_fetch_inflight.add(info_key)
    try:
        future = app_state.execution.data_executor.submit(_run_async_info_fetch, symbol)

        def _handle_cancelled_info_fetch(done_future: Any) -> None:
            # A queued future can be cancelled during executor shutdown; its
            # task finally never runs, so the submitter must release the claim.
            if not done_future.cancelled():
                return
            with app_state.info_fetch_lock:
                app_state.info_fetch_inflight.discard(info_key)

        future.add_done_callback(_handle_cancelled_info_fetch)
        return "submitted"
    except Exception as exc:
        current_app.logger.warning("Failed to submit info fetch symbol=%s: %s", symbol, exc)
        with app_state.info_fetch_lock:
            app_state.info_fetch_inflight.discard(info_key)
        return "failed"


def _run_async_info_fetch(symbol: str) -> None:
    try:
        fetch_stock_info_async(symbol)
    finally:
        with app_state.info_fetch_lock:
            app_state.info_fetch_inflight.discard(f"info_{symbol}")


def _submit_async_history_fetch(
    cache_key: str,
    symbol: str,
    market: str,
    period: str,
    duration: int,
    log_label: str = "",
    interval: str = "auto",
    probe: bool = False,
    *,
    raise_on_error: bool = False,
) -> bool:
    """バックグラウンドexecutorに履歴データ非同期フェッチを送信する共通ヘルパー。"""
    with app_state.history_fetch_lock:
        if cache_key in app_state.history_fetch_inflight:
            return False
        app_state.history_fetch_inflight.add(cache_key)

    try:
        future = app_state.execution.data_executor.submit(
            fetch_history_async_task,
            symbol,
            market,
            period,
            cache_key,
            duration,
            interval=interval,
            probe=probe,
        )
        circuit_key = history_circuit_key(symbol, market) if probe else None

        def _handle_cancelled_fetch(done_future: Any) -> None:
            if not done_future.cancelled():
                return
            # A cancelled job never reaches fetch_history_async_task's
            # finally block. Every submitted future owns the inflight claim,
            # so release it for normal jobs too; only probes additionally
            # report the failed recovery attempt to the circuit breaker.
            if circuit_key is not None:
                app_state.market.report_circuit_result(
                    "yfinance_history",
                    success=False,
                    symbol=circuit_key,
                    threshold=HISTORY_CIRCUIT_BREAKER_THRESHOLD,
                    open_sec=HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
                )
            with app_state.history_fetch_lock:
                app_state.history_fetch_inflight.discard(cache_key)

        future.add_done_callback(_handle_cancelled_fetch)
        if log_label:
            logger.info("Async history fetch submitted: %s key=%s", log_label, cache_key)
        return True
    except queue.Full:
        with app_state.history_fetch_lock:
            app_state.history_fetch_inflight.discard(cache_key)
        raise
    except Exception as exc:
        with app_state.history_fetch_lock:
            app_state.history_fetch_inflight.discard(cache_key)
        logger.warning(
            "Failed to submit async history fetch %s symbol=%s: %s",
            log_label,
            symbol,
            exc,
        )
        if raise_on_error:
            raise
        return False


def _stocks_is_testing() -> bool:
    """Return True only for explicit test-mode flags (not MNS_SKIP_BOOTSTRAP)."""
    if _stocks_env_bool("MNS_TESTING") or _stocks_env_bool("TESTING"):
        return True
    try:
        return bool(current_app.config.get("TESTING"))
    except RuntimeError:
        return False


@quotes_bp.route("/api/indices")
@rate_limit(max_requests=60, window_seconds=60)
def api_indices() -> Any:
    """指数データAPIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)
    force = (request.args.get("force") or "").strip().lower() in ("true", "1", "yes")
    if force:
        schedule_sync_all_stocks_now(force=True)
    # Mirror /api/stocks: when bootstrap is intentionally skipped the initial
    # sync never starts, so waiting 6s for a snapshot would hold a worker for
    # every indices poll and never produce data.
    if (
        _stocks_env_bool("MNS_SKIP_BOOTSTRAP")
        and not app_state.bootstrap_ready.is_set()
        and not _stocks_is_testing()
    ):
        return ok_response({"fetching": True})
    with app_state.cache.sse_data_lock:
        data = resolve_indices_for_response()
    if not data:
        _wait_for_initial_market_snapshot("indices", timeout_sec=6.0)
        with app_state.cache.sse_data_lock:
            data = resolve_indices_for_response()
    if not data:
        return ok_response({"fetching": True})
    return ok_response(data)


@quotes_bp.route("/api/stocks")
@rate_limit(max_requests=60, window_seconds=60)
def api_stocks() -> Any:
    """銘柄データAPIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": reason},
            status_code=403,
        )
    force = (request.args.get("force") or "").strip().lower() in ("true", "1", "yes")
    if force:
        schedule_sync_all_stocks_now(force=True)
    if (
        _stocks_env_bool("MNS_SKIP_BOOTSTRAP")
        and not app_state.bootstrap_ready.is_set()
        and not _stocks_is_testing()
    ):
        return error_response(
            ErrorCode.SYSTEM_ERROR,
            503,
            message="bootstrap skipped (MNS_SKIP_BOOTSTRAP=1)",
            extra_fields={
                "bootstrap_skipped": True,
                "stocks": {"us": [], "jp": [], "idx": []},
                "indices": {},
                "fetching": False,
            },
        )
    with app_state.cache.sse_data_lock:
        stocks = resolve_stocks_for_response(include_portfolio=False)
        indices = resolve_indices_for_response()
    if not any(stocks.get(m) for m in ("us", "jp", "idx")) and not indices:
        _wait_for_initial_market_snapshot("stocks", timeout_sec=6.0)
        with app_state.cache.sse_data_lock:
            stocks = resolve_stocks_for_response(include_portfolio=False)
            indices = resolve_indices_for_response()
    yf_limited = app_state.market.is_yf_rate_limited()
    yf_until = None
    if yf_limited:
        rl_until = app_state.market.get_yf_rate_limit_until()
        if rl_until:
            yf_until = datetime.fromtimestamp(rl_until, tz=UTC).isoformat()

    is_empty = not any(stocks.get(m) for m in ("us", "jp", "idx")) and not indices
    return ok_response(
        {
            "stocks": stocks,
            "indices": indices,
            "is_yfinance_rate_limited": yf_limited,
            "yfinance_rate_limit_until": yf_until,
            "fetching": is_empty,
        }
    )


@quotes_bp.route("/api/stock-details")
@rate_limit(max_requests=60, window_seconds=60)
def api_stock_details() -> Any:
    """銘柄詳細情報APIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)
    parsed, err_resp = _parse_stock_details_request(request.args)
    if err_resp or parsed is None:
        return err_resp or error_response(ErrorCode.INVALID_SYMBOL)
    symbol = parsed.symbol

    short_cache_key = f"info_short_{symbol}"
    with app_state.yfinance_short_cache_lock:
        cached_short = app_state.yfinance_short_cache.get(short_cache_key)
    if isinstance(cached_short, dict):
        if not cached_short or cached_short.get("failed") or cached_short.get("error"):
            # API-5: build the failure through the shared envelope owner so all
            # 7 documented error-envelope keys are present while status stays
            # 200 and every legacy UI key (ok/success/failed/symbol/sector/...)
            # is preserved (purely additive contract). Unpack so the route
            # returns the Response object exactly as before (direct-call tests
            # rely on resp.get_json() / resp.status_code).
            resp, _status = error_response(
                ErrorCode.FETCH_FAILED,
                status_code=200,
                message="銘柄詳細情報の取得に失敗しました",
                extra_fields={
                    "success": False,
                    "failed": True,
                    "symbol": symbol,
                    "sector": None,
                    "industry": None,
                    "market_cap": None,
                    "pe_ratio": None,
                },
            )
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp
        info = cached_short
    else:
        submit_status = _submit_async_info_fetch(symbol)
        if submit_status == "failed":
            submit_err_resp, submit_err_status = error_response(
                ErrorCode.API_SERVICE_ERROR,
                details={
                    "reason": "銘柄詳細の取得を開始できませんでした。しばらくしてから再試行してください。"
                },
                status_code=503,
            )
            submit_err_resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return submit_err_resp, submit_err_status
        resp = ok_response(
            {
                "symbol": symbol,
                "fetching": True,
                "message": "銘柄詳細を取得中です。しばらくしてから再読み込みしてください。",
            }
        )
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp
    return ok_response(
        {
            "symbol": symbol,
            "sector": info.get("sector") or None,
            "industry": info.get("industry") or None,
            "market_cap": normalize_optional_number(
                info.get("marketCap")
                if info.get("marketCap") is not None
                else info.get("market_cap")
            ),
            "pe_ratio": normalize_optional_number(
                info.get("trailingPE")
                if info.get("trailingPE") is not None
                else info.get("forwardPE")
                if info.get("forwardPE") is not None
                else info.get("pe_ratio")
                if info.get("pe_ratio") is not None
                else info.get("pe")
            ),
        }
    )


@quotes_bp.route("/api/stock-history")
@rate_limit(max_requests=120, window_seconds=60)
def api_stock_history() -> Any:
    """銘柄履歴データAPIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)
    parsed, err_resp = _parse_stock_history_request(request.args)
    if err_resp or parsed is None:
        return err_resp or error_response(ErrorCode.INVALID_SYMBOL)
    symbol = parsed.symbol
    market = parsed.market
    period = parsed.period
    interval = parsed.interval or "auto"

    circuit_key = history_circuit_key(symbol, market)

    cache_key = (
        f"hist_{symbol}_{market}_{period}_{interval}"
        if interval != "auto"
        else f"hist_{symbol}_{market}_{period}"
    )

    if is_market_open(market):
        duration = (
            HISTORY_CACHE_DURATION_OPEN
            if period in ["1d", "5d"]
            else HISTORY_CACHE_DURATION_OPEN_LONG
        )
    else:
        duration = (
            HISTORY_CACHE_DURATION_CLOSED
            if period in ["1d", "5d"]
            else HISTORY_CACHE_DURATION_CLOSED_LONG
        )

    def make_history_response(payload: Any, is_cacheable: bool = True) -> Any:
        if isinstance(payload, dict) and "error" in payload:
            # ROUTES-03: error payloads used to be hand-built as
            # {ok, error_flag, error} with no code/error_code/message/details,
            # so clients could not branch on the canonical envelope. Route them
            # through the single envelope owner and keep the history-specific
            # fields as additive extras.
            #
            # The HTTP status stays 200 on purpose: the chart client polls this
            # endpoint and treats a body-level ``error`` as terminal, while a
            # non-2xx is retried as a transport failure (static/js/chart.js).
            extra = {
                key: value
                for key, value in payload.items()
                if key not in _HISTORY_ENVELOPE_RESERVED_KEYS
            }
            # The service returns one error payload for "no bars", transient
            # rate limits/timeouts, and provider failures. Hardcoding
            # SYMBOL_NOT_FOUND (1102) told API clients the ticker was invalid
            # during a transient outage, so they could remove a valid symbol.
            # Prefer the service's own error_code; otherwise use the transient
            # flag to distinguish a retryable failure from a data gap.
            raw_code = payload.get("error_code")
            try:
                error_code = ErrorCode(int(raw_code)) if raw_code is not None else None
            except (TypeError, ValueError, OverflowError):
                error_code = None
            if error_code is None:
                error_code = (
                    ErrorCode.API_RATE_LIMITED
                    if payload.get("transient") and app_state.market.is_yf_rate_limited()
                    else ErrorCode.FETCH_FAILED
                )
            resp = error_response(
                error_code,
                status_code=200,
                message=str(payload.get("error") or ""),
                extra_fields=extra,
            )[0]
            # A 200 error body is not a cacheable success; without this a
            # browser/proxy heuristic could serve the outage response later.
            resp.headers["Cache-Control"] = "no-store"
            return resp
        if isinstance(payload, dict):
            resp = ok_response(payload)
        else:
            resp = jsonify(payload)
        if is_cacheable and isinstance(payload, dict) and "error" not in payload and not payload.get("fetching"):
            if is_market_open(market):
                resp.headers["Cache-Control"] = "private, max-age=60"
            else:
                resp.headers["Cache-Control"] = "private, max-age=3600"
        else:
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    FETCHING_RESPONSE = {
        "ok": True,
        "success": True,
        "symbol": symbol,
        "history": [],
        "fetching": True,
        "message": "履歴データを取得中です。しばらくしてから再ロードしてください。",
    }

    with app_state.market.history_circuit_lock:
        if app_state.market.is_circuit_open("yfinance_history", symbol=circuit_key):
            return error_response(ErrorCode.CIRCUIT_BREAKER_OPEN, status_code=503)
        state: Any = app_state.market.history_circuit_state.get(circuit_key) or {}
        if state.get("status") == "HALF_OPEN":
            claimed = app_state.market.try_claim_circuit_probe(
                "yfinance_history", symbol=circuit_key
            )
            is_probing = not claimed
            logger.info(
                "stock-history circuit HALF_OPEN symbol=%s - scheduling async fetch", circuit_key
            )
            if not is_probing:
                submit_failed = False
                submit_queue_full = False
                try:
                    submitted = _submit_async_history_fetch(
                        cache_key,
                        symbol,
                        market,
                        period,
                        duration,
                        "HALF_OPEN",
                        interval=interval,
                        probe=True,
                        raise_on_error=True,
                    )
                except queue.Full as exc:
                    submitted = False
                    submit_failed = True
                    submit_queue_full = True
                    logger.warning(
                        "History fetch queue full during HALF_OPEN symbol=%s: %s",
                        circuit_key,
                        exc,
                    )
                except Exception as exc:
                    submitted = False
                    submit_failed = True
                    logger.warning(
                        "History fetch submission failed during HALF_OPEN symbol=%s: %s",
                        circuit_key,
                        exc,
                    )
                if not submitted:
                    if submit_queue_full:
                        # Pinned contract: queue.Full during HALF_OPEN trips OPEN (probing=False)
                        # and returns 200 fetching payload; non-queue submit errors still fail 503.
                        app_state.market.report_circuit_result(
                            "yfinance_history",
                            success=False,
                            symbol=circuit_key,
                            threshold=HISTORY_CIRCUIT_BREAKER_THRESHOLD,
                            open_sec=HISTORY_CIRCUIT_BREAKER_OPEN_SEC,
                        )
                    else:
                        # Neither duplicate inflight jobs nor local executor submission
                        # failures reflect Yahoo Finance health. Release the HALF_OPEN
                        # probe claim instead of tripping the upstream breaker OPEN.
                        app_state.market.release_circuit_probe(
                            "yfinance_history", symbol=circuit_key
                        )
                        if submit_failed:
                            return error_response(
                                ErrorCode.API_SERVICE_ERROR,
                                details={
                                    "reason": "履歴データの取得を開始できませんでした。しばらくしてから再試行してください。"
                                },
                                status_code=503,
                            )
            return make_history_response(FETCHING_RESPONSE, is_cacheable=False)

    cached_present, cached_data = _get_cached_value_if_present(cache_key, duration)
    if cached_present:
        if isinstance(cached_data, dict) and cached_data:
            sanitized_cached = sanitize_history_payload(cached_data)
            if sanitized_cached is not None:
                return make_history_response(sanitized_cached)
        logger.warning(
            "Discarding unusable in-memory history cache symbol=%s market=%s period=%s",
            symbol,
            market,
            period,
        )
        clear_cache_key(cache_key)

    neg_duration = min(duration, NEGATIVE_CACHE_TTL)
    if neg_duration != duration:
        neg_present, neg_data = _get_cached_value_if_present(cache_key, neg_duration)
        if neg_present:
            if isinstance(neg_data, dict) and neg_data.get("error"):
                sanitized_neg = sanitize_history_payload(neg_data)
                if sanitized_neg is not None:
                    return make_history_response(sanitized_neg)
            logger.warning(
                "Discarding unusable negative history cache symbol=%s market=%s period=%s",
                symbol,
                market,
                period,
            )
            clear_cache_key(cache_key)

    try:
        submitted = _submit_async_history_fetch(
            cache_key,
            symbol,
            market,
            period,
            duration,
            "cache_miss",
            interval=interval,
            raise_on_error=True,
        )
    except queue.Full:
        current_app.logger.warning("History fetch queue is full symbol=%s", symbol)
        return error_response(
            ErrorCode.TOO_MANY_REQUESTS,
            details={
                "reason": "履歴取得の処理容量を超えました。しばらくしてから再試行してください。"
            },
            status_code=503,
        )
    except Exception:
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={
                "reason": "履歴データの取得を開始できませんでした。しばらくしてから再試行してください。"
            },
            status_code=503,
        )
    if submitted:
        logger.info("Triggered async background history fetch for key=%s", cache_key)

    disk_data = app_state.stock_disk_cache.get(cache_key)
    if disk_data and isinstance(disk_data, dict) and "error" not in disk_data:
        sanitized_disk = sanitize_history_payload(disk_data)
        if sanitized_disk is None:
            # Legacy entry written before the candle validator existed (for
            # example all-zero OHLC).  Drop it so it cannot be served forever,
            # then fall through to the normal cold-cache refresh.
            logger.warning(
                "Deleting unusable disk-cached history symbol=%s market=%s period=%s",
                symbol,
                market,
                period,
            )
            try:
                app_state.stock_disk_cache.delete(cache_key)
            except Exception as exc:
                logger.debug("Failed to delete unusable disk history cache: %s", exc)
        else:
            logger.info("Serving disk-cached history for %s period=%s", symbol, period)
            return make_history_response(
                {
                    **sanitized_disk,
                    "stale": True,
                    "fetching": True,
                    "message": "キャッシュ済みデータを表示中です。最新データを取得中...",
                },
                is_cacheable=False,
            )

    return make_history_response(
        {
            "symbol": symbol,
            "history": [],
            "fetching": True,
            "message": "履歴データを取得中です。しばらくしてから再ロードしてください。",
        },
        is_cacheable=False,
    )


@quotes_bp.route("/api/search")
@rate_limit(max_requests=90, window_seconds=60)
def api_search() -> Any:
    """銘柄検索APIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return error_response(ErrorCode.INVALID_INPUT, details={"reason": "検索ワードは2文字以上"})
    if len(q) > 200:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "検索ワードは200文字以内で入力してください"},
        )

    def _search() -> dict[str, Any]:
        try:
            results = app_state.stock_provider.search(q, max_results=10)
            return {"results": results}
        except (requests.RequestException, ValueError, KeyError, AttributeError) as exc:
            current_app.logger.error(
                "Search API failed (%s): %s",
                _short_text(q, limit=120),
                sanitize_upstream_log_message(exc),
            )
            raise

    try:
        result = get_cached(
            f"search_{q.lower()}",
            _search,
            duration=CACHE_DURATION_SEARCH,
            valid_func=lambda payload: bool(
                isinstance(payload, dict) and isinstance(payload.get("results"), list)
            ),
        )
    except (requests.RequestException, ValueError, KeyError, AttributeError):
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={"reason": get_error_message(ErrorCode.API_SERVICE_ERROR, lang="ja")},
            status_code=502,
        )

    if result is CACHE_FETCHING or not isinstance(result, dict):
        result = {"results": []}
    if "error" in result:
        err_msg = result.get("error")
        safe_reason = (
            sanitize_client_upstream_text(
                err_msg, get_error_message(ErrorCode.API_SERVICE_ERROR, lang="ja")
            )
            if err_msg
            else None
        )
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            details={"reason": safe_reason} if safe_reason else None,
            status_code=502,
        )
    return ok_response(result)
