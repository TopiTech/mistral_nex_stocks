"""Pytest configuration and test isolation fixtures for Mistral Nex Stocks."""

from __future__ import annotations

import importlib.abc
import importlib.util
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

# Create a temporary directory for test-run files (to avoid corrupting workspace/user directories)
# Set environment variables BEFORE any other imports, so config_store and other modules
# resolve their paths inside this isolated temporary directory.
test_temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)

from tests.test_support import (
    MemoryKeyring,
    SynchronousExecutor,
    apply_all_test_patches,
    apply_baseline_test_env,
    get_baseline_test_env,
    get_shared_memory_keyring,
    reset_app_state_internals,
)

__all__ = [
    "MemoryKeyring",
    "SynchronousExecutor",
]

apply_baseline_test_env(test_temp_dir.name)
sys.modules["secretstorage"] = None  # type: ignore[assignment]

_BASELINE_TEST_ENV: dict[str, str] = get_baseline_test_env(test_temp_dir.name)

import keyring

_mem_keyring = get_shared_memory_keyring()
keyring.set_keyring(_mem_keyring)

import pytest


def pytest_configure(config):
    """Print diagnostic environment & collection startup info."""
    import glob
    import platform

    new_args: list[str] = []
    for arg in config.args:
        if "*" in arg or "?" in arg:
            expanded = glob.glob(arg)
            if expanded:
                new_args.extend(expanded)
            else:
                new_args.append(arg)
        else:
            new_args.append(arg)
    config.args = new_args

    print(
        f"\n[MNS TEST DIAGNOSTIC] Python {sys.version} on {platform.system()} ({platform.platform()})",
        flush=True,
    )
    print(
        f"[MNS TEST DIAGNOSTIC] MNS_SKIP_BOOTSTRAP={os.environ.get('MNS_SKIP_BOOTSTRAP')}",
        flush=True,
    )
    print(
        f"[MNS TEST DIAGNOSTIC] KEYRING_BACKEND={os.environ.get('PYTHON_KEYRING_BACKEND')}",
        flush=True,
    )


_collected_files: set[str] = set()


def pytest_collectstart(collector):
    """Log test file collection progress in real-time if verbose output is requested."""
    if (
        hasattr(collector, "config")
        and getattr(collector.config.option, "verbose", 0) > 0
        and hasattr(collector, "fspath")
    ):
        path_str = str(collector.fspath)
        if path_str.endswith(".py") and path_str not in _collected_files:
            _collected_files.add(path_str)
            print(f"[MNS COLLECTING START] {path_str}", flush=True)


def pytest_collectreport(report):
    """Log completion of test file collection for CI diagnostics in verbose mode."""
    if (
        hasattr(report, "nodeid")
        and report.nodeid.endswith(".py")
        and getattr(report, "config", None)
        and getattr(report.config.option, "verbose", 0) > 0
    ):
        print(
            f"[MNS COLLECTED OK] {report.nodeid} (items={len(getattr(report, 'result', []))})",
            flush=True,
        )


@pytest.fixture(scope="session", autouse=True)
def cleanup_global_executors():
    """Legacy fixture: kept for backward compatibility with shutdown_app_state dependency ordering."""
    yield


@pytest.fixture(scope="session", autouse=True)
def ensure_manifest_exists():
    """Ensure native host test manifest exists during test session.

    LIFECYCLE-12: the manifest is a gitignored machine artifact that several
    tests (tests/test_cors_security.py) parse from ``native_host/``. Under
    ``-n auto --dist=loadfile`` every xdist worker runs this fixture, so the
    creation must be atomic (temp file + ``os.replace``) to prevent torn reads,
    and the teardown unlink must be limited to single-process runs: a worker
    that unlinks at *its* session end could break tests still running on
    another worker. Under xdist the generated (installer-equivalent, gitignored)
    manifest is left in place rather than risking an early unlink race.
    """
    import json

    manifest_path = (
        Path(__file__).parent.parent / "native_host" / "com.mistral_nex_stocks.host.json"
    )
    created = False
    if not manifest_path.exists():
        template_path = (
            Path(__file__).parent.parent
            / "native_host"
            / "com.mistral_nex_stocks.host.json.template"
        )
        if template_path.exists():
            tmp_path = manifest_path.with_name(f"{manifest_path.name}.{os.getpid()}.tmp")
            try:
                data = json.loads(template_path.read_text(encoding="utf-8"))
                data["allowed_origins"] = ["chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef/"]
                tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                os.replace(tmp_path, manifest_path)
                created = True
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
    yield
    if created and manifest_path.exists() and os.environ.get("PYTEST_XDIST_WORKER") is None:
        try:
            manifest_path.unlink()
        except Exception:
            pass


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_temp_directory():
    """Ensure test_temp_dir is cleaned up on session completion after executors/logs stop."""
    yield
    try:
        logging.shutdown()
    except Exception:
        pass
    try:
        test_temp_dir.cleanup()
    except Exception:
        pass


@pytest.fixture(scope="session", autouse=True)
def shutdown_app_state(cleanup_global_executors, cleanup_test_temp_directory):
    """Cleanly shut down app_state executors on session finish."""
    yield
    try:
        from app_state import app_state

        app_state.shutdown_executors()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def isolate_and_restore_environment():
    """Snapshot and restore os.environ for every test to prevent cross-test pollution."""
    for base_key, base_val in _BASELINE_TEST_ENV.items():
        if os.environ.get(base_key) != base_val:
            os.environ[base_key] = base_val

    old_environ = dict(os.environ)
    try:
        yield
    finally:
        current_keys = list(os.environ.keys())
        for key in current_keys:
            if key not in old_environ:
                del os.environ[key]
        for key, value in old_environ.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
        for base_key, base_val in _BASELINE_TEST_ENV.items():
            if os.environ.get(base_key) != base_val:
                os.environ[base_key] = base_val


_BASELINE_APP_CONFIG: dict[str, Any] | None = None


class _BaselineAppCaptureLoader(importlib.abc.Loader):
    """Wrap the real loader for ``app`` once to snapshot baseline app.config."""

    def __init__(self, inner_loader: Any) -> None:
        self._inner = inner_loader

    def create_module(self, spec: Any) -> Any:
        create_fn = getattr(self._inner, "create_module", None)
        return create_fn(spec) if create_fn is not None else None

    def exec_module(self, module: Any) -> None:
        global _BASELINE_APP_CONFIG
        self._inner.exec_module(module)
        if _BASELINE_APP_CONFIG is None and hasattr(module, "app"):
            _BASELINE_APP_CONFIG = dict(module.app.config)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _OneShotAppFinder(importlib.abc.MetaPathFinder):
    """Intercept the initial ``import app`` without eagerly importing it."""

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if fullname != "app":
            return None
        try:
            if self in sys.meta_path:
                sys.meta_path.remove(self)
            spec = importlib.util.find_spec(fullname)
            if spec is not None and spec.loader is not None and hasattr(spec.loader, "exec_module"):
                spec.loader = _BaselineAppCaptureLoader(spec.loader)
            return spec
        except Exception:
            return None


if "app" not in sys.modules:
    sys.meta_path.insert(0, _OneShotAppFinder())


@pytest.fixture(autouse=True)
def reset_app_state():
    """Per-test fixture resetting global application state and persistence boundaries."""
    import config_store
    from session_manager import yf_session_manager

    def _clear_persisted_state():
        reset_app_state_internals()
        _mem_keyring.clear()
        if keyring.get_keyring() is not _mem_keyring:
            keyring.set_keyring(_mem_keyring)
        yf_session_manager._reset_for_testing()
        config_store._reset_legacy_merge_flag()
        config_store._CONFIG_CORRUPTED = False
        config_store._CONFIG_TRANSIENT_READ_FAILED = False
        try:
            import utils.networking as _networking

            _networking._cors_origins_cache = None
            _networking._cors_origins_cache_ts = 0.0
        except Exception:
            pass
        try:
            from app_state import app_state as _app_state

            with _app_state.market.user_stocks_lock:
                _app_state.market.user_stocks_load_error = False
            _sm = getattr(_app_state, "shutdown_manager", None)
            if _sm is not None:
                with _sm._lock:
                    _sm.shutdown_token = None
                    _sm.shutdown_token_used = False
        except Exception:
            pass
        for _f in (
            Path(test_temp_dir.name) / "ai_portfolios.json",
            Path(test_temp_dir.name) / "config.json",
            Path(test_temp_dir.name) / "user_stocks.json",
            Path(test_temp_dir.name) / "native_host_rate_limit.json",
            Path(test_temp_dir.name) / ".mns_shutdown_token",
            Path(test_temp_dir.name) / ".mns_shutdown_token.used",
            Path(test_temp_dir.name) / ".backend.pid",
            Path(test_temp_dir.name) / ".backend.start.lock",
            # Chat history lives in the shared session temp dir. Without
            # removing it, rows inserted by one test leak into later tests
            # (assertions like ``len(store) >= 1`` then pass vacuously).
            Path(test_temp_dir.name) / "chat_history.db",
            Path(test_temp_dir.name) / "chat_history.db-wal",
            Path(test_temp_dir.name) / "chat_history.db-shm",
        ):
            try:
                _f.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            from utils.chat_history import _reset_db_state

            _reset_db_state()
        except Exception:
            pass
        # The embeddings cache is module-global and keyed only by text hash:
        # a test that seeds a fixed text (e.g. "hello") would otherwise leak
        # into later tests sharing the same xdist worker (--dist=loadfile).
        _embeddings_service: Any = sys.modules.get("services.embeddings_service")
        if _embeddings_service is not None:
            with _embeddings_service._EMBEDDINGS_CACHE_LOCK:
                _embeddings_service._EMBEDDINGS_CACHE.clear()
        # LIFECYCLE-11: the native host caches its verified caller-ancestry
        # verdict process-wide; reset it per test so tests that patch
        # ``_get_ancestor_process_names`` keep observing per-call evaluation.
        _nh: Any = sys.modules.get("native_host.native_host")
        if _nh is not None:
            _nh._reset_caller_ancestry_cache()
            with _nh._rate_limit_lock:
                _nh._rate_limit_timestamps.clear()
                _nh._token_action_timestamps.clear()
            _nh._rate_limit_ledger_disabled = False
            try:
                _nh._RATE_LIMIT_LEDGER_PATH.unlink(missing_ok=True)
            except Exception:
                pass

    _clear_persisted_state()
    _app_mod_before = sys.modules.get("app")
    if _BASELINE_APP_CONFIG is None and _app_mod_before is not None and hasattr(_app_mod_before, "app"):
        _saved_app_config: dict[str, Any] | None = dict(_app_mod_before.app.config)
    elif _app_mod_before is not None and hasattr(_app_mod_before, "app"):
        _saved_app_config = dict(_app_mod_before.app.config)
    else:
        _saved_app_config = _BASELINE_APP_CONFIG
    try:
        yield
    finally:
        _restore_cfg = _saved_app_config if _saved_app_config is not None else _BASELINE_APP_CONFIG
        if _restore_cfg is not None:
            _app_mod_after = sys.modules.get("app")
            if _app_mod_after is not None and hasattr(_app_mod_after, "app"):
                _cfg = _app_mod_after.app.config
                for _k in list(_cfg.keys()):
                    if _k not in _restore_cfg:
                        _cfg.pop(_k, None)
                for _k, _v in _restore_cfg.items():
                    if _k not in _cfg or _cfg.get(_k) != _v:
                        _cfg[_k] = _v
        _clear_persisted_state()
        try:
            import app_bg as _bg

            _bg.schedule_sync_all_stocks_now = lambda *a, **kw: False  # type: ignore[assignment]
            _bg.announce_current_market_state = lambda: None  # type: ignore[assignment]
            _bg.fetch_stocks_batch = lambda items, snapshot_ts_ms=None, **kwargs: []  # type: ignore[assignment]
            _bg.fetch_index_data = lambda *a, **kw: None  # type: ignore[assignment]
            if "app" in sys.modules:
                import app as _app_mod_warmup

                def _noop_schedule_news_warmup() -> None:
                    return None

                if hasattr(_app_mod_warmup, "schedule_news_warmup"):
                    _app_mod_warmup.schedule_news_warmup = _noop_schedule_news_warmup
        except Exception:
            pass


@pytest.fixture
def client():
    """Reusable Flask test client fixture with CSRF disabled for convenience."""
    from app import app

    had_csrf = "WTF_CSRF_ENABLED" in app.config
    orig_csrf = app.config.get("WTF_CSRF_ENABLED")
    app.config["WTF_CSRF_ENABLED"] = False
    try:
        with app.test_client() as test_client:
            yield test_client
    finally:
        if had_csrf:
            app.config["WTF_CSRF_ENABLED"] = orig_csrf
        else:
            app.config.pop("WTF_CSRF_ENABLED", None)


@pytest.fixture
def temp_config_file():
    """Reusable temporary configuration file fixture with auto-cleanup."""
    from tests import create_temp_config

    path = create_temp_config()
    yield path
    try:
        if path.exists():
            path.unlink(missing_ok=True)
    except Exception:
        pass


# Apply module-level test monkeypatches (caches, executors, stubs)
apply_all_test_patches(Path(test_temp_dir.name))
