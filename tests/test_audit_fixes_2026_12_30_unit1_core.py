"""Regression tests for Unit 1 audit fixes (2026-12-30): core & disk cache."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import session_manager as sm
import utils.disk_cache as disk_cache_mod


def test_fix01_pool_cap_does_not_evict_newly_created_session_in_get_session(monkeypatch) -> None:
    """FIX-01: get_session() must never evict/close the newly created session."""
    mgr = sm.YFinanceSessionManager()
    monkeypatch.setattr(sm, "YFINANCE_SESSION_POOL_MAX", 2)
    monkeypatch.setattr(sm, "CURL_CFFI_AVAILABLE", False)

    closed: list[object] = []
    created: list[MagicMock] = []

    def _make_fake_session() -> MagicMock:
        sess = MagicMock(name=f"sess_{len(created)}")
        sess.headers = {}
        sess.proxies = {}
        sess.close.side_effect = lambda s=sess: closed.append(s)
        created.append(sess)
        return sess

    with patch("requests.Session", side_effect=_make_fake_session):
        # Create 2 sessions and mark both as active so neither can be evicted.
        s1 = mgr._create_session("ua-1", ua_index=0)
        s2 = mgr._create_session("ua-2", ua_index=1)
        with mgr._active_sessions_lock:
            mgr._active_sessions.add(id(s1))
            mgr._active_sessions.add(id(s2))

        # Trigger get_session() from a new thread so it creates a 3rd session over cap.
        result: list[object] = []

        def _worker() -> None:
            result.append(mgr.get_session())

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5)
        assert len(result) == 1
        s3 = result[0]
        assert s3 is not s1 and s3 is not s2
        assert s3 not in closed
        assert mgr.is_session_alive(s3)


def test_fix01_pool_cap_does_not_evict_newly_created_session_in_create_session(
    monkeypatch,
) -> None:
    """FIX-01: _create_session() with defer_pool_cap=False must keep the new session alive."""
    mgr = sm.YFinanceSessionManager()
    monkeypatch.setattr(sm, "YFINANCE_SESSION_POOL_MAX", 1)
    monkeypatch.setattr(sm, "CURL_CFFI_AVAILABLE", False)

    closed: list[object] = []

    def _make_fake_session() -> MagicMock:
        sess = MagicMock()
        sess.headers = {}
        sess.proxies = {}
        sess.close.side_effect = lambda s=sess: closed.append(s)
        return sess

    with patch("requests.Session", side_effect=_make_fake_session):
        s1 = mgr._create_session("ua-1", ua_index=0)
        with mgr._active_sessions_lock:
            mgr._active_sessions.add(id(s1))

        s2 = mgr._create_session("ua-2", ua_index=1)
        assert s2 is not s1
        assert s2 not in closed
        assert mgr.is_session_alive(s2)


def test_fix03_remove_fields_recursive_breaks_on_first_lock_timeout(tmp_path: Path) -> None:
    """FIX-03: Wedged .cache.lock must fail fast after the first DiskCacheLockTimeout."""
    cache = disk_cache_mod.StockDiskCache(cache_dir=tmp_path)
    for i in range(5):
        (tmp_path / f"entry_{i}.json").write_text(
            json.dumps({"stored_at": 1.0, "secret": "x"}), encoding="utf-8"
        )

    attempts = 0

    @contextmanager
    def _timeout_lock():
        nonlocal attempts
        attempts += 1
        raise disk_cache_mod.DiskCacheLockTimeout("busy")
        yield  # pragma: no cover

    with patch.object(cache, "_process_lock", side_effect=_timeout_lock):
        migrated = cache.remove_fields_recursive(("secret",))

    assert migrated == 0
    assert attempts == 1


def test_fix03_remove_fields_recursive_breaks_on_lock_oserror(tmp_path: Path) -> None:
    """FIX-03: Unopenable .cache.lock (OSError) must fail fast on the first attempt."""
    cache = disk_cache_mod.StockDiskCache(cache_dir=tmp_path)
    for i in range(4):
        (tmp_path / f"entry_{i}.json").write_text(
            json.dumps({"stored_at": 1.0, "secret": "x"}), encoding="utf-8"
        )

    attempts = 0

    @contextmanager
    def _oserror_lock():
        nonlocal attempts
        attempts += 1
        raise OSError("permission denied")
        yield  # pragma: no cover

    with patch.object(cache, "_process_lock", side_effect=_oserror_lock):
        migrated = cache.remove_fields_recursive(("secret",))

    assert migrated == 0
    assert attempts == 1
