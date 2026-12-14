"""Regression tests for 2026-12-15 comprehensive code review — Unit 7 (Extension, Native Host, CI)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_g8_01_posix_psutil_fallback_enforces_path_trust_fail_closed() -> None:
    """G8-01: psutil fallback fails closed on AccessDenied, empty exe, or untrusted exe when enforce_path_trust=True."""
    import native_host.native_host as nh

    class FakeParentAccessDenied:
        def exe(self) -> str:
            raise PermissionError("AccessDenied")

        def name(self) -> str:
            return "chrome"

    class FakeParentEmptyExe:
        def exe(self) -> str:
            return ""

        def name(self) -> str:
            return "chrome"

    class FakeParentUntrusted:
        def exe(self) -> str:
            return "/tmp/evil/chrome"

        def name(self) -> str:
            return "chrome"

    class FakeParentTrusted:
        def exe(self) -> str:
            return "/opt/google/chrome/chrome"

        def name(self) -> str:
            return "chrome"

    fake_proc = SimpleNamespace(
        parents=lambda: [
            FakeParentAccessDenied(),
            FakeParentEmptyExe(),
            FakeParentUntrusted(),
            FakeParentTrusted(),
        ]
    )
    fake_psutil = SimpleNamespace(Process=lambda _pid: fake_proc)
    orig_is_dir = Path.is_dir

    def _mock_is_dir(self: Path) -> bool:
        if str(self).replace("\\", "/") == "/proc":
            return False
        return orig_is_dir(self)

    with (
        patch.object(Path, "is_dir", _mock_is_dir),
        patch.object(
            nh,
            "_posix_executable_path_is_trusted",
            side_effect=lambda p: p == "/opt/google/chrome/chrome",
        ),
        patch.object(nh.importlib, "import_module", return_value=fake_psutil),
    ):
        ancestors = nh._get_posix_ancestor_process_names(
            max_depth=4, proc_dir="/proc", start_pid=None, enforce_path_trust=True
        )
    assert ancestors == ["chrome"]

    # Also verify that if ONLY AccessDenied / untrusted parents exist, ancestors is empty (fail closed).
    fake_proc_bad = SimpleNamespace(parents=lambda: [FakeParentAccessDenied(), FakeParentUntrusted()])
    fake_psutil_bad = SimpleNamespace(Process=lambda _pid: fake_proc_bad)
    with (
        patch.object(Path, "is_dir", _mock_is_dir),
        patch.object(nh, "_posix_executable_path_is_trusted", return_value=False),
        patch.object(nh.importlib, "import_module", return_value=fake_psutil_bad),
    ):
        ancestors_bad = nh._get_posix_ancestor_process_names(
            max_depth=4, proc_dir="/proc", start_pid=None, enforce_path_trust=True
        )
    assert ancestors_bad == []


def test_g8_02_extension_refresh_backend_port_resets_verified_on_non_ok() -> None:
    """G8-02: refreshBackendPort() resets backendVerified to null when native response is not ok."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync("chrome_extension/background.js", "utf8");
let nativeReply = { ok: true, port: 5000, verified: true };
const ctx = {
  console,
  URL,
  setTimeout,
  clearTimeout,
  Promise,
  Map,
  Set,
  chrome: {
    runtime: {
      id: "ext-test",
      onMessage: { addListener() {} },
      onInstalled: { addListener() {} },
      onStartup: { addListener() {} },
      sendNativeMessage: (_host, _msg, cb) => cb(nativeReply),
    },
    storage: { local: { get: (_k, cb) => cb({}), set: () => {}, remove: () => {} } },
    tabs: { create() {}, query(_q, cb) { cb([]); }, update() {}, onUpdated: { addListener() {} } },
    alarms: { create() {}, get(_name, cb) { if (cb) cb(null); }, onAlarm: { addListener() {} } },
    notifications: { create() {} },
    contextMenus: { create() {}, removeAll(cb) { if (cb) cb(); }, onClicked: { addListener() {} } },
    action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
    windows: { update() {} },
  },
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx, { filename: "background.js" });

(async () => {
  await ctx.refreshBackendPort();
  assert.strictEqual(vm.runInContext("backendVerified", ctx), true);

  nativeReply = { ok: false, error: "Rate limit exceeded" };
  await ctx.refreshBackendPort();
  assert.strictEqual(
    vm.runInContext("backendVerified", ctx),
    null,
    "non-ok get_backend_port must reset backendVerified to null",
  );
})();
"""
    res = subprocess.run(
        [node_bin, "-e", script],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, f"Node test failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


def test_g8_03_dependabot_sync_checks_symlink_before_uv_export() -> None:
    """G8-03: dependabot-sync.yml checks requirements-locked.txt symlink/type before writing to it."""
    wf = (ROOT_DIR / ".github/workflows/dependabot-sync.yml").read_text(encoding="utf-8")
    guard_pos = wf.find("-L requirements-locked.txt")
    export_pos = wf.find("uv export --locked --no-hashes --no-dev -o requirements-locked.txt")
    assert guard_pos != -1 and export_pos != -1
    assert guard_pos < export_pos
