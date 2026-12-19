"""Unit 6 comprehensive review fixes regression tests (2026-11-28)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_host_launcher_template_sets_utf8_codepage_silently() -> None:
    template = (ROOT / "native_host" / "host_launcher.cmd.template").read_text(encoding="utf-8")
    lines = [line.strip() for line in template.splitlines() if line.strip()]
    assert lines[0].lower() == "@echo off"
    assert lines[1].lower() == "chcp 65001 >nul 2>nul"


def test_native_host_posix_temp_dir_scoping_and_ledger_nofollow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from native_host import native_host as nh
    from native_host import start_backend as sb

    # Verify UID-scoped directory name on POSIX vs default on Windows
    monkeypatch.setattr(os, "getuid", lambda: 1042, raising=False)
    assert nh._temp_fallback_dir_name() == "mistral_nex_stocks-1042"
    assert sb._temp_fallback_dir_name() == "mistral_nex_stocks-1042"

    # Reject foreign-owned fallback directory on POSIX
    foreign_dir = tmp_path / "mistral_nex_stocks-1042"
    foreign_dir.mkdir(parents=True)
    monkeypatch.setattr(
        nh.os,
        "lstat",
        lambda _p: SimpleNamespace(st_mode=0o040755, st_uid=9999),
    )
    assert nh._ensure_secure_temp_dir(foreign_dir) is False

    monkeypatch.setattr(
        sb.os,
        "lstat",
        lambda _p: SimpleNamespace(st_mode=0o040755, st_uid=9999),
    )
    with pytest.raises(OSError, match="not owned by current user"):
        sb._ensure_secure_fallback_dir(foreign_dir)

    # _sliding_window_allow uses O_NOFOLLOW when available
    captured_flags: list[int] = []
    ledger_file = tmp_path / "ledger.json"
    monkeypatch.setattr(nh, "_RATE_LIMIT_LEDGER_PATH", ledger_file)
    monkeypatch.setattr(nh, "_rate_limit_ledger_disabled", False)
    monkeypatch.setattr(nh.os, "O_NOFOLLOW", 0x20000, raising=False)
    monkeypatch.setattr(nh, "_ledger_lock", lambda _fd: False)
    monkeypatch.delattr(os, "getuid", raising=False)

    orig_open = os.open

    def _spy_open(path, flags, mode=0o777):
        if Path(path) == ledger_file:
            captured_flags.append(flags)
            flags = flags & ~0x20000
        return orig_open(path, flags, mode)

    monkeypatch.setattr(nh.os, "open", _spy_open)
    nh._sliding_window_allow("test_bucket", [], 10, 1.0)
    assert len(captured_flags) == 1
    assert captured_flags[0] & 0x20000


def test_token_bucket_fails_closed_when_ledger_lock_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Secret-disclosing buckets must not fall open on a ledger lock timeout."""
    from native_host import native_host as nh

    ledger_file = tmp_path / "ledger.json"
    monkeypatch.setattr(nh, "_RATE_LIMIT_LEDGER_PATH", ledger_file)
    monkeypatch.setattr(nh, "_rate_limit_ledger_disabled", False)
    monkeypatch.setattr(nh, "_ledger_lock", lambda _fd: False)
    monkeypatch.setattr(nh, "_token_action_timestamps", [])
    assert nh._check_token_action_rate_limit() is False

    # The general IPC bucket keeps its availability fallback.
    monkeypatch.setattr(nh, "_rate_limit_timestamps", [])
    assert nh._check_rate_limit() is True


def test_ledger_write_handles_short_and_failed_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short os.write must be completed, not zero-padded to invalid JSON."""
    import json

    from native_host import native_host as nh

    ledger_path = tmp_path / "ledger.json"
    fd = os.open(ledger_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        real_write = os.write
        calls: list[int] = []

        def _short_write(target_fd: int, data: bytes) -> int:
            calls.append(len(data))
            return real_write(target_fd, bytes(data[:3]))

        monkeypatch.setattr(nh.os, "write", _short_write)
        nh._ledger_write(fd, {"ipc": [1.5, 2.5], "token": [3.5]})
        monkeypatch.undo()

        assert len(calls) > 1, "expected the write to be split across calls"
        os.lseek(fd, 0, os.SEEK_SET)
        stored = json.loads(os.read(fd, 65536).decode("utf-8"))
        assert stored == {"ipc": [1.5, 2.5], "token": [3.5]}

        monkeypatch.setattr(nh.os, "write", lambda _fd, _data: 0)
        with pytest.raises(OSError, match="short write"):
            nh._ledger_write(fd, {"ipc": [1.0]})
    finally:
        os.close(fd)


def test_background_js_startup_session_hydration_does_not_resurrect_rejected_token() -> None:
    node = shutil.which("node")
    assert node is not None, "Node.js is required for extension tests"

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("vm");

let storedSessionCallback = null;
const source = fs.readFileSync("chrome_extension/background.js", "utf8");
const prefix = source.split("let mnsExtensionTokenInflight = null;")[0];

const context = {
  chrome: {
    storage: {
      local: {
        get: (_keys, cb) => cb({}),
        remove: () => undefined,
      },
      session: {
        get: (_keys, cb) => {
          storedSessionCallback = cb;
          return undefined;
        },
      },
    },
  },
  console: { log() {}, warn() {}, error() {} },
};

vm.runInNewContext(
  `${prefix}
   // Simulate forced refresh starting before initial storage.session.get callback fires:
   mnsExtensionTokenGeneration = 1;
   mnsExtensionTokenForceInflight = Promise.resolve("fresh-token");
   this._getToken = () => mnsExtensionToken;
  `,
  context,
);

assert.equal(typeof storedSessionCallback, "function");
storedSessionCallback({ mnsExtensionToken: "stale-rejected-token" });
assert.equal(context._getToken(), null);
"""
    res = subprocess.run(
        [node, "-"],
        cwd=ROOT,
        input=script,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node check failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
