"""Regression guards for CI configuration and repository metadata."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_USES_REF = re.compile(r"^\s*uses:\s*([^\s#]+)", re.MULTILINE)
_IMMUTABLE_ACTION_REF = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def test_all_github_actions_are_pinned_to_full_commit_shas():
    """A mutable tag can change CI behavior without a repository code change."""
    violations = []
    workflows_dir = ROOT / ".github" / "workflows"
    for workflow in sorted(workflows_dir.glob("*.y*ml")):
        contents = workflow.read_text(encoding="utf-8")
        for action_ref in _USES_REF.findall(contents):
            if not _IMMUTABLE_ACTION_REF.fullmatch(action_ref):
                violations.append(f"{workflow.relative_to(ROOT)}: {action_ref}")

    assert not violations, "GitHub Actions must be pinned to full commit SHAs:\n" + "\n".join(
        violations
    )


def test_ci_verifies_exported_production_requirements():
    """Prevent removal of the CI check that catches stale requirements exports."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "Verify exported production requirements" in workflow
    assert "uv export --locked --no-hashes --no-dev" in workflow
    assert "requirements-locked.generated.txt" in workflow


def test_unix_launcher_is_tracked_as_executable():
    """A shebang launcher must remain executable after a POSIX Git checkout."""
    result = subprocess.run(
        ["git", "ls-files", "--stage", "--", "run_app.sh"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    entries = result.stdout.splitlines()
    assert len(entries) == 1, result.stdout
    assert entries[0].split(maxsplit=1)[0] == "100755", entries[0]

# ---------------------------------------------------------------------------
# Toolchain / manifest drift guards (2026-12-31 review)
# ---------------------------------------------------------------------------

_PACKAGE_JSON = ROOT / "package.json"
_PACKAGE_LOCK = ROOT / "package-lock.json"


def _package_manifest() -> dict:
    return json.loads(_PACKAGE_JSON.read_text(encoding="utf-8"))


def _version_tuple(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", raw)[:3])


def test_prettier_gate_is_shared_between_package_json_and_ci():
    """CI and `npm run build` must execute the same format:check script.

    A copy-pasted glob list drifted before (the CONTRIBUTING instructions had
    already lost api_client.ts and eslint.config.mjs); keeping the globs in one
    package.json script removes that failure mode.
    """
    scripts = _package_manifest()["scripts"]
    assert "format:check" in scripts
    assert "static/js/api_client.ts" in scripts["format:check"]
    assert "eslint.config.mjs" in scripts["format:check"]
    assert scripts["build"].endswith("npm run format:check")
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "run: npm run format:check" in workflow
    assert "npx prettier --check" not in workflow


def test_package_lock_matches_manifest_and_pins_patched_overrides():
    """package-lock.json must satisfy package.json exactly, including overrides."""
    manifest = _package_manifest()
    lock = json.loads(_PACKAGE_LOCK.read_text(encoding="utf-8"))
    root_entry = lock["packages"][""]
    assert root_entry["devDependencies"] == manifest["devDependencies"]
    for name, version in manifest["devDependencies"].items():
        entry = lock["packages"].get(f"node_modules/{name}")
        assert entry is not None, f"{name} missing from package-lock.json"
        assert entry["version"] == version, (name, entry["version"], version)

    # The override must keep minimatch on the fixed 11.x line (the previously
    # locked 11.0.10 fell inside the 11.0.0-11.0.24 advisory range).
    minimatch = lock["packages"]["node_modules/minimatch"]["version"]
    assert _version_tuple(minimatch) >= (11, 0, 25), minimatch
    assert _version_tuple(minimatch) >= _version_tuple(
        manifest["overrides"]["minimatch"].lstrip("^~>=")
    ), (minimatch, manifest["overrides"]["minimatch"])


def test_package_manifest_is_private_and_declares_node_engine():
    """An accidental npm publish must be impossible and the Node floor documented."""
    manifest = _package_manifest()
    assert manifest.get("private") is True
    assert _version_tuple(manifest["engines"]["node"]) >= (20, 11)


def test_gitignore_ignores_all_dotenv_variants_but_keeps_the_example():
    """Secret-bearing .env.local / .env.production files must never be committed."""
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "\n.env\n" in gitignore
    assert "\n.env.*\n" in gitignore
    assert "\n!.env.example\n" in gitignore
    for ignored_name in (".env", ".env.local", ".env.production"):
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", "-q", ignored_name],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{ignored_name} is not ignored: {result.stderr}"
    example = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", ".env.example"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert example.returncode == 1, ".env.example must stay trackable"


def test_env_example_tracks_only_commented_templates():
    """The committed env template must never carry active secret values."""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert text.endswith("\n")
    active_lines = [
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not active_lines, f"uncommented values in .env.example: {active_lines}"


def test_verify_scripts_resolve_repo_files_from_any_cwd(tmp_path):
    """The node verification scripts must not depend on process.cwd() == repo root."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to run frontend verification scripts")
    scripts = [
        "scripts/verify_ui_drawer_contract.mjs",
        "scripts/verify_stock_update_signature.mjs",
        "scripts/verify_chat_stream_idle_timeout.mjs",
    ]
    if (ROOT / "node_modules" / "typescript").exists() and (
        ROOT / "node_modules" / "prettier"
    ).exists():
        scripts.append("scripts/verify_generated_frontend.mjs")
    for relative in scripts:
        result = subprocess.run(
            [node, str(ROOT / relative)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, (
            f"{relative} failed from a foreign cwd:\n{result.stdout}\n{result.stderr}"
        )
