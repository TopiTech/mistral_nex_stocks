"""Cross-layer integration tests: chat history SQLite store boundaries.

Pins persistence behavior across store reopen (DB ↔ memory), encryption at
rest, per-session metadata, deterministic ordering when the clock stalls,
per-session trim budgets (including max_msgs=1) and Unicode/special-character
session keys.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import utils.chat_history as chat_history_module
from utils.chat_history import SQLiteChatHistoryStore


@pytest.fixture
def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    db_file = tmp_path / "chat_history.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    monkeypatch.setattr(chat_history_module, "_db_initialized", False)
    chat_history_module.init_db()
    yield db_file
    SQLiteChatHistoryStore._reset_for_testing()


def _raw_rows(db_path: Path, session_id: str) -> list[tuple[Any, ...]]:
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            "SELECT role, content FROM chat_messages WHERE session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()


def test_huge_unicode_control_content_survives_reopen_is_encrypted_and_capped(
    temp_db: Path,
) -> None:
    marker = "W8_SECRET_MARKER_日本語<&>\"'\n\x00 \U0001F600 " * 3000
    store = SQLiteChatHistoryStore(max_sessions=4, max_msgs_per_session=4)
    try:
        out = store.record_turn(
            "w8:scope:us:W8CHAT",
            init_messages=[{"role": "system", "content": "sys"}],
            append={"role": "user", "content": marker},
            max_msgs=30,
        )
        out = store.record_turn(
            "w8:scope:us:W8CHAT",
            append={"role": "assistant", "content": "answer " + marker},
            max_msgs=30,
        )
        out = store.record_turn(
            "w8:scope:us:W8CHAT",
            append={"role": "user", "content": "tail"},
            max_msgs=30,
        )
    finally:
        store.close_all()

    # Route-level trim (max_msgs=30) + store cap (4) keep system + last 3.
    assert [message["role"] for message in out] == ["system", "user", "assistant", "user"]
    assert out[1]["content"] == marker
    assert out[2]["content"] == "answer " + marker

    reopened = SQLiteChatHistoryStore(max_sessions=4, max_msgs_per_session=4)
    try:
        loaded = reopened["w8:scope:us:W8CHAT"]
    finally:
        reopened.close_all()
    assert loaded == out
    assert loaded[1]["content"] == marker
    assert loaded[-1]["content"] == "tail"

    rows = _raw_rows(temp_db, "w8:scope:us:W8CHAT")
    assert len(rows) == 4
    for _role, content in rows:
        assert marker not in str(content)
        assert "answer " not in str(content)
    assert marker.encode("utf-8") not in temp_db.read_bytes()
    wal_path = Path(str(temp_db) + "-wal")
    if wal_path.exists():
        assert marker.encode("utf-8") not in wal_path.read_bytes()

    with sqlite3.connect(str(temp_db)) as conn:
        metadata = conn.execute(
            "SELECT message_count, created_at FROM chat_sessions WHERE session_id = ?",
            ("w8:scope:us:W8CHAT",),
        ).fetchone()
    assert metadata is not None
    assert metadata[0] == 4
    assert metadata[1] > 0


def test_identical_clock_timestamps_preserve_fifo_order_after_reopen(
    temp_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat_history_module, "_get_timestamp", lambda: 1_700_000_000.0)
    store = SQLiteChatHistoryStore(max_sessions=4, max_msgs_per_session=10)
    session_id = "w8:clock:us:W8ORD"
    try:
        store.record_turn(
            session_id,
            init_messages=[{"role": "system", "content": "sys"}],
        )
        for index in range(5):
            store.record_turn(
                session_id,
                append={"role": "user", "content": f"m{index}"},
                max_msgs=30,
            )
        loaded = store[session_id]
    finally:
        store.close_all()
    assert [message["content"] for message in loaded] == ["sys", "m0", "m1", "m2", "m3", "m4"]

    reopened = SQLiteChatHistoryStore(max_sessions=4, max_msgs_per_session=10)
    try:
        reloaded = reopened[session_id]
    finally:
        reopened.close_all()
    assert [message["content"] for message in reloaded] == [
        "sys",
        "m0",
        "m1",
        "m2",
        "m3",
        "m4",
    ]
    with sqlite3.connect(str(temp_db)) as conn:
        timestamps = [
            row[0]
            for row in conn.execute(
                "SELECT timestamp FROM chat_messages WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        ]
    assert timestamps == [1_700_000_000.0] * 6


def test_max_msgs_one_budget_keeps_first_message_without_duplication(temp_db: Path) -> None:
    store = SQLiteChatHistoryStore(max_sessions=4, max_msgs_per_session=10)
    try:
        session_id = "w8:budget:us:W8ONE"
        first = store.record_turn(
            session_id,
            init_messages=[{"role": "system", "content": "sys"}],
            append={"role": "user", "content": "u1"},
            max_msgs=1,
        )
        second = store.record_turn(
            session_id,
            append={"role": "user", "content": "u2"},
            max_msgs=1,
        )
        assert first == [{"role": "system", "content": "sys"}]
        assert second == [{"role": "system", "content": "sys"}]
        assert store[session_id] == [{"role": "system", "content": "sys"}]

        no_system_id = "w8:budget:us:W8NOSYS"
        store.record_turn(
            no_system_id,
            append={"role": "user", "content": "first"},
            max_msgs=1,
        )
        no_system_second = store.record_turn(
            no_system_id,
            append={"role": "user", "content": "second"},
            max_msgs=1,
        )
        assert no_system_second == [{"role": "user", "content": "first"}]
    finally:
        store.close_all()
    reopened = SQLiteChatHistoryStore(max_sessions=4, max_msgs_per_session=10)
    try:
        assert reopened[session_id] == [{"role": "system", "content": "sys"}]
        assert reopened[no_system_id] == [{"role": "user", "content": "first"}]
    finally:
        reopened.close_all()


def test_unicode_special_session_keys_stay_isolated_across_reopen(temp_db: Path) -> None:
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    fancy = "scope-日本語-\U0001F600:us:W8"
    plain = "scope:us:W8"
    try:
        store[fancy] = [{"role": "user", "content": "fancy"}]
        store[plain] = [{"role": "user", "content": "plain"}]
        assert fancy in store
        assert plain in store
        assert store[fancy] == [{"role": "user", "content": "fancy"}]
        assert store[plain] == [{"role": "user", "content": "plain"}]
        del store[fancy]
        assert fancy not in store
        assert plain in store
        assert len(store) == 1
    finally:
        store.close_all()
    reopened = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    try:
        assert fancy not in reopened
        assert reopened[plain] == [{"role": "user", "content": "plain"}]
    finally:
        reopened.close_all()
    assert _raw_rows(temp_db, fancy) == []
    assert len(_raw_rows(temp_db, plain)) == 1
