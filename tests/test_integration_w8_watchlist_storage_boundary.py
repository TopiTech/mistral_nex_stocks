"""Cross-layer integration tests: watchlist API ↔ encrypted storage ↔ reload.

W8 owns integration coverage for boundaries that existing per-layer tests do
not exercise together: real HTTP mutations through the Flask routes, real
(Fernet-enveloped) user_stocks.json writes, a forced reload from disk, and the
public/snapshot response contracts built from the reloaded state.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

import utils.storage as storage_module
from app import app
from app_state import app_state
from constants import MAX_JSON_SIZE
from error_codes import ErrorCode
from tests.test_support.w8_boundary import (
    LOOPBACK_ENV,
    ORIGIN_HEADERS,
    assert_error_envelope,
    assert_ok_envelope,
    post_json,
)

SPECIAL_NAME = '<img src=x onerror=alert(1)> & "quote" \\slash\\ \n line\U0001F600 日本語'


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


def _store_path() -> Path:
    return Path(storage_module.USER_STOCKS_FILE)


def _reload_from_disk() -> None:
    storage_module.load_user_stocks(force=True)


def _watchlist_entry(symbol: str, market: str = "us") -> object:
    with app_state.market.user_stocks_lock:
        container = {
            "us": app_state.market.user_us,
            "jp": app_state.market.user_jp,
            "idx": app_state.market.user_idx,
        }[market]
        return container.get(symbol)


def test_add_persists_encrypted_roundtrip_and_snapshot_boundary(client: object) -> None:
    with _muted_watchlist_side_effects():
        created = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "w8spec", "name": SPECIAL_NAME, "market": "us"},
        )
    assert_ok_envelope(created)

    raw_store = _store_path().read_text(encoding="utf-8")
    envelope = json.loads(raw_store)
    assert envelope["scheme"] == "fernet"
    assert SPECIAL_NAME not in raw_store
    assert "W8SPEC" not in raw_store

    _reload_from_disk()
    assert _watchlist_entry("W8SPEC") == SPECIAL_NAME

    with app_state.market.user_stocks_lock:
        app_state.market.user_us["W8SPEC"] = {
            "name": SPECIAL_NAME,
            "shares": 0.1,
            "avg_price": 0.2,
            "avg_fx_rate": 150.5,
        }
    app_state.market.current_stocks_cache = {
        "us": [
            {
                "symbol": "W8SPEC",
                "name": SPECIAL_NAME,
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
    with patch("routes.stocks.quotes.resolve_indices_for_response", return_value={}):
        public_resp = client.get("/api/stocks", headers=ORIGIN_HEADERS, environ_base=LOOPBACK_ENV)
    public_body = assert_ok_envelope(public_resp)
    public_row = public_body["stocks"]["us"][0]
    assert public_row["name"] == SPECIAL_NAME
    for hidden_key in ("shares", "avg_price", "avg_fx_rate", "portfolio_value", "portfolio_pl"):
        assert hidden_key not in public_row

    with patch("utils.stock_payload.get_current_usdjpy_rate", return_value=(150.5, 0.0)):
        snap_resp = client.post(
            "/api/stocks/portfolio/snapshot",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    snap_body = assert_ok_envelope(snap_resp)
    assert "no-store" in snap_resp.headers["Cache-Control"]
    snap_row = snap_body["stocks"]["us"][0]
    assert snap_row["shares"] == 0.1
    assert snap_row["avg_price"] == 0.2
    assert snap_row["avg_fx_rate"] == 150.5
    assert snap_row["portfolio_value"] == 150.5
    assert snap_row["portfolio_pl"] == 147.49


def test_name_length_boundary_200_accepted_and_201_rejected(client: object) -> None:
    exact_name = "株" * 100 + "\U0001F600" * 100
    assert len(exact_name) == 200
    with _muted_watchlist_side_effects():
        accepted = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "W8MAX", "name": exact_name, "market": "us"},
        )
    assert_ok_envelope(accepted)
    _reload_from_disk()
    assert _watchlist_entry("W8MAX") == exact_name

    store_before = _store_path().read_bytes()
    with _muted_watchlist_side_effects():
        rejected = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "W8OVER", "name": "a" * 201, "market": "us"},
        )
    body = assert_error_envelope(rejected, status=400, error_code=ErrorCode.UNSAFE_INPUT)
    assert "200" in body["details"]["reason"]
    assert _watchlist_entry("W8OVER") is None
    assert _store_path().read_bytes() == store_before


def test_duplicate_add_is_rejected_without_rewriting_store(client: object) -> None:
    with _muted_watchlist_side_effects():
        first = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "W8DUP", "name": "First", "market": "us"},
        )
    assert_ok_envelope(first)
    store_before = _store_path().read_bytes()

    with _muted_watchlist_side_effects():
        second = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "W8DUP", "name": "Second", "market": "us"},
        )
    body = assert_error_envelope(second, status=400, error_code=ErrorCode.INVALID_INPUT)
    assert body["details"]["reason"] == "既に追加済み"
    assert _store_path().read_bytes() == store_before
    assert _watchlist_entry("W8DUP") == "First"


def test_concurrent_double_submit_add_admits_exactly_one_winner(client: object) -> None:
    results: list[tuple[int, int]] = []
    barrier = threading.Barrier(2)

    def _worker(index: int) -> None:
        worker_client = app.test_client()
        barrier.wait(timeout=10)
        resp = post_json(
            worker_client,
            "/api/stocks/add",
            {"symbol": "W8RACE", "name": f"W8 Race {index}", "market": "us"},
        )
        results.append((index, resp.status_code))

    with _muted_watchlist_side_effects():
        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert all(not thread.is_alive() for thread in threads)

    assert sorted(status for _, status in results) == [200, 400]
    winner_index = next(index for index, status in results if status == 200)
    stored = _watchlist_entry("W8RACE")
    assert stored == f"W8 Race {winner_index}"
    _reload_from_disk()
    assert _watchlist_entry("W8RACE") == f"W8 Race {winner_index}"


def test_delete_is_idempotent_and_roundtrips_through_reload(client: object) -> None:
    with _muted_watchlist_side_effects():
        assert_ok_envelope(
            post_json(
                client,
                "/api/stocks/add",
                {"symbol": "W8DEL", "name": "W8 Delete", "market": "us"},
            )
        )
        deleted = post_json(client, "/api/stocks/delete", {"symbol": "W8DEL", "market": "us"})
    assert_ok_envelope(deleted)
    assert _watchlist_entry("W8DEL") is None
    store_after_delete = _store_path().read_bytes()

    with _muted_watchlist_side_effects():
        deleted_again = post_json(
            client, "/api/stocks/delete", {"symbol": "W8DEL", "market": "us"}
        )
    assert_ok_envelope(deleted_again)
    assert _store_path().read_bytes() == store_after_delete
    _reload_from_disk()
    assert _watchlist_entry("W8DEL") is None

    with _muted_watchlist_side_effects():
        re_added = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "W8DEL", "name": "W8 Delete Again", "market": "us"},
        )
    assert_ok_envelope(re_added)
    _reload_from_disk()
    assert _watchlist_entry("W8DEL") == "W8 Delete Again"


def test_persist_failure_rolls_back_and_leaks_no_internal_error_text(client: object) -> None:
    failure = storage_module.UserStocksPersistError("disk full secret-token-abc")
    with _muted_watchlist_side_effects():
        with patch("routes.stocks.views.save_user_stocks", side_effect=failure):
            failed_add = post_json(
                client,
                "/api/stocks/add",
                {"symbol": "W8FAIL", "name": "W8 Fail", "market": "us"},
            )
        body = assert_error_envelope(failed_add, status=503, error_code=ErrorCode.FILE_ERROR)
        assert "secret-token-abc" not in failed_add.get_data(as_text=True)
        assert "disk full" not in failed_add.get_data(as_text=True)
        assert body["ok"] is False
        assert _watchlist_entry("W8FAIL") is None

        assert_ok_envelope(
            post_json(
                client,
                "/api/stocks/add",
                {"symbol": "W8FAIL", "name": "W8 Kept", "market": "us"},
            )
        )
        with patch("routes.stocks.views.save_user_stocks", side_effect=failure):
            failed_delete = post_json(
                client, "/api/stocks/delete", {"symbol": "W8FAIL", "market": "us"}
            )
    assert_error_envelope(failed_delete, status=503, error_code=ErrorCode.FILE_ERROR)
    assert _watchlist_entry("W8FAIL") == "W8 Kept"
    _reload_from_disk()
    assert _watchlist_entry("W8FAIL") == "W8 Kept"


def test_jp_bare_code_alias_roundtrip_add_portfolio_delete(client: object) -> None:
    with _muted_watchlist_side_effects():
        added = post_json(
            client,
            "/api/stocks/add",
            {"symbol": "4444", "name": "W8 JP", "market": "jp"},
        )
    assert_ok_envelope(added)
    assert _watchlist_entry("4444.T", "jp") == "W8 JP"
    _reload_from_disk()
    assert _watchlist_entry("4444.T", "jp") == "W8 JP"

    with _muted_portfolio_side_effects():
        updated = post_json(
            client,
            "/api/stocks/portfolio",
            {
                "symbol": "4444",
                "market": "jp",
                "shares": 10,
                "avg_price": 2500,
                "avg_fx_rate": 150,
            },
        )
    update_body = assert_ok_envelope(updated)
    assert isinstance(update_body["warnings"], list)
    assert any("avg_fx_rate" in warning for warning in update_body["warnings"])
    holding = _watchlist_entry("4444.T", "jp")
    assert holding == {"name": "W8 JP", "shares": 10.0, "avg_price": 2500.0}
    _reload_from_disk()
    assert _watchlist_entry("4444.T", "jp") == holding

    with _muted_watchlist_side_effects():
        deleted = post_json(client, "/api/stocks/delete", {"symbol": "4444", "market": "jp"})
    assert_ok_envelope(deleted)
    assert _watchlist_entry("4444.T", "jp") is None
    _reload_from_disk()
    assert _watchlist_entry("4444.T", "jp") is None


def test_exact_max_json_byte_boundary_accepted_and_one_byte_over_413(client: object) -> None:
    base = {"symbol": "W8SZ", "name": "W8 Size", "market": "us", "pad": ""}
    base_json = json.dumps(base, separators=(",", ":"))
    pad_len = MAX_JSON_SIZE - len(base_json.encode("utf-8"))
    body = base_json.replace('"pad":""', '"pad":"' + "x" * pad_len + '"')
    assert len(body.encode("utf-8")) == MAX_JSON_SIZE

    with _muted_watchlist_side_effects():
        accepted = client.post(
            "/api/stocks/add",
            data=body,
            content_type="application/json",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
        rejected = client.post(
            "/api/stocks/add",
            data=body + " ",
            content_type="application/json",
            headers=ORIGIN_HEADERS,
            environ_base=LOOPBACK_ENV,
        )
    assert_ok_envelope(accepted)
    assert_error_envelope(rejected, status=413, error_code=ErrorCode.PAYLOAD_TOO_LARGE)
    assert _watchlist_entry("W8SZ") == "W8 Size"
