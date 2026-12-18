import copy
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app_bg
from app import app, app_state


class TestLeaderElectionAndCacheSync(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.lock_path = Path(self.temp_dir) / ".mns_sync_leader.lock"

        # Backup global states
        self.original_leader_file = app_bg._LEADER_LOCK_FILE
        app_bg._LEADER_LOCK_FILE = None
        self.original_sync_leader = app_bg._is_sync_leader

    def tearDown(self):
        # Close any open lock file descriptor created during tests
        if app_bg._LEADER_LOCK_FILE is not None:
            try:
                app_bg._LEADER_LOCK_FILE.close()
            except Exception:
                pass
            app_bg._LEADER_LOCK_FILE = None

        shutil.rmtree(self.temp_dir)
        app_bg._is_sync_leader = self.original_sync_leader

    def test_try_acquire_atomic_lock_success(self):
        pid = 12345
        acquired = app_bg._try_acquire_atomic_lock(self.lock_path, pid)
        self.assertTrue(acquired)
        self.assertTrue(self.lock_path.exists())

        # Close the file handle before checking its contents so that Windows doesn't raise PermissionError
        if app_bg._LEADER_LOCK_FILE is not None:
            app_bg._LEADER_LOCK_FILE.close()
            app_bg._LEADER_LOCK_FILE = None

        with open(self.lock_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), str(pid))

    def test_atomic_lock_reclaim_never_unlinks_unverified_marker(self):
        """A failed stat must not skip identity verification before unlink.

        If the marker content changed between the stale read and the delete,
        the fresh leader marker must survive; otherwise two processes could
        both believe they are leader.
        """
        lock_path = self.lock_path
        lock_path.write_text("99999", encoding="utf-8")
        real_read_bytes = Path.read_bytes
        reads: list[bytes] = []

        def _racing_read_bytes(path_obj):
            data = real_read_bytes(path_obj)
            reads.append(data)
            # First read is the stale identity snapshot; afterwards a new
            # leader has rewritten the marker.
            return data if len(reads) == 1 else b"12345"

        def _failing_stat(path_obj, *args, **kwargs):
            raise OSError("transient stat failure")

        with (
            patch.object(Path, "stat", _failing_stat),
            patch.object(Path, "read_bytes", _racing_read_bytes),
            patch("bg.leader_election._pid_is_alive", side_effect=[False, True]),
        ):
            acquired = app_bg._try_acquire_atomic_lock(lock_path, 4242)

        self.assertFalse(acquired)
        self.assertTrue(lock_path.exists())
        self.assertEqual(lock_path.read_text(encoding="utf-8"), "99999")

    def test_try_acquire_leader_lock_truncation_prevention_and_sharing(self):
        pid_a = 10001
        pid_b = 10002

        # R1: _try_acquire_leader_lock now uses config_store.APP_DATA_DIR for
        # the lock file location. Patch that module attribute so the lock
        # ends up in the test's temp dir (the previous mock targeted
        # ``app_bg.Path``, which the implementation no longer calls).

        with patch("app_bg.APP_DATA_DIR", Path(self.temp_dir)):
            # Process A attempts to acquire lock
            with patch("os.getpid", return_value=pid_a):
                acquired_a = app_bg._try_acquire_leader_lock()
                self.assertTrue(acquired_a)

            # Process B attempts to acquire lock (simulating another process/thread)
            # In a different process, _LEADER_LOCK_FILE is None on startup.
            # We backup Process A's file handle and set it to None for Process B.
            file_handle_a = app_bg._LEADER_LOCK_FILE
            app_bg._LEADER_LOCK_FILE = None

            with patch("os.getpid", return_value=pid_b):
                acquired_b = app_bg._try_acquire_leader_lock()
                self.assertFalse(acquired_b)
                self.assertIsNone(app_bg._LEADER_LOCK_FILE)

            # Close Process A's file handle to release lock
            if file_handle_a is not None:
                file_handle_a.close()

            # Now that the lock is released, we can safely read the lock file
            with open(self.lock_path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), str(pid_a))

    def test_try_acquire_leader_lock_failure_releases_handle(self):
        """When lock acquisition fails, the file handle must be closed immediately."""
        with patch("app_bg.APP_DATA_DIR", Path(self.temp_dir)):
            opened_files = []
            real_open = open

            def tracking_open(*args, **kwargs):
                f = real_open(*args, **kwargs)
                opened_files.append(f)
                return f

            # Simulate lock collision by raising OSError in locking
            import bg.leader_election as le

            lock_patch_target = (
                "bg.leader_election.msvcrt.locking"
                if getattr(le, "msvcrt", None) is not None
                else "bg.leader_election.fcntl.flock"
            )
            with patch("builtins.open", side_effect=tracking_open):
                with patch(lock_patch_target, side_effect=OSError("Lock collision")):
                    acquired = app_bg._try_acquire_leader_lock()
                    self.assertFalse(acquired)
                    self.assertIsNone(app_bg._LEADER_LOCK_FILE)

            self.assertTrue(len(opened_files) > 0)
            for f in opened_files:
                self.assertTrue(f.closed, "Failed lock attempt must close opened file handle")

    def test_warm_payload_cache_from_disk_updates_current_stocks_cache(self):
        with app.app_context():
            from utils.disk_cache import StockDiskCache

            isolated_cache = StockDiskCache(
                cache_dir=Path(self.temp_dir) / "isolated_payloads",
                max_entries=256,
                default_ttl=3600,
            )
            with patch.object(app_state, "payload_disk_cache", isolated_cache):
                # Clear caches first
                with app_state.cache.sse_data_lock:
                    app_state.market.current_stocks_cache = {"us": [], "jp": [], "idx": []}
                    app_state.market.target_stocks_cache = {"us": [], "jp": [], "idx": []}

                # Set up target stock symbol and mock payload
                symbol = "TESTCOLLECT"
                market = "us"
                key = f"payload_{symbol}_{market}"
                payload = {
                    "symbol": symbol,
                    "name": "Test Collector Inc",
                    "price": 123.45,
                    "change": 1.23,
                    "market": market,
                    "snapshot_ts_ms": int(time.time() * 1000),
                }

                # Save mock payload to isolated disk cache
                isolated_cache.set(key, payload)

                # Mock load_user_stocks and set up in-memory user stocks
                with patch("app_bg.load_user_stocks"):
                    with app_state.market.user_stocks_lock:
                        original_user_us = app_state.market.user_us
                        app_state.market.user_us = {symbol: "Test Collector Inc"}

                    try:
                        # 1. First warm-up: current cache is empty, so it should be populated
                        app_bg._warm_payload_cache_from_disk()

                        with app_state.cache.sse_data_lock:
                            self.assertEqual(len(app_state.market.current_stocks_cache["us"]), 1)
                            self.assertEqual(
                                app_state.market.current_stocks_cache["us"][0]["symbol"], symbol
                            )
                            self.assertEqual(
                                app_state.market.current_stocks_cache["us"][0]["price"], 123.45
                            )

                        # 2. Modify disk cache with a new price (simulating master update)
                        updated_payload = copy.deepcopy(payload)
                        updated_payload["price"] = 999.99
                        isolated_cache.set(key, updated_payload)

                        # Clear last loaded mtimes to force reload
                        app_bg._last_loaded_mtimes.clear()

                        # 3. Second warm-up: current cache is cleared to simulate the
                        # empty-seed path. _warm_payload_cache_from_disk must seed
                        # current_stocks_cache from the freshly warmed target when current
                        # is empty. It must NOT clobber a non-empty current cache (that is
                        # owned by the interpolation loop).
                        with app_state.cache.sse_data_lock:
                            app_state.market.current_stocks_cache = {"us": [], "jp": [], "idx": []}

                        app_bg._warm_payload_cache_from_disk()

                        with app_state.cache.sse_data_lock:
                            self.assertEqual(len(app_state.market.current_stocks_cache["us"]), 1)
                            self.assertEqual(
                                app_state.market.current_stocks_cache["us"][0]["symbol"], symbol
                            )
                            # Verify it seeded the updated price from disk target
                            self.assertEqual(
                                app_state.market.current_stocks_cache["us"][0]["price"], 999.99
                            )
                    finally:
                        # Restore original user stocks
                        with app_state.market.user_stocks_lock:
                            app_state.market.user_us = original_user_us
                        # Clean up disk cache
                        isolated_cache.delete(key)
                        app_bg._last_loaded_mtimes.clear()


if __name__ == "__main__":
    unittest.main()
