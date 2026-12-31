"""Regression tests for Unit 1 (Core Foundation, Config, Credentials & Utils)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import config_store
import credential_manager
import logging_config
from app_state import app_state
from config.atomic_write import _durable_write_json
from utils import http_utils, networking, stock_payload, storage, validators


def test_core1_save_api_credentials_rolls_back_config_on_post_save_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CORE-1: If os.environ update fails after save_config(), config.json must roll back."""
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setitem(config_store._CONFIG_CACHE, "data", None)

    initial_cfg = {
        "ai_provider": "mistral",
        "mistral_model": "mistral-medium-3.5",
        "preview_mode": True,
        "api_credentials": {},
    }
    config_store.save_config(initial_cfg)

    original_save = config_store.save_config
    save_calls: list[dict] = []

    def tracking_save(cfg, *args, **kwargs):
        save_calls.append(dict(cfg))
        return original_save(cfg, *args, **kwargs)

    monkeypatch.setattr(config_store, "save_config", tracking_save)

    class _ExplodingEnv(dict):
        def __setitem__(self, key, value):
            if key == "MISTRAL_API_KEY":
                raise ValueError("simulated Windows env length failure")
            super().__setitem__(key, value)

    fake_env = _ExplodingEnv(os.environ)
    monkeypatch.setattr(credential_manager, "os", MagicMock(environ=fake_env))

    with pytest.raises(ValueError, match="simulated Windows env length failure"):
        credential_manager.save_api_credentials(
            mistral_api_key="sk-test-12345678901234567890",
            mistral_model="mistral-large-latest",
        )

    assert len(save_calls) == 2
    reloaded = config_store.load_config()
    assert reloaded["mistral_model"] == "mistral-medium-3.5"
    assert reloaded["preview_mode"] is True
    assert reloaded.get("api_credentials") == {}


def test_core2_get_api_credential_state_uses_single_config_snapshot(
    monkeypatch: pytest.MonkeyPatch,
):
    """CORE-2: get_api_credential_state() loads config once and derives consistent fields."""
    load_count = 0
    sample_cfg = {
        "ai_provider": "openai_compatible",
        "openai_base_url": "http://127.0.0.1:11434/v1",
        "openai_model": "llama3",
        "openai_embeddings_model": "nomic-embed-text",
        "mistral_api_mode": "chat",
        "mistral_agent_id": "",
        "mistral_model": "mistral-small-latest",
        "preview_mode": True,
        "api_credentials": {},
    }

    def counting_load():
        nonlocal load_count
        load_count += 1
        return dict(sample_cfg)

    monkeypatch.setattr(config_store, "load_config", counting_load)
    for env_var in (
        "MISTRAL_API_KEY",
        "OPENAI_API_KEY",
        "LANGSEARCH_API_KEY",
        "TAVILY_API_KEY",
        "ALPHAVANTAGE_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)

    state = credential_manager.get_api_credential_state()
    assert load_count == 1
    assert state["ai_provider"] == "openai_compatible"
    assert state["is_beta_provider"] is True
    assert state["is_local_openai_base_url"] is True
    assert state["preview_mode"] is False
    assert state["has_ai_access"] is True
    assert state["model_tier"] == "OpenAI Beta"
    assert state["model_selectable"] is True


def test_core3_init_logging_expands_and_strips_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CORE-3: init_logging() strips whitespace and expands '~' on directory overrides."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("MNS_LOG_DIR", "  ~/custom_logs  ")

    created_paths: list[Path] = []
    orig_mkdir = Path.mkdir

    def spy_mkdir(self, *args, **kwargs):
        created_paths.append(self)
        return orig_mkdir(self, *args, **kwargs)

    # Temporarily clear _mns_logging_initialized so init_logging runs
    import logging

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    try:
        root.handlers.clear()
        fake_app = MagicMock()
        with patch.object(Path, "mkdir", spy_mkdir):
            logging_config.init_logging(fake_app)
    finally:
        for h in list(root.handlers):
            try:
                h.close()
            except Exception:
                pass
        root.handlers[:] = saved_handlers

    expected_dir = fake_home / "custom_logs"
    assert expected_dir.exists()
    assert any(p == expected_dir for p in created_paths)


def test_core4_durable_write_json_tmp_matches_sweeper_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CORE-4: _durable_write_json uses config.json.<uuid>.tmp matching sweeper glob."""
    target = tmp_path / "config.json"
    observed_tmp_names: list[str] = []
    orig_replace = os.replace

    def spy_replace(src, dst):
        observed_tmp_names.append(Path(src).name)
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    _durable_write_json(target, {"ok": True})

    assert len(observed_tmp_names) == 1
    assert observed_tmp_names[0].startswith("config.json.")
    assert observed_tmp_names[0].endswith(".tmp")
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_util1_resolve_stocks_resolves_fx_outside_sse_data_lock(
    monkeypatch: pytest.MonkeyPatch,
):
    """UTIL-1: get_current_usdjpy_rate must be called once before sse_data_lock is acquired."""
    fx_calls: list[bool] = []

    def spy_fx_rate(default_rate=150.0):
        # Verify sse_data_lock is NOT held when FX rate is resolved
        acquired = app_state.cache.sse_data_lock.acquire(blocking=False)
        if acquired:
            app_state.cache.sse_data_lock.release()
        fx_calls.append(acquired)
        return 155.0, "test"

    monkeypatch.setattr(stock_payload, "get_current_usdjpy_rate", spy_fx_rate)

    with app_state.market.user_stocks_lock:
        saved_us = dict(app_state.market.user_us)
        app_state.market.user_us.clear()
        app_state.market.user_us["AAPL"] = {"name": "Apple", "shares": 2, "avg_price": 100.0}
        app_state.market.user_us["MSFT"] = {"name": "Microsoft", "shares": 1, "avg_price": 200.0}
    with app_state.cache.sse_data_lock:
        saved_cur = app_state.market.current_stocks_cache
        app_state.market.current_stocks_cache = {
            "us": [
                {"symbol": "AAPL", "price": 110.0, "currency": "USD"},
                {"symbol": "MSFT", "price": 210.0, "currency": "USD"},
            ],
            "jp": [],
            "idx": [],
        }

    try:
        res = stock_payload._resolve_stocks_for_response(include_portfolio=True)
        assert len(fx_calls) == 1
        assert fx_calls[0] is True, "sse_data_lock must not be held during get_current_usdjpy_rate"
        assert len(res["us"]) == 2
        assert res["us"][0]["portfolio_value"] == pytest.approx(2 * 110.0 * 155.0)
    finally:
        with app_state.market.user_stocks_lock:
            app_state.market.user_us.clear()
            app_state.market.user_us.update(saved_us)
        with app_state.cache.sse_data_lock:
            app_state.market.current_stocks_cache = saved_cur


def test_util2_load_user_stocks_does_not_hold_lock_during_disk_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """UTIL-2: user_stocks_lock is not held during _locked_read_user_stocks()."""
    stocks_file = tmp_path / "user_stocks.json"
    stocks_file.write_text(json.dumps({"us": {"NVDA": "NVIDIA"}, "jp": {}, "idx": {}}), encoding="utf-8")

    monkeypatch.setattr(storage, "_get_user_stocks_path", lambda: stocks_file)
    monkeypatch.setattr(storage, "_get_legacy_user_stocks_path", lambda: tmp_path / "legacy.json")
    storage._reset_legacy_migration_memo()

    lock_free_during_read = []
    orig_read = storage._locked_read_user_stocks

    def spy_read(lock_file):
        # Try acquiring user_stocks_lock from another thread to verify it is not held
        result = []

        def probe():
            got = app_state.market.user_stocks_lock.acquire(blocking=False)
            if got:
                app_state.market.user_stocks_lock.release()
            result.append(got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=2.0)
        lock_free_during_read.append(result[0] if result else False)
        return orig_read(lock_file)

    monkeypatch.setattr(storage, "_locked_read_user_stocks", spy_read)

    storage.load_user_stocks(force=True)
    assert lock_free_during_read == [True]
    assert "NVDA" in app_state.market.user_us


def test_util3_normalize_chart_image_url_blocks_ssrf_and_normalizes_scheme(
    monkeypatch: pytest.MonkeyPatch,
):
    """UTIL-3: Blocks metadata/non-standard IPs via is_blocked_outbound_host and lowercases HTTP(S)."""
    # Non-IP literals fall through to DNS resolution inside
    # is_blocked_outbound_host; without this the three URLs each block on a
    # real resolver timeout. A resolver error must still fail closed (blocked).
    monkeypatch.setattr(
        networking.socket,
        "getaddrinfo",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("dns disabled")),
    )
    # Non-standard decimal IMDS IP and metadata hostnames must be rejected
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://2852039166/latest/meta-data/",
        "http://0xa9fea9fe/latest/meta-data/",
    ):
        url, err = networking.normalize_chart_image_url(bad_url)
        assert url is None
        assert err is not None

    # Uppercase scheme is normalized to lowercase for allowed hosts
    monkeypatch.setattr(networking, "is_blocked_outbound_host", lambda host: False)
    url, err = networking.normalize_chart_image_url("HTTPS://example.com/chart.png")
    assert err is None
    assert url == "https://example.com/chart.png"

    url2, err2 = networking.normalize_chart_image_url("HTTP://example.com/chart.png")
    assert err2 is None
    assert url2 == "http://example.com/chart.png"


def test_util6_build_stock_payload_lightweight_skips_dataframe_copy():
    """UTIL-6: lightweight=True does not copy DataFrame or compute MA5/MA25."""
    dates = pd.date_range("2026-01-01", periods=5, freq="D")
    hist = pd.DataFrame(
        {
            "Open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "High": [105.0, 106.0, 107.0, 108.0, 109.0],
            "Low": [99.0, 100.0, 101.0, 102.0, 103.0],
            "Close": [102.0, 103.0, 104.0, 105.0, 106.0],
            "Volume": [1000, 1100, 1200, 1300, 1400],
        },
        index=dates,
    )
    rolling_called = False
    orig_rolling = pd.Series.rolling

    def spy_rolling(self, *args, **kwargs):
        nonlocal rolling_called
        rolling_called = True
        return orig_rolling(self, *args, **kwargs)

    with patch.object(pd.Series, "rolling", spy_rolling):
        payload = stock_payload.build_stock_payload("AAPL", "Apple", "us", hist, lightweight=True)

    assert payload is not None
    assert payload["chart_data"] == []
    assert payload["ohlc_data"] == []
    assert rolling_called is False


def test_util7_parse_retry_after_edge_cases():
    """UTIL-7: Case-insensitive dict headers, numeric 0, bool rejection, and overflow."""

    class _Resp:
        def __init__(self, headers):
            self.headers = headers

    assert http_utils.parse_retry_after(_Resp({"RETRY-AFTER": "12"})) == 12.0
    assert http_utils.parse_retry_after(_Resp({"Retry-After": 0})) == 0.0
    assert http_utils.parse_retry_after(_Resp({"Retry-After": True})) is None
    assert http_utils.parse_retry_after(_Resp({"Retry-After": False})) is None
    assert http_utils.parse_retry_after(_Resp({"Retry-After": 10**400})) is None


def test_util8_extract_json_payload_handles_stage3_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
):
    """UTIL-8: RecursionError during Stage 3 salvage raises ValueError, not RecursionError."""
    def always_recurse(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(json, "loads", always_recurse)
    with pytest.raises(ValueError):
        validators.extract_json_payload('prefix {"a": {"b": 1}} trailing')
