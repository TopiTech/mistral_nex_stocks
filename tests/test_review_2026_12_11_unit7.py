"""Regression tests for Unit 7 fixes (Chrome Extension, Native Host, Verification Scripts, CI & Tooling)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for JS/MJS verification tests")
    return subprocess.run(
        [node, "-"],
        input=script,
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )


def test_unit7_posix_trust_checks_mode_022_uid_and_disables_proc_cmdline_fallback() -> None:
    from native_host import native_host as nh

    with patch.object(nh.os, "stat", return_value=SimpleNamespace(st_mode=0o755)):
        assert nh._posix_executable_path_is_trusted("/usr/bin/chrome") is True
    with patch.object(nh.os, "stat", return_value=SimpleNamespace(st_mode=0o775)):
        assert nh._posix_executable_path_is_trusted("/usr/bin/chrome") is False
    with patch.object(nh.os, "stat", return_value=SimpleNamespace(st_mode=0o755, st_uid=1000)):
        assert nh._posix_executable_path_is_trusted("/usr/bin/chrome") is False
    with patch.object(nh.os, "stat", return_value=SimpleNamespace(st_mode=0o755, st_uid=0)):
        assert nh._posix_executable_path_is_trusted("/usr/bin/chrome") is True

    # Real /proc (enforce_path_trust=True) must never fall back to /proc/<ppid>/cmdline.
    nh_src = (ROOT / "native_host" / "native_host.py").read_text(encoding="utf-8")
    assert "elif not exe_resolved_untrusted and not enforce_path_trust:" in nh_src


def test_unit7_token_endpoints_reject_when_backend_verification_is_false(
    tmp_path: Path,
) -> None:
    from native_host import native_host as nh

    valid_id = "abcdefghijklmnopqrstuvwxyz123456"
    token_file = tmp_path / ".mns_shutdown_token"
    token_file.write_text(json.dumps({"scheme": "fernet", "value": "enc"}), encoding="utf-8")

    for action in ("get_shutdown_token", "get_extension_api_token"):
        sent: list[dict[str, object]] = []
        req = {"extensionId": valid_id, "action": action}
        with (
            patch.object(nh, "read_message", side_effect=[req, None]),
            patch.object(nh, "send_message", side_effect=sent.append),
            patch.object(nh, "_check_rate_limit", return_value=True),
            patch.object(nh, "_token_action_allowed", return_value=True),
            patch.object(nh, "is_backend_healthy_once", return_value=True),
            patch.object(nh, "get_backend_verification", return_value=False),
            patch.object(nh, "_load_allowed_manifest_origins", return_value={valid_id}),
            patch("sys.argv", ["native_host.py", f"chrome-extension://{valid_id}/"]),
            patch.object(nh, "_get_ancestor_process_names", return_value=["chrome.exe"]),
            patch("config_store.APP_DATA_DIR", tmp_path),
            patch("credential_manager.get_or_create_extension_api_token") as get_ext_token,
        ):
            nh.main()
        assert len(sent) == 1
        assert sent[0]["ok"] is False
        assert "verification failed" in str(sent[0]["error"]).lower()
        assert "token" not in sent[0]
        get_ext_token.assert_not_called()


def test_unit7_start_backend_pid_path_verification_and_stale_no_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from native_host import start_backend as sb

    evil_proc = MagicMock()
    evil_proc.cmdline.return_value = ["python", "/tmp/evil/app.py"]
    evil_proc.cwd.return_value = str(ROOT)
    with patch.object(sb.psutil, "Process", return_value=evil_proc):
        assert sb._pid_is_backend_process(1234) is False

    rel_evil_proc = MagicMock()
    rel_evil_proc.cmdline.return_value = ["python", "app.py"]
    rel_evil_proc.cwd.return_value = str(tmp_path)
    with patch.object(sb.psutil, "Process", return_value=rel_evil_proc):
        assert sb._pid_is_backend_process(1234) is False

    legit_proc = MagicMock()
    legit_proc.cmdline.return_value = ["python", "app.py"]
    legit_proc.cwd.return_value = str(ROOT)
    with patch.object(sb.psutil, "Process", return_value=legit_proc):
        assert sb._pid_is_backend_process(1234) is True

    # Stale dead PID with NO listener bound on target port returns None rather than False.
    pid_file = tmp_path / ".backend.pid"
    pid_file.write_text("99999", encoding="utf-8")
    monkeypatch.setattr(sb, "PID_FILE", pid_file)
    monkeypatch.setattr(sb, "_LEGACY_PID_FILE", tmp_path / "legacy.pid")
    monkeypatch.setattr(sb, "is_running", lambda pid: False)
    monkeypatch.setattr(sb, "_pid_is_backend_process", lambda pid: False)
    monkeypatch.setattr(sb.psutil, "net_connections", lambda kind="inet": [])
    assert sb.get_backend_verification(5000) is None


def test_unit7_pre_command_guard_redirections_and_short_clusters() -> None:
    guard_path = ROOT / ".agents" / "scripts" / "pre_command_guard.py"
    spec = importlib.util.spec_from_file_location("pre_command_guard_u7", guard_path)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    # 1. >& / <& / &> / &>> stay within the rg command segment instead of splitting on '&'.
    out_redir = guard.process_command("rg foo 2>&1")
    assert out_redir.endswith(" .")
    out_both = guard.process_command("rg foo &> out.log")
    assert out_both.endswith(" .")

    # 2. Redirection after '--' is skipped rather than treated as a search path.
    out_dashdash = guard.process_command("rg -- foo 1> out.txt")
    assert out_dashdash.endswith(" .")

    # 3. Bundled short flags ending in a value flag (-iC 3) consume '3' properly.
    out_cluster_only_pattern = guard.process_command("rg -iC 3 foo")
    assert out_cluster_only_pattern.endswith(" .")
    out_cluster_with_path = guard.process_command("rg -iC 3 foo src/")
    assert not out_cluster_with_path.endswith(" .")


def test_unit7_extension_popup_url_validation_and_content_one_char_noise() -> None:
    popup_probe = _run_node(
        """
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync("chrome_extension/popup.js", "utf8");
const fnStart = src.indexOf("function isInjectableUrl(");
const fnEnd = src.indexOf("let detectorGeneration", fnStart);
const snippet = src.slice(fnStart, fnEnd);

for (const withURL of [true, false]) {
  const ctx = {
    RegExp,
    console,
    ...(withURL ? { URL } : {}),
  };
  vm.createContext(ctx);
  vm.runInContext(`${snippet}; globalThis.isInjectableUrl = isInjectableUrl;`, ctx);

  assert.strictEqual(ctx.isInjectableUrl("brave://settings"), false);
  assert.strictEqual(ctx.isInjectableUrl("extension://abcd/page.html"), false);
  assert.strictEqual(ctx.isInjectableUrl("file:///C:/test.html"), false);
  assert.strictEqual(ctx.isInjectableUrl("https://chromewebstore.google.com/detail/x"), false);
  assert.strictEqual(ctx.isInjectableUrl("https://chrome.google.com/webstore/category/ext"), false);
  assert.strictEqual(ctx.isInjectableUrl("https://microsoftedge.microsoft.com/addons/detail/x"), false);
  // Query parameter mention must NOT false-positive as a store URL.
  assert.strictEqual(ctx.isInjectableUrl("https://example.com/?ref=chromewebstore.google.com"), true);
  assert.strictEqual(ctx.isInjectableUrl("https://example.com/news"), true);
}
process.stdout.write("OK");
"""
    )
    assert popup_probe.returncode == 0, popup_probe.stderr
    assert popup_probe.stdout == "OK"

    content_probe = _run_node(
        """
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync("chrome_extension/content.js", "utf8");
const listeners = [];
const nodes = [
  {
    nodeValue: "Choose Plan B or Option Z without market context; keep $X and MSFT.",
    parentElement: { tagName: "P", isContentEditable: false, closest: () => null },
  },
];
let idx = -1;
const ctx = {
  window: { location: { href: "https://example.com" } },
  document: {
    title: "Test",
    body: {},
    createTreeWalker: () => ({ nextNode: () => (++idx < nodes.length ? nodes[idx] : null) }),
  },
  NodeFilter: { SHOW_TEXT: 4, FILTER_REJECT: 2, FILTER_ACCEPT: 1, FILTER_SKIP: 3 },
  chrome: { runtime: { id: "ext-1", onMessage: { addListener: (fn) => listeners.push(fn) } } },
  console, Set, Map, RegExp, String, Array, Math,
};
vm.runInNewContext(src, ctx);
let reply = null;
listeners[0]({ action: "detectTickers" }, { id: "ext-1" }, (r) => { reply = r; });
const syms = new Set(reply.tickers.map((t) => t.symbol));
assert.strictEqual(syms.has("B"), false);
assert.strictEqual(syms.has("Z"), false);
assert.strictEqual(syms.has("X"), true);
assert.strictEqual(syms.has("MSFT"), true);
process.stdout.write("OK");
"""
    )
    assert content_probe.returncode == 0, content_probe.stderr
    assert content_probe.stdout == "OK"


def test_unit7_brace_matcher_and_safety_contracts_ast_and_regex_literals(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required")
    esm_probe = subprocess.run(
        [node, "--input-type=module", "-"],
        input="""
import assert from "node:assert";
import { extractFunction } from "./scripts/_brace_matcher.mjs";

const sample = `
function withRegex(input) {
  const cleaned = input.replace(/"/g, '\\\\"').replace(/}/g, '');
  return \\`val=\\${(() => cleaned)()}\\`;
}
const arrowExpr = (x) => x.replace(/}/g, "");
`;
const fn1 = extractFunction(sample, "withRegex", "sample.js");
assert(fn1.includes("cleaned"));
const fn2 = extractFunction(sample, "arrowExpr", "sample.js");
assert(fn2.includes("=> x.replace"));
console.log("OK");
""",
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert esm_probe.returncode == 0, esm_probe.stderr
    assert esm_probe.stdout.strip() == "OK"

    # Negative check for verify_ui_safety_contracts.mjs on closed-try JSON.parse and mid-line document.open
    (tmp_path / "templates").mkdir()
    (tmp_path / "static" / "js").mkdir(parents=True)
    (tmp_path / "chrome_extension").mkdir()
    (tmp_path / "scripts").mkdir()
    safety_src = (ROOT / "scripts" / "verify_ui_safety_contracts.mjs").read_text(encoding="utf-8")
    (tmp_path / "scripts" / "verify_ui_safety_contracts.mjs").write_text(
        safety_src, encoding="utf-8"
    )
    (tmp_path / "static" / "js" / "bad_parse.js").write_text(
        "try { JSON.parse(a); } catch (_e) {}\nconst parsed = JSON.parse(localStorage.getItem('k'));\n",
        encoding="utf-8",
    )
    res1 = subprocess.run(
        [node, str(tmp_path / "scripts" / "verify_ui_safety_contracts.mjs")],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res1.returncode != 0
    assert "storage JSON.parse outside try/catch" in (res1.stdout + res1.stderr)

    (tmp_path / "static" / "js" / "bad_parse.js").unlink()
    (tmp_path / "static" / "js" / "bad_doc.js").write_text(
        "const w = document.open();\n",
        encoding="utf-8",
    )
    res2 = subprocess.run(
        [node, str(tmp_path / "scripts" / "verify_ui_safety_contracts.mjs")],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res2.returncode != 0
    assert "HTML-string or dynamic code sink" in (res2.stdout + res2.stderr)


def test_unit7_diagnose_ps1_strictmode_and_run_app_bat_and_pyproject() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    mypy_cfg = pyproject["tool"]["mypy"]
    if "no-any-return" in mypy_cfg.get("disable_error_code", []):
        assert "warn_return_any" not in mypy_cfg

    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is not None:
        ps_check = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                (
                    "Set-StrictMode -Version Latest; "
                    "$manifest = '{\"name\":\"test-host\"}' | ConvertFrom-Json; "
                    "$prop = $manifest.PSObject.Properties['path']; "
                    "$p = if ($null -ne $prop) { $prop.Value } else { $null }; "
                    "if ($null -ne $p) { throw 'expected null' }; "
                    "'OK'"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert ps_check.returncode == 0, ps_check.stderr
        assert ps_check.stdout.strip() == "OK"

    if os.name == "nt":
        bat = ROOT / "run_app.bat"
        empty_dir = ROOT / ".pytest_cache"
        empty_dir.mkdir(exist_ok=True)
        env = dict(os.environ)
        env["PATH"] = str(empty_dir)
        env["MNS_ALLOW_UNLOCKED"] = '" & echo PWNED_UNEXPECTEDLY'
        res = subprocess.run(
            ["cmd", "/c", str(bat)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert res.returncode == 1
        assert "PWNED_UNEXPECTEDLY" not in (res.stdout + res.stderr)
