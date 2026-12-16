"""Regression tests for 2026-12-16 comprehensive code review — Unit 7.

Covers two root-cause fixes found after Unit 6:

* Bounded/pinned HTTP response wrappers passed a server-supplied charset
  straight to ``bytes.decode``. An unknown codec raised ``LookupError`` from
  ``.text`` (and from ``_PinnedTrendResponse.json``), while normal responses
  degrade to UTF-8. All wrappers now share ``decode_http_response_text`` and
  return ``""`` for empty bodies without recursing into that helper.
* ``utils.caching.get_cached`` validated cached values on the hit path but not
  on the wait-for-fetcher path, and let an exception from the fetcher's
  ``valid_func`` escape. All paths now share one exception-safe validator.
"""

from __future__ import annotations

import json
import threading
from typing import Any
from unittest.mock import MagicMock

from services.fallback_provider import _BoundedFallbackResponse
from trend_sources import _PinnedTrendResponse
from utils import caching
from utils.http_utils import _BoundedHttpResponse


class _CachePopulatingEvent(threading.Event):
    """Event whose wait() simulates another thread publishing a cached value."""

    def __init__(self, key: str, value: Any, duration: int) -> None:
        super().__init__()
        self._key = key
        self._value = value
        self._duration = duration

    def wait(self, timeout: float | None = None) -> bool:
        del timeout
        caching._set_cached_value(self._key, self._value, self._duration)
        self.set()
        return True


def _clear_cache_bucket(duration: int, safe_key: str) -> None:
    with caching.global_cache.fetch_events_lock:
        caching.global_cache.fetch_events.pop((safe_key, duration), None)
    with caching.global_cache.cache_lock:
        caching.global_cache.caches.pop(duration, None)


def test_bounded_http_response_text_unknown_charset_and_empty_body() -> None:
    raw = MagicMock()
    raw.status_code = 200
    raw.encoding = "x-unknown-charset"
    raw.headers = {"Content-Type": "text/html; charset=x-unknown-charset"}

    bounded = _BoundedHttpResponse(raw, "<p>日本語</p>".encode())
    assert bounded.text == "<p>日本語</p>"
    # Empty content must not recurse through decode_http_response_text -> .text.
    assert _BoundedHttpResponse(raw, b"").text == ""


def test_bounded_fallback_response_text_unknown_charset_and_empty_body() -> None:
    raw = MagicMock()
    raw.status_code = 200
    raw.encoding = "x-unknown-charset"
    raw.headers = {"Content-Type": "text/html; charset=x-unknown-charset"}

    bounded = _BoundedFallbackResponse(raw, "現在値 2,500円".encode())
    assert bounded.text == "現在値 2,500円"
    assert _BoundedFallbackResponse(raw, b"").text == ""


def test_pinned_trend_response_text_and_json_unknown_charset() -> None:
    payload = {"label": "日本"}
    content = json.dumps(payload, ensure_ascii=False).encode()
    pinned = _PinnedTrendResponse(
        status_code=200,
        url="https://example.com/api",
        headers={"Content-Type": "application/json; charset=x-unknown-charset"},
        content=content,
        encoding="x-unknown-charset",
    )

    assert pinned.text == '{"label": "日本"}'
    assert pinned.json() == payload

    empty = _PinnedTrendResponse(
        status_code=200,
        url="https://example.com/api",
        headers={"Content-Type": "application/json; charset=x-unknown-charset"},
        content=b"",
        encoding="x-unknown-charset",
    )
    assert empty.text == ""


def test_get_cached_waiter_applies_validator_to_published_value() -> None:
    duration = 987654
    key = "unit7-waiter-validation"
    safe_key = caching.sanitize_cache_key(key)
    _clear_cache_bucket(duration, safe_key)
    try:
        calls: list[int] = []

        def fetch() -> dict[str, bool]:
            calls.append(1)
            return {"valid": True}

        # 1. Invalid value published by the fetcher must not be returned.
        invalid_event = _CachePopulatingEvent(key, {"valid": False}, duration)
        with caching.global_cache.fetch_events_lock:
            caching.global_cache.fetch_events[(safe_key, duration)] = invalid_event
        result = caching.get_cached(
            key,
            fetch,
            duration=duration,
            valid_func=lambda value: isinstance(value, dict) and value.get("valid") is True,
        )
        assert result is None
        assert calls == []
        assert caching._get_cached_value_if_present(key, duration) == (False, None)

        # 2. Valid value published by the fetcher is returned to the waiter.
        valid_event = _CachePopulatingEvent(key, {"valid": True}, duration)
        with caching.global_cache.fetch_events_lock:
            caching.global_cache.fetch_events[(safe_key, duration)] = valid_event
        result = caching.get_cached(
            key,
            fetch,
            duration=duration,
            valid_func=lambda value: isinstance(value, dict) and value.get("valid") is True,
        )
        assert result == {"valid": True}
        assert calls == []
    finally:
        _clear_cache_bucket(duration, safe_key)


def test_get_cached_validator_exception_on_hit_and_fetch_is_exception_safe() -> None:
    duration = 987655
    key = "unit7-validator-exception"
    safe_key = caching.sanitize_cache_key(key)
    _clear_cache_bucket(duration, safe_key)

    def broken_validator(_value: Any) -> bool:
        raise ValueError("validator failure")

    try:
        # Hit path: a raising validator is a miss and evicts the bad entry.
        caching._set_cached_value(key, {"value": "stale"}, duration)
        calls: list[int] = []

        def fetch() -> dict[str, int]:
            calls.append(len(calls) + 1)
            return {"value": len(calls)}

        fresh = caching.get_cached(key, fetch, duration=duration, valid_func=broken_validator)
        assert fresh == {"value": 1}
        assert calls == [1]
        assert caching._get_cached_value_if_present(key, duration) == (False, None)

        # Fetch path: a raising validator returns the fresh result without
        # caching it, so the next call fetches again instead of crashing.
        first = caching.get_cached(key, fetch, duration=duration, valid_func=broken_validator)
        assert first == {"value": 2}
        assert calls == [1, 2]
        assert caching._get_cached_value_if_present(key, duration) == (False, None)

        second = caching.get_cached(key, fetch, duration=duration, valid_func=lambda _v: True)
        assert second == {"value": 3}
        assert calls == [1, 2, 3]
        assert caching._get_cached_value_if_present(key, duration) == (True, {"value": 3})
    finally:
        _clear_cache_bucket(duration, safe_key)
