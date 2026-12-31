"""原子書き込みヘルパー。`config_store` からの純粋な移動。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from config.paths import _ensure_runtime_dir
from utils.threading import restrictive_umask_lock, safe_fdopen

logger = logging.getLogger("config_store")

# POSIX write-lock retry budget (DATA-4): ~2.5 s worst case, mirroring the
# bounded LOCK_EX|LOCK_NB pattern of config/locks.py. Module-level constants
# so tests can shrink the budget.
_FCNTL_LOCK_MAX_RETRIES = 100
_FCNTL_LOCK_RETRY_DELAY_SEC = 0.025

# N21-02: grace window before a *.tmp file is considered orphaned (mirrors
# utils/storage.py and utils/disk_cache.py). Crash-killed atomic writes leak
# their tmp between the fsync'd write and the os.replace swap; in-process
# error paths already unlink, so only a hard kill can leak one. Younger files
# may belong to a concurrent in-flight writer and are left alone.
_STALE_TMP_GRACE_SEC = 600.0


def _sweep_stale_tmp_files(directory: Path, *patterns: str) -> int:
    """Unlink ``*.tmp`` files older than the grace window (N21-02).

    ``config/io.py`` (``config.json.{uuid}.tmp`` / ``config.json.bak.{uuid}.tmp``),
    ``config/corruption.py`` (``config.json.corrupt.{uuid}.tmp``) and
    ``shutdown_manager`` (``.{name}.{uuid}.tmp``) all write through a uuid tmp
    and delete it on every in-process error path, but a hard process kill
    between the fsync'd tmp write and the ``os.replace`` swap leaks the file
    forever — no other cleanup path matches the ``*.tmp`` suffix.  Sweeping
    here (called from the config load path) mirrors the existing sweepers in
    ``utils/storage.py`` and ``utils/disk_cache.py``.
    """
    removed = 0
    threshold = time.time() - _STALE_TMP_GRACE_SEC
    for pattern in patterns:
        try:
            entries = list(directory.glob(pattern))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.stat().st_mtime >= threshold:
                    continue
                entry.unlink()
                removed += 1
                logger.info("Removed stale tmp file: %s", entry.name)
            except OSError as exc:
                logger.debug("Could not sweep stale tmp %s: %s", entry.name, exc)
    return removed


def _fsync_directory(directory: Path) -> bool:
    """Best-effort fsync of ``directory`` so a rename/unlink survives a crash.

    Only the directory entry's durability is at stake (the file data is already
    fsynced by the caller), and ``O_DIRECTORY`` does not exist on Windows, so a
    platform without directory handles simply skips it.  Returns ``True`` when
    the directory entry is durable (or the platform cannot fsync it) and
    ``False`` when an OS error prevented the fsync, so callers that are about
    to delete the only other copy can keep it.
    """
    o_dir = getattr(os, "O_DIRECTORY", None)
    if o_dir is None:
        return True
    try:
        dir_fd = os.open(str(directory), o_dir)
    except OSError:
        return False
    try:
        os.fsync(dir_fd)
        return True
    except OSError:
        return False
    finally:
        os.close(dir_fd)


def _is_complete_json_object(path: Path) -> bool:
    """Return ``True`` when ``path`` already holds a complete JSON object."""
    try:
        with open(path, encoding="utf-8") as handle:
            return isinstance(json.load(handle), dict)
    except (OSError, ValueError, RecursionError):
        # ValueError covers JSONDecodeError and UnicodeDecodeError;
        # RecursionError (deeply nested JSON) is the same "incomplete" verdict.
        return False


def _open_restricted_tmp(path: Path) -> int:
    """Create and open a new temp file with 0o600 permissions under umask lock."""
    with restrictive_umask_lock():
        old_umask = os.umask(0o077)
        try:
            return os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        finally:
            os.umask(old_umask)


def _replace_with_retry(src: Path, dst: Path, max_retries: int = 5) -> None:
    """Atomically replace *dst* with *src*, retrying transient Windows PermissionError."""
    for attempt in range(max_retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= max_retries - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def _migrate_legacy_runtime_file(source: Path, target: Path) -> bool:
    """Copy a legacy source-tree file into the runtime directory if needed.

    After a successful copy the source file is removed so the project root
    does not accumulate runtime state that could be accidentally bundled,
    committed, or exposed.

    Returns ``True`` when ``target`` holds the migrated content after the call
    (copied here, or already created by a concurrent process that won the
    ``O_EXCL`` race) and ``False`` when nothing was migrated: the source is
    missing, the copy failed, or the target could not be created. Callers rely
    on that distinction to decide whether deleting the source is safe — the
    previous ``None`` return made a failed copy indistinguishable from a
    successful one.
    """
    if not source.exists():
        return False
    if target.exists():
        return _is_complete_json_object(target)
    _ensure_runtime_dir()
    tmp_target = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    published = False
    try:
        if os.name == "nt":
            with open(tmp_target, "wb") as dst, open(source, "rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                try:
                    os.fsync(dst.fileno())
                except OSError:
                    pass
        else:
            fd = _open_restricted_tmp(tmp_target)
            with safe_fdopen(fd, "wb", encoding=None) as dst, open(source, "rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        try:
            os.link(tmp_target, target)
            published = True
        except FileExistsError:
            return _is_complete_json_object(target)
        except OSError:
            if target.exists():
                return _is_complete_json_object(target)
            os.replace(tmp_target, target)
            published = True
        if os.name != "nt" and target.exists():
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        logger.info("Migrated legacy runtime file %s -> %s", source, target)
        # The target's data is fsynced, but its directory entry is not durable
        # until the containing directory is fsynced.  Deleting the source before
        # that would leave no complete copy if the machine crashes here.
        if not _fsync_directory(target.parent):
            logger.warning(
                "Could not fsync runtime directory %s after migrating %s; "
                "keeping the legacy source for crash recovery.",
                target.parent,
                source,
            )
            return True
        try:
            source.unlink()
            # Make the removal durable like the writers below make their
            # replacements durable (DATA-4 family).
            _fsync_directory(source.parent)
            logger.info("Removed legacy runtime file after migration: %s", source)
        except OSError as rm_exc:
            logger.warning("Failed to remove legacy runtime file %s: %s", source, rm_exc)
    except OSError as exc:
        logger.warning("Failed to migrate legacy runtime file %s: %s", source, exc)
        return False
    finally:
        if tmp_target.exists():
            try:
                tmp_target.unlink()
            except OSError:
                pass
    return published


def _write_and_replace_with_lock(
    data: dict,
    tmp_file: Path,
    target_file: Path,
    lock_file: Path,
    sleep_fn: Any = None,
) -> tuple[int, int] | None:
    """Write JSON data to tmp_file and replace target_file with platform-appropriate locking.

    Uses fcntl.flock on Unix/POSIX and msvcrt.locking on Windows.
    Falls back to lock-free write and replace if neither is available.
    Returns the (mtime_ns, size) cache key of the target file captured while
    the write lock is still held (or None when the key cannot be captured),
    so callers can key a cache entry to the exact content they persisted
    without a cross-process replacement slipping between the swap and a
    later stat call.
    """
    if os.name == "nt":  # Windows
        return _write_and_replace_with_msvcrt_lock(
            data, tmp_file, target_file, lock_file, sleep_fn
        )
    return _write_and_replace_with_fcntl_lock(
        data, tmp_file, target_file, lock_file, sleep_fn
    )


def _target_stat_key(target_file: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(target_file)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _durable_write_json(path: Path, data: dict) -> None:
    """Write JSON to path with fsync durability before atomic replace."""
    import config_store

    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        if config_store._is_windows():
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        else:
            fd = _open_restricted_tmp(tmp)
            with safe_fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        os.replace(tmp, path)
        if not config_store._is_windows():
            _fsync_directory(path.parent)
        if not config_store._is_windows() and path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _safe_write_json(tmp_file: Path, data: dict) -> None:
    """Write JSON data to tmp_file using restrictive permissions (0o600) with fsync."""
    fd = _open_restricted_tmp(tmp_file)
    with safe_fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass


def _write_and_replace_with_fcntl_lock(
    data: dict,
    tmp_file: Path,
    target_file: Path,
    lock_file: Path,
    sleep_fn: Any = None,
) -> tuple[int, int] | None:
    """Write and replace with POSIX fcntl.flock locking.

    ``sleep_fn`` lets save_config release the process-wide config lock while
    waiting for a peer process' write lock (W6-M2); defaults to time.sleep.
    """
    sleep = sleep_fn if sleep_fn is not None else time.sleep
    try:
        import fcntl  # type: ignore[import-untyped]

        lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_WRONLY, 0o600)
        locked = False
        try:
            # DATA-4: mirror config/locks.py — bounded LOCK_EX|LOCK_NB retries
            # instead of an unbounded blocking LOCK_EX. A hung holder (slow
            # disk, debugger stop, stuck NFS) must not freeze save_config
            # while it holds _CONFIG_LOCK (every load_config then queues
            # behind it); RuntimeError surfaces through save_config's
            # fail-fast branch, same contract as the Windows sibling.
            import errno as _errno

            for attempt in range(_FCNTL_LOCK_MAX_RETRIES):
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
                    locked = True
                    break
                except OSError as fl_err:
                    if getattr(fl_err, "errno", None) not in (
                        _errno.EAGAIN,
                        _errno.EWOULDBLOCK,
                    ):
                        raise
                    if attempt == _FCNTL_LOCK_MAX_RETRIES - 1:
                        raise RuntimeError("config write lock busy") from fl_err
                    sleep(_FCNTL_LOCK_RETRY_DELAY_SEC)
            _safe_write_json(tmp_file, data)
            os.replace(tmp_file, target_file)
            _fsync_directory(target_file.parent)
            # Capture the cache key while the lock is held: the content just
            # swapped in cannot be replaced by another process before this
            # stat, so a caller caching its payload can key it exactly.
            return _target_stat_key(target_file)
        finally:
            if locked:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]
                except OSError:
                    pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
    except ImportError as exc:
        logger.debug("fcntl is unavailable, writing without lock: %s", exc)
        _safe_write_json(tmp_file, data)
        os.replace(tmp_file, target_file)
        _fsync_directory(target_file.parent)
        return _target_stat_key(target_file)


def _write_and_replace_with_msvcrt_lock(
    data: dict,
    tmp_file: Path,
    target_file: Path,
    lock_file: Path,
    sleep_fn: Any = None,
) -> tuple[int, int] | None:
    """Write and replace with Windows msvcrt.locking.

    ``sleep_fn`` lets save_config release the process-wide config lock while
    waiting for a peer process' write lock (W6-M2); defaults to time.sleep.
    """
    sleep = sleep_fn if sleep_fn is not None else time.sleep
    try:
        import msvcrt  # type: ignore[import-untyped]
        import random

        fd = os.open(str(lock_file), os.O_CREAT | os.O_WRONLY, 0o600)
        locked = False
        max_lock_retries = 30
        try:
            # Ensure the lock file has at least 1 byte of data so msvcrt.locking succeeds.
            # Otherwise, locking a 0-byte file might fail or be ignored on Windows.
            if os.fstat(fd).st_size < 1:
                try:
                    os.write(fd, b"L")
                    os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass

            for attempt in range(max_lock_retries):
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                    locked = True
                    break
                except OSError as err:
                    if attempt < max_lock_retries - 1:
                        base_delay = 0.05 + (0.01 * attempt)
                        jitter = random.SystemRandom().uniform(0.01, 0.05)
                        sleep(min(base_delay + jitter, 0.5))
                        continue
                    raise RuntimeError(
                        f"msvcrt lock busy, failed to acquire lock on: {lock_file}"
                    ) from err
            if os.fstat(fd).st_size < 1:
                try:
                    os.write(fd, b"L")
                    os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass
            _safe_write_json(tmp_file, data)
            os.replace(tmp_file, target_file)
            _fsync_directory(target_file.parent)
            # Capture the cache key while the write lock is still held (see
            # _write_and_replace_with_lock).
            return _target_stat_key(target_file)
        finally:
            if locked:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
    except ImportError as exc:
        logger.debug("msvcrt is unavailable, writing without lock: %s", exc)
        # Only reached when msvcrt is genuinely unavailable (not contention),
        # so a lock-free write is the last-resort fallback.
        _safe_write_json(tmp_file, data)
        os.replace(tmp_file, target_file)
        _fsync_directory(target_file.parent)
        return _target_stat_key(target_file)
    except RuntimeError as exc:
        # Lock contention after retries: do NOT write lock-free (would risk a
        # partial/corrupted config). Surface the failure so the caller can
        # report it (e.g. a 503) instead of silently losing the modification.
        # Unlike OSError/TypeError, RuntimeError is NOT caught by save_config's
        # retry loop — propagate immediately to avoid endless spinning.
        logger.error("Config save skipped: Windows lock busy after retries (%s)", exc)
        raise
