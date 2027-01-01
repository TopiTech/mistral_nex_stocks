"""Regression tests for the scripts/CLI tooling around the app (w9).

Covers the verification-script tooling, the command-guard hook's encoding
robustness, the test-inventory ledger CLI's marker validation (covered beside
its module tests), and the launcher truthy-env parsing that is documented as
1/true/yes/on with surrounding whitespace ignored.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run_node(args: list[str], *, cwd: Path = ROOT, input_text: str | None = None):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to run the frontend verification tooling")
    return subprocess.run(
        [node, *args],
        cwd=str(cwd),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# scripts/_brace_matcher.mjs
# ---------------------------------------------------------------------------


def test_brace_matcher_keeps_async_modifier_when_extracting_declarations() -> None:
    """Async function declarations must stay evaluable (async keyword kept)."""
    probe = """
import { extractFunction } from "./scripts/_brace_matcher.mjs";

const source = [
  "async function loadValue(x) { const y = await Promise.resolve(x); return y; }",
  "export async function exportedAsync() { return await Promise.resolve(7); }",
  "function* gen() { yield 1; }",
].join("\\n");

const plain = extractFunction(source, "loadValue", "fixture.js");
if (!plain.startsWith("async function loadValue(")) {
  throw new Error("async keyword dropped: " + plain);
}
const runner = new Function(plain + "; return loadValue;")();
const value = await runner(21);
if (value !== 21) throw new Error("extracted async function lost semantics");

const exported = extractFunction(source, "exportedAsync", "fixture.js");
if (!exported.startsWith("async function exportedAsync(")) {
  throw new Error("exported async function must remain a script-valid declaration: " + exported);
}
const exportedRunner = new Function(exported + "; return exportedAsync;")();
if ((await exportedRunner()) !== 7) throw new Error("exported async extraction broke");

const generator = extractFunction(source, "gen", "fixture.js");
if (!generator.startsWith("function* gen(")) {
  throw new Error("generator star lost: " + generator);
}
console.log("OK");
"""
    result = _run_node(["--input-type=module", "-"], input_text=probe)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


# ---------------------------------------------------------------------------
# scripts/verify_ui_safety_contracts.mjs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_expression",
    [
        'JSON.parse(window.sessionStorage.getItem("k"))',
        'JSON.parse(globalThis.localStorage.getItem("k"))',
        'JSON.parse(self.sessionStorage.getItem("k"))',
    ],
)
def test_safety_contracts_flags_guarded_storage_parse_for_any_global_prefix(
    tmp_path: Path, bad_expression: str
) -> None:
    """The storage gate must cover window/globalThis/self-prefixed storage."""
    (tmp_path / "templates").mkdir()
    (tmp_path / "static" / "js").mkdir(parents=True)
    (tmp_path / "chrome_extension").mkdir()
    (tmp_path / "scripts").mkdir()
    shutil.copy(
        ROOT / "scripts" / "verify_ui_safety_contracts.mjs",
        tmp_path / "scripts" / "verify_ui_safety_contracts.mjs",
    )
    target = tmp_path / "static" / "js" / "storage_probe.js"
    target.write_text(
        f"function readValue() {{ return {bad_expression}; }}\n",
        encoding="utf-8",
    )
    result = _run_node([str(tmp_path / "scripts" / "verify_ui_safety_contracts.mjs")], cwd=tmp_path)
    assert result.returncode != 0, "unguarded storage parse was not flagged"
    assert "storage JSON.parse outside try/catch" in (result.stdout + result.stderr)

    target.write_text(
        f"function readValue() {{ try {{ return {bad_expression}; }} catch (_e) {{ return null; }} }}\n",
        encoding="utf-8",
    )
    guarded = _run_node(
        [str(tmp_path / "scripts" / "verify_ui_safety_contracts.mjs")], cwd=tmp_path
    )
    assert guarded.returncode == 0, guarded.stdout + guarded.stderr


# ---------------------------------------------------------------------------
# .agents/scripts/pre_command_guard.py
# ---------------------------------------------------------------------------


def test_pre_command_guard_keeps_rewrite_when_stdout_encoding_is_legacy() -> None:
    """ensure_ascii output survives cp932/cp1252 stdout without dropping the rewrite."""
    guard = ROOT / ".agents" / "scripts" / "pre_command_guard.py"
    payload = json.dumps(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": 'rg "🚀" src'}}}
    )
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp932"
    result = subprocess.run(
        [sys.executable, str(guard)],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout.strip())
    overwrite = response.get("overwrite")
    assert isinstance(overwrite, dict), result.stdout
    rewritten = overwrite.get("CommandLine", "")
    assert "--max-filesize 2M" in rewritten
    assert rewritten.endswith('"🚀" src')


# ---------------------------------------------------------------------------
# run_app.sh / run_app.bat truthy MNS_ALLOW_UNLOCKED parsing
# ---------------------------------------------------------------------------


def test_run_app_sh_accepts_documented_truthy_values_with_whitespace(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        launcher = (ROOT / "run_app.sh").read_text(encoding="utf-8")
        assert '|| [ "$allow_unlocked" = "on" ]' in launcher
        pytest.skip("bash is required to execute run_app.sh fallback parsing")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    python_stub = tmp_path / ".venv" / "bin" / "python"
    python_stub.write_text("#!/usr/bin/env bash\nexit 42\n", encoding="utf-8", newline="\n")
    os.chmod(python_stub, 0o755)
    shutil.copy(ROOT / "run_app.sh", tmp_path / "run_app.sh")

    env = dict(os.environ)
    # Hide uv so the fallback branch is exercised; keep bash/coreutils PATH.
    uv_bin = shutil.which("uv")
    if uv_bin:
        uv_dir = Path(uv_bin).resolve().parent
        env["PATH"] = os.pathsep.join(
            entry
            for entry in env.get("PATH", "").split(os.pathsep)
            if entry and Path(entry).resolve() != uv_dir
        )
    env["MNS_ALLOW_UNLOCKED"] = " ON "
    result = subprocess.run(
        [bash, str(tmp_path / "run_app.sh")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 42, (result.returncode, result.stdout, result.stderr)
    assert "falling back to system python" in result.stdout


def test_run_app_bat_accepts_documented_truthy_on_with_whitespace(tmp_path: Path) -> None:
    content = (ROOT / "run_app.bat").read_text(encoding="utf-8")
    assert 'if /I "!RAW_ALLOW!"=="on" (' in content
    assert 'for /f "tokens=1" %%A in ("!RAW_ALLOW!")' in content
    if os.name != "nt":
        pytest.skip("cmd.exe is required to execute the batch fallback parsing")

    shutil.copy(ROOT / "run_app.bat", tmp_path / "run_app.bat")
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    env = dict(os.environ)
    env["PATH"] = str(empty_dir)
    env["MNS_ALLOW_UNLOCKED"] = " ON "
    result = subprocess.run(
        ["cmd", "/c", str(tmp_path / "run_app.bat")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    combined = result.stdout + result.stderr
    assert "falling back to system python" in combined, combined
    assert "Refusing to start without lockfile" not in combined
