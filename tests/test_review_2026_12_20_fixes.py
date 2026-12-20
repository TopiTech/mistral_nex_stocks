"""Regression tests for the 2026-12-20 comprehensive review fixes.

Covers:
  * ``_normalize_for_history`` stripping lone surrogates before persistence.
  * An uncacheable news bundle staying available for repeated polls of the
    same ``request_token`` (no duplicate paid generation).
  * ``_publish_latest_news_bundle`` refusing writes from an older job.
  * ``remove_stock_from_caches`` tolerating malformed cached rows/containers.
"""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest


class TestNormalizeForHistory:
    def test_string_strips_lone_surrogate(self) -> None:
        from routes.api_analysis import _normalize_for_history

        result = _normalize_for_history("hello\ud800world")
        assert "\ud800" not in result
        assert "\ufffd" in result
        result.encode("utf-8")  # must not raise

    def test_structured_payload_strips_lone_surrogate(self) -> None:
        from routes.api_analysis import _normalize_for_history

        result = _normalize_for_history([{"type": "text", "text": "ok\udfff"}])
        assert "\udfff" not in result
        result.encode("utf-8")  # must not raise

    def test_plain_text_is_unchanged(self) -> None:
        from routes.api_analysis import _normalize_for_history

        assert _normalize_for_history("普通のテキスト") == "普通のテキスト"


class TestUncacheableNewsResultReuse:
    def test_second_poll_reuses_uncacheable_result(self, client) -> None:
        from routes import api_analysis as aa_mod

        token = "poll_token_0123456789abcdef"
        calls: list[int] = []

        def _fake_news(**_kwargs):
            calls.append(1)
            return {"error": False, "us_news": [], "jp_news": [], "summary": "x"}

        with aa_mod.news_fetch_lock:
            aa_mod.news_fetch_inflight.clear()
            aa_mod.news_result_cache.clear()
            aa_mod.news_completed_tokens.clear()
            aa_mod.news_uncacheable_results.clear()
            aa_mod.news_result_provider_sigs.clear()
        try:
            with (
                patch.object(aa_mod, "extract_api_key", return_value="sk-real-key-123456"),
                patch.object(aa_mod, "require_trusted_or_admin", return_value=(True, None)),
                patch.object(aa_mod, "_is_cacheable_news_bundle", return_value=False),
                patch.object(
                    aa_mod.news_service,
                    "get_synchronized_market_news",
                    side_effect=_fake_news,
                ),
            ):
                first = client.post(
                    "/api/news",
                    json={"request_token": token},
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )
                second = client.post(
                    "/api/news",
                    json={"request_token": token},
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )
        finally:
            with aa_mod.news_fetch_lock:
                aa_mod.news_fetch_inflight.clear()
                aa_mod.news_result_cache.clear()
                aa_mod.news_completed_tokens.clear()
                aa_mod.news_uncacheable_results.clear()
                aa_mod.news_result_provider_sigs.clear()

        assert first.status_code == 200, first.get_data(as_text=True)
        assert second.status_code == 200, second.get_data(as_text=True)
        assert len(calls) == 1, "a repeated poll must not start a second news job"
        assert second.get_json().get("summary") == "x"


class TestPublishLatestNewsBundle:
    def test_older_job_cannot_overwrite_newer_bundle(self) -> None:
        from routes import api_analysis as aa_mod
        from utils.caching import _get_cached_value, _set_cached_value, clear_cache_key

        key = "news_bundle_latest_unit_ordering"
        try:
            _set_cached_value(key, {"v": "new"}, duration=86400)
            _set_cached_value(f"{key}_ts", time.time(), duration=86400)
            _set_cached_value(f"{key}_sig", "new-sig", duration=86400)

            published = aa_mod._publish_latest_news_bundle(
                key, {"v": "old"}, "old-sig", time.time() - 10.0
            )
            assert published is False
            assert _get_cached_value(key, duration=86400) == {"v": "new"}
            assert _get_cached_value(f"{key}_sig", duration=86400) == "new-sig"

            published = aa_mod._publish_latest_news_bundle(
                key, {"v": "newer"}, "newer-sig", time.time()
            )
            assert published is True
            assert _get_cached_value(key, duration=86400) == {"v": "newer"}
            assert _get_cached_value(f"{key}_sig", duration=86400) == "newer-sig"
        finally:
            clear_cache_key(key)
            clear_cache_key(f"{key}_ts")
            clear_cache_key(f"{key}_sig")


class TestRemoveStockFromCaches:
    def test_malformed_rows_and_containers_do_not_raise(self) -> None:
        from app_state import app_state
        from route_helpers import remove_stock_from_caches

        with app_state.cache.sse_data_lock:
            old_target = app_state.market.target_stocks_cache
            old_current = app_state.market.current_stocks_cache
            app_state.market.target_stocks_cache = {
                "us": [None, "junk", {"symbol": "AAA"}, {"symbol": "BBB"}],
                "jp": "not-a-list",
            }
            app_state.market.current_stocks_cache = {"us": [42, {"symbol": "AAA"}]}
        try:
            remove_stock_from_caches("AAA", "us")
            remove_stock_from_caches("7203", "jp")
            with app_state.cache.sse_data_lock:
                assert app_state.market.target_stocks_cache["us"] == [
                    None,
                    "junk",
                    {"symbol": "BBB"},
                ]
                assert app_state.market.current_stocks_cache["us"] == [42]
                assert app_state.market.target_stocks_cache["jp"] == []
        finally:
            with app_state.cache.sse_data_lock:
                app_state.market.target_stocks_cache = old_target
                app_state.market.current_stocks_cache = old_current


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
