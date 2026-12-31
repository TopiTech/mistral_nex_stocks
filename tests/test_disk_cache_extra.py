"""Coverage tests for utils/disk_cache.py — minimal, no tempfile or shutil.

Only tests internal methods that don't require disk I/O, or that can use
simple os.path operations without tempfile.
"""

from pathlib import Path


def test_entry_path_special_chars():
    """Special characters in key are replaced with underscores."""
    from utils.disk_cache import StockDiskCache

    # Use a non-existent path — only testing _entry_path, not I/O
    cache = StockDiskCache(cache_dir=Path("/_nonexistent_mns_dir_"), enable_cleanup=False)
    path = cache._entry_path("hist_^N225_3mo")
    assert "hist__N225_3mo" in str(path)
    assert str(path).endswith(".json")


def test_entry_path_long_key():
    """Keys longer than 200 chars are truncated."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=Path("/_nonexistent_mns_dir2_"), enable_cleanup=False)
    long_key = "a" * 100 + "!" * 150
    path = cache._entry_path(long_key)
    assert len(path.name) <= 205


def test_stats_nonexistent_dir():
    """stats() returns zero entries for a non-existent directory."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=Path("/_nonexistent_mns_stats_"), enable_cleanup=False)
    stats = cache.stats()
    assert stats["disk_cache_entries"] == 0


def test_cleanup_nonexistent_dir():
    """cleanup() on non-existent directory raises no error."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=Path("/_nonexistent_mns_clean_"), enable_cleanup=False)
    removed = cache.cleanup()
    assert removed == 0


def test_delete_prefix_nonexistent():
    """delete_prefix on empty directory returns 0."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=Path("/_nonexistent_mns_dp_"), enable_cleanup=False)
    removed = cache.delete_prefix("no_match")
    assert removed == 0


def test_delete_nonexistent_key():
    """delete on non-existent key returns False."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=Path("/_nonexistent_mns_del_"), enable_cleanup=False)
    assert not cache.delete("no_such_key")


def test_process_lock_posix_non_contention_error_surfaces_without_polling(tmp_path, monkeypatch):
    """A non-EAGAIN flock failure (EBADF/EIO/ENOLCK) is not contention.

    It must degrade immediately as DiskCacheLockTimeout instead of being
    polled for the full _PROCESS_LOCK_TIMEOUT_SEC budget as if the lock were
    merely busy.
    """
    import builtins
    import errno
    import time
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import pytest

    from utils import disk_cache

    cache = disk_cache.StockDiskCache(cache_dir=tmp_path / "cache", enable_cleanup=False)
    monkeypatch.setattr(disk_cache, "_PROCESS_LOCK_TIMEOUT_SEC", 5.0)

    fake_fcntl = SimpleNamespace(
        LOCK_EX=1,
        LOCK_UN=2,
        LOCK_NB=8,
        flock=MagicMock(side_effect=OSError(errno.EBADF, "bad file descriptor")),
    )
    real_import = builtins.__import__

    def import_without_fcntl(name, *args, **kwargs):
        if name == "fcntl":
            return fake_fcntl
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(disk_cache.os, "name", "posix")
    monkeypatch.setattr(builtins, "__import__", import_without_fcntl)
    started = time.monotonic()
    with pytest.raises(disk_cache.DiskCacheLockTimeout, match="bad file descriptor"):
        with cache._process_lock():
            raise AssertionError("body must not run without the lock")
    elapsed = time.monotonic() - started
    assert fake_fcntl.flock.call_count == 1
    assert elapsed < 1.0


def test_remove_fields_recursive_treats_bare_string_as_single_field(tmp_path):
    """A str argument is one field name, not an iterable of single characters."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=tmp_path / "c", enable_cleanup=False)
    cache.set("k", {"secret_field": "x", "s": 1, "other": {"secret_field": "y", "e": 2}})

    assert cache.remove_fields_recursive("secret_field") == 1
    assert cache.get("k") == {"s": 1, "other": {"e": 2}}


def test_stats_skips_disappearing_entry_instead_of_reporting_zero(tmp_path, monkeypatch):
    """One entry vanishing between glob and stat must not zero the whole report."""
    from pathlib import Path

    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=tmp_path / "c", enable_cleanup=False)
    cache.set("a", {"v": 1})
    real_entry = cache._entry_path("a")
    ghost = cache._cache_dir / "ghost_deadbeef.json"
    real_glob = Path.glob

    def glob_with_ghost(self, pattern):
        if self == cache._cache_dir and pattern == "*.json":
            return iter([real_entry, ghost])
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", glob_with_ghost)
    stats = cache.stats()
    assert stats["disk_cache_entries"] == 1
    assert stats["disk_cache_total_size_bytes"] == real_entry.stat().st_size


def test_set_deeply_nested_payload_skips_instead_of_raising(tmp_path):
    """RecursionError from json.dump on a pathologically deep payload is a
    degraded cache write (like TypeError), not an unhandled crash for callers."""
    from utils.disk_cache import StockDiskCache

    cache = StockDiskCache(cache_dir=tmp_path / "c", enable_cleanup=False)
    deep: list = []
    node = deep
    for _ in range(3000):
        child: list = []
        node.append(child)
        node = child

    cache.set("deep", deep)

    assert cache.get("deep") is None
    assert list((tmp_path / "c").glob("*.tmp")) == []
