"""
utils/http_utils.py - HTTP request/response helper utilities.
"""

import math
import re
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Self

# Maximum allowed Retry-After value (24 hours). Values beyond this are clamped
# to prevent overflow errors (int(inf) / int(huge)) and accidental permanent
# exclusion windows from malformed or malicious Retry-After headers.
_MAX_RETRY_AFTER_SEC: float = 86400.0


def _clamp_retry_after(value: float) -> float | None:
    """Validate and clamp a parsed Retry-After value.

    Returns ``None`` for non-finite values (inf/NaN), and clamps negative
    values to 0.0 and excessively large values to ``_MAX_RETRY_AFTER_SEC``.
    """
    if not math.isfinite(value):
        return None
    if value < 0.0:
        return 0.0
    if value > _MAX_RETRY_AFTER_SEC:
        return _MAX_RETRY_AFTER_SEC
    return value


def parse_retry_after(resp_or_exc: Any) -> float | None:
    """Parse a Retry-After header (seconds or HTTP-date) from a response or an exception.

    Args:
        resp_or_exc: A response object (having headers) or an exception object
                     (potentially containing a response attribute).

    Returns:
        The retry delay in seconds as a float, or None if not found/invalid.
        Non-finite values (inf/NaN), negative values, and values exceeding
        ``_MAX_RETRY_AFTER_SEC`` (24h) are clamped or rejected.
    """
    if resp_or_exc is None:
        return None

    # Resolve actual response object
    resp = resp_or_exc
    if hasattr(resp_or_exc, "response"):
        try:
            resp = getattr(resp_or_exc, "response", None)
        except Exception:
            resp = None

    if resp is None:
        return None

    # Resolve headers
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None

    raw = None
    if isinstance(headers, dict):
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("retry-after")
        if raw is None:
            for k, v in headers.items():
                if isinstance(k, str) and k.lower() == "retry-after":
                    raw = v
                    break
    else:
        # e.g., requests.structures.CaseInsensitiveDict or email Message
        get = getattr(headers, "get", None)
        if get is not None:
            raw = get("Retry-After")
            if raw is None:
                raw = get("retry-after")

    if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
        return None

    try:
        return _clamp_retry_after(float(raw))
    except (TypeError, ValueError, OverflowError):
        try:
            dt = parsedate_to_datetime(str(raw))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return _clamp_retry_after(dt.timestamp() - time.time())
        except Exception:
            return None


def extract_external_error_metadata(exc: BaseException | None) -> tuple[str, str]:
    """Return safe diagnostics for an external-provider exception.

    Error text and response bodies are controlled by a remote service and can
    reflect request data or credentials, so only expose the exception class and
    HTTP status.
    """
    if exc is None:
        return "UnknownError", "unknown"
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    return type(exc).__name__, str(status) if status is not None else "unknown"


def close_response_quietly(resp: Any) -> None:
    """Close an HTTP response object without raising or masking caller errors."""
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


_CHARSET_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"""<meta[^>]+charset\s*=\s*['"]?\s*([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)


def _strip_leading_bom(text: str) -> str:
    """Drop a leading U+FEFF code point left by a UTF-8 BOM after decoding.

    b"\xef\xbb\xbf{...}".decode("utf-8") keeps the BOM as a real character,
    which then breaks json.loads and corrupts the first token of any text
    parser. "utf-8-sig" only strips it when the caller happens to pick that
    codec, so normalize every decoded string at this single boundary.
    """
    return text.removeprefix("\ufeff")


def decode_http_response_text(resp: Any, *, default_encoding: str = "utf-8") -> str:
    """Decode an HTTP response body without triggering requests' ISO-8859-1 fallback.

    When HTTP servers omit ``charset=`` in ``Content-Type: text/html`` or
    ``text/xml``, ``requests`` defaults ``response.encoding`` to ``ISO-8859-1``,
    corrupting UTF-8/Shift_JIS/EUC-JP pages before parsers see them. Prefer
    raw ``content`` bytes when present (honoring explicit HTTP charset or
    HTML ``<meta charset>``), falling back to ``response.text`` only for mock
    objects that expose text without raw bytes.
    """
    if resp is None:
        return ""

    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)) and raw:
        raw_bytes = bytes(raw)
        candidates: list[str] = []

        headers = getattr(resp, "headers", None)
        content_type = None
        get_header = getattr(headers, "get", None)
        if callable(get_header):
            content_type = get_header("Content-Type") or get_header("content-type")
        if isinstance(content_type, str):
            m_hdr = _CHARSET_RE.search(content_type)
            if m_hdr:
                candidates.append(m_hdr.group(1))

        resp_enc = getattr(resp, "encoding", None)
        if (
            isinstance(resp_enc, str)
            and resp_enc.strip()
            and resp_enc.strip().lower() not in ("iso-8859-1", "latin-1", "latin1")
        ):
            candidates.append(resp_enc.strip())

        m_meta = _META_CHARSET_RE.search(raw_bytes[:4096])
        if m_meta:
            try:
                candidates.append(m_meta.group(1).decode("ascii"))
            except UnicodeDecodeError:
                pass

        for enc in candidates:
            try:
                return _strip_leading_bom(raw_bytes.decode(enc))
            except (LookupError, UnicodeDecodeError):
                continue

        # Try strict UTF-8 before apparent_encoding so clean UTF-8 pages succeed fast.
        try:
            return _strip_leading_bom(raw_bytes.decode("utf-8"))
        except UnicodeDecodeError:
            pass

        apparent = getattr(resp, "apparent_encoding", None)
        if isinstance(apparent, str) and apparent.strip():
            try:
                return _strip_leading_bom(raw_bytes.decode(apparent.strip()))
            except (LookupError, UnicodeDecodeError):
                pass

        for fallback_enc in (default_encoding, "cp932", "euc_jp", "utf-8"):
            if not fallback_enc:
                continue
            try:
                return _strip_leading_bom(raw_bytes.decode(fallback_enc))
            except (LookupError, UnicodeDecodeError):
                continue

        final_encoding = default_encoding or "utf-8"
        try:
            return _strip_leading_bom(raw_bytes.decode(final_encoding, errors="replace"))
        except LookupError:
            # An unknown default codec name must not escape as an exception;
            # degrade to UTF-8 with replacement characters like the other fallbacks.
            return _strip_leading_bom(raw_bytes.decode("utf-8", errors="replace"))

    text = getattr(resp, "text", None)
    return text if isinstance(text, str) else ""


_MAX_BOUNDED_HTTP_BYTES = 5 * 1024 * 1024


class _BoundedHttpResponse:
    """In-memory bounded HTTP response backed by a streaming HTTP response."""

    def __init__(self, raw_resp: Any, content: bytes) -> None:
        self._raw = raw_resp
        self.status_code = getattr(raw_resp, "status_code", 0)
        self.headers = getattr(raw_resp, "headers", {})
        self.encoding = getattr(raw_resp, "encoding", None)
        self.apparent_encoding = None
        self.content = content

    @property
    def text(self) -> str:
        # Reuse the charset-safe decoder: a server-supplied ``charset=`` may
        # name an unknown codec, and calling ``bytes.decode(enc)`` directly
        # then raises LookupError instead of falling back to UTF-8. Empty
        # bodies must return "" here because decode_http_response_text falls
        # back to ``resp.text`` for responses without raw bytes (recursion).
        if not self.content:
            return ""
        return decode_http_response_text(self)

    def json(self) -> Any:
        import json as _json

        # json.loads(bytes) auto-detects UTF-8/16/32 (with or without a BOM),
        # matching requests.Response.json(). Decoding to str first kept a UTF-8
        # BOM as U+FEFF and raised JSONDecodeError for an otherwise valid body.
        return _json.loads(self.content)

    def raise_for_status(self) -> None:
        fn = getattr(self._raw, "raise_for_status", None)
        if callable(fn):
            fn()

    def close(self) -> None:
        close_response_quietly(self._raw)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def _check_http_content_length(resp: Any, max_bytes: int = _MAX_BOUNDED_HTTP_BYTES) -> None:
    headers = getattr(resp, "headers", None)
    get_hdr = getattr(headers, "get", None)
    if not callable(get_hdr):
        return
    raw_cl = get_hdr("Content-Length") or get_hdr("content-length")
    if raw_cl is None or isinstance(raw_cl, bool):
        return
    try:
        cl_val = int(str(raw_cl).strip())
    except (ValueError, TypeError):
        return
    if cl_val > max_bytes:
        raise ValueError(f"HTTP response Content-Length {cl_val} exceeds {max_bytes} bytes")


def validate_http_response_size(resp: Any, max_bytes: int = _MAX_BOUNDED_HTTP_BYTES) -> None:
    """Validate declared header and buffered payload size against *max_bytes*."""
    _check_http_content_length(resp, max_bytes)
    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > max_bytes:
        raise ValueError(f"HTTP response body {len(raw_content)} exceeds {max_bytes} bytes")
    raw_text = getattr(resp, "text", None)
    if isinstance(raw_text, str) and (
        len(raw_text) > max_bytes or len(raw_text.encode("utf-8", errors="ignore")) > max_bytes
    ):
        raise ValueError(f"HTTP response text exceeds {max_bytes} bytes")


def bounded_session_get(
    sess: Any,
    url: str,
    *,
    max_bytes: int = _MAX_BOUNDED_HTTP_BYTES,
    **kwargs: Any,
) -> Any:
    """Execute ``sess.get`` with bounded response-size enforcement."""
    is_real_client = type(sess).__module__.startswith(("requests.", "curl_cffi.")) and not hasattr(
        getattr(sess, "get", None), "assert_called"
    )
    if not is_real_client:
        resp = sess.get(url, **kwargs)
        if resp is not None:
            try:
                validate_http_response_size(resp, max_bytes)
            except Exception:
                close_response_quietly(resp)
                raise
        return resp

    # The helper always streams internally to enforce max_bytes; a caller's
    # stream=... would collide with the hard-coded keyword (TypeError).
    kwargs.pop("stream", None)
    raw_resp = sess.get(url, stream=True, **kwargs)
    if raw_resp is None:
        return None
    try:
        _check_http_content_length(raw_resp, max_bytes)
        iter_fn = getattr(raw_resp, "iter_content", None)
        if not callable(iter_fn):
            validate_http_response_size(raw_resp, max_bytes)
            return raw_resp
        chunks: list[bytes] = []
        total = 0
        chunk_iter = (
            iter_fn()
            if type(raw_resp).__module__.startswith("curl_cffi.")
            else iter_fn(chunk_size=65536)
        )
        for chunk in chunk_iter:
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"HTTP response stream exceeds {max_bytes} bytes")
            chunks.append(bytes(chunk))
        bounded = _BoundedHttpResponse(raw_resp, b"".join(chunks))
        close_response_quietly(raw_resp)
        return bounded
    except Exception:
        close_response_quietly(raw_resp)
        raise
