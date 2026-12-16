"""Regression tests for 2026-12-16 comprehensive code review — Unit 6."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> str:
    node = shutil.which("node")
    assert node is not None, "node is required"
    res = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, f"Node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return res.stdout


def test_d7_1_d7_2_d7_3_d8_frontend_contracts_in_node_vm() -> None:
    """D7-1/D7-2/D7-3/D8-1/D8-2/D8-3: Verify frontend drawer merge, purge, generations, setup URL, and guards."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// D7-1: getLatestStockForDrawer preserves fresher stateStock portfolio fields
const uiSrc = fs.readFileSync("static/js/ui.js", "utf8");
const fnStart = uiSrc.indexOf("function getLatestStockForDrawer(");
const fnEnd = uiSrc.indexOf("\nfunction formatDrawerPrice(");
const drawerFnSrc = uiSrc.slice(fnStart, fnEnd);
const uiCtx = {
  getStockByKey: () => ({ symbol: "AAPL", price: 190, shares: 10, avg_price: 150, avg_fx_rate: 152 }),
};
vm.runInNewContext(drawerFnSrc + "; this.getLatestStockForDrawer = getLatestStockForDrawer;", uiCtx);
const merged = uiCtx.getLatestStockForDrawer(
  { symbol: "AAPL", price: 185, shares: 5 },
  { dataset: { stockKey: "us:AAPL", market: "us" }, __stockData: { symbol: "AAPL", price: 195, shares: 5, avg_price: 140 } },
);
assert.strictEqual(merged.price, 195, "market price keeps fresher card snapshot");
assert.strictEqual(merged.shares, 10, "shares keeps authoritative stateStock");
assert.strictEqual(merged.avg_price, 150, "avg_price keeps authoritative stateStock");
assert.strictEqual(merged.avg_fx_rate, 152, "avg_fx_rate keeps authoritative stateStock");

// D7-2: _applyRemovalTombstone purges caches even when no DOM card exists
const rtSrc = fs.readFileSync("static/js/realtime_client.js", "utf8");
const rtStart = rtSrc.indexOf("_applyRemovalTombstone(symbol, data) {");
const rtEnd = rtSrc.indexOf("_applyPtsDeltasNow(deltas) {");
const rtMethodSrc = rtSrc.slice(rtStart, rtEnd);
const purgedKeys = [];
const rtCtx = {
  window: {
    state: { stocks: { us: [] }, invalidateStockKeyIndex() {} },
    purgeStockKeyCaches: (k) => purgedKeys.push(k),
  },
  document: { querySelectorAll: () => [], querySelector: () => null },
};
rtCtx.window.window = rtCtx.window;
vm.runInNewContext(`const helper = {
  domCache: new Map(),
  _getElements(sym) { return { wrappers: [], bareSymbol: sym, cleanCode: sym.replace(".T", "") }; },
  ${rtMethodSrc}
}; this.run = () => helper._applyRemovalTombstone("NVDA", { market: "us" });`, rtCtx);
rtCtx.run();
assert(purgedKeys.includes("us:NVDA"), "cache purged even without DOM wrappers");

// D8-1: screener.js and settings.js bump request generations on pagehide
for (const cfg of [
  { path: "static/js/screener.js", varName: "screenerRequestGeneration", extraCtx: { getVisibleColSpan: () => 8 } },
  { path: "static/js/settings.js", varName: "stocksLoadGeneration", extraCtx: {} },
]) {
  const src = fs.readFileSync(cfg.path, "utf8");
  const handlers = {};
  const win = {
    addEventListener: (ev, fn) => { (handlers[ev] = handlers[ev] || []).push(fn); },
    removeEventListener: () => {},
  };
  const ctx = {
    window: win,
    document: { addEventListener: () => {}, querySelectorAll: () => [], getElementById: () => null },
    localStorage: { getItem: () => null, setItem: () => {} },
    setTimeout,
    clearTimeout,
    console,
    ...cfg.extraCtx,
  };
  if (cfg.path.endsWith("screener.js")) {
    const modCtx = { ...ctx };
    const patched = src.replace(
      "let screenerRequestGeneration = 0;",
      "let screenerRequestGeneration = 0; window.__getGen = () => screenerRequestGeneration;"
    );
    vm.runInNewContext(patched, modCtx);
    const before = win.__getGen();
    handlers.pagehide.forEach((fn) => fn());
    assert.strictEqual(win.__getGen(), before + 1, "screener generation increments on pagehide");
  } else {
    vm.runInNewContext(src, ctx);
    const beforeStocks = vm.runInNewContext("stocksLoadGeneration", ctx);
    const beforeCreds = vm.runInNewContext("credentialsStateGeneration", ctx);
    handlers.pagehide.forEach((fn) => fn());
    assert.strictEqual(vm.runInNewContext("stocksLoadGeneration", ctx), beforeStocks + 1);
    assert.strictEqual(vm.runInNewContext("credentialsStateGeneration", ctx), beforeCreds + 1);
  }
}

// D8-2: setup.js accepts case-insensitive http/https scheme
const setupSrc = fs.readFileSync("static/js/setup.js", "utf8");
assert(setupSrc.includes("/^https?:\\/\\//i.test(baseUrl)"));

// D8-3: ai-dive-controller & orbit-renderer & api.js timer tracking
const diveSrc = fs.readFileSync("static/js/experimental/ai-dive-controller.js", "utf8");
assert(diveSrc.includes('typeof targetPrice !== "boolean"'));
const orbitSrc = fs.readFileSync("static/js/experimental/orbit-renderer.js", "utf8");
assert(orbitSrc.includes("this._orbitAssignmentCache.radii === this.radii"));
const apiSrc = fs.readFileSync("static/js/api.js", "utf8");
assert(apiSrc.includes("clearTimeout(bulkAnalyzeFavorites._progressHideTimer)"));
"""
    _run_node(script)


def test_d9_1_backend_verification_wsgi_and_reused_or_corrupt_pid(tmp_path: Path) -> None:
    """D9-1: _pid_is_backend_process accepts wsgi.py/wsgi:app; corrupt/reused PID checks port."""
    import native_host.start_backend as sb

    app_path = ROOT / "app.py"
    wsgi_path = ROOT / "wsgi.py"

    # wsgi.py accepted
    fake_proc_wsgi = types.SimpleNamespace(
        cmdline=lambda: ["python.exe", str(wsgi_path)],
        cwd=lambda: str(ROOT),
    )
    with patch.object(sb, "APP", app_path), patch.object(sb.psutil, "Process", return_value=fake_proc_wsgi):
        assert sb._pid_is_backend_process(1111) is True

    # wsgi:app accepted ONLY when cwd is repo root
    fake_proc_gunicorn = types.SimpleNamespace(
        cmdline=lambda: ["gunicorn", "--workers", "1", "wsgi:app"],
        cwd=lambda: str(ROOT),
    )
    with patch.object(sb, "APP", app_path), patch.object(sb.psutil, "Process", return_value=fake_proc_gunicorn):
        assert sb._pid_is_backend_process(2222) is True

    fake_proc_other_cwd = types.SimpleNamespace(
        cmdline=lambda: ["gunicorn", "wsgi:app"],
        cwd=lambda: str(tmp_path),
    )
    with patch.object(sb, "APP", app_path), patch.object(sb.psutil, "Process", return_value=fake_proc_other_cwd):
        assert sb._pid_is_backend_process(3333) is False

    # Corrupt .backend.pid falls through to target_port listener verification
    corrupt_pid = tmp_path / ".backend.pid"
    corrupt_pid.write_text("not-a-pid", encoding="utf-8")
    real_conn = types.SimpleNamespace(pid=4444, laddr=types.SimpleNamespace(port=5000))
    with (
        patch.object(sb, "PID_FILE", corrupt_pid),
        patch.object(sb, "_LEGACY_PID_FILE", tmp_path / "legacy.pid"),
        patch.object(sb, "_pid_is_backend_process", side_effect=lambda p: p == 4444),
        patch.object(sb.psutil, "net_connections", return_value=[real_conn]),
    ):
        assert sb.get_backend_verification(5000) is True

    # OS-reused PID (is_running True, identity False) still recovers if real backend owns port,
    # while remaining False if the reused PID itself or another non-backend owns the port.
    reused_pid = tmp_path / ".backend.pid"
    reused_pid.write_text("5555", encoding="utf-8")
    with (
        patch.object(sb, "PID_FILE", reused_pid),
        patch.object(sb, "_LEGACY_PID_FILE", tmp_path / "legacy.pid"),
        patch.object(sb, "is_running", return_value=True),
        patch.object(sb, "_pid_is_backend_process", side_effect=lambda p: p == 6666),
        patch.object(
            sb.psutil,
            "net_connections",
            return_value=[types.SimpleNamespace(pid=6666, laddr=types.SimpleNamespace(port=5000))],
        ),
    ):
        assert sb.get_backend_verification(5000) is True


def test_d9_2_d9_7_d9_8_chrome_extension_lifecycle_detector_and_polling() -> None:
    """D9-2/D9-7/D9-8: Service worker lifecycle/coalescing/stopBackend error & content/popup fixes."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// D9-2 & D9-8 (background.js): no startup alarm/badge calls at top level; refresh coalesced
const bgSrc = fs.readFileSync("chrome_extension/background.js", "utf8");
let alarmGetCount = 0;
let nativePortCalls = 0;
let onInstalledCb = null;
let messageCb = null;
const ctx = {
  console,
  URL,
  AbortController,
  setTimeout,
  clearTimeout,
  Promise,
  Map,
  Set,
  navigator: { userAgent: "Chrome/120.0" },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true, app: "Mistral NeX Stocks", ready: true }) }),
  chrome: {
    runtime: {
      id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      onMessage: { addListener: (fn) => { messageCb = fn; } },
      onInstalled: { addListener: (fn) => { onInstalledCb = fn; } },
      onStartup: { addListener() {} },
      sendNativeMessage: (_host, msg, cb) => {
        if (msg.action === "get_backend_port") {
          nativePortCalls += 1;
          setTimeout(() => cb({ ok: true, port: 5000, verified: true }), 15);
          return;
        }
        if (msg.action === "get_shutdown_token") {
          cb({ ok: false, error: "Native host token error detail" });
          return;
        }
        cb({ ok: false, error: "unknown" });
      },
    },
    storage: { local: { get: (_k, cb) => cb({}), set() {}, remove() {} } },
    tabs: { create() {}, query: (_q, cb) => cb([]), update() {}, onUpdated: { addListener() {} } },
    alarms: {
      get: (_name, cb) => { alarmGetCount += 1; cb && cb(null); },
      create() {},
      onAlarm: { addListener() {} },
    },
    notifications: { create() {} },
    contextMenus: { create() {}, removeAll: (cb) => cb && cb(), onClicked: { addListener() {} } },
    action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
    windows: { update() {} },
  },
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(bgSrc, ctx);

(async () => {
  assert.strictEqual(alarmGetCount, 0, "alarms.get must not run on every SW wake-up");
  assert(typeof onInstalledCb === "function");
  onInstalledCb();
  assert.strictEqual(alarmGetCount, 1, "onInstalled initializes badgeUpdate alarm");

  await Promise.all([ctx.refreshBackendPort(), ctx.refreshBackendPort(), ctx.refreshBackendPort()]);
  assert.strictEqual(nativePortCalls, 1, "concurrent refreshBackendPort must coalesce");

  // stopBackend propagates acquireShutdownToken error when cached token rejected 403
  ctx.setMnsShutdownToken("stale-token");
  ctx.fetch = async (url) => {
    if (String(url).endsWith("/api/health")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, app: "Mistral NeX Stocks", ready: true }) };
    }
    return {
      ok: false,
      status: 403,
      json: async () => ({ error: "invalid or missing shutdown token", details: { reason: "invalid shutdown request" } }),
    };
  };
  const reply = await new Promise((resolve) => {
    messageCb({ action: "stopBackend" }, { id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }, resolve);
  });
  assert.strictEqual(reply.ok, false);
  assert.strictEqual(reply.error, "Native host token error detail");

  // D9-7: content.js filters <1300, unit/counter suffixes, and uncontextualized years
  const contentSrc = fs.readFileSync("chrome_extension/content.js", "utf8");
  let contentListener = null;
  const contentText = "1200銘柄、2025年 東証上場。1500円 株も下落。一方 証券コード7203 や (130A) と 6758.T は注目。";
  const contentCtx = {
    console,
    window: { location: { href: "https://example.com" } },
    NodeFilter: { SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_SKIP: 3, FILTER_REJECT: 2 },
    chrome: {
      runtime: {
        id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        onMessage: { addListener: (fn) => { contentListener = fn; } },
      },
    },
    document: {
      title: "Market News",
      body: { dummy: true },
      documentElement: {},
      createTreeWalker: () => {
        let done = false;
        return {
          nextNode() {
            if (done) return null;
            done = true;
            return { nodeValue: contentText, parentElement: { isContentEditable: false, closest: () => null } };
          },
        };
      },
    },
  };
  vm.createContext(contentCtx);
  vm.runInContext(contentSrc, contentCtx);
  let det = null;
  contentListener({ action: "detectTickers" }, { id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }, (r) => { det = r; });
  const syms = det.tickers.map((t) => t.symbol);
  assert(syms.includes("7203.T"), "7203 detected");
  assert(syms.includes("130A.T"), "130A detected");
  assert(syms.includes("6758.T"), "6758.T detected");
  assert(!syms.includes("1200.T"), "1200 < 1300 rejected");
  assert(!syms.includes("2025.T"), "2025年 rejected");
  assert(!syms.includes("1500.T"), "1500円 rejected");

  // D9-8: popup.js keeps polling running when stopBackend fails and restarts on timeout
  const popupSrc = fs.readFileSync("chrome_extension/popup.js", "utf8");
  const stopBtnStart = popupSrc.indexOf('bindAsyncButton("stopBtn"');
  assert(stopBtnStart > -1);
  const stopBtnBlock = popupSrc.slice(stopBtnStart, popupSrc.indexOf("openMainBtn", stopBtnStart));
  const stopReqIdx = stopBtnBlock.indexOf('const res = await send("stopBackend");');
  const stopCheckIdx = stopBtnBlock.indexOf("if (!res?.ok)");
  const stopPollIdx = stopBtnBlock.indexOf("stopStockPolling();");
  // U-03 (2026-12-16): the timeout resume must pass the resolved backend
  // base instead of calling startStockPolling() with an undefined base.
  const startPollIdx = stopBtnBlock.indexOf("startStockPolling(currentBackendBase");
  assert(stopReqIdx > -1 && stopCheckIdx > stopReqIdx && stopPollIdx > stopCheckIdx && startPollIdx > stopPollIdx, "stopStockPolling must run only after stopBackend succeeds");
})();
"""
    _run_node(script)


def test_d9_5_d9_9_posix_marker_and_pre_command_guard() -> None:
    """D9-5/D9-9: POSIX marker present and pre_command_guard handles --hyperlink-format & comments."""
    from tests import test_review_2026_11_08_frontend_and_ci_fixes as prev_ci

    marks = [m.name for m in getattr(prev_ci.test_rate_limit_ledger_is_owner_only, "pytestmark", [])]
    assert "posix" in marks

    spec = importlib.util.spec_from_file_location(
        "pre_command_guard",
        ROOT / ".agents" / "scripts" / "pre_command_guard.py",
    )
    assert spec is not None and spec.loader is not None
    guard: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    out_hl = guard.process_command("rg --hyperlink-format vscode needle")
    assert out_hl.rstrip().endswith(" ."), out_hl

    out_cmt = guard.process_command("rg needle # find needle")
    assert out_cmt.endswith(" . # find needle"), out_cmt


def test_d9_10_powershell_installer_splits_commas_and_validator_rejects_scalar_origin(
    tmp_path: Path,
) -> None:
    """D9-10: install_host_windows.ps1 splits comma lists and validate_native_host_windows checks array."""
    installer = (ROOT / "native_host" / "install_host_windows.ps1").read_text(encoding="utf-8")
    assert "$rawEntry -split ','" in installer

    validator = (ROOT / "native_host" / "validate_native_host_windows.ps1").read_text(encoding="utf-8")
    assert "$manifestOrigins -is [System.Array]" in validator

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is not None and os.name == "nt":
        bad_manifest = tmp_path / "scalar_origin.json"
        bad_manifest.write_text(
            json.dumps(
                {
                    "name": "com.mistral_nex_stocks.host",
                    "description": "test",
                    "path": str(ROOT / "native_host" / "native_host.py"),
                    "type": "stdio",
                    "allowed_origins": "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
                }
            ),
            encoding="utf-8",
        )
        res = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ROOT / "native_host" / "validate_native_host_windows.ps1"),
                "-ManifestPath",
                str(bad_manifest),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert res.returncode != 0

        good_manifest = tmp_path / "single_origin.json"
        good_manifest.write_text(
            json.dumps(
                {
                    "name": "com.mistral_nex_stocks.host",
                    "description": "test",
                    "path": str(ROOT / "native_host" / "native_host.py"),
                    "type": "stdio",
                    "allowed_origins": ["chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/"],
                }
            ),
            encoding="utf-8",
        )
        ok_res = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ROOT / "native_host" / "validate_native_host_windows.ps1"),
                "-ManifestPath",
                str(good_manifest),
                "-RequireLauncher",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr
        assert "JSON array" in (res.stdout + res.stderr)
