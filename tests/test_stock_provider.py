"""
Tests for services/stock_provider.py — retry decorator and provider abstraction.
"""

import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from services.stock_provider import (
    BaseStockProvider,
    YFinanceProvider,
    _is_yfinance_rate_limit_error,
    with_yfinance_retry,
    yf,
)


class _RateLimitError(Exception):
    """Simulates a yfinance rate limit error with 'RateLimit' in the name."""


class WithYFinanceRetryTestCase(unittest.TestCase):
    """with_yfinance_retry デコレータのテスト"""

    def test_success_first_try(self):
        """正常系: 初回で成功する場合はリトライなしで結果を返す"""
        mock_fn = MagicMock(return_value="success")

        @with_yfinance_retry(max_retries=3, base_delay=0.01, backoff_factor=1.0)
        def test_func():
            return mock_fn()

        result = test_func()
        self.assertEqual(result, "success")
        self.assertEqual(mock_fn.call_count, 1)

    def test_retry_on_timeout(self):
        """タイムアウト時にリトライし、最終的に成功する"""
        mock_fn = MagicMock()
        mock_fn.side_effect = [TimeoutError("timeout"), TimeoutError("timeout"), "success"]

        @with_yfinance_retry(max_retries=3, base_delay=0.01, backoff_factor=1.0)
        def test_func():
            return mock_fn()

        result = test_func()
        self.assertEqual(result, "success")
        self.assertEqual(mock_fn.call_count, 3)

    def test_retry_on_connection_error(self):
        """ConnectionError 時にリトライする"""
        mock_fn = MagicMock()
        mock_fn.side_effect = [ConnectionError("refused"), "ok"]

        @with_yfinance_retry(max_retries=2, base_delay=0.01, backoff_factor=1.0)
        def test_func():
            return mock_fn()

        result = test_func()
        self.assertEqual(result, "ok")
        self.assertEqual(mock_fn.call_count, 2)

    def test_raise_on_non_retriable(self):
        """リトライ不可のエラーは即座に再レイズする"""
        mock_fn = MagicMock(side_effect=ValueError("bad data"))

        @with_yfinance_retry(max_retries=2, base_delay=0.01, backoff_factor=1.0)
        def test_func():
            return mock_fn()

        with self.assertRaises(ValueError):
            test_func()
        self.assertEqual(mock_fn.call_count, 1)

    def test_retry_exhausted_raises_last_error(self):
        """全リトライを使い切った場合、最後のエラーを再レイズする"""
        mock_fn = MagicMock(side_effect=TimeoutError("persistent timeout"))

        @with_yfinance_retry(max_retries=2, base_delay=0.01, backoff_factor=1.0)
        def test_func():
            return mock_fn()

        with self.assertRaises(TimeoutError):
            test_func()
        self.assertEqual(mock_fn.call_count, 3)  # 1 initial + 2 retries

    def test_rate_limit_retry(self):
        """RateLimit エラー（クラス名に 'RateLimit' を含む）はリトライする"""
        mock_fn = MagicMock()
        mock_fn.side_effect = [
            _RateLimitError("rate limited"),
            _RateLimitError("rate limited"),
            "success",
        ]

        @with_yfinance_retry(max_retries=3, base_delay=0.01, backoff_factor=1.0)
        def test_func():
            return mock_fn()

        result = test_func()
        self.assertEqual(result, "success")
        self.assertEqual(mock_fn.call_count, 3)

    def test_decorator_without_parentheses(self):
        """@with_yfinance_retry（引数なしの直接適用）でも動作する"""
        mock_fn = MagicMock(return_value=42)

        @with_yfinance_retry
        def test_func():
            return mock_fn()

        result = test_func()
        self.assertEqual(result, 42)
        self.assertEqual(mock_fn.call_count, 1)


class YFinanceErrorDetectionTestCase(unittest.TestCase):
    """_is_yfinance_rate_limit_error の 401/402/429/439 検出テスト."""

    class _FakeResp:
        def __init__(self, code, body=None):
            self.status_code = code
            self._body = body

        def json(self):
            if self._body is None:
                raise ValueError("no json")
            return self._body

    class _FakeExc(Exception):
        def __init__(self, code=None, body=None, text=""):
            super().__init__(text)
            self.response = (
                YFinanceErrorDetectionTestCase._FakeResp(code, body) if code is not None else None
            )

    def test_detects_blocking_status_codes(self):
        """401/402/429/439 は全て検出対象。"""
        for code in (401, 402, 429, 439):
            with self.subTest(code=code):
                self.assertTrue(
                    _is_yfinance_rate_limit_error(self._FakeExc(code)),
                    f"status {code} should be detected",
                )

    def test_allows_non_blocking_status_codes(self):
        """200/500 などは検出されない。"""
        for code in (200, 404, 500):
            with self.subTest(code=code):
                self.assertFalse(
                    _is_yfinance_rate_limit_error(self._FakeExc(code)),
                    f"status {code} should NOT be detected",
                )

    def test_detects_yahoo_json_body_code(self):
        """Yahoo の JSON エラー本文内のコード (439/402) も検出する。"""
        self.assertTrue(
            _is_yfinance_rate_limit_error(
                self._FakeExc(200, {"finance": {"error": {"code": "439"}}})
            )
        )
        self.assertTrue(_is_yfinance_rate_limit_error(self._FakeExc(200, {"code": 402})))

    def test_detects_block_text_markers(self):
        """本文テキストのブロック系キーワードも検出する。"""
        for text in (
            "HTTP Error 402: Payment Required",
            "your request was denied",
            "temporarily unavailable",
        ):
            with self.subTest(text=text):
                self.assertTrue(
                    _is_yfinance_rate_limit_error(self._FakeExc(None, None, text)),
                    f"text '{text}' should be detected",
                )

    def test_detects_yfinance_yfratelimiterror(self):
        """yfinance 1.5.1 は 429 を YFRateLimitError として投げる。

        この例外は response/status_code 属性を持たず、メッセージのみである。
        型ベースの検知がないと、429 がレート制限として認識されずハンマリング
        を続けてしまう。実際の yfinance 例外型で検証する。
        """
        try:
            from yfinance.exceptions import YFRateLimitError
        except ImportError:
            self.skipTest("yfinance.exceptions.YFRateLimitError not available")
        exc = YFRateLimitError()
        # Guard: ensure the exception carries no status_code/response attr,
        # which is exactly why type-based detection is required.
        self.assertIsNone(getattr(exc, "response", None))
        self.assertTrue(_is_yfinance_rate_limit_error(exc))


class BaseStockProviderTestCase(unittest.TestCase):
    """BaseStockProvider 抽象クラスのテスト"""

    def test_cannot_instantiate_directly(self):
        """BaseStockProvider は直接インスタンス化できない"""
        with self.assertRaises(TypeError):
            BaseStockProvider()  # type: ignore[abstract]


class YFinanceProviderTestCase(unittest.TestCase):
    """YFinanceProvider のテスト（モック使用）"""

    def setUp(self):
        self.provider = YFinanceProvider()

    @patch("services.stock_provider.yf.Ticker")
    def test_get_ticker_success(self, mock_ticker):
        """get_ticker が Ticker インスタンスを返す"""
        mock_ticker.return_value = MagicMock()

        result = self.provider.get_ticker("AAPL")
        self.assertIsNotNone(result)
        mock_ticker.assert_called_once()

    @patch("services.stock_provider.yf.Ticker")
    def test_get_ticker_failure_returns_none(self, mock_ticker):
        """get_ticker がエラー時に None を返す"""
        mock_ticker.side_effect = ValueError("bad symbol")

        result = self.provider.get_ticker("INVALID")
        self.assertIsNone(result)

    @patch("services.stock_provider.yf.Ticker")
    def test_get_fast_info_returns_currency_even_without_previous_close(self, mock_ticker):
        """fast_info に previous_close がなくても currency を返す"""
        mock_ticker_instance = MagicMock()

        class FastInfo:
            currency = "USD"
            market_cap = 123456789
            exchange = "NMS"
            quote_type = "EQUITY"

        mock_ticker_instance.fast_info = FastInfo()
        mock_ticker_instance.info = {"currency": "USD"}
        mock_ticker.return_value = mock_ticker_instance

        result = self.provider.get_fast_info("AAPL")

        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["marketCap"], 123456789)
        # fast_info.exchange is normalized to the resolved TradingView prefix
        # (NMS -> NASDAQ) so it stays consistent with tv_symbol.
        self.assertEqual(result["exchange"], "NASDAQ")
        self.assertEqual(result["quoteType"], "EQUITY")
        self.assertEqual(result["symbol"], "AAPL")
        self.assertNotIn("previousClose", result)

    @patch("services.stock_provider.yf.Ticker")
    def test_get_fast_info_returns_currency_from_history_metadata(self, mock_ticker):
        """fast_info に currency がない場合、history_metadata から取得する"""
        mock_ticker_instance = MagicMock()

        class FastInfo:
            currency = None
            market_cap = 123456789
            exchange = "NMS"
            quote_type = "EQUITY"

        mock_ticker_instance.fast_info = FastInfo()
        mock_ticker_instance.history_metadata = {"currency": "EUR"}
        mock_ticker.return_value = mock_ticker_instance

        result = self.provider.get_fast_info("AAPL")

        self.assertEqual(result["currency"], "EUR")

    def test_infer_currency_from_symbol_forex_and_index(self):
        """_infer_currency_from_symbol が為替ペアや主要インデックスの通貨を正しく推測できる"""
        # Forex symbol inference
        self.assertEqual(self.provider._infer_currency_from_symbol("USDJPY=X"), "JPY")
        self.assertEqual(self.provider._infer_currency_from_symbol("EURUSD=X"), "USD")
        self.assertEqual(self.provider._infer_currency_from_symbol("AUDNZD=X"), "NZD")

        # Major indexes inference
        self.assertEqual(self.provider._infer_currency_from_symbol("^N225"), "JPY")
        self.assertEqual(self.provider._infer_currency_from_symbol("^KS11"), "KRW")
        self.assertEqual(self.provider._infer_currency_from_symbol("^HSI"), "HKD")
        self.assertEqual(self.provider._infer_currency_from_symbol("^FTSE"), "GBP")
        self.assertEqual(self.provider._infer_currency_from_symbol("^STOXX50E"), "EUR")

        # Default fallbacks
        self.assertEqual(self.provider._infer_currency_from_symbol("^GSPC"), "USD")
        self.assertEqual(self.provider._infer_currency_from_symbol("AAPL"), "USD")

    def test_search_returns_formatted_results(self):
        """search が整形された結果リストを返す"""
        mock_search_instance = MagicMock()
        mock_search_instance.quotes = [
            {"symbol": "AAPL", "shortname": "Apple Inc.", "exchange": "NMS"},
            {"symbol": "GOOGL", "shortname": "Alphabet Inc.", "exchange": "NMS"},
        ]

        with patch("services.stock_provider.yf.Search", return_value=mock_search_instance):
            results = self.provider.search("apple", max_results=5)

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["symbol"], "AAPL")
        self.assertEqual(results[1]["name"], "Alphabet Inc.")

    @patch("services.stock_provider.yf.Search")
    def test_search_with_short_query(self, mock_search):
        """短すぎるクエリでは空リストを返す"""
        results = self.provider.search("a", max_results=5)
        self.assertEqual(results, [])
        mock_search.assert_not_called()

    @patch("services.stock_provider.yf.Search")
    def test_search_forwards_normalized_limit_to_yfinance(self, mock_search):
        """Requested result count must override yfinance's default of 8."""
        mock_search.return_value.quotes = []

        self.provider.search("apple", max_results=10)

        mock_search.assert_called_once()
        kwargs = mock_search.call_args.kwargs
        self.assertEqual(kwargs["max_results"], 10)
        self.assertEqual(kwargs["news_count"], 0)

    @patch("services.stock_provider.yf.Search")
    def test_search_handles_empty_quotes(self, mock_search):
        """quotes が空の場合、空リストを返す"""
        mock_instance = MagicMock()
        mock_instance.quotes = []
        mock_search.return_value = mock_instance

        results = self.provider.search("test", max_results=5)
        self.assertEqual(results, [])

    @patch("services.stock_provider.yf.Search")
    def test_search_handles_missing_symbol(self, mock_search):
        """symbol がないアイテムをスキップする"""
        mock_instance = MagicMock()
        mock_instance.quotes = [
            {"shortname": "No Symbol", "exchange": "NMS"},
        ]
        mock_search.return_value = mock_instance

        results = self.provider.search("test", max_results=5)
        self.assertEqual(results, [])

    @patch("services.stock_provider.yf.Search")
    def test_search_skips_non_dict_quote_entries(self, mock_search):
        """Provider JSON の壊れた要素はスキップし、有効な結果を失わない"""
        mock_instance = MagicMock()
        mock_instance.quotes = [
            None,
            "not-a-dict",
            ["also", "not", "a", "dict"],
            {"symbol": "AAPL", "shortname": "Apple Inc.", "exchange": "NMS"},
        ]
        mock_search.return_value = mock_instance

        results = self.provider.search("apple", max_results=5)

        self.assertEqual([r["symbol"] for r in results], ["AAPL"])

    # --- Fallback tests (yfinance < 0.2.51) ---

    @patch.object(yf, "Search", None)  # Simulate older yfinance without Search
    def test_search_fallback_when_search_missing(self):
        """yfinance.Search が存在しない場合、フォールバックを使用する"""
        mock_response = MagicMock()
        mock_response.json.return_value = {"quotes": []}
        mock_response.raise_for_status.return_value = None
        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        with patch(
            "services.stock_provider.yf_session_manager.get_session", return_value=mock_session
        ):
            results = self.provider.search("test", max_results=5)
            self.assertEqual(results, [])

    @patch.object(yf, "Search", None)
    def test_search_fallback_calls_http_endpoint(self):
        """フォールバックが HTTP リクエストを試みる"""
        self.provider._get_market_state = MagicMock()
        mock_state = MagicMock()
        mock_state.is_yf_rate_limited.return_value = False
        self.provider._get_market_state.return_value = mock_state

        # _search_fallback が直接呼ばれることを確認 (実 HTTP はモックする)
        mock_response = MagicMock()
        mock_response.json.return_value = {"quotes": []}
        mock_response.raise_for_status.return_value = None
        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        original_fallback = self.provider._search_fallback
        with (
            patch(
                "services.stock_provider.yf_session_manager.get_session",
                return_value=mock_session,
            ),
            patch.object(
                self.provider, "_search_fallback", wraps=original_fallback
            ) as mock_fallback,
        ):
            self.provider.search("apple", max_results=5)
            mock_fallback.assert_called_once()
            mock_session.get.assert_called_once()

    def test_search_fallback_empty_quotes(self):
        """フォールバック: quotes が空の場合、空リストを返す"""
        mock_response = MagicMock()
        mock_response.json.return_value = {"quotes": []}
        mock_response.raise_for_status.return_value = None
        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        with patch(
            "services.stock_provider.yf_session_manager.get_session", return_value=mock_session
        ):
            results = self.provider._search_fallback("test", 5, MagicMock())
            self.assertEqual(results, [])

    def test_search_fallback_returns_formatted_results(self):
        """フォールバックが整形された結果リストを返す"""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "quotes": [
                {"symbol": "AAPL", "shortname": "Apple Inc.", "exchange": "NMS"},
                {"symbol": "GOOGL", "shortname": "Alphabet Inc.", "exchange": "NMS"},
            ]
        }
        mock_response.raise_for_status.return_value = None
        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        with patch(
            "services.stock_provider.yf_session_manager.get_session", return_value=mock_session
        ):
            results = self.provider._search_fallback("apple", 5, MagicMock())

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["symbol"], "AAPL")
        self.assertEqual(results[1]["name"], "Alphabet Inc.")

    def test_search_fallback_skips_missing_symbol(self):
        """フォールバック: symbol がないアイテムをスキップする"""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "quotes": [
                {"shortname": "No Symbol", "exchange": "NMS"},
            ]
        }
        mock_response.raise_for_status.return_value = None
        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        with patch(
            "services.stock_provider.yf_session_manager.get_session", return_value=mock_session
        ):
            results = self.provider._search_fallback("test", 5, MagicMock())
            self.assertEqual(results, [])

    def test_search_fallback_skips_non_dict_quote_entries(self):
        """フォールバック: 壊れた要素をスキップして有効な結果を返す"""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "quotes": [
                None,
                "not-a-dict",
                {"symbol": "AAPL", "shortname": "Apple Inc.", "exchange": "NMS"},
            ]
        }
        mock_response.raise_for_status.return_value = None
        mock_session = MagicMock()
        mock_session.get.return_value = mock_response

        with patch(
            "services.stock_provider.yf_session_manager.get_session", return_value=mock_session
        ):
            results = self.provider._search_fallback("test", 5, MagicMock())

        self.assertEqual([r["symbol"] for r in results], ["AAPL"])

    def test_search_fallback_handles_http_error(self):
        """フォールバック: HTTPエラー時に空リストを返す"""
        mock_session = MagicMock()
        mock_session.get.side_effect = ConnectionError("HTTP error")

        with patch(
            "services.stock_provider.yf_session_manager.get_session", return_value=mock_session
        ):
            results = self.provider._search_fallback("test", 5, MagicMock())
            self.assertEqual(results, [])


class ExchangeExtractionCacheGuardTestCase(unittest.TestCase):
    """R1: exchange extraction must not repeat yfinance requests once the
    TradingView exchange mapping is already cached."""

    _FAKE_SYMBOLS = ("ZZPW_A", "ZZPW_B", "ZZPW_C", "ZZPW_D")

    def setUp(self):
        from utils.tradingview_mapper import _CACHE_LOCK, _TICKER_EXCHANGE_CACHE

        self._mapper_lock = _CACHE_LOCK
        self._mapper_cache = _TICKER_EXCHANGE_CACHE
        with self._mapper_lock:
            for sym in self._FAKE_SYMBOLS:
                self._mapper_cache.pop(sym, None)

        self.provider = YFinanceProvider()
        self.provider._get_market_state = MagicMock()
        self.mock_state = MagicMock()
        self.mock_state.is_yf_rate_limited.return_value = False
        self.mock_state.yfinance_short_cache = {}
        self.mock_state.yfinance_short_cache_lock = threading.Lock()
        self.provider._get_market_state.return_value = self.mock_state

    def tearDown(self):
        with self._mapper_lock:
            for sym in self._FAKE_SYMBOLS:
                self._mapper_cache.pop(sym, None)

    @staticmethod
    def _make_hist():
        dates = pd.to_datetime(["2026-07-10", "2026-07-11"])
        return pd.DataFrame(
            {
                "Open": [100.0, 101.0],
                "High": [102.0, 103.0],
                "Low": [99.0, 100.0],
                "Close": [101.0, 102.0],
                "Volume": [1000, 1100],
            },
            index=dates,
        )

    def test_pre_warm_skips_network_lookup_when_exchange_already_cached(self):
        """Once the exchange is cached, pre-warm must not create a Ticker or
        call history_metadata/fast_info for that symbol."""
        from utils.tradingview_mapper import register_ticker_exchange

        register_ticker_exchange("ZZPW_A", "NMS")

        with patch.object(
            self.provider, "get_ticker", side_effect=AssertionError("must not be called")
        ) as mock_get_ticker:
            self.provider._pre_warm_caches_from_history(
                {"ZZPW_A": self._make_hist()}, self.mock_state
            )

        mock_get_ticker.assert_not_called()
        with self.mock_state.yfinance_short_cache_lock:
            cached_fast = self.mock_state.yfinance_short_cache.get("fastinfo_ZZPW_A")
        self.assertIsNotNone(cached_fast)
        assert isinstance(cached_fast, dict)
        # The already-known exchange is injected into the fast cache.
        self.assertEqual(cached_fast.get("exchange"), "NASDAQ")

    def test_pre_warm_extracts_exchange_from_fast_info_and_caches_it(self):
        """On a cold symbol, fast_info.exchange is used and registered so
        subsequent cycles skip the lookup entirely."""
        from utils.tradingview_mapper import is_ticker_exchange_cached

        fast_info = MagicMock()
        fast_info.exchange = "NasdaqGS"
        mock_ticker = MagicMock()
        mock_ticker.fast_info = fast_info
        mock_ticker.history_metadata = None
        mock_ticker.get_history_metadata = MagicMock(
            side_effect=AssertionError("history metadata must not be fetched")
        )

        with patch.object(self.provider, "get_ticker", return_value=mock_ticker):
            self.provider._pre_warm_caches_from_history(
                {"ZZPW_B": self._make_hist()}, self.mock_state
            )

        mock_ticker.get_history_metadata.assert_not_called()
        self.assertTrue(is_ticker_exchange_cached("ZZPW_B"))
        with self.mock_state.yfinance_short_cache_lock:
            cached_fast = self.mock_state.yfinance_short_cache.get("fastinfo_ZZPW_B")
        assert isinstance(cached_fast, dict)
        self.assertEqual(cached_fast.get("exchange"), "NASDAQ")

    def test_get_fast_info_skips_history_metadata_when_exchange_cached(self):
        """get_fast_info must not fall back to history metadata (a potential
        yfinance request) when the exchange is already registered; the cached
        prefix is used instead."""
        from utils.tradingview_mapper import register_ticker_exchange

        register_ticker_exchange("ZZPW_C", "NMS")

        class FastInfoNoExchange:
            currency = "USD"
            market_cap = 100
            exchange = None
            quote_type = "EQUITY"

        mock_ticker_instance = MagicMock()
        mock_ticker_instance.fast_info = FastInfoNoExchange()
        mock_ticker_instance.history_metadata = None
        mock_ticker_instance.get_history_metadata = MagicMock(
            side_effect=AssertionError("history metadata must not be fetched")
        )

        with patch("services.stock_provider.yf.Ticker", return_value=mock_ticker_instance):
            result = self.provider.get_fast_info("ZZPW_C")

        mock_ticker_instance.get_history_metadata.assert_not_called()
        # The cached, normalized prefix is injected without any metadata fetch.
        self.assertEqual(result.get("exchange"), "NASDAQ")

    def test_get_fast_info_falls_back_to_history_metadata_when_exchange_uncached(self):
        """Cold symbol with no fast_info.exchange still resolves the exchange
        from history metadata (single per-process network lookup)."""
        from utils.tradingview_mapper import is_ticker_exchange_cached

        class FastInfoNoExchange:
            currency = "USD"
            market_cap = 100
            exchange = None
            quote_type = "EQUITY"

        mock_ticker_instance = MagicMock()
        mock_ticker_instance.fast_info = FastInfoNoExchange()
        mock_ticker_instance.history_metadata = None
        mock_ticker_instance.get_history_metadata.return_value = {"exchangeName": "NYQ"}

        with patch("services.stock_provider.yf.Ticker", return_value=mock_ticker_instance):
            result = self.provider.get_fast_info("ZZPW_D")

        mock_ticker_instance.get_history_metadata.assert_called_once()
        self.assertEqual(result.get("exchange"), "NYSE")
        self.assertTrue(is_ticker_exchange_cached("ZZPW_D"))


class DownloadBatchRateLimitGuardTestCase(unittest.TestCase):
    """F-6: download_batch should skip parallel fallback fetches when rate-limited."""

    def setUp(self):
        self.provider = YFinanceProvider()

    def test_download_batch_skips_parallel_fetches_when_rate_limited(self):
        """When yfinance is rate-limited and batch download fails, parallel fallback fetches
        should be skipped to avoid worsening the 429 block."""
        mock_state = MagicMock()
        mock_state.is_yf_rate_limited.return_value = True

        with (
            patch.object(self.provider, "_get_market_state", return_value=mock_state),
            patch("services.stock_provider.yf.download", side_effect=Exception("batch failed")),
            patch.object(self.provider, "_fetch_single_history") as mock_fetch,
            patch("services.stock_provider.yf_session_manager") as mock_sess,
        ):
            mock_sess.get_session.return_value = MagicMock()
            self.provider.download_batch(["AAPL", "MSFT"], period="3mo")

            # _fetch_single_history should NOT be called because we're rate-limited
            mock_fetch.assert_not_called()

    def test_download_batch_parallel_fetches_when_not_rate_limited(self):
        """When not rate-limited, parallel fallback fetches should proceed normally."""
        mock_state = MagicMock()
        mock_state.is_yf_rate_limited.return_value = False
        # Need circuit_open to also return False
        mock_state.is_circuit_open.return_value = False

        with (
            patch.object(self.provider, "_get_market_state", return_value=mock_state),
            patch("services.stock_provider.yf.download", side_effect=Exception("batch failed")),
            patch.object(self.provider, "_fetch_single_history") as mock_fetch,
            patch("services.stock_provider.yf_session_manager") as mock_sess,
        ):
            mock_sess.get_session.return_value = MagicMock()
            mock_fetch.return_value = pd.DataFrame()
            self.provider.download_batch(["AAPL"], period="3mo")

            # _fetch_single_history SHOULD be called because we're not rate-limited
            mock_fetch.assert_called_once()


class SearchAndNewsLimitNormalizationTestCase(unittest.TestCase):
    """Edge-case regression tests for normalize_search_limit and YFinanceProvider limits."""

    def setUp(self):
        self.provider = YFinanceProvider()

    def test_normalize_search_limit_edge_cases(self):
        from utils.normalization import normalize_search_limit

        self.assertIsNone(normalize_search_limit(None))
        self.assertEqual(normalize_search_limit(None, default=8, max_value=20), 8)
        self.assertIsNone(normalize_search_limit(True, default=8, max_value=20))
        self.assertIsNone(normalize_search_limit(False, default=8, max_value=20))
        self.assertIsNone(normalize_search_limit(0, default=8, max_value=20))
        self.assertIsNone(normalize_search_limit(-3, default=8, max_value=20))
        self.assertIsNone(normalize_search_limit("bad", default=8, max_value=20))
        self.assertIsNone(normalize_search_limit("", default=8, max_value=20))
        self.assertIsNone(normalize_search_limit("nan", default=8, max_value=20))
        self.assertIsNone(normalize_search_limit("inf", default=8, max_value=20))
        self.assertIsNone(normalize_search_limit(object(), default=8, max_value=20))
        self.assertIsNone(normalize_search_limit(float("nan"), default=8, max_value=20))
        self.assertIsNone(normalize_search_limit(float("inf"), default=8, max_value=20))
        self.assertEqual(normalize_search_limit("10", default=8, max_value=20), 10)
        self.assertEqual(normalize_search_limit("3.9", default=8, max_value=20), 3)
        self.assertEqual(normalize_search_limit(10.0, default=8, max_value=20), 10)
        self.assertEqual(normalize_search_limit(0, min_value=0, max_value=20), 0)
        self.assertIsNone(normalize_search_limit(-1, min_value=0, max_value=20))

        class _CustomInt:
            def __int__(self):
                return 7

        self.assertEqual(normalize_search_limit(_CustomInt(), max_value=20), 7)
        self.assertEqual(normalize_search_limit(100, default=8, max_value=20), 20)

    def test_get_news_invalid_limit_skips_yfinance(self):
        mock_state = MagicMock()
        mock_state.is_yf_rate_limited.return_value = False
        mock_state.is_circuit_open.return_value = False
        with (
            patch.object(self.provider, "_get_market_state", return_value=mock_state),
            patch.object(
                self.provider, "get_ticker", side_effect=AssertionError("must not be called")
            ) as mock_get_ticker,
        ):
            for bad_limit in (0, -3, True, False, "bad", float("nan")):
                self.assertEqual(self.provider.get_news("AAPL", limit=bad_limit), [])
            mock_get_ticker.assert_not_called()

    def test_search_invalid_limit_skips_search_and_fallback(self):
        mock_state = MagicMock()
        mock_state.is_yf_rate_limited.return_value = False
        mock_state.is_circuit_open.return_value = False
        with (
            patch.object(self.provider, "_get_market_state", return_value=mock_state),
            patch.object(
                self.provider, "_search_fallback", side_effect=AssertionError("must not be called")
            ) as mock_fb,
            patch("services.stock_provider.yf") as mock_yf,
        ):
            mock_yf.Search.side_effect = AssertionError("must not be called")
            for bad_limit in (0, -3, True, False, "bad", None, float("nan")):
                self.assertEqual(self.provider.search("AAPL", max_results=bad_limit), [])
            mock_fb.assert_not_called()
            mock_yf.Search.assert_not_called()

    def test_search_fallback_validates_limit_and_clamps_to_50(self):
        mock_state = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "quotes": [{"symbol": f"SYM{i}", "shortname": f"Name {i}"} for i in range(60)]
        }
        mock_sess = MagicMock()
        mock_sess.get.return_value = mock_resp
        with patch("services.stock_provider.yf_session_manager") as mock_mgr:
            mock_mgr.get_session.return_value = mock_sess
            for bad_limit in (0, -3, True, False, "bad", None):
                self.assertEqual(
                    self.provider._search_fallback("AAPL", bad_limit, mock_state), []
                )
            mock_sess.get.assert_not_called()

            res = self.provider._search_fallback("AAPL", 100, mock_state)
            self.assertEqual(len(res), 50)
            self.assertEqual(mock_sess.get.call_args[1]["params"]["quotesCount"], 50)

    def test_derive_quote_handles_object_dtype_volume_safely(self):
        import pandas as pd

        df = pd.DataFrame(
            {
                "Open": [100.0, 102.0, 104.0],
                "High": [103.0, 105.0, 106.0],
                "Low": [99.0, 101.0, 103.0],
                "Close": [101.0, 103.0, 105.0],
                "Volume": pd.Series([5000, "bad", None], dtype=object).array,
            },
            index=pd.date_range("2025-01-01", periods=3, freq="D"),
        )
        quote = self.provider._derive_quote_from_history(df, "AAPL")
        self.assertIsNotNone(quote)
        self.assertEqual(quote["regularMarketPrice"], 105.0)
        self.assertEqual(quote["regularMarketPreviousClose"], 103.0)
        self.assertEqual(quote["regularMarketVolume"], 5000)

    def test_stock_payload_handles_object_dtype_volume_and_usdjpy_snapshot(self):
        from types import SimpleNamespace

        import pandas as pd

        from utils import stock_payload

        df = pd.DataFrame(
            {
                "Open": [100.0, 102.0],
                "High": [103.0, 105.0],
                "Low": [99.0, 101.0],
                "Close": [101.0, 104.0],
                "Volume": pd.Series([2500, None], dtype=object).array,
            },
            index=pd.date_range("2025-01-01", periods=2, freq="D"),
        )
        with patch("utils.stock_payload.get_stock_info_cached", return_value={}):
            payload = stock_payload.build_stock_payload(
                "AAPL",
                "Apple Inc.",
                "us",
                hist=df,
            )
        self.assertIsNotNone(payload)
        self.assertEqual(payload["price"], 104.0)
        self.assertEqual(payload["volume"], 2500)

        fake_market = SimpleNamespace(last_usdjpy_rate="not-a-number", last_usdjpy_rate_ts=MagicMock())
        with patch("utils.stock_payload.app_state") as mock_state:
            mock_state.market = fake_market
            self.assertEqual(stock_payload._read_market_usdjpy_snapshot(), (0.0, 0.0))

    def test_backoff_factor_tracks_runtime_env_changes(self):
        """MNS_YFINANCE_RETRY_BACKOFF_BASE changes after import/first call take effect at call time."""
        import os

        import constants
        from services.stock import retry as retry_mod

        with (
            patch.object(retry_mod, "_cached_backoff_base", None),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("MNS_YFINANCE_RETRY_BACKOFF_BASE", None)
            self.assertEqual(retry_mod._get_backoff_base_cached(), constants.YFINANCE_RETRY_BACKOFF_BASE)

            @retry_mod.with_yfinance_retry(max_retries=2, base_delay=1.0, backoff_factor=1.0)
            def flaky_fn(counter: dict[str, int]) -> str:
                counter["n"] += 1
                if counter["n"] <= 2:
                    raise TimeoutError("transient")
                return "ok"

            with (
                patch("utils.env_helpers._is_testing", return_value=False),
                patch("services.stock.retry._rate_limit_multiplier", return_value=1.0),
                patch("services.stock.retry.time.sleep") as mock_sleep,
            ):
                # First call sees default 2.0 (env unset)
                res1 = flaky_fn({"n": 0})
                self.assertEqual(res1, "ok")
                attempt1_sleep_default = mock_sleep.call_args_list[1][0][0]
                self.assertTrue(1.5 <= attempt1_sleep_default <= 2.5)

                # Update env AFTER initial call: must take effect dynamically without restart
                mock_sleep.reset_mock()
                os.environ["MNS_YFINANCE_RETRY_BACKOFF_BASE"] = "6.0"
                self.assertEqual(retry_mod._get_backoff_base_cached(), 6.0)
                res2 = flaky_fn({"n": 0})
                self.assertEqual(res2, "ok")
                attempt1_sleep_updated = mock_sleep.call_args_list[1][0][0]
                self.assertTrue(4.5 <= attempt1_sleep_updated <= 7.5)

                # Out-of-range env clamps to [1.0, 30.0]; invalid falls back cleanly; unset reverts
                os.environ["MNS_YFINANCE_RETRY_BACKOFF_BASE"] = "99.0"
                self.assertEqual(retry_mod._get_backoff_base_cached(), 30.0)
                os.environ["MNS_YFINANCE_RETRY_BACKOFF_BASE"] = "not-a-float"
                self.assertEqual(retry_mod._get_backoff_base_cached(), 2.0)
                os.environ.pop("MNS_YFINANCE_RETRY_BACKOFF_BASE", None)
                self.assertEqual(
                    retry_mod._get_backoff_base_cached(), constants.YFINANCE_RETRY_BACKOFF_BASE
                )


if __name__ == "__main__":
    unittest.main()
