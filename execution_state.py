"""
execution_state.py - Thread pool and background task execution management.

Extracted from app_state.py to reduce module complexity.
"""

import logging
import queue
import threading
import time

from utils.threading import DaemonThreadPoolExecutor

logger = logging.getLogger(__name__)


class ExecutionState:
    """Manages thread pools and background task execution."""

    def __init__(self):
        # AI-bound work (Mistral chat/analyze/news). Kept separate so that
        # heavy AI calls cannot starve real-time market-data work below.
        self.executor = DaemonThreadPoolExecutor(max_workers=5, max_queue_size=50)
        # Real-time market data work (history fetches, heatmap builds, yfinance
        # per-symbol fallbacks). H3: split out from `self.executor` so an AI
        # call surge cannot fill the shared queue and cause 503s on price/history.
        self.data_executor = DaemonThreadPoolExecutor(max_workers=4, max_queue_size=30)
        self.news_executor = DaemonThreadPoolExecutor(max_workers=4, max_queue_size=10)
        self.sync_refresh_executor = DaemonThreadPoolExecutor(max_workers=1, max_queue_size=5)
        self._sync_executor_lock = threading.Lock()
        self.shutdown_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._shutdown_complete = threading.Event()
        self._shutdown_owner_tid: int | None = None
        self.background_threads: list[threading.Thread] = []
        self._threads_lock = threading.RLock()

    def reset_after_fork(self) -> None:
        """Reinitialize executors, locks, and shutdown flags in a forked child.

        Inherited ``ThreadPoolExecutor._threads`` entries refer to parent OS
        threads that do not exist after ``fork()``, so submitting into them
        silently deadlocks queues. Replace pools without calling ``shutdown()``
        on the inherited instances.
        """
        self.executor = DaemonThreadPoolExecutor(max_workers=5, max_queue_size=50)
        self.data_executor = DaemonThreadPoolExecutor(max_workers=4, max_queue_size=30)
        self.news_executor = DaemonThreadPoolExecutor(max_workers=4, max_queue_size=10)
        self.sync_refresh_executor = DaemonThreadPoolExecutor(max_workers=1, max_queue_size=5)
        self._sync_executor_lock = threading.Lock()
        self.shutdown_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._shutdown_complete = threading.Event()
        self._shutdown_owner_tid = None
        self.background_threads = []
        self._threads_lock = threading.RLock()

    def rotate_sync_refresh_executor(self) -> DaemonThreadPoolExecutor:
        """Replace a wedged single-worker sync executor so future syncs can run."""
        with self._sync_executor_lock:
            if self.shutdown_event.is_set() or self._shutdown_done:
                return self.sync_refresh_executor
            old_executor = self.sync_refresh_executor
            new_executor = DaemonThreadPoolExecutor(max_workers=1, max_queue_size=5)
            self.sync_refresh_executor = new_executor
        try:
            old_executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            try:
                old_executor.shutdown(wait=False)
            except Exception as exc:
                logger.debug("Old sync executor shutdown failed: %s", exc)
        except Exception as exc:
            logger.debug("Old sync executor shutdown failed: %s", exc)
        return new_executor

    def register_background_thread(self, thread: threading.Thread) -> None:
        """Register a background thread under lock for lifecycle tracking."""
        with self._threads_lock:
            if thread not in self.background_threads:
                self.background_threads.append(thread)

    def get_background_threads(self) -> list[threading.Thread]:
        """Return every registered background thread (historical contract).

        R17-15 lives in the watchdog, not here: pruning here would break
        the registry contract pinned by the lifecycle tests (the watchdog
        itself is a registered thread). Callers that need live threads
        filter on ``is_alive()`` as ``bg/sync/control.py`` already does.
        """
        with self._threads_lock:
            return list(self.background_threads)

    def shutdown(self, wait: bool = False, max_join_timeout: float = 3.0):
        """Shut down all executors with optional task completion wait.

        Idempotent: calling twice (e.g. signal handler + atexit) is safe.
        Uses ``_shutdown_done`` rather than ``shutdown_event.is_set()`` so a
        signal handler can set ``shutdown_event`` cleanly without preventing
        ``atexit`` from draining and joining executors.
        """
        complete_evt = getattr(self, "_shutdown_complete", None)
        is_owner = False
        wait_for_owner = False
        with self._shutdown_lock:
            if self._shutdown_done:
                owner_tid = getattr(self, "_shutdown_owner_tid", None)
                wait_for_owner = complete_evt is not None and owner_tid != threading.get_ident()
            else:
                self._shutdown_done = True
                self._shutdown_owner_tid = threading.get_ident()
                is_owner = True
        if not is_owner:
            if wait_for_owner and complete_evt is not None:
                complete_evt.wait(timeout=max(0.1, float(max_join_timeout) + 1.0))
            return
        try:
            self.shutdown_event.set()
            with self._sync_executor_lock:
                sync_executor = self.sync_refresh_executor
            for ex in [
                self.executor,
                self.data_executor,
                self.news_executor,
                sync_executor,
            ]:
                try:
                    ex.shutdown(wait=wait, cancel_futures=not wait)
                except TypeError:
                    try:
                        ex.shutdown(wait=wait)
                    except Exception as exc:
                        logger.debug("Executor shutdown failed: %s", exc)
                except Exception as exc:
                    logger.debug("Executor shutdown failed: %s", exc)

            # A wall-clock deadline can stretch the join budget by hours when the
            # system clock is adjusted (NTP/manual change) mid-shutdown; the
            # elapsed-time budget must use a monotonic clock.
            deadline = time.monotonic() + max_join_timeout
            threads_to_join = self.get_background_threads()
            for t in threads_to_join:
                try:
                    if t.is_alive():
                        remaining = max(0.01, deadline - time.monotonic())
                        t.join(timeout=remaining)
                except Exception:
                    logger.debug("Background thread join failed (expected during shutdown)")
        finally:
            if complete_evt is not None:
                complete_evt.set()

    def executor_stats(self, ex) -> dict:
        """Return queue saturation stats.

        Returns max_queue_size and pending count. Uses a public-safe approach
        that avoids accessing private attributes of threading.Semaphore.
        """
        try:
            max_queue = getattr(ex, "_max_queue_size", 0) or 0
            # ``ThreadPoolExecutor`` stores its internal queue as ``_work_queue``
            # (a ``queue.SimpleQueue``); there is no ``_queue`` attribute, so a
            # ``getattr(ex, "_queue", None)`` lookup would always return None and
            # report pending=0. Bound the read defensively (``qsize`` on a
            # SimpleQueue is O(n)) to keep the per-request metrics cost low.
            pending = 0
            internal_queue = getattr(ex, "_work_queue", None)
            if internal_queue is not None and hasattr(internal_queue, "qsize"):
                pending = max(0, int(internal_queue.qsize()))
            return {"max_queue_size": max_queue, "pending": pending}
        except Exception:
            return {"max_queue_size": 0, "pending": 0}

    def safe_submit(self, executor_name: str, fn, *args, **kwargs) -> bool:
        """Submit a task to a named executor with safe error handling.

        Catches ``queue.Full`` (backpressure) and ``RuntimeError`` (shutdown)
        and returns False instead of propagating the exception to the caller.
        Logs a warning on failure.

        Args:
            executor_name: Attribute name of the executor (e.g. "executor",
                          "data_executor", "news_executor", "sync_refresh_executor").
            fn: Callable to execute.
            *args, **kwargs: Arguments passed to fn.

        Returns:
            True if the task was successfully submitted, False on backpressure
            or shutdown.
        """
        ex = getattr(self, executor_name, None)
        if ex is None:
            logger.warning("safe_submit: executor %r not found", executor_name)
            return False
        try:
            ex.submit(fn, *args, **kwargs)
            return True
        except queue.Full:
            logger.warning(
                "safe_submit: executor %r queue is full, task dropped",
                executor_name,
            )
            return False
        except RuntimeError as exc:
            logger.warning(
                "safe_submit: executor %r rejected task: %s",
                executor_name,
                exc,
            )
            return False
