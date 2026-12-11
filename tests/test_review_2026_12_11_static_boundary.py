"""Regression tests for the 2026-12-11 static-boundary root-cause fixes.

Covers the duck-typing boundaries that static checkers used to type as
``object`` after ``getattr`` + ``callable`` narrowing:

- ``market_state.read_usdjpy_snapshot_from`` (``_UsdjpySnapshotSource``):
  real ``MarketDataState`` snapshots, attribute-only doubles, and
  ``MagicMock`` doubles that must keep the attribute fallback contract.
- ``session_manager.reset_yfinance_auth`` cookie-cache eviction: yfinance
  1.x ``_CookieCache`` has no ``clear()``; ``store(strategy, None)`` is the
  only eviction path and must be reached through the protocol boundary.
- ``routes.stocks.common._json_safe`` ``tolist()`` branch now narrowed by
  the ``_TolistProducer`` protocol: real NumPy arrays convert, objects
  whose ``tolist`` raises fall through, non-producers are untouched.
- ``trend_sources._read_bounded_trend_bytes`` streaming branch now narrowed
  by the ``_ChunkedResponse`` protocol: real ``requests.Response``
  subclasses stream chunk-by-chunk with the size cap enforced mid-stream,
  while mock doubles keep the non-streaming contract.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

# ---------------------------------------------------------------------------
# market_state.read_usdjpy_snapshot_from
# ---------------------------------------------------------------------------


def test_read_usdjpy_snapshot_from_real_state() -> None:
    from market_state import MarketDataState, read_usdjpy_snapshot_from

    state = MarketDataState()
    state.update_usdjpy_rate(151.25, ts=1234.5)
    assert read_usdjpy_snapshot_from(state) == (151.25, 1234.5)


def test_read_usdjpy_snapshot_from_attribute_only_double_returns_none() -> None:
    """Doubles without the snapshot method must fall through to the fallback."""
    from market_state import read_usdjpy_snapshot_from

    double = SimpleNamespace(last_usdjpy_rate=140.0, last_usdjpy_rate_ts=99.0)
    assert read_usdjpy_snapshot_from(double) is None


def test_read_usdjpy_snapshot_from_magicmock_returns_none() -> None:
    """A bare MagicMock auto-creates attributes; the protocol must not call them.

    Regression guard: ``MagicMock().get_usdjpy_rate_snapshot`` is a
    ``MagicMock`` attribute, not a method on the double itself, so the
    runtime-checkable protocol (attribute presence on the object) is False
    and the snapshot helper returns ``None`` instead of a mock tuple. This
    preserves the attribute-fallback contract existing tests rely on.
    """
    from market_state import read_usdjpy_snapshot_from

    assert read_usdjpy_snapshot_from(MagicMock()) is None


def test_read_usdjpy_snapshot_from_non_callable_attribute_returns_none() -> None:
    from market_state import read_usdjpy_snapshot_from

    double = SimpleNamespace(get_usdjpy_rate_snapshot="not-callable")
    assert read_usdjpy_snapshot_from(double) is None


def test_stock_payload_snapshot_fallback_with_double() -> None:
    """End-to-end: the stock_payload fallback still coerces bad doubles."""
    from utils.stock_payload import _read_market_usdjpy_snapshot

    fake = SimpleNamespace(last_usdjpy_rate="not-a-number", last_usdjpy_rate_ts=MagicMock())
    # _read_market_usdjpy_snapshot reads app_state.market; patch via the module.
    import utils.stock_payload as payload_mod

    original = payload_mod.app_state.market
    try:
        payload_mod.app_state.market = fake  # type: ignore[assignment]
        assert _read_market_usdjpy_snapshot() == (0.0, 0.0)
    finally:
        payload_mod.app_state.market = original


# ---------------------------------------------------------------------------
# session_manager.reset_yfinance_auth cookie-cache eviction
# ---------------------------------------------------------------------------


def test_reset_yfinance_auth_evicts_cookie_cache_via_store_none(monkeypatch) -> None:
    """Real-path regression: ``store(strategy, None)`` evicts each strategy.

    The previous code probed ``getattr(cc, "clear", None)`` first; the real
    yfinance 1.x ``_CookieCache`` has no ``clear`` attribute, so that branch
    was dead and only the ``store`` fallback ran. The protocol boundary now
    reaches ``store`` directly. This test pins all three strategy evictions
    and that no ``clear`` attribute is required.
    """
    import session_manager

    stored: list[tuple[str, object]] = []

    class _FakeCookieCache:
        # Deliberately no ``clear`` attribute: mirrors yfinance 1.x.
        def store(self, strategy, cookie):
            stored.append((strategy, cookie))

    # Patch attributes on the already-imported real modules: replacing
    # sys.modules["yfinance.cache"] alone has no effect because
    # ``import yfinance.cache as yfc`` re-binds through the parent package
    # attribute ``yfinance.cache``.
    import yfinance.cache as yfc
    import yfinance.data as yfd

    monkeypatch.setattr(yfc, "get_cookie_cache", lambda: _FakeCookieCache())
    monkeypatch.setattr(session_manager, "_notify_auth_reset_listeners", lambda: None)
    monkeypatch.setattr(yfd, "YfData", lambda: SimpleNamespace())

    session_manager.reset_yfinance_auth()

    assert stored == [("curlCffi", None), ("basic", None), ("csrf", None)]


def test_reset_yfinance_auth_initialise_fallback(monkeypatch) -> None:
    """A cache without ``store`` but with ``initialise`` reinitialises instead."""

    import session_manager

    calls: list[str] = []

    class _FakeCookieCache:
        def initialise(self):
            calls.append("initialise")

    import yfinance.cache as yfc
    import yfinance.data as yfd

    monkeypatch.setattr(yfc, "get_cookie_cache", lambda: _FakeCookieCache())
    monkeypatch.setattr(session_manager, "_notify_auth_reset_listeners", lambda: None)
    monkeypatch.setattr(yfd, "YfData", lambda: SimpleNamespace())

    session_manager.reset_yfinance_auth()

    assert calls == ["initialise"]


# ---------------------------------------------------------------------------
# routes.stocks.common._json_safe tolist branch
# ---------------------------------------------------------------------------


def test_json_safe_tolist_producer_converts() -> None:
    import numpy as np

    from routes.stocks.common import _json_safe

    assert _json_safe(np.array([1, 2, 3])) == [1, 2, 3]
    assert _json_safe(np.array([1.5, float("nan")])) == [1.5, None]


def test_json_safe_tolist_raising_falls_through() -> None:
    """A producer whose ``tolist()`` raises must not break serialization."""
    from routes.stocks.common import _json_safe

    class _RaisingProducer:
        def tolist(self):
            raise RuntimeError("boom")

    result = _json_safe(_RaisingProducer())
    # Falls through to the final str() fallback; must be a plain string.
    assert isinstance(result, str)


def test_json_safe_tool_value_tolist_producer_converts() -> None:
    """text_utils mirrors the boundary: real arrays convert, raisers fall back."""
    import numpy as np

    from utils.text_utils import json_safe_tool_value

    assert json_safe_tool_value(np.array([1, 2, 3])) == [1, 2, 3]

    class _RaisingProducer:
        def tolist(self):
            raise RuntimeError("boom")

    # Falls through past to_dict/scalar branches without raising.
    result = json_safe_tool_value(_RaisingProducer())
    assert isinstance(result, str)


def test_json_safe_non_producer_unchanged() -> None:
    from routes.stocks.common import _json_safe

    assert _json_safe({"a": [1, 2]}) == {"a": [1, 2]}
    assert _json_safe(42) == 42


# ---------------------------------------------------------------------------
# trend_sources._read_bounded_trend_bytes streaming branch
# ---------------------------------------------------------------------------


def test_read_bounded_trend_bytes_streams_real_response_subclass() -> None:
    import trend_sources

    class _StreamingResponse(requests.Response):
        def __init__(self, chunks):
            super().__init__()
            self._chunks = chunks
            self.consumed = 0

        def iter_content(self, chunk_size=1, decode_unicode=False):
            for chunk in self._chunks:
                self.consumed += 1
                yield chunk

    resp = _StreamingResponse([b"ab", b"cd", b"ef"])
    assert trend_sources._read_bounded_trend_bytes(resp) == b"abcdef"
    assert resp.consumed == 3


def test_read_bounded_trend_bytes_enforces_cap_mid_stream() -> None:
    import trend_sources

    class _StreamingResponse(requests.Response):
        def __init__(self, chunks):
            super().__init__()
            self._chunks = chunks
            self.consumed = 0

        def iter_content(self, chunk_size=1, decode_unicode=False):
            for chunk in self._chunks:
                self.consumed += 1
                yield chunk

    resp = _StreamingResponse([b"x" * 10, b"y" * 10, b"z" * 10])
    with pytest.raises(ValueError, match="exceeds size limit"):
        trend_sources._read_bounded_trend_bytes(resp, max_bytes=15)
    # Aborted as soon as the cap was exceeded: the third chunk is untouched.
    assert resp.consumed == 2


def test_read_bounded_trend_bytes_mock_double_not_streamed() -> None:
    """A spec'd MagicMock double must not be treated as a streaming response.

    ``MagicMock(spec=requests.Response)`` passes ``isinstance(...,
    requests.Response)`` and its ``iter_content`` is a callable MagicMock.
    The preserved mock exclusion (bound-method type name) keeps it on the
    non-streaming path: with a non-bytes ``content`` the helper returns
    ``None`` instead of consuming a mock iterator.
    """
    import trend_sources

    doubleresp = MagicMock(spec=requests.Response)
    assert trend_sources._read_bounded_trend_bytes(doubleresp) is None
