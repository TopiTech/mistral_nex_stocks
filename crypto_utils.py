"""
暗号化ユーティリティモジュール
config_utils.py から抽出した DPAPI/Fernet 暗号化関連の関数群
"""
# pylint: disable=missing-function-docstring,too-many-branches

import base64
import ctypes
import logging
import os
import platform
import threading
from typing import Any

logger = logging.getLogger(__name__)

if platform.system().lower() == "windows":
    from ctypes import wintypes
else:
    # Stub for non-Windows platforms
    class wintypes:  # type: ignore
        DWORD = ctypes.c_ulong


try:
    from cryptography.fernet import Fernet, InvalidToken

    CRYPTOGRAPHY_AVAILABLE = True
except ImportError:
    Fernet = None  # type: ignore
    InvalidToken = Exception  # type: ignore
    CRYPTOGRAPHY_AVAILABLE = False

try:
    import keyring
    from keyring.errors import KeyringError

    KEYRING_AVAILABLE = True
except ImportError:
    keyring = None  # type: ignore

    class KeyringError(Exception):  # type: ignore
        pass

    KEYRING_AVAILABLE = False

KEYRING_SERVICE_NAME = os.environ.get("MNS_KEYRING_SERVICE", "mistral_nex_stocks")


# In-memory ephemeral storage fallback for headless/Docker environments where secure storage is missing.
# Credentials are encrypted at rest within the process using a key that lives only in memory
# (generated per-process, never persisted), so a memory dump alone cannot reveal plaintext secrets.
_EPHEMERAL_CREDENTIALS: dict[str, str] = {}
_EPHEMERAL_LOCK = threading.RLock()
_EPHEMERAL_KEY: str | None = None


def _is_windows():
    return platform.system().lower() == "windows"


def _get_ephemeral_key() -> str:
    """Return a process-lifetime Fernet key used to encrypt ephemeral credentials.

    The key is generated once per process and never written to disk. On process
    exit the key is lost, so any stored ephemeral credentials become unrecoverable
    (matching the existing "session-only" contract). Encrypting with this key
    ensures that a memory dump of _EPHEMERAL_CREDENTIALS alone cannot reveal
    plaintext secrets.
    """
    global _EPHEMERAL_KEY
    with _EPHEMERAL_LOCK:
        if _EPHEMERAL_KEY is None:
            if Fernet is None:
                raise RuntimeError("Cryptography is not available")
            _EPHEMERAL_KEY = Fernet.generate_key().decode("ascii")
        return _EPHEMERAL_KEY


class DataBlob(ctypes.Structure):  # pragma: no cover
    """DPAPI用のデータ構造体"""

    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob_from_bytes(data: bytes):  # pragma: no cover
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    return blob, buffer


def _dpapi_protect(data: bytes) -> bytes:  # pragma: no cover
    if not _is_windows():
        raise RuntimeError("DPAPI is only available on Windows")

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]

    # Define function signatures to prevent 64-bit pointer truncation
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DataBlob),  # pDataIn
        ctypes.c_wchar_p,  # ppszDataDescr (LPCWSTR)
        ctypes.POINTER(DataBlob),  # pOptionalEntropy
        ctypes.c_void_p,  # pvReserved
        ctypes.c_void_p,  # pPromptStruct
        wintypes.DWORD,  # dwFlags
        ctypes.POINTER(DataBlob),  # pDataOut
    ]
    _crypt32.CryptProtectData.restype = ctypes.c_int  # BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, in_buffer = _blob_from_bytes(data)
    out_blob = DataBlob()
    flags = 0x01  # CRYPTPROTECT_UI_FORBIDDEN

    try:
        if not _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            flags,
            ctypes.byref(out_blob),
        ):
            err = ctypes.get_last_error()  # type: ignore[attr-defined,unused-ignore]
            raise ctypes.WinError(err)  # type: ignore[attr-defined,unused-ignore]

        protected = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return protected
    except OSError as dpapi_exc:
        logger.error("DPAPI protection failed with OSError: %s.", dpapi_exc)
        raise
    finally:
        try:
            if out_blob.pbData and bool(out_blob.pbData):
                _kernel32.LocalFree(out_blob.pbData)
        except (AttributeError, TypeError) as free_err:
            logger.debug("DPAPI LocalFree ignored error: %s", free_err)
        try:
            ctypes.memset(in_buffer, 0, len(data))
        except Exception as clr_err:
            logger.debug("DPAPI memset ignored error: %s", clr_err)
        del in_buffer


def _dpapi_unprotect(data: bytes) -> bytes | None:  # pragma: no cover
    if not _is_windows():
        raise RuntimeError("DPAPI is only available on Windows")

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]

    # Define function signatures to prevent 64-bit pointer truncation
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DataBlob),  # pDataIn
        ctypes.c_void_p,  # ppszDataDescr
        ctypes.POINTER(DataBlob),  # pOptionalEntropy
        ctypes.c_void_p,  # pvReserved
        ctypes.c_void_p,  # pPromptStruct
        wintypes.DWORD,  # dwFlags
        ctypes.POINTER(DataBlob),  # pDataOut
    ]
    _crypt32.CryptUnprotectData.restype = ctypes.c_int  # BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, in_buffer = _blob_from_bytes(data)
    out_blob = DataBlob()

    _CRYPTPROTECT_UI_FORBIDDEN = 0x01
    try:
        if not _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        ):
            err = ctypes.get_last_error()  # type: ignore[attr-defined,unused-ignore]
            raise ctypes.WinError(err)  # type: ignore[attr-defined,unused-ignore]

        plain = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    except OSError:
        # CryptUnprotectData が失敗した場合（データ破損や別ユーザーでの暗号化など）
        logger.debug("DPAPI unprotect failed; data may be corrupted or encrypted by another user")
        return None  # None で「復号失敗」を「空データ」と区別する
    finally:
        # CryptUnprotectData が失敗した場合でも out_blob.pbData と in_buffer を確実に解放する
        try:
            if out_blob.pbData and bool(out_blob.pbData):
                if out_blob.cbData > 0:
                    ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                _kernel32.LocalFree(out_blob.pbData)
        except (AttributeError, TypeError) as free_err:
            logger.debug("DPAPI LocalFree ignored error: %s", free_err)
        try:
            ctypes.memset(in_buffer, 0, len(data))
        except Exception as clr_err:
            logger.debug("DPAPI memset ignored error: %s", clr_err)
        del in_buffer
    return plain


def _encode_secret(value: str, key_name: str = "default"):
    """API秘密情報を安全にエンコードする。

    Args:
        value: エンコードする秘密情報
        key_name: キーの識別子
    """
    text = (value or "").strip()
    if not text:
        return ""

    raw = text.encode("utf-8")

    keyring_error = None
    if KEYRING_AVAILABLE and keyring is not None:
        try:
            # key_nameを使用して各APIキーを個別に管理
            keyring.set_password(KEYRING_SERVICE_NAME, key_name, text)
            result = {"scheme": "keyring", "value": ""}
            if _is_windows():
                try:
                    protected = _dpapi_protect(raw)
                    result["dpapi_fallback"] = base64.b64encode(protected).decode("ascii")
                except (OSError, RuntimeError) as exc:
                    logger.debug("DPAPI fallback encoding skipped for '%s': %s", key_name, exc)
            return result
        except (KeyringError, Exception) as exc:
            keyring_error = exc
            # Log only the exception type, never the message: keyring backends
            # may include the secret value in an exception message (see the
            # matching policy in credential_manager._restore_after_failed_delete).
            logger.warning(
                "Keyring protection failed, falling back to DPAPI if available: %s",
                type(exc).__name__,
            )

    dpapi_error = None
    if _is_windows():
        try:
            protected = _dpapi_protect(raw)
            return {
                "scheme": "dpapi",
                "value": base64.b64encode(protected).decode("ascii"),
            }
        except (OSError, RuntimeError) as exc:
            dpapi_error = exc
            logger.exception("DPAPI protection failed; unable to securely store secret")

    # プレーンテキストへのフォールバックはセキュリティリスクのため完全に削除しましたが、
    # ヘッドレス/Docker環境での起動不能を防ぐため、MNS_EPHEMERAL_FALLBACK=1が指定されている場合は一時的インメモリ保存（ephemeral）にフォールバックします。
    if os.environ.get("MNS_EPHEMERAL_FALLBACK", "").strip().lower() in ("1", "true", "yes", "on"):
        logger.warning(
            "セキュアストレージ (keyring/DPAPI) が利用できません。対象: '%s'。 "
            "MNS_EPHEMERAL_FALLBACK=1 が指定されているため、プロセスメモリ内で暗号化して保持します。 "
            "アプリケーションを再起動すると、保存された認証情報は失われます。",
            key_name,
        )
        with _EPHEMERAL_LOCK:
            if Fernet is None:
                raise RuntimeError("Cryptography is not available")
            ephemeral_key = _get_ephemeral_key()
            f = Fernet(ephemeral_key.encode("ascii"))
            encrypted = f.encrypt(text.encode("utf-8"))
            _EPHEMERAL_CREDENTIALS[key_name] = encrypted.decode("ascii")
        return {"scheme": "ephemeral", "value": ""}

    error_msg = f"セキュアストレージ (keyring/DPAPI) が利用できません。対象: {key_name}。"
    if keyring_error:
        error_msg += f" KeyringError: {type(keyring_error).__name__}."
    if dpapi_error:
        error_msg += f" DPAPIError: {type(dpapi_error).__name__}."

    logger.error(
        "No secure storage (keyring/DPAPI) available for '%s'. "
        "Plaintext fallback is no longer supported for security reasons. "
        "On Windows, ensure Credential Manager is functional. "
        "On Linux, ensure dbus/gnome-keyring is installed. "
        "To allow in-memory ephemeral fallback in headless/Docker environments, set MNS_EPHEMERAL_FALLBACK=1.",
        key_name,
    )
    raise RuntimeError(
        error_msg
        + " Windowsの場合はコントロールパネルの「資格情報マネージャー」が動作しているか確認してください。 "
        "平文での保存機能はセキュリティ強化のため削除されました。 "
        "一時的インメモリ保存を有効にするには環境変数 MNS_EPHEMERAL_FALLBACK=1 を指定してください。"
    )


_KEY_INSPECTION_FAILED = object()
_EPHEMERAL_KEY_MISSING = object()


def _is_password_delete_error(exc: Exception) -> bool:
    """Return True if *exc* is ``keyring.errors.PasswordDeleteError``."""
    try:
        from keyring.errors import PasswordDeleteError
    except ImportError:
        return False
    return isinstance(exc, PasswordDeleteError)


def snapshot_secret_storage(
    key_names: Any,
    *,
    keyring_available: bool | None = None,
    keyring_module: Any = None,
    service_name: str | None = None,
    log: logging.Logger | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Capture current keyring and ephemeral state for *key_names* before mutation."""
    names = list(key_names)
    kr_avail = (
        (KEYRING_AVAILABLE and keyring is not None)
        if keyring_available is None
        else keyring_available
    )
    kr = keyring if keyring_module is None else keyring_module
    svc = KEYRING_SERVICE_NAME if service_name is None else service_name
    active_logger = log or logger

    previous_keyring_values: dict[str, Any] = {}
    if kr_avail and kr is not None:
        for key_name in names:
            try:
                previous_keyring_values[key_name] = kr.get_password(svc, key_name)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                # Log only the exception type: keyring backends may include
                # the secret value in exception messages.
                active_logger.debug(
                    "Failed inspecting existing keyring state for %s: %s",
                    key_name,
                    type(exc).__name__,
                )
                previous_keyring_values[key_name] = _KEY_INSPECTION_FAILED

    with _EPHEMERAL_LOCK:
        previous_ephemeral_values: dict[str, Any] = {
            key_name: _EPHEMERAL_CREDENTIALS.get(key_name, _EPHEMERAL_KEY_MISSING)
            for key_name in names
        }
    return previous_keyring_values, previous_ephemeral_values


def restore_secret_storage(
    previous_keyring_values: dict[str, Any],
    previous_ephemeral_values: dict[str, Any],
    *,
    keyring_available: bool | None = None,
    keyring_module: Any = None,
    service_name: str | None = None,
    log: logging.Logger | None = None,
) -> None:
    """Restore keyring and ephemeral state for previously snapshotted keys.

    Deliberately logs only the exception type name, never exception text: keyring
    backends may include the secret value in exception messages.
    """
    kr_avail = (
        (KEYRING_AVAILABLE and keyring is not None)
        if keyring_available is None
        else keyring_available
    )
    kr = keyring if keyring_module is None else keyring_module
    svc = KEYRING_SERVICE_NAME if service_name is None else service_name
    active_logger = log or logger

    if kr_avail and kr is not None:
        for key_name, previous in previous_keyring_values.items():
            try:
                if previous is _KEY_INSPECTION_FAILED:
                    continue
                if previous is None:
                    try:
                        kr.delete_password(svc, key_name)
                    except Exception as exc:  # pylint: disable=broad-exception-caught
                        if not _is_password_delete_error(exc):
                            raise
                else:
                    kr.set_password(svc, key_name, previous)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                active_logger.error(
                    "Failed to roll back credential %s: %s", key_name, type(exc).__name__
                )
    with _EPHEMERAL_LOCK:
        for key_name, previous in previous_ephemeral_values.items():
            if previous is _EPHEMERAL_KEY_MISSING:
                _EPHEMERAL_CREDENTIALS.pop(key_name, None)
            else:
                _EPHEMERAL_CREDENTIALS[key_name] = previous


def _decode_secret(entry, key_name: str = "default") -> str:
    """エンコードされたAPI秘密情報をデコードする。

    Args:
        entry: デコードするエントリ
        key_name: キーの識別子
    """
    if not entry:
        return ""

    # 平文エントリはセキュリティ上一切受け付けない（オプトイン廃止）。
    if isinstance(entry, str):
        logger.warning(
            "Ignoring legacy plaintext secret entry for '%s'; re-save the credential to migrate it to secure storage.",
            key_name,
        )
        return ""
    if not isinstance(entry, dict):
        return ""

    scheme = str(entry.get("scheme") or "").strip().lower()

    if scheme == "ephemeral":
        with _EPHEMERAL_LOCK:
            encrypted_value = _EPHEMERAL_CREDENTIALS.get(key_name, "")
            ephemeral_key = _EPHEMERAL_KEY
        if not encrypted_value:
            logger.warning(
                "Ephemeral credential '%s' missing after restart (in-memory only, restart lost it). Re-enter the credential.",
                key_name,
            )
            return ""
        if not ephemeral_key or Fernet is None:
            return ""
        try:
            f = Fernet(ephemeral_key.encode("ascii"))
            ephemeral_decrypted = f.decrypt(encrypted_value.encode("ascii"))
            return ephemeral_decrypted.decode("utf-8").strip()
        except (InvalidToken, ValueError, TypeError) as exc:
            logger.warning("Ephemeral credential decryption failed for '%s': %s", key_name, exc)
            return ""

    # keyring使用時はkeyringから直接取得
    if scheme == "keyring":
        if KEYRING_AVAILABLE and keyring is not None:
            try:
                # key_nameを使用して各APIキーを個別に取得
                password = keyring.get_password(KEYRING_SERVICE_NAME, key_name)
                if password and password.strip():
                    return password.strip()
            except (KeyringError, Exception) as exc:
                # Keyring backends may include the stored secret in their
                # exception text.  Keep the diagnostic useful without logging
                # backend-controlled details.
                logger.warning(
                    "Keyring decryption failed for '%s': %s",
                    key_name,
                    type(exc).__name__,
                )

        # KeyringがNone/空を返した場合またはKeyringError時、Windowsであればdpapi_fallbackを試行
        dpapi_fallback = str(entry.get("dpapi_fallback") or "").strip()
        if dpapi_fallback and _is_windows():
            try:
                payload = base64.b64decode(dpapi_fallback.encode("ascii"))
                dpapi_decrypted = _dpapi_unprotect(payload)
                if dpapi_decrypted:
                    val = dpapi_decrypted.decode("utf-8").strip()
                    if val:
                        if KEYRING_AVAILABLE and keyring is not None:
                            try:
                                keyring.set_password(KEYRING_SERVICE_NAME, key_name, val)
                            except Exception as exc:
                                logger.debug(
                                    "Failed to sync DPAPI fallback credential to keyring for '%s': %s",
                                    key_name,
                                    type(exc).__name__,
                                )
                        return val
            except (ValueError, TypeError, OSError, RuntimeError) as exc:
                logger.warning("DPAPI fallback decryption failed for '%s': %s", key_name, exc)

        return ""

    encoded = str(entry.get("value") or "").strip()
    if not encoded:
        return ""

    if scheme == "plaintext":
        # 平文エントリは一切利用しない（オプトイン廃止）。
        logger.warning(
            "Plaintext secret entry for '%s' is no longer supported for security reasons.",
            key_name,
        )
        return ""

    try:
        payload = base64.b64decode(encoded.encode("ascii"))
    except (ValueError, TypeError):
        return ""

    if scheme == "dpapi":
        if not _is_windows():
            logger.warning(
                "DPAPI encrypted secret for '%s' cannot be decrypted on non-Windows platform.",
                key_name,
            )
            return ""
        try:
            dpapi_decrypted = _dpapi_unprotect(payload)
            if dpapi_decrypted is None:
                return ""
            payload = dpapi_decrypted
        except (OSError, RuntimeError):
            return ""
        try:
            return payload.decode("utf-8").strip()
        except (UnicodeDecodeError, AttributeError):
            return ""

    logger.warning("Unrecognized or unsupported secret scheme '%s' for '%s'", scheme, key_name)
    return ""


# Public aliases for internal encode/decode functions.
# credential_manager.py and config_store.py use these; the underscore-prefixed
# names are kept for backward compatibility but new code should use the public
# versions.
encode_secret = _encode_secret
decode_secret = _decode_secret


def get_or_create_master_key(config_store_module=None) -> str:
    """Get or create the master key for Fernet symmetric encryption.

    DEPRECATED: Use config_store.get_or_create_master_key() instead.
    This wrapper is kept for backward compatibility and will be removed.

    Args:
        config_store_module: The config_store module, or a callable that returns it.
                             If None, imports config_store at call time.
    """
    from typing import Any

    cs: Any
    if config_store_module is not None:
        if callable(config_store_module):
            cs = config_store_module()
        else:
            cs = config_store_module  # module or similar object
    else:
        import config_store as _cs  # type: ignore[import-not-found]

        cs = _cs
    return cs.get_or_create_master_key()


def enforce_secure_permissions(file_path):
    """Enforce owner-only read/write permissions (0o600) on non-Windows platforms."""
    if _is_windows():
        return
    from pathlib import Path

    p = Path(file_path)
    try:
        if p.is_symlink():
            logger.warning("Refusing to chmod symlink %s", file_path)
            return
        if p.exists():
            p.chmod(0o600)
    except Exception as exc:
        logger.warning("Failed to enforce 0o600 on %s: %s", file_path, exc)


def _resolve_implicit_master_key(caller_name: str) -> str:
    """Resolve the master key when ``master_key=None`` outside ``config_update_lock``.

    Calling ``get_or_create_master_key()`` takes ``_MASTER_KEY_LOCK`` which
    nests ``config_update_lock``; calling it while ``config_update_lock`` is
    already held inverts lock order and risks an AB-BA deadlock.
    """
    import config_store as _cs  # type: ignore[import-not-found]

    lock_state = getattr(_cs, "_UPDATE_LOCK_STATE", None)
    depth = getattr(lock_state, "depth", 0)
    if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0:
        raise RuntimeError(
            f"{caller_name}() requires master_key while config_update_lock is held: "
            "resolve the master key outside the lock (lock-order AB-BA)."
        )
    return _cs.get_or_create_master_key()


def protect_data(text: str, key_name: str = "general_data", master_key: str | None = None) -> dict:
    """データを Fernet 対称暗号化で安全に保護（暗号化）する

    Args:
        text: 保護するプレーンテキスト
        key_name: キーの識別子（ログ用）
        master_key: Fernet マスターキー。None の場合は自動取得を試みる。
    """
    val = (text or "").strip()
    if not val:
        return {"scheme": "fernet", "value": ""}

    if master_key is None:
        # R17-17: implicitly taking config_update_lock here inverts the
        # documented _MASTER_KEY_LOCK -> config_update_lock order when the
        # caller already holds config_update_lock. Refuse the implicit path
        # and require the caller to resolve the key outside the lock.
        master_key = _resolve_implicit_master_key("protect_data")

    if not isinstance(master_key, str) or not master_key:
        raise RuntimeError(f"Failed to protect data for {key_name}: invalid master_key")

    if Fernet is None:
        raise RuntimeError("Cryptography is not available")

    try:
        f = Fernet(master_key.encode("ascii"))
        encrypted = f.encrypt(val.encode("utf-8"))
        return {"scheme": "fernet", "value": encrypted.decode("ascii")}
    except (InvalidToken, ValueError, TypeError) as exc:
        from utils.env_helpers import _is_production_env

        # Fail closed for bulk/shared stores, oversized payloads (Windows keyring
        # 2,560-byte cap), or production mode; only allow legacy _encode_secret
        # fallback for small, specifically named dev secrets.
        is_bulk_or_shared = key_name in ("user_stocks", "ai_portfolios", "general_data")
        if is_bulk_or_shared or len(val.encode("utf-8")) > 1024 or _is_production_env():
            logger.error("Failed to protect data using Fernet for %s: %s", key_name, exc)
            raise RuntimeError(f"Failed to protect data for {key_name}: {exc}") from exc
        logger.error(
            "Failed to protect data using Fernet for %s: %s. Falling back to platform crypto.",
            key_name,
            exc,
        )
        fallback = _encode_secret(text, key_name)
        if (
            fallback
            and isinstance(fallback, dict)
            and (
                fallback.get("value", "") != ""
                or fallback.get("scheme") in ("keyring", "ephemeral")
            )
        ):
            return fallback
        raise RuntimeError(f"Failed to protect data for {key_name}: {exc}") from exc


def unprotect_data(
    entry: Any, key_name: str = "general_data", master_key: str | None = None
) -> str:
    """保護されたデータを復号する

    Args:
        entry: 暗号化されたエントリ（dict）
        key_name: キーの識別子（ログ用）
        master_key: Fernet マスターキー。None の場合は自動取得を試みる。
    """
    if not entry or not isinstance(entry, dict):
        if isinstance(entry, str):
            return _decode_secret(entry, key_name)
        return ""

    scheme = str(entry.get("scheme") or "").strip().lower()

    if scheme == "fernet":
        val_str = entry.get("value", "")
        if not val_str:
            return ""
        if not isinstance(val_str, str):
            # M26 (2026-11-07 review): a malformed stored entry (e.g.
            # {"scheme": "fernet", "value": 123}) used to raise
            # AttributeError on .encode below, escaping the documented
            # "return '' on undecodable" contract.
            return ""
        if master_key is None:
            master_key = _resolve_implicit_master_key("unprotect_data")
        if not isinstance(master_key, str) or not master_key:
            return ""
        if Fernet is None:
            return ""

        try:
            f = Fernet(master_key.encode("ascii"))
            decrypted = f.decrypt(val_str.encode("ascii"))
            return decrypted.decode("utf-8")
        except (InvalidToken, ValueError, TypeError) as exc:
            logger.error("Failed to decrypt Fernet data for %s: %s", key_name, exc)
            return ""

    return _decode_secret(entry, key_name)


def clear_ephemeral_credentials(exclude: set[str] | None = None) -> None:
    """Clear in-memory ephemeral credentials and rotate the encryption key.

    If *exclude* is specified (e.g. ``{"mns_master_key"}``), excluded keys
    are preserved and the ephemeral encryption key is retained.
    """
    global _EPHEMERAL_KEY
    with _EPHEMERAL_LOCK:
        if exclude:
            for k in list(_EPHEMERAL_CREDENTIALS.keys()):
                if k not in exclude:
                    _EPHEMERAL_CREDENTIALS.pop(k, None)
            if not _EPHEMERAL_CREDENTIALS:
                _EPHEMERAL_KEY = None
        else:
            _EPHEMERAL_CREDENTIALS.clear()
            _EPHEMERAL_KEY = None


def is_ephemeral_active(exclude: set[str] | tuple[str, ...] | frozenset[str] | None = None) -> bool:
    """Return True if any credentials are stored ephemerally (R8). Restart will lose them."""
    with _EPHEMERAL_LOCK:
        if exclude:
            return any(k not in exclude for k in _EPHEMERAL_CREDENTIALS)
        return bool(_EPHEMERAL_CREDENTIALS)


def get_ephemeral_keys(
    exclude: set[str] | tuple[str, ...] | frozenset[str] | None = None,
) -> list[str]:
    """Return list of key_names stored ephemerally (for status reporting)."""
    with _EPHEMERAL_LOCK:
        if exclude:
            return [k for k in _EPHEMERAL_CREDENTIALS if k not in exclude]
        return list(_EPHEMERAL_CREDENTIALS.keys())


def has_ephemeral_credential(key_name: str) -> bool:
    """Check if a specific key is stored ephemerally."""
    with _EPHEMERAL_LOCK:
        return key_name in _EPHEMERAL_CREDENTIALS
