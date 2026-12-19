"""Regression tests for the 2026-12-19 comprehensive review fixes."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest
from cryptography.fernet import Fernet

import utils.chat_history as chat_history_module
from utils.chat_history import SQLiteChatHistoryStore


def _fresh_chat_db(tmp_path, monkeypatch):
    db_file = tmp_path / "chat_history.db"
    monkeypatch.setattr(chat_history_module, "DB_PATH", db_file)
    monkeypatch.setattr(chat_history_module, "_db_initialized", False)
    chat_history_module.init_db()
    return db_file


def test_record_turn_preserves_undecryptable_transcript(tmp_path, monkeypatch):
    """A rotated/lost master key must not blank the stored ciphertext.

    ``_read_messages`` returns "" for rows it cannot decrypt; the previous
    read-modify-write in ``record_turn`` persisted that fallback and destroyed
    the original transcript on the next append.
    """
    db_file = _fresh_chat_db(tmp_path, monkeypatch)
    try:
        store = SQLiteChatHistoryStore(max_sessions=5, max_msgs_per_session=10)
        store["s1"] = [{"role": "user", "content": "old secret message"}]

        # Simulate a rotated key: decrypt (and encrypt) with a different key.
        other_key = Fernet(Fernet.generate_key())
        monkeypatch.setattr(chat_history_module, "_get_fernet_safe", lambda: other_key)

        messages = store.record_turn("s1", append={"role": "user", "content": "new message"})
        assert messages[-1]["content"] == "new message"

        conn = sqlite3.connect(db_file)
        try:
            rows = [
                row[0]
                for row in conn.execute(
                    "SELECT content FROM chat_messages WHERE session_id = 's1' ORDER BY id"
                ).fetchall()
            ]
        finally:
            conn.close()
        # The unreadable row keeps its ciphertext instead of being rewritten
        # as an empty string.
        assert len(rows) == 2
        assert rows[0].startswith("fernet:")
        assert all(row for row in rows)
    finally:
        SQLiteChatHistoryStore._reset_for_testing()


def test_invalidated_inflight_fetch_does_not_repopulate_cache():
    """A clear during fetch_func() must win over the fetch's write-back."""
    from utils import caching

    key = "review-2026-12-19-inflight-race"
    caching.clear_cache_key(key)
    calls: list[int] = []

    def fetch():
        calls.append(1)
        caching.clear_cache_key(key)
        return "stale-value"

    assert caching.get_cached(key, fetch, duration=caching.CACHE_DURATION) == "stale-value"
    assert calls == [1]
    assert caching.peek_cached(key, caching.CACHE_DURATION) is None


def test_vernal_equinox_before_1980_uses_floor_division():
    """``int((year - 1980) / 4)`` truncated toward zero and shifted pre-1980 dates."""
    from utils.market_utils import is_jp_market_holiday

    assert is_jp_market_holiday(date(1979, 3, 21)) is True
    assert is_jp_market_holiday(date(1979, 3, 20)) is False


def test_bounded_session_get_forwards_caller_stream_kwarg():
    """A caller-supplied stream= must not collide with the hard-coded one."""
    from utils.http_utils import bounded_session_get

    recorded: dict[str, object] = {}

    class _FakeResponse:
        content = b"ok"
        text = "ok"

        def __init__(self):
            self.headers: dict[str, str] = {}

        def iter_content(self, chunk_size: int = 8192):
            yield b"ok"

        def close(self) -> None:
            return None

    class _FakeSession:
        __module__ = "requests.fake"

        def get(self, url: str, **kwargs):
            recorded.update(kwargs)
            return _FakeResponse()

    result = bounded_session_get(_FakeSession(), "http://example.invalid/x", stream=False)
    assert recorded.get("stream") is True
    assert result.content == b"ok"


def test_run_coro_sync_zero_timeout_times_out_immediately():
    """timeout_sec=0 is a zero budget, not "no timeout" (None means that)."""
    import asyncio
    import time

    import httpx

    from services.ai_service import _run_coro_sync

    async def _slow():
        await asyncio.sleep(5)

    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        _run_coro_sync(_slow(), timeout_sec=0)
    assert time.monotonic() - started < 2.0


def test_extract_next_data_quotes_keeps_entity_containing_json():
    """Unescaping before json.loads corrupted valid payloads; parse raw first."""
    from services.realtime.utils import _extract_next_data_quotes

    payload = (
        '{"props":{"pageProps":{"quote":{"price":{"value":"1234"},'
        '"note":"say &quot;hi&quot;"}}}}'
    )
    html = f'<script id="__NEXT_DATA__" type="application/json">{payload}</script>'
    quotes = _extract_next_data_quotes(html)
    assert quotes is not None
    assert quotes.get("price") == "1234"


def test_tv_parse_failure_log_is_sanitized(caplog):
    """Remote-controlled frame text must never reach logs with raw newlines."""
    import logging

    from services.realtime.tv_client import TradingViewWSClient

    body = "a\nFAKE-LOG-LINE"
    raw = f"~m~{len(body)}~m~{body}"
    with caplog.at_level(logging.DEBUG, logger="services.realtime.tv_client"):
        assert TradingViewWSClient.parse_tv_messages(raw) == []
    records = [r for r in caplog.records if "Failed to parse TV json body" in r.getMessage()]
    assert records
    assert "\n" not in records[0].getMessage()


def test_is_config_corrupted_reverifies_only_when_file_changes(tmp_path, monkeypatch):
    """Repeated checks of an unchanged corrupt file must not re-parse it."""
    import builtins

    import config_store
    from config import corruption

    cfg = tmp_path / "config.json"
    cfg.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg)
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", True)
    corruption._reset_corruption_check_cache()

    calls = {"n": 0}
    real_open = builtins.open

    def _counting_open(*args, **kwargs):
        if args and str(args[0]) == str(cfg):
            calls["n"] += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", _counting_open)
    assert corruption.is_config_corrupted() is True
    assert corruption.is_config_corrupted() is True
    assert calls["n"] == 1

    # A repaired file (different size/mtime) is re-verified and self-heals.
    cfg.write_text('{"ok": true}', encoding="utf-8")
    assert corruption.is_config_corrupted() is False


def test_completed_token_tombstone_stops_polling_quota_bypass():
    """After the result cache expires, a reused token must consume quota."""
    from route_helpers import _is_polling_token_inflight
    from routes import api_analysis

    token = "review-completed-token-0123456789"
    key = f"chat:conv:{token}"
    # Unknown tokens keep the documented conservative bounded-skip contract.
    assert _is_polling_token_inflight(token) is True
    # Finished job whose result cache already expired: the tombstone answers.
    api_analysis.chat_completed_tokens[key] = True
    try:
        assert _is_polling_token_inflight(token) is False
    finally:
        api_analysis.chat_completed_tokens.pop(key, None)


def test_sleep_releasing_config_lock_yields_the_lock(monkeypatch):
    """Waiting for a peer process must not hold the process-wide config lock."""
    import threading

    import config_store
    from config import io as config_io

    acquired = threading.Event()

    def fake_sleep(_seconds):
        def _other_reader():
            with config_store._CONFIG_LOCK:
                acquired.set()

        thread = threading.Thread(target=_other_reader, daemon=True)
        thread.start()
        assert acquired.wait(timeout=2.0)
        thread.join(timeout=2.0)

    monkeypatch.setattr(config_io.time, "sleep", fake_sleep)
    with config_store._CONFIG_LOCK:
        config_io._sleep_releasing_config_lock(0.01)
        # The lock was re-acquired before returning.
        assert config_store._CONFIG_LOCK.acquire(blocking=False)
        config_store._CONFIG_LOCK.release()


def test_preset_lookup_is_not_shadowed_by_custom_portfolio_with_same_theme(monkeypatch):
    """A custom entry sharing a preset's theme must not answer the preset id."""
    from services import ai_portfolio_service as aps

    preset_id = next(iter(aps.DEFAULT_PRESET_CONFIGS))
    preset_theme = aps.DEFAULT_PRESET_CONFIGS[preset_id]["theme"]
    saved = [
        {"id": "custom-deadbeef", "theme": preset_theme},
        {"id": preset_id, "theme": preset_theme},
    ]
    monkeypatch.setattr(aps, "_load_saved_ai_portfolios_strict", lambda: saved)

    found = aps._find_saved_ai_portfolio(preset_id, preset_theme)
    assert found is not None
    assert found["id"] == preset_id

    # The custom entry is still reachable through its own id/theme.
    assert aps._find_saved_ai_portfolio("custom-deadbeef", preset_theme)["id"] == "custom-deadbeef"

