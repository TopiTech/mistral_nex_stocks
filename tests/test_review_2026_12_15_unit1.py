"""Regression tests for 2026-12-15 comprehensive code review — Unit 1."""

from __future__ import annotations

import ipaddress
import threading
from pathlib import Path
from unittest.mock import patch

import pytest


def test_g1_01_save_config_retries_after_transient_permission_error(tmp_path: Path) -> None:
    """G1-01: Transient PermissionError on os.replace() must not fail attempt 2 with FileExistsError."""
    import config.io as config_io
    import config_store

    target = tmp_path / "config.json"
    real_replace = config_io.os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | Path, dst: str | Path) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise PermissionError("transient AV/reader lock")
        real_replace(src, dst)

    with (
        patch.object(config_store, "CONFIG_FILE", target),
        patch.object(config_io.os, "replace", side_effect=flaky_replace),
        patch.object(config_io.time, "sleep"),
    ):
        written_key = config_io.save_config({"api_key": "test", "stocks": {"jp": [], "us": []}})

    assert attempts["count"] == 2
    assert written_key is not None
    assert target.exists()
    leftover_tmps = list(tmp_path.glob("config.json.*.tmp"))
    assert leftover_tmps == []


def test_g1_02_session_manager_discards_closing_sid_after_deferred_and_closed_retry() -> None:
    """G1-02: Deferred close (close_all during in-flight request) and closed-session retry must discard sid."""
    import session_manager as sm_mod

    mgr = sm_mod.YFinanceSessionManager()
    entered_request = threading.Event()
    allow_finish = threading.Event()
    closed_flags: list[bool] = []

    class FakeSession:
        def __init__(self, fail_first: bool = False) -> None:
            self.fail_first = fail_first
            self.closed = False
            self.headers: dict[str, str] = {}

        def request(self, *args: object, **kwargs: object) -> object:
            if self.fail_first:
                raise RuntimeError("session is closed")
            entered_request.set()
            assert allow_finish.wait(timeout=5.0)
            return type("Resp", (), {"status_code": 200})()

        def close(self) -> None:
            self.closed = True
            closed_flags.append(True)

    # Case 1: close_all() while request is in flight -> deferred close must discard sid.
    first_sess = FakeSession()
    with (
        patch.object(mgr, "_is_app_shutting_down", return_value=False),
        patch.object(sm_mod, "CURL_CFFI_AVAILABLE", True),
        patch.object(sm_mod, "curl_requests", type("M", (), {"Session": lambda **_kw: first_sess})),
    ):
        wrapped = mgr._create_session("Mozilla/5.0", 0)
        sid1 = id(wrapped)

        def run_inflight() -> None:
            wrapped.request("GET", "https://example.com")

        t = threading.Thread(target=run_inflight)
        t.start()
        assert entered_request.wait(timeout=5.0)
        mgr.close_all()
        assert sid1 in mgr._closing_sessions
        allow_finish.set()
        t.join(timeout=5.0)
    assert first_sess.closed is True
    assert sid1 not in mgr._closing_sessions
    assert sid1 not in mgr._deferred_close_sessions

    # Case 2: closed-session retry path also discards sid from _closing_sessions.
    sm_mod.YFinanceSessionManager._reset_for_testing()
    mgr2 = sm_mod.YFinanceSessionManager()
    failing_sess = FakeSession(fail_first=True)
    replacement_sess = FakeSession(fail_first=False)
    allow_finish.set()
    sessions_iter = iter([failing_sess, replacement_sess])
    with (
        patch.object(mgr2, "_is_app_shutting_down", return_value=False),
        patch.object(sm_mod, "CURL_CFFI_AVAILABLE", True),
        patch.object(
            sm_mod,
            "curl_requests",
            type("M", (), {"Session": staticmethod(lambda **_kw: next(sessions_iter))}),
        ),
    ):
        wrapped_fail = mgr2._create_session("Mozilla/5.0", 0)
        sid2 = id(wrapped_fail)
        resp = wrapped_fail.request("GET", "https://example.com")
    assert getattr(resp, "status_code", None) == 200
    assert failing_sess.closed is True
    assert sid2 not in mgr2._closing_sessions
    mgr2.close_all()
    sm_mod.YFinanceSessionManager._reset_for_testing()


def test_g1_03_session_manager_cleans_session_mono_ts_on_pool_cap_and_ua_rotation() -> None:
    """G1-03: _collect_pool_cap_evictions_locked and UA rotation remove evicted entries from _session_mono_ts."""
    import session_manager as sm_mod

    sm_mod.YFinanceSessionManager._reset_for_testing()
    mgr = sm_mod.YFinanceSessionManager()
    created: list[object] = []

    class DummySess:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def request(self, *args: object, **kwargs: object) -> object:
            return type("Resp", (), {"status_code": 200})()

        def close(self) -> None:
            return None

    def make_raw(**_kwargs: object) -> DummySess:
        s = DummySess()
        created.append(s)
        return s

    fake_cffi = type("M", (), {"Session": staticmethod(make_raw)})
    with (
        patch.object(sm_mod, "CURL_CFFI_AVAILABLE", True),
        patch.object(sm_mod, "curl_requests", fake_cffi),
        patch.object(sm_mod, "YFINANCE_SESSION_POOL_MAX", 2),
    ):
        s1 = mgr._create_session("Mozilla/5.0", 0)
        s2 = mgr._create_session("Mozilla/5.0", 0)
        s3 = mgr._create_session("Mozilla/5.0", 0)
        assert id(s1) not in mgr._session_mono_ts
        assert id(s2) in mgr._session_mono_ts
        assert id(s3) in mgr._session_mono_ts

    # Verify UA rotation via get_session() evicts old UA session from _session_mono_ts.
    mgr.close_all()
    mgr._local = threading.local()
    with (
        patch.object(sm_mod, "CURL_CFFI_AVAILABLE", True),
        patch.object(sm_mod, "curl_requests", fake_cffi),
        patch.object(sm_mod, "YFINANCE_SESSION_POOL_MAX", 10),
    ):
        mgr._ua_index = 0
        ua0 = mgr.get_session()
        ua0_id = id(ua0)
        assert ua0_id in mgr._session_mono_ts
        mgr._ua_index = 1
        ua1 = mgr.get_session()
        assert ua0_id not in mgr._session_mono_ts
        assert id(ua1) in mgr._session_mono_ts
    mgr.close_all()


@pytest.mark.parametrize(
    ("ip_text", "expected_non_global"),
    [
        ("64:ff9b::127.0.0.1", True),
        ("64:ff9b::10.0.0.1", True),
        ("64:ff9b::192.168.1.1", True),
        ("224.0.0.1", True),
        ("ff02::1", True),
        ("::ffff:127.0.0.1", True),
        ("8.8.8.8", False),
        ("2606:4700:4700::1111", False),
    ],
)
def test_g2_01_is_non_global_ip_blocks_nat64_embedded_and_multicast(
    ip_text: str, expected_non_global: bool
) -> None:
    """G2-01: _is_non_global_ip must reject NAT64-embedded private/loopback and multicast IPs."""
    from utils.networking import _is_non_global_ip

    addr = ipaddress.ip_address(ip_text)
    assert _is_non_global_ip(addr) is expected_non_global
