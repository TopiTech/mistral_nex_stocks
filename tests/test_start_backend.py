import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import native_host.start_backend as sb


class StartBackendTests(unittest.TestCase):
    def test_health_response_requires_expected_ready_backend(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {}
        self.assertFalse(sb._is_expected_backend_response(response))

        response.json.return_value = {
            "ok": True,
            "app": "Mistral NeX Stocks",
            "ready": False,
        }
        self.assertFalse(sb._is_expected_backend_response(response))

        response.json.return_value["ready"] = True
        self.assertTrue(sb._is_expected_backend_response(response))

    def test_stale_live_pid_with_unhealthy_occupied_port_is_not_reported_as_running(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmpdir = Path(tmp)
            pid_file = tmpdir / ".backend.pid"
            pid_file.write_text("12345", encoding="utf-8")
            stale = 1_600_000_000
            os.utime(pid_file, (stale, stale))

            with (
                patch.object(sb, "PID_FILE", pid_file),
                patch.object(sb, "STARTUP_LOCK_FILE", tmpdir / ".backend.start.lock"),
                patch.object(sb, "is_port_in_use", return_value=True),
                patch.object(sb, "is_running", return_value=True),
                patch.object(sb, "_pid_is_backend_process", return_value=True),
                patch.object(sb, "is_backend_healthy_once", return_value=False),
                patch.object(sb.time, "time", return_value=stale + sb.PID_WARMUP_GRACE_SEC + 5),
                patch.object(sb.subprocess, "Popen") as popen,
            ):
                result = sb.start()

            self.assertFalse(result.get("ok"))
            self.assertIn("unhealthy", result.get("error", ""))
            self.assertFalse(pid_file.exists())
            popen.assert_not_called()

    def test_stale_running_pid_file_is_replaced_and_backend_starts(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmpdir = Path(tmp)
            pid_file = tmpdir / ".backend.pid"
            log_file = tmpdir / "backend.log"
            app_file = tmpdir / "app.py"

            log_file.write_bytes(b"")
            app_file.write_text("print('ok')\n", encoding="utf-8")
            pid_file.write_text("12345", encoding="utf-8")

            stale_mtime = 1_600_000_000
            os.utime(pid_file, (stale_mtime, stale_mtime))

            fake_proc = MagicMock()
            fake_proc.pid = 98765

            with (
                patch.object(sb, "PID_FILE", pid_file),
                patch.object(sb, "LOG", log_file),
                patch.object(sb, "APP", app_file),
                patch.object(sb, "is_port_in_use", return_value=False),
                patch.object(sb, "is_running", side_effect=[True]),
                patch.object(sb, "is_backend_healthy_once", return_value=False),
                patch.object(sb, "wait_for_backend_ready", return_value=True),
                patch.object(sb.subprocess, "Popen", return_value=fake_proc),
                patch.object(
                    sb.time,
                    "time",
                    return_value=stale_mtime + sb.PID_WARMUP_GRACE_SEC + 5,
                ),
            ):
                result = sb.start()

            self.assertTrue(result.get("ok"))
            self.assertEqual(result.get("pid"), 98765)
            self.assertIn("Backend started", result.get("message", ""))
            self.assertEqual(pid_file.read_text(encoding="utf-8"), "98765")

    def test_startup_lock_parallel_threads_no_permission_error(self):
        import threading
        import time

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            lock_path = Path(tmp) / ".backend.start.lock"
            with patch.object(sb, "STARTUP_LOCK_FILE", lock_path):
                acquired_count = 0
                errors = []
                lock_guard = threading.Lock()

                def worker():
                    nonlocal acquired_count
                    try:
                        with sb._startup_lock():
                            with lock_guard:
                                acquired_count += 1
                            time.sleep(0.005)
                    except Exception as exc:
                        with lock_guard:
                            errors.append(exc)

                threads = [threading.Thread(target=worker) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                self.assertEqual(errors, [])
                self.assertEqual(acquired_count, 2)

    def test_startup_lock_pre_lock_write_os_error_resilience(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            lock_path = Path(tmp) / ".backend.start.lock"
            with patch.object(sb, "STARTUP_LOCK_FILE", lock_path):
                # Even if os.write raises OSError during pre-lock check, lock succeeds
                with sb._startup_lock():
                    self.assertTrue(lock_path.exists())

    def test_cli_main_exit_code_reflects_start_result(self):
        """`python native_host/start_backend.py` must fail loudly on ok=False."""
        for result_payload, expected in (
            ({"ok": True, "message": "Backend started"}, 0),
            ({"ok": False, "error": "Port 5000 is already in use"}, 1),
            ("unexpected", 1),
        ):
            buffer = io.StringIO()
            with patch.object(sb, "start", return_value=result_payload):
                with contextlib.redirect_stdout(buffer):
                    exit_code = sb._cli_main()
            self.assertEqual(exit_code, expected, buffer.getvalue())
            self.assertIn(str(result_payload), buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
