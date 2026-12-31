# routes/stocks/portfolio.py
"""Portfolio holdings update, snapshot, and management endpoints."""

from __future__ import annotations

import copy
import logging
import math
from typing import Any

from flask import Blueprint, current_app, request

from app_bg import (
    _invalidate_sse_payload_cache,
    announce_current_market_state,
    announce_real_market_state,
    schedule_sync_all_stocks_now,
)
from app_state import app_state
from error_codes import ErrorCode
from route_helpers import (
    _parse_portfolio_request,
    _stock_display_name,
    ensure_stock_placeholder_in_caches,
    invalidate_stock_caches,
    rate_limit,
)
from routes.stocks.common import (
    _stored_symbol_aliases,
    require_trusted_or_admin,
    resolve_stocks_for_response,
    save_user_stocks,
)
from utils.normalization import is_bool_like
from utils.stock_payload import (
    _default_stock_names,
    _get_stock_container,
    error_response,
    ok_response,
)
from utils.storage import UserStocksPersistError
from utils.text_utils import _parse_json_request

logger = logging.getLogger(__name__)

portfolio_bp = Blueprint("portfolio", __name__)


@portfolio_bp.route("/api/stocks/portfolio", methods=["POST"])
@rate_limit(max_requests=20, window_seconds=60)
def api_update_portfolio() -> Any:
    """ポートフォリオ更新APIエンドポイント"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": reason},
            status_code=403,
        )

    data = _parse_json_request()
    if data is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    parsed, error = _parse_portfolio_request(data)
    if error:
        return error
    if parsed is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "パース結果がありません"}
        )
    market = parsed.market
    symbol = parsed.symbol
    shares = parsed.shares
    avg_price = parsed.avg_price
    avg_fx_rate = parsed.avg_fx_rate
    warnings: list[str] = []

    from routes.stocks import common as _common

    with _common._user_stocks_mutation_lock():
        with app_state.market.user_stocks_lock:
            rev_before = app_state.market.user_stocks_rev
            container = _get_stock_container(market)
            if container is None:
                return error_response(ErrorCode.INVALID_MARKET)

            matching_symbol = next(
                (alias for alias in _stored_symbol_aliases(symbol, market) if alias in container),
                None,
            )
            if matching_symbol is None:
                if symbol not in _default_stock_names(market):
                    current_app.logger.warning(
                        "Portfolio update rejected: symbol %s not in %s watch list", symbol, market
                    )
                    return error_response(
                        ErrorCode.SYMBOL_NOT_FOUND,
                        details={"reason": "symbol not in watch list; add it before setting holdings"},
                        status_code=404,
                    )
                previous_value = None
                val: Any = {
                    "name": _stock_display_name(symbol, market),
                    "shares": shares,
                    "avg_price": avg_price,
                }
            else:
                previous_value = copy.deepcopy(container.get(matching_symbol))
                val = container.pop(matching_symbol)
                if isinstance(val, str):
                    val = {
                        "name": val,
                        "shares": shares,
                        "avg_price": avg_price,
                    }
                elif isinstance(val, dict):
                    val["shares"] = shares
                    val["avg_price"] = avg_price
                else:
                    # R1: a non-str / non-dict stored value (e.g. a manually
                    # corrupted user_stocks.json with an int/list under the
                    # symbol) would otherwise raise TypeError on
                    # val["shares"] = ... and turn into a 500. Roll back the
                    # pop and return a clean validation error so the client
                    # gets a recoverable 400 and the in-memory state is
                    # preserved.
                    current_app.logger.warning(
                        "Portfolio update rejected: stored value for %s in %s has unexpected type %s",
                        symbol,
                        market,
                        type(val).__name__,
                    )
                    container[matching_symbol] = previous_value
                    return error_response(
                        ErrorCode.INVALID_INPUT,
                        details={
                            "reason": (
                                f"保管されている {symbol} のデータが不正な形式です。"
                                "user_stocks.json を修復するか、銘柄を一度削除してから再追加してください。"
                            )
                        },
                    )

            if market == "jp":
                is_jp_like = symbol.upper().endswith(".T")
                if not is_jp_like:
                    existing_fx = None
                    if isinstance(previous_value, dict):
                        existing_fx = previous_value.get("avg_fx_rate")
                    if existing_fx is not None:
                        current_app.logger.warning(
                            "R3: market/symbol mismatch rejected: market=jp symbol=%s holds avg_fx_rate=%s; preserving FX",
                            symbol,
                            existing_fx,
                        )
                    else:
                        current_app.logger.warning(
                            "R3: market/symbol mismatch rejected: market=jp symbol=%s not JP-like (expected *.T)",
                            symbol,
                        )
                    if matching_symbol is not None and previous_value is not None:
                        container[matching_symbol] = previous_value
                    return error_response(
                        ErrorCode.INVALID_MARKET,
                        details={
                            "reason": "market/symbol mismatch: JP market requires JP symbol (e.g., 7203.T)"
                        },
                        status_code=400,
                    )
                if avg_fx_rate is not None:
                    current_app.logger.warning(
                        "Portfolio update: rejecting avg_fx_rate for jp market symbol=%s",
                        symbol,
                    )
                    warnings.append("日本株ポートフォリオでは為替レート(avg_fx_rate)は無視されます")
                val.pop("avg_fx_rate", None)
            elif market == "us":
                if symbol.upper().endswith(".T"):
                    if matching_symbol is not None and previous_value is not None:
                        container[matching_symbol] = previous_value
                    return error_response(
                        ErrorCode.INVALID_MARKET,
                        details={
                            "reason": "market/symbol mismatch: US market cannot accept JP symbol (e.g., 7203.T)"
                        },
                        status_code=400,
                    )
                if avg_fx_rate is not None:
                    val["avg_fx_rate"] = avg_fx_rate
                elif "avg_fx_rate" in parsed.model_fields_set:
                    # Explicit null clears the stored rate. An *omitted* field
                    # preserves it: a client that updates only shares/avg_price
                    # must not silently delete the user's FX basis (which changed
                    # the JPY valuation/P&L to the current rate).
                    val.pop("avg_fx_rate", None)
            elif market == "idx":
                # Indices/ETFs do not support FX rate tracking; reject avg_fx_rate
                # to prevent incorrect portfolio valuation.
                if avg_fx_rate is not None:
                    current_app.logger.warning(
                        "Portfolio update: rejecting avg_fx_rate for idx market symbol=%s",
                        symbol,
                    )
                    warnings.append("指数・ETFポートフォリオでは為替レート(avg_fx_rate)は無視されます")
                val.pop("avg_fx_rate", None)
            elif avg_fx_rate is not None:
                val["avg_fx_rate"] = avg_fx_rate
            else:
                val.pop("avg_fx_rate", None)

            container[symbol] = val
            # API-7: freeze the exact state this request wrote. A concurrent
            # same-symbol request pops and re-adds this very object after mutating
            # it in place, so comparing the rollback against the live ``val``
            # would still match our aliased object (identity == content equality)
            # and erase the concurrent, already-persisted update. The frozen
            # snapshot keeps the conditional rollback scoped to this request's
            # own write, and preserves the API-7 contract for external
            # new-dict writers, whose content always differs from the snapshot.
            written_snapshot = copy.deepcopy(val)

        try:
            save_user_stocks()
        except UserStocksPersistError as exc:
            reload_persisted = False
            with app_state.market.user_stocks_lock:
                container = _get_stock_container(market)
                if container is not None:
                    # API-7: conditional rollback — only undo this request's own
                    # write and never overwrite a concurrent mutation committed
                    # between the persist attempt and this re-entry. If another
                    # save committed (e.g. a reset/delete), the on-disk state is
                    # authoritative and a plain restore would resurrect it.
                    if app_state.market.user_stocks_rev == rev_before:
                        if container.get(symbol) == written_snapshot:
                            container.pop(symbol, None)
                        if (
                            matching_symbol is not None
                            and previous_value is not None
                            and matching_symbol not in container
                        ):
                            container[matching_symbol] = previous_value
                    else:
                        reload_persisted = True
            if reload_persisted:
                try:
                    from utils.storage import load_user_stocks

                    load_user_stocks(force=True)
                except Exception as reload_exc:
                    current_app.logger.warning(
                        "Failed to reload user stocks after portfolio rollback: %s", reload_exc
                    )
            current_app.logger.error("Failed to persist portfolio update for %s: %s", symbol, exc)
            return error_response(
                ErrorCode.FILE_ERROR,
                details={"reason": "ポートフォリオの保存に失敗しました。再試行してください。"},
                status_code=503,
            )
        invalidate_stock_caches(symbol)
        persisted_fx_rate: float | None = None
        raw_fx = written_snapshot.get("avg_fx_rate") if isinstance(written_snapshot, dict) else None
        if isinstance(raw_fx, (int, float)) and not is_bool_like(raw_fx):
            try:
                fx_candidate = float(raw_fx)
            except (TypeError, ValueError, OverflowError):
                fx_candidate = None
            if fx_candidate is not None and math.isfinite(fx_candidate) and fx_candidate > 0:
                persisted_fx_rate = fx_candidate
        persisted_name = (
            str(written_snapshot.get("name") or "") if isinstance(written_snapshot, dict) else ""
        ) or _stock_display_name(symbol, market)
        ensure_stock_placeholder_in_caches(
            symbol,
            persisted_name,
            market,
            shares=shares,
            avg_price=avg_price,
            avg_fx_rate=persisted_fx_rate,
        )

        # The holding is already persisted at this point; SSE notification is
        # best-effort follow-up, so a broadcast failure must not turn a
        # durable update into HTTP 500 (same contract as
        # routes.stocks.common._announce_watchlist_state).
        try:
            _invalidate_sse_payload_cache()
        except Exception as exc:
            current_app.logger.warning(
                "Failed to invalidate SSE payload cache after portfolio update: %s", exc
            )
        for _mode_label, _announce in (
            ("current", announce_current_market_state),
            ("real", announce_real_market_state),
        ):
            try:
                _announce()
            except Exception as exc:
                current_app.logger.warning(
                    "Failed to announce %s market state after portfolio update: %s",
                    _mode_label,
                    exc,
                )
    schedule_sync_all_stocks_now()
    response_payload: dict[str, Any] = {}
    if warnings:
        response_payload["warnings"] = warnings
    return ok_response(response_payload)


@portfolio_bp.route("/api/stocks/portfolio/snapshot", methods=["POST"])
@rate_limit(max_requests=30, window_seconds=60)
def api_portfolio_snapshot() -> Any:
    """Return holdings to the CSRF-protected local UI."""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": reason},
            status_code=403,
        )
    stocks = resolve_stocks_for_response(include_portfolio=True)
    resp = ok_response({"stocks": stocks})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp
