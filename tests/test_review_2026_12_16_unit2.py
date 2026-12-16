"""Regression tests for 2026-12-16 comprehensive code review — Unit 2 (Utils, Storage, Cache, Validators)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app_state import app_state


def test_d3_1_expired_disk_fallback_is_not_recached_into_global_cache(tmp_path: Path) -> None:
    """D3-1: Expired ignore_ttl disk fallback must not be promoted into fresh 24h global_cache."""
    from utils.caching import clear_cache_key, peek_cached
    from utils.stock_payload import get_stock_info_cached

    sym = "EXPFB26"
    disk_key = f"info_disk_{sym}"
    short_key = f"info_short_{sym}"
    clear_cache_key(f"info_{sym}")
    clear_cache_key(f"info_{sym}__failed")
    with app_state.yfinance_short_cache_lock:
        app_state.yfinance_short_cache.pop(short_key, None)

    app_state.stock_disk_cache.set(
        disk_key,
        {"regularMarketPrice": 123.4, "shortName": "Expired Fallback Co", "sector": "Tech", "marketCap": 1000},
    )
    # Age the disk entry past TTL by setting stored_at far in the past
    entry_path = app_state.stock_disk_cache._entry_path(disk_key)
    raw = json.loads(entry_path.read_text(encoding="utf-8"))
    raw["stored_at"] = 1.0
    entry_path.write_text(json.dumps(raw), encoding="utf-8")

    try:
        with patch.object(app_state.market, "is_yf_rate_limited", return_value=True):
            res = get_stock_info_cached(sym)
        assert res.get("shortName") == "Expired Fallback Co"
        assert peek_cached(f"info_{sym}", duration=86400) is None
        with app_state.yfinance_short_cache_lock:
            assert short_key not in app_state.yfinance_short_cache
    finally:
        clear_cache_key(f"info_{sym}")
        clear_cache_key(f"info_{sym}__failed")
        app_state.stock_disk_cache.delete(disk_key)


def test_d3_2_and_d3_5_chat_history_db_path_switch_init_fail_and_getitem_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3-2/D3-5: Switching DB_PATH detaches stale conn; init failure does not cache broken conn; DB error propagates."""
    import utils.chat_history as ch

    db1 = tmp_path / "chat1.db"
    db2 = tmp_path / "chat2.db"
    ch.SQLiteChatHistoryStore._reset_for_testing()
    monkeypatch.setattr(ch, "DB_PATH", db1)
    store = ch.SQLiteChatHistoryStore()
    try:
        store["s1"] = [{"role": "user", "content": "one"}]
        assert store["s1"][0]["content"] == "one"

        # Switching DB_PATH on the same thread must use db2, not stale cached db1 conn
        monkeypatch.setattr(ch, "DB_PATH", db2)
        assert "s1" not in store
        store["s2"] = [{"role": "user", "content": "two"}]
        assert store["s2"][0]["content"] == "two"

        # DB failure in __getitem__ must propagate instead of silently returning []
        with patch.object(store, "_execute_in_transaction", side_effect=sqlite3.OperationalError("io error")):
            with pytest.raises(sqlite3.OperationalError):
                _ = store["s2"]
    finally:
        ch.SQLiteChatHistoryStore._reset_for_testing()


def test_d3_2_init_db_failure_prevents_broken_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3-2: Failed init_db raises cleanly on first store access instead of using uninitialized DB."""
    import utils.chat_history as ch

    db_bad = tmp_path / "bad.db"
    ch.SQLiteChatHistoryStore._reset_for_testing()
    monkeypatch.setattr(ch, "DB_PATH", db_bad)
    try:
        store = ch.SQLiteChatHistoryStore(lazy_init=True)
        with patch("utils.chat_history._run_migration", side_effect=sqlite3.OperationalError("locked")):
            with pytest.raises(RuntimeError, match="initialization failed"):
                store._get_connection()
    finally:
        ch.SQLiteChatHistoryStore._reset_for_testing()


def test_d3_3_and_d3_4_load_user_stocks_preserves_fresher_fx_and_retries_after_load_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3-3/D3-4: Older disk FX ts does not clobber fresher in-memory rate; non-forced load recovers after error."""
    from utils import storage

    stocks_file = tmp_path / "user_stocks.json"
    monkeypatch.setattr(storage, "USER_STOCKS_FILE", str(stocks_file))
    stocks_file.write_text("{corrupt json", encoding="utf-8")

    with app_state.market.user_stocks_lock:
        orig_rev = app_state.market.user_stocks_rev
        orig_loaded = app_state.market.last_loaded_rev
        orig_err = app_state.market.user_stocks_load_error
        orig_fx = app_state.market.last_usdjpy_rate
        orig_fx_ts = app_state.market.last_usdjpy_rate_ts
        app_state.market.user_stocks_load_error = False
        app_state.market.last_loaded_rev = app_state.market.user_stocks_rev

    try:
        storage.load_user_stocks(force=True)
        assert app_state.market.user_stocks_load_error is True

        # Repair disk file with older FX timestamp than current live memory FX timestamp
        stocks_file.write_text(
            json.dumps(
                {
                    "us": {"NVDA": {"name": "NVIDIA"}},
                    "jp": {},
                    "idx": {},
                    "last_usdjpy_rate": 140.0,
                    "last_usdjpy_rate_ts": 1000.0,
                }
            ),
            encoding="utf-8",
        )
        with app_state.market.user_stocks_lock:
            app_state.market.last_usdjpy_rate = 155.5
            app_state.market.last_usdjpy_rate_ts = 2000.0

        # Non-forced load must still recover even though user_stocks_rev == last_loaded_rev
        storage.load_user_stocks(force=False)
        assert app_state.market.user_stocks_load_error is False
        assert "NVDA" in app_state.market.user_us
        assert app_state.market.last_usdjpy_rate == pytest.approx(155.5)
        assert app_state.market.last_usdjpy_rate_ts == pytest.approx(2000.0)
    finally:
        with app_state.market.user_stocks_lock:
            app_state.market.user_stocks_rev = orig_rev
            app_state.market.last_loaded_rev = orig_loaded
            app_state.market.user_stocks_load_error = orig_err
            app_state.market.last_usdjpy_rate = orig_fx
            app_state.market.last_usdjpy_rate_ts = orig_fx_ts


def test_d3_6_and_d3_7_validators_edge_cases() -> None:
    """D3-6/D3-7: Non-mapping normalize input, NaN rejection, uppercase JSON fence, citation obj chunks, safe single-quote repair."""
    from utils.validators import (
        extract_chat_content,
        extract_json_payload,
        normalize_analysis_result,
    )

    # 1. Truthy non-mapping must not raise in normalize_analysis_result
    norm = normalize_analysis_result("not-a-dict")
    assert norm["recommendation"] == "中立"
    assert norm["target_price_3m"] == 0

    norm_nan = normalize_analysis_result({"target_price_3m": float("nan")})
    assert norm_nan["target_price_3m"] == 0

    # 2. Case-insensitive ```JSON fence + rejecting NaN constants + safe single-quote repair outside strings
    fenced = 'Prefix\n```JSON\n{"recommendation": "買い", "summary": "Note \'foo\': bar"}\n```'
    extracted = extract_json_payload(fenced)
    assert json.loads(extracted)["summary"] == "Note 'foo': bar"

    only_nan_salvaged = extract_json_payload('{"target_price_3m": NaN}')
    assert "NaN" not in only_nan_salvaged
    assert json.loads(only_nan_salvaged) == {}
    partial_nan_salvaged = extract_json_payload('{"recommendation": "買い", "target_price_3m": NaN}')
    assert "NaN" not in partial_nan_salvaged
    assert json.loads(partial_nan_salvaged) == {"recommendation": "買い"}

    # 3. Object-style citation chunk is skipped, and empty list content falls back to reasoning_content
    resp_citation = {
        "choices": [
            {
                "message": {
                    "content": [
                        SimpleNamespace(type="citation", text="[cite-ignored]"),
                        SimpleNamespace(type="text", text="Actual answer"),
                    ]
                }
            }
        ]
    }
    assert extract_chat_content(resp_citation) == "Actual answer"

    resp_empty_list_reasoning = {
        "choices": [
            {
                "message": {
                    "content": [],
                    "reasoning_content": "Recovered reasoning",
                }
            }
        ]
    }
    assert extract_chat_content(resp_empty_list_reasoning) == "Recovered reasoning"


def test_d3_8_and_d3_9_disk_cache_oserror_and_extension_origin_case(tmp_path: Path) -> None:
    """D3-8/D3-9: path.exists OSError in has()/delete() returns False; uppercase extension scheme normalizes."""
    from utils.disk_cache import StockDiskCache
    from utils.networking import _normalize_extension_origin

    cache = StockDiskCache(tmp_path / "dc", max_entries=8, default_ttl=60)
    with patch.object(Path, "exists", side_effect=OSError("stat failed")):
        assert cache.has("k") is False
        assert cache.delete("k") is False

    ext_id = "a" * 32
    assert _normalize_extension_origin(f"CHROME-EXTENSION://{ext_id.upper()}/") == f"chrome-extension://{ext_id}"
    assert _normalize_extension_origin(f"MOZ-EXTENSION://{ext_id.upper()}") == f"moz-extension://{ext_id}"
