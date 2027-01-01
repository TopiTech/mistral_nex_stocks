"""資格情報管理。`routes.api_system` からの純粋な移動。

`save_api_credentials` / `get_custom_ai_prompt` /
`get_api_credential_state` / `clear_api_credentials` はテストで
`patch(\"routes.api_system.X\")` されるため、呼び出し時に
`routes.api_system` 属性として解決する。
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

import httpx
from flask import current_app, g, request

from constants import AGENT_ID_RE
from error_codes import ErrorCode
from mistral_compat import HAS_AGENTS_SDK, load_sdk_agent, mistral_agents
from route_helpers import (
    _parse_credentials_save_request,
    openai_base_url_error_response,
    rate_limit,
    sanitize_client_upstream_text,
    sanitize_upstream_log_message,
)
from routes.system.blueprint import _api_system_module, api_system_bp
from routes.system.guards import PUBLIC_SAFE_CREDENTIAL_KEYS
from schemas.config import (
    normalize_openai_base_url_for_compare,
    validate_openai_base_url_setting,
)
from utils.env_helpers import _env_bool
from utils.networking import (
    check_admin_token,
    is_allowed_trusted_origin,
    require_trusted_or_admin,
)
from utils.stock_payload import error_response, ok_response
from utils.text_utils import (
    _parse_json_request,
    _parse_optional_json_request,
    _short_text,
    _token_fingerprint,
)

logger = logging.getLogger(__name__)


def _invalidate_ai_caches_on_credential_change() -> None:
    """Clear shared AI result caches when credentials, model, or provider mode change."""
    try:
        from routes.api_analysis import invalidate_news_caches

        invalidate_news_caches()
    except Exception as exc:
        # Best-effort cache invalidation must not block credential saving, but
        # a silent failure would leave stale AI answers keyed to old credentials.
        logger.warning("News cache invalidation after credential change failed: %s", type(exc).__name__)
    try:
        from routes.stocks.ai_portfolio import invalidate_all_ai_portfolio_caches

        invalidate_all_ai_portfolio_caches()
    except Exception as exc:
        logger.warning(
            "AI portfolio cache invalidation after credential change failed: %s",
            type(exc).__name__,
        )
    try:
        from routes.api_analysis import invalidate_chat_analyze_caches

        invalidate_chat_analyze_caches()
    except Exception as exc:
        logger.warning(
            "Chat/analyze cache invalidation after credential change failed: %s",
            type(exc).__name__,
        )


def _build_safe_credentials_response() -> dict[str, Any]:
    """Build the public-safe credential state payload.

    R4 (ROUTE-3): explicitly enumerate allowed fields instead of spreading
    the full get_api_credential_state() dict, so that any future internal-only
    fields added to the state function are not automatically exposed in the
    API response across GET, POST, or DELETE.
    """
    _state = _api_system_module().get_api_credential_state()
    state: dict[str, Any] = {
        k: _state[k] for k in PUBLIC_SAFE_CREDENTIAL_KEYS if k in _state
    }
    state["custom_ai_prompt"] = _api_system_module().get_custom_ai_prompt()
    from config_utils import get_model_catalog, resolve_model_target
    from credential_manager import get_model_badge

    # Agents API / SDK: if an agent_id is set, the remote agent fixes the model; otherwise models are selectable.
    state["available_models"] = (
        [] if (state.get("api_mode") == "agents" and state.get("agent_id")) else get_model_catalog()
    )
    state["model_badge"] = get_model_badge()
    configured_model_str = str(state.get("mistral_model") or "")
    resolved_info = resolve_model_target(configured_model_str)
    state["model_label"] = (
        str(resolved_info.get("label", configured_model_str))
        if resolved_info
        else configured_model_str
    )
    if state.get("ai_provider") == "openai_compatible":
        cur_openai_model = str(state.get("openai_model") or "gpt-4o-mini")
        state["model_label"] = f"OpenAI互換 (Beta): {cur_openai_model}"
        state["model_badge"] = f"[Beta] {cur_openai_model}"
    elif state.get("api_mode") == "agents":
        if state.get("agent_id"):
            state["model_label"] = f"Agents API (ID: {state.get('agent_id')})"
        else:
            cur_label = state.get("model_label") or "Mistral Small 4"
            state["model_label"] = f"Agents SDK ({cur_label})"
    elif state.get("preview_mode"):
        state["model_label"] = "プレビューモード"
    return state


@api_system_bp.route("/api/credentials", methods=["GET", "POST", "DELETE", "OPTIONS"])
@rate_limit(max_requests=30, window_seconds=60)
def api_credentials():
    """Handles API credential retrieval, updating, and removal.

    Personal / local-first defaults:
      * localhost + CSRF (+ trusted Origin on writes) is enough for GET/POST/DELETE.

    Hardened remote mode:
      * When ``MNS_ALLOW_REMOTE_API`` is enabled, ``MNS_ADMIN_TOKEN`` is mandatory
        for all methods. Without it the endpoint fails closed (503) so a
        misconfigured remote deployment cannot silently expose or mutate keys.
      * When an admin token IS configured (even in local mode), every method must
        present a matching ``X-MNS-Admin-Token`` header (constant-time compare).
        The first-party browser UI does not send this header, so leave
        ``MNS_ADMIN_TOKEN`` unset for personal localhost use. Configure the
        token only for reverse-proxy / remote deployments that can supply it.
    """
    if request.method == "OPTIONS":
        return ok_response()

    admin_token = os.environ.get("MNS_ADMIN_TOKEN", "").strip()
    allow_remote = _env_bool("MNS_ALLOW_REMOTE_API")
    provided_token = request.headers.get("X-MNS-Admin-Token", "").strip()

    # Fail closed: remote deployments must configure an admin token before any
    # credential endpoint is usable. 413464a: normalize to typed 403 envelope
    # so anonymous probing cannot distinguish "remote without token"
    # (former 503) from "invalid token" (403). Bootstrap still hard-fails
    # with RuntimeError FATAL for the same misconfiguration.
    if allow_remote and len(admin_token) < 32:
        current_app.logger.error(
            "Credentials access denied id=%s reason=admin_token_required_for_remote remote=%s",
            getattr(g, "request_id", "-"),
            request.remote_addr,
        )
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": "admin token required for remote mode"},
            status_code=403,
        )

    # When an admin token is configured, every credentials request must present it.
    # Local personal use typically leaves MNS_ADMIN_TOKEN unset so the existing
    # setup/settings UI continues to work with CSRF + local-origin only.
    if admin_token and not check_admin_token(provided_token):
        current_app.logger.warning(
            "Credentials access denied id=%s reason=invalid_admin_token remote=%s",
            getattr(g, "request_id", "-"),
            request.remote_addr,
        )
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": "invalid admin token"},
            status_code=403,
        )

    # Use the same deployment-aware gate as the other protected APIs.  Remote
    # mode is authenticated by the mandatory admin token; local mode retains
    # loopback plus trusted-Origin protection for writes.
    ok, reason = require_trusted_or_admin(
        request, require_origin=request.method in ("POST", "DELETE")
    )
    if not ok:
        current_app.logger.warning(
            "Credentials access denied id=%s reason=%s remote=%s",
            getattr(g, "request_id", "-"),
            reason,
            request.remote_addr,
        )
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    # R4 (ROUTE-3): GET reveals credential state, so apply a lenient Origin
    # check on top of the loopback gate. A present Origin must be trusted
    # (blocks cross-origin probing / CSRF-style reads), while a missing Origin
    # is allowed because same-origin browser GETs do not send an Origin header
    # and the loopback check above already restricts the caller.  In remote
    # mode the mandatory admin token is the credential and the local browser
    # Origin allow-list must not be applied (mirrors require_trusted_or_admin).
    if (
        request.method == "GET"
        and not (allow_remote and _env_bool("MNS_PROXY_FIX"))
        and request.headers.get("Origin")
        and not is_allowed_trusted_origin(request)
    ):
        current_app.logger.warning(
            "Credentials GET denied id=%s reason=untrusted_origin remote=%s",
            getattr(g, "request_id", "-"),
            request.remote_addr,
        )
        return error_response(
            ErrorCode.FORBIDDEN, details={"reason": "untrusted origin"}, status_code=403
        )

    if request.method == "GET":
        current_app.logger.info("Credentials state requested id=%s", getattr(g, "request_id", "-"))
        return ok_response(_build_safe_credentials_response())

    if request.method == "DELETE":
        try:
            failed_keys = _api_system_module().clear_api_credentials()
        except RuntimeError:
            current_app.logger.warning(
                "Credentials clear failed id=%s reason=config_unreadable",
                getattr(g, "request_id", "-"),
            )
            return error_response(
                ErrorCode.CONFIG_ERROR,
                status_code=503,
                details={
                    "reason": "設定ファイルを一時的に読み込めないため資格情報を削除できません。再試行してください。"
                },
            )
        _invalidate_ai_caches_on_credential_change()
        safe_state = _build_safe_credentials_response()
        if failed_keys:
            current_app.logger.warning(
                "Credentials cleared but failed to remove from OS Keyring for: %s, id=%s",
                failed_keys,
                getattr(g, "request_id", "-"),
            )
            # Partial deletion is a real failure: config may be cleared while
            # OS keyring still holds secrets. Use a non-2xx status so clients
            # do not treat logout as success.
            return error_response(
                ErrorCode.SYSTEM_ERROR,
                details={
                    "reason": "設定ファイルから資格情報を削除しましたが、OSのセキュアストア（Keyring）からの削除に一部失敗しました。",
                    "failed_keys": failed_keys,
                    **safe_state,
                },
                status_code=500,
            )
        current_app.logger.info("Credentials cleared id=%s", getattr(g, "request_id", "-"))
        return ok_response(safe_state)

    data = _parse_json_request()
    if data is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    # Boundary validation lives in ``schemas.CredentialsSaveRequest`` (via
    # ``route_helpers._parse_credentials_save_request``); the parsed values
    # below are the normalized ones the old inline checks produced.
    # Server-state-dependent rules (Agents-mode gating, model catalog
    # resolution) stay here in the route.
    parsed_creds, creds_error = _parse_credentials_save_request(data)
    if creds_error:
        return creds_error
    if parsed_creds is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    mistral_api_key = parsed_creds.mistral_api_key
    openai_api_key = parsed_creds.openai_api_key
    langsearch_api_key = parsed_creds.langsearch_api_key
    tavily_api_key = parsed_creds.tavily_api_key
    alphavantage_api_key = parsed_creds.alphavantage_api_key
    prompt_value = parsed_creds.custom_ai_prompt
    target_api_mode = parsed_creds.mistral_api_mode
    target_agent_id = parsed_creds.mistral_agent_id
    target_preview = parsed_creds.preview_mode
    has_prompt_update = "custom_ai_prompt" in data

    try:
        # --- API mode (chat / agents) / agent id / preview mode ---------------
        from credential_manager import get_agent_id, get_ai_provider, get_api_mode

        effective_api_mode = target_api_mode or get_api_mode()
        effective_agent_id = target_agent_id if target_agent_id is not None else get_agent_id()
        # Agents API / SDK: Agent ID is optional (Agents SDK runs local autonomous
        # agents by default). If an explicit remote agent_id is configured, the model
        # is fixed in Mistral Console, disallowing model changes.
        if effective_api_mode == "agents" and effective_agent_id and data.get("mistral_model") is not None:
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={
                    "fields": ["mistral_model"],
                    "reason": "Agents APIではモデルはMistral側のコンソールで指定するため、デプロイ済みAgent ID指定時はアプリ側では変更できません",
                },
                status_code=400,
            )

        # Validate the requested model before starting the single settings
        # transaction below.  Do not call set_model_name() here: doing so
        # would commit the model even if credential/prompt persistence fails.
        target_model_name: str | None = None
        model_str = parsed_creds.mistral_model
        if model_str is not None:
            from config_utils import (
                MISTRAL_LEGACY_ALIASES,
                MISTRAL_SUPPORTED_MODELS,
                resolve_model_target,
            )

            resolved_model = resolve_model_target(model_str)
            if (
                not resolved_model
                and model_str not in MISTRAL_SUPPORTED_MODELS
                and model_str not in MISTRAL_LEGACY_ALIASES
            ):
                return error_response(
                    ErrorCode.INVALID_INPUT,
                    details={"reason": f"未対応のMistralモデルです: {_short_text(model_str, limit=80)}"},
                    status_code=400,
                )
            target_model_name = str(
                resolved_model.get("name", model_str) if resolved_model else model_str
            )

        # --- AI provider / OpenAI compatible settings --------------------------
        # (shape validation lives in the schema; normalized targets below)
        target_provider = parsed_creds.ai_provider
        target_openai_url = parsed_creds.openai_base_url
        target_openai_model = parsed_creds.openai_model
        target_openai_emb_model = parsed_creds.openai_embeddings_model

        if target_openai_url is not None and target_openai_url != "":
            validated_url, url_err = validate_openai_base_url_setting(target_openai_url)
            if url_err is not None:
                url_resp = openai_base_url_error_response(url_err)
                if url_resp is not None:
                    return url_resp
                return error_response(
                    ErrorCode.INVALID_INPUT,
                    details={"fields": ["openai_base_url"], "reason": "openai_base_url の形式が不正です"},
                    status_code=400,
                )
            target_openai_url = validated_url

        has_credentials_update = (
            mistral_api_key is not None
            or openai_api_key is not None
            or langsearch_api_key is not None
            or tavily_api_key is not None
            or alphavantage_api_key is not None
        )
        has_mode_update = (
            target_api_mode is not None
            or target_agent_id is not None
            or target_preview is not None
            or target_provider is not None
            or target_openai_url is not None
            or target_openai_model is not None
            or target_openai_emb_model is not None
        )
        if (
            has_credentials_update
            or has_prompt_update
            or target_model_name is not None
            or has_mode_update
        ):
            _api_system_module().save_api_credentials(
                mistral_api_key=mistral_api_key,
                openai_api_key=openai_api_key,
                langsearch_api_key=langsearch_api_key,
                tavily_api_key=tavily_api_key,
                alphavantage_api_key=alphavantage_api_key,
                custom_ai_prompt=prompt_value if has_prompt_update else None,
                update_custom_ai_prompt=has_prompt_update,
                mistral_model=target_model_name,
                api_mode=target_api_mode,
                agent_id=target_agent_id,
                preview_mode=target_preview,
                ai_provider=target_provider,
                openai_base_url=target_openai_url,
                openai_model=target_openai_model,
                openai_embeddings_model=target_openai_emb_model,
            )
            _invalidate_ai_caches_on_credential_change()
    except RuntimeError as exc:
        current_app.logger.warning(
            "Credentials save failed id=%s reason=secure_storage_failure",
            getattr(g, "request_id", "-"),
        )
        exc_msg = str(exc)
        if "MNS_EPHEMERAL_FALLBACK" in exc_msg or "keyring" in exc_msg or "DPAPI" in exc_msg:
            reason_msg = "セキュアストレージ (keyring/DPAPI) が利用できません。ヘッドレス環境やDocker環境の場合は、環境変数 MNS_EPHEMERAL_FALLBACK=1 を設定して再起動してください。"
        else:
            reason_msg = "設定の保存に失敗しました。再試行してください。"
        return error_response(
            ErrorCode.CONFIG_ERROR,
            status_code=500,
            details={"reason": reason_msg},
        )

    logged_provider = target_provider or get_ai_provider()
    logged_model = (
        target_model_name
        or target_openai_model
        or data.get("mistral_model")
        or data.get("openai_model")
        or "-"
    )
    current_app.logger.info(
        "Credentials/Settings saved id=%s provider=%s mistral=%s openai=%s langsearch=%s tavily=%s alpha=%s custom_prompt_len=%d model=%s",
        getattr(g, "request_id", "-"),
        logged_provider,
        _token_fingerprint(mistral_api_key),
        _token_fingerprint(openai_api_key),
        _token_fingerprint(langsearch_api_key),
        _token_fingerprint(tavily_api_key),
        _token_fingerprint(alphavantage_api_key),
        len(str(data.get("custom_ai_prompt") or "")),
        logged_model,
    )
    return ok_response(_build_safe_credentials_response())


@api_system_bp.route("/api/credentials/verify", methods=["POST", "OPTIONS"])
@rate_limit(max_requests=20, window_seconds=60)
def api_credentials_verify():
    """Verify Mistral API key and query available models and tier status."""
    if request.method == "OPTIONS":
        return ok_response()

    ok, reason = require_trusted_or_admin(request, require_origin=True)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    data = _parse_optional_json_request()
    if data is None:
        return error_response(
            ErrorCode.MALFORMED_INPUT,
            details={"reason": "JSON形式が不正です"},
            status_code=400,
        )
    raw_provider = (
        data["ai_provider"]
        if "ai_provider" in data and data["ai_provider"] is not None
        else data.get("target_provider")
    )
    if raw_provider is not None and not isinstance(raw_provider, str):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "ai_provider must be a string", "fields": ["ai_provider"]},
            status_code=400,
        )
    target_provider = raw_provider.strip().lower() if isinstance(raw_provider, str) else ""
    if target_provider and target_provider not in ("mistral", "openai_compatible"):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "ai_provider は mistral または openai_compatible を指定してください",
                "fields": ["ai_provider"],
            },
            status_code=400,
        )
    if not target_provider:
        from credential_manager import get_ai_provider

        target_provider = get_ai_provider()

    if target_provider == "openai_compatible":
        from credential_manager import (
            get_openai_api_key,
            get_openai_base_url,
            is_preview_api_key,
        )
        from services.openai_service import verify_openai_connection

        raw_openai_key = (
            data["openai_api_key"]
            if "openai_api_key" in data and data["openai_api_key"] is not None
            else data.get("api_key")
        )
        if raw_openai_key is not None and not isinstance(raw_openai_key, str):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "openai_api_key must be a string"},
                status_code=400,
            )

        raw_base_url = (
            data["openai_base_url"]
            if "openai_base_url" in data and data["openai_base_url"] is not None
            else data.get("base_url")
        )
        if raw_base_url is not None and not isinstance(raw_base_url, str):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "openai_base_url must be a string"},
                status_code=400,
            )

        supplied_base_url = ""
        if raw_base_url is not None and raw_base_url.strip():
            validated_url, url_err = validate_openai_base_url_setting(raw_base_url)
            if url_err is not None:
                url_resp = openai_base_url_error_response(url_err)
                if url_resp is not None:
                    return url_resp
                return error_response(
                    ErrorCode.INVALID_INPUT,
                    details={"reason": "openai_base_url の形式が不正です"},
                    status_code=400,
                )
            supplied_base_url = validated_url or ""

        stored_base_url = str(get_openai_base_url() or "").strip()
        base_url = supplied_base_url or stored_base_url
        if base_url and not supplied_base_url:
            validated_stored_url, stored_url_err = validate_openai_base_url_setting(base_url)
            if stored_url_err is not None:
                url_resp = openai_base_url_error_response(stored_url_err)
                if url_resp is not None:
                    return url_resp
                return error_response(
                    ErrorCode.INVALID_INPUT,
                    details={"reason": "openai_base_url の形式が不正です"},
                    status_code=400,
                )
            base_url = validated_stored_url or ""

        supplied_key = raw_openai_key.strip() if raw_openai_key else ""
        if supplied_key and is_preview_api_key(supplied_key):
            supplied_key = ""

        if supplied_key:
            openai_key = supplied_key
        else:
            norm_supplied = (
                normalize_openai_base_url_for_compare(supplied_base_url)
                if supplied_base_url
                else ""
            )
            norm_stored = (
                normalize_openai_base_url_for_compare(stored_base_url)
                if stored_base_url
                else ""
            )
            can_fallback_to_stored_key = not norm_supplied or (
                bool(norm_stored) and norm_supplied == norm_stored
            )
            if can_fallback_to_stored_key:
                stored_key = str(get_openai_api_key() or "").strip()
                openai_key = "" if is_preview_api_key(stored_key) else stored_key
            else:
                openai_key = ""

        res_dict = verify_openai_connection(base_url=base_url, api_key=openai_key)
        if not res_dict.get("ok"):
            # API-9: never forward the raw service dict / unsanitized upstream
            # text through the envelope. Route the message through the shared
            # sanitizer and expose it via the standard details.reason channel
            # (what static/js/setup.js and settings.js read); keep the legacy
            # compat keys as additive extra_fields only.
            fallback_msg = "OpenAI互換APIキーの検証に失敗しました。設定と接続を確認してください。"
            raw_err_text = re.sub(r"<[^>]+>", " ", str(res_dict.get("error") or fallback_msg))
            sanitized_error = sanitize_client_upstream_text(raw_err_text, fallback_msg)
            latency_ms = res_dict.get("latency_ms", 0)
            return error_response(
                ErrorCode.INVALID_API_KEY,
                400,
                message=sanitized_error,
                details={"reason": sanitized_error, "latency_ms": latency_ms},
                extra_fields={
                    "code": "INVALID_API_KEY",
                    "valid": False,
                    "latency_ms": latency_ms,
                },
            )
        return ok_response(res_dict)

    raw_mistral_key = (
        data["mistral_api_key"]
        if "mistral_api_key" in data and data["mistral_api_key"] is not None
        else data.get("api_key")
    )
    if raw_mistral_key is not None and not isinstance(raw_mistral_key, str):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={"reason": "mistral_api_key must be a string"},
            status_code=400,
        )
    api_key = raw_mistral_key.strip() if raw_mistral_key else ""
    if not api_key:
        from credential_manager import get_mistral_api_key

        api_key = get_mistral_api_key()

    if not api_key or not isinstance(api_key, str) or not api_key.strip():
        missing_msg = "Mistral APIキーが指定されていません。"
        return error_response(
            ErrorCode.INVALID_API_KEY,
            400,
            message=missing_msg,
            details={"reason": missing_msg},
            extra_fields={"code": "INVALID_API_KEY", "valid": False},
        )

    api_key = api_key.strip()
    from credential_manager import (
        get_agent_id,
        get_api_mode,
        get_mistral_api_key,
        is_preview_api_key,
    )

    # Validate the request fields BEFORE the preview-mode short-circuit: a
    # malformed mode/agent id must fail with 400 even when the (preview)
    # key would otherwise return 200 valid, so callers never get a success
    # response for an invalid request body.
    requested_mode = data.get("mistral_api_mode")
    if requested_mode is not None and requested_mode not in ("chat", "agents"):
        return error_response(
            ErrorCode.INVALID_INPUT,
            details={
                "reason": "mistral_api_mode は chat または agents を指定してください",
                "fields": ["mistral_api_mode"],
            },
            status_code=400,
        )
    verify_mode = requested_mode if isinstance(requested_mode, str) else get_api_mode()
    raw_agent_id = data.get("mistral_agent_id")
    agent_id = ""
    if verify_mode == "agents":
        if raw_agent_id is not None and not isinstance(raw_agent_id, str):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "mistral_agent_id は文字列で指定してください"},
            )
        agent_id = raw_agent_id.strip() if isinstance(raw_agent_id, str) else ""
        if agent_id and not AGENT_ID_RE.fullmatch(agent_id):
            return error_response(
                ErrorCode.INVALID_INPUT,
                details={"reason": "mistral_agent_id の形式が不正です"},
            )
        if not agent_id:
            agent_id = get_agent_id()

    if is_preview_api_key(api_key):
        return ok_response(
            {
                "valid": True,
                "preview": True,
                "message": "プレビューモードです（APIキー未使用・サンプル出力）。",
            }
        )

    start_mono = time.monotonic()

    def _latency_ms() -> int:
        return max(0, int((time.monotonic() - start_mono) * 1000))

    # P-13: a verify-only key (different from the stored key) must not leave
    # its client pooled forever, but closing a client that concurrent
    # chats/verifies are still using races them. Pooled clients for the stored
    # key are never touched here; the pool owns their lifecycle. In ``finally``
    # a verify-only client is retired via the pool's grace-period queue when
    # the pool owns it, and closed directly only when it is unmanaged.
    stored_mistral_key = str(get_mistral_api_key() or "").strip()
    client: Any = None
    try:
        client = _api_system_module().app_state.ai.get_or_create_mistral_client(api_key)
        if client is None:
            raise RuntimeError("Mistral client could not be initialized")

        if verify_mode == "agents":
            if not agent_id:
                # Agents SDK (mistralai-agents) verification (no deployed agent_id required)
                if not HAS_AGENTS_SDK or mistral_agents is None:
                    sdk_err_msg = "Agents SDK (mistralai-agents) がインストールされていません。"
                    return error_response(
                        ErrorCode.INVALID_API_KEY,
                        400,
                        message=sdk_err_msg,
                        details={"reason": sdk_err_msg},
                        extra_fields={"code": "INVALID_API_KEY", "valid": False},
                    )
                models_response = client.models.list()
                latency_ms = _latency_ms()
                raw_list = getattr(models_response, "data", []) or []
                return ok_response(
                    {
                        "valid": True,
                        "mode": "agents",
                        "agent_name": "Agents SDK Local",
                        "agent_model": "SDK Configured Model",
                        "tier_name": "Agents SDK",
                        "model_count": len(raw_list),
                        "latency_ms": latency_ms,
                        "message": f"Agents SDK 接続成功 (応答: {latency_ms}ms)",
                    }
                )

            agent = None
            beta_api = getattr(client, "beta", None)
            agents_api = getattr(beta_api, "agents", None) if beta_api is not None else None
            get_agent = getattr(agents_api, "get", None) if agents_api is not None else None
            attempted_client = callable(get_agent)
            attempted_sdk = bool(HAS_AGENTS_SDK and mistral_agents is not None)
            last_transient_exc: Exception | None = None

            # Prefer the already-authenticated client: it is the same credential
            # the caller just verified, and it avoids constructing a second SDK
            # client. ``load_sdk_agent`` stays as the fallback for SDK builds
            # that do not expose ``beta.agents``.
            if callable(get_agent):
                try:
                    agent = get_agent(agent_id=agent_id.strip())
                except Exception as client_err:
                    if isinstance(
                        client_err,
                        (httpx.TimeoutException, TimeoutError, httpx.NetworkError, ConnectionError),
                    ):
                        last_transient_exc = client_err
                    current_app.logger.debug(
                        "client.beta.agents.get failed: %s",
                        sanitize_upstream_log_message(client_err),
                    )

            if agent is None and attempted_sdk:
                try:
                    agent = load_sdk_agent(agent_id.strip(), api_key=api_key)
                except Exception as sdk_err:
                    if isinstance(
                        sdk_err,
                        (httpx.TimeoutException, TimeoutError, httpx.NetworkError, ConnectionError),
                    ):
                        last_transient_exc = sdk_err
                    current_app.logger.debug(
                        "load_sdk_agent fallback failed: %s",
                        sanitize_upstream_log_message(sdk_err),
                    )

            if agent is None:
                if not attempted_client and not attempted_sdk:
                    sdk_err_msg = "Agents SDK (mistralai-agents) が現在のSDKでサポートされていません。"
                    return error_response(
                        ErrorCode.INVALID_API_KEY,
                        400,
                        message=sdk_err_msg,
                        details={"reason": sdk_err_msg},
                        extra_fields={"code": "INVALID_API_KEY", "valid": False},
                    )
                if last_transient_exc is not None:
                    raise last_transient_exc
                # Both lookup paths failed. Surface it through the unified
                # envelope instead of retrying the same call a second time.
                raise RuntimeError(f"Agent {agent_id.strip()} could not be retrieved")

            latency_ms = _latency_ms()
            agent_model = getattr(agent, "model", None) if agent else ""
            agent_name = getattr(agent, "name", None) if agent else ""
            return ok_response(
                {
                    "valid": True,
                    "mode": "agents",
                    "agent_name": agent_name if isinstance(agent_name, str) else "",
                    "agent_model": agent_model if isinstance(agent_model, str) else "",
                    "tier_name": "Agents API",
                    "model_count": 1 if agent_model else 0,
                    "latency_ms": latency_ms,
                    "message": f"Agent接続成功 (応答: {latency_ms}ms)",
                }
            )

        models_response = client.models.list()
        latency_ms = _latency_ms()

        model_ids = []
        raw_list = getattr(models_response, "data", []) or []
        for m in raw_list:
            mid = getattr(m, "id", None)
            if isinstance(mid, str):
                model_ids.append(mid)
            elif isinstance(m, dict) and "id" in m:
                model_ids.append(m["id"])

        has_large = any("large" in mid.lower() for mid in model_ids)
        is_free_tier = not has_large

        tier_name = "Paid / Commercial Tier" if has_large else "Free (Experiment) Tier"
        recommended_model = "mistral-medium-2604" if has_large else "mistral-small-2603"
        recommended_label = "Mistral Medium 3.5" if has_large else "Mistral Small 4"

        return ok_response(
            {
                "valid": True,
                "tier": "paid" if has_large else "free",
                "tier_name": tier_name,
                "is_free_tier": is_free_tier,
                "model_count": len(model_ids),
                "accessible_models": model_ids[:30],
                "recommended_model": recommended_model,
                "recommended_label": recommended_label,
                "latency_ms": latency_ms,
                "message": f"接続成功 ({tier_name}) - 推奨モデル: {recommended_label} (応答: {latency_ms}ms)",
            }
        )
    except (httpx.TimeoutException, TimeoutError) as exc:
        latency_ms = _latency_ms()
        current_app.logger.warning(
            "Mistral API key verification timed out error_type=%s", type(exc).__name__
        )
        timeout_msg = (
            "AIサービスの応答がタイムアウトしました。しばらくしてから再試行してください。"
        )
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            504,
            message=timeout_msg,
            details={
                "reason": timeout_msg,
                "latency_ms": latency_ms,
                "error_type": type(exc).__name__,
            },
        )
    except (httpx.NetworkError, ConnectionError) as exc:
        latency_ms = _latency_ms()
        current_app.logger.warning(
            "Mistral API key verification network error error_type=%s", type(exc).__name__
        )
        network_msg = (
            "AIサービスに接続できませんでした。ネットワーク環境またはAPI接続先を確認してください。"
        )
        return error_response(
            ErrorCode.API_SERVICE_ERROR,
            503,
            message=network_msg,
            details={
                "reason": network_msg,
                "latency_ms": latency_ms,
                "error_type": type(exc).__name__,
            },
        )
    except Exception as exc:
        latency_ms = _latency_ms()
        current_app.logger.warning(
            "Mistral API key verification failed error_type=%s", type(exc).__name__
        )
        fail_msg = "APIキーの検証に失敗しました。設定と接続を確認してください。"
        return error_response(
            ErrorCode.INVALID_API_KEY,
            400,
            # Provider exceptions can contain request URLs, account
            # metadata, or credentials. Return a stable,
            # user-actionable message without recording that text.
            message=fail_msg,
            details={"reason": fail_msg, "latency_ms": latency_ms},
            extra_fields={"code": "INVALID_API_KEY", "valid": False, "latency_ms": latency_ms},
        )
    finally:
        # P-13: a verify-only client (key differs from the stored key) must
        # leave the pool without closing a client that another request may
        # already be using. ``retire_mistral_client_if_managed`` removes it
        # from the pool under the pool lock and defers the close until the
        # retirement grace period expires; an already-retired object is left
        # to the caller that retired it. The stored key's pooled client is
        # never touched here. Clients the pool does not own (e.g. test
        # doubles that bypassed the pool) are closed directly as before.
        if client is not None and api_key != stored_mistral_key:
            retired = False
            ai_obj = getattr(_api_system_module().app_state, "ai", None)
            retire_fn = getattr(ai_obj, "retire_mistral_client_if_managed", None)
            if callable(retire_fn):
                try:
                    retired = bool(retire_fn(api_key, client))
                except Exception as retire_exc:
                    current_app.logger.debug(
                        "Failed to retire verify-only Mistral client: %s",
                        sanitize_upstream_log_message(retire_exc),
                    )
            if not retired:
                from ai_state import AIState

                AIState._close_client_safely(client, "verify_mistral")
