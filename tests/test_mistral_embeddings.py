"""
Unit tests for Mistral Embeddings API integration (services/embeddings_service.py).
"""

import logging
from unittest.mock import MagicMock, patch

import pytest

from services.embeddings_service import (
    _EMBEDDINGS_CACHE,
    cosine_similarity,
    get_mistral_embedding,
    get_mistral_embeddings_batch,
    rank_news_by_semantic_relevance,
)


def test_cosine_similarity():
    """Verify cosine similarity calculation."""
    vec_a = [1.0, 0.0, 0.0]
    vec_b = [1.0, 0.0, 0.0]
    assert cosine_similarity(vec_a, vec_b) == 1.0

    vec_c = [0.0, 1.0, 0.0]
    assert cosine_similarity(vec_a, vec_c) == 0.0

    vec_d = [-1.0, 0.0, 0.0]
    assert pytest.approx(cosine_similarity(vec_a, vec_d)) == -1.0


@patch("mistral_compat.Mistral")
def test_get_mistral_embedding_and_cache(mock_mistral_cls):
    """Verify get_mistral_embedding calls mistral-embed and stores result in cache."""
    mock_instance = MagicMock()
    mock_mistral_cls.return_value = mock_instance

    mock_resp = MagicMock()
    mock_resp.data = [MagicMock(embedding=[0.1, 0.2, 0.3])]
    mock_instance.embeddings.create.return_value = mock_resp

    _EMBEDDINGS_CACHE.clear()

    res = get_mistral_embedding("AI hardware market overview", "test-key")
    assert res == [0.1, 0.2, 0.3]
    assert len(_EMBEDDINGS_CACHE) == 1

    # Second call hits cache (no new API call)
    res2 = get_mistral_embedding("AI hardware market overview", "test-key")
    assert res2 == [0.1, 0.2, 0.3]
    assert mock_instance.embeddings.create.call_count == 1


def test_batch_embedding_failure_redacts_provider_diagnostics(caplog):
    """SDK error text must not expose a key through the embedding worker log."""
    secret = "mistral-embedding-key-must-not-leak"

    class ProviderError(RuntimeError):
        status_code = "503"

    mock_client = MagicMock()
    mock_client.embeddings.create.side_effect = ProviderError(secret)
    _EMBEDDINGS_CACHE.clear()

    with (
        patch("services.embeddings_service._get_client", return_value=mock_client),
        patch("app_state.app_state.market.is_circuit_open", return_value=False),
        patch("app_state.app_state.market.report_circuit_result"),
        caplog.at_level(logging.WARNING, logger="services.embeddings_service"),
    ):
        result = get_mistral_embeddings_batch(["unique embedding redaction input"], "test-key")

    assert result == [None]
    assert secret not in caplog.text
    assert "status=503" in caplog.text


@pytest.mark.parametrize("bad_status", [float("inf"), float("-inf"), float("nan"), 10**400])
def test_batch_embedding_nonfinite_status_does_not_escape(bad_status):
    """A provider exception's malformed status must not break error handling.

    ``int(float("inf"))`` raises ``OverflowError``; a huge integer such as
    ``10**400`` is already an integer and simply is not an HTTP status. Both
    must stay non-throwing so a malformed status degrades to unknown.
    """

    class ProviderError(RuntimeError):
        status_code = bad_status

    mock_client = MagicMock()
    mock_client.embeddings.create.side_effect = ProviderError("provider failure")
    _EMBEDDINGS_CACHE.clear()

    with (
        patch("services.embeddings_service._get_client", return_value=mock_client),
        patch("app_state.app_state.market.is_circuit_open", return_value=False),
        patch("app_state.app_state.market.report_circuit_result"),
    ):
        result = get_mistral_embeddings_batch(
            [f"unique nonfinite status {bad_status!r}"], "test-key"
        )

    assert result == [None]


@pytest.mark.parametrize("bad_status", [float("inf"), float("-inf"), float("nan"), 10**400])
def test_batch_embedding_nonfinite_response_status_does_not_escape(bad_status):
    """The response-attached status is normalized with the same boundary."""

    class ProviderError(RuntimeError):
        status_code = 0

    mock_client = MagicMock()
    exc = ProviderError("provider failure")
    exc.response = type("Response", (), {"status_code": bad_status})()
    mock_client.embeddings.create.side_effect = exc
    _EMBEDDINGS_CACHE.clear()

    with (
        patch("services.embeddings_service._get_client", return_value=mock_client),
        patch("app_state.app_state.market.is_circuit_open", return_value=False),
        patch("app_state.app_state.market.report_circuit_result"),
    ):
        result = get_mistral_embeddings_batch(
            [f"unique nonfinite response status {bad_status!r}"], "test-key"
        )

    assert result == [None]


@patch("services.embeddings_service.get_mistral_embeddings_batch")
@patch("services.embeddings_service.get_mistral_embedding")
def test_rank_news_by_semantic_relevance(mock_get_emb, mock_get_emb_batch):
    """Verify semantic news ranking orders articles by cosine similarity score."""

    def emb_for_text(text):
        if "半導体" in text:
            return [1.0, 0.0, 0.0]
        if "チップ" in text or "GPU" in text:
            return [0.9, 0.1, 0.0]
        if "飲食" in text or "カフェ" in text:
            return [0.0, 1.0, 0.0]
        return [0.1, 0.1, 0.1]

    mock_get_emb.side_effect = lambda text, key: emb_for_text(text)
    mock_get_emb_batch.side_effect = lambda texts, key: [
        emb_for_text(text) for text in texts
    ]

    news = [
        {"title": "新しいカフェがオープン", "snippet": "飲食業界の動向"},
        {"title": "最新GPUチップが発売", "snippet": "次世代AI半導体市場が急伸"},
        {"title": "天候不順による影響", "snippet": "農作物の価格変動"},
    ]

    ranked = rank_news_by_semantic_relevance(news, "半導体 GPU", "test-key")
    assert len(ranked) == 3
    assert ranked[0]["title"] == "最新GPUチップが発売"
    assert ranked[0]["semantic_score"] > ranked[1]["semantic_score"]
    # Production uses the batch dependency; the per-article helper must not be
    # called for articles (only for the query vector).
    mock_get_emb_batch.assert_called_once()
    article_texts = mock_get_emb_batch.call_args.args[0]
    assert len(article_texts) == 3
    assert mock_get_emb.call_count == 1
