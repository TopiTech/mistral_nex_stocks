"""システム系 Blueprint。`routes.api_system` からの純粋な移動。"""

from flask import Blueprint, request

# import_name は原文 (`routes.api_system` の __name__) と同一にする。
# endpoint 名 (`api_system.*`) は第1引数で決まるため URL 契約は不変。
api_system_bp = Blueprint("api_system", "routes.api_system")


@api_system_bp.after_request
def _set_sensitive_no_store_headers(response):
    """Prevent shared/browser caches from storing credential or CSRF token responses."""
    if request.path in ("/api/credentials", "/api/csrf-token"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response
