import logging
import os
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, ClassVar, Self

import config_store
from utils.threading import restrictive_umask_lock

logger = logging.getLogger("backend")

# Allow the chat history database to live under MNS_DATA_DIR (same config/storage
# isolation used by config_store.py).  When MNS_DATA_DIR is set (e.g. by conftest.py
# during tests), the DB is scoped to that directory so multiple test sessions never
# share the same SQLite file.  Falls back to ``APP_DATA_DIR`` from config_store
# so runtime state stays outside the source tree.
_INITIAL_CHAT_ENV_DIR = (
    os.environ.get("MNS_DATA_DIR") or os.environ.get("MNS_APP_DATA_DIR") or ""
).strip()
_INITIAL_CONFIG_APP_DATA_DIR = Path(config_store.APP_DATA_DIR)
if _INITIAL_CHAT_ENV_DIR:
    DB_PATH = Path(_INITIAL_CHAT_ENV_DIR).expanduser() / "chat_history.db"
else:
    DB_PATH = Path(config_store.APP_DATA_DIR) / "chat_history.db"
_INITIAL_DB_PATH = DB_PATH


def _get_db_path() -> Path:
    """Resolve SQLite DB path dynamically while preserving test monkeypatches."""
    if DB_PATH != _INITIAL_DB_PATH:
        return Path(DB_PATH)
    env_dir = (os.environ.get("MNS_DATA_DIR") or os.environ.get("MNS_APP_DATA_DIR") or "").strip()
    if env_dir != _INITIAL_CHAT_ENV_DIR:
        if env_dir:
            return Path(env_dir).expanduser() / "chat_history.db"
        return Path(config_store.APP_DATA_DIR) / "chat_history.db"
    if Path(config_store.APP_DATA_DIR) != _INITIAL_CONFIG_APP_DATA_DIR:
        return Path(config_store.APP_DATA_DIR) / "chat_history.db"
    return Path(DB_PATH)


# Module-level guard to ensure init_db() runs at most once per resolved path,
# regardless of how many SQLiteChatHistoryStore instances are created.
# The guard is protected by _db_init_lock to make the check-and-set atomic
# across threads.
_db_initialized: bool = False
_initialized_db_path: Path | None = None
_last_init_error: Exception | None = None
_db_init_lock = threading.Lock()

_last_ts_lock = threading.Lock()
_last_ts: float = 0.0


def _get_timestamp() -> float:
    """Return a strictly increasing timestamp for session LRU ordering."""
    global _last_ts
    with _last_ts_lock:
        now = time.time()
        if now <= _last_ts:
            now = _last_ts + 0.000001
        _last_ts = now
        return now


# ---------------------------------------------------------------------------
# Message content encryption (M-3)
# Chat messages are encrypted at rest with Fernet using the same master key
# that protects user_stocks.json. Legacy rows written before this change are
# stored without the ``fernet:`` prefix and remain readable (read compatibility).
# ---------------------------------------------------------------------------
_FERNET_PREFIX = "fernet:"
_fernet_instance: Any = None
_fernet_master_key: str | None = None
_fernet_lock = threading.Lock()


def _get_fernet():
    """Return a Fernet instance synchronized with the active master key."""
    global _fernet_instance, _fernet_master_key
    from cryptography.fernet import Fernet

    from config_store import get_or_create_master_key

    current_key = get_or_create_master_key()
    with _fernet_lock:
        if _fernet_instance is None or _fernet_master_key != current_key:
            _fernet_instance = Fernet(current_key.encode("ascii"))
            _fernet_master_key = current_key
        return _fernet_instance


def _get_fernet_safe() -> Any:
    """Return the current Fernet, or ``None`` when it cannot be resolved.

    Batch reads/writes resolve the master key once instead of once per
    message: ``_get_fernet()`` calls ``get_or_create_master_key()``, which
    performs a blocking keyring/DPAPI read on every invocation. Returning
    ``None`` keeps the previous per-row behavior as the fallback, so a
    transient key-resolution failure still fails closed on encryption and
    yields empty content on decryption instead of aborting the whole batch.
    """
    try:
        return _get_fernet()
    except Exception:
        return None


def _encrypt_content(content: str, fernet: Any = None) -> str:
    """Encrypt a chat message body for storage.

    FAIL-CLOSED: if encryption is impossible (e.g. secure storage / master key
    unavailable), raise RuntimeError so callers do not persist plaintext chat.
    Legacy plaintext rows remain readable on load for backward compatibility.

    ``fernet`` lets a batch operation reuse one resolved instance for every
    message instead of re-reading the master key from the OS secret store.
    """
    if not content:
        return content
    try:
        instance = fernet if fernet is not None else _get_fernet()
        # surrogatepass keeps the encode total for text that Python's JSON
        # decoder can legitimately produce (\ud800 escapes): strict UTF-8
        # raised UnicodeEncodeError and turned a valid chat message into an
        # encryption failure. Normal text encodes identically to before.
        token = instance.encrypt(content.encode("utf-8", errors="surrogatepass"))
        return _FERNET_PREFIX + token.decode("ascii")
    except Exception as exc:
        logger.error("Chat history encryption failed (fail-closed): %s", exc)
        raise RuntimeError(f"Chat history encryption failed: {exc}") from exc


def _decrypt_content(content: str, fernet: Any = None) -> str:
    """Decrypt a chat message body read from storage.

    Values without the ``fernet:`` prefix are legacy plaintext rows and are
    returned unchanged. Decryption failures (e.g. master key rotated) return
    an empty string and log a warning rather than surfacing ciphertext.

    ``fernet`` lets a batch read reuse one resolved instance (and one
    keyring/DPAPI read) for every row instead of one per message.
    """
    if not content or not content.startswith(_FERNET_PREFIX):
        return content
    try:
        raw = content[len(_FERNET_PREFIX) :].encode("ascii")
        instance = fernet if fernet is not None else _get_fernet()
        # Mirror _encrypt_content: a lone surrogate round-trips through
        # surrogatepass instead of failing the whole transcript read.
        return instance.decrypt(raw).decode("utf-8", errors="surrogatepass")
    except Exception as exc:
        logger.warning("Chat history decryption failed (key rotated?): %s", exc)
        return ""


def _decrypted_equals(
    stored: Any,
    expected: Any,
    fernet: Any = None,
    normalize: Callable[[Any], Any] | None = None,
) -> bool:
    """Compare stored content with *expected* without trusting the decryption fallback.

    _decrypt_content surfaces an undecryptable ciphertext as an empty string
    for display. A dedup / rollback comparison must not read that fallback as
    a real empty message: an incoming empty string would otherwise be
    mistaken for a duplicate of (or a match against) a row whose plaintext is
    unknown. *normalize* is applied to the decrypted stored value, mirroring
    the dedup contract.
    """
    decrypted = _decrypt_content(stored, fernet)
    if decrypted == "" and isinstance(stored, str) and stored.startswith(_FERNET_PREFIX):
        return False
    if normalize is not None:
        try:
            decrypted = normalize(decrypted)
        except Exception as exc:
            logger.debug("Chat history normalize callback failed: %s", exc)
            return False
    return bool(decrypted == expected)


def _reset_db_state() -> None:
    """Reset the module-level DB initialization state for testing.

    TESTING ONLY: This clears the singleton guard so that the next call
    to init_db() re-initializes the database schema. Callers should also
    call SQLiteChatHistoryStore._reset_for_testing() to reset instance-level
    state.
    """
    global _db_initialized, _initialized_db_path, _last_init_error, _fernet_instance, _fernet_master_key
    with _db_init_lock:
        _db_initialized = False
        _initialized_db_path = None
        _last_init_error = None
    with _fernet_lock:
        _fernet_instance = None
        _fernet_master_key = None


_SCHEMA_VERSION = 2


def _get_user_version(conn: sqlite3.Connection) -> int:
    """Read the current schema version from PRAGMA user_version."""
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    except Exception:
        return 0


def _run_migration(conn: sqlite3.Connection) -> None:
    """Run schema migrations incrementally and verify the v2 schema exists.

    ``PRAGMA user_version`` is only a marker, not proof that the tables match
    it: a database whose version was advanced by an older build after a failed
    ``ALTER TABLE`` (or a hand-edited/restored file) can report v2 while
    ``chat_sessions`` still has the v1 columns, which makes every write fail
    with "no such column: created_at". The migration therefore checks the real
    schema on every run and repairs missing v2 columns/tables in the same
    transaction, so the version marker can never outrun the schema again.
    """
    current_version = _get_user_version(conn)
    version_needs_write = False
    existing_tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if (
        current_version < 1
        or "chat_sessions" not in existing_tables
        or "chat_messages" not in existing_tables
    ):
        # v1: initial schema
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_sessions (
                session_id TEXT PRIMARY KEY,
                last_accessed REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                role TEXT,
                content TEXT,
                timestamp REAL,
                FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
            )
            """
        )
        if current_version < 1:
            version_needs_write = True
        current_version = max(current_version, 1)
    # The session lookup index is part of the schema contract. Recreate it on
    # every init (idempotent) so a database whose index was dropped/lost or
    # partially initialized cannot silently turn every transcript read into a
    # full table scan just because the tables themselves already exist.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_session ON chat_messages(session_id, id)"
    )
    # v2: add metadata columns for better observability. Check PRAGMA
    # table_info instead of swallowing every OperationalError: a transient
    # "database is locked"/"disk full" must not advance user_version and
    # leave the schema permanently half-migrated.
    existing_columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(chat_sessions)").fetchall()
    }
    added_v2_column = False
    if "created_at" not in existing_columns:
        conn.execute("ALTER TABLE chat_sessions ADD COLUMN created_at REAL DEFAULT 0")
        added_v2_column = True
    if "message_count" not in existing_columns:
        conn.execute("ALTER TABLE chat_sessions ADD COLUMN message_count INTEGER DEFAULT 0")
        added_v2_column = True
    if current_version < 2 or added_v2_column:
        # Backfill the metadata for v1 rows: the ALTER defaults would otherwise
        # leave every pre-existing session reporting 0 messages / created_at 0
        # forever, since nothing else rewrites those rows. Also runs when a
        # v2-tagged database had to be repaired because its columns were missing.
        conn.execute(
            """
            UPDATE chat_sessions
            SET message_count = (
                SELECT COUNT(*) FROM chat_messages m
                WHERE m.session_id = chat_sessions.session_id
            )
            WHERE message_count IS NULL OR message_count = 0
            """
        )
        conn.execute(
            """
            UPDATE chat_sessions
            SET created_at = COALESCE(
                (
                    SELECT MIN(m.timestamp) FROM chat_messages m
                    WHERE m.session_id = chat_sessions.session_id
                ),
                0
            )
            WHERE created_at IS NULL OR created_at <= 0
            """
        )
        if current_version < 2:
            version_needs_write = True
        current_version = max(current_version, 2)
    if version_needs_write:
        conn.execute("PRAGMA user_version = " + str(int(_SCHEMA_VERSION)))
    conn.commit()


def init_db() -> None:
    """Initialize SQLite database for chat history with WAL mode and isolation.

    Thread-safe: uses ``_db_init_lock`` to ensure only one thread performs
    the actual initialization. Subsequent calls (including concurrent ones)
    are no-ops. Runs schema migrations based on PRAGMA user_version.
    """
    global _db_initialized, _initialized_db_path, _last_init_error
    db_path = _get_db_path()
    if _db_initialized and _initialized_db_path == db_path:
        return
    with _db_init_lock:
        db_path = _get_db_path()
        if _db_initialized and _initialized_db_path == db_path:
            return
        _last_init_error = None
        try:
            import os as _os

            db_path.parent.mkdir(parents=True, exist_ok=True)
            if _os.name != "nt":
                try:
                    _os.chmod(db_path.parent, 0o700)
                except OSError:
                    pass
            conn: sqlite3.Connection | None = None
            # isolation_level=None: the migration manages its own explicit
            # transaction (see BEGIN IMMEDIATE below).
            if _os.name != "nt":
                with restrictive_umask_lock():
                    old_umask = _os.umask(0o077)
                    try:
                        conn = sqlite3.connect(
                            str(db_path), timeout=30.0, isolation_level=None
                        )
                    finally:
                        _os.umask(old_umask)
            else:
                conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
            if conn is None:
                raise RuntimeError("Failed to open SQLite connection")
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA wal_autocheckpoint=100;")
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.execute("PRAGMA busy_timeout = 30000;")
                # Run the schema probe, every DDL statement and the
                # user_version bump inside ONE write transaction. BEGIN
                # IMMEDIATE takes the write lock before the column probe, so
                # two processes initializing a legacy database can no longer
                # both observe a missing column and race ALTER TABLE (the
                # loser used to fail with "duplicate column name", failing
                # init); and a failure mid-migration rolls the partial schema
                # back instead of leaving it autocommitted at user_version 1.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _run_migration(conn)
                    if conn.in_transaction:
                        conn.commit()
                except Exception:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except sqlite3.Error as rollback_exc:
                        logger.debug("Chat history migration rollback failed: %s", rollback_exc)
                    raise
            finally:
                conn.close()
            if _os.name != "nt":
                try:
                    _os.chmod(db_path, 0o600)
                except OSError:
                    pass
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(str(db_path) + suffix)
                    if sidecar.exists():
                        try:
                            _os.chmod(sidecar, 0o600)
                        except OSError:
                            pass
            _db_initialized = True
            _initialized_db_path = db_path
            _last_init_error = None
        except Exception as e:
            _db_initialized = False
            _initialized_db_path = None
            _last_init_error = e
            logger.error("Failed to initialize SQLite chat history database: %s", e)


# NOTE: init_db() is intentionally NOT called at module import time.
# The database is initialized lazily when the first SQLiteChatHistoryStore
# instance is created. This avoids side effects at import time.


class _ConnState:
    """Track active transaction leases and pending close state for one connection."""

    __slots__ = ("close_requested", "closed", "closing", "conn", "in_use", "owner_tid")

    def __init__(self, conn: sqlite3.Connection, owner_tid: int) -> None:
        self.conn = conn
        self.owner_tid = owner_tid
        self.in_use = 0
        self.close_requested = False
        self.closing = False
        self.closed = False


def _retire_conn(
    conn: sqlite3.Connection,
    active_conns: set[sqlite3.Connection],
    conns_lock: threading.Lock,
    conn_states: dict[sqlite3.Connection, _ConnState] | None = None,
    conns_cond: threading.Condition | None = None,
) -> bool:
    """Retire *conn* and close it only when no transaction lease is active.

    CPython's ``sqlite3`` extension releases the GIL during ``sqlite3_step`` /
    ``sqlite3_prepare_v2``; closing a ``check_same_thread=False`` connection from
    another thread concurrently causes a C-level use-after-free / access violation.
    When *conn* currently has ``in_use > 0``, mark ``close_requested = True`` so
    the owning thread closes it once its transaction finishes.
    """
    should_close = False
    lock_ctx: Any = conns_cond if conns_cond is not None else conns_lock
    with lock_ctx:
        active_conns.discard(conn)
        if conn_states is not None:
            state = conn_states.get(conn)
            if state is None or state.closed:
                return False
            state.close_requested = True
            if state.in_use > 0 or state.closing:
                return False
            state.closed = True
            conn_states.pop(conn, None)
            if conns_cond is not None:
                conns_cond.notify_all()
            should_close = True
        else:
            should_close = True
    if should_close:
        try:
            conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.debug("Error closing chat history connection: %s", exc)
    return should_close


class _ThreadConnectionGuard:
    """Close a thread-local SQLite connection when its owning thread exits.

    ``sqlite3.Connection`` is not weak-referenceable, so the store's strong
    ``_active_conns`` set used to keep a connection alive forever when a
    worker thread exited without calling ``close()``. A guard stored only in
    that thread's ``threading.local`` dict is released when the thread dies,
    which closes the connection and removes it from the active set.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        active_conns: set[sqlite3.Connection],
        conns_lock: threading.Lock,
        conn_states: dict[sqlite3.Connection, _ConnState] | None = None,
        conns_cond: threading.Condition | None = None,
    ) -> None:
        self.conn: sqlite3.Connection | None = conn
        self.active_conns = active_conns
        self.conns_lock = conns_lock
        self.conn_states = conn_states
        self.conns_cond = conns_cond

    def close(self) -> None:
        conn = self.conn
        if conn is None:
            return
        self.conn = None
        try:
            _retire_conn(
                conn,
                self.active_conns,
                self.conns_lock,
                self.conn_states,
                self.conns_cond,
            )
        except Exception:
            pass

    def __del__(self) -> None:
        self.close()


class _ChatThreadLocal(threading.local):
    """Typed thread-local storage for per-thread SQLite connections."""

    conn: sqlite3.Connection | None = None
    guard: _ThreadConnectionGuard | None = None
    conn_epoch: int | None = None
    db_path: Path | None = None


class SQLiteChatHistoryStore:
    """SQLite-backed persistent chat store with dict-like compatibility.

    Uses a dedicated connection per thread (via threading.local) to avoid
    query-level connection contention. Each thread gets its own connection.
    Connections are initialized with check_same_thread=False so that close_all()
    can cleanly finalize connections created on terminated worker threads.

    Thread-local connections are automatically closed when the store instance
    is garbage-collected via ``weakref.finalize``, preventing connection leaks
    even if ``close()`` is never explicitly called.
    """

    _instances: ClassVar[weakref.WeakSet[Any]] = weakref.WeakSet()

    def __init__(
        self,
        max_sessions: int = 50,
        max_msgs_per_session: int = 30,
        *,
        lazy_init: bool = False,
    ) -> None:
        self.max_sessions = max_sessions
        self.max_msgs_per_session = max_msgs_per_session
        self._local = _ChatThreadLocal()
        self._active_conns: set[sqlite3.Connection] = set()
        self._conns_lock = threading.Lock()
        self._conns_cond = threading.Condition(self._conns_lock)
        self._conn_states: dict[sqlite3.Connection, _ConnState] = {}
        self._conn_epoch: int = 0
        # Defer DB creation/migrations until first connection when lazy_init=True
        # (used by module-level AppState so importing app_state has no disk I/O).
        if not lazy_init:
            init_db()
        SQLiteChatHistoryStore._instances.add(self)
        # Ensure the thread-local connection (created lazily per thread) is
        # closed when this store is garbage-collected, so SQLite handles are
        # not leaked until process exit (which would emit ResourceWarning).
        self._finalizer: Any = None
        try:
            self._finalizer = weakref.finalize(
                self,
                SQLiteChatHistoryStore._close_local_conn,
                self._local,
                self._active_conns,
                self._conns_lock,
                self._conn_states,
                self._conns_cond,
            )
        except Exception:
            self._finalizer = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close_all()

    def __del__(self) -> None:
        try:
            self.close_all(wait_timeout=0.0)
        except Exception:
            pass

    @staticmethod
    def _close_local_conn(
        local,
        active_conns=None,
        conns_lock=None,
        conn_states=None,
        conns_cond=None,
    ) -> None:
        guard = getattr(local, "guard", None)
        if guard is not None:
            guard.close()
            local.guard = None
        conn = getattr(local, "conn", None)
        if conn is not None:
            if active_conns is not None and conns_lock is not None:
                _retire_conn(conn, active_conns, conns_lock, conn_states, conns_cond)
            else:
                try:
                    conn.close()
                except (sqlite3.Error, OSError):
                    pass
            local.conn = None
            local.db_path = None
        if active_conns is not None and conns_lock is not None:
            to_close: list[sqlite3.Connection] = []
            try:
                with conns_lock:
                    if conn_states is not None:
                        for c, state in list(conn_states.items()):
                            state.close_requested = True
                            active_conns.discard(c)
                            if state.in_use == 0 and not state.closed and not state.closing:
                                state.closed = True
                                conn_states.pop(c, None)
                                to_close.append(c)
                    for c in list(active_conns):
                        active_conns.discard(c)
                        if conn_states is None or c not in conn_states:
                            to_close.append(c)
                    if conns_cond is not None and to_close:
                        conns_cond.notify_all()
                for c in to_close:
                    try:
                        c.close()
                    except (sqlite3.Error, OSError):
                        pass
            except Exception:  # nosec B110
                pass

    # ------------------------------------------------------------------
    # Connection-per-thread management
    # ------------------------------------------------------------------

    def _detach_local_refs(self, expected_conn: sqlite3.Connection | None = None) -> None:
        """Clear thread-local connection refs without closing an externally retired handle."""
        cur = getattr(self._local, "conn", None)
        if expected_conn is not None and cur is not expected_conn:
            return
        stale_guard = getattr(self._local, "guard", None)
        if stale_guard is not None:
            stale_guard.conn = None
        self._local.conn = None
        self._local.guard = None
        self._local.conn_epoch = None
        self._local.db_path = None

    def _get_connection(self) -> sqlite3.Connection:
        """Return a connection for the current thread (lazy-created per thread).

        The connection is cached on ``self._local`` so each thread creates
        at most one connection over its lifetime. check_same_thread=False allows
        close_all() to close the connection from another thread upon worker exit.
        """
        for attempt in range(3):
            with self._conns_lock:
                current_epoch = self._conn_epoch
            db_path = _get_db_path()
            conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
            local_epoch = getattr(self._local, "conn_epoch", None)
            local_db_path = getattr(self._local, "db_path", None)
            if conn is not None:
                if local_epoch == current_epoch and local_db_path == db_path:
                    return conn
                if local_db_path != db_path:
                    # DB path changed (e.g. test monkeypatch or env swap); close old handle
                    # cleanly instead of querying the previous database file.
                    self.close()
                else:
                    # Close-all ran on another thread and closed this connection; detach
                    # the stale thread-local reference before creating a replacement.
                    self._detach_local_refs()
            # A transient failure during the one-shot init (locked DB, WAL
            # recovery, disk error) used to leave the process without a schema
            # until restart. Retry lazily before opening the first connection.
            if not _db_initialized or _initialized_db_path != db_path:
                init_db()
                db_path = _get_db_path()
                if _last_init_error is not None and (
                    not _db_initialized or _initialized_db_path != db_path
                ):
                    raise RuntimeError(
                        f"Chat history database initialization failed: {_last_init_error}"
                    ) from _last_init_error
            # isolation_level=None gives us manual transaction control so
            # _execute_in_transaction can span BOTH the read and the write of a
            # read-modify-write in one transaction (C-2). Python's legacy implicit
            # transactions do not cover the leading SELECT, which is what allowed a
            # concurrent writer to slip between read and write-back (lost update).
            conn = sqlite3.connect(
                str(db_path),
                timeout=30.0,
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA wal_autocheckpoint=100;")
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.execute("PRAGMA busy_timeout = 5000;")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            stale_conn: sqlite3.Connection | None = None
            created_epoch = current_epoch
            owner_tid = threading.get_ident()
            with self._conns_lock:
                # Discard connections opened concurrently across a close_all()
                # barrier so they cannot leak or masquerade under the new epoch.
                if self._conn_epoch != current_epoch and attempt < 2:
                    stale_conn = conn
                else:
                    self._active_conns.add(conn)
                    self._conn_states[conn] = _ConnState(conn, owner_tid)
                    created_epoch = self._conn_epoch
            if stale_conn is not None:
                try:
                    stale_conn.close()
                except (sqlite3.Error, OSError):
                    pass
                continue
            self._local.conn = conn
            self._local.guard = _ThreadConnectionGuard(
                conn,
                self._active_conns,
                self._conns_lock,
                self._conn_states,
                self._conns_cond,
            )
            self._local.conn_epoch = created_epoch
            self._local.db_path = db_path
            return conn
        raise RuntimeError("Failed to open SQLite chat history connection across close_all barriers")

    # Alias for backward compatibility and internal consistency
    _get_conn = _get_connection

    @classmethod
    def _reset_for_testing(cls) -> None:
        """Reset module-level state for test isolation.

        TESTING ONLY: This clears the singleton DB initialization guard and
        closes all living instances across the process so that subsequent tests
        get a clean state without connection leaks.
        """
        for inst in list(cls._instances):
            try:
                inst.close_all()
            except Exception:
                pass
        cls._instances.clear()
        global _fernet_instance, _fernet_master_key
        with _fernet_lock:
            _fernet_instance = None
            _fernet_master_key = None
        _reset_db_state()

    def close(self) -> None:
        """Explicitly close the connection for the current thread.

        Call this when a worker thread finishes (e.g. in a finally block)
        to avoid leaking SQLite connections over the process lifetime.
        """
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        guard = getattr(self._local, "guard", None)
        self._local.conn = None
        self._local.guard = None
        self._local.conn_epoch = None
        self._local.db_path = None
        if guard is not None:
            guard.close()
        elif conn is not None:
            _retire_conn(
                conn,
                self._active_conns,
                self._conns_lock,
                self._conn_states,
                self._conns_cond,
            )

    def close_all(self, *, wait_timeout: float = 2.0) -> None:
        """Close all active SQLite connections across all threads.

        Connections idle between transactions are closed immediately. Connections
        actively running a transaction on another thread are marked for deferred
        close (to prevent C-level access violations in ``sqlite3``) and waited
        on up to *wait_timeout* seconds until their owning thread finishes and
        closes them.
        """
        self.close()
        to_close: list[sqlite3.Connection] = []
        caller_tid = threading.get_ident()
        with self._conns_cond:
            self._conn_epoch += 1
            for conn, state in list(self._conn_states.items()):
                state.close_requested = True
                self._active_conns.discard(conn)
                if state.in_use == 0 and not state.closed and not state.closing:
                    state.closed = True
                    self._conn_states.pop(conn, None)
                    to_close.append(conn)
            for conn in list(self._active_conns):
                self._active_conns.discard(conn)
                if conn not in self._conn_states:
                    to_close.append(conn)
        for conn in to_close:
            try:
                conn.close()
            except (sqlite3.Error, OSError) as exc:
                logger.debug("Error closing tracked chat history connection: %s", exc)
        if wait_timeout > 0:
            deadline = time.monotonic() + wait_timeout
            with self._conns_cond:
                while True:
                    pending_other = any(
                        s.close_requested
                        and s.owner_tid != caller_tid
                        and (s.in_use > 0 or s.closing)
                        for s in self._conn_states.values()
                    )
                    if not pending_other:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._conns_cond.wait(timeout=remaining)

    def _acquire_tx_conn(self) -> tuple[sqlite3.Connection, bool]:
        """Acquire an active-use lease on the thread's connection for one attempt."""
        for _ in range(8):
            conn = self._get_connection()
            with self._conns_lock:
                state = self._conn_states.get(conn)
                if state is not None and not state.close_requested and not state.closed:
                    state.in_use += 1
                    return conn, True
                if getattr(self._local, "conn", None) is not conn:
                    return conn, False
            # close_all() retired this connection right after _get_connection();
            # detach the stale reference and reconnect under the new epoch.
            self._detach_local_refs(conn)
        raise RuntimeError("Failed to acquire active SQLite chat history connection")

    def _release_tx_conn(self, conn: sqlite3.Connection) -> None:
        """Release an active-use lease and complete any deferred close."""
        should_close = False
        with self._conns_cond:
            state = self._conn_states.get(conn)
            if state is None:
                return
            if state.in_use > 0:
                state.in_use -= 1
            if state.in_use == 0 and state.close_requested and not state.closed:
                state.closed = True
                state.closing = True
                self._active_conns.discard(conn)
                should_close = True
            elif state.in_use == 0:
                self._conns_cond.notify_all()
        if should_close:
            self._detach_local_refs(conn)
            try:
                conn.close()
            except (sqlite3.Error, OSError) as exc:
                logger.debug("Error closing deferred chat history connection: %s", exc)
            finally:
                with self._conns_cond:
                    self._conn_states.pop(conn, None)
                    self._conns_cond.notify_all()

    # ------------------------------------------------------------------
    # Transaction helpers
    # ------------------------------------------------------------------

    def _execute_in_transaction(self, callback):
        """Execute *callback(conn, cursor)* inside a transaction.

        Commits on success, rolls back on failure.  Returns whatever the
        callback returns.
        """
        max_retries = 8
        backoff = 0.05
        for attempt in range(max_retries):
            conn, leased = self._acquire_tx_conn()
            cursor: sqlite3.Cursor | None = None
            retry_sleep: float | None = None
            try:
                cursor = conn.cursor()
                # Open ONE transaction spanning the callback's reads AND writes
                # so a concurrent writer cannot slip between them and get
                # clobbered by the write-back (C-2). With WAL + a deferred BEGIN,
                # a stale snapshot surfaces as SQLITE_BUSY_SNAPSHOT ("locked"/
                # "busy") on the write; the retry then re-runs the whole
                # read-modify-write against fresh data.
                conn.execute("BEGIN")
                result = callback(conn, cursor)
                conn.commit()
                return result
            except sqlite3.OperationalError as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                err_msg = str(exc).lower()
                if ("locked" in err_msg or "busy" in err_msg) and attempt < max_retries - 1:
                    retry_sleep = backoff
                    backoff *= 2
                else:
                    raise
            except Exception:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                # ``except Exception`` does not catch BaseException
                # (KeyboardInterrupt / SystemExit / CancelledError).  This
                # connection is reused for the thread's lifetime, so an open
                # transaction left by such an abort makes the next BEGIN fail
                # with "cannot start a transaction within a transaction".
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.Error:
                    pass
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
                if leased:
                    self._release_tx_conn(conn)
            if retry_sleep is not None:
                time.sleep(retry_sleep)

    # ------------------------------------------------------------------
    # Append-only helper (M-4)
    # ------------------------------------------------------------------

    def add_message(self, session_id: str, message: dict) -> None:
        """Append a single message to a chat session without read-modify-write.

        This is an append-only operation that avoids the full get-modify-set
        cycle of ``__getitem__`` + modify + ``__setitem__``, which is both
        more efficient and less prone to race conditions between the read and
        write phases when the lock is released.

        The method enforces ``max_msgs_per_session`` by deleting the oldest
        non-system message(s) after insertion, and enforces ``max_sessions``
        via ``_enforce_session_limit``.

        Args:
            session_id: The chat session identifier (e.g. "us:AAPL").
            message: A dict with ``role`` and ``content`` keys.
        """
        self._validate_session_id(session_id)
        self._validate_message(message)

        def _add(conn, cursor):
            self._append_message_row(cursor, session_id, message)

        try:
            self._execute_in_transaction(_add)
        except (sqlite3.Error, OSError, ValueError, RuntimeError, TypeError) as e:
            logger.error("Failed to add chat message for session %s: %s", session_id, e)
            raise

    # ------------------------------------------------------------------
    # Boundary validation & row-level helpers
    #
    # These are shared by the dict-like interface and the atomic compound
    # operations below so that message-shape validation and persistence rules
    # (encryption, per-session cap, global session cap) live in exactly one
    # place (H-2: explicit, single storage contract).
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_message(message: object) -> None:
        """Validate a single chat message at the storage boundary.

        Enforces the explicit persistence contract: every message must be a
        ``dict`` carrying a non-empty string ``role`` and a string ``content``
        (encryption requires text). Raises ``TypeError``/``KeyError``/``ValueError``
        for malformed input so callers cannot persist shapeless data.
        """
        if not isinstance(message, dict):
            raise TypeError(f"chat message must be a dict, got {type(message).__name__}")
        if "role" not in message:
            raise KeyError("role")
        if not isinstance(message["role"], str):
            raise TypeError(
                f"chat message role must be a str, got {type(message['role']).__name__}"
            )
        if not message["role"].strip():
            raise ValueError("chat message role must be a non-empty string")
        try:
            message["role"].encode("utf-8")
        except UnicodeEncodeError as exc:
            # The role is stored as bound SQL TEXT (only content is encrypted),
            # so a lone surrogate would raise UnicodeEncodeError from sqlite3
            # mid-transaction. Reject it at the boundary with a clear contract.
            raise ValueError("chat message role must be valid UTF-8 text") from exc
        if "content" not in message:
            raise KeyError("content")
        if not isinstance(message["content"], str):
            raise TypeError(
                "chat message content must be a str (encryption requires text), "
                f"got {type(message['content']).__name__}"
            )

    @staticmethod
    def _normalize_stored_role(role: Any) -> str:
        """Normalize a stored role to the read-path contract (str, default "user").

        Legacy v1 rows allow NULL/blank roles. ``_read_messages_checked``
        surfaces those as "user"; trailing-row comparisons must apply the same
        normalization or dedup/rollback checks disagree with what was read.
        """
        return role if isinstance(role, str) and role.strip() else "user"

    @staticmethod
    def _is_queryable_session_id(key: object) -> bool:
        """Return False for str keys SQLite can never bind or store.

        Python's sqlite3 binds str parameters as strict UTF-8, so a lone
        surrogate raises UnicodeEncodeError before the query runs. Such a key
        can never match a stored row (TEXT values cannot contain lone
        surrogates either), so read-only dict-like probes must treat it as
        absent instead of letting the codec error escape.
        """
        if not isinstance(key, str):
            return True
        try:
            key.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True

    @staticmethod
    def _validate_session_id(session_id: object) -> None:
        """Validate a chat session id at the storage write boundary.

        SQLite's legacy PRIMARY KEY quirk accepts NULL in a TEXT PRIMARY KEY
        column, but every query filters with ``session_id = ?`` which never
        matches NULL: a NULL key would persist rows that can never be read or
        deleted through the store. Reject non-string / blank ids up front.
        Lone surrogates are rejected like roles because the id is bound as
        plaintext SQL TEXT and Python's sqlite3 encodes str as strict UTF-8.
        """
        if not isinstance(session_id, str):
            raise TypeError(f"chat session id must be a str, got {type(session_id).__name__}")
        if not session_id.strip():
            raise ValueError("chat session id must be a non-empty string")
        try:
            session_id.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("chat session id must be valid UTF-8 text") from exc

    def _read_messages_checked(
        self, cursor: sqlite3.Cursor, key: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read *key*'s transcript and report whether any row failed to decrypt.

        Undecryptable rows surface as an empty content string (display
        fallback), but a read-modify-write caller must not persist that
        fallback: rewriting the transcript would replace the original
        ciphertext permanently. The boolean lets such callers take an
        append-only path instead.
        """
        cursor.execute(
            """
            SELECT role, content FROM chat_messages
            WHERE session_id = ?
            ORDER BY id ASC
            """,
            (key,),
        )
        rows = cursor.fetchall()
        if not rows:
            # Session exists but has no messages (newly created session)
            cursor.execute("SELECT 1 FROM chat_sessions WHERE session_id = ?", (key,))
            if cursor.fetchone() is not None:
                return [], False
            raise KeyError(key)
        # Resolve the master key once for the whole transcript: doing it inside
        # the comprehension re-read the keyring/DPAPI entry for every message.
        fernet = _get_fernet_safe()
        messages: list[dict[str, Any]] = []
        has_undecryptable = False
        for role, stored in rows:
            # The v1 schema allows NULL in both columns. Normalize to the
            # storage contract (str role / str content) so the transcript can
            # be returned to callers and rewritten by the next record_turn();
            # an unknown role falls back to "user" and NULL content to "".
            role_text = self._normalize_stored_role(role)
            stored_text = stored if isinstance(stored, str) else ""
            content = _decrypt_content(stored_text, fernet)
            # ``_encrypt_content`` never prefixes empty content, so an empty
            # result for a prefixed row means decryption failed (or the key
            # was unavailable) rather than a legitimately empty message.
            if content == "" and stored_text.startswith(_FERNET_PREFIX):
                has_undecryptable = True
            messages.append({"role": role_text, "content": content})
        return messages, has_undecryptable

    def _read_messages(self, cursor: sqlite3.Cursor, key: str) -> list[dict[str, Any]]:
        """Read all messages for *key* in chronological order.

        Raises ``KeyError`` when the session does not exist (mirrors
        ``__getitem__``). Must be called inside an open transaction.
        """
        messages, _has_undecryptable = self._read_messages_checked(cursor, key)
        return messages

    @staticmethod
    def _upsert_session_row(cursor: sqlite3.Cursor, session_id: str, now: float) -> None:
        """Create or touch the session row, stamping created_at only on creation.

        created_at (v2) is written once (when the row is created, or when a
        migrated legacy row still carries its 0 default), so touching an
        existing session never moves its creation time forward. message_count
        is left to _refresh_message_count because only the message writers
        know the resulting transcript size.
        """
        cursor.execute(
            """
            INSERT INTO chat_sessions (session_id, last_accessed, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                last_accessed = excluded.last_accessed,
                created_at = CASE
                    WHEN chat_sessions.created_at IS NULL OR chat_sessions.created_at <= 0
                    THEN excluded.created_at
                    ELSE chat_sessions.created_at
                END
            """,
            (session_id, now, now),
        )

    @staticmethod
    def _refresh_message_count(cursor: sqlite3.Cursor, session_id: str) -> None:
        """Keep the v2 message_count metadata equal to the stored row count."""
        cursor.execute(
            "UPDATE chat_sessions SET message_count = "
            "(SELECT COUNT(*) FROM chat_messages WHERE session_id = ?) "
            "WHERE session_id = ?",
            (session_id, session_id),
        )

    def _write_messages(
        self, cursor: sqlite3.Cursor, key: str, value: list[dict[str, Any]]
    ) -> None:
        """Persist *value* for *key*, replacing existing rows, in a transaction.

        Validates every message first (H-2 boundary), then enforces the
        per-session message cap and the global session cap exactly like
        ``__setitem__``.
        """
        for msg in value:
            self._validate_message(msg)
        cursor.execute("DELETE FROM chat_messages WHERE session_id = ?", (key,))
        self._upsert_session_row(cursor, key, _get_timestamp())
        if value:
            to_insert = value
            if len(to_insert) > self.max_msgs_per_session:
                system_msg = to_insert[0] if to_insert[0]["role"] == "system" else None
                if system_msg:
                    remaining_slots = self.max_msgs_per_session - 1
                    if remaining_slots > 0:
                        to_insert = [system_msg] + to_insert[-remaining_slots:]
                    else:
                        to_insert = [system_msg]
                else:
                    to_insert = (
                        to_insert[-self.max_msgs_per_session :]
                        if self.max_msgs_per_session > 0
                        else []
                    )
            # Same as the read path: one key resolution per batch, not per row.
            # (``to_insert`` can be emptied by the cap logic below.)
            fernet = _get_fernet_safe() if to_insert else None
            cursor.executemany(
                """
                INSERT INTO chat_messages (session_id, role, content, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        key,
                        msg["role"],
                        _encrypt_content(msg["content"], fernet),
                        _get_timestamp(),
                    )
                    for msg in to_insert
                ],
            )
        self._refresh_message_count(cursor, key)
        self._enforce_session_limit(cursor)

    def _append_message_row(
        self, cursor: sqlite3.Cursor, session_id: str, message: dict[str, Any]
    ) -> None:
        """Insert one message (append-only) within an open transaction.

        Upserts the session row, appends the encrypted message, then enforces
        the per-session cap by deleting the oldest non-system rows. This is a
        targeted single-row append (no read-modify-write, no full rewrite), so
        it cannot clobber a concurrent append.
        """
        self._validate_message(message)
        self._upsert_session_row(cursor, session_id, _get_timestamp())
        # Insert the new message (content encrypted at rest, M-3)
        cursor.execute(
            """
            INSERT INTO chat_messages (session_id, role, content, timestamp)
            VALUES (?, ?, ?, ?)
            """,
            (
                session_id,
                message["role"],
                _encrypt_content(message["content"]),
                _get_timestamp(),
            ),
        )
        # Enforce per-session message limit: remove oldest non-system messages
        cursor.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id = ?", (session_id,))
        msg_count = cursor.fetchone()[0]
        if msg_count > self.max_msgs_per_session:
            # Preserve at most the earliest system prompt row so repeated
            # role='system' inserts cannot grow a session unboundedly.
            cursor.execute(
                """
                DELETE FROM chat_messages
                WHERE id IN (
                    SELECT id FROM chat_messages
                    WHERE session_id = ?
                      AND id != COALESCE(
                          (SELECT MIN(id) FROM chat_messages WHERE session_id = ? AND role = 'system'),
                          -1
                      )
                    ORDER BY id ASC
                    LIMIT ?
                )
                """,
                (session_id, session_id, msg_count - self.max_msgs_per_session),
            )
        self._refresh_message_count(cursor, session_id)
        self._enforce_session_limit(cursor)

    # ------------------------------------------------------------------
    # Atomic compound operations
    #
    # These replace the former caller-side read-modify-write (``__getitem__``
    # -> mutate -> ``__setitem__`` full-swap). Each runs its read, mutation and
    # write inside ONE transaction so concurrent callers cannot lose each
    # other's writes (C-2). SQLite serializes writers and the busy/locked retry
    # in ``_execute_in_transaction`` re-runs the whole callback on contention.
    # ------------------------------------------------------------------

    def record_turn(
        self,
        session_id: str,
        *,
        init_messages: list[dict[str, Any]] | None = None,
        append: dict[str, Any] | None = None,
        max_msgs: int | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically seed (when empty) and/or append a turn, then trim.

        The whole read-modify-write runs inside one transaction so concurrent
        callers cannot lose each other's writes (C-2). When *append* is
        ``None`` the session is only created/touched (matching a pure
        ``move_to_end``), no rewrite occurs. Returns the resulting transcript
        exactly as the previous in-memory ``history`` variable held it (route
        trim applied, before the store-level per-session cap).
        """

        self._validate_session_id(session_id)

        def _op(conn, cursor):
            self._upsert_session_row(cursor, session_id, _get_timestamp())
            msgs, has_undecryptable = self._read_messages_checked(cursor, session_id)
            changed = False
            if not msgs and init_messages:
                msgs = [dict(m) for m in init_messages]
                changed = True
            if append is not None:
                msgs.append(dict(append))
                changed = True
                if max_msgs is not None and len(msgs) > max_msgs:
                    # DATA-11: guard the max_msgs <= 1 boundary — `-(1 - 1)`
                    # is `0`, and `msgs[-0:]` is a no-op copy that kept every
                    # message AND duplicated the first one. Keep the first
                    # message (usually the system prompt) plus the most recent
                    # `max_msgs - 1` messages; degenerate budgets collapse to
                    # just the first message so the trim stays total.
                    keep_tail = max_msgs - 1
                    if keep_tail > 0:
                        msgs = [msgs[0]] + msgs[-keep_tail:]
                    else:
                        msgs = [msgs[0]]
            if changed:
                if has_undecryptable:
                    # The read path returns "" for rows it cannot decrypt
                    # (rotated/lost master key). Rewriting the transcript
                    # would permanently replace that ciphertext with empty
                    # strings, so preserve the existing rows and append the
                    # new turn only. The store-level cap still applies.
                    if append is not None:
                        self._append_message_row(cursor, session_id, dict(append))
                    self._enforce_session_limit(cursor)
                else:
                    self._write_messages(cursor, session_id, msgs)
            else:
                self._enforce_session_limit(cursor)
            return msgs

        try:
            result = self._execute_in_transaction(_op)
            return result if isinstance(result, list) else []
        except (sqlite3.Error, OSError, ValueError, KeyError, RuntimeError, TypeError) as e:
            logger.error("Failed to record chat turn for session %s: %s", session_id, e)
            raise

    def append_message_if_not_duplicate(
        self,
        session_id: str,
        message: dict[str, Any],
        *,
        normalize: Callable[[Any], Any] | None = None,
    ) -> bool:
        """Atomically append *message* unless it duplicates the trailing turn.

        Mirrors the previous read-modify-write dedup but without losing a
        concurrent write (C-2). ``normalize`` is applied to the stored last
        content before comparison; the incoming ``message['content']`` is
        assumed already normalized. No-op when the session does not exist.
        Returns True when a message was appended.
        """
        self._validate_session_id(session_id)
        self._validate_message(message)
        norm = normalize if normalize is not None else (lambda c: c)

        def _op(conn, cursor):
            cursor.execute(
                "SELECT role, content FROM chat_messages "
                "WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (session_id,),
            )
            last = cursor.fetchone()
            if last is None:
                # Append-only: only touch a session that already exists.
                cursor.execute("SELECT 1 FROM chat_sessions WHERE session_id = ?", (session_id,))
                if cursor.fetchone() is None:
                    return False
            elif (
                self._normalize_stored_role(last[0]) == message.get("role")
                and _decrypted_equals(
                    last[1], message.get("content"), _get_fernet_safe(), normalize=norm
                )
            ):
                return False
            self._append_message_row(cursor, session_id, message)
            return True

        try:
            return bool(self._execute_in_transaction(_op))
        except (sqlite3.Error, OSError, ValueError, KeyError, RuntimeError, TypeError) as e:
            logger.error("Failed to append chat message for session %s: %s", session_id, e)
            raise

    def pop_last_user_message_if_matches(self, session_id: str, content: str) -> bool:
        """Atomically drop the trailing user turn only when it still matches.

        Used to roll back an unanswered user question without replaying it, and
        without deleting a newer turn created by a concurrent request (C-2).
        Returns True when a message was removed.
        """
        self._validate_session_id(session_id)

        def _op(conn, cursor):
            cursor.execute(
                "SELECT id, role, content FROM chat_messages "
                "WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (session_id,),
            )
            last = cursor.fetchone()
            if last is None:
                return False
            last_id, last_role, last_content = last
            if (
                self._normalize_stored_role(last_role) == "user"
                and _decrypted_equals(last_content, content)
            ):
                cursor.execute("DELETE FROM chat_messages WHERE id = ?", (last_id,))
                self._refresh_message_count(cursor, session_id)
                return True
            return False

        try:
            return bool(self._execute_in_transaction(_op))
        except (sqlite3.Error, OSError, ValueError, KeyError, RuntimeError, TypeError) as e:
            logger.error("Failed to roll back chat message for session %s: %s", session_id, e)
            raise

    # ------------------------------------------------------------------
    # Dict-like interface
    # ------------------------------------------------------------------

    def __contains__(self, key: str) -> bool:
        if not self._is_queryable_session_id(key):
            return False

        def _check(conn, cursor):
            cursor.execute("SELECT 1 FROM chat_sessions WHERE session_id = ?", (key,))
            return cursor.fetchone() is not None

        try:
            return bool(self._execute_in_transaction(_check))
        except (sqlite3.Error, OSError) as e:
            logger.warning("Failed to check chat history session %s: %s", key, e)
            return False

    def __getitem__(self, key: str) -> list[dict[str, Any]]:
        if not self._is_queryable_session_id(key):
            raise KeyError(key)

        def _get(conn, cursor):
            return self._read_messages(cursor, key)

        try:
            res = self._execute_in_transaction(_get)
            return res if isinstance(res, list) else []
        except KeyError:
            raise
        except (sqlite3.Error, OSError, IndexError) as e:
            logger.error("Failed to get chat history for session %s: %s", key, e)
            raise

    def get(self, key: str, default: Any = None) -> Any:
        """Return the messages for *key*, or *default* if key is not found."""
        try:
            return self[key]
        except KeyError:
            return default

    def __setitem__(self, key: str, value: list[dict[str, Any]]) -> None:
        self._validate_session_id(key)

        def _set(conn, cursor):
            self._write_messages(cursor, key, value)

        try:
            self._execute_in_transaction(_set)
        except (sqlite3.Error, OSError, ValueError, KeyError, RuntimeError, TypeError) as e:
            logger.error("Failed to set chat history for session %s: %s", key, e)
            raise

    def _enforce_session_limit(self, cursor: sqlite3.Cursor) -> None:
        """Evict the least-recently-used sessions beyond max_sessions.

        Runs inside the caller's transaction and deliberately lets storage
        errors propagate: swallowing them used to commit the surrounding
        write with the session cap silently unenforced (e.g. the cap DELETE
        failed while the new session row still committed). The exception
        rolls the whole write back instead.
        """
        cursor.execute("SELECT COUNT(*) FROM chat_sessions")
        count = cursor.fetchone()[0]
        if count > self.max_sessions:
            limit_to_delete = count - self.max_sessions
            cursor.execute(
                "SELECT session_id FROM chat_sessions ORDER BY last_accessed ASC LIMIT ?",
                (limit_to_delete,),
            )
            sessions_to_delete = [r[0] for r in cursor.fetchall()]
            if sessions_to_delete:
                cursor.executemany(
                    "DELETE FROM chat_sessions WHERE session_id = ?",
                    [(session_id,) for session_id in sessions_to_delete],
                )

    def move_to_end(self, key: str) -> None:
        """Touch the session to update last_accessed timestamp."""
        self._validate_session_id(key)

        def _touch(conn, cursor):
            self._upsert_session_row(cursor, key, _get_timestamp())
            # R7: move_to_end can insert a new empty session (e.g. via
            # upstream callers touching a non-existent key). Enforce the
            # session cap so a spray of distinct keys cannot bypass the limit.
            # Kept inline (not delegated) because the R4 regression test pins
            # exactly one COUNT query inside move_to_end's source.
            count = cursor.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0]
            if count > self.max_sessions:
                limit_to_delete = count - self.max_sessions
                cursor.execute(
                    "SELECT session_id FROM chat_sessions ORDER BY last_accessed ASC LIMIT ?",
                    (limit_to_delete,),
                )
                sessions_to_delete = [r[0] for r in cursor.fetchall()]
                if sessions_to_delete:
                    cursor.executemany(
                        "DELETE FROM chat_sessions WHERE session_id = ?",
                        [(session_id,) for session_id in sessions_to_delete],
                    )

        try:
            self._execute_in_transaction(_touch)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.debug("Failed to touch chat session %s: %s", key, e)

    def popitem(self, last: bool = False) -> None:
        """Remove the oldest or newest session based on last flag."""

        def _pop(conn, cursor):
            if last:
                cursor.execute(
                    "SELECT session_id FROM chat_sessions ORDER BY last_accessed DESC LIMIT 1"
                )
            else:
                cursor.execute(
                    "SELECT session_id FROM chat_sessions ORDER BY last_accessed ASC LIMIT 1"
                )
            row = cursor.fetchone()
            if row:
                cursor.execute("DELETE FROM chat_sessions WHERE session_id = ?", (row[0],))

        try:
            self._execute_in_transaction(_pop)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.error("Failed to pop session: %s", e)

    def __delitem__(self, key: str) -> None:
        """Delete a session and its associated messages, raising KeyError if missing."""
        self._validate_session_id(key)
        deleted = False

        def _del(conn, cursor):
            nonlocal deleted
            cursor.execute("DELETE FROM chat_sessions WHERE session_id = ?", (key,))
            deleted = cursor.rowcount > 0

        try:
            self._execute_in_transaction(_del)
        except (sqlite3.Error, OSError, ValueError) as e:
            # A storage failure is not "key missing": re-raise it instead of
            # disguising it as KeyError (callers branch on KeyError as a
            # normal absent-key outcome).
            logger.error("Failed to delete chat session %s: %s", key, e)
            raise

        if not deleted:
            raise KeyError(key)

    def pop(self, key: str, *args: Any) -> Any:
        """Remove *key* and return its messages, or *default* if not found.

        Reads and deletes inside a single transaction so a concurrent
        mutation between the two steps cannot surface a spurious KeyError
        or delete a newer session's messages (mirrors the single-transaction
        form used by record_turn / append_message_if_not_duplicate).
        """
        if len(args) > 1:
            raise TypeError(f"pop expected at most 2 arguments, got {1 + len(args)}")
        self._validate_session_id(key)

        def _pop(conn, cursor):
            val = self._read_messages(cursor, key)
            cursor.execute("DELETE FROM chat_sessions WHERE session_id = ?", (key,))
            if cursor.rowcount <= 0:
                raise KeyError(key)
            return val

        try:
            return self._execute_in_transaction(_pop)
        except KeyError:
            if args:
                return args[0]
            raise
        except (sqlite3.Error, OSError, ValueError) as e:
            # Only a genuinely missing key may return *default*; a storage
            # failure must surface instead of being reported as "absent".
            logger.error("Failed to pop chat history for session %s: %s", key, e)
            raise

    def clear(self) -> None:
        def _clear(conn, cursor):
            cursor.execute("DELETE FROM chat_sessions")

        try:
            self._execute_in_transaction(_clear)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.error("Failed to clear chat history: %s", e)

    def __len__(self) -> int:
        def _count(conn, cursor):
            cursor.execute("SELECT COUNT(*) FROM chat_sessions")
            res = cursor.fetchone()
            return res[0] if res else 0

        try:
            res = self._execute_in_transaction(_count)
            return int(res) if res is not None else 0
        except (sqlite3.Error, OSError) as e:
            logger.warning("Failed to count chat history sessions: %s", e)
            return 0
