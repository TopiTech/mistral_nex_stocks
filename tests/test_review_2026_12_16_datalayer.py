"""Data-layer regression tests (REVIEW_FINDINGS_2026_12_16 P-05, P-08).

P-05: one symbol with unrepresentable provider data (huge int -> OverflowError)
must fold to a per-symbol None instead of aborting the whole sync batch.
P-08: fundamental sanitization must preserve list positions (JSON null for
unusable elements) instead of dropping them and shifting alignment.
"""

from __future__ import annotations

import json
import math
from typing import Any
from unittest.mock import patch

from services.stock.sanitize import _sanitize_fundamental_value, sanitize_fundamental_dict
from utils.stock_payload import build_stock_payload


def test_sanitize_list_preserves_positions_with_null_placeholders():
    out = _sanitize_fundamental_value([1, None, 2, True, 3.0])
    assert out == [1, None, 2, None, 3.0]


def test_sanitize_list_replaces_nan_inf_and_huge_int_with_null():
    huge = 10**400
    out = _sanitize_fundamental_value([math.nan, math.inf, huge, "ok"])
    assert out == [None, None, None, "ok"]


def test_sanitize_dict_still_drops_unusable_keys():
    out = sanitize_fundamental_dict({"a": 1, "b": None, "c": math.nan, "d": "x"})
    assert out == {"a": 1, "d": "x"}


def test_sanitize_nested_list_positions_preserved():
    out = _sanitize_fundamental_value({"rows": [[1, None], [None, 2]]})
    assert out == {"rows": [[1, None], [None, 2]]}
    # Strict-JSON serializable (no NaN/Inf leaks through placeholders).
    json.dumps(out, allow_nan=False)


def _sample_hist() -> Any:
    import pandas as pd

    idx = pd.to_datetime(["2026-01-01", "2026-01-02"])
    return pd.DataFrame(
        {
            "Open": [95.0, 100.0],
            "High": [101.0, 111.0],
            "Low": [90.0, 99.0],
            "Close": [100.0, 110.0],
            "Volume": [1000, 1500],
        },
        index=idx,
    )


def _exploding_float(value: Any) -> float:
    # Simulate provider data that cannot be represented as a finite float.
    raise OverflowError("int too large to convert to float")


def test_build_stock_payload_folds_overflow_error_to_none():
    from app_state import app_state

    name_or_dict: Any = {"name": "Test Inc", "shares": 1, "avg_price": 100}
    with (
        patch.object(app_state.stock_provider, "get_calendar", return_value={}),
        patch("utils.stock_payload.is_market_open", return_value=True),
        patch("utils.stock_payload.get_stock_info_cached", return_value={}),
        patch("utils.stock_payload._finite_or_none", side_effect=_exploding_float),
    ):
        result = build_stock_payload("TEST", name_or_dict, "jp", _sample_hist())
    assert result is None


def test_build_stock_payload_normal_path_still_builds():
    from app_state import app_state

    name_or_dict: Any = {"name": "Test Inc", "shares": 1, "avg_price": 100}
    with (
        patch.object(app_state.stock_provider, "get_calendar", return_value={}),
        patch("utils.stock_payload.is_market_open", return_value=True),
        patch("utils.stock_payload.get_stock_info_cached", return_value={}),
    ):
        result = build_stock_payload("TEST", name_or_dict, "jp", _sample_hist())
    assert isinstance(result, dict)
