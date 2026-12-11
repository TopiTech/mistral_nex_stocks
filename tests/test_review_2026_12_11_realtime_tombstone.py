"""ISSUE-12 regression tests: realtime engine must tell mode-2 SSE clients when
a symbol is unregistered (tombstone), and the frontend must delete the card.

Root cause: ``unregister_symbol`` purged the engine stores *and* every
client cursor, so no delta ever described the removal. The regular
(mode-1) SSE path announces removals via ``_removed`` diff rows, but the
mode-2 realtime path is delta-only and its periodic full snapshot is
applied by the frontend as more deltas — so a deleted symbol's card stayed
on screen forever in mode 2.
"""

from __future__ import annotations

import pathlib
import subprocess
import time

import pytest

import services.realtime.engine as engine_module
from services.realtime.engine import RealtimeMarketEngine


@pytest.fixture(autouse=True)
def _no_yfinance(monkeypatch):
    """Producer handlers resolve yfinance previous-close/volume; stub both
    so these tests never touch the network."""
    monkeypatch.setattr(
        engine_module, "_get_yfinance_previous_close", lambda _sym: None
    )
    monkeypatch.setattr(engine_module, "_get_yfinance_volume", lambda _sym: None)


def _payload(symbol: str, price: float = 100.0) -> dict:
    return {
        "symbol": symbol,
        "price": price,
        "change": 1.0,
        "change_percent": 0.5,
        "volume": 10,
        "source": "yahoojp",
        "updated_at": time.time(),
    }


def _pts_payload(symbol: str, price: float = 101.0) -> dict:
    payload = _payload(symbol, price)
    payload["source"] = "yahoojp_pts"
    payload["pts_trading"] = True
    payload["pts_time"] = "17:03"
    return payload


def test_unregister_emits_tombstone_to_registered_client_once():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T"))
        cid = engine.register_client()
        # Seeded cursor: nothing pending.
        assert engine.get_market_deltas(cid) == {}

        engine.unregister_symbol("7203.T", "jp")

        deltas = engine.get_market_deltas(cid)
        assert deltas == {"7203.T": {"symbol": "7203.T", "_removed": True}}
        # Exactly once: the queue is drained by the first poll.
        assert engine.get_market_deltas(cid) == {}
    finally:
        engine.stop()


def test_unregister_tombstone_reaches_every_client_independently():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T"))
        c1 = engine.register_client()
        c2 = engine.register_client()

        engine.unregister_symbol("7203.T", "jp")

        assert engine.get_market_deltas(c1) == {
            "7203.T": {"symbol": "7203.T", "_removed": True}
        }
        # c1 consuming its copy must not starve c2.
        assert engine.get_market_deltas(c2) == {
            "7203.T": {"symbol": "7203.T", "_removed": True}
        }
        assert engine.get_market_deltas(c1) == {}
        assert engine.get_market_deltas(c2) == {}
    finally:
        engine.stop()


def test_unregister_without_prior_delivery_still_tombstones():
    """A symbol delivered only via the initial snapshot (seeded cursor) must
    still produce a tombstone — otherwise the card rendered from that
    snapshot would linger exactly like the original bug."""
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T"))
        cid = engine.register_client()
        engine.unregister_symbol("7203.T", "jp")
        assert engine.get_market_deltas(cid) == {
            "7203.T": {"symbol": "7203.T", "_removed": True}
        }
    finally:
        engine.stop()


def test_client_registered_after_unregister_gets_no_tombstone():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T"))
        engine.unregister_symbol("7203.T", "jp")

        late = engine.register_client()
        assert engine.get_market_deltas(late) == {}
    finally:
        engine.stop()


def test_default_cursor_keeps_historical_no_tombstone_behaviour():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T", 3500.0))
        # First default poll delivers the full snapshot (no tombstone shape).
        first = engine.get_market_deltas()
        assert first["7203.T"]["price"] == 3500.0

        engine.unregister_symbol("7203.T", "jp")
        assert engine.get_market_deltas() == {}
    finally:
        engine.stop()


def test_re_registered_before_poll_suppresses_tombstone(monkeypatch):
    """Unregister immediately followed by re-register + fresh quote before
    the client polls must not delete the (re-added) card: the real payload
    is delivered instead of a tombstone."""
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T", 3500.0))
        cid = engine.register_client()

        engine.unregister_symbol("7203.T", "jp")
        monkeypatch.setattr(
            engine.yahoojp_scraper,
            "_fetch_regular_with_fallback",
            lambda _sym: None,
        )
        engine.register_symbol("7203.T", "jp")
        engine._handle_producer_update(_payload("7203.T", 3600.0))

        deltas = engine.get_market_deltas(cid)
        assert deltas["7203.T"]["price"] == 3600.0
        assert "_removed" not in deltas["7203.T"]
    finally:
        engine.stop()


def test_unregister_unknown_symbol_queues_no_tombstone():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T"))
        cid = engine.register_client()

        engine.unregister_symbol("9999.T", "jp")
        assert engine.get_market_deltas(cid) == {}
    finally:
        engine.stop()


def test_pts_unregister_emits_pts_tombstone():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_pts_update(_pts_payload("7203.T"))
        cid = engine.register_client()
        assert engine.get_pts_deltas(cid) == {}

        engine.unregister_symbol("7203.T", "jp")

        deltas = engine.get_pts_deltas(cid)
        assert deltas == {"7203.T": {"symbol": "7203.T", "_removed": True}}
        assert engine.get_pts_deltas(cid) == {}
        # The market stream must not invent a market tombstone for a
        # PTS-only removal.
        assert engine.get_market_deltas(cid) == {}
    finally:
        engine.stop()


def test_tombstone_queues_are_dropped_with_the_client():
    engine = RealtimeMarketEngine()
    try:
        engine._handle_producer_update(_payload("7203.T"))
        cid = engine.register_client()
        engine.unregister_symbol("7203.T", "jp")
        assert cid in engine._removed_market_keys

        engine.unregister_client(cid)
        assert cid not in engine._removed_market_keys
        assert cid not in engine._removed_pts_keys
    finally:
        engine.stop()


def test_frontend_removes_card_on_tombstone():
    """Behavioral check: the real realtime_client.js must splice the state
    entry, tear down the wrapper, purge stockKey caches and evict its
    domCache when it receives a tombstone delta."""
    script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');

function makeWrapper(symbol, market) {
  return {
    dataset: { symbol, market, stockKey: `${market}:${symbol}` },
    __stockData: { symbol, market, price: 3500 },
    isConnected: true,
    removed: false,
    querySelector: () => null,
    querySelectorAll: () => [],
    remove() { this.removed = true; this.isConnected = false; },
  };
}
const wrapper7203 = makeWrapper('7203.T', 'jp');
const wrapperAapl = makeWrapper('AAPL', 'us');
const bySymbol = { '7203.T': wrapper7203, AAPL: wrapperAapl };

const purged = [];
const tornDown = [];
const ctx = {
  console,
  setTimeout, clearTimeout,
  CSS: { escape: (s) => String(s) },
  window: null,
  document: {
    hidden: false,
    readyState: 'complete',
    addEventListener: () => {},
    querySelectorAll(sel) {
      const out = [];
      const re = /data-symbol="([^"]+)"/g;
      let m;
      while ((m = re.exec(sel)) !== null) {
        const w = bySymbol[m[1]];
        if (w) out.push(w);
      }
      return out;
    },
    querySelector(sel) {
      return sel.includes('tab-portfolio') ? null : null;
    },
  },
};
ctx.window = ctx;
ctx.window.requestAnimationFrame = (fn) => { fn(); return 1; };
ctx.window.cancelAnimationFrame = () => {};
ctx.window.addEventListener = () => {};
ctx.window.state = {
  stocks: {
    us: [{ symbol: 'AAPL', market: 'us', price: 220 }],
    jp: [
      { symbol: '7203.T', market: 'jp', price: 3500 },
      { symbol: '6758.T', market: 'jp', price: 1500 },
    ],
    idx: [],
  },
};
ctx.window._teardownStockWrapper = (wrapper, opts) => {
  tornDown.push(wrapper.dataset.stockKey);
  wrapper.removed = true;
  wrapper.isConnected = false;
  if (opts && opts.purgeCaches) purged.push(wrapper.dataset.stockKey);
};
ctx.window.purgeStockKeyCaches = (k) => purged.push(k);
ctx.window.getWrapperRegistryVersion = () => 1;

const src = fs.readFileSync(
  path.join(process.cwd(), 'static', 'js', 'realtime_client.js'),
  'utf-8'
);
vm.runInContext(src, vm.createContext(ctx));

const client = ctx.window.realtimeClient;
// 1) A genuine quote still updates the card (no teardown).
client.handleDeltas({ '7203.T': { symbol: '7203.T', price: 3550 } });
if (tornDown.length !== 0) throw new Error('quote must not tear down: ' + tornDown);
// 2) The tombstone removes exactly that card.
client.handleDeltas({ '7203.T': { symbol: '7203.T', _removed: true } });
if (!wrapper7203.removed) throw new Error('7203.T wrapper not removed');
if (wrapperAapl.removed) throw new Error('AAPL wrapper must survive');
const jpSymbols = ctx.window.state.stocks.jp.map((s) => s.symbol).join(',');
if (jpSymbols !== '6758.T') throw new Error('state.jp wrong: ' + jpSymbols);
if (ctx.window.state.stocks.us.length !== 1) throw new Error('state.us changed');
if (!tornDown.includes('jp:7203.T')) throw new Error('teardown missing jp:7203.T: ' + tornDown);
if (!purged.includes('jp:7203.T')) throw new Error('cache purge missing jp:7203.T: ' + purged);
if (client.domCache.has('7203.T')) throw new Error('domCache still holds 7203.T');
// 3) A tombstone for an unknown symbol is a harmless no-op.
client.handleDeltas({ '9999.T': { symbol: '9999.T', _removed: true } });
// 4) A priced payload carrying a stray _removed flag is a quote, not a removal.
client.handleDeltas({ AAPL: { symbol: 'AAPL', price: 225, _removed: true } });
if (wrapperAapl.removed) throw new Error('priced payload must not be treated as removal');
// 5) PTS tombstone path removes the card the same way.
client.handlePtsDeltas({ AAPL: { symbol: 'AAPL', _removed: true } });
if (!wrapperAapl.removed) throw new Error('PTS tombstone did not remove AAPL card');
console.log('OK');
"""
    result = subprocess.run(
        ["node", "-e", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(pathlib.Path(__file__).resolve().parent.parent),
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert "OK" in result.stdout
