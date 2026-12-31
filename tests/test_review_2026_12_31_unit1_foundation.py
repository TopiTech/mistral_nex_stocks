"""Regression tests for Unit 1 foundation/config/state/storage fixes (2026-12-31)."""

from __future__ import annotations

import builtins
import json
import threading
from pathlib import Path
from unittest.mock import patch

import config_store
from ai_state import AIState
from app_state import app_state
from config import corruption as config_corruption
from utils import storage


def test_is_config_corrupted_transient_oserror_does_not_pin_stat_key(tmp_path: Path) -> None:
    """A transient OSError while re-verifying a repaired config.json must not pin it corrupt."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"api_provider": "mistral"}', encoding="utf-8")

    real_open = builtins.open
    open_calls = {"count": 0}

    def flaky_open(file, *args, **kwargs):
        if Path(file) == cfg_path:
            open_calls["count"] += 1
            if open_calls["count"] == 1:
                raise PermissionError("transient AV/backup lock")
        return real_open(file, *args, **kwargs)

    config_corruption.clear_config_corruption_flag()
    try:
        with patch.object(config_store, "CONFIG_FILE", cfg_path):
            config_store._CONFIG_CORRUPTED = True
            with patch("builtins.open", side_effect=flaky_open):
                # First check hits transient PermissionError -> stays fail-closed
                assert config_corruption.is_config_corrupted() is True
                assert config_corruption._corruption_check_key is None
                # Second check succeeds on the same stat_key -> recovers cleanly
                assert config_corruption.is_config_corrupted() is False
                assert config_store._CONFIG_CORRUPTED is False
                assert open_calls["count"] == 2
    finally:
        config_corruption.clear_config_corruption_flag()


def test_is_config_corrupted_json_decode_error_still_pins_stat_key(tmp_path: Path) -> None:
    """Deterministic JSON corruption still pins _corruption_check_key to avoid repeated re-reads."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{broken json", encoding="utf-8")

    real_open = builtins.open
    open_calls = {"count": 0}

    def counting_open(file, *args, **kwargs):
        if Path(file) == cfg_path:
            open_calls["count"] += 1
        return real_open(file, *args, **kwargs)

    config_corruption.clear_config_corruption_flag()
    try:
        with patch.object(config_store, "CONFIG_FILE", cfg_path):
            config_store._CONFIG_CORRUPTED = True
            with patch("builtins.open", side_effect=counting_open):
                assert config_corruption.is_config_corrupted() is True
                assert config_corruption._corruption_check_key is not None
                assert config_corruption.is_config_corrupted() is True
                assert open_calls["count"] == 1
    finally:
        config_corruption.clear_config_corruption_flag()


def test_load_user_stocks_skips_publish_while_other_thread_holds_mutation_lock(
    tmp_path: Path,
) -> None:
    """load_user_stocks(force=True) must not clobber an uncommitted mutation held by another thread."""
    stocks_file = tmp_path / "user_stocks.json"
    stocks_file.write_text(
        json.dumps({"us": {"AAPL": {"name": "Apple"}}, "jp": {}, "idx": {}}),
        encoding="utf-8",
    )

    with app_state.market.user_stocks_lock:
        app_state.market.user_us.clear()
        app_state.market.user_us["AAPL"] = {"name": "Apple"}
        app_state.market.user_us["MSFT"] = {"name": "Microsoft (uncommitted)"}
        app_state.market.user_jp.clear()
        app_state.market.user_idx.clear()

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_mutation_lock() -> None:
        with app_state.market.user_stocks_mutation_lock:
            lock_acquired.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=hold_mutation_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=2.0)
    try:
        with patch.object(storage, "USER_STOCKS_FILE", stocks_file):
            storage.load_user_stocks(force=True)
        # Uncommitted MSFT mutation must still be intact
        with app_state.market.user_stocks_lock:
            assert "MSFT" in app_state.market.user_us
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    # After mutation lock is released, load_user_stocks(force=True) publishes normally
    with patch.object(storage, "USER_STOCKS_FILE", stocks_file):
        storage.load_user_stocks(force=True)
    with app_state.market.user_stocks_lock:
        assert set(app_state.market.user_us.keys()) == {"AAPL"}


def test_ai_state_model_usage_maps_are_bounded() -> None:
    """Per-model usage dicts must be capped at _MAX_TRACKED_MODELS while preserving totals."""
    state = AIState()
    cap = AIState._MAX_TRACKED_MODELS
    total_models = cap + 25

    for i in range(total_models):
        state.record_ai_usage(
            {"prompt_tokens": 10, "completion_tokens": 5},
            model=f"custom-mistral-{i}",
            provider="mistral",
        )
        state.record_ai_usage(
            {"prompt_tokens": 20, "completion_tokens": 7},
            model=f"custom-openai-{i}",
            provider="openai_compatible",
        )

    assert len(state.mistral_model_usage) == cap
    assert len(state.openai_model_usage) == cap

    m_stats = state.mistral_usage_stats()
    assert m_stats["call_count"] == total_models
    assert m_stats["prompt_tokens"] == total_models * 10
    assert m_stats["completion_tokens"] == total_models * 5
    assert m_stats["by_model"]["unknown"]["prompt_tokens"] == 25 * 10

    o_stats = state.openai_usage_stats()
    assert o_stats["call_count"] == total_models
    assert o_stats["prompt_tokens"] == total_models * 20
    assert o_stats["completion_tokens"] == total_models * 7
    assert o_stats["by_model"]["unknown"]["prompt_tokens"] == 25 * 20
