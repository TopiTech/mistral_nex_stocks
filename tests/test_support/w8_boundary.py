"""Shared helpers for w8 cross-layer integration/regression tests.

These helpers keep the new boundary tests focused on observable contracts
(JSON envelope shape, strict JSON wire format, loopback-origin request
plumbing) without duplicating the Flask test-client boilerplate in each file.
"""

from __future__ import annotations

import json
from typing import Any

from error_codes import ErrorCode
from tests.test_support.environment import run_node_script

ORIGIN_HEADERS = {"Origin": "http://localhost:5000"}
LOOPBACK_ENV = {"REMOTE_ADDR": "127.0.0.1"}
ERROR_ENVELOPE_KEYS = frozenset(
    {"ok", "error", "error_flag", "code", "error_code", "message", "details"}
)


def _reject_non_finite_constant(constant: str) -> Any:
    raise ValueError(f"non-standard JSON constant leaked onto the wire: {constant}")


def strict_json(response: Any) -> Any:
    """Parse a Flask response body rejecting NaN/Infinity (what browsers reject)."""
    return json.loads(
        response.get_data(as_text=True),
        parse_constant=_reject_non_finite_constant,
    )


def post_json(
    client: Any,
    path: str,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
    environ_base: dict[str, str] | None = None,
) -> Any:
    """POST a JSON body from loopback with a trusted Origin by default."""
    merged_headers = dict(ORIGIN_HEADERS)
    if headers:
        merged_headers.update(headers)
    merged_env = dict(LOOPBACK_ENV)
    if environ_base:
        merged_env.update(environ_base)
    return client.post(
        path,
        data=json.dumps(payload),
        content_type="application/json",
        headers=merged_headers,
        environ_base=merged_env,
    )


def assert_error_envelope(
    response: Any,
    *,
    status: int,
    error_code: int | ErrorCode | None = None,
) -> dict[str, Any]:
    """Assert the canonical error envelope and return the parsed body."""
    assert response.status_code == status
    assert response.is_json, f"expected JSON error body, got {response.content_type!r}"
    body = strict_json(response)
    assert isinstance(body, dict)
    assert set(body) == ERROR_ENVELOPE_KEYS
    assert body["ok"] is False
    assert body["error_flag"] is True
    assert body["code"] == str(body["error_code"])
    assert body["error"] == body["message"]
    assert isinstance(body["details"], dict)
    if error_code is not None:
        assert body["error_code"] == int(error_code)
    return body


def assert_ok_envelope(response: Any, *, status: int = 200) -> dict[str, Any]:
    """Assert the unified success envelope and return the parsed strict-JSON body."""
    assert response.status_code == status
    assert response.is_json, f"expected JSON success body, got {response.content_type!r}"
    body = strict_json(response)
    assert isinstance(body, dict)
    assert body.get("ok") is True
    assert body.get("success") is True
    return body


def run_node_contract(script: str, *, context: str) -> str:
    """Run a Node.js contract script against the working tree and return stdout."""
    result = run_node_script(script, context=context)
    return result.stdout
