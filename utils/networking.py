import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
import typing
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

import httpcore
import httpx

from app_state import app_state
from constants import _BASE_ALLOWED_CORS_ORIGINS
from utils.env_helpers import _env_bool as _networking_env_bool
from utils.env_helpers import _is_production_env as _networking_is_prod
from utils.env_helpers import _is_remote_api_enabled as _networking_is_remote_api_enabled

logger = logging.getLogger(__name__)

_cors_origins_cache = None
_cors_origins_cache_ts = 0.0
_CORS_ORIGINS_CACHE_TTL = 30.0
_cors_origins_lock = threading.Lock()


def _normalize_extension_origin(raw):
    if raw is None:
        return None
    value = str(raw).strip().rstrip("/")
    if not value:
        return None

    # Chrome uses chrome-extension://; Edge uses extension://. Both carry
    # a 32-char lowercase hex origin-id. Normalise everything to the
    # chrome-extension:// canonical form so internal checks are uniform.
    # Firefox uses moz-extension:// with an RFC4122 UUID.
    lower_val = value.lower()
    for prefix in ("chrome-extension://", "extension://"):
        if lower_val.startswith(prefix):
            origin_id = lower_val[len(prefix) :]
            if re.fullmatch(r"[a-z0-9]{32}", origin_id):
                return f"chrome-extension://{origin_id}"
            return None

    if lower_val.startswith("moz-extension://"):
        origin_id = lower_val[len("moz-extension://") :]
        if re.fullmatch(
            r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", origin_id
        ) or re.fullmatch(r"[a-z0-9]{32}", origin_id):
            return f"moz-extension://{origin_id}"
        return None

    normalized = value.lower()
    if re.fullmatch(r"[a-z0-9]{32}", normalized):
        return f"chrome-extension://{normalized}"
    if re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", normalized):
        return f"moz-extension://{normalized}"
    return None


def _load_allowed_extension_origins():
    """Load extension origins from env and native host manifest (if available)."""
    now = time.time()
    with app_state._extension_origins_cache_lock:
        if (
            now - app_state._extension_origins_cache_ts
        ) < app_state._EXTENSION_ORIGINS_CACHE_TTL_SEC:
            return set(app_state._extension_origins_cache)

    origins = set()
    manifest_status = {"ok": True, "error": ""}

    extension_origin = _normalize_extension_origin(os.environ.get("MNS_EXTENSION_ORIGIN", ""))
    if extension_origin:
        origins.add(extension_origin)

    env_origins = os.environ.get("MNS_ALLOWED_EXTENSION_ORIGINS", "")
    for raw in env_origins.split(","):
        origin = _normalize_extension_origin(raw)
        if origin:
            origins.add(origin)

    try:
        manifest_path = (
            Path(__file__).resolve().parents[1] / "native_host" / "com.mistral_nex_stocks.host.json"
        )
        if manifest_path.exists():
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest_data = json.load(f) or {}
            # A JSON array/string/number is truthy, so ``or {}`` does not replace
            # it and ``.get`` raises AttributeError. That escaped the handler
            # below and turned every state-changing request into a 500 because
            # this list feeds the trusted-origin check.
            if not isinstance(manifest_data, dict):
                raise ValueError("manifest root must be a JSON object")
            for raw in manifest_data.get("allowed_origins", []) or []:
                origin = _normalize_extension_origin(str(raw or "").strip())
                if origin:
                    origins.add(origin)
    except FileNotFoundError:
        logger.debug("Extension manifest not found, skipping")
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        # RecursionError is a RuntimeError subclass, not a ValueError: a
        # pathologically nested manifest raised it from json.load straight
        # through the trusted-origin gate (500 on every request) instead of
        # degrading like any other malformed manifest.
        # R5: narrowed from bare ``Exception``. A malformed/unreadable manifest
        # must be recorded as a degraded status rather than silently swallowed,
        # because it directly determines the CORS origin allow-list. Unexpected
        # error types now propagate instead of quietly widening/narrowing trust.
        manifest_status["ok"] = False
        manifest_status["error"] = f"manifest_load_error: {exc}"
        logger.warning("Failed to load extension manifest origins: %s", exc)

    with app_state._extension_origins_cache_lock:
        app_state._extension_manifest_status.clear()
        app_state._extension_manifest_status.update(manifest_status)
        app_state._extension_origins_cache.clear()
        app_state._extension_origins_cache.update(origins)
        app_state._extension_origins_cache_ts = now

    return origins


def _normalize_origin(origin: str) -> str:
    """Normalize CORS origin for consistent comparison.

    Handles trailing slashes and normalizes localhost variants
    (localhost, 127.0.0.1, [::1]) to a canonical form.
    """
    if not origin:
        return ""
    # Strip trailing slash
    origin = origin.rstrip("/")
    if origin.lower().startswith("extension://"):
        origin = "chrome-extension://" + origin[len("extension://") :]
    # Normalize localhost variants (including IPv6 bracket notation)
    replacements = [
        ("://127.0.0.1", "://localhost"),
        (":[::1]", ":localhost"),
        ("://[::1]", "://localhost"),
    ]
    for old, new in replacements:
        origin = origin.replace(old, new)
    return origin.lower()


def get_allowed_cors_origins():
    """Retrieve the set of allowed CORS origins from constants and dynamic sources."""
    global _cors_origins_cache, _cors_origins_cache_ts
    with _cors_origins_lock:
        now = time.time()
        if (
            _cors_origins_cache is not None
            and (now - _cors_origins_cache_ts) < _CORS_ORIGINS_CACHE_TTL
        ):
            return _cors_origins_cache
        origins = frozenset(
            {_normalize_origin(origin) for origin in _BASE_ALLOWED_CORS_ORIGINS}
            | _load_allowed_extension_origins()
        )
        _cors_origins_cache = origins
        _cors_origins_cache_ts = now
        return origins


def require_trusted_state_changing_request(req, require_origin=True):
    """Validate local state-changing API requests with a consistent origin policy."""
    if not _is_local_request(req):
        return False, "forbidden"
    if require_origin and not _is_allowed_shutdown_origin(req):
        return False, "untrusted origin"
    return True, ""


# Query-param names that carry secret bearer tokens. These must NEVER be
# logged verbatim; they are masked before any request path/URL is written to logs.
# Entries MUST be lowercase: lookups normalise the incoming key with .lower() so
# an attacker-supplied ``?ADMIN_TOKEN=`` cannot slip past the mask.
# ``sse_ticket`` is the name actually used by the SSE stream endpoint
# (``/api/stocks/stream?sse_ticket=...``); ``ticket`` is the accepted alias.
_SENSITIVE_QUERY_PARAMS = (
    "admin_token",
    "api_key",
    "key",
    "last_event_id",
    "password",
    "secret",
    "shutdown_token",
    "sse_ticket",
    "ticket",
    "token",
)


_SENSITIVE_QUERY_SPAN_RE = re.compile(r"\?([^\s'\"]+)")
_QUERY_TOKEN_SEPARATOR_RE = re.compile(r"([&?])")


def _mask_query_segment(query: str) -> str:
    pairs: list[str] = []
    # "&" and an embedded "?" both start a new parameter candidate: a logged
    # URL such as "/api/x?next=/q?token=abc" carries a full nested URL as a
    # value, and splitting only on "&" left the inner token=abc unmasked.
    for token in _QUERY_TOKEN_SEPARATOR_RE.split(query):
        if token == "":
            continue
        if token in ("&", "?"):
            pairs.append(token)
            continue
        key, sep, _value = token.partition("=")
        # Flask decodes query parameter names before the route reads them, so
        # do the same once here before comparing against sensitive names.
        if unquote_plus(key).lower() in _SENSITIVE_QUERY_PARAMS:
            pairs.append(f"{key}=[REDACTED]")
        else:
            pairs.append(token if sep else key)
    return "".join(pairs)


def mask_sensitive_url(url: str) -> str:
    """Return *url* with any secret-bearing query params replaced by a mask.

    Used so request URLs logged via Flask's request.path / request.full_path do
    not leak the admin or shutdown token into log files, browser history
    proxies, or crash reports. Non-sensitive query params are preserved.

    Param-name matching is case-insensitive: this filter also runs over the
    werkzeug access log, which carries arbitrary attacker-supplied URLs, so a
    differently-cased spelling must not bypass the mask.
    """
    if not url or "?" not in url:
        return url
    return _SENSITIVE_QUERY_SPAN_RE.sub(
        lambda m: f"?{_mask_query_segment(m.group(1))}",
        url,
    )


def get_configured_admin_token() -> str:
    """Return the configured ``MNS_ADMIN_TOKEN`` (stripped), or ``""`` when unset."""
    return os.environ.get("MNS_ADMIN_TOKEN", "").strip()


def check_admin_token(presented: str | None) -> bool:
    """Constant-time check of a presented admin-token value.

    Single primitive for every ``MNS_ADMIN_TOKEN`` comparison (request gates,
    the cross-site carve-out, rate-limit fingerprinting). Returns False when
    no token is configured or nothing usable was presented; never raises on
    non-matching input.
    """
    configured = get_configured_admin_token()
    if not presented or not configured or not isinstance(presented, str):
        return False
    try:
        return secrets.compare_digest(presented.encode("utf-8"), configured.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def require_trusted_or_admin(req, require_origin=True):
    """Gate for state-changing / costly endpoints in ALL deployment modes.

    Local-first (default): behaves exactly like
    ``require_trusted_state_changing_request`` (loopback + allowed origin).

    Remote / reverse-proxy mode (``MNS_ALLOW_REMOTE_API=1`` with
    ``MNS_PROXY_FIX=1``): ``_is_local_request`` returns True regardless of the
    caller's address, so the loopback/origin checks alone are no longer
    sufficient. When an ``MNS_ADMIN_TOKEN`` is configured (even in local mode),
    this function additionally requires a matching ``X-MNS-Admin-Token`` header
    (constant-time compare) — matching the policy already enforced on
    ``/api/credentials``. The first-party browser UI does not send this header,
    so leave the token unset for personal localhost use. Callers that reach this
    with no admin token set are still gated by the loopback/origin policy.

    R7: the helper no longer accepts a query-string admin token. The SSE
    stream endpoint uses its own ``require_sse_auth`` helper for
    ticket / header authentication, which keeps the policy for URL-borne
    secrets in one place.

    Args:
        req: The Flask request object.
        require_origin: Whether to require a trusted ``Origin`` (loopback mode).

    Returns:
        (ok: bool, reason: str)
    """
    allow_remote = _networking_env_bool("MNS_ALLOW_REMOTE_API")
    admin_token = os.environ.get("MNS_ADMIN_TOKEN", "").strip()

    if allow_remote and len(admin_token) < 32:
        # Fail closed in remote mode even if startup validation was skipped.
        return False, "admin token must contain at least 32 characters"

    # In remote/proxy mode (requiring both MNS_ALLOW_REMOTE_API and MNS_PROXY_FIX),
    # the reverse proxy is responsible for admitting the connection and the
    # mandatory admin token is the application-level credential.
    if _networking_is_remote_api_enabled():
        if not _is_local_request(req):
            return False, "forbidden"
    else:
        ok, reason = require_trusted_state_changing_request(req, require_origin=require_origin)
        if not ok:
            return ok, reason

    if not admin_token:
        return True, ""

    provided = req.headers.get("X-MNS-Admin-Token", "").strip()
    if not check_admin_token(provided):
        return False, "invalid admin token"
    return True, ""


# ---------------------------------------------------------------------------
# Short-lived SSE connection tickets
# ---------------------------------------------------------------------------
# ``EventSource`` cannot attach request headers, so the SSE stream endpoint
# accepts a short-lived, single-use ticket that is bound to the issuing
# session. The ticket is generated by a CSRF-protected POST and consumed on
# the GET stream request, so a long-lived admin token never travels in the
# URL (see SECURITY.md "SSE token-in-URL risk").
SSE_TICKET_TTL_SEC = 120.0
_SSE_TICKETS: dict[str, tuple[str, float]] = {}
_SSE_TICKETS_LOCK = threading.Lock()


class SseTicketSessionUnavailable(RuntimeError):
    """Raised when an SSE ticket is requested without a usable browser session.

    Tickets exist purely so that ``EventSource`` (which cannot set headers) can
    authenticate. Any client able to reach this code path without a session
    cookie is by definition not an ``EventSource``, and can authenticate with
    the ``X-MNS-Admin-Token`` header instead, so failing closed here costs no
    legitimate functionality.
    """


def _session_id_for_sse(req, *, create_if_missing: bool = True) -> tuple[str, bool]:
    """Return ``(identity, session_backed)`` used to bind an SSE ticket.

    The id is persisted in the Flask session (``_sse_sid``) on first use so
    that the browser cookie reliably carries it: ``session.sid`` does not
    exist in the default secure-cookie session. A session-bound ticket issued
    by one browser is therefore useless from another browser (different
    cookie), which is the R4 guarantee.

    R1: the peer address is NOT an acceptable substitute. ``REMOTE_ADDR`` is
    identical for every client on the same host, so on a shared workstation
    (RDP/terminal server, multi-user container) an address-bound ticket could
    be redeemed by a different local user within the TTL. The fallback
    identity is therefore returned with ``session_backed=False`` and is
    rejected by both ``create_sse_ticket`` and ``consume_sse_ticket``; it is
    kept only so callers can log/diagnose the failure. The value is never
    exposed to clients.
    """
    try:
        from flask import session

        sid = session.get("_sse_sid") or session.get("_id")
        if not sid:
            if not create_if_missing:
                return "", False
            sid = secrets.token_hex(16)
            session["_sse_sid"] = sid
        return f"sid:{sid}", True
    except RuntimeError as exc:
        # Raised by Flask outside a request context, or when no secret key is
        # configured. Narrow on purpose (R5): any other error on this
        # authorization path must surface rather than silently downgrade the
        # ticket binding to a shared-host identity.
        logger.debug("No Flask session available for SSE ticket binding: %s", exc)
    fallback = str(
        req.environ.get("RAW_REMOTE_ADDR")
        or req.environ.get("REMOTE_ADDR")
        or getattr(req, "remote_addr", "")
        or "unknown"
    )
    return f"addr:{fallback}", False


def create_sse_ticket(req, ttl_sec: float | None = None) -> str:
    """Create and store a session-bound, single-use SSE ticket.

    Raises:
        SseTicketSessionUnavailable: if no Flask session backs the request, so
            a ticket that could be redeemed by any client sharing the peer
            address is never issued (R1).
    """
    if ttl_sec is None:
        ttl_sec = SSE_TICKET_TTL_SEC
    identity, session_backed = _session_id_for_sse(req, create_if_missing=True)
    if not session_backed:
        raise SseTicketSessionUnavailable(
            "SSE tickets require a browser session cookie. Non-browser clients "
            "must authenticate with the X-MNS-Admin-Token header instead."
        )
    ticket = secrets.token_urlsafe(24)
    now = time.time()
    expires_at = now + ttl_sec
    with _SSE_TICKETS_LOCK:
        # Periodic cleanup of expired tickets to prevent memory leaks (M-7)
        expired_keys = [k for k, (_, exp) in _SSE_TICKETS.items() if now > exp]
        for k in expired_keys:
            _SSE_TICKETS.pop(k, None)
        if len(_SSE_TICKETS) >= 500:
            oldest_key = min(_SSE_TICKETS.keys(), key=lambda k: _SSE_TICKETS[k][1])
            _SSE_TICKETS.pop(oldest_key, None)
        _SSE_TICKETS[ticket] = (identity, expires_at)
    return ticket


def _remember_consumed_sse_ticket(
    req: typing.Any, ticket: str, bound_session: str, expires_at: float
) -> None:
    """Remember a ticket redeemed during the current request in case pre-stream checks fail."""
    entry = (ticket, bound_session, expires_at)
    try:
        from flask import g, has_request_context

        if has_request_context():
            g._consumed_sse_ticket = entry
            return
    except RuntimeError:
        pass
    environ = getattr(req, "environ", None)
    if isinstance(environ, dict):
        environ["mns.consumed_sse_ticket"] = entry


def _pop_consumed_sse_ticket(req: typing.Any = None) -> tuple[str, str, float] | None:
    """Pop the consumed SSE ticket marker from the current request if present."""
    entry: tuple[str, str, float] | None = None
    try:
        from flask import g, has_request_context

        if has_request_context():
            raw_entry = getattr(g, "_consumed_sse_ticket", None)
            if raw_entry is not None:
                delattr(g, "_consumed_sse_ticket")
                entry = raw_entry
    except RuntimeError:
        entry = None
    if entry is None and req is not None:
        environ = getattr(req, "environ", None)
        if isinstance(environ, dict):
            entry = environ.pop("mns.consumed_sse_ticket", None)
    return entry


def clear_consumed_sse_ticket(req: typing.Any = None) -> None:
    """Discard any remembered consumed ticket once a stream begins."""
    _pop_consumed_sse_ticket(req)


def restore_sse_ticket(req: typing.Any = None) -> bool:
    """Restore a just-consumed SSE ticket when an SSE request fails before streaming."""
    entry = _pop_consumed_sse_ticket(req)
    if entry is None:
        return False
    ticket, bound_session, expires_at = entry
    if time.time() > expires_at:
        return False
    with _SSE_TICKETS_LOCK:
        if len(_SSE_TICKETS) >= 500:
            oldest_key = min(_SSE_TICKETS.keys(), key=lambda k: _SSE_TICKETS[k][1])
            _SSE_TICKETS.pop(oldest_key, None)
        _SSE_TICKETS.setdefault(ticket, (bound_session, expires_at))
    return True


def consume_sse_ticket(req, ticket: str) -> bool:
    """Consume a session-bound SSE ticket if it is valid, unexpired, and unused.

    The ticket is removed only when the presenting session matches its bound
    session, so a bystander that knows the ticket value cannot burn (deny) a
    legitimate session's ticket by presenting it from a different cookie jar.

    R1: a request without a Flask session can never redeem a ticket. Tickets
    are only ever issued against a session-backed identity, so an
    address-based identity must not be allowed to match one.
    """
    if not ticket:
        return False
    with _SSE_TICKETS_LOCK:
        entry = _SSE_TICKETS.get(ticket)
    if entry is None:
        return False
    bound_session, expires_at = entry
    if time.time() > expires_at:
        with _SSE_TICKETS_LOCK:
            if _SSE_TICKETS.get(ticket) == entry:
                _SSE_TICKETS.pop(ticket, None)
        return False
    identity, session_backed = _session_id_for_sse(req, create_if_missing=False)
    if not session_backed:
        return False
    if not secrets.compare_digest(bound_session, identity):
        return False
    with _SSE_TICKETS_LOCK:
        current = _SSE_TICKETS.pop(ticket, None)
    if current != entry:
        # Lost a concurrent redemption (or the entry changed) - single use.
        return False
    _remember_consumed_sse_ticket(req, ticket, bound_session, expires_at)
    return True


def require_sse_auth(req, require_origin: bool = False):
    """Authenticate the SSE stream endpoint.

    Accepts either:
      * a matching ``X-MNS-Admin-Token`` header (constant-time compare), or
      * a session-bound short-lived ticket in the query string
        (``sse_ticket`` / ``ticket``), consumed on success.

    When ``MNS_ADMIN_TOKEN`` is unset (the normal personal/local setup) the
    trusted/local gate alone is sufficient. Remote/proxy mode without a
    configured admin token fails closed.

    Returns:
        (ok: bool, reason: str)
    """
    allow_remote = _networking_env_bool("MNS_ALLOW_REMOTE_API")
    admin_token = os.environ.get("MNS_ADMIN_TOKEN", "").strip()

    if allow_remote and len(admin_token) < 32:
        return False, "admin token must contain at least 32 characters"

    # Match the regular protected-API policy: a remote deployment (both
    # MNS_ALLOW_REMOTE_API and MNS_PROXY_FIX) is admitted by its trusted proxy
    # and must authenticate with the configured admin token, while local
    # deployments retain the loopback/Origin gate.
    if _networking_is_remote_api_enabled():
        if not _is_local_request(req):
            return False, "forbidden"
    else:
        ok, reason = require_trusted_state_changing_request(req, require_origin=require_origin)
        if not ok:
            return ok, reason

    # No admin token configured → the trusted/local gate alone is the whole
    # policy (same as require_trusted_or_admin). Any stray header is ignored.
    if not admin_token:
        return True, ""

    provided_header = (req.headers.get("X-MNS-Admin-Token") or "").strip()
    if provided_header:
        if not check_admin_token(provided_header):
            return False, "invalid admin token"
        return True, ""

    provided_ticket = (req.args.get("sse_ticket") or req.args.get("ticket") or "").strip()
    if not provided_ticket:
        provided_ticket = (req.cookies.get("sse_ticket") or "").strip()
    if provided_ticket and consume_sse_ticket(req, provided_ticket):
        return True, ""

    return False, "invalid SSE ticket or admin token"


def is_allowed_trusted_origin(req) -> bool:
    """State-changing API 要求の送信元オリジンが許可されているか判定。

    Origin ヘッダのみを信頼する。Referer は Origin より改ざん・欠落が起きやすく、
    オリジン検証の厳格性を弱めるためフォールバックとして使わない。
    """
    # Support backward compatibility for callers / tests monkey-patching _is_allowed_shutdown_origin
    if "_is_allowed_shutdown_origin" in globals() and _is_allowed_shutdown_origin is not is_allowed_trusted_origin:
        return bool(_is_allowed_shutdown_origin(req))

    # get_allowed_cors_origins() already returns _normalize_origin-normalized
    # origins; no need to re-normalize.
    allowed_origins = get_allowed_cors_origins()

    origin = _normalize_origin(req.headers.get("Origin") or "")
    return bool(origin) and origin in allowed_origins


# Backward-compatible alias for shutdown and state-changing checks
_is_allowed_shutdown_origin = is_allowed_trusted_origin


def _is_valid_port(port_text: str) -> bool:
    """Validate an ASCII TCP port number in 1..65535 without risking huge-int ValueError."""
    if not port_text or len(port_text) > 5 or not port_text.isascii() or not port_text.isdigit():
        return False
    port_num = int(port_text)
    return 1 <= port_num <= 65535


def _is_loopback_address(addr: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
    """Return True for loopback addresses, including IPv4-mapped IPv6 ones.

    ``IPv6Address.is_loopback`` only reports True for ``::1`` on Python < 3.13,
    so an IPv4-mapped address such as ``::ffff:127.0.0.1`` must be unwrapped
    explicitly to keep the behaviour identical across supported versions.
    """
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped
        if mapped is not None:
            return bool(mapped.is_loopback)
    return bool(addr.is_loopback)


def _is_loopback_ip(ip_str: str) -> bool:
    if not ip_str or not isinstance(ip_str, str):
        return False
    ip_str = ip_str.strip().lower()

    # Handle IPv6 with port, e.g., [::1]:5000
    if ip_str.startswith("[") and "]" in ip_str:
        bracket_end = ip_str.index("]")
        inner = ip_str[1:bracket_end]
        rest = ip_str[bracket_end + 1 :]
        if rest and (not rest.startswith(":") or not _is_valid_port(rest[1:])):
            return False
        try:
            addr = ipaddress.ip_address(inner)
            return _is_loopback_address(addr)
        except ValueError:
            return False

    # R3: strip a trailing ":port" suffix using a single split, validating port
    # syntax identically to the bracketed IPv6 path. IPv4-mapped IPv6 (e.g.
    # ``::ffff:127.0.0.1``) is left intact and unwrapped by
    # ``_is_loopback_address`` below, which keeps it loopback on every
    # supported Python version.
    if ip_str.count(":") == 1:
        host_part, port_part = ip_str.split(":", 1)
        if not _is_valid_port(port_part):
            return False
        ip_str = host_part

    # ``localhost`` is checked AFTER the port is stripped so any backend port
    # works (MNS_BACKEND_PORT is configurable), not just a hardcoded few.
    # The comparison stays an exact match so lookalike names such as
    # ``localhost.attacker.com`` or ``evil-localhost`` are still rejected.
    if ip_str == "localhost":
        return True

    try:
        addr = ipaddress.ip_address(ip_str)
        return _is_loopback_address(addr)
    except ValueError:
        return False


# Link-local ranges are never a legitimate OpenAI-compatible endpoint and are
# the standard cloud metadata pivot (AWS/GCP/Azure IMDS, IPv6 IMDS).
_BLOCKED_OUTBOUND_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)


_WELL_KNOWN_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_LOCAL_NAT64_NET = ipaddress.ip_network("64:ff9b:1::/48")
_SIIT_TRANSLATED_NET = ipaddress.ip_network("::ffff:0:0:0/96")
_IPV4_COMPAT_NET = ipaddress.ip_network("::/96")


def _extract_embedded_ipv4s(addr: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """Extract embedded IPv4 addresses across IPv6 transition/NAT64 encodings."""
    embedded: list[ipaddress.IPv4Address] = []
    for candidate in (addr.ipv4_mapped, addr.sixtofour):
        if candidate is not None:
            embedded.append(candidate)
    teredo = addr.teredo
    if teredo is not None:
        embedded.extend(teredo)
    if addr in _LOCAL_NAT64_NET:
        packed = addr.packed
        # RFC 6052 / RFC 8215 prefix lengths /48, /56, /64, and /96
        embedded.append(ipaddress.IPv4Address(packed[6:8] + packed[9:11]))
        embedded.append(ipaddress.IPv4Address(packed[7:8] + packed[9:12]))
        embedded.append(ipaddress.IPv4Address(packed[9:13]))
        embedded.append(ipaddress.IPv4Address(packed[12:16]))
    elif (
        addr in _WELL_KNOWN_NAT64_NET
        or addr in _SIIT_TRANSLATED_NET
        or (addr in _IPV4_COMPAT_NET and addr not in (ipaddress.IPv6Address("::"), ipaddress.IPv6Address("::1")))
    ):
        embedded.append(ipaddress.IPv4Address(addr.packed[12:16]))
    return embedded


def _is_blocked_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address (or any embedded IPv4 target) falls in a blocked range."""
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [addr]
    if isinstance(addr, ipaddress.IPv6Address):
        addresses.extend(_extract_embedded_ipv4s(addr))
    for item in addresses:
        for network in _BLOCKED_OUTBOUND_NETWORKS:
            if item.version == network.version and item in network:
                return True
    return False


_SocketOption: typing.TypeAlias = (
    tuple[int, int, int]
    | tuple[int, int, bytes | bytearray]
    | tuple[int, int, None, int]
)


def _is_non_global_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [addr]
    if isinstance(addr, ipaddress.IPv6Address):
        addresses.extend(_extract_embedded_ipv4s(addr))
    for item in addresses:
        if not item.is_global or item.is_multicast:
            return True
    return False


def _resolve_safe_outbound_ips(
    host: str, port: int | None = None, *, strict_public_only: bool = False
) -> list[str]:
    """Resolve *host* and return validated non-blocked IPs, failing closed."""
    if not host:
        raise ValueError("Outbound host is empty")
    cleaned_host = str(host).strip()
    if cleaned_host.startswith("[") and cleaned_host.endswith("]"):
        cleaned_host = cleaned_host[1:-1].strip()
    cleaned_host = cleaned_host.split("%", 1)[0].strip()
    if not cleaned_host:
        raise ValueError("Outbound host is empty")

    try:
        literal_addr = ipaddress.ip_address(cleaned_host)
    except ValueError:
        literal_addr = None

    if literal_addr is not None:
        if _is_blocked_ip(literal_addr) or (strict_public_only and _is_non_global_ip(literal_addr)):
            raise ValueError(f"Blocked outbound IP address: {literal_addr}")
        return [str(literal_addr)]

    try:
        infos = (
            socket.getaddrinfo(cleaned_host, port, type=socket.SOCK_STREAM)
            if port is not None
            else socket.getaddrinfo(cleaned_host, None)
        )
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Failed resolving outbound host: {cleaned_host}") from exc

    if not infos:
        raise ValueError(f"No DNS records resolved for outbound host: {cleaned_host}")

    validated: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0].strip()
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(f"Invalid resolved IP for outbound host {cleaned_host}: {raw_ip!r}") from exc
        if _is_blocked_ip(addr) or (strict_public_only and _is_non_global_ip(addr)):
            raise ValueError(f"Blocked outbound IP address resolved for {cleaned_host}: {addr}")
        ip_text = str(addr)
        if ip_text not in seen:
            seen.add(ip_text)
            validated.append(ip_text)

    if not validated:
        raise ValueError(f"No valid IP addresses resolved for outbound host: {cleaned_host}")
    return validated


class PinnedOutboundSyncBackend(httpcore.SyncBackend):
    """httpcore sync backend that validates and pins resolved IPs at connect time."""

    def __init__(self, *, strict_public_only: bool = False) -> None:
        super().__init__()
        self._strict_public_only = strict_public_only

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[_SocketOption] | None = None,
    ) -> httpcore.NetworkStream:
        try:
            validated_ips = _resolve_safe_outbound_ips(
                host, port, strict_public_only=self._strict_public_only
            )
        except ValueError as exc:
            raise httpcore.ConnectError(str(exc)) from exc

        deadline = time.monotonic() + timeout if timeout is not None and timeout > 0 else None
        last_exc: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        options_list = list(socket_options) if socket_options is not None else None

        for idx, target_ip in enumerate(validated_ips):
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 and idx > 0:
                    break
                attempt_timeout = max(0.05, remaining) if remaining > 0 else timeout
            try:
                return super().connect_tcp(
                    host=target_ip,
                    port=port,
                    timeout=attempt_timeout,
                    local_address=local_address,
                    socket_options=options_list,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc

        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectError(f"Failed connecting to validated outbound IPs for {host}")


class PinnedOutboundHTTPTransport(httpx.HTTPTransport):
    """HTTPTransport using PinnedOutboundSyncBackend with env proxies disabled."""

    def __init__(
        self,
        *,
        verify: ssl.SSLContext | str | bool = True,
        limits: httpx.Limits | None = None,
        retries: int = 0,
        strict_public_only: bool = False,
    ) -> None:
        resolved_limits = limits if limits is not None else httpx.Limits()
        super().__init__(
            verify=verify,
            trust_env=False,
            limits=resolved_limits,
            retries=retries,
        )
        ssl_context = (
            verify
            if isinstance(verify, ssl.SSLContext)
            else httpx.create_ssl_context(verify=verify, trust_env=False)
        )
        old_pool = self._pool
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=resolved_limits.max_connections,
            max_keepalive_connections=resolved_limits.max_keepalive_connections,
            keepalive_expiry=resolved_limits.keepalive_expiry,
            http1=True,
            http2=False,
            retries=retries,
            network_backend=PinnedOutboundSyncBackend(strict_public_only=strict_public_only),
        )
        if isinstance(old_pool, httpcore.ConnectionPool):
            old_pool.close()


def create_pinned_outbound_httpx_transport(
    *,
    verify: ssl.SSLContext | str | bool = True,
    limits: httpx.Limits | None = None,
    retries: int = 0,
    strict_public_only: bool = False,
) -> PinnedOutboundHTTPTransport:
    """Create an httpx transport that enforces connect-time SSRF IP pinning."""
    return PinnedOutboundHTTPTransport(
        verify=verify,
        limits=limits,
        retries=retries,
        strict_public_only=strict_public_only,
    )


def is_blocked_outbound_host(host: str) -> bool:
    """Return True when *host* cannot be resolved safely or targets blocked IPs.

    Loopback and RFC1918 targets stay allowed on purpose: the app documents
    support for local and LAN OpenAI-compatible servers
    (``is_local_openai_base_url``), so a blanket private-range ban would break
    a supported deployment. Link-local addresses are never a model endpoint and
    are the standard SSRF pivot to cloud metadata, so they are rejected.

    DNS resolution failures fail closed (return True) so transient or
    manipulated lookup errors never bypass SSRF protection.
    """
    try:
        _resolve_safe_outbound_ips(host)
    except ValueError:
        return True
    return False


def inspect_outbound_base_url(raw: str) -> tuple[bool, str, str]:
    """Inspect a caller-supplied OpenAI-compatible base URL.

    Returns ``(ok, error_code, reason)``. Enforces scheme, control-char/whitespace
    hygiene, port syntax, absence of embedded userinfo (``user:pass@host``), and
    resolved-IP SSRF checks using one canonical validator.
    """
    target = (raw or "").strip()
    if not target:
        return False, "empty", "Base URLが未設定です"
    if not target.lower().startswith(("http://", "https://")):
        return False, "url_bad_scheme", "Base URLが不正です (http/https のみ対応)"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return False, "url_invalid", "Base URLに不正な文字が含まれています"
    try:
        parsed = urlsplit(target)
        port = parsed.port
    except ValueError:
        return False, "url_invalid", "Base URLが不正です (http/https のみ対応)"
    if port is not None and port <= 0:
        return False, "url_invalid", "Base URLが不正です (http/https のみ対応)"
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False, "url_userinfo_forbidden", "Base URLに認証情報を含めることはできません"
    if parsed.query or parsed.fragment:
        return False, "url_invalid", "Base URLにクエリ文字列やフラグメントは含められません"
    if not parsed.hostname:
        return False, "url_invalid", "Base URLが不正です (http/https のみ対応)"
    if is_blocked_outbound_host(parsed.hostname):
        return False, "url_blocked_target", "Base URLの接続先は許可されていません"
    return True, "", ""


def validate_outbound_base_url(raw: str) -> tuple[bool, str]:
    """Validate a caller-supplied OpenAI-compatible base URL.

    Returns ``(True, "")`` when acceptable, else ``(False, reason)``. The
    reason is a fixed string so a caller cannot use the endpoint as a read
    oracle for internal services.
    """
    ok, _code, reason = inspect_outbound_base_url(raw)
    return ok, reason


def normalize_chart_image_url(image_data: str) -> tuple[str | None, str | None]:
    """Normalize chart image input to a validated URL or data URI.

    Accepts base64 payloads, ``data:image/...`` URIs (case-insensitive scheme),
    or ``http(s)://`` URLs without embedded credentials, control characters,
    or literal blocked/metadata IP hosts. Returns ``(image_url, error_message)``.
    """
    if not image_data or not isinstance(image_data, str) or not image_data.strip():
        return None, "画像データが不正です。"

    clean_img = image_data.strip()
    lower_img = clean_img.lower()
    if lower_img.startswith("data:"):
        if not lower_img.startswith("data:image/"):
            return None, "サポートされていないデータURI形式です。"
        if "," not in clean_img:
            return None, "画像データが不正です。"
        header, b64part = clean_img.split(",", 1)
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in header):
            return None, "画像データに不正な制御文字が含まれています。"
        if not re.fullmatch(
            r"data:image/(?:png|jpe?g|gif|webp);base64", header, re.IGNORECASE
        ):
            return None, "サポートされていない画像形式です。"
        if any((ord(ch) < 32 and ch not in ("\r", "\n", "\t")) or ord(ch) == 127 for ch in b64part):
            return None, "画像データに不正な制御文字が含まれています。"
        clean_b64 = "".join(b64part.split())
        if not clean_b64:
            return None, "画像データが不正です。"
        header_rest = header[len("data:image/") :]
        return f"data:image/{header_rest},{clean_b64}", None

    if lower_img.startswith(("http://", "https://")):
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_img):
            return None, "画像URLに不正な文字が含まれています。"
        try:
            parsed = urlsplit(clean_img)
            port = parsed.port
        except ValueError:
            return None, "画像URLが不正です。"
        if port is not None and port <= 0:
            return None, "画像URLが不正です。"
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            return None, "画像URLに認証情報を含めることはできません。"
        if not parsed.hostname:
            return None, "画像URLが不正です。"
        if is_blocked_outbound_host(parsed.hostname):
            return None, "セキュリティポリシーにより、この画像URLは使用できません。"
        if lower_img.startswith("http://") and not clean_img.startswith("http://"):
            return "http://" + clean_img[len("http://") :], None
        if lower_img.startswith("https://") and not clean_img.startswith("https://"):
            return "https://" + clean_img[len("https://") :], None
        return clean_img, None

    if ":" in clean_img.split("/", 1)[0]:
        return None, "サポートされていない画像URLスキームです。"

    clean_b64 = "".join(clean_img.split())
    return f"data:image/png;base64,{clean_b64}", None


def _parse_host_header(host: str) -> str | None:
    """Strictly parse an HTTP Host header into a lowercase hostname, or None if invalid."""
    if not host or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host):
        return None
    try:
        parsed = urlsplit(f"http://{host}")
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port <= 0:
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    hostname = parsed.hostname
    return hostname.lower() if hostname else None


def _is_local_request(req):
    """Check if the request originates from localhost with 2026 security standards.

    Authorization model (personal/local-first):
      * By default the API is reachable ONLY from loopback addresses, with no
        trusted proxy headers. This is safe against Host/X-Forwarded-For
        spoofing because a spoofed header is simply ignored on a direct listener.
      * `MNS_ALLOW_REMOTE_API=1` is a DENY-BY-DEFAULT escape hatch for running
        behind a trusted reverse proxy. It is only honored when `MNS_PROXY_FIX=1`
        is also set, so a bare `MNS_ALLOW_REMOTE_API=1` on a directly-listening
        server cannot accidentally expose the API to the network. Even when
        enabled, callers (require_trusted_state_changing_request / the
        api_analysis/shutdown gates) still enforce origin allow-lists and the
        loopback REMOTE_ADDR, so this only relaxes the address-family check.
    """
    is_prod = _networking_is_prod()
    proxied = _networking_env_bool("MNS_PROXY_FIX")
    allow_remote = _networking_env_bool("MNS_ALLOW_REMOTE_API") and proxied
    if allow_remote:
        # Reverse-proxy mode: the address check is delegated to the proxy, which
        # must set X-Forwarded-For correctly. We still refuse to trust a spoofed
        # loopback Host in production.
        _host = (req.headers.get("Host") or "").strip()
        if not _host:
            return not is_prod
        _parsed_host = _parse_host_header(_host)
        if _parsed_host is None:
            return False
        return not (
            is_prod
            and (
                _parsed_host in ("localhost", "127.0.0.1", "::1")
                or _is_loopback_ip(_parsed_host)
            )
        )

    environ = getattr(req, "environ", None) or {}
    # The raw socket peer address captured before any proxy rewriting. This is
    # the ONLY authoritative source for the direct-listener check: REMOTE_ADDR
    # alone may have been rewritten by ProxyFix (which trusts X-Forwarded-For)
    # even when MNS_ALLOW_REMOTE_API is off, so a misconfigured proxy must not
    # be able to turn an external peer into a "local" request.
    raw_remote = (
        environ.get("RAW_REMOTE_ADDR")
        or environ.get("REMOTE_ADDR")
        or getattr(req, "remote_addr", "")
        or ""
    )
    raw_remote = str(raw_remote).strip()
    if not _is_loopback_ip(raw_remote):
        return False

    # X-Forwarded-For is attacker-controllable on a direct listener and must
    # never be trusted outside the explicit remote/proxy mode handled above.
    # Reject any request that presents it, even if all entries claim loopback.
    forwarded = req.headers.get("X-Forwarded-For", "")
    if forwarded and not allow_remote:
        logger.warning(
            "Rejected request presenting X-Forwarded-For header on direct listener: remote=%s",
            raw_remote,
        )
        return False

    host = (req.headers.get("Host") or "").strip()
    if not host:
        return not proxied

    parsed_host = _parse_host_header(host)
    if parsed_host is None:
        return False

    # In production, do not trust loopback Host headers (e.g. 'localhost')
    # WHEN running behind a proxy, as external attackers can spoof the Host
    # header through reverse proxies to bypass local-request gates.
    # When running directly (no proxy), loopback REMOTE_ADDR is sufficient and
    # Host: localhost is normal browser behavior.
    if (
        is_prod
        and proxied
        and (parsed_host in ("localhost", "127.0.0.1", "::1") or _is_loopback_ip(parsed_host))
    ):
        return False

    return parsed_host in ("localhost", "127.0.0.1", "::1") or _is_loopback_ip(parsed_host)
