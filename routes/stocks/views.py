# routes/stocks/views.py
"""Screener, heatmap, and user watchlist mutation endpoints."""

from __future__ import annotations

import hashlib
import logging
import math
import queue
import time
from typing import Any

from flask import Blueprint, current_app, g, request

from app_state import app_state
from constants import (
    CACHE_DURATION_HEATMAP,
    CACHE_DURATION_SEARCH,
    DEFAULT_USDJPY_RATE,
    POPULAR_JP,
    POPULAR_US,
)
from credential_manager import require_extension_token
from error_codes import ErrorCode
from route_helpers import (
    _parse_heatmap_request,
    _parse_screener_request,
    _parse_stock_add_ext_request,
    _parse_stock_add_request,
    _parse_stock_delete_request,
    _stock_display_name,
    ensure_stock_placeholder_in_caches,
    invalidate_stock_caches,
    rate_limit,
    remove_stock_from_caches,
)
from routes.stocks import common as _common
from routes.stocks.common import (
    _fetch_heatmap_cached,
    _stored_symbol_aliases,
    _watchlist_capacity_error,
    _watchlist_has_capacity,
    build_popular_symbol_items_dispatch,
    build_screener_base_rows_dispatch,
    build_screener_enrichment_dispatch,
    get_cached_dispatch,
    require_trusted_or_admin,
    resolve_stocks_for_response,
    save_user_stocks,
    schedule_sync_all_stocks_now,
)
from utils.caching import (
    CACHE_FETCHING,
    _get_cached_value_if_present,
    clear_cache_prefix,
)
from utils.normalization import (
    is_bool_like,
    is_jp_stock_code,
    is_valid_symbol,
    market_symbol_mismatch,
    normalize_symbol,
    normalize_symbol_for_market,
)
from utils.stock_payload import (
    _get_stock_container,
    _stock_is_default_or_user,
    error_response,
    get_current_usdjpy_rate,
    ok_response,
)
from utils.storage import UserStocksPersistError, load_user_stocks
from utils.text_utils import _parse_json_request

logger = logging.getLogger(__name__)

views_bp = Blueprint("views", __name__)


@views_bp.route("/api/screener")
@rate_limit(max_requests=60, window_seconds=60)
def api_screener() -> Any:
    """簡易株式スクリーナーAPIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    parsed, err_resp = _parse_screener_request(request.args)
    if err_resp or parsed is None:
        return err_resp or error_response(ErrorCode.INVALID_INPUT)

    market_filter = parsed.market
    sector_filter = parsed.sector
    q = (parsed.q or "").strip().lower()
    sort_by = parsed.sort_by
    sort_order = parsed.sort_order
    min_price = parsed.min_price
    max_price = parsed.max_price
    min_change = parsed.min_change
    max_change = parsed.max_change
    min_market_cap = parsed.min_market_cap
    max_market_cap = parsed.max_market_cap
    min_pe = parsed.min_pe
    max_pe = parsed.max_pe
    limit_val = parsed.limit

    def _parse_screener_float(val: Any) -> float | None:
        if val is None or is_bool_like(val):
            return None
        try:
            if isinstance(val, str):
                val = val.replace(",", "").replace("$", "").replace("¥", "").replace("%", "").strip()
            candidate = float(val)
            return candidate if math.isfinite(candidate) else None
        except (ValueError, TypeError, OverflowError):
            return None

    stocks_data = resolve_stocks_for_response(include_portfolio=False)
    all_stocks = [
        dict(row)
        for row in build_screener_base_rows_dispatch(stocks_data, market_filter)
        if isinstance(row, dict)
    ]
    seen_symbols = {item["symbol"] for item in all_stocks}

    pop_us = POPULAR_US
    pop_jp = POPULAR_JP
    pop_sources = []
    if market_filter in ("all", "us"):
        pop_sources.append(("us", pop_us))
    if market_filter in ("all", "jp"):
        pop_sources.append(("jp", pop_jp))

    pop_unseen_items = build_popular_symbol_items_dispatch(
        market_filter, q, seen_symbols, pop_sources
    )

    q_symbol = None
    raw_q_symbol = normalize_symbol(request.args.get("q"))
    if raw_q_symbol and is_valid_symbol(raw_q_symbol):
        mkt_q = "jp" if (raw_q_symbol.endswith(".T") or is_jp_stock_code(raw_q_symbol)) else "us"
        q_symbol = normalize_symbol_for_market(raw_q_symbol, mkt_q)
        if market_filter == "all" or market_filter == mkt_q:
            if q_symbol not in seen_symbols:
                seen_symbols.add(q_symbol)
                pop_unseen_items.append((q_symbol, q_symbol, mkt_q))
        else:
            q_symbol = None

    # D-04: symbols the enrichment attempted but produced no row for
    # (per-symbol failure inside build_screener_enrichment). Reported
    # additively; a cache-fetch in progress is not a failure.
    enrichment_missing: list[str] = []
    if pop_unseen_items:
        _enrich_symbols = ",".join(sorted({sym for sym, _n, _m in pop_unseen_items}))
        enrich_key = (
            f"screener_enrich_{market_filter}_"
            f"q{hashlib.sha256(q.encode('utf-8')).hexdigest()}_"
            f"{hashlib.sha256(_enrich_symbols.encode('utf-8')).hexdigest()}"
        )
        enriched = get_cached_dispatch(
            enrich_key,
            lambda: build_screener_enrichment_dispatch(
                pop_unseen_items,
                q_symbol,
            ),
            duration=CACHE_DURATION_SEARCH,
        )
        if enriched is CACHE_FETCHING or not isinstance(enriched, dict):
            enriched = {}
        else:
            enrichment_missing = [
                sym for sym, _fallback_name, _mkt in pop_unseen_items if sym not in enriched
            ]
        for sym, _fallback_name, _mkt in pop_unseen_items:
            row = enriched.get(sym)
            if isinstance(row, dict):
                all_stocks.append(dict(row))

    # ``market=all`` mixes USD and JPY rows. ``market_cap`` is denominated in
    # the listing currency, so comparing/sorting the raw values ranked Toyota
    # (¥50T) above Apple ($3.5T). Normalize only for the mixed view; a single
    # market keeps its native currency and the existing filter semantics.
    use_normalized_cap = market_filter == "all"
    if use_normalized_cap:
        fx_rate, _fx_estimated = get_current_usdjpy_rate()
        if not math.isfinite(fx_rate) or fx_rate <= 0:
            fx_rate = DEFAULT_USDJPY_RATE
        for item in all_stocks:
            raw_cap = _parse_screener_float(item.get("market_cap"))
            if raw_cap is None:
                continue
            normalized_cap = raw_cap * fx_rate if item.get("market") == "us" else raw_cap
            # DATA-7 sibling: both inputs are finite, but their product can
            # overflow to ``inf``. Flask's jsonify emits non-standard
            # ``Infinity`` for that, which the browser's strict JSON.parse
            # rejects for the whole response. Clamp like the market-data layer
            # so an unrepresentable normalized cap stays a finite 0.0.
            item["market_cap_jpy"] = (
                normalized_cap
                if math.isfinite(normalized_cap) and normalized_cap >= 0.0
                else 0.0
            )

    def _resolve_screener_pe(item: dict[str, Any]) -> float | None:
        for key in ("pe_ratio", "trailingPE", "forwardPE", "pe"):
            parsed = _parse_screener_float(item.get(key))
            if parsed is not None:
                return parsed
        return None

    filtered = []
    for item in all_stocks:
        item_sec = str(item.get("sector") or "")
        if sector_filter != "all" and item_sec.lower() != sector_filter.lower():
            continue

        p_float = _parse_screener_float(item.get("price"))
        if min_price is not None and (p_float is None or p_float < min_price):
            continue
        if max_price is not None and (p_float is None or p_float > max_price or p_float <= 0):
            continue

        c_float = _parse_screener_float(item.get("change_percent"))
        if min_change is not None and (c_float is None or c_float < min_change):
            continue
        if max_change is not None and (c_float is None or c_float > max_change):
            continue

        mc_float = _parse_screener_float(
            item.get("market_cap_jpy") if use_normalized_cap else item.get("market_cap")
        )
        if min_market_cap is not None and (mc_float is None or mc_float < min_market_cap):
            continue
        if max_market_cap is not None and (
            mc_float is None or mc_float > max_market_cap or mc_float <= 0
        ):
            continue

        pe_float = _resolve_screener_pe(item)
        if min_pe is not None and (pe_float is None or pe_float < min_pe):
            continue
        if max_pe is not None and (pe_float is None or pe_float > max_pe or pe_float <= 0):
            continue

        if q:
            sym_str = str(item.get("symbol") or "").lower()
            name_str = str(item.get("name") or "").lower()
            sec_str = item_sec.lower()
            matched_q = q in sym_str or q in name_str or q in sec_str
            if not matched_q:
                continue
        filtered.append(item)

    reverse = sort_order != "asc"

    def _safe_sort_key(item: dict[str, Any], field: str) -> Any:
        if field == "pe_ratio":
            pe_num = _resolve_screener_pe(item)
            if pe_num is not None:
                return pe_num
            return -math.inf if reverse else math.inf
        if field == "market_cap" and use_normalized_cap:
            val = item.get("market_cap_jpy", item.get("market_cap"))
        else:
            val = item.get(field)
        if val is None or is_bool_like(val):
            return "" if field == "symbol" else -math.inf if reverse else math.inf
        if field == "symbol":
            return str(val)
        num = _parse_screener_float(val)
        if num is not None:
            return num
        return -math.inf if reverse else math.inf

    sort_field = {
        "change_pct": "change_percent",
        "pe": "pe_ratio",
    }.get(sort_by, sort_by)
    if sort_field not in ("price", "change_percent", "volume", "symbol", "market_cap", "pe_ratio"):
        sort_field = "market_cap"
    filtered.sort(key=lambda x: _safe_sort_key(x, sort_field), reverse=reverse)

    return ok_response(
        _common._json_safe(
            {
                "total": min(len(filtered), limit_val),
                "totalFiltered": len(filtered),
                "stocks": filtered[:limit_val],
                "missing": enrichment_missing,
            }
        )
    )


@views_bp.route("/api/stocks/add", methods=["POST"])
@rate_limit(max_requests=15, window_seconds=60)
def api_add_stock() -> Any:
    """銘柄追加APIエンドポイント"""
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
    parsed, error = _parse_stock_add_request(data)
    if error:
        return error
    if parsed is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "パース結果がありません"}
        )
    name = parsed["name"]
    market = parsed["market"]
    symbol = parsed["symbol"]

    mismatch = market_symbol_mismatch(symbol, market)
    if mismatch:
        return error_response(
            ErrorCode.INVALID_MARKET, details={"reason": mismatch}, status_code=400
        )

    with _common._user_stocks_mutation_lock():
        with app_state.market.user_stocks_lock:
            rev_before = app_state.market.user_stocks_rev
            container = _get_stock_container(market)
            if container is None:
                return error_response(ErrorCode.INVALID_MARKET)
            if _stock_is_default_or_user(symbol, market) or any(
                alias in container for alias in _stored_symbol_aliases(symbol, market)
            ):
                return error_response(ErrorCode.INVALID_INPUT, details={"reason": "既に追加済み"})
            if not _watchlist_has_capacity(market):
                return _watchlist_capacity_error(market)
            container[symbol] = name

        try:
            save_user_stocks()
        except UserStocksPersistError as exc:
            reload_persisted = False
            with app_state.market.user_stocks_lock:
                container = _get_stock_container(market)
                # API-7: conditional rollback — only undo this request's own write.
                # An unconditional pop could discard a concurrent mutation
                # committed between the persist attempt and this re-entry.
                if app_state.market.user_stocks_rev == rev_before:
                    if container is not None and container.get(symbol) == name:
                        container.pop(symbol, None)
                else:
                    reload_persisted = True
            if reload_persisted:
                try:
                    load_user_stocks(force=True)
                except Exception as reload_exc:
                    current_app.logger.warning(
                        "Failed to reload user stocks after add rollback: %s", reload_exc
                    )
            current_app.logger.error("Failed to persist added stock %s: %s", symbol, exc)
            return error_response(
                ErrorCode.FILE_ERROR,
                details={"reason": "銘柄設定の保存に失敗しました。再試行してください。"},
                status_code=503,
            )
        invalidate_stock_caches(symbol)
        ensure_stock_placeholder_in_caches(symbol, name, market)

        _common._announce_watchlist_state()
        _common._sync_realtime_symbol(symbol, market, register=True)
    schedule_sync_all_stocks_now()
    return ok_response()


@views_bp.route("/api/stocks/delete", methods=["POST", "DELETE"])
@rate_limit(max_requests=15, window_seconds=60)
def api_delete_stock() -> Any:
    """銘柄削除APIエンドポイント"""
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
    parsed, error = _parse_stock_delete_request(data)
    if error:
        return error
    if parsed is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "パース結果がありません"}
        )
    market = parsed["market"]
    symbol = parsed["symbol"]
    mismatch = market_symbol_mismatch(symbol, market)
    if mismatch:
        return error_response(
            ErrorCode.INVALID_MARKET, details={"reason": mismatch}, status_code=400
        )
    storage_aliases = _stored_symbol_aliases(symbol, market)

    with _common._user_stocks_mutation_lock():
        with app_state.market.user_stocks_lock:
            rev_before = app_state.market.user_stocks_rev
            container = _get_stock_container(market)
            if container is None:
                return error_response(ErrorCode.INVALID_MARKET)
            previous_values = {
                stored_symbol: container.pop(stored_symbol)
                for stored_symbol in storage_aliases
                if stored_symbol in container
            }
        if not previous_values:
            return ok_response()

        try:
            save_user_stocks()
        except UserStocksPersistError as exc:
            reload_persisted = False
            with app_state.market.user_stocks_lock:
                container = _get_stock_container(market)
                if app_state.market.user_stocks_rev == rev_before:
                    if container is not None:
                        # API-7: restore only keys a concurrent request has not
                        # rewritten since this request removed them.
                        for stored_symbol, previous in previous_values.items():
                            if stored_symbol not in container:
                                container[stored_symbol] = previous
                else:
                    reload_persisted = True
            if reload_persisted:
                try:
                    load_user_stocks(force=True)
                except Exception as reload_exc:
                    current_app.logger.warning(
                        "Failed to reload user stocks after delete rollback: %s", reload_exc
                    )
            current_app.logger.error("Failed to persist deleted stock %s: %s", symbol, exc)
            return error_response(
                ErrorCode.FILE_ERROR,
                details={"reason": "銘柄設定の保存に失敗しました。再試行してください。"},
                status_code=503,
            )
        defaults = _common._default_stock_names(market)
        default_aliases = {
            normalize_symbol_for_market(sym, market) for sym in defaults
        } | set(defaults)
        is_default_symbol = any(alias in default_aliases for alias in storage_aliases)
        for stored_symbol in storage_aliases:
            invalidate_stock_caches(stored_symbol)
            if not is_default_symbol:
                remove_stock_from_caches(stored_symbol, market)

        if not is_default_symbol:
            for stored_symbol in storage_aliases:
                _common._sync_realtime_symbol(stored_symbol, market, register=False)

        _common._announce_watchlist_state()
    schedule_sync_all_stocks_now()
    return ok_response()


@views_bp.route("/api/stocks/add_ext", methods=["POST", "OPTIONS"])
@rate_limit(max_requests=30, window_seconds=60)
def api_add_stock_ext() -> Any:
    """拡張機能用銘柄追加APIエンドポイント"""
    if request.method == "OPTIONS":
        return ok_response()

    from utils.env_helpers import _is_remote_api_enabled

    if _is_remote_api_enabled():
        current_app.logger.warning(
            "api_add_stock_ext rejected: not available in remote API mode id=%s",
            getattr(g, "request_id", "-"),
        )
        return error_response(
            ErrorCode.FORBIDDEN, details={"reason": "forbidden in remote API mode"}, status_code=403
        )

    import utils.networking

    if not utils.networking._is_local_request(request):
        return error_response(ErrorCode.FORBIDDEN, details={"reason": "forbidden"}, status_code=403)

    if request.headers.get("X-MNS-Extension-Request", "").strip().lower() != "true":
        current_app.logger.warning(
            "api_add_stock_ext: missing extension marker header id=%s",
            getattr(g, "request_id", "-"),
        )
        return error_response(
            ErrorCode.UNSAFE_INPUT,
            details={"reason": "invalid or missing extension marker"},
            status_code=403,
        )

    raw_remote = request.environ.get("RAW_REMOTE_ADDR") or request.environ.get("REMOTE_ADDR", "")
    raw_remote = str(raw_remote).strip()

    if raw_remote and not utils.networking._is_loopback_ip(raw_remote):
        current_app.logger.warning(
            "Add-ext request rejected: WSGI REMOTE_ADDR %s is not loopback", raw_remote
        )
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": "forbidden: remote address not loopback"},
            status_code=403,
        )

    if not utils.networking.is_allowed_trusted_origin(request):
        current_app.logger.warning(
            "api_add_stock_ext: missing or untrusted origin id=%s remote=%s",
            getattr(g, "request_id", "-"),
            request.remote_addr,
        )
        return error_response(
            ErrorCode.UNSAFE_INPUT, details={"reason": "untrusted origin"}, status_code=403
        )

    # Origin validation must precede token initialization. The token helper
    # may create and persist a master key/token on first use; an untrusted
    # local caller must not be able to trigger that state change merely by
    # probing this CSRF-exempt endpoint.
    token_ok, token_reason = require_extension_token(request)
    if not token_ok:
        current_app.logger.warning(
            "api_add_stock_ext: security rejection id=%s remote=%s",
            getattr(g, "request_id", "-"),
            request.remote_addr,
        )
        return error_response(
            ErrorCode.UNSAFE_INPUT,
            details={"reason": token_reason},
            status_code=403,
        )

    data = _parse_json_request()
    if data is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    parsed, error = _parse_stock_add_ext_request(data)
    if error:
        return error
    if parsed is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": "パース結果がありません"}
        )
    market = parsed["market"]
    symbol = parsed["symbol"]

    mismatch = market_symbol_mismatch(symbol, market)
    if mismatch:
        return error_response(
            ErrorCode.INVALID_MARKET, details={"reason": mismatch}, status_code=400
        )

    with _common._user_stocks_mutation_lock():
        with app_state.market.user_stocks_lock:
            rev_before = app_state.market.user_stocks_rev
            container = _get_stock_container(market)
            if container is None:
                return error_response(ErrorCode.INVALID_MARKET)
            if _stock_is_default_or_user(symbol, market) or any(
                alias in container for alias in _stored_symbol_aliases(symbol, market)
            ):
                return ok_response(
                    {"message": f"{symbol} already exists in {market}", "already_exists": True}
                )
            if not _watchlist_has_capacity(market):
                return _watchlist_capacity_error(market)
            name = parsed["name"] or _stock_display_name(symbol, market)
            container[symbol] = name

        try:
            save_user_stocks()
        except UserStocksPersistError as exc:
            reload_persisted = False
            with app_state.market.user_stocks_lock:
                container = _get_stock_container(market)
                # API-7: conditional rollback — never clobber a concurrent write.
                if app_state.market.user_stocks_rev == rev_before:
                    if container is not None and container.get(symbol) == name:
                        container.pop(symbol, None)
                else:
                    reload_persisted = True
            if reload_persisted:
                try:
                    load_user_stocks(force=True)
                except Exception as reload_exc:
                    current_app.logger.warning(
                        "Failed to reload user stocks after extension add rollback: %s", reload_exc
                    )
            current_app.logger.error("Failed to persist extension-added stock %s: %s", symbol, exc)
            return error_response(
                ErrorCode.FILE_ERROR,
                details={"reason": "銘柄設定の保存に失敗しました。再試行してください。"},
                status_code=503,
            )
        invalidate_stock_caches(symbol)
        ensure_stock_placeholder_in_caches(symbol, name, market)

        _common._announce_watchlist_state()
        _common._sync_realtime_symbol(symbol, market, register=True)
    schedule_sync_all_stocks_now()
    return ok_response({"message": f"Added {symbol} to {market}"})


@views_bp.route("/api/stocks/reset", methods=["POST"])
@rate_limit(max_requests=5, window_seconds=60)
def api_reset_stocks() -> Any:
    """銘柄リセットAPIエンドポイント"""
    ok, reason = require_trusted_or_admin(request)
    if not ok:
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": reason},
            status_code=403,
        )

    with _common._user_stocks_mutation_lock():
        with app_state.market.user_stocks_lock:
            rev_before = app_state.market.user_stocks_rev
            previous_us = dict(app_state.market.user_us)
            previous_jp = dict(app_state.market.user_jp)
            previous_idx = dict(app_state.market.user_idx)
            app_state.market.user_us.clear()
            app_state.market.user_jp.clear()
            app_state.market.user_idx.clear()

        try:
            save_user_stocks()
        except UserStocksPersistError as exc:
            reload_persisted = False
            with app_state.market.user_stocks_lock:
                # API-7: a concurrent mutation may have persisted after this
                # reset's snapshot. A plain merge resurrected symbols that a
                # concurrent delete had already removed; only restore the
                # pre-reset dicts when no other save committed in the meantime.
                # Otherwise the on-disk state is authoritative, so reload it.
                if app_state.market.user_stocks_rev == rev_before:
                    for target_dict, prev_dict in (
                        (app_state.market.user_us, previous_us),
                        (app_state.market.user_jp, previous_jp),
                        (app_state.market.user_idx, previous_idx),
                    ):
                        merged = {**prev_dict, **target_dict}
                        target_dict.clear()
                        target_dict.update(merged)
                else:
                    reload_persisted = True
            if reload_persisted:
                try:
                    load_user_stocks(force=True)
                except Exception as reload_exc:
                    current_app.logger.warning(
                        "Failed to reload user stocks after reset rollback: %s", reload_exc
                    )
            current_app.logger.error("Failed to persist stock reset: %s", exc)
            return error_response(
                ErrorCode.FILE_ERROR,
                details={"reason": "銘柄設定の保存に失敗しました。再試行してください。"},
                status_code=503,
            )

        with app_state.cache.sse_data_lock:
            app_state.market.current_stocks_cache = {"us": [], "jp": [], "idx": []}
            app_state.market.target_stocks_cache = {"us": [], "jp": [], "idx": []}
            app_state.market.current_indices_cache = {}
            app_state.market.target_indices_cache = {}
            mark_fn = getattr(app_state.market, "mark_watchlist_removed", None)
            clear_fn = getattr(app_state.market, "clear_watchlist_removed", None)
            for market, previous in (
                ("us", previous_us),
                ("jp", previous_jp),
                ("idx", previous_idx),
            ):
                defaults = _common._default_stock_names(market)
                if callable(mark_fn):
                    for symbol in previous:
                        if not any(
                            alias in defaults for alias in _stored_symbol_aliases(symbol, market)
                        ):
                            mark_fn(symbol, market)
                if callable(clear_fn):
                    for default_sym in defaults:
                        clear_fn(default_sym, market)
        for market, previous in (
            ("us", previous_us),
            ("jp", previous_jp),
            ("idx", previous_idx),
        ):
            defaults = _common._default_stock_names(market)
            for symbol in previous:
                if not any(
                    alias in defaults for alias in _stored_symbol_aliases(symbol, market)
                ):
                    _common._sync_realtime_symbol(symbol, market, register=False)
                    invalidate_stock_caches(symbol)
        try:
            app_state.payload_disk_cache.delete("indices_cache")
        except Exception as exc:
            current_app.logger.debug("Failed to delete indices_cache from disk cache: %s", exc)
        clear_cache_prefix("stocks")
        _common._announce_watchlist_state()
    schedule_sync_all_stocks_now()
    # "ok" keeps the unified success envelope; "success" is retained for the
    # existing frontend/settings.js and test consumers.
    return ok_response()


@views_bp.route("/api/heatmap")
@rate_limit(max_requests=30, window_seconds=60)
def api_heatmap() -> Any:
    """ヒートマップデータAPIエンドポイント"""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)
    parsed, err_resp = _parse_heatmap_request(request.args)
    if err_resp or parsed is None:
        return err_resp or error_response(ErrorCode.INVALID_MARKET)
    market = parsed.market
    symbols = POPULAR_US if market == "us" else POPULAR_JP

    cache_key = f"heatmap_{market}"

    cached_present, cached = _get_cached_value_if_present(cache_key, CACHE_DURATION_HEATMAP)
    if cached_present and cached:
        payload = cached if isinstance(cached, dict) else {"data": cached}
        return ok_response(payload)

    disk_cached = None
    try:
        disk_cached = app_state.payload_disk_cache.get(cache_key, ignore_ttl=True)
    except Exception as exc:
        logger.debug("Failed to read heatmap disk cache: %s", exc)
    has_usable_disk_cache = bool(isinstance(disk_cached, dict) and disk_cached.get("stocks"))

    with app_state.heatmap_fetch_lock:
        now = time.monotonic()
        if cache_key in app_state.heatmap_fetch_inflight:
            start_time = app_state.heatmap_fetch_start_times.get(cache_key)
            if start_time is None or now - start_time > 30.0:
                app_state.heatmap_fetch_inflight.discard(cache_key)
                app_state.heatmap_fetch_start_times.pop(cache_key, None)

        already_fetching = cache_key in app_state.heatmap_fetch_inflight
        if not already_fetching:
            app_state.heatmap_fetch_inflight.add(cache_key)
            app_state.heatmap_fetch_start_times[cache_key] = now

    refresh_in_progress = already_fetching
    if not already_fetching:
        try:
            future = app_state.execution.data_executor.submit(
                _fetch_heatmap_cached, cache_key, market, symbols, now
            )
            refresh_in_progress = True

            def _handle_cancelled_heatmap_fetch(done_future: Any) -> None:
                if not done_future.cancelled():
                    return
                with app_state.heatmap_fetch_lock:
                    if app_state.heatmap_fetch_start_times.get(cache_key) == now:
                        app_state.heatmap_fetch_inflight.discard(cache_key)
                        app_state.heatmap_fetch_start_times.pop(cache_key, None)

            if future is not None and hasattr(future, "add_done_callback"):
                future.add_done_callback(_handle_cancelled_heatmap_fetch)
        except queue.Full:
            with app_state.heatmap_fetch_lock:
                app_state.heatmap_fetch_inflight.discard(cache_key)
                app_state.heatmap_fetch_start_times.pop(cache_key, None)
            current_app.logger.warning("Heatmap fetch queue is full market=%s", market)
            if not has_usable_disk_cache:
                return error_response(
                    ErrorCode.TOO_MANY_REQUESTS,
                    details={
                        "reason": "ヒートマップ取得の処理容量を超えました。しばらくしてから再試行してください。"
                    },
                    status_code=503,
                )
        except Exception as exc:
            with app_state.heatmap_fetch_lock:
                app_state.heatmap_fetch_inflight.discard(cache_key)
                app_state.heatmap_fetch_start_times.pop(cache_key, None)
            logger.warning("Failed to submit heatmap fetch for %s: %s", market, exc)
            if not has_usable_disk_cache:
                return error_response(
                    ErrorCode.API_SERVICE_ERROR,
                    details={
                        "reason": "ヒートマップ取得の開始に失敗しました。しばらくしてから再試行してください。"
                    },
                    status_code=503,
                )

    if has_usable_disk_cache and isinstance(disk_cached, dict):
        # Disk entries are served regardless of TTL, so they must be labelled
        # as stale (the client was stamping them with the current time) and
        # polled while a refresh is actually running.
        payload = dict(disk_cached)
        payload["stale"] = True
        if refresh_in_progress:
            payload["fetching"] = True
        return ok_response(payload)

    return ok_response(
        stocks=[],
        fetching=True,
        message="ヒートマップデータを取得中です。しばらくしてから再読み込みしてください。",
    )
