#!/usr/bin/env python3
"""バックエンドプロセス起動管理モジュール"""

import json
import logging
import os
import re
import socket
import stat
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, cast

import psutil
import requests

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# R1: Default backend log/PID/startup-lock to per-user runtime data dir.
try:
    from config_store import APP_DATA_DIR as _APP_DATA_DIR  # type: ignore

    _STATE_DIR = _APP_DATA_DIR
except Exception:  # pragma: no cover - defensive import fallback
    _STATE_DIR = ROOT
try:
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
LOG = _STATE_DIR / "backend.log"
# Keep references to detached backend processes so Popen.__del__ does not warn
# while they run, and reap them in daemon threads (POSIX zombies otherwise).
_DETACHED_BACKEND_PROCS: list[subprocess.Popen[Any]] = []


def _track_detached_backend_process(proc: subprocess.Popen[Any]) -> None:
    """Register *proc* for background reaping without faking its returncode."""
    _DETACHED_BACKEND_PROCS.append(proc)
    wait = getattr(proc, "wait", None)
    if not callable(wait):
        return

    def _reap() -> None:
        try:
            if os.name == "posix" and getattr(proc, "returncode", None) is not None:
                # The healthy-start path records returncode=0 as a compatibility
                # marker; Popen.wait() would return immediately without reaping.
                os.waitpid(proc.pid, 0)
            else:
                wait()
        except Exception:
            pass
        finally:
            try:
                _DETACHED_BACKEND_PROCS.remove(proc)
            except ValueError:
                pass

    threading.Thread(target=_reap, name="mns-backend-reaper", daemon=True).start()
PID_FILE = _STATE_DIR / ".backend.pid"
_LEGACY_PID_FILE = ROOT / ".backend.pid"
STARTUP_LOCK_FILE = _STATE_DIR / ".backend.start.lock"
_LEGACY_STARTUP_LOCK_FILE = ROOT / ".backend.start.lock"
# A-2 (cross-cutting twin of DATA-4): bound the POSIX startup-lock wait instead
# of an unbounded blocking flock(LOCK_EX). The Windows sibling already bounds
# the wait (msvcrt LK_LOCK retries then raises OSError, handled at
# native_host.py:1396), so parity means: retry within a ~10 s budget, then
# raise OSError — never hang a native-host process forever behind a wedged
# holder. Module-level constants so tests can shrink the budget.
_STARTUP_LOCK_MAX_RETRIES = 400
_STARTUP_LOCK_RETRY_DELAY_SEC = 0.025
PID_WARMUP_GRACE_SEC = 120
DEFAULT_BACKEND_PORT = 5000
MIN_BACKEND_PORT = 1
MAX_BACKEND_PORT = 65535
EXPECTED_HEALTH_APP = "Mistral NeX Stocks"

_LOG_FORMAT = "[%(asctime)s] %(levelname)s %(name)s: %(message)s"


class _RestrictiveRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler keeping log files owner-only on POSIX rotations."""

    def _open(self):
        if os.name != "nt":
            try:
                fd = os.open(
                    self.baseFilename,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                os.close(fd)
            except OSError:
                pass
        stream = super()._open()
        if os.name != "nt":
            try:
                os.chmod(self.baseFilename, 0o600)
            except OSError:
                pass
        return stream


def _temp_fallback_dir_name() -> str:
    """Scope the shared temp fallback directory to the current UID on POSIX."""
    if hasattr(os, "getuid"):
        return f"mistral_nex_stocks-{os.getuid()}"
    return "mistral_nex_stocks"


def _ensure_secure_fallback_dir(target_dir: Path) -> None:
    """Create *target_dir* safely with 0700 permissions and ownership checks on POSIX."""
    if hasattr(os, "getuid"):
        if target_dir.is_symlink():
            raise OSError(f"Refusing symlink temp log directory: {target_dir}")
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(target_dir)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise OSError(f"Temp log directory not owned by current user: {target_dir}")
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            pass
    else:
        target_dir.mkdir(parents=True, exist_ok=True)


def _build_backend_log_handler(log_path: Path) -> logging.Handler:
    """Create an OSError-safe rotating log handler with temp/stderr fallback."""
    temp_fallback = Path(tempfile.gettempdir()) / _temp_fallback_dir_name() / log_path.name
    candidates = [
        (log_path, False),
        (temp_fallback, True),
    ]
    formatter = logging.Formatter(_LOG_FORMAT)
    for candidate, enforce_secure_dir in candidates:
        try:
            if enforce_secure_dir:
                _ensure_secure_fallback_dir(candidate.parent)
            else:
                candidate.parent.mkdir(parents=True, exist_ok=True)
            handler = _RestrictiveRotatingFileHandler(
                str(candidate),
                maxBytes=2 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            handler.setFormatter(formatter)
            return handler
        except OSError:
            continue
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    return stream_handler


logger = logging.getLogger("native_host.start_backend")
if not logger.handlers:
    logger.addHandler(_build_backend_log_handler(LOG))
logger.setLevel(logging.INFO)
logger.propagate = False


def _is_expected_health_payload(data: Any) -> bool:
    """Return whether a decoded health body identifies a ready instance."""
    return (
        isinstance(data, dict)
        and data.get("ok") is True
        and data.get("app") == EXPECTED_HEALTH_APP
        and data.get("ready") is True
    )


def _is_expected_backend_response(response: requests.Response) -> bool:
    """Return whether a health response identifies a ready application instance."""
    if not 200 <= int(getattr(response, "status_code", 0)) < 300:
        return False
    try:
        data = response.json()
    except (ValueError, TypeError):
        return False
    return _is_expected_health_payload(data)


_HEALTH_MAX_BODY_BYTES = 64 * 1024


def _bounded_health_check(url: str, timeout_sec: float) -> bool:
    """Probe one loopback health URL under a real wall-clock deadline.

    ``requests``' ``timeout`` bounds each socket operation, not the whole
    request: a listener that trickles bytes can hold the caller - and the
    cross-process startup lock it holds - far past the budget. Stream the
    body and abort once the monotonic deadline is exceeded.
    """
    budget = max(0.1, float(timeout_sec))
    deadline = time.monotonic() + budget
    resp: requests.Response | None = None
    try:
        resp = requests.get(
            url,
            headers={"Cache-Control": "no-store"},
            timeout=budget,
            # Loopback health checks must never be routed through an
            # HTTP_PROXY inherited from the user's environment.
            proxies={"http": "", "https": ""},
            stream=True,
        )
        status_code = int(getattr(resp, "status_code", 0))
        body = bytearray()
        # Read one byte at a time: http.client's buffered reader blocks until
        # the requested amount arrives, so a larger chunk size would let a
        # trickling listener hold us past the deadline inside a single read.
        for chunk in resp.iter_content(chunk_size=1):
            if time.monotonic() > deadline:
                logger.debug("Health check exceeded its deadline url=%s", url)
                return False
            if not chunk:
                continue
            body.extend(chunk)
            if len(body) > _HEALTH_MAX_BODY_BYTES:
                logger.debug("Health check body too large url=%s", url)
                return False
        if time.monotonic() > deadline:
            return False
        payload = json.loads(bytes(body).decode("utf-8"))
        return 200 <= status_code < 300 and _is_expected_health_payload(payload)
    except (requests.RequestException, OSError, ValueError, TypeError):
        return False
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                logger.debug("Failed to close health check response")


def get_backend_port() -> int:
    """バックエンドポート番号を環境変数から取得

    本体側 (constants.BACKEND_PORT) と同じ 1..65535 の範囲へ補正する。
    範囲外・非数値の設定は既定ポートへフォールバックし、socket 接続確認で
    OverflowError を起こさないようにする。
    """
    port_text = os.environ.get("MNS_BACKEND_PORT", "").strip()
    if port_text:
        try:
            port = int(port_text)
        except ValueError:
            port = 0
        if MIN_BACKEND_PORT <= port <= MAX_BACKEND_PORT:
            return port
        logger.warning(
            "Invalid MNS_BACKEND_PORT value %r (must be %d..%d); falling back to default %s",
            port_text,
            MIN_BACKEND_PORT,
            MAX_BACKEND_PORT,
            DEFAULT_BACKEND_PORT,
        )
    return DEFAULT_BACKEND_PORT


def is_port_in_use(port: int) -> bool:
    """指定ポートが使用中か確認"""
    for host in ("127.0.0.1", "localhost"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def is_running(pid: int) -> bool:
    """PIDが実行中か確認"""
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        # Filters out zombie and dead process states
        if proc.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return False
        return proc.is_running()
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        # Access denied indicates the process exists and is running under other credentials
        return True
    except Exception as exc:
        logger.debug("is_running check failed for pid=%s: %s", pid, exc)
        return False


def _pid_is_backend_process(pid: int) -> bool | None:
    """Return whether *pid* is this application's backend process.

    ``True``/``False`` are definitive; ``None`` means the process exists but
    its command line could not be inspected (for example ``AccessDenied``).
    A PID file alone only proves that *some* process with that PID is alive:
    after a crash the OS can reuse the PID for an unrelated program, which
    used to make ``start()`` report ``warming_up`` forever instead of spawning
    the backend.
    """
    try:
        proc = psutil.Process(pid)
        cmdline = proc.cmdline()
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        return None
    except Exception as exc:
        logger.debug("PID identity check failed for pid=%s: %s", pid, exc)
        return None
    if not cmdline:
        return False
    expected_app_resolved = (
        Path(APP).resolve()
        if isinstance(APP, (str, os.PathLike))
        else None
    )
    expected_entry_norms = (
        {
            os.path.normcase(str(expected_app_resolved)),
            os.path.normcase(str(expected_app_resolved.with_name("wsgi.py"))),
        }
        if expected_app_resolved is not None
        else None
    )
    expected_dir_norm = (
        os.path.normcase(str(expected_app_resolved.parent))
        if expected_app_resolved is not None
        else None
    )
    proc_cwd: str | None = None
    proc_cwd_checked = False

    def _resolve_proc_cwd() -> str | None | object:
        nonlocal proc_cwd, proc_cwd_checked
        if not proc_cwd_checked:
            proc_cwd_checked = True
            try:
                raw_cwd = proc.cwd()
                if isinstance(raw_cwd, str) and raw_cwd:
                    proc_cwd = raw_cwd
            except psutil.NoSuchProcess:
                return False
            except (psutil.AccessDenied, OSError):
                return None
        if not proc_cwd:
            return False
        return proc_cwd

    for idx, arg in enumerate(cmdline):
        if idx == 0 and len(cmdline) > 1:
            continue
        try:
            if isinstance(arg, str) and arg.strip().lower() == "wsgi:app":
                if expected_dir_norm is None:
                    return True
                cwd_state = _resolve_proc_cwd()
                if cwd_state is False or cwd_state is None:
                    return cwd_state
                if os.path.normcase(str(Path(str(cwd_state)).resolve())) == expected_dir_norm:
                    return True
                continue
            arg_path = Path(arg)
            if arg_path.name.lower() not in ("app.py", "wsgi.py"):
                continue
            if expected_entry_norms is None:
                return True
            if arg_path.is_absolute():
                candidate = arg_path.resolve()
            else:
                cwd_state = _resolve_proc_cwd()
                if cwd_state is False or cwd_state is None:
                    return cwd_state
                candidate = (Path(str(cwd_state)) / arg_path).resolve()
            if os.path.normcase(str(candidate)) in expected_entry_norms:
                return True
        except (TypeError, ValueError, OSError):
            continue
    return False


def _pid_is_descendant_of(pid: int, ancestor_pid: int) -> bool:
    """Return whether *pid* is *ancestor_pid* or one of its descendants.

    The Windows venv ``pythonw.exe`` is a redirector: it starts the base
    interpreter as a child, so the PID recorded when spawning the backend
    differs from the PID that actually owns the listening socket.
    """
    if pid == ancestor_pid:
        return True
    try:
        proc = psutil.Process(pid)
        return any(parent.pid == ancestor_pid for parent in proc.parents())
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError) as exc:
        logger.debug("PID ancestry check failed for pid=%s: %s", pid, exc)
        return False
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Unexpected PID ancestry check failure for pid=%s: %s", pid, exc)
        return False


def get_backend_verification(port: int | None = None) -> bool | None:
    """Return whether the listening port belongs to this app's backend PID.

    ``True`` means the PID file points at a live ``app.py`` process (or a
    process it launched, such as a venv launcher's child) that owns the
    listening socket. ``False`` means the PID file points at
    an unrelated process, or another process owns the port. ``None`` means the
    check is unavailable (no PID file, psutil permission denied, or an OS that
    cannot map socket owners to PIDs), so callers keep the legacy health-only
    behavior instead of breaking manually started backends.
    """
    target_port = get_backend_port() if port is None else port
    pid_source = PID_FILE if PID_FILE.exists() else _LEGACY_PID_FILE
    if not pid_source.exists():
        return None
    corrupt_pid = False
    try:
        pid = int(pid_source.read_text(encoding="utf-8").strip())
    except (OSError, TypeError, ValueError):
        pid = -1
        corrupt_pid = True
    identity = False if corrupt_pid else _pid_is_backend_process(pid)
    stale_pid = corrupt_pid or (identity is False and not is_running(pid))
    reused_pid = identity is False and not stale_pid
    if identity is None:
        return None
    try:
        connections = psutil.net_connections(kind="inet")
    except (psutil.AccessDenied, OSError):
        return False if reused_pid else None
    unknown_owner = False
    saw_matching_port = False
    for connection in connections:
        local = getattr(connection, "laddr", None)
        if local is None or getattr(local, "port", None) != target_port:
            continue
        status = getattr(connection, "status", None)
        if (
            status is not None
            and status != getattr(psutil, "CONN_LISTEN", "LISTEN")
            and str(status).upper() != "LISTEN"
        ):
            continue
        saw_matching_port = True
        connection_pid = getattr(connection, "pid", None)
        if connection_pid is None:
            unknown_owner = True
            continue
        if stale_pid or reused_pid:
            # Stale, corrupt, or OS-reused .backend.pid: verify the live
            # listener on target_port directly so a verified running backend
            # isn't masked while a foreign/reused process remains False.
            if reused_pid and connection_pid == pid:
                return False
            listener_identity = _pid_is_backend_process(connection_pid)
            if listener_identity is True:
                return True
            if listener_identity is None:
                if reused_pid:
                    return False
                unknown_owner = True
                continue
            return False
        if connection_pid == pid:
            return True
        # Accept a verified app.py descendant of the recorded PID: venv
        # launchers hand the socket to a child while the PID file keeps the
        # launcher PID that subprocess.Popen returned.
        if _pid_is_descendant_of(
            connection_pid, pid
        ) and _pid_is_backend_process(connection_pid) is True:
            return True
    if unknown_owner or (stale_pid and not saw_matching_port):
        return None
    return False


def wait_for_backend_ready(timeout_sec: float = 20.0) -> bool:  # 個人利用向けに最適化
    """バックエンドのヘルスチェックが通るまで待機"""
    # Elapsed-time budget: a wall-clock jump must neither shorten the wait nor
    # keep this loop polling for hours.
    deadline = time.monotonic() + timeout_sec
    port = get_backend_port()
    health_urls = [
        f"http://127.0.0.1:{port}/api/health",
        f"http://localhost:{port}/api/health",
    ]
    while time.monotonic() < deadline:
        for url in health_urls:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if _bounded_health_check(url, min(1.5, remaining)):
                return True
        time.sleep(0.35)
    return False


def is_backend_healthy_once(timeout_sec: float = 1.5) -> bool:
    """バックエンドのヘルスチェックを1回だけ実行"""
    port = get_backend_port()
    health_urls = [
        f"http://127.0.0.1:{port}/api/health",
        f"http://localhost:{port}/api/health",
    ]
    for url in health_urls:
        if _bounded_health_check(url, timeout_sec):
            return True
    return False


@contextmanager
def _startup_lock():
    """Serialize startup check/spawn/PID update across native-host processes."""
    STARTUP_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        msvcrt_module = cast(Any, msvcrt)
        fd = os.open(str(STARTUP_LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"L")
                    os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt_module.locking(fd, msvcrt_module.LK_LOCK, 1)
            locked = True
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"L")
                    os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass
            yield
        finally:
            if locked:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt_module.locking(fd, msvcrt_module.LK_UNLCK, 1)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
    else:
        import errno as _errno
        import fcntl  # pylint: disable=import-error

        _lock_fd = os.open(str(STARTUP_LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            lock_handle = os.fdopen(_lock_fd, "a+", encoding="utf-8")
        except Exception:
            os.close(_lock_fd)
            raise
        with lock_handle:
            # A-2 (DATA-4 twin): bounded LOCK_EX|LOCK_NB retries with OSError
            # on budget exhaustion — same failure class the Windows LK_LOCK
            # timeout already produces, so native_host's handler covers both.
            for attempt in range(_STARTUP_LOCK_MAX_RETRIES):
                try:
                    fcntl.flock(  # type: ignore[attr-defined]
                        lock_handle.fileno(),
                        fcntl.LOCK_EX | fcntl.LOCK_NB,  # type: ignore[attr-defined]
                    )
                    break
                except OSError as fl_err:
                    if getattr(fl_err, "errno", None) not in (
                        _errno.EAGAIN,
                        _errno.EWOULDBLOCK,
                    ):
                        raise
                    if attempt == _STARTUP_LOCK_MAX_RETRIES - 1:
                        raise OSError(
                            _errno.EWOULDBLOCK, "startup lock busy"
                        ) from fl_err
                    time.sleep(_STARTUP_LOCK_RETRY_DELAY_SEC)
            try:
                yield
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]


def _start(extension_id=None):
    """バックエンドプロセスを起動または既存起動を確認"""
    # 環境変数で起動元拡張機能のオリジンをバックエンドに伝える
    env = os.environ.copy()
    port = get_backend_port()
    # The backend must inherit the same normalized port used by the native
    # host's health checks and returned to the browser extension.
    env["MNS_BACKEND_PORT"] = str(port)
    if isinstance(extension_id, str):
        extension_id = extension_id.strip()
        if re.fullmatch(r"[a-z0-9]{32}", extension_id):
            env["MNS_EXTENSION_ORIGIN"] = f"chrome-extension://{extension_id}"
        else:
            logger.warning("Invalid extensionId passed to start_backend: %r", extension_id)
    # 実際に応答があるかどうかも含めて判定
    port_in_use = is_port_in_use(port)

    # R1: Honor a legacy project-root PID file when present, so an instance
    # started by an older version of the native host can still be detected.
    legacy_pid_text: str | None = None
    try:
        if not PID_FILE.exists() and _LEGACY_PID_FILE.exists():
            legacy_pid_text = _LEGACY_PID_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        legacy_pid_text = None

    pid_source: Path | None
    if PID_FILE.exists():
        pid_source = PID_FILE
    elif legacy_pid_text is not None:
        pid_source = _LEGACY_PID_FILE
    else:
        pid_source = None
    if pid_source is not None:
        try:
            pid_text = pid_source.read_text(encoding="utf-8").strip()
            if pid_text:
                pid = int(pid_text)
                if is_running(pid):
                    # A live PID is not proof that it owns the backend: after a
                    # crash the OS can reuse the PID for an unrelated program.
                    # Reject that case BEFORE trusting healthy/port_in_use so an
                    # unrelated process can never mask a missing/foreign server.
                    pid_identity = _pid_is_backend_process(pid)
                    if pid_identity is False:
                        logger.warning(
                            "PID file %s points to an unrelated process (pid=%s); "
                            "removing stale PID file.",
                            pid_source,
                            pid,
                        )
                        pid_source.unlink(missing_ok=True)
                    else:
                        healthy = is_backend_healthy_once(timeout_sec=1.5)
                        if healthy:
                            return {
                                "ok": True,
                                "message": f"Already running (pid={pid})",
                                "pid": pid,
                                "port": port,
                            }
                        try:
                            pid_file_age_sec = max(
                                0.0, time.time() - float(pid_source.stat().st_mtime)
                            )
                        except (OSError, TypeError, ValueError):
                            # Unknown age must not be treated as "fresh warming up"
                            # forever; fall back to the stale path.
                            pid_file_age_sec = PID_WARMUP_GRACE_SEC + 1.0
                        if port_in_use:
                            # A backend that has bound the port but is still
                            # warming up must not be mistaken for a foreign
                            # listener: the first start() call returns
                            # warming_up, and a second call during bootstrap used
                            # to delete the live PID file and report an error.
                            if pid_file_age_sec <= PID_WARMUP_GRACE_SEC:
                                logger.info(
                                    "Backend port %s is bound while PID %s is still "
                                    "warming up (age=%.1fs).",
                                    port,
                                    pid,
                                    pid_file_age_sec,
                                )
                                return {
                                    "ok": True,
                                    "message": (
                                        f"Backend process is still starting (pid={pid});"
                                        " waiting for health check."
                                    ),
                                    "pid": pid,
                                    "port": port,
                                    "warming_up": True,
                                }
                            logger.warning(
                                "Backend port %s is occupied but health check failed; "
                                "PID %s is not accepted as a healthy backend.",
                                port,
                                pid,
                            )
                            pid_source.unlink(missing_ok=True)
                            return {
                                "ok": False,
                                "error": f"Port {port} is already in use by an unhealthy process.",
                                "port": port,
                            }
                        # PID が生きていてもヘルス応答が長時間得られない場合は
                        # PID再利用や別プロセス混入を疑い、古いPID情報として破棄する。
                        elif pid_file_age_sec > PID_WARMUP_GRACE_SEC:
                            logger.warning(
                                "Stale backend PID detected (pid=%s age=%.1fs). Removing pid file.",
                                pid,
                                pid_file_age_sec,
                            )
                            pid_source.unlink(missing_ok=True)
                        else:
                            return {
                                "ok": True,
                                "message": (
                                    f"Backend process is still starting (pid={pid});"
                                    " waiting for health check."
                                ),
                                "pid": pid,
                                "port": port,
                                "warming_up": True,
                            }
            # 実行中でない場合は古いPIDファイルを削除
            pid_source.unlink(missing_ok=True)
        except ValueError:
            logger.warning("Corrupt PID file %s; removing", pid_source, exc_info=True)
            try:
                pid_source.unlink(missing_ok=True)
            except OSError:
                pass
        except OSError:
            logger.warning("Failed to read/cleanup stale pid file: %s", pid_source, exc_info=True)

    if port_in_use:
        if is_backend_healthy_once(timeout_sec=1.5):
            return {
                "ok": True,
                "message": f"Already running (detected healthy backend on port {port})",
                "pid": None,
                "port": port,
                "detected_by_health": True,
            }
        return {
            "ok": False,
            "error": f"Port {port} is already in use by another process.",
            "port": port,
        }

    python_exe = sys.executable or "python"
    if os.name == "nt" and python_exe.lower().endswith("python.exe"):
        pythonw_cand = Path(python_exe).with_name("pythonw.exe")
        if pythonw_cand.exists():
            python_exe = str(pythonw_cand)

    kwargs: dict[str, Any] = {
        "cwd": str(ROOT),
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":  # pragma: no cover
        # DETACHED_PROCESS (0x8): 親の stdin/stdout/stderr から切り離す
        # CREATE_NEW_PROCESS_GROUP (0x200): 独立したプロセスグループで起動（シグナル伝播を防ぐ）
        # CREATE_BREAKAWAY_FROM_JOB (0x01000000): 親プロセスの Job Object から離脱してバックグラウンド生存を保証
        # CREATE_NO_WINDOW (0x08000000): ウィンドウ非表示でバックグラウンド実行
        detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        create_new_process_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        create_breakaway_from_job = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs["creationflags"] = (
            detached_process
            | create_new_process_group
            | create_breakaway_from_job
            | create_no_window
        )
    else:
        kwargs["start_new_session"] = True

    kwargs["env"] = env
    try:
        proc = subprocess.Popen([python_exe, str(APP)], **kwargs)  # pylint: disable=consider-using-with
    except OSError as exc:
        if os.name == "nt" and "creationflags" in kwargs:
            logger.debug(
                "Initial backend spawn failed with breakaway flags (%s); retrying without breakaway",
                exc,
            )
            kwargs["creationflags"] = detached_process | create_new_process_group | create_no_window
            proc = subprocess.Popen([python_exe, str(APP)], **kwargs)  # pylint: disable=consider-using-with
        else:
            raise

    # Health probe below decides whether to track as detached.
    # Avoid spawning a reaper thread before wait_for_backend_ready / returncode=0.

    tmp_pid = PID_FILE.with_suffix(".tmp")
    try:
        tmp_pid.write_text(str(proc.pid), encoding="utf-8")
        os.replace(tmp_pid, PID_FILE)
    except OSError as exc:
        logger.warning("Failed to write PID file atomically: %s", exc)
        try:
            PID_FILE.write_text(str(proc.pid), encoding="utf-8")
        except OSError:
            pass
    finally:
        # Remove the staging file even when os.replace fails (permission error,
        # AV scanner, read-only runtime dir): the fallback write above must not
        # leave a stale .backend.tmp behind on every failed promotion.
        try:
            tmp_pid.unlink(missing_ok=True)
        except OSError:
            pass
    # The backend is launched detached; the extension already polls /api/health
    # after this call, so we must NOT block the native host's synchronous message
    # loop for up to 20s here (Chrome's native-messaging timeout is shorter). Return
    # "starting" immediately and let the caller poll. We only do a very short health
    # probe so an instantly-healthy backend still reports ok without extra round trips.
    if wait_for_backend_ready(timeout_sec=2.0):
        proc.returncode = 0
        _track_detached_backend_process(proc)
        return {
            "ok": True,
            "message": f"Backend started (pid={proc.pid})",
            "pid": proc.pid,
            "port": port,
        }

    if is_running(proc.pid):
        proc.returncode = 0
        _track_detached_backend_process(proc)
        return {
            "ok": True,
            "message": (
                f"Backend is still starting (pid={proc.pid});"
                " health check will be retried by the extension."
            ),
            "pid": proc.pid,
            "port": port,
            "warming_up": True,
        }

    PID_FILE.unlink(missing_ok=True)
    exit_code = proc.poll()
    if exit_code is not None:
        error_msg = f"Backend process exited with code {exit_code} before becoming healthy."
    else:
        error_msg = "Backend process exited before becoming healthy."
    logger.error("%s (pid=%s)", error_msg, proc.pid)
    return {
        "ok": False,
        "error": error_msg,
        "port": port,
    }


def start(extension_id=None):
    """Run startup lifecycle while holding the cross-process startup lock."""
    with _startup_lock():
        return _start(extension_id)


def _cli_main() -> int:
    """Print the start result and surface failure in the process exit code."""
    result = start()
    print(result)
    return 0 if isinstance(result, dict) and result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
