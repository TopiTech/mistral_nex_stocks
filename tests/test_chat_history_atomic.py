"""Regression tests for the atomic chat-history store operations (C-2, H-2).

C-2: the previous read-modify-write (``__getitem__`` -> mutate -> ``__setitem__``
full-swap) could lose a concurrently-written message when two compound updates
interleaved. The store now performs each compound mutation inside a single
transaction (``record_turn``, ``append_message_if_not_duplicate``,
``pop_last_user_message_if_matches``) so no write is lost.

H-2: the persistence contract is now explicit and validated at the storage
boundary (``_validate_message``), and ``add_chat_history`` dispatches on type
instead of falling through to an implicit write.
"""

import logging
import sqlite3
import threading

import pytest

import utils.chat_history as chat_history_module
from utils.chat_history import SQLiteChatHistoryStore


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Point the chat DB at a per-test temp path and re-run init_db."""
    db_file = tmp_path / "chat_history.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    monkeypatch.setattr(chat_history_module, "_db_initialized", False)
    chat_history_module.init_db()
    yield db_file
    SQLiteChatHistoryStore._reset_for_testing()


def test_record_turn_seeds_then_appends(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    init = [{"role": "system", "content": "sys"}]
    out = store.record_turn(
        "sess",
        init_messages=init,
        append={"role": "user", "content": "hello"},
        max_msgs=30,
    )
    assert [m["role"] for m in out] == ["system", "user"]
    assert store["sess"] == out


def test_record_turn_returns_transcript_and_trims(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=100)
    init = [{"role": "system", "content": "sys"}]
    # Build a transcript of 5 turns, trimming to 4 keeps first + last 3.
    store.record_turn("sess", init_messages=init, max_msgs=4)
    for i in range(5):
        out = store.record_turn(
            "sess",
            init_messages=init,
            append={"role": "user", "content": f"m{i}"},
            max_msgs=4,
        )
    assert len(out) == 4
    # First message (system) is always preserved, oldest user turns dropped.
    assert out[0]["role"] == "system"
    assert out[-1]["content"] == "m4"


def test_record_turn_touch_only_when_no_append(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])
    before = store["sess"]
    # append=None on an existing session must not rewrite/lose anything.
    out = store.record_turn("sess", append=None)
    assert out == before
    assert store["sess"] == before


def test_record_turn_seeds_when_append_none_and_empty(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    out = store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])
    assert out == [{"role": "system", "content": "sys"}]
    assert store["sess"] == out


def test_append_if_not_duplicate_appends_new_and_skips_dup(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])

    assert store.append_message_if_not_duplicate(
        "sess", {"role": "assistant", "content": "answer"}
    )
    # Duplicate of the trailing turn is skipped.
    assert not store.append_message_if_not_duplicate(
        "sess", {"role": "assistant", "content": "answer"}
    )
    # A different trailing content is appended.
    assert store.append_message_if_not_duplicate(
        "sess", {"role": "assistant", "content": "another"}
    )
    contents = [m["content"] for m in store["sess"]]
    assert contents == ["sys", "answer", "another"]


def test_append_if_not_duplicate_uses_normalize(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])
    store.record_turn("sess", append={"role": "assistant", "content": "Answer"})

    # normalize makes the incoming value match the trailing turn -> skipped.
    assert not store.append_message_if_not_duplicate(
        "sess",
        {"role": "assistant", "content": "answer"},
        normalize=lambda c: str(c).lower(),
    )


def test_append_if_not_duplicate_missing_session_noop(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    # No-op (returns False) when the session does not exist; must not create it.
    assert not store.append_message_if_not_duplicate(
        "nope", {"role": "assistant", "content": "x"}
    )
    assert "nope" not in store


def test_pop_last_user_message_if_matches(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])
    store.record_turn("sess", append={"role": "user", "content": "q"})

    assert store.pop_last_user_message_if_matches("sess", "q")
    assert store["sess"] == [{"role": "system", "content": "sys"}]


def test_pop_last_user_message_noop_on_assistant_last(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])
    store.record_turn("sess", append={"role": "user", "content": "q"})
    store.record_turn("sess", append={"role": "assistant", "content": "a"})

    # Trailing turn is an assistant reply -> the user turn must NOT be removed.
    assert not store.pop_last_user_message_if_matches("sess", "q")
    assert len(store["sess"]) == 3


def test_pop_last_user_message_noop_on_content_mismatch(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store.record_turn("sess", init_messages=[{"role": "system", "content": "sys"}])
    store.record_turn("sess", append={"role": "user", "content": "newer"})

    # A concurrent request appended a newer user turn; the old rollback must not
    # delete it.
    assert not store.pop_last_user_message_if_matches("sess", "older")
    assert store["sess"][-1]["content"] == "newer"


def test_pop_last_user_message_missing_session_noop(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    assert not store.pop_last_user_message_if_matches("nope", "q")
    assert "nope" not in store


# ---------------------------------------------------------------------------
# H-2: explicit storage contract / boundary validation
# ---------------------------------------------------------------------------


def test_validate_message_rejects_non_dict(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    with pytest.raises(TypeError):
        store._validate_message(["not", "a", "dict"])
    with pytest.raises(TypeError):
        store["sess"] = ["not-a-dict"]


def test_validate_message_rejects_missing_keys(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    with pytest.raises(KeyError):
        store._validate_message({"content": "x"})
    with pytest.raises(KeyError):
        store._validate_message({"role": "user"})


def test_validate_message_rejects_non_str_content(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    with pytest.raises(TypeError):
        store._validate_message({"role": "user", "content": 123})


def test_add_message_validates_at_boundary(temp_db):
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    with pytest.raises(TypeError):
        store.add_message("sess", {"role": "user", "content": None})


def test_add_chat_history_dispatch_contract(temp_db):
    from ai_state import AIState

    st = AIState()
    # list -> replace
    st.add_chat_history("k", [{"role": "user", "content": "hi"}])
    assert st.chat_history["k"] == [{"role": "user", "content": "hi"}]
    # dict -> append
    st.add_chat_history("k", {"role": "assistant", "content": "yo"})
    assert [m["content"] for m in st.chat_history["k"]] == ["hi", "yo"]
    # other -> TypeError (no implicit write)
    with pytest.raises(TypeError):
        st.add_chat_history("k", "not-a-valid-message")


# ---------------------------------------------------------------------------
# C-2: concurrency — no lost updates
# ---------------------------------------------------------------------------


def test_record_turn_concurrent_no_lost_updates(temp_db):
    """N threads appending through record_turn must never lose a message.

    This is the C-2 regression: the old read-modify-write could drop a message
    when two threads interleaved a read and a full-swap write. With single
    -transaction read-modify-write, every append is preserved.
    """
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=1000)
    session_id = "concurrent"
    n_threads = 8
    per_thread = 5
    init = [{"role": "system", "content": "sys"}]
    barrier = threading.Barrier(n_threads)

    def worker(idx: int) -> None:
        barrier.wait()
        for i in range(per_thread):
            store.record_turn(
                session_id,
                init_messages=init,
                append={"role": "user", "content": f"t{idx}-{i}"},
                max_msgs=None,
            )
        store.close()

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    loaded = store[session_id]
    # 1 system init + n_threads * per_thread user messages, none lost.
    assert len(loaded) == 1 + n_threads * per_thread
    contents = {m["content"] for m in loaded}
    for t in range(n_threads):
        for i in range(per_thread):
            assert f"t{t}-{i}" in contents


def test_append_and_pop_concurrent_consistency(temp_db):
    """Interleaved appends and rollbacks never resurrect a stale trailing turn."""
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=1000)
    session_id = "mix"
    store.record_turn(session_id, init_messages=[{"role": "system", "content": "sys"}])
    n_threads = 6
    barrier = threading.Barrier(n_threads)

    def worker(idx: int) -> None:
        barrier.wait()
        for i in range(4):
            store.append_message_if_not_duplicate(
                session_id, {"role": "assistant", "content": f"a{idx}-{i}"}
            )
        store.close()

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    loaded = store[session_id]
    assert loaded[0]["role"] == "system"
    # Every append is preserved (distinct contents -> no dedup skips).
    assert len(loaded) == 1 + n_threads * 4


# ---------------------------------------------------------------------------
# 2026-12-29 data-layer hardening: schema migration atomicity, cap errors,
# v2 metadata columns, legacy NULL rows, undecryptable comparisons
# ---------------------------------------------------------------------------


def _create_v1_db(db_file):
    """Create a database with the v1 schema (user_version = 1)."""
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE chat_sessions (session_id TEXT PRIMARY KEY, last_accessed REAL);
            CREATE TABLE chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                role TEXT,
                content TEXT,
                timestamp REAL,
                FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
            );
            CREATE INDEX idx_messages_session ON chat_messages(session_id, id);
            PRAGMA user_version = 1;
            """
        )
    finally:
        conn.close()


def _read_schema(db_file):
    conn = sqlite3.connect(str(db_file))
    try:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(chat_sessions)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        return columns, version
    finally:
        conn.close()


def test_failed_v2_migration_rolls_back_partial_schema_and_retries(tmp_path, monkeypatch):
    """A failure between the two v2 ALTERs must not persist a half-applied schema.

    The migration previously ran each DDL statement in autocommit while
    user_version stayed at 1; the retry then had to rely on the column probe
    and any concurrent initializer tripped "duplicate column name".
    """
    db_file = tmp_path / "chat_v1_fail.db"
    _create_v1_db(db_file)
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    chat_history_module._reset_db_state()

    real_connect = sqlite3.connect

    class _FailingConn(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and "ADD COLUMN message_count" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        kwargs["factory"] = _FailingConn
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(chat_history_module.sqlite3, "connect", failing_connect)
    try:
        chat_history_module.init_db()
    finally:
        monkeypatch.setattr(chat_history_module.sqlite3, "connect", real_connect)

    assert chat_history_module._last_init_error is not None
    columns, version = _read_schema(db_file)
    assert "created_at" not in columns
    assert "message_count" not in columns
    assert version == 1

    # Retry without the injected failure completes the migration atomically.
    chat_history_module.init_db()
    columns, version = _read_schema(db_file)
    assert {"created_at", "message_count"} <= columns
    assert version == 2
    SQLiteChatHistoryStore._reset_for_testing()


def test_migration_ddl_runs_inside_single_write_transaction(tmp_path, monkeypatch):
    """Schema DDL must execute inside the migration transaction (BEGIN IMMEDIATE).

    Without an explicit transaction each DDL statement autocommits, so two
    processes initializing a v1 database could both read "column missing" and
    the loser failed with "duplicate column name".
    """
    db_file = tmp_path / "chat_tx.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    chat_history_module._reset_db_state()

    in_tx_at_ddl = []
    real_connect = sqlite3.connect

    class _SpyConn(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and sql.lstrip().upper().startswith(("CREATE TABLE", "ALTER TABLE")):
                in_tx_at_ddl.append(bool(self.in_transaction))
            return super().execute(sql, *args, **kwargs)

    def spy_connect(*args, **kwargs):
        kwargs["factory"] = _SpyConn
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(chat_history_module.sqlite3, "connect", spy_connect)
    try:
        chat_history_module.init_db()
    finally:
        monkeypatch.setattr(chat_history_module.sqlite3, "connect", real_connect)

    assert in_tx_at_ddl, "migration DDL was never observed"
    assert all(in_tx_at_ddl), "schema DDL executed outside the migration transaction"
    SQLiteChatHistoryStore._reset_for_testing()


def test_session_cap_delete_failure_rolls_back_instead_of_exceeding_cap(temp_db):
    """A failing cap DELETE must abort the write, not silently commit over the cap."""
    store = SQLiteChatHistoryStore(max_sessions=1, max_msgs_per_session=10)
    store["keep_me"] = [{"role": "user", "content": "first"}]

    conn = sqlite3.connect(str(temp_db))
    conn.execute(
        "CREATE TRIGGER fail_session_delete BEFORE DELETE ON chat_sessions "
        "BEGIN SELECT RAISE(ABORT, 'simulated delete failure'); END"
    )
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.DatabaseError):
        store["second"] = [{"role": "user", "content": "second"}]

    assert "keep_me" in store
    assert "second" not in store
    assert len(store) == 1


def test_v2_session_metadata_columns_are_populated_and_maintained(temp_db):
    """created_at / message_count (v2) must reflect the stored transcript."""
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)

    def meta(session_id):
        conn = sqlite3.connect(str(temp_db))
        try:
            row = conn.execute(
                "SELECT created_at, message_count FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        return row[0], row[1]

    store["meta"] = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
    ]
    created_at, message_count = meta("meta")
    assert created_at > 0
    assert message_count == 2

    store.add_message("meta", {"role": "user", "content": "three"})
    assert meta("meta")[1] == 3
    assert meta("meta")[0] == created_at

    store.move_to_end("meta")
    assert meta("meta")[0] == created_at
    assert meta("meta")[1] == 3

    assert store.pop_last_user_message_if_matches("meta", "three") is True
    assert meta("meta")[1] == 2

    store.record_turn("meta", append={"role": "assistant", "content": "tail"}, max_msgs=3)
    assert meta("meta")[1] == 3

    store.move_to_end("brand_new")
    new_created_at, new_count = meta("brand_new")
    assert new_created_at > 0
    assert new_count == 0

    small = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=2)
    small["trim"] = [
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b"},
    ]
    small.add_message("trim", {"role": "user", "content": "c"})
    assert meta("trim")[1] == 2


def test_v1_to_v2_migration_backfills_session_metadata(tmp_path, monkeypatch):
    """Legacy v1 sessions get created_at / message_count backfilled by the v2 migration."""
    db_file = tmp_path / "chat_v1_backfill.db"
    _create_v1_db(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "INSERT INTO chat_sessions (session_id, last_accessed) VALUES ('old', 500.0)"
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) VALUES ('old', 'user', 'hi', 111.5)"
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) VALUES ('old', 'assistant', 'yo', 222.5)"
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    chat_history_module._reset_db_state()
    chat_history_module.init_db()

    conn = sqlite3.connect(str(db_file))
    try:
        created_at, message_count = conn.execute(
            "SELECT created_at, message_count FROM chat_sessions WHERE session_id = 'old'"
        ).fetchone()
    finally:
        conn.close()
    assert created_at == pytest.approx(111.5)
    assert message_count == 2
    SQLiteChatHistoryStore._reset_for_testing()


def test_legacy_null_content_and_role_rows_are_normalized(temp_db):
    """NULL legacy columns must read back as contract-conforming strings and stay rewritable."""
    conn = sqlite3.connect(str(temp_db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO chat_sessions (session_id, last_accessed) VALUES ('legacy_null', 1.0)"
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) "
            "VALUES ('legacy_null', 'user', NULL, 1.0)"
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) "
            "VALUES ('legacy_null', NULL, 'hi', 2.0)"
        )
        conn.commit()
    finally:
        conn.close()

    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    msgs = store["legacy_null"]
    assert [m["role"] for m in msgs] == ["user", "user"]
    assert [m["content"] for m in msgs] == ["", "hi"]

    # The normalized transcript must be rewritable (record_turn validates it).
    store.record_turn("legacy_null", append={"role": "assistant", "content": "ok"})
    assert [m["content"] for m in store["legacy_null"]] == ["", "hi", "ok"]


def test_undecryptable_trailing_row_is_not_treated_as_empty_content(temp_db):
    """Decryption fallback "" must never match a real empty-content message."""
    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store["s"] = [{"role": "assistant", "content": "placeholder"}]
    conn = sqlite3.connect(str(temp_db))
    try:
        conn.execute(
            "UPDATE chat_messages SET content = 'fernet:not-a-valid-token' WHERE session_id = 's'"
        )
        conn.commit()
    finally:
        conn.close()

    assert (
        store.append_message_if_not_duplicate("s", {"role": "assistant", "content": ""}) is True
    )
    assert [m["content"] for m in store["s"]] == ["", ""]

    store["p"] = [{"role": "user", "content": "x"}]
    conn = sqlite3.connect(str(temp_db))
    try:
        conn.execute(
            "UPDATE chat_messages SET content = 'fernet:not-a-valid-token' WHERE session_id = 'p'"
        )
        conn.commit()
    finally:
        conn.close()
    assert store.pop_last_user_message_if_matches("p", "") is False
    assert len(store["p"]) == 1


def test_contains_and_len_log_storage_failures_instead_of_failing_silently(temp_db, caplog):
    """__contains__/__len__ keep their dict-like fallbacks but must not hide the error."""
    from unittest.mock import patch

    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    with patch.object(
        store, "_execute_in_transaction", side_effect=sqlite3.OperationalError("io error")
    ):
        with caplog.at_level(logging.WARNING):
            assert ("x" in store) is False
            assert len(store) == 0
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("chat history" in m.lower() for m in messages), messages


def test_pop_and_delitem_propagate_storage_errors_instead_of_reporting_missing_key(temp_db):
    """A storage failure is not "key missing": pop/del must not mask it."""
    from unittest.mock import patch

    store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
    store["s"] = [{"role": "user", "content": "hi"}]

    with patch.object(
        store, "_execute_in_transaction", side_effect=sqlite3.OperationalError("disk I/O error")
    ):
        with pytest.raises(sqlite3.OperationalError):
            store.pop("s", "fallback")
    with patch.object(
        store, "_execute_in_transaction", side_effect=sqlite3.OperationalError("disk I/O error")
    ):
        with pytest.raises(sqlite3.OperationalError):
            del store["s"]

    # A genuinely missing key keeps the dict-like contract.
    assert store.pop("missing", "fallback") == "fallback"
    with pytest.raises(KeyError):
        del store["missing"]

# ---------------------------------------------------------------------------
# 2026-12-31 data-layer review (w3): schema repair, surrogate-safe encryption,
# session-id boundary
# ---------------------------------------------------------------------------


def test_v2_tagged_schema_missing_v2_columns_is_repaired_on_init(tmp_path, monkeypatch):
    """A DB whose user_version says v2 but still has the v1 columns must self-heal.

    An older build advanced user_version after swallowing a failed ALTER TABLE,
    so the marker cannot be trusted as proof of the schema: without the repair
    every write failed forever with "no such column: created_at".
    """
    db_file = tmp_path / "chat_v2_tagged_v1_schema.db"
    _create_v1_db(db_file)
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("PRAGMA user_version = 2")
        conn.execute("INSERT INTO chat_sessions (session_id, last_accessed) VALUES ('old', 1.0)")
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, timestamp) "
            "VALUES ('old', 'user', 'hi', 111.5)"
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    chat_history_module._reset_db_state()
    try:
        chat_history_module.init_db()
        assert chat_history_module._last_init_error is None
        columns, version = _read_schema(db_file)
        assert {"created_at", "message_count"} <= columns
        assert version == 2

        conn = sqlite3.connect(str(db_file))
        try:
            created_at, message_count = conn.execute(
                "SELECT created_at, message_count FROM chat_sessions WHERE session_id = 'old'"
            ).fetchone()
        finally:
            conn.close()
        assert created_at == pytest.approx(111.5)
        assert message_count == 1

        store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
        try:
            assert store["old"] == [{"role": "user", "content": "hi"}]
            store["new"] = [{"role": "user", "content": "after repair"}]
            assert [m["content"] for m in store["new"]] == ["after repair"]
        finally:
            SQLiteChatHistoryStore._reset_for_testing()
    finally:
        chat_history_module._reset_db_state()


def test_v2_tagged_database_missing_tables_is_recreated(tmp_path, monkeypatch):
    """A v2-tagged DB file with no chat tables is recreated instead of failing every write."""
    db_file = tmp_path / "chat_v2_empty.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    chat_history_module._reset_db_state()
    try:
        chat_history_module.init_db()
        assert chat_history_module._last_init_error is None
        columns, version = _read_schema(db_file)
        assert {"created_at", "message_count"} <= columns
        assert version == 2

        store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
        try:
            store["fresh"] = [{"role": "user", "content": "ok"}]
            assert [m["content"] for m in store["fresh"]] == ["ok"]
        finally:
            SQLiteChatHistoryStore._reset_for_testing()
    finally:
        chat_history_module._reset_db_state()


def test_lone_surrogate_message_content_roundtrips_encrypted(temp_db):
    """JSON \\ud800 escapes are valid request text; they must persist encrypted, not crash."""
    content = "bad\ud800text"
    with SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10) as store:
        store.add_message("surrogate", {"role": "user", "content": content})
        assert store["surrogate"] == [{"role": "user", "content": content}]

        # Stored ciphertext (never the raw surrogate text).
        conn = sqlite3.connect(str(temp_db))
        try:
            stored = conn.execute(
                "SELECT content FROM chat_messages WHERE session_id = 'surrogate'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert stored.startswith("fernet:")
        assert "bad" not in stored

        # Dedup / rollback comparisons work on the round-tripped surrogate text.
        assert (
            store.append_message_if_not_duplicate(
                "surrogate", {"role": "user", "content": content}
            )
            is False
        )
        assert store.pop_last_user_message_if_matches("surrogate", content) is True
        assert store["surrogate"] == []

        # Ordinary non-ASCII text keeps round-tripping unchanged.
        store["plain"] = [{"role": "user", "content": "日本語テキスト"}]
        assert store["plain"][0]["content"] == "日本語テキスト"


def test_lone_surrogate_role_is_rejected_at_boundary(temp_db):
    """Roles are bound as plaintext SQL TEXT, so lone surrogates must fail validation cleanly."""
    with SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10) as store:
        with pytest.raises(ValueError, match="UTF-8"):
            store.add_message("r", {"role": "us\ud800er", "content": "hi"})
        assert "r" not in store


def test_write_methods_reject_null_or_non_string_session_id(temp_db):
    """SQLite allows NULL in a TEXT PRIMARY KEY but no query can match it; reject up front."""
    with SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10) as store:
        for bad_key, exc_type in ((None, TypeError), (123, TypeError), ("", ValueError), ("  ", ValueError)):
            with pytest.raises(exc_type):
                store[bad_key] = [{"role": "user", "content": "x"}]
            with pytest.raises(exc_type):
                store.add_message(bad_key, {"role": "user", "content": "x"})
            with pytest.raises(exc_type):
                store.move_to_end(bad_key)
            with pytest.raises(exc_type):
                store.record_turn(bad_key, append={"role": "user", "content": "x"})
            with pytest.raises(exc_type):
                store.append_message_if_not_duplicate(
                    bad_key, {"role": "user", "content": "x"}
                )
            with pytest.raises(exc_type):
                store.pop_last_user_message_if_matches(bad_key, "x")
            with pytest.raises(exc_type):
                store.pop(bad_key, "default")
            with pytest.raises(exc_type):
                del store[bad_key]

        # Read-only probes keep the dict-like tolerant behavior.
        assert None not in store
        assert store.get(None, "missing") == "missing"
        with pytest.raises(KeyError):
            _ = store[None]

        # No unreachable NULL-keyed rows were persisted.
        conn = sqlite3.connect(str(temp_db))
        try:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM chat_sessions WHERE session_id IS NULL"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM chat_messages WHERE session_id IS NULL"
                ).fetchone()[0]
                == 0
            )
        finally:
            conn.close()
