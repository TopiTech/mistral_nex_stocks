"""Regression tests for Phase 2 fixes (REV-05 through REV-07)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import route_helpers
from bg import common as bg_common
from routes.stocks.common import _json_safe
from services.stock.provider import YFinanceProvider
from services.stock.sanitize import sanitize_fundamental_dict
from utils.disk_cache import StockDiskCache
from utils.text_utils import json_safe_tool_value


def test_rev05_rate_limit_eviction_preserves_recently_active_buckets(monkeypatch) -> None:
    """REV-05 / S4-04: Both cleanup and proactive eviction drop least-recently-active [-1] buckets."""
    with route_helpers._rate_limit_lock:
        saved_store = dict(route_helpers._rate_limit_store)
        saved_windows = dict(route_helpers._rate_limit_window_by_key)
        saved_distinct = dict(route_helpers._rate_limit_distinct_token_counts)
    try:
        with route_helpers._rate_limit_lock:
            route_helpers._rate_limit_store.clear()
            route_helpers._rate_limit_window_by_key.clear()
            route_helpers._rate_limit_distinct_token_counts.clear()
            route_helpers._rate_limit_store["k_active"] = [10.0, 999.0]
            route_helpers._rate_limit_store["k_idle"] = [50.0]
            route_helpers._rate_limit_store["clientA:token:tok1"] = [80.0]
            route_helpers._evict_rate_limit_store_lru(2)

            assert "k_active" in route_helpers._rate_limit_store
            assert "k_idle" not in route_helpers._rate_limit_store
            assert route_helpers._rate_limit_distinct_token_counts == {"clientA:distinct": 1}

            # Proactive eviction down to max_entries - 1 before adding a new key
            monkeypatch.setattr(route_helpers, "_RATE_LIMIT_MAX_ENTRIES", 2)
            route_helpers._rate_limit_store.clear()
            route_helpers._rate_limit_store["k1_active"] = [5.0, 500.0]
            route_helpers._rate_limit_store["k2_idle"] = [25.0]
            route_helpers._evict_rate_limit_store_lru(route_helpers._RATE_LIMIT_MAX_ENTRIES - 1)
            assert list(route_helpers._rate_limit_store.keys()) == ["k1_active"]
    finally:
        with route_helpers._rate_limit_lock:
            route_helpers._rate_limit_store.clear()
            route_helpers._rate_limit_store.update(saved_store)
            route_helpers._rate_limit_window_by_key.clear()
            route_helpers._rate_limit_window_by_key.update(saved_windows)
            route_helpers._rate_limit_distinct_token_counts.clear()
            route_helpers._rate_limit_distinct_token_counts.update(saved_distinct)


def test_rev06_disk_cache_cleanup_timestamps_updated_under_lock(tmp_path: Path) -> None:
    """REV-06: StockDiskCache.cleanup updates _last_cleanup_* while holding self._lock."""
    cache = StockDiskCache(cache_dir=tmp_path, max_entries=16, default_ttl=60)
    assert cache._last_cleanup_ts == 0.0
    assert cache._last_cleanup_mono == 0.0

    # Hold lock from another thread; cleanup lock check via _lock subclass spy
    orig_lock = cache._lock
    events: list[str] = []

    class _LockSpy:
        def __enter__(self) -> None:
            orig_lock.acquire()
            events.append("enter")

        def __exit__(self, exc_type, exc, tb) -> None:
            events.append(f"exit:ts={cache._last_cleanup_ts > 0}:mono={cache._last_cleanup_mono > 0}")
            orig_lock.release()

    cache._lock = _LockSpy()  # type: ignore[assignment]
    cache.cleanup()
    assert events == ["enter", "exit:ts=True:mono=True"]


def test_rev06_dead_cal_lookup_and_sse_payload_cache_removed() -> None:
    """REV-06: build_stock_payload omits cal_* lookup and _sse_payload_cache stays empty."""
    from utils.stock_payload import build_stock_payload

    queried_keys: list[str] = []
    hist = pd.DataFrame(
        {"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [1000]},
        index=pd.to_datetime(["2026-01-02"]),
    )
    with patch("utils.caching._get_cached_value", side_effect=lambda k, *_a, **_kw: queried_keys.append(k)):
        payload = build_stock_payload("AAPL", "Apple Inc.", "us", hist)

    assert payload is not None
    assert payload.get("next_earnings") is None
    assert not any(str(k).startswith("cal_") for k in queried_keys)

    # Also invoke _raw_announce_current_market_state to confirm _sse_payload_cache stays empty
    orig_cache = bg_common._sse_payload_cache
    bg_common._raw_announce_current_market_state()
    assert orig_cache == ""
    assert bg_common._sse_payload_cache == ""


def test_rev07_finite_checks_and_analyst_targets_sanitization() -> None:
    """REV-07: _is_finite_value rejects bool/non-numeric/overflow ints & targets use sanitize."""
    assert YFinanceProvider._is_finite_value(True) is False
    assert YFinanceProvider._is_finite_value(False) is False
    assert YFinanceProvider._is_finite_value("123") is False
    assert YFinanceProvider._is_finite_value(object()) is False
    assert YFinanceProvider._is_finite_value(None) is False
    assert YFinanceProvider._is_finite_value(float("nan")) is False
    assert YFinanceProvider._is_finite_value(float("inf")) is False
    assert YFinanceProvider._is_finite_value(10**400) is False
    assert YFinanceProvider._is_finite_value(Decimal("NaN")) is False
    assert YFinanceProvider._is_finite_value(Decimal("12.5")) is True
    assert YFinanceProvider._is_finite_value(42) is True

    class _DummyTicker:
        def get_analyst_price_targets(self) -> dict[str, object]:
            return {
                "mean": 155.25,
                "median": Decimal("150.5"),
                "boolTrap": True,
                "nanVal": float("nan"),
                "hugeInt": 10**400,
                "nested": {"ok": 120, "bad": float("-inf")},
            }

    provider = YFinanceProvider()
    with patch.object(provider, "get_ticker", return_value=_DummyTicker()):
        targets = provider.get_analyst_targets("AAPL")

    assert targets == {
        "mean": 155.25,
        "median": 150.5,
        "nested": {"ok": 120},
    }
    json.dumps(targets, allow_nan=False)

    # Overflow int safety across sanitizers
    sanitized = sanitize_fundamental_dict({"ok": 10, "huge": 10**400, "flag": True})
    assert sanitized == {"ok": 10}
    assert _json_safe({"ok": 10, "huge": 10**400}) == {"ok": 10, "huge": None}
    assert json_safe_tool_value({"ok": 10, "huge": 10**400}) == {"ok": 10, "huge": None}

    cal = provider._normalize_calendar_value(
        {"d": date(2026, 11, 20), "flag": True, "huge": 10**400, "dec": Decimal("5.5")}
    )
    assert cal == {"d": "2026-11-20", "flag": True, "huge": None, "dec": 5.5}

    df = pd.DataFrame({"HugeInt": [10**400], "SmallInt": [7]}, index=pd.to_datetime(["2026-01-02"]))
    records = provider._df_to_records(df, limit=1)
    assert records[0]["HugeInt"] is None
    assert records[0]["SmallInt"] == 7
