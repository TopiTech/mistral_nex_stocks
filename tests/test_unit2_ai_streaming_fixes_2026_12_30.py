"""Regression tests for Unit 2 (Mistral 429/5xx tier classification & OpenAI stream deadline)."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from services import ai_service, openai_service


@pytest.mark.parametrize(
    "status_code,err_payload,exc",
    [
        (
            429,
            {
                "error": {
                    "type": "service_tier_capacity_exceeded",
                    "code": "3505",
                    "message": "Service tier capacity exceeded for this model.",
                }
            },
            Exception("429 service tier capacity exceeded"),
        ),
        (
            0,
            {
                "error": {
                    "type": "service_tier_capacity_exceeded",
                    "message": "Service tier capacity exceeded for this model.",
                }
            },
            None,
        ),
        (
            503,
            {"error": {"type": "server_error", "message": "Upstream service tier unavailable"}},
            Exception("503 upstream service tier unavailable"),
        ),
        (
            401,
            {"error": {"type": "unauthorized", "message": "Invalid tier token"}},
            Exception("401 unauthorized"),
        ),
    ],
)
def test_mistral_tier_restriction_excludes_capacity_429_401_and_5xx(
    status_code: int,
    err_payload: dict,
    exc: BaseException | None,
) -> None:
    """FIX-03: 429 capacity errors, 401, and 5xx mentioning 'tier' must not be treated as 403 Free Tier restriction."""
    assert (
        ai_service._is_mistral_tier_restriction_error(
            exc=exc, err_payload=err_payload, status_code=status_code
        )
        is False
    )


def test_mistral_tier_restriction_still_detects_real_403_and_tier_restricted() -> None:
    """FIX-03: Genuine 403 / model_access_restricted / tier_restricted errors remain classified as tier restrictions."""
    assert ai_service._is_mistral_tier_restriction_error(status_code=403) is True
    assert (
        ai_service._is_mistral_tier_restriction_error(
            err_payload={
                "error": {
                    "type": "model_access_restricted",
                    "message": "Model not allowed on free tier",
                }
            },
            status_code=400,
        )
        is True
    )


def test_openai_stream_enforces_total_wall_clock_deadline() -> None:
    """FIX-04: Slow-trickle OpenAI SSE streams must abort with 504 when total duration deadline expires."""
    fake_stream = MagicMock()
    fake_stream.status_code = 200
    fake_stream.headers = {"content-type": "text/event-stream"}

    @contextmanager
    def _fake_stream_ctx(*_args, **_kwargs):
        yield fake_stream

    fake_client = MagicMock()
    fake_client.stream.side_effect = _fake_stream_ctx

    # First monotonic() call sets _stream_deadline (t=100 -> deadline=280);
    # first loop check returns t=1000 (> deadline) to trigger timeout immediately.
    mono_values = iter([100.0, 1000.0, 1000.0, 1000.0])

    def _fake_monotonic() -> float:
        try:
            return next(mono_values)
        except StopIteration:
            return 1000.0

    with (
        patch.object(openai_service, "get_openai_base_url", return_value="https://api.example.com/v1"),
        patch.object(openai_service, "get_openai_model", return_value="gpt-4o-mini"),
        patch.object(openai_service, "validate_outbound_base_url", return_value=(True, "")),
        patch.object(openai_service, "_get_openai_client", return_value=fake_client),
        patch.object(openai_service, "_iter_bounded_sse_lines", return_value=iter([": keep-alive", ": keep-alive"])),
        patch.object(openai_service.time, "monotonic", side_effect=_fake_monotonic),
        patch.object(
            openai_service.app_state.market,
            "enter_circuit_call",
            return_value=(True, False, None),
        ),
    ):
        events = list(
            openai_service.stream_openai_chat(
                "sk-test-key-1234567890",
                [{"role": "user", "content": "hi"}],
            )
        )

    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert events[0]["status_code"] == 504
    assert "タイムアウト" in events[0]["message"]
