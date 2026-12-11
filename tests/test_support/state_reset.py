"""Application state reset logic for test isolation."""

from __future__ import annotations

import math
import os
import sys
from contextlib import nullcontext
from pathlib import Path

from tests.test_support.temp_config import cleanup_temp_files


def _reset_ai_state(app_state: object) -> None:
    """Reset AI and LLM service states."""
    ai = getattr(app_state, "ai", None)
    if ai is None:
        return

    ai.mistral_429_streak = 0
    ai.mistral_next_allowed_ts = 0.0
    ai.mistral_last_call_ts = 0.0

    if hasattr(ai, "mistral_response_cache"):
        ai.mistral_response_cache.clear()
    if hasattr(ai, "mistral_clients"):
        ai.mistral_clients.clear()
    if hasattr(ai, "chat_history") and hasattr(ai.chat_history, "close_all"):
        try:
            ai.chat_history.close_all()
        except Exception:
            pass
    if hasattr(ai, "close_all_openai_clients"):
        try:
            ai.close_all_openai_clients()
        except Exception:
            pass
    elif hasattr(ai, "openai_clients"):
        try:
            for client in list(ai.openai_clients.values()):
                try:
                    client.close()
                except Exception:
                    pass
            ai.openai_clients.clear()
        except Exception:
            pass
    with getattr(ai, "mistral_usage_lock", nullcontext()):
        if hasattr(ai, "mistral_call_count"):
            ai.mistral_call_count = 0
        if hasattr(ai, "mistral_total_prompt_tokens"):
            ai.mistral_total_prompt_tokens = 0
        if hasattr(ai, "mistral_total_completion_tokens"):
            ai.mistral_total_completion_tokens = 0
        if hasattr(ai, "mistral_model_usage"):
            try:
                ai.mistral_model_usage.clear()
            except Exception:
                pass
    with getattr(ai, "openai_usage_lock", nullcontext()):
        if hasattr(ai, "openai_call_count"):
            ai.openai_call_count = 0
        if hasattr(ai, "openai_total_prompt_tokens"):
            ai.openai_total_prompt_tokens = 0
        if hasattr(ai, "openai_total_completion_tokens"):
            ai.openai_total_completion_tokens = 0
        if hasattr(ai, "openai_model_usage"):
            try:
                ai.openai_model_usage.clear()
            except Exception:
                pass
    with getattr(ai, "langsearch_rate_lock", nullcontext()):
        if hasattr(ai, "langsearch_next_allowed_ts"):
            ai.langsearch_next_allowed_ts = 0.0
        if hasattr(ai, "langsearch_min_interval_sec"):
            ai.langsearch_min_interval_sec = 2.0
        if hasattr(ai, "langsearch_429_cooldown_sec"):
            ai.langsearch_429_cooldown_sec = 90.0
    with getattr(ai, "trends_refresh_lock", nullcontext()):
        if hasattr(ai, "trends_refresh_inflight"):
            try:
                ai.trends_refresh_inflight.clear()
            except Exception:
                pass


def _reset_market_state(app_state: object) -> None:
    """Reset market data, rate limits, circuits, and default FX rates."""
    market = getattr(app_state, "market", None)
    if market is None:
        return

    market.first_sync_attempted = True
    market.is_yfinance_rate_limited = False
    market.yfinance_rate_limit_until = 0.0
    market.yfinance_last_request_ts = 0.0
    market.yfinance_429_streak = 0

    if hasattr(market, "invalid_symbol_streak"):
        market.invalid_symbol_streak.clear()

    try:
        from market_state import CircuitState

        market.circuit_states = {
            "mistral": CircuitState(status="CLOSED", timeout_streak=0, open_until=0.0),
            "langsearch": CircuitState(status="CLOSED", timeout_streak=0, open_until=0.0),
            "openai_compatible": CircuitState(status="CLOSED", timeout_streak=0, open_until=0.0),
        }
    except ImportError:
        pass

    if hasattr(market, "scraper_block_until"):
        market.scraper_block_until = 0.0
    if hasattr(market, "scraper_block_streak"):
        market.scraper_block_streak = 0
    if hasattr(market, "history_circuit_state"):
        market.history_circuit_state.clear()
    if hasattr(market, "previous_close_cache"):
        market.previous_close_cache.clear()

    try:
        default_usdjpy_rate = float(os.environ.get("MNS_DEFAULT_USDJPY", "150.00"))
    except (TypeError, ValueError):
        default_usdjpy_rate = 150.00
    if not math.isfinite(default_usdjpy_rate) or default_usdjpy_rate <= 0:
        default_usdjpy_rate = 150.00
    market.last_usdjpy_rate = default_usdjpy_rate
    market.last_usdjpy_rate_ts = 0.0
    if hasattr(market, "last_usdjpy_persisted_ts"):
        market.last_usdjpy_persisted_ts = 0.0

    # Reset snapshot caches
    cache = getattr(app_state, "cache", None)
    if cache is not None:
        try:
            with cache.sse_data_lock:
                market.current_stocks_cache = {"us": [], "jp": [], "idx": []}
                market.target_stocks_cache = {"us": [], "jp": [], "idx": []}
                market.current_indices_cache = {}
                market.target_indices_cache = {}
                if hasattr(market, "removed_watchlist_symbols"):
                    with getattr(market, "removed_watchlist_lock", nullcontext()):
                        market.removed_watchlist_symbols.clear()
        except (AttributeError, RuntimeError):
            pass

    # Reset user-stocks persistence state
    if hasattr(market, "user_stocks_lock"):
        with market.user_stocks_lock:
            market.user_stocks_load_error = False
            market.user_us = {}
            market.user_jp = {}
            market.user_idx = {}

    # Reset sync locks and flags
    try:
        with market.is_syncing_lock:
            market.is_syncing = False
        with market.sync_schedule_lock:
            market.sync_pending = False
    except (AttributeError, RuntimeError):
        pass

    # Reset scraper market ref cache
    try:
        import services.realtime.utils as _rt_utils

        _rt_utils._scraper_market_ref = None
    except (ImportError, AttributeError):
        pass


def _reset_caches_and_sessions(app_state: object) -> None:
    """Clear in-memory and disk caches, SSE tickets, and session rate limits."""
    # YF Session Manager
    try:
        from app_state import yf_session_manager

        yf_session_manager.clear_rate_limit("yfinance")
        yf_session_manager.clear_rate_limit("default")
    except ImportError:
        pass

    # SSE ticket store
    try:
        from utils import networking as _networking

        with _networking._SSE_TICKETS_LOCK:
            _networking._SSE_TICKETS.clear()
    except (ImportError, AttributeError):
        pass

    # Shared SSE initial-snapshot cache (routes/stocks/stream.py). Entries
    # are keyed by data generation, so a payload built by one test must not
    # leak into another test running in the same worker process.
    try:
        from routes.stocks import stream as _stream_mod

        with _stream_mod._initial_snapshot_lock:
            _stream_mod._initial_snapshot_cache.clear()
        with getattr(_stream_mod, "_sse_frame_dedup_lock", nullcontext()):
            if hasattr(_stream_mod, "_initial_snapshot_log_seqs"):
                _stream_mod._initial_snapshot_log_seqs.clear()
            if hasattr(_stream_mod, "_mode2_frame_log_seqs"):
                _stream_mod._mode2_frame_log_seqs.clear()
    except (ImportError, AttributeError):
        pass

    # YFinance short cache
    short_cache = getattr(app_state, "yfinance_short_cache", None)
    if short_cache is not None:
        lock = getattr(app_state, "yfinance_short_cache_lock", None)
        if lock is not None:
            with lock:
                short_cache.clear()

    # Disk cache lock timeout
    try:
        from utils import disk_cache as _disk_cache

        _disk_cache._last_lock_timeout_ts = 0.0
    except (ImportError, AttributeError):
        pass

    # Global cache
    try:
        from utils.caching import global_cache

        if hasattr(global_cache, "caches"):
            with global_cache.cache_lock:
                for dur in list(global_cache.caches.keys()):
                    global_cache.caches[dur].clear()
        if hasattr(global_cache, "fetch_events"):
            with global_cache.fetch_events_lock:
                global_cache.fetch_events.clear()
    except ImportError:
        pass

    if hasattr(app_state, "cache"):
        app_state.cache.reset_stats()

    # Route helpers rate limit store
    try:
        import route_helpers as _rh

        with _rh._rate_limit_lock:
            _rh._rate_limit_store.clear()
            _rh._rate_limit_window_by_key.clear()
            _rh._rate_limit_distinct_token_counts.clear()
    except (ImportError, AttributeError):
        pass

    # AI portfolio job caches
    try:
        from routes.stocks import ai_portfolio as _ai_portfolio

        with _ai_portfolio.ai_portfolio_fetch_lock:
            _ai_portfolio.ai_portfolio_fetch_inflight.clear()
            _ai_portfolio.ai_portfolio_result_cache.clear()
            if hasattr(_ai_portfolio, "ai_portfolio_token_records"):
                _ai_portfolio.ai_portfolio_token_records.clear()
    except (ImportError, AttributeError):
        pass

    # Analysis job caches
    try:
        from routes import api_analysis as _api_analysis

        _api_analysis.analyze_result_cache.clear()
        _api_analysis.analyze_result_fingerprints.clear()
        _api_analysis.analyze_fetch_inflight.clear()
        _api_analysis.chat_result_cache.clear()
        _api_analysis.chat_result_fingerprints.clear()
        if hasattr(_api_analysis, "chat_result_persisted"):
            _api_analysis.chat_result_persisted.clear()
        _api_analysis.chat_fetch_inflight.clear()
        with _api_analysis.news_fetch_lock:
            _api_analysis.news_fetch_inflight.clear()
            _api_analysis.news_result_cache.clear()
            if hasattr(_api_analysis, "news_completed_tokens"):
                _api_analysis.news_completed_tokens.clear()
            if hasattr(_api_analysis, "news_uncacheable_results"):
                _api_analysis.news_uncacheable_results.clear()
    except (ImportError, AttributeError):
        pass

    # Disk caches
    for cache_attr in ("stock_disk_cache", "payload_disk_cache"):
        if hasattr(app_state, cache_attr):
            try:
                cache_obj = getattr(app_state, cache_attr)
                if hasattr(cache_obj, "_memory_cache"):
                    cache_obj._memory_cache.clear()
                if hasattr(cache_obj, "cache_dir") and cache_obj.cache_dir.exists():
                    try:
                        if any(cache_obj.cache_dir.iterdir()):
                            cache_obj.clear()
                    except Exception:
                        cache_obj.clear()
                else:
                    cache_obj.clear()
            except Exception:
                pass

    # Messaging listeners
    if hasattr(app_state, "messaging"):
        with app_state.messaging.listeners_lock:
            app_state.messaging.listeners.clear()

    # SSE listener limiter
    sse_limiter = getattr(app_state, "sse_listener_limiter", None)
    if sse_limiter is not None and hasattr(sse_limiter, "reset_for_testing"):
        sse_limiter.reset_for_testing()

    # YFinance ticker instance cache
    try:
        if hasattr(app_state, "stock_provider") and hasattr(
            app_state.stock_provider, "clear_ticker_cache"
        ):
            app_state.stock_provider.clear_ticker_cache()
    except (ImportError, AttributeError):
        pass

    # History fetch inflight tracking
    if hasattr(app_state, "history_fetch_inflight"):
        with getattr(app_state, "history_fetch_lock", nullcontext()):
            app_state.history_fetch_inflight.clear()

    # SSE announcers & event replay log
    for announcer_attr in ("sse_announcer_mode1", "sse_announcer_mode2"):
        announcer = getattr(app_state, announcer_attr, None)
        if announcer is not None:
            if hasattr(announcer, "close"):
                announcer.close()
            with getattr(announcer, "lock", nullcontext()):
                if hasattr(announcer, "listeners"):
                    announcer.listeners.clear()
                if hasattr(announcer, "announced_count"):
                    announcer.announced_count = 0
                if hasattr(announcer, "dropped_count"):
                    announcer.dropped_count = 0
    messaging_mod = sys.modules.get("messaging")
    if messaging_mod is not None and hasattr(messaging_mod, "sse_event_log"):
        messaging_mod.sse_event_log.clear()

    # Cached runtime config on app_state & config_store
    if hasattr(app_state, "_config"):
        app_state._config = None
    cs_mod = sys.modules.get("config_store")
    if cs_mod is not None and hasattr(cs_mod, "_CONFIG_CACHE"):
        with getattr(cs_mod, "_CONFIG_LOCK", nullcontext()):
            cs_mod._CONFIG_CACHE["data"] = None
            cs_mod._CONFIG_CACHE["key"] = None

    # Cached Google Trends clients
    ts_mod = sys.modules.get("trend_sources")
    if ts_mod is not None and hasattr(ts_mod, "_GOOGLE_TRENDS_CLIENTS"):
        with getattr(ts_mod, "_GOOGLE_TRENDS_CLIENT_LOCK", nullcontext()):
            ts_mod._GOOGLE_TRENDS_CLIENTS.clear()


def _reset_realtime_engine() -> None:
    """Stop active producers and reset RealtimeMarketEngine stores and dirty flags."""
    try:
        from services.realtime_engine import realtime_market_engine

        pts_thread = getattr(realtime_market_engine, "pts_thread", None)
        yahoojp_scraper = getattr(realtime_market_engine, "yahoojp_scraper", None)
        tv_client = getattr(realtime_market_engine, "tv_client", None)
        if (
            getattr(realtime_market_engine, "running", False)
            or (pts_thread is not None and pts_thread.is_alive())
            or getattr(yahoojp_scraper, "running", False)
            or getattr(tv_client, "running", False)
        ):
            realtime_market_engine.stop()

        with realtime_market_engine.store_lock:
            realtime_market_engine.market_store.clear()
            realtime_market_engine.previous_store.clear()
            realtime_market_engine.pts_store.clear()
            realtime_market_engine.previous_pts_store.clear()
            realtime_market_engine._dirty_symbols.clear()
            realtime_market_engine._dirty_pts_symbols.clear()
            if hasattr(realtime_market_engine, "_client_states"):
                realtime_market_engine._client_states.clear()
            if hasattr(realtime_market_engine, "_client_last_seen"):
                realtime_market_engine._client_last_seen.clear()
            if hasattr(realtime_market_engine, "_client_events"):
                for ev in list(realtime_market_engine._client_events.values()):
                    try:
                        ev.set()
                    except Exception:
                        pass
                realtime_market_engine._client_events.clear()
        try:
            import services.realtime.utils as _rt_utils

            _rt_utils._scraper_market_ref = None
        except (ImportError, AttributeError):
            pass
    except (ImportError, AttributeError):
        pass


def _reset_sync_and_leader() -> None:
    """Restore default leader state and clear sync execution locks/files."""
    try:
        import threading

        import app_bg
        import bg.leader_election as _le
        import bg.sync_worker as _sw

        _le._set_is_sync_leader(True)
        _sw._set_sync_generation(0)
        _sw._set_sync_start_time(0.0)
        if hasattr(_sw, "_set_stale_takeover_pending"):
            _sw._set_stale_takeover_pending(False)
        with getattr(_sw, "_WEDGED_SYNC_LOCKS_LOCK", nullcontext()):
            if hasattr(_sw, "_WEDGED_SYNC_LOCKS"):
                _sw._WEDGED_SYNC_LOCKS.clear()
            if hasattr(_sw, "_WEDGED_SYNC_LOCKS_STRONG"):
                _sw._WEDGED_SYNC_LOCKS_STRONG.clear()
        app_bg._sync_start_time = 0.0

        _lock_f = _le._get_leader_lock_file()
        if _lock_f is not None:
            try:
                _lock_f.close()
            except OSError:
                pass
        # Always clear the marker through the owner API: when the handle is
        # already None a stale PID would survive and the next is_leader()
        # call would misinterpret it as an inherited lock from a parent.
        _le._set_leader_lock_file(None)

        lock = getattr(app_bg, "_sync_execution_lock", None)
        if lock is not None and lock.locked():
            app_bg._sync_execution_lock = threading.Lock()
    except (ImportError, AttributeError):
        pass

    try:
        import config_store

        leader_lock = Path(config_store.APP_DATA_DIR) / ".mns_sync_leader.lock"
        if leader_lock.exists():
            leader_lock.unlink(missing_ok=True)
    except Exception:
        pass


def _reset_keyring() -> None:
    """Clear stored test passwords and restore the shared MemoryKeyring backend."""
    try:
        import keyring

        from tests.test_support.keyring_mock import get_shared_memory_keyring

        mem_keyring = get_shared_memory_keyring()
        mem_keyring.clear()
        if keyring.get_keyring() is not mem_keyring:
            keyring.set_keyring(mem_keyring)
    except Exception:
        pass


def reset_app_state_internals() -> None:
    """Reset global app_state and test-isolation boundaries to a clean slate.

    Coordinates cleanup across:
    - AI service caches, backoff streaks, and chat histories
    - Market state, circuits, rate limits, and snapshot caches
    - In-memory & disk caches, session limits, and SSE ticket stores
    - Realtime market engine quote and PTS stores
    - Background worker leader election states and locks
    - Tracked temporary configuration files
    - In-memory keyring backend registration and stored test passwords
    - API credentials and ephemeral encryption keys
    """
    from app_state import app_state

    _reset_ai_state(app_state)
    _reset_market_state(app_state)
    _reset_caches_and_sessions(app_state)
    _reset_realtime_engine()
    _reset_sync_and_leader()
    cleanup_temp_files()
    _reset_keyring()
    try:
        from credential_manager import clear_api_credentials

        clear_api_credentials()
    except Exception:
        pass
    try:
        import crypto_utils

        crypto_utils.clear_ephemeral_credentials()
    except Exception:
        pass
    if getattr(app_state, "_shutdown_executors_done", False) or (
        hasattr(app_state, "execution")
        and hasattr(app_state.execution, "shutdown_event")
        and app_state.execution.shutdown_event.is_set()
    ):
        app_state._shutdown_executors_done = False
        from execution_state import ExecutionState

        app_state.execution = ExecutionState()
        # M33 (2026-11-07 review): a fresh ExecutionState carries REAL thread
        # pools, and apply_synchronous_executors() only runs once at conftest
        # import — the reset silently restored the "eliminate async races"
        # guarantee mid-worker. Re-apply the synchronous stubs after the swap
        # so the test isolation contract holds for every subsequent test.
        try:
            from tests.test_support.patches import apply_synchronous_executors

            apply_synchronous_executors()
        except ImportError:
            pass
