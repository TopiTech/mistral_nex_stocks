"""Regression tests: realtime ingestion rejects unrepresentable prices (2026-12-12).

The producer boundary must drop any quote whose price cannot be represented as
a finite positive float instead of publishing it. A huge JSON integer such as
``10**400`` is the specific case that used to slip through: ``float()`` raises
OverflowError, and the previous guard let the raw integer into the market/PTS
stores. Those stores are serialized to SSE clients, where ``json.dumps`` writes
a 401-digit numeric literal that the browser parses as ``Infinity`` (and the
frontend then ignores), so the symbol's quote could never be displayed again.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from services.realtime.engine import RealtimeMarketEngine


@pytest.fixture()
def engine() -> RealtimeMarketEngine:
    return RealtimeMarketEngine()


def _ingest_both(engine: RealtimeMarketEngine, payload: dict) -> None:
    """Feed one payload to both the ticker and the PTS ingestion paths."""
    with (
        patch("services.realtime.engine._get_yfinance_previous_close", return_value=100.0),
        patch("services.realtime.engine._get_yfinance_volume", return_value=1000.0),
    ):
        engine._handle_producer_update(dict(payload))
        engine._handle_pts_update(dict(payload))


@pytest.mark.parametrize("huge", [10**400, -(10**400), 2**1100])
def test_unrepresentable_int_price_is_rejected(engine: RealtimeMarketEngine, huge: int) -> None:
    """Ints outside IEEE-754 range never enter the market/PTS stores."""
    _ingest_both(engine, {"symbol": "AAPL", "price": huge, "change": 1.0})
    assert "AAPL" not in engine.market_store
    assert "AAPL" not in engine.pts_store


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("price", True),
        ("price", False),
        ("price", "not-a-number"),
        ("price", {"value": 1}),
        ("price", [1]),
        ("price", float("nan")),
        ("price", float("inf")),
        ("price", 0),
        ("price", -1),
    ],
)
def test_invalid_price_shapes_are_rejected(
    engine: RealtimeMarketEngine, field: str, value: object
) -> None:
    """Booleans, strings, containers, non-finite/zero/negative prices are dropped."""
    _ingest_both(engine, {"symbol": "AAPL", field: value})
    assert "AAPL" not in engine.market_store
    assert "AAPL" not in engine.pts_store


def test_valid_price_is_still_accepted_after_a_rejected_update(
    engine: RealtimeMarketEngine,
) -> None:
    """A rejected update must not wedge the producer path for that symbol."""
    with (
        patch("services.realtime.engine._get_yfinance_previous_close", return_value=100.0),
        patch("services.realtime.engine._get_yfinance_volume", return_value=1000.0),
    ):
        engine._handle_producer_update({"symbol": "AAPL", "price": 10**400})
        engine._handle_producer_update({"symbol": "AAPL", "price": 101.5})
    assert engine.market_store["AAPL"]["price"] == 101.5
    assert engine.market_store["AAPL"]["previous_close"] == 100.0
    assert engine.market_store["AAPL"]["change"] == pytest.approx(1.5, abs=1e-4)


def test_change_only_payload_without_price_is_still_accepted(
    engine: RealtimeMarketEngine,
) -> None:
    """The price guard must not reject payloads that carry change data only."""
    with patch("services.realtime.engine._get_yfinance_volume", return_value=1000.0):
        engine._handle_producer_update({"symbol": "AAPL", "change": 1.25})
    assert engine.market_store["AAPL"]["change"] == 1.25
    assert "price" not in engine.market_store["AAPL"]


def test_huge_change_with_valid_price_is_recomputed(engine: RealtimeMarketEngine) -> None:
    """An unrepresentable change never reaches the store; it is recomputed."""
    _ingest_both(
        engine,
        {"symbol": "AAPL", "price": 101.0, "change": 10**400, "change_percent": 10**400},
    )
    stored = engine.market_store["AAPL"]
    assert stored["price"] == 101.0
    # previous_close is known (patched to 100.0), so change is derived from the
    # valid price instead of trusting the unrepresentable producer value.
    assert stored["change"] == 1.0
    assert stored["change_percent"] == 1.0


def test_huge_change_without_previous_close_is_zeroed(engine: RealtimeMarketEngine) -> None:
    """With no previous close the invalid change degrades to 0.0."""
    with (
        patch("services.realtime.engine._get_yfinance_previous_close", return_value=None),
        patch("services.realtime.engine._get_yfinance_volume", return_value=None),
    ):
        engine._handle_producer_update(
            {"symbol": "AAPL", "price": 101.0, "change": 10**400, "change_percent": 10**400}
        )
    stored = engine.market_store["AAPL"]
    assert stored["price"] == 101.0
    assert stored["change"] == 0.0
    assert stored["change_percent"] == 0.0


def test_change_only_payload_with_unrepresentable_change_is_dropped(
    engine: RealtimeMarketEngine,
) -> None:
    """A payload with neither a valid price nor a valid change carries no quote."""
    engine._handle_producer_update(
        {"symbol": "AAPL", "change": 10**400, "change_percent": 10**400}
    )
    assert "AAPL" not in engine.market_store


def test_stored_payloads_stay_json_serializable(engine: RealtimeMarketEngine) -> None:
    """Every accepted payload must serialize with allow_nan=False."""
    import json

    _ingest_both(engine, {"symbol": "AAPL", "price": 12.5, "change": 0.5})
    _ingest_both(engine, {"symbol": "7203.T", "price": 2800.0, "change": 10.0})
    for payload in (
        *engine.market_store.values(),
        *engine.pts_store.values(),
    ):
        json.dumps(payload, allow_nan=False)
