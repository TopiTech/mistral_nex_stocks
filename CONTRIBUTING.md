# Contributing to Mistral NeX Stocks

Thank you for your interest in contributing to Mistral NeX Stocks! We welcome contributions from the community.

## How to Contribute

1.  **Fork the Repository:** Create your own fork of the repository.
2.  **Create a Branch:** Create a new branch for your feature or bug fix.
    ```bash
    git checkout -b feat/your-feature
    ```
3.  **Implement Your Changes:**
    - Keep functions small (under 50 lines).
    - Adhere to the project's coding style and standards.
    - Ensure your code is well-commented.
4.  **Add Tests:** Add unit tests for your changes in the `tests/` directory.
5.  **Run Tests:** Ensure all tests pass before submitting. The supported Python policy is
    Python 3.11–3.14; CI runs the test matrix on each of these versions.
    ```bash
    uv sync --locked --group test
    uv run --locked --group test pytest -q
    ```
6.  **Submit a Pull Request:** Create a pull request to the default branch.

## Coding Standards

- **Python Version:** 3.11–3.14
- **Linting:** Python quality checks are configured in `pyproject.toml` with Ruff and related tooling.
- **Type Checking:** Python typing is configured through `mypy` / `pyrefly`; front-end typing uses TypeScript.
- **Security:** Python security checks use `bandit`; keep secret-handling changes aligned with `SECURITY.md`.

## Local Validation

Run the checks available on your platform before opening a pull request. CI also
performs the Windows and POSIX-specific checks in `.github/workflows/ci.yml`.

```bash
# Install the exact development groups used by CI
uv sync --locked --group test --group lint --group typecheck --group security

# Run tests and the bounded startup smoke test
uv run --locked --group test python -m pytest tests/ -q --timeout=60 --timeout-method=thread
uv run --locked --group test python tests/startup_smoke_runner.py

# Run Python lint checks
uv run --locked --group lint ruff check . --line-length=100
uv run --locked --group lint flake8 . --count --select=E9,F63,F7,F82 --show-source --statistics
uv run --locked --group lint pylint --errors-only --disable=import-error ai_state.py app.py app_bg.py app_state.py config_store.py config_utils.py constants.py credential_manager.py crypto_utils.py error_codes.py error_handlers.py execution_state.py gunicorn.conf.py logging_config.py market_state.py messaging.py mistral_compat.py route_helpers.py sectors.py security_config.py session_manager.py shutdown_manager.py trend_sources.py wsgi.py app_factory/ bg/ config/ native_host/ routes/ schemas/ services/ utils/

# Run Python type/analysis checks if available in your environment (validate both platforms)
uv run --locked --group typecheck mypy
uv run --locked --group typecheck pyrefly check
uv run --locked --group typecheck pyrefly check --python-platform win32

# Run security scanning with the config file to exclude test assert warnings
uv run --locked --group security bandit --configfile pyproject.toml -r . --severity-level medium
# The ignores mirror the `security-scan` job in .github/workflows/ci.yml:
# orjson 3.13.0 is the newest release and has no fixed version yet
# (PYSEC-2026-4403..4406).
uv run --locked --group security pip-audit --strict \
  --ignore-vuln PYSEC-2026-4403 \
  --ignore-vuln PYSEC-2026-4404 \
  --ignore-vuln PYSEC-2026-4405 \
  --ignore-vuln PYSEC-2026-4406

# Verify requirements-locked.txt matches uv.lock (mirrors the CI lint job's
# "Verify exported production requirements" step; both files start with two
# command-header lines, hence tail -n +3).
diff --unified=3 <(tail -n +3 requirements-locked.txt) \
  <(uv export --locked --no-hashes --no-dev | tail -n +3)

# Run front-end validations (mirrors .github/workflows/ci.yml frontend job)
npm ci
npm run typecheck
npm run verify-generated
npm run compile
npm run lint
npm run format:check
npm audit --audit-level=high
npm run build
```

`npm run verify-generated` also runs the UI contract scripts in `scripts/`,
including the template SRI/crossorigin gate that the CI `security-scan` job
repeats with Perl.

GitHub Actions are pinned to immutable full commit SHAs. When intentionally
updating an action, replace its SHA with the upstream release commit and keep
the release comment current. Self-hosted runners must be updated enough to run
Node 24-based GitHub Actions.

## License

By contributing to this project, you agree that your contributions will be licensed under the [MIT License](LICENSE).
