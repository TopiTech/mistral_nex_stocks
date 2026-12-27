"""Regression tests for Unit 1 fixes (2026-12-27 full review)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import Flask
from werkzeug.exceptions import MethodNotAllowed

import config.io as config_io
import config_store
import credential_manager
from error_handlers import register_error_handlers
from security_config import init_security
from session_manager import YFinanceSessionManager
from shutdown_manager import ShutdownTokenManager


def test_load_config_refreshes_negative_cache_key_after_lock_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load_config() keys the corrupt negative cache from the file actually read."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"ok": true}', encoding="utf-8")

    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)

    swapped = False
    corrupt_bytes = b"{not valid json!!!"

    def fake_sleep(_delay: float) -> None:
        nonlocal swapped
        if not swapped:
            swapped = True
            cfg_file.write_bytes(corrupt_bytes)

    def fail_lock(*_args, **_kwargs):
        raise OSError("locked")

    import os

    monkeypatch.setattr(config_io, "_sleep_releasing_config_lock", fake_sleep)
    if os.name == "nt":
        monkeypatch.setattr("msvcrt.locking", fail_lock, raising=False)
    else:
        monkeypatch.setattr("fcntl.flock", fail_lock, raising=False)

    # First call sees valid initial file only if unlocked fallback retries, so
    # force the first open to raise a transient OSError once and trigger sleep.
    real_open = open
    attempts = {"count": 0}

    def flaky_open(file, *args, **kwargs):
        if Path(str(file)) == cfg_file and "r" in (args[0] if args else kwargs.get("mode", "r")):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("transient sharing violation")
        return real_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=flaky_open):
        config_io.load_config()

    st = cfg_file.stat()
    assert config_store._CONFIG_CORRUPTED is True
    assert config_store._CONFIG_CACHE["key"] == (st.st_mtime_ns, st.st_size)

    # A second load must hit the negative cache without creating another backup.
    backups_before = list(tmp_path.glob("config.json.corrupt.*.bak"))
    config_io.load_config()
    backups_after = list(tmp_path.glob("config.json.corrupt.*.bak"))
    assert len(backups_after) == len(backups_before)


def test_get_existing_extension_api_token_allows_non_fernet_without_master_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-Fernet extension tokens must decode even when mns_master_key is absent."""
    monkeypatch.delenv("MNS_MASTER_KEY", raising=False)
    cfg = {
        "extension_api_token": {"scheme": "dpapi", "value": "stub"},
        "extension_api_token_created": 1_700_000_000.0,
    }
    monkeypatch.setattr(config_store, "load_config", lambda: cfg)
    monkeypatch.setattr(config_store, "is_config_unreadable", lambda _c: False)

    seen_master_keys: list[str] = []

    def fake_resolve(_cfg, master_key: str):
        seen_master_keys.append(master_key)
        return "valid-ext-token", False

    monkeypatch.setattr(credential_manager, "_resolve_valid_extension_token", fake_resolve)

    token = credential_manager._get_existing_extension_api_token()
    assert token == "valid-ext-token"
    assert seen_master_keys == [""]


def test_get_existing_extension_api_token_requires_master_key_for_fernet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fernet extension tokens still return None when no master key is available."""
    monkeypatch.delenv("MNS_MASTER_KEY", raising=False)
    cfg = {
        "extension_api_token": {"scheme": "fernet", "value": "stub"},
        "extension_api_token_created": 1_700_000_000.0,
    }
    monkeypatch.setattr(config_store, "load_config", lambda: cfg)
    monkeypatch.setattr(config_store, "is_config_unreadable", lambda _c: False)

    assert credential_manager._get_existing_extension_api_token() is None


def test_rotate_shutdown_token_sets_ephemeral_fallback_when_marker_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If used_marker.unlink() fails after rotation, keep token active in memory."""
    mgr = ShutdownTokenManager()
    mgr.runtime_state_dir = tmp_path
    mgr.token_file = tmp_path / ".mns_shutdown_token"
    mgr.used_marker = tmp_path / ".mns_shutdown_token.used"
    mgr._legacy_token_file = tmp_path / "legacy_token"
    mgr._legacy_used_marker = tmp_path / "legacy_used"
    mgr.used_marker.write_text("used", encoding="utf-8")

    real_unlink = Path.unlink

    def failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == mgr.used_marker:
            raise PermissionError("locked by AV")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    monkeypatch.setattr("shutdown_manager.time.sleep", lambda _s: None)

    with caplog.at_level(logging.WARNING):
        mgr.rotate_shutdown_token()

    rotated = mgr.shutdown_token
    assert rotated
    assert mgr.shutdown_token_used is False
    assert mgr._ephemeral_fallback_active is True
    assert any("Failed to remove shutdown used marker" in r.message for r in caplog.records)
    # Subsequent lookup must NOT discard the freshly rotated token.
    assert mgr.get_or_create_shutdown_token() == rotated


def test_init_security_no_duplicate_report_uri_and_syncs_partitioned_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CSP emits report-uri once, and override disabling Secure clears Partitioned."""
    monkeypatch.setenv("MNS_COOKIE_SECURE", "1")
    monkeypatch.delenv("MNS_PROD", raising=False)
    monkeypatch.delenv("CSP_DEFAULT_POLICY", raising=False)

    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.extensions["_mns_config_override"] = {"SESSION_COOKIE_SECURE": False}
    init_security(app)

    assert app.config["SESSION_COOKIE_SECURE"] is False
    assert app.config["SESSION_COOKIE_PARTITIONED"] is False

    @app.route("/ping")
    def ping():
        return "ok"

    resp = app.test_client().get("/ping")
    csp = resp.headers.get("Content-Security-Policy", "")
    assert csp.count("report-uri") == 1


def test_method_not_allowed_handler_sets_allow_header() -> None:
    """RFC 9110 §15.5.6: 405 responses must include an Allow header."""
    app = Flask(__name__)
    register_error_handlers(app)

    @app.route("/only-post", methods=["POST"])
    def only_post():
        return {"ok": True}

    @app.route("/raise-405")
    def raise_405():
        raise MethodNotAllowed(valid_methods=["POST", "PUT"])

    client = app.test_client()
    resp = client.get("/only-post")
    assert resp.status_code == 405
    allow = {m.strip() for m in (resp.headers.get("Allow") or "").split(",")}
    assert "POST" in allow

    resp2 = client.get("/raise-405")
    assert resp2.status_code == 405
    assert resp2.headers.get("Allow") == "POST, PUT"


def test_session_manager_handle_block_redacts_query_string(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """_handle_block must not leak crumb or query tokens into warning logs."""
    mgr = YFinanceSessionManager()
    resp = SimpleNamespace(
        url="https://query2.finance.yahoo.com/v10/finance/quoteSummary/AAPL?crumb=SECRET123&foo=bar\r\nINJECT",
        headers={},
    )
    with patch.object(mgr, "_rotate_user_agent"):
        with caplog.at_level(logging.WARNING, logger="backend"):
            mgr._handle_block(401, resp)

    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "SECRET123" not in joined
    assert "foo=bar" not in joined
    assert "INJECT" not in joined
    assert "quoteSummary/AAPL?[REDACTED]" in joined
