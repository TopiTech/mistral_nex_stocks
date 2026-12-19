"""Regression tests for 2026-12-16 comprehensive code review — Unit 1 (Core, Logging, Config, Shutdown)."""

from __future__ import annotations

import json
import logging
import math
import threading
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from flask import Flask


def test_d1_1_create_app_never_leaves_flask_default_handler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """D1-1: init_logging runs before init_security and strips Flask's default stderr handler."""
    from flask.logging import default_handler

    import logging_config
    from app_factory.factory import create_app

    monkeypatch.setenv("MNS_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "0")
    monkeypatch.setenv("MNS_PROXY_FIX", "0")

    root = logging.getLogger()
    saved_root_handlers = list(root.handlers)
    app_logger = logging.getLogger("app")
    saved_app_handlers = list(app_logger.handlers)
    try:
        root.handlers.clear()
        app_logger.handlers.clear()
        app = create_app(skip_bootstrap=True)
        assert default_handler not in app.logger.handlers

        # Even if a caller attaches default_handler before a repeat init_logging call,
        # _remove_flask_default_handler strips it before returning.
        app.logger.addHandler(default_handler)
        logging_config.init_logging(app)
        assert default_handler not in app.logger.handlers
    finally:
        for h in list(root.handlers):
            if h not in saved_root_handlers:
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
        root.handlers[:] = saved_root_handlers
        app_logger.handlers[:] = saved_app_handlers


def test_d1_2_log_filters_survive_malformed_format_args() -> None:
    """D1-2: All LogFilters safely handle malformed format strings/args without raising."""
    from app_state import BackendLogFilter, PollingFilter
    from logging_config import (
        URLMaskingFilter,
        WarningDeduplicationFilter,
        YFinanceNoFundamentalsFilter,
    )
    from services.realtime.utils import WebSocketOpcode8Filter

    bad_record = logging.LogRecord(
        name="yfinance.ticker",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Bad %s %s format",
        args=("only-one-arg",),
        exc_info=None,
    )
    filters = [
        BackendLogFilter(),
        PollingFilter(),
        WarningDeduplicationFilter(dedup_window_sec=10.0),
        YFinanceNoFundamentalsFilter(require_yfinance_logger=False),
        URLMaskingFilter(),
        WebSocketOpcode8Filter(),
    ]
    for flt in filters:
        assert isinstance(flt.filter(bad_record), bool)


def test_d1_3_shutdown_executors_blocks_concurrent_caller_until_teardown_finishes() -> None:
    """D1-3: A second caller arriving mid-shutdown must wait until teardown finishes."""
    from app_state import AppState

    fresh = AppState()
    stop_entered = threading.Event()
    release_stop = threading.Event()
    second_returned = threading.Event()
    second_waiting = threading.Event()

    class _ObservedCompleteEvent(threading.Event):
        def wait(self, timeout=None):
            second_waiting.set()
            return super().wait(timeout)

    fresh._shutdown_executors_complete = _ObservedCompleteEvent()

    def _slow_stop() -> bool:
        stop_entered.set()
        release_stop.wait(timeout=3.0)
        return True

    def _run_second() -> None:
        fresh.shutdown_executors()
        second_returned.set()

    t1 = threading.Thread(target=fresh.shutdown_executors)
    t2 = threading.Thread(target=_run_second)
    with patch("services.realtime_engine.realtime_market_engine.stop", side_effect=_slow_stop):
        t1.start()
        assert stop_entered.wait(timeout=2.0)
        t2.start()
        # Deterministic: the second caller signals from inside the completion
        # event wait instead of relying on a fixed sleep.
        assert second_waiting.wait(timeout=2.0)
        assert not second_returned.is_set()
        release_stop.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert second_returned.is_set()


def test_d1_4_hooks_strip_crlf_from_logged_paths(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1-4: Crafted CR/LF characters in path or Sec-Fetch-Site do not split log lines."""
    from app_factory.hooks import (
        _enforce_sec_fetch_site_check,
        _log_request_start,
        add_extension_cors_headers,
    )

    app = Flask(__name__)
    app.before_request(_log_request_start)
    app.before_request(_enforce_sec_fetch_site_check)
    app.after_request(add_extension_cors_headers)

    @app.get("/api/chat")
    def _dummy_chat():
        return {"ok": True}, 400

    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "0")
    with caplog.at_level(logging.INFO):
        with app.test_client() as client:
            client.get(
                "/api/chat?q=foo%0d%0aINJECTED",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "\n" not in msg and "\r" not in msg


def test_d1_5_register_signal_handlers_respects_app_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """D1-5: _register_signal_handlers skips registration when TESTING or MNS_SKIP_BOOTSTRAP is True."""
    from app_factory import wiring

    monkeypatch.setattr(wiring, "_is_testing", lambda: False)
    with patch("signal.signal") as mock_sig:
        app_testing = Flask(__name__)
        app_testing.config["TESTING"] = True
        wiring._register_signal_handlers(app_testing)
        mock_sig.assert_not_called()

        app_skip = Flask(__name__)
        app_skip.config["MNS_SKIP_BOOTSTRAP"] = True
        wiring._register_signal_handlers(app_skip)
        mock_sig.assert_not_called()


def test_d2_1_save_config_rejects_deeply_nested_payload_cleanly(tmp_path: Path) -> None:
    """D2-1: Deeply nested config payload raises ValueError instead of crashing with RecursionError."""
    import config_store

    deep: dict = {"x": 1}
    cur = deep
    for _ in range(1500):
        nxt: dict = {}
        cur["n"] = nxt
        cur = nxt

    cfg_path = tmp_path / "config.json"
    with (
        patch.object(config_store, "CONFIG_FILE", cfg_path),
        patch.object(config_store, "APP_DATA_DIR", tmp_path),
    ):
        with pytest.raises(ValueError, match="nesting depth"):
            config_store.save_config(deep, create_backup=False)


def test_d2_2_windows_config_read_lock_writes_marker_after_locking(tmp_path: Path) -> None:
    """D2-2: Windows reader must acquire LK_NBLCK before writing the 1-byte lock marker."""
    import config_store

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"mistral_model": "mistral-small-latest"}', encoding="utf-8")
    events: list[str] = []

    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=2,
        LK_UNLCK=0,
        locking=lambda _fd, mode, _n: events.append("unlock" if mode == 0 else "lock"),
    )

    real_write = __import__("os").write

    def _track_write(fd: int, data: bytes) -> int:
        events.append("write")
        return real_write(fd, data)

    with (
        patch.object(config_store, "CONFIG_FILE", cfg_path),
        patch.object(config_store, "APP_DATA_DIR", tmp_path),
        patch("config.io.os.name", "nt"),
        patch.dict("sys.modules", {"msvcrt": fake_msvcrt}),
        patch("config.io.os.write", side_effect=_track_write),
        patch("config.io.os.fstat", return_value=types.SimpleNamespace(st_size=0, st_mtime_ns=12345)),
    ):
        cfg = config_store.load_config()
    assert cfg["mistral_model"] == "mistral-small-latest"
    assert events.index("lock") < events.index("write")


def test_d2_4_d2_5_d2_8_allow_nan_corrupt_backup_and_cache_clear(tmp_path: Path) -> None:
    """D2-4/D2-5/D2-8: NaN rejected in config writes, corrupt backup degrades safely, flag clear resets cache."""
    import config_store
    from config.atomic_write import _durable_write_json
    from config.corruption import _sanitize_and_backup_corrupt_config, clear_config_corruption_flag

    with pytest.raises(ValueError):
        _durable_write_json(tmp_path / "bad.json", {"bad": math.nan})

    # Corrupt file containing NaN triggers allow_nan ValueError during backup dump -> degrades safely
    src = tmp_path / "corrupt.json"
    dst = tmp_path / "corrupt.bak"
    src.write_text('{"api_credentials": {"mistral_api_key": "k"}, "bad": NaN}', encoding="utf-8")
    _sanitize_and_backup_corrupt_config(src, dst)
    assert dst.exists()
    bak_obj = json.loads(dst.read_text(encoding="utf-8"))
    assert bak_obj.get("api_credentials") == {}

    config_store._CONFIG_CORRUPTED = True
    config_store._CONFIG_CACHE["data"] = {"stale": 1}
    config_store._CONFIG_CACHE["key"] = (1, 1)
    clear_config_corruption_flag()
    assert config_store._CONFIG_CORRUPTED is False
    assert config_store._CONFIG_CACHE["data"] is None
    assert config_store._CONFIG_CACHE["key"] is None


def test_d2_6_shutdown_manager_handles_runtime_error_and_unicode_decode(tmp_path: Path) -> None:
    """D2-6: RuntimeError on unprotect_data and UnicodeDecodeError during legacy migration do not crash."""
    import config_store
    from shutdown_manager import ShutdownTokenManager

    with (
        patch.object(config_store, "APP_DATA_DIR", tmp_path),
        patch.object(config_store, "BASE_DIR", tmp_path),
    ):
        mgr = ShutdownTokenManager()
        mgr.token_file.write_text('{"scheme": "fernet", "value": "bad"}', encoding="utf-8")
        with patch("crypto_utils.unprotect_data", side_effect=RuntimeError("keyring failure")):
            tok = mgr.get_or_create_shutdown_token()
        assert isinstance(tok, str) and len(tok) >= 32

        # Cross-FS fallback with invalid UTF-8 bytes in legacy file
        legacy_tok = tmp_path / "legacy.tok"
        target_tok = tmp_path / "sub" / "target.tok"
        legacy_tok.write_bytes(b"\xff\xfe\xfd")
        mgr._legacy_token_file = legacy_tok
        mgr.token_file = target_tok
        with patch.object(Path, "replace", side_effect=OSError("EXDEV")):
            mgr._migrate_legacy_token_file()


def test_d2_7_set_model_name_and_save_credentials_validate_and_strip(tmp_path: Path) -> None:
    """D2-7: set_model_name validates string and rejects blanks; save_api_credentials strips model."""
    import config_store
    import credential_manager

    bad_model: Any = 123
    with pytest.raises(TypeError):
        credential_manager.set_model_name(bad_model)
    with pytest.raises(ValueError):
        credential_manager.set_model_name("   ")

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"mistral_model": "mistral-small-latest"}), encoding="utf-8")
    with (
        patch.object(config_store, "CONFIG_FILE", cfg_path),
        patch.object(config_store, "APP_DATA_DIR", tmp_path),
    ):
        credential_manager.save_api_credentials(mistral_model="   ")
        assert config_store.load_config()["mistral_model"] == "mistral-small-latest"
        credential_manager.save_api_credentials(mistral_model="  mistral-medium-latest  ")
        assert config_store.load_config()["mistral_model"] == "mistral-medium-latest"
