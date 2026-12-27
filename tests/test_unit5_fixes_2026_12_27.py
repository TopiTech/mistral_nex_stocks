"""Regression tests for Unit 5 extension & native host fixes (2026-12-27 full review)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from native_host import native_host

ROOT = Path(__file__).resolve().parent.parent


def test_sliding_window_allow_fails_closed_when_ledger_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed buckets must return False when the ledger is disabled or os.open fails."""
    monkeypatch.setattr(native_host, "_rate_limit_ledger_disabled", True)
    assert (
        native_host._sliding_window_allow(
            "token", [], 3, 30.0, fail_closed_on_lock_timeout=True
        )
        is False
    )

    monkeypatch.setattr(native_host, "_rate_limit_ledger_disabled", False)
    monkeypatch.setattr(
        os, "open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("denied"))
    )
    assert (
        native_host._sliding_window_allow(
            "token", [], 3, 30.0, fail_closed_on_lock_timeout=True
        )
        is False
    )
    # Restore disabled flag so other tests in the worker are unaffected.
    monkeypatch.setattr(native_host, "_rate_limit_ledger_disabled", False)


def test_win32_signature_failure_does_not_spawn_powershell_fallback() -> None:
    """When WinVerifyTrust explicitly returns non-zero, skip PowerShell fallback."""
    with (
        patch.object(os, "name", "nt"),
        patch.object(
            native_host, "_get_windows_win32_signature", return_value=("Invalid", "")
        ),
        patch.object(native_host, "_get_windows_powershell_signature") as mock_ps,
    ):
        result = native_host._get_windows_authenticode_signature(r"C:\fake\unsigned.exe")
    assert result == ("Invalid", "")
    mock_ps.assert_not_called()


def test_extension_polling_skips_port_refresh_and_cleans_health_retry_timer() -> None:
    """background.js supports refreshPort: false; popup.js passes it during loops and clears healthRetryTimer."""
    bg = (ROOT / "chrome_extension/background.js").read_text(encoding="utf-8")
    assert "{ refreshPort = true }" in bg
    assert "refreshPort: false" in bg

    popup = (ROOT / "chrome_extension/popup.js").read_text(encoding="utf-8")
    assert popup.count("refreshPort: false") >= 2
    assert 'window.addEventListener("pagehide", stopStockPolling);' in popup
    assert 'window.addEventListener("beforeunload", stopStockPolling);' in popup
    assert 'window.addEventListener("pagehide", clearHealthRetry);' in popup
    assert 'window.addEventListener("beforeunload", clearHealthRetry);' in popup
