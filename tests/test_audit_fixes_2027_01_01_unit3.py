"""Regression tests for Unit 3 (AI streaming, realtime engine liveness, stock provider, fallback, AI tools)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from bs4 import BeautifulSoup

from services import ai_service
from services.fallback_provider import _extract_yahoo_jp_price
from services.stock.provider import YFinanceProvider


def test_stream_mistral_chat_converts_unexpected_exception_to_error_event(monkeypatch) -> None:
    """Non-communication exceptions inside stream_mistral_chat must yield an error event."""
    monkeypatch.setattr(ai_service, "is_preview_api_key", lambda _k: False)
    monkeypatch.setattr(ai_service, "is_openai_provider", lambda: False)
    monkeypatch.setattr(ai_service, "_resolve_agents_target", lambda: (False, ""))
    monkeypatch.setattr(ai_service, "_get_mistral_model_name", lambda: "mistral-small-2603")

    class _BoomClient:
        class _Chat:
            def stream(self, **kwargs):
                raise RuntimeError("unexpected sdk internal failure")

        chat = _Chat()

    monkeypatch.setattr(ai_service, "_get_mistral_client", lambda _key: _BoomClient())

    events = list(
        ai_service.stream_mistral_chat(
            "test-api-key",
            [{"role": "user", "content": "hello"}],
            _skip_semaphore=True,
        )
    )
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert events[0]["status_code"] == 500


def test_stream_mistral_chat_disables_agents_when_tool_history_present(monkeypatch) -> None:
    """stream_mistral_chat must bypass Agents API when messages contain tool history."""
    monkeypatch.setattr(ai_service, "is_preview_api_key", lambda _k: False)
    monkeypatch.setattr(ai_service, "is_openai_provider", lambda: False)
    monkeypatch.setattr(ai_service, "_get_mistral_model_name", lambda: "mistral-small-2603")

    resolve_called = []
    monkeypatch.setattr(
        ai_service,
        "_resolve_agents_target",
        lambda: (resolve_called.append(True), (True, "ag_test_123"))[1],
    )

    class _EmptyClient:
        class _Chat:
            def stream(self, **kwargs):
                return iter(())

        chat = _Chat()

    monkeypatch.setattr(ai_service, "_get_mistral_client", lambda _key: _EmptyClient())

    messages = [
        {"role": "user", "content": "price of AAPL?"},
        {"role": "tool", "name": "get_stock_quote", "content": '{"price": 200}'},
    ]
    events = list(
        ai_service.stream_mistral_chat("test-api-key", messages, _skip_semaphore=True)
    )
    assert resolve_called == []
    assert any(ev.get("type") == "done" for ev in events)


def test_df_to_records_serializes_non_json_types_cleanly() -> None:
    """_df_to_records must convert Timedelta/bytes objects to JSON-serializable strings."""
    df = pd.DataFrame(
        {
            "duration": [pd.Timedelta(days=2)],
            "raw_bytes": [b"abc"],
            "label": ["ok"],
        }
    )
    records = YFinanceProvider()._df_to_records(df)
    assert len(records) == 1
    dumped = json.dumps(records, allow_nan=False)
    assert "ok" in dumped
    assert isinstance(records[0]["duration"], str)
    assert isinstance(records[0]["raw_bytes"], str)


def test_extract_yahoo_jp_price_unwraps_dict_and_ignores_bool() -> None:
    """__NEXT_DATA__ price dict must unwrap value/raw/fmt and ignore boolean/non-numeric."""
    html_dict = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"priceData":{"price":{"id":1,"value":"2,540.5"}}}}}'
        "</script></html>"
    )
    soup_dict = BeautifulSoup(html_dict, "html.parser")
    assert _extract_yahoo_jp_price(soup_dict, html_dict) == "2,540.5"

    html_bool = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"priceData":{"price":true}}}}'
        '</script><span data-testid="stock-price">3,210</span></html>'
    )
    soup_bool = BeautifulSoup(html_bool, "html.parser")
    assert _extract_yahoo_jp_price(soup_bool, html_bool) == "3,210"


def test_ai_tools_quote_handles_extreme_prev_close_without_overflow(monkeypatch) -> None:
    """Extreme small prev_close must not crash _tool_get_stock_quote with OverflowError."""
    from services import ai_tools

    fake_ticker = MagicMock()
    fake_ticker.fast_info = {
        "last_price": 1e308,
        "previous_close": 1e-300,
    }
    fake_ticker._price_history = SimpleNamespace(_last_error=None)

    with (
        patch("utils.stock_payload.get_stock_info_cached", return_value={}),
        patch("utils.market_utils.safe_get_ticker", return_value=fake_ticker),
        patch("services.realtime_engine.realtime_market_engine.get_market_snapshot", return_value={}),
    ):
        res = ai_tools._tool_get_stock_quote({"symbol": "AAPL", "market": "us"})
    assert res["price"] == 1e308
    assert res["change_pct"] is None
