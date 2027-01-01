"""Data-layer regression tests (w4, 2027-01-01).

Covers SQLite chat-history boundary consistency (session-id UTF-8 validation,
treating unqueryable keys as absent in read-only probes, legacy NULL/blank role
normalization in trailing-row comparisons, schema index repair on init) and the
orphaned tmp-file sweep for encrypted AI portfolio writes.
"""

from __future__ import annotations

import os
import sqlite3
import time
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

import services.ai_portfolio_service as aps
import utils.chat_history as chat_history_module
from utils.chat_history import SQLiteChatHistoryStore


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "chat_history.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    monkeypatch.setattr(chat_history_module, "_db_initialized", False)
    chat_history_module.init_db()
    yield db_file
    SQLiteChatHistoryStore._reset_for_testing()


def test_surrogate_session_id_is_rejected_before_sql_and_not_silently_dropped(temp_db):
    """Lone surrogates cannot be bound as SQL TEXT; validate them like roles."""
    bad_key = "bad\ud800key"
    with SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10) as store:
        for call in (
            lambda: store.__setitem__(bad_key, [{"role": "user", "content": "x"}]),
            lambda: store.add_message(bad_key, {"role": "user", "content": "x"}),
            lambda: store.record_turn(bad_key, append={"role": "user", "content": "x"}),
            lambda: store.append_message_if_not_duplicate(
                bad_key, {"role": "user", "content": "x"}
            ),
            lambda: store.pop_last_user_message_if_matches(bad_key, "x"),
            lambda: store.move_to_end(bad_key),
        ):
            with pytest.raises(ValueError, match="UTF-8"):
                call()

    conn = sqlite3.connect(str(temp_db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0
    finally:
        conn.close()


def test_surrogate_session_id_read_probes_behave_like_absent_key(temp_db):
    """Read-only dict-style probes must not leak UnicodeEncodeError."""
    bad_key = "bad\ud800key"
    with SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10) as store:
        store["ok"] = [{"role": "user", "content": "hi"}]
        assert (bad_key in store) is False
        assert store.get(bad_key, "missing") == "missing"
        with pytest.raises(KeyError):
            _ = store[bad_key]
        # A normal key still works and the probe created nothing.
        assert store["ok"] == [{"role": "user", "content": "hi"}]
        assert len(store) == 1


def test_legacy_null_and_blank_role_trailing_rows_use_read_normalization(temp_db):
    """Dedup/rollback must treat stored NULL/blank roles exactly as reads do."""
    conn = sqlite3.connect(str(temp_db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO chat_sessions (session_id, last_accessed) VALUES ('legacy_null', 1.0)"
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) "
            "VALUES ('legacy_null', NULL, 'hi', 1.0)"
        )
        conn.execute(
            "INSERT INTO chat_sessions (session_id, last_accessed) VALUES ('legacy_blank', 2.0)"
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) "
            "VALUES ('legacy_blank', '   ', 'yo', 2.0)"
        )
        conn.commit()
    finally:
        conn.close()

    with SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10) as store:
        # The read contract presents both rows as role "user".
        assert store["legacy_null"] == [{"role": "user", "content": "hi"}]
        assert store["legacy_blank"] == [{"role": "user", "content": "yo"}]
        # Dedup recognizes the trailing turn instead of appending a duplicate.
        assert (
            store.append_message_if_not_duplicate(
                "legacy_null", {"role": "user", "content": "hi"}
            )
            is False
        )
        assert (
            store.append_message_if_not_duplicate(
                "legacy_blank", {"role": "user", "content": "yo"}
            )
            is False
        )
        # Rollback also recognizes the normalized trailing user turn.
        assert store.pop_last_user_message_if_matches("legacy_null", "hi") is True
        assert store.pop_last_user_message_if_matches("legacy_blank", "yo") is True
        assert store["legacy_null"] == []
        assert store["legacy_blank"] == []


def test_init_repairs_missing_messages_session_index(tmp_path, monkeypatch):
    """A v2-tagged DB whose lookup index was dropped must get it recreated."""
    db_file = tmp_path / "chat_index_repair.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    chat_history_module._reset_db_state()
    chat_history_module.init_db()
    SQLiteChatHistoryStore._reset_for_testing()

    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("DROP INDEX idx_messages_session")
        conn.commit()
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
                "AND name='idx_messages_session'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()

    monkeypatch.setattr(chat_history_module, "_db_initialized", False)
    chat_history_module.init_db()
    conn = sqlite3.connect(str(db_file))
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
                "AND name='idx_messages_session'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()
    SQLiteChatHistoryStore._reset_for_testing()


def test_ai_portfolio_write_sweeps_stale_tmp_and_keeps_fresh_and_unrelated(tmp_path):
    """Crash-killed writes must not accumulate .{name}.{uuid}.tmp garbage forever."""
    storage = tmp_path / "ai_portfolios.json"
    stale_tmp = tmp_path / f".{storage.name}.deadbeef.tmp"
    fresh_tmp = tmp_path / f".{storage.name}.cafebabe.tmp"
    unrelated_tmp = tmp_path / "other.json.deadbeef.tmp"
    for path in (stale_tmp, fresh_tmp, unrelated_tmp):
        path.write_text("partial", encoding="utf-8")
    old_ts = time.time() - aps._STALE_AI_PORTFOLIO_TMP_GRACE_SEC - 60.0
    os.utime(stale_tmp, (old_ts, old_ts))
    os.utime(unrelated_tmp, (old_ts, old_ts))

    master_key = Fernet.generate_key().decode("ascii")
    with patch.object(aps, "AI_PORTFOLIO_STORAGE_FILE", storage):
        aps._write_saved_ai_portfolios([], master_key=master_key)
        assert storage.exists()
        assert aps._load_saved_ai_portfolios_strict(master_key=master_key) == []

    assert not stale_tmp.exists()
    assert fresh_tmp.exists()
    assert unrelated_tmp.exists()
