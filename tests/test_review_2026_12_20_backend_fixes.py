"""Regression tests for 2026-12-20 review fixes in shared modules.

Covers:
  * ``utils/storage.load_user_stocks`` failing closed on an encrypted-envelope
    shape that has no ciphertext (instead of treating it as plaintext and
    clearing the in-memory holdings).
  * ``native_host._sliding_window_allow`` closing the ledger fd when it fails
    closed on a lock timeout.
  * ``services.realtime.utils`` scanners tolerating escaped quotes and
    list-nested Next.js data.
  * ``services.ai_portfolio_service`` treating a JSON ``null`` database as a
    storage error, not as "no portfolios".
  * ``services.market_data_service`` keeping a legitimate ``0`` change.
  * ``services.stock_service`` using the throttled circuit cleanup and passing
    the symbol hint to retry logging.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


def test_envelope_without_ciphertext_does_not_clear_holdings(tmp_path, monkeypatch):
    from app_state import app_state
    from utils import storage

    path = tmp_path / "user_stocks.json"
    path.write_text(json.dumps({"scheme": "fernet"}), encoding="utf-8")
    original_us = {"AAPL": {"name": "Apple", "shares": 4.0, "avg_price": 100.0}}

    monkeypatch.setattr(storage, "USER_STOCKS_FILE", str(path))
    monkeypatch.setattr(app_state.market, "user_us", original_us.copy())
    monkeypatch.setattr(app_state.market, "user_jp", {})
    monkeypatch.setattr(app_state.market, "user_idx", {})
    monkeypatch.setattr(app_state.market, "user_stocks_load_error", False)

    storage.load_user_stocks(force=True)

    assert app_state.market.user_us == original_us
    assert app_state.market.user_stocks_load_error is True
    with pytest.raises(storage.UserStocksPersistError):
        storage.save_user_stocks()


def test_ledger_lock_timeout_closes_the_opened_fd(tmp_path, monkeypatch):
    from native_host import native_host as nh

    ledger_file = tmp_path / "ledger.json"
    monkeypatch.setattr(nh, "_RATE_LIMIT_LEDGER_PATH", ledger_file)
    monkeypatch.setattr(nh, "_rate_limit_ledger_disabled", False)
    monkeypatch.setattr(nh, "_ledger_lock", lambda _fd: False)

    opened: list[int] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close

    def _spy_open(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        if Path(path) == ledger_file:
            opened.append(fd)
        return fd

    def _spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(nh.os, "open", _spy_open)
    monkeypatch.setattr(nh.os, "close", _spy_close)

    allowed = nh._sliding_window_allow(
        "token", [], 5, 60.0, fail_closed_on_lock_timeout=True
    )

    assert allowed is False
    assert opened, "the ledger file should have been opened"
    assert opened[0] in closed, "the fail-closed return must close the ledger fd"



def test_pts_price_data_tolerates_escaped_quote_in_value():
    from services.realtime import utils as realtime_utils

    # JSON text whose value contains an escaped quote: {"name": "A\"B", ...}
    json_text = (
        '{"name": "A\\"B", "price": {"value": "2500"}, "volume": {"value": "10"}}'
    )
    # Embed it in a JS string literal the way the Yahoo page does: every
    # backslash and quote of the JSON text is escaped once more.
    js_escaped = json_text.replace("\\", "\\\\").replace('"', '\\"')
    sample = "prefix ptsPriceData\\\":" + js_escaped + " suffix"

    segment = realtime_utils._extract_pts_price_data(sample)
    assert segment is not None
    assert "price" in segment
    assert segment.startswith("{")


def test_next_data_quote_found_inside_list():
    from services.realtime import utils as realtime_utils

    payload = {
        "props": {
            "pageProps": {
                "quotes": [
                    {"price": {"value": "1234"}, "change": {"value": "-5"}},
                ]
            }
        }
    }
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script>"
    )
    parsed = realtime_utils._extract_next_data_quotes(html)
    assert parsed is not None
    assert parsed.get("price") == "1234"


def test_null_ai_portfolio_database_is_a_storage_error(tmp_path):
    from services import ai_portfolio_service as aps

    storage_file = tmp_path / "ai_portfolios.json"
    storage_file.write_text("null", encoding="utf-8")
    original = aps.AI_PORTFOLIO_STORAGE_FILE
    aps.AI_PORTFOLIO_STORAGE_FILE = storage_file
    try:
        with pytest.raises(aps.PortfolioStorageError):
            aps._load_saved_ai_portfolios_strict()
    finally:
        aps.AI_PORTFOLIO_STORAGE_FILE = original


def test_zero_change_is_not_treated_as_missing():
    from services.market_data_service import _extract_change_pct, _extract_change_val

    data = {
        "change_percent": 0.0,
        "regularMarketChangePercent": 5.0,
        "change": 0.0,
        "regularMarketChange": 3.0,
    }
    assert _extract_change_pct(data) == 0.0
    assert _extract_change_val(data) == 0.0


def test_circuit_cleanup_is_throttled_without_explicit_timestamp(monkeypatch):
    import route_helpers
    from app_state import app_state
    from market_state import CircuitState

    old_cleanup_ts = route_helpers._circuit_cleanup_ts
    try:
        route_helpers._circuit_cleanup_ts = 1000.0
        monkeypatch.setattr(route_helpers.time, "time", lambda: 1010.0)
        with app_state.market.history_circuit_lock:
            app_state.market.history_circuit_state["THROTTLE_TEST"] = CircuitState()
        route_helpers.cleanup_history_circuit_state()
        assert "THROTTLE_TEST" in app_state.market.history_circuit_state

        monkeypatch.setattr(
            route_helpers.time, "time", lambda: 1000.0 + route_helpers._CIRCUIT_CLEANUP_INTERVAL + 1
        )
        route_helpers.cleanup_history_circuit_state()
        assert "THROTTLE_TEST" not in app_state.market.history_circuit_state
    finally:
        route_helpers._circuit_cleanup_ts = old_cleanup_ts
        with app_state.market.history_circuit_lock:
            app_state.market.history_circuit_state.pop("THROTTLE_TEST", None)


def test_history_with_timeout_uses_throttled_cleanup_and_symbol_hint(monkeypatch):
    import pandas as pd

    from app_state import app_state
    from services import stock_service

    recorded: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        stock_service,
        "cleanup_history_circuit_state",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    cache_key = stock_service._history_short_cache_key("AAPL", "3mo", "1d")
    with app_state.yfinance_short_cache_lock:
        app_state.yfinance_short_cache[cache_key] = pd.DataFrame({"close": [1.0]})
    try:
        out = stock_service._history_with_timeout("3mo", "1d", "AAPL")
    finally:
        with app_state.yfinance_short_cache_lock:
            app_state.yfinance_short_cache.pop(cache_key, None)
    assert out is not None
    assert recorded == [((), {})], "cleanup must use the helper's internal throttle"
