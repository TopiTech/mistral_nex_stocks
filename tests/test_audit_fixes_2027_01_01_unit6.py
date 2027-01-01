"""Regression tests for Unit 6 (pre_command_guard stdin redirect, test_inventory check, native_host)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

from native_host import native_host as nh
from scripts import test_inventory


def _load_pre_command_guard():
    guard_path = Path(__file__).resolve().parents[1] / ".agents" / "scripts" / "pre_command_guard.py"
    spec = importlib.util.spec_from_file_location("pre_command_guard", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pre_command_guard_does_not_append_dot_on_stdin_redirect() -> None:
    """rg reading from stdin via '< file' must not have '.' appended."""
    guard = _load_pre_command_guard()
    rewritten = guard.process_command('rg "pattern" < input.txt')
    assert not rewritten.rstrip().endswith(" .")
    assert "< input.txt" in rewritten

    rewritten_attached = guard.process_command('rg "pattern" <input.txt')
    assert not rewritten_attached.rstrip().endswith(" .")


def test_test_inventory_check_detects_missing_markers(tmp_path: Path, monkeypatch) -> None:
    """--check must fail when README markers are missing or malformed."""
    fake_readme = tmp_path / "README.md"
    block = test_inventory.build_markdown(test_inventory.collect())
    # Put the block text in README WITHOUT the START/END markers.
    fake_readme.write_text(f"# Tests\n\n{block}\n", encoding="utf-8")
    monkeypatch.setattr(test_inventory, "README", fake_readme)
    assert test_inventory.main(["--check"]) == 1


def test_native_host_powershell_signature_uses_utf8_encoding() -> None:
    """_get_windows_powershell_signature must specify UTF-8 encoding to subprocess.run."""
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.stdout = '{"Status":"Valid","Subject":"CN=テスト発行者"}'

    with (
        patch.object(nh, "_get_windows_powershell_path", return_value="powershell.exe"),
        patch.object(nh, "_ps_module_path_env", return_value=None),
        patch.object(nh.subprocess, "run", return_value=fake_proc) as mock_run,
    ):
        sig = nh._get_windows_powershell_signature(r"C:\Program Files\Chrome\chrome.exe")

    assert sig == ("Valid", "CN=テスト発行者")
    _, kwargs = mock_run.call_args
    assert kwargs.get("encoding") == "utf-8"
    assert kwargs.get("errors") == "replace"
