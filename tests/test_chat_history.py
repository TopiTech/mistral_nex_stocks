"""Unit tests for SQLiteChatHistoryStore in utils/chat_history.py."""

import pytest

import utils.chat_history as chat_history_module
from utils.chat_history import SQLiteChatHistoryStore


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Monkeypatches the DB_PATH to a temporary path and re-runs init_db.

    Resets the module-level ``_db_initialized`` flag so that each test method
    gets a fresh database at its own temp path. Without this reset, the guard
    inside init_db() would skip DB creation for all tests after the first one,
    because the flag persists across tests within the same Python process.
    """
    db_file = tmp_path / "chat_history.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    monkeypatch.setattr(chat_history_module, "_db_initialized", False)
    chat_history_module.init_db()
    yield db_file
    SQLiteChatHistoryStore._reset_for_testing()


def test_sqlite_chat_history_basic_operations(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)

    # Basic dict interface __contains__ and __getitem__/__setitem__
    session_id = "test_session"
    assert session_id not in store

    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello!"},
    ]

    store[session_id] = messages
    assert session_id in store

    loaded = store[session_id]
    assert len(loaded) == 2
    assert loaded[0]["role"] == "system"
    assert loaded[1]["content"] == "Hello!"


def test_sqlite_chat_history_max_sessions_limit(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=3, max_msgs_per_session=5)

    # Create 4 sessions
    for i in range(4):
        store[f"session_{i}"] = [{"role": "user", "content": f"msg_{i}"}]

    # Only sessions 1, 2, 3 should exist. session_0 should have been popped (oldest accessed).
    assert "session_0" not in store
    assert "session_1" in store
    assert "session_2" in store
    assert "session_3" in store
    assert len(store) == 3


def test_sqlite_chat_history_max_messages_limit(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=3)

    session_id = "limit_test"
    messages = [
        {"role": "system", "content": "System message"},
        {"role": "user", "content": "Msg 1"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "user", "content": "Msg 2"},
    ]

    store[session_id] = messages

    loaded = store[session_id]
    # Length should be capped at max_msgs_per_session (3)
    # The system message at index 0 should be preserved, and the last 2 messages (Reply 1, Msg 2) kept
    assert len(loaded) == 3
    assert loaded[0]["role"] == "system"
    assert loaded[1]["content"] == "Reply 1"
    assert loaded[2]["content"] == "Msg 2"


def test_sqlite_chat_history_key_error_on_missing(temp_db):
    store = SQLiteChatHistoryStore()
    with pytest.raises(KeyError):
        _ = store["non_existent"]


def test_sqlite_chat_history_clear_and_len(temp_db):
    store = SQLiteChatHistoryStore()
    store["session_1"] = [{"role": "user", "content": "hi"}]
    store["session_2"] = [{"role": "user", "content": "hello"}]
    assert len(store) == 2

    store.clear()
    assert len(store) == 0
    assert "session_1" not in store


def test_chat_message_content_encrypted_at_rest(temp_db):
    """M-3: stored chat message content must be Fernet-encrypted, not plaintext."""
    import sqlite3

    store = SQLiteChatHistoryStore()
    store["enc_session"] = [{"role": "user", "content": "super secret message"}]

    conn = sqlite3.connect(str(temp_db))
    row = conn.execute(
        "SELECT content FROM chat_messages WHERE session_id = 'enc_session'"
    ).fetchone()
    conn.close()

    assert row is not None
    stored = row[0]
    # Content must be prefixed with the Fernet marker and not be plaintext.
    assert stored.startswith("fernet:")
    assert "super secret message" not in stored
    # Round-trip through the store still returns the plaintext.
    assert store["enc_session"][0]["content"] == "super secret message"


def test_legacy_plaintext_rows_still_readable(temp_db):
    """M-3: pre-encryption plaintext rows remain readable (backward compat)."""
    import sqlite3

    store = SQLiteChatHistoryStore()
    conn = sqlite3.connect(str(temp_db))
    conn.execute("INSERT INTO chat_sessions (session_id, last_accessed) VALUES ('legacy', 1.0)")
    conn.execute(
        "INSERT INTO chat_messages (session_id, role, content, timestamp) "
        "VALUES ('legacy', 'user', 'old plaintext message', 1.0)"
    )
    conn.commit()
    conn.close()

    loaded = store["legacy"]
    assert len(loaded) == 1
    assert loaded[0]["content"] == "old plaintext message"


def test_add_message_encrypts_content(temp_db):
    """M-3: add_message path must also encrypt content at rest."""
    import sqlite3

    store = SQLiteChatHistoryStore()
    store.add_message("app_enc", {"role": "user", "content": "append secret"})

    conn = sqlite3.connect(str(temp_db))
    row = conn.execute("SELECT content FROM chat_messages WHERE session_id = 'app_enc'").fetchone()
    conn.close()

    assert row is not None
    assert row[0].startswith("fernet:")
    assert "append secret" not in row[0]
    assert store["app_enc"][0]["content"] == "append secret"


def test_encrypt_failure_is_fail_closed(temp_db, monkeypatch):
    """Encryption failure must not persist plaintext chat content."""
    import sqlite3

    def _boom(_content: str, _fernet: object = None) -> str:
        raise RuntimeError("no master key")

    monkeypatch.setattr(chat_history_module, "_encrypt_content", _boom)
    store = SQLiteChatHistoryStore()

    try:
        store["fail_closed"] = [{"role": "user", "content": "must not leak"}]
        raised = False
    except RuntimeError:
        raised = True
    assert raised

    conn = sqlite3.connect(str(temp_db))
    row = conn.execute(
        "SELECT content FROM chat_messages WHERE session_id = 'fail_closed'"
    ).fetchone()
    conn.close()
    assert row is None


def test_sqlite_chat_history_move_to_end_and_popitem(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=2)
    store["session_1"] = [{"role": "user", "content": "hi"}]
    store["session_2"] = [{"role": "user", "content": "hello"}]

    # session_1 is oldest, session_2 is newest.
    # Touch session_1 to make it newest.
    store.move_to_end("session_1")

    # Add third session, session_2 should be removed now because it's the oldest.
    store["session_3"] = [{"role": "user", "content": "hey"}]

    assert "session_2" not in store
    assert "session_1" in store
    assert "session_3" in store


def test_sqlite_chat_history_get(temp_db):
    """Test get() method with existing, empty and missing keys."""
    store = SQLiteChatHistoryStore()
    store["session_1"] = [{"role": "user", "content": "hello"}]

    # Existing key
    msgs = store.get("session_1")
    assert msgs is not None
    assert len(msgs) == 1
    assert msgs[0]["content"] == "hello"

    # Missing key with default None
    assert store.get("non_existent") is None

    # Missing key with custom default
    assert store.get("non_existent", []) == []
    assert store.get("non_existent", "default_val") == "default_val"


def test_sqlite_chat_history_delitem(temp_db):
    """Test __delitem__ deletes session and cascades to messages, raising KeyError if missing."""
    import sqlite3

    store = SQLiteChatHistoryStore()
    store["del_session"] = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]
    assert "del_session" in store
    assert len(store) == 1

    # Deleting existing session
    del store["del_session"]
    assert "del_session" not in store
    assert len(store) == 0

    # Ensure message rows are also deleted by foreign-key cascade
    conn = sqlite3.connect(str(temp_db))
    msg_rows = conn.execute(
        "SELECT COUNT(*) FROM chat_messages WHERE session_id = 'del_session'"
    ).fetchone()[0]
    session_rows = conn.execute(
        "SELECT COUNT(*) FROM chat_sessions WHERE session_id = 'del_session'"
    ).fetchone()[0]
    conn.close()
    assert msg_rows == 0
    assert session_rows == 0

    # Deleting non-existent session raises KeyError
    with pytest.raises(KeyError):
        del store["del_session"]


def test_sqlite_chat_history_pop(temp_db):
    """Test pop() returns messages and deletes session, supporting default values."""
    store = SQLiteChatHistoryStore()
    store["pop_session"] = [{"role": "user", "content": "pop me"}]

    # Pop existing session
    popped = store.pop("pop_session")
    assert len(popped) == 1
    assert popped[0]["content"] == "pop me"
    assert "pop_session" not in store

    # Pop missing session with default
    assert store.pop("pop_session", "default_res") == "default_res"
    assert store.pop("pop_session", None) is None
    assert store.pop("pop_session", []) == []

    # Pop missing session without default raises KeyError
    with pytest.raises(KeyError):
        store.pop("pop_session")

    # Extra arguments raise TypeError
    with pytest.raises(TypeError):
        store.pop("pop_session", "default", "extra")


def test_sqlite_chat_history_cross_thread_closing(temp_db):
    """Test cross-thread connection closing operates without ProgrammingError or unclosed warnings."""
    import threading

    store = SQLiteChatHistoryStore()

    def _worker(thread_id: int):
        store[f"thread_sess_{thread_id}"] = [{"role": "user", "content": f"msg {thread_id}"}]

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(store) == 4

    # Close all connections from main thread (cross-thread close)
    store.close_all()


def test_sqlite_chat_history_context_manager(temp_db):
    """Test using SQLiteChatHistoryStore as a context manager automatically closes connections."""
    with SQLiteChatHistoryStore() as store:
        store["cm_sess"] = [{"role": "user", "content": "context managed"}]
        assert "cm_sess" in store
        assert len(store["cm_sess"]) == 1

    # After exit, the connection in this thread should be closed
    assert getattr(store._local, "conn", None) is None


def test_sqlite_chat_history_discards_connection_opened_across_close_all(temp_db, monkeypatch):
    """Connections opened concurrently across close_all() must not survive under the new epoch."""
    import sqlite3

    import utils.chat_history as ch_mod

    store = SQLiteChatHistoryStore()
    real_connect = sqlite3.connect
    opened_conns = []
    injected = {"done": False}

    def _connect_with_close_all(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened_conns.append(conn)
        if not injected["done"]:
            injected["done"] = True
            store.close_all()
        return conn

    monkeypatch.setattr(ch_mod.sqlite3, "connect", _connect_with_close_all)
    final_conn = store._get_connection()
    assert len(opened_conns) == 2
    # The first connection opened before close_all completed must have been closed cleanly.
    with pytest.raises(sqlite3.ProgrammingError):
        opened_conns[0].execute("SELECT 1")
    assert final_conn is opened_conns[1]
    assert final_conn.execute("SELECT 1").fetchone()[0] == 1
    store.close_all()


def test_sqlite_chat_history_reset_for_testing(temp_db):
    """Test _reset_for_testing properly closes all live instances and clears tracking."""
    store1 = SQLiteChatHistoryStore()
    store2 = SQLiteChatHistoryStore()
    store1["sess_1"] = [{"role": "user", "content": "1"}]
    store2["sess_2"] = [{"role": "user", "content": "2"}]

    assert getattr(store1._local, "conn", None) is not None
    assert getattr(store2._local, "conn", None) is not None

    SQLiteChatHistoryStore._reset_for_testing()

    assert getattr(store1._local, "conn", None) is None
    assert getattr(store2._local, "conn", None) is None


def test_close_all_defers_closing_active_transaction_connection(temp_db):
    """close_all() must not close a connection while another thread is inside a transaction."""
    import sqlite3
    import threading
    import time

    store = SQLiteChatHistoryStore()
    entered_tx = threading.Event()
    allow_exit = threading.Event()
    worker_conn_holder: list[sqlite3.Connection] = []
    worker_errors: list[BaseException] = []
    closer_errors: list[BaseException] = []

    def _worker() -> None:
        try:
            def _tx(conn, cursor):
                worker_conn_holder.append(conn)
                entered_tx.set()
                assert allow_exit.wait(timeout=5.0)
                # Connection must still be alive and usable after close_all() requested retirement.
                assert cursor.execute("SELECT 1").fetchone()[0] == 1
                return True

            assert store._execute_in_transaction(_tx) is True
        except BaseException as exc:
            worker_errors.append(exc)

    def _closer() -> None:
        try:
            store.close_all(wait_timeout=5.0)
        except BaseException as exc:
            closer_errors.append(exc)

    worker = threading.Thread(target=_worker)
    worker.start()
    try:
        assert entered_tx.wait(timeout=5.0)
        worker_conn = worker_conn_holder[0]

        closer = threading.Thread(target=_closer)
        closer.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with store._conns_lock:
                state = store._conn_states.get(worker_conn)
                if state is not None and state.close_requested:
                    break
            time.sleep(0.005)
        else:
            raise AssertionError("close_all() did not mark active connection for deferred close")

        # close_all() must still be waiting and must not have closed the connection yet.
        assert closer.is_alive()
        assert worker_conn not in store._active_conns

        allow_exit.set()
        worker.join(timeout=5.0)
        closer.join(timeout=5.0)
        assert not worker.is_alive()
        assert not closer.is_alive()
    finally:
        allow_exit.set()
        worker.join(timeout=1.0)

    assert worker_errors == []
    assert closer_errors == []
    assert store._active_conns == set()
    assert store._conn_states == {}
    with pytest.raises(sqlite3.ProgrammingError):
        worker_conn_holder[0].execute("SELECT 1")


def test_concurrent_queries_and_close_all_never_crash_or_leak(temp_db):
    """Repeated concurrent reads/writes and close_all() must remain thread-safe."""
    import threading

    store = SQLiteChatHistoryStore()
    store["seed"] = [{"role": "user", "content": "hello"}]
    stop = threading.Event()
    errors: list[BaseException] = []

    def _writer() -> None:
        try:
            for idx in range(30):
                if stop.is_set():
                    break
                store.append_message_if_not_duplicate(
                    "seed",
                    {"role": "assistant", "content": f"reply-{idx}"},
                )
        except BaseException as exc:
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(30):
                if stop.is_set():
                    break
                msgs = store.get("seed")
                assert msgs is not None and len(msgs) >= 1
        except BaseException as exc:
            errors.append(exc)

    t_w = threading.Thread(target=_writer)
    t_r = threading.Thread(target=_reader)
    t_w.start()
    t_r.start()
    try:
        for _ in range(30):
            store.close_all(wait_timeout=1.0)
        t_w.join(timeout=10.0)
        t_r.join(timeout=10.0)
        assert not t_w.is_alive()
        assert not t_r.is_alive()
    finally:
        stop.set()
        t_w.join(timeout=1.0)
        t_r.join(timeout=1.0)
        store.close_all(wait_timeout=1.0)

    assert errors == []
    assert store._active_conns == set()
    assert store._conn_states == {}
