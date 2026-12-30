# services/realtime/engine.py
"""Unified Realtime Market Engine (Producer-Consumer Queue & Delta Update Dispatcher)."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, nullcontext

from constants import SSE_MODE2_FULL_SNAPSHOT_INTERVAL_SEC
from services.realtime.scrapers import (
    MinkabuScraper,
    Nikkei225JPScraper,
    SBISecuritiesScraper,
    YahooJPRealtimeScraper,
)
from services.realtime.tv_client import TradingViewWSClient
from services.realtime.utils import (
    PTS_CACHE_STALE_SECONDS,
    PTS_POLL_INTERVAL_ACTIVE,
    PTS_POLL_INTERVAL_IDLE,
    TickerPayload,
    _dedupe_pts_symbols,
    _get_yfinance_previous_close,
    _get_yfinance_volume,
    _interruptible_sleep,
    _is_scraper_blocked,
    _is_scraper_source,
    _is_yf_rate_limited,
    _normalize_tv_symbol,
    _scraper_market_state,
    _tv_purge_key_variants,
    is_pts_session,
)
from utils.normalization import _finite_number, is_bool_like, is_jp_stock_code
from utils.threading import DaemonThreadPoolExecutor

logger = logging.getLogger(__name__)

PTS_JOIN_TIMEOUT_SEC: float = 10.0
# Worst case for one PTS symbol pass: primary (6s) + 3 fallbacks (5s each),
# each a (connect, read) pair. stop() drains an in-flight fetch up to this
# bound, then reports False explicitly instead of wedging restart().
PTS_FETCH_DRAIN_TIMEOUT_SEC: float = 30.0


def _finite_numeric_value(value: object) -> float | None:
    """Return *value* as a finite float when it is a non-boolean int or float."""
    if isinstance(value, (int, float)) and not is_bool_like(value):
        return _finite_number(value)
    return None


def _producer_symbol(payload: object) -> str | None:
    """Return a validated symbol from a producer payload, or ``None``.

    Producer callbacks receive data derived from upstream websocket/scraper
    responses. A malformed frame must be dropped at this boundary instead of
    raising ``KeyError``/``AttributeError`` inside the producer thread (which
    would stop every subsequent quote update). The existing symbol length cap
    matches the request-schema contract and keeps an upstream-supplied
    arbitrarily long value out of cache keys and log lines.
    """
    if not isinstance(payload, dict):
        return None
    raw_symbol = payload.get("symbol")
    if not isinstance(raw_symbol, str):
        return None
    symbol = raw_symbol.strip()
    if not symbol or len(symbol) > 32:
        return None
    return symbol


class RealtimeMarketEngine:
    """Core Market Engine maintaining unified market state & dispatching SSE deltas."""

    def __init__(self) -> None:
        self.market_store: dict[str, TickerPayload] = {}
        self.previous_store: dict[str, TickerPayload] = {}
        self.pts_store: dict[str, TickerPayload] = {}
        self.previous_pts_store: dict[str, TickerPayload] = {}
        self.store_lock = threading.RLock()
        self._client_states: dict[str, dict[str, TickerPayload]] = {}
        self._client_pts_states: dict[str, dict[str, TickerPayload]] = {}
        self._client_events: dict[str, threading.Event] = {}
        self._client_last_seen: dict[str, float] = {}
        self._client_counter = 0
        self._last_stale_client_purge = time.time()
        self._dirty_symbols: set[str] = set()
        self._dirty_pts_symbols: set[str] = set()
        self._client_pending: dict[str, set[str]] = {}
        self._client_pts_pending: dict[str, set[str]] = {}
        # Per-client tombstones: market/PTS keys purged by unregister_symbol
        # that each registered SSE cursor has not yet been told about. The
        # regular (mode-1) SSE path already announces watchlist removals as
        # ``_removed`` diff rows, but the mode-2 realtime path is delta-only:
        # purging the stores/cursors here used to make a removal invisible to
        # mode-2 clients, whose cards were never deleted (the periodic
        # full snapshot is applied as more deltas, also without deletions).
        # Each set is drained by the owning client's next delta poll and
        # dropped with the client, so it cannot grow past the symbols that
        # client actually held when they were unregistered.
        self._removed_market_keys: dict[str, set[str]] = {}
        self._removed_pts_keys: dict[str, set[str]] = {}

        self.sbi_scraper = SBISecuritiesScraper()
        self.nikkei225jp_scraper = Nikkei225JPScraper()
        self.minkabu_scraper = MinkabuScraper()
        self.yahoojp_scraper = YahooJPRealtimeScraper(
            on_update_callback=self._handle_producer_update,
            fallback_provider=self.sbi_scraper,
        )
        self.yahoojp_scraper.secondary_fallback_provider = self.nikkei225jp_scraper
        self.yahoojp_scraper.tertiary_fallback_provider = self.minkabu_scraper
        self.tv_client = TradingViewWSClient(on_update_callback=self._handle_producer_update)

        self._bg_executor: DaemonThreadPoolExecutor | None = DaemonThreadPoolExecutor(
            max_workers=4, max_queue_size=64, thread_name_prefix="RealtimeBg"
        )

        self.running = False
        self._restart_pending = False
        self._lifecycle_lock = threading.RLock()
        self._lifecycle_op_lock = threading.RLock()
        self.pts_thread: threading.Thread | None = None
        self._pts_epoch = 0
        # Set when no PTS fetch is in flight. stop() drains on this so a
        # worker blocked in a fallback HTTP chain is waited out (bounded)
        # instead of surviving join() and wedging start()/restart().
        self._pts_fetch_idle = threading.Event()
        self._pts_fetch_idle.set()
        self._registration_tokens: dict[tuple[str, str], object] = {}
        self._registration_op_lock = threading.RLock()
        self._engine_epoch = 0

    def _notify_all_clients(self) -> None:
        """Wake up all active SSE client threads on incoming price updates."""
        with self.store_lock:
            for evt in self._client_events.values():
                evt.set()

    def _activate_registration(self, symbol: str, market: str) -> tuple[str, str, object, int]:
        token = object()
        with self.store_lock:
            self._registration_tokens[(market, symbol)] = token
            return market, symbol, token, self._engine_epoch

    def _invalidate_registration(self, symbol: str, market: str) -> None:
        aliases = set(_tv_purge_key_variants(symbol))
        aliases.add(symbol)
        if market == "jp":
            upper = symbol.upper()
            bare = upper.removesuffix(".T")
            aliases.update((bare, f"{bare}.T"))
        with self.store_lock:
            for alias in aliases:
                self._registration_tokens.pop((market, alias), None)

    def _registration_is_current_locked(self, registration: tuple[str, str, object, int]) -> bool:
        market, symbol, token, epoch = registration
        return (
            self._engine_epoch == epoch and self._registration_tokens.get((market, symbol)) is token
        )

    def _resolve_volume_before_lock(
        self,
        store: dict[str, TickerPayload],
        symbol: str,
        payload: TickerPayload,
        registration: tuple[str, str, object, int] | None,
    ) -> tuple[bool, float, float | None]:
        """Strip scraper volume and resolve yfinance fallback before acquiring store_lock."""
        source = payload.get("source") or ""
        if _is_scraper_source(source):
            payload.pop("volume", None)

        inc_vol_f = _finite_number(payload.get("volume"))
        inc_vol_f = inc_vol_f if inc_vol_f is not None else 0.0
        if inc_vol_f > 0:
            return True, inc_vol_f, None

        need_yf_vol = False
        with self.store_lock:
            if registration is not None and not self._registration_is_current_locked(registration):
                return False, 0.0, None
            existing = store.get(symbol)
            ex_vol_f = _finite_number(existing.get("volume") if existing else None)
            ex_vol_f = ex_vol_f if ex_vol_f is not None else 0.0
            need_yf_vol = ex_vol_f <= 0

        yf_vol = _get_yfinance_volume(symbol) if need_yf_vol else None
        return True, 0.0, yf_vol

    @staticmethod
    def _apply_resolved_volume_locked(
        existing: TickerPayload | None,
        payload: TickerPayload,
        inc_vol_f: float,
        yf_vol_fallback: float | None,
    ) -> None:
        if inc_vol_f > 0:
            payload["volume"] = int(inc_vol_f)
            return
        ex_vol_f = _finite_number(existing.get("volume") if existing else None)
        ex_vol_f = ex_vol_f if ex_vol_f is not None else 0.0
        if ex_vol_f > 0:
            payload["volume"] = int(ex_vol_f)
        elif yf_vol_fallback is not None and yf_vol_fallback > 0:
            payload["volume"] = yf_vol_fallback

    def _registration_is_current(self, registration: tuple[str, str, object, int]) -> bool:
        with self.store_lock:
            return self._registration_is_current_locked(registration)

    def _handle_producer_update(
        self,
        payload: TickerPayload,
        *,
        registration: tuple[str, str, object, int] | None = None,
    ) -> None:
        symbol = _producer_symbol(payload)
        if symbol is None:
            logger.debug(
                "Ignoring malformed market producer payload of type %s",
                type(payload).__name__,
            )
            return
        payload["symbol"] = symbol
        if registration is not None and not self._registration_is_current(registration):
            return
        market_hint = registration[0] if registration is not None else payload.get("market")
        upper_symbol = symbol.upper()
        bare_code = upper_symbol.removesuffix(".T")
        is_jpy = (
            market_hint == "jp"
            or payload.get("market") == "jp"
            or upper_symbol.endswith(".T")
            or is_jp_stock_code(bare_code)
        )
        decimals = 2 if is_jpy else 4
        has_price_key = "price" in payload
        price = _finite_numeric_value(payload.get("price"))
        ch_val = _finite_numeric_value(payload.get("change"))
        # A price that cannot be represented as a finite positive float (bool,
        # NaN/Inf, an int above IEEE-754's range such as ``10**400``, a string
        # or a container) is invalid producer data, exactly like a negative or
        # zero price. It must be dropped here: publishing it would put a value
        # the stored ``TickerPayload`` contract cannot hold into the market
        # store, and ``json.dumps`` would emit a huge numeric literal that the
        # browser parses as ``Infinity``. An earlier guard let such integers
        # through only to avoid the ``OverflowError`` from ``float(10**400)``;
        # rejecting them at the boundary fixes the cause instead.
        if has_price_key and (price is None or price <= 0):
            return
        if not has_price_key and ch_val is None:
            return
        if price is not None and price > 0:
            prev_close = _get_yfinance_previous_close(symbol)
            if prev_close and prev_close > 0:
                change = price - prev_close
                change_pct = (change / prev_close) * 100
                if math.isfinite(change):
                    payload["change"] = round(change, decimals)
                if math.isfinite(change_pct):
                    payload["change_percent"] = round(change_pct, 2)
                payload["previous_close"] = prev_close
                try:
                    from app_state import app_state

                    app_state.market.update_previous_close_cache(symbol, prev_close)
                except Exception as exc:
                    logger.debug("Failed updating previous_close cache for %s: %s", symbol, exc)

        ch_val = _finite_numeric_value(payload.get("change"))
        if ch_val is not None:
            payload["change"] = round(ch_val, decimals)
        elif "change" in payload:
            payload["change"] = 0.0

        chp_val = _finite_numeric_value(payload.get("change_percent"))
        if chp_val is not None:
            payload["change_percent"] = round(chp_val, 2)
        elif "change_percent" in payload:
            payload["change_percent"] = 0.0

        should_continue, inc_vol_f, yf_vol_fallback = self._resolve_volume_before_lock(
            self.market_store, symbol, payload, registration
        )
        if not should_continue:
            return

        updated = False
        with self.store_lock:
            if registration is not None and not self._registration_is_current_locked(registration):
                return
            source = payload.get("source")
            if registration is None and source == "tradingview":
                tv_client = getattr(self, "tv_client", None)
                if (
                    tv_client is not None
                    and hasattr(tv_client, "is_symbol_subscribed")
                    and not tv_client.is_symbol_subscribed(symbol)
                ):
                    return
            elif registration is None and _is_scraper_source(source):
                scraper = getattr(self, "yahoojp_scraper", None)
                if (
                    scraper is not None
                    and getattr(scraper, "_subscriptions_managed", False)
                    and hasattr(scraper, "_is_symbol_current")
                    and not scraper._is_symbol_current(symbol)
                ):
                    return
            existing = self.market_store.get(symbol)
            if not has_price_key and existing is not None:
                merged_payload = dict(existing)
                merged_payload.update(payload)
                self._apply_resolved_volume_locked(
                    existing, merged_payload, inc_vol_f, yf_vol_fallback
                )
                self.market_store[symbol] = merged_payload
            else:
                self._apply_resolved_volume_locked(existing, payload, inc_vol_f, yf_vol_fallback)
                self.market_store[symbol] = dict(payload)
            self._dirty_symbols.add(symbol)
            for pending in self._client_pending.values():
                pending.add(symbol)
            updated = True
        if updated:
            self._notify_all_clients()

    def _handle_pts_update(
        self,
        payload: TickerPayload,
        *,
        registration: tuple[str, str, object, int] | None = None,
    ) -> None:
        symbol = _producer_symbol(payload)
        if symbol is None:
            logger.debug(
                "Ignoring malformed PTS producer payload of type %s",
                type(payload).__name__,
            )
            return
        payload["symbol"] = symbol
        if registration is not None and not self._registration_is_current(registration):
            return
        market_hint = registration[0] if registration is not None else payload.get("market")
        upper_symbol = symbol.upper()
        bare_code = upper_symbol.removesuffix(".T")
        is_jp = (
            market_hint == "jp"
            or payload.get("market") == "jp"
            or upper_symbol.endswith(".T")
            or is_jp_stock_code(bare_code)
        )
        decimals = 2 if is_jp else 4

        raw_price = _finite_numeric_value(payload.get("price"))
        # Same contract as _handle_producer_update: an unrepresentable price
        # (e.g. ``10**400``) is invalid data, not a quote to publish.
        if raw_price is None or raw_price <= 0:
            return
        payload["price"] = round(raw_price, decimals)

        raw_ch = _finite_numeric_value(payload.get("change"))
        raw_chp = _finite_numeric_value(payload.get("change_percent"))

        has_ch = raw_ch is not None
        has_chp = raw_chp is not None

        prev_close = _get_yfinance_previous_close(symbol)
        if prev_close and prev_close > 0:
            if "previous_close" not in payload:
                payload["previous_close"] = prev_close
            try:
                from app_state import app_state

                if hasattr(app_state, "market") and app_state.market is not None:
                    app_state.market.update_previous_close_cache(symbol, prev_close)
            except Exception as exc:
                logger.debug("Failed updating previous_close cache for %s: %s", symbol, exc)

            if raw_price is not None and (
                not has_ch or (raw_ch == 0.0 and abs(raw_price - prev_close) > 1e-4)
            ):
                calc_change = raw_price - prev_close
                if math.isfinite(calc_change):
                    payload["change"] = round(calc_change, decimals)
                    has_ch = True
                if not has_chp or raw_chp == 0.0:
                    calc_pct = (calc_change / prev_close) * 100
                    if math.isfinite(calc_pct):
                        payload["change_percent"] = round(calc_pct, 2)
                        has_chp = True

        if "change" in payload:
            ch_val = _finite_numeric_value(payload["change"])
            payload["change"] = round(ch_val, decimals) if ch_val is not None else 0.0

        if "change_percent" in payload:
            chp_val = _finite_numeric_value(payload["change_percent"])
            payload["change_percent"] = round(chp_val, 2) if chp_val is not None else 0.0

        should_continue, inc_vol_f, yf_vol_fallback = self._resolve_volume_before_lock(
            self.pts_store, symbol, payload, registration
        )
        if not should_continue:
            return

        updated = False
        with self.store_lock:
            if registration is not None and not self._registration_is_current_locked(registration):
                return
            if registration is None:
                scraper = getattr(self, "yahoojp_scraper", None)
                if (
                    scraper is not None
                    and getattr(scraper, "_subscriptions_managed", False)
                    and hasattr(scraper, "_is_symbol_current")
                    and not scraper._is_symbol_current(symbol)
                ):
                    return
            existing = self.pts_store.get(symbol)
            self._apply_resolved_volume_locked(existing, payload, inc_vol_f, yf_vol_fallback)
            self.pts_store[symbol] = dict(payload)
            self._dirty_pts_symbols.add(symbol)
            for pending in self._client_pts_pending.values():
                pending.add(symbol)
            updated = True
        if updated:
            self._notify_all_clients()

    def _purge_stale_clients(self, ttl_seconds: float | None = None) -> None:
        """Purge client cursors that have been inactive for longer than the TTL.

        Liveness is refreshed by the periodic full snapshot, whose supported
        interval can be as high as ``SSE_MODE2_FULL_SNAPSHOT_INTERVAL_SEC``.
        A fixed 120s TTL would purge an active client exactly when that
        interval is configured to its maximum, so the TTL must stay strictly
        above the snapshot interval (plus a grace window for scheduling jitter).
        """
        if ttl_seconds is None:
            ttl_seconds = max(
                120.0,
                float(SSE_MODE2_FULL_SNAPSHOT_INTERVAL_SEC) + 60.0,
            )
        now = time.time()
        with self.store_lock:
            stale_ids = [
                cid
                for cid, last_seen in self._client_last_seen.items()
                if (now - last_seen) > ttl_seconds
            ]
            for cid in stale_ids:
                self._client_states.pop(cid, None)
                self._client_pts_states.pop(cid, None)
                self._client_pending.pop(cid, None)
                self._client_pts_pending.pop(cid, None)
                self._removed_market_keys.pop(cid, None)
                self._removed_pts_keys.pop(cid, None)
                evt = self._client_events.pop(cid, None)
                if evt:
                    evt.set()
                self._client_last_seen.pop(cid, None)
                logger.debug("[Realtime Engine] Purged inactive client cursor id=%s", cid)

    def register_client(self) -> str:
        """Register an SSE delta consumer and return its cursor id."""
        with self.store_lock:
            self._purge_stale_clients()
            self._client_counter += 1
            client_id = f"client_{self._client_counter}"
            self._client_states[client_id] = {
                sym: dict(payload) for sym, payload in self.market_store.items()
            }
            self._client_pts_states[client_id] = {
                sym: dict(payload) for sym, payload in self.pts_store.items()
            }
            self._client_pending[client_id] = set()
            self._client_pts_pending[client_id] = set()
            evt = threading.Event()
            evt.set()
            self._client_events[client_id] = evt
            self._client_last_seen[client_id] = time.time()
            return client_id

    def unregister_client(self, client_id: str) -> None:
        """Drop a client's delta cursors (stream closed / disconnected)."""
        with self.store_lock:
            self._client_states.pop(client_id, None)
            self._client_pts_states.pop(client_id, None)
            self._client_pending.pop(client_id, None)
            self._client_pts_pending.pop(client_id, None)
            self._removed_market_keys.pop(client_id, None)
            self._removed_pts_keys.pop(client_id, None)
            evt = self._client_events.pop(client_id, None)
            if evt:
                evt.set()
            self._client_last_seen.pop(client_id, None)

    @contextmanager
    def client_context(self) -> Generator[str, None, None]:
        """Context manager that registers an SSE client and guarantees unregistration on exit."""
        cid = self.register_client()
        try:
            yield cid
        finally:
            self.unregister_client(cid)

    @staticmethod
    def _jp_alias_keys(symbol: str) -> tuple[str, ...]:
        bare = symbol.upper().removesuffix(".T")
        return tuple(dict.fromkeys((symbol, f"{bare}.T", bare)))

    def _has_registration_locked(self, market: str, symbol: str) -> bool:
        if (market, symbol) in self._registration_tokens:
            return True
        if market == "jp":
            return any(
                (market, alias) in self._registration_tokens
                for alias in self._jp_alias_keys(symbol)
            )
        return False

    def wait_for_updates(self, client_id: str, timeout: float = 0.5) -> bool:
        """Wait for delta updates on the specified client's event handle."""
        with self.store_lock:
            evt = self._client_events.get(client_id)
            if evt is not None and evt.is_set():
                evt.clear()
                return True

        if evt is None:
            # Purged / unknown client. Sleep outside store_lock so producers
            # and other clients are never serialized.
            time.sleep(timeout)
            return False

        signaled = evt.wait(timeout)
        if signaled:
            with self.store_lock:
                current_evt = self._client_events.get(client_id)
                if current_evt is evt:
                    evt.clear()
                    return True
                return False
        return False

    def register_symbols(self, tv_symbols: list[str], jp_symbols: list[str]) -> None:
        """Register US / Index / ETF symbols for TV and JP symbols for Yahoo JP."""
        pending_bg_fetches: list[tuple[str, tuple[str, str, object, int]]] = []
        with getattr(self, "_registration_op_lock", None) or nullcontext():
            for sym in tv_symbols:
                self.tv_client.add_symbol(_normalize_tv_symbol(sym))
            for sym in jp_symbols:
                # Idempotent like register_symbol(): save_user_stocks() calls this
                # on every persistence, and re-tokenizing an already registered
                # symbol invalidated the in-flight PTS fetch from the previous
                # cycle (its result was dropped on token mismatch) while
                # submitting another 4-provider fetch chain. Outside the PTS
                # session that grew the unbounded executor queue every cycle.
                with self.store_lock:
                    if self._has_registration_locked("jp", sym):
                        continue
                    registration = self._activate_registration(sym, "jp")
                self.yahoojp_scraper.add_symbol(sym)
                if self._pts_cached_payload(sym) is None:
                    pending_bg_fetches.append((sym, registration))
        for sym, registration in pending_bg_fetches:

            def _bg_fetch(
                target_sym: str = sym,
                current_registration: tuple[str, str, object, int] = registration,
            ) -> None:
                try:
                    pts_payload = self._fetch_pts_with_fallback(target_sym)
                    if pts_payload:
                        self._handle_pts_update(pts_payload, registration=current_registration)
                except Exception as e:
                    logger.debug("Background PTS fetch failed for %s: %s", target_sym, e)

            try:
                if self._bg_executor is not None:
                    self._bg_executor.submit(_bg_fetch)
            except Exception as exc:
                logger.debug(
                    "Background PTS fetch could not be submitted for %s: %s",
                    sym,
                    exc,
                )

    def register_symbol(self, symbol: str, market: str) -> None:
        """Register a single symbol for realtime updates (incremental)."""
        with getattr(self, "_registration_op_lock", None) or nullcontext():
            with self.store_lock:
                if self._has_registration_locked(market, symbol):
                    return
                registration = self._activate_registration(symbol, market)
            if market in ("us", "idx"):
                self.tv_client.add_symbol(_normalize_tv_symbol(symbol))
            elif market == "jp":
                self.yahoojp_scraper.add_symbol(symbol)

                def _priority_fetch(
                    current_registration: tuple[str, str, object, int] = registration,
                ) -> None:
                    try:
                        payload = self.yahoojp_scraper._fetch_regular_with_fallback(symbol)
                        if payload:
                            self._handle_producer_update(
                                payload, registration=current_registration
                            )
                        if not self._registration_is_current(current_registration):
                            return
                        if is_pts_session() or self._pts_cached_payload(symbol) is None:
                            pts_payload = self._fetch_pts_with_fallback(symbol)
                            if pts_payload:
                                self._handle_pts_update(
                                    pts_payload, registration=current_registration
                                )
                    except Exception as e:
                        logger.debug("Priority fetch failed for %s: %s", symbol, e)

                try:
                    if self._bg_executor is not None:
                        self._bg_executor.submit(_priority_fetch)
                except Exception as exc:
                    logger.debug(
                        "Priority fetch could not be submitted for %s: %s",
                        symbol,
                        exc,
                    )

    def unregister_symbol(self, symbol: str, market: str) -> None:
        """Unregister a symbol and purge its stored quote state (incl. PTS).

        Keys actually purged from the market/PTS stores are queued as
        per-client tombstones so every connected mode-2 cursor learns the
        symbol is gone on its next delta poll (see ``_removed_market_keys``).
        Clients registering later never held the symbol in this engine and
        correctly receive no tombstone.
        """
        with getattr(self, "_registration_op_lock", None) or nullcontext():
            self._invalidate_registration(symbol, market)
            if market in ("us", "idx"):
                self.tv_client.remove_symbol(_normalize_tv_symbol(symbol))
            elif market == "jp":
                self.yahoojp_scraper.remove_symbol(symbol)
            purge_keys = set(_tv_purge_key_variants(symbol))
            purged_market_keys: set[str] = set()
            purged_pts_keys: set[str] = set()
            with self.store_lock:
                for key in list(self.market_store):
                    if key in purge_keys:
                        self.market_store.pop(key, None)
                        self.previous_store.pop(key, None)
                        self._dirty_symbols.discard(key)
                        purged_market_keys.add(key)
                        for client_state in self._client_states.values():
                            client_state.pop(key, None)
                        for client_pending in self._client_pending.values():
                            client_pending.discard(key)
                for pkey in purge_keys:
                    if pkey in self.pts_store:
                        purged_pts_keys.add(pkey)
                    self.pts_store.pop(pkey, None)
                    self.previous_pts_store.pop(pkey, None)
                    self._dirty_pts_symbols.discard(pkey)
                    for client_state in self._client_pts_states.values():
                        client_state.pop(pkey, None)
                    for client_pending in self._client_pts_pending.values():
                        client_pending.discard(pkey)
                if purged_market_keys:
                    for cid in self._client_states:
                        self._removed_market_keys.setdefault(cid, set()).update(
                            purged_market_keys
                        )
                if purged_pts_keys:
                    for cid in self._client_pts_states:
                        self._removed_pts_keys.setdefault(cid, set()).update(purged_pts_keys)
            if purged_market_keys or purged_pts_keys:
                self._notify_all_clients()

    def _drain_removed_tombstones_locked(
        self,
        removed_by_client: dict[str, set[str]],
        client_id: str | None,
        store: dict[str, TickerPayload],
        prev_store: dict[str, TickerPayload],
        deltas: dict[str, TickerPayload],
    ) -> None:
        """Fold queued removal tombstones into *deltas* (caller holds store_lock).

        A tombstone is ``{"symbol": key, "_removed": True}`` — the same
        removal marker the mode-1 diff path uses. It is emitted exactly once
        per client. A key that is back in *store* (unregister immediately
        followed by re-register + fresh quote before this poll) gets no
        tombstone: the pending-quote path already delivered/will deliver a
        real payload for it. The default (client-less) cursor predates
        per-client cursors, is never driven by the SSE stream, and keeps its
        historical no-tombstone behaviour.
        """
        if client_id is None:
            return
        for sym in removed_by_client.pop(client_id, set()):
            if sym in store or sym in deltas:
                continue
            deltas[sym] = {"symbol": sym, "_removed": True}
            prev_store.pop(sym, None)

    def get_market_snapshot(self, client_id: str | None = None) -> dict[str, TickerPayload]:
        """Return a copy of the current unified market snapshot.

        SVC-20: copy each per-symbol payload (matching ``get_market_deltas``)
        so a consumer mutating a returned payload cannot corrupt the live
        store shared by every SSE client.
        """
        with self.store_lock:
            if client_id is not None and client_id in self._client_last_seen:
                self._client_last_seen[client_id] = time.time()
            return {key: dict(value) for key, value in self.market_store.items()}

    def get_pts_snapshot(self) -> dict[str, TickerPayload]:
        """Return a copy of the current PTS quote snapshot.

        SVC-20: per-symbol payloads are copied, same as
        ``get_market_snapshot`` — snapshots must not alias the live store.
        """
        with self.store_lock:
            return {key: dict(value) for key, value in self.pts_store.items()}

    def get_market_deltas(self, client_id: str | None = None) -> dict[str, TickerPayload]:
        """Return symbols changed since the given client's last check."""
        deltas: dict[str, TickerPayload] = {}
        prev_store: dict[str, TickerPayload]
        pending: set[str]
        with self.store_lock:
            if client_id is not None:
                client_prev = self._client_states.get(client_id)
                client_pending = self._client_pending.get(client_id)
                if client_prev is None or client_pending is None:
                    return {}
                prev_store = client_prev
                pending = client_pending
            else:
                prev_store = self.previous_store
                pending = self._dirty_symbols
            if not prev_store:
                for sym, current in self.market_store.items():
                    deltas[sym] = dict(current)
                    prev_store[sym] = dict(current)
                pending.clear()
                # Empty-cursor case: a client seeded from an empty store
                # (or whose only symbol was just purged) has an empty
                # prev_store, so tombstones must drain here too — otherwise
                # they would sit queued forever and leak until disconnect.
                self._drain_removed_tombstones_locked(
                    self._removed_market_keys,
                    client_id,
                    self.market_store,
                    prev_store,
                    deltas,
                )
            else:
                for sym in list(pending):
                    cur = self.market_store.get(sym)
                    if cur is None:
                        pending.discard(sym)
                        continue
                    prev = prev_store.get(sym)
                    if (
                        not prev
                        or prev.get("price") != cur.get("price")
                        or prev.get("change") != cur.get("change")
                        or prev.get("change_percent") != cur.get("change_percent")
                        or prev.get("volume") != cur.get("volume")
                    ):
                        deltas[sym] = dict(cur)
                        prev_store[sym] = dict(cur)
                    pending.discard(sym)
                self._drain_removed_tombstones_locked(
                    self._removed_market_keys,
                    client_id,
                    self.market_store,
                    prev_store,
                    deltas,
                )
        if deltas:
            logger.debug(
                "[Realtime Engine] Market deltas generated for %d symbol(s): %s",
                len(deltas),
                list(deltas.keys()),
            )
        return deltas

    def get_pts_deltas(self, client_id: str | None = None) -> dict[str, TickerPayload]:
        """Return changed PTS quotes since the given client's last check."""
        deltas: dict[str, TickerPayload] = {}
        prev_store: dict[str, TickerPayload]
        pending: set[str]
        with self.store_lock:
            if client_id is not None:
                client_prev = self._client_pts_states.get(client_id)
                client_pending = self._client_pts_pending.get(client_id)
                if client_prev is None or client_pending is None:
                    return {}
                prev_store = client_prev
                pending = client_pending
            else:
                prev_store = self.previous_pts_store
                pending = self._dirty_pts_symbols
            if not prev_store:
                for sym, current in self.pts_store.items():
                    deltas[sym] = dict(current)
                    prev_store[sym] = dict(current)
                pending.clear()
                # Empty-cursor case: drain tombstones here as well (see
                # get_market_deltas) or they leak until disconnect.
                self._drain_removed_tombstones_locked(
                    self._removed_pts_keys,
                    client_id,
                    self.pts_store,
                    prev_store,
                    deltas,
                )
            else:
                for sym in list(pending):
                    cur = self.pts_store.get(sym)
                    if cur is None:
                        pending.discard(sym)
                        continue
                    prev = prev_store.get(sym)
                    if (
                        not prev
                        or prev.get("price") != cur.get("price")
                        or prev.get("volume") != cur.get("volume")
                        or prev.get("change") != cur.get("change")
                        or prev.get("change_percent") != cur.get("change_percent")
                        or prev.get("pts_time") != cur.get("pts_time")
                        or prev.get("pts_trading") != cur.get("pts_trading")
                    ):
                        deltas[sym] = dict(cur)
                        prev_store[sym] = dict(cur)
                    pending.discard(sym)
                self._drain_removed_tombstones_locked(
                    self._removed_pts_keys,
                    client_id,
                    self.pts_store,
                    prev_store,
                    deltas,
                )
        if deltas:
            logger.debug(
                "[Realtime Engine] PTS deltas generated for %d symbol(s): %s",
                len(deltas),
                list(deltas.keys()),
            )
        return deltas

    def _pts_cached_payload(self, symbol: str) -> TickerPayload | None:
        """Return the cached PTS quote for *symbol* (any key form), or None."""
        clean_sym = symbol.replace(".T", "").replace(".t", "")
        with self.store_lock:
            return (
                self.pts_store.get(symbol)
                or self.pts_store.get(f"{clean_sym}.T")
                or self.pts_store.get(clean_sym)
            )

    def _fetch_pts_with_fallback(
        self, symbol: str, *, use_primary: bool = True
    ) -> TickerPayload | None:
        """Fetch a PTS quote: Yahoo JP first, then SBI, Nikkei225JP, Minkabu.

        ``use_primary=False`` honours the primary source's per-symbol pause
        while still consulting the other providers.
        """
        # P-12: the PTS chain previously had no aggregate deadline; four
        # sequential slow providers could occupy the PTS worker for ~20s+.
        # Bound the whole chain; a hop only starts with >1s remaining.
        deadline = time.monotonic() + 12.0

        def _remaining() -> float:
            return deadline - time.monotonic()

        payload = self.yahoojp_scraper.fetch_pts_symbol(symbol) if use_primary else None
        if not payload and _remaining() > 1.0:
            try:
                payload = self.sbi_scraper.fetch_pts_quote(symbol)
                if payload:
                    logger.debug("[Realtime Engine] SBI PTS fallback quote for %s", symbol)
            except Exception as exc:
                logger.debug("SBI PTS fallback failed for %s: %s", symbol, exc)
        if not payload and _remaining() > 1.0:
            try:
                payload = self.nikkei225jp_scraper.fetch_pts_quote(symbol)
                if payload:
                    logger.debug("[Realtime Engine] Nikkei225JP PTS fallback quote for %s", symbol)
            except Exception as exc:
                logger.debug("Nikkei225JP PTS fallback failed for %s: %s", symbol, exc)
        if not payload and _remaining() > 1.0:
            try:
                payload = self.minkabu_scraper.fetch_pts_quote(symbol)
                if payload:
                    logger.debug("[Realtime Engine] Minkabu PTS fallback quote for %s", symbol)
            except Exception as exc:
                logger.debug("Minkabu PTS fallback failed for %s: %s", symbol, exc)
        return payload

    def _is_pts_worker_current_locked(self, epoch: int) -> bool:
        return bool(self.running and self._pts_epoch == epoch)

    def _is_pts_worker_current(self, epoch: int) -> bool:
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is None:
            return self._is_pts_worker_current_locked(epoch)
        with lock:
            return self._is_pts_worker_current_locked(epoch)

    def _is_pts_symbol_current(self, symbol: str) -> bool:
        """Return whether *symbol* is still registered in the JP scraper or user_jp."""
        if self.yahoojp_scraper._is_symbol_current(symbol):
            return True
        alias = symbol[:-2] if symbol.endswith((".T", ".t")) else f"{symbol}.T"
        try:
            from app_state import app_state

            if hasattr(app_state, "market") and app_state.market is not None:
                with app_state.market.user_stocks_lock:
                    user_jp = app_state.market.user_jp
                    return symbol in user_jp or alias in user_jp
        except Exception:
            return False
        return False

    def _pts_worker_loop(self, my_epoch: int | None = None) -> None:
        if my_epoch is None:
            lock = getattr(self, "_lifecycle_lock", None) or nullcontext()
            with lock:
                my_epoch = self._pts_epoch
        while self._is_pts_worker_current(my_epoch):
            try:
                now_ts = time.time()
                if (now_ts - self._last_stale_client_purge) > 60.0:
                    self._last_stale_client_purge = now_ts
                    self._purge_stale_clients()

                if not self.yahoojp_scraper._is_startup_ready():
                    _interruptible_sleep(lambda: self._is_pts_worker_current(my_epoch), 1.0)
                    continue

                if _is_scraper_blocked() or _is_yf_rate_limited():
                    market = _scraper_market_state()
                    remains = (
                        market.scraper_block_clears_in()
                        if market and hasattr(market, "scraper_block_clears_in")
                        else 2.0
                    )
                    sleep_time = max(2.0, min(remains, 5.0)) if remains > 0 else 2.0
                    _interruptible_sleep(
                        lambda: self._is_pts_worker_current(my_epoch), sleep_time
                    )
                    continue

                active = is_pts_session()
                interval = PTS_POLL_INTERVAL_ACTIVE if active else PTS_POLL_INTERVAL_IDLE

                with self.yahoojp_scraper.lock:
                    scraper_symbols = list(self.yahoojp_scraper.symbols)

                user_jp_symbols: set[str] = set()
                try:
                    from app_state import app_state

                    if hasattr(app_state, "market") and app_state.market is not None:
                        with app_state.market.user_stocks_lock:
                            user_jp_symbols = set(app_state.market.user_jp.keys())
                except Exception as exc:
                    logger.warning(
                        "[Realtime Engine] Failed to read user_jp symbols for PTS polling: %s",
                        exc,
                    )

                target_symbols = _dedupe_pts_symbols(scraper_symbols, user_jp_symbols)
                primary_active = set(
                    self.yahoojp_scraper._active_symbols(target_symbols, kind="pts")
                )

                now_ts = time.time()
                for sym in target_symbols:
                    if not self._is_pts_worker_current(my_epoch):
                        break
                    cached_payload = self._pts_cached_payload(sym)
                    is_stale = (
                        cached_payload is not None
                        and (now_ts - cached_payload.get("updated_at", 0.0))
                        > PTS_CACHE_STALE_SECONDS
                    )
                    if active or cached_payload is None or is_stale:
                        store_lock = getattr(self, "store_lock", None)
                        pts_registration = None
                        if store_lock is not None:
                            with store_lock:
                                reg_tokens = getattr(self, "_registration_tokens", None)
                                reg_alias = sym
                                reg_token = None
                                if isinstance(reg_tokens, dict):
                                    for alias in self._jp_alias_keys(sym):
                                        tok = reg_tokens.get(("jp", alias))
                                        if tok is not None:
                                            reg_alias = alias
                                            reg_token = tok
                                            break
                                if reg_token is not None:
                                    pts_registration = (
                                        "jp",
                                        reg_alias,
                                        reg_token,
                                        getattr(self, "_engine_epoch", 0),
                                    )
                        fetch_tracker = self._pts_fetch_tracker()
                        if fetch_tracker is not None:
                            fetch_tracker.clear()
                        try:
                            payload = self._fetch_pts_with_fallback(
                                sym, use_primary=sym in primary_active
                            )
                        finally:
                            if fetch_tracker is not None:
                                fetch_tracker.set()
                        if (
                            payload
                            and self._is_pts_worker_current(my_epoch)
                            and self._is_pts_symbol_current(sym)
                        ):
                            if pts_registration is not None:
                                try:
                                    self._handle_pts_update(
                                        payload, registration=pts_registration
                                    )
                                except TypeError as exc:
                                    if "registration" not in str(exc):
                                        raise
                                    if self._registration_is_current(pts_registration):
                                        self._handle_pts_update(payload)
                            else:
                                self._handle_pts_update(payload)
                        from constants import SCRAPER_REQUEST_STAGGER_SEC

                        # Interruptible: a plain sleep keeps stop()/restart()
                        # waiting for the full stagger after shutdown begins.
                        _interruptible_sleep(
                            lambda: self._is_pts_worker_current(my_epoch),
                            SCRAPER_REQUEST_STAGGER_SEC,
                        )

                _interruptible_sleep(lambda: self._is_pts_worker_current(my_epoch), interval)
            except Exception as exc:
                logger.error("[Realtime Engine] PTS worker loop error: %s", exc)
                _interruptible_sleep(lambda: self._is_pts_worker_current(my_epoch), 2.0)

    def worker_threads(self) -> list[threading.Thread]:
        """Return the engine's internal producer threads (watchdog target)."""
        threads: list[threading.Thread] = []
        lifecycle_lock = getattr(self, "_lifecycle_lock", None) or nullcontext()
        with lifecycle_lock:
            tv_lock = getattr(self.tv_client, "_lifecycle_lock", None) or nullcontext()
            with tv_lock:
                tv_thread = self.tv_client.thread
            scraper_lock = getattr(self.yahoojp_scraper, "_lifecycle_lock", None) or nullcontext()
            with scraper_lock:
                scraper_thread = self.yahoojp_scraper.thread
            pts_thread = self.pts_thread
        if tv_thread is not None:
            threads.append(tv_thread)
        if scraper_thread is not None:
            threads.append(scraper_thread)
        if pts_thread is not None:
            threads.append(pts_thread)
        return threads

    def missing_worker_names(self) -> list[str]:
        """Return expected producer thread names missing while the engine is running."""
        lifecycle_lock = getattr(self, "_lifecycle_lock", None) or nullcontext()
        with lifecycle_lock:
            if not self.running:
                return []
            tv_lock = getattr(self.tv_client, "_lifecycle_lock", None) or nullcontext()
            with tv_lock:
                tv_thread = self.tv_client.thread
            scraper_lock = getattr(self.yahoojp_scraper, "_lifecycle_lock", None) or nullcontext()
            with scraper_lock:
                scraper_thread = self.yahoojp_scraper.thread
            pts_thread = self.pts_thread
        missing: list[str] = []
        if tv_thread is None:
            missing.append("TradingViewWSWorker")
        if scraper_thread is None:
            missing.append("YahooJPScraperWorker")
        if pts_thread is None:
            missing.append("JPPTSWorker")
        return missing

    def restart(self) -> None:
        """Stop and restart the engine producers (crash recovery)."""
        op_lock = getattr(self, "_lifecycle_op_lock", None) or nullcontext()
        state_lock = getattr(self, "_lifecycle_lock", None) or nullcontext()
        with op_lock:
            with state_lock:
                self._restart_pending = True
            try:
                stopped_cleanly = self.stop(_for_restart=True)
            except Exception as exc:
                logger.warning("Realtime engine stop during restart failed: %s", exc)
                stopped_cleanly = False
            with state_lock:
                thread = self.pts_thread
                scraper_thread = getattr(getattr(self, "yahoojp_scraper", None), "thread", None)
                tv_thread = getattr(getattr(self, "tv_client", None), "thread", None)
            if (
                isinstance(scraper_thread, threading.Thread)
                and scraper_thread is not threading.current_thread()
                and scraper_thread.is_alive()
            ) or (
                isinstance(tv_thread, threading.Thread)
                and tv_thread is not threading.current_thread()
                and tv_thread.is_alive()
            ):
                logger.warning(
                    "Realtime engine restart deferred: producer worker is still running"
                )
                return
            if (
                thread is not None
                and thread is not threading.current_thread()
                and thread.is_alive()
            ):
                if stopped_cleanly is False:
                    logger.warning(
                        "Realtime engine restart deferred: previous PTS worker"
                        " is still running (stop reported an incomplete shutdown)"
                    )
                    return
                thread.join(timeout=PTS_JOIN_TIMEOUT_SEC)
                if thread.is_alive():
                    logger.warning(
                        "Realtime engine restart deferred: previous PTS worker is still running"
                    )
                    return
            time.sleep(1.0)
            try:
                self.start()
            except Exception as exc:
                logger.warning("Realtime engine restart failed: %s", exc)

    def start(self) -> None:
        op_lock = getattr(self, "_lifecycle_op_lock", None) or nullcontext()
        state_lock = getattr(self, "_lifecycle_lock", None) or nullcontext()
        with op_lock, state_lock:
            if not self.running:
                if self.pts_thread is not None and self.pts_thread.is_alive():
                    raise RuntimeError("previous PTS worker is still running")
                scraper_thread = getattr(getattr(self, "yahoojp_scraper", None), "thread", None)
                if isinstance(scraper_thread, threading.Thread) and scraper_thread.is_alive():
                    raise RuntimeError("previous YahooJP scraper worker is still running")
                self.running = True
                self._restart_pending = False
                logger.info("Starting RealtimeMarketEngine producers...")
                created_executor: DaemonThreadPoolExecutor | None = None
                try:
                    reg_tokens = getattr(self, "_registration_tokens", None)
                    scraper = getattr(self, "yahoojp_scraper", None)
                    scraper_syms = getattr(scraper, "symbols", None)
                    if isinstance(reg_tokens, dict) and isinstance(
                        scraper_syms, (set, list, tuple)
                    ):
                        scraper_lock = getattr(scraper, "lock", None)
                        with scraper_lock if scraper_lock is not None else nullcontext():
                            scraper_syms_snapshot = list(scraper_syms)
                        with self.store_lock:
                            for sym in scraper_syms_snapshot:
                                reg_tokens.setdefault(("jp", sym), object())
                    if self._bg_executor is None or getattr(self._bg_executor, "_shutdown", True):
                        created_executor = DaemonThreadPoolExecutor(
                            max_workers=4, max_queue_size=64, thread_name_prefix="RealtimeBg"
                        )
                        self._bg_executor = created_executor
                    self.tv_client.start()
                    self.yahoojp_scraper.start()
                    self._pts_epoch += 1
                    pts_epoch = self._pts_epoch
                    self.pts_thread = threading.Thread(
                        target=self._pts_worker_loop,
                        args=(pts_epoch,),
                        daemon=True,
                        name="JPPTSWorker",
                    )
                    self.pts_thread.start()
                except Exception:
                    self.running = False
                    try:
                        self.tv_client.stop()
                    except Exception:
                        pass
                    try:
                        self.yahoojp_scraper.stop()
                    except Exception:
                        pass
                    if created_executor is not None:
                        try:
                            created_executor.shutdown(wait=False, cancel_futures=True)
                        except Exception:
                            pass
                        if self._bg_executor is created_executor:
                            self._bg_executor = None
                    raise

    def _pts_fetch_tracker(self) -> threading.Event | None:
        """Fetch-idle event, or None for engines built without __init__.

        Some tests construct the engine via ``object.__new__`` with only the
        attributes the loop needs; tracking there is best-effort and the
        drain is skipped (pre-existing behavior).
        """
        return getattr(self, "_pts_fetch_idle", None)

    def _drain_pts_fetch(self) -> bool:
        """Wait out an in-flight PTS fetch (bounded); True when idle.

        Instant when no fetch is running, so stop() never burns join time
        inside a hung fallback HTTP chain.
        """
        tracker = self._pts_fetch_tracker()
        if tracker is None or tracker.is_set():
            return True
        tracker.wait(timeout=PTS_FETCH_DRAIN_TIMEOUT_SEC)
        return tracker.is_set()

    def stop(self, *, _for_restart: bool = False) -> bool:
        """Stop the engine producers.

        Returns True when the PTS worker is fully stopped, False when it is
        still alive after the bounded in-flight fetch drain (callers must
        treat False as "restart deferred", never as stopped).
        """
        op_lock = getattr(self, "_lifecycle_op_lock", None) or nullcontext()
        state_lock = getattr(self, "_lifecycle_lock", None) or nullcontext()
        with op_lock:
            with state_lock:
                with self.store_lock:
                    self._engine_epoch += 1
                    self._registration_tokens.clear()
                self.running = False
                if not _for_restart:
                    self._restart_pending = False
                self._pts_epoch += 1
                thread = self.pts_thread
                bg_executor = getattr(self, "_bg_executor", None)
            # Stop active network producers and executor immediately BEFORE
            # waiting on any in-flight PTS HTTP drain (up to 35s) so they stop
            # emitting upstream traffic and mutating market_store promptly.
            try:
                if bg_executor is not None:
                    bg_executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                logger.debug("Failed shutting down realtime bg executor: %s", exc)
            self.tv_client.stop()
            self.yahoojp_scraper.stop()
            # Release _lifecycle_lock before draining/joining so _pts_worker_loop
            # can check _is_pts_worker_current() and exit without deadlocking.
            if (
                thread is not None
                and thread is not threading.current_thread()
                and thread.is_alive()
            ):
                tracker = self._pts_fetch_tracker()
                if tracker is not None and not tracker.is_set():
                    # Active fetch in-flight: wait for bounded drain.
                    drained = self._drain_pts_fetch()
                    if thread.is_alive():
                        # Give thread time to exit its loop once fetch completed (or 2.0s grace on timeout).
                        thread.join(timeout=5.0 if drained else 2.0)
                else:
                    # Idle worker: sleeps abort promptly on running=False.
                    thread.join(timeout=5.0)
                    if thread.is_alive():
                        drained = self._drain_pts_fetch()
                        if thread.is_alive():
                            # Give the worker thread time to exit once the fetch drained.
                            thread.join(timeout=5.0 if drained else 2.0)
            with state_lock:
                if self.pts_thread is not None and not self.pts_thread.is_alive():
                    self.pts_thread = None
                pts_stopped = self.pts_thread is None
                scraper_thread = getattr(getattr(self, "yahoojp_scraper", None), "thread", None)
                scraper_alive = isinstance(scraper_thread, threading.Thread) and scraper_thread.is_alive()
                tv_thread = getattr(getattr(self, "tv_client", None), "thread", None)
                tv_alive = isinstance(tv_thread, threading.Thread) and tv_thread.is_alive()
            if pts_stopped and not scraper_alive:
                self.yahoojp_scraper.close()
            else:
                logger.warning(
                    "Skipping scraper session close in stop() while worker thread is still alive "
                    "(pts_stopped=%s scraper_alive=%s)",
                    pts_stopped,
                    scraper_alive,
                )
            return pts_stopped and not scraper_alive and not tv_alive
