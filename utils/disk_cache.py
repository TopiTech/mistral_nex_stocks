# utils/disk_cache.py
"""Persistent disk cache for stock data to survive server restarts.

yfinance does **not** cache stock price data internally — every call triggers
a fresh HTTP request.  This module provides a lightweight JSON-based disk cache
so that:
  1. Cold-start after a server restart can serve recent data immediately.
  2. History endpoints have a fallback when yfinance is rate-limited.
  3. Process-safe operations via platform-native file locking.

File Locking Strategy
---------------------
- **Unix**: ``fcntl.flock`` (stdlib, POSIX)
- **Windows**: ``msvcrt.locking`` (stdlib, Win32)

The lock is advisory and scoped to the open file descriptor, so it correctly
serialises concurrent reads/writes even across threads and processes.
"""

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cleanup interval (seconds) — periodic stale file removal
# ---------------------------------------------------------------------------
_STALE_CLEANUP_INTERVAL = 600.0  # 10 minutes
# Grace window before a leaked *.tmp write file is swept: far longer than any
# legitimate in-flight atomic write (fsync + replace complete in milliseconds
# to a few seconds even on slow disks).
_STALE_TMP_GRACE_SEC = 600.0

# Maximum time (seconds) to wait for the cross-process cache lock before
# treating the cache as unavailable. Bounded so a wedged peer process can never
# block cache access (and, transitively, the stock-sync path) indefinitely.
_PROCESS_LOCK_TIMEOUT_SEC = 10.0
_PROCESS_LOCK_POLL_SEC = 0.05


def _is_windows() -> bool:
    return os.name == "nt"


class DiskCacheLockTimeout(OSError):
    """Raised when the cross-process cache lock cannot be acquired within
    ``_PROCESS_LOCK_TIMEOUT_SEC``.

    Subclasses ``OSError`` so the existing broad exception handlers around cache
    call sites (``except OSError`` / ``except Exception``) keep working
    unchanged. Public cache methods degrade gracefully on this error (missing
    entry / skipped write) instead of blocking forever.
    """


# Cleanup only parses a complete legacy envelope (one whose ``stored_at``
# follows the payload) when it is small enough for the read to stay bounded.
# New entries put ``stored_at`` first, so the bounded prefix reader below
# handles them regardless of payload size.
_CLEANUP_LEGACY_PARSE_MAX_BYTES = 64 * 1024
_STORED_AT_PREFIX_MAX_BYTES = 64

_DEGRADED_RETRY_AFTER_SEC = 10.0
# A file mtime more than this far in the future means the wall clock was
# stepped backwards (NTP correction, manual change, VM restore). Treating it
# as age 0 would keep every entry written before the step "fresh" until the
# clock catches up; the cache must fail closed instead.
_FUTURE_MTIME_SKEW_SEC = 300.0
_last_lock_timeout_ts: float = 0.0
_degraded_state_lock = threading.Lock()


def _note_lock_timeout() -> None:
    global _last_lock_timeout_ts
    try:
        now = time.time()
        with _degraded_state_lock:
            _last_lock_timeout_ts = now
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("Failed to record lock timeout timestamp: %s", exc)


def is_disk_cache_degraded(within_sec: float = _DEGRADED_RETRY_AFTER_SEC) -> bool:
    try:
        if isinstance(within_sec, bool) or not isinstance(within_sec, (int, float)):
            return False
        window = float(within_sec)
        if not math.isfinite(window) or window <= 0.0:
            return False
        with _degraded_state_lock:
            ts = _last_lock_timeout_ts
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return False
        ts_val = float(ts)
        if not math.isfinite(ts_val) or ts_val <= 0.0:
            return False
        age = time.time() - ts_val
        return math.isfinite(age) and -1.0 <= age < window
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError) as exc:
        logger.debug("is_disk_cache_degraded check failed: %s", exc)
        return False


def _entry_age_seconds(data: Any, path: Path, now: float | None = None) -> float:
    """Return a finite, non-negative age for a cache entry.

    ``stored_at`` is authoritative when it is a finite timestamp. A corrupted
    value (NaN/Inf) or a timestamp ahead of the local clock (which would make
    ``age`` negative and keep the entry fresh forever) falls back to the file
    mtime. ``get()`` and ``has()`` must agree on freshness, so both use this
    single rule.
    """
    current = time.time() if now is None else now
    stored_at = data.get("stored_at") if isinstance(data, dict) else None
    if isinstance(stored_at, (int, float)) and not isinstance(stored_at, bool):
        try:
            stored_ts = float(stored_at)
        except (TypeError, ValueError, OverflowError):
            stored_ts = None
        if stored_ts is not None and math.isfinite(stored_ts):
            age = current - stored_ts
            if math.isfinite(age) and age >= 0.0:
                return age
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    if mtime > current + _FUTURE_MTIME_SKEW_SEC:
        # Backward clock step: the entry's real age is unknowable, so report
        # it as infinitely old and let the caller treat it as expired.
        return math.inf
    return max(0.0, current - mtime)


def _read_entry_timestamp_prefix(path: Path, max_bytes: int = _STORED_AT_PREFIX_MAX_BYTES) -> float | None:
    """Return the envelope's leading ``stored_at`` time without reading the payload.

    Entries written by this version serialize ``stored_at`` first, so a small
    bounded read is sufficient even when the cached value is many megabytes.
    The previous cleanup read the whole file and sliced the first 64 KiB;
    for larger entries the slice was a truncated JSON document, so the parse
    failed and freshness silently fell back to the file mtime - both an
    unbounded read under the cache lock and a disagreement with ``get()`` /
    ``has()``, which use ``stored_at``.

    Returns ``None`` for legacy ordering, corrupt content, or I/O errors; the
    caller then falls back to a bounded legacy parse or the file mtime.
    """
    try:
        with open(path, "rb") as handle:
            prefix = handle.read(max_bytes)
    except OSError:
        return None
    marker = b'{"stored_at":'
    if not prefix.startswith(marker):
        return None
    match = re.match(rb"\s*([-+0-9.eE]+)", prefix[len(marker) :])
    if match is None:
        return None
    try:
        stored_at = float(match.group(1))
    except (TypeError, ValueError, OverflowError):
        return None
    return stored_at if math.isfinite(stored_at) and stored_at > 0.0 else None


def _path_entry_age_seconds(path: Path, now: float) -> float:
    """Return a cleanup-safe age for the entry at *path*.

    New envelopes expose ``stored_at`` in a bounded prefix. Legacy envelopes
    are parsed in full only while they are small; larger ones fall back to the
    file mtime exactly like the previous implementation. A clock step that
    leaves the mtime in the future is treated as infinitely old (mirroring
    ``_entry_age_seconds``) so the entry cannot stay fresh forever.
    """
    stored_at = _read_entry_timestamp_prefix(path)
    if stored_at is not None:
        age = now - stored_at
        if math.isfinite(age) and age >= 0.0:
            return age
    try:
        if path.stat().st_size <= _CLEANUP_LEGACY_PARSE_MAX_BYTES:
            data = json.loads(path.read_text(encoding="utf-8"))
            return _entry_age_seconds(data, path, now)
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return math.inf
    if mtime > now + _FUTURE_MTIME_SKEW_SEC:
        return math.inf
    return max(0.0, now - mtime)


def _read_stale_payload(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("value")
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        logger.debug("Failed to read stale payload %s: %s", path, exc)
        return None


def _remove_fields_recursive(value: Any, fields: frozenset[str]) -> tuple[Any, bool]:
    """Return a JSON-compatible copy with matching mapping keys removed.

    Uses an explicit heap stack rather than Python call-stack recursion so
    deeply nested JSON payloads cannot raise ``RecursionError``.
    """
    if not isinstance(value, (dict, list)):
        return value, False

    changed = False
    root_holder: list[Any] = [None]
    stack: list[tuple[Any, Any, Any]] = [(root_holder, 0, value)]
    while stack:
        parent, key, node = stack.pop()
        if isinstance(node, dict):
            cleaned_dict: dict[Any, Any] = {}
            parent[key] = cleaned_dict
            for k, item in node.items():
                if isinstance(k, str) and k in fields:
                    changed = True
                    continue
                if isinstance(item, (dict, list)):
                    cleaned_dict[k] = None
                    stack.append((cleaned_dict, k, item))
                else:
                    cleaned_dict[k] = item
        elif isinstance(node, list):
            cleaned_list: list[Any] = [None] * len(node)
            parent[key] = cleaned_list
            for idx, item in enumerate(node):
                if isinstance(item, (dict, list)):
                    stack.append((cleaned_list, idx, item))
                else:
                    cleaned_list[idx] = item
        else:
            parent[key] = node
    return root_holder[0], changed


class StockDiskCache:
    """Thread-safe and process-safe disk cache for stock history and payload data.

    Each entry is stored as a separate JSON file under *cache_dir*.
    Freshness is determined by a ``stored_at`` timestamp embedded in the file
    (fallback: file mtime).

    Parameters
    ----------
    cache_dir : Path
        Directory where cached JSON files are written.
    max_entries : int
        Hard cap on the number of files kept.  Oldest (by mtime) are evicted
        when the cap is exceeded.
    default_ttl : int
        Default time-to-live in seconds for ``get`` calls.
    enable_cleanup : bool
        If True, runs periodic cleanup of stale entries every ~10 minutes.
    max_ttl : int | None
        Upper-bound time-to-live in seconds for background cleanup retention.
        If None, defaults to max(default_ttl, 86400).
    """

    def __init__(
        self,
        cache_dir: Path,
        max_entries: int = 500,
        default_ttl: int = 7200,
        enable_cleanup: bool = True,
        max_ttl: int | None = None,
    ):
        self._cache_dir = cache_dir
        self._max_entries = max_entries
        self._default_ttl = default_ttl
        self._max_ttl = max(default_ttl, max_ttl if max_ttl is not None else 86400)
        # Cleanup is triggered by operations that already hold this lock.
        self._lock = threading.RLock()
        self._last_cleanup_ts: float = 0.0
        self._last_cleanup_mono: float = 0.0
        # W6-L2 follow-up: "has a cleanup ever run" must not be inferred from
        # `_last_cleanup_mono > 0.0`. The failure path stores a back-dated
        # timestamp (now - interval + backoff) which is negative on a machine
        # whose monotonic clock is younger than the interval, so the retry
        # backoff was ignored and cleanup re-ran on every single operation.
        self._cleanup_attempted: bool = False
        self._enable_cleanup = enable_cleanup
        self._initialized = False
        self._process_lock_path = self._cache_dir / ".cache.lock"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_cache_dir(self) -> None:
        if not self._initialized:
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                self._initialized = True
            except OSError as exc:
                logger.warning("Failed to create disk cache directory %s: %s", self._cache_dir, exc)

    @contextmanager
    def _process_lock(self):
        """Hold a persistent advisory lock shared by all cache processes.

        Acquisition is bounded: the lock is polled with non-blocking calls and
        ``DiskCacheLockTimeout`` is raised after ``_PROCESS_LOCK_TIMEOUT_SEC``,
        so a wedged peer process degrades the cache to unavailable instead of
        blocking every cache user (and the stock-sync path) indefinitely.
        """
        self._ensure_cache_dir()
        deadline = time.monotonic() + _PROCESS_LOCK_TIMEOUT_SEC
        msvcrt_module: Any = None
        if os.name == "nt":
            try:
                import msvcrt

                msvcrt_module = msvcrt
            except ImportError:
                msvcrt_module = None

        if msvcrt_module is not None:
            # M18 (2026-11-07 review): an acquisition failure (read-only
            # filesystem, AV-induced file lock, permission problem) is the
            # same condition as a lock timeout — the cache is unavailable —
            # and must surface as DiskCacheLockTimeout so every method's
            # existing degrade handler (get/has/delete/clear/cleanup/stats/
            # set) returns the documented degraded value with the Retry-After
            # warning instead of propagating a raw OSError and turning e.g.
            # /api/metrics into a 500.
            try:
                try:
                    fd = os.open(str(self._process_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                except FileNotFoundError:
                    self._cache_dir.mkdir(parents=True, exist_ok=True)
                    fd = os.open(str(self._process_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as exc:
                raise DiskCacheLockTimeout(
                    f"Could not open disk cache lock file: {self._process_lock_path} ({exc})"
                ) from exc
            locked = False
            try:
                if os.fstat(fd).st_size == 0:
                    try:
                        os.write(fd, b"L")
                        os.lseek(fd, 0, os.SEEK_SET)
                    except OSError:
                        pass
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt_module.locking(fd, msvcrt_module.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise DiskCacheLockTimeout(
                                f"Could not acquire disk cache lock within "
                                f"{_PROCESS_LOCK_TIMEOUT_SEC}s: {self._process_lock_path}"
                            ) from None
                        time.sleep(_PROCESS_LOCK_POLL_SEC)
                if os.fstat(fd).st_size == 0:
                    try:
                        os.write(fd, b"L")
                        os.lseek(fd, 0, os.SEEK_SET)
                    except OSError:
                        pass
                yield
            finally:
                if locked:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt_module.locking(fd, msvcrt_module.LK_UNLCK, 1)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
        else:
            import fcntl  # pylint: disable=import-error

            fcntl_module = cast(Any, fcntl)
            # M18: mirror the Windows branch — open failures degrade, not
            # propagate (see comment above).
            try:
                try:
                    fd = os.open(
                        str(self._process_lock_path), os.O_CREAT | os.O_RDWR, 0o600
                    )
                except FileNotFoundError:
                    self._cache_dir.mkdir(parents=True, exist_ok=True)
                    fd = os.open(
                        str(self._process_lock_path), os.O_CREAT | os.O_RDWR, 0o600
                    )
            except OSError as exc:
                raise DiskCacheLockTimeout(
                    f"Could not open disk cache lock file: {self._process_lock_path} ({exc})"
                ) from exc
            import errno as _errno

            with os.fdopen(fd, "a+", encoding="utf-8") as handle:
                while True:
                    try:
                        fcntl_module.flock(
                            handle.fileno(), fcntl_module.LOCK_EX | fcntl_module.LOCK_NB
                        )
                        break
                    except OSError as fl_err:
                        # Only EAGAIN/EWOULDBLOCK mean "another holder". Any
                        # other flock failure (EBADF, EIO, ENOLCK, a filesystem
                        # without flock support) is not contention: treating it
                        # as busy polled for the full 10 s budget before
                        # degrading. It is the same "cache unavailable"
                        # condition as an open failure (M18), so surface it
                        # immediately as DiskCacheLockTimeout.
                        if getattr(fl_err, "errno", None) not in (
                            _errno.EAGAIN,
                            _errno.EWOULDBLOCK,
                        ):
                            raise DiskCacheLockTimeout(
                                f"Could not acquire disk cache lock: {self._process_lock_path} "
                                f"({fl_err})"
                            ) from fl_err
                        if time.monotonic() >= deadline:
                            raise DiskCacheLockTimeout(
                                f"Could not acquire disk cache lock within "
                                f"{_PROCESS_LOCK_TIMEOUT_SEC}s: {self._process_lock_path}"
                            ) from None
                        time.sleep(_PROCESS_LOCK_POLL_SEC)
                try:
                    yield
                finally:
                    try:
                        fcntl_module.flock(handle.fileno(), fcntl_module.LOCK_UN)
                    except OSError:
                        pass

    def _entry_path(self, key: str) -> Path:
        """Map *key* to a filesystem-safe filename."""
        # Keep a readable prefix but include the complete-key digest. Pure
        # sanitisation is not injective (``stock/a`` and ``stock_a`` collide),
        # and truncating long keys creates another collision class.
        import hashlib

        safe_key = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)
        safe_key = safe_key[:64]
        digest = hashlib.sha256(key.encode("utf-8", errors="surrogatepass")).hexdigest()[:32]
        return self._cache_dir / f"{safe_key}_{digest}.json"

    def _evict_if_needed(self) -> None:
        """Remove oldest files when the entry count exceeds *max_entries*.

        Eviction is FIFO by file mtime (write time), **not** LRU: ``get()``
        intentionally does not touch mtime, because updating the file (or its
        metadata) on every cache hit would add a disk write to the hot read
        path the cache exists to protect. Recency of *reads* therefore does
        not influence eviction; staleness is bounded separately by the
        per-entry TTL via ``_remove_stale_entries``.
        """
        try:
            entries: list[tuple[Path, float]] = []
            for p in self._cache_dir.glob("*.json"):
                try:
                    entries.append((p, p.stat().st_mtime))
                except OSError:
                    continue
            entries.sort(key=lambda x: x[1], reverse=True)
            if len(entries) <= self._max_entries:
                return
            for entry, _ in entries[self._max_entries :]:
                try:
                    entry.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _remove_stale_entries(self) -> int:
        """Remove all entries whose age exceeds the maximum allowed TTL.

        Also sweeps orphaned ``*.tmp`` files left behind by an abrupt process
        kill between the fsync'd tmp write and the ``os.replace`` swap: the
        atomic write deletes its tmp on every in-process error path, so only a
        hard crash can leak one; no other cleanup path matches them, and
        repeated crashes would otherwise accumulate garbage forever. Files
        younger than ``_STALE_TMP_GRACE_SEC`` are left alone so an in-flight
        concurrent writer's tmp is never touched.

        Returns the number of entries removed.
        """
        removed = 0
        now = time.time()
        # Use the configured maximum potential TTL (defaulting to max(default_ttl, 86400))
        # to ensure that files with custom TTLs longer than default_ttl (7200s) are not
        # prematurely unlinked by the background cleanup task.
        max_ttl = self._max_ttl
        try:
            for entry in self._cache_dir.glob("*.json"):
                try:
                    # R17-11: judge by the authoritative ``stored_at``
                    # timestamp, reading only the bounded envelope prefix for
                    # entries written in the current (stored_at-first)
                    # order. Whole-payload reads under the cache lock are
                    # avoided; legacy envelopes stay on the bounded fallback.
                    age = _path_entry_age_seconds(entry, now)
                    if age > max_ttl:
                        entry.unlink()
                        removed += 1
                except OSError:
                    continue
        except OSError:
            pass
        removed += self._remove_stale_tmp_files(now)
        if removed:
            logger.debug("Disk cache: removed %d stale entries from %s", removed, self._cache_dir)
        return removed

    def _remove_stale_tmp_files(self, now: float) -> int:
        """Unlink ``*.tmp`` write files older than the grace window.

        The tmp naming mirrors ``Cache.set``/``update`` (``.<uuid>.tmp``), and
        the grace window is far longer than any legitimate in-flight write.
        """
        removed = 0
        try:
            for tmp_entry in self._cache_dir.glob("*.tmp"):
                try:
                    if now - tmp_entry.stat().st_mtime > _STALE_TMP_GRACE_SEC:
                        tmp_entry.unlink()
                        removed += 1
                except OSError:
                    continue
        except OSError:
            pass
        return removed

    def _maybe_run_cleanup(self, force: bool = False) -> bool:
        """Run stale entry cleanup if enough time has passed since last run.

        W6-L2: get()/has() only degrade on OSError/DiskCacheLockTimeout, so an
        unexpected failure while scanning directory entries must not escape
        from the cleanup hook and break the cache contract. Timestamps are
        committed after the attempt: on success the full interval applies, on
        a handled failure a short retry backoff applies instead of suppressing
        cleanup for the whole interval.
        """
        if not force and not self._enable_cleanup:
            return False
        with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._cleanup_attempted
                and (now_mono - self._last_cleanup_mono < _STALE_CLEANUP_INTERVAL)
            ):
                return False
            succeeded = False
            try:
                self._remove_stale_entries()
                self._evict_if_needed()
                succeeded = True
            except (OSError, ValueError, TypeError) as exc:
                logger.warning(
                    "Disk cache cleanup failed for %s: %s",
                    self._cache_dir,
                    type(exc).__name__,
                )
            now_wall = time.time()
            self._cleanup_attempted = True
            if succeeded:
                self._last_cleanup_mono = now_mono
                self._last_cleanup_ts = now_wall
            else:
                retry_backoff = min(60.0, _STALE_CLEANUP_INTERVAL / 2.0)
                self._last_cleanup_mono = now_mono - _STALE_CLEANUP_INTERVAL + retry_backoff
                self._last_cleanup_ts = now_wall - _STALE_CLEANUP_INTERVAL + retry_backoff
            return succeeded

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get(
        self,
        key: str,
        ttl: int | None = None,
        ignore_ttl: bool = False,
        *,
        unlink_expired: bool = True,
    ) -> Any | None:
        """Return cached value for *key*, or ``None`` if missing / expired.

        The entire check-and-read sequence is performed inside the lock to
        prevent TOCTOU (time-of-check / time-of-use) race conditions between
        threads and processes.

        If the cross-process lock cannot be acquired within
        ``_PROCESS_LOCK_TIMEOUT_SEC`` (a wedged peer process), the read is
        degraded to ``None`` instead of blocking indefinitely.
        """
        effective_ttl = ttl if ttl is not None else self._default_ttl
        path = self._entry_path(key)

        try:
            with self._process_lock(), self._lock:
                if not ignore_ttl:
                    self._maybe_run_cleanup()
                if not path.exists():
                    return None
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        logger.debug(
                            "Disk cache entry %s has unexpected shape (expected dict, got %s); "
                            "treating as corrupt",
                            key,
                            type(data).__name__,
                        )
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        return None
                    # Freshness: prefer the embedded write timestamp over the
                    # file mtime. Copies/restores (cp, Docker COPY, archive
                    # extraction) reset mtimes, which would make stale entries
                    # look fresh (or fresh entries look expired) — exactly
                    # what the ``stored_at`` field exists to prevent.
                    age = _entry_age_seconds(data, path)
                    if not ignore_ttl and age > effective_ttl:
                        if unlink_expired:
                            try:
                                path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        return None
                    return data.get("value")
                except (
                    json.JSONDecodeError,
                    UnicodeDecodeError,
                    KeyError,
                    TypeError,
                    AttributeError,
                    RecursionError,
                ) as exc:
                    logger.warning(
                        "Disk cache corrupt entry detected for %s; unlinking: %s", key, exc
                    )
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return None
                except OSError as exc:
                    logger.debug("Disk cache read error for %s: %s", key, exc)
                    return None
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            # R9: degraded window tracked via _note_lock_timeout; callers check
            # is_disk_cache_degraded() to suppress yfinance re-fetch amplification.
            # get() still returns None (original contract) so callers explicitly
            # decide to serve stale via get_stale(); stale-while-revalidate is
            # opt-in to keep test semantics stable.
            logger.warning(
                "Disk cache read degraded (lock busy) for %s: %s (Retry-After %ds)",
                key,
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            return None
        except OSError as exc:
            logger.warning(
                "Disk cache read degraded due to filesystem I/O (%s)",
                type(exc).__name__,
            )
            return None

    def get_stale(self, key: str) -> object:
        """Best-effort stale read without acquiring the cross-process lock (R9).

        Used during degraded window to avoid treating lock contention as cache
        miss and triggering immediate yfinance re-fetch loop.
        """
        try:
            path = self._entry_path(key)
            return _read_stale_payload(path)
        except Exception:
            return None

    def has(self, key: str, ttl: int | None = None) -> bool:
        """Return ``True`` if a valid (non-expired) entry exists.

        Freshness is resolved exactly like ``get()``: the embedded
        ``stored_at`` timestamp wins over the file mtime, because copies and
        restores reset mtimes. Parsing the small metadata envelope is required
        for the two APIs to agree; reporting presence from mtime alone made
        ``has()`` return True for an entry ``get()`` immediately treated as
        expired (e.g. after a backup restore).
        """
        effective_ttl = ttl if ttl is not None else self._default_ttl
        path = self._entry_path(key)
        try:
            with self._process_lock(), self._lock:
                try:
                    if not path.exists():
                        return False
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        return False
                    return _entry_age_seconds(data, path) <= effective_ttl
                except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                    return False
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache existence check degraded (lock busy) for %s: %s (Retry-After %ds)",
                key,
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            return False

    def set(self, key: str, value: Any) -> None:
        """Store *value* under *key* on disk.

        If the cross-process lock cannot be acquired within
        ``_PROCESS_LOCK_TIMEOUT_SEC``, the write is skipped (logged) instead of
        blocking indefinitely.
        """
        path = self._entry_path(key)
        # Use UUID for temp file to avoid potential thread-ID reuse collisions
        # (threading.get_ident() IDs can be recycled by the OS).
        tmp_path = path.with_suffix(f".{uuid.uuid4().hex[:12]}.tmp")
        try:
            with self._process_lock(), self._lock:
                try:
                    # Ensure cache directory exists before writing
                    self._cache_dir.mkdir(parents=True, exist_ok=True)
                    with open(tmp_path, "w", encoding="utf-8") as fh:
                        # ``stored_at`` must be the first field: cleanup reads
                        # only a short prefix to judge freshness, and a
                        # timestamp after a multi-megabyte value would be
                        # invisible to that bounded read.
                        json.dump(
                            {"stored_at": time.time(), "key": str(key), "value": value},
                            fh,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                        fh.flush()
                        try:
                            os.fsync(fh.fileno())
                        except OSError:
                            pass
                    for attempt in range(4):
                        try:
                            os.replace(str(tmp_path), str(path))
                            break
                        except PermissionError:
                            if _is_windows() and attempt < 3:
                                time.sleep(0.015 * (attempt + 1))
                                continue
                            raise
                    o_dir = getattr(os, "O_DIRECTORY", None)
                    if os.name != "nt" and o_dir is not None:
                        try:
                            dir_fd = os.open(str(path.parent), o_dir)
                            try:
                                os.fsync(dir_fd)
                            finally:
                                os.close(dir_fd)
                        except OSError:
                            pass
                except ValueError as exc:
                    if "circular" in str(exc).lower():
                        raise
                    logger.debug("Disk cache write error for %s: %s", key, exc)
                    return
                except (OSError, TypeError, RecursionError) as exc:
                    # RecursionError: json.dump on a pathologically deep
                    # payload. Cache writes are best-effort (like TypeError):
                    # letting it escape turned a background sync write into an
                    # unhandled crash instead of a cache miss. The finally below
                    # still removes the partial tmp file.
                    logger.debug("Disk cache write error for %s: %s", key, exc)
                    return
                finally:
                    # Clean up the tmp file on every exit, including exceptions
                    # this handler does not classify (ValueError for a circular
                    # payload, RecursionError for pathologically deep data).
                    # Leaving it behind leaked one orphan per failed write until
                    # the periodic stale-file sweep.
                    try:
                        if tmp_path.exists():
                            tmp_path.unlink()
                    except OSError:
                        pass

                if not self._maybe_run_cleanup():
                    self._evict_if_needed()
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache write skipped (lock busy) for %s: %s (Retry-After %ds)",
                key,
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    def delete(self, key: str) -> bool:
        """Remove a specific entry.  Returns ``True`` if it existed.

        Returns ``False`` when the cross-process lock cannot be acquired within
        ``_PROCESS_LOCK_TIMEOUT_SEC`` (degraded; no blocking).
        """
        path = self._entry_path(key)
        try:
            with self._process_lock(), self._lock:
                try:
                    if path.exists():
                        path.unlink()
                        return True
                except OSError:
                    pass
            return False
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache delete skipped (lock busy) for %s: %s (Retry-After %ds)",
                key,
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            return False

    def delete_prefix(self, prefix: object) -> int:
        """Remove all entries whose key starts with *prefix*.

        Returns the number of files actually removed.
        """
        if not prefix or not str(prefix).strip():
            logger.warning("delete_prefix called with empty prefix; ignoring")
            return 0
        prefix_str = str(prefix)
        safe_prefix = "".join(c if c.isalnum() or c in "-_" else "_" for c in prefix_str)
        if not safe_prefix.strip("_"):
            logger.warning("delete_prefix called with non-alphanumeric prefix; ignoring")
            return 0
        # Mirror ``_entry_path``: the filename keeps at most 64 sanitized
        # characters before the digest, so a longer prefix would never match
        # and the call would silently delete nothing.
        safe_prefix = safe_prefix[:64]
        removed = 0
        try:
            with self._process_lock(), self._lock:
                try:
                    candidates = list(self._cache_dir.glob("*.json"))
                except OSError:
                    candidates = []
                for entry in candidates:
                    # ``entry.stem`` is always ``<safe_key>_<digest>``, so an
                    # equality check against the bare prefix can never match.
                    stem_match = (
                        entry.stem.startswith(f"{safe_prefix}_")
                        or entry.stem.startswith(f"{safe_prefix}-")
                        or (safe_prefix.endswith(("_", "-")) and entry.stem.startswith(safe_prefix))
                    )
                    if not stem_match:
                        continue
                    should_delete = True
                    try:
                        with open(entry, "r", encoding="utf-8") as fh:
                            payload = json.load(fh)
                        if isinstance(payload, dict) and isinstance(payload.get("key"), str):
                            stored_key = payload["key"]
                            if len(prefix_str) > 64 or prefix_str.endswith(
                                ("_", "-", ".", ":", "/")
                            ):
                                should_delete = stored_key.startswith(prefix_str)
                            else:
                                should_delete = stored_key == prefix_str or stored_key.startswith(
                                    (f"{prefix_str}_", f"{prefix_str}-")
                                )
                    except (OSError, ValueError, TypeError, RecursionError):
                        should_delete = True
                    if should_delete:
                        try:
                            entry.unlink()
                            removed += 1
                        except OSError:
                            pass
            return removed
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache delete_prefix skipped (lock busy) for %s: %s (Retry-After %ds)",
                prefix,
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            return 0

    def clear(self) -> None:
        """Remove **all** cached entries.

        Degrades to a logged no-op when the cross-process lock cannot be
        acquired within ``_PROCESS_LOCK_TIMEOUT_SEC``.
        """
        try:
            with self._process_lock(), self._lock:
                try:
                    candidates = list(self._cache_dir.glob("*.json"))
                except OSError:
                    candidates = []
                for entry in candidates:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache clear skipped (lock busy): %s (Retry-After %ds)",
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )

    def remove_fields_recursive(self, field_names: Iterable[str]) -> int:
        """Atomically remove sensitive mapping fields from all JSON entries.

        This is used for cache-schema migrations where an older application
        version persisted fields that no longer belong on disk. Corrupt entries
        are deleted because cache data is disposable and may still contain a
        readable sensitive fragment.

        R9: migration is chunked so the cross-process lock is not held for the
        entire scan. Each entry is processed under a short lock acquisition and
        the critical section is kept minimal; periodic yields cap consecutive
        lock-hold time.
        """
        # A bare string is one field name, not an iterable of characters:
        # iterating it used to turn "secret_field" into {"s", "e", ...} and
        # strip every single-character key instead of the named field.
        names = (field_names,) if isinstance(field_names, str) else field_names
        fields = frozenset(name for name in names if name)
        if not fields:
            return 0

        migrated = 0
        try:
            entries = list(self._cache_dir.glob("*.json"))
        except OSError:
            return 0
        CHUNK = 50
        for idx, entry in enumerate(entries):
            tmp_path = entry.with_suffix(f".{uuid.uuid4().hex[:12]}.tmp")
            try:
                with self._process_lock(), self._lock:
                    try:
                        with entry.open("r", encoding="utf-8") as handle:
                            payload = json.load(handle)
                        cleaned, changed = _remove_fields_recursive(payload, fields)
                        if not changed:
                            continue
                        if isinstance(cleaned, dict) and "stored_at" in cleaned:
                            # Keep rewritten entries readable by the bounded
                            # freshness prefix reader (current field order).
                            cleaned = {
                                "stored_at": cleaned["stored_at"],
                                **{k: v for k, v in cleaned.items() if k != "stored_at"},
                            }
                        with tmp_path.open("w", encoding="utf-8") as handle:
                            json.dump(
                                cleaned,
                                handle,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            )
                            handle.flush()
                            try:
                                os.fsync(handle.fileno())
                            except OSError:
                                pass
                        for attempt in range(4):
                            try:
                                os.replace(str(tmp_path), str(entry))
                                break
                            except PermissionError:
                                if _is_windows() and attempt < 3:
                                    time.sleep(0.015 * (attempt + 1))
                                    continue
                                raise
                        migrated += 1
                    except (TypeError, ValueError, RecursionError) as exc:
                        logger.debug("Deleting invalid disk cache entry %s: %s", entry, exc)
                        try:
                            entry.unlink(missing_ok=True)
                        except OSError:
                            pass
                    except DiskCacheLockTimeout as exc:
                        _note_lock_timeout()
                        logger.warning(
                            "Disk cache field migration skipped (lock busy) for %s: %s (Retry-After %ds)",
                            entry,
                            exc,
                            int(_DEGRADED_RETRY_AFTER_SEC),
                        )
                        break
                    except OSError as exc:
                        logger.debug("Disk cache field migration skipped for %s: %s", entry, exc)
                    finally:
                        if tmp_path.exists():
                            try:
                                tmp_path.unlink()
                            except OSError:
                                pass
            except DiskCacheLockTimeout as exc:
                _note_lock_timeout()
                logger.warning(
                    "Disk cache field migration skipped (lock busy): %s (Retry-After %ds)",
                    exc,
                    int(_DEGRADED_RETRY_AFTER_SEC),
                )
                break
            except OSError as exc:
                logger.warning("Disk cache field migration skipped (cache unavailable): %s", exc)
                break
            if (idx + 1) % CHUNK == 0:
                time.sleep(0.01)
        return migrated

    def cleanup(self) -> int:
        """Force an immediate cleanup of stale and excess entries.

        Returns the number of entries removed.

        Returns 0 when the cross-process lock cannot be acquired within
        ``_PROCESS_LOCK_TIMEOUT_SEC`` (degraded; no blocking).
        """
        removed = 0
        try:
            with self._process_lock(), self._lock:
                removed += self._remove_stale_entries()
                try:
                    before = len(list(self._cache_dir.glob("*.json")))
                except OSError:
                    before = 0
                self._evict_if_needed()
                try:
                    after = len(list(self._cache_dir.glob("*.json")))
                except OSError:
                    after = 0
                removed += max(0, before - after)
                self._last_cleanup_ts = time.time()
                self._last_cleanup_mono = time.monotonic()
                self._cleanup_attempted = True
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache cleanup skipped (lock busy): %s (Retry-After %ds)",
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            return 0
        return removed

    def stats(self) -> dict:
        """Return lightweight cache statistics.

        The returned dict contains:
        - disk_cache_entries
        - disk_cache_total_size_bytes
        - disk_cache_max_entries
        - disk_cache_default_ttl
        - disk_cache_last_cleanup_ts (epoch seconds, 0 if never run)
        """
        empty_stats = {
            "disk_cache_entries": 0,
            "disk_cache_total_size_bytes": 0,
            "disk_cache_max_entries": self._max_entries,
            "disk_cache_default_ttl": self._default_ttl,
            "disk_cache_last_cleanup_ts": self._last_cleanup_ts,
        }
        try:
            with self._process_lock(), self._lock:
                try:
                    entries = list(self._cache_dir.glob("*.json"))
                except OSError:
                    return empty_stats
                # One unreadable/disappearing entry must not zero the whole
                # report: skip it and count the entries that are still there.
                total_size = 0
                counted = 0
                for entry in entries:
                    try:
                        total_size += entry.stat().st_size
                        counted += 1
                    except OSError:
                        continue
                return {
                    "disk_cache_entries": counted,
                    "disk_cache_total_size_bytes": total_size,
                    "disk_cache_max_entries": self._max_entries,
                    "disk_cache_default_ttl": self._default_ttl,
                    "disk_cache_last_cleanup_ts": self._last_cleanup_ts,
                }
        except DiskCacheLockTimeout as exc:
            _note_lock_timeout()
            logger.warning(
                "Disk cache stats degraded (lock busy): %s (Retry-After %ds)",
                exc,
                int(_DEGRADED_RETRY_AFTER_SEC),
            )
            return empty_stats
