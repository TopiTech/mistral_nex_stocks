"""
text_utils.py - Text sanitization, token formatting, and JSON parsing utilities.

Extracted from app_helpers.py to reduce module complexity.
All functions are pure (no app_state dependency).
"""

import hashlib
import json
import logging
import math
import numbers
import re
from typing import Any, Protocol, runtime_checkable

from flask import request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from constants import MAX_JSON_SIZE
from utils.normalization import is_bool_like

logger = logging.getLogger(__name__)

@runtime_checkable
class _TolistProducer(Protocol):
    """Structural boundary for NumPy/pandas values exposing ``tolist()``.

    Same root-cause boundary as ``routes/stocks/common.py``: ``isinstance``
    against this runtime-checkable protocol narrows the declared
    ``tolist() -> list`` signature for both static checkers, replacing the
    ``hasattr`` + ``callable`` guard whose narrowed attribute type is
    ``object``. The existing ``try``/``except Exception`` fallback keeps
    objects whose ``tolist`` is non-callable (attribute present, not a
    method) or raises on the ``to_dict``/scalar fallbacks.
    """

    def tolist(self) -> list[Any]: ...


def sanitize_cdata(text: str | None) -> str:
    """Escape the only delimiter that can terminate an XML CDATA section."""
    if not text:
        return "データなし"
    return text.replace("]]>", "]]]]><![CDATA[>")


def wrap_cdata(text: str | None) -> str:
    """Wrap untrusted text in a CDATA section without permitting breakout."""
    return f"<![CDATA[{sanitize_cdata(text)}]]>"


def sanitize_log_text(value: object) -> str:
    """Strip C0/C1 control characters and Unicode line separators from log text.

    Removes 0x00-0x1F, 0x7F, the C1 range 0x80-0x9F (which contains NEL,
    U+0085) and U+2028/U+2029 so crafted values cannot forge additional log
    lines in text, JSON or JavaScript log viewers.
    """
    # Only None is "no value": falsy-but-meaningful values (0, False) must not
    # collapse to an empty string in log output.
    text = "" if value is None else str(value)
    return "".join(
        ch
        for ch in text
        if ord(ch) >= 32
        and ord(ch) != 127
        and not 0x80 <= ord(ch) <= 0x9F
        and ord(ch) not in (0x2028, 0x2029)
    )


def safe_log_message(record: logging.LogRecord) -> str:
    """Safely format a LogRecord message even if format args are malformed."""
    try:
        return str(record.getMessage())
    except Exception:
        args = getattr(record, "args", None)
        msg = str(getattr(record, "msg", ""))
        return f"{msg} {args}" if args else msg


def _short_text(value, limit=160):
    """Truncate text to a limit with ellipsis.

    Strips C0 control characters (0x00-0x1F, 0x7F) to prevent log injection /
    forging via crafted header values containing CR/LF/TAB etc.
    """
    text = sanitize_log_text(value).strip()
    return text if len(text) <= limit else (text[:limit] + "...")


def _token_fingerprint(token):
    """Generate a safe SHA-256 fingerprint of a token.

    Never reveals the full token, only the first 16 hex characters of its hash.
    """
    t = (token or "").strip()
    if not t:
        return "none"
    digest = hashlib.sha256(t.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"sha256={digest}"


def _token_mask(token):
    """Mask a token showing only the first and last 2 characters."""
    t = (token or "").strip()
    if not t:
        return "none"
    if len(t) <= 4:
        return "*" * len(t)
    return f"{t[:2]}...{t[-2:]}"


# Upper bound for a provider API key. Real provider tokens are well below
# this; the cap stops a 1 MiB request body from being accepted as a "key" and
# persisted to keyring/config or echoed into a multi-megabyte Authorization
# header on every upstream request.
API_KEY_MAX_LENGTH = 4096


def _is_valid_api_key(value, min_length=8, max_length=API_KEY_MAX_LENGTH):
    """Validate API key format: bounded length and no whitespace/control chars."""
    if not value or not isinstance(value, str):
        return False
    token = value.strip()
    if len(token) < min_length or len(token) > max_length:
        return False
    # Reject control characters as well as whitespace: a NUL cannot be placed
    # in os.environ and would otherwise fail after the config was committed.
    return not re.search(r"[\s\x00-\x1f\x7f]", token)


def _read_bounded_request_body(*, max_size: int) -> bytes | None:
    """Read at most one byte beyond a request-body limit.

    ``Content-Length`` is optional for streaming (for example, chunked)
    requests, so it cannot be the only size check.  Read one sentinel byte past
    the accepted limit and reject it when present.  This lets the parser
    distinguish a body exactly at the limit from a body that Flask would
    otherwise truncate at that boundary before JSON decoding.
    """
    content_length = request.content_length
    if content_length is not None and content_length > max_size:
        # Let Flask's 413 handler produce the canonical PAYLOAD_TOO_LARGE
        # envelope instead of every route collapsing this into MALFORMED_INPUT.
        raise RequestEntityTooLarge()

    try:
        # Flask/Werkzeug enforce this limit for WSGI streams marked as
        # terminated (including chunked bodies).  The extra byte is deliberate:
        # a LimitedStream does not raise after returning exactly its limit.
        request.max_content_length = max_size + 1
        body = request.get_data(cache=True)
    except RequestEntityTooLarge:
        # R17-03: RequestEntityTooLarge is a BadRequest subclass; catching it
        # as BadRequest here turns a 413 into a 400 MALFORMED_INPUT and
        # bypasses the canonical 413 handler. Re-raise it.
        raise
    except (BadRequest, ValueError, TypeError, OSError):
        return None
    except Exception:
        return None

    if len(body) > max_size:
        raise RequestEntityTooLarge()
    return body


# Lone UTF-16 surrogates (U+D800..U+DFFF) are not Unicode scalar values, so they
# cannot be encoded as UTF-8. ``json.loads`` still accepts them from a
# ``"\ud800"`` escape, which means a JSON request body can deliver a ``str``
# that every later ``text.encode("utf-8")`` rejects (cache-key sanitising,
# token digests, Fernet encryption, SQLite text binding). That turned a
# malformed client body into an unhandled UnicodeEncodeError / HTTP 500.
# No browser input can produce one, so the single JSON boundary rejects them.
_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _contains_lone_surrogate(payload: object) -> bool:
    """Return ``True`` when *payload* holds a lone surrogate anywhere.

    Walks dict keys, values and nested lists iteratively so that a deeply
    nested body cannot exhaust the interpreter stack while it is being
    validated.
    """
    stack: list[object] = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            # ``str.isascii()`` is O(1) for the compact strings ``json.loads``
            # produces, so the common case (ASCII JSON, multi-MB base64 image
            # bodies) never reaches the regex scan.
            if not item.isascii() and _LONE_SURROGATE_RE.search(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def strip_lone_surrogates(text: str) -> str:
    """Replace lone UTF-16 surrogates with U+FFFD so UTF-8 encoding cannot fail.

    ``json.loads`` accepts a ``"\\ud800"`` escape, so provider output can carry
    a ``str`` that ``str.encode("utf-8")`` rejects.  A serializer that emits a
    UTF-8 response (an SSE frame) must sanitize it, or the encoder raises
    ``UnicodeEncodeError`` and aborts the whole stream.  ASCII text is returned
    unchanged without a regex scan.
    """
    if text.isascii():
        return text
    return _LONE_SURROGATE_RE.sub("\ufffd", text)


def _contains_nested_non_finite_number(payload: object) -> bool:
    """Return ``True`` for NaN/Infinity inside nested arbitrary structures.

    ``json.loads`` accepts the non-standard ``NaN``/``Infinity`` literals even
    though JSON and the browser's ``JSON.stringify`` do not.  A client can
    therefore inject values into untyped containers (``chart_data``,
    ``history_data``, ``portfolio``) that later fail
    ``json.dumps(..., allow_nan=False)`` in the portfolio/SSE paths.

    Direct scalar fields of the root object are deliberately left to the
    endpoint's Pydantic schema: those fields own the historical error code and
    message (for example ``price must be a finite non-negative number``), and
    rejecting them earlier would turn ``INVALID_INPUT`` into
    ``MALFORMED_INPUT``.  Every value inside a nested list/dict has no typed
    schema owner, so the single JSON boundary rejects it here.

    Booleans are not numbers here (``bool`` is an ``int`` subclass), and the
    walk is iterative so a deeply nested body cannot exhaust the stack.
    """
    stack: list[tuple[object, int]] = [(payload, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, float):
            # depth 1 = a direct field of the root object (schema-owned).
            if depth > 1 and not math.isfinite(item):
                return True
        elif isinstance(item, dict):
            stack.extend((value, depth + 1) for value in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((value, depth + 1) for value in item)
    return False


def _parse_json_request(*, max_size: int = MAX_JSON_SIZE) -> dict | None:
    """Parse a bounded JSON-object request body safely.

    Rejects payloads larger than ``max_size`` (1 MiB by default), including
    chunked requests without a ``Content-Length`` header.  The raw body is
    cached before JSON decoding so a bounded read, rather than a client-supplied
    header, is authoritative.  Lone UTF-16 surrogates and non-standard
    ``NaN``/``Infinity`` values inside untyped nested containers are rejected
    because they cannot be represented by standards-compliant JSON/UTF-8
    consumers; direct scalar fields remain schema-owned so endpoint-specific
    validation error codes are preserved.

    Args:
        max_size: Maximum JSON body size in bytes. Only endpoints with an
            explicitly larger, bounded request limit should override it.
    """
    if _read_bounded_request_body(max_size=max_size) is None:
        return None

    try:
        payload = request.get_json(force=False, silent=False)
    except (ValueError, TypeError, AttributeError):
        return None
    except (BadRequest, UnsupportedMediaType):
        return None
    except Exception:
        return None

    if payload is None or not isinstance(payload, dict):
        return None
    if _contains_lone_surrogate(payload) or _contains_nested_non_finite_number(payload):
        return None
    return payload


def _parse_optional_json_request(*, max_size: int = MAX_JSON_SIZE) -> dict | None:
    """Parse an optional JSON-object body without accepting malformed input.

    Some endpoints intentionally support an empty POST body and use server-side
    defaults. ``_parse_json_request() or {}`` is unsafe for those endpoints:
    it also turns invalid JSON (or a JSON array) into an empty object, which
    can trigger an expensive operation with saved credentials.

    Return an empty object only when the request body is genuinely empty.
    Return ``None`` for malformed, non-object, or over-limit bodies so callers
    can consistently respond with a client error.
    """
    payload = _parse_json_request(max_size=max_size)
    if payload is not None:
        return payload

    # Avoid reading a known non-empty body a second time. For a chunked body
    # (no Content-Length), get_data(cache=True) preserves Flask's request cache
    # while distinguishing an absent body from invalid JSON.
    if request.content_length not in (None, 0):
        return None
    try:
        return {} if not request.get_data(cache=True) else None
    except RequestEntityTooLarge:
        raise
    except (ValueError, TypeError, OSError):
        return None


_SENSITIVE_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"api[_-]?key['\"]?\s*[:=]\s*['\"]?[^\s'\"]+",
        r"token['\"]?\s*[:=]\s*['\"]?[^\s'\"]+",
        r"password['\"]?\s*[:=]\s*['\"]?[^\s'\"]+",
        r"authorization['\"]?\s*[:=]\s*['\"]?(?:(?:bearer|basic|token|digest)\s+)?[^\s'\"]+",
        r"bearer\s+[a-z0-9._\-+/=]{10,}",
        r"https?://[^\s/'\"@:]+:[^\s/'\"@]+@",
        r"secret['\"]?\s*[:=]\s*['\"]?[^\s'\"]+",
        r"\bsk-[a-zA-Z0-9_\-]{20,}\b",
        r"\btvly-[a-zA-Z0-9_\-]{20,}\b",
    )
)


def _sanitize_error_message(error_msg):
    """Remove sensitive information (API keys, tokens, passwords) from error messages."""
    if not error_msg:
        return ""
    sanitized = str(error_msg)
    for pattern in _SENSITIVE_ERROR_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


_SENSITIVE_LOG_KEY_RE = re.compile(
    r"^(?:.*_)?(?:api_key|apikey|secret|secret_key|signing_key|encryption_key|client_secret|"
    r"password|passwd|authorization|auth_token|bearer_token|access_token|refresh_token|"
    r"admin_token|shutdown_token|extension_token|csrf_token|master_key|private_key|token)$"
)
_NON_SECRET_KEY_PREFIXES = ("has_", "is_", "use_", "enable_", "allow_", "num_", "count_", "max_")
# camelCase / PascalCase word boundary (accessToken -> access_Token,
# ClientSecret -> Client_Secret). Structured log payloads mix snake_case and
# camelCase keys; without this split, camelCase credential keys such as
# accessToken / refreshToken / clientSecret / privateKey bypassed redaction
# and their raw values were written to the JSON log.
_CAMEL_CASE_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _is_sensitive_log_key(key: Any) -> bool:
    """Return True when a structured log key holds a credential/secret rather than metadata."""
    raw = str(key).strip()
    normalized = _CAMEL_CASE_BOUNDARY_RE.sub("_", raw).lower().replace("-", "_")
    if not normalized or normalized == "request_token":
        return False
    if normalized.startswith(_NON_SECRET_KEY_PREFIXES) or normalized.endswith(("_count", "_length", "_len")):
        return False
    return bool(_SENSITIVE_LOG_KEY_RE.match(normalized))


_MAX_LOG_SANITIZE_DEPTH = 32


def sanitize_log_record_data(
    value: Any, *, _seen: set[int] | None = None, _depth: int = 0
) -> Any:
    """Recursively sanitize structured log values BEFORE JSON serialization.

    Redacts secret-bearing dict keys in-place-safe copies and applies
    ``_sanitize_error_message`` to string leaves without corrupting JSON delimiters.
    """
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        # JSON has no NaN/Infinity: the JSON log formatter would emit an
        # invalid document that strict shippers cannot parse. Mirror the
        # sibling sanitizers (json_safe_tool_value, _sanitize_error_value)
        # and degrade non-finite numbers to null.
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _sanitize_error_message(value)
    if _depth >= _MAX_LOG_SANITIZE_DEPTH:
        return "[max-depth]"
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if isinstance(value, dict):
        if obj_id in _seen:
            return "[circular]"
        _seen.add(obj_id)
        try:
            sanitized_dict: dict[Any, Any] = {}
            for k, v in value.items():
                if _is_sensitive_log_key(k):
                    if v is None:
                        sanitized_dict[k] = None
                    elif isinstance(v, bool):
                        sanitized_dict[k] = v
                    elif isinstance(v, float):
                        # Preserve the numeric-metadata contract for finite
                        # values, but do not let credential-shaped keys bypass
                        # the strict-JSON finite-number normalization.
                        sanitized_dict[k] = v if math.isfinite(v) else None
                    elif isinstance(v, int):
                        sanitized_dict[k] = v
                    elif isinstance(v, str):
                        sanitized_dict[k] = "[REDACTED]" if v else ""
                    else:
                        sanitized_dict[k] = "[REDACTED]"
                else:
                    sanitized_dict[k] = sanitize_log_record_data(
                        v, _seen=_seen, _depth=_depth + 1
                    )
            return sanitized_dict
        finally:
            _seen.discard(obj_id)
    if isinstance(value, (list, tuple)):
        if obj_id in _seen:
            return "[circular]"
        _seen.add(obj_id)
        try:
            items = [
                sanitize_log_record_data(item, _seen=_seen, _depth=_depth + 1)
                for item in value
            ]
            return tuple(items) if isinstance(value, tuple) else items
        finally:
            _seen.discard(obj_id)
    return _sanitize_error_message(str(value))


def parse_non_negative_float(value, field_name, max_value=None):
    """Safely parse a number and ensure it is non-negative and finite."""
    if is_bool_like(value):
        raise ValueError(f"{field_name} must be a number")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be a number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite")
    if parsed < 0:
        raise ValueError(f"{field_name} must be >= 0")
    if max_value is not None and parsed > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}")
    return parsed


def sanitize_prompt_text(value: Any, max_len: int = 120) -> str:
    """Strip control/XML metacharacters from client-influenced values before LLM prompt interpolation."""
    text = str(value if value is not None else "")
    text = "".join(c for c in text if ord(c) >= 0x20 or c in ("\t", "\n", "\r"))
    text = text.replace("<", " ").replace(">", " ")
    return text.strip()[:max_len]


_MAX_TOOL_VALUE_DEPTH = 32


def json_safe_tool_value(
    value: Any, *, _seen: set[int] | None = None, _depth: int = 0
) -> Any:
    """Convert provider/tool values into JSON-safe types before entering an LLM prompt."""
    if value is None:
        return value
    if isinstance(value, str):
        return strip_lone_surrogates(value)
    if isinstance(value, bool) or type(value).__name__ in ("bool_", "bool"):
        return bool(value)
    if isinstance(value, numbers.Integral):
        try:
            if math.isfinite(float(value)):
                return int(value)
        except (TypeError, ValueError, OverflowError):
            pass
        return None
    if isinstance(value, numbers.Real):
        try:
            val_f = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return val_f if math.isfinite(val_f) else None
    if _depth >= _MAX_TOOL_VALUE_DEPTH:
        return "[max-depth]"
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return "[circular]"
    _seen.add(obj_id)
    try:
        if isinstance(value, _TolistProducer):
            try:
                return json_safe_tool_value(value.tolist(), _seen=_seen, _depth=_depth + 1)
            except Exception:
                pass
        if hasattr(value, "to_dict") and callable(value.to_dict):
            try:
                return json_safe_tool_value(value.to_dict(), _seen=_seen, _depth=_depth + 1)
            except Exception:
                pass
        if isinstance(value, dict):
            return {
                strip_lone_surrogates(str(key)): json_safe_tool_value(
                    item, _seen=_seen, _depth=_depth + 1
                )
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [
                json_safe_tool_value(item, _seen=_seen, _depth=_depth + 1) for item in value
            ]
        if isinstance(value, (set, frozenset)):
            return [
                json_safe_tool_value(item, _seen=_seen, _depth=_depth + 1)
                for item in sorted(value, key=str)
            ]
        try:
            json.dumps(value, ensure_ascii=False, allow_nan=False)
            return value
        except (TypeError, ValueError):
            return strip_lone_surrogates(str(value)[:2_000])
    finally:
        _seen.discard(obj_id)
