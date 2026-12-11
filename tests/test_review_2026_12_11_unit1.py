"""Regression tests for Unit 1 (Core, Config, Crypto, State, Lifecycle & Shutdown)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet


def test_s1_01_sync_legacy_preferences_fails_closed_on_read_error(tmp_path: Path) -> None:
    import config_store
    from config import io as config_io

    legacy = tmp_path / "legacy.json"
    runtime = tmp_path / "config.json"
    legacy.write_text(json.dumps({"mns_master_key": {"scheme": "dpapi", "value": "x"}}), encoding="utf-8")
    runtime.write_text("{corrupt", encoding="utf-8")

    with (
        patch.object(config_store, "LEGACY_CONFIG_FILE", legacy),
        patch.object(config_store, "CONFIG_FILE", runtime),
        patch("config.io._merge_configs", return_value=True),
    ):
        with pytest.raises(RuntimeError, match="could not verify mns_master_key"):
            config_io._sync_legacy_preferences_into_runtime("sync")
    assert legacy.exists()


def test_s1_09_save_config_preserve_protected_false_drops_omitted_credentials(tmp_path: Path) -> None:
    import config_store

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"mistral_model": "old", "api_credentials": {"mistral_api_key": {"scheme": "dpapi", "value": "v"}}}),
        encoding="utf-8",
    )
    with (
        patch.object(config_store, "CONFIG_FILE", cfg_path),
        patch.object(config_store, "APP_DATA_DIR", tmp_path),
    ):
        config_store.save_config(
            {"mistral_model": "mistral-small-2603"},
            create_backup=False,
            preserve_protected=False,
        )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved.get("api_credentials") == {}


def test_s1_11_get_or_create_master_key_handles_transient_unreadable_in_prod(monkeypatch) -> None:
    import config_store
    from config import master_key as mk_mod
    from config.io import _TransientDefaultConfig

    monkeypatch.setenv("MNS_PROD", "1")
    monkeypatch.delenv("MNS_MASTER_KEY", raising=False)
    monkeypatch.setenv("FLASK_SECRET_KEY", "a" * 32)
    with (
        patch.object(config_store, "load_config", return_value=_TransientDefaultConfig({})),
        patch.object(config_store, "is_config_corrupted", return_value=False),
        patch.object(config_store, "is_config_unreadable", return_value=True),
    ):
        with pytest.raises(RuntimeError, match="corrupted or unreadable"):
            mk_mod.get_or_create_master_key()


def test_s1_02_resolve_model_target_default_friendly_alias_maps_to_catalog() -> None:
    import config_utils
    from ai_state import AIState
    from constants import MISTRAL_PAID_TIER_MODELS

    resolved = config_utils.resolve_model_target("mistral-medium-3.5")
    assert resolved is not None
    assert resolved["name"] == "mistral-medium-2604"
    assert resolved["badge"] == "mistral-medium-v3.5"
    assert resolved.get("supports_reasoning") is True
    assert "mistral-medium-3.5" in AIState._MISTRAL_PRICING
    assert "mistral-large-4-0" in AIState._MISTRAL_PRICING
    assert "mistral-large-4-0" in MISTRAL_PAID_TIER_MODELS
    assert "mistral-ocr-latest" in MISTRAL_PAID_TIER_MODELS


def test_s1_13_and_s1_10_ai_state_lazy_init_and_constants() -> None:
    from ai_state import AIState
    from constants import CHAT_HISTORY_MAX_KEYS, CHAT_HISTORY_MAX_MSGS

    with patch("utils.chat_history.init_db") as mock_init:
        state = AIState()
    mock_init.assert_not_called()
    assert state.max_history == CHAT_HISTORY_MAX_KEYS
    assert state.chat_history.max_sessions == CHAT_HISTORY_MAX_KEYS
    assert state.chat_history.max_msgs_per_session == CHAT_HISTORY_MAX_MSGS


def test_s1_14_simulate_fluctuation_env_bool(monkeypatch) -> None:
    import importlib

    import constants

    monkeypatch.setenv("MNS_SIMULATE_FLUCTUATION", "false")
    reloaded = importlib.reload(constants)
    try:
        assert reloaded.SIMULATE_FLUCTUATION is False
    finally:
        monkeypatch.delenv("MNS_SIMULATE_FLUCTUATION", raising=False)
        importlib.reload(constants)


def test_s1_03_s1_05_s1_10_boot_and_create_app_overrides(monkeypatch) -> None:
    import app as app_mod
    from app_factory import boot as boot_mod
    from app_factory.factory import create_app

    monkeypatch.setenv("MNS_PROD", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "env-secret-" + "x" * 32)
    monkeypatch.setenv("MNS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "admin-token-" + "y" * 32)

    test_app = create_app(
        config_override={
            "SECRET_KEY": "explicit-override-secret-" + "z" * 32,
            "SESSION_COOKIE_SECURE": False,
        },
        skip_bootstrap=True,
    )
    assert test_app.secret_key == "explicit-override-secret-" + "z" * 32
    assert test_app.config["SESSION_COOKIE_SECURE"] is False

    # Request rejected by CSRFProtect must still carry X-MNS-Request-Id from _log_request_start
    test_app.config["WTF_CSRF_ENABLED"] = True
    with test_app.test_client() as client:
        resp = client.post("/api/stocks/add", json={"symbol": "AAPL", "name": "Apple", "market": "us"})
        assert resp.status_code == 400
        assert resp.headers.get("X-MNS-Request-Id") not in (None, "", "-")

    # Fork re-bootstrap clears bootstrap_ready immediately on validation failure
    monkeypatch.delenv("MNS_SKIP_BOOTSTRAP", raising=False)
    orig_done = app_mod._app_bootstrap_done
    orig_pid = app_mod._app_bootstrap_pid
    try:
        app_mod._app_bootstrap_done = True
        app_mod._app_bootstrap_pid = os.getpid() + 99999
        boot_mod.app_state.bootstrap_ready.set()
        with patch("utils.worker_validation.validate_remote_api_configuration", side_effect=RuntimeError("bad remote")):
            with pytest.raises(RuntimeError, match="bad remote"):
                boot_mod.bootstrap(test_app)
        assert not boot_mod.app_state.bootstrap_ready.is_set()
        assert app_mod._app_bootstrap_done is False
    finally:
        app_mod._app_bootstrap_done = orig_done
        app_mod._app_bootstrap_pid = orig_pid


def test_s1_04_boot_runs_news_warmup_single_hop(monkeypatch) -> None:
    import app as app_mod
    from app_factory import boot as boot_mod
    from app_factory import warmup as warmup_mod
    from app_factory.factory import create_app

    monkeypatch.delenv("MNS_SKIP_BOOTSTRAP", raising=False)
    submitted: list[tuple[str, object]] = []

    def fake_safe_submit(executor_name: str, fn: object) -> bool:
        submitted.append((executor_name, fn))
        return True

    test_app = create_app(skip_bootstrap=True)
    orig_done = app_mod._app_bootstrap_done
    orig_pid = app_mod._app_bootstrap_pid
    try:
        app_mod._app_bootstrap_done = False
        app_mod._app_bootstrap_pid = None
        with (
            patch("utils.worker_validation.validate_remote_api_configuration"),
            patch("utils.worker_validation.enforce_single_worker"),
            patch.object(boot_mod.app_state, "get_or_create_shutdown_token"),
            patch.object(boot_mod.app_state, "initialize_yfinance_cache"),
            patch.object(boot_mod.app_state.payload_disk_cache, "remove_fields_recursive", return_value=0),
            patch("app_factory.boot.load_user_stocks"),
            patch.object(app_mod, "_start_background_threads"),
            patch.object(app_mod, "schedule_news_warmup", warmup_mod.schedule_news_warmup),
            patch.object(boot_mod.app_state.execution, "safe_submit", side_effect=fake_safe_submit),
            patch("app_factory.warmup.run_news_warmup") as mock_run_news,
            patch.object(boot_mod.app_state.execution.news_executor, "submit") as mock_nested_submit,
        ):
            boot_mod.bootstrap(test_app)
            news_jobs = [fn for name, fn in submitted if name == "news_executor"]
            assert len(news_jobs) == 1
            news_jobs[0]()  # type: ignore[operator]
            mock_run_news.assert_called_once()
            mock_nested_submit.assert_not_called()
    finally:
        app_mod._app_bootstrap_done = orig_done
        app_mod._app_bootstrap_pid = orig_pid


def test_s1_06_s1_07_shutdown_manager_migration_and_no_churn(tmp_path: Path) -> None:
    from shutdown_manager import ShutdownTokenManager

    mgr = ShutdownTokenManager()
    mgr.runtime_state_dir = tmp_path / "runtime"
    mgr.token_file = mgr.runtime_state_dir / ".mns_shutdown_token"
    mgr.used_marker = mgr.runtime_state_dir / ".mns_shutdown_token.used"
    mgr._legacy_token_file = tmp_path / "legacy_tok"
    mgr._legacy_used_marker = tmp_path / "legacy_used"

    mgr._legacy_token_file.write_text("{}", encoding="utf-8")
    mgr._legacy_used_marker.write_text("1", encoding="utf-8")

    # Even if token_file migration fails after used_marker migration, used_marker is already preserved
    orig_migrate = mgr._migrate_single_legacy_file

    def fail_token_move(src: Path, dst: Path) -> None:
        if src == mgr._legacy_token_file:
            raise OSError("locked")
        orig_migrate(src, dst)

    with patch.object(mgr, "_migrate_single_legacy_file", side_effect=fail_token_move):
        mgr._migrate_legacy_token_file()
    assert mgr.used_marker.exists()

    # Read-only / failing write after was_used must keep a stable in-process token without churning
    mgr.shutdown_token = None
    mgr.shutdown_token_used = False
    with patch("shutdown_manager._write_atomic_restricted", side_effect=OSError("read-only")):
        t1 = mgr.get_or_create_shutdown_token()
        t2 = mgr.get_or_create_shutdown_token()
    assert t1 == t2


def test_s1_17_market_state_open_circuit_and_symbol_variants() -> None:
    from market_state import MarketDataState

    ms = MarketDataState()
    assert ms._symbol_cache_variants("AAPL") == ("AAPL",)
    assert ms._symbol_cache_variants("7203.t") == ("7203.T", "7203", "7203.t")
    assert ms._symbol_cache_variants("7203") == ("7203", "7203.T")

    ms.circuit_states["mistral"]["status"] = "OPEN"
    ms.circuit_states["mistral"]["open_until"] = 9999999999.0
    ms.circuit_states["mistral"]["timeout_streak"] = 0
    ms.report_circuit_result("mistral", success=False, threshold=3, open_sec=10.0)
    assert ms.circuit_states["mistral"]["timeout_streak"] == 0
    assert ms.circuit_states["mistral"]["open_until"] == 9999999999.0


def test_s1_15_logging_yfinance_filter_before_dedup() -> None:
    import logging_config
    from app_factory.factory import create_app

    root_handlers_before = list(logging.getLogger().handlers)
    test_app = create_app(skip_bootstrap=True)
    try:
        file_handlers = [
            h for h in test_app.logger.handlers if getattr(h, "_mns_logging_initialized", False)
        ]
        assert file_handlers
        filters = file_handlers[-1].filters
        idx_yf = next(i for i, f in enumerate(filters) if isinstance(f, logging_config.YFinanceNoFundamentalsFilter))
        idx_dedup = next(i for i, f in enumerate(filters) if isinstance(f, logging_config.WarningDeduplicationFilter))
        assert idx_yf < idx_dedup
    finally:
        for h in list(logging.getLogger().handlers):
            if h not in root_handlers_before:
                logging.getLogger().removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass


def test_s2_01_s2_08_crypto_utils_hardening(monkeypatch) -> None:
    import crypto_utils

    with pytest.raises(RuntimeError, match="invalid master_key"):
        crypto_utils.protect_data("abc", "user_stocks", master_key=123)  # type: ignore[arg-type]

    assert crypto_utils.unprotect_data({"scheme": "fernet", "value": "abc"}, "k", master_key=123) == ""  # type: ignore[arg-type]

    # Bulk store must fail closed instead of downgrading to keyring/ephemeral
    monkeypatch.setenv("MNS_EPHEMERAL_FALLBACK", "1")
    with (
        patch.object(crypto_utils, "KEYRING_AVAILABLE", False),
        patch.object(crypto_utils, "_is_windows", return_value=False),
    ):
        with pytest.raises(RuntimeError, match="Failed to protect data for user_stocks"):
            crypto_utils.protect_data('{"us": {}}', "user_stocks", master_key="invalid")

    # clear_ephemeral_credentials with exclude drops _EPHEMERAL_KEY when map becomes empty
    with crypto_utils._EPHEMERAL_LOCK:
        crypto_utils._EPHEMERAL_CREDENTIALS.clear()
        crypto_utils._EPHEMERAL_CREDENTIALS["k1"] = "enc"
        crypto_utils._EPHEMERAL_KEY = Fernet.generate_key().decode("ascii")
    crypto_utils.clear_ephemeral_credentials(exclude={"mns_master_key"})
    assert crypto_utils._EPHEMERAL_KEY is None
    assert crypto_utils._decode_secret({"scheme": "ephemeral", "value": ""}, "k1") == ""


def test_s2_06_s2_10_s2_19_mistral_compat_and_credential_manager(tmp_path: Path) -> None:
    import config_store
    import credential_manager
    import mistral_compat

    fake_agent_cls = MagicMock()
    with patch.object(mistral_compat, "mistral_agents", SimpleNamespace(Agent=fake_agent_cls)):
        mistral_compat.load_sdk_agent("ag_0123456789", api_key="k")
        fake_agent_cls.load_from.assert_called_with(agent_id="ag_0123456789", api_key="k")

    # require_extension_token must not write/create config or invoke get_or_create_master_key when unprovisioned
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({}), encoding="utf-8")
    req = SimpleNamespace(headers={"Authorization": "Bearer " + "x" * 40})
    with (
        patch.object(config_store, "CONFIG_FILE", cfg_file),
        patch.object(config_store, "APP_DATA_DIR", tmp_path),
        patch.object(config_store, "_CONFIG_CACHE", {"data": None, "key": None}),
        patch.object(config_store, "get_or_create_master_key", side_effect=AssertionError("should not be called")),
    ):
        ok, _ = credential_manager.require_extension_token(req)
        assert ok is False

    # OpenAI provider reporting on active model
    with patch.object(credential_manager, "is_openai_provider", return_value=True):
        assert credential_manager.is_free_tier_model() is False
        assert credential_manager.get_model_tier() == "OpenAI Beta"
        assert credential_manager.is_free_tier_model("mistral-small-2603") is True
