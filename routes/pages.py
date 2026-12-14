import os
from pathlib import Path

from flask import (
    Blueprint,
    current_app,
    has_request_context,
    render_template,
    request,
    send_from_directory,
)

from credential_manager import get_api_credential_state, get_model_badge
from schemas.config import TemplateConfigSchema
from utils.env_helpers import _env_bool
from utils.networking import _is_local_request, check_admin_token
from utils.stock_payload import get_default_symbols
from utils.validators import DefaultSymbolsSchema

pages_bp = Blueprint("pages", __name__)


@pages_bp.route("/favicon.ico")
def favicon():
    """favicon.ico の直接参照を許可する"""
    root_favicon = Path(current_app.root_path) / "favicon.ico"
    if root_favicon.exists():
        return send_from_directory(current_app.root_path, "favicon.ico")
    static_folder = current_app.static_folder or str(Path(current_app.root_path) / "static")
    return send_from_directory(static_folder, "favicon.ico")


@pages_bp.route("/.well-known/appspecific/com.chrome.devtools.json")
def chrome_devtools_discovery():
    """Chrome DevTools の自動検出プローブに空のJSON (200 OK) を返す"""
    return current_app.response_class("{}", mimetype="application/json")


def _get_safe_template_context() -> tuple[dict, dict]:
    try:
        safe_symbols = DefaultSymbolsSchema.model_validate(get_default_symbols()).model_dump()
    except Exception as exc:
        current_app.logger.warning("Failed to validate default symbols schema: %s", exc)
        safe_symbols = {"us": [], "jp": [], "idx": []}

    try:
        safe_config = TemplateConfigSchema.model_validate(get_api_credential_state()).model_dump()
    except Exception as exc:
        current_app.logger.warning("Failed to validate app config schema: %s", exc)
        # Historical builder fallback (pinned by
        # tests/test_code_review_goal_fixes_2026.py::test_routes_pages_safe_template_context_error_boundary).
        # Render paths must upgrade it via _template_config_for_render below.
        safe_config = {}

    return safe_symbols, safe_config


def _is_authorized_page_request() -> bool:
    """Return True when HTML templates may embed credential/provider metadata."""
    if not has_request_context():
        return True
    admin_token = os.environ.get("MNS_ADMIN_TOKEN", "").strip()
    allow_remote = _env_bool("MNS_ALLOW_REMOTE_API")
    if allow_remote or admin_token:
        if allow_remote and len(admin_token) < 32:
            return False
        provided = (request.headers.get("X-MNS-Admin-Token") or "").strip()
        return bool(admin_token) and check_admin_token(provided)
    return _is_local_request(request)


def _template_config_for_render(safe_config: dict, *, redacted: bool = False) -> dict:
    """API-8: upgrade the degraded ``{}`` fallback to a typed contract.

    On schema failure the context builder returns ``{}`` (pinned contract);
    templates read ``app_config.*`` directly, so rendering that empty dict
    makes /setup and /settings render "no API key configured" wizards even
    when a key exists. This render-boundary helper supplies the minimum
    template contract plus an additive ``config_error`` (or
    ``config_redacted``) flag — booleans and empty defaults only, no secrets
    or internal endpoints can leak.
    """
    if safe_config and not redacted:
        return safe_config
    fallback = TemplateConfigSchema(
        has_mistral_api_key=False,
        has_langsearch_api_key=False,
        has_tavily_api_key=False,
        has_alphavantage_api_key=False,
        mistral_model="",
        is_ai_technical_lines_eligible=False,
    ).model_dump()
    if redacted:
        fallback["config_redacted"] = True
    else:
        fallback["config_error"] = True
    return fallback


def _page_render_context() -> tuple[dict, dict, str]:
    safe_symbols, safe_config = _get_safe_template_context()
    authorized = _is_authorized_page_request()
    return (
        safe_symbols,
        _template_config_for_render(safe_config, redacted=not authorized),
        get_model_badge() if authorized else "",
    )


@pages_bp.after_request
def _set_page_no_store_headers(response):
    """Prevent shared/browser caches from storing SSR HTML containing CSRF tokens."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@pages_bp.route("/")
@pages_bp.route("/setup")
def setup():
    """セットアップページを表示する"""
    safe_symbols, app_config, model_badge = _page_render_context()
    return render_template(
        "setup.html",
        model_badge=model_badge,
        default_symbols=safe_symbols,
        app_config=app_config,
    )


@pages_bp.route("/main")
def main_page():
    """メインページを表示する"""
    safe_symbols, app_config, model_badge = _page_render_context()
    return render_template(
        "index.html",
        model_badge=model_badge,
        default_symbols=safe_symbols,
        app_config=app_config,
    )


@pages_bp.route("/heatmap")
def heatmap_page():
    """ヒートマップページを表示する"""
    safe_symbols, app_config, model_badge = _page_render_context()
    return render_template(
        "heatmap.html",
        model_badge=model_badge,
        default_symbols=safe_symbols,
        app_config=app_config,
    )


@pages_bp.route("/screener")
def screener_page():
    """簡易スクリーナーページを表示する"""
    safe_symbols, app_config, model_badge = _page_render_context()
    return render_template(
        "screener.html",
        model_badge=model_badge,
        default_symbols=safe_symbols,
        app_config=app_config,
    )


@pages_bp.route("/settings")
def settings_page():
    """設定ページを表示する"""
    safe_symbols, app_config, model_badge = _page_render_context()
    return render_template(
        "settings.html",
        model_badge=model_badge,
        default_symbols=safe_symbols,
        app_config=app_config,
    )


@pages_bp.route("/experimental/orbit")
def experimental_orbit_page():
    """実験的表示モード「Market Observatory」ページを表示する"""
    safe_symbols, app_config, model_badge = _page_render_context()
    return render_template(
        "experimental_orbit.html",
        model_badge=model_badge,
        default_symbols=safe_symbols,
        app_config=app_config,
    )
