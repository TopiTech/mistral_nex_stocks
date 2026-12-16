"""Foundation/config regression tests (REVIEW_FINDINGS_2026_12_16 P-01..P-04).

P-01: save_config must never persist an unusable (null/empty/non-str) protected
trust anchor over an existing value — that would orphan every ciphertext.
P-02: MNS_PROXY_FIX_X_FOR must be bounded; an inflated hop count lets spoofed
X-Forwarded-For entries become REMOTE_ADDR in remote mode.
P-03: a SECRET_KEY pre-set via app.config must obey the same 32-char floor as
the environment path.
P-04: load_sdk_agent must restore the previous MISTRAL_API_KEY after Agent
construction instead of leaving the caller's key in os.environ permanently.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import config.io as config_io
import config_store
import mistral_compat
from app_factory.wiring import _configure_secret_key
from utils.worker_validation import (
    RemoteApiConfigurationError,
    validate_remote_api_configuration,
)


@pytest.fixture()
def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.json"
    existing = {
        "mns_master_key": "REAL-MASTER-KEY",
        "flask_secret_key": "REAL-FLASK-SECRET",
        "extension_api_token": "REAL-EXT-TOKEN",
        "extension_api_token_created": "2026-01-01T00:00:00Z",
        "api_credentials": {"mistral_api_key": "stored-secret"},
        "mistral_model": "mistral-small-latest",
    }
    cfg_path.write_text(json.dumps(existing), encoding="utf-8")
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
    monkeypatch.setattr(config_store, "_CONFIG_LOCK", threading.RLock())
    monkeypatch.setattr(config_io, "_sweep_stale_tmp_files", lambda *a, **k: None)
    return cfg_path, existing


def _read_saved(cfg_path: Path) -> dict:
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def test_save_config_explicit_null_master_key_preserves_existing(_isolated_config):
    cfg_path, existing = _isolated_config
    config_io.save_config({"mns_master_key": None, "api_credentials": {}})

    saved = _read_saved(cfg_path)
    assert saved["mns_master_key"] == existing["mns_master_key"]


def test_save_config_empty_protected_values_preserve_existing(_isolated_config):
    cfg_path, existing = _isolated_config
    config_io.save_config(
        {
            "mns_master_key": "",
            "flask_secret_key": "   ",
            "extension_api_token": None,
            # The created timestamp is numeric by contract: a finite number
            # is a usable value and must be kept, not replaced.
            "extension_api_token_created": 12345,
            "api_credentials": {},
        }
    )

    saved = _read_saved(cfg_path)
    assert saved["mns_master_key"] == existing["mns_master_key"]
    assert saved["flask_secret_key"] == existing["flask_secret_key"]
    assert saved["extension_api_token"] == existing["extension_api_token"]
    assert saved["extension_api_token_created"] == 12345


def test_save_config_valid_protected_values_are_kept(_isolated_config):
    cfg_path, _existing = _isolated_config
    config_io.save_config(
        {
            "mns_master_key": "NEW-MASTER-KEY",
            "flask_secret_key": "NEW-FLASK-SECRET",
            "extension_api_token": "NEW-EXT-TOKEN",
            "extension_api_token_created": "2026-12-16T00:00:00Z",
            "api_credentials": {},
        }
    )

    saved = _read_saved(cfg_path)
    assert saved["mns_master_key"] == "NEW-MASTER-KEY"
    assert saved["flask_secret_key"] == "NEW-FLASK-SECRET"
    assert saved["extension_api_token"] == "NEW-EXT-TOKEN"
    assert saved["extension_api_token_created"] == "2026-12-16T00:00:00Z"


def _remote_env(hops: str) -> dict[str, str]:
    return {
        "MNS_ALLOW_REMOTE_API": "1",
        "MNS_PROXY_FIX": "1",
        "MNS_ADMIN_TOKEN": "t" * 40,
        "MNS_PROXY_FIX_X_FOR": hops,
    }


def test_proxy_fix_hops_above_limit_rejected_in_remote_mode():
    with pytest.raises(RemoteApiConfigurationError, match="MNS_PROXY_FIX_X_FOR"):
        validate_remote_api_configuration(environ=_remote_env("9999"))
    with pytest.raises(RemoteApiConfigurationError, match="MNS_PROXY_FIX_X_FOR"):
        validate_remote_api_configuration(environ=_remote_env("11"))


def test_proxy_fix_hops_at_limit_accepted_in_remote_mode():
    # Must not raise.
    validate_remote_api_configuration(environ=_remote_env("10"))
    validate_remote_api_configuration(environ=_remote_env("1"))


def test_proxy_fix_wiring_clamps_inflated_hop_count(monkeypatch: pytest.MonkeyPatch):
    from app_factory import wiring

    captured: dict[str, object] = {}

    class _FakeProxyFix:
        def __init__(self, app, **kwargs):
            captured.update(kwargs)
            self.app = app

    fake_flask = SimpleNamespace(wsgi_app=lambda environ, start_response: [])
    monkeypatch.setenv("MNS_PROXY_FIX", "1")
    monkeypatch.setenv("MNS_PROXY_FIX_X_FOR", "9999")
    monkeypatch.setattr(
        "werkzeug.middleware.proxy_fix.ProxyFix", _FakeProxyFix, raising=False
    )
    wiring._apply_proxy_fix(fake_flask)  # type: ignore[arg-type]
    assert captured["x_for"] == 10


def test_short_app_config_secret_key_rejected():
    app = SimpleNamespace(config={"SECRET_KEY": "weak"}, secret_key=None)
    with pytest.raises(ValueError, match="at least 32 characters"):
        _configure_secret_key(app)  # type: ignore[arg-type]


def test_sufficient_app_config_secret_key_accepted():
    strong = "s" * 32
    app = SimpleNamespace(config={"SECRET_KEY": strong}, secret_key=None)
    _configure_secret_key(app)  # type: ignore[arg-type]
    assert app.secret_key == strong


class _FakeAgent:
    def __init__(self, *, model, instructions):
        self.model = model
        self.instructions = instructions
        self.env_key_at_construction = os.environ.get("MISTRAL_API_KEY")


class _FakeMistralAgentsModule:
    Agent = _FakeAgent

    @staticmethod
    def load_from(**kwargs):  # pragma: no cover - unused in these tests
        raise AssertionError("load_from must not be called for local agents")


def test_load_sdk_agent_restores_previous_env_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mistral_compat, "mistral_agents", _FakeMistralAgentsModule)
    monkeypatch.setenv("MISTRAL_API_KEY", "PREVIOUS-STORED-KEY")

    agent = mistral_compat.load_sdk_agent(api_key="CALLER-KEY", model="m1")

    assert agent.env_key_at_construction == "CALLER-KEY"
    assert os.environ.get("MISTRAL_API_KEY") == "PREVIOUS-STORED-KEY"


def test_load_sdk_agent_removes_env_key_when_previously_unset(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(mistral_compat, "mistral_agents", _FakeMistralAgentsModule)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    agent = mistral_compat.load_sdk_agent(api_key="CALLER-KEY", model="m1")

    assert agent.env_key_at_construction == "CALLER-KEY"
    assert "MISTRAL_API_KEY" not in os.environ


def test_load_sdk_agent_restores_env_key_on_construction_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    class _BoomAgent:
        def __init__(self, **kwargs):
            raise RuntimeError("boom")

    fake = SimpleNamespace(Agent=_BoomAgent, load_from=lambda **k: None)
    monkeypatch.setattr(mistral_compat, "mistral_agents", fake)
    monkeypatch.setenv("MISTRAL_API_KEY", "PREVIOUS-STORED-KEY")

    with pytest.raises(RuntimeError, match="boom"):
        mistral_compat.load_sdk_agent(api_key="CALLER-KEY", model="m1")

    assert os.environ.get("MISTRAL_API_KEY") == "PREVIOUS-STORED-KEY"
