"""Final-pass regression tests: JP holiday calendar, quote timestamp overflow,
native-host detached reaping, csrfFetch body timeout, and SSE stock normalization.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]

_EXTRACT_FNS = r"""
function extractFn(src, marker) {
  const idx = src.indexOf(marker);
  if (idx === -1) throw new Error("Missing marker: " + marker);
  let i = src.indexOf("(", idx), p = 0, seen = false;
  for (; i < src.length; i++) {
    if (src[i] === "(") { p++; seen = true; }
    else if (src[i] === ")") { p--; if (seen && p === 0) break; }
  }
  const open = src.indexOf("{", i);
  let d = 0, inStr = null, esc = false, inLine = false, inBlk = false;
  for (let j = open; j < src.length; j++) {
    const ch = src[j], next = src[j + 1] || "";
    if (inLine) { if (ch === "\n") inLine = false; continue; }
    if (inBlk) { if (ch === "*" && next === "/") { inBlk = false; j++; } continue; }
    if (esc) { esc = false; continue; }
    if (inStr) {
      if (ch === "\\") esc = true;
      else if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === "/" && next === "/") { inLine = true; j++; continue; }
    if (ch === "/" && next === "*") { inBlk = true; j++; continue; }
    if (ch === '"' || ch === "'" || ch === "`") { inStr = ch; continue; }
    if (ch === "{") d++;
    else if (ch === "}") { d--; if (d === 0) return src.slice(idx, j + 1); }
  }
  throw new Error("Unbalanced: " + marker);
}
"""


def _run_node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for frontend regression tests")
    proc = subprocess.run(
        [node, "-"],
        cwd=ROOT,
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        # Olympic-year moves (2020: Marine Day 7/23, Sports Day 7/24, Mountain Day 8/10)
        (date(2020, 7, 20), False),
        (date(2020, 7, 23), True),
        (date(2020, 7, 24), True),
        (date(2020, 8, 10), True),
        (date(2020, 8, 11), False),
        (date(2020, 10, 12), False),
        # 2021: Marine Day 7/22, Sports Day 7/23, Mountain Day 8/8 (+ substitute 8/9)
        (date(2021, 7, 19), False),
        (date(2021, 7, 22), True),
        (date(2021, 7, 23), True),
        (date(2021, 8, 8), True),
        (date(2021, 8, 9), True),
        (date(2021, 8, 11), False),
        (date(2021, 10, 11), False),
        # Mountain Day was established in 2016
        (date(2015, 8, 11), False),
        (date(2016, 8, 11), True),
        # 2019 imperial transition
        (date(2019, 4, 30), True),
        (date(2019, 5, 1), True),
        (date(2019, 5, 2), True),
        (date(2019, 10, 22), True),
        (date(2019, 12, 23), False),
        (date(2018, 12, 23), True),
        (date(2019, 2, 23), False),
        # Regular years stay unchanged
        (date(2026, 7, 20), True),
        (date(2026, 8, 11), True),
        (date(2026, 10, 12), True),
        (date(2026, 12, 23), False),
    ],
)
def test_jp_holiday_calendar_handles_year_specific_rules(day: date, expected: bool) -> None:
    from utils.market_utils import is_jp_market_holiday

    assert is_jp_market_holiday(day) is expected


class _HugeTimestampIndex:
    def timestamp(self) -> int:
        return 10**400


def test_derive_quote_from_history_tolerates_oversized_timestamp() -> None:
    from services.stock.provider import YFinanceProvider

    df = pd.DataFrame(
        {"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [100]},
        index=[_HugeTimestampIndex()],
    )
    provider = YFinanceProvider.__new__(YFinanceProvider)
    quote = provider._derive_quote_from_history(df, "AAPL")

    assert quote is not None
    assert quote["regularMarketPrice"] == 1.5
    assert quote["regularMarketTime"] is None


def test_track_detached_backend_process_reaps_real_child_and_keeps_returncode() -> None:
    from native_host import start_backend

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    start_backend._track_detached_backend_process(proc)
    try:
        for _ in range(500):
            if proc.returncode is not None and proc not in start_backend._DETACHED_BACKEND_PROCS:
                break
            import time

            time.sleep(0.01)
        assert proc.returncode == 0
        assert proc not in start_backend._DETACHED_BACKEND_PROCS
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_start_backend_registers_child_and_keeps_failure_exit_code(tmp_path: Path) -> None:
    from native_host import start_backend

    class _Proc:
        def __init__(self, poll_code: int | None) -> None:
            self.pid = 4321
            self.returncode: int | None = None
            self._poll_code = poll_code
            self.waited = False

        def wait(self) -> int:
            self.waited = True
            return 0

        def poll(self) -> int | None:
            if self.returncode is not None:
                return self.returncode
            return self._poll_code

    # Healthy start: legacy contract keeps returncode=0 and the child is tracked.
    healthy = _Proc(None)
    pid_file = tmp_path / ".backend.pid"
    with (
        patch("native_host.start_backend.is_port_in_use", return_value=False),
        patch("native_host.start_backend.is_running", return_value=True),
        patch("native_host.start_backend.PID_FILE", pid_file),
        patch("native_host.start_backend._LEGACY_PID_FILE", tmp_path / "legacy.pid"),
        patch("native_host.start_backend.APP") as mock_app,
        patch("native_host.start_backend.sys.executable", "python.exe"),
        patch("native_host.start_backend.os.replace"),
        patch("native_host.start_backend.subprocess.Popen", return_value=healthy),
        patch("native_host.start_backend.wait_for_backend_ready", return_value=True),
    ):
        mock_app.exists.return_value = True
        result = start_backend._start()

    assert result["ok"] is True
    assert healthy.returncode == 0

    # Early exit: the real exit code is reported, never overwritten with 0.
    failed = _Proc(7)
    with (
        patch("native_host.start_backend.is_port_in_use", return_value=False),
        patch("native_host.start_backend.is_running", return_value=False),
        patch("native_host.start_backend.PID_FILE", tmp_path / ".backend.pid"),
        patch("native_host.start_backend._LEGACY_PID_FILE", tmp_path / "legacy.pid"),
        patch("native_host.start_backend.APP") as mock_app,
        patch("native_host.start_backend.sys.executable", "python.exe"),
        patch("native_host.start_backend.os.replace"),
        patch("native_host.start_backend.subprocess.Popen", return_value=failed),
        patch("native_host.start_backend.wait_for_backend_ready", return_value=False),
    ):
        mock_app.exists.return_value = True
        result = start_backend._start()

    assert result["ok"] is False
    assert failed.returncode is None
    assert "code 7" in result["error"]


def test_csrf_fetch_binds_bounded_body_readers() -> None:
    assert _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const src = fs.readFileSync("static/js/utils.js", "utf8");
const ctx = {
  DEFAULT_FETCH_TIMEOUT_MS: 120000,
  setTimeout,
  clearTimeout,
  Error,
  Promise,
};
vm.createContext(ctx);
vm.runInContext(
  [
    extractFn(src, "async function readResponseBodyWithTimeout("),
    extractFn(src, "function readJsonWithTimeout("),
    extractFn(src, "function readTextWithTimeout("),
    extractFn(src, "function _bindResponseBodyTimeout("),
  ].join("\n"),
  ctx,
);

(async () => {
  // A stalled body on a csrfFetch-style response must time out and cancel.
  let cancelledJson = false;
  const stalledJson = {
    json: () => new Promise(() => {}),
    text: () => Promise.resolve("ignored"),
    body: { cancel: async () => { cancelledJson = true; } },
  };
  const boundJson = ctx._bindResponseBodyTimeout(stalledJson, 20);
  await assert.rejects(
    () => boundJson.json(),
    (err) => err && err.name === "TimeoutError",
  );
  assert.strictEqual(cancelledJson, true, "timed-out json body must be cancelled");

  let cancelledText = false;
  const stalledText = {
    json: () => Promise.resolve({}),
    text: () => new Promise(() => {}),
    body: { cancel: async () => { cancelledText = true; } },
  };
  const boundText = ctx._bindResponseBodyTimeout(stalledText, 20);
  await assert.rejects(
    () => boundText.text(),
    (err) => err && err.name === "TimeoutError",
  );
  assert.strictEqual(cancelledText, true, "timed-out text body must be cancelled");

  // Normal responses still resolve with their parsed body.
  const healthy = {
    json: async () => ({ ok: true }),
    text: async () => "{\"ok\":true}",
    body: { cancel: async () => {} },
  };
  const boundHealthy = ctx._bindResponseBodyTimeout(healthy, 1000);
  assert.deepStrictEqual(await boundHealthy.json(), { ok: true });
  assert.strictEqual(await boundHealthy.text(), '{"ok":true}');

  // csrfFetch must return the bound response (contract check).
  const csrfTail = src.slice(src.indexOf("async function csrfFetch("));
  assert.ok(
    csrfTail.includes("return _bindResponseBodyTimeout(response, timeoutMs);"),
    "csrfFetch must bind timeout-aware body readers to its response",
  );
  console.log("ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""") == "ok"


def test_sse_stock_preparation_normalizes_non_array_and_preserves_missing_markets() -> None:
    assert _run_node(_EXTRACT_FNS + r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const src = fs.readFileSync("static/js/api.js", "utf8");
const plain = (v) => JSON.parse(JSON.stringify(v));
const assertSame = (a, b) => assert.deepStrictEqual(plain(a), plain(b));
const ctx = { LIVE_QUOTE_FIELDS: [] };
vm.createContext(ctx);
vm.runInContext(
  [
    extractFn(src, "function _sseStockList("),
    extractFn(src, "function _prepareSseIncomingStocks("),
    extractFn(src, "function mergeStocksWithExistingHistory("),
  ].join("\n"),
  ctx,
);

// Non-array market payloads must not throw and must not wipe existing stocks.
const existing = {
  us: [{ symbol: "AAPL", price: 1 }],
  jp: [{ symbol: "7203", price: 2 }],
  idx: [{ symbol: "N225", price: 3 }],
};
const malformed = ctx._prepareSseIncomingStocks(
  { us: { bad: 1 }, jp: "oops", idx: null },
  { isDiff: false, isInitialSnapshot: true },
);
assertSame(malformed.incomingData, {});
assertSame(malformed.removedEntries, []);
const kept = ctx.mergeStocksWithExistingHistory(malformed.incomingData, existing, false);
assertSame(kept.us, existing.us);
assertSame(kept.jp, existing.jp);
assertSame(kept.idx, existing.idx);

// null payload and missing market keys are also harmless.
const empty = ctx._prepareSseIncomingStocks(null, { isDiff: true, isInitialSnapshot: false });
assertSame(empty.incomingData, {});
assertSame(empty.removedEntries, []);

// Valid snapshots still map every market and diff tombstones still get collected.
const diff = ctx._prepareSseIncomingStocks(
  {
    us: [{ symbol: "AAPL", _removed: true }],
    jp: [{ symbol: "7203", price: 5 }],
  },
  { isDiff: true, isInitialSnapshot: false },
);
assertSame(diff.removedEntries, [{ market: "us", symbol: "AAPL" }]);
assert.strictEqual(diff.incomingData.us[0]._removed, true);
assert.strictEqual(diff.incomingData.jp[0].__live_update, true);
assert.strictEqual("idx" in diff.incomingData, false);
const mergedDiff = ctx.mergeStocksWithExistingHistory(diff.incomingData, existing, true);
assertSame(mergedDiff.us, []);
assert.strictEqual(mergedDiff.jp.find((s) => s.symbol === "7203").price, 5);
assertSame(mergedDiff.idx, existing.idx);

const snapshot = ctx._prepareSseIncomingStocks(
  { us: [{ symbol: "MSFT", price: 10 }] },
  { isDiff: false, isInitialSnapshot: true },
);
assert.strictEqual(snapshot.incomingData.us[0].__live_update, false);
assert.strictEqual("jp" in snapshot.incomingData, false);
const mergedSnapshot = ctx.mergeStocksWithExistingHistory(snapshot.incomingData, existing, false);
assertSame(mergedSnapshot.us.map((s) => s.symbol), ["MSFT"]);
assertSame(mergedSnapshot.jp, existing.jp);
console.log("ok");
""") == "ok"


def test_csrf_fetch_body_timeout_helper_is_wired() -> None:
    """The direct csrfFetch consumers keep their existing reader call shapes."""
    utils_src = (ROOT / "static" / "js" / "utils.js").read_text(encoding="utf-8")
    assert "function readTextWithTimeout(" in utils_src
    assert "function _bindResponseBodyTimeout(" in utils_src
    ui_src = (ROOT / "static" / "js" / "ui.js").read_text(encoding="utf-8")
    assert "await readJsonWithTimeout(res).catch(" in ui_src
