# bg/sync/control.py
"""Orchestration: full sync, scheduling, fetch loop, watchdog, worker startup.

Pure move from `bg.sync_worker`. The app_bg mirror delegation
(`target is not <self>` guards) is unchanged, so conftest stubs and test
overrides on `app_bg` keep working.
"""

from __future__ import annotations

import copy
import logging
import queue
import threading
import time
from typing import Any

from requests.exceptions import RequestException

from app_state import app_state
from bg.common import (
    _invalidate_sse_payload_cache,
    announce_current_market_state,
)
from bg.leader_election import bg_leader_election_loop, is_leader
from bg.sse_interpolator import bg_interpolate_loop
from bg.sync.fetch import fetch_stocks_batch
from bg.sync.process import (
    _auto_remove_invalid_symbols,
    _is_stale_sync_generation,
    _prepare_sync_items,
    _process_fetched_stocks,
    _update_indices_data,
    _warm_payload_cache_from_disk,
)
from bg.sync.state import (
    _BG_LOOP_MARKER_ATTR,
    SYNC_STALE_LOCK_WAIT_SEC,
    SYNC_STALE_TIMEOUT_SEC,
    _clear_wedged_sync_lock,
    _consume_stale_takeover_pending,
    _get_app_bg_attr,
    _get_sync_execution_lock,
    _get_sync_generation,
    _is_app_bg_delegate,
    _is_wedged_sync_lock,
    _mark_wedged_sync_lock,
    _next_sync_generation,
    _recover_stale_sync_state_if_needed,
    _rotate_sync_execution_lock_if_default,
    _set_stale_takeover_pending,
    _set_sync_start_time,
)
from constants import (
    SSE_MARKET_OPEN_SLEEP,
    SSE_YAHOO_FETCH_MARKET_CLOSED_SLEEP,
    SSE_YAHOO_FETCH_MARKET_OPEN_SLEEP,
    SSE_YAHOO_FETCH_NO_LISTENER_SLEEP,
)
from services.stock_provider import YFException, YFRateLimitError, YFTickerMissingError
from utils.market_utils import is_market_open
from utils.threading import DaemonThreadPoolExecutor

logger = logging.getLogger("bg.sync_worker")
_active_scheduled_job_token: object | None = None



def sync_all_stocks_now(force_fetch: bool = False) -> None:
    """Yahoo Financeから全銘柄を一括同期し、ターゲットキャッシュを更新する"""
    target = _get_app_bg_attr("sync_all_stocks_now", None)
    if target is not None and target is not sync_all_stocks_now:
        return target(force_fetch=force_fetch)

    lock = _get_sync_execution_lock()
    if not lock.acquire(blocking=False):
        recovered_now = _recover_stale_sync_state_if_needed()
        takeover_pending = _consume_stale_takeover_pending()
        if not recovered_now and not takeover_pending and not _is_wedged_sync_lock(lock):
            logger.info("Sync already in progress, skipping.")
            with app_state.market.sync_schedule_lock:
                app_state.market.sync_pending = True
                if force_fetch:
                    app_state.market.sync_forced = True
            return
        wait_sec = float(
            _get_app_bg_attr("SYNC_STALE_LOCK_WAIT_SEC", SYNC_STALE_LOCK_WAIT_SEC)
        )
        lock = _get_sync_execution_lock()
        if not lock.acquire(timeout=wait_sec):
            logger.critical(
                "Sync lock takeover timed out after %.0fs; the previous sync is still wedged.",
                wait_sec,
            )
            _mark_wedged_sync_lock(lock)
            rotated = _rotate_sync_execution_lock_if_default(lock)
            if rotated is not lock:
                rotate_exec_fn = getattr(
                    app_state.execution, "rotate_sync_refresh_executor", None
                )
                if callable(rotate_exec_fn):
                    rotate_exec_fn()
            # A forced request carries user intent (manual refresh) that the
            # periodic loop does not reproduce. Record it before returning so
            # the next scheduled run still honours it instead of dropping the
            # request silently. Non-forced calls need no marker: the periodic
            # fetch loop would perform the same work anyway.
            if force_fetch:
                with app_state.market.sync_schedule_lock:
                    app_state.market.sync_pending = True
                    app_state.market.sync_forced = True
            return
        if lock is not _get_sync_execution_lock():
            # A concurrent waiter timed out during our wait and rotated the
            # global lock. Another sync may already run under the new lock, so
            # never enter the sync body holding a superseded one (it would run
            # concurrently with it).
            try:
                lock.release()
            except RuntimeError:
                pass
            logger.warning(
                "Sync lock was rotated while waiting; deferring to the new lock owner."
            )
            if force_fetch:
                with app_state.market.sync_schedule_lock:
                    app_state.market.sync_pending = True
                    app_state.market.sync_forced = True
            return
    _clear_wedged_sync_lock(lock)
    with app_state.market.is_syncing_lock:
        _set_stale_takeover_pending(False)

    # Bound before the try so the finally block can always reference it (H-1).
    sync_generation = 0
    sync_succeeded = False
    try:
        with app_state.market.is_syncing_lock:
            app_state.market.is_syncing = True
            # Elapsed-time budget: staleness is measured against a monotonic
            # clock, so an NTP/manual clock jump cannot mark a healthy sync
            # stale (allowing a concurrent run) or hide a wedged one.
            _set_sync_start_time(time.monotonic())
            # Atomic increment returning this run's generation (C-1): a lost
            # update here would let a stale run clear a newer run's is_syncing.
            sync_generation = _next_sync_generation()

        is_leader_flag = _get_app_bg_attr("_is_sync_leader", None)
        if is_leader_flag is None:
            is_leader_flag = is_leader()
        is_leader_flag = bool(is_leader_flag)
        if not is_leader_flag:
            logger.debug("Follower process: reloading cache from disk payloads")
            warm_fn = _get_app_bg_attr(
                "_warm_payload_cache_from_disk", _warm_payload_cache_from_disk
            )
            try:
                warm_fn(sync_current=True)
            except TypeError:
                warm_fn()
            inval_fn = _get_app_bg_attr(
                "_invalidate_sse_payload_cache", _invalidate_sse_payload_cache
            )
            inval_fn()
            ann_fn = _get_app_bg_attr(
                "announce_current_market_state", announce_current_market_state
            )
            ann_fn()
            sync_succeeded = True
            return
        with app_state.cache.sse_data_lock:
            if getattr(app_state.market, "current_indices_cache", None) is None:
                app_state.market.current_indices_cache = {}
            target_empty = not any(
                app_state.market.target_stocks_cache.get(m) for m in ("us", "jp", "idx")
            )
        if target_empty:
            warm_fn = _get_app_bg_attr(
                "_warm_payload_cache_from_disk", _warm_payload_cache_from_disk
            )
            warm_fn()

        with app_state.cache.sse_data_lock:
            has_targets = any(
                app_state.market.target_stocks_cache.get(m) for m in ("us", "jp", "idx")
            )
        if has_targets:
            # Only mark that a sync was attempted here (so requests do not block
            # during the fetch). Completion is recorded exclusively on actual
            # success below / in the finally guard (H-1).
            app_state.market.first_sync_attempted = True

        prep_fn = _get_app_bg_attr("_prepare_sync_items", _prepare_sync_items)
        items = prep_fn(force_load=not target_empty, force_fetch=force_fetch)

        snapshot_ts_ms = int(time.time() * 1000)
        fetch_batch_fn = _get_app_bg_attr("fetch_stocks_batch", fetch_stocks_batch)
        fetched_items = fetch_batch_fn(items, snapshot_ts_ms=snapshot_ts_ms)
        has_live_fetched = any(isinstance(item, dict) and item for item in fetched_items)

        if _is_stale_sync_generation(sync_generation, allow_zero=True):
            logger.info(
                "Discarding stale stock sync generation %s before invalid-symbol cleanup",
                sync_generation,
            )
            return

        auto_rm_fn = _get_app_bg_attr("_auto_remove_invalid_symbols", _auto_remove_invalid_symbols)
        auto_rm_fn(items, fetched_items)

        proc_fn = _get_app_bg_attr("_process_fetched_stocks", _process_fetched_stocks)
        result = proc_fn(fetched_items, sync_generation)

        if items and (result.is_empty or not has_live_fetched):
            logger.warning("Stock sync produced no valid items; preserving previous target cache.")
            if target_empty:
                inval_fn = _get_app_bg_attr(
                    "_invalidate_sse_payload_cache", _invalidate_sse_payload_cache
                )
                inval_fn()
                ann_fn = _get_app_bg_attr(
                    "announce_current_market_state", announce_current_market_state
                )
                ann_fn()
            return

        # R17-05: verify the generation before indices update and again under
        # sse_data_lock before publishing stocks, so a stale sync cannot overwrite
        # indices or stocks from a newer sync generation.
        with app_state.market.is_syncing_lock:
            if sync_generation != 0 and sync_generation != _get_sync_generation():
                logger.info(
                    "Discarding stale stock sync generation %s before cache publish",
                    sync_generation,
                )
                return
        update_idx_fn = _get_app_bg_attr("_update_indices_data", _update_indices_data)
        if getattr(result, "has_fresh", False):
            update_idx_fn(
                result.fresh_idx,
                result.fresh_us,
                result.fresh_jp,
                sync_generation=sync_generation,
            )
        else:
            update_idx_fn(result.idx, result.us, result.jp, sync_generation=sync_generation)
        with app_state.cache.sse_data_lock:
            with app_state.market.is_syncing_lock:
                if sync_generation != 0 and sync_generation != _get_sync_generation():
                    logger.info(
                        "Discarding stale stock sync generation %s inside publish lock",
                        sync_generation,
                    )
                    return
            app_state.market.current_stocks_cache = copy.deepcopy(
                app_state.market.target_stocks_cache
            )
        try:
            from constants import POPULAR_JP, POPULAR_US
            from routes.stocks.common import _fetch_heatmap_cached

            app_state.execution.data_executor.submit(
                _fetch_heatmap_cached, "heatmap_us", "us", POPULAR_US
            )
            app_state.execution.data_executor.submit(
                _fetch_heatmap_cached, "heatmap_jp", "jp", POPULAR_JP
            )
        except Exception as prewarm_exc:
            logger.debug("Heatmap pre-warm submission skipped: %s", prewarm_exc)

        inval_fn = _get_app_bg_attr(
            "_invalidate_sse_payload_cache", _invalidate_sse_payload_cache
        )
        inval_fn()
        announce_current_market_state()
        sync_succeeded = True
        logger.info("Sync completed.")
    except (
        RequestException,
        ValueError,
        TypeError,
        KeyError,
        OSError,
        RuntimeError,
        YFException,
        YFTickerMissingError,
        YFRateLimitError,
    ):
        logger.exception("sync_all_stocks_now error")
        raise
    finally:
        try:
            # A sync is considered attempted regardless of outcome (H-1).
            app_state.market.first_sync_attempted = True
            # Completion is recorded ONLY when the sync actually succeeded; a
            # failed run must not advance the completion timestamp (H-1).
            if sync_succeeded:
                app_state.market.first_sync_completed_at = time.time()
            with app_state.market.is_syncing_lock:
                # Clear is_syncing only when this run still owns the current
                # generation, so a stale run cannot release a newer run's flag
                # and enable a double sync (C-1).
                if sync_generation == _get_sync_generation():
                    app_state.market.is_syncing = False
        finally:
            try:
                lock.release()
            except RuntimeError:
                pass
            if not app_state.execution.shutdown_event.is_set():
                should_reschedule = False
                with app_state.market.sync_schedule_lock:
                    if app_state.market.sync_pending and not app_state.market.sync_scheduled:
                        app_state.market.sync_pending = False
                        should_reschedule = True
                if should_reschedule:
                    schedule_fn = _get_app_bg_attr(
                        "schedule_sync_all_stocks_now",
                        schedule_sync_all_stocks_now,
                    )
                    if not schedule_fn() and not app_state.execution.shutdown_event.is_set():
                        with (
                            app_state.market.sync_schedule_lock,
                            app_state.market.is_syncing_lock,
                        ):
                            if (
                                not app_state.market.sync_scheduled
                                and not app_state.market.is_syncing
                            ):
                                app_state.market.sync_pending = True


def _run_scheduled_sync_job(job_token: object | None = None) -> None:
    """スケジュールされた同期ジョブを実行"""
    global _active_scheduled_job_token
    forced = False
    with app_state.market.sync_schedule_lock:
        if getattr(app_state.market, "sync_forced", False):
            forced = True
            app_state.market.sync_forced = False
    try:
        sync_all_stocks_now(force_fetch=forced)
    finally:
        with app_state.market.sync_schedule_lock:
            is_owner = (
                job_token is None
                or _active_scheduled_job_token is None
                or _active_scheduled_job_token is job_token
            )
            if is_owner:
                app_state.market.sync_scheduled = False
                app_state.market._sync_scheduled_at = 0.0
                _active_scheduled_job_token = None
            pending = app_state.market.sync_pending
            if pending:
                app_state.market.sync_pending = False
        if pending and not app_state.execution.shutdown_event.is_set():
            logger.info("Triggering pending stock sync.")
            if (
                not schedule_sync_all_stocks_now()
                and not app_state.execution.shutdown_event.is_set()
            ):
                with (
                    app_state.market.sync_schedule_lock,
                    app_state.market.is_syncing_lock,
                ):
                    if (
                        not app_state.market.sync_scheduled
                        and not app_state.market.is_syncing
                    ):
                        app_state.market.sync_pending = True


def schedule_sync_all_stocks_now(
    force: bool = False,
    *,
    facade_globals: dict[str, Any] | None = None,
) -> bool:
    """同期ジョブをスケジュール"""
    global _active_scheduled_job_token
    if facade_globals is None:
        target = _get_app_bg_attr("schedule_sync_all_stocks_now", None)
        if (
            target is not None
            and target is not schedule_sync_all_stocks_now
            and not _is_app_bg_delegate(target)
        ):
            return bool(target(force=force))
        recover_fn = _get_app_bg_attr(
            "_recover_stale_sync_state_if_needed",
            _recover_stale_sync_state_if_needed,
        )
        job = _get_app_bg_attr("_run_scheduled_sync_job", _run_scheduled_sync_job)
    else:
        recover_fn = facade_globals.get(
            "_recover_stale_sync_state_if_needed",
            _recover_stale_sync_state_if_needed,
        )
        job = facade_globals.get("_run_scheduled_sync_job", _run_scheduled_sync_job)

    stale_recovered = False
    job_token = object()
    with app_state.market.sync_schedule_lock:
        prev_forced = bool(getattr(app_state.market, "sync_forced", False))
        prev_token = _active_scheduled_job_token
        if force:
            app_state.market.sync_forced = True
        with app_state.market.is_syncing_lock:
            if app_state.market.is_syncing:
                if recover_fn():
                    stale_recovered = True
                    app_state.market.sync_scheduled = False
                else:
                    app_state.market.sync_pending = True
                    return False
        if not stale_recovered and _is_wedged_sync_lock(_get_sync_execution_lock()):
            # Also recover if an earlier stale takeover cleared is_syncing without clearing sync_scheduled.
            stale_recovered = True
            app_state.market.sync_scheduled = False
            app_state.market._sync_scheduled_at = 0.0
        if app_state.market.sync_scheduled:
            scheduled_at = float(getattr(app_state.market, "_sync_scheduled_at", 0.0) or 0.0)
            stale_timeout = float(
                _get_app_bg_attr("SYNC_STALE_TIMEOUT_SEC", SYNC_STALE_TIMEOUT_SEC)
            )
            with app_state.market.is_syncing_lock:
                currently_syncing = bool(app_state.market.is_syncing)
            if (
                not currently_syncing
                and scheduled_at > 0.0
                and (time.monotonic() - scheduled_at) > stale_timeout
            ):
                logger.warning(
                    "Queued stock sync stayed unstarted for >%.0fs; rotating sync executor.",
                    stale_timeout,
                )
                rotate_exec_fn = getattr(
                    app_state.execution, "rotate_sync_refresh_executor", None
                )
                if callable(rotate_exec_fn):
                    rotate_exec_fn()
                stale_recovered = True
                app_state.market.sync_scheduled = False
                app_state.market._sync_scheduled_at = 0.0
            else:
                app_state.market.sync_pending = True
                return False
        app_state.market.sync_scheduled = True
        app_state.market._sync_scheduled_at = time.monotonic()
        _active_scheduled_job_token = job_token

    def _run_bound_job() -> None:
        if job is _run_scheduled_sync_job:
            _run_scheduled_sync_job(job_token=job_token)
        else:
            job()

    try:
        exec_obj = app_state.execution.sync_refresh_executor
        if stale_recovered and isinstance(exec_obj, DaemonThreadPoolExecutor):
            if app_state.execution.shutdown_event.is_set():
                raise RuntimeError("Application is shutting down")
            # Stale sync worker is still wedged on max_workers=1 executor; bypass
            # its blocked queue so recovery runs immediately.
            recovery_thread = threading.Thread(
                target=_run_bound_job,
                daemon=True,
                name="StockSyncRecovery",
            )
            recovery_thread.start()
            register_fn = getattr(app_state.execution, "register_background_thread", None)
            if callable(register_fn):
                register_fn(recovery_thread)
        else:
            exec_obj.submit(_run_bound_job)
        return True
    except queue.Full as exc:
        with app_state.market.sync_schedule_lock:
            app_state.market.sync_scheduled = False
            app_state.market._sync_scheduled_at = 0.0
            if _active_scheduled_job_token is job_token:
                _active_scheduled_job_token = prev_token
            if force and not getattr(app_state.market, "sync_pending", False):
                app_state.market.sync_forced = prev_forced
        logger.warning("Failed to schedule stock sync (queue full): %s", exc)
        return False
    except (RuntimeError, AttributeError, ValueError) as exc:
        with app_state.market.sync_schedule_lock:
            app_state.market.sync_scheduled = False
            app_state.market._sync_scheduled_at = 0.0
            if _active_scheduled_job_token is job_token:
                _active_scheduled_job_token = prev_token
            if force and not getattr(app_state.market, "sync_pending", False):
                app_state.market.sync_forced = prev_forced
        logger.warning("Failed to schedule stock sync: %s", exc)
        return False


def bg_yahoo_fetch_loop() -> None:
    """Yahoo Financeデータの定期取得ループ"""
    target = _get_app_bg_attr("bg_yahoo_fetch_loop", None)
    if target is not None and target is not bg_yahoo_fetch_loop:
        return target()

    app_state.execution.shutdown_event.wait(SSE_MARKET_OPEN_SLEEP)

    while not app_state.execution.shutdown_event.is_set():
        try:
            sync_all_stocks_now()
        except Exception:
            logger.exception("sync_all_stocks_now failed")

        try:
            listener_count = (
                app_state.sse_announcer_mode1.listener_count()
                + app_state.sse_announcer_mode2.listener_count()
            )
            if listener_count == 0:
                app_state.execution.shutdown_event.wait(SSE_YAHOO_FETCH_NO_LISTENER_SLEEP)
            elif not is_market_open("us") and not is_market_open("jp"):
                app_state.execution.shutdown_event.wait(SSE_YAHOO_FETCH_MARKET_CLOSED_SLEEP)
            else:
                app_state.execution.shutdown_event.wait(SSE_YAHOO_FETCH_MARKET_OPEN_SLEEP)
        except Exception:
            logger.exception("Error in market check")
            app_state.execution.shutdown_event.wait(60.0)


def _watchdog_restart_dead_realtime_engine(engine: Any = None) -> list[str]:
    """Restart the realtime engine when any internal producer thread died."""
    target = _get_app_bg_attr("_watchdog_restart_dead_realtime_engine", None)
    if target is not None and target is not _watchdog_restart_dead_realtime_engine:
        return target(engine=engine)

    if engine is None:
        from services.realtime_engine import realtime_market_engine

        engine = realtime_market_engine
    try:
        dead_names = [t.name for t in engine.worker_threads() if not t.is_alive()]
        if callable(getattr(engine, "missing_worker_names", None)):
            for name in engine.missing_worker_names():
                if name not in dead_names:
                    dead_names.append(name)
        if dead_names:
            logger.warning(
                "Watchdog detected %d dead realtime producer thread(s): %s — restarting engine.",
                len(dead_names),
                ", ".join(dead_names),
            )
            engine.restart()
        elif getattr(engine, "_restart_pending", False) and not app_state.execution.shutdown_event.is_set():
            logger.warning("Watchdog retrying deferred realtime engine restart.")
            dead_names.append("RealtimeEngineRestartPending")
            engine.restart()
        return dead_names
    except Exception as exc:
        logger.debug("Realtime engine watchdog check failed: %s", exc)
        return []


def start_background_worker() -> None:
    """バックグラウンドスレッドを安全に開始（クラッシュ時に指数バックオフで再起動）"""
    target = _get_app_bg_attr("start_background_worker", None)
    if target is None:
        target = _get_app_bg_attr("_start_background_threads", None)
    if (
        target is not None
        and target is not start_background_worker
        and target is not _start_background_threads
    ):
        return target()

    if app_state.execution.shutdown_event.is_set():
        logger.info("Skipping background worker startup because shutdown is already signaled.")
        return

    def wrapped_loop(func: Any, name: str) -> None:
        consecutive_errors = 0
        max_consecutive_errors = 10
        while not app_state.execution.shutdown_event.is_set():
            try:
                func()
                consecutive_errors = 0
                if not app_state.execution.shutdown_event.is_set():
                    logger.debug("%s loop function returned normally; pausing before re-entry", name)
                    app_state.execution.shutdown_event.wait(1.0)
            except BaseException as e:
                # KeyboardInterrupt/SystemExit are process-level signals and
                # must propagate. Other BaseExceptions (e.g. a third-party
                # library raising CancelledError in a worker) used to kill the
                # loop permanently; restart it like an ordinary failure.
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                consecutive_errors += 1
                if consecutive_errors > max_consecutive_errors:
                    logger.critical(
                        "%s thread stopped after %d consecutive errors. Restarting...",
                        name,
                        max_consecutive_errors,
                    )
                    consecutive_errors = 0
                    app_state.execution.shutdown_event.wait(60.0)
                    continue
                sleep_time = min(2**consecutive_errors, 600)
                logger.error(
                    "%s thread crashed (consecutive=%d/%d). Retrying in %ds. Error: %s",
                    name,
                    consecutive_errors,
                    max_consecutive_errors,
                    sleep_time,
                    e,
                )
                app_state.execution.shutdown_event.wait(sleep_time)

    from session_manager import bg_session_reap_loop

    yahoo_loop = _get_app_bg_attr("bg_yahoo_fetch_loop", bg_yahoo_fetch_loop)
    leader_loop = _get_app_bg_attr("bg_leader_election_loop", bg_leader_election_loop)
    reap_loop = _get_app_bg_attr("bg_session_reap_loop", bg_session_reap_loop)
    interp_loop = _get_app_bg_attr("bg_interpolate_loop", bg_interpolate_loop)

    def _spawn_loop(loop_fn: Any, loop_name: str) -> None:
        """Start *loop_fn* unless a live thread for the same loop already exists.

        ``start_background_worker`` can be re-entered after a partial start
        (bootstrap retries while ``_app_bootstrap_done`` is still False, and
        the first-request fallback can re-invoke it). Spawning a second copy
        of a still-running loop would double-poll upstream APIs and double-
        write shared state, so match on an explicit marker attribute rather
        than closure identity (``wrapped_loop`` is re-created on every call).
        """
        with app_state.execution._threads_lock:
            for existing in app_state.execution.get_background_threads():
                if (
                    getattr(existing, _BG_LOOP_MARKER_ATTR, None) == loop_name
                    and existing.is_alive()
                ):
                    logger.debug(
                        "Background loop %s already running; not spawning again", loop_name
                    )
                    return
            t = threading.Thread(
                target=wrapped_loop, args=(loop_fn, loop_name), name=loop_name, daemon=True
            )
            setattr(t, _BG_LOOP_MARKER_ATTR, loop_name)
            app_state.execution.register_background_thread(t)
            t.start()

    _spawn_loop(yahoo_loop, "Yahoo")
    _spawn_loop(leader_loop, "LeaderElection")
    _spawn_loop(reap_loop, "SessionReap")

    try:
        from constants import POPULAR_JP, POPULAR_US
        from services.realtime_engine import realtime_market_engine
        from utils.storage import load_user_stocks

        load_fn = _get_app_bg_attr("load_user_stocks", load_user_stocks)
        load_fn(force=True)
        with app_state.market.user_stocks_lock:
            user_us = list(app_state.market.user_us.keys())
            user_jp = list(app_state.market.user_jp.keys())

        us_defaults = list(dict.fromkeys(POPULAR_US + user_us + ["INDEX:SPX", "INDEX:IUXX"]))
        jp_all_symbols = list(dict.fromkeys(POPULAR_JP + user_jp))

        realtime_market_engine.register_symbols(us_defaults, jp_all_symbols)
        realtime_market_engine.start()
        logger.info(
            "RealtimeMarketEngine started successfully with %d US and %d JP symbols.",
            len(us_defaults),
            len(jp_all_symbols),
        )
    except Exception as e:
        logger.info("Failed to start RealtimeMarketEngine: %s", e)

    _spawn_loop(interp_loop, "Interpolate")

    def bg_threads_watchdog_loop() -> None:
        while not app_state.execution.shutdown_event.is_set():
            app_state.execution.shutdown_event.wait(60.0)
            if app_state.execution.shutdown_event.is_set():
                break
            # LIFECYCLE-5: isolate every watchdog iteration like the peer loops
            # (``wrapped_loop``, ``bg_interpolate_loop``). A single exception
            # from the engine-restart check or the mirror lookup must not kill
            # the supervision thread; the next tick continues instead. Crashed
            # background loops themselves are already revived by ``wrapped_loop``
            # (exponential-backoff restart, see above), so supervision only has
            # to survive to keep calling the realtime-engine watchdog.
            try:
                dead_threads = [
                    t for t in app_state.execution.get_background_threads() if not t.is_alive()
                ]
                if dead_threads:
                    logger.warning(
                        "Watchdog detected %d dead thread(s): %s",
                        len(dead_threads),
                        ", ".join(t.name for t in dead_threads),
                    )
                # R17-15: prune dead threads so the registry does not grow
                # unboundedly and the watchdog does not re-warn forever.
                with app_state.execution._threads_lock:
                    app_state.execution.background_threads = [
                        t
                        for t in app_state.execution.background_threads
                        if t.is_alive()
                    ]
                watchdog_fn = _get_app_bg_attr(
                    "_watchdog_restart_dead_realtime_engine", _watchdog_restart_dead_realtime_engine
                )
                watchdog_fn()
            except Exception:
                logger.exception("Watchdog iteration failed; supervision continues")

    with app_state.execution._threads_lock:
        watchdog_running = any(
            getattr(existing, _BG_LOOP_MARKER_ATTR, None) == "Watchdog" and existing.is_alive()
            for existing in app_state.execution.get_background_threads()
        )
        if not watchdog_running:
            t_watchdog = threading.Thread(
                target=bg_threads_watchdog_loop, name="Watchdog", daemon=True
            )
            setattr(t_watchdog, _BG_LOOP_MARKER_ATTR, "Watchdog")
            app_state.execution.register_background_thread(t_watchdog)
            t_watchdog.start()


_start_background_threads = start_background_worker
