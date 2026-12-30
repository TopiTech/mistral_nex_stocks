"""Regression tests for Unit 1 (Realtime engine & SBI PTS scraper) fixes."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from services.realtime.engine import RealtimeMarketEngine
from services.realtime.scrapers import SBISecuritiesScraper


def test_realtime_engine_start_snapshots_scraper_symbols_under_lock_and_rolls_back() -> None:
    """FIX-01: start() must lock yahoojp_scraper.lock when snapshotting symbols and roll back on error."""
    engine = RealtimeMarketEngine()
    engine.tv_client = MagicMock()
    engine.yahoojp_scraper = MagicMock()
    engine.yahoojp_scraper.thread = None
    engine.yahoojp_scraper.symbols = {"7203.T", "6758.T"}

    lock_acquired = []

    class _TrackingLock:
        def __init__(self) -> None:
            self._lock = threading.Lock()

        def __enter__(self) -> None:
            self._lock.acquire()
            lock_acquired.append("enter")

        def __exit__(self, *_args: object) -> None:
            lock_acquired.append("exit")
            self._lock.release()

    engine.yahoojp_scraper.lock = _TrackingLock()

    with patch.object(engine, "_pts_worker_loop", return_value=None):
        engine.start()
        try:
            assert lock_acquired == ["enter", "exit"]
            assert ("jp", "7203.T") in engine._registration_tokens
            assert ("jp", "6758.T") in engine._registration_tokens
            assert engine.running is True
        finally:
            engine.stop()

    # Rollback path: if snapshotting symbols raises, running must be rolled back to False.
    engine2 = RealtimeMarketEngine()
    engine2.tv_client = MagicMock()
    engine2.yahoojp_scraper = MagicMock()
    engine2.yahoojp_scraper.thread = None

    class _FailingLock:
        def __enter__(self) -> None:
            raise RuntimeError("simulated lock/iteration failure")

        def __exit__(self, *_args: object) -> None:
            return None

    engine2.yahoojp_scraper.lock = _FailingLock()
    engine2.yahoojp_scraper.symbols = {"7203.T"}

    with pytest.raises(RuntimeError, match="simulated lock/iteration failure"):
        engine2.start()

    assert engine2.running is False


@pytest.mark.parametrize(
    "html,expected_price",
    [
        (
            '現在値 2,400 <span class="pts_price2">2,500</span>',
            2500.0,
        ),
        (
            '現在値 2,400 <div class="pts-price" data-col="1" tabindex="0">2,512.5</div>',
            2512.5,
        ),
        (
            '現在値 2,400 <span class="pts_kabuka_10" data-id="99">3,100</span> 19:45',
            3100.0,
        ),
    ],
)
def test_sbi_pts_scraper_ignores_digits_in_opening_tag_attributes(
    html: str, expected_price: float
) -> None:
    """FIX-02: class=... PTS matches must advance past '>' so attribute digits are never parsed as price."""
    scraper = SBISecuritiesScraper()
    with patch.object(scraper, "_fetch_page", return_value=html):
        quote = scraper.fetch_pts_quote("7203.T")
    assert quote is not None
    assert quote["price"] == expected_price
    assert quote["source"] == "sbi_pts"
