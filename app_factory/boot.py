"""ランタイムブートストラップ。`app` からの純粋な移動。

完了フラグ (`_app_bootstrap_done` / `_app_bootstrap_lock`) は `app` シムが
所有し、ここでは呼び出し時に `app` 属性として解決する (テストが再束縛する
ため)。`_start_background_threads` / `schedule_sync_all_stocks_now` /
`schedule_news_warmup` も `patch(\"app.X\")` 対象のため同様に `app` 経由で
解決する。
"""

from __future__ import annotations

import logging
import os
import time

from flask import Flask

from app_state import app_state
from utils.env_helpers import _env_bool
from utils.storage import load_user_stocks

logger = logging.getLogger("app")


# H-1/H-2 improvement: runtime bootstrap for threads and config-less startup.
def bootstrap(app: Flask) -> None:
    """Initialize runtime-only components after app creation.

    This separates wiring-time side effects from runtime side effects,
    allowing WSGI/import usage without unintended disk/network activity.

    Core initialization is fail-closed: on failure ``_app_bootstrap_done``
    stays False so a corrected environment can retry, and
    ``app_state.bootstrap_ready`` is not set.
    """
    if _env_bool("MNS_SKIP_BOOTSTRAP"):
        logger.info("Skipping runtime bootstrap per MNS_SKIP_BOOTSTRAP")
        return

    import app as app_module

    with app_module._app_bootstrap_lock:
        if app_module._app_bootstrap_done and (
            app_module._app_bootstrap_pid is None
            or app_module._app_bootstrap_pid == os.getpid()
        ):
            return
        # LIFECYCLE-3: a done flag recorded by a *different* PID (e.g. a
        # gunicorn --preload master after fork) does not count: background
        # threads do not survive fork, so this process re-runs bootstrap.
        # Clear readiness immediately so health probes never report ready while
        # re-bootstrap is running or if validation/startup fails.
        is_fork_rebootstrap = (
            app_module._app_bootstrap_pid is not None
            and app_module._app_bootstrap_pid != os.getpid()
        )
        app_state.bootstrap_ready.clear()
        app_module._app_bootstrap_done = False

        # H-6 / CORE-004: Fail closed when remote API access is enabled without
        # trusted proxy hops or a strong admin token. Shared helper keeps wsgi.py
        # and bootstrap() strictly identical.
        from utils.worker_validation import (
            enforce_single_worker,
            validate_remote_api_configuration,
        )

        validate_remote_api_configuration()

        # Keep the first-request fallback and direct ``app:app`` imports under
        # the same fail-closed process guard as wsgi.py.  In particular, uWSGI
        # ini files expose their process count through the native ``uwsgi``
        # module rather than Gunicorn-style environment variables.
        try:
            enforce_single_worker()
        except RuntimeError as exc:
            raise RuntimeError(f"FATAL: {exc}") from exc

        # Runtime-only: initialize shutdown token, user stocks, and background loops.
        # These are intentionally removed from ``create_app`` to prevent import-time
        # side effects and make thread startup explicit.
        # Keep the entire critical path under the lock so concurrent callers cannot
        # double-start background threads or mark a half-initialized runtime ready.
        try:
            if is_fork_rebootstrap:
                app_state.execution.reset_after_fork()
            app_state.get_or_create_shutdown_token()
            app_state.initialize_yfinance_cache()
            # Older releases persisted portfolio fields in the reusable payload
            # cache. Scrub them in place so cold-start market data is retained
            # without leaving personal holdings in plaintext.
            from utils.stock_payload import _PORTFOLIO_RESPONSE_FIELDS

            try:
                migrated_payloads = app_state.payload_disk_cache.remove_fields_recursive(
                    _PORTFOLIO_RESPONSE_FIELDS
                )
                if migrated_payloads:
                    logger.info(
                        "Removed portfolio fields from %d legacy payload cache entries",
                        migrated_payloads,
                    )
            # M32 (2026-11-07 review): UnicodeDecodeError (a ValueError)
            # escapes remove_fields_recursive's per-entry handling when a
            # half-written legacy entry contains a truncated multi-byte char —
            # a single disposable cache entry must not crash the bootstrap.
            # Market-data cache is disposable and must not make core
            # application bootstrap fail.
            except (OSError, TypeError, ValueError, RecursionError) as cache_exc:
                logger.warning("Could not migrate legacy payload cache: %s", cache_exc)
            # force=False still performs the first load (last_loaded_rev starts
            # at -1) but cannot publish the on-disk snapshot over an in-memory
            # mutation that is between its lock-protected change and
            # save_user_stocks()'s save-pending increment.
            load_user_stocks()
            app_module._start_background_threads()
        except Exception as exc:
            logger.error("Bootstrap initialization failed: %s", exc)
            app_state.bootstrap_ready.clear()
            raise RuntimeError(f"Bootstrap initialization failed: {exc}") from exc

        from app_factory.warmup import run_news_warmup
        from app_factory.warmup import schedule_news_warmup as _default_schedule_news_warmup

        def _schedule_sync() -> None:
            try:
                app_module.schedule_sync_all_stocks_now()
            except Exception:
                logger.exception("Initial stock sync scheduling failed")

        def _schedule_news() -> None:
            try:
                hook = getattr(app_module, "schedule_news_warmup", _default_schedule_news_warmup)
                if hook is _default_schedule_news_warmup:
                    run_news_warmup()
                else:
                    hook()
            except Exception:
                logger.exception("Initial news warmup scheduling failed")

        for _executor_name, _job in (
            ("sync_refresh_executor", _schedule_sync),
            ("news_executor", _schedule_news),
        ):
            _submitted = app_state.execution.safe_submit(_executor_name, _job)
            if not _submitted:
                # Backpressure: retry once after a short bounded delay so a
                # cold-start transient saturation does not silently drop the
                # initial sync/warmup while _app_bootstrap_done is marked True.
                time.sleep(0.5)
                _retry_ok = app_state.execution.safe_submit(_executor_name, _job)
                if not _retry_ok:
                    logger.warning(
                        "Failed to submit initial %s job after retry (queue full/shutdown)",
                        _executor_name,
                    )

        # Mark complete only after successful core init + thread start. The
        # recording PID makes the flag fork-aware (LIFECYCLE-3).
        app_module._app_bootstrap_done = True
        app_module._app_bootstrap_pid = os.getpid()
        app_state.bootstrap_ready.set()
