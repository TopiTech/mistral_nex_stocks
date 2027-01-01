"""
route_helpers.py - Helper functions shared between app.py and routes/*.py
These are extracted from app.py to break the circular import.
"""

import hashlib
import ipaddress
import logging
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from functools import wraps
from typing import Any, Literal, cast, overload

from flask import Flask, Response, current_app, g, has_app_context, request, session
from pydantic import ValidationError
from werkzeug.exceptions import RequestEntityTooLarge

from app_state import app_state
from constants import (
    CHAT_MAX_MSG_LENGTH,
    LANGSEARCH_API_KEY_MIN_LENGTH,
    MAX_AI_PORTFOLIO_ITEMS,
    MAX_STOCK_NAME_LENGTH,
    MISTRAL_API_KEY_MIN_LENGTH,
    PORTFOLIO_AVG_PRICE_MAX,
    PORTFOLIO_SHARES_MAX,
    PORTFOLIO_TOTAL_VALUE_MAX,
    TAVILY_API_KEY_MIN_LENGTH,
    VALID_HISTORY_INTERVALS,
)
from credential_manager import get_langsearch_api_key, get_mistral_api_key, get_tavily_api_key
from error_codes import ErrorCode
from schemas.ai_portfolio import (
    AIPortfolioCopyToMyRequest,
    AIPortfolioDeleteRequest,
    AIPortfolioGenerateRequest,
    AIPortfolioRebalanceRequest,
    AIPortfolioSaveRequest,
)
from schemas.analysis import (
    URL_SAFE_TOKEN_PATTERN,
    AIAnalyzeChartImageRequest,
    AIAnalyzeV2Request,
    AIChatRequest,
    AINewsRequest,
    AITechnicalLinesRequest,
)
from schemas.config import CredentialsSaveRequest
from schemas.stocks import (
    HeatmapQueryRequest,
    PortfolioUpdateRequest,
    ScreenerQueryRequest,
    StockAddExtRequest,
    StockAddRequest,
    StockDeleteRequest,
    StockDetailsQueryRequest,
    StockHistoryQueryRequest,
)
from utils.caching import clear_cache_key, clear_cache_prefix
from utils.env_helpers import _env_bool as _route_env_bool
from utils.env_helpers import _env_int, _is_production_env
from utils.networking import _is_loopback_ip, check_admin_token
from utils.normalization import (
    normalize_symbol,
    normalize_text,
)
from utils.stock_payload import (
    _default_stock_names,
    _get_stock_container,
    clear_yfinance_short_cache_key,
    clear_yfinance_short_cache_prefix,
    error_response,
)
from utils.text_utils import (
    _parse_json_request,
    _parse_optional_json_request,
    _sanitize_error_message,
    _token_fingerprint,
)

logger = logging.getLogger(__name__)

_LOG_URL_QUERY_RE = re.compile(r"(https?://[^\s?#\"'<>]+)\?[^\s\"'<>]*", re.IGNORECASE)
_LOG_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CLIENT_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_CLIENT_UNSAFE_TRACE_RE = re.compile(
    r"(Traceback\s*\(most recent call last\)|File\s+\"|<!DOCTYPE|<html|\bat\s+0x[0-9a-f]+)",
    re.IGNORECASE,
)


def sanitize_upstream_log_message(raw_text: Any) -> str:
    """Sanitize upstream error text before writing to application logs."""
    text = _sanitize_error_message(_as_text(raw_text))
    text = _LOG_URL_QUERY_RE.sub(r"\1?[REDACTED]", text)
    return _LOG_CONTROL_CHARS_RE.sub(" ", text).strip()


def sanitize_client_upstream_text(raw_text: Any, fallback: str) -> str:
    """Return a safe client-facing error message with URLs, traces, and secrets removed."""
    cleaned = sanitize_upstream_log_message(raw_text)
    if not cleaned or _CLIENT_UNSAFE_TRACE_RE.search(cleaned):
        return fallback
    without_urls = _CLIENT_URL_RE.sub("", cleaned)
    normalized = " ".join(without_urls.split()).strip(" :;-")
    if not normalized:
        return fallback
    return normalized


def _as_text(value: Any) -> str:
    return "" if value is None else str(value)


def safe_provider_error_details(details: Any) -> dict[str, Any]:
    """Allowlist non-sensitive structured metadata from ProviderAPIError.details.

    Provider error dicts may include the prompt, request body, or response
    text; forwarding them verbatim can disclose user data to the browser.
    """
    if not isinstance(details, dict):
        return {}
    safe: dict[str, Any] = {}
    retry_after = details.get("retry_after")
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and math.isfinite(retry_after)
        and retry_after >= 0
    ):
        safe["retry_after"] = retry_after
    provider_error = details.get("provider_error")
    if isinstance(provider_error, dict):
        safe_pe: dict[str, Any] = {}
        status_code = provider_error.get("status_code")
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            safe_pe["status_code"] = status_code
        for key in ("code", "type", "provider"):
            val = provider_error.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                safe_pe[key] = val
            elif isinstance(val, str):
                cleaned_val = sanitize_client_upstream_text(val, "")
                if cleaned_val:
                    safe_pe[key] = cleaned_val
        if "message" in provider_error and provider_error["message"] is not None:
            safe_pe["message"] = sanitize_client_upstream_text(
                provider_error["message"], "upstream provider error"
            )
        if safe_pe:
            safe["provider_error"] = safe_pe
    return safe


# ============================================================
# Rate Limiting
# ============================================================
_rate_limit_store: dict[str, list[float]] = {}
_rate_limit_window_by_key: dict[str, int] = {}
_rate_limit_lock = threading.Lock()
_RATE_LIMIT_CLEANUP_INTERVAL: int = _env_int("MNS_RATE_LIMIT_CLEANUP_INTERVAL", 60, 10, 3600)
_RATE_LIMIT_MAX_ENTRIES: int = _env_int("MNS_RATE_LIMIT_MAX_ENTRIES", 1000, 100, 50000)
# Bounded number of "polling duplicate" requests a single request_token may
# skip within a rate-limit window (see skip_polling_duplicates). Legitimate
# clients poll an in-flight async job a handful of times (the UI polls at most
# ~8 times per job), while an attacker reusing one token must not be able to
# bypass the endpoint quota indefinitely: after the short-lived result cache
# expires, every poll can start a NEW upstream (paid) AI job, so one token
# could otherwise burn unlimited Mistral quota.
_RATE_LIMIT_MAX_TOKEN_POLLS: int = _env_int("MNS_RATE_LIMIT_MAX_TOKEN_POLLS", 120, 1, 100000)
# R2 hardening: client-controlled request_token must be bounded before it becomes
# a rate-limit key. An unbounded per-token entry would let a single client
# spray distinct tokens and evict legitimate endpoint buckets (1000-entry cap).
_RATE_LIMIT_MAX_REQUEST_TOKEN_LEN: int = _env_int(
    "MNS_RATE_LIMIT_MAX_REQUEST_TOKEN_LEN", 128, 32, 1024
)
# The request schemas own the operation-token contract.  The rate limiter runs
# before view validation, so it must apply the same shape before treating a
# client-supplied token as a polling identity; otherwise a malformed token that
# the endpoint later rejects can still register a per-token quota bypass.
_REQUEST_TOKEN_RE = re.compile(URL_SAFE_TOKEN_PATTERN)
# Max distinct per-token buckets per client IP / endpoint pair (random-token
# flood mitigation). Once this budget is spent, new tokens count normally so
# they cannot be used to poll-bypass the quota via distinct-token floods.
_RATE_LIMIT_MAX_DISTINCT_TOKENS: int = _env_int("MNS_RATE_LIMIT_MAX_DISTINCT_TOKENS", 40, 5, 500)
# Mapping endpoint -> client_key prefix -> count of distinct token buckets.
_rate_limit_distinct_token_counts: dict[str, int] = {}
_rate_limit_last_cleanup: float = time.monotonic()
# M-4: This in-memory store is intentionally not persisted to disk.
# Rate limits reset on server restart. This is acceptable for a personal-use
# local app but would need a persistent backend (Redis, etc.) for production.


def _evict_rate_limit_store_lru(max_entries: int) -> None:
    """Evict least-recently-active buckets (by latest timestamp [-1]) down to ``max_entries``.

    Sorting by ``[-1]`` ensures idle buckets are evicted before currently active
    callers, preventing flood traffic from wiping active rate-limit counters (S4-04).

    NOTE: Caller MUST hold _rate_limit_lock.
    """
    if len(_rate_limit_store) <= max_entries:
        return
    sorted_keys = sorted(
        _rate_limit_store.keys(),
        key=lambda k: _rate_limit_store[k][-1] if _rate_limit_store[k] else 0.0,
    )
    excess = len(_rate_limit_store) - max_entries
    for old_key in sorted_keys[:excess]:
        _rate_limit_store.pop(old_key, None)
        _rate_limit_window_by_key.pop(old_key, None)
    # Eviction removed token buckets — rebuild distinct counters to stay accurate.
    _rate_limit_distinct_token_counts.clear()
    for key in _rate_limit_store:
        if ":token:" in key:
            client_prefix = f"{key.rsplit(':token:', 1)[0]}:distinct"
            _rate_limit_distinct_token_counts[client_prefix] = (
                _rate_limit_distinct_token_counts.get(client_prefix, 0) + 1
            )


def _cleanup_rate_limit_store() -> None:
    """Remove expired rate-limit entries to prevent memory leaks.

    NOTE: Caller MUST hold _rate_limit_lock when calling this function.
    """
    current_time = time.monotonic()
    keys_to_delete = []
    for key, timestamps in _rate_limit_store.items():
        cleanup_window = max(1, _rate_limit_window_by_key.get(key, 300))
        filtered = [t for t in timestamps if current_time - t < cleanup_window]
        if filtered:
            _rate_limit_store[key] = filtered
        else:
            keys_to_delete.append(key)
    for key in keys_to_delete:
        del _rate_limit_store[key]
        _rate_limit_window_by_key.pop(key, None)

    # Rebuild distinct-token counters from live token entries (expired tokens
    # drop out naturally when their window lapses or the key is evicted).
    # R2: keeps the per-client distinct-token budget accurate after cleanup.
    _rate_limit_distinct_token_counts.clear()
    for key in _rate_limit_store:
        if ":token:" in key:
            client_prefix = key.rsplit(":token:", 1)[0]
            client_prefix = f"{client_prefix}:distinct"
            _rate_limit_distinct_token_counts[client_prefix] = (
                _rate_limit_distinct_token_counts.get(client_prefix, 0) + 1
            )

    # When store exceeds capacity, evict least-recently-active entries first (S4-04).
    _evict_rate_limit_store_lru(_RATE_LIMIT_MAX_ENTRIES)


def _is_polling_token_inflight(token: str) -> bool:
    """Return True if same-token polling may skip quota.

    Returns False only when we positively know the token's job has
    completed (result cached without inflight entry). When a Flask request
    context provides a known analysis endpoint, checks are scoped to that
    endpoint so a completed or active token on one endpoint cannot affect
    another. Otherwise returns True — the per-token cap (120) bounds the
    bypass even for unknown tokens.
    """
    conv: str | None = None
    endpoint: str | None = None
    try:
        from flask import has_request_context
        from flask import request as _flask_request
        from flask import session as _flask_session

        if has_request_context():
            raw_conv = _flask_session.get("mns_analysis_conversation")  # type: ignore[attr-defined]
            if isinstance(raw_conv, str) and raw_conv:
                conv = raw_conv
            raw_ep = getattr(_flask_request, "endpoint", None)
            if isinstance(raw_ep, str) and raw_ep:
                endpoint = raw_ep
    except Exception as exc:
        logger.warning("Failed to check polling token inflight state: %s", type(exc).__name__)
        return False

    ep_leaf = endpoint.rsplit(".", 1)[-1] if endpoint else None
    ep_scope: str | None = None
    if ep_leaf == "api_chat":
        ep_scope = "chat"
    elif ep_leaf == "api_analyze_v2":
        ep_scope = "analyze"
    elif ep_leaf == "api_news":
        ep_scope = "news"
    elif ep_leaf in ("api_generate_ai_portfolio", "api_rebalance_ai_portfolio"):
        ep_scope = "ai_portfolio"

    try:
        from routes.api_analysis import (  # local import to avoid cycle
            analyze_completed_tokens,
            analyze_fetch_inflight,
            analyze_fetch_lock,
            analyze_result_cache,
            chat_completed_tokens,
            chat_fetch_inflight,
            chat_fetch_lock,
            chat_result_cache,
            news_completed_tokens,
            news_fetch_lock,
            news_result_cache,
        )

        inflight_keys = (f"chat:{conv}:{token}", f"analyze:{conv}:{token}") if conv else ()

        if ep_scope in (None, "chat"):
            with chat_fetch_lock:
                for k in inflight_keys:
                    if k in chat_fetch_inflight:
                        return True
                for stored_key in list(chat_fetch_inflight.keys()):
                    if stored_key.endswith(f":{token}"):
                        return True
                for k in inflight_keys:
                    if k in chat_result_cache:
                        return False
                for cached_key in list(chat_result_cache.keys()):
                    if cached_key.endswith(f":{token}"):
                        return False
                # A finished job whose result cache already expired is not
                # "unknown": reusing its token must consume quota instead of
                # starting another paid generation.
                for completed_key in list(chat_completed_tokens.keys()):
                    if completed_key.endswith(f":{token}"):
                        return False

        if ep_scope in (None, "analyze"):
            with analyze_fetch_lock:
                for k in inflight_keys:
                    if k in analyze_fetch_inflight:
                        return True
                for stored_key in list(analyze_fetch_inflight.keys()):
                    if stored_key.endswith(f":{token}"):
                        return True
                for k in inflight_keys:
                    if k in analyze_result_cache:
                        return False
                for cached_key in list(analyze_result_cache.keys()):
                    if cached_key.endswith(f":{token}"):
                        return False
                for completed_key in list(analyze_completed_tokens.keys()):
                    if completed_key.endswith(f":{token}"):
                        return False

        if ep_scope in (None, "news"):
            with news_fetch_lock:
                for cached_key in list(news_result_cache.keys()):
                    if cached_key.endswith(f":{token}"):
                        return False
                for completed_key in list(news_completed_tokens.keys()):
                    if completed_key.endswith(f":{token}"):
                        return False

        if ep_scope in (None, "ai_portfolio"):
            from routes.stocks.ai_portfolio import (
                ai_portfolio_fetch_inflight,
                ai_portfolio_fetch_lock,
                ai_portfolio_result_cache,
                ai_portfolio_token_records,
            )

            with ai_portfolio_fetch_lock:
                token_record = ai_portfolio_token_records.get(token)
                if token_record is not None:
                    if token_record[1]:
                        return False
                    fingerprint = token_record[0]
                    if isinstance(fingerprint, tuple) and len(fingerprint) == 3:
                        operation_key = f"{fingerprint[0]}:{fingerprint[1]}:{fingerprint[2]}"
                        # The polling exemption exists for an in-flight operation or
                        # its short-lived cached result. Once both are gone (TTL /
                        # 128-entry eviction), a same-token request would start a NEW
                        # paid generation, so it must consume the endpoint quota
                        # instead of bypassing it.
                        if (
                            operation_key not in ai_portfolio_fetch_inflight
                            and operation_key not in ai_portfolio_result_cache
                        ):
                            return False
                    return True
    except Exception as exc:
        logger.warning("Failed to check polling token inflight state: %s", type(exc).__name__)
        return False
    # No matching active or finished job entry found for this token;
    # conservatively allow bounded skip (the per-token cap of 120 still
    # prevents unbounded bypass; returning False here would break
    # legitimate polling that has not yet established a chat/analyze
    # conversation scope — e.g. first-poll after token registration).
    return True


def _consume_polling_duplicate_locked(
    token_key: str, token_inflight: bool, current_time: float
) -> bool:
    """Record one bounded polling duplicate while the rate-limit lock is held.

    ``token_inflight`` must be resolved *before* acquiring ``_rate_limit_lock``
    via ``_is_polling_token_inflight``: that check takes the chat/analyze/news
    fetch locks and scans cache dicts, and nesting those mutexes inside the
    global rate-limit lock inverts the lock order (deadlock risk) and
    serializes all rate-limited traffic behind cache scans.
    """
    seen = _rate_limit_store.get(token_key)
    if seen is None:
        return False
    if token_inflight and len(seen) < _RATE_LIMIT_MAX_TOKEN_POLLS:
        seen.append(current_time)
        return True
    return False


def _trim_polling_token_locked(
    token_key: str,
    distinct_key: str,
    current_time: float,
    fallback_window_seconds: int,
) -> bool:
    """Expire a polling-token bucket and return whether it remains live.

    Polling buckets bypass the endpoint quota, so they must be pruned before
    every bypass decision rather than waiting for the periodic global cleanup.
    The caller must hold ``_rate_limit_lock``.
    """
    seen = _rate_limit_store.get(token_key)
    if seen is None:
        return False

    token_window = max(1, _rate_limit_window_by_key.get(token_key, fallback_window_seconds))
    recent = [timestamp for timestamp in seen if current_time - timestamp < token_window]
    if recent:
        _rate_limit_store[token_key] = recent
        return True

    _rate_limit_store.pop(token_key, None)
    _rate_limit_window_by_key.pop(token_key, None)
    count = _rate_limit_distinct_token_counts.get(distinct_key, 0)
    if count <= 1:
        _rate_limit_distinct_token_counts.pop(distinct_key, None)
    else:
        _rate_limit_distinct_token_counts[distinct_key] = count - 1
    return False


def _rate_limit_env_name(endpoint: str, suffix: str) -> str:
    safe_endpoint = re.sub(r"[^A-Za-z0-9]+", "_", (endpoint or "default")).upper()
    return f"MNS_RATE_LIMIT_{safe_endpoint}_{suffix}"


def _resolve_rate_limit(endpoint: str, default_max: int, default_window: int) -> tuple[int, int]:
    # Precedence: endpoint-specific env > decorator argument (code default)
    # If endpoint-specific env is set, use it directly.
    # Otherwise, return the decorator's default value.
    resolved_max = _env_int(_rate_limit_env_name(endpoint, "MAX"), default_max, 1, 100000)
    resolved_window = _env_int(_rate_limit_env_name(endpoint, "WINDOW"), default_window, 1, 86400)
    return resolved_max, resolved_window


def _rate_limit_identity() -> tuple[str, bool]:
    """Resolve the (client key, is_local) pair used for rate limiting.

    Direct-listener mode (default): the raw socket peer address is the only
    trustworthy identity, because ProxyFix may have rewritten REMOTE_ADDR from
    an attacker-supplied X-Forwarded-For.

    Remote / reverse-proxy mode (``MNS_ALLOW_REMOTE_API=1`` with
    ``MNS_PROXY_FIX=1``): RAW_REMOTE_ADDR is the *proxy's* address - typically
    loopback - and is identical for every client. Bucketing on it would make
    all remote callers share one quota (mutual DoS) and would grant them the
    loopback multiplier / local bypass. In that mode the proxy-supplied address
    (``request.remote_addr``, set by ProxyFix from X-Forwarded-For) is the
    correct per-client identity, and no request counts as local. ProxyFix has
    already selected the address using the configured trusted-hop count; raw
    X-Forwarded-For elements must not be parsed again here.
    """
    allow_remote = _route_env_bool("MNS_ALLOW_REMOTE_API")
    proxied = _route_env_bool("MNS_PROXY_FIX")
    if allow_remote and proxied:
        client_ip = (request.remote_addr or "").strip()
        try:
            return str(ipaddress.ip_address(client_ip)), False
        except ValueError:
            # One shared bucket prevents malformed proxy values from becoming
            # an attacker-controlled source of unlimited identities.
            return "invalid-proxy-client", False

    raw_remote = request.environ.get("RAW_REMOTE_ADDR")
    remote_addr = str(raw_remote if raw_remote is not None else (request.remote_addr or "")).strip()
    return remote_addr, _is_loopback_ip(remote_addr)


def rate_limit(
    max_requests: int = 60,
    window_seconds: int = 60,
    skip_polling_duplicates: bool = False,
):
    """Simple IP-based rate limiting decorator (designed for personal use).

    Uses an in-memory store (not persisted). Rate limits reset on server restart.
    For production deployments, replace with a persistent backend (Redis, etc.).

    When *skip_polling_duplicates* is True, requests that carry a
    ``request_token`` already seen within the rate-limit window are not
    counted against the limit, up to ``_RATE_LIMIT_MAX_TOKEN_POLLS`` polls per
    token per window. This lets clients poll an in-flight async job
    (fetching:True) without consuming quota for every poll attempt, while a
    brand-new token (a genuinely new request) is still counted normally -- and
    a reused token can never bypass the quota indefinitely (after the budget
    is spent, same-token requests are counted normally and hit the 429).
    """

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if request.method == "OPTIONS":
                return f(*args, **kwargs)

            # R3: When X-MNS-Admin-Token is present and valid, rate-limit by
            # token fingerprint (X-MNS-Admin-Token // remote) instead of IP, so
            # an unauthenticated flood from the same egress IP cannot starve a
            # legitimate remote admin. The ip identity is still computed for
            # logging / local-multiplier decisions.
            base_remote, base_is_local = _rate_limit_identity()
            # Fingerprint only when the presented token matches MNS_ADMIN_TOKEN;
            # otherwise fall back to IP bucketing (prevents arbitrary header
            # value from becoming an unlimited identity).
            _presented = (request.headers.get("X-MNS-Admin-Token") or "").strip()
            _configured = os.environ.get("MNS_ADMIN_TOKEN", "").strip()
            _authed = bool(
                _presented and _configured and len(_configured) >= 32 and len(_presented) >= 8
            )
            # Full constant-time compare only when candidate lengths plausible
            if _authed:
                _authed = check_admin_token(_presented)
            if _authed:
                digest = hashlib.sha256(_configured.encode("utf-8")).hexdigest()[:16]
                rate_remote = f"adm:{digest}"
                rate_is_local = False
            else:
                rate_remote, rate_is_local = base_remote, base_is_local
            remote_addr, is_local = rate_remote, rate_is_local
            disable_local_limit = _route_env_bool("MNS_DISABLE_LOCAL_RATE_LIMIT")
            global _rate_limit_last_cleanup

            endpoint = str(request.endpoint or getattr(f, "__name__", "default"))
            effective_max_requests, effective_window_seconds = _resolve_rate_limit(
                endpoint, max_requests, window_seconds
            )
            current_time = time.monotonic()

            # Polling duplicates: a repeated request_token means the client is
            # re-checking the same in-flight async job, not issuing a new call.
            # Count it only once per token so the quota is not exhausted by
            # the client's polling loop (see /api/chat and /api/analyze-v2).
            #
            # The skip is BOUNDED per token: at most _RATE_LIMIT_MAX_TOKEN_POLLS
            # requests per window may bypass the quota for one token. Without
            # the cap, a single reused token would bypass the endpoint quota
            # entirely -- once the short-lived result cache expires, every poll
            # starts a NEW upstream (paid) AI job, so one token could burn
            # unlimited Mistral quota. After the budget is exhausted, further
            # requests with the token are counted normally and hit the 429.
            skip_handler = False
            # API-3: the inflight/cache decision acquires the chat/analyze/news
            # fetch locks; resolve it BEFORE the rate-limit critical section so
            # those mutexes are never nested inside _rate_limit_lock.
            token_inflight = False
            # A new token is registered only after its first request has passed
            # the endpoint quota below. Registering it before that check would
            # let a rejected token become a later polling-skip identity.
            pending_token_registration: tuple[str, str, str] | None = None
            if skip_polling_duplicates:
                try:
                    # This wrapper runs before the view's own parser. Reuse the
                    # bounded parser here so a chunked request cannot be fully
                    # decoded under Flask's broader application-wide limit
                    # merely to inspect its polling token.
                    parsed_body = _parse_json_request()
                    raw_token = (
                        parsed_body.get("request_token") if isinstance(parsed_body, dict) else None
                    )
                except RequestEntityTooLarge:
                    raise
                except Exception:
                    raw_token = None
                if isinstance(raw_token, str) and raw_token:
                    # R2: bound token length — over-long tokens are treated as
                    # absent (so they count normally and cannot blow up the key
                    # space). 40-char hex tokens are the normal case.
                    if len(raw_token) > _RATE_LIMIT_MAX_REQUEST_TOKEN_LEN:
                        logger.debug(
                            "Over-long request_token (%s chars) ignored for polling skip",
                            len(raw_token),
                        )
                    elif not _REQUEST_TOKEN_RE.fullmatch(raw_token):
                        logger.debug("Malformed request_token ignored for polling skip")
                    else:
                        token = raw_token
                        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
                        token_key = f"{remote_addr}:{endpoint}:token:{token_hash}"
                        distinct_key = f"{remote_addr}:{endpoint}:distinct"
                        token_inflight = _is_polling_token_inflight(token)
                        with _rate_limit_lock:
                            if _trim_polling_token_locked(
                                token_key,
                                distinct_key,
                                current_time,
                                effective_window_seconds,
                            ):
                                if _consume_polling_duplicate_locked(
                                    token_key, token_inflight, current_time
                                ):
                                    skip_handler = True
                            else:
                                # New distinct token for this client/endpoint pair:
                                # enforce a budget so a spray of random tokens
                                # cannot fill the global store and evict legit
                                # endpoint buckets.
                                count = _rate_limit_distinct_token_counts.get(distinct_key, 0)
                                if count >= _RATE_LIMIT_MAX_DISTINCT_TOKENS:
                                    logger.debug(
                                        "Distinct token budget exceeded for %s (%s)",
                                        distinct_key,
                                        count,
                                    )
                                else:
                                    pending_token_registration = (token_key, distinct_key, token)
            if skip_handler:
                return f(*args, **kwargs)
            if is_local:
                # Apply local multiplier (default 10x) for loopback requests to allow smooth personal UI
                # usage while preventing infinite-loop resource exhaustion / local DoS.
                local_mult = _env_int("MNS_LOCAL_RATE_LIMIT_MULTIPLE", 10, 1, 1000)
                effective_max_requests *= local_mult
                if disable_local_limit:
                    # R3: MNS_DISABLE_LOCAL_RATE_LIMIT previously skipped the
                    # limiter entirely, so a runaway local script could exhaust
                    # upstream API quota or saturate the worker threads with no
                    # backstop. Raise the ceiling to a high but FINITE value
                    # instead: normal interactive use never approaches it, while
                    # a runaway loop still gets a 429 eventually.
                    effective_max_requests = max(
                        effective_max_requests,
                        _env_int("MNS_LOCAL_RATE_LIMIT_CEILING", 600, 1, 100000),
                    )
            key = f"{remote_addr}:{endpoint}"

            with _rate_limit_lock:
                if pending_token_registration is not None:
                    token_key, distinct_key, token = pending_token_registration
                    # Another simultaneous first request may have accepted and
                    # registered the same token while this request waited for
                    # the endpoint lock. Treat it as the bounded duplicate it
                    # now is, rather than charging it as a new request.
                    if _trim_polling_token_locked(
                        token_key,
                        distinct_key,
                        current_time,
                        effective_window_seconds,
                    ):
                        skip_handler = _consume_polling_duplicate_locked(
                            token_key, token_inflight, current_time
                        )

                if not skip_handler:
                    _rate_limit_window_by_key[key] = effective_window_seconds
                    if current_time - _rate_limit_last_cleanup > _RATE_LIMIT_CLEANUP_INTERVAL:
                        _cleanup_rate_limit_store()
                        _rate_limit_last_cleanup = current_time

                    if key not in _rate_limit_store:
                        # Proactive eviction if store is full to prevent unbounded memory growth under flood
                        if len(_rate_limit_store) >= _RATE_LIMIT_MAX_ENTRIES:
                            _evict_rate_limit_store_lru(max(0, _RATE_LIMIT_MAX_ENTRIES - 1))
                        _rate_limit_store[key] = []

                    _rate_limit_store[key] = [
                        t
                        for t in _rate_limit_store[key]
                        if current_time - t < effective_window_seconds
                    ]

                    if len(_rate_limit_store[key]) >= effective_max_requests:
                        # API-2: guard the empty bucket before indexing [0] —
                        # e.g. an injected max_requests <= 0 would otherwise
                        # raise IndexError and surface as a 500 instead of 429.
                        bucket = _rate_limit_store[key]
                        if bucket:
                            retry_after = max(
                                0,
                                int(effective_window_seconds - (current_time - bucket[0])),
                            )
                        else:
                            retry_after = effective_window_seconds
                        resp, status_code = error_response(
                            ErrorCode.API_RATE_LIMITED,
                            status_code=429,
                            details={"retry_after": retry_after},
                        )
                        resp.headers["Retry-After"] = str(retry_after)
                        return resp, status_code

                    _rate_limit_store[key].append(current_time)

            result = f(*args, **kwargs)
            if pending_token_registration is not None and not skip_handler:
                status_code = 200
                if (
                    isinstance(result, tuple)
                    and len(result) >= 2
                    and isinstance(result[1], int)
                    and not isinstance(result[1], bool)
                ):
                    status_code = result[1]
                elif hasattr(result, "status_code"):
                    raw_sc = getattr(result, "status_code", 200)
                    if isinstance(raw_sc, int) and not isinstance(raw_sc, bool):
                        status_code = raw_sc
                if 200 <= status_code < 300:
                    token_key, distinct_key, _token = pending_token_registration
                    with _rate_limit_lock:
                        # Under a saturated store, keep the accepted endpoint
                        # bucket rather than evicting it for an optional
                        # polling cache entry.
                        if (
                            token_key not in _rate_limit_store
                            and len(_rate_limit_store) < _RATE_LIMIT_MAX_ENTRIES
                        ):
                            count = _rate_limit_distinct_token_counts.get(distinct_key, 0)
                            if count < _RATE_LIMIT_MAX_DISTINCT_TOKENS:
                                _rate_limit_store[token_key] = [current_time]
                                # Keep the polling bucket aligned with the effective
                                # endpoint window, including MNS_RATE_LIMIT_<ENDPOINT>_WINDOW.
                                # Using the decorator argument here would let a
                                # token-poll bypass outlive an administrator's
                                # endpoint-specific override.
                                _rate_limit_window_by_key[token_key] = effective_window_seconds
                                _rate_limit_distinct_token_counts[distinct_key] = count + 1

            return result

        return wrapper

    return decorator


# ============================================================
# API Key Extraction
# ============================================================
def _safe_app_context() -> tuple[logging.Logger, str, bool]:
    app_logger = logger
    req_id = "-"
    is_testing = False
    try:
        from flask import current_app

        is_testing = bool(current_app.config.get("TESTING", False))
        app_logger = current_app.logger
        req_id = getattr(g, "request_id", "-")
    except (RuntimeError, AttributeError):
        pass
    except Exception:
        pass
    return app_logger, req_id, is_testing


def extract_api_key(req: Any) -> str:
    """Extract Mistral or OpenAI API key based on the configured provider.

    Always uses the server-stored key. Client-provided keys via the
    Authorization header are only accepted when **all** of the following hold:
      * ``TESTING`` is True,
      * the app is not in production (``MNS_PROD`` is unset), and
      * the opt-in environment variable ``MNS_ALLOW_CLIENT_API_KEY=1`` is set.

    The extra ``MNS_ALLOW_CLIENT_API_KEY`` gate prevents a TESTING mode
    accidentally left enabled in a shared / semi-public environment from
    letting any caller supply (and therefore extract via error messages or
    side effects) their own key.
    """
    from credential_manager import (
        PREVIEW_API_KEY,
        get_openai_api_key,
        is_local_openai_base_url,
        is_openai_provider,
        is_preview_mode,
    )

    app_log, req_id, is_testing = _safe_app_context()

    if is_openai_provider():
        stored_oa: str = _as_text(get_openai_api_key())
        if stored_oa:
            app_log.debug(
                "OpenAI key source=stored fp=%s id=%s",
                _token_fingerprint(stored_oa),
                req_id,
            )
            return stored_oa
        if is_local_openai_base_url():
            return "ollama-local"
        if is_preview_mode():
            return PREVIEW_API_KEY

        if (
            is_testing
            and not _is_production_env()
            and _route_env_bool("MNS_ALLOW_CLIENT_API_KEY")
        ):
            auth_header = str(req.headers.get("Authorization", ""))
            if auth_header.startswith("Bearer "):
                test_key_oa: str = auth_header.removeprefix("Bearer ").strip()
                if test_key_oa:
                    app_log.debug(
                        "OpenAI key source=test_header id=%s",
                        req_id,
                    )
                    return test_key_oa

        app_log.warning(
            "OpenAI key missing in secure storage id=%s", req_id
        )
        return ""

    stored: str = _as_text(get_mistral_api_key())
    if stored:
        app_log.debug(
            "Mistral key source=stored fp=%s id=%s",
            _token_fingerprint(stored),
            req_id,
        )
        return stored

    if (
        is_testing
        and not _is_production_env()
        and _route_env_bool("MNS_ALLOW_CLIENT_API_KEY")
    ):
        auth_header = str(req.headers.get("Authorization", ""))
        if auth_header.startswith("Bearer "):
            test_key: str = auth_header.removeprefix("Bearer ").strip()
            if test_key:
                app_log.debug(
                    "Mistral key source=test_header id=%s",
                    req_id,
                )
                return test_key

    app_log.warning(
        "Mistral key missing in secure storage id=%s", req_id
    )
    return ""


def extract_langsearch_api_key(req: Any) -> str:
    """Extract LangSearch API key from stored config. Always uses secure storage.

    Client-provided keys require the same MNS_ALLOW_CLIENT_API_KEY opt-in as
    extract_api_key; see that function for the rationale.
    """
    app_log, req_id, is_testing = _safe_app_context()

    stored: str = _as_text(get_langsearch_api_key())
    if stored:
        app_log.debug(
            "LangSearch key source=stored fp=%s id=%s",
            _token_fingerprint(stored),
            req_id,
        )
        return stored

    if (
        is_testing
        and not _is_production_env()
        and _route_env_bool("MNS_ALLOW_CLIENT_API_KEY")
    ):
        hdr: str = str(req.headers.get("X-LangSearch-Key", ""))
        if hdr:
            return hdr
    return ""


def extract_tavily_api_key(req: Any) -> str:
    """Extract Tavily API key from stored config. Always uses secure storage.

    Client-provided keys require the same MNS_ALLOW_CLIENT_API_KEY opt-in as
    extract_api_key; see that function for the rationale.
    """
    app_log, req_id, is_testing = _safe_app_context()

    stored: str = _as_text(get_tavily_api_key())
    if stored:
        app_log.debug(
            "Tavily key source=stored fp=%s id=%s",
            _token_fingerprint(stored),
            req_id,
        )
        return stored

    if (
        is_testing
        and not _is_production_env()
        and _route_env_bool("MNS_ALLOW_CLIENT_API_KEY")
    ):
        hdr: str = str(req.headers.get("X-Tavily-Key", ""))
        if hdr:
            return hdr
    return ""


# ============================================================
# Stock Cache Helpers
# ============================================================

# Circuit breaker cleanup state (time-based, not per-request)
_circuit_cleanup_ts: float = 0.0
_CIRCUIT_CLEANUP_INTERVAL: int = 120  # seconds


def cleanup_history_circuit_state(now_ts: float | None = None, stale_after_sec: int = 600) -> None:
    """Remove expired circuit breaker states to free up memory.

    Uses a time-based guard to avoid running cleanup on every request.
    """
    global _circuit_cleanup_ts
    now_value = time.time() if now_ts is None else now_ts

    with app_state.market.history_circuit_lock:
        if now_ts is None:
            if now_value - _circuit_cleanup_ts < _CIRCUIT_CLEANUP_INTERVAL:
                return
            _circuit_cleanup_ts = now_value

        stale_symbols = []
        for sym, state in list(app_state.market.history_circuit_state.items()):
            if state is None:
                stale_symbols.append(sym)
                continue
            open_until = state.open_until or 0.0
            status = state.status or "CLOSED"
            is_stale_open = (
                status == "OPEN"
                and open_until > 0.0
                and open_until <= (now_value - stale_after_sec)
            )
            is_clean_closed = status == "CLOSED" and state.timeout_streak == 0
            if is_stale_open or is_clean_closed:
                stale_symbols.append(sym)
        for sym in stale_symbols:
            app_state.market.history_circuit_state.pop(sym, None)


def _stock_display_name(symbol: str, market: str) -> str:
    container = _get_stock_container(market)
    if container and symbol in container:
        value = container[symbol]
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            return str(normalize_text(value.get("name"), symbol))
    return _default_stock_names(market).get(symbol, symbol)


def _stock_mutation_error_from_validation(
    exc: ValidationError, *, require_name: bool
) -> tuple[Any, int]:
    """Map canonical stock-mutation schema failures to historic errors.

    The historic ``_parse_stock_request`` checked identity fields first, then
    required-field presence, and only then name length / symbol shape.
    Pydantic reports every failure at once in field order, so re-order before
    picking the single error the client sees.
    """
    errors = exc.errors()
    identity_errors = [
        candidate
        for candidate in errors
        if (
            candidate.get("loc")
            and str(candidate["loc"][0]) in ("symbol", "market")
        )
        or (
            candidate.get("type") == "value_error"
            and any(
                marker in str(candidate.get("msg", ""))
                for marker in ("invalid_market", "invalid_symbol", "field_required")
            )
        )
    ]
    name_required_errors = [
        candidate
        for candidate in errors
        if candidate.get("loc")
        and str(candidate["loc"][0]) == "name"
        and (
            candidate.get("type") == "missing"
            or "field_required_name" in str(candidate.get("msg", ""))
        )
    ]
    name_type_errors = [
        candidate
        for candidate in errors
        if candidate.get("loc")
        and str(candidate["loc"][0]) == "name"
        and "name_must_be_string" in str(candidate.get("msg", ""))
    ]
    err: Mapping[str, Any]
    if identity_errors:
        err = identity_errors[0]
    elif name_type_errors:
        err = name_type_errors[0]
    elif require_name and name_required_errors:
        err = name_required_errors[0]
    else:
        err = errors[0] if errors else {"type": "value_error", "msg": str(exc), "loc": ()}
    loc = err.get("loc") or ()
    field = str(loc[0]) if loc else ""
    message = str(err.get("msg", ""))
    err_type = str(err.get("type", ""))

    if "name_must_be_string" in message:
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": "name must be a string"}
        )
    if "invalid_market" in message:
        return error_response(ErrorCode.INVALID_MARKET)
    if "invalid_symbol" in message:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if field == "market":
        return error_response(ErrorCode.INVALID_MARKET)
    if field == "symbol":
        if err_type in ("missing", "string_too_short") or "field_required" in message:
            return error_response(
                ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["symbol"]}
            )
        return error_response(ErrorCode.INVALID_SYMBOL)
    if field == "name":
        if err_type == "missing" or "field_required_name" in message:
            return error_response(
                ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["name"]}
            )
        if "name_too_long" in message:
            return error_response(
                ErrorCode.UNSAFE_INPUT,
                details={"reason": f"nameは{MAX_STOCK_NAME_LENGTH}文字以下である必要があります"},
            )
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": "name must be a string"}
        )
    return error_response(ErrorCode.MALFORMED_INPUT)


def _validated_stock_mutation_to_dict(validated: Any, raw_data: dict) -> dict:
    """Render the canonical model back to the historic parsed-dict shape."""
    raw_symbol_val = raw_data.get("symbol")
    raw_symbol = normalize_symbol(raw_symbol_val)
    name = getattr(validated, "name", None)
    if name is None and raw_data.get("name") is None:
        name = ""
    return {
        "raw_symbol": raw_symbol,
        "name": name if isinstance(name, str) else normalize_text(name),
        "market": getattr(validated, "market", ""),
        "symbol": getattr(validated, "symbol", ""),
    }


def _parse_stock_add_request(
    data: dict,
) -> tuple[dict | None, tuple[Any, int] | None]:
    """Validate an add body with the canonical ``StockAddRequest`` schema."""
    try:
        validated = StockAddRequest.model_validate(data)
    except ValidationError as exc:
        return None, _stock_mutation_error_from_validation(exc, require_name=True)
    return _validated_stock_mutation_to_dict(validated, data), None


def _parse_stock_delete_request(
    data: dict,
) -> tuple[dict | None, tuple[Any, int] | None]:
    """Validate a delete body with the canonical ``StockDeleteRequest`` schema."""
    try:
        validated = StockDeleteRequest.model_validate(data)
    except ValidationError as exc:
        return None, _stock_mutation_error_from_validation(exc, require_name=False)
    parsed = _validated_stock_mutation_to_dict(validated, data)
    parsed["name"] = ""
    return parsed, None


def _parse_stock_add_ext_request(
    data: dict,
) -> tuple[dict | None, tuple[Any, int] | None]:
    """Validate an extension add body with ``StockAddExtRequest``."""
    try:
        validated = StockAddExtRequest.model_validate(data)
    except ValidationError as exc:
        return None, _stock_mutation_error_from_validation(exc, require_name=False)
    parsed = _validated_stock_mutation_to_dict(validated, data)
    if parsed.get("name") is None:
        parsed["name"] = ""
    return parsed, None


def _parse_stock_request(
    data: dict, require_name: bool = False, default_market: str = "us"
) -> tuple[dict | None, tuple[Any, int] | None]:
    """Legacy entry point kept for backward compatibility.

    Dispatches to the canonical schema-backed parsers so ``schemas/stocks.py``
    stays the single rule owner; behavior is unchanged for the three historic
    call shapes (add / delete / add_ext).
    """
    if require_name and default_market == "":
        return _parse_stock_add_request(data)
    if not require_name and default_market == "":
        return _parse_stock_delete_request(data)
    return _parse_stock_add_ext_request(data)


def _history_query_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map StockHistoryQueryRequest validation errors to historical endpoint error responses."""
    errors = exc.errors()
    for err in errors:
        loc = err.get("loc", ())
        msg = str(err.get("msg", "")).lower()
        if "symbol" in loc or "symbol" in msg:
            return error_response(ErrorCode.INVALID_SYMBOL)
    for err in errors:
        loc = err.get("loc", ())
        if "market" in loc:
            return error_response(ErrorCode.INVALID_MARKET)
    for err in errors:
        loc = err.get("loc", ())
        if "period" in loc:
            return error_response(ErrorCode.INVALID_PERIOD)
    for err in errors:
        loc = err.get("loc", ())
        if "interval" in loc:
            return error_response(
                ErrorCode.INVALID_INTERVAL,
                details={"allowed": sorted(VALID_HISTORY_INTERVALS)},
            )
    return error_response(ErrorCode.INVALID_SYMBOL)


def _parse_stock_history_request(
    args: Any,
) -> tuple[StockHistoryQueryRequest | None, tuple[Any, int] | None]:
    """Validate /api/stock-history query parameters with StockHistoryQueryRequest."""
    raw_dict = args.to_dict() if hasattr(args, "to_dict") else dict(args)
    try:
        validated = StockHistoryQueryRequest.model_validate(raw_dict)
        return validated, None
    except ValidationError as exc:
        return None, _history_query_error_from_validation(exc)


def _details_query_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map StockDetailsQueryRequest validation errors to historical endpoint error responses."""
    errors = exc.errors()
    for err in errors:
        loc = err.get("loc", ())
        msg = str(err.get("msg", "")).lower()
        if "symbol" in loc or "symbol" in msg:
            return error_response(ErrorCode.INVALID_SYMBOL)
    for err in errors:
        loc = err.get("loc", ())
        if "market" in loc:
            return error_response(ErrorCode.INVALID_MARKET)
    return error_response(ErrorCode.INVALID_SYMBOL)


def _parse_stock_details_request(
    args: Any,
) -> tuple[StockDetailsQueryRequest | None, tuple[Any, int] | None]:
    """Validate /api/stock-details query parameters with StockDetailsQueryRequest."""
    raw_dict = args.to_dict() if hasattr(args, "to_dict") else dict(args)
    try:
        validated = StockDetailsQueryRequest.model_validate(raw_dict)
        return validated, None
    except ValidationError as exc:
        return None, _details_query_error_from_validation(exc)


def _screener_query_error_from_validation(exc: ValidationError) -> tuple[Response, int]:
    """Map ScreenerQueryRequest validation errors to historical endpoint error responses."""
    errors = exc.errors()
    for err in errors:
        msg = str(err.get("msg", ""))
        loc = err.get("loc", ())
        field_name = str(loc[-1]) if loc else ""
        if "min_price_greater_than_max" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": "min_price は max_price 以下である必要があります",
                    "fields": ["min_price", "max_price"],
                },
                status_code=400,
            )
        if "min_change_greater_than_max" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": "min_change は max_change 以下である必要があります",
                    "fields": ["min_change", "max_change"],
                },
                status_code=400,
            )
        if "min_market_cap_greater_than_max" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": "min_market_cap は max_market_cap 以下である必要があります",
                    "fields": ["min_market_cap", "max_market_cap"],
                },
                status_code=400,
            )
        if "min_pe_greater_than_max" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": "min_pe は max_pe 以下である必要があります",
                    "fields": ["min_pe", "max_pe"],
                },
                status_code=400,
            )
        if "must_be_non_negative" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": f"{field_name} は0以上の数値である必要があります",
                    "fields": [field_name],
                },
                status_code=400,
            )
        if "must_be_finite" in msg or "finite_number" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": f"{field_name} は有限数で指定してください",
                    "fields": [field_name],
                },
                status_code=400,
            )
        if (
            field_name in ("min_change", "max_change")
            and err.get("type", "") in ("greater_than_equal", "less_than_equal")
        ):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": f"{field_name} は -100〜10000 の範囲で指定してください",
                    "fields": [field_name],
                },
                status_code=400,
            )
        if (
            "bool_type_not_allowed" in msg
            or "must_be_number" in msg
            or "float_parsing" in err.get("type", "")
        ):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": f"{field_name} は数値で指定してください",
                    "fields": [field_name],
                },
                status_code=400,
            )
        # string_too_long はフィールド非依存に拾うと sector(100 文字上限)にも
        # 検索ワードのメッセージを返してしまう。上限は pydantic の ctx から引き、
        # 利用者の目にする語彙だけフィールド別に寄せる。
        if err.get("type", "") == "string_too_long":
            ctx = err.get("ctx")
            max_length = ctx.get("max_length") if isinstance(ctx, dict) else None
            if field_name == "q":
                reason = "検索ワードは200文字以内で入力してください"
            elif field_name == "sector":
                reason = "sector は100文字以内で入力してください"
            elif isinstance(max_length, int):
                reason = f"{field_name} は{max_length}文字以内で入力してください"
            else:
                reason = f"{field_name} が長すぎます"
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": reason, "fields": [field_name]},
                status_code=400,
            )
        if "q" in loc:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "reason": "検索ワードは200文字以内で入力してください",
                    "fields": [field_name or "q"],
                },
                status_code=400,
            )
        if "market" in loc:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "market は all/us/jp のいずれかを指定してください"},
                status_code=400,
            )
        if "sort_by" in loc:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "sort_by の値が不正です"},
                status_code=400,
            )
        if "sort_order" in loc:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "sort_order は asc/desc のいずれかを指定してください"},
                status_code=400,
            )
        if "limit" in loc or "limit_must_be_integer" in msg:
            # API-6: split range violations (greater_than_equal /
            # less_than_equal from ge=1, le=500) from genuine type errors so
            # out-of-range limits are not reported as "not an integer".
            # pydantic's ErrorDetails.type is always a str (matches the
            # un-coerced err.get("type", "") reads above/below in this
            # function), so no str() wrapper here.
            err_type = err.get("type", "")
            if err_type in ("greater_than_equal", "less_than_equal"):
                reason = "limit は1〜500の整数で指定してください"
            else:
                reason = "limit は整数で指定してください"
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": reason, "fields": ["limit"]},
                status_code=400,
            )
    return error_response(
        ErrorCode.INVALID_INPUT,
        details={"reason": "入力パラメータが不正です"},
        status_code=400,
    )


def _parse_screener_request(
    args: Any,
) -> tuple[ScreenerQueryRequest | None, tuple[Response, int] | None]:
    """Validate /api/screener query parameters with ScreenerQueryRequest."""
    raw_dict = args.to_dict() if hasattr(args, "to_dict") else dict(args)
    try:
        validated = ScreenerQueryRequest.model_validate(raw_dict)
        return validated, None
    except ValidationError as exc:
        return None, _screener_query_error_from_validation(exc)


def _heatmap_query_error_from_validation(exc: ValidationError) -> tuple[Response, int]:
    """Map HeatmapQueryRequest validation errors to historical endpoint error responses."""
    for err in exc.errors():
        msg = str(err.get("msg", ""))
        if "unsupported_heatmap_market" in msg:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "heatmap market は us/jp のみ対応です"},
                status_code=400,
            )
    return error_response(ErrorCode.INVALID_MARKET)


def _parse_heatmap_request(
    args: Any,
) -> tuple[HeatmapQueryRequest | None, tuple[Response, int] | None]:
    """Validate /api/heatmap query parameters with HeatmapQueryRequest."""
    raw_dict = args.to_dict() if hasattr(args, "to_dict") else dict(args)
    try:
        validated = HeatmapQueryRequest.model_validate(raw_dict)
        return validated, None
    except ValidationError as exc:
        return None, _heatmap_query_error_from_validation(exc)


def _portfolio_numeric_error(field: str, err: Mapping[str, Any]) -> str:
    """Render the exact message ``parse_non_negative_float`` used to return."""
    err_type = str(err.get("type", ""))
    ctx = err.get("ctx") or {}
    if err_type == "finite_number":
        return f"{field} must be finite"
    if err_type == "less_than_equal":
        # Pydantic reports integer bounds as floats; the old route rendered the
        # int constants directly, so keep that spelling for byte-identical text.
        if field == "shares":
            return f"shares must be <= {PORTFOLIO_SHARES_MAX}"
        if field == "avg_price":
            return f"avg_price must be <= {PORTFOLIO_AVG_PRICE_MAX}"
        return f"{field} must be <= {ctx.get('le')}"
    if err_type == "greater_than_equal":
        return f"{field} must be >= 0"
    if err_type == "greater_than":
        # avg_fx_rate is gt=0.0, not ge=0.0. Telling a caller with -1 to retry
        # with ">= 0" sent them into a second failure (0 is also rejected).
        if field == "avg_fx_rate":
            return "avg_fx_rateは正の数値である必要があります"
        raw_input = err.get("input")
        try:
            if raw_input is not None and float(raw_input) < 0:
                return f"{field} must be >= 0"
        except (TypeError, ValueError, OverflowError):
            pass
        return f"{field} must be greater than 0"
    return f"{field} must be a number"


def _portfolio_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical-schema failures back to the endpoint's historic errors.

    The old route validated identity fields first, then required-field
    presence, and only then parsed numbers.  Pydantic reports every error at
    once in field order, so re-order before picking the single error the
    client sees (``shares="abc"`` with a missing ``avg_price`` must still say
    ``avg_price`` is required).
    """
    errors = exc.errors()
    identity_errors = [
        candidate
        for candidate in errors
        if (
            candidate.get("loc")
            and str(candidate["loc"][0]) in ("symbol", "market")
        )
        or (
            candidate.get("type") == "value_error"
            and any(
                marker in str(candidate.get("msg", ""))
                for marker in ("invalid_market", "invalid_symbol")
            )
        )
    ]
    required_numeric = [
        candidate
        for candidate in errors
        if candidate.get("loc")
        and str(candidate["loc"][0]) in ("shares", "avg_price")
        and (
            candidate.get("type") == "missing"
            or (
                candidate.get("type") == "value_error"
                and "field_required" in str(candidate.get("msg", ""))
            )
        )
    ]
    err: Mapping[str, Any]
    if identity_errors:
        err = identity_errors[0]
    elif required_numeric:
        err = required_numeric[0]
    else:
        err = errors[0] if errors else {"type": "value_error", "msg": str(exc), "loc": ()}
    loc = err.get("loc") or ()
    field = str(loc[0]) if loc else ""
    message = str(err.get("msg", ""))
    err_type = str(err.get("type", ""))

    if err_type == "value_error" and "invalid_market" in message:
        return error_response(ErrorCode.INVALID_MARKET)
    if err_type == "value_error" and "invalid_symbol" in message:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if field == "market":
        return error_response(ErrorCode.INVALID_MARKET)
    if field == "symbol":
        if err_type in ("missing", "string_too_short") or (
            err_type == "value_error" and "field_required" in message
        ):
            return error_response(
                ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["symbol"]}
            )
        return error_response(ErrorCode.INVALID_SYMBOL)
    if field in ("shares", "avg_price") and (
        err_type == "missing" or (err_type == "value_error" and "field_required" in message)
    ):
        return error_response(ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": [field]})
    if "Portfolio total value" in message:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": f"ポートフォリオ総額は{PORTFOLIO_TOTAL_VALUE_MAX:,}以下である必要があります"
            },
        )
    return error_response(
        ErrorCode.INVALID_INPUT, details={"reason": _portfolio_numeric_error(field, err)}
    )


def _parse_portfolio_request(
    data: dict,
) -> tuple[PortfolioUpdateRequest | None, tuple[Any, int] | None]:
    """Validate a portfolio update body with the canonical schema."""
    try:
        return PortfolioUpdateRequest.model_validate(data), None
    except ValidationError as exc:
        return None, _portfolio_error_from_validation(exc)


def _conversation_scope_error_from_validation(
    exc: ValidationError,
) -> tuple[Any, int] | None:
    """Render the canonical conversation_scope error for the AI endpoints.

    Chat, analyze-v2 and the AI-portfolio endpoints all accept the same optional
    scope token; resolve_conversation_scope only honours tokens matching
    URL_SAFE_TOKEN_PATTERN (16-128 URL-safe chars), so the schemas enforce the
    same shape/bound and the adapters must report type/length/shape violations
    identically.
    """
    errors = exc.errors()
    scope_errors = [
        candidate
        for candidate in errors
        if (candidate.get("loc") or (None,))[0] == "conversation_scope"
    ]
    if not scope_errors:
        return None
    if any(candidate.get("type") == "string_too_long" for candidate in scope_errors):
        reason = "conversation_scope must be a string of at most 128 characters"
    elif any(
        candidate.get("type") == "string_pattern_mismatch" for candidate in scope_errors
    ):
        # The schema and resolve_conversation_scope share one token pattern:
        # a shape that the resolver would silently discard is a typed 400 here
        # instead of being accepted then ignored.
        reason = (
            "conversation_scope must be a string of 16-128 URL-safe characters "
            "([A-Za-z0-9_-])"
        )
    else:
        reason = "conversation_scope must be a string"
    return error_response(
        ErrorCode.INVALID_INPUT,
        details={"reason": reason, "fields": ["conversation_scope"]},
        status_code=400,
    )


def _chat_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical chat-schema failures back to the endpoint's errors.

    The old ``api_chat`` route checked fields sequentially: non-string
    identity/message types, then message length, then market presence, then
    the combined symbol/message presence, then symbol shape, and finally
    the operation token. Pydantic reports every failure at once in field
    order, so re-order before picking the single error the client sees.
    """
    errors = exc.errors()
    messages = [str(candidate.get("msg", "")) for candidate in errors]
    joined = " ".join(messages)
    if "message_must_be_string" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "message must be a string", "fields": ["message"]},
            status_code=400,
        )
    if "message_too_long" in joined or any(
        candidate.get("loc") == ("message",) and candidate.get("type") == "string_too_long"
        for candidate in errors
    ):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": f"メッセージは{CHAT_MAX_MSG_LENGTH}文字以内で入力してください。"},
            status_code=400,
        )
    if "invalid_market" in joined or any(
        (candidate.get("loc") or (None,))[0] == "market" for candidate in errors
    ):
        return error_response(ErrorCode.INVALID_MARKET)
    symbol_blank = any(
        (candidate.get("loc") or (None,))[0] == "symbol"
        and (
            candidate.get("type") in ("missing", "string_too_short")
            or "field_required" in str(candidate.get("msg", ""))
        )
        for candidate in errors
    )
    message_blank = any(
        (candidate.get("loc") or (None,))[0] == "message"
        and (
            candidate.get("type") in ("missing", "string_too_short")
            or "field_required" in str(candidate.get("msg", ""))
        )
        for candidate in errors
    )
    if symbol_blank or message_blank:
        return error_response(
            ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["symbol", "message"]}
        )
    if "invalid_symbol" in joined or any(
        (candidate.get("loc") or (None,))[0] == "symbol" for candidate in errors
    ):
        return error_response(ErrorCode.INVALID_SYMBOL)
    if any((candidate.get("loc") or (None,))[0] == "request_token" for candidate in errors):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "request_token must be a 16-128 character URL-safe token"},
            status_code=400,
        )
    # Optional fields are validated by the schema too; surface them as typed
    # INVALID_INPUT errors (matching analyze-v2) instead of a generic
    # "malformed JSON" envelope.
    for opt_field in ("sector", "industry", "market_cap", "pe_ratio"):
        if any((candidate.get("loc") or (None,))[0] == opt_field for candidate in errors):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": f"{opt_field} が不正です", "fields": [opt_field]},
                status_code=400,
            )
    scope_error = _conversation_scope_error_from_validation(exc)
    if scope_error is not None:
        return scope_error
    return error_response(ErrorCode.MALFORMED_INPUT)


def _parse_chat_request(
    data: dict,
) -> tuple[AIChatRequest | None, tuple[Any, int] | None]:
    """Validate a chat body with the canonical ``AIChatRequest`` schema."""
    try:
        return AIChatRequest.model_validate(data), None
    except ValidationError as exc:
        return None, _chat_error_from_validation(exc)


def _analyze_v2_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical analyze-v2 failures back to the endpoint's errors.

    The old ``api_analyze_v2`` route checked fields sequentially: symbol and
    market types, name type/length, chart_data shape, price shape/range, then
    market presence, symbol presence/shape, and finally the operation token.
    The schema raises the first failure in that same order, so the adapter
    replays the single error the client used to see. Unreachable field-level
    fallbacks (``market``/``symbol`` locations) stay so a future schema edit
    cannot leak a raw validation message.
    """
    errors = exc.errors()
    joined = " ".join(str(candidate.get("msg", "")) for candidate in errors)
    locs = [(candidate.get("loc") or (None,))[0] for candidate in errors]
    if "symbol_not_string" in joined:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if "market_not_string" in joined:
        return error_response(ErrorCode.INVALID_MARKET)
    if "name_must_be_string" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": "name must be a string"}
        )
    if "name_too_long" in joined:
        return error_response(
            ErrorCode.UNSAFE_INPUT,
            details={"reason": f"nameは{MAX_STOCK_NAME_LENGTH}文字以下である必要があります"},
        )
    if "chart_data_must_be_list" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "chart_data must be a list", "fields": ["chart_data"]},
            status_code=400,
        )
    if "chart_data_too_many" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "chart_data has too many points (max 5000)",
                "fields": ["chart_data"],
            },
            status_code=400,
        )
    if "chart_data_entry_not_object" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "chart_data entries must be objects",
                "fields": ["chart_data"],
            },
            status_code=400,
        )
    if "price_must_be_number" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "price must be a finite number", "fields": ["price"]},
            status_code=400,
        )
    if "price_not_finite" in joined or "price_negative" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "price must be a finite non-negative number",
                "fields": ["price"],
            },
            status_code=400,
        )
    if "market_empty" in joined or "market" in locs:
        return error_response(ErrorCode.INVALID_MARKET)
    if "symbol_required" in joined:
        return error_response(
            ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["symbol"]}
        )
    if "symbol_bad_shape" in joined or "symbol" in locs:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if "request_token" in locs:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "request_token must be a 16-128 character URL-safe token"},
            status_code=400,
        )
    for opt_field in ("sector", "industry", "market_cap", "pe_ratio"):
        if opt_field in locs:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": f"{opt_field} が不正です", "fields": [opt_field]},
                status_code=400,
            )
    scope_error = _conversation_scope_error_from_validation(exc)
    if scope_error is not None:
        return scope_error
    return error_response(ErrorCode.MALFORMED_INPUT)


def _parse_analyze_v2_request(
    data: dict,
) -> tuple[AIAnalyzeV2Request | None, tuple[Any, int] | None]:
    """Validate an analyze-v2 body with ``AIAnalyzeV2Request``."""
    try:
        return AIAnalyzeV2Request.model_validate(data), None
    except ValidationError as exc:
        return None, _analyze_v2_error_from_validation(exc)


def _technical_lines_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical technical-lines failures back to the endpoint's errors.

    The old ``api_ai_technical_lines`` route checked fields sequentially:
    symbol presence/type, market type/presence, symbol presence/shape, then
    period and history_data shape. The schema raises the first failure in
    that same order, so the adapter replays the single error the client used
    to see. Unlike its neighbors, this endpoint renders a non-string symbol
    with a ``fields`` list and a bare ``INVALID_MARKET`` for a non-string
    market; both quirks are preserved here.
    """
    errors = exc.errors()
    joined = " ".join(str(candidate.get("msg", "")) for candidate in errors)
    locs = [(candidate.get("loc") or (None,))[0] for candidate in errors]
    if "symbol_required" in joined:
        return error_response(
            ErrorCode.MISSING_REQUIRED_FIELD,
            details={"fields": ["symbol"]},
            status_code=400,
        )
    if "symbol_not_string" in joined:
        return error_response(
            ErrorCode.INVALID_SYMBOL,
            details={"fields": ["symbol"]},
            status_code=400,
        )
    if "market_not_string" in joined or "market_empty" in joined or "market" in locs:
        return error_response(ErrorCode.INVALID_MARKET)
    if "symbol_bad_shape" in joined or "symbol" in locs:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if "period_invalid" in joined or "period" in locs:
        return error_response(
            ErrorCode.INVALID_PERIOD,
            details={"reason": "periodは指定された期間のいずれかである必要があります"},
            status_code=400,
        )
    if "history_data_must_be_list" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "history_data must be a list", "fields": ["history_data"]},
            status_code=400,
        )
    if "history_data_too_many" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "history_data has too many points (max 5000)",
                "fields": ["history_data"],
            },
            status_code=400,
        )
    if "history_data_entry_not_object" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "history_data entries must be objects",
                "fields": ["history_data"],
            },
            status_code=400,
        )
    return error_response(ErrorCode.MALFORMED_INPUT)


def _parse_technical_lines_request(
    data: dict,
) -> tuple[AITechnicalLinesRequest | None, tuple[Any, int] | None]:
    """Validate a technical-lines body with ``AITechnicalLinesRequest``."""
    try:
        return AITechnicalLinesRequest.model_validate(data), None
    except ValidationError as exc:
        return None, _technical_lines_error_from_validation(exc)


def _chart_image_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical chart-image failures back to the endpoint's errors.

    The old ``api_analyze_chart_image`` route checked fields sequentially:
    image presence/shape/size, the Data-URI vs Base64 branch checks, symbol
    type/shape, market type/presence, then prompt type/length. The schema
    raises the first failure in that same order, so the adapter replays the
    single error the client used to see.
    """
    errors = exc.errors()
    joined = " ".join(str(candidate.get("msg", "")) for candidate in errors)
    locs = [(candidate.get("loc") or (None,))[0] for candidate in errors]
    if "image_required" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "image_data (Base64またはData URI) が必要です"},
            status_code=400,
        )
    if "image_too_large" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "image_dataが大きすぎます（上限約5MB）"},
            status_code=400,
        )
    if "image_bad_data_uri" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "image_dataはimage/*のData URI形式である必要があります"},
            status_code=400,
        )
    if "image_svg" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "SVG画像はサポートされていません"},
            status_code=400,
        )
    if "image_bad_mime" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "対応形式は png/jpeg/gif/webp のbase64 Data URIのみです"},
            status_code=400,
        )
    if "image_bad_b64" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "image_dataのData URIはbase64形式である必要があります"},
            status_code=400,
        )
    if "image_url" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "URL形式のimage_dataは許可されていません。"
                "Data URIまたはBase64で送信してください"
            },
            status_code=400,
        )
    if "image_bad_scheme" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "image_dataのData URI形式が不正です"},
            status_code=400,
        )
    if "image_bad_base64" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "image_dataはBase64形式である必要があります"},
            status_code=400,
        )
    if "symbol_not_string" in joined:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if "market_not_string" in joined or "market_empty" in joined or "market" in locs:
        return error_response(ErrorCode.INVALID_MARKET)
    if "symbol_bad_shape" in joined or "symbol" in locs:
        return error_response(ErrorCode.INVALID_SYMBOL)
    if "prompt_must_be_string" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "prompt must be a string", "fields": ["prompt"]},
            status_code=400,
        )
    if "prompt_too_long" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "promptは2000文字以内で入力してください", "fields": ["prompt"]},
            status_code=400,
        )
    return error_response(ErrorCode.MALFORMED_INPUT)


def _parse_chart_image_request(
    data: dict,
) -> tuple[AIAnalyzeChartImageRequest | None, tuple[Any, int] | None]:
    """Validate a chart-image body with ``AIAnalyzeChartImageRequest``."""
    try:
        return AIAnalyzeChartImageRequest.model_validate(data), None
    except ValidationError as exc:
        return None, _chart_image_error_from_validation(exc)


@overload
def _parse_news_request(
    req: Any,
    *,
    return_token: Literal[False] = False,
) -> tuple[bool | None, tuple[Any, int] | None]: ...


@overload
def _parse_news_request(
    req: Any,
    *,
    return_token: Literal[True],
) -> tuple[bool | None, str | None, tuple[Any, int] | None]: ...


def _parse_news_request(
    req: Any,
    return_token: bool = False,
) -> tuple[bool | None, tuple[Any, int] | None] | tuple[bool | None, str | None, tuple[Any, int] | None]:
    """Validate POST /api/news request body and query parameters via AINewsRequest."""
    body = _parse_optional_json_request()
    if body is None:
        err = error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
        if return_token:
            return None, None, err
        return None, err
    try:
        validated = AINewsRequest.model_validate(body)
        body_force = validated.force
        token = validated.request_token
    except ValidationError:
        err = error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
        if return_token:
            return None, None, err
        return None, err
    query_force = (req.args.get("force") or "").strip().lower() in ("true", "1", "yes")
    force_refresh = bool(query_force or body_force)
    if return_token:
        return force_refresh, token, None
    return force_refresh, None


_CREDENTIALS_KEY_SPECS: dict[str, tuple[Any, int]] = {
    "mistral_api_key": (ErrorCode.INVALID_API_KEY, MISTRAL_API_KEY_MIN_LENGTH),
    "openai_api_key": (ErrorCode.UNSAFE_INPUT, 8),
    "langsearch_api_key": (ErrorCode.UNSAFE_INPUT, LANGSEARCH_API_KEY_MIN_LENGTH),
    "tavily_api_key": (ErrorCode.UNSAFE_INPUT, TAVILY_API_KEY_MIN_LENGTH),
    "alphavantage_api_key": (ErrorCode.UNSAFE_INPUT, 10),
}


_OPENAI_BASE_URL_ERROR_REASONS: dict[str, str] = {
    "url_bad_scheme": "URLは http:// または https:// で始まっている必要があります",
    "url_userinfo_forbidden": "openai_base_url にユーザー情報 (user:pass@) を含めることはできません",
    "url_invalid": "openai_base_url の形式が不正です",
    "url_blocked_target": "openai_base_url の接続先は許可されていません",
}


def openai_base_url_error_response(error_code: str) -> tuple[Any, int] | None:
    """Return a standardized 400 response for an OpenAI base URL validation error."""
    reason = _OPENAI_BASE_URL_ERROR_REASONS.get(error_code)
    if reason is None:
        return None
    return error_response(
        ErrorCode.INVALID_INPUT,
        details={
            "fields": ["openai_base_url"],
            "reason": reason,
        },
        status_code=400,
    )


def _credentials_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical credentials-save failures back to the endpoint's errors.

    The old ``api_credentials`` POST route checked fields sequentially:
    key types, key formats, prompt, API mode, agent id, preview flag, then
    (after the server-state-dependent Agents rules, which stay in the route)
    model shape, provider, base URL, and model names. The schema raises the
    first failure in that same order, so the adapter replays the single
    error the client used to see. Note the historic quirk: a malformed
    Mistral key reports ``INVALID_API_KEY`` while every other malformed key
    reports ``UNSAFE_INPUT``.
    """
    try:
        errors = exc.errors()
        markers = [
            str(candidate.get("msg", "")).split(",")[-1].strip()
            for candidate in errors
            if isinstance(candidate, dict)
        ]
        # The schema raises the first failure only, so at most one marker is
        # present. Match markers exactly: several names share a suffix
        # (``openai_model_not_string`` contains ``model_not_string``).
        first = markers[0] if markers else ""
        kind, _, field = first.partition("|")
        if kind == "cred_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"fields": [field], "reason": "APIキーは文字列で指定してください"},
                status_code=400,
            )
        if kind == "cred_bad_key":
            code, min_length = _CREDENTIALS_KEY_SPECS.get(field, (ErrorCode.UNSAFE_INPUT, 0))
            return error_response(
                code,
                details={"fields": [field], "min_length": min_length},
            )
        if first == "prompt_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "custom_ai_promptは文字列で指定してください"},
                status_code=400,
            )
        if first == "prompt_too_long":
            return error_response(
                ErrorCode.UNSAFE_INPUT,
                details={"reason": "カスタムプロンプトは5000文字以内で入力してください"},
            )
        if first == "mode_invalid":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "mistral_api_modeは chat または agents を指定してください"},
                status_code=400,
            )
        if first == "agent_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "mistral_agent_idは文字列で指定してください"},
                status_code=400,
            )
        if first == "agent_bad_format":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"fields": ["mistral_agent_id"], "reason": "Agent IDの形式が不正です"},
                status_code=400,
            )
        if first == "preview_not_bool":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "preview_modeは真偽値で指定してください"},
                status_code=400,
            )
        if first == "model_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "mistral_modelは有効な文字列で指定してください"},
                status_code=400,
            )
        if first == "mistral_model_control_chars":
            return error_response(
                ErrorCode.UNSAFE_INPUT,
                details={
                    "fields": ["mistral_model"],
                    "reason": "mistral_modelに制御文字を含めることはできません",
                },
                status_code=400,
            )
        if first == "mistral_model_too_long":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "fields": ["mistral_model"],
                    "reason": "mistral_modelは200文字以内で指定してください",
                },
                status_code=400,
            )
        if first == "provider_invalid":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "ai_providerは mistral または openai_compatible を指定してください"},
                status_code=400,
            )
        if first == "url_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "openai_base_urlは文字列で指定してください"},
                status_code=400,
            )
        url_error_resp = openai_base_url_error_response(first)
        if url_error_resp is not None:
            return url_error_resp
        if first == "openai_model_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "openai_modelは文字列で指定してください"},
                status_code=400,
            )
        if first == "openai_model_control_chars":
            return error_response(
                ErrorCode.UNSAFE_INPUT,
                details={
                    "fields": ["openai_model"],
                    "reason": "openai_modelに制御文字を含めることはできません",
                },
                status_code=400,
            )
        if first == "openai_model_too_long":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "fields": ["openai_model"],
                    "reason": "openai_modelは200文字以内で指定してください",
                },
                status_code=400,
            )
        if first == "openai_emb_model_not_string":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "openai_embeddings_modelは文字列で指定してください"},
                status_code=400,
            )
        if first == "openai_emb_model_control_chars":
            return error_response(
                ErrorCode.UNSAFE_INPUT,
                details={
                    "fields": ["openai_embeddings_model"],
                    "reason": "openai_embeddings_modelに制御文字を含めることはできません",
                },
                status_code=400,
            )
        if first == "openai_emb_model_too_long":
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "fields": ["openai_embeddings_model"],
                    "reason": "openai_embeddings_modelは200文字以内で指定してください",
                },
                status_code=400,
            )
    except Exception as err:
        logger.warning("Failed mapping validation error for credentials: %s", err)
    return error_response(ErrorCode.MALFORMED_INPUT)


def _parse_credentials_save_request(
    data: dict,
) -> tuple[CredentialsSaveRequest | None, tuple[Any, int] | None]:
    """Validate a credentials-save body with ``CredentialsSaveRequest``."""
    try:
        return CredentialsSaveRequest.model_validate(data), None
    except ValidationError as exc:
        return None, _credentials_error_from_validation(exc)


def _request_token_error_from_validation(
    exc: ValidationError,
) -> tuple[Any, int] | None:
    """Render the canonical request-token error, or None when the field is valid."""
    if any(
        (candidate.get("loc") or (None,))[0] == "request_token"
        for candidate in exc.errors()
    ):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "request_token must be a 16-128 character URL-safe token",
                "fields": ["request_token"],
            },
            status_code=400,
        )
    return None


def _ai_generate_error_from_validation(exc: ValidationError) -> tuple[Any, int]:
    """Map canonical generate-schema failures to the historic errors."""
    errors = exc.errors()
    joined = " ".join(str(candidate.get("msg", "")) for candidate in errors)
    if "theme_must_be_string" in joined:
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "themeは文字列で指定してください", "fields": ["theme"]},
            status_code=400,
        )
    if any(
        (candidate.get("loc") or (None,))[0] == "theme"
        and candidate.get("type") == "string_too_long"
        for candidate in errors
    ):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "themeは120文字以内で指定してください"},
            status_code=400,
        )
    token_error = _request_token_error_from_validation(exc)
    if token_error is not None:
        return token_error
    scope_error = _conversation_scope_error_from_validation(exc)
    if scope_error is not None:
        return scope_error
    return error_response(
        ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["theme"]}, status_code=400
    )


def _parse_ai_generate_request(
    data: dict,
) -> tuple[str | None, tuple[Any, int] | None]:
    """Validate a generate body with ``AIPortfolioGenerateRequest``."""
    try:
        return AIPortfolioGenerateRequest.model_validate(data).theme, None
    except ValidationError as exc:
        return None, _ai_generate_error_from_validation(exc)


def _parse_ai_rebalance_request(
    data: dict,
) -> tuple[str | None, tuple[Any, int] | None]:
    """Validate a rebalance body with ``AIPortfolioRebalanceRequest``."""
    try:
        req_obj = AIPortfolioRebalanceRequest.model_validate(data)
    except ValidationError as exc:
        errors = exc.errors()
        joined = " ".join(str(candidate.get("msg", "")) for candidate in errors)
        if "theme_must_be_string" in joined:
            return None, error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "themeは文字列で指定してください", "fields": ["theme"]},
                status_code=400,
            )
        if any(
            (candidate.get("loc") or (None,))[0] == "theme"
            and candidate.get("type") == "string_too_long"
            for candidate in errors
        ):
            return None, error_response(
                ErrorCode.MALFORMED_INPUT,
                details={"reason": "テーマは120文字以内で入力してください"},
                status_code=400,
            )
        token_error = _request_token_error_from_validation(exc)
        if token_error is not None:
            return None, token_error
        scope_error = _conversation_scope_error_from_validation(exc)
        if scope_error is not None:
            return None, scope_error
        return None, error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "テーマは120文字以内で入力してください"},
            status_code=400,
        )
    theme = req_obj.theme.strip() if req_obj.theme else ""
    return (theme if theme else "tech"), None


def _parse_ai_delete_request(
    data: dict,
) -> tuple[str | None, tuple[Any, int] | None]:
    """Validate a delete body with ``AIPortfolioDeleteRequest``."""
    try:
        return AIPortfolioDeleteRequest.model_validate(data).id.strip(), None
    except ValidationError as exc:
        joined = " ".join(str(candidate.get("msg", "")) for candidate in exc.errors())
        if "id_must_be_string" in joined:
            return None, error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "idは文字列で指定してください", "fields": ["id"]},
                status_code=400,
            )
        if any(
            candidate.get("type") == "string_too_long" for candidate in exc.errors()
        ):
            return None, error_response(
                ErrorCode.MALFORMED_INPUT,
                details={"reason": "IDは256文字以内で指定してください"},
                status_code=400,
            )
        return None, error_response(
            ErrorCode.MISSING_REQUIRED_FIELD, details={"fields": ["id"]}, status_code=400
        )


def _parse_ai_save_request(
    data: dict,
) -> tuple[AIPortfolioSaveRequest | None, tuple[Any, int] | None]:
    """Validate a save body with ``AIPortfolioSaveRequest``."""
    try:
        return AIPortfolioSaveRequest.model_validate(data), None
    except ValidationError:
        return None, error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "無効なポートフォリオデータです"},
            status_code=400,
        )


def _copy_error_from_marker(marker: str) -> tuple[Any, int]:
    """Render one copy-to-my marker as the historic per-item envelope."""
    kind, _, rest = marker.partition("|")
    if kind == "copy_items_required":
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "itemsリストが必要です"},
            status_code=400,
        )
    if kind == "copy_too_many":
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": f"items は最大 {MAX_AI_PORTFOLIO_ITEMS} 件まで指定できます"},
            status_code=400,
        )
    idx_text, _, extra = rest.partition("|")
    try:
        idx = int(idx_text)
    except (TypeError, ValueError):
        idx = 0
    if kind == "copy_item_not_object":
        reason = f"items[{idx}] が無効です"
        return error_response(
            ErrorCode.MALFORMED_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "copy_bad_symbol_market":
        reason = f"items[{idx}] のシンボルまたは市場が無効です"
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "copy_mismatch":
        reason = f"items[{idx}]: {extra}"
        return error_response(
            ErrorCode.INVALID_MARKET, details={"reason": reason}, status_code=400
        )
    if kind == "copy_duplicate":
        dup_symbol, _, dup_market = extra.partition("|")
        reason = f"items[{idx}] の銘柄が重複しています: {dup_symbol} ({dup_market})"
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "Duplicate stock in items":
        # Sequential-gate marker:
        # "Duplicate stock in items: SYM (mkt) (item IDX)".
        # Here ``rest`` holds the whole marker text (no second "|").
        detail, _, idx_part = rest.rpartition(" (item ")
        try:
            dup_idx = int(idx_part.rstrip(")"))
        except (TypeError, ValueError):
            dup_idx = 0
        detail = detail.removeprefix("Duplicate stock in items: ")
        reason = f"items[{dup_idx}] の銘柄が重複しています: {detail}"
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "copy_bool_numeric":
        reason = f"items[{idx}] の数値が無効です（真偽値は不可）"
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "copy_bad_numeric":
        reason = f"items[{idx}] の数値が無効です"
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "copy_bad_target_range":
        reason = (
            f"items[{idx}] の target_price は 0 より大きく "
            f"{PORTFOLIO_AVG_PRICE_MAX:,.0f} 以下の値が必要です"
        )
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    if kind == "copy_bad_weight_range":
        reason = f"items[{idx}] の weight_pct は 0〜100 の範囲が必要です"
        return error_response(
            ErrorCode.INVALID_INPUT, details={"reason": reason}, status_code=400
        )
    return error_response(
        ErrorCode.MALFORMED_INPUT,
        details={"reason": "無効なポートフォリオデータです"},
        status_code=400,
    )


def _parse_ai_copy_to_my_request(
    data: dict,
) -> tuple[list[tuple[str, str, float, float]] | None, tuple[Any, int] | None]:
    """Validate a copy-to-my body with ``AIPortfolioCopyToMyRequest``.

    Returns normalized ``(symbol, market, target_price, weight_pct)`` tuples
    in input order, exactly as the historic inline loop produced.
    """
    try:
        validated = AIPortfolioCopyToMyRequest.model_validate(data)
    except ValidationError as exc:
        errors = exc.errors()
        first_msg = str(errors[0].get("msg", "")) if errors else ""
        first_loc = errors[0].get("loc", ()) if errors else ()
        marker = first_msg
        # Pydantic v2 prefixes ``Value error, `` to before-validator messages.
        marker = marker.removeprefix("Value error, ")
        if marker.startswith(("copy_", "Total weight", "Duplicate stock in items")):
            if marker.startswith("Total weight"):
                return None, error_response(
                    ErrorCode.INVALID_INPUT,
                    details={"reason": "items の weight_pct 合計は100以下である必要があります"},
                    status_code=400,
                )
            if marker.startswith("Duplicate stock in items"):
                return None, _copy_error_from_marker(f"Duplicate stock in items|{marker}")
            return None, _copy_error_from_marker(marker)
        # Item-level or structural failures that the sequential gate already
        # excludes for route traffic; map conservatively without new text.
        loc = first_loc or ()
        if len(loc) >= 3 and loc[0] == "items" and isinstance(loc[1], int):
            field = str(loc[2])
            if field in ("symbol", "market"):
                return None, _copy_error_from_marker(f"copy_bad_symbol_market|{loc[1]}")
            return None, _copy_error_from_marker(f"copy_bad_numeric|{loc[1]}")
        return None, error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "itemsリストが必要です"},
            status_code=400,
        )
    return [
        (item.symbol, item.market, float(item.target_price or 0.0), float(item.weight_pct or 0.0))
        for item in validated.items
    ], None


def _invalidate_symbol_caches_internal(symbol: str) -> None:
    """Helper to invalidate all in-memory and disk caches for a single stock symbol."""
    # 1. Global in-memory cache (exact keys and delimited '_' prefixes)
    clear_cache_key(f"hist_{symbol}")
    clear_cache_prefix(f"hist_{symbol}_")
    clear_cache_prefix(f"research_context_{symbol}_")
    clear_cache_key(f"info_{symbol}")
    clear_cache_key(f"info_{symbol}__failed")
    clear_cache_prefix(f"info_{symbol}_")

    # 2. yfinance short cache (exact keys and delimited prefixes)
    clear_yfinance_short_cache_key(f"info_short_{symbol}")
    clear_yfinance_short_cache_key(f"info_short_{symbol}__failed")
    clear_yfinance_short_cache_prefix(f"info_short_{symbol}_")
    clear_yfinance_short_cache_key(f"fastinfo_{symbol}")
    clear_yfinance_short_cache_key(f"fastinfo_{symbol}__failed")
    clear_yfinance_short_cache_prefix(f"fastinfo_{symbol}_")
    clear_yfinance_short_cache_prefix(f"history_short_{symbol}_")
    clear_yfinance_short_cache_prefix(f"history_short_payload_{symbol}_")

    # 3. Disk caches (exact keys and delimited prefixes)
    try:
        app_state.stock_disk_cache.delete(f"hist_{symbol}")
        app_state.stock_disk_cache.delete_prefix(f"hist_{symbol}_")
        app_state.stock_disk_cache.delete(f"hist_df_{symbol}")
        app_state.stock_disk_cache.delete_prefix(f"hist_df_{symbol}_")
        app_state.stock_disk_cache.delete(f"info_disk_{symbol}")
        app_state.stock_disk_cache.delete(f"info_disk_{symbol}__failed")
        app_state.stock_disk_cache.delete_prefix(f"info_disk_{symbol}_")
        app_state.payload_disk_cache.delete(f"payload_{symbol}")
        app_state.payload_disk_cache.delete_prefix(f"payload_{symbol}_")
    except Exception as exc:
        logger.debug("Cache invalidation disk partially failed for %s: %s", symbol, exc)


def invalidate_stock_caches(symbol: str) -> None:
    """Invalidate all cache entries related to a specific symbol."""
    clear_cache_prefix("stocks")
    _invalidate_symbol_caches_internal(symbol)


def invalidate_single_stock_cache(symbol: str) -> None:
    """Invalidate only the caches for a single symbol (preserves stocks list)."""
    _invalidate_symbol_caches_internal(symbol)


def ensure_stock_placeholder_in_caches(
    symbol: str,
    name: str,
    market: str,
    shares: float | None = None,
    avg_price: float | None = None,
    avg_fx_rate: float | None = None,
) -> None:
    """Ensure a placeholder entry exists in the stock caches for a symbol and update holdings atomically."""
    # Explicit user intent (add / portfolio update / AI-portfolio copy)
    # overrides a cached transient failure. Without this, a symbol that was
    # negative-cached after a 404/rate-limit showed no data for up to 600s
    # even though the user had just added it.
    try:
        app_state.market.clear_negative_symbol_cache(symbol)
    except Exception:
        pass
    norm_market = market.lower() if isinstance(market, str) else str(market).lower()
    with app_state.cache.sse_data_lock:
        for cache in (
            app_state.market.target_stocks_cache,
            app_state.market.current_stocks_cache,
        ):
            if norm_market in cache:
                target_list = list(cache[norm_market] or [])
            else:
                target_list = []
            match_idx = next(
                (i for i, s in enumerate(target_list) if isinstance(s, dict) and s.get("symbol") == symbol),
                None,
            )
            if match_idx is None:
                new_entry: dict[str, Any] = {
                    "symbol": symbol,
                    "name": name,
                    "market": norm_market,
                    "price": "--",
                    "change": "--",
                    "change_percent": "--",
                    "chart_data": [],
                    "shares": shares if shares is not None else 0,
                    "avg_price": avg_price if avg_price is not None else 0,
                }
                if norm_market not in ("jp", "idx") and avg_fx_rate is not None:
                    new_entry["avg_fx_rate"] = avg_fx_rate
                target_list.append(new_entry)
            else:
                updated_entry = dict(target_list[match_idx])
                if shares is not None:
                    updated_entry["shares"] = shares
                if avg_price is not None:
                    updated_entry["avg_price"] = avg_price
                if norm_market in ("jp", "idx"):
                    updated_entry.pop("avg_fx_rate", None)
                elif avg_fx_rate is not None:
                    updated_entry["avg_fx_rate"] = avg_fx_rate
                elif shares is not None or avg_price is not None:
                    updated_entry.pop("avg_fx_rate", None)
                target_list[match_idx] = updated_entry
            # Replace the market list container (copy-on-write) so concurrent
            # snapshot/interpolation writers checking list identity never
            # overwrite newly added placeholders or updated holdings.
            cache[norm_market] = target_list
        clear_fn = getattr(app_state.market, "clear_watchlist_removed", None)
        if callable(clear_fn):
            clear_fn(symbol, norm_market)


def remove_stock_from_caches(symbol, market):
    """Remove a symbol from both in-memory and disk caches."""
    norm_market = market.lower() if isinstance(market, str) else str(market).lower()
    with app_state.cache.sse_data_lock:
        for cache in (
            app_state.market.target_stocks_cache,
            app_state.market.current_stocks_cache,
        ):
            rows = cache.get(norm_market)
            if not isinstance(rows, list):
                rows = []
            # Cached rows are untrusted persisted data (the sibling readers in
            # this module and bg/sync check ``isinstance(row, dict)``). A
            # malformed row must not turn a watchlist delete into a 500 after
            # the mutation was already persisted; keep non-dict rows untouched.
            cache[norm_market] = [
                s for s in rows if not (isinstance(s, dict) and s.get("symbol") == symbol)
            ]
        mark_fn = getattr(app_state.market, "mark_watchlist_removed", None)
        if callable(mark_fn):
            mark_fn(symbol, norm_market)
    _invalidate_symbol_caches_internal(symbol)
    try:
        app_state.payload_disk_cache.delete(f"payload_{symbol}_{norm_market}")
    except Exception as exc:
        logger.debug(
            "Disk cache cleanup failed during remove_stock_from_caches for %s: %s", symbol, exc
        )


# ============================================================
# Text / Mistral Helpers
# ============================================================
def _extract_text_from_mistral_content(content: Any) -> str:
    """Extract plain text from Mistral API multi-format content responses."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        texts: list[str] = []
        for chunk in content:
            if isinstance(chunk, dict):
                chunk_type = chunk.get("type")
                if chunk_type == "text":
                    text_val = chunk.get("text")
                    if isinstance(text_val, str) and text_val.strip():
                        texts.append(text_val.strip())
            elif (
                hasattr(chunk, "type")
                and chunk.type == "text"
                and hasattr(chunk, "text")
                and isinstance(chunk.text, str)
                and chunk.text.strip()
            ):
                texts.append(chunk.text.strip())
        return "\n".join(texts) if texts else ""
    return ""


_CONVERSATION_SCOPE_TOKEN_RE = re.compile(URL_SAFE_TOKEN_PATTERN)


def resolve_conversation_scope(data: dict[str, Any] | None = None) -> str:
    """Return a validated conversation scope token for AI analysis and portfolio endpoints.

    Fallback chain:
    1. Header: ``X-Conversation-Scope``
    2. Request data / body / query parameter: ``conversation_scope``
    3. Cookie session: ``session['mns_analysis_conversation']``
    4. Auto-generated token via ``secrets.token_urlsafe(24)``
    """
    header_scope = request.headers.get("X-Conversation-Scope") if request else None
    if isinstance(header_scope, str) and _CONVERSATION_SCOPE_TOKEN_RE.fullmatch(
        header_scope.strip()
    ):
        valid_scope = header_scope.strip()
        try:
            session["mns_analysis_conversation"] = valid_scope
        except Exception:
            pass
        return valid_scope

    req_scope: Any = None
    if isinstance(data, dict):
        req_scope = data.get("conversation_scope")
    if not req_scope and request:
        try:
            json_data = request.get_json(silent=True)
            if isinstance(json_data, dict):
                req_scope = json_data.get("conversation_scope")
        except Exception:
            pass
    if not req_scope and request:
        req_scope = request.args.get("conversation_scope")

    if isinstance(req_scope, str) and _CONVERSATION_SCOPE_TOKEN_RE.fullmatch(req_scope.strip()):
        valid_scope = req_scope.strip()
        try:
            session["mns_analysis_conversation"] = valid_scope
        except Exception:
            pass
        return valid_scope

    try:
        scope = session.get("mns_analysis_conversation")
        if isinstance(scope, str) and _CONVERSATION_SCOPE_TOKEN_RE.fullmatch(scope):
            return scope
    except Exception:
        pass

    scope = secrets.token_urlsafe(24)
    try:
        session["mns_analysis_conversation"] = scope
    except Exception:
        pass
    return scope


def _seconds_until(timestamp: float | None) -> float:
    """Return seconds until a UNIX timestamp, clamped at zero."""
    return round(max(0.0, (timestamp or 0.0) - time.time()), 2)


# ============================================================
# Background Execution Helpers
# ============================================================
MAX_EXECUTOR_QUEUE_SIZE = 16


def _submit_in_app_context(
    executor,
    job_fn,
    app=None,
    *,
    on_cancel: Callable[[], None] | None = None,
):
    """Submit job_fn to executor, ensuring it runs inside the current app context.

    Args:
        executor: The thread pool executor to submit the job to.
        job_fn: The callable to execute within the app context.
        app: Optional Flask application instance. If not provided, falls back
             to ``current_app._get_current_object()``, which is always
             available since this function is called from within route handlers.
        on_cancel: Optional callback invoked when the submitted Future is
             cancelled before running (e.g., executor shutdown with
             ``cancel_futures=True``).
    """
    if app is None:
        _proxy: Any = current_app
        app = cast(Flask, _proxy._get_current_object())

    # Capture request_id from calling thread context (if present)
    req_id = getattr(g, "request_id", None) if has_app_context() else None

    work_queue = getattr(executor, "_work_queue", None)
    if work_queue is not None:
        raw_cap = getattr(executor, "_max_queue_size", None)
        queue_cap = (
            raw_cap
            if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0
            else MAX_EXECUTOR_QUEUE_SIZE
        )
        try:
            if work_queue.qsize() >= queue_cap:
                logger.warning("Executor work queue saturated (qsize=%d)", work_queue.qsize())
                import queue

                raise queue.Full("Executor work queue capacity reached")
        except (AttributeError, NotImplementedError):
            pass

    def _runner():
        with app.app_context():
            if req_id is not None:
                g.request_id = req_id
            try:
                job_fn()
            finally:
                try:
                    from app_state import app_state

                    if hasattr(app_state, "ai") and hasattr(app_state.ai, "chat_history"):
                        app_state.ai.chat_history.close()
                except Exception as close_exc:
                    logger.warning("Failed to close chat DB in background thread: %s", close_exc)

    future = executor.submit(_runner)
    if on_cancel is not None and future is not None and hasattr(future, "add_done_callback"):

        def _handle_cancel(done_future: Any) -> None:
            try:
                is_cancelled = bool(done_future.cancelled())
            except Exception:
                return
            if not is_cancelled:
                return
            try:
                on_cancel()
            except Exception as cancel_exc:
                logger.warning("Failed to run background job cancel handler: %s", cancel_exc)

        future.add_done_callback(_handle_cancel)
    return future


def clamp_upstream_http_status(raw_status: Any, *, default: int = 502) -> int:
    """Return an HTTP 4xx/5xx status code or *default* when out of bounds."""
    if isinstance(raw_status, bool):
        return default
    try:
        status_int = int(raw_status)
    except (TypeError, ValueError, OverflowError):
        return default
    if 400 <= status_int <= 599:
        return status_int
    return default


def apply_upstream_retry_after_header(
    resp: Any,
    status_code: int,
    *,
    details: Mapping[str, Any] | None = None,
    exc: BaseException | None = None,
) -> None:
    """Attach HTTP Retry-After on 429 responses when a valid delay is known."""
    if status_code != 429 or resp is None or not hasattr(resp, "headers"):
        return
    raw_retry: Any = None
    if isinstance(details, Mapping):
        raw_retry = details.get("retry_after")
        if raw_retry is None and isinstance(details.get("provider_error"), Mapping):
            raw_retry = details["provider_error"].get("retry_after")
    retry_sec: float | None = None
    if raw_retry is not None and not isinstance(raw_retry, bool):
        try:
            parsed = float(raw_retry)
            if math.isfinite(parsed) and parsed > 0:
                retry_sec = parsed
        except (TypeError, ValueError, OverflowError):
            retry_sec = None
    if retry_sec is None and exc is not None:
        from utils.http_utils import parse_retry_after

        parsed_exc = parse_retry_after(exc)
        if parsed_exc is not None and math.isfinite(parsed_exc) and parsed_exc > 0:
            retry_sec = parsed_exc
    if retry_sec is not None:
        resp.headers["Retry-After"] = str(max(1, math.ceil(retry_sec)))
