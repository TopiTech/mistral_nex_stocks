"""Regression tests for Unit 1 (core config, credentials locking, shutdown lifecycle)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import config_store
from config import corruption as config_corruption
from shutdown_manager import ShutdownTokenManager


def test_save_config_preserve_protected_false_overrides_transient_flag(
    tmp_path: Path, monkeypatch
) -> None:
    """Explicit rollback (preserve_protected=False) must not be ignored when transient flag is set."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "mistral_model": "old-model",
                "preview_mode": True,
                "mns_master_key": {"scheme": "ephemeral", "value": "old"},
                "api_credentials": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"key": None, "data": None})
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", True)

    rollback_cfg = {
        "mistral_model": config_store.DEFAULT_CONFIG["mistral_model"],
        "preview_mode": False,
        "api_credentials": {},
    }
    config_store.save_config(rollback_cfg, create_backup=False, preserve_protected=False)

    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved["preview_mode"] is False
    assert "mns_master_key" not in saved
    assert config_store._CONFIG_TRANSIENT_READ_FAILED is False


def test_load_and_save_config_reset_corruption_check_cache(tmp_path: Path, monkeypatch) -> None:
    """Clearing _CONFIG_CORRUPTED during load/save must also reset _corruption_check_key."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"mistral_model": "ok", "api_credentials": {}}), encoding="utf-8")

    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"key": None, "data": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", True)
    monkeypatch.setattr(config_corruption, "_corruption_check_key", (12345, 99))

    config_store.load_config()
    assert config_store._CONFIG_CORRUPTED is False
    assert config_corruption._corruption_check_key is None

    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", True)
    monkeypatch.setattr(config_corruption, "_corruption_check_key", (67890, 88))
    config_store.save_config({"mistral_model": "ok2", "api_credentials": {}}, create_backup=False)
    assert config_store._CONFIG_CORRUPTED is False
    assert config_corruption._corruption_check_key is None


def test_shutdown_token_persist_used_marker_recreates_missing_dir(
    tmp_path: Path, monkeypatch
) -> None:
    """_persist_used_marker should recreate runtime dir if it was removed before consume."""
    state_dir = tmp_path / "nested" / "state"
    monkeypatch.setattr(config_store, "APP_DATA_DIR", state_dir)
    monkeypatch.setenv("MNS_ALLOW_EPHEMERAL_MASTER_KEY", "1")
    mgr = ShutdownTokenManager()
    token = mgr.get_or_create_shutdown_token()
    assert token

    # Remove directory after token creation to simulate vanished runtime dir.
    for child in state_dir.iterdir():
        child.unlink()
    state_dir.rmdir()
    assert not state_dir.exists()

    assert mgr.consume_shutdown_token(token) is True
    assert mgr.used_marker.exists()


def test_early_excepthook_ignores_whitespace_env_override(tmp_path: Path, monkeypatch) -> None:
    """Whitespace-only MNS_LOG_DIR must fall back to MNS_DATA_DIR."""
    from app_factory import early

    fallback_dir = tmp_path / "fallback_logs"
    monkeypatch.setenv("MNS_LOG_DIR", "   ")
    monkeypatch.setenv("MNS_DATA_DIR", str(fallback_dir))
    monkeypatch.setattr("sys.__excepthook__", lambda *a: None)

    early._early_excepthook(RuntimeError, RuntimeError("boom"), None)
    assert (fallback_dir / "backend.log").exists()
    assert (fallback_dir / "error.log").exists()


def test_shutdown_trend_sources_order_and_idempotency() -> None:
    """shutdown_trend_sources must shut down _EXECUTOR before closing sessions."""
    import trend_sources

    events: list[str] = []
    mock_exec = MagicMock()
    mock_exec.shutdown.side_effect = lambda **kw: events.append("executor")

    with (
        patch.object(trend_sources, "_EXECUTOR", mock_exec),
        patch.object(
            trend_sources,
            "_cleanup_trend_session",
            side_effect=lambda: events.append("session"),
        ),
    ):
        trend_sources.shutdown_trend_sources(wait=False)
        assert events == ["executor", "session"]


def test_save_api_credentials_waits_for_sdk_agent_env_lock(tmp_path: Path, monkeypatch) -> None:
    """save_api_credentials must synchronize os.environ updates with _SDK_AGENT_ENV_LOCK."""
    import credential_manager
    import mistral_compat

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"api_credentials": {}}), encoding="utf-8")
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"key": None, "data": None})
    monkeypatch.setenv("MNS_ALLOW_EPHEMERAL_MASTER_KEY", "1")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    entered_save = threading.Event()
    save_finished = threading.Event()
    errors: list[BaseException] = []

    def _run_save() -> None:
        entered_save.set()
        try:
            credential_manager.save_api_credentials(mistral_api_key="test-key-lock-12345")
        except BaseException as exc:  # pragma: no cover - diagnostic
            errors.append(exc)
        finally:
            save_finished.set()

    with mistral_compat._SDK_AGENT_ENV_LOCK:
        t = threading.Thread(target=_run_save)
        t.start()
        assert entered_save.wait(timeout=2.0)
        # While _SDK_AGENT_ENV_LOCK is held by this thread, save_api_credentials must block.
        assert not save_finished.wait(timeout=0.15)
    t.join(timeout=5.0)
    assert save_finished.is_set()
    assert not errors
    assert os.environ.get("MISTRAL_API_KEY") == "test-key-lock-12345"
