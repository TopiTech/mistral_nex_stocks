"""Single-process deployment validation shared by WSGI entry points.

The application owns in-memory caches, background workers, and SSE listener
state.  Those objects are not shared across OS processes, so every supported
WSGI server must run exactly one application process.
"""

from __future__ import annotations

import importlib
import os
import shlex
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from utils.normalization import is_bool_like

_WORKER_ENV_NAMES = (
    "WEB_CONCURRENCY",
    "GUNICORN_WORKERS",
    "UWSGI_PROCESSES",
    "UWSGI_WORKERS",
    "UWSGI_CHEAPER_INITIAL",
)
_GUNICORN_WORKER_OPTIONS = ("--workers",)
_UWSGI_PROCESS_OPTIONS = ("--processes", "--workers", "--cheaper-initial")
# Upper bound for trusted ProxyFix hops. Real deployments sit behind at most a
# handful of proxies; no legitimate setup trusts dozens. The bound keeps a
# misconfigured/attacker-influenced value from letting spoofed
# X-Forwarded-For entries on the left become REMOTE_ADDR.
_MAX_PROXY_FIX_HOPS = 10


class MultiWorkerConfigurationError(RuntimeError):
    """Raised when an execution configuration requests more than one process."""


class RemoteApiConfigurationError(RuntimeError):
    """Raised when remote API mode is enabled with an unsafe configuration."""


def _truthy_env(source: Mapping[str, str], name: str) -> bool:
    raw = (source.get(name) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def validate_remote_api_configuration(
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Enforce fail-closed proxy and admin-token requirements in remote mode.

    Shared by both ``wsgi.py`` (import-time before ``create_app()``) and
    ``app_factory.boot.bootstrap`` so neither startup path drifts on
    ``MNS_PROXY_FIX``, ``MNS_ADMIN_TOKEN``, or ``MNS_PROXY_FIX_X_FOR`` rules.
    """
    source = os.environ if environ is None else environ
    if not _truthy_env(source, "MNS_ALLOW_REMOTE_API"):
        return

    if not _truthy_env(source, "MNS_PROXY_FIX"):
        raise RemoteApiConfigurationError(
            "FATAL: MNS_ALLOW_REMOTE_API requires MNS_PROXY_FIX=1. "
            "Refuse to start. Configure MNS_PROXY_FIX=1 or disable remote API access."
        )

    admin_token = (source.get("MNS_ADMIN_TOKEN") or "").strip()
    if len(admin_token) < 32:
        raise RemoteApiConfigurationError(
            "FATAL: MNS_ALLOW_REMOTE_API requires MNS_ADMIN_TOKEN with at least 32 characters. "
            "Refuse to start. Configure a strong token or disable remote API access."
        )

    raw_hops = (source.get("MNS_PROXY_FIX_X_FOR") or "").strip()
    if raw_hops == "":
        proxy_hops = 1
    elif raw_hops.isascii() and raw_hops.isdigit():
        # Strict ASCII digits only: int() also accepts "+2", "1_0" and non-ASCII
        # digits, which would hide typos in a trust-boundary hop count.
        proxy_hops = int(raw_hops)
    else:
        proxy_hops = 0
    if proxy_hops < 1:
        raise RemoteApiConfigurationError(
            "FATAL: MNS_ALLOW_REMOTE_API requires MNS_PROXY_FIX_X_FOR >= 1. "
            "The trusted proxy hop count must be at least 1 when remote mode is enabled."
        )
    if proxy_hops > _MAX_PROXY_FIX_HOPS:
        raise RemoteApiConfigurationError(
            f"FATAL: MNS_PROXY_FIX_X_FOR={proxy_hops} exceeds the maximum trusted hop "
            f"count of {_MAX_PROXY_FIX_HOPS}. ProxyFix trusts that many rightmost "
            "X-Forwarded-For entries as the real client; an inflated value lets a "
            "remote attacker spoof REMOTE_ADDR and bypass loopback/admin gates. "
            "Reduce MNS_PROXY_FIX_X_FOR to the actual number of trusted proxies."
        )


def worker_validation_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether the fail-closed single-worker guard is enabled."""
    source = os.environ if environ is None else environ
    return source.get("MNS_WORKER_VALIDATION", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _positive_int(value: Any) -> int | None:
    """Parse a positive process count without treating booleans as integers."""
    if is_bool_like(value):
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _tokens_from_env(environ: Mapping[str, str], env_name: str) -> list[str]:
    """Split one server-specific command environment value defensively."""
    raw = environ.get(env_name, "")
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        # A malformed optional argument string must not prevent startup; a
        # separate environment/native-module setting can still be checked.
        return []


def _counts_from_command_tokens(tokens: Sequence[str], *, server: str) -> list[int]:
    """Return positive process counts for one concrete server's option syntax.

    Gunicorn's ``-p`` is its pidfile option, while uWSGI uses ``-p`` as a
    compact process-count option.  Do not interpret the latter outside an
    explicit uWSGI command context.
    """
    long_options: tuple[str, ...]
    short_options: tuple[str, ...]
    if server == "gunicorn":
        long_options = _GUNICORN_WORKER_OPTIONS
        short_options = ("-w",)
    elif server == "uwsgi":
        long_options = _UWSGI_PROCESS_OPTIONS
        short_options = ("-p",)
    else:
        return []

    counts: list[int] = []
    for index, token in enumerate(tokens):
        value: str | None = None
        if token in long_options or token in short_options:
            if index + 1 < len(tokens):
                value = tokens[index + 1]
        else:
            for option in long_options:
                prefix = f"{option}="
                if token.startswith(prefix):
                    value = token[len(prefix) :]
                    break
            if server == "gunicorn" and value is None and token.startswith("-w") and len(token) > 2:
                value = token[2:]
            if server == "uwsgi" and value is None and token.startswith("-p") and len(token) > 2:
                # uWSGI's compact -pN form configures its process count.
                value = token[2:]

        parsed = _positive_int(value)
        if parsed is not None:
            counts.append(parsed)
    return counts


def _argv_server_name(argv: Sequence[str]) -> str | None:
    """Identify the WSGI server explicitly named by *argv*, or ``None``.

    An explicit server executable is the strongest evidence. The ``python -m
    gunicorn`` / ``python -m uwsgi`` invocation forms are recognised too: when
    the argv[0] executable is a generic interpreter, letting an installed-but-
    unused ``uwsgi`` module decide the grammar would parse Gunicorn's ``-w``
    as unknown (fail-open single-worker verdict) and its ``-p`` pidfile option
    as a uWSGI process count (spurious abort).
    """
    if not argv:
        return None
    executable = os.path.basename(argv[0]).lower()
    if executable.startswith("gunicorn"):
        return "gunicorn"
    if executable.startswith("uwsgi"):
        return "uwsgi"
    for index, token in enumerate(argv[:-1]):
        if token != "-m":
            continue
        module = os.path.basename(argv[index + 1]).lower()
        if module.startswith("gunicorn"):
            return "gunicorn"
        if module.startswith("uwsgi"):
            return "uwsgi"
    return None


def _argv_is_uwsgi(argv: Sequence[str], uwsgi_module: Any) -> bool:
    """Identify an actual uWSGI command without guessing from generic flags."""
    server = _argv_server_name(argv)
    if server is not None:
        return server == "uwsgi"
    # No server is named by argv: fall back to the native module, which is the
    # only signal available when uWSGI embeds the application (e.g. --ini).
    return uwsgi_module is not None


def _resolve_uwsgi_module(uwsgi_module: Any) -> Any:
    """Load uWSGI's native module only when a caller did not supply one."""
    if uwsgi_module is not None:
        return uwsgi_module
    try:
        return importlib.import_module("uwsgi")
    except ImportError:
        return None


def _is_enabled_uwsgi_value(value: Any) -> bool:
    """Whether a uWSGI option value enables a feature such as cheaper mode."""
    while isinstance(value, (list, tuple)):
        value = value[-1] if value else None
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return True
    normalized = str(value or "").strip().lower()
    return bool(normalized) and normalized not in ("0", "false", "no", "off")


def _uwsgi_cheaper_is_configured(
    environ: Mapping[str, str], argv: Sequence[str], uwsgi_module: Any
) -> bool:
    """Return whether uWSGI's dynamic ``cheaper`` worker mode is enabled.

    Cheaper may spawn additional processes after startup, so it is incompatible
    with the application's process-local state even when ``cheaper-initial``
    happens to be one.  Reject the mode outright instead of trying to infer its
    future scaling ceiling from a mix of uWSGI settings.
    """
    if _is_enabled_uwsgi_value(environ.get("UWSGI_CHEAPER")):
        return True

    token_sets = [_tokens_from_env(environ, "UWSGI_CMD_ARGS")]
    if _argv_is_uwsgi(argv, uwsgi_module):
        token_sets.append(list(argv[1:]))
    for tokens in token_sets:
        for token in tokens:
            if token == "--cheaper" or (
                token.startswith("--cheaper=")
                and _is_enabled_uwsgi_value(token.split("=", 1)[1])
            ):
                return True

    try:
        options = uwsgi_module.opt
    except AttributeError:
        options = None
    if isinstance(options, Mapping):
        for key in ("cheaper", b"cheaper"):
            if key in options and _is_enabled_uwsgi_value(options[key]):
                return True
    return False


def _counts_from_uwsgi_module(uwsgi_module: Any) -> list[int]:
    """Read the active uWSGI process count when embedded by uWSGI itself.

    ``uwsgi --ini`` keeps its settings in the native module rather than in
    ``sys.argv``.  Checking the module closes that configuration-file bypass.
    The public values differ slightly between uWSGI versions, so inspect both
    attributes and the option mapping defensively.
    """
    if uwsgi_module is None:
        return []

    counts: list[int] = []
    for attr_name in ("numproc", "processes", "workers"):
        try:
            value = getattr(uwsgi_module, attr_name)
            if callable(value):
                value = value()
        except (AttributeError, TypeError, ValueError):
            continue
        parsed = _positive_int(value)
        if parsed is not None:
            counts.append(parsed)

    try:
        options = uwsgi_module.opt
    except AttributeError:
        options = None
    if isinstance(options, Mapping):
        for option_name in ("processes", "workers", "cheaper-initial"):
            for key in (option_name, option_name.encode("ascii")):
                value = options.get(key)
                if isinstance(value, (list, tuple)):
                    value = value[-1] if value else None
                parsed = _positive_int(value)
                if parsed is not None:
                    counts.append(parsed)
    return counts


def detect_configured_worker_count(
    *,
    environ: Mapping[str, str] | None = None,
    argv: Sequence[str] | None = None,
    uwsgi_module: Any = None,
) -> int:
    """Return the highest explicitly configured process count, or one.

    Taking the maximum is intentional: conflicting deployment inputs must not
    allow a multi-worker setting to be masked by an unrelated ``=1`` value.
    """
    source = os.environ if environ is None else environ
    command_argv = sys.argv if argv is None else argv
    counts = [
        parsed
        for env_name in _WORKER_ENV_NAMES
        if (parsed := _positive_int(source.get(env_name))) is not None
    ]
    uwsgi_module = _resolve_uwsgi_module(uwsgi_module)

    # Command-environment variables are server-specific, so never feed a
    # Gunicorn pidfile value through uWSGI's ``-p`` parser (or vice versa).
    counts.extend(
        _counts_from_command_tokens(
            _tokens_from_env(source, "GUNICORN_CMD_ARGS"), server="gunicorn"
        )
    )
    counts.extend(
        _counts_from_command_tokens(_tokens_from_env(source, "UWSGI_CMD_ARGS"), server="uwsgi")
    )
    argv_server = _argv_server_name(command_argv)
    if argv_server is None:
        argv_server = "uwsgi" if uwsgi_module is not None else "gunicorn"
    counts.extend(_counts_from_command_tokens(command_argv[1:], server=argv_server))
    counts.extend(_counts_from_uwsgi_module(uwsgi_module))
    return max(counts, default=1)


def enforce_single_worker(
    *,
    environ: Mapping[str, str] | None = None,
    argv: Sequence[str] | None = None,
    uwsgi_module: Any = None,
) -> int:
    """Raise when enabled validation finds an unsupported process count."""
    source = os.environ if environ is None else environ
    if not worker_validation_enabled(source):
        return 1
    command_argv = sys.argv if argv is None else argv
    resolved_uwsgi_module = _resolve_uwsgi_module(uwsgi_module)
    if _uwsgi_cheaper_is_configured(source, command_argv, resolved_uwsgi_module):
        raise MultiWorkerConfigurationError(
            "uWSGI cheaper mode is not supported because it can spawn additional "
            "processes after startup."
        )
    worker_count = detect_configured_worker_count(
        environ=source,
        argv=command_argv,
        uwsgi_module=resolved_uwsgi_module,
    )
    if worker_count > 1:
        raise MultiWorkerConfigurationError(
            f"Multi-worker mode detected (workers={worker_count}). "
            "This application uses in-memory singleton state and is only supported "
            "with a single worker process."
        )
    return worker_count
