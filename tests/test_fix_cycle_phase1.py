"""Regression tests for Phase 1 root-cause fixes (REV-01 through REV-04)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest.mock import patch

import app_bg
import config_store
import config_utils
import constants
import routes.system.shutdown as shutdown_routes
import services.ai_portfolio_service as aps
import utils.chat_history as ch
from bg import leader_election as le
from services import ai_service
from session_manager import YFinanceSessionManager


def test_rev01_model_alias_resolution_preserves_versioned_ids(monkeypatch) -> None:
    """REV-01: _get_mistral_model_name preserves supported versioned model IDs."""
    assert config_store.DEFAULT_CONFIG["mistral_model"] == constants.DEFAULT_CONFIG_MISTRAL_MODEL

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-large-2411")
    assert ai_service._get_mistral_model_name() == "mistral-large-2411"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-large-2610")
    assert ai_service._get_mistral_model_name() == "mistral-large-2610"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "open-mistral-nemo")
    assert ai_service._get_mistral_model_name() == "open-mistral-nemo"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-medium-3.5")
    assert ai_service._get_mistral_model_name() == "mistral-medium-2604"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-medium-2508")
    assert ai_service._get_mistral_model_name() == "mistral-medium-2508"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-large-3")
    assert ai_service._get_mistral_model_name() == "mistral-large-2512"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "mistral-medium-3.1")
    assert ai_service._get_mistral_model_name() == "mistral-medium-2604"

    monkeypatch.setattr(ai_service, "get_model_name", lambda: "unknown-nonexistent-model")
    assert ai_service._get_mistral_model_name() == constants.DEFAULT_MISTRAL_MODEL

    assert config_utils.resolve_api_model_name("mistral-medium-latest") == (
        "mistral-medium-2604",
        "pointer",
    )


def test_rev02_dependabot_sync_uses_pat_with_fallback_and_minimal_perms() -> None:
    """REV-02: dependabot-sync workflow stays valid and uses DEPENDABOT_SYNC_TOKEN fallback."""
    wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "dependabot-sync.yml"
    raw = wf_path.read_text(encoding="utf-8")

    # PyYAML is not a project/test dependency, so the workflow is asserted
    # structurally: YAML forbids tab indentation, and the two invariants below
    # (least-privilege permissions, scoped-PAT checkout) are what REV-02 guards.
    assert "\t" not in raw
    assert "pull-requests: write" not in raw
    permissions_block = re.search(r"^permissions:\n( {2}\S.*\n)+", raw, re.MULTILINE)
    assert permissions_block is not None
    assert permissions_block.group(0) == "permissions:\n  contents: write\n"

    # Every workflow step is a six-space indented list item; checkout is first
    # and passes the DEPENDABOT_SYNC_TOKEN fallback so the job's push re-triggers
    # the required CI workflow on the updated PR head.
    step_blocks = re.split(r"^ {6}- ", raw, flags=re.MULTILINE)[1:]
    assert step_blocks
    checkout_step = step_blocks[0]
    assert "uses: actions/checkout@" in checkout_step
    assert (
        "token: ${{ secrets.DEPENDABOT_SYNC_TOKEN || secrets.GITHUB_TOKEN }}" in checkout_step
    )


def test_rev03_runtime_app_data_dir_overrides_follow_config_store(monkeypatch, tmp_path: Path) -> None:
    """REV-03: modules resolve runtime storage dirs dynamically after import."""
    runtime_dir = tmp_path / "runtime_app_data"
    runtime_dir.mkdir()
    monkeypatch.setattr(config_store, "APP_DATA_DIR", runtime_dir)

    pid_candidates = shutdown_routes._get_pid_file_candidates()
    assert pid_candidates[0] == runtime_dir / ".backend.pid"

    assert le._resolve_leader_lock_dir() == runtime_dir
    assert aps._get_storage_file() == runtime_dir / "ai_portfolios.json"
    assert ch._get_db_path() == runtime_dir / "chat_history.db"

    # Explicit module-level overrides continue to take precedence
    explicit_dir = tmp_path / "explicit_leader"
    monkeypatch.setattr(app_bg, "APP_DATA_DIR", explicit_dir)
    assert le._resolve_leader_lock_dir() == explicit_dir

    explicit_db = tmp_path / "explicit.db"
    monkeypatch.setattr(ch, "DB_PATH", explicit_db)
    assert ch._get_db_path() == explicit_db


def test_rev04_credentials_verify_closes_context_manager_mistral_client(client) -> None:
    """REV-04: /api/credentials/verify delegates cleanup to AIState._close_client_safely."""
    import routes.api_system

    closed_events: list[str] = []

    class _ContextOnlyMistralClient:
        def __init__(self) -> None:
            self.models = SimpleNamespace(
                list=lambda: SimpleNamespace(data=[SimpleNamespace(id="mistral-small-2603")])
            )

        def __enter__(self) -> Self:
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            closed_events.append("__exit__")

    fake_client = _ContextOnlyMistralClient()
    with (
        patch("credential_manager.get_mistral_api_key", return_value="stored-different-key-5678"),
        patch.object(
            routes.api_system.app_state.ai,
            "get_or_create_mistral_client",
            return_value=fake_client,
        ),
    ):
        resp = client.post(
            "/api/credentials/verify",
            json={
                "ai_provider": "mistral",
                "mistral_api_key": "new-verify-only-key-1234",
                "mistral_api_mode": "chat",
            },
            headers={"Origin": "http://localhost:5000"},
        )

    assert resp.status_code == 200
    assert resp.get_json()["valid"] is True
    assert closed_events == ["__exit__"]


def test_rev04_session_manager_close_all_increments_epoch_once() -> None:
    """REV-04: YfinanceSessionManager.close_all increments _session_epoch exactly once per call."""
    mgr = YFinanceSessionManager()
    closed: list[str] = []

    class _DummySession:
        def __init__(self, name: str) -> None:
            self._name = name

        def close(self) -> None:
            closed.append(self._name)

    before_epoch = mgr._session_epoch
    mgr._all_sessions.extend(
        [
            (_DummySession("s1"), before_epoch, 1.0),
            (_DummySession("s2"), before_epoch, 2.0),
            (_DummySession("s3"), before_epoch, 3.0),
        ]
    )
    mgr._last_401_ts = 12345.0

    mgr.close_all()

    assert set(closed) == {"s1", "s2", "s3"}
    assert mgr._last_401_ts == 0.0
    assert mgr._session_epoch == before_epoch + 1

    # Also resets state and increments once when 0 sessions are open
    mgr._last_401_ts = 999.0
    mgr.close_all()
    assert mgr._last_401_ts == 0.0
    assert mgr._session_epoch == before_epoch + 2
