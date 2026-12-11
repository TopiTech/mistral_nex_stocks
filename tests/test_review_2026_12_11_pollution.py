"""C-01 regression (2026-12-11): module identity must survive the
missing-yfinance-exceptions import check.

Ordering contract: the polluting test runs first (explicitly invoked),
then the identity assertions run in the same process. If any test leaves
behind a second `services.stock_provider` / `services.stock.errors` module
object, the facade resolved through `services.stock._shim()` diverges from
the one obtained by a normal import, `_TICKER_CACHE_MAX` writes become
invisible to `YFinanceProvider.get_ticker`, and `reload()` on
`services.stock.errors` raises ImportError.
"""

from __future__ import annotations

import importlib
import sys


def test_facade_identity_and_bounds_after_missing_exceptions_check() -> None:
    # Run the previously polluting check first, in this same process.
    from tests.test_comprehensive_fixes_2026_11_28_unit3 import (
        test_stock_provider_imports_survive_missing_yfinance_exceptions,
    )

    test_stock_provider_imports_survive_missing_yfinance_exceptions()

    import services.stock.errors as errors_mod
    import services.stock_provider as facade_mod
    from services.stock import _shim

    # One identity: normal import, sys.modules entry and _shim() agree.
    assert sys.modules["services.stock_provider"] is facade_mod
    assert _shim() is facade_mod
    assert sys.modules["services.stock.errors"] is errors_mod

    # Exception classes exposed by the facade are the errors-module
    # classes (not stale sentinels from a discarded re-import).
    assert facade_mod.YFPricesMissingError is errors_mod.YFPricesMissingError
    assert facade_mod.YFTickerMissingError is errors_mod.YFTickerMissingError
    assert facade_mod.YFRateLimitError is errors_mod.YFRateLimitError

    # reload() must work: the errors module must be registered.
    importlib.reload(errors_mod)
    assert sys.modules["services.stock.errors"] is errors_mod

    # _TICKER_CACHE_MAX writes through the facade are observed by
    # YFinanceProvider.get_ticker (the exact regression: bound of 2 was
    # ignored and the cache grew to 3).
    from unittest.mock import MagicMock, patch

    from services.stock_provider import YFinanceProvider

    provider = YFinanceProvider()
    orig_max = facade_mod._TICKER_CACHE_MAX
    facade_mod._TICKER_CACHE_MAX = 2
    try:
        with patch("services.stock_provider.yf.Ticker", return_value=MagicMock()):
            provider.get_ticker("AAA")
            provider.get_ticker("BBB")
            provider.get_ticker("CCC")
        with provider._ticker_cache_lock:
            assert len(provider._ticker_cache) <= 2
            assert "AAA" not in provider._ticker_cache
    finally:
        facade_mod._TICKER_CACHE_MAX = orig_max
        provider.clear_ticker_cache()
