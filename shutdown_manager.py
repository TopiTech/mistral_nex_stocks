"""
shutdown_manager.py - Shutdown token generation, validation, and rotation.

Extracted from app_state.py to reduce module complexity.
"""

import json
import logging
import os
import platform
import threading
import time
import uuid

from utils.threading import restrictive_umask_lock, safe_fdopen


def _write_atomic_restricted(path, content: str) -> None:
    """Write *content* to *path* atomically with 0o600 / umask 0o077.

    Uses os.open(O_EXCL, 0o600) + umask 0o077 + fsync + chmod 0o600 (POSIX)
    so the transient *.tmp never appears with default perms. Windows relies on
    same-user ACL (personal-host model).
    """
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    old_umask = None
    try:
        with restrictive_umask_lock():
            try:
                old_umask = os.umask(0o077)
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            finally:
                if old_umask is not None:
                    os.umask(old_umask)
        with safe_fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        if platform.system().lower() != "windows":
            try:
                tmp.chmod(0o600)
            except OSError:
                pass
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if platform.system().lower() == "windows" and attempt < 3:
                    time.sleep(0.015 * (attempt + 1))
                    continue
                raise
        if platform.system().lower() != "windows":
            try:
                path.chmod(0o600)
            except OSError:
                pass
        o_dir = getattr(os, "O_DIRECTORY", None)
        if o_dir is not None:
            try:
                dir_fd = os.open(str(path.parent), o_dir)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class ShutdownTokenManager:
    """Manages shutdown token generation, validation, and rotation."""

    def __init__(self, logger=None):
        self.logger = logger or logging.getLogger("backend")
        # R1: Persist the encrypted shutdown token + used-marker inside the
        # per-user runtime data directory instead of the project root, so the
        # Fernet envelope never lands in the source tree / distribution tarball
        # / accidental git commit. Legacy files at BASE_DIR are still read for
        # backward compatibility (one-time migration on first access).
        from config_store import APP_DATA_DIR, BASE_DIR

        self.runtime_state_dir = APP_DATA_DIR
        self.token_file = APP_DATA_DIR / ".mns_shutdown_token"
        self.used_marker = APP_DATA_DIR / ".mns_shutdown_token.used"
        self._legacy_token_file = BASE_DIR / ".mns_shutdown_token"
        self._legacy_used_marker = BASE_DIR / ".mns_shutdown_token.used"
        self.shutdown_token: str | None = None
        self.shutdown_token_used = False
        self._ephemeral_fallback_active = False
        self._lock = threading.Lock()

    def _ensure_runtime_state_dir(self) -> None:
        """Create the token directory and keep it owner-only on POSIX.

        The manager can be constructed before ``config_store._ensure_runtime_dir``
        runs during bootstrap, and ``mkdir(mode=...)`` does not tighten an
        existing directory.  The token file itself is 0o600, but a
        world-traversable parent still exposes its name and metadata.
        """
        self.runtime_state_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.runtime_state_dir, 0o700)
            except OSError as exc:
                self.logger.warning(
                    "Could not restrict shutdown token directory %s to 0o700: %s",
                    self.runtime_state_dir,
                    exc,
                )
        # N21-02: crash-killed atomic writes leak their uuid tmp files
        # (``.{name}.{uuid}.tmp``); in-process error paths unlink via the
        # finally clause, so only a hard kill can leak one. Best-effort
        # sweep mirrors the config/user_stocks/disk-cache sweepers.
        from config.atomic_write import _sweep_stale_tmp_files

        _sweep_stale_tmp_files(self.runtime_state_dir, ".*.tmp")

    def get_or_create_shutdown_token(self) -> str:
        with self._lock:
            if (
                self.shutdown_token
                and not self.shutdown_token_used
                and (self._ephemeral_fallback_active or not self.used_marker.exists())
            ):
                return self.shutdown_token

            # R1: One-time migration of a legacy project-root token into the
            # runtime data directory. Only attempt migration when the runtime
            # copy does not yet exist (otherwise the migrated copy would
            # clobber a fresher in-use token). The legacy used-marker is moved
            # across only when no runtime marker is present.
            try:
                self._migrate_legacy_token_file()
            except OSError as exc:
                self.logger.debug("Legacy shutdown token migration skipped: %s", exc)

            # Evaluate consumption AFTER migration: a used-marker moved in by
            # _migrate_legacy_token_file (or still present in legacy location
            # if migration failed) proves the token was already consumed, so it
            # must be regenerated instead of silently resurrected.
            was_used = self.used_marker.exists() or self._legacy_used_marker.exists()

            try:
                if not was_used and self.token_file.exists():
                    from crypto_utils import enforce_secure_permissions, unprotect_data

                    enforce_secure_permissions(self.token_file)
                    raw = self.token_file.read_text(encoding="utf-8").strip()
                    if raw:
                        try:
                            entry = json.loads(raw)
                            token = unprotect_data(entry, "shutdown_token")
                        except (json.JSONDecodeError, TypeError, ValueError, RuntimeError):
                            self.logger.warning(
                                "Ignoring legacy plaintext shutdown token file; regenerating secure token."
                            )
                            token = ""  # nosec B105
                        if token:
                            self.shutdown_token = token
                            self.shutdown_token_used = False
                            self._ephemeral_fallback_active = False
                            return self.shutdown_token
            except (OSError, UnicodeDecodeError):
                pass

            import secrets

            from crypto_utils import protect_data

            token = secrets.token_urlsafe(32)
            persisted_ok = False
            try:
                self._ensure_runtime_state_dir()
                protected = protect_data(token, "shutdown_token")
                # R6: Atomic 0o600 creation - avoid window with default perms.
                _write_atomic_restricted(self.token_file, json.dumps(protected, allow_nan=False))
                self.logger.info("Session shutdown token generated and secured.")
                persisted_ok = True
                # M30: the replacement token is now durable — only now may the
                # used-marker be cleared. On write failure the marker survives
                # and keeps blocking the previously consumed token.
                if was_used:
                    try:
                        self.used_marker.unlink(missing_ok=True)
                        self._legacy_used_marker.unlink(missing_ok=True)
                    except OSError:
                        persisted_ok = False
                        self.logger.warning(
                            "Failed to clear used shutdown-token marker after rotation; "
                            "the previously consumed token stays blocked."
                        )
            except Exception as exc:
                self.logger.error("Failed to write shutdown token file: %s", exc)
            self.shutdown_token = token
            self.shutdown_token_used = False
            self._ephemeral_fallback_active = not persisted_ok
            return self.shutdown_token

    def _migrate_single_legacy_file(self, legacy_path, target_path) -> None:
        if target_path.exists() or not legacy_path.exists():
            return
        self._ensure_runtime_state_dir()
        try:
            legacy_path.replace(target_path)
            return
        except OSError:
            pass
        content = legacy_path.read_text(encoding="utf-8")
        _write_atomic_restricted(target_path, content)
        legacy_path.unlink(missing_ok=True)

    def _migrate_legacy_token_file(self) -> None:
        """Move a legacy project-root token into the runtime state directory.

        Called from ``get_or_create_shutdown_token``; safe to call repeatedly
        because it is a no-op once the runtime files exist. Both the encrypted
        token and the used-marker are migrated so a previously-consumed token
        is not silently re-validated.
        """
        # Migrate the used-marker BEFORE the token file so a partial failure
        # cannot leave the migrated token active without its consumed marker.
        try:
            self._migrate_single_legacy_file(self._legacy_used_marker, self.used_marker)
        except (OSError, UnicodeDecodeError) as exc:
            self.logger.warning("Failed to migrate legacy shutdown used-marker: %s", exc)
        try:
            self._migrate_single_legacy_file(self._legacy_token_file, self.token_file)
        except (OSError, UnicodeDecodeError) as exc:
            self.logger.warning("Failed to migrate legacy shutdown token file: %s", exc)

    def consume_shutdown_token(self, token: str) -> bool:
        """Validate and mark the shutdown token as used (consume).

        For two-phase usage (validate then commit), use
        ``validate_shutdown_token`` followed by ``commit_shutdown_token``.
        """
        with self._lock:
            if not self.shutdown_token:
                self.logger.warning("No shutdown token configured")
                return False
            if self.shutdown_token_used:
                self.logger.warning("Shutdown token already used")
                return False
            if not token or not isinstance(token, str):
                return False
            # A-1 (cross-cutting twin of DATA-3): secrets.compare_digest()
            # raises TypeError for str inputs containing non-ASCII characters;
            # the caller-supplied token is attacker-controlled, so reject it
            # here instead of letting the endpoint crash with an unhandled
            # 500. The stored token is secrets.token_urlsafe() (ASCII), and
            # the compare below stays constant-time for ASCII inputs.
            if not token.isascii():
                return False

            import secrets

            if not secrets.compare_digest(self.shutdown_token, token):
                return False

            if not self._persist_used_marker():
                self.logger.error("Failed to persist shutdown token consumption")
                return False
            self.shutdown_token_used = True
            self._ephemeral_fallback_active = False
            return True

    def _persist_used_marker(self) -> bool:
        """Persist consumption before allowing the caller to continue.

        The marker is written with an atomic replace so a process crash after
        token validation cannot make the old token valid again on restart.
        Uses restricted-permission temp files (0o600 / umask 0o077) so the
        transient *.tmp never appears with default perms.
        The caller must hold ``_lock``.
        """
        try:
            self._ensure_runtime_state_dir()
            _write_atomic_restricted(self.used_marker, str(time.time()))
            return True
        except OSError as exc:
            self.logger.error("Failed to persist used shutdown token marker: %s", exc)
            return False

    def validate_shutdown_token(self, token: str) -> bool:
        """Validate a shutdown token WITHOUT consuming it.

        Use this for pre-validation before an operation that may fail.
        Follow up with ``commit_shutdown_token`` after the operation succeeds.
        """
        with self._lock:
            if not self.shutdown_token or self.shutdown_token_used:
                return False
            if not token or not isinstance(token, str):
                return False
            # A-1 (DATA-3 twin): non-ASCII caller tokens must be rejected
            # (fail-closed False) before compare_digest's ASCII-only str
            # contract can raise TypeError → HTTP 500.
            if not token.isascii():
                return False
            import secrets

            return secrets.compare_digest(self.shutdown_token, token)

    def commit_shutdown_token(self) -> bool:
        """Mark the shutdown token as consumed after a validated operation succeeds.

        The token is single-use: a second commit (including one racing another
        caller that already validated the same token) must fail closed instead
        of reporting success and rewriting the marker.
        """
        with self._lock:
            if not self.shutdown_token:
                self.logger.warning("No shutdown token configured")
                return False
            if self.shutdown_token_used:
                self.logger.warning("Shutdown token already used")
                return False
            if not self._persist_used_marker():
                self.logger.error("Failed to persist shutdown token consumption")
                return False
            self.shutdown_token_used = True
            self._ephemeral_fallback_active = False
            return True

    def rotate_shutdown_token(self):
        import secrets

        from crypto_utils import protect_data

        with self._lock:
            new_token = secrets.token_urlsafe(32)
            # R1: Ensure the runtime state directory exists before writing so a
            # fresh install on Windows (no `%LOCALAPPDATA%/MistralNeXStocks`
            # yet) does not fail with FileNotFoundError on the first rotate.
            try:
                self._ensure_runtime_state_dir()
            except OSError as exc:
                self.logger.error("Cannot create runtime state dir for rotation: %s", exc)
                raise RuntimeError(
                    "Cannot create runtime state dir for shutdown token rotation"
                ) from exc
            try:
                old_token_text = (
                    self.token_file.read_text(encoding="utf-8") if self.token_file.exists() else None
                )
                old_marker_text = (
                    self.used_marker.read_text(encoding="utf-8")
                    if self.used_marker.exists()
                    else None
                )
            except (OSError, UnicodeDecodeError) as exc:
                self.logger.error("Failed to read current shutdown token state: %s", exc)
                raise RuntimeError("Failed to read current shutdown token state") from exc
            try:
                protected = protect_data(new_token, "shutdown_token")
                _write_atomic_restricted(self.token_file, json.dumps(protected, allow_nan=False))
                marker_unlink_failed = False
                for attempt in range(3):
                    try:
                        self.used_marker.unlink(missing_ok=True)
                        marker_unlink_failed = False
                        break
                    except PermissionError as unlink_exc:
                        marker_unlink_failed = True
                        if attempt < 2:
                            time.sleep(0.05 * (attempt + 1))
                        else:
                            self.logger.warning(
                                "Failed to remove shutdown used marker after rotation (%s); "
                                "keeping rotated token active in memory.",
                                unlink_exc,
                            )
                    except OSError as unlink_exc:
                        marker_unlink_failed = True
                        self.logger.warning(
                            "Failed to remove shutdown used marker after rotation (%s); "
                            "keeping rotated token active in memory.",
                            unlink_exc,
                        )
                        break
                try:
                    self._legacy_used_marker.unlink(missing_ok=True)
                except OSError:
                    pass
                self.shutdown_token = new_token
                self.shutdown_token_used = False
                self._ephemeral_fallback_active = marker_unlink_failed
                self.logger.info("New shutdown token generated after consumption.")
            except Exception as exc:
                self.logger.error("Failed to write new shutdown token: %s", exc)
                try:
                    if old_token_text is None:
                        self.token_file.unlink(missing_ok=True)
                    else:
                        _write_atomic_restricted(self.token_file, old_token_text)
                    if old_marker_text is None:
                        self.used_marker.unlink(missing_ok=True)
                    else:
                        _write_atomic_restricted(self.used_marker, old_marker_text)
                except OSError as restore_exc:
                    self.logger.error("Failed to restore shutdown token state: %s", restore_exc)
                raise RuntimeError("Failed to persist rotated shutdown token") from exc
