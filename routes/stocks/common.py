# routes/stocks/common.py
"""Common helpers, types, and utilities for stock route handlers."""

from __future__ import annotations

import copy
import inspect
import json
import logging
import math
import numbers
import time
from contextlib import nullcontext
from typing import Any, Protocol, runtime_checkable

from flask import current_app, request

import app_bg as _bg_mod
import services.market_data_service as _mkt_service_mod
import utils.caching as _caching_mod
import utils.market_utils as _market_utils_mod
import utils.networking as _net_mod
import utils.stock_payload as _payload_mod
import utils.storage as _storage_mod
from app_state import app_state
from constants import (
    CACHE_DURATION_HEATMAP,
    MAX_USER_WATCHLIST_ITEMS,
)
from error_codes import ErrorCode
from services.market_data_service import build_heatmap_payload
from utils.normalization import is_jp_stock_code, normalize_symbol_for_market
from utils.stock_payload import (
    _default_stock_names,
    _get_stock_container,
    error_response,
)

logger = logging.getLogger(__name__)

_WATCHLIST_MARKET_LABELS = {"us": "米国", "jp": "日本", "idx": "インデックス/ETF"}

# Upper bound on digits accepted for Last-Event-ID (sequence ids are masked to
# 32 bits; allow headroom without inviting huge-int parsing).
_MAX_LAST_EVENT_ID_DIGITS = 20


@runtime_checkable
class _TolistProducer(Protocol):
    """Structural boundary for NumPy/pandas values exposing ``tolist()``.

    ``isinstance`` against this runtime-checkable protocol narrows the value
    to its declared ``tolist() -> list`` signature for both static checkers,
    replacing the ``hasattr`` + ``callable`` guard whose narrowed attribute
    type is ``object`` (not iterable). Values without a callable ``tolist``
    do not satisfy the protocol and keep the ``to_dict``/scalar fallbacks.
    """

    def tolist(self) -> list[Any]: ...


def require_trusted_or_admin(req: Any, require_origin: bool = True) -> tuple[bool, str]:
    return _net_mod.require_trusted_or_admin(req, require_origin=require_origin)


def require_sse_auth(req: Any) -> tuple[bool, str]:
    return _net_mod.require_sse_auth(req)


def save_user_stocks() -> None:
    return _storage_mod.save_user_stocks()


def _user_stocks_mutation_lock() -> Any:
    """Return the process-wide lock serializing watchlist/portfolio mutations."""
    return getattr(app_state.market, "user_stocks_mutation_lock", None) or nullcontext()


def is_market_open(market: str) -> bool:
    return _market_utils_mod.is_market_open(market)


def _resolver_accepts_real_data_only(resolver: Any) -> bool:
    """Return whether *resolver* can accept the ``real_data_only`` keyword.

    Test doubles and older wrappers may expose only ``include_portfolio``.
    Inspecting the callable (including a ``MagicMock``'s ``side_effect``)
    preserves that compatibility without catching the resolver's own
    ``TypeError`` and silently replaying it with a weaker data policy.
    """
    target = getattr(resolver, "side_effect", None)
    if target is None or not callable(target):
        target = resolver
    try:
        parameters = inspect.signature(target).parameters
    except (TypeError, ValueError):
        # Builtins/C callables cannot always be introspected; the production
        # resolver accepts the keyword, so prefer the complete call.
        return True
    if "real_data_only" in parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def resolve_stocks_for_response(
    include_portfolio: bool = False, real_data_only: bool = False
) -> dict[str, list[Any]]:
    """Resolve the stock response with the caller's real-data policy intact.

    Do not retry after ``TypeError``: that used to catch malformed-row bugs
    raised deep inside the resolver, silently drop ``real_data_only=True`` and
    return interpolated rows for a Mode-2 (real data only) stream.  A second
    call also repeated the resolver's PTS registration side effects.  Any
    ``TypeError`` here is a real defect and must surface.
    """
    resolver = _payload_mod._resolve_stocks_for_response
    if _resolver_accepts_real_data_only(resolver):
        return resolver(
            include_portfolio=include_portfolio, real_data_only=real_data_only
        )
    # Compatibility for a legacy double that predates real_data_only.  The
    # resolver's own TypeError is never caught here.
    return resolver(include_portfolio=include_portfolio)


def resolve_indices_for_response() -> dict[str, Any]:
    return _payload_mod._resolve_indices_for_response()


def get_stock_info_cached(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _payload_mod.get_stock_info_cached(*args, **kwargs)


def fetch_stocks_batch_dispatch(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    return _bg_mod.fetch_stocks_batch(*args, **kwargs)


def schedule_sync_all_stocks_now(force: bool = False) -> bool:
    return _bg_mod.schedule_sync_all_stocks_now(force=force)


def get_cached_dispatch(
    key: str, fetch_func: Any, duration: float = 300, valid_func: Any = None
) -> Any:
    return _caching_mod.get_cached(key, fetch_func, duration=duration, valid_func=valid_func)


def build_screener_base_rows_dispatch(
    stocks_data: dict[str, Any], market_filter: str
) -> list[dict[str, Any]]:
    return _mkt_service_mod.build_screener_base_rows(stocks_data, market_filter)


def build_screener_enrichment_dispatch(
    pop_unseen_items: list[tuple[str, str, str]],
    q_symbol: str | None,
    fetch_batch_fn: Any = None,
    get_info_fn: Any = None,
) -> dict[str, dict[str, Any]]:
    return _mkt_service_mod.build_screener_enrichment(
        pop_unseen_items,
        q_symbol,
        fetch_batch_fn=fetch_batch_fn or fetch_stocks_batch_dispatch,
        get_info_fn=get_info_fn or get_stock_info_cached,
    )


def build_popular_symbol_items_dispatch(
    market_filter: str,
    q: str,
    seen_symbols: set[str],
    pop_sources: list[tuple[str, Any]],
) -> list[tuple[str, str, str]]:
    return _mkt_service_mod.build_popular_symbol_items(market_filter, q, seen_symbols, pop_sources)


def _json_safe(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN/±Inf) and pandas NA/NaT with None,
    convert temporal and numpy/scalar types to standard Python types for strict JSON serialization."""
    if isinstance(value, bool):
        return value
    if type(value).__name__ in ("bool_", "bool"):
        return bool(value)
    if isinstance(value, numbers.Integral):
        try:
            if math.isfinite(float(value)):
                return int(value)
        except (TypeError, ValueError, OverflowError):
            pass
        return None
    if isinstance(value, numbers.Real):
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return numeric if math.isfinite(numeric) else None
    if isinstance(value, (str, type(None))):
        return value
    if isinstance(value, dict):
        return {str(k) if not isinstance(k, str) else k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return [_json_safe(v) for v in sorted(value, key=str)]
    if isinstance(value, _TolistProducer):
        try:
            return [_json_safe(v) for v in value.tolist()]
        except Exception:
            pass
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _json_safe(value.to_dict())
        except Exception:
            pass
    try:
        import pandas as pd

        if pd.isna(value):
            return None
    except Exception:
        pass
    if hasattr(value, "isoformat") and callable(value.isoformat):
        try:
            return value.isoformat()
        except Exception:
            pass
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
        return value
    except (TypeError, ValueError):
        return str(value)


def _parse_last_event_id() -> int:
    """Parse the client's last-seen SSE event id (standard header or query param).

    Both sources are parsed independently: a malformed or negative header value
    (set by a proxy or polyfill) must not discard an otherwise valid
    ``last_event_id`` query parameter, and an unparseable query value must not
    mask a valid header. The first valid non-negative integer wins.
    """
    for raw in (
        request.headers.get("Last-Event-ID"),
        request.args.get("last_event_id"),
    ):
        if not raw:
            continue
        stripped = raw.strip()
        # Accept only a bounded ASCII decimal. Python's int() also parses
        # underscores, a leading sign and non-ASCII decimal digits, which are
        # not valid SSE event ids and would alias unrelated sequences.
        if (
            not stripped
            or len(stripped) > _MAX_LAST_EVENT_ID_DIGITS
            or not stripped.isascii()
            or not stripped.isdigit()
        ):
            continue
        value = int(stripped)
        if value >= 0:
            return value
    return 0


def _replay_frame_for_entry(seq: int, kind: str, payload: Any, sse_mode: int) -> str | None:
    """Rebuild an SSE frame for a buffered event during Last-Event-ID replay."""
    try:
        if kind == "frame":
            return f"id: {seq}\n{payload}"
        if sse_mode != 2 or kind not in ("delta", "pts_delta"):
            return None
        from services.realtime_engine import realtime_market_engine

        if kind == "delta":
            store = realtime_market_engine.market_store
            event_name = "realtime_update"
        else:
            store = realtime_market_engine.pts_store
            event_name = "pts_update"
        resolved: dict[str, Any] = {}
        with realtime_market_engine.store_lock:
            for sym in payload:
                cur = store.get(sym)
                if cur is not None:
                    resolved[sym] = copy.deepcopy(cur) if isinstance(cur, dict) else cur
        if not resolved:
            return None
        data = json.dumps(
            _json_safe({"stream_event": event_name, "deltas": resolved}),
            allow_nan=False,
        )
        return f"id: {seq}\nevent: {event_name}\ndata: {data}\n\n"
    except Exception as exc:
        logger.warning(
            "Failed to rebuild SSE replay frame seq=%s kind=%s (mode=%d): %s",
            seq,
            kind,
            sse_mode,
            exc,
        )
        return None


def _sync_realtime_symbol(symbol: str, market: str, register: bool) -> None:
    """Keep the realtime market engine's subscription list in sync with the watchlist."""
    try:
        from services.realtime_engine import realtime_market_engine

        if register:
            realtime_market_engine.register_symbol(symbol, market)
        else:
            realtime_market_engine.unregister_symbol(symbol, market)
    except Exception:
        current_app.logger.debug(
            "Realtime engine symbol sync skipped for %s/%s (register=%s)",
            market,
            symbol,
            register,
        )


def _stored_symbol_aliases(symbol: str, market: str) -> tuple[str, ...]:
    """Return all persisted spellings for one logical watchlist symbol."""
    if market != "jp":
        return (symbol,)

    canonical = normalize_symbol_for_market(symbol, market)
    aliases = [canonical]
    if canonical.endswith(".T") and is_jp_stock_code(canonical[:-2]):
        aliases.append(canonical[:-2])
    return tuple(aliases)


def _watchlist_has_capacity(market: str, extra: int = 1) -> bool:
    """Return True if ``extra`` more user entries fit in the market's watchlist."""
    container = _get_stock_container(market)
    if container is None:
        return False
    default_symbols = _default_stock_names(market)
    user_entry_count = sum(symbol not in default_symbols for symbol in container)
    return user_entry_count + extra <= MAX_USER_WATCHLIST_ITEMS


def _watchlist_capacity_error(market: str) -> Any:
    """Build the fixed 400 error used when a market's watchlist cap is exceeded."""
    label = _WATCHLIST_MARKET_LABELS.get(market, market)
    return error_response(
        ErrorCode.INVALID_INPUT,
        details={
            "reason": f"{label}市場の銘柄は最大 {MAX_USER_WATCHLIST_ITEMS} 件まで登録できます"
        },
        status_code=400,
    )


def _announce_watchlist_state() -> None:
    """Notify both SSE modes after a watchlist membership mutation.

    Callers run after the mutation has already been persisted; an SSE
    serialization/broadcast failure must not turn a successful, durable
    mutation into an HTTP 500 (the next sync/announce reconciles the live
    stream), so each step is isolated and logged.
    """
    from app_bg import (
        _invalidate_sse_payload_cache,
        announce_current_market_state,
        announce_real_market_state,
    )

    try:
        _invalidate_sse_payload_cache()
    except Exception as exc:
        logger.warning("Failed to invalidate SSE payload cache after watchlist mutation: %s", exc)
    for label, announce in (
        ("current", announce_current_market_state),
        ("real", announce_real_market_state),
    ):
        try:
            announce()
        except Exception as exc:
            logger.warning(
                "Failed to announce %s market state after watchlist mutation: %s", label, exc
            )


def _fetch_heatmap_cached(
    cache_key: str,
    market: str,
    symbols: list[str],
    fetch_token: float | None = None,
) -> None:
    """バックグラウンドexecutorから呼ばれ、ヒートマップを取得してキャッシュに格納する。

    ``fetch_token`` is the start timestamp recorded by the request that
    submitted this job.  A stale job whose 30s timeout was already reclaimed by
    a newer request must not clear the newer request's inflight marker; only
    the owner of the currently recorded token may do that.  Background
    pre-warm callers pass ``None`` and never own a request marker.
    """
    try:
        res = _caching_mod.get_cached(
            cache_key,
            lambda: build_heatmap_payload(
                market, symbols, fetch_batch_fn=_bg_mod.fetch_stocks_batch
            ),
            duration=CACHE_DURATION_HEATMAP,
        )
        if res and isinstance(res, dict) and res.get("stocks"):
            try:
                # Record the snapshot time so a later cold start can label the
                # disk-cached tiles honestly instead of stamping them "now".
                app_state.payload_disk_cache.set(
                    cache_key, {**res, "updated_at": time.time()}
                )
            except Exception as exc:
                logger.debug("Failed to save heatmap payload to disk cache: %s", exc)
    except Exception:
        logger.exception("Failed to fetch heatmap cached for key %s", cache_key)
    finally:
        if fetch_token is not None:
            with app_state.heatmap_fetch_lock:
                if app_state.heatmap_fetch_start_times.get(cache_key) == fetch_token:
                    app_state.heatmap_fetch_inflight.discard(cache_key)
                    app_state.heatmap_fetch_start_times.pop(cache_key, None)
