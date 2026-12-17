"""Regression tests for the 2026-12-17 residual review fixes.

P-01 follow-up: ``save_config`` must neither crash nor persist an unusable
``extension_api_token_created`` (huge int, non-finite, non-positive, bool,
empty) over a valid on-disk anchor, and must accept protected-entry dicts so
freshly generated/rotated secrets are not overwritten by the old on-disk
entry.
P-05 follow-up: OverflowError parity on remaining conversion boundaries
(previous-close cache, provider error status, per-symbol batch payload build,
market-news tool limit).
P-13 follow-up: verify-only pooled Mistral clients are retired with a grace
period instead of being closed while another request still borrows them.
U-06 follow-up: the sparkline signature covers every rendered price (not just
head/tail), accepts the ``price``/``c``/numeric shapes drawn by drawSparkline,
and stays O(n) without per-point string building.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import ai_state
import config.io as config_io
import config_store
import mistral_compat
from tests.test_support.environment import run_node_script

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# config/io.py: protected timestamp usability
# ---------------------------------------------------------------------------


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


@pytest.mark.parametrize(
    "bad_value",
    [
        10**400,
        float("nan"),
        float("inf"),
        float("-inf"),
        -1,
        0,
        0.0,
        -123.5,
        True,
        "",
        "   ",
        None,
        [],
        {},
    ],
)
def test_save_config_unusable_token_created_keeps_existing_anchor(
    _isolated_config, bad_value
):
    cfg_path, existing = _isolated_config
    # Must neither raise (10**400 used to raise OverflowError in float()) nor
    # overwrite the valid ISO timestamp with an unusable value.
    config_io.save_config(
        {"extension_api_token_created": bad_value, "api_credentials": {}}
    )

    saved = _read_saved(cfg_path)
    assert saved["extension_api_token_created"] == existing["extension_api_token_created"]
    assert saved["mns_master_key"] == existing["mns_master_key"]


@pytest.mark.parametrize("good_value", [12345, 1700000000, 1700000000.5, "2026-12-16T00:00:00Z"])
def test_save_config_usable_token_created_is_kept(_isolated_config, good_value):
    cfg_path, _existing = _isolated_config
    config_io.save_config(
        {"extension_api_token_created": good_value, "api_credentials": {}}
    )

    saved = _read_saved(cfg_path)
    assert saved["extension_api_token_created"] == good_value


def _protected_fixture_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.json"
    existing = {
        "mns_master_key": {"scheme": "dpapi", "value": "OLD-MASTER-CIPHERTEXT"},
        "flask_secret_key": {"scheme": "fernet", "value": "OLD-FLASK-CIPHERTEXT"},
        "extension_api_token": {"scheme": "fernet", "value": "OLD-EXT-CIPHERTEXT"},
        "extension_api_token_created": 1700000000,
        "api_credentials": {"mistral_api_key": "stored-secret"},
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


def test_save_config_keeps_new_protected_entry_dicts(tmp_path, monkeypatch):
    """Protected entries are encrypted dicts in real configs; a valid new
    rotation must not be treated as unusable and replaced by the old entry."""
    cfg_path, _existing = _protected_fixture_config(tmp_path, monkeypatch)
    new_master = {"scheme": "dpapi", "value": "NEW-MASTER-CIPHERTEXT"}
    new_flask = {"scheme": "fernet", "value": "NEW-FLASK-CIPHERTEXT"}
    new_ext = {"scheme": "fernet", "value": "NEW-EXT-CIPHERTEXT"}
    config_io.save_config(
        {
            "mns_master_key": new_master,
            "flask_secret_key": new_flask,
            "extension_api_token": new_ext,
            "extension_api_token_created": 1700000001,
            "api_credentials": {},
        }
    )

    saved = _read_saved(cfg_path)
    assert saved["mns_master_key"] == new_master
    assert saved["flask_secret_key"] == new_flask
    assert saved["extension_api_token"] == new_ext


@pytest.mark.parametrize(
    "new_master,new_flask,new_ext",
    [
        (None, None, None),
        ({}, {}, {}),
        (
            {"scheme": "fernet", "value": ""},
            {"scheme": "fernet", "value": ""},
            {"scheme": "fernet", "value": ""},
        ),
        (
            {"scheme": "plaintext", "value": "PLAIN"},
            {"scheme": "plaintext", "value": "PLAIN"},
            {"scheme": "plaintext", "value": "PLAIN"},
        ),
        ([], [], []),
    ],
)
def test_save_config_preserves_dict_anchors_when_new_is_unusable(
    tmp_path, monkeypatch, new_master, new_flask, new_ext
):
    cfg_path, existing = _protected_fixture_config(tmp_path, monkeypatch)
    config_io.save_config(
        {
            "mns_master_key": new_master,
            "flask_secret_key": new_flask,
            "extension_api_token": new_ext,
            "extension_api_token_created": 1700000001,
            "api_credentials": {},
        }
    )

    saved = _read_saved(cfg_path)
    assert saved["mns_master_key"] == existing["mns_master_key"]
    assert saved["flask_secret_key"] == existing["flask_secret_key"]
    assert saved["extension_api_token"] == existing["extension_api_token"]


def test_save_config_accepts_keyring_and_ephemeral_entries(tmp_path, monkeypatch):
    cfg_path, _existing = _protected_fixture_config(tmp_path, monkeypatch)
    keyring_entry = {"scheme": "keyring", "value": ""}
    ephemeral_entry = {"scheme": "ephemeral", "value": ""}
    config_io.save_config(
        {
            "mns_master_key": keyring_entry,
            "flask_secret_key": ephemeral_entry,
            "extension_api_token": keyring_entry,
            "extension_api_token_created": 1700000001,
            "api_credentials": {},
        }
    )

    saved = _read_saved(cfg_path)
    assert saved["mns_master_key"] == keyring_entry
    assert saved["flask_secret_key"] == ephemeral_entry
    assert saved["extension_api_token"] == keyring_entry


# ---------------------------------------------------------------------------
# P-05 follow-up: OverflowError parity on remaining conversion boundaries
# ---------------------------------------------------------------------------


def test_previous_close_cache_huge_int_evicts_without_raising():
    from app_state import app_state

    symbol = "HUGE-OVERFLOW.T"
    try:
        app_state.market.update_previous_close_cache(symbol, 1234.5)
        app_state.market.update_previous_close_cache(symbol, 10**400)
        assert app_state.market.get_previous_close_cached(symbol) is None
    finally:
        app_state.market.update_previous_close_cache(symbol, None)


def test_provider_error_status_code_inf_does_not_escape():
    from services.ai_service import (
        _error_body_status_code,
        _extract_mistral_error_status,
    )

    assert _error_body_status_code({"status_code": float("inf")}) == 0
    assert _error_body_status_code({"status_code": "1e400"}) == 0
    assert _extract_mistral_error_status(SimpleNamespace(status_code=float("inf"))) == 0
    assert _extract_mistral_error_status(SimpleNamespace(status_code=10**400)) > 0


def test_batch_fetch_overflow_on_one_symbol_keeps_other_symbols(monkeypatch):
    import pandas as pd

    import app_bg
    import bg.sync.fetch as sync_fetch
    from app_state import app_state
    from utils import disk_cache as disk_cache_mod

    good_payload = {"symbol": "GOOD", "price": 2.0}
    downloaded = pd.DataFrame({"Close": [1.0, 2.0]})

    def fake_attr(name, default=None):
        if name == "fetch_stocks_batch":
            return None
        if name == "extract_batch_history":
            return lambda data, symbol, single_symbol=False: data
        if name == "build_stock_payload":
            def build(symbol, name, market, hist, **kwargs):
                if symbol == "BAD":
                    raise OverflowError("int too large to convert to float")
                return good_payload

            return build
        return default

    monkeypatch.setattr(sync_fetch, "_get_app_bg_attr", fake_attr)
    monkeypatch.setattr(disk_cache_mod, "is_disk_cache_degraded", lambda: False)
    monkeypatch.setattr(app_bg, "acquire_yfinance_slot", lambda: True)
    monkeypatch.setattr(
        app_state.stock_provider, "download_batch", lambda *a, **k: downloaded
    )

    items = [("BAD", "Bad Inc", "us"), ("GOOD", "Good Inc", "us")]
    result = sync_fetch.fetch_stocks_batch(items, lightweight=True)
    assert result == [None, good_payload]


def test_market_news_tool_infinite_limit_falls_back_to_default(monkeypatch):
    import trend_sources
    from services import ai_tools

    monkeypatch.setattr(
        trend_sources, "collect_market_news_items_fast", lambda market: []
    )
    result = ai_tools._tool_get_market_news({"query": "AAPL", "limit": float("inf")})
    assert result["query"] == "AAPL"
    assert result["count"] == 0


def test_flask_secret_regeneration_persists_new_ciphertext(tmp_path, monkeypatch):
    """Regeneration must persist the newly encrypted key, not restore the old one."""
    from cryptography.fernet import Fernet

    import credential_manager
    import crypto_utils
    from utils import env_helpers

    raw_key = Fernet.generate_key().decode("ascii")
    old_entry = crypto_utils.protect_data(
        "too-short", "flask_secret_key", master_key=raw_key
    )
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mns_master_key": {"scheme": "fernet", "value": "MASTER-CIPHERTEXT"},
                "flask_secret_key": old_entry,
                "api_credentials": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
    monkeypatch.setattr(config_store, "_CONFIG_LOCK", threading.RLock())
    monkeypatch.setattr(config_io, "_sweep_stale_tmp_files", lambda *a, **k: None)
    monkeypatch.setattr(config_store, "get_or_create_master_key", lambda: raw_key)
    monkeypatch.setattr(env_helpers, "_is_production_env", lambda: False)

    new_secret = credential_manager.get_or_create_flask_secret_key()
    assert len(new_secret) >= 32

    saved = _read_saved(cfg_path)
    stored_entry = saved["flask_secret_key"]
    assert stored_entry != old_entry
    assert (
        crypto_utils.unprotect_data(
            stored_entry, "flask_secret_key", master_key=raw_key
        )
        == new_secret
    )


def test_extension_token_rotation_persists_new_ciphertext(tmp_path, monkeypatch):
    """Rotation must persist the newly encrypted token, not restore the old one."""
    import time

    from cryptography.fernet import Fernet

    import credential_manager
    import crypto_utils

    raw_key = Fernet.generate_key().decode("ascii")
    old_token = "O" * 40
    old_entry = crypto_utils.protect_data(
        old_token, "extension_api_token", master_key=raw_key
    )
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mns_master_key": {"scheme": "fernet", "value": "MASTER-CIPHERTEXT"},
                "extension_api_token": old_entry,
                "extension_api_token_created": time.time() - 100 * 86400,
                "api_credentials": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_store, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(config_store, "APP_DATA_DIR", tmp_path)
    monkeypatch.setattr(config_store, "_LEGACY_MERGE_DONE", True)
    monkeypatch.setattr(config_store, "_CONFIG_CACHE", {"data": None, "key": None})
    monkeypatch.setattr(config_store, "_CONFIG_CORRUPTED", False)
    monkeypatch.setattr(config_store, "_CONFIG_TRANSIENT_READ_FAILED", False)
    monkeypatch.setattr(config_store, "_CONFIG_LOCK", threading.RLock())
    monkeypatch.setattr(config_io, "_sweep_stale_tmp_files", lambda *a, **k: None)
    monkeypatch.setattr(config_store, "get_or_create_master_key", lambda: raw_key)

    new_token = credential_manager.get_or_create_extension_api_token()
    assert new_token != old_token

    saved = _read_saved(cfg_path)
    stored_entry = saved["extension_api_token"]
    assert stored_entry != old_entry
    assert (
        crypto_utils.unprotect_data(
            stored_entry, "extension_api_token", master_key=raw_key
        )
        == new_token
    )
    assert float(saved["extension_api_token_created"]) >= time.time() - 60


# ---------------------------------------------------------------------------
# ai_state.py + routes/system/credentials.py: deferred retirement of clients
# ---------------------------------------------------------------------------


class _FakeMistralClient:
    def __init__(self, name: str = "client") -> None:
        self.name = name
        self.close_calls = 0
        self.is_closed = False

    def close(self) -> None:
        self.close_calls += 1
        self.is_closed = True


def test_ai_state_retire_managed_client_defers_close_and_is_idempotent(monkeypatch):
    state = ai_state.AIState()
    created: list[_FakeMistralClient] = []

    def _factory(**kwargs):
        client = _FakeMistralClient(name=kwargs.get("api_key", "?"))
        created.append(client)
        return client

    monkeypatch.setattr(mistral_compat, "Mistral", _factory)

    key = "verify-only-key-1234"
    client = state.get_or_create_mistral_client(key)
    assert state.get_or_create_mistral_client(key) is client
    assert len(created) == 1

    # A client the pool does not own is reported unmanaged so the caller can
    # close it directly (preserves the REV-04 test-double contract).
    foreign = _FakeMistralClient("foreign")
    assert state.retire_mistral_client_if_managed(key, foreign) is False
    assert foreign.close_calls == 0

    # Retiring a pooled client removes it from the pool but does NOT close it
    # immediately: another in-flight borrower may still be using it.
    assert state.retire_mistral_client_if_managed(key, client) is True
    assert state.clients_cached_count() == 0
    assert client.close_calls == 0
    # A second caller that borrowed the same object must not double-retire or
    # close it early.
    assert state.retire_mistral_client_if_managed(key, client) is True
    assert client.close_calls == 0
    assert len(state._retired_mistral_clients) == 1

    # The next lookup creates a fresh client; the old one stays retired.
    replacement = state.get_or_create_mistral_client(key)
    assert replacement is not client
    assert client.close_calls == 0

    state.close_all_clients()
    assert client.close_calls == 1
    assert replacement.close_calls == 1


def test_ai_state_prunes_expired_retired_client_once(monkeypatch):
    state = ai_state.AIState()
    created: list[_FakeMistralClient] = []

    def _factory(**kwargs):
        client = _FakeMistralClient(name=kwargs.get("api_key", "?"))
        created.append(client)
        return client

    monkeypatch.setattr(mistral_compat, "Mistral", _factory)

    key = "verify-only-key-5678"
    client = state.get_or_create_mistral_client(key)
    assert state.retire_mistral_client_if_managed(key, client) is True
    # Simulate the grace period elapsing.
    state._retired_mistral_clients[0] = (0.0, client)
    replacement = state.get_or_create_mistral_client(key)
    assert replacement is not client
    assert client.close_calls == 1
    # Once pruned, a late borrower reporting the same closed object must not
    # trigger a second close.
    assert state.retire_mistral_client_if_managed(key, client) is True
    assert client.close_calls == 1


def test_verify_endpoint_retires_shared_verify_client_without_early_close(
    client, monkeypatch: pytest.MonkeyPatch
):
    """Two concurrent verifies borrow the same pooled client; neither closes it."""
    import credential_manager
    import routes.api_system
    import routes.system.credentials

    state = ai_state.AIState()
    barrier = threading.Barrier(2)
    clients: list[_FakeMistralClient] = []

    class _SharedFakeClient(_FakeMistralClient):
        def __init__(self, **kwargs) -> None:
            super().__init__(name="shared")
            self.models = SimpleNamespace(list=self._list_models)

        def _list_models(self):
            # Both requests have borrowed this exact object before either
            # leaves the verification call.
            barrier.wait(timeout=5)
            return SimpleNamespace(data=[SimpleNamespace(id="mistral-small-2603")])

    def _factory(**kwargs):
        fake = _SharedFakeClient(**kwargs)
        clients.append(fake)
        return fake

    monkeypatch.setattr(mistral_compat, "Mistral", _factory)
    monkeypatch.setattr(routes.api_system.app_state, "ai", state)
    monkeypatch.setattr(
        credential_manager, "get_mistral_api_key", lambda: "stored-different-key"
    )

    app = client.application
    statuses: list[int] = []
    errors: list[BaseException] = []

    def _verify() -> None:
        try:
            with app.test_client() as local_client:
                resp = local_client.post(
                    "/api/credentials/verify",
                    json={
                        "ai_provider": "mistral",
                        "mistral_api_key": "verify-only-shared-key-1234",
                        "mistral_api_mode": "chat",
                    },
                    headers={"Origin": "http://localhost:5000"},
                )
            statuses.append(resp.status_code)
        except BaseException as exc:  # pragma: no cover - surfaced via assert
            errors.append(exc)

    threads = [threading.Thread(target=_verify) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert statuses == [200, 200]
    assert len(clients) == 1

    shared = clients[0]
    # Both verifies returned before this point; the client is retired but its
    # grace period has not elapsed, so it must not have been closed yet.
    assert shared.close_calls == 0
    assert state.clients_cached_count() == 0
    assert any(c is shared for _ts, c in state._retired_mistral_clients)

    state.close_all_clients()
    assert shared.close_calls == 1


# ---------------------------------------------------------------------------
# static/js/state.js: full-series O(n) sparkline signature
# ---------------------------------------------------------------------------


_STATE_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const noop = () => {};
const store = new Map();
const localStorageMock = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  key: (i) => Array.from(store.keys())[i] ?? null,
  get length() { return store.size; },
};
const harnessSandbox = {
  console, JSON, Math, Object, Array, String, Number, Boolean, Date,
  Map, Set, WeakMap, Promise, Error, Intl,
  ArrayBuffer, Float64Array, Uint32Array,
  performance: { now: () => 0 },
  setTimeout: (fn) => { fn(); return 0; },
  clearTimeout: noop,
  setInterval: () => 0,
  clearInterval: noop,
  requestAnimationFrame: (fn) => { fn(0); return 1; },
  cancelAnimationFrame: noop,
  localStorage: localStorageMock,
  APP_CONFIG: {},
  DEFAULT_SYMBOLS: { us: [], jp: [], idx: [] },
  document: {
    documentElement: {},
    addEventListener: noop,
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementById: () => null,
    createElement: () => ({
      classList: { add: noop, remove: noop, toggle: noop },
      style: {}, appendChild: noop, setAttribute: noop,
    }),
    body: { classList: { add: noop, remove: noop, toggle: noop } },
  },
  window: {
    addEventListener: noop,
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    matchMedia: () => ({ matches: false, addEventListener: noop }),
    location: { href: "" },
  },
  IntersectionObserver: class { observe() {} unobserve() {} disconnect() {} },
  ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
  logger: { warn: noop, info: noop, debug: noop, error: noop },
};
harnessSandbox.window.localStorage = localStorageMock;
harnessSandbox.globalThis = harnessSandbox;
vm.createContext(harnessSandbox);
vm.runInContext(
  fs.readFileSync(path.join(process.cwd(), "static", "js", "state.js"), "utf8"),
  harnessSandbox,
  { filename: "state.js" },
);
globalThis.__harness = { harnessSandbox, store };
"""


def test_sparkline_signature_covers_middle_points_and_point_shapes() -> None:
    script = (
        _STATE_HARNESS
        + r"""
const probe = vm.runInContext(
  `
  (() => {
    const base = Array.from({ length: 12 }, (_, i) => ({ x: i, price: 100 + i }));
    const sigBase = getSparklineSignature(base);
    if (!sigBase) throw new Error("empty signature for valid data");
    if (getSparklineSignature(base) !== sigBase)
      throw new Error("identical data produced a different signature");

    const midPrice = base.map((p) => ({ ...p }));
    midPrice[3] = { ...midPrice[3], price: 999 };
    if (getSparklineSignature(midPrice) === sigBase)
      throw new Error("middle price change ignored by signature");

    const cBase = base.map((p) => ({ x: p.x, c: p.price }));
    const cMid = cBase.map((p) => ({ ...p }));
    cMid[2] = { ...cMid[2], c: 777 };
    if (getSparklineSignature(cBase) === getSparklineSignature(cMid))
      throw new Error("middle c-field change ignored by signature");

    if (getSparklineSignature([1, 2, 3]) === getSparklineSignature([1, 9, 3]))
      throw new Error("numeric array middle change ignored by signature");

    // drawSparkline/hasValidSparklineData prefer price over c.
    if (
      getSparklineSignature([{ x: 1, price: 10, c: 20 }]) !==
      getSparklineSignature([{ x: 1, price: 10, c: 30 }])
    )
      throw new Error("c changed despite price taking precedence");

    const nanA = [{ x: 1, price: NaN }, { x: 2, price: 5 }];
    const nanB = [{ x: 1, price: NaN }, { x: 2, price: 5 }];
    if (getSparklineSignature(nanA) !== getSparklineSignature(nanB))
      throw new Error("identical non-finite data produced different signatures");
    if (
      getSparklineSignature(nanA) ===
      getSparklineSignature([{ x: 1, price: 0 }, { x: 2, price: 5 }])
    )
      throw new Error("non-finite price hashed the same as zero");

    const wrapper = { dataset: { stockKey: "us:TEST", visible: "true" } };
    if (!shouldUpdateSparkline(wrapper, "us:TEST", base))
      throw new Error("first update should run");
    if (shouldUpdateSparkline(wrapper, "us:TEST", base))
      throw new Error("unchanged data should be skipped");
    if (!shouldUpdateSparkline(wrapper, "us:TEST", midPrice))
      throw new Error("middle-point change must trigger a redraw");
    return "ok";
  })()
`,
  globalThis.__harness.harnessSandbox,
);
if (probe !== "ok") throw new Error("probe failed: " + probe);
process.stdout.write("ok");
"""
    )
    result = run_node_script(script, cwd=ROOT, context="sparkline signature")
    assert result.stdout.strip() == "ok"
