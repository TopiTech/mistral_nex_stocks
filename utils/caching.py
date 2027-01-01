import hashlib
import logging
import threading
import weakref
from typing import Any

from cachetools import TTLCache

from constants import CACHE_DURATION, STOCK_HISTORY_CACHE_MAXSIZE

logger = logging.getLogger(__name__)

_CACHE_KEY_MAX_LENGTH = 256
_CACHE_KEY_DIGEST_LENGTH = 64
_CACHE_KEY_HASH_MARKER = "~"


class CacheState:
    """Global TTLCache and fetch event manager.

    Lock Hierarchy & Deadlock Prevention Rules:
    -------------------------------------------
    Lock ordering (ascending granularity):
      1. self.stats_lock       - lightweight, short duration only
      2. self.fetch_events_lock - guard for concurrent fetch Events
      3. self.cache_lock        - protects in-memory cache dicts (TTLCache)
      4. self.file_lock         - file storage writes (I/O bound)
      5. self.sse_data_lock     - RLock for SSE shared memory (broadest scope)

    To prevent deadlocks:
    - Always acquire locks in the order listed above (ascending).
    - Never acquire multiple locks concurrently (no nested lock holds).
    - Use locks in a short, localized scope.
    - Prefer RLock over Lock when the same thread may re-enter.
    """

    caches: dict[int, TTLCache]
    cache_lock: threading.Lock
    file_lock: threading.Lock
    fetch_events: dict[tuple[str, int], threading.Event]
    fetch_events_lock: threading.Lock
    invalidated_events: weakref.WeakSet[threading.Event]
    inflight_tokens: dict[tuple[str, int], object]
    sse_data_lock: threading.RLock
    stats_lock: threading.Lock
    cache_hits: int
    cache_misses: int

    def __init__(self) -> None:
        self.caches = {}  # Map of duration -> TTLCache
        self.cache_lock = threading.Lock()
        self.file_lock = threading.Lock()
        self.fetch_events = {}
        self.fetch_events_lock = threading.Lock()
        self.invalidated_events = weakref.WeakSet()
        self.inflight_tokens = {}
        self.sse_data_lock = threading.RLock()
        self.stats_lock = threading.Lock()
        self.cache_hits = 0
        self.cache_misses = 0

    def record_hit(self) -> None:
        with self.stats_lock:
            self.cache_hits += 1

    def record_miss(self) -> None:
        with self.stats_lock:
            self.cache_misses += 1

    def get_stats(self) -> dict[str, Any]:
        with self.stats_lock:
            total = self.cache_hits + self.cache_misses
            hit_rate = (self.cache_hits / total * 100) if total > 0 else 0.0
            return {
                "hits": self.cache_hits,
                "misses": self.cache_misses,
                "total": total,
                "hit_rate_pct": round(hit_rate, 2),
            }

    def reset_stats(self) -> None:
        with self.stats_lock:
            self.cache_hits = 0
            self.cache_misses = 0


global_cache = CacheState()


def history_short_cache_key(symbol: str, period: str, interval: str) -> str:
    """Canonical in-memory short-cache key for a yfinance history fetch.

    Single source of truth for the ``history_short_{symbol}_{period}_{interval}``
    key used by both ``services.stock_service`` and ``services.stock_provider``.
    Keeping the format in one place prevents drift when the key scheme changes.
    """
    return f"history_short_{symbol}_{period}_{interval}"


def history_short_payload_cache_key(symbol: str, period: str, interval: str = "auto") -> str:
    """Canonical short-cache key for a serialized history payload (API response)."""
    return f"history_short_payload_{symbol}_{period}_{interval}"


def history_frame_disk_key(symbol: str, period: str, interval: str = "1d") -> str:
    """Canonical disk-cache key for a raw OHLCV history frame.

    Every dimension of the upstream query must be part of the key.  The
    previous key (``hist_df_{symbol}_{period}``) described only two of the
    three, so a fallback read for ``interval="5m"`` could return a daily frame
    written by the sync path (which always fetches ``1d``) while the response
    still reported the requested interval.
    """
    return f"hist_df_{symbol}_{period}_{interval}"


def legacy_history_frame_disk_key(symbol: str, period: str) -> str:
    """Pre-interval disk-cache key, kept readable for daily data only.

    Entries written by older builds carry no interval; they are
    indistinguishable from a daily fetch, so only a daily request may fall
    back to them (and they are never written again).
    """
    return f"hist_df_{symbol}_{period}"


def sanitize_cache_key(key):
    """キャッシュキーを安全にサニタイズし、長いキーの衝突も防ぐ。

    Description: ASCIIの安全文字（英数字と ``_`` ``-`` ``.`` ``:``）はそのまま残し、
    それ以外の文字はUTF-8バイト単位の ``%XX``（大文字 hex）にパーセントエンコードする。
    アンダースコア ``_`` はそのまま残すため ``search_a!b`` → ``search_a%21b`` と
    ``search_a_b`` → ``search_a_b`` が衝突せず、異なる実キーが同一キャッシュキーに
    正規化される問題（UTIL-2）を解消する。``%`` 自体は ``%25`` にエンコードして
    可逆性を保つ。エンコード結果が256文字を超える場合は、先頭を保持したうえで
    元のキー全体のSHA-256ダイジェストを付加する。単純な末尾切り詰めによる
    異なる入力のキャッシュ衝突（検索結果の混在など）を防ぐ。
    """
    if not isinstance(key, str):
        key = str(key)
    sanitized: list[str] = []
    for ch in key:
        if ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in "_.-:":
            sanitized.append(ch)
        else:
            # ``surrogatepass`` keeps the encoding total: a key carrying a lone
            # surrogate (never valid UTF-8) must not raise from a sanitizer.
            sanitized.extend(f"%{byte:02X}" for byte in ch.encode("utf-8", errors="surrogatepass"))
    encoded = "".join(sanitized)
    if len(encoded) <= _CACHE_KEY_MAX_LENGTH:
        return encoded

    digest = hashlib.sha256(key.encode("utf-8", errors="surrogatepass")).hexdigest()
    prefix_length = _CACHE_KEY_MAX_LENGTH - len(_CACHE_KEY_HASH_MARKER) - _CACHE_KEY_DIGEST_LENGTH
    return encoded[:prefix_length] + _CACHE_KEY_HASH_MARKER + digest


class _CacheFetching:
    """Sentinel returned by get_cached() when a concurrent fetcher is still
    running and the waiting caller timed out.

    Unlike ``None`` (which callers historically treated as "empty data" and
    converted into empty result sets), this sentinel lets callers distinguish
    "fetch in progress" from "no data". It is falsy so existing
    ``if result:`` / ``bool(result)`` checks keep working.
    """

    def __bool__(self):
        return False


CACHE_FETCHING = _CacheFetching()


def _passes_cache_validator(valid_func: Any, value: Any, safe_key: str) -> bool:
    """Apply a caller-supplied cache validator without leaking its failures.

    A validator that raises or returns a falsy value treats the value as
    invalid (miss), matching the historical hit-path contract. All cache
    read/write paths share this helper so waiters cannot return a value the
    hit path would reject, and a fresh fetch whose validator raises is still
    returned to the caller (just not cached).
    """
    if valid_func is None:
        return True
    try:
        return bool(valid_func(value))
    except Exception as exc:
        logger.debug("Cache validator failed for key=%s: %s", safe_key, exc)
        return False


def get_cached(key, fetch_func, duration=CACHE_DURATION, valid_func=None):
    """キャッシュ取得かつスタンペード防止"""
    safe_key = sanitize_cache_key(key)

    # Single lookup per critical section: ``key in cache`` followed by
    # ``cache[key]`` evaluates TTL expiry twice, so an entry that expires
    # between the two operations raises KeyError even though the lock is held.
    # See ``_get_cached_value_if_present`` below for the same single-lookup rule.
    cached_value: Any = None
    cache_hit = False
    with global_cache.cache_lock:
        if duration not in global_cache.caches:
            global_cache.caches[duration] = TTLCache(
                maxsize=STOCK_HISTORY_CACHE_MAXSIZE, ttl=duration
            )
        cache_bucket = global_cache.caches[duration]
        sentinel = object()
        try:
            candidate = cache_bucket[safe_key]
        except KeyError:
            # TTLCache raises KeyError for an entry that expired after the
            # bucket was resolved. Treat it as a normal miss and fetch below.
            candidate = sentinel
        if candidate is not sentinel:
            cached_value = candidate
            cache_hit = _passes_cache_validator(valid_func, cached_value, safe_key)
            if not cache_hit:
                # A direct cache write or an older application version may have
                # left an invalid value in the bucket. Do not keep serving it
                # until TTL expiry; let the normal stampede-protected fetch path
                # replace it.
                cache_bucket.pop(safe_key, None)
    if cache_hit:
        # Keep stats_lock acquisition outside cache_lock to preserve the lock
        # hierarchy documented by CacheState.
        global_cache.record_hit()
        return cached_value

    global_cache.record_miss()

    # The fetch-event must be keyed by (safe_key, duration): two callers asking
    # for the same key with DIFFERENT TTLs must not share one in-flight event,
    # otherwise the second caller waits on the first but then finds its own
    # duration bucket empty and returns None (silently dropping the fetch).
    fetch_key = (safe_key, duration)

    fetch_token = object()
    with global_cache.fetch_events_lock:
        if fetch_key in global_cache.fetch_events:
            ev = global_cache.fetch_events[fetch_key]
            is_fetcher = False
        else:
            ev = threading.Event()
            global_cache.fetch_events[fetch_key] = ev
            is_fetcher = True
            # Register the in-flight token in the SAME critical section that
            # publishes the fetch event: an invalidation running between the
            # two would see neither, and this fetch could then repopulate the
            # cache with pre-invalidation data for the full TTL. Lock order
            # fetch_events_lock -> cache_lock matches the clear_* helpers.
            with global_cache.cache_lock:
                global_cache.inflight_tokens[fetch_key] = fetch_token

    if not is_fetcher:
        signaled = ev.wait(timeout=10)
        with global_cache.fetch_events_lock:
            was_invalidated = ev in global_cache.invalidated_events
        waiter_value: Any = None
        waiter_hit = False
        with global_cache.cache_lock:
            cache = global_cache.caches.get(duration)
            if cache is not None:
                try:
                    waiter_value = cache[safe_key]
                    waiter_hit = True
                except KeyError:
                    # The entry expired while this caller waited for the
                    # fetcher; fall through to the no-data result.
                    pass
                if waiter_hit and not _passes_cache_validator(
                    valid_func, waiter_value, safe_key
                ):
                    # Mirror the hit path: never return a value the validator
                    # rejects, and evict it so the next lookup fetches fresh.
                    cache.pop(safe_key, None)
                    waiter_hit = False
        if waiter_hit:
            return waiter_value
        # Timed out, or the awaited in-flight fetch was invalidated before
        # completion: return CACHE_FETCHING so callers do not treat an
        # invalidated wait as a negative-cache failure.
        return CACHE_FETCHING if (not signaled or was_invalidated) else None

    try:
        result = fetch_func()
        if _passes_cache_validator(valid_func, result, safe_key):
            with global_cache.cache_lock:
                # Only populate the cache if no invalidation cleared this key while
                # ``fetch_func()`` was executing in-flight.
                if global_cache.inflight_tokens.get(fetch_key) is fetch_token:
                    if duration not in global_cache.caches:
                        global_cache.caches[duration] = TTLCache(
                            maxsize=STOCK_HISTORY_CACHE_MAXSIZE, ttl=duration
                        )
                    global_cache.caches[duration][safe_key] = result
        return result
    finally:
        with global_cache.cache_lock:
            if global_cache.inflight_tokens.get(fetch_key) is fetch_token:
                global_cache.inflight_tokens.pop(fetch_key, None)
        with global_cache.fetch_events_lock:
            if global_cache.fetch_events.get(fetch_key) is ev:
                global_cache.fetch_events.pop(fetch_key, None)
        ev.set()


def peek_cached(key, duration=CACHE_DURATION):
    """Retrieve a value from the cache if it exists, without triggering stampede prevention or blocking."""
    safe_key = sanitize_cache_key(key)
    with global_cache.cache_lock:
        cache = global_cache.caches.get(duration)
        if cache is not None:
            try:
                return cache[safe_key]
            except KeyError:
                return None
    return None


def clear_cache_prefix(prefix):
    """Clears all cached items starting with the given prefix."""
    prefix_text = sanitize_cache_key(str(prefix))
    max_prefix_len = _CACHE_KEY_MAX_LENGTH - len(_CACHE_KEY_HASH_MARKER) - _CACHE_KEY_DIGEST_LENGTH
    hashed_head = (
        prefix_text[:max_prefix_len] + _CACHE_KEY_HASH_MARKER
        if len(prefix_text) > max_prefix_len
        else None
    )
    with global_cache.fetch_events_lock:
        events_to_invalidate = [
            fk
            for fk in list(global_cache.fetch_events.keys())
            if isinstance(fk[0], str)
            and (
                fk[0] == prefix_text
                or fk[0].startswith(prefix_text)
                or (hashed_head is not None and fk[0].startswith(hashed_head))
            )
        ]
        invalidated_events: list[threading.Event] = []
        for fk in events_to_invalidate:
            ev = global_cache.fetch_events.pop(fk, None)
            if ev is not None:
                global_cache.invalidated_events.add(ev)
                invalidated_events.append(ev)
        with global_cache.cache_lock:
            for cache in global_cache.caches.values():
                keys_to_delete = [
                    k
                    for k in list(cache.keys())
                    if isinstance(k, str)
                    and (
                        k == prefix_text
                        or k.startswith(prefix_text)
                        or (hashed_head is not None and k.startswith(hashed_head))
                    )
                ]
                for k in keys_to_delete:
                    cache.pop(k, None)
            inflight_to_invalidate = [
                fk
                for fk in list(global_cache.inflight_tokens.keys())
                if isinstance(fk[0], str)
                and (
                    fk[0] == prefix_text
                    or fk[0].startswith(prefix_text)
                    or (hashed_head is not None and fk[0].startswith(hashed_head))
                )
            ]
            for fk in inflight_to_invalidate:
                global_cache.inflight_tokens.pop(fk, None)
    for ev in invalidated_events:
        ev.set()


def clear_cache_key(key: str) -> None:
    """Clears a specific cached item by exact key across all cache buckets."""
    safe_key = sanitize_cache_key(key)
    invalidated_events: list[threading.Event] = []
    with global_cache.fetch_events_lock:
        events_to_invalidate = [
            fk for fk in list(global_cache.fetch_events.keys()) if fk[0] == safe_key
        ]
        for fk in events_to_invalidate:
            ev = global_cache.fetch_events.pop(fk, None)
            if ev is not None:
                global_cache.invalidated_events.add(ev)
                invalidated_events.append(ev)
        with global_cache.cache_lock:
            for cache in global_cache.caches.values():
                cache.pop(safe_key, None)
            inflight_to_invalidate = [
                fk for fk in list(global_cache.inflight_tokens.keys()) if fk[0] == safe_key
            ]
            for fk in inflight_to_invalidate:
                global_cache.inflight_tokens.pop(fk, None)
    for ev in invalidated_events:
        ev.set()


def clear_cache_key_in_bucket(key: str, duration: int) -> None:
    """Clear a specific cached item only from the TTL bucket for *duration*."""
    safe_key = sanitize_cache_key(key)
    ev: threading.Event | None = None
    with global_cache.fetch_events_lock:
        ev = global_cache.fetch_events.pop((safe_key, duration), None)
        if ev is not None:
            global_cache.invalidated_events.add(ev)
        with global_cache.cache_lock:
            cache = global_cache.caches.get(duration)
            if cache is not None:
                cache.pop(safe_key, None)
            global_cache.inflight_tokens.pop((safe_key, duration), None)
    if ev is not None:
        ev.set()


def _ensure_cache_bucket(duration):
    """Ensures a TTLCache bucket exists for the given duration."""
    with global_cache.cache_lock:
        if duration not in global_cache.caches:
            global_cache.caches[duration] = TTLCache(
                maxsize=STOCK_HISTORY_CACHE_MAXSIZE, ttl=duration
            )
        return global_cache.caches[duration]


def _has_cached_key(key, duration):
    """Check if a specific key is present in the cache for a given duration."""
    safe = sanitize_cache_key(key)
    with global_cache.cache_lock:
        cache = global_cache.caches.get(duration)
        return bool(cache and safe in cache)


def _set_cached_value(key, value, duration):
    """Explicitly set a value in the cache bucket."""
    safe = sanitize_cache_key(key)
    with global_cache.cache_lock:
        if duration not in global_cache.caches:
            global_cache.caches[duration] = TTLCache(
                maxsize=STOCK_HISTORY_CACHE_MAXSIZE, ttl=duration
            )
        global_cache.caches[duration][safe] = value


def _get_cached_value(key, duration, default=None):
    """Retrieve a value from the cache bucket without triggering a fetch."""
    safe = sanitize_cache_key(key)
    with global_cache.cache_lock:
        cache = global_cache.caches.get(duration)
        if cache is None:
            return default
        try:
            return cache[safe]
        except KeyError:
            return default


def _get_cached_value_if_present(key, duration, default=None) -> tuple[bool, Any]:
    """Return ``(present, value)`` for one cache key in one critical section.

    Callers must not emulate this with ``_has_cached_key()`` followed by
    ``_get_cached_value()``: those take the lock (and therefore evaluate TTL
    expiry) twice, so a key that expires between the calls looks absent even
    though the caller already committed to using it — which turns a cache hit
    into a duplicate background fetch.

    The lookup itself is a single item access (``cache[key]``) so membership
    and value come from the same expiry evaluation. ``present`` distinguishes a
    missing key from a stored value that equals ``default`` (e.g. ``None``).
    """
    safe = sanitize_cache_key(key)
    with global_cache.cache_lock:
        cache = global_cache.caches.get(duration)
        if cache is None:
            return False, default
        try:
            # Single lookup: cachetools' ``get``/``in`` helpers re-evaluate
            # expiry, so a value can expire between their membership test and
            # the value lookup and raise KeyError from ``get`` itself.
            return True, cache[safe]
        except KeyError:
            return False, default


def get_cached_context_with_negative_cache(
    key, fetch_func, success_ttl=600, negative_ttl=90, bypass_negative_cache=False
):
    """ネガティブキャッシュ付きでコンテキストを取得する。"""
    neg_key = f"{key}__negative"
    if not bypass_negative_cache and _has_cached_key(neg_key, negative_ttl):
        return ""

    result = get_cached(
        key,
        fetch_func,
        duration=success_ttl,
        valid_func=lambda x: bool(isinstance(x, str) and x.strip()),
    )
    if result is CACHE_FETCHING:
        # A concurrent fetch for this key is still running and this caller
        # timed out waiting for it. Do NOT write the negative cache here: the
        # in-flight fetch may succeed right after and populate the positive
        # cache, and poisoning the negative entry would suppress that success
        # for the whole negative TTL.
        return ""
    text = result if isinstance(result, str) else ""
    if text.strip():
        if bypass_negative_cache:
            clear_cache_key(neg_key)
        return text

    if not bypass_negative_cache and negative_ttl > 0:
        _set_cached_value(neg_key, True, negative_ttl)
    return text
