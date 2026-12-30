"""Regression and contract tests for Unit 4 frontend audit fixes (2026-12-30)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_fix13_tradingview_manual_exchange_syncs_state_and_wrappers() -> None:
    """FIX-13: Manual exchange override must sync state.stocks and wrapper.__stockData."""
    src = (ROOT / "static/js/tradingview_manager.js").read_text(encoding="utf-8")
    assert "_syncStockExchangeState(baseTicker, newSymbol, exchangePrefix)" in src
    assert "this._syncStockExchangeState(baseTicker, newTvSym, exName)" in src
    assert "this._syncStockExchangeState(baseTicker, newSymbol, targetPrefix)" in src
    assert "wrapper.__stockData" in src


def test_fix14_setup_bootstrap_returns_after_successful_credential_check() -> None:
    """FIX-14: bootstrapLegacyCredentials must not fall back to APP_CONFIG after API success."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    src = (ROOT / "static/js/setup.js").read_text(encoding="utf-8")
    assert "async function bootstrapLegacyCredentials()" in src
    start = src.index("async function bootstrapLegacyCredentials()")
    end = src.index("const getApiMode =", start)
    fn_src = src[start:end]

    script = f"""
const window = {{
  location: {{ search: "", href: "/setup" }},
  APP_CONFIG: {{ has_ai_access: true, has_mistral_api_key: true }},
}};
let cleared = false;
function clearLegacyBrowserCredentials() {{ cleared = true; }}
async function getCredentialState() {{
  return {{ has_ai_access: false, has_mistral_api_key: false }};
}}
{fn_src}
bootstrapLegacyCredentials().then(() => {{
  if (!cleared) {{
    console.error("clearLegacyBrowserCredentials not called");
    process.exit(1);
  }}
  if (window.location.href !== "/setup") {{
    console.error("unexpected redirect to " + window.location.href);
    process.exit(1);
  }}
  console.log("ok");
}});
"""
    proc = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_fix15_send_chat_controller_bound_to_wrapper_and_aborted_on_teardown() -> None:
    """FIX-15: sendChat AbortController must be stored on targetWrapper and aborted on teardown."""
    api_src = (ROOT / "static/js/api.js").read_text(encoding="utf-8")
    ui_src = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    assert "targetWrapper.__chatAbortController = chatController" in api_src
    assert "targetWrapper.__chatAbortController === chatController" in api_src
    assert "wrapper.__chatAbortController?.abort()" in api_src
    assert "wrapper.__chatAbortController?.abort()" in ui_src


def test_fix16_short_lived_timers_cleared_on_unload() -> None:
    """FIX-16: bulk analysis hide timers and _portfolioRenderTimer must clear on unload/pagehide."""
    api_src = (ROOT / "static/js/api.js").read_text(encoding="utf-8")
    ui_src = (ROOT / "static/js/ui.js").read_text(encoding="utf-8")
    state_src = (ROOT / "static/js/state.js").read_text(encoding="utf-8")
    assert "clearTimeout(bulkAnalyzeFavorites._progressHideTimer)" in api_src
    assert "clearTimeout(bulkAnalyzeStatusHideTimer)" in ui_src
    assert "window.addEventListener(\"beforeunload\", _clearPortfolioRenderTimer)" in state_src
    assert "window.addEventListener(\"pagehide\", _clearPortfolioRenderTimer)" in state_src


def test_fix17_settings_verify_and_move_requests_support_abort() -> None:
    """FIX-17: settings verify and moveStock requests must wire AbortController and ignore AbortError."""
    settings_src = (ROOT / "static/js/settings.js").read_text(encoding="utf-8")
    assert "let verifyMistralAbortController = null;" in settings_src
    assert "let verifyOpenAIAbortController = null;" in settings_src
    assert "moveStock._abortController = moveController;" in settings_src
    assert "verifyMistralAbortController.abort();" in settings_src
    assert "verifyOpenAIAbortController.abort();" in settings_src
    assert "moveStock._abortController.abort();" in settings_src
    assert settings_src.count('err?.name === "AbortError"') >= 3
