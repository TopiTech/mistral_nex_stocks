"""Regression tests for the 2026-12-29 shared-infrastructure hardening pass (w2).

Covers boundary/edge defects found in root shared modules:

* utils.validators: single-quoted LLM JSON salvage, _clean_numeric_price formats
* utils.formatting: RFC 3339 lowercase "z" UTC designator
* utils.http_utils: BOM-prefixed bodies in the bounded HTTP response helper
* utils.normalization / utils.stock_payload: negative zero and naive-timestamp UTC
* schemas.ai_portfolio: NFKC symbol normalization at the schema boundary
* utils.text_utils: falsy-but-meaningful values in log text sanitisation
* utils.tradingview_mapper: non-string ticker rows must degrade, never raise
"""

import json
import math
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from schemas.ai_portfolio import (
    AIPortfolioCopyToMyItem,
    AIPortfolioCopyToMyRequest,
    AIPortfolioItemSchema,
)
from utils.formatting import _parse_datetime_to_utc
from utils.http_utils import _BoundedHttpResponse, decode_http_response_text
from utils.market_utils import _market_state_from_metadata
from utils.normalization import _fmt, to_utc_epoch_ms
from utils.stock_payload import _build_chart_ohlc_data, _finite_or_none
from utils.text_utils import sanitize_log_text
from utils.tradingview_mapper import (
    get_internal_symbol_from_tv_symbol,
    get_tradingview_symbol_meta,
    get_tradingview_ticker_tape_symbols,
    register_ticker_exchange,
)
from utils.validators import _clean_numeric_price, extract_json_payload, normalize_analysis_result

# ---------------------------------------------------------------------------
# utils.validators — single-quoted LLM JSON salvage
# ---------------------------------------------------------------------------


def test_extract_json_payload_salvages_complete_single_quoted_json() -> None:
    """Python-dict style output must keep its fields, not collapse to {}."""
    raw = "{'recommendation': '買い', 'sentiment': '強気', 'target_price_3m': 100}"

    parsed = json.loads(extract_json_payload(raw))

    assert parsed == {"recommendation": "買い", "sentiment": "強気", "target_price_3m": 100}


def test_extract_json_payload_salvages_truncated_single_quoted_json() -> None:
    """A missing closing brace must still yield the emitted fields."""
    raw = "{'recommendation': '買い', 'target_price_3m': 100"

    parsed = json.loads(extract_json_payload(raw))

    assert parsed["recommendation"] == "買い"
    assert parsed["target_price_3m"] == 100


def test_extract_json_payload_stage4_recovers_single_quoted_fields_and_lists() -> None:
    """Stage 4 regex fallback accepts single-quoted keys, values and arrays."""
    raw = (
        "{'recommendation': '買い', 'key_catalysts': ['A', 'B'], "
        "\"target_price_3m\": 12.5, 'broken': tru}"
    )

    parsed = json.loads(extract_json_payload(raw))

    assert parsed["recommendation"] == "買い"
    assert parsed["key_catalysts"] == ["A", "B"]
    assert parsed["target_price_3m"] == 12.5


def test_extract_json_payload_progressive_salvage_does_not_return_empty_object() -> None:
    """Trimming down to "{}" must not win over a field that is still present."""
    raw = '{"recommendation": "買い", "sentiment": "強気", "broken": tru}'

    parsed = json.loads(extract_json_payload(raw))

    assert parsed["recommendation"] == "買い"
    assert parsed["sentiment"] == "強気"


def test_extract_json_payload_double_quoted_apostrophe_stays_intact() -> None:
    """Single-quote value conversion must not rewrite apostrophes inside JSON strings."""
    raw = '{"summary": "it\'s fine, \'ok\'", "recommendation": "buy"}'

    parsed = json.loads(extract_json_payload(raw))

    assert parsed == {"summary": "it's fine, 'ok'", "recommendation": "buy"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1e3", 1000.0),
        ("1.5e2", 150.0),
        (".5", 0.5),
        ("$.5", 0.5),
        ("-.5", -0.5),
        ("¥1,234.50", 1234.5),
        ("$-1,000", -1000.0),
        ("+5%", 5.0),
        ("abc", None),
        ("-", None),
    ],
)
def test_clean_numeric_price_supports_leading_dot_and_exponents(
    raw: str, expected: float | None
) -> None:
    assert _clean_numeric_price(raw) == expected


def test_normalize_analysis_result_keeps_leading_dot_target_price() -> None:
    normalized = normalize_analysis_result({"recommendation": "買い", "target_price_3m": ".5"})

    assert normalized["target_price_3m"] == 0.5


# ---------------------------------------------------------------------------
# utils.formatting — RFC 3339 lowercase UTC designator
# ---------------------------------------------------------------------------


def test_parse_datetime_accepts_lowercase_z_designator() -> None:
    expected = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)

    assert _parse_datetime_to_utc("2026-12-31T23:59:59z") == expected
    assert _parse_datetime_to_utc("2026-12-31t23:59:59Z") == expected
    assert _parse_datetime_to_utc("2026-12-31T23:59:59Z") == expected


def test_parse_datetime_non_iso_inputs_still_return_none() -> None:
    assert _parse_datetime_to_utc("garbage") is None
    assert _parse_datetime_to_utc("") is None


# ---------------------------------------------------------------------------
# utils.http_utils — BOM / UTF-16 bodies of bounded responses
# ---------------------------------------------------------------------------


def _bounded(content: bytes) -> _BoundedHttpResponse:
    raw = SimpleNamespace(headers={}, status_code=200, encoding=None)
    return _BoundedHttpResponse(raw, content)


def test_bounded_response_json_accepts_utf8_bom() -> None:
    resp = _bounded(b'\xef\xbb\xbf{"ok": true}')

    assert resp.json() == {"ok": True}
    assert resp.text == '{"ok": true}'


def test_bounded_response_json_accepts_utf16_body() -> None:
    resp = _bounded('{"ok": true, "name": "トヨタ"}'.encode("utf-16"))

    assert resp.json() == {"ok": True, "name": "トヨタ"}


def test_decode_http_response_text_strips_utf8_bom_without_charset() -> None:
    resp = SimpleNamespace(content=b"\xef\xbb\xbfhello", headers={})

    assert decode_http_response_text(resp) == "hello"


def test_decode_http_response_text_unchanged_for_plain_utf8() -> None:
    resp = SimpleNamespace(content="日本語テキスト".encode(), headers={})

    assert decode_http_response_text(resp) == "日本語テキスト"


# ---------------------------------------------------------------------------
# utils.normalization / utils.stock_payload — negative zero & UTC epoch
# ---------------------------------------------------------------------------


def test_fmt_normalizes_negative_zero() -> None:
    value = _fmt(-0.001)

    assert value == 0.0
    assert value is not None and math.copysign(1.0, value) == 1.0
    assert json.dumps({"change": value}, allow_nan=False) == '{"change": 0.0}'
    assert _fmt(-1.234) == -1.23
    assert _fmt(-0.0) == 0.0


def test_finite_or_none_normalizes_negative_zero_when_rounding() -> None:
    value = _finite_or_none(-0.0001, decimals=2)

    assert value == 0.0
    assert value is not None and math.copysign(1.0, value) == 1.0
    assert _finite_or_none(-0.0001, decimals=4) == -0.0001


def test_to_utc_epoch_ms_treats_naive_datetimes_as_utc() -> None:
    expected = 1767312000000.0  # 2026-01-02T00:00:00Z

    assert to_utc_epoch_ms(datetime.fromisoformat("2026-01-02")) == expected
    assert to_utc_epoch_ms(pd.Timestamp("2026-01-02")) == expected
    assert to_utc_epoch_ms(datetime.fromisoformat("2026-01-02T09:00+00:00")) == expected + 9 * 3600 * 1000
    assert to_utc_epoch_ms("not-a-timestamp") is None


def test_build_chart_ohlc_data_naive_index_uses_utc_epoch_ms() -> None:
    df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [99.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.date_range("2026-01-02", periods=1),
    )

    chart, ohlc = _build_chart_ohlc_data(df, chart_data_limit=30, ohlc_data_limit=30)

    assert chart[0]["x"] == 1767312000000.0
    assert ohlc[0]["x"] == 1767312000000


def test_build_chart_ohlc_data_tz_aware_index_value_is_unchanged() -> None:
    df = pd.DataFrame(
        {
            "Open": [100.0],
            "High": [105.0],
            "Low": [99.0],
            "Close": [102.0],
            "Volume": [1000],
        },
        index=pd.date_range("2026-01-02", periods=1, tz="UTC"),
    )

    chart, ohlc = _build_chart_ohlc_data(df, chart_data_limit=30, ohlc_data_limit=30)

    assert chart[0]["x"] == 1767312000000.0
    assert ohlc[0]["x"] == 1767312000000


# ---------------------------------------------------------------------------
# schemas.ai_portfolio — NFKC symbol normalization
# ---------------------------------------------------------------------------


def test_ai_portfolio_item_schema_normalizes_fullwidth_symbol() -> None:
    assert AIPortfolioItemSchema(symbol="ＡＡＰＬ").symbol == "AAPL"
    assert AIPortfolioItemSchema(symbol="ａａｐｌ").symbol == "AAPL"


def test_ai_portfolio_copy_item_and_request_normalize_fullwidth_symbol() -> None:
    assert AIPortfolioCopyToMyItem(symbol="ＡＡＰＬ").symbol == "AAPL"

    request = AIPortfolioCopyToMyRequest(
        items=[AIPortfolioCopyToMyItem(symbol="ＡＡＰＬ", market="us", weight_pct=10, target_price=1)]
    )

    assert [item.symbol for item in request.items] == ["AAPL"]


def test_ai_portfolio_item_schema_still_rejects_invalid_symbol() -> None:
    with pytest.raises(ValueError):
        AIPortfolioItemSchema(symbol="BAD/SYMBOL")


# ---------------------------------------------------------------------------
# utils.text_utils — falsy log values
# ---------------------------------------------------------------------------


def test_sanitize_log_text_keeps_falsy_non_null_values() -> None:
    assert sanitize_log_text(0) == "0"
    assert sanitize_log_text(False) == "False"
    assert sanitize_log_text(None) == ""
    assert sanitize_log_text("a\nb\x7fc") == "abc"


# ---------------------------------------------------------------------------
# utils.tradingview_mapper — non-string rows degrade
# ---------------------------------------------------------------------------


def test_tradingview_lookup_functions_accept_non_string_without_raising() -> None:
    assert get_tradingview_symbol_meta(123) == ("", False, None)
    assert get_tradingview_symbol_meta(None) == ("", False, None)
    assert get_internal_symbol_from_tv_symbol(None) == ""
    assert get_internal_symbol_from_tv_symbol(123) == ""
    register_ticker_exchange(123, "NYSE")  # must be a no-op, not a crash


def test_ticker_tape_skips_non_string_symbol_rows() -> None:
    tape = get_tradingview_ticker_tape_symbols(
        stocks=[{"symbol": 123}, {"symbol": "AAPL", "name": 5}],
        limit=100,
    )

    pro_names = [row["proName"] for row in tape]
    assert "NASDAQ:AAPL" in pro_names
    aapl = next(row for row in tape if row["proName"] == "NASDAQ:AAPL")
    assert aapl["title"] == "AAPL"

# ---------------------------------------------------------------------------
# utils.market_utils — overflow-safe live market-state metadata
# ---------------------------------------------------------------------------


def test_market_state_from_metadata_huge_int_period_falls_back_without_raising() -> None:
    """An out-of-float-range int in currentTradingPeriod must degrade to None."""
    meta = {
        "currentTradingPeriod": {
            "regular": {"start": 10**400, "end": 10**400},
        }
    }

    assert _market_state_from_metadata(meta) is None


def test_market_state_from_metadata_huge_timestamp_object_falls_back() -> None:
    class _HugeTimestamp:
        def timestamp(self) -> int:
            return 10**400

    meta = {
        "currentTradingPeriod": {
            "regular": {"start": _HugeTimestamp(), "end": _HugeTimestamp()},
        }
    }

    assert _market_state_from_metadata(meta) is None


def test_market_state_from_metadata_valid_period_still_reports_regular() -> None:
    with patch("utils.market_utils.time.time", return_value=1767312000.0):
        meta = {
            "currentTradingPeriod": {
                "regular": {
                    "start": 1767312000 - 60,
                    "end": 1767312000 + 60,
                }
            }
        }

        assert _market_state_from_metadata(meta) == "REGULAR"

    with patch("utils.market_utils.time.time", return_value=1767312000.0 + 120):
        closed_meta = {
            "currentTradingPeriod": {
                "regular": {"start": 1767312000 - 60, "end": 1767312000 + 60}
            }
        }

        assert _market_state_from_metadata(closed_meta) == "CLOSED"
