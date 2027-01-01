"""Cross-cutting security helpers (header redaction, no-store policy, safe URLs).

This module is the single owner for security-only utility logic that the
security audit found missing or duplicated:

* :func:`redact_headers` sanitizes request/response header mappings before
  they are written to logs or diagnostics. The shared structured-log
  sanitizer in :mod:`utils.text_utils` redacts ``Authorization``,
  ``*_token`` and ``api_key`` style keys, but not ``Cookie``,
  ``Set-Cookie`` or the provider key headers ``X-LangSearch-Key`` /
  ``X-Tavily-Key`` that the API layer reads from requests. Passing header
  dictionaries through this helper closes that leak path.
* :func:`response_requires_no_store` / :func:`apply_no_store_headers`
  define the API paths whose responses carry user-specific or credential
  state. ``api_system_bp`` already emits ``Cache-Control: no-store`` for
  its own allow-list, but the AI portfolio endpoints
  (``/api/ai-portfolio`` and its sub-routes) returned saved holdings with no
  cache directive at all. Route owners can wire the helper into a blueprint
  ``after_request`` hook without duplicating the path list.
* :func:`is_safe_http_url` is a strict allow-list for untrusted external
  links (news / trend / AI supplied URLs) before they are handed to the
  browser or opened by the user.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from utils.text_utils import sanitize_log_text

REDACTED = "[REDACTED]"

NO_STORE_CACHE_CONTROL = "no-store, no-cache, must-revalidate, max-age=0"

_MAX_HEADER_VALUE_CHARS = 512
_MAX_SAFE_URL_LENGTH = 2048

_SECRET_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "x-langsearch-key",
        "x-tavily-key",
        "x-goog-api-key",
        "x-mns-admin-token",
        "x-mns-shutdown-token",
        "x-csrf-token",
        "x-csrftoken",
        "csrf-token",
        "x-mns-extension-token",
    }
)
_SECRET_HEADER_SUFFIXES: tuple[str, ...] = (
    "-token",
    "-secret",
    "-password",
    "-apikey",
    "-api-key",
)
_SECRET_HEADER_MARKERS: tuple[str, ...] = (
    "authorization",
    "cookie",
    "secret",
    "password",
    "apikey",
    "api-key",
)

# API endpoints whose responses carry credentials, token material, holdings
# or per-request AI output. They must never be stored by browser or proxy
# caches (SECURITY.md: "Portfolio holdings are stripped from unauthenticated
# responses" only applies to the public snapshot endpoints).
_SENSITIVE_NO_STORE_PATHS: frozenset[str] = frozenset(
    {
        "/api/credentials",
        "/api/credentials/verify",
        "/api/csrf-token",
        "/api/health",
        "/api/metrics",
        "/api/cache-stats",
        "/api/system/ai-usage",
        "/api/stocks/stream/ticket",
        "/api/stocks/portfolio/snapshot",
        "/api/ai-portfolio",
        "/api/chat",
        "/api/analyze-v2",
        "/api/news",
        "/api/trending",
        "/api/ai-technical-lines",
        "/api/analyze-chart-image",
    }
)
_SENSITIVE_NO_STORE_PREFIXES: tuple[str, ...] = (
    # generate / rebalance / save / custom / copy-to-my and future sub-routes.
    "/api/ai-portfolio/",
)


def is_secret_header_name(name: Any) -> bool:
    """Return True when a header name carries credentials or session material."""
    normalized = str(name).strip().lower().replace("_", "-")
    if not normalized:
        return False
    if normalized in _SECRET_HEADER_NAMES:
        return True
    if normalized.endswith(_SECRET_HEADER_SUFFIXES):
        return True
    return any(marker in normalized for marker in _SECRET_HEADER_MARKERS)


def _clean_header_value(value: Any) -> str:
    """Render a non-secret header value safe for log output (bounded, no CR/LF)."""
    text = sanitize_log_text(value)
    if len(text) <= _MAX_HEADER_VALUE_CHARS:
        return text
    return text[:_MAX_HEADER_VALUE_CHARS] + "..."


def redact_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    """Return a log-safe copy of *headers* with secret values replaced.

    Header names are preserved so diagnostics stay readable; every value is
    stripped of control characters and length-bounded. Secret values are
    always replaced with :data:`REDACTED` (never partially revealed).
    """
    sanitized: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = sanitize_log_text(raw_name)
        if is_secret_header_name(raw_name):
            sanitized[name] = REDACTED
        else:
            sanitized[name] = _clean_header_value(raw_value)
    return sanitized


def response_requires_no_store(path: str) -> bool:
    """Return True when the response for *path* must not be cached."""
    normalized = (path or "").split("?", 1)[0].split("#", 1)[0]
    if len(normalized) > 1:
        normalized = normalized.rstrip("/")
    if not normalized:
        return False
    if normalized in _SENSITIVE_NO_STORE_PATHS:
        return True
    return normalized.startswith(_SENSITIVE_NO_STORE_PREFIXES)


def apply_no_store_headers(response: Any, path: str) -> Any:
    """Attach no-store cache headers to *response* when *path* is sensitive.

    Returns *response* so callers can use it as a Flask ``after_request``
    return value unchanged. Safe to call for every response: non-sensitive
    paths are left untouched.
    """
    if response_requires_no_store(path):
        headers = response.headers
        headers["Cache-Control"] = NO_STORE_CACHE_CONTROL
        headers["Pragma"] = "no-cache"
    return response


def no_store_after_request(response: Any) -> Any:
    """Flask ``after_request`` callback applying :func:`apply_no_store_headers`.

    The current request path is read lazily so this function can be registered
    as-is on any blueprint (for example ``ai_portfolio_bp``) without each
    route repeating the cache directive.
    """
    from flask import request

    return apply_no_store_headers(response, request.path)


_NO_STORE_HOOK_MARKER = "_mns_no_store_hook_registered"


def register_no_store_hook(target: Any) -> bool:
    """Register :func:`no_store_after_request` on a Flask app or blueprint.

    Idempotent: returns ``True`` only when the hook was added by this call, so
    repeated register calls (or an app factory running twice in tests) do not
    stack duplicate ``after_request`` callbacks. Returns ``False`` without
    touching *target* when it does not expose a callable ``after_request``.
    """
    register = getattr(target, "after_request", None)
    if not callable(register):
        return False
    if getattr(target, _NO_STORE_HOOK_MARKER, False):
        return False
    register(no_store_after_request)
    try:
        setattr(target, _NO_STORE_HOOK_MARKER, True)
    except (AttributeError, TypeError):
        # Some proxy objects forbid attribute assignment; the hook itself is
        # already registered, so report success rather than losing it.
        pass
    return True


def is_safe_http_url(raw: Any, *, max_length: int = _MAX_SAFE_URL_LENGTH) -> bool:
    """Return True only for absolute http(s) URLs safe to hand to a browser.

    Rejects non-string/blank input, control characters and whitespace,
    backslashes (browser parser confusion), non-http(s) schemes such as
    ``javascript:`` / ``data:``, embedded credentials (``user:pass@``),
    protocol-relative URLs and values without a hostname.
    """
    if not isinstance(raw, str):
        return False
    candidate = raw.strip()
    if not candidate or len(candidate) > max_length:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return False
    if "\\" in candidate:
        return False
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if not parsed.netloc or not parsed.hostname:
        return False
    if port is not None and port <= 0:
        return False
    return parsed.username is None and parsed.password is None and "@" not in parsed.netloc
