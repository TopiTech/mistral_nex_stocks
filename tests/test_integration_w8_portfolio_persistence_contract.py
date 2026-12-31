"""Cross-layer integration tests: portfolio API ↔ persistence ↔ snapshot/JSON.

Exercises the full HTTP → Pydantic → storage → reload → response path for
portfolio holdings: FX-field update semantics, strict JSON wire output,
rounding, numeric boundaries, raw NaN/Infinity rejection, JP market rules,
concurrent double-submit and persist-failure rollback.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import pytest

import utils.storage as storage_module
from app import app
from app_state import app_state
from constants import (
    PORTFOLIO_AVG_PRICE_MAX,
    PORTFOLIO_SHARES_MAX,
    PORTFOLIO_TOTAL_VALUE_MAX,
)
from error_codes import ErrorCode
from tests.test_support.w8_boundary import (
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_error_envelope,
    assert_ok_envelope,
    post_json,
)


@pytest.fixture
def client() -> Iterator[object]:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as test_client:
        yield test_client


@contextmanager
def _muted_watchlist_side_effects() -> Iterator[None]:
    with ExitStack() as stack:
        stack.enter_context(
            patch("routes.stocks.views.schedule_sync_all_stocks_now", return_value=False)
        )
        stack.enter_context(
            patch("routes.stocks.common._sync_realtime_symbol", return_value=None)
        )
        stack.enter_context(
            patch("routes.stocks.common._announce_watchlist_state", return_value=None)
        )
        yield


@contextmanager
def _muted_portfolio_side_effects() -> Iterator[None]:
    with ExitStack() as stack:
        stack.enter_context(
            patch("routes.stocks.portfolio.schedule_sync_all_stocks_now", return_value=False)
        )
        stack.enter_context(
            patch("routes.stocks.portfolio.announce_current_market_state", return_value=None)
        )
        stack.enter_context(
            patch("routes.stocks.portfolio.announce_real_market_state", return_value=None)
        )
        stack.enter_context(
            patch("routes.stocks.portfolio._invalidate_sse_payload_cache", return_value=None)
        )
        yield


def _add(client: object, symbol: str, name: str, market: str = "us") -> None:
    with _muted_watchlist_side_effects():
        resp = post_json(
            client,
            "/api/stocks/add",
            {"symbol": symbol, "name": name, "market": market},
        )
    assert_ok_envelope(resp)


def _update(client: object, payload: dict[str, object]) -> object:
    with _muted_portfolio_side_effects():
        return post_json(client, "/api/stocks/portfolio", payload)


def _holding(symbol: str, market: str = "us") -> object:
    with app_state.market.user_stocks_lock:
        container = {
            "us": app_state.market.user_us,
            "jp": app_state.market.user_jp,
            "idx": app_state.market.user_idx,
        }[market]
        return container.get(symbol)


def _reload() -> None:
    storage_module.load_user_stocks(force=True)


def test_fx_omit_preserves_null_clears_blank_clears_and_string_coerces(client: object) -> None:
    _add(client, "W8FX", "W8 FX")
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8FX",
                "market": "us",
                "shares": 0.1,
                "avg_price": 0.2,
                "avg_fx_rate": 150.123456789,
            },
        )
    )
    assert _holding("W8FX") == {
        "name": "W8 FX",
        "shares": 0.1,
        "avg_price": 0.2,
        "avg_fx_rate": 150.123456789,
    }
    _reload()
    assert _holding("W8FX")["avg_fx_rate"] == 150.123456789

    # Omitted avg_fx_rate must not delete the stored basis.
    assert_ok_envelope(
        _update(client, {"symbol": "W8FX", "market": "us", "shares": 0.25, "avg_price": 0.2})
    )
    assert _holding("W8FX")["avg_fx_rate"] == 150.123456789
    _reload()
    assert _holding("W8FX")["avg_fx_rate"] == 150.123456789

    # Explicit null clears it.
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8FX",
                "market": "us",
                "shares": 0.25,
                "avg_price": 0.2,
                "avg_fx_rate": None,
            },
        )
    )
    assert "avg_fx_rate" not in _holding("W8FX")
    _reload()
    assert "avg_fx_rate" not in _holding("W8FX")

    # Restore, then a whitespace-only value also clears (normalized to None).
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8FX",
                "market": "us",
                "shares": 0.25,
                "avg_price": 0.2,
                "avg_fx_rate": 150.5,
            },
        )
    )
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8FX",
                "market": "us",
                "shares": 0.25,
                "avg_price": 0.2,
                "avg_fx_rate": "   ",
            },
        )
    )
    assert "avg_fx_rate" not in _holding("W8FX")

    # Numeric strings are coerced to float and persisted as numbers.
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8FX",
                "market": "us",
                "shares": "1.5",
                "avg_price": "2.5",
                "avg_fx_rate": "150.5",
            },
        )
    )
    assert _holding("W8FX") == {
        "name": "W8 FX",
        "shares": 1.5,
        "avg_price": 2.5,
        "avg_fx_rate": 150.5,
    }
    _reload()
    assert _holding("W8FX")["avg_fx_rate"] == 150.5


def test_snapshot_rounding_strict_json_and_public_strip(client: object) -> None:
    _add(client, "W8SNAP", "W8 Snap")
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8SNAP",
                "market": "us",
                "shares": 0.1,
                "avg_price": 0.2,
                "avg_fx_rate": 150.5,
            },
        )
    )
    app_state.market.current_stocks_cache = {
        "us": [
            {
                "symbol": "W8SNAP",
                "name": "W8 Snap",
                "market": "us",
                "price": 10.0,
                "currency": "USD",
                "shares": 999,
                "avg_price": 999,
                "avg_fx_rate": 999,
                "portfolio_value": 999,
                "portfolio_pl": 999,
            }
        ],
        "jp": [],
        "idx": [],
    }
    with (
        patch("utils.stock_payload.get_current_usdjpy_rate", return_value=(150.5, 0.0)),
        patch("routes.stocks.quotes.resolve_indices_for_response", return_value={}),
    ):
        public_resp = client.get("/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    public_body = assert_ok_envelope(public_resp)
    public_row = public_body["stocks"]["us"][0]
    for hidden_key in ("shares", "avg_price", "avg_fx_rate", "portfolio_value", "portfolio_pl"):
        assert hidden_key not in public_row

    with patch("utils.stock_payload.get_current_usdjpy_rate", return_value=(150.5, 0.0)):
        snap_resp = client.post(
            "/api/stocks/portfolio/snapshot",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    assert "no-store" in snap_resp.headers["Cache-Control"]
    snap_body = assert_ok_envelope(snap_resp)
    snap_row = snap_body["stocks"]["us"][0]
    assert snap_row["shares"] == 0.1
    assert snap_row["avg_price"] == 0.2
    assert snap_row["avg_fx_rate"] == 150.5
    assert snap_row["portfolio_value"] == 150.5
    assert snap_row["portfolio_pl"] == 147.49

    # Break-even rounds to a positive 0.0, never the "-0.0" spelling.
    assert_ok_envelope(
        _update(
            client,
            {"symbol": "W8SNAP", "market": "us", "shares": 0.1, "avg_price": 10.0},
        )
    )
    with patch("utils.stock_payload.get_current_usdjpy_rate", return_value=(150.5, 0.0)):
        even_resp = client.post(
            "/api/stocks/portfolio/snapshot",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    even_body = assert_ok_envelope(even_resp)
    assert even_body["stocks"]["us"][0]["portfolio_pl"] == 0.0
    assert "-0.0" not in even_resp.get_data(as_text=True)


def test_zero_and_total_value_boundaries_with_overflow_rejection(client: object) -> None:
    _add(client, "W8BND", "W8 Bound")
    assert_ok_envelope(
        _update(client, {"symbol": "W8BND", "market": "us", "shares": 0, "avg_price": 0})
    )
    assert _holding("W8BND")["shares"] == 0.0
    assert _holding("W8BND")["avg_price"] == 0.0
    _reload()
    assert _holding("W8BND")["shares"] == 0.0

    at_limit_price = PORTFOLIO_TOTAL_VALUE_MAX / PORTFOLIO_SHARES_MAX
    assert at_limit_price == 1000.0
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8BND",
                "market": "us",
                "shares": PORTFOLIO_SHARES_MAX,
                "avg_price": at_limit_price,
            },
        )
    )
    assert _holding("W8BND")["shares"] == float(PORTFOLIO_SHARES_MAX)
    _reload()
    previous = dict(_holding("W8BND"))

    over_total = _update(
        client,
        {
            "symbol": "W8BND",
            "market": "us",
            "shares": PORTFOLIO_SHARES_MAX,
            "avg_price": at_limit_price + 0.01,
        },
    )
    over_body = assert_error_envelope(over_total, status=400, error_code=ErrorCode.INVALID_INPUT)
    assert f"{PORTFOLIO_TOTAL_VALUE_MAX:,}" in over_body["details"]["reason"]
    assert _holding("W8BND") == previous

    over_shares = _update(
        client,
        {
            "symbol": "W8BND",
            "market": "us",
            "shares": PORTFOLIO_SHARES_MAX + 1,
            "avg_price": 1,
        },
    )
    assert_error_envelope(over_shares, status=400, error_code=ErrorCode.INVALID_INPUT)
    assert _holding("W8BND") == previous

    over_price = _update(
        client,
        {
            "symbol": "W8BND",
            "market": "us",
            "shares": 1,
            "avg_price": PORTFOLIO_AVG_PRICE_MAX + 1,
        },
    )
    assert_error_envelope(over_price, status=400, error_code=ErrorCode.INVALID_INPUT)
    assert _holding("W8BND") == previous


def test_raw_nan_and_infinity_literals_are_rejected_without_state_mutation(client: object) -> None:
    _add(client, "W8NAN", "W8 NaN")
    assert_ok_envelope(
        _update(client, {"symbol": "W8NAN", "market": "us", "shares": 2, "avg_price": 100})
    )
    before = dict(_holding("W8NAN"))
    raw_bodies = (
        '{"symbol":"W8NAN","market":"us","shares":NaN,"avg_price":100}',
        '{"symbol":"W8NAN","market":"us","shares":1e309,"avg_price":100}',
        '{"symbol":"W8NAN","market":"us","shares":2,"avg_price":Infinity}',
    )
    for raw_body in raw_bodies:
        resp = client.post(
            "/api/stocks/portfolio",
            data=raw_body,
            content_type="application/json",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        body = assert_error_envelope(resp, status=400, error_code=ErrorCode.INVALID_INPUT)
        assert "finite" in body["details"]["reason"]
        assert _holding("W8NAN") == before
    _reload()
    assert _holding("W8NAN") == before


def test_jp_portfolio_drops_fx_with_warning_and_persists(client: object) -> None:
    _add(client, "4444", "W8 JP PF", market="jp")
    resp = _update(
        client,
        {
            "symbol": "4444",
            "market": "jp",
            "shares": 10,
            "avg_price": 2500,
            "avg_fx_rate": 150,
        },
    )
    body = assert_ok_envelope(resp)
    assert isinstance(body["warnings"], list)
    assert any("avg_fx_rate" in warning for warning in body["warnings"])
    assert _holding("4444.T", "jp") == {
        "name": "W8 JP PF",
        "shares": 10.0,
        "avg_price": 2500.0,
    }
    _reload()
    assert _holding("4444.T", "jp") == {
        "name": "W8 JP PF",
        "shares": 10.0,
        "avg_price": 2500.0,
    }


def test_concurrent_updates_keep_pair_atomic_and_match_disk(client: object) -> None:
    _add(client, "W8CP", "W8 CP")
    pairs = ((1.25, 11.5), (2.5, 22.5))
    statuses: list[int] = []
    barrier = threading.Barrier(2)

    def _worker(shares: float, avg_price: float) -> None:
        worker_client = app.test_client()
        barrier.wait(timeout=10)
        resp = post_json(
            worker_client,
            "/api/stocks/portfolio",
            {
                "symbol": "W8CP",
                "market": "us",
                "shares": shares,
                "avg_price": avg_price,
            },
        )
        statuses.append(resp.status_code)

    threads = [threading.Thread(target=_worker, args=pair) for pair in pairs]
    with _muted_portfolio_side_effects():
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
    assert all(not thread.is_alive() for thread in threads)
    assert statuses == [200, 200]
    in_memory = dict(_holding("W8CP"))
    _reload()
    on_disk = dict(_holding("W8CP"))
    assert in_memory == on_disk
    assert (in_memory["shares"], in_memory["avg_price"]) in pairs
    assert in_memory["name"] == "W8 CP"


def test_persist_failure_rolls_back_to_previous_holding_with_503(client: object) -> None:
    _add(client, "W8RB", "W8 Rollback")
    assert_ok_envelope(
        _update(
            client,
            {
                "symbol": "W8RB",
                "market": "us",
                "shares": 5,
                "avg_price": 50,
                "avg_fx_rate": 140,
            },
        )
    )
    previous = dict(_holding("W8RB"))
    failure = storage_module.UserStocksPersistError("disk full secret-token-xyz")
    with (
        _muted_portfolio_side_effects(),
        patch("routes.stocks.portfolio.save_user_stocks", side_effect=failure),
    ):
        resp = post_json(
            client,
            "/api/stocks/portfolio",
            {"symbol": "W8RB", "market": "us", "shares": 10, "avg_price": 100},
        )
    err_body = assert_error_envelope(resp, status=503, error_code=ErrorCode.FILE_ERROR)
    assert err_body["ok"] is False
    assert "secret-token-xyz" not in resp.get_data(as_text=True)
    assert _holding("W8RB") == previous
    _reload()
    assert _holding("W8RB") == previous
