"""
ai_state.py - AI service state management (Mistral, LangSearch, chat history).

Extracted from app_state.py to reduce module complexity.
"""

import logging
import math
import ssl
import threading
import time
from collections import deque
from typing import Any, ClassVar

import httpx
from cachetools import LRUCache, TTLCache

from constants import (
    DEFAULT_USDJPY_RATE,
    MISTRAL_API_TIMEOUT_SEC,
    MISTRAL_BASE_URL,
    STREAM_CHAT_MAX_CONCURRENT,
)
from market_state import read_usdjpy_snapshot_from

logger = logging.getLogger("backend")


def _tracked_usdjpy_rate() -> float:
    """Best-effort read of the tracked USD/JPY rate (0.0 when unavailable).

    The import is local: app_state aggregates this module, so a module-level
    back-import would be circular.
    """
    try:
        from app_state import app_state

        market = app_state.market
        snapshot = read_usdjpy_snapshot_from(market)
        if snapshot is not None:
            rate, _ = snapshot
        else:
            raw_rate = getattr(market, "last_usdjpy_rate", 0.0)
            rate = float(raw_rate or 0.0)
        return rate if math.isfinite(rate) else 0.0
    except Exception:
        return 0.0


class AIState:
    """Manages Mistral, LangSearch, and chat history state."""

    # Maximum distinct model keys tracked in per-model usage maps so arbitrary
    # gateway/user model strings cannot grow memory without bound; overflow
    # tokens still accumulate in provider totals and surface under "unknown".
    _MAX_TRACKED_MODELS: ClassVar[int] = 128

    # Pricing per 1M tokens in USD
    _MISTRAL_PRICING: ClassVar[dict[str, dict[str, float]]] = {
        "mistral-small-2603": {"prompt": 0.10, "completion": 0.30},
        "mistral-small-latest": {"prompt": 0.10, "completion": 0.30},
        "mistral-medium-2604": {"prompt": 0.40, "completion": 1.20},
        "mistral-medium-3.5": {"prompt": 0.40, "completion": 1.20},
        "mistral-medium-3-5": {"prompt": 0.40, "completion": 1.20},
        "mistral-medium-latest": {"prompt": 0.40, "completion": 1.20},
        "mistral-large-2512": {"prompt": 2.00, "completion": 6.00},
        "mistral-large-4-0": {"prompt": 2.00, "completion": 6.00},
        "mistral-large-latest": {"prompt": 2.00, "completion": 6.00},
        "ministral-8b-latest": {"prompt": 0.10, "completion": 0.10},
        "ministral-3b-latest": {"prompt": 0.04, "completion": 0.04},
        "codestral-latest": {"prompt": 0.30, "completion": 0.90},
        "pixtral-large-latest": {"prompt": 2.00, "completion": 6.00},
        "pixtral-12b-2409": {"prompt": 0.15, "completion": 0.15},
        "mistral-embed": {"prompt": 0.10, "completion": 0.00},
    }

    # Fallback rates (per 1M tokens, USD) for models missing from the table
    # above and for model-less residual tokens. H-3 (2026-12-16): pricing an
    # unknown model at the cheapest known rate understated Large-class usage
    # by ~20x. Use the Small-class rates — the most common tier — and mark
    # such rows with ``pricing_estimated`` so the dashboard never presents
    # them as exact. The table itself is the single source of truth.
    _UNKNOWN_MODEL_PRICING: ClassVar[dict[str, float]] = {"prompt": 0.10, "completion": 0.30}

    def __init__(self):
        self.mistral_call_semaphore = threading.Semaphore(3)
        self.mistral_stream_semaphore = threading.Semaphore(STREAM_CHAT_MAX_CONCURRENT)
        self.mistral_cooldown_lock = threading.Lock()
        self.mistral_next_allowed_ts = 0.0
        self.mistral_429_streak = 0
        self.mistral_last_call_ts = 0.0
        self.mistral_response_cache: TTLCache[Any, Any] = TTLCache(maxsize=128, ttl=240)
        self.mistral_response_lock = threading.Lock()
        self.mistral_clients: LRUCache[Any, Any] = LRUCache(maxsize=128)
        self.mistral_clients_lock = threading.Lock()
        self._retired_mistral_clients: deque[tuple[float, Any]] = deque()

        # OpenAI-compatible HTTP client connection pool and concurrency limits
        self.openai_clients: LRUCache[tuple[str, str], Any] = LRUCache(maxsize=32)
        self.openai_clients_lock = threading.Lock()
        self._retired_openai_clients: deque[tuple[float, Any]] = deque()
        self.openai_call_semaphore = threading.Semaphore(3)
        self.openai_stream_semaphore = threading.Semaphore(STREAM_CHAT_MAX_CONCURRENT)

        # Cumulative token usage counters (Mistral)
        self.mistral_usage_lock = threading.Lock()
        self.mistral_call_count = 0
        self.mistral_total_prompt_tokens = 0
        self.mistral_total_completion_tokens = 0
        self.mistral_model_usage: dict[str, dict[str, int]] = {}

        # Cumulative token usage counters (OpenAI-compatible)
        self.openai_usage_lock = threading.Lock()
        self.openai_call_count = 0
        self.openai_total_prompt_tokens = 0
        self.openai_total_completion_tokens = 0
        self.openai_model_usage: dict[str, dict[str, int]] = {}

        self.langsearch_rate_lock = threading.Lock()
        self.langsearch_next_allowed_ts = 0.0
        self.langsearch_min_interval_sec = 2.0
        self.langsearch_429_cooldown_sec = 90.0

        self.trends_refresh_inflight: set[str] = set()
        self.trends_refresh_lock = threading.Lock()

        from constants import CHAT_HISTORY_MAX_KEYS, CHAT_HISTORY_MAX_MSGS
        from utils.chat_history import SQLiteChatHistoryStore

        self.chat_history: SQLiteChatHistoryStore = SQLiteChatHistoryStore(
            max_sessions=CHAT_HISTORY_MAX_KEYS,
            max_msgs_per_session=CHAT_HISTORY_MAX_MSGS,
            lazy_init=True,
        )
        self.chat_history_lock = threading.Lock()
        self.max_history = CHAT_HISTORY_MAX_KEYS

    def record_ai_usage(self, usage: Any, model: str = "", provider: str = "mistral") -> None:
        """Accumulate token usage for the specified AI provider ('mistral' or 'openai_compatible')."""
        if not isinstance(usage, dict):
            return

        def _coerce_usage_int(value: Any) -> int:
            # M10 (2026-11-07 review): arbitrary OpenAI-compatible gateways
            # emit token counts as strings ("1,234") or floats ("12.5"); a
            # bare int() raised and turned an otherwise successful LLM
            # response into the error envelope. Coerce best-effort and
            # degrade defunct values to 0 instead of losing the answer.
            try:
                return int(float(str(value).replace(",", "")))
            except (TypeError, ValueError, OverflowError):
                return 0

        prompt_tokens = _coerce_usage_int(usage.get("prompt_tokens") or 0)
        completion_tokens = _coerce_usage_int(usage.get("completion_tokens") or 0)
        if prompt_tokens < 0 or completion_tokens < 0:
            return
        clean_model = (model or "unknown").strip().lower()

        if provider in ("openai_compatible", "openai"):
            with self.openai_usage_lock:
                self.openai_call_count += 1
                self.openai_total_prompt_tokens += prompt_tokens
                self.openai_total_completion_tokens += completion_tokens
                if (
                    clean_model
                    and clean_model != "unknown"
                    and (
                        clean_model in self.openai_model_usage
                        or len(self.openai_model_usage) < self._MAX_TRACKED_MODELS
                    )
                ):
                    if clean_model not in self.openai_model_usage:
                        self.openai_model_usage[clean_model] = {
                            "calls": 0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                        }
                    self.openai_model_usage[clean_model]["calls"] += 1
                    self.openai_model_usage[clean_model]["prompt_tokens"] += prompt_tokens
                    self.openai_model_usage[clean_model]["completion_tokens"] += completion_tokens
        else:
            with self.mistral_usage_lock:
                self.mistral_call_count += 1
                self.mistral_total_prompt_tokens += prompt_tokens
                self.mistral_total_completion_tokens += completion_tokens
                if (
                    clean_model
                    and clean_model != "unknown"
                    and (
                        clean_model in self.mistral_model_usage
                        or len(self.mistral_model_usage) < self._MAX_TRACKED_MODELS
                    )
                ):
                    if clean_model not in self.mistral_model_usage:
                        self.mistral_model_usage[clean_model] = {
                            "calls": 0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                        }
                    self.mistral_model_usage[clean_model]["calls"] += 1
                    self.mistral_model_usage[clean_model]["prompt_tokens"] += prompt_tokens
                    self.mistral_model_usage[clean_model]["completion_tokens"] += completion_tokens

    def record_mistral_usage(self, usage: Any, model: str = "") -> None:
        """Accumulate token usage from a successful Mistral response (backwards-compatible)."""
        self.record_ai_usage(usage, model=model, provider="mistral")

    def record_openai_usage(self, usage: Any, model: str = "") -> None:
        """Accumulate token usage from a successful OpenAI-compatible response."""
        self.record_ai_usage(usage, model=model, provider="openai_compatible")

    def mistral_usage_stats(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of the cumulative usage counters and estimated costs for Mistral."""
        with self.mistral_usage_lock:
            total_cost_usd = 0.0
            by_model_out: dict[str, dict[str, Any]] = {}
            by_model_prompt = 0
            by_model_completion = 0
            by_model_calls = 0

            for m_name, m_data in self.mistral_model_usage.items():
                p_toks = m_data["prompt_tokens"]
                c_toks = m_data["completion_tokens"]
                known_pricing = self._MISTRAL_PRICING.get(m_name)
                pricing_estimated = known_pricing is None
                pricing = known_pricing if known_pricing is not None else self._UNKNOWN_MODEL_PRICING
                cost = (p_toks / 1_000_000.0 * pricing["prompt"]) + (
                    c_toks / 1_000_000.0 * pricing["completion"]
                )
                total_cost_usd += cost
                by_model_prompt += p_toks
                by_model_completion += c_toks
                by_model_calls += m_data["calls"]
                by_model_out[m_name] = {
                    "calls": m_data["calls"],
                    "prompt_tokens": p_toks,
                    "completion_tokens": c_toks,
                    "total_tokens": p_toks + c_toks,
                    "estimated_cost_usd": round(cost, 6),
                    "pricing_estimated": pricing_estimated,
                }

            # M11 (2026-11-07 review): the totals accrue every call while
            # the by-model map only tracks calls with a usable model name, so
            # model-less entries (e.g. agents runs with an unnamed model)
            # previously vanished from the cost when ANY other model existed.
            # Price the residual tokens at the default rates so the reported
            # cost always matches the reported token totals.
            residual_prompt = self.mistral_total_prompt_tokens - by_model_prompt
            residual_completion = self.mistral_total_completion_tokens - by_model_completion
            residual_calls = self.mistral_call_count - by_model_calls
            if residual_prompt > 0 or residual_completion > 0 or residual_calls > 0:
                residual_cost = (
                    max(0, residual_prompt) / 1_000_000.0 * self._UNKNOWN_MODEL_PRICING["prompt"]
                ) + (
                    max(0, residual_completion)
                    / 1_000_000.0
                    * self._UNKNOWN_MODEL_PRICING["completion"]
                )
                total_cost_usd += residual_cost
                by_model_out["unknown"] = {
                    "calls": max(0, residual_calls),
                    "prompt_tokens": max(0, residual_prompt),
                    "completion_tokens": max(0, residual_completion),
                    "total_tokens": max(0, residual_prompt) + max(0, residual_completion),
                    "estimated_cost_usd": round(residual_cost, 6),
                    "pricing_estimated": True,
                }

            # M11: convert using the tracked USD/JPY rate instead of a hard
            # coded 155.0, so the yen figure matches the dashboard's rate.
            fx_rate = _tracked_usdjpy_rate() or DEFAULT_USDJPY_RATE
            cost_jpy = round(total_cost_usd * fx_rate, 2)

            return {
                "call_count": self.mistral_call_count,
                "prompt_tokens": self.mistral_total_prompt_tokens,
                "completion_tokens": self.mistral_total_completion_tokens,
                "total_tokens": (
                    self.mistral_total_prompt_tokens + self.mistral_total_completion_tokens
                ),
                "estimated_cost_usd": round(total_cost_usd, 6),
                "estimated_cost_jpy": cost_jpy,
                "by_model": by_model_out,
            }

    def openai_usage_stats(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of the cumulative usage counters for OpenAI-compatible models."""
        with self.openai_usage_lock:
            by_model_out: dict[str, dict[str, Any]] = {}
            by_model_prompt = 0
            by_model_completion = 0
            by_model_calls = 0

            for m_name, m_data in self.openai_model_usage.items():
                p_toks = m_data["prompt_tokens"]
                c_toks = m_data["completion_tokens"]
                by_model_prompt += p_toks
                by_model_completion += c_toks
                by_model_calls += m_data["calls"]
                by_model_out[m_name] = {
                    "calls": m_data["calls"],
                    "prompt_tokens": p_toks,
                    "completion_tokens": c_toks,
                    "total_tokens": p_toks + c_toks,
                }

            residual_prompt = self.openai_total_prompt_tokens - by_model_prompt
            residual_completion = self.openai_total_completion_tokens - by_model_completion
            residual_calls = self.openai_call_count - by_model_calls
            if residual_prompt > 0 or residual_completion > 0 or residual_calls > 0:
                by_model_out["unknown"] = {
                    "calls": max(0, residual_calls),
                    "prompt_tokens": max(0, residual_prompt),
                    "completion_tokens": max(0, residual_completion),
                    "total_tokens": max(0, residual_prompt) + max(0, residual_completion),
                }

            return {
                "call_count": self.openai_call_count,
                "prompt_tokens": self.openai_total_prompt_tokens,
                "completion_tokens": self.openai_total_completion_tokens,
                "total_tokens": (
                    self.openai_total_prompt_tokens + self.openai_total_completion_tokens
                ),
                "by_model": by_model_out,
            }

    def ai_usage_stats(self) -> dict[str, Any]:
        """Return combined usage stats with provider separation."""
        return {
            "mistral": self.mistral_usage_stats(),
            "openai_compatible": self.openai_usage_stats(),
        }

    def add_chat_history(
        self, key: str, message: list[dict[str, Any]] | dict[str, Any]
    ) -> None:
        """Persist a chat turn under an explicit storage contract (H-2).

        A ``list`` replaces the session transcript; a single ``dict`` appends
        one message. Any other shape is a programming error and raises
        ``TypeError`` instead of falling through to an implicit write.
        """
        with self.chat_history_lock:
            if isinstance(message, list):
                self.chat_history[key] = message
            elif isinstance(message, dict):
                self.chat_history.add_message(key, message)
            else:
                raise TypeError(
                    "chat history message must be a list[dict] (replace) or "
                    f"dict (append), got {type(message).__name__}"
                )

    def mark_mistral_429(self, retry_after_sec=None) -> float:
        with self.mistral_cooldown_lock:
            self.mistral_429_streak = min(self.mistral_429_streak + 1, 6)
            exponential_backoff = min(2.0**self.mistral_429_streak, 120.0)
            try:
                retry_after = max(0.0, float(retry_after_sec or 0.0))
            except (TypeError, ValueError, OverflowError):
                retry_after = 0.0
            backoff = min(max(exponential_backoff, retry_after), 300.0)
            # Monotonic window (M1, 2026-11-07 review): a concurrent 429
            # reported with a smaller backoff must never SHRINK an active
            # server-requested cooldown. Every sibling cooldown in
            # market_state.py uses the same window-max idiom, and the rollback
            # in ai_service._wait_for_rate_limit_slot deliberately does too —
            # otherwise the calls resume at full rate well before the
            # Retry-After the server demanded.
            self.mistral_next_allowed_ts = max(self.mistral_next_allowed_ts, time.time() + backoff)
            return backoff

    def reset_mistral_streak(self):
        with self.mistral_cooldown_lock:
            self.mistral_429_streak = 0

    @staticmethod
    def _is_client_closed(client: Any) -> bool:
        """Return whether an HTTP/SDK client has already been closed.

        ``httpx.Client`` exposes ``is_closed: bool``. Real ``mistralai.Mistral``
        clients instead implement ``__exit__`` and close/clear their internal
        ``sdk_configuration.client`` rather than exposing ``.is_closed`` or
        ``.close()``. Using ``isinstance(..., bool)`` and inspecting
        ``vars(client)`` avoids false positives on mock doubles.
        """
        explicit_closed = getattr(client, "is_closed", None)
        if isinstance(explicit_closed, bool):
            return explicit_closed
        try:
            instance_vars = vars(client)
        except TypeError:
            instance_vars = None
        if isinstance(instance_vars, dict) and "sdk_configuration" in instance_vars:
            sdk_cfg = instance_vars["sdk_configuration"]
            try:
                cfg_vars = vars(sdk_cfg)
            except TypeError:
                cfg_vars = None
            if isinstance(cfg_vars, dict) and "client" in cfg_vars:
                inner_client = cfg_vars["client"]
                if inner_client is None:
                    return cfg_vars.get("client_supplied") is False
                inner_closed = getattr(inner_client, "is_closed", None)
                if isinstance(inner_closed, bool):
                    return inner_closed
        return False

    @staticmethod
    def _close_client_safely(client: Any, label: str) -> None:
        """Close either a `.close()` HTTP client or a context-managed SDK client."""
        try:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()
            else:
                exit_fn = getattr(client, "__exit__", None)
                if callable(exit_fn):
                    exit_fn(None, None, None)

            # Close any remaining inner httpx client attached to a Mistral SDK instance.
            try:
                instance_vars = vars(client)
            except TypeError:
                instance_vars = None
            if isinstance(instance_vars, dict) and "sdk_configuration" in instance_vars:
                sdk_cfg = instance_vars["sdk_configuration"]
                for attr_name in ("client", "async_client"):
                    try:
                        cfg_vars = vars(sdk_cfg)
                    except TypeError:
                        cfg_vars = None
                    if not isinstance(cfg_vars, dict):
                        break
                    inner = cfg_vars.get(attr_name)
                    inner_close = getattr(inner, "close", None)
                    inner_closed = getattr(inner, "is_closed", None)
                    if inner is not None and callable(inner_close) and inner_closed is not True:
                        inner_close()
        except Exception as exc:
            logger.debug("Error closing %s client error_type=%s", label, type(exc).__name__)

    @classmethod
    def _prune_retired_clients_locked(
        cls,
        retired_queue: deque[tuple[float, Any]],
        max_retired: int,
        label: str,
    ) -> None:
        grace_sec = max(float(MISTRAL_API_TIMEOUT_SEC) * 2.0, 120.0)
        now = time.monotonic()
        while retired_queue:
            retired_ts, old_client = retired_queue[0]
            if cls._is_client_closed(old_client):
                retired_queue.popleft()
                continue
            if (now - retired_ts) >= grace_sec or len(retired_queue) > max_retired:
                retired_queue.popleft()
                cls._close_client_safely(old_client, label)
            else:
                break

    @classmethod
    def _lookup_or_evict_locked(
        cls,
        pool: LRUCache[Any, Any],
        retired_queue: deque[tuple[float, Any]],
        cache_key: Any,
        default_maxsize: int,
        label: str,
    ) -> Any | None:
        maxsize = max(int(getattr(pool, "maxsize", default_maxsize)), 1)
        cls._prune_retired_clients_locked(retired_queue, max_retired=max(maxsize * 2, 64), label=label)

        if cache_key in pool:
            client = pool[cache_key]
            if not cls._is_client_closed(client):
                return client
            # Evict the closed client for this key before checking pool capacity
            # so an unrelated live client is never evicted needlessly.
            pool.pop(cache_key, None)

        while len(pool) >= maxsize:
            prev_len = len(pool)
            try:
                _, old_client = pool.popitem()
            except Exception as exc:
                logger.debug(
                    "Error evicting %s client error_type=%s",
                    label,
                    type(exc).__name__,
                )
                break
            try:
                if not cls._is_client_closed(old_client):
                    # Defer closing an evicted live client so any concurrent
                    # caller that already borrowed it can finish cleanly.
                    retired_queue.append((time.monotonic(), old_client))
            except Exception as exc:
                logger.debug(
                    "Error retiring evicted %s client error_type=%s",
                    label,
                    type(exc).__name__,
                )
            if len(pool) >= prev_len:
                break
        return None

    def retire_mistral_client_if_managed(self, api_key: str, client: Any) -> bool:
        """Retire a pool-owned Mistral client for deferred closing.

        A verify-only key borrows a pooled client for one request. Evicting it
        from the pool is necessary so it does not stay cached forever, but
        closing it immediately would break another concurrent request that
        already borrowed the same object. When ``client`` is still pooled for
        ``api_key``, move it to the retired queue (closed after a grace period
        by ``_prune_retired_clients_locked``). When it is already in the
        retired queue, do nothing: the first caller owns the close.

        Returns ``True`` when the pool owns the client (the caller must not
        close it), ``False`` when the client is not pool-managed (for example
        a test double) and the caller should close it directly.
        """
        if client is None or not isinstance(api_key, str) or not api_key:
            return False
        import hashlib

        cache_key = hashlib.sha256(api_key.encode("utf-8", errors="ignore")).hexdigest()[:16]
        with self.mistral_clients_lock:
            if self.mistral_clients.get(cache_key) is client:
                self.mistral_clients.pop(cache_key, None)
                self._retired_mistral_clients.append((time.monotonic(), client))
                max_retired = max(int(getattr(self.mistral_clients, "maxsize", 128)) * 2, 64)
                self._prune_retired_clients_locked(
                    self._retired_mistral_clients,
                    max_retired=max_retired,
                    label="Mistral retired",
                )
                return True
            if self._is_client_closed(client):
                return True
            for _ts, retired_client in self._retired_mistral_clients:
                if retired_client is client:
                    return True
        return False

    def get_or_create_mistral_client(self, api_key: str):
        # R17-12: never use the plaintext key as a cache key (it stays in the
        # LRUCache and the retired queue for the grace window and would be
        # readable from a core dump). Fingerprint it; the client object
        # itself is the only holder.
        import hashlib

        cache_key = hashlib.sha256(api_key.encode("utf-8", errors="ignore")).hexdigest()[:16]
        with self.mistral_clients_lock:
            existing = self._lookup_or_evict_locked(
                self.mistral_clients,
                self._retired_mistral_clients,
                cache_key,
                default_maxsize=128,
                label="Mistral",
            )
            if existing is not None:
                return existing

            import mistral_compat

            client = mistral_compat.Mistral(
                api_key=api_key,
                timeout_ms=int(MISTRAL_API_TIMEOUT_SEC * 1000),
                server_url=MISTRAL_BASE_URL,
            )
            self.mistral_clients[cache_key] = client
            return client

    def get_or_create_openai_client(self, base_url: str, api_key: str | None = None) -> Any:
        """Retrieve or create an httpx.Client configured with connection pooling for OpenAI endpoints."""
        clean_url = (base_url or "").strip().rstrip("/")
        from utils.networking import validate_outbound_base_url

        url_ok, url_reason = validate_outbound_base_url(clean_url)
        if not url_ok:
            raise ValueError(url_reason)

        clean_key = (api_key or "").strip()
        import hashlib

        _fp = hashlib.sha256(clean_key.encode("utf-8", errors="ignore")).hexdigest()[:16]
        cache_key = (clean_url, _fp)

        with self.openai_clients_lock:
            existing = self._lookup_or_evict_locked(
                self.openai_clients,
                self._retired_openai_clients,
                cache_key,
                default_maxsize=32,
                label="OpenAI",
            )
            if existing is not None:
                return existing

            verify_ctx: Any = True
            try:
                ctx = ssl.create_default_context()
                ctx.load_default_certs()
                verify_ctx = ctx
            except Exception as exc:
                logger.debug("Failed configuring OS trust store certs for OpenAI: %s", exc)

            from utils.networking import create_pinned_outbound_httpx_transport

            limits = httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=60.0,
            )
            transport = create_pinned_outbound_httpx_transport(
                verify=verify_ctx,
                limits=limits,
            )
            try:
                client = httpx.Client(
                    verify=verify_ctx,
                    limits=limits,
                    timeout=MISTRAL_API_TIMEOUT_SEC,
                    follow_redirects=False,
                    trust_env=False,
                    transport=transport,
                )
            except Exception:
                transport.close()
                raise
            self.openai_clients[cache_key] = client
            return client

    def close_all_clients(self) -> None:
        """Close all persistent client sessions across all providers (called during shutdown)."""
        with self.mistral_clients_lock:
            while self.mistral_clients:
                _, client = self.mistral_clients.popitem()
                self._close_client_safely(client, "Mistral shutdown")
            while self._retired_mistral_clients:
                _, client = self._retired_mistral_clients.popleft()
                self._close_client_safely(client, "Mistral retired shutdown")

        with self.openai_clients_lock:
            while self.openai_clients:
                _, client = self.openai_clients.popitem()
                self._close_client_safely(client, "OpenAI shutdown")
            while self._retired_openai_clients:
                _, client = self._retired_openai_clients.popleft()
                self._close_client_safely(client, "OpenAI retired shutdown")

    def response_cache_size(self) -> int:
        """Return the current number of cached Mistral responses under lock."""
        with self.mistral_response_lock:
            return len(self.mistral_response_cache)

    def clients_cached_count(self) -> int:
        """Return the current number of cached Mistral clients under lock."""
        with self.mistral_clients_lock:
            return len(self.mistral_clients)
