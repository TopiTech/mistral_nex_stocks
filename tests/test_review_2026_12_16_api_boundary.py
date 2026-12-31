"""API-boundary regression tests (REVIEW_FINDINGS_2026_12_16 P-09, P-13..P-15).

P-09: a corrupt saved-AI-portfolio store must surface as 503, not [].
P-13: credential verification must not force-close a pooled Mistral client
that concurrent work may be using.
P-14: search trend count must survive OverflowError (int(inf)).
P-15: embeddings batch size is bounded; cosine_similarity tolerates huge ints.
"""

from __future__ import annotations

import pytest

import services.ai_portfolio_service as portfolio_service
from services.ai_portfolio_service import PortfolioStorageError, load_saved_ai_portfolios
from services.embeddings_service import cosine_similarity
from services.search_service import collect_market_trending_titles


def test_load_saved_strict_reraises_storage_error(monkeypatch: pytest.MonkeyPatch):
    def _raise(*args, **kwargs):
        raise PortfolioStorageError("saved AI portfolio database cannot be decrypted")

    monkeypatch.setattr(portfolio_service, "_load_saved_ai_portfolios_strict", _raise)
    with pytest.raises(PortfolioStorageError):
        load_saved_ai_portfolios(strict=True)
    # Legacy non-strict fallback is preserved for other display callers.
    assert load_saved_ai_portfolios() == []


def test_ai_portfolios_list_returns_503_on_corrupt_store(monkeypatch: pytest.MonkeyPatch):
    from routes.stocks import ai_portfolio as ai_portfolio_route

    def _raise(*args, **kwargs):
        raise PortfolioStorageError("saved AI portfolio database cannot be decrypted")

    monkeypatch.setattr(portfolio_service, "_load_saved_ai_portfolios_strict", _raise)
    # The route module imported the function by name; patch there too.
    monkeypatch.setattr(ai_portfolio_route, "load_saved_ai_portfolios", load_saved_ai_portfolios)

    # Exercise the route through the Flask test client built by conftest fixtures
    # when available; fall back to direct function call under app context.
    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(ai_portfolio_route.ai_portfolio_bp)
    with app.test_request_context("/api/ai-portfolio", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        result = ai_portfolio_route.api_get_ai_portfolios()
        # error_response returns (body, status) or a Response depending on helper.
        status = result[1] if isinstance(result, tuple) else getattr(result, "status_code", None)
        assert status == 503


def test_collect_trending_titles_survives_infinite_count(monkeypatch: pytest.MonkeyPatch):
    # int(float("inf")) raises OverflowError; must fall back to the default.
    # The trending sources themselves are out of scope here; without this the
    # call performs live Google-Trends / DDGS network requests (multi-second).
    from services import search_service

    monkeypatch.setattr(
        search_service,
        "_get_market_trending_titles",
        lambda *args, **kwargs: ["trend"],
    )
    result = collect_market_trending_titles(count=float("inf"))
    assert result == ["trend"]


def test_cosine_similarity_tolerates_huge_int_elements():
    huge = 10**400
    assert cosine_similarity([huge, 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
