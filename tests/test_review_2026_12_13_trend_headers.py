"""Regression tests: pinned trend responses must expose case-insensitive headers.

``httpx.Headers`` lowercases every header name.  ``_PinnedTrendResponse`` used to
store ``dict(hresp.headers.items())``, so every lookup with a capitalised name
returned ``None``:

* ``get("Location")`` in ``_trend_get_with_safe_redirects`` was always ``None``,
  so a pinned redirect raised ``ValueError("Trend redirect missing Location
  header")`` even though the header was present.
* ``get("Content-Length")`` in ``_check_trend_header_size`` never matched, so the
  declared-size pre-check was inert.

``requests.Response.headers`` (the contract the wrapper documents) is
case-insensitive, so the wrapper now stores a ``CaseInsensitiveDict``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
import requests

import trend_sources as ts


class _FakeStreamResponse:
    """Minimal stand-in for the object ``client.stream()`` yields."""

    def __init__(self, status_code: int, headers, body: bytes = b"") -> None:
        self.status_code = status_code
        self.headers = headers
        self.url = "https://api.example.com/doc"
        self.encoding = "utf-8"
        self._body = body

    def iter_bytes(self):
        if self._body:
            yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeClient:
    """Minimal stand-in for the ``httpx.Client`` context manager."""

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


def test_pinned_response_headers_are_case_insensitive():
    """A lowercase wire spelling must still answer a capitalised lookup."""
    wire_headers = dict(httpx.Headers({"Location": "/next", "Content-Length": "12"}))
    # Guard the premise of the regression: httpx really lowercases the names.
    assert wire_headers == {"location": "/next", "content-length": "12"}

    response = ts._PinnedTrendResponse(
        status_code=302,
        url="https://api.example.com/doc",
        headers=wire_headers,
        content=b"",
    )

    assert response.headers.get("Location") == "/next"
    assert response.headers.get("location") == "/next"
    assert response.headers.get("Content-Length") == "12"
    assert response.headers["content-length"] == "12"
    # Existing mapping-style consumers (``.items()`` / iteration) keep working.
    assert dict(response.headers.items()) == wire_headers
    assert len(response.headers) == 2


def test_pinned_http_get_keeps_headers_case_insensitive():
    """``_pinned_http_get`` must not drop header-name case information."""
    stream = _FakeStreamResponse(
        302,
        httpx.Headers({"Location": "https://api.example.com/moved"}),
    )
    transport_patch, client_patch = _pin_patched(stream)
    with transport_patch, client_patch:
        response = ts._pinned_http_get(
            "https://api.example.com/doc",
            headers={},
            params=None,
            timeout_pair=(1.0, 2.0),
        )

    assert response.status_code == 302
    assert response.headers.get("Location") == "https://api.example.com/moved"


def test_pinned_redirect_with_lowercase_location_is_followed():
    """A pinned 302 carrying ``location`` must be followed, not rejected."""
    redirect = ts._PinnedTrendResponse(
        status_code=302,
        url="https://api.example.com/doc",
        headers={"location": "/moved"},
        content=b"",
    )
    final = ts._PinnedTrendResponse(
        status_code=200,
        url="https://api.example.com/moved",
        headers={"content-type": "application/json"},
        content=json.dumps({"ok": True}).encode("utf-8"),
    )

    with (
        patch.object(ts, "_get_trend_session", return_value=requests.Session()),
        patch.object(ts, "_validate_public_http_url", side_effect=lambda url, **_kw: url),
        patch.object(ts, "_pinned_http_get", side_effect=[redirect, final]) as pinned_get,
    ):
        response = ts._trend_get_with_safe_redirects(
            "https://api.example.com/doc", headers={}
        )

    assert response is final
    assert response.status_code == 200
    # The redirect hop and the followed hop, with the query string dropped.
    assert pinned_get.call_args_list[1].args[0] == "https://api.example.com/moved"
    assert pinned_get.call_args_list[1].kwargs["params"] is None


def test_pinned_redirect_without_location_still_rejected():
    """A redirect with no Location header remains an error (no silent success)."""
    redirect = ts._PinnedTrendResponse(
        status_code=302,
        url="https://api.example.com/doc",
        headers={},
        content=b"",
    )

    with (
        patch.object(ts, "_get_trend_session", return_value=requests.Session()),
        patch.object(ts, "_validate_public_http_url", side_effect=lambda url, **_kw: url),
        patch.object(ts, "_pinned_http_get", return_value=redirect),
    ):
        with pytest.raises(ValueError, match="missing Location"):
            ts._trend_get_with_safe_redirects("https://api.example.com/doc", headers={})


def test_lowercase_content_length_is_enforced():
    """The declared-size guard must read lowercase ``content-length`` names."""
    oversized = ts._PinnedTrendResponse(
        status_code=200,
        url="https://api.example.com/doc",
        headers={"content-length": str(ts._MAX_TREND_RESPONSE_BYTES + 1)},
        content=b"",
    )
    with pytest.raises(ValueError, match="exceeds size limit"):
        ts._check_trend_header_size(oversized)

    within_limit = ts._PinnedTrendResponse(
        status_code=200,
        url="https://api.example.com/doc",
        headers={"content-length": "16"},
        content=b"x" * 16,
    )
    ts._check_trend_header_size(within_limit)


def test_pinned_response_body_read_is_bounded_and_decoded():
    """Case-insensitive headers must not change body reads or decoding."""
    body = b'{"status": "ok"}'
    response = ts._PinnedTrendResponse(
        status_code=200,
        url="https://api.example.com/doc",
        headers={"content-type": "application/json", "content-length": str(len(body))},
        content=body,
    )

    assert ts._read_bounded_trend_bytes(response) == body
    assert response.json() == {"status": "ok"}
    assert response.text == body.decode("utf-8")
