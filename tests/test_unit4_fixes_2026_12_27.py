"""Regression tests for Unit 4 frontend fixes (2026-12-27 full review)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_ui_close_fs_chart_modal_aborts_unowned_controllers_and_details_retry() -> None:
    """closeFsChartModal aborts chart/AI lines when drawer doesn't own wrapper; exhausted details shows banner."""
    src = _read("static/js/ui.js")
    assert "modal.dataset.fsToolbarReqId" in src
    assert "activeWrapper._chartAbortController?.abort();" in src
    assert "activeWrapper.__aiTechnicalLinesController?.abort();" in src
    assert 'showErrorBanner("詳細データの取得に時間がかかっています");' in src


def test_api_js_abort_timeout_visibility_and_sendchat_guard() -> None:
    """api.js preserves AbortError/name in JSON read catch, skips hidden polling, aborts indices, validates resolvedSymbol."""
    src = _read("static/js/api.js")
    assert 'abortErr.name = "AbortError";' in src
    assert 'err.name = error?.name || "APIError";' in src
    assert src.count("if (typeof document !== \"undefined\" && document.hidden) return;") >= 3
    assert "loadIndicesLoop._abortController = controller;" in src
    assert "loadIndicesLoop._abortController.abort();" in src
    assert 'if (!resolvedSymbol) {' in src


def test_settings_heatmap_index_main_and_utils_contracts() -> None:
    """Verify settings generation bumps, heatmap stale dedup, alert finite guard, and csrfFetch array headers."""
    settings = _read("static/js/settings.js")
    assert settings.count("credentialsStateGeneration += 1;") >= 3
    assert "_currentCredentialsData = data;" in settings

    heatmap = _read("static/js/heatmap.js")
    assert "state.lastRenderedUpdatedAt = null;" in heatmap
    assert "data.updated_at === state.lastRenderedUpdatedAt" in heatmap

    index_main = _read("static/js/index_main.js")
    assert 'if (typeof oldPrice !== "number" || !Number.isFinite(oldPrice)) return;' in index_main
    assert "Promise.resolve(Notification.requestPermission()).catch(() => {});" in index_main

    utils = _read("static/js/utils.js")
    assert "else if (Array.isArray(opts.headers))" in utils


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_csrf_fetch_handles_array_tuple_headers() -> None:
    """Runtime test: csrfFetch preserves tuple-array HeadersInit and adds X-CSRFToken."""
    utils_path = (ROOT / "static/js/utils.js").as_posix()
    script = f"""
const fs = require('fs');
const vm = require('vm');
let captured = null;
const sandbox = {{
  window: {{ addEventListener() {{}}, location: {{ origin: 'http://localhost:5000' }}, __mnsErrorHandlerInstalled: true }},
  document: {{
    cookie: 'csrf_token=tok123',
    querySelector: () => ({{ getAttribute: () => 'tok123' }}),
    addEventListener() {{}},
  }},
  fetch: async (url, opts) => {{ captured = opts; return {{ ok: true, status: 200, headers: new Map(), json: async () => ({{ ok: true }}) }}; }},
  Headers,
  AbortController,
  URL,
  console,
  setTimeout,
  clearTimeout,
}};
sandbox.globalThis = sandbox;
vm.runInNewContext(fs.readFileSync({utils_path!r}, 'utf8'), sandbox);
(async () => {{
  await sandbox.csrfFetch('/api/test', {{
    method: 'POST',
    headers: [['Content-Type', 'application/json'], ['X-Custom', 'abc']],
  }});
  if (!captured || captured.headers['Content-Type'] !== 'application/json') {{
    throw new Error('Missing Content-Type: ' + JSON.stringify(captured && captured.headers));
  }}
  if (captured.headers['X-Custom'] !== 'abc') {{
    throw new Error('Missing X-Custom: ' + JSON.stringify(captured && captured.headers));
  }}
  if (captured.headers['X-CSRFToken'] !== 'tok123') {{
    throw new Error('Missing X-CSRFToken: ' + JSON.stringify(captured && captured.headers));
  }}
  console.log('OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run(
        ["node", "-e", script], check=False, capture_output=True, text=True, timeout=15
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout
