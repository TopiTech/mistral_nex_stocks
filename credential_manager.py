"""
認証情報管理モジュール
config_utils.py から抽出した API 鍵・シークレットキー管理関数群
"""
# pylint: disable=missing-function-docstring

import copy
import ipaddress
import logging
import math
import os
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import config_store
import crypto_utils

logger = logging.getLogger(__name__)

KEYRING_SERVICE_NAME = crypto_utils.KEYRING_SERVICE_NAME


def _keyring_available() -> bool:
    """Runtime check for keyring availability (avoids import-time evaluation)."""
    return crypto_utils.KEYRING_AVAILABLE and crypto_utils.keyring is not None


def _keyring() -> Any:
    """Runtime access to keyring module."""
    return crypto_utils.keyring


def _get_api_credentials_blob(cfg=None):
    source = cfg if isinstance(cfg, dict) else config_store.load_config()
    raw = source.get("api_credentials") if isinstance(source, dict) else {}
    return raw if isinstance(raw, dict) else {}


API_MODE_CHAT = "chat"
API_MODE_AGENTS = "agents"
VALID_API_MODES = (API_MODE_CHAT, API_MODE_AGENTS)

PROVIDER_MISTRAL = "mistral"
PROVIDER_OPENAI = "openai_compatible"
VALID_PROVIDERS = (PROVIDER_MISTRAL, PROVIDER_OPENAI)

# Placeholder returned in preview (keyless demo) mode.  It is never sent to
# providers: ai_service detects it and answers with built-in sample output.
PREVIEW_API_KEY = "mns-preview-mode-no-api-key"


def get_ai_provider() -> str:
    """Return the active AI provider ('mistral' or 'openai_compatible')."""
    prov = config_store.load_config().get("ai_provider")
    return prov if prov in VALID_PROVIDERS else PROVIDER_MISTRAL


def is_openai_provider() -> bool:
    """True when OpenAI-compatible API provider is selected."""
    return get_ai_provider() == PROVIDER_OPENAI


def get_openai_base_url() -> str:
    """Return configured OpenAI-compatible base URL (default: https://api.openai.com/v1)."""
    raw = config_store.load_config().get("openai_base_url")
    if not isinstance(raw, str) or not raw.strip():
        return "https://api.openai.com/v1"
    return raw.strip().rstrip("/")


def is_local_openai_base_url(url: str | None = None) -> bool:
    """True if configured or given OpenAI-compatible base URL points to localhost/127.0.0.1/0.0.0.0."""
    if url is None:
        target = get_openai_base_url()
    elif isinstance(url, str):
        target = url.strip()
    else:
        return False
    if not target or not isinstance(target, str):
        return False
    clean_target = target.strip()
    if "://" not in clean_target:
        clean_target = f"http://{clean_target}"
    try:
        parsed = urlsplit(clean_target)
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host in {"localhost", "127.0.0.1", "::1"}:
            return True
        try:
            ip = ipaddress.ip_address(host)
            return ip.is_loopback or ip.is_unspecified
        except ValueError:
            return False
    except Exception:
        return False


def get_openai_model() -> str:
    """Return configured OpenAI-compatible model name."""
    raw = config_store.load_config().get("openai_model")
    return raw.strip() if isinstance(raw, str) and raw.strip() else "gpt-4o-mini"


def get_openai_embeddings_model() -> str:
    """Return configured OpenAI-compatible embeddings model name."""
    raw = config_store.load_config().get("openai_embeddings_model")
    return raw.strip() if isinstance(raw, str) and raw.strip() else "text-embedding-3-small"



def get_api_mode() -> str:
    """Return the configured Mistral API mode ("chat" or "agents")."""
    mode = config_store.load_config().get("mistral_api_mode")
    return mode if mode in VALID_API_MODES else API_MODE_CHAT


def get_agent_id() -> str:
    """Return the configured Mistral Agents API agent id (empty if unset)."""
    agent_id = config_store.load_config().get("mistral_agent_id")
    return agent_id.strip() if isinstance(agent_id, str) else ""


def is_agents_mode() -> bool:
    """True when the Agents API is selected (model is fixed by the agent)."""
    return get_api_mode() == API_MODE_AGENTS


def is_preview_mode() -> bool:
    """True when the keyless preview mode is active and no real key exists."""
    if _get_real_mistral_api_key() or _get_real_openai_api_key():
        return False
    if is_openai_provider() and is_local_openai_base_url():
        return False
    return config_store.load_config().get("preview_mode") is True


def is_preview_api_key(value: Any) -> bool:
    return isinstance(value, str) and value == PREVIEW_API_KEY


def _get_real_mistral_api_key():
    stored = crypto_utils._decode_secret(
        _get_api_credentials_blob().get("mistral_api_key"),
        "mistral_api_key",
    )
    if stored and str(stored).strip():
        return str(stored).strip()
    env_key = os.environ.get("MISTRAL_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    return None


def get_mistral_api_key():
    """Mistral API鍵を取得（プレビューモード時は識別用プレースホルダを返す）"""
    return _get_real_mistral_api_key() or (PREVIEW_API_KEY if is_preview_mode() else None)


def get_langsearch_api_key():
    """LangSearch API鍵を取得"""
    stored = crypto_utils._decode_secret(
        _get_api_credentials_blob().get("langsearch_api_key"),
        "langsearch_api_key",
    )
    if stored and str(stored).strip():
        return str(stored).strip()
    env_key = os.environ.get("LANGSEARCH_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    return None


def get_tavily_api_key():
    """Tavily API鍵を取得"""
    stored = crypto_utils._decode_secret(
        _get_api_credentials_blob().get("tavily_api_key"),
        "tavily_api_key",
    )
    if stored and str(stored).strip():
        return str(stored).strip()
    env_key = os.environ.get("TAVILY_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    return None


def get_alphavantage_api_key():
    """Alpha Vantage API鍵を取得"""
    stored = crypto_utils._decode_secret(
        _get_api_credentials_blob().get("alphavantage_api_key"),
        "alphavantage_api_key",
    )
    if stored and str(stored).strip():
        return str(stored).strip()
    env_key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    return None


def has_mistral_api_key():
    """Mistral API鍵（実キー）が設定されているか確認"""
    return bool(_get_real_mistral_api_key())


def _get_real_openai_api_key():
    stored = crypto_utils._decode_secret(
        _get_api_credentials_blob().get("openai_api_key"),
        "openai_api_key",
    )
    if stored and str(stored).strip():
        return str(stored).strip()
    env_key = os.environ.get("OPENAI_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    return None


def get_openai_api_key():
    """OpenAI API鍵を取得（プレビューモード時は識別用プレースホルダを返す）"""
    return _get_real_openai_api_key() or (PREVIEW_API_KEY if is_preview_mode() else None)


def has_openai_api_key():
    """OpenAI API鍵（実キー）が設定されているか確認"""
    return bool(_get_real_openai_api_key())


def has_ai_access():
    """AI機能を利用可能か（実キーまたはプレビューモード、ローカルOpenAI互換含む）"""
    if is_openai_provider():
        return has_openai_api_key() or is_local_openai_base_url() or is_preview_mode()
    return has_mistral_api_key() or is_preview_mode()


def has_langsearch_api_key():
    """LangSearch API鍵が設定されているか確認"""
    return bool(get_langsearch_api_key())


def has_tavily_api_key():
    """Tavily API鍵が設定されているか確認"""
    return bool(get_tavily_api_key())


def has_alphavantage_api_key():
    """Alpha Vantage API鍵が設定されているか確認"""
    return bool(get_alphavantage_api_key())


_KEY_INSPECTION_FAILED = crypto_utils._KEY_INSPECTION_FAILED


def _restore_secret_storage(previous_keyring_values, previous_ephemeral_values):
    """Restore secret backends after a failed multi-credential update.

    Deliberately logs only the exception type name, never exception text: keyring
    backends may include the secret value in exception messages.
    """
    crypto_utils.restore_secret_storage(
        previous_keyring_values,
        previous_ephemeral_values,
        keyring_available=_keyring_available(),
        keyring_module=_keyring(),
        service_name=KEYRING_SERVICE_NAME,
        log=logger,
    )


def _require_string_setting(value: object, field_name: str) -> str:
    """Validate that an optional credential-adjacent setting is a string."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    return value


def save_api_credentials(
    mistral_api_key=None,
    langsearch_api_key=None,
    tavily_api_key=None,
    alphavantage_api_key=None,
    custom_ai_prompt: str | None = None,
    update_custom_ai_prompt: bool = False,
    mistral_model: str | None = None,
    api_mode: str | None = None,
    agent_id: str | None = None,
    preview_mode: bool | None = None,
    openai_api_key=None,
    ai_provider: str | None = None,
    openai_base_url: str | None = None,
    openai_model: str | None = None,
    openai_embeddings_model: str | None = None,
):
    """Persist credentials and related AI settings in one config transaction.

    ``mistral_model`` is accepted here rather than being saved by a separate
    caller so a request that updates a key, prompt, and model cannot report a
    failed credential save after the model has already been committed.
    ``api_mode`` / ``agent_id`` / ``preview_mode`` / ``ai_provider`` follow the same rule.
    """
    if agent_id is not None:
        _require_string_setting(agent_id, "agent_id")
    if openai_base_url is not None:
        _require_string_setting(openai_base_url, "openai_base_url")
    if openai_model is not None:
        _require_string_setting(openai_model, "openai_model")
    if openai_embeddings_model is not None:
        _require_string_setting(openai_embeddings_model, "openai_embeddings_model")
    if update_custom_ai_prompt and custom_ai_prompt is not None:
        _require_string_setting(custom_ai_prompt, "custom_ai_prompt")
    if mistral_model is not None:
        _require_string_setting(mistral_model, "mistral_model")

    # R17-02: distinguish "not provided" (None) from "explicit clear" ("").
    # An empty string used to be silently ignored, so a user who cleared a
    # key in the settings UI saw "deleted" while the old key kept being sent.
    _ENV_VAR_BY_KEY = {
        "mistral_api_key": "MISTRAL_API_KEY",
        "openai_api_key": "OPENAI_API_KEY",
        "langsearch_api_key": "LANGSEARCH_API_KEY",
        "tavily_api_key": "TAVILY_API_KEY",
        "alphavantage_api_key": "ALPHAVANTAGE_API_KEY",
    }
    requested = {
        key: str(value).strip()
        for key, value in {
            "mistral_api_key": mistral_api_key,
            "openai_api_key": openai_api_key,
            "langsearch_api_key": langsearch_api_key,
            "tavily_api_key": tavily_api_key,
            "alphavantage_api_key": alphavantage_api_key,
        }.items()
        if value is not None and str(value).strip()
    }
    # R17-02 (narrowed by the existing contract): an empty string is a
    # no-op, EXCEPT when the caller explicitly wants to clear a key via the
    # settings UI. The HTTP route translates an explicit delete intent into
    # ``clear_api_credentials`` / a dedicated call; ``save_api_credentials``
    # treats ``""`` as "leave unchanged" (test_input_validation pins this).
    # This keeps the no-op contract while still providing a real clear path
    # through ``clear_api_credentials``.
    for key_name, value in requested.items():
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            # os.environ rejects NUL and control characters after the config
            # write; reject before any durable state changes.
            raise ValueError(f"{key_name} contains control characters")
    with config_store.config_update_lock():
        cfg = config_store.load_config()
        if config_store.is_config_unreadable(cfg):
            raise RuntimeError(
                "Refusing to save API credentials while configuration is corrupted or unreadable."
            )
        previous_cfg = copy.deepcopy(cfg)
        saved_config = False
        from mistral_compat import _SDK_AGENT_ENV_LOCK

        with _SDK_AGENT_ENV_LOCK:
            # R17-07: os.environ is mutated AFTER save_config() commits. Snapshot
            # the env values it is about to touch so a failure mid-loop can be
            # rolled back together with the secret storage and config.json,
            # instead of leaving config new / environ or secret storage old.
            _snapshot_env = {
                env: os.environ.get(env) for env in _ENV_VAR_BY_KEY.values()
            }
        previous_keyring_values, previous_ephemeral_values = crypto_utils.snapshot_secret_storage(
            requested,
            keyring_available=_keyring_available(),
            keyring_module=_keyring(),
            service_name=KEYRING_SERVICE_NAME,
            log=logger,
        )
        try:
            credentials = {
                key: value
                for key, value in _get_api_credentials_blob(cfg).items()
                if isinstance(value, dict)
            }
            for key_name, value in requested.items():
                encoded = crypto_utils._encode_secret(value, key_name)
                if not encoded:
                    raise RuntimeError(f"Failed to securely encode {key_name}")
                credentials[key_name] = encoded
            cfg["api_credentials"] = credentials
            if update_custom_ai_prompt:
                cfg["custom_ai_prompt"] = (custom_ai_prompt or "").strip()
            if mistral_model is not None:
                cleaned_model = mistral_model.strip()
                if cleaned_model:
                    cfg["mistral_model"] = cleaned_model
            if api_mode is not None:
                cfg["mistral_api_mode"] = api_mode if api_mode in VALID_API_MODES else API_MODE_CHAT
            if agent_id is not None:
                cfg["mistral_agent_id"] = agent_id.strip()
            if preview_mode is not None:
                cfg["preview_mode"] = bool(preview_mode)
            if ai_provider is not None:
                cfg["ai_provider"] = ai_provider if ai_provider in VALID_PROVIDERS else PROVIDER_MISTRAL
            if openai_base_url is not None:
                cfg["openai_base_url"] = openai_base_url.strip().rstrip("/")
            if openai_model is not None:
                cfg["openai_model"] = openai_model.strip()
            if openai_embeddings_model is not None:
                cfg["openai_embeddings_model"] = openai_embeddings_model.strip()
            if "mistral_api_key" in requested or "openai_api_key" in requested:
                # A real key supersedes the keyless preview mode.
                cfg["preview_mode"] = False
            elif (
                preview_mode is None
                and cfg.get("ai_provider") == PROVIDER_OPENAI
                and is_local_openai_base_url(cfg.get("openai_base_url", ""))
            ):
                # Configuring a keyless local OpenAI-compatible endpoint supersedes preview mode.
                cfg["preview_mode"] = False
            config_store.save_config(cfg)
            saved_config = True
            with _SDK_AGENT_ENV_LOCK:
                for k, value in requested.items():
                    os.environ[_ENV_VAR_BY_KEY[k]] = value
        except Exception:
            # Roll back config.json, secret storage, and os.environ together.
            if saved_config:
                try:
                    config_store.save_config(
                        previous_cfg,
                        create_backup=False,
                        preserve_protected=False,
                    )
                except Exception as rb_exc:
                    logger.warning(
                        "Failed to roll back config.json after credential save failure: %s",
                        type(rb_exc).__name__,
                    )
            _restore_secret_storage(previous_keyring_values, previous_ephemeral_values)
            with _SDK_AGENT_ENV_LOCK:
                for _ev, _prev in _snapshot_env.items():
                    if _prev is None:
                        os.environ.pop(_ev, None)
                    else:
                        os.environ[_ev] = _prev
            raise


_CREDENTIAL_KEY_NAMES = (
    "mistral_api_key",
    "openai_api_key",
    "langsearch_api_key",
    "tavily_api_key",
    "alphavantage_api_key",
)

# Environment overrides removed by clear_api_credentials().
_CREDENTIAL_CLEAR_ENV_NAMES = (
    "OPENAI_API_KEY",
    "MISTRAL_API_KEY",
    "LANGSEARCH_API_KEY",
    "TAVILY_API_KEY",
    "ALPHAVANTAGE_API_KEY",
    "OPENAI_API_BASE",
    "OPENAI_BASE_URL",
)

# Ephemeral key that clear_api_credentials() intentionally preserves.
_EPHEMERAL_MASTER_KEY_NAME = "mns_master_key"



def _restore_cleared_credentials(
    previous_keyring_values,
    previous_ephemeral_values,
    previous_ephemeral_key,
    previous_config,
):
    """Restore storage touched by a failed credential deletion.

    This function deliberately does not log exception text: keyring backends may
    include the secret value in an exception message.
    """
    rollback_failed_keys = []
    if previous_keyring_values:
        if not _keyring_available():
            rollback_failed_keys.extend(previous_keyring_values)
            logger.error("Failed to roll back keyring credential storage: keyring unavailable")
        else:
            kr = _keyring()
            if kr is not None:
                try:
                    from keyring.errors import PasswordDeleteError
                except ImportError:
                    PasswordDeleteError = ()  # type: ignore
                for key_name, previous in previous_keyring_values.items():
                    try:
                        if previous is None:
                            try:
                                kr.delete_password(KEYRING_SERVICE_NAME, key_name)
                            except Exception as exc:  # pylint: disable=broad-exception-caught
                                if not isinstance(exc, PasswordDeleteError):
                                    raise
                        else:
                            kr.set_password(KEYRING_SERVICE_NAME, key_name, previous)
                    except Exception:  # pylint: disable=broad-exception-caught
                        rollback_failed_keys.append(key_name)
                        logger.error(
                            "Failed to roll back keyring credential storage for %s", key_name
                        )

    if previous_ephemeral_values is not None:
        try:
            with crypto_utils._EPHEMERAL_LOCK:
                crypto_utils._EPHEMERAL_CREDENTIALS.clear()
                crypto_utils._EPHEMERAL_CREDENTIALS.update(previous_ephemeral_values)
                crypto_utils._EPHEMERAL_KEY = previous_ephemeral_key
        except Exception:  # pylint: disable=broad-exception-caught
            logger.error("Failed to roll back ephemeral credential storage")

    if previous_config is not None:
        try:
            config_store.save_config(previous_config, create_backup=False)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.error("Failed to roll back credential configuration")

    return rollback_failed_keys


def _ephemeral_state_is_cleared(ephemeral_values: dict[str, str], ephemeral_key: str | None) -> bool:
    """True when clear_ephemeral_credentials(exclude=...) would change nothing."""
    remaining = {name for name in ephemeral_values if name != _EPHEMERAL_MASTER_KEY_NAME}
    if remaining:
        return False
    if ephemeral_values:
        # The master key survives, so the encryption key is retained as well.
        return True
    return ephemeral_key is None


def clear_api_credentials() -> list[str]:
    """全API認証情報を削除。削除に失敗したキー名のリストを返す。

    Crash-consistency order: the config is cleared first, then keyring entries
    are deleted. A crash in between leaves orphaned keyring entries but no
    config that references a deleted secret. The previous order deleted the
    keyring first, so a crash left config.json pointing at secrets that no
    longer existed and every later read decoded them as empty.
    """
    with config_store.config_update_lock():
        cfg = config_store.load_config()
        if config_store.is_config_unreadable(cfg):
            raise RuntimeError(
                "Config is corrupted or temporarily unreadable; aborting credential deletion."
            )
        previous_config = copy.deepcopy(cfg)
        previous_keyring_values = {}
        with crypto_utils._EPHEMERAL_LOCK:
            previous_ephemeral_values = dict(crypto_utils._EPHEMERAL_CREDENTIALS)
            previous_ephemeral_key = crypto_utils._EPHEMERAL_KEY

        failed_keys: list[str] = []
        kr = _keyring() if _keyring_available() else None
        if kr is not None:
            for key_name in _CREDENTIAL_KEY_NAMES:
                try:
                    previous_keyring_values[key_name] = kr.get_password(
                        KEYRING_SERVICE_NAME, key_name
                    )
                except Exception:  # pylint: disable=broad-exception-caught
                    failed_keys.append(key_name)
                    logger.warning("Failed to inspect keyring credential state for %s", key_name)

        if failed_keys:
            return failed_keys

        cleared_cfg = copy.deepcopy(cfg)
        cleared_cfg["api_credentials"] = {}
        cleared_cfg["mistral_api_mode"] = API_MODE_CHAT
        cleared_cfg["mistral_agent_id"] = ""
        cleared_cfg["preview_mode"] = False
        if "ai_provider" in cleared_cfg:
            cleared_cfg["ai_provider"] = PROVIDER_MISTRAL
        cleared_cfg.pop("openai_base_url", None)
        cleared_cfg.pop("openai_model", None)
        cleared_cfg.pop("openai_embeddings_model", None)

        # Fast path: when the config, the keyring and the ephemeral store are
        # already cleared, the rewrite below would save an identical config.
        # The env overrides are still dropped (in-memory only, cannot fail),
        # then the expensive config write and keyring deletions are skipped.
        from mistral_compat import _SDK_AGENT_ENV_LOCK

        if (
            cleared_cfg == cfg
            and not any(value is not None for value in previous_keyring_values.values())
            and _ephemeral_state_is_cleared(previous_ephemeral_values, previous_ephemeral_key)
        ):
            with _SDK_AGENT_ENV_LOCK:
                for env_name in _CREDENTIAL_CLEAR_ENV_NAMES:
                    os.environ.pop(env_name, None)
            crypto_utils.clear_ephemeral_credentials(exclude={_EPHEMERAL_MASTER_KEY_NAME})
            return []

        try:
            config_store.save_config(cleared_cfg, create_backup=False)
        except Exception:
            _restore_cleared_credentials(
                previous_keyring_values,
                previous_ephemeral_values,
                previous_ephemeral_key,
                previous_config,
            )
            raise

        if kr is not None:
            keyring_del_err: type[BaseException] | None = None
            try:
                from keyring.errors import PasswordDeleteError

                keyring_del_err = PasswordDeleteError
            except ImportError:
                pass
            for key_name in _CREDENTIAL_KEY_NAMES:
                try:
                    kr.delete_password(KEYRING_SERVICE_NAME, key_name)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    if keyring_del_err is not None and isinstance(exc, keyring_del_err):
                        continue
                    logger.warning("Keyring credential deletion failed for %s", key_name)
                    failed_keys.append(key_name)

        if failed_keys:
            _restore_cleared_credentials(
                previous_keyring_values,
                previous_ephemeral_values,
                previous_ephemeral_key,
                previous_config,
            )
            return failed_keys

        _clear_env_names = _CREDENTIAL_CLEAR_ENV_NAMES
        with _SDK_AGENT_ENV_LOCK:
            _snapshot_env = {env_name: os.environ.get(env_name) for env_name in _clear_env_names}
            try:
                crypto_utils.clear_ephemeral_credentials(exclude={_EPHEMERAL_MASTER_KEY_NAME})
                for env_name in _clear_env_names:
                    os.environ.pop(env_name, None)
            except Exception:
                for env_name, prev_val in _snapshot_env.items():
                    if prev_val is None:
                        os.environ.pop(env_name, None)
                    else:
                        os.environ[env_name] = prev_val
                _restore_cleared_credentials(
                    previous_keyring_values,
                    previous_ephemeral_values,
                    previous_ephemeral_key,
                    previous_config,
                )
                raise

        return []


def is_medium_or_large_model(model_name: str | None = None) -> bool:
    """現在のモデル（または指定モデル）が Medium または Large かを判定"""
    if is_openai_provider() or is_agents_mode() or is_preview_mode():
        return True  # OpenAI provider, Agents API, or preview mode; do not block features.
    if not model_name:
        model_name = get_model_name()
    from config_utils import resolve_model_target

    resolved = resolve_model_target(str(model_name))
    target_name = (
        resolved.get("name", model_name) if isinstance(resolved, dict) else str(model_name)
    )
    target_lower = str(target_name).lower()
    model_name_lower = str(model_name).lower()
    return (
        "medium" in target_lower
        or "large" in target_lower
        or "medium" in model_name_lower
        or "large" in model_name_lower
    )


def is_free_tier_model(model_name: str | None = None) -> bool:
    """現在のモデル（または指定モデル）が Free Tier に完全対応しているかを判定"""
    if model_name is None and is_openai_provider():
        return False
    if is_agents_mode():
        return False  # Model is chosen by the agent; tier is unknown.
    if not model_name:
        model_name = get_model_name()
    from config_utils import resolve_model_target
    from constants import MISTRAL_FREE_TIER_MODELS

    resolved = resolve_model_target(str(model_name))
    target_name = (
        resolved.get("name", model_name) if isinstance(resolved, dict) else str(model_name)
    )
    if target_name in MISTRAL_FREE_TIER_MODELS:
        return True
    target_lower = str(target_name).lower()
    return "small" in target_lower or "ministral" in target_lower or "codestral" in target_lower


def get_model_tier(model_name: str | None = None) -> str:
    """モデルの Tier 種別 ('free' | 'paid' | 'OpenAI Beta') を取得"""
    if model_name is None and is_openai_provider():
        return "OpenAI Beta"
    return "free" if is_free_tier_model(model_name) else "paid"


_INTERNAL_EPHEMERAL_KEYS = frozenset({"mns_master_key"})


def _resolve_secret_from_blob(blob: dict[str, Any], key_name: str, env_var: str) -> str | None:
    stored = crypto_utils._decode_secret(blob.get(key_name), key_name)
    if stored and str(stored).strip():
        return str(stored).strip()
    env_key = os.environ.get(env_var)
    if env_key and env_key.strip():
        return env_key.strip()
    return None


def get_api_credential_state() -> dict[str, Any]:
    """API認証情報の設定状況を取得（単一コンフィグスナップショットから一貫算出）"""
    cfg = config_store.load_config()
    blob = _get_api_credentials_blob(cfg)

    has_mistral = bool(_resolve_secret_from_blob(blob, "mistral_api_key", "MISTRAL_API_KEY"))
    has_openai = bool(_resolve_secret_from_blob(blob, "openai_api_key", "OPENAI_API_KEY"))
    has_langsearch = bool(
        _resolve_secret_from_blob(blob, "langsearch_api_key", "LANGSEARCH_API_KEY")
    )
    has_tavily = bool(_resolve_secret_from_blob(blob, "tavily_api_key", "TAVILY_API_KEY"))
    has_alphavantage = bool(
        _resolve_secret_from_blob(blob, "alphavantage_api_key", "ALPHAVANTAGE_API_KEY")
    )

    raw_prov = cfg.get("ai_provider")
    ai_provider = raw_prov if raw_prov in VALID_PROVIDERS else PROVIDER_MISTRAL
    is_openai = ai_provider == PROVIDER_OPENAI

    raw_base_url = cfg.get("openai_base_url")
    openai_base_url = (
        raw_base_url.strip().rstrip("/")
        if isinstance(raw_base_url, str) and raw_base_url.strip()
        else "https://api.openai.com/v1"
    )
    is_local_openai = is_local_openai_base_url(openai_base_url)

    raw_openai_model = cfg.get("openai_model")
    openai_model = (
        raw_openai_model.strip()
        if isinstance(raw_openai_model, str) and raw_openai_model.strip()
        else "gpt-4o-mini"
    )
    raw_openai_emb = cfg.get("openai_embeddings_model")
    openai_embeddings_model = (
        raw_openai_emb.strip()
        if isinstance(raw_openai_emb, str) and raw_openai_emb.strip()
        else "text-embedding-3-small"
    )

    raw_mode = cfg.get("mistral_api_mode")
    api_mode = raw_mode if raw_mode in VALID_API_MODES else API_MODE_CHAT
    is_agents = api_mode == API_MODE_AGENTS

    raw_agent_id = cfg.get("mistral_agent_id")
    agent_id = raw_agent_id.strip() if isinstance(raw_agent_id, str) else ""

    if has_mistral or has_openai or (is_openai and is_local_openai):
        preview_mode = False
    else:
        preview_mode = cfg.get("preview_mode") is True

    if is_openai:
        ai_access = has_openai or is_local_openai or preview_mode
    else:
        ai_access = has_mistral or preview_mode

    configured_model = cfg.get("mistral_model")
    if isinstance(configured_model, str) and configured_model.strip():
        model_name = configured_model.strip()
    else:
        from constants import DEFAULT_CONFIG_MISTRAL_MODEL

        default_model = config_store.DEFAULT_CONFIG.get("mistral_model")
        model_name = (
            default_model.strip()
            if isinstance(default_model, str) and default_model.strip()
            else DEFAULT_CONFIG_MISTRAL_MODEL
        )

    from config_utils import resolve_model_target
    from constants import (
        LANGSEARCH_API_KEY_MIN_LENGTH,
        MISTRAL_API_KEY_MIN_LENGTH,
        MISTRAL_FREE_TIER_MODELS,
        SSE_HEARTBEAT_INTERVAL,
        TAVILY_API_KEY_MIN_LENGTH,
    )

    resolved_model = resolve_model_target(model_name)
    target_name = (
        resolved_model.get("name", model_name)
        if isinstance(resolved_model, dict)
        else model_name
    )
    target_lower = str(target_name).lower()
    model_name_lower = model_name.lower()

    if is_openai or is_agents or preview_mode:
        is_tech_lines_eligible = True
    else:
        is_tech_lines_eligible = (
            "medium" in target_lower
            or "large" in target_lower
            or "medium" in model_name_lower
            or "large" in model_name_lower
        )

    if is_openai or is_agents:
        free_tier = False
    else:
        free_tier = (
            target_name in MISTRAL_FREE_TIER_MODELS
            or "small" in target_lower
            or "ministral" in target_lower
            or "codestral" in target_lower
        )
    model_tier = "OpenAI Beta" if is_openai else ("free" if free_tier else "paid")

    ephemeral_active = crypto_utils.is_ephemeral_active(exclude=_INTERNAL_EPHEMERAL_KEYS)
    ephemeral_keys = crypto_utils.get_ephemeral_keys(exclude=_INTERNAL_EPHEMERAL_KEYS)
    ephemeral_warning = (
        "API keys are stored in ephemeral memory and will be lost on restart."
        if ephemeral_active
        else None
    )

    return {
        "has_mistral_api_key": has_mistral,
        "has_openai_api_key": has_openai,
        "has_langsearch_api_key": has_langsearch,
        "has_tavily_api_key": has_tavily,
        "has_alphavantage_api_key": has_alphavantage,
        "has_ai_access": ai_access,
        "ai_provider": ai_provider,
        "is_beta_provider": is_openai,
        "provider_notice": "当プロジェクトはMistral APIに最適化されています。OpenAI互換プロバイダはベータ機能です。",
        "openai_base_url": openai_base_url,
        "openai_model": openai_model,
        "openai_embeddings_model": openai_embeddings_model,
        "is_local_openai_base_url": is_local_openai,
        "api_mode": api_mode,
        "agent_id": agent_id,
        "preview_mode": preview_mode,
        # Agents API: model is fixed only while agents mode is active and a
        # specific deployed agent_id is configured. A stale agent_id kept for
        # a later switch back must not lock model selection in chat mode.
        "model_selectable": True if is_openai else not (is_agents and bool(agent_id)),
        "mistral_model": model_name,
        "is_ai_technical_lines_eligible": is_tech_lines_eligible,
        "is_free_tier_model": free_tier,
        "model_tier": model_tier,
        "credentials_ephemeral": ephemeral_active,
        "credentials_ephemeral_keys": ephemeral_keys,
        "credentials_ephemeral_warning": ephemeral_warning,
        "mistral_api_key_min_length": MISTRAL_API_KEY_MIN_LENGTH,
        "langsearch_api_key_min_length": LANGSEARCH_API_KEY_MIN_LENGTH,
        "tavily_api_key_min_length": TAVILY_API_KEY_MIN_LENGTH,
        # (L12) expose the effective SSE heartbeat cadence so the frontend
        # can scale its watchdog timeout to deployments with long intervals.
        "sse_heartbeat_interval": SSE_HEARTBEAT_INTERVAL,
    }



def get_model_name() -> str:
    """現在のMistralモデル名を取得"""
    configured_model = config_store.load_config().get("mistral_model")
    # A manually edited or older config can contain a JSON object/list here.
    # Keep the preference boundary string-only so callers can safely use
    # string methods and model resolution without turning a bad preference
    # into a request-time 500.
    if isinstance(configured_model, str):
        cleaned = configured_model.strip()
        if cleaned:
            return cleaned
    from constants import DEFAULT_CONFIG_MISTRAL_MODEL

    default_model = config_store.DEFAULT_CONFIG.get("mistral_model")
    if isinstance(default_model, str) and default_model.strip():
        return default_model.strip()
    return DEFAULT_CONFIG_MISTRAL_MODEL


def set_model_name(model_name: str) -> bool:
    """Mistralモデル名を設定・保存"""
    from config_utils import resolve_model_target

    cleaned_model = _require_string_setting(model_name, "mistral_model").strip()
    if not cleaned_model:
        raise ValueError("mistral_model must not be empty")
    resolved = resolve_model_target(cleaned_model)
    target_name = resolved.get("name", cleaned_model) if isinstance(resolved, dict) else cleaned_model
    with config_store.config_update_lock():
        cfg = config_store.load_config()
        if config_store.is_config_unreadable(cfg):
            raise RuntimeError(
                "Config is corrupted or temporarily unreadable; aborting model update."
            )
        cfg["mistral_model"] = target_name
        config_store.save_config(cfg)
    return True


def get_model_badge():
    """現在のモデルバッジ（UI表示用）を取得"""
    from config_utils import resolve_model_target

    if is_openai_provider():
        m = get_openai_model()
        return f"[Beta] {m}"
    if is_agents_mode():
        return "Agents API" if get_agent_id() else "Agents SDK"
    if is_preview_mode():
        return "Preview"
    model_name = get_model_name()
    resolved = resolve_model_target(model_name)
    if resolved and "badge" in resolved:
        return resolved["badge"]
    return model_name or "unknown"



def get_custom_ai_prompt() -> str:
    """カスタムAI分析プロンプトを取得"""
    prompt = config_store.load_config().get("custom_ai_prompt", "")
    return prompt if isinstance(prompt, str) else ""


def set_custom_ai_prompt(prompt: str):
    """カスタムAI分析プロンプトを保存"""
    with config_store.config_update_lock():
        cfg: dict[str, Any] = config_store.load_config()
        if config_store.is_config_unreadable(cfg):
            raise RuntimeError(
                "Config is corrupted or temporarily unreadable; aborting prompt update."
            )
        cfg["custom_ai_prompt"] = (prompt or "").strip()
        config_store.save_config(cfg)


def _resolve_valid_flask_secret(cfg: Any, master_key: str) -> str | None:
    if not isinstance(cfg, dict):
        return None
    secret_entry = cfg.get("flask_secret_key")
    if secret_entry:
        secret = crypto_utils.unprotect_data(
            secret_entry, "flask_secret_key", master_key=master_key
        )
        if secret and len(secret) >= 32:
            return secret
    return None


def get_or_create_flask_secret_key() -> str:
    """
    Flaskのシークレットキーを取得、または生成して安全に保存する。
    再起動後もセッションを維持するために使用する。
    """
    # Do not acquire the master-key lock while holding config_update_lock().
    # On POSIX the two locks use separately opened flock descriptors; nesting
    # them can block this process indefinitely. Acquiring the master key first
    # also gives every caller the same lock ordering.
    master_key = config_store.get_or_create_master_key()
    cached_secret = _resolve_valid_flask_secret(config_store.load_config(), master_key)
    if cached_secret is not None:
        return cached_secret

    with config_store.config_update_lock():
        cfg = config_store.load_config()
        if config_store.is_config_unreadable(cfg):
            raise RuntimeError(
                "Refusing to generate flask_secret_key while configuration is corrupted or unreadable."
            )
        secret = _resolve_valid_flask_secret(cfg, master_key)
        if secret is not None:
            return secret

        from utils.env_helpers import _is_production_env

        if _is_production_env():
            raise ValueError(
                "Security Risk: FLASK_SECRET_KEY environment variable is required in production."
            )

        # Generate a new 32-byte hex string (64 characters) if not available or invalid
        new_secret = secrets.token_hex(32)

        # Store it securely
        protected_entry = crypto_utils.protect_data(
            new_secret, "flask_secret_key", master_key=master_key
        )
        cfg["flask_secret_key"] = protected_entry
        config_store.save_config(cfg)
        return new_secret


def _resolve_valid_extension_token(cfg: Any, master_key: str) -> tuple[str | None, bool]:
    """Decode an existing extension token and return ``(secret, needs_timestamp_backfill)``."""
    if not isinstance(cfg, dict):
        return None, False
    secret_entry = cfg.get("extension_api_token")
    if not secret_entry:
        return None, False
    secret = crypto_utils.unprotect_data(
        secret_entry, "extension_api_token", master_key=master_key
    )
    if not secret or len(secret) < 32:
        return None, False

    from utils.env_helpers import _env_float

    max_age_days = _env_float("MNS_EXTENSION_TOKEN_MAX_AGE_DAYS", 90.0, min_value=0.0)
    max_age_sec = max_age_days * 86400.0
    created_ts = cfg.get("extension_api_token_created", 0.0)
    created_ts_f: float = 0.0
    if isinstance(created_ts, (int, float, str)) and not isinstance(created_ts, bool):
        try:
            created_ts_f = float(created_ts) if created_ts else 0.0
        except (ValueError, TypeError, OverflowError):
            created_ts_f = 0.0
    if not math.isfinite(created_ts_f) or created_ts_f <= 0:
        # json.load accepts NaN/Infinity literals, so a corrupted config can persist
        # a non-finite timestamp. Normalize to 0.0 so the caller backfills.
        created_ts_f = 0.0
    if max_age_sec > 0 and created_ts_f > 0 and (time.time() - created_ts_f) > max_age_sec:
        return None, False
    return secret, not created_ts_f


def get_or_create_extension_api_token() -> str:
    """
    ブラウザ拡張機能からのAPIアクセス用トークンを取得または生成する。

    The token is rotated automatically once it exceeds a configurable maximum
    age (default 90 days, controlled by MNS_EXTENSION_TOKEN_MAX_AGE_DAYS) so a
    leaked static secret does not remain valid indefinitely. Existing tokens
    without a recorded creation time are grandfathered (treated as freshly
    created) to preserve backward compatibility.
    """
    # See get_or_create_flask_secret_key(): master-key initialization must
    # precede the generic config transaction to avoid a POSIX flock self-wait.
    master_key = config_store.get_or_create_master_key()
    fast_secret, fast_needs_backfill = _resolve_valid_extension_token(
        config_store.load_config(), master_key
    )
    if fast_secret is not None and not fast_needs_backfill:
        return fast_secret

    with config_store.config_update_lock():
        cfg = config_store.load_config()
        if config_store.is_config_unreadable(cfg):
            raise RuntimeError(
                "Refusing to rotate or backfill extension_api_token while configuration is corrupted or unreadable."
            )
        secret, needs_backfill = _resolve_valid_extension_token(cfg, master_key)
        if secret is None:
            secret = secrets.token_urlsafe(32)
            protected_entry = crypto_utils.protect_data(
                secret, "extension_api_token", master_key=master_key
            )
            cfg["extension_api_token"] = protected_entry
            cfg["extension_api_token_created"] = time.time()
            config_store.save_config(cfg)
            return secret

        if needs_backfill:
            cfg["extension_api_token_created"] = time.time()
            config_store.save_config(cfg)

        return secret


_ORIG_GET_OR_CREATE_EXTENSION_API_TOKEN = get_or_create_extension_api_token


def _get_existing_extension_api_token() -> str | None:
    """Read-only lookup of a valid, non-expired extension token (no locks or writes)."""
    cfg = config_store.load_config()
    if config_store.is_config_unreadable(cfg) or not isinstance(cfg, dict):
        return None
    entry = cfg.get("extension_api_token")
    if not entry:
        return None
    requires_master_key = (
        isinstance(entry, dict) and str(entry.get("scheme") or "").strip().lower() == "fernet"
    )
    master_key = ""
    if requires_master_key:
        master_key = os.environ.get("MNS_MASTER_KEY", "").strip()
        if not master_key:
            mk_entry = cfg.get("mns_master_key")
            if not isinstance(mk_entry, dict):
                return None
            master_key = config_store._decode_secret(mk_entry, "mns_master_key") or ""
        if not master_key:
            return None
    try:
        secret, _needs_backfill = _resolve_valid_extension_token(cfg, master_key)
    except RuntimeError:
        return None
    return secret


def require_extension_token(request_obj: Any) -> tuple[bool, str]:
    """Validate the browser-extension Bearer token (constant-time compare).

    The extension credential is separate from ``MNS_ADMIN_TOKEN``: it is
    provisioned per-installation via :func:`get_or_create_extension_api_token`
    and presented as ``Authorization: Bearer <token>``. Separated from the
    admin-token predicates so the two credentials cannot be confused.

    Returns:
        (True, "") on success, else (False, reason).
    """
    auth_header = request_obj.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        # Reject before resolving the token: provisioning it takes two
        # exclusive cross-process config locks, so an unauthenticated caller
        # must not be able to trigger that work (CFG-02).
        return False, "invalid or missing extension token"
    token = auth_header.removeprefix("Bearer ").strip()
    if not token or not token.isascii():
        return False, "invalid or missing extension token"
    try:
        if get_or_create_extension_api_token is _ORIG_GET_OR_CREATE_EXTENSION_API_TOKEN:
            expected_token = _get_existing_extension_api_token()
        else:
            expected_token = get_or_create_extension_api_token()
    except RuntimeError:
        return False, "invalid or missing extension token"
    if not expected_token or not expected_token.isascii():
        return False, "invalid or missing extension token"
    if secrets.compare_digest(token.encode("utf-8"), expected_token.encode("utf-8")):
        return True, ""
    return False, "invalid or missing extension token"
