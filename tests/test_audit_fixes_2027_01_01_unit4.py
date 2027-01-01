"""Regression tests for Unit 4 (API schemas, chat rollback safety)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pydantic import ValidationError

from routes import api_analysis
from schemas.analysis import AIAnalyzeChartImageRequest


def test_chart_image_schema_rejects_trailing_newline_in_data_uri_header() -> None:
    """Data URI regex must use fullmatch so trailing newline in header is rejected."""
    with pytest.raises(ValidationError):
        AIAnalyzeChartImageRequest(
            image="data:image/png;base64\n,iVBORw0KGgo=",
            symbol="AAPL",
            market="us",
        )


def test_rollback_chat_user_message_swallows_sqlite_error_safely() -> None:
    """_rollback_chat_user_message must never raise and mask the primary LLM error."""
    with patch.object(
        api_analysis.app_state.ai.chat_history,
        "pop_last_user_message_if_matches",
        side_effect=RuntimeError("sqlite locked"),
    ):
        # Must not raise
        api_analysis._rollback_chat_user_message("AAPL", "hello")
