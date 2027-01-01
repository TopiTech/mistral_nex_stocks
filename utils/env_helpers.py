"""
Environment variable access helpers.
Provides safe retrieval of integers and floats from environment variables
with defaults and bounds.
"""

import logging
import math
import os
import re

logger = logging.getLogger(__name__)

# Strict ASCII spellings accepted for numeric environment variables. Python's
# int()/float() also accept underscore separators ("1_0" -> 10), non-ASCII
# digits ("５" -> 5) and, for floats, words like "infinity"; those spellings
# are almost always operator typos and would be silently reinterpreted
# (then clamped), so they fall back to the default with a warning instead.
_ASCII_INT_RE = re.compile(r"[+-]?[0-9]+")
_ASCII_FLOAT_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _env_bool(name: str, default: bool = False) -> bool:
    """Read a conventional boolean environment variable consistently."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    logger.warning("Invalid boolean env %s=%r; using default %s", name, raw, default)
    return default


def _env_int(
    name: str,
    default: int,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Read an integer environment variable with bounds and safe fallback.

    Unset and blank (whitespace-only) values yield *default* silently; a value
    that is not a strict ASCII integer yields *default* with a warning.
    """
    raw = os.environ.get(name, "")
    stripped = raw.strip()
    if not stripped:
        return default
    if not _ASCII_INT_RE.fullmatch(stripped):
        logger.warning("Invalid integer env %s=%r; using default %s", name, raw, default)
        return default
    value = int(stripped)
    if min_value is not None:
        value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


def _env_float(
    name: str,
    default: float,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    """Read a float environment variable with bounds and safe fallback.

    Unset and blank (whitespace-only) values yield *default* silently; a value
    that is not a strict ASCII decimal literal (or that overflows to a
    non-finite float) yields *default* with a warning.
    """
    raw = os.environ.get(name, "")
    stripped = raw.strip()
    if not stripped:
        return default
    if not _ASCII_FLOAT_RE.fullmatch(stripped):
        logger.warning("Invalid float env %s=%r; using default %s", name, raw, default)
        return default
    value = float(stripped)
    if not math.isfinite(value):
        logger.warning("Invalid finite float env %s=%r; using default %s", name, raw, default)
        return default
    if min_value is not None:
        value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


def _is_testing() -> bool:
    """Check if the application is running in a test environment.

    Single source of truth for test environment detection, used across
    multiple modules (stock_provider, session_manager, etc.). Detection is
    explicit-only: the ``MNS_SKIP_BOOTSTRAP`` test opt-out (set to ``1`` by
    the pytest baseline in tests/test_support/environment.py), the
    ``MNS_TESTING``/``TESTING`` environment flags, or the Flask ``TESTING``
    config. Implicit runner sniffing via sys.modules was removed in U3 so
    tests exercise the production code path unless they explicitly opt out.

    This function is intentionally kept in ``utils.env_helpers`` (not in a
    test helper) so that production code paths can use it without circular
    imports.

    Returns:
        True when an explicit test flag is set.
    """
    if _env_bool("MNS_SKIP_BOOTSTRAP") or _env_bool("MNS_TESTING") or _env_bool("TESTING"):
        return True
    try:
        from flask import current_app, has_app_context
    except ImportError:
        return False
    try:
        return bool(has_app_context() and current_app.config.get("TESTING", False))
    except Exception:
        return False


def _is_production_env() -> bool:
    """Check if the application is running in a production environment.

    Single source of truth for production environment detection used across
    app.py, security_config.py, and other modules.

    H-4: A remote/reverse-proxy deployment (MNS_ALLOW_REMOTE_API=1 with
    MNS_PROXY_FIX=1) is treated as production-equivalent for transport
    security: it exposes the API beyond loopback, so it must not run with
    auto-generated plaintext-stored secrets, plaintext cookies, or absent HSTS.

    NOTE: ``MNS_COOKIE_SECURE`` intentionally does NOT trigger production mode.
    It is documented as a localhost toggle that only forces the Secure cookie
    attribute (see security_config.init_security). Treating it as production
    would fail-closed on missing FLASK_SECRET_KEY/MNS_MASTER_KEY and enable
    force_https, breaking the documented localhost HTTP use case.

    NOTE: MNS_SKIP_BOOTSTRAP=1 (the pytest/conftest setting and the documented
    test opt-out) never reports production from the remote-mode flag pair.
    Remote-mode authorization tests patch MNS_ALLOW_REMOTE_API/MNS_PROXY_FIX
    under that flag to exercise the request gates; they use an isolated
    MNS_DATA_DIR and must not trigger the MNS_MASTER_KEY fail-closed path in
    get_or_create_master_key(). Explicit MNS_PROD=1 still reports production
    under that flag so Host-spoofing and key-persistence tests keep working.
    """
    if _env_bool("MNS_SKIP_BOOTSTRAP") and not _env_bool("MNS_PROD"):
        return False
    return _is_remote_api_enabled() or _env_bool("MNS_PROD")


def _is_remote_api_enabled() -> bool:
    """Return True only when MNS_ALLOW_REMOTE_API + MNS_PROXY_FIX are both on.

    R4: a remote/reverse-proxy deployment is the only mode in which
    loopback-only checks cannot fully gate sensitive endpoints (e.g. the
    extension add_stock API). Endpoints that have no safe behaviour in
    remote mode should call this helper instead of inspecting the env vars
    directly so the policy lives in one place.
    """
    return _env_bool("MNS_ALLOW_REMOTE_API") and _env_bool("MNS_PROXY_FIX")
