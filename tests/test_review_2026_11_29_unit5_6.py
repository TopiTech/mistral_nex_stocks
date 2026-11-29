"""Regression tests for Unit 5 (Frontend) and Unit 6 (Extension & Native Host)."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from native_host import native_host, start_backend

ROOT = Path(__file__).resolve().parent.parent


def test_ext1_stdout_redirection_guard_tolerates_none_stderr(
    monkeypatch: pytest.MonkeyPatch,
):
    """EXT-1: StdoutRedirectionGuard must not raise AttributeError when sys.stderr is None."""
    guard = native_host.StdoutRedirectionGuard()
    monkeypatch.setattr(sys, "stderr", None)

    assert guard.write("hello") == 5
    guard.flush()
    with pytest.raises(io.UnsupportedOperation):
        guard.fileno()


def test_ext1_install_script_prefers_python_exe_and_filters_windowsapps():
    """EXT-1: install_host_windows.ps1 prefers python.exe over pythonw.exe and skips WindowsApps."""
    script = (ROOT / "native_host" / "install_host_windows.ps1").read_text(encoding="utf-8")
    idx_py = script.index("'.venv\\Scripts\\python.exe'")
    idx_pyw = script.index("'.venv\\Scripts\\pythonw.exe'")
    assert idx_py < idx_pyw
    assert "Microsoft\\WindowsApps" in script


def test_ext2_get_backend_verification_handles_stale_pid_with_live_backend_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """EXT-2: Stale dead .backend.pid falls back to verifying the live listening socket owner."""
    pid_file = tmp_path / ".backend.pid"
    pid_file.write_text("99999", encoding="utf-8")

    monkeypatch.setattr(start_backend, "PID_FILE", pid_file)
    monkeypatch.setattr(start_backend, "_LEGACY_PID_FILE", tmp_path / "legacy.pid")
    monkeypatch.setattr(start_backend, "is_running", lambda pid: False)
    monkeypatch.setattr(
        start_backend,
        "_pid_is_backend_process",
        lambda pid: pid == 4242,
    )

    fake_conn = SimpleNamespace(
        laddr=SimpleNamespace(port=5000),
        status="LISTEN",
        pid=4242,
    )
    monkeypatch.setattr(start_backend.psutil, "net_connections", lambda kind="inet": [fake_conn])

    assert start_backend.get_backend_verification(port=5000) is True

    # If a live unrelated process owns the port, verification must still return False
    foreign_conn = SimpleNamespace(
        laddr=SimpleNamespace(port=5000),
        status="LISTEN",
        pid=7777,
    )
    monkeypatch.setattr(start_backend.psutil, "net_connections", lambda kind="inet": [foreign_conn])
    assert start_backend.get_backend_verification(port=5000) is False


def test_ext3_background_js_rethrows_timeout_on_json_parse():
    """EXT-3: background.js rethrows TimeoutError/AbortError in res.json().catch()."""
    src = (ROOT / "chrome_extension" / "background.js").read_text(encoding="utf-8")
    assert 'err?.name === "TimeoutError" || err?.name === "AbortError"' in src
    assert "バックエンド応答の解析に失敗しました" in src


def test_fe_contracts_present_in_frontend_sources():
    """Unit 5 (FE-1..FE-8): Verify structural contracts in frontend sources."""
    index_js = (ROOT / "static" / "js" / "index_main.js").read_text(encoding="utf-8")
    assert "invalidatePendingPortfolioSnapshot" in index_js
    assert "setActiveTab(stock.market)" in index_js

    heatmap_js = (ROOT / "static" / "js" / "heatmap.js").read_text(encoding="utf-8")
    assert "DRAG_THRESHOLD_PX" in heatmap_js
    assert 'addEventListener("pointerdown", onPointerDown)' in heatmap_js

    ui_js = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    close_ai_idx = ui_js.index("function closeAiDrawer()")
    close_ai_block = ui_js[close_ai_idx : close_ai_idx + 300]
    assert "aiDrawerAbortController.abort()" in close_ai_block
    assert "aiDrawerSendGeneration += 1" in close_ai_block
    assert "chartInstances.get(canvas)?.resize()" in ui_js

    settings_js = (ROOT / "static" / "js" / "settings.js").read_text(encoding="utf-8")
    assert "Boolean(knownProvider) && selectedProvider !== knownProvider" in settings_js
    enter_idx = settings_js.index("mistralInput,")
    assert "agentSettingsInput," in settings_js[enter_idx : enter_idx + 200]

    ai_dive_js = (
        ROOT / "static" / "js" / "experimental" / "ai-dive-controller.js"
    ).read_text(encoding="utf-8")
    open_modal_idx = ai_dive_js.index("openModal(symbol, data)")
    assert "this._abortController.abort()" in ai_dive_js[open_modal_idx : open_modal_idx + 300]
