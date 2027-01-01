"""E2E flow: watchlist CRUD -> encrypted persistence -> reload -> API/UI payloads.

Drives the real Flask stack end to end: HTTP mutation handlers, the encrypted
``user_stocks.json`` store on disk, a forced reload, the public ``/api/stocks``
envelope, the CSRF-protected portfolio snapshot, validation/error matrices
(404/400/413/405/500/503), persist-failure rollbacks, concurrent double
submits, payload-size/special-character boundaries and UTC wire timestamps.
"""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from app import app
from app_state import app_state
from constants import MAX_JSON_SIZE
from error_codes import ErrorCode
from routes.system import observe as observe_module
from tests.integration_e2e.e2e_support import (
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_error_envelope,
    assert_ok_envelope,
    holding,
    json_request,
    mute_portfolio_side_effects,
    mute_watchlist_side_effects,
    post_json,
    read_user_stocks_bytes,
    reload_user_stocks,
    seed_market_cache,
    strict_json,
)
from utils.storage import UserStocksPersistError

PRIVATE_PORTFOLIO_FIELDS = (
    "shares",
    "avg_price",
    "avg_fx_rate",
    "portfolio_value",
    "portfolio_pl",
)


@pytest.fixture
def e2e_client() -> Iterator[Any]:
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as test_client:
        yield test_client


def _add(client: Any, symbol: str, name: str, market: str = "us") -> None:
    with mute_watchlist_side_effects():
        resp = post_json(client, "/api/stocks/add", {"symbol": symbol, "name": name, "market": market})
    assert_ok_envelope(resp)


def _update(client: Any, payload: dict[str, Any]) -> Any:
    with mute_portfolio_side_effects():
        return post_json(client, "/api/stocks/portfolio", payload)


def _delete(client: Any, symbol: str, market: str = "us") -> Any:
    with mute_watchlist_side_effects():
        return post_json(client, "/api/stocks/delete", {"symbol": symbol, "market": market})


def _snapshot(client: Any, *, fx: float = 150.0) -> Any:
    with patch("utils.stock_payload.get_current_usdjpy_rate", return_value=(fx, 0.0)):
        resp = client.post(
            "/api/stocks/portfolio/snapshot",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    return resp


def _rows_by_symbol(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for market in ("us", "jp", "idx"):
        for row in body["stocks"][market]:
            rows[row["symbol"]] = row
    return rows


def test_watchlist_to_snapshot_roundtrip_survives_reload_and_strips_private_fields(
    e2e_client: Any,
) -> None:
    special_name = (
        '<img src=x onerror=alert(1)> & "double" \'single\' \\slash\\ '
        "日本語 😀\nline2"
    )
    assert len(special_name) < 200

    _add(e2e_client, "W10A", special_name, "us")
    _add(e2e_client, "130a", "特殊 日本株", "jp")

    raw_store = read_user_stocks_bytes().decode("utf-8")
    envelope = json.loads(raw_store)
    assert envelope["scheme"] == "fernet"
    assert special_name not in raw_store
    assert "W10A" not in raw_store
    assert holding("us", "W10A") == special_name
    assert holding("jp", "130A.T") == "特殊 日本株"

    reload_user_stocks()
    assert holding("us", "W10A") == special_name
    assert holding("jp", "130A.T") == "特殊 日本株"

    seed_market_cache(
        {
            "us": [
                {
                    "symbol": "W10A",
                    "name": special_name,
                    "market": "us",
                    "price": 20.0,
                    "currency": "USD",
                }
            ],
            "jp": [
                {
                    "symbol": "130A.T",
                    "name": "特殊 日本株",
                    "market": "jp",
                    "price": 2500.0,
                    "currency": "JPY",
                }
            ],
            "idx": [],
        }
    )

    public_resp = e2e_client.get("/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    public_body = assert_ok_envelope(public_resp)
    assert public_body["fetching"] is False
    public_rows = _rows_by_symbol(public_body)
    assert public_rows["W10A"]["name"] == special_name
    for hidden_key in PRIVATE_PORTFOLIO_FIELDS:
        assert hidden_key not in public_rows["W10A"]

    assert_ok_envelope(
        _update(
            e2e_client,
            {
                "symbol": "W10A",
                "market": "us",
                "shares": 2,
                "avg_price": 10,
                "avg_fx_rate": 150.0,
            },
        )
    )
    assert_ok_envelope(
        _update(
            e2e_client,
            {"symbol": "130A.T", "market": "jp", "shares": 3, "avg_price": 1000},
        )
    )

    snap_resp = _snapshot(e2e_client, fx=150.0)
    snapshot = assert_ok_envelope(snap_resp)
    assert "no-store" in snap_resp.headers["Cache-Control"]
    assert "no-cache" in snap_resp.headers["Pragma"]
    snap_rows = _rows_by_symbol(snapshot)
    us_row = snap_rows["W10A"]
    assert us_row["shares"] == 2
    assert us_row["avg_price"] == 10
    assert us_row["avg_fx_rate"] == 150.0
    assert us_row["portfolio_value"] == 6000.0
    assert us_row["portfolio_pl"] == 3000.0
    jp_row = snap_rows["130A.T"]
    assert jp_row["portfolio_value"] == 7500.0
    assert jp_row["portfolio_pl"] == 4500.0
    assert "avg_fx_rate" not in jp_row

    assert_ok_envelope(_delete(e2e_client, "w10a", "us"))
    assert holding("us", "W10A") is None
    reload_user_stocks()
    assert holding("us", "W10A") is None

    bytes_after_delete = read_user_stocks_bytes()
    rev_after_delete = app_state.market.user_stocks_rev
    idempotent = _delete(e2e_client, "W10A", "us")
    assert_ok_envelope(idempotent)
    assert app_state.market.user_stocks_rev == rev_after_delete
    assert read_user_stocks_bytes() == bytes_after_delete

    post_delete_snapshot = _rows_by_symbol(
        assert_ok_envelope(_snapshot(e2e_client, fx=150.0))
    )
    # Deleting a user watchlist symbol removes its cached row entirely while
    # the other market's holdings stay intact.
    assert "W10A" not in post_delete_snapshot
    assert post_delete_snapshot["130A.T"]["shares"] == 3
    assert post_delete_snapshot["130A.T"]["portfolio_value"] == 7500.0


def test_portfolio_numeric_rounding_null_fx_and_strict_json(e2e_client: Any) -> None:
    _add(e2e_client, "CALC", "Calc", "us")
    _add(e2e_client, "130A", "JP Calc", "jp")
    _add(e2e_client, "QQQ", "IDX Calc", "idx")

    assert_ok_envelope(
        _update(
            e2e_client,
            {
                "symbol": "CALC",
                "market": "us",
                "shares": 3,
                "avg_price": 10.005,
                "avg_fx_rate": 150.125,
            },
        )
    )
    jp_update = _update(
        e2e_client,
        {
            "symbol": "130A.T",
            "market": "jp",
            "shares": 0.1,
            "avg_price": 1234.567,
            "avg_fx_rate": 150.0,
        },
    )
    jp_body = assert_ok_envelope(jp_update)
    assert any("日本株" in warning for warning in jp_body["warnings"])
    idx_update = _update(
        e2e_client,
        {
            "symbol": "QQQ",
            "market": "idx",
            "shares": 5,
            "avg_price": 100,
            "avg_fx_rate": 150.0,
        },
    )
    idx_body = assert_ok_envelope(idx_update)
    assert any("指数" in warning for warning in idx_body["warnings"])
    assert "avg_fx_rate" not in holding("jp", "130A.T")
    assert "avg_fx_rate" not in holding("idx", "QQQ")

    seed_market_cache(
        {
            "us": [
                {
                    "symbol": "CALC",
                    "name": "Calc",
                    "market": "us",
                    "price": 12.345,
                    "currency": "USD",
                }
            ],
            "jp": [
                {
                    "symbol": "130A.T",
                    "name": "JP Calc",
                    "market": "jp",
                    "price": 2345.678,
                    "currency": "JPY",
                }
            ],
            "idx": [
                {
                    "symbol": "QQQ",
                    "name": "IDX Calc",
                    "market": "idx",
                    "price": 400.0,
                    "currency": "JPY",
                }
            ],
        }
    )

    snap_resp = _snapshot(e2e_client, fx=150.125)
    raw_text = snap_resp.get_data(as_text=True)
    assert "-0.0" not in raw_text
    snapshot = assert_ok_envelope(snap_resp)
    assert strict_json(snap_resp) == snapshot
    rows = _rows_by_symbol(snapshot)

    assert rows["CALC"]["avg_fx_rate"] == 150.125
    assert rows["CALC"]["portfolio_value"] == round(3 * 12.345 * 150.125, 2) == 5559.88
    assert rows["CALC"]["portfolio_pl"] == round((12.345 - 10.005) * 3 * 150.125, 2) == 1053.88
    assert rows["130A.T"]["portfolio_value"] == round(0.1 * 2345.678, 2) == 234.57
    assert rows["130A.T"]["portfolio_pl"] == round((2345.678 - 1234.567) * 0.1, 2) == 111.11
    assert rows["QQQ"]["portfolio_value"] == 2000.0
    assert rows["QQQ"]["portfolio_pl"] == 1500.0
    assert "avg_fx_rate" not in rows["130A.T"]
    assert "avg_fx_rate" not in rows["QQQ"]

    # Flat position (price == avg_price) must serialize +0.0, never -0.0.
    assert_ok_envelope(
        _update(
            e2e_client,
            {"symbol": "CALC", "market": "us", "shares": 0.001, "avg_price": 12.345},
        )
    )
    assert holding("us", "CALC")["avg_fx_rate"] == 150.125
    flat_snap = _snapshot(e2e_client, fx=150.125)
    assert "-0.0" not in flat_snap.get_data(as_text=True)
    flat_row = _rows_by_symbol(assert_ok_envelope(flat_snap))["CALC"]
    assert flat_row["portfolio_pl"] == 0.0
    assert math.copysign(1.0, flat_row["portfolio_pl"]) == 1.0
    assert flat_row["portfolio_value"] == round(0.001 * 12.345 * 150.125, 2)

    # Explicit null clears the saved FX basis; valuation falls back to current FX.
    assert_ok_envelope(
        _update(
            e2e_client,
            {
                "symbol": "CALC",
                "market": "us",
                "shares": 1,
                "avg_price": 12.345,
                "avg_fx_rate": None,
            },
        )
    )
    assert "avg_fx_rate" not in holding("us", "CALC")
    null_snap = _rows_by_symbol(assert_ok_envelope(_snapshot(e2e_client, fx=150.125)))
    assert "avg_fx_rate" not in null_snap["CALC"]
    assert null_snap["CALC"]["portfolio_value"] == round(12.345 * 150.125, 2) == 1853.29
    assert null_snap["CALC"]["portfolio_pl"] == 0.0


def test_validation_error_matrix_500_503_timeouts_and_persist_rollback(e2e_client: Any) -> None:
    _add(e2e_client, "ERR1", "Err One", "us")
    assert_ok_envelope(
        _update(
            e2e_client,
            {"symbol": "ERR1", "market": "us", "shares": 2, "avg_price": 10, "avg_fx_rate": 150.0},
        )
    )
    baseline_holding = dict(holding("us", "ERR1"))
    baseline_bytes = read_user_stocks_bytes()
    baseline_rev = app_state.market.user_stocks_rev

    not_found = _update(
        e2e_client,
        {"symbol": "UNKNOWN404", "market": "us", "shares": 1, "avg_price": 1},
    )
    not_found_body = assert_error_envelope(
        not_found, status=404, error_code=ErrorCode.SYMBOL_NOT_FOUND
    )
    assert "watch list" in not_found_body["details"]["reason"]

    missing_symbol = post_json(e2e_client, "/api/stocks/portfolio", {})
    missing_body = assert_error_envelope(
        missing_symbol, status=400, error_code=ErrorCode.MISSING_REQUIRED_FIELD
    )
    assert missing_body["details"]["fields"] == ["symbol"]

    missing_shares = post_json(
        e2e_client, "/api/stocks/portfolio", {"symbol": "ERR1", "market": "us"}
    )
    shares_body = assert_error_envelope(
        missing_shares, status=400, error_code=ErrorCode.MISSING_REQUIRED_FIELD
    )
    assert shares_body["details"]["fields"] == ["shares"]

    null_cases = [
        (
            {"symbol": None, "market": "us", "shares": 1, "avg_price": 1},
            ["symbol"],
        ),
        (
            {"symbol": "ERR1", "market": None, "shares": 1, "avg_price": 1},
            ["symbol"],
        ),
        (
            {"symbol": "ERR1", "market": "us", "shares": None, "avg_price": 1},
            ["shares"],
        ),
        (
            {"symbol": "ERR1", "market": "us", "shares": 1, "avg_price": None},
            ["avg_price"],
        ),
    ]
    for payload, expected_fields in null_cases:
        resp = post_json(e2e_client, "/api/stocks/portfolio", payload)
        body = assert_error_envelope(
            resp, status=400, error_code=ErrorCode.MISSING_REQUIRED_FIELD
        )
        assert body["details"]["fields"] == expected_fields

    validation_cases = [
        (
            '{"symbol":"ERR1","market":"us","shares":-1,"avg_price":10}',
            "shares must be >= 0",
        ),
        (
            '{"symbol":"ERR1","market":"us","shares":1,"avg_price":10,"avg_fx_rate":0}',
            "avg_fx_rateは正の数値である必要があります",
        ),
        (
            '{"symbol":"ERR1","market":"us","shares":1,"avg_price":10,"avg_fx_rate":"abc"}',
            "avg_fx_rate must be a number",
        ),
        (
            '{"symbol":"ERR1","market":"us","shares":true,"avg_price":10}',
            "shares must be a number",
        ),
        (
            '{"symbol":"ERR1","market":"us","shares":NaN,"avg_price":10}',
            "shares must be finite",
        ),
        (
            '{"symbol":"ERR1","market":"us","shares":1e309,"avg_price":10}',
            "shares must be finite",
        ),
        (
            '{"symbol":"ERR1","market":"us","shares":1000000001,"avg_price":10}',
            "shares must be <= 1000000000",
        ),
    ]
    for raw_body, expected_reason in validation_cases:
        resp = json_request(
            e2e_client, "POST", "/api/stocks/portfolio", raw_body=raw_body
        )
        body = assert_error_envelope(resp, status=400, error_code=ErrorCode.INVALID_INPUT)
        assert body["details"]["reason"] == expected_reason

    # A legacy/corrupted JP entry without the .T suffix must be rejected with
    # INVALID_MARKET (not 404/500) and the stored value must be preserved.
    with app_state.market.user_stocks_lock:
        app_state.market.user_jp["BADJ"] = {"name": "Bad JP", "shares": 1, "avg_price": 2}
    mismatch = _update(
        e2e_client,
        {"symbol": "BADJ", "market": "jp", "shares": 1, "avg_price": 10},
    )
    mismatch_body = assert_error_envelope(
        mismatch, status=400, error_code=ErrorCode.INVALID_MARKET
    )
    assert "market/symbol mismatch" in mismatch_body["details"]["reason"]
    assert holding("jp", "BADJ") == {"name": "Bad JP", "shares": 1, "avg_price": 2}
    with app_state.market.user_stocks_lock:
        app_state.market.user_jp.pop("BADJ", None)

    bad_symbol = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add",
        {"symbol": "a b", "name": "x", "market": "us"},
    )
    assert_error_envelope(bad_symbol, status=400, error_code=ErrorCode.INVALID_SYMBOL)

    oversized = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add",
        raw_body="x" * (MAX_JSON_SIZE + 1),
    )
    assert_error_envelope(oversized, status=413, error_code=ErrorCode.PAYLOAD_TOO_LARGE)

    wrong_method = e2e_client.put(
        "/api/stocks/add", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    assert_error_envelope(wrong_method, status=405, error_code=ErrorCode.METHOD_NOT_ALLOWED)
    allow_header = wrong_method.headers.get("Allow", "")
    assert "POST" in allow_header and "OPTIONS" in allow_header

    with patch(
        "routes.stocks.views._parse_json_request",
        side_effect=RuntimeError("secret-stack-Traceback-boom"),
    ):
        crashed = post_json(
            e2e_client, "/api/stocks/add", {"symbol": "CRASH1", "name": "x", "market": "us"}
        )
    assert_error_envelope(crashed, status=500, error_code=ErrorCode.INTERNAL_SERVER_ERROR)
    crash_text = crashed.get_data(as_text=True)
    for leaked in ("secret-stack-Traceback-boom", "RuntimeError", "Traceback"):
        assert leaked not in crash_text

    # Persist-failure rollback: add, delete and portfolio all return 503 and restore state.
    with mute_watchlist_side_effects(), patch(
        "routes.stocks.views.save_user_stocks",
        side_effect=UserStocksPersistError("disk full"),
    ):
        add_failed = post_json(
            e2e_client, "/api/stocks/add", {"symbol": "ROLL1", "name": "Roll", "market": "us"}
        )
    add_fail_body = assert_error_envelope(add_failed, status=503, error_code=ErrorCode.FILE_ERROR)
    assert add_fail_body["details"]["reason"]
    assert holding("us", "ROLL1") is None
    assert read_user_stocks_bytes() == baseline_bytes
    assert app_state.market.user_stocks_rev == baseline_rev

    with mute_watchlist_side_effects(), patch(
        "routes.stocks.views.save_user_stocks",
        side_effect=UserStocksPersistError("disk full"),
    ):
        delete_failed = post_json(
            e2e_client, "/api/stocks/delete", {"symbol": "ERR1", "market": "us"}
        )
    assert_error_envelope(delete_failed, status=503, error_code=ErrorCode.FILE_ERROR)
    assert holding("us", "ERR1") == baseline_holding
    assert read_user_stocks_bytes() == baseline_bytes
    assert app_state.market.user_stocks_rev == baseline_rev

    with mute_portfolio_side_effects(), patch(
        "routes.stocks.portfolio.save_user_stocks",
        side_effect=UserStocksPersistError("disk full"),
    ):
        pf_failed = post_json(
            e2e_client,
            "/api/stocks/portfolio",
            {"symbol": "ERR1", "market": "us", "shares": 9, "avg_price": 99, "avg_fx_rate": 1.0},
        )
    pf_fail_body = assert_error_envelope(pf_failed, status=503, error_code=ErrorCode.FILE_ERROR)
    assert "ポートフォリオ" in pf_fail_body["details"]["reason"]
    assert holding("us", "ERR1") == baseline_holding
    assert read_user_stocks_bytes() == baseline_bytes
    assert app_state.market.user_stocks_rev == baseline_rev
    reload_user_stocks()
    assert holding("us", "ERR1") == baseline_holding
    assert holding("us", "ROLL1") is None

    with patch(
        "routes.stocks.quotes.resolve_stocks_for_response",
        side_effect=TimeoutError("upstream-secret-timeout"),
    ):
        timed_out = e2e_client.get("/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    timeout_body = assert_error_envelope(
        timed_out, status=503, error_code=ErrorCode.TIMEOUT_ERROR
    )
    assert "upstream-secret-timeout" not in timed_out.get_data(as_text=True)
    assert timeout_body["details"]["reason"] is None

    with patch(
        "routes.stocks.portfolio.resolve_stocks_for_response",
        side_effect=TimeoutError("snapshot-secret-timeout"),
    ):
        snap_timeout = e2e_client.post(
            "/api/stocks/portfolio/snapshot",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    assert_error_envelope(snap_timeout, status=503, error_code=ErrorCode.TIMEOUT_ERROR)
    assert "snapshot-secret-timeout" not in snap_timeout.get_data(as_text=True)


def _run_concurrently(workers: list[Any]) -> list[Any]:
    barrier = threading.Barrier(len(workers))
    results: list[Any] = [None] * len(workers)
    errors: list[BaseException] = []

    def runner(index: int, worker: Any) -> None:
        try:
            with app.test_client() as client:
                barrier.wait(timeout=10)
                results[index] = worker(client)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=runner, args=(i, worker)) for i, worker in enumerate(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in threads)
    return results


def test_concurrent_double_submit_serializes_and_preserves_consistency(e2e_client: Any) -> None:
    rev_before_add = app_state.market.user_stocks_rev

    def add_worker(tag: str) -> Any:
        def run(client: Any) -> tuple[int, dict[str, Any]]:
            resp = post_json(
                client,
                "/api/stocks/add",
                {"symbol": "RACE1", "name": f"Race {tag}", "market": "us"},
            )
            return resp.status_code, resp.get_json()

        return run

    with mute_watchlist_side_effects():
        add_results = _run_concurrently([add_worker("A"), add_worker("B")])
    statuses = sorted(status for status, _ in add_results)
    assert statuses == [200, 400]
    winner = next(body for status, body in add_results if status == 200)
    loser = next(body for status, body in add_results if status == 400)
    assert winner["ok"] is True
    assert loser["error_code"] == int(ErrorCode.INVALID_INPUT)
    assert loser["details"]["reason"] == "既に追加済み"
    stored_name = holding("us", "RACE1")
    assert stored_name in {"Race A", "Race B"}
    assert app_state.market.user_stocks_rev == rev_before_add + 1
    reload_user_stocks()
    assert holding("us", "RACE1") == stored_name

    rev_after_add = app_state.market.user_stocks_rev

    def delete_worker(client: Any) -> tuple[int, dict[str, Any]]:
        resp = post_json(client, "/api/stocks/delete", {"symbol": "RACE1", "market": "us"})
        return resp.status_code, resp.get_json()

    with mute_watchlist_side_effects():
        delete_results = _run_concurrently([delete_worker, delete_worker])
    assert [status for status, _ in delete_results] == [200, 200]
    assert all(body["ok"] is True for _, body in delete_results)
    assert holding("us", "RACE1") is None
    assert app_state.market.user_stocks_rev == rev_after_add + 1
    reload_user_stocks()
    assert holding("us", "RACE1") is None

    _add(e2e_client, "RACE2", "Race Two", "us")
    rev_before_pf_updates = app_state.market.user_stocks_rev
    payloads = {
        "A": {"symbol": "RACE2", "market": "us", "shares": 1.5, "avg_price": 10, "avg_fx_rate": 150.0},
        "B": {"symbol": "RACE2", "market": "us", "shares": 2.5, "avg_price": 20, "avg_fx_rate": 151.0},
    }

    def pf_worker(tag: str) -> Any:
        def run(client: Any) -> tuple[int, dict[str, Any]]:
            resp = post_json(client, "/api/stocks/portfolio", payloads[tag])
            return resp.status_code, resp.get_json()

        return run

    with mute_portfolio_side_effects():
        pf_results = _run_concurrently([pf_worker("A"), pf_worker("B")])
    assert [status for status, _ in pf_results] == [200, 200]
    assert all(body["ok"] is True for _, body in pf_results)
    final_holding = holding("us", "RACE2")
    assert final_holding in (
        {"name": "Race Two", "shares": 1.5, "avg_price": 10, "avg_fx_rate": 150.0},
        {"name": "Race Two", "shares": 2.5, "avg_price": 20, "avg_fx_rate": 151.0},
    )
    assert app_state.market.user_stocks_rev == rev_before_pf_updates + 2
    reload_user_stocks()
    assert holding("us", "RACE2") == final_holding


def test_payload_size_special_characters_surrogates_and_name_boundary(e2e_client: Any) -> None:
    base = json.dumps({"symbol": "MAXB", "name": "Max Body", "market": "us"})
    padding = MAX_JSON_SIZE - len(base.encode("utf-8"))
    assert padding > 0
    exact_body = base[:-1] + " " * padding + "}"
    assert len(exact_body.encode("utf-8")) == MAX_JSON_SIZE
    with mute_watchlist_side_effects():
        exact_resp = json_request(
            e2e_client, "POST", "/api/stocks/add", raw_body=exact_body
        )
    assert_ok_envelope(exact_resp)
    assert holding("us", "MAXB") == "Max Body"

    with mute_watchlist_side_effects():
        over_resp = json_request(
            e2e_client, "POST", "/api/stocks/add", raw_body=exact_body + " "
        )
    assert_error_envelope(over_resp, status=413, error_code=ErrorCode.PAYLOAD_TOO_LARGE)

    exact_name = "株😀" * 100
    assert len(exact_name) == 200
    _add(e2e_client, "NAME200", exact_name, "us")
    reload_user_stocks()
    assert holding("us", "NAME200") == exact_name

    store_before_reject = read_user_stocks_bytes()
    with mute_watchlist_side_effects():
        too_long = post_json(
            e2e_client,
            "/api/stocks/add",
            {"symbol": "NAME201", "name": "a" * 201, "market": "us"},
        )
    too_long_body = assert_error_envelope(
        too_long, status=400, error_code=ErrorCode.UNSAFE_INPUT
    )
    assert "200" in too_long_body["details"]["reason"]
    assert holding("us", "NAME201") is None
    assert read_user_stocks_bytes() == store_before_reject

    with mute_watchlist_side_effects():
        null_name = post_json(
            e2e_client,
            "/api/stocks/add",
            {"symbol": "NULLNAME", "name": None, "market": "us"},
        )
    null_name_body = assert_error_envelope(
        null_name, status=400, error_code=ErrorCode.MISSING_REQUIRED_FIELD
    )
    assert null_name_body["details"]["fields"] == ["name"]
    assert holding("us", "NULLNAME") is None

    surrogate = json_request(
        e2e_client,
        "POST",
        "/api/stocks/add",
        raw_body='{"symbol":"SUR1","name":"\\ud800","market":"us"}',
    )
    assert_error_envelope(surrogate, status=400, error_code=ErrorCode.MALFORMED_INPUT)
    assert holding("us", "SUR1") is None

    with mute_watchlist_side_effects():
        xss_symbol = post_json(
            e2e_client,
            "/api/stocks/add",
            {"symbol": "<script>", "name": "x", "market": "us"},
        )
    assert_error_envelope(xss_symbol, status=400, error_code=ErrorCode.INVALID_SYMBOL)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        fixed = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
        return fixed if tz is not None else fixed.replace(tzinfo=None)


def test_datetime_timezone_empty_snapshot_and_health_contract(
    e2e_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_snap_resp = e2e_client.post(
        "/api/stocks/portfolio/snapshot",
        headers=ORIGIN_HEADERS,
        environ_base=LOOPBACK_ENV,
    )
    empty_snap = assert_ok_envelope(empty_snap_resp)
    assert empty_snap["stocks"] == {"us": [], "jp": [], "idx": []}
    assert strict_json(empty_snap_resp) == empty_snap

    empty_stocks_resp = e2e_client.get(
        "/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    empty_stocks = assert_ok_envelope(empty_stocks_resp)
    assert empty_stocks["fetching"] is True
    assert empty_stocks["stocks"] == {"us": [], "jp": [], "idx": []}
    assert empty_stocks["indices"] == {}

    monkeypatch.setattr(observe_module, "datetime", _FixedDatetime)
    monkeypatch.setattr(app_state.market, "is_yf_rate_limited", lambda: True)
    monkeypatch.setattr(app_state.market, "get_yf_rate_limit_until", lambda: 1700000000.0)

    health_resp = e2e_client.get(
        "/api/health", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    health = assert_ok_envelope(health_resp)
    assert health["timestamp"] == "2027-01-01T00:00:00+00:00"
    assert health["yfinance_rate_limit_until"] == "2023-11-14T22:13:20+00:00"
    assert health["is_yfinance_rate_limited"] is True
    assert health["bootstrap_skipped"] is True
    assert health["ready"] is False
    assert datetime.fromisoformat(health["timestamp"]).tzinfo is UTC
    assert datetime.fromisoformat(health["yfinance_rate_limit_until"]).tzinfo is UTC

    stocks_resp = e2e_client.get(
        "/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV
    )
    stocks_body = assert_ok_envelope(stocks_resp)
    assert stocks_body["is_yfinance_rate_limited"] is True
    assert stocks_body["yfinance_rate_limit_until"] == "2023-11-14T22:13:20+00:00"
    assert strict_json(stocks_resp) == stocks_body
