"""
mistral_compat.py - Centralized Mistral SDK import compatibility layer.

All modules that import from mistralai should use this module instead of
repeating the same try/except fallback chain.

Exports:
    Mistral            - Mistral SDK client (or lightweight fallback)
    BackoffStrategy    - SDK retry backoff configuration
    RetryConfig        - SDK retry configuration
    SDKError           - SDK error type (or fallback)
    SystemMessage      - Helper that returns {"role": "system", "content": content}
    UserMessage        - Helper that returns {"role": "user", "content": content}
    AssistantMessage   - Helper that returns {"role": "assistant", "content": content}
    mistral_agents     - Mistral Agents SDK module (mistralai.agents)
    HAS_AGENTS_SDK     - True if mistralai-agents is installed
    load_sdk_agent     - Helper to load an agent via mistralai-agents
"""

import importlib.metadata
import logging
import os
import threading
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError
from typing import Any, cast
from uuid import UUID

logger = logging.getLogger(__name__)
_SDK_AGENT_ENV_LOCK = threading.RLock()

# --------------------------------------------------------------------------
# Security guard: reject the backdoored mistralai 2.4.6 release.
# --------------------------------------------------------------------------
# mistralai==2.4.6 on PyPI was a malicious release (GHSA-wx9m-wx4f-4cmg): on
# Linux it downloads and executes a payload at import time. Check the installed
# version via package metadata BEFORE importing mistralai so the dropper never
# runs. The advisory affects exactly version 2.4.6.
try:
    _installed_mistralai_version = importlib.metadata.version("mistralai")
except PackageNotFoundError:
    _installed_mistralai_version = ""

if _installed_mistralai_version == "2.4.6":
    raise ImportError(
        "Refusing to import mistralai==2.4.6: this PyPI release contains a malicious "
        "dropper (GHSA-wx9m-wx4f-4cmg) that executes arbitrary code at import time on "
        "Linux. Upgrade to a safe version, e.g. `pip install --upgrade mistralai>=2.4.7`."
    )

# --------------------------------------------------------------------------
# MistralError / SDKError
# --------------------------------------------------------------------------
try:
    from mistralai.client.errors import MistralError, SDKError
except ImportError:
    try:
        from mistralai.errors import MistralError, SDKError  # type: ignore
    except ImportError:
        try:
            from mistralai.client.errors import SDKError

            MistralError = SDKError  # type: ignore
        except ImportError:
            try:
                from mistralai.errors import SDKError  # type: ignore

                MistralError = SDKError  # type: ignore
            except ImportError:
                logger.warning(
                    "mistralai SDK errors module not found; SDKError will be a generic Exception wrapper. "
                    "Install the SDK with: pip install mistralai>=2.4.7"
                )

                class MistralError(Exception):  # type: ignore
                    """Base fallback error when mistralai errors are unavailable."""

                    def __init__(self, *args, **kwargs):
                        super().__init__(*args)
                        self.status_code = kwargs.get("status_code", 0)

                class SDKError(MistralError):  # type: ignore
                    """Fallback SDK error used when mistralai SDK errors are unavailable.

                    This is a non-operational stub. AI features will not work until
                    the mistralai package is installed.
                    """

                    def __init__(self, *args, **kwargs):
                        super().__init__(*args)
                        response, status_code = _fallback_sdk_error_response(
                            *args, **kwargs
                        )
                        self.status_code = status_code
                        self.response = response
                        # Mirror the real SDK's attribute name (``raw_response``) so
                        # ai_service._extract_error_response works identically in
                        # both environments (R1).
                        self.raw_response = response  # type: ignore[assignment]


def _fallback_sdk_error_response(*args, **kwargs):
    """Derive ``(response, status_code)`` for the no-SDK fallback SDKError.

    The real SDK signature is ``SDKError(message, raw_response)`` with the
    response POSITIONAL, and ``_BaseFallback._sdk_err`` passes it
    positionally. Reading the response from kwargs alone dropped the crafted
    503 response and broke the raw_response contract consumed by
    ``ai_service._extract_error_response`` in SDK-missing environments
    (M2, 2026-11-07 review). Module-level so the derivation is unit-testable
    and works even when ``requests`` is unavailable.
    """
    status_code = kwargs.get("status_code", 0)
    # Explicit None checks: response objects may define __bool__ (requests.
    # Response is falsy for 4xx/5xx), so ``or`` would silently discard the
    # very error response this fallback exists to carry.
    response = args[1] if len(args) > 1 and args[1] is not None else kwargs.get("response")
    if response is not None:
        return response, status_code
    try:
        from requests import Response

        return Response(), status_code
    except ImportError:  # pragma: no cover - requests is a hard dependency
        return None, status_code


# --------------------------------------------------------------------------
# Mistral client
# --------------------------------------------------------------------------
try:
    from mistralai.client import Mistral
except ImportError:
    try:
        from mistralai import Mistral  # type: ignore
    except ImportError:

        class Mistral:  # type: ignore
            """Lightweight runtime fallback used when mistralai is not installed."""

            def __init__(self, api_key: str, **kwargs: Any) -> None:
                self.api_key = api_key
                self.kwargs = kwargs

            class _BaseFallback:  # pragma: no cover - exercised only without SDK
                def _sdk_err(self) -> SDKError:
                    try:
                        import httpx

                        resp = httpx.Response(
                            503, request=httpx.Request("POST", "https://api.mistral.ai/fallback")
                        )
                        return SDKError("mistralai SDK is not installed", cast(Any, resp))
                    except Exception:  # pragma: no cover
                        try:
                            return SDKError("mistralai SDK is not installed", None)  # type: ignore[call-arg,arg-type]
                        except TypeError:
                            return SDKError("mistralai SDK is not installed")  # type: ignore[call-arg]

            class _ChatFallback(_BaseFallback):  # pragma: no cover - exercised only without SDK
                def complete(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

                def stream(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

                def parse(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

            class _ModelsFallback(_BaseFallback):  # pragma: no cover - exercised only without SDK
                def list(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

            class _EmbeddingsFallback(
                _BaseFallback
            ):  # pragma: no cover - exercised only without SDK
                def create(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

            class _AgentsFallback(_BaseFallback):  # pragma: no cover - exercised only without SDK
                def complete(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

                def stream(self, *args: Any, **kwargs: Any) -> Any:
                    raise self._sdk_err()

            class _BetaFallback(_BaseFallback):  # pragma: no cover - exercised only without SDK
                class _BetaAgents:
                    def __init__(self, err_fn: Any) -> None:
                        self._err_fn = err_fn

                    def get(self, *args: Any, **kwargs: Any) -> Any:
                        raise self._err_fn()

                @property
                def agents(self) -> Any:
                    return self._BetaAgents(self._sdk_err)

            @property
            def chat(self) -> _ChatFallback:
                return self._ChatFallback()

            @property
            def models(self) -> _ModelsFallback:
                return self._ModelsFallback()

            @property
            def embeddings(self) -> _EmbeddingsFallback:
                return self._EmbeddingsFallback()

            @property
            def agents(self) -> _AgentsFallback:
                return self._AgentsFallback()

            @property
            def beta(self) -> _BetaFallback:
                return self._BetaFallback()

        logger.warning(
            "mistralai SDK is not installed. Using a no-op Mistral client fallback. "
            "AI features (chat, analysis, news) will not work."
        )


# --------------------------------------------------------------------------
# Retry configuration
# --------------------------------------------------------------------------
# Mistral SDK v2 expects a RetryConfig object for the per-operation ``retries``
# argument.  Keep a small fallback so importing the application without the
# optional SDK still works; the fallback client never performs network calls.
try:
    from mistralai.client.utils import BackoffStrategy, RetryConfig
except ImportError:

    class BackoffStrategy:  # type: ignore[no-redef]
        """Fallback shape for the Mistral SDK retry backoff configuration."""

        def __init__(
            self,
            initial_interval: int,
            max_interval: int,
            exponent: float,
            max_elapsed_time: int,
        ) -> None:
            self.initial_interval = initial_interval
            self.max_interval = max_interval
            self.exponent = exponent
            self.max_elapsed_time = max_elapsed_time

    class RetryConfig:  # type: ignore[no-redef]
        """Fallback shape for the Mistral SDK retry configuration."""

        def __init__(
            self, strategy: str, backoff: BackoffStrategy, retry_connection_errors: bool
        ) -> None:
            self.strategy = strategy
            self.backoff = backoff
            self.retry_connection_errors = retry_connection_errors


# --------------------------------------------------------------------------
# Message helpers (dict-based; compatible with both real SDK and fallback)
# --------------------------------------------------------------------------
# The real mistralai SDK v2 accepts plain dicts for messages, so these
# helpers work identically whether or not the package is installed.


def SystemMessage(content: str) -> dict[str, str]:
    return {"role": "system", "content": content}


def UserMessage(content: str) -> dict[str, str]:
    return {"role": "user", "content": content}


def AssistantMessage(content: str) -> dict[str, str]:
    return {"role": "assistant", "content": content}


def ToolMessage(content: str, tool_call_id: str, name: str | None = None) -> dict[str, Any]:
    """Helper that returns a tool response message for Mistral function calling."""
    msg: dict[str, Any] = {
        "role": "tool",
        "content": content,
        "tool_call_id": tool_call_id,
    }
    if name:
        msg["name"] = name
    return msg


# --------------------------------------------------------------------------
# Mistral Agents SDK (mistralai-agents) integration layer
# --------------------------------------------------------------------------
try:
    import mistralai.agents as mistral_agents

    HAS_AGENTS_SDK = True
except ImportError:
    try:
        from mistralai import agents as mistral_agents  # type: ignore

        HAS_AGENTS_SDK = True
    except ImportError:
        mistral_agents = None  # type: ignore
        HAS_AGENTS_SDK = False


@contextmanager
def sdk_agent_run_env(api_key: str | None):
    """Expose ``api_key`` to the Agents SDK for the whole run.

    mistralai-agents 1.1.0 reads its credential from the process environment
    when ``agent.run()`` starts a session: ``MISTRAL_CLIENT_API_KEY`` first,
    then ``MISTRAL_API_KEY``. Construction-time bridging alone therefore left
    local runs raising KeyError (no ambient key) or authenticating with an
    ambient key that belonged to someone else. Hold the env bridge and the
    module lock for the entire run, prefer the caller key over any ambient
    ``MISTRAL_CLIENT_API_KEY``, and restore only the values this scope wrote.
    Concurrent runs are serialized because the environment is process-wide.
    """
    if not api_key:
        yield
        return
    with _SDK_AGENT_ENV_LOCK:
        previous_api = os.environ.get("MISTRAL_API_KEY")
        previous_client = os.environ.get("MISTRAL_CLIENT_API_KEY")
        os.environ["MISTRAL_API_KEY"] = api_key
        os.environ["MISTRAL_CLIENT_API_KEY"] = api_key
        try:
            yield
        finally:
            for name, previous in (
                ("MISTRAL_API_KEY", previous_api),
                ("MISTRAL_CLIENT_API_KEY", previous_client),
            ):
                if os.environ.get(name) == api_key:
                    if previous is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = previous


def load_sdk_agent(
    agent_id_or_name: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    instructions: str | None = None,
) -> Any:
    """Load or instantiate an Agent handle using the Mistral Agents SDK (mistralai-agents).

    - If ``agent_id_or_name`` is provided and non-empty, connects to a deployed agent
      via ``Agent.load_from(...)`` (accepts deployed agent UUID or name).
    - If ``agent_id_or_name`` is omitted or empty, instantiates a local autonomous
      ``Agent(model=..., instructions=...)`` handle, removing the need for a deployed Agent ID.
    """
    if mistral_agents is None:
        raise RuntimeError("mistralai-agents SDK is not installed")

    target = (agent_id_or_name or "").strip()
    if not target:
        from constants import DEFAULT_MISTRAL_MODEL

        chosen_model = (model or "").strip() or DEFAULT_MISTRAL_MODEL
        with _SDK_AGENT_ENV_LOCK:
            if api_key:
                # M3 (2026-11-07 review): the Agents SDK sources its key from
                # the MISTRAL_API_KEY environment variable only, so this bridge
                # is unavoidable — but setdefault silently preferred a stale
                # pre-existing key, making the agent authenticate with a
                # DIFFERENT account than the caller-resolved credential with no
                # error or log. The caller's credential is authoritative (it is
                # the same key the non-agents paths pass explicitly to the
                # client), so overwrite and log the replacement fingerprint.
                # The write is scoped to Agent construction and restored in
                # ``finally``: leaving the caller's key in the process
                # environment would leak it to child processes / later code
                # paths and let a "deleted" stored key resurrect through the
                # credential_manager env fallback.
                previous = os.environ.get("MISTRAL_API_KEY")
                if previous == api_key:
                    return mistral_agents.Agent(
                        model=chosen_model,
                        instructions=instructions,
                    )
                if previous is not None:
                    logger.warning(
                        "Replacing a conflicting pre-existing MISTRAL_API_KEY with the "
                        "caller-configured credential for the local agents run "
                        "(stored_len=%d, configured_len=%d)",
                        len(previous),
                        len(api_key),
                    )
                os.environ["MISTRAL_API_KEY"] = api_key
                try:
                    return mistral_agents.Agent(
                        model=chosen_model,
                        instructions=instructions,
                    )
                finally:
                    # Only restore when no concurrent credential clear/update changed the env var.
                    if os.environ.get("MISTRAL_API_KEY") == api_key:
                        if previous is None:
                            os.environ.pop("MISTRAL_API_KEY", None)
                        else:
                            os.environ["MISTRAL_API_KEY"] = previous
            return mistral_agents.Agent(
                model=chosen_model,
                instructions=instructions,
            )

    if target.startswith(("ag_", "ag:")):
        return mistral_agents.Agent.load_from(agent_id=target, api_key=api_key)
    try:
        parsed_uuid = UUID(target)
    except ValueError:
        return mistral_agents.Agent.load_from(agent_name=target, api_key=api_key)
    return mistral_agents.Agent.load_from(agent_id=str(parsed_uuid), api_key=api_key)
