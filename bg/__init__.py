# bg/__init__.py
"""Background services package for market data synchronization and SSE broadcasting."""

from __future__ import annotations

import bg.common as _bg_common_mod
import bg.leader_election as _bg_leader_mod
import bg.sync_worker as _bg_sync_mod
from bg.common import (
    _SSE_KEEPALIVE_FRAME,
    FULL_SNAPSHOT_INTERVAL,
    _announce_frame,
    _build_sse_diff,
    _build_sse_light_stocks_payload,
    _invalidate_sse_payload_cache,
    _raw_announce_current_market_state,
    _sse_payload_lock,
    announce_current_market_state,
    announce_real_market_state,
)
from bg.leader_election import (
    _ATOMIC_LOCK_STALE_SEC,
    APP_DATA_DIR,
    _pid_is_alive,
    _release_leader_lock,
    _set_is_sync_leader,
    _try_acquire_atomic_lock,
    _try_acquire_leader_lock,
    bg_leader_election_loop,
    is_leader,
)
from bg.sse_interpolator import (
    _fluctuate_indices,
    _interpolate_and_fluctuate_market,
    bg_interpolate_loop,
)
from bg.sync_worker import (
    _BATCH_INVALID_MARKER,
    SYNC_STALE_LOCK_WAIT_SEC,
    SYNC_STALE_TIMEOUT_SEC,
    _auto_remove_invalid_symbols,
    _handle_yfinance_error,
    _invalid_tuple_if_applicable,
    _is_batch_result_invalid,
    _prepare_sync_items,
    _process_fetched_stocks,
    _recover_stale_sync_state_if_needed,
    _run_scheduled_sync_job,
    _set_sync_generation,
    _start_background_threads,
    _sync_execution_lock,
    _update_indices_data,
    _warm_payload_cache_from_disk,
    _watchdog_restart_dead_realtime_engine,
    bg_yahoo_fetch_loop,
    extract_batch_history,
    fetch_index_data,
    fetch_stock,
    fetch_stocks_batch,
    schedule_sync_all_stocks_now,
    start_background_worker,
    sync_all_stocks_now,
)
from constants import SIMULATE_FLUCTUATION
from utils.market_utils import is_market_open
from utils.stock_payload import (
    _default_stock_names,
    _get_stock_container,
    _strip_portfolio_fields,
    build_stock_payload,
)
from utils.storage import load_user_stocks, save_user_stocks

_DYNAMIC_EXPORTS: dict[str, object] = {
    "_sse_full_snapshot_counter": _bg_common_mod,
    "_sse_payload_cache": _bg_common_mod,
    "_sse_payload_cached_generation": _bg_common_mod,
    "_sse_payload_generation": _bg_common_mod,
    "_sse_payload_jp_open": _bg_common_mod,
    "_sse_payload_us_open": _bg_common_mod,
    "_sse_payload_yf_limited": _bg_common_mod,
    "_sse_prev_indices": _bg_common_mod,
    "_sse_prev_stocks": _bg_common_mod,
    "_LEADER_LOCK_FILE": _bg_leader_mod,
    "_is_sync_leader": _bg_leader_mod,
    "_last_loaded_mtimes": _bg_sync_mod,
    "_sync_generation": _bg_sync_mod,
    "_sync_start_time": _bg_sync_mod,
}

__all__ = [
    "APP_DATA_DIR",
    "FULL_SNAPSHOT_INTERVAL",
    "SIMULATE_FLUCTUATION",
    "SYNC_STALE_LOCK_WAIT_SEC",
    "SYNC_STALE_TIMEOUT_SEC",
    "_ATOMIC_LOCK_STALE_SEC",
    "_BATCH_INVALID_MARKER",
    "_SSE_KEEPALIVE_FRAME",
    "_announce_frame",
    "_auto_remove_invalid_symbols",
    "_build_sse_diff",
    "_build_sse_light_stocks_payload",
    "_default_stock_names",
    "_fluctuate_indices",
    "_get_stock_container",
    "_handle_yfinance_error",
    "_interpolate_and_fluctuate_market",
    "_invalid_tuple_if_applicable",
    "_invalidate_sse_payload_cache",
    "_is_batch_result_invalid",
    "_pid_is_alive",
    "_prepare_sync_items",
    "_process_fetched_stocks",
    "_raw_announce_current_market_state",
    "_recover_stale_sync_state_if_needed",
    "_release_leader_lock",
    "_run_scheduled_sync_job",
    "_set_is_sync_leader",
    "_set_sync_generation",
    "_sse_payload_lock",
    "_start_background_threads",
    "_strip_portfolio_fields",
    "_sync_execution_lock",
    "_try_acquire_atomic_lock",
    "_try_acquire_leader_lock",
    "_update_indices_data",
    "_warm_payload_cache_from_disk",
    "_watchdog_restart_dead_realtime_engine",
    "announce_current_market_state",
    "announce_real_market_state",
    "bg_interpolate_loop",
    "bg_leader_election_loop",
    "bg_yahoo_fetch_loop",
    "build_stock_payload",
    "extract_batch_history",
    "fetch_index_data",
    "fetch_stock",
    "fetch_stocks_batch",
    "is_leader",
    "is_market_open",
    "load_user_stocks",
    "save_user_stocks",
    "schedule_sync_all_stocks_now",
    "start_background_worker",
    "sync_all_stocks_now",
]

__all__ += list(_DYNAMIC_EXPORTS)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_DYNAMIC_EXPORTS))


def __getattr__(name: str) -> object:
    mod = _DYNAMIC_EXPORTS.get(name)
    if mod is not None:
        return getattr(mod, name)
    raise AttributeError(f"module 'bg' has no attribute {name!r}")
