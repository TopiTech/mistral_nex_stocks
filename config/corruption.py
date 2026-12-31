"""破損検出・サニタイズバックアップ。`config_store` からの純粋な移動。

共有状態 (`CONFIG_FILE` / `_CONFIG_CORRUPTED`) およびテストでモックされる
`_is_windows` は `config_store` 属性として参照する。
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

import config_store
from config.atomic_write import _replace_with_retry
from utils.threading import restrictive_umask_lock, safe_fdopen

logger = logging.getLogger("config_store")

# Last (mtime_ns, size) of a config file that failed corruption re-verification.
# While the corruption flag is set, is_config_corrupted() is called by every
# credential getter; re-parsing an unchanged (possibly huge) corrupt file under
# the global lock on every call would pin a CPU and serialize config access.
_corruption_check_key: tuple[int, int] | None = None


def _reset_corruption_check_cache() -> None:
    global _corruption_check_key
    _corruption_check_key = None


def is_config_corrupted() -> bool:
    """Return True if the configuration file was found to be corrupted."""
    global _corruption_check_key
    with config_store._CONFIG_LOCK:
        if config_store._CONFIG_CORRUPTED:
            if not config_store.CONFIG_FILE.exists():
                config_store._CONFIG_CORRUPTED = False
                config_store._CONFIG_CACHE["data"] = None
                config_store._CONFIG_CACHE["key"] = None
                _corruption_check_key = None
                return False
            try:
                file_stat = config_store.CONFIG_FILE.stat()
                stat_key = (file_stat.st_mtime_ns, file_stat.st_size)
            except OSError:
                return True
            if _corruption_check_key == stat_key:
                # Already re-verified this exact file content; it is corrupt.
                return True
            try:
                with open(config_store.CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    config_store._CONFIG_CORRUPTED = False
                    config_store._CONFIG_CACHE["data"] = None
                    config_store._CONFIG_CACHE["key"] = None
                    _corruption_check_key = None
                    return False
                _corruption_check_key = stat_key
                return True
            except OSError:
                # Transient read error (e.g., Windows AV/backup sharing lock):
                # stay fail-closed for this call, but do not pin stat_key as
                # permanently corrupt so a subsequent call can re-verify and recover.
                return True
            except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                _corruption_check_key = stat_key
                return True
        return False


def clear_config_corruption_flag() -> None:
    """Clear the corruption flag (for recovery / test reset)."""
    _reset_corruption_check_cache()
    with config_store._CONFIG_LOCK:
        config_store._CONFIG_CORRUPTED = False
        config_store._CONFIG_CACHE["data"] = None
        config_store._CONFIG_CACHE["key"] = None


def _redact_json_object_field(raw_text: str, key_name: str, replacement: str) -> str:
    """Replace ``"<key_name>": { ... }`` including nested JSON objects."""
    import re as _re

    pattern = _re.compile(r'"' + _re.escape(key_name) + r'"\s*:\s*\{')
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(raw_text, pos)
        if match is None:
            out.append(raw_text[pos:])
            return "".join(out)
        out.append(raw_text[pos : match.start()])
        idx = match.end() - 1  # pointing at '{'
        depth = 0
        in_string = False
        escaped = False
        end_idx = None
        for cur in range(idx, len(raw_text)):
            ch = raw_text[cur]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_idx = cur + 1
                    break
        out.append(f'"{key_name}": {replacement}')
        if end_idx is None:
            # Truncated object: strip the remainder rather than leaving partial secrets.
            return "".join(out)
        pos = end_idx


def _sanitize_and_backup_corrupt_config(source: Path, dest: Path) -> None:
    """Create a sanitized backup of a corrupted config file.

    Strips all secret-bearing keys before persisting, matching the
    sanitization applied to normal ``.bak`` backups. If the raw JSON
    cannot be parsed (truncated header), attempts a regex strip of
    known secret keys. Falls back to an empty sanitized object so no
    secret material is ever copied verbatim.
    """
    import re as _re

    sanitized: dict | None = None
    try:
        with open(source, "r", encoding="utf-8") as f:
            raw_text = f.read()
        raw_data: Any = json.loads(raw_text)
        if isinstance(raw_data, dict):
            sanitized = dict(raw_data)
            sanitized["api_credentials"] = {}
            for secret_key in ("flask_secret_key", "mns_master_key", "extension_api_token"):
                sanitized.pop(secret_key, None)
    except (json.JSONDecodeError, OSError, ValueError, RecursionError):
        # RecursionError: json.loads parses deep nesting beyond the recursion
        # limit in some build/depth combinations; the fallback below must
        # degrade to the shallow fallback object instead of escaping the
        # corrupt-handling path (M26, 2026-11-07 review).
        pass
    if sanitized is None:
        try:
            with open(source, "r", encoding="utf-8") as f:
                raw_text = f.read()
            for secret_key in ("flask_secret_key", "mns_master_key", "extension_api_token"):
                raw_text = _redact_json_object_field(raw_text, secret_key, '"[REDACTED]"')
                raw_text = _re.sub(
                    r'"' + _re.escape(secret_key) + r'"\s*:\s*(\"[^\"]*\"|[^,\}\n]*)',
                    f'"{secret_key}": "[REDACTED]"',
                    raw_text,
                )
            raw_text = _redact_json_object_field(raw_text, "api_credentials", "{}")
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    sanitized = parsed
                    sanitized["api_credentials"] = {}
                    for sk in ("flask_secret_key", "mns_master_key", "extension_api_token"):
                        sanitized.pop(sk, None)
            except (json.JSONDecodeError, ValueError, RecursionError):
                sanitized = {
                    "api_credentials": {},
                    "_corrupt_backup_note": "sanitized; original was not parseable JSON",
                }
        except (OSError, ValueError, RecursionError):
            sanitized = {
                "api_credentials": {},
                "_corrupt_backup_note": "sanitized; original was not readable",
            }

    if sanitized is None:
        sanitized = {
            "api_credentials": {},
            "_corrupt_backup_note": "sanitized fallback",
        }
    def _write_sanitized_temp(payload: dict[str, Any]) -> None:
        if config_store._is_windows():
            with open(tmp_dest, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        else:
            with restrictive_umask_lock():
                old_umask = os.umask(0o077)
                try:
                    fd = os.open(str(tmp_dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                finally:
                    os.umask(old_umask)
            with safe_fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass

    tmp_dest = dest.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        try:
            _write_sanitized_temp(sanitized)
        except (ValueError, TypeError, RecursionError):
            if tmp_dest.exists():
                try:
                    tmp_dest.unlink()
                except OSError:
                    pass
            _write_sanitized_temp(
                {
                    "api_credentials": {},
                    "_corrupt_backup_note": "sanitized; original was not JSON-dumpable",
                }
            )
        _replace_with_retry(tmp_dest, dest)
        if not config_store._is_windows() and dest.exists():
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
    finally:
        if tmp_dest.exists():
            try:
                tmp_dest.unlink()
            except OSError:
                pass


def _rotate_corrupt_backups(directory: Path, limit: int = 5):
    """Keep only the latest N corrupted backup files and remove the older ones."""
    try:

        def _get_mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        # Pattern: config.json.corrupt.*.bak
        backups = sorted(directory.glob("config.json.corrupt.*.bak"), key=_get_mtime)
        if len(backups) > limit:
            to_remove = backups[:-limit]
            for p in to_remove:
                try:
                    p.unlink(missing_ok=True)
                    logger.info("Removed old corrupt config backup: %s", p.name)
                except OSError as exc:
                    logger.debug("Failed to remove old corrupt backup %s: %s", p.name, exc)
    except OSError as exc:
        logger.warning("Error during corrupt backups rotation: %s", exc, exc_info=True)
