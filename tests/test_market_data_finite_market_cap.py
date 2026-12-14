"""Derived market caps must stay finite in public JSON responses.

Each input is a valid finite float, but their product can overflow to
``inf``. Flask's default JSON provider emits ``Infinity`` for that value,
which is not valid JSON and breaks ``response.json()`` in the browser. The
market-data layer now clamps the derived metric at its single construction
site.
"""

from __future__ import annotations

import json
import math
from unittest.mock import patch

from services.market_data_service import _build_market_row, build_heatmap_payload


def test_screener_row_market_cap_is_finite_when_product_overflows() -> None:
    row = _build_market_row(
        "OVERFLOW",
        "us",
        {"price": 1e308, "sharesOutstanding": 10.0},
        "OVERFLOW",
    )

    assert math.isfinite(row["market_cap"])
    assert row["market_cap"] == 0.0
    json.dumps(row, allow_nan=False)


def test_heatmap_omits_rows_with_unrepresentable_market_cap() -> None:
    def _fetch(items, lightweight=True):
        return [{"symbol": "OVERFLOW", "price": 1e308, "sharesOutstanding": 10.0}]

    payload = build_heatmap_payload("us", ["OVERFLOW"], fetch_batch_fn=_fetch)

    assert payload["stocks"] == []
    json.dumps(payload, allow_nan=False)


def test_heatmap_keeps_a_finite_market_cap() -> None:
    def _fetch(items, lightweight=True):
        return [{"symbol": "AAPL", "price": 100.0, "sharesOutstanding": 10.0}]

    payload = build_heatmap_payload("us", ["AAPL"], fetch_batch_fn=_fetch)

    assert len(payload["stocks"]) == 1
    assert payload["stocks"][0]["market_cap"] == 1000.0
    json.dumps(payload, allow_nan=False)


def _reject_non_standard_constant(value: str) -> float:
    raise AssertionError(f"non-standard JSON constant in response: {value}")


def test_screener_mixed_market_cap_normalization_stays_finite(client) -> None:
    """``market=all`` multiplies a finite USD cap by a finite FX rate.

    The product can overflow to ``inf``. Flask's default JSON provider then
    writes ``Infinity``, which the browser's strict ``JSON.parse`` rejects for
    the whole screener response, so the normalized cap must stay finite.
    """
    from routes.stocks import views

    rows = [
        {
            "symbol": "OVERFLOW",
            "name": "Overflow Corp",
            "market": "us",
            "price": 100.0,
            "market_cap": 1e308,
            "change_percent": 1.0,
            "volume": 1,
            "sector": "Tech",
            "pe_ratio": 20.0,
        }
    ]
    with (
        patch.object(views, "require_trusted_or_admin", return_value=(True, None)),
        patch.object(
            views, "resolve_stocks_for_response", return_value={"us": [], "jp": [], "idx": []}
        ),
        patch.object(views, "build_screener_base_rows_dispatch", return_value=rows),
        patch.object(views, "build_popular_symbol_items_dispatch", return_value=[]),
        patch.object(views, "get_current_usdjpy_rate", return_value=(150.0, False)),
    ):
        resp = client.get("/api/screener?market=all&sort_by=market_cap")

    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "Infinity" not in text
    body = json.loads(text, parse_constant=_reject_non_standard_constant)
    normalized = body["stocks"][0]["market_cap_jpy"]
    assert math.isfinite(normalized)
    assert normalized == 0.0
