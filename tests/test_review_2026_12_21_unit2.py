"""Regression tests for Unit 2 (REV-07 partial, REV-10) fixes."""

from __future__ import annotations

import subprocess
import sys

import pytest

from app import app as flask_app


@pytest.fixture()
def client():
    with flask_app.test_client() as test_client:
        yield test_client


def test_rev07_credentials_get_denies_untrusted_origin_without_proxy_fix(client, monkeypatch):
    monkeypatch.setenv("MNS_ALLOW_REMOTE_API", "1")
    monkeypatch.setenv("MNS_PROXY_FIX", "0")
    monkeypatch.setenv("MNS_ADMIN_TOKEN", "x" * 40)

    resp = client.get(
        "/api/credentials",
        headers={"Origin": "https://evil.example", "X-MNS-Admin-Token": "x" * 40},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["details"]["reason"] == "untrusted origin"


def test_rev10_routes_system_imports_cleanly_before_api_system():
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from routes.system.csp_report import _sanitize_csp_report_for_log; import routes.system",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
