"""システム系 Blueprint。`routes.api_system` からの純粋な移動。"""

import importlib
import sys
from types import ModuleType

from flask import Blueprint, request

# import_name は原文 (`routes.api_system` の __name__) と同一にする。
# endpoint 名 (`api_system.*`) は第1引数で決まるため URL 契約は不変。
api_system_bp = Blueprint("api_system", "routes.api_system")


def _api_system_module() -> ModuleType:
    """Lazily resolve ``routes.api_system`` to break import-time cycles.

    Tests monkeypatch attributes on ``routes.api_system``; resolving via
    ``sys.modules`` preserves patch visibility while allowing submodules
    under ``routes.system`` to be imported in any order.
    """
    mod = sys.modules.get("routes.api_system")
    if mod is not None:
        return mod
    return importlib.import_module("routes.api_system")


@api_system_bp.after_request
def _set_sensitive_no_store_headers(response):
    """Prevent shared/browser caches from storing sensitive system responses."""
    if request.path in (
        "/api/credentials",
        "/api/credentials/verify",
        "/api/csrf-token",
        "/api/health",
        "/api/metrics",
        "/api/cache-stats",
        "/api/system/ai-usage",
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response
