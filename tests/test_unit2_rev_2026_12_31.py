"""Regression tests for Unit 2 review fixes (REV-04, REV-05, REV-06, REV-07)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import trend_sources
from utils import networking, storage


def test_rev04_leftover_legacy_user_stocks_retried_and_memoized(tmp_path, monkeypatch):
    """REV-04: transient unlink failure retries removal on next load, then memoizes."""
    legacy = tmp_path / "user_stocks.json"
    target = tmp_path / "user_stocks.enc"
    legacy_payload = {"us": [{"symbol": "AAPL"}], "jp": []}
    legacy.write_text(json.dumps(legacy_payload), encoding="utf-8")

    monkeypatch.setattr(storage, "_get_legacy_user_stocks_path", lambda: legacy)
    monkeypatch.setattr(storage, "_get_user_stocks_path", lambda: target)
    monkeypatch.setattr(storage, "_LEGACY_MIGRATION_DONE", {})
    monkeypatch.setattr(storage, "_PENDING_LEGACY_UNLINK", set())

    real_unlink = Path.unlink
    unlink_calls = {"n": 0}

    def flaky_unlink(self, *args, **kwargs):
        if self == legacy:
            unlink_calls["n"] += 1
            if unlink_calls["n"] == 1:
                raise PermissionError("simulated AV lock")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    memo_key = (str(legacy), str(target))

    assert storage._migrate_legacy_user_stocks() is True
    assert target.exists()
    assert legacy.exists()
    assert not storage._LEGACY_MIGRATION_DONE.get(memo_key)

    # Second call retries unlink of leftover plaintext legacy file and sets memo.
    assert storage._migrate_legacy_user_stocks() is True
    assert not legacy.exists()
    assert storage._LEGACY_MIGRATION_DONE.get(memo_key) is True
    assert unlink_calls["n"] == 2

    # Third call hits memo fast path without re-parsing target.
    check_spy = MagicMock(side_effect=AssertionError("should use memo fast path"))
    monkeypatch.setattr(storage, "_user_stocks_target_is_complete", check_spy)
    assert storage._migrate_legacy_user_stocks() is True
    check_spy.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        "127.0.0.1:0",
        "127.0.0.1:65536",
        "127.0.0.1:99999",
        "127.0.0.1:notaport",
        "127.0.0.1:",
        "localhost:0",
        "localhost:99999",
        "localhost:",
        "localhost:evil",
        "localhost:\u00b2",
        "127.0.0.1:" + "9" * 5000,
        "[::1]:0",
        "[::1]:65536",
        "[::1]:\u00b2",
    ],
)
def test_rev05_is_loopback_ip_rejects_invalid_ports(value):
    assert networking._is_loopback_ip(value) is False


@pytest.mark.parametrize(
    "value",
    [
        "127.0.0.1",
        "127.0.0.1:5000",
        "127.0.0.1:65535",
        "localhost",
        "localhost:8080",
        "::1",
        "[::1]:5000",
        "::ffff:127.0.0.1",
    ],
)
def test_rev05_is_loopback_ip_accepts_valid_loopback_addresses(value):
    assert networking._is_loopback_ip(value) is True


def test_rev06_request_json_parses_utf8_bom(monkeypatch):
    """REV-06: valid UTF-8 JSON with a leading BOM must parse cleanly."""
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"Content-Type": "application/json"}
    resp.content = b'\xef\xbb\xbf{"items": [1, 2]}'
    resp.encoding = "utf-8"
    resp.raise_for_status.return_value = None
    resp.close.return_value = None

    monkeypatch.setattr(trend_sources, "_trend_get_with_safe_redirects", lambda *a, **kw: resp)

    assert trend_sources._request_json("https://example.com/data.json") == {"items": [1, 2]}


def test_rev07_trend_get_skips_unused_requests_session_in_production_path(monkeypatch):
    """REV-07: default path skips allocating requests.Session; monkeypatch still works."""
    fake_resp = MagicMock(status_code=200, headers={})
    pinned_spy = MagicMock(return_value=fake_resp)
    monkeypatch.setattr(trend_sources, "_validate_public_http_url", lambda u, check_dns=True: u)
    monkeypatch.setattr(trend_sources, "_pinned_http_get", pinned_spy)

    with trend_sources._TREND_SESSION_LOCK:
        before_count = len(trend_sources._TREND_SESSIONS)

    resp = trend_sources._trend_get_with_safe_redirects(
        "https://example.com/feed", headers={"User-Agent": "test"}
    )
    assert resp is fake_resp
    pinned_spy.assert_called_once()
    with trend_sources._TREND_SESSION_LOCK:
        assert len(trend_sources._TREND_SESSIONS) == before_count

    # Monkeypatched _get_trend_session must still dispatch through fake_session.get.
    fake_session = MagicMock()
    fake_session.get.return_value = fake_resp
    monkeypatch.setattr(trend_sources, "_get_trend_session", lambda: fake_session)
    pinned_spy.reset_mock()

    resp2 = trend_sources._trend_get_with_safe_redirects(
        "https://example.com/feed", headers={"User-Agent": "test"}
    )
    assert resp2 is fake_resp
    pinned_spy.assert_not_called()
    fake_session.get.assert_called_once()
