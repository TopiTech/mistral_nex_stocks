"""C-02 regression tests: deeply nested JSON must fail closed everywhere.

``json.load``/``json.loads`` raise ``RecursionError`` (not ``ValueError``)
on pathologically nested input. The config read path already maps that to
the corruption contract (M26); these tests pin the same fail-closed
behaviour at every sibling parse site so a hand-crafted deep file cannot
crash a load/migration/merge or, worse, be mistaken for "complete".
"""

from __future__ import annotations

import json
import threading
from contextlib import nullcontext

import pytest

import config.io as config_io
import config_store
from config import atomic_write, merge
from utils import storage


@pytest.fixture()
def _low_recursion():
    """No-op kept for call-site symmetry.

    The stdlib JSON C scanner does not honour ``sys.setrecursionlimit``
    (CPython counts C recursion separately, and only raises
    ``RecursionError`` once its own C-stack guard trips), so lowering the
    Python limit does not make a 400-deep fixture fail. The fixture below
    therefore uses a depth of 100,000 — deep enough to trip the C guard at
    any supported recursion limit — instead of a limit tweak.
    """
    return


def _deep_text(depth: int = 100_000) -> str:
    return "[" * depth + "]" * depth


def test_user_stocks_target_is_complete_rejects_deep_json(tmp_path, _low_recursion):
    deep = tmp_path / "deep.json"
    deep.write_text(_deep_text(), encoding="utf-8")
    assert storage._user_stocks_target_is_complete(deep) is False  # RecursionError -> incomplete


def test_migrate_legacy_user_stocks_fails_closed_on_deep_json(
    tmp_path, monkeypatch, _low_recursion
):
    legacy = tmp_path / "legacy.json"
    target = tmp_path / "user_stocks.json"
    legacy.write_text(_deep_text(), encoding="utf-8")
    monkeypatch.setattr(storage, "_get_legacy_user_stocks_path", lambda: legacy)
    monkeypatch.setattr(storage, "_get_user_stocks_path", lambda: target)
    storage._reset_legacy_migration_memo()

    assert storage._migrate_legacy_user_stocks() is False
    # The only recoverable copy is untouched, and no target was created.
    assert legacy.exists()
    assert not target.exists()


def test_locked_read_returns_sentinel_on_deep_json(tmp_path, monkeypatch, _low_recursion):
    # Point the module-level path at the deep file for this test only.
    deep = tmp_path / "user_stocks.json"
    deep.write_text(_deep_text(), encoding="utf-8")
    monkeypatch.setattr(storage, "_get_user_stocks_path", lambda: deep)
    result = storage._locked_read_user_stocks(tmp_path / "user_stocks.lock")
    assert result is storage._USER_STOCKS_READ_FAILED


def test_is_complete_json_object_rejects_deep_json(tmp_path, _low_recursion):
    deep = tmp_path / "config.json"
    deep.write_text(_deep_text(), encoding="utf-8")
    assert atomic_write._is_complete_json_object(deep) is False


def test_remove_stale_legacy_config_keeps_deep_legacy(
    tmp_path, monkeypatch, _low_recursion
):
    runtime = tmp_path / "runtime.json"
    legacy = tmp_path / "legacy.json"
    runtime.write_text(json.dumps({"a": 1}), encoding="utf-8")
    legacy.write_text(_deep_text(), encoding="utf-8")

    assert merge._remove_stale_legacy_config(legacy, runtime) is False
    assert legacy.exists()


def test_merge_configs_aborts_on_deep_runtime(tmp_path, monkeypatch, _low_recursion):
    legacy = tmp_path / "legacy.json"
    runtime = tmp_path / "runtime.json"
    legacy.write_text(json.dumps({"mistral_model": "x"}), encoding="utf-8")
    runtime.write_text(_deep_text(), encoding="utf-8")
    monkeypatch.setattr(
        config_store, "config_update_lock", lambda: nullcontext()
    )

    before = runtime.read_text(encoding="utf-8")
    assert merge._merge_configs(legacy, runtime) is False
    assert runtime.read_text(encoding="utf-8") == before


def test_sync_legacy_preferences_raises_on_deep_json(
    tmp_path, monkeypatch, _low_recursion
):
    legacy = tmp_path / "legacy.json"
    runtime = tmp_path / "runtime.json"
    legacy.write_text(_deep_text(), encoding="utf-8")
    runtime.write_text(json.dumps({"a": 1}), encoding="utf-8")
    monkeypatch.setattr(config_store, "LEGACY_CONFIG_FILE", legacy)
    monkeypatch.setattr(config_store, "CONFIG_FILE", runtime)
    monkeypatch.setattr(config_store, "config_update_lock", lambda: nullcontext())
    monkeypatch.setattr(merge, "_merge_configs", lambda _l, _r: True)

    with pytest.raises(RuntimeError):
        config_io._sync_legacy_preferences_into_runtime("test")


def test_load_config_treats_deep_json_as_corruption(
    tmp_path, monkeypatch, _low_recursion
):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(_deep_text(), encoding="utf-8")
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
    monkeypatch.setattr(config_io, "_sweep_stale_tmp_files", lambda *a, **k: None)
    monkeypatch.setattr(
        config_store, "_CONFIG_LOCK", threading.RLock()
    )

    result = config_io.load_config()
    assert isinstance(result, dict)
    assert config_store._CONFIG_CORRUPTED is True
    backups = list(tmp_path.glob("config.json.corrupt.*.bak"))
    assert backups, "deep JSON must produce a sanitized corrupt backup"
