"""設定の読み書き (`load_config` / `save_config`)。`config_store` からの純粋な移動。

共有状態およびテストでモックされる振る舞いは `config_store` 属性として
参照する。兄弟モジュール (`merge` / `atomic_write` / `corruption` /
`paths`) の関数は直接 import する (それらは `config_store` 上で
patch されない)。
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import time
import uuid
from typing import Any, Literal

import config_store
from config.atomic_write import (
    _migrate_legacy_runtime_file,
    _replace_with_retry,
    _sweep_stale_tmp_files,
    _write_and_replace_with_lock,
)
from config.corruption import (
    _reset_corruption_check_cache,
    _rotate_corrupt_backups,
    _sanitize_and_backup_corrupt_config,
    is_config_corrupted,
)
from config.merge import _merge_configs, _remove_stale_legacy_config
from config.paths import _ensure_runtime_dir
from utils.threading import restrictive_umask_lock, safe_fdopen

logger = logging.getLogger("config_store")


def _config_cache_key() -> tuple[int, int] | Literal["missing"]:
    """ファイルのmtime+sizeでキャッシュキーを生成(存在しない場合は 'missing')。"""
    try:
        st = config_store.CONFIG_FILE.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return "missing"


def _is_same_path(path_a: Any, path_b: Any) -> bool:
    """Return True when two path objects resolve to the same filesystem target."""
    try:
        return path_a.resolve() == path_b.resolve()
    except OSError:
        return path_a == path_b


def _sleep_releasing_config_lock(seconds: float) -> None:
    """Sleep without holding the process-wide config lock.

    DATA-8: readers only need ``_CONFIG_LOCK`` around the cache critical
    section. Keeping it while waiting for a peer process' file lock stalls
    every config read in this process for the whole retry budget, so the lock
    is dropped for the duration of the sleep and re-acquired afterwards.

    W6-M3: ``_CONFIG_LOCK`` is an RLock and callers such as
    ``config_update_lock()`` already hold it when they reach a retrying read
    (and save retries sleep under the same lock). Releasing it once leaves the
    outer recursion depth held and blocks every other reader, so release all
    depths via the RLock save/restore helpers and re-acquire the same depth.
    """
    lock = config_store._CONFIG_LOCK
    release_save = getattr(lock, "_release_save", None)
    acquire_restore = getattr(lock, "_acquire_restore", None)
    if callable(release_save) and callable(acquire_restore):
        state = release_save()
        try:
            time.sleep(seconds)
        finally:
            acquire_restore(state)
        return
    lock.release()
    try:
        time.sleep(seconds)
    finally:
        lock.acquire()


def _sync_legacy_preferences_into_runtime(action: str) -> None:
    """Seed non-secret preferences from the legacy config and remove it.

    Used only when a runtime config already exists, so the runtime stays
    authoritative for secrets (``_MERGE_PROTECTED_KEYS``) and removing the
    legacy file cannot lose credentials. A missing runtime config is migrated
    wholesale by ``_migrate_legacy_runtime_file`` instead.

    Raises ``RuntimeError`` when the merge did not complete so callers keep a
    single place that decides what happens to the legacy file.
    """
    with config_store.config_update_lock():
        if _is_same_path(config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE):
            return
        if not _merge_configs(config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE):
            raise RuntimeError(f"legacy config {action} did not complete")
        if _is_same_path(config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE):
            return
        try:
            with open(config_store.LEGACY_CONFIG_FILE, "r", encoding="utf-8") as lf:
                legacy_data = json.load(lf)
            with open(config_store.CONFIG_FILE, "r", encoding="utf-8") as rf:
                runtime_data = json.load(rf)
        except (OSError, ValueError, RecursionError) as exc:
            # RecursionError (deeply nested JSON) is a verification failure:
            # the legacy file is kept, the sync reports incomplete.
            raise RuntimeError(f"legacy config {action} could not verify mns_master_key") from exc
        if type(legacy_data) is not dict or type(runtime_data) is not dict:
            raise RuntimeError(f"legacy config {action} found non-object JSON")
        if legacy_data.get("mns_master_key") and not runtime_data.get("mns_master_key"):
            logger.warning(
                "Keeping legacy config %s because runtime config lacks mns_master_key",
                config_store.LEGACY_CONFIG_FILE,
            )
            raise RuntimeError(f"legacy config {action} retained legacy mns_master_key")
        try:
            config_store.LEGACY_CONFIG_FILE.unlink()
            logger.info(
                "Removed legacy config after %s: %s", action, config_store.LEGACY_CONFIG_FILE
            )
        except OSError as rm_exc:
            logger.debug("Could not remove legacy config after %s: %s", action, rm_exc)


class _TransientDefaultConfig(dict):
    """Sentinel dict subclass marking defaults returned after a transient read failure."""

    def __deepcopy__(self, memo: dict[int, Any]) -> _TransientDefaultConfig:
        return _TransientDefaultConfig({k: copy.deepcopy(v, memo) for k, v in self.items()})


def is_config_unreadable(cfg: Any = None) -> bool:
    """Return True when config is corrupted or came from a transient read failure."""
    return bool(
        is_config_corrupted()
        or getattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
        or isinstance(cfg, _TransientDefaultConfig)
        or getattr(type(cfg), "__name__", "") == "_TransientDefaultConfig"
    )


def _transient_default_config_result(exc: Exception) -> dict[str, Any]:
    """Record a transient read/init failure and return non-cached defaults for this call."""
    config_store._CONFIG_TRANSIENT_READ_FAILED = True
    logger.warning(
        "Transient failure initializing/reading config %s: %s. Using defaults for this call only.",
        config_store.CONFIG_FILE,
        exc,
    )
    return _TransientDefaultConfig(copy.deepcopy(config_store.DEFAULT_CONFIG))


def load_config() -> dict[str, Any]:
    """設定ファイルを読み込む。存在しない場合は初期化。

    Always returns a deep copy of the cached config. Callers that mutate the
    returned dict and then pass it to ``save_config`` must not accidentally
    corrupt the in-process cache (H-1). Mutations that are not saved will not
    leak into subsequent ``load_config`` results either.
    """
    needs_legacy_sync = False
    with config_store._CONFIG_LOCK:
        if config_store._LEGACY_MERGE_DONE:
            cached = config_store._CONFIG_CACHE["data"]
            cache_key = _config_cache_key()
            if cached is not None and config_store._CONFIG_CACHE["key"] == cache_key:
                config_store._CONFIG_TRANSIENT_READ_FAILED = False
                return copy.deepcopy(cached)
        try:
            _ensure_runtime_dir()
        except (OSError, RuntimeError) as exc:
            return _transient_default_config_result(exc)
        # N21-02: crash-killed atomic writes leak their uuid tmp files
        # (config.json.{uuid}.tmp, .bak.{uuid}.tmp, .corrupt.{uuid}.tmp);
        # in-process error paths unlink, so only a hard kill can leak one.
        # Best-effort sweep runs on cache misses / startup rather than hot cache hits.
        _sweep_stale_tmp_files(config_store.CONFIG_FILE.parent, "config.json.*.tmp")

        # One-time, process-lifetime legacy config merge. Performed at most once
        # per process to avoid unnecessary stat() calls and prevent a stale
        # workspace config.json from repeatedly overwriting runtime preferences.
        # Guard with CONFIG_FILE.parent == APP_DATA_DIR to prevent merging local
        # legacy config into mocked configs during testing.
        if not config_store._LEGACY_MERGE_DONE:
            if (
                config_store.CONFIG_FILE.parent == config_store.APP_DATA_DIR
                and config_store.LEGACY_CONFIG_FILE.exists()
                and not _is_same_path(config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE)
            ):
                needs_legacy_sync = True
            else:
                config_store._LEGACY_MERGE_DONE = True

    if needs_legacy_sync:
        # Acquire config_update_lock BEFORE _CONFIG_LOCK (which config_update_lock
        # acquires internally) to uphold the repository's cross-process lock order
        # while coordinating legacy config merge/sync across processes and threads.
        try:
            with config_store.config_update_lock():
                if not config_store._LEGACY_MERGE_DONE:
                    sync_done = True
                    if (
                        config_store.CONFIG_FILE.parent == config_store.APP_DATA_DIR
                        and config_store.LEGACY_CONFIG_FILE.exists()
                        and not _is_same_path(
                            config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE
                        )
                    ):
                        if not config_store.CONFIG_FILE.exists():
                            # No runtime config yet: the legacy file is this
                            # installation's only source of truth, so migrate it
                            # wholesale (secrets, generated tokens and mns_master_key
                            # included). The preference-only merge must NOT run here:
                            # it writes nothing but _MERGE_SEED_KEYS, and the legacy
                            # file is then deleted, so every _MERGE_PROTECTED_KEYS
                            # entry would be lost — the next start would generate a
                            # fresh master key and orphan every previously encrypted
                            # value (user_stocks.json, chat history, portfolios).
                            if _migrate_legacy_runtime_file(
                                config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE
                            ):
                                logger.info(
                                    "Migrated legacy config into runtime config: %s",
                                    config_store.CONFIG_FILE,
                                )
                            elif config_store.CONFIG_FILE.exists():
                                # A concurrent process won the O_EXCL race and owns the
                                # migration: reconcile the seeded preferences so the
                                # legacy copy is still cleaned up.
                                try:
                                    _sync_legacy_preferences_into_runtime("sync")
                                except Exception as exc:
                                    logger.warning("Failed to sync legacy config: %s", exc)
                                    sync_done = False
                            else:
                                # The copy failed. Keep the legacy file (still the only
                                # copy of the secrets) so a later start can retry
                                # instead of leaving the runtime config on defaults.
                                logger.warning(
                                    "Could not migrate legacy config %s; keeping it for a later retry",
                                    config_store.LEGACY_CONFIG_FILE,
                                )
                                sync_done = False
                        else:
                            try:
                                if (
                                    config_store.LEGACY_CONFIG_FILE.stat().st_mtime_ns
                                    > config_store.CONFIG_FILE.stat().st_mtime_ns
                                ):
                                    _sync_legacy_preferences_into_runtime("sync")
                                else:
                                    if not _remove_stale_legacy_config(
                                        config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE
                                    ):
                                        sync_done = False
                            except Exception as exc:
                                logger.warning("Failed to sync newer legacy config: %s", exc)
                                sync_done = False
                    elif config_store.CONFIG_FILE.parent != config_store.APP_DATA_DIR:
                        sync_done = False
                    if sync_done:
                        config_store._LEGACY_MERGE_DONE = True
        except (OSError, RuntimeError) as exc:
            return _transient_default_config_result(exc)

    # A legacy config that exists while the runtime config does not is the
    # only copy of this installation's secrets. If the migration above failed
    # (transient I/O, permissions, partial copy), creating DEFAULT_CONFIG here
    # would make the legacy file look stale on the next start and permanently
    # orphan every Fernet-encrypted value. Leave the runtime file absent and
    # return defaults for this call only; the next load retries the migration.
    if (
        not config_store.CONFIG_FILE.exists()
        and config_store.CONFIG_FILE.parent == config_store.APP_DATA_DIR
        and config_store.LEGACY_CONFIG_FILE.exists()
        and not _is_same_path(config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE)
    ):
        logger.warning(
            "Legacy config %s exists but migration did not complete; refusing to "
            "create a defaults-only runtime config.",
            config_store.LEGACY_CONFIG_FILE,
        )
        return _TransientDefaultConfig(copy.deepcopy(config_store.DEFAULT_CONFIG))

    # First-run initialization must be serialized with the cross-process
    # update lock, not only the process-local _CONFIG_LOCK. A credential or
    # master-key transaction in another process holds config_update_lock and
    # writes the real config; an unserialized DEFAULT_CONFIG write landing
    # after it would erase api_credentials / flask_secret_key /
    # extension_api_token / mns_master_key (and the .bak strips the secrets,
    # so the loss is unrecoverable). Re-check existence under the lock so a
    # concurrent initializer wins instead of being overwritten.
    if not config_store.CONFIG_FILE.exists():
        try:
            with config_store.config_update_lock():
                if not config_store.CONFIG_FILE.exists():
                    written_key = config_store.save_config(config_store.DEFAULT_CONFIG)
                    config_store._CONFIG_CACHE["data"] = copy.deepcopy(
                        config_store.DEFAULT_CONFIG
                    )
                    config_store._CONFIG_CACHE["key"] = (
                        written_key if written_key is not None else _config_cache_key()
                    )
                    config_store._CONFIG_TRANSIENT_READ_FAILED = False
                    return copy.deepcopy(config_store._CONFIG_CACHE["data"])
        except (OSError, RuntimeError) as exc:
            return _transient_default_config_result(exc)

    with config_store._CONFIG_LOCK:
        # ファイルのmtime+sizeでキャッシュキーを作り、変更があれば再読込する
        cached = config_store._CONFIG_CACHE["data"]
        cache_key = _config_cache_key()
        if cached is not None and config_store._CONFIG_CACHE["key"] == cache_key:
            config_store._CONFIG_TRANSIENT_READ_FAILED = False
            return copy.deepcopy(cached)

        if config_store.CONFIG_FILE.exists():
            # crypto_utilsの循環参照を避けるため直接 chmod を試みる
            try:
                if not config_store._is_windows() and not config_store.CONFIG_FILE.is_symlink():
                    config_store.CONFIG_FILE.chmod(0o600)
            except Exception as exc:
                logger.debug("Failed to chmod config file: %s", exc)
        else:
            # The serialized first-run initializer above normally prevents
            # this branch. It is reachable only if the file was deleted
            # between that check and this read; do not write DEFAULT_CONFIG
            # here (we hold only _CONFIG_LOCK, not the cross-process update
            # lock). Return the defaults and let the next save recreate it.
            config_store._CONFIG_TRANSIENT_READ_FAILED = False
            return copy.deepcopy(config_store.DEFAULT_CONFIG)

        # Acquire a shared process-level lock before reading the JSON file.
        lock_file = config_store.CONFIG_FILE.with_suffix(
            config_store.CONFIG_FILE.suffix + ".lock"
        )
        data = None
        read_key: tuple[int, int] | Literal["missing"] | None = None
        # M16: the negative-cache key must describe the content this load is
        # about to read, not the post-backup state of the file (captured in
        # the corruption handler below).
        read_attempt_key: tuple[int, int] | Literal["missing"] = _config_cache_key()

        try:
            if os.name == "nt":  # Windows
                try:
                    import msvcrt

                    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
                    locked = False
                    try:
                        # LK_RLCK is a retry-based exclusive lock on Windows (Windows CRT does not support shared locks)
                        # Use a bounded non-blocking retry so a wedged peer
                        # cannot stall readers forever; on exhaustion fall
                        # through to the unlocked-read fallback below.
                        locked = False
                        for _attempt in range(20):
                            try:
                                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                                locked = True
                                break
                            except OSError:
                                if _attempt == 19:
                                    break
                                _sleep_releasing_config_lock(0.05 * (_attempt + 1))
                        if not locked:
                            raise OSError("config read lock busy")
                        if os.fstat(fd).st_size < 1:
                            try:
                                os.write(fd, b"L")
                                os.lseek(fd, 0, os.SEEK_SET)
                            except OSError:
                                pass
                        with open(config_store.CONFIG_FILE, "r", encoding="utf-8") as f:
                            try:
                                _st = os.fstat(f.fileno())
                                read_attempt_key = (_st.st_mtime_ns, _st.st_size)
                            except OSError:
                                read_attempt_key = _config_cache_key()
                            data = json.load(f)
                            # Key the cache from the handle we just read so the
                            # stored key always matches the stored content, even
                            # if another process replaces the file between the
                            # read and the stat (otherwise the stale content
                            # would be cached under the NEW file's key and
                            # served indefinitely).
                            read_key = read_attempt_key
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
                except (ImportError, OSError) as exc:
                    # RecursionError from json.load escapes this handler on
                    # purpose: the unlocked fallback cannot parse it either,
                    # and the outer corruption handler (M26) owns that case.
                    logger.debug("msvcrt shared lock read failed, falling back: %s", exc)
            else:  # Unix
                try:
                    import fcntl

                    lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
                    locked = False
                    try:
                        # Bounded non-blocking shared lock: a wedged peer
                        # holding the writer lock must not stall readers
                        # forever; on exhaustion fall through to the
                        # unlocked-read fallback below.
                        import errno as _errno

                        locked = False
                        for _attempt in range(20):
                            try:
                                fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # type: ignore[attr-defined]
                                locked = True
                                break
                            except OSError as _err:
                                if getattr(_err, "errno", None) not in (
                                    _errno.EAGAIN,
                                    _errno.EWOULDBLOCK,
                                ):
                                    raise
                                if _attempt == 19:
                                    break
                                _sleep_releasing_config_lock(0.05 * (_attempt + 1))
                        if not locked:
                            raise OSError("config read lock busy")
                        with open(config_store.CONFIG_FILE, "r", encoding="utf-8") as f:
                            try:
                                _st = os.fstat(f.fileno())
                                read_attempt_key = (_st.st_mtime_ns, _st.st_size)
                            except OSError:
                                read_attempt_key = _config_cache_key()
                            data = json.load(f)
                            # See the Windows branch: fstat the handle we read.
                            read_key = read_attempt_key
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
                except (ImportError, OSError) as exc:
                    # RecursionError: see the Windows branch — the outer
                    # corruption handler owns deeply nested JSON.
                    logger.debug("fcntl shared lock read failed, falling back: %s", exc)

            # Fallback to unlocked read if locking failed or was not supported (with bounded retry for Windows sharing violations)
            if data is None:
                last_err = None
                for attempt in range(3):
                    try:
                        with open(config_store.CONFIG_FILE, "r", encoding="utf-8") as f:
                            try:
                                _st = os.fstat(f.fileno())
                                read_attempt_key = (_st.st_mtime_ns, _st.st_size)
                            except OSError:
                                read_attempt_key = _config_cache_key()
                            data = json.load(f)
                            read_key = read_attempt_key
                        break
                    except (json.JSONDecodeError, UnicodeDecodeError, OSError, RecursionError) as read_exc:
                        # RecursionError (deeply nested JSON) is permanent,
                        # not transient: the loop must not retry it into
                        # `raise last_err` as if transient. Re-raising sends
                        # it to the corruption handler below (M26 contract);
                        # the unlocked-read retry exists only for sharing
                        # violations from AV/backup tools.
                        if isinstance(read_exc, RecursionError):
                            raise
                        last_err = read_exc
                        if attempt < 2:
                            _sleep_releasing_config_lock(0.05)
                if data is None and last_err is not None:
                    raise last_err

            # A syntactically valid JSON value is not necessarily a valid
            # configuration.  Treat non-object roots as corruption just like
            # malformed JSON; otherwise the next settings update would replace
            # the original file with defaults and silently discard the only
            # recoverable copy of the user's configuration.
            if not isinstance(data, dict):
                raise TypeError(
                    f"configuration root must be a JSON object, got {type(data).__name__}"
                )
            cfg = data
            # Ensure default keys
            for k, v in config_store.DEFAULT_CONFIG.items():
                cfg.setdefault(k, copy.deepcopy(v))
            if not isinstance(cfg.get("api_credentials"), dict):
                cfg["api_credentials"] = {}
            config_store._CONFIG_CACHE["data"] = cfg
            # Fall back to a path stat only when the handle-based key could not
            # be captured (os.fstat failed on every read path above).
            if read_key is None:
                read_key = _config_cache_key()
            config_store._CONFIG_CACHE["key"] = read_key
            config_store._CONFIG_CORRUPTED = False
            config_store._CONFIG_TRANSIENT_READ_FAILED = False
            _reset_corruption_check_cache()
            return copy.deepcopy(cfg)
        except OSError as e:
            # A transient read failure (AV/backup tool holding the file,
            # permission hiccup, network filesystem) is not corruption. Do not
            # set the corruption flag, do not create a corrupt backup, and do
            # not negative-cache defaults under the file's stat: any later
            # save could then persist those defaults and drop every secret.
            # Return tagged defaults for this call only; the next load retries.
            config_store._CONFIG_TRANSIENT_READ_FAILED = True
            logger.warning(
                "Transient failure reading config %s: %s. Using defaults for this call only.",
                config_store.CONFIG_FILE,
                e,
            )
            return _TransientDefaultConfig(copy.deepcopy(config_store.DEFAULT_CONFIG))
        except (json.JSONDecodeError, TypeError, ValueError, RecursionError) as e:
            # RecursionError: json.load parses arbitrarily deep structures, but
            # the deepcopy of the parsed value (and later sanitize dumps) recurs
            # per nesting level; a hand-crafted 10k-deep config would otherwise
            # escape this tuple and leave every config read 500-ing with no
            # corrupt backup and no defaults fallback (M26, 2026-11-07 review).
            config_store._CONFIG_CORRUPTED = True
            corrupt_backup = config_store.CONFIG_FILE.with_suffix(
                config_store.CONFIG_FILE.suffix + f".corrupt.{uuid.uuid4().hex}.bak"
            )
            try:
                _sanitize_and_backup_corrupt_config(config_store.CONFIG_FILE, corrupt_backup)
                logger.warning(
                    "Corrupted config backed up to %s",
                    corrupt_backup,
                )
                _rotate_corrupt_backups(config_store.CONFIG_FILE.parent)
            except Exception as backup_exc:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "Failed to backup corrupted config %s: %s",
                    config_store.CONFIG_FILE,
                    backup_exc,
                )
            logger.warning(
                "Failed to load config from %s: %s. Using defaults.",
                config_store.CONFIG_FILE,
                e,
                exc_info=True,
            )
            # DATA-1: record a negative cache entry keyed to the corrupt
            # file's current stat so repeated load_config() calls (every
            # credential getter calls it per request) do not re-read,
            # re-backup, re-rotate and re-log a full traceback each time.
            # Repairing or replacing the file changes mtime/size, which
            # invalidates this entry; the next load then re-reads and clears
            # _CONFIG_CORRUPTED on success.
            # M16: the key MUST be the stat captured before the attempted read
            # (and before the backup I/O). Stat-ing the file here could observe
            # a VALID file that another process swapped in during the backup,
            # pinning defaults under the valid file's key — credentials would
            # be served as defaults and this process would stay on a stale
            # corruption flag with no self-heal reload.
            config_store._CONFIG_CACHE["data"] = copy.deepcopy(config_store.DEFAULT_CONFIG)
            config_store._CONFIG_CACHE["key"] = read_attempt_key
            return copy.deepcopy(config_store.DEFAULT_CONFIG)


def save_config(
    cfg, create_backup: bool = True, preserve_protected: bool = True
) -> tuple[int, int] | None:
    """設定ファイルに保存。デフォルト値との統合を保証"""
    with config_store._CONFIG_LOCK:
        if is_config_corrupted():
            raise RuntimeError(
                f"Refusing to save config over corrupted configuration file {config_store.CONFIG_FILE}. "
                "Manual recovery required or remove corrupted file first."
            )
        if (
            not config_store.CONFIG_FILE.exists()
            and config_store.CONFIG_FILE.parent == config_store.APP_DATA_DIR
            and config_store.LEGACY_CONFIG_FILE.exists()
            and not _is_same_path(config_store.LEGACY_CONFIG_FILE, config_store.CONFIG_FILE)
        ):
            # Writing defaults here would make the legacy file look stale on
            # the next start and orphan every secret it contains.
            raise RuntimeError(
                "Refusing to save config before the legacy config migration completes."
            )
        _ensure_runtime_dir()

        # DATA-5: a non-dict payload is a caller bug, not a "reset to
        # defaults" request. Coercing it used to overwrite the user's real
        # config.json with DEFAULT_CONFIG — silent, permanent data loss
        # (opposite of the fail-closed contract enforced above).
        if not isinstance(cfg, dict):
            raise TypeError(f"save_config expects dict, got {type(cfg).__name__}")

        # 保存直前にプロセス内キャッシュを無効化し、次回 load_config で最新を読む
        config_store._CONFIG_CACHE["data"] = None
        config_store._CONFIG_CACHE["key"] = None
        # A caller may have copied the transient-defaults result into a plain
        # dict (``dict(cfg)`` / JSON round-trip), losing the marker type while
        # keeping its values. The process-wide flag is the remaining signal
        # that this payload may be defaults from a failed read, so protected
        # keys and credentials are still merged from disk in that case.
        # Explicit rollback saves pass preserve_protected=False and must remain
        # authoritative even if a transient read failure occurred earlier.
        transient_fallback = preserve_protected and (
            isinstance(cfg, _TransientDefaultConfig)
            or config_store._CONFIG_TRANSIENT_READ_FAILED
        )
        data = dict(cfg)
        for k, v in config_store.DEFAULT_CONFIG.items():
            data.setdefault(k, copy.deepcopy(v))
        if not isinstance(data.get("api_credentials"), dict):
            data["api_credentials"] = {}

        # Defense in depth against a caller that obtained defaults from a
        # transient read failure: never let such a write erase the trust
        # anchors that protect every encrypted store. These keys are absent
        # from DEFAULT_CONFIG, so only an explicit caller value suppresses
        # the merge.
        existing_data: dict[str, Any] | None = None
        if config_store.CONFIG_FILE.exists():
            protected_keys = (
                "mns_master_key",
                "flask_secret_key",
                "extension_api_token",
                "extension_api_token_created",
            )
            def _protected_value_usable(key: str, value: object) -> bool:
                # A protected trust anchor is only usable when it carries a
                # real value. ``None``/``""`` must be treated like a missing
                # key: persisting them would make the next
                # ``get_or_create_master_key()`` mint a fresh key and orphan
                # every ciphertext encrypted under the old one. The created
                # timestamp is numeric by contract (finite healing lives in
                # credential_manager), so accept finite positive numbers and
                # non-empty strings for it. Secret keys are stored as
                # protected-entry dicts (``scheme`` + value/keyring state) by
                # protect_data/_encode_secret; legacy installs/tests may still
                # carry a non-empty plain string. Accept both shapes so a save
                # of a freshly generated/rotated secret is never overwritten
                # with the previous on-disk entry.
                if key == "extension_api_token_created":
                    if isinstance(value, bool):
                        return False
                    if isinstance(value, (int, float)):
                        try:
                            numeric = float(value)
                        except OverflowError:
                            # An int too large for IEEE-754 (e.g. 10**400) is
                            # unusable as a timestamp; treat it like any other
                            # invalid value so the existing anchor is kept.
                            return False
                        return math.isfinite(numeric) and numeric > 0
                    return isinstance(value, str) and bool(value.strip())
                if isinstance(value, str):
                    return bool(value.strip())
                if isinstance(value, dict):
                    raw_scheme = value.get("scheme")
                    if not isinstance(raw_scheme, str) or not raw_scheme.strip():
                        return False
                    scheme = raw_scheme.strip().lower()
                    if scheme == "plaintext":
                        return False
                    if scheme in ("keyring", "ephemeral"):
                        return True
                    raw_value = value.get("value")
                    return isinstance(raw_value, str) and bool(raw_value.strip())
                return False

            missing_protected = preserve_protected and (
                transient_fallback
                or any(
                    k not in data or not _protected_value_usable(k, data.get(k))
                    for k in protected_keys
                )
                or not isinstance(cfg.get("api_credentials"), dict)
            )
            last_read_exc: OSError | None = None
            for attempt in range(3):
                try:
                    with config_store.CONFIG_FILE.open("r", encoding="utf-8") as existing_file:
                        loaded_existing = json.load(existing_file)
                    if not isinstance(loaded_existing, dict):
                        raise TypeError("existing config root must be a JSON object")
                    existing_data = loaded_existing
                    last_read_exc = None
                    break
                except (
                    TypeError,
                    json.JSONDecodeError,
                    UnicodeDecodeError,
                    RecursionError,
                ) as corrupt_exc:
                    # DATA-7: the on-disk config exists but is unparseable (or
                    # has a non-object root). Salvage a sanitized backup and
                    # fail closed instead of silently destroying secrets.
                    corrupt_backup = config_store.CONFIG_FILE.with_suffix(
                        config_store.CONFIG_FILE.suffix + f".corrupt.{uuid.uuid4().hex}.bak"
                    )
                    try:
                        _sanitize_and_backup_corrupt_config(
                            config_store.CONFIG_FILE, corrupt_backup
                        )
                        logger.warning("Corrupted config backed up to %s", corrupt_backup)
                        _rotate_corrupt_backups(config_store.CONFIG_FILE.parent)
                    except (OSError, ValueError) as backup_exc:
                        logger.warning(
                            "Failed to backup corrupted config %s: %s",
                            config_store.CONFIG_FILE,
                            backup_exc,
                        )
                    config_store._CONFIG_CORRUPTED = True
                    raise RuntimeError(
                        "Refusing to save config over corrupted configuration file "
                        f"{config_store.CONFIG_FILE}. Manual recovery required or "
                        "remove corrupted file first."
                    ) from corrupt_exc
                except OSError as read_exc:
                    last_read_exc = read_exc
                    if attempt < 2:
                        time.sleep(0.02 * (attempt + 1))

            if last_read_exc is not None:
                if missing_protected:
                    raise RuntimeError(
                        f"Refusing to overwrite existing configuration file "
                        f"{config_store.CONFIG_FILE} after failing to read protected keys: "
                        f"{last_read_exc}"
                    ) from last_read_exc
                logger.warning(
                    "Could not read existing config before save (all protected keys provided): %s",
                    last_read_exc,
                )

            if isinstance(existing_data, dict):
                try:
                    if transient_fallback:
                        merged_data = copy.deepcopy(existing_data)
                        for k, v in data.items():
                            if k in protected_keys:
                                continue
                            if k == "api_credentials":
                                existing_creds = existing_data.get("api_credentials")
                                if isinstance(v, dict) and v:
                                    merged_creds = (
                                        copy.deepcopy(existing_creds)
                                        if isinstance(existing_creds, dict)
                                        else {}
                                    )
                                    merged_creds.update(copy.deepcopy(v))
                                    merged_data["api_credentials"] = merged_creds
                                continue
                            if v != config_store.DEFAULT_CONFIG.get(k):
                                merged_data[k] = copy.deepcopy(v)
                        data = merged_data
                    else:
                        if preserve_protected:
                            for protected_key in protected_keys:
                                if (
                                    protected_key not in data
                                    or not _protected_value_usable(
                                        protected_key, data.get(protected_key)
                                    )
                                ) and protected_key in existing_data:
                                    data[protected_key] = copy.deepcopy(existing_data[protected_key])
                        # ``DEFAULT_CONFIG`` supplies an empty api_credentials dict,
                        # so a caller that saves only preferences (without loading
                        # first) would otherwise overwrite every stored API key with
                        # {}. Preserve the existing credentials only when the
                        # caller OMITS the key (or supplies a non-mapping value,
                        # which the coercion above would silently turn into {}); an
                        # explicit dict — including {} — is authoritative
                        # (clear_api_credentials relies on that contract).
                        existing_credentials = existing_data.get("api_credentials")
                        if (
                            preserve_protected
                            and not isinstance(cfg.get("api_credentials"), dict)
                            and isinstance(existing_credentials, dict)
                            and existing_credentials
                        ):
                            data["api_credentials"] = copy.deepcopy(existing_credentials)
                except RecursionError as rec_exc:
                    raise ValueError(
                        "Configuration nesting depth exceeds maximum supported limit"
                    ) from rec_exc

        # 既存の設定があれば、秘密情報を除いたバックアップを作成 (.bak)
        if create_backup and isinstance(existing_data, dict):
            backup_tmp = config_store.CONFIG_FILE.with_suffix(
                config_store.CONFIG_FILE.suffix + f".bak.{uuid.uuid4().hex}.tmp"
            )
            try:
                # Back up the configuration that is about to be replaced, not
                # the caller's new value (which is written below). This makes
                # .bak a usable rollback point after an accidental change.
                backup_data = copy.deepcopy(existing_data)
                backup_data["api_credentials"] = {}
                # Strip secret entries from backups to avoid leaking secrets —
                # EXCEPT the master key (DATA-6). mns_master_key is the Fernet
                # trust anchor for every encrypted value (user_stocks.json,
                # flask secret, extension token, ai_portfolios); stripping it
                # made this .bak only a partial rollback point: restoring it
                # regenerated a fresh master key and permanently orphaned all
                # ciphertext — the exact failure config/master_key.py fails
                # closed to prevent. The entry is never raw key material: it
                # is the keyring/DPAPI-protected dict written by
                # crypto_utils._encode_secret, and this .bak is written with
                # the same restricted permissions as config.json itself, so
                # retaining it adds no exposure while keeping restores whole.
                for secret_key in ("flask_secret_key", "extension_api_token"):
                    if secret_key in backup_data:
                        del backup_data[secret_key]
                # Restore guidance for the secrets that ARE stripped
                # (non-secret, additive key that .bak readers ignore).
                backup_data["_restore_note"] = (
                    "Sanitized backup: api_credentials/flask_secret_key/"
                    "extension_api_token were stripped; mns_master_key is "
                    "retained (protected entry, never plaintext) so "
                    "restoring this file as config.json keeps the Fernet "
                    "trust anchor. Re-supply the API credentials and flask "
                    "secret after a restore."
                )
                # H-4: Write backup to a temp file with restricted permissions
                # BEFORE the rename, so the backup file is never exposed with
                # open permissions, even momentarily.

                if config_store._is_windows():
                    with open(backup_tmp, "w", encoding="utf-8") as f:
                        json.dump(backup_data, f, ensure_ascii=False, indent=2, allow_nan=False)
                        f.flush()
                        try:
                            os.fsync(f.fileno())
                        except OSError:
                            pass
                else:
                    # Write with 0o600 umask so the file is never world-readable
                    with restrictive_umask_lock():
                        old_umask = os.umask(0o077)
                        try:
                            fd = os.open(
                                str(backup_tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                            )
                        finally:
                            os.umask(old_umask)
                    with safe_fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(backup_data, f, ensure_ascii=False, indent=2, allow_nan=False)
                        f.flush()
                        try:
                            os.fsync(f.fileno())
                        except OSError:
                            pass
                backup_file = config_store.CONFIG_FILE.with_suffix(
                    config_store.CONFIG_FILE.suffix + ".bak"
                )
                _replace_with_retry(backup_tmp, backup_file)
                if not config_store._is_windows() and backup_file.exists():
                    try:
                        os.chmod(backup_file, 0o600)
                    except Exception as chmod_exc:
                        logger.warning(
                            "Failed to set backup config file permissions: %s", chmod_exc
                        )
            except (OSError, ValueError, RecursionError) as e:
                logger.warning("Failed to create config backup: %s", e)
            finally:
                if backup_tmp.exists():
                    try:
                        backup_tmp.unlink()
                    except OSError:
                        pass

        lock_file = config_store.CONFIG_FILE.with_suffix(
            config_store.CONFIG_FILE.suffix + ".lock"
        )

        written_key: tuple[int, int] | None = None
        # Windowsでのファイルアクセス競合対策（リトライロジック + プラットフォーム別ファイルロック）
        # Unix: fcntl.flock, Windows: msvcrt.locking
        max_retries = 5
        for attempt in range(max_retries):
            # Generate a fresh temp path per attempt and clean it up in a per-attempt
            # finally block so a transient PermissionError on os.replace() never leaves
            # the temp file behind to collide with O_CREAT | O_EXCL on retry.
            tmp_file = config_store.CONFIG_FILE.with_suffix(
                config_store.CONFIG_FILE.suffix + f".{uuid.uuid4().hex}.tmp"
            )
            try:
                # --- プラットフォーム別ファイルロック & アトミック置換 ---
                # 置換処理（os.replace）までをファイルロック保持のスコープ内でアトミックに実施
                try:
                    written_key = _write_and_replace_with_lock(
                        data,
                        tmp_file,
                        config_store.CONFIG_FILE,
                        lock_file,
                        sleep_fn=_sleep_releasing_config_lock,
                    )
                except RecursionError as rec_exc:
                    raise ValueError(
                        "Configuration nesting depth exceeds maximum supported limit"
                    ) from rec_exc
                except PermissionError as perm_exc:
                    logger.warning(
                        "PermissionError during config save/replace (attempt %d/%d): %s. Retrying...",
                        attempt + 1,
                        max_retries,
                        perm_exc,
                    )
                    if attempt < max_retries - 1:
                        _sleep_releasing_config_lock(0.1 * (attempt + 1))
                        continue
                    raise
                break  # 成功
            except (OSError, TypeError, RuntimeError) as exc:
                if isinstance(exc, (RuntimeError, TypeError)):
                    # Fail-fast contract: RuntimeError means the update lock
                    # could not be acquired; TypeError means the payload is
                    # deterministically non-JSON-serializable.
                    raise
                logger.warning(
                    "Error during config save (attempt %d/%d): %s. Retrying...",
                    attempt + 1,
                    max_retries,
                    exc,
                )
                if attempt < max_retries - 1:
                    _sleep_releasing_config_lock(0.1 * (attempt + 1))
                    continue
                logger.exception(
                    "Failed to save config to %s after %d attempts",
                    config_store.CONFIG_FILE,
                    max_retries,
                )
                raise
            finally:
                if tmp_file.exists():
                    try:
                        tmp_file.unlink()
                    except OSError as unlink_exc:
                        logger.debug("Failed to remove temp config file: %s", unlink_exc)

        # Set restrictive file permissions for security on non-Windows systems
        if not config_store._is_windows() and config_store.CONFIG_FILE.exists():
            try:
                os.chmod(config_store.CONFIG_FILE, 0o600)
            except Exception as exc:
                logger.warning("Failed to set config file permissions: %s", exc)
        config_store._CONFIG_CORRUPTED = False
        config_store._CONFIG_TRANSIENT_READ_FAILED = False
        _reset_corruption_check_cache()
        # Re-invalidate after replace completes: retry sleeps release
        # _CONFIG_LOCK, allowing a concurrent load_config() to repopulate
        # _CONFIG_CACHE with pre-replace content that can share the same
        # (st_mtime_ns, st_size) key on coarse filesystem clocks.
        config_store._CONFIG_CACHE["data"] = None
        config_store._CONFIG_CACHE["key"] = None
        # M16: surface the stat of the exact file this process wrote (captured
        # inside the write lock) so callers that cache the saved payload key
        # it to their own write instead of a later path stat.
        return written_key
