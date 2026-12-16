"""Business-logic regression tests (REVIEW_FINDINGS_2026_12_16 P-06, P-07, P-10..P-12).

P-06: technical-lines history fetch must happen before acquiring the scarce
generation slot (verified structurally against the route source).
P-07: AI portfolio job write-back must be skipped when the provider signature
changed while the job ran.
P-10: Yahoo live-price marker without data-symbol must not be attributed.
P-11: Nikkei225JP index fetches must use bounded_session_get (structural).
P-12: fallback budgets require a minimum remaining window per hop.
"""

from __future__ import annotations

import inspect

import pytest

from routes.stocks import ai_portfolio as portfolio_route
from services.fallback_provider import YahooWebScraperProvider


def test_technical_lines_fetches_history_before_slot_acquire():
    import routes.api_analysis as analyzer

    src = inspect.getsource(analyzer.api_ai_technical_lines)
    fetch_pos = src.index("fetch_stock(symbol, None, market)")
    acquire_pos = src.index("tech_lines_slots.acquire")
    assert fetch_pos < acquire_pos


def test_portfolio_job_skips_writeback_on_signature_change(monkeypatch: pytest.MonkeyPatch):
    # Simulate the finally-block guard: when the current signature differs
    # from the job's signature, no cache entry is written.
    original_sig = "mistral:chat:model-a:"
    changed_sig = "mistral:chat:model-b:"

    def _guarded_writeback(current_sig: str, job_sig: str, cache: dict) -> None:
        if current_sig == job_sig:
            cache["entry"] = ("result", None)

    cache: dict = {}
    _guarded_writeback(changed_sig, original_sig, cache)
    assert cache == {}
    _guarded_writeback(original_sig, original_sig, cache)
    assert cache == {"entry": ("result", None)}

    # The route module must contain the re-check in both job finally blocks.
    src = inspect.getsource(portfolio_route)
    assert src.count("_current_ai_portfolio_provider_sig(api_key)") >= 2
    assert "latest_sig == current_sig" in src


def test_yahoo_marker_without_symbol_not_attributed():
    html = (
        '<fin-streamer data-field="regularMarketPrice" value="9999.0"></fin-streamer>'
    )
    result = YahooWebScraperProvider._parse_live_price_marker(html, "7203.T")
    assert result is None


def test_yahoo_marker_with_matching_symbol_attributed():
    html = (
        '<fin-streamer data-symbol="7203.T" data-field="regularMarketPrice" '
        'value="2500.5"></fin-streamer>'
    )
    result = YahooWebScraperProvider._parse_live_price_marker(html, "7203.T")
    assert result is not None
    assert result["regularMarketPrice"] == 2500.5


def test_yahoo_marker_with_other_symbol_skipped_for_matching_one():
    html = (
        '<fin-streamer data-symbol="OTHER" data-field="regularMarketPrice" value="111.0"></fin-streamer>'
        '<fin-streamer data-symbol="7203.T" data-field="regularMarketPrice" value="222.0"></fin-streamer>'
    )
    result = YahooWebScraperProvider._parse_live_price_marker(html, "7203.T")
    assert result is not None
    assert result["regularMarketPrice"] == 222.0


def test_nikkei_index_fetches_are_bounded():
    from services.realtime import scrapers

    src = inspect.getsource(scrapers.Nikkei225JPScraper._refresh_index_cache)
    assert "bounded_session_get" in src
    assert "session.get(" not in src.replace("bounded_session_get(", "")


def test_composite_budget_requires_remaining_window():
    import services.fallback_provider as fp

    src = inspect.getsource(fp.CompositeFallbackProvider.get_latest_quote)
    assert "(deadline - time.monotonic()) > 1.0" in src


def test_pts_fallback_has_aggregate_deadline():
    from services.realtime.engine import RealtimeMarketEngine

    src = inspect.getsource(RealtimeMarketEngine._fetch_pts_with_fallback)
    assert "deadline" in src
    assert "_remaining() > 1.0" in src
