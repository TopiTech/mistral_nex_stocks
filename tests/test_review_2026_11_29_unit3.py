"""Regression tests for Unit 3 (Background Workers, Sync, Real-time Engine & Trend Sources)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import trend_sources
from app_state import app_state
from bg import leader_election, sse_interpolator
from bg.sync import process as sync_process
from bg.sync import state as sync_state
from services.realtime import engine as rt_engine_mod
from services.realtime import scrapers as rt_scrapers_mod
from services.realtime import tv_client as tv_client_mod


def test_bg1_follower_warm_prunes_removed_and_syncs_current_and_target_indices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """BG-1: Follower reload prunes deleted symbols, syncs current_stocks_cache and target_indices_cache."""
    monkeypatch.setattr(sync_process, "load_user_stocks", lambda force=True: None)
    monkeypatch.setattr(sync_process, "_default_stock_names", lambda market: {})
    monkeypatch.setattr(sync_process, "_invalidate_sse_payload_cache", lambda: None)

    saved_us = dict(app_state.market.user_us)
    saved_jp = dict(app_state.market.user_jp)
    saved_idx = dict(app_state.market.user_idx)
    saved_target = app_state.market.target_stocks_cache
    saved_current = app_state.market.current_stocks_cache
    saved_cur_idx = app_state.market.current_indices_cache
    saved_tgt_idx = app_state.market.target_indices_cache
    sync_state._last_loaded_mtimes.clear()

    fake_disk = MagicMock()
    fake_disk._entry_path.side_effect = lambda key: tmp_path / f"{key}.json"
    fake_disk.get.side_effect = lambda key, ignore_ttl=True: (
        {"N225": {"price": 39500.0}}
        if key == "indices_cache"
        else ({"symbol": "AAPL", "price": 210.0} if key == "payload_AAPL_us" else None)
    )
    monkeypatch.setattr(app_state, "payload_disk_cache", fake_disk)

    try:
        with app_state.market.user_stocks_lock:
            app_state.market.user_us.clear()
            app_state.market.user_us["AAPL"] = "Apple"
            app_state.market.user_jp.clear()
            app_state.market.user_idx.clear()
        with app_state.cache.sse_data_lock:
            app_state.market.target_stocks_cache = {
                "us": [{"symbol": "AAPL", "price": 190.0}, {"symbol": "REMOVED", "price": 50.0}],
                "jp": [],
                "idx": [],
            }
            app_state.market.current_stocks_cache = {
                "us": [{"symbol": "AAPL", "price": 190.0}, {"symbol": "REMOVED", "price": 50.0}],
                "jp": [],
                "idx": [],
            }
            app_state.market.current_indices_cache = {"N225": {"price": 38000.0}}
            app_state.market.target_indices_cache = {"N225": {"price": 38000.0}}

        sync_process._warm_payload_cache_from_disk(sync_current=True)

        assert [s["symbol"] for s in app_state.market.target_stocks_cache["us"]] == ["AAPL"]
        assert [s["symbol"] for s in app_state.market.current_stocks_cache["us"]] == ["AAPL"]
        assert app_state.market.current_stocks_cache["us"][0]["price"] == 210.0
        assert app_state.market.target_indices_cache["N225"]["price"] == 39500.0
    finally:
        with app_state.market.user_stocks_lock:
            app_state.market.user_us.clear()
            app_state.market.user_us.update(saved_us)
            app_state.market.user_jp.clear()
            app_state.market.user_jp.update(saved_jp)
            app_state.market.user_idx.clear()
            app_state.market.user_idx.update(saved_idx)
        with app_state.cache.sse_data_lock:
            app_state.market.target_stocks_cache = saved_target
            app_state.market.current_stocks_cache = saved_current
            app_state.market.current_indices_cache = saved_cur_idx
            app_state.market.target_indices_cache = saved_tgt_idx


def test_bg2_realtime_engine_stop_stops_producers_before_pts_drain():
    """BG-2: stop() must call tv_client.stop() and yahoojp_scraper.stop() before PTS drain."""
    eng = rt_engine_mod.RealtimeMarketEngine()
    order: list[str] = []

    eng.tv_client = MagicMock()
    eng.tv_client.stop.side_effect = lambda: order.append("tv_stop")
    eng.yahoojp_scraper = MagicMock()
    eng.yahoojp_scraper.stop.side_effect = lambda: order.append("yjp_stop")
    eng.sbi_scraper = MagicMock()
    eng.nikkei225jp_scraper = MagicMock()
    eng.minkabu_scraper = MagicMock()

    release_thread = threading.Event()

    def fake_pts_worker():
        release_thread.wait(timeout=2.0)

    t = threading.Thread(target=fake_pts_worker, daemon=True)
    t.start()
    eng.pts_thread = t

    def fake_drain():
        order.append("pts_drain")
        release_thread.set()
        return True

    eng._drain_pts_fetch = fake_drain  # type: ignore[method-assign]
    eng._pts_fetch_tracker = lambda: MagicMock(is_set=lambda: False)  # type: ignore[method-assign]

    eng.stop()
    assert order.index("tv_stop") < order.index("pts_drain")
    assert order.index("yjp_stop") < order.index("pts_drain")


def test_bg3_advisory_lock_does_not_reuse_mismatched_mode_or_path(
    tmp_path: Path,
):
    """BG-3: _try_acquire_advisory_file_lock must not blindly reuse atomic or mismatched handle."""
    old_file = tmp_path / "old.lock"
    new_file = tmp_path / "new.lock"
    old_file.write_text("123", encoding="utf-8")

    lock_handle_calls: list[Path] = []
    with old_file.open("r+", encoding="utf-8") as fh:
        leader_election._set_leader_lock_file(fh)
        leader_election._set_leader_lock_mode("atomic", old_file)
        try:
            acquired = leader_election._try_acquire_advisory_file_lock(
                new_file, 9999, lambda f: lock_handle_calls.append(Path(f.name))
            )
            assert acquired is True
            assert fh.closed is True
            assert lock_handle_calls == [new_file]
        finally:
            cur = leader_election._get_leader_lock_file()
            if cur is not None and not cur.closed:
                cur.close()
            leader_election._set_leader_lock_file(None)


def test_bg5_fallback_scrapers_reject_non_jp_stock_codes():
    """BG-5: SBI, Nikkei225JP, and Minkabu scrapers reject path traversal / non-JP symbols."""
    sbi = rt_scrapers_mod.SBISecuritiesScraper()
    n225 = rt_scrapers_mod.Nikkei225JPScraper()
    minkabu = rt_scrapers_mod.MinkabuScraper()

    sbi_sess = MagicMock()
    n225_sess = MagicMock()
    minkabu_sess = MagicMock()
    sbi._get_session = lambda: sbi_sess  # type: ignore[method-assign]
    n225._get_session = lambda: n225_sess  # type: ignore[method-assign]
    minkabu._get_session = lambda: minkabu_sess  # type: ignore[method-assign]

    for bad in ("../etc/passwd", "7203&evil=1", "AAPL"):
        assert sbi._fetch_page(bad) is None
        assert n225.fetch_quote(bad) is None
        assert n225.fetch_pts_quote(bad) is None
        assert minkabu.fetch_quote(bad) is None

    assert sbi_sess.get.call_count == 0
    assert n225_sess.get.call_count == 0
    assert minkabu_sess.get.call_count == 0


def test_bg6_sse_interpolator_refreshes_previous_close_and_open():
    """BG-6: _interpolate_and_fluctuate_market refreshes previous_close and open fields."""
    current = [
        {"symbol": "AAPL", "price": 100.0, "previous_close": 95.0, "open": 96.0, "market": "us"}
    ]
    target = [
        {"symbol": "AAPL", "price": 110.0, "previous_close": 105.0, "open": 106.0, "market": "us"}
    ]
    updated = sse_interpolator._interpolate_and_fluctuate_market(
        target, current, is_open=False, market="us"
    )
    assert updated[0]["previous_close"] == 105.0
    assert updated[0]["open"] == 106.0


def test_bg7_and_bg8_trend_sources_deadline_and_unknown_charset(
    monkeypatch: pytest.MonkeyPatch,
):
    """BG-7 & BG-8: Unknown HTTP charset falls back to UTF-8; expired deadline aborts after lock."""
    # BG-8: unknown charset
    import requests as _requests

    real_resp = _requests.Response()
    real_resp.status_code = 200
    real_resp.encoding = "x-invalid-charset-999"
    real_resp._content = json.dumps({"ok": True}).encode("utf-8")
    real_resp._content_consumed = True
    fake_session = MagicMock()
    fake_session.get.return_value = real_resp
    monkeypatch.setattr(trend_sources, "_get_trend_session", lambda: fake_session)

    assert trend_sources._request_json("https://example.com/test.json") == {"ok": True}

    # BG-7: expired deadline after lock wait prevents pytrends network call
    client_called = False

    def spy_client(market):
        nonlocal client_called
        client_called = True
        return MagicMock()

    checks = iter([False, True])
    monkeypatch.setattr(trend_sources, "TrendReq", MagicMock())
    monkeypatch.setattr(trend_sources, "_google_trends_client", spy_client)
    monkeypatch.setattr(
        trend_sources, "_is_collection_deadline_exceeded", lambda: next(checks, True)
    )
    assert trend_sources._trend_queries_for_keyword("NVDA", "us", limit=3) == []
    assert client_called is False


def test_bg9_tv_client_unregistered_symbol_cannot_resurrect_in_market_store():
    """BG-9: TradingView update for an unregistered symbol must not resurrect in market_store."""
    eng = rt_engine_mod.RealtimeMarketEngine()
    eng.tv_client = tv_client_mod.TradingViewWSClient(on_update_callback=lambda p: None)
    eng.tv_client.add_symbol("NASDAQ:AAPL")
    eng.tv_client.remove_symbol("NASDAQ:AAPL")

    eng._handle_producer_update(
        {"symbol": "AAPL", "price": 200.0, "change": 1.0, "change_percent": 0.5, "source": "tradingview"}
    )
    assert "AAPL" not in eng.market_store
