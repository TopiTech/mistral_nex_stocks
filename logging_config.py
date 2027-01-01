"""
logging_config.py - Centralized logging configuration for Mistral NeX Stocks.

All logging setup is consolidated here to reduce app.py complexity.
Exports:
    init_logging(app)  - Configure rotating file handlers, JSON/text formatters, filters
    LOG_LEVEL          - Resolved logging level (used by app.py for request tracing)
    DETAILED_API_LOG_PATHS - Paths that get detailed request/response logging
"""

import logging
import math
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Any, cast

from utils.env_helpers import _env_float
from utils.threading import restrictive_umask_lock


class _RestrictiveRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that keeps the live file 0o600 after rollover.

    M31 (2026-11-07 review): the 0o600 guarantee was applied only at initial
    creation (via umask). RotatingFileHandler.doRollover closes/renames the
    live file and re-opens it in append mode with the PROCESS umask (usually
    0o644), so after the first rollover backend.log/error.log became
    group/world-readable on POSIX. Re-assert the restrictive mode on every
    open of the base file.
    """

    def _open(self):
        if os.name != "nt":
            try:
                fd = os.open(
                    self.baseFilename,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                os.close(fd)
            except OSError:
                pass
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream
from pathlib import Path

from app_state import BackendLogFilter, PollingFilter
from utils.text_utils import _sanitize_error_message, safe_log_message, sanitize_log_record_data

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Log level resolution
# ---------------------------------------------------------------------------
_LOG_LEVEL_RAW = (os.environ.get("BACKEND_LOG_LEVEL", "INFO") or "INFO").strip() or "INFO"
_LOG_LEVEL_NAME = _LOG_LEVEL_RAW.upper()
# ``getattr(logging, name)`` also resolves non-level attributes (``basicConfig``,
# ``getLogger``, ...), which would put a function into ``LOG_LEVEL`` and crash
# ``setLevel`` at startup with a traceback that never mentions the env var.
# Restrict the lookup to the registered level names (CFG-08).
_LEVEL_NAMES = logging.getLevelNamesMapping()
LOG_LEVEL: int = _LEVEL_NAMES.get(_LOG_LEVEL_NAME, logging.INFO)
if _LOG_LEVEL_NAME not in _LEVEL_NAMES:
    logging.getLogger(__name__).warning(
        "Invalid BACKEND_LOG_LEVEL=%r; falling back to INFO", _LOG_LEVEL_RAW
    )

# ---------------------------------------------------------------------------
# Detailed API log path set (used in app.py for request tracing)
# ---------------------------------------------------------------------------
DETAILED_API_LOG_PATHS: set[str] = {
    "/api/chat",
    "/api/news",
    "/api/analyze-v2",
    "/api/credentials",
    "/api/shutdown",
}

# ---------------------------------------------------------------------------
# JSON formatter resolution (supports python-json-logger v2.x and v3.x)
# ---------------------------------------------------------------------------
_LOG_FORMAT_RAW = os.environ.get("LOG_FORMAT")
_log_format_normalized = (_LOG_FORMAT_RAW or "").strip().lower()

# python-json-logger v3 ("pythonjsonlogger.json") or v2 ("pythonjsonlogger.jsonlogger").
# Typed as Any because the class object is also used as a base class below and
# the optional v2 fallback package ships no stubs of its own.
_JsonFormatter: Any = None
try:
    from pythonjsonlogger.json import JsonFormatter as _JsonFormatterV3

    _JsonFormatter = _JsonFormatterV3
except ImportError:
    try:
        from pythonjsonlogger import jsonlogger as _jsonlogger_compat

        _JsonFormatter = _jsonlogger_compat.JsonFormatter
    except ImportError:
        _JsonFormatter = None

# JSON形式はCI/本番環境(非tty)ではデフォルト有効、tty環境ではtextをデフォルトにする
_is_tty = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
_default_log_format = "text" if _is_tty else "json"
# A blank / whitespace-only LOG_FORMAT is treated exactly like an unset one
# (the rule BACKEND_LOG_LEVEL already applies): an empty value exported from a
# shell profile must not silently flip non-tty (CI / container) logging from
# the JSON default to text. A missing python-json-logger also forces text so
# the flag always matches the formatter built below.
_requested_log_format = _log_format_normalized or _default_log_format
_use_json_format = _requested_log_format == "json" and _JsonFormatter is not None

if _LOG_FORMAT_RAW is not None:
    if _log_format_normalized == "json" and _JsonFormatter is None:
        logging.getLogger(__name__).warning(
            "LOG_FORMAT=json requested but python-json-logger is unavailable; using text logging"
        )
    elif _log_format_normalized not in ("json", "text", ""):
        logging.getLogger(__name__).warning(
            "Invalid LOG_FORMAT=%r; expected json or text, using %s",
            _LOG_FORMAT_RAW,
            "json" if _use_json_format else "text",
        )


# ---------------------------------------------------------------------------
# Custom formatters
# ---------------------------------------------------------------------------
class SanitizedFormatter(logging.Formatter):
    """Strip sensitive patterns from all log records."""

    def format(self, record):
        formatted = super().format(record)
        return _sanitize_error_message(formatted)


if _use_json_format and _JsonFormatter is not None:

    class CustomJsonFormatter(_JsonFormatter):
        def add_fields(self, log_data, record, message_dict):
            super().add_fields(log_data, record, message_dict)
            log_data["level"] = record.levelname
            log_data["logger"] = record.name
            log_data["timestamp"] = self.formatTime(record, self.datefmt)

    class SanitizedJsonFormatter(CustomJsonFormatter):
        def process_log_record(self, log_data):
            processed = super().process_log_record(log_data)
            return sanitize_log_record_data(processed)

    _log_formatter: logging.Formatter = SanitizedJsonFormatter(
        "%(timestamp)s %(level)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
else:
    # Plain text format (optimised for development / personal use)
    _log_formatter = SanitizedFormatter(
        "%(asctime)s.%(msecs)03d | %(levelname)-7s | %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


class WarningDeduplicationFilter(logging.Filter):
    """Suppresses duplicate WARNING+ messages within a configurable time window.

    When the same message is logged repeatedly (e.g., rate-limit warnings every
    30s), only the first occurrence in each window is emitted. This prevents
    repetitive warnings from flooding the log while still preserving the first
    occurrence for diagnostics. After the window expires, the next occurrence
    is allowed through as a periodic reminder.

    The internal message cache is capped at *max_entries* (default 500) to
    prevent unbounded memory growth over long-running processes.

    Disabled when *dedup_window_sec* ≤ 0.

    Args:
        dedup_window_sec: Time window in seconds. Default 60.
            Override via ``MNS_LOG_WARNING_DEDUP_SEC`` env var.
        max_entries: Maximum unique messages tracked. Default 500.
    """

    def __init__(self, dedup_window_sec: float | None = None, max_entries: int = 500):
        super().__init__()
        # Allow override via env var for runtime tuning without code changes.
        # Shared strict parser: blank is "unset", invalid / non-finite values
        # warn and keep the constructor default instead of being swallowed.
        env_value = os.environ.get("MNS_LOG_WARNING_DEDUP_SEC", "")
        if env_value.strip():
            parsed_dedup = _env_float("MNS_LOG_WARNING_DEDUP_SEC", math.nan)
            if math.isfinite(parsed_dedup):
                dedup_window_sec = parsed_dedup
        from collections import OrderedDict

        resolved_dedup = 60.0 if dedup_window_sec is None or not math.isfinite(dedup_window_sec) else dedup_window_sec
        self.dedup_window_sec = max(resolved_dedup, 0.0)
        self.max_entries = max(max_entries or 500, 100)
        self._recent_messages: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING or self.dedup_window_sec <= 0:
            return True

        # R17-16: use the whole message (bounded) as the key. Truncating at
        # 200 chars made messages that differ only after char 200 (symbol,
        # value) collide and get suppressed as one.
        msg = safe_log_message(record).strip()
        if len(msg) > 2000:
            msg = msg[:2000]

        now = time.monotonic()

        with self._lock:
            entry = self._recent_messages.get(msg)
            if entry is not None:
                first_time, count = entry
                if now - first_time < self.dedup_window_sec:
                    # Suppress duplicate, increment counter
                    self._recent_messages[msg] = (first_time, count + 1)
                    self._recent_messages.move_to_end(msg)
                    return False
                # Window expired: reset count and let this one through
                self._recent_messages[msg] = (now, 0)
                self._recent_messages.move_to_end(msg)
            else:
                # Cap the dict to prevent unbounded growth
                if len(self._recent_messages) >= self.max_entries:
                    # Evict oldest entry (simple FIFO)
                    self._recent_messages.popitem(last=False)
                self._recent_messages[msg] = (now, 0)

        return True


class URLMaskingFilter(logging.Filter):
    """Filters/masks sensitive query parameters (token, admin_token, shutdown_token) in log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        from utils.networking import mask_sensitive_url

        # If record.args is present AND record.msg contains a sensitive query
        # param placeholder (e.g. "GET %s?sse_ticket=%s"), masking record.msg
        # before formatting would replace "%s" with "[REDACTED]" and break
        # LogRecord.getMessage() arity. Materialize and mask the formatted
        # message in that case.
        if record.args and isinstance(record.msg, str) and "%" in record.msg:
            masked_template = mask_sensitive_url(record.msg)
            if masked_template.count("%") != record.msg.count("%"):
                formatted = safe_log_message(record)
                record.msg = mask_sensitive_url(formatted)
                record.args = ()
                return True

        if record.msg and isinstance(record.msg, str):
            record.msg = mask_sensitive_url(record.msg)
        elif record.msg is not None and not isinstance(record.msg, str):
            msg_text = str(record.msg)
            masked_text = mask_sensitive_url(msg_text)
            if masked_text != msg_text:
                record.msg = masked_text

        if record.args:
            def _mask_arg_value(val: object) -> object:
                if isinstance(val, str):
                    return mask_sensitive_url(val)
                if isinstance(val, dict):
                    return {k: _mask_arg_value(v) for k, v in val.items()}
                if isinstance(val, Exception):
                    val_text = str(val)
                    masked_val = mask_sensitive_url(val_text)
                    return masked_val if masked_val != val_text else val
                return val

            if isinstance(record.args, tuple):
                record.args = tuple(_mask_arg_value(arg) for arg in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: _mask_arg_value(v) for k, v in record.args.items()}
        return True


class YFinanceNoFundamentalsFilter(logging.Filter):
    """Filters out noisy yfinance ERROR logs about missing fundamentals data,
    404 (symbol not found), and "possibly delisted" messages.

    yfinance emits ERROR-level log messages for:
      * Index tickers (^N225, ^DJI, etc.) that lack fundamentals data —
        expected behaviour, not an actual error.
      * Symbols that no longer exist on Yahoo Finance (HTTP 404) — e.g. test
        symbols, delisted stocks, or mistyped tickers.
      * Symbols with no price data ("possibly delisted", "No data found").

    All of these are application-level noise that clutter the error log without
    actionable diagnostics.
    """

    # Multiple message variants across yfinance versions
    _SUPPRESSED_PATTERNS = (
        # Fundamentals-data missing (index tickers)
        "No fundamentals data found",
        "no fundamentals data found",
        "fundamentals not available",
        "no fundamentals",
        "could not parse fundamentals",
        # 404 — Symbol not found on Yahoo Finance
        "HTTP Error 404",
        "Quote not found for symbol",
        "symbol may be delisted",
        # No price data (delisted / invalid symbol)
        "possibly delisted",
        "No data found, symbol may be delisted",
        "no price data found",
        # Other noisy yfinance internal errors that are handled by our application
        "Yahoo web request for share count failed",
        "Failed to get ticker",
        "Failed to get fund data",
        "Failed to get sector data",
        "Failed to get industry data",
        "Failed to retrieve calendar",
        "Failed to retrieve most active stocks",
        "Failed to retrieve market data",
        "Failed to parse market summary",
        "Failed to parse market status",
        "Failed to update market status",
        "Failed to parse shares count data",
        "Failed to retrieve the news",
    )

    def __init__(self, *, require_yfinance_logger: bool = False) -> None:
        super().__init__()
        self._require_yfinance_logger = require_yfinance_logger

    def filter(self, record: logging.LogRecord) -> bool:
        if self._require_yfinance_logger and not (
            record.name == "yfinance" or record.name.startswith("yfinance.")
        ):
            return True
        msg = safe_log_message(record)
        # Suppress yfinance batch download list headers and individual ticker lists
        if "Failed download" in msg:
            return False
        # Match pattern of ticker list in download error: e.g. "['AAPL']: Exception(...)"
        # where it starts with '[' and contains ']: '
        if msg.startswith("[") and "]: " in msg:
            return False
        return not any(pattern in msg for pattern in self._SUPPRESSED_PATTERNS)


def _create_restricted_file_handlers(
    log_file: Path, error_log_file: Path
) -> tuple[logging.Handler, logging.Handler]:
    """Create both rotating file handlers without leaking a partial result.

    Handler construction can fail on the second file (permissions, disk full,
    AV lock) after the first handler is already open. Without closing it here,
    ``init_logging``'s stderr fallback left the first file descriptor open for
    the rest of the process lifetime.
    """
    rotating_handler: logging.Handler | None = None
    try:
        with restrictive_umask_lock():
            old_umask = os.umask(0o077)
            try:
                rotating_handler = _RestrictiveRotatingFileHandler(
                    str(log_file),
                    maxBytes=5 * 1024 * 1024,  # 5MB
                    backupCount=3,
                    encoding="utf-8",
                )
                error_handler = _RestrictiveRotatingFileHandler(
                    str(error_log_file),
                    maxBytes=2 * 1024 * 1024,  # 2MB
                    backupCount=5,
                    encoding="utf-8",
                )
            finally:
                os.umask(old_umask)
        return rotating_handler, error_handler
    except Exception:
        if rotating_handler is not None:
            try:
                rotating_handler.close()
            except Exception:
                pass
        raise


def _remove_flask_default_handler(app: Any) -> None:
    """Ensure Flask's fallback stderr handler never bypasses sanitized logging."""
    try:
        from flask.logging import default_handler
    except ImportError:
        return
    app_logger = getattr(app, "logger", None)
    handlers = getattr(app_logger, "handlers", None)
    if app_logger is not None and isinstance(handlers, list) and default_handler in handlers:
        app_logger.removeHandler(default_handler)


def init_logging(app) -> None:
    """Configure structured logging with rotation, sanitisation, and filters.

    Must be called once after the Flask app instance is created.
    Guarded so re-imports / repeated calls (tests, app factory) don't stack
    duplicate root handlers (which would multiply log lines).
    """
    _remove_flask_default_handler(app)
    root = logging.getLogger()
    for h in root.handlers:
        if getattr(h, "_mns_logging_initialized", False):
            app.logger.info("Logging already initialised; skipping duplicate setup")
            return

    data_dir_override = (
        os.environ.get("MNS_LOG_DIR", "").strip()
        or os.environ.get("MNS_DATA_DIR", "").strip()
        or os.environ.get("MNS_APP_DATA_DIR", "").strip()
    )
    # Default log destination is the writable runtime data directory, matching
    # the startup crash-log policy. The source tree may be read-only in a
    # packaged/container deployment; logging must not prevent startup there.
    # Explicit MNS_LOG_DIR / MNS_DATA_DIR / MNS_APP_DATA_DIR overrides win.
    if data_dir_override:
        log_dir = Path(data_dir_override).expanduser()
    else:
        try:
            from config_store import APP_DATA_DIR

            log_dir = Path(APP_DATA_DIR)
        except Exception:
            log_dir = BASE_DIR
    try:
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(log_dir, 0o700)
    except OSError:
        pass
    log_file = log_dir / "backend.log"
    error_log_file = log_dir / "error.log"

    # --- Main rotating handler (all levels) ---
    # Log content is sanitized, but the files themselves live next to
    # secrets-adjacent runtime state; create them 0o600 like the config /
    # user_stocks / DB files so other local users cannot read them.
    error_handler: logging.Handler | None = None
    try:
        rotating_handler, error_handler = _create_restricted_file_handlers(
            log_file, error_log_file
        )
    except OSError as exc:
        # A read-only/non-directory log path must not prevent the app from
        # starting; keep logging available on stderr instead. Attach only one
        # StreamHandler so ERROR+ records are not duplicated to stderr.
        logging.getLogger(__name__).warning(
            "File logging unavailable at %s (%s); falling back to stderr.",
            log_dir,
            exc,
        )
        rotating_handler = logging.StreamHandler()
    rotating_handler.setLevel(LOG_LEVEL)
    # Pass the configured level so DEBUG records survive when LOG_LEVEL=DEBUG;
    # with the default (INFO) the filter still drops all DEBUG output.
    rotating_handler.addFilter(URLMaskingFilter())
    rotating_handler.addFilter(BackendLogFilter(log_level=LOG_LEVEL))
    rotating_handler.addFilter(YFinanceNoFundamentalsFilter(require_yfinance_logger=True))
    rotating_handler.addFilter(WarningDeduplicationFilter())
    rotating_handler.setFormatter(_log_formatter)
    cast(Any, rotating_handler)._mns_logging_initialized = True
    logging.getLogger().addHandler(rotating_handler)

    # --- Dedicated error log (ERROR and above) ---
    if error_handler is not None:
        error_handler.setLevel(logging.ERROR)
        error_handler.addFilter(URLMaskingFilter())
        error_handler.addFilter(YFinanceNoFundamentalsFilter(require_yfinance_logger=True))
        error_handler.setFormatter(_log_formatter)
        logging.getLogger().addHandler(error_handler)

    logging.getLogger().setLevel(LOG_LEVEL)
    app.logger.addHandler(rotating_handler)
    if error_handler is not None:
        app.logger.addHandler(error_handler)
    app.logger.setLevel(LOG_LEVEL)
    app.logger.propagate = False

    # Suppress noisy werkzeug polling logs and mask query tokens in access logs
    logging.getLogger("werkzeug").addFilter(PollingFilter())
    logging.getLogger("werkzeug").addFilter(URLMaskingFilter())
    app.logger.addFilter(URLMaskingFilter())

    # Suppress noisy urllib3 retry WARNING logs (transient retries handled by application logic)
    logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

    # Suppress noisy yfinance ERROR logs for index tickers
    # yfinance calls the quoteSummary endpoint for index tickers (^N225, ^DJI, etc.)
    # which returns 404 "No fundamentals data found". This is expected behaviour
    # for indices — suppress these ERROR logs to reduce noise.
    yf_filter = YFinanceNoFundamentalsFilter()
    yf_logger = logging.getLogger("yfinance")
    yf_logger.addFilter(yf_filter)
    yf_logger.setLevel(max(yf_logger.level or 0, logging.WARNING))
    # Apply the same suppression for all yfinance sub-loggers
    for name in list(logging.Logger.manager.loggerDict.keys()):
        if name == "yfinance" or name.startswith("yfinance."):
            sub_logger = logging.getLogger(name)
            sub_logger.addFilter(yf_filter)
            sub_logger.setLevel(max(sub_logger.level or 0, logging.WARNING))

    app.logger.info(
        "Logging initialised: level=%s json=%s file=%s error_file=%s",
        _LOG_LEVEL_NAME,
        _use_json_format,
        log_file,
        error_log_file,
    )
