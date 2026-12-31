"""Regression tests for Unit 1 review fixes (REV-01, REV-02, REV-03)."""

from __future__ import annotations

import os
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import app as app_module
import config.io as config_io
import config_store
from app_factory.boot import bootstrap
from app_state import app_state
from execution_state import ExecutionState
from session_manager import YFinanceSessionManager


def test_rev01_save_config_reinvalidates_cache_populated_during_retry_sleep(
    tmp_path, monkeypatch
):
    """REV-01: concurrent load_config during retry sleep must not leave stale cache."""
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(config_store, "LEGACY_CONFIG_FILE", tmp_path / "legacy_config.json")
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})

    initial = {"ai_provider": "mistral", "mistral_model": "model-aaaa"}
    updated = {"ai_provider": "mistral", "mistral_model": "model-bbbb"}
    config_io.save_config(initial)

    fixed_key = (123456789, 42)
    monkeypatch.setattr(config_io, "_config_cache_key", lambda *a, **kw: fixed_key)

    real_write = config_io._write_and_replace_with_lock
    attempts = {"n": 0}
    stale_loaded: list[dict] = []

    def flaky_write(data, tmp_file, target_file, lock_file, sleep_fn=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            if sleep_fn is not None:
                sleep_fn(0.01)
            raise PermissionError("simulated transient share violation")
        return real_write(data, tmp_file, target_file, lock_file, sleep_fn=sleep_fn)

    real_time_sleep = config_io.time.sleep

    def sleep_running_reader(seconds: float) -> None:
        # Runs while _sleep_releasing_config_lock has released _CONFIG_LOCK.
        def reader():
            stale_loaded.append(config_io.load_config())

        t = threading.Thread(target=reader)
        t.start()
        t.join(timeout=5.0)
        assert not t.is_alive()
        real_time_sleep(0.0)

    monkeypatch.setattr(config_io, "_write_and_replace_with_lock", flaky_write)
    monkeypatch.setattr(config_io.time, "sleep", sleep_running_reader)

    config_io.save_config(updated)

    assert stale_loaded and stale_loaded[0]["mistral_model"] == "model-aaaa"
    # Even with identical (st_mtime_ns, st_size), post-save load must see new value.
    after = config_io.load_config()
    assert after["mistral_model"] == "model-bbbb"


def test_rev02_close_all_blocks_concurrent_custom_request_and_clears_closing_ids():
    """REV-02: close_all marks inactive sessions closing and custom_request rechecks shutdown."""
    mgr = YFinanceSessionManager()
    orig_request = MagicMock(return_value="ok")
    close_called = threading.Event()
    fake_sess = SimpleNamespace(
        request=orig_request,
        headers={},
        proxies={},
        mount=lambda *a, **kw: None,
        close=lambda: close_called.set(),
    )

    with patch("session_manager.CURL_CFFI_AVAILABLE", False), patch(
        "requests.Session", return_value=fake_sess
    ):
        sess = mgr.get_session()

    entered_lock = threading.Event()
    proceed_lock = threading.Event()

    real_is_shutting_down = mgr._is_shutting_down
    call_count = {"n": 0}

    def gated_is_shutting_down() -> bool:
        call_count["n"] += 1
        # First check (outside lock) returns False, then pause until close_all finishes.
        if call_count["n"] == 1:
            entered_lock.set()
            proceed_lock.wait(timeout=5.0)
        return real_is_shutting_down()

    errors: list[BaseException] = []

    def worker():
        try:
            sess.request("GET", "https://example.com")
        except BaseException as exc:
            errors.append(exc)

    with patch.object(mgr, "_is_shutting_down", side_effect=gated_is_shutting_down):
        t = threading.Thread(target=worker)
        t.start()
        assert entered_lock.wait(timeout=5.0)
        mgr.close_all()
        assert close_called.is_set()
        # After close_all returns, _closing_sessions must be cleared for closed idle sessions.
        assert id(sess) not in mgr._closing_sessions
        proceed_lock.set()
        t.join(timeout=5.0)

    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert "shutting down" in str(errors[0])
    orig_request.assert_not_called()


def test_rev03_fork_rebootstrap_resets_execution_state_pools(monkeypatch):
    """REV-03: fork recovery replaces inherited executors so initial jobs execute."""
    monkeypatch.setenv("MNS_SKIP_BOOTSTRAP", "0")
    exec_state = ExecutionState()
    old_sync = exec_state.sync_refresh_executor
    old_news = exec_state.news_executor
    old_exec = exec_state.executor
    old_data = exec_state.data_executor

    # Simulate dead parent thread filling sync_refresh_executor._threads (max_workers=1).
    dead_thread = threading.Thread(target=lambda: None)
    dead_thread.start()
    dead_thread.join(timeout=2.0)
    old_sync._threads.add(dead_thread)

    sync_ran = threading.Event()
    news_ran = threading.Event()

    monkeypatch.setattr(app_state, "execution", exec_state)
    monkeypatch.setattr(app_state, "get_or_create_shutdown_token", lambda: "tok")
    monkeypatch.setattr(app_state, "initialize_yfinance_cache", lambda: None)
    monkeypatch.setattr(
        app_state.payload_disk_cache, "remove_fields_recursive", lambda fields: 0
    )
    monkeypatch.setattr("app_factory.boot.load_user_stocks", lambda: None)
    monkeypatch.setattr(app_module, "_start_background_threads", lambda: None)
    monkeypatch.setattr(app_module, "schedule_sync_all_stocks_now", lambda: sync_ran.set())
    monkeypatch.setattr(app_module, "schedule_news_warmup", lambda: news_ran.set(), raising=False)
    monkeypatch.setattr(
        "utils.worker_validation.validate_remote_api_configuration", lambda: None
    )
    monkeypatch.setattr("utils.worker_validation.enforce_single_worker", lambda: None)

    monkeypatch.setattr(app_module, "_app_bootstrap_done", True)
    monkeypatch.setattr(app_module, "_app_bootstrap_pid", os.getpid() - 1)
    app_state.bootstrap_ready.clear()

    try:
        bootstrap(app_module.app)
        assert app_state.execution.sync_refresh_executor is not old_sync
        assert app_state.execution.news_executor is not old_news
        assert app_state.execution.executor is not old_exec
        assert app_state.execution.data_executor is not old_data
        assert sync_ran.wait(timeout=5.0), "initial sync job did not execute after fork reset"
        assert news_ran.wait(timeout=5.0), "initial news job did not execute after fork reset"
        assert app_module._app_bootstrap_pid == os.getpid()
        assert app_state.bootstrap_ready.is_set()
    finally:
        app_state.execution.shutdown(wait=False, max_join_timeout=1.0)
        old_sync.shutdown(wait=False)
        old_news.shutdown(wait=False)
        old_exec.shutdown(wait=False)
        old_data.shutdown(wait=False)
