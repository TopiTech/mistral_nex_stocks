"""Regression tests: the trend declared-size pre-check must work on every mapping.

Root cause: ``_check_trend_header_size`` read ``headers.get("Content-Length")``
with a capitalised name. That works for ``requests.Response.headers``
(case-insensitive) and for ``_PinnedTrendResponse`` after the 2026-12-13 fix,
but the *live* pinned path (``_pinned_http_get``) builds
``resp_headers = dict(hresp.headers.items())`` — ``httpx.Headers`` lowercases
every name, so the resulting plain ``dict`` only has ``content-length`` and the
lookup returned ``None``. The declared-size guard therefore never fired on the
streaming path, and an oversized body was only rejected after it had been
downloaded chunk by chunk.

The fix reads the header through ``_trend_header_value``, which asks the
mapping's ``get`` first and then falls back to a case-insensitive scan of
``items()``. These tests pin both call sites (size pre-check, redirect
``Location``) and the mapping varieties they receive.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import requests
from requests.structures import CaseInsensitiveDict

import trend_sources as ts


class _FakeStreamResponse:
    """Stand-in for the object ``client.stream()`` yields, recording body reads."""

    def __init__(self, status_code: int, headers, body: bytes = b"") -> None:
        self.status_code = status_code
        self.headers = headers
        self.url = "https://api.example.com/doc"
        self.encoding = "utf-8"
        self._body = body
        self.iter_bytes_calls = 0

    def iter_bytes(self):
        self.iter_bytes_calls += 1
        if self._body:
            yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeClient:
    def __init__(self, response: _FakeStreamResponse) -> None:
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def stream(self, *_args, **_kwargs):
        return self._response


def _pin_patched(client_response: _FakeStreamResponse):
    return (
        patch.object(ts, "create_pinned_outbound_httpx_transport", return_value=MagicMock()),
        patch.object(ts.httpx, "Client", return_value=_FakeClient(client_response)),
    )


# ---------------------------------------------------------------------------
# _trend_header_value: mapping varieties
# ---------------------------------------------------------------------------


def test_header_value_reads_lowercase_plain_dict() -> None:
    """The production shape: a plain dict built from httpx lowercased names."""
    headers = dict(httpx.Headers({"Content-Length": "12", "Location": "/next"}))
    assert headers == {"content-length": "12", "location": "/next"}
    assert ts._trend_header_value(headers, "Content-Length") == "12"
    assert ts._trend_header_value(headers, "Location") == "/next"


def test_header_value_reads_mixed_case_and_exact_plain_dict() -> None:
    assert ts._trend_header_value({"CONTENT-LENGTH": "7"}, "Content-Length") == "7"
    assert ts._trend_header_value({"Content-Length": "7"}, "Content-Length") == "7"
    assert ts._trend_header_value({"content-LENGTH": "7"}, "Content-Length") == "7"


def test_header_value_reads_case_insensitive_mappings() -> None:
    assert ts._trend_header_value(CaseInsensitiveDict({"content-length": "5"}), "Content-Length") == "5"
    assert ts._trend_header_value(httpx.Headers({"content-length": "5"}), "Content-Length") == "5"


def test_header_value_returns_none_for_missing_or_unusable_input() -> None:
    assert ts._trend_header_value(None, "Content-Length") is None
    assert ts._trend_header_value({}, "Content-Length") is None
    assert ts._trend_header_value(object(), "Content-Length") is None
    assert ts._trend_header_value({"content-length": None}, "Content-Length") is None


def test_header_value_survives_broken_get_and_items() -> None:
    """A double whose get/items raise must not propagate out of the guard."""

    class _BrokenGet:
        def get(self, _name):
            raise ValueError("boom")

        def items(self):
            return [("content-length", "9")]

    assert ts._trend_header_value(_BrokenGet(), "Content-Length") == "9"

    class _BrokenItems:
        def get(self, _name):
            return None

        def items(self):
            raise TypeError("boom")

    assert ts._trend_header_value(_BrokenItems(), "Content-Length") is None

    class _BrokenPairs:
        def get(self, _name):
            return None

        def items(self):
            return 42

    assert ts._trend_header_value(_BrokenPairs(), "Content-Length") is None


# ---------------------------------------------------------------------------
# _check_trend_header_size: the live plain-dict call site
# ---------------------------------------------------------------------------


def test_size_precheck_rejects_lowercase_dict_from_simple_namespace() -> None:
    """Line-744 shape: ``SimpleNamespace(headers=dict(hresp.headers.items()))``."""
    oversized = SimpleNamespace(
        headers={"content-length": str(ts._MAX_TREND_RESPONSE_BYTES + 1)}
    )
    with pytest.raises(ValueError, match="exceeds size limit"):
        ts._check_trend_header_size(oversized)


def test_size_precheck_allows_lowercase_dict_within_limit() -> None:
    within = SimpleNamespace(headers={"content-length": "16"})
    ts._check_trend_header_size(within)


def test_size_precheck_ignores_bool_and_unparsable_values() -> None:
    ts._check_trend_header_size(SimpleNamespace(headers={"content-length": True}))
    ts._check_trend_header_size(SimpleNamespace(headers={"content-length": "not-a-number"}))
    ts._check_trend_header_size(SimpleNamespace(headers={"content-length": "-5"}))


def test_size_precheck_honours_explicit_max_bytes() -> None:
    """The bound is ``declared > max_bytes``: exactly at the limit is allowed."""
    at_limit = SimpleNamespace(headers={"content-length": "10"})
    ts._check_trend_header_size(at_limit, max_bytes=10)

    over_limit = SimpleNamespace(headers={"content-length": "11"})
    with pytest.raises(ValueError, match="exceeds size limit"):
        ts._check_trend_header_size(over_limit, max_bytes=10)


# ---------------------------------------------------------------------------
# _pinned_http_get: the pre-check must run before the body is streamed
# ---------------------------------------------------------------------------


def test_pinned_http_get_rejects_oversized_declared_length_before_body_read() -> None:
    """The guard must fire on the raw lowercase headers, not after buffering."""
    stream = _FakeStreamResponse(
        200,
        httpx.Headers({"Content-Length": str(ts._MAX_TREND_RESPONSE_BYTES + 1)}),
        body=b"x" * 256,
    )
    transport_patch, client_patch = _pin_patched(stream)
    with transport_patch, client_patch:
        with pytest.raises(ValueError, match="exceeds size limit"):
            ts._pinned_http_get(
                "https://api.example.com/doc",
                headers={},
                params=None,
                timeout_pair=(1.0, 2.0),
            )

    assert stream.iter_bytes_calls == 0


def test_pinned_http_get_accepts_within_limit_and_keeps_case_insensitive_headers() -> None:
    body = b'{"status": "ok"}'
    stream = _FakeStreamResponse(
        200,
        httpx.Headers({"Content-Length": str(len(body)), "Content-Type": "application/json"}),
        body=body,
    )
    transport_patch, client_patch = _pin_patched(stream)
    with transport_patch, client_patch:
        response = ts._pinned_http_get(
            "https://api.example.com/doc",
            headers={},
            params=None,
            timeout_pair=(1.0, 2.0),
        )

    assert response.status_code == 200
    assert response.content == body
    assert response.headers.get("Content-Length") == str(len(body))
    assert ts._trend_header_value(response.headers, "Content-Length") == str(len(body))


# ---------------------------------------------------------------------------
# Redirect Location lookup uses the same case-insensitive accessor
# ---------------------------------------------------------------------------


def test_redirect_location_from_plain_lowercase_dict_is_followed() -> None:
    """A session double that exposes a plain lowercase dict must still redirect."""
    redirect = requests.Response()
    redirect.status_code = 302
    redirect.url = "https://api.example.com/doc"
    redirect.headers = {"location": "/moved"}  # deliberately a plain dict
    final = requests.Response()
    final.status_code = 200
    final.url = "https://api.example.com/moved"
    final._content = b"{}"

    session = MagicMock()
    session.get.side_effect = [redirect, final]

    with (
        patch.object(ts, "_get_trend_session", return_value=session),
        patch.object(ts, "_validate_public_http_url", side_effect=lambda url, **_kw: url),
    ):
        response = ts._trend_get_with_safe_redirects("https://api.example.com/doc", headers={})

    assert response is final
