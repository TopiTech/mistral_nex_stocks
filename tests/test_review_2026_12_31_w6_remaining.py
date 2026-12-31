"""Regression tests for the remaining W6 issues (2026-12-31 review).

Covers:
- W6-H1: the Agents SDK reads its key from the env at run() time, so the
  caller's credential must stay exposed for the whole run and beat ambient vars.
- W6-M2/M3: config lock waits release every RLock depth and save retries use it.
- W6-L2: disk cache cleanup failures degrade instead of escaping get().
- W6-L3: DDGS retry waits honor the shutdown event.
- W6-L5: a CSP override without script-src still receives nonces.
"""

from __future__ import annotations

import inspect
import os
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import config_store
import mistral_compat


def test_sdk_agent_run_env_exposes_caller_key_and_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-api")
    monkeypatch.setenv("MISTRAL_CLIENT_API_KEY", "ambient-client")

    with mistral_compat.sdk_agent_run_env("caller-key"):
        assert os.environ["MISTRAL_API_KEY"] == "caller-key"
        assert os.environ["MISTRAL_CLIENT_API_KEY"] == "caller-key"

    assert os.environ["MISTRAL_API_KEY"] == "ambient-api"
    assert os.environ["MISTRAL_CLIENT_API_KEY"] == "ambient-client"


def test_sdk_agent_run_env_restores_on_error_and_serializes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "ambient")
    monkeypatch.setenv("MISTRAL_CLIENT_API_KEY", "ambient")

    with pytest.raises(RuntimeError, match="boom"):
        with mistral_compat.sdk_agent_run_env("k1"):
            raise RuntimeError("boom")
    assert os.environ["MISTRAL_API_KEY"] == "ambient"
    assert os.environ["MISTRAL_CLIENT_API_KEY"] == "ambient"

    seen: list[tuple[str, str]] = []
    overlap = threading.Event()
    second_entered = threading.Event()

    def worker(key: str, delay: float) -> None:
        with mistral_compat.sdk_agent_run_env(key):
            seen.append((key, os.environ["MISTRAL_CLIENT_API_KEY"]))
            if key == "k1":
                overlap.wait(0.2)
            else:
                second_entered.set()

    t1 = threading.Thread(target=worker, args=("k1", 0.05))
    t1.start()
    time.sleep(0.02)
    t2 = threading.Thread(target=worker, args=("k2", 0.0))
    t2.start()
    time.sleep(0.05)
    # k2 must wait for k1's scope to finish; the env is process-wide.
    assert not second_entered.is_set()
    overlap.set()
    t1.join(5.0)
    t2.join(5.0)
    assert seen == [("k1", "k1"), ("k2", "k2")]
    assert os.environ["MISTRAL_API_KEY"] == "ambient"


def test_call_mistral_chat_agents_run_sees_caller_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services import ai_service

    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-api")
    monkeypatch.setenv("MISTRAL_CLIENT_API_KEY", "ambient-client")
    observed: dict[str, str] = {}

    class _RecordingAgent:
        async def run(self, _prompt: Any, **_kwargs: Any) -> Any:
            observed["api"] = os.environ.get("MISTRAL_API_KEY", "")
            observed["client"] = os.environ.get("MISTRAL_CLIENT_API_KEY", "")
            return SimpleNamespace(text="done")

    with (
        patch.object(ai_service, "HAS_AGENTS_SDK", True),
        patch.object(ai_service, "mistral_agents", SimpleNamespace(TextDelta=None)),
        patch.object(ai_service, "_resolve_agents_target", return_value=(True, "")),
        patch.object(ai_service, "load_sdk_agent", return_value=_RecordingAgent()),
        patch.object(ai_service, "_get_mistral_client", return_value=MagicMock()),
        patch.object(ai_service.app_state.market, "peek_circuit_open", return_value=False),
        patch.object(
            ai_service.app_state.market,
            "enter_circuit_call",
            return_value=(True, False, ""),
        ),
        patch.object(ai_service.app_state.market, "report_circuit_result"),
    ):
        result = ai_service.call_mistral_chat(
            "caller-key-1234", [{"role": "user", "content": "hi"}], use_cache=False
        )
    assert observed == {"api": "caller-key-1234", "client": "caller-key-1234"}
    assert os.environ["MISTRAL_API_KEY"] == "ambient-api"
    assert os.environ["MISTRAL_CLIENT_API_KEY"] == "ambient-client"
    assert not ai_service.is_mistral_error(result)


@pytest.mark.parametrize("policy", ["default-src 'self'", "default-src 'self'; img-src data:"])
def test_csp_override_without_script_src_still_gets_nonce(
    monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    from flask import Flask

    from security_config import init_security

    monkeypatch.setenv("CSP_DEFAULT_POLICY", policy)
    monkeypatch.delenv("MNS_PROD", raising=False)
    app = Flask(__name__)
    app.secret_key = "x" * 40
    init_security(app)

    @app.route("/ping")
    def ping() -> str:
        return "ok"

    header = app.test_client().get("/ping").headers.get("Content-Security-Policy", "")
    assert "script-src 'self' 'strict-dynamic'" in header
    assert "'nonce-" in header


def test_csp_override_with_script_src_is_left_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from flask import Flask

    from security_config import init_security

    monkeypatch.setenv("CSP_DEFAULT_POLICY", "default-src 'self'; script-src 'self' 'strict-dynamic'")
    monkeypatch.delenv("MNS_PROD", raising=False)
    app = Flask(__name__)
    app.secret_key = "x" * 40
    init_security(app)

    @app.route("/ping")
    def ping() -> str:
        return "ok"

    header = app.test_client().get("/ping").headers.get("Content-Security-Policy", "")
    assert header.count("script-src") == 1
    assert "default-src 'self'; script-src 'self' 'strict-dynamic'" in header


def test_nested_config_lock_is_fully_released_while_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import io as config_io

    lock = threading.RLock()
    monkeypatch.setattr(config_store, "_CONFIG_LOCK", lock)
    acquired = threading.Event()

    def fake_sleep(_seconds: float) -> None:
        def reader() -> None:
            with config_store._CONFIG_LOCK:
                acquired.set()

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        assert acquired.wait(timeout=2.0)
        thread.join(timeout=2.0)

    monkeypatch.setattr(config_io.time, "sleep", fake_sleep)
    lock.acquire()
    lock.acquire()
    try:
        config_io._sleep_releasing_config_lock(0.01)
        # Both recursion depths were restored: this thread still owns the lock.
        assert lock._is_owned()
        assert lock.acquire(blocking=False)
        lock.release()
    finally:
        lock.release()
        lock.release()
    assert not lock._is_owned()


def test_save_config_passes_lock_releasing_sleep_to_atomic_write(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from config import io as config_io

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    lock = threading.RLock()
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "LEGACY_CONFIG_FILE", tmp_path / "legacy.json")
    monkeypatch.setattr(config_store, "_CONFIG_LOCK", lock)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
    monkeypatch.setattr(config_io, "_sweep_stale_tmp_files", lambda *a, **k: 0)
    monkeypatch.setattr(config_io, "_ensure_runtime_dir", lambda: None)

    captured: dict[str, Any] = {}
    sleep_calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(config_io, "_sleep_releasing_config_lock", fake_sleep)

    def fake_write(data: dict, tmp: Any, target: Any, lock_file: Any, sleep_fn: Any = None) -> None:
        captured["sleep_fn"] = sleep_fn
        assert sleep_fn is fake_sleep
        sleep_fn(0.0)

    monkeypatch.setattr(config_io, "_write_and_replace_with_lock", fake_write)
    config_io.save_config({"mistral_model": "m"})
    assert captured["sleep_fn"] is fake_sleep
    assert sleep_calls == [0.0]


def test_disk_cache_waits_for_process_lock_without_holding_thread_lock(
    tmp_path: Any,
) -> None:
    from utils import disk_cache as dc_mod

    cache = dc_mod.StockDiskCache(cache_dir=tmp_path / "dc", default_ttl=60, max_entries=10)
    holder_ready = threading.Event()
    release_holder = threading.Event()
    reader_done = threading.Event()

    def hold_process_lock() -> None:
        with cache._process_lock():
            holder_ready.set()
            release_holder.wait(5.0)

    holder = threading.Thread(target=hold_process_lock, daemon=True)
    holder.start()
    assert holder_ready.wait(2.0)

    def reader() -> None:
        cache.get("missing")
        reader_done.set()

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    # While the reader polls the cross-process lock, the in-process lock must
    # stay free so other cache users on this process are not stalled.
    acquired = cache._lock.acquire(timeout=1.0)
    if acquired:
        cache._lock.release()
    release_holder.set()
    holder.join(5.0)
    reader_thread.join(5.0)
    assert acquired is True
    assert reader_done.is_set()


def test_disk_cache_cleanup_failure_degrades_and_schedules_retry(tmp_path: Any) -> None:
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=tmp_path / "dc", default_ttl=60, max_entries=10)
    now = time.monotonic()

    def boom() -> int:
        raise ValueError("bad entry")

    cache._remove_stale_entries = boom  # type: ignore[method-assign]
    assert cache.get("missing") is None
    # The retry timestamp is back-dated by (interval - backoff), so it may be
    # negative when the machine's monotonic clock is younger than the interval
    # (e.g. a freshly booted CI runner). Assert the retry schedule, not a sign.
    assert cache._last_cleanup_mono < now + 1.0
    assert cache._last_cleanup_mono > now - 600.0 + 50.0
    # Failure schedules a retry sooner than the full cleanup interval and does
    # not repeat on every cache read inside the backoff window.
    assert cache._maybe_run_cleanup() is False

    cache._remove_stale_entries = lambda: 0  # type: ignore[method-assign]
    cache._last_cleanup_mono = now - 600.0 - 1.0
    assert cache._maybe_run_cleanup() is True


def test_ddgs_retry_wait_honors_shutdown_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from app_state import app_state
    from services.search import ddgs as ddgs_mod

    shutdown = threading.Event()
    shutdown.set()
    monkeypatch.setattr(app_state.execution, "shutdown_event", shutdown)
    started = time.monotonic()
    assert ddgs_mod._wait_retry_delay(5.0, None) is True
    assert time.monotonic() - started < 1.0

    cancel = threading.Event()
    cancel.set()
    assert ddgs_mod._wait_retry_delay(5.0, cancel) is True


def test_atomic_write_dispatch_accepts_sleep_fn() -> None:
    from config import atomic_write

    assert "sleep_fn" in inspect.signature(
        atomic_write._write_and_replace_with_lock
    ).parameters
    assert "sleep_fn" in inspect.signature(
        atomic_write._write_and_replace_with_fcntl_lock
    ).parameters
    assert "sleep_fn" in inspect.signature(
        atomic_write._write_and_replace_with_msvcrt_lock
    ).parameters
