"""Regression tests for Unit 6 review fixes (REV-25, REV-26)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def _load_guard():
    guard_path = ROOT_DIR / ".agents" / "scripts" / "pre_command_guard.py"
    spec = importlib.util.spec_from_file_location("pre_command_guard_rev25_26", guard_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rev25_tokenize_args_preserves_empty_quoted_tokens():
    """REV-25: empty quoted args must not drop out and cause erroneous '.' path injection."""
    guard = _load_guard()

    assert guard._tokenize_args('--replace "" foo src/') == ["--replace", "", "foo", "src/"]
    assert guard._tokenize_args("'' src/") == ["", "src/"]

    rewritten_replace = guard.process_command('rg --replace "" foo src/')
    assert not rewritten_replace.rstrip().endswith(" ."), rewritten_replace

    rewritten_ctx = guard.process_command('rg --context-separator "" foo src/')
    assert not rewritten_ctx.rstrip().endswith(" ."), rewritten_ctx

    rewritten_empty_pat = guard.process_command('rg "" src/')
    assert not rewritten_empty_pat.rstrip().endswith(" ."), rewritten_empty_pat

    # Single empty pattern with no path must still get '.' appended.
    rewritten_no_path = guard.process_command('rg ""')
    assert rewritten_no_path.rstrip().endswith(" ."), rewritten_no_path


def test_rev26_windows_trailing_backslash_path_closes_quote_before_chain():
    """REV-26: PowerShell trailing backslash in quoted Windows path must not swallow ';'."""
    guard = _load_guard()

    cmd = r'cd "C:\repo\" ; rg "foo"'
    segments = guard._split_shell_segments(cmd)
    assert len(segments) == 2
    assert segments[0][1] == ";"
    assert 'rg "foo"' in segments[1][0]

    rewritten = guard.process_command(cmd)
    assert "--glob" in rewritten
    assert rewritten.rstrip().endswith(" ."), rewritten

    # POSIX escaped quote inside pattern must remain intact.
    posix_cmd = r'rg "say \"hi\"" src/'
    posix_tokens = guard._tokenize_args(r'"say \"hi\"" src/')
    assert posix_tokens == ['say "hi"', "src/"]
    posix_rewritten = guard.process_command(posix_cmd)
    assert not posix_rewritten.rstrip().endswith(" ."), posix_rewritten

    # Trailing comment after a quoted Windows path splits cleanly too.
    args_part, comment_part = guard._split_trailing_comment(r'"C:\repo\" # comment')
    assert args_part == r'"C:\repo\"'
    assert comment_part == " # comment"
