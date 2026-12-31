# routes/stocks/stream.py
"""Server-Sent Events (SSE) streaming and connection ticket endpoints."""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any

from flask import (
    Blueprint,
    Response,
    current_app,
    g,
    request,
    stream_with_context,
)

from app_state import app_state
from constants import (
    SSE_HEARTBEAT_INTERVAL,
    SSE_MODE2_FULL_SNAPSHOT_INTERVAL_SEC,
)
from error_codes import ErrorCode
from messaging import sse_event_log
from route_helpers import rate_limit
from routes.stocks.common import (
    _json_safe,
    _parse_last_event_id,
    _replay_frame_for_entry,
    is_market_open,
    require_sse_auth,
    require_trusted_or_admin,
    resolve_indices_for_response,
    resolve_stocks_for_response,
)
from services.realtime_engine import realtime_market_engine
from utils.networking import (
    SSE_TICKET_TTL_SEC,
    SseTicketSessionUnavailable,
    clear_consumed_sse_ticket,
    create_sse_ticket,
    restore_sse_ticket,
)
from utils.stock_payload import (
    error_response,
    ok_response,
)
from utils.tradingview_mapper import (
    get_tradingview_symbol,
    get_tradingview_ticker_tape_symbols,
)

logger = logging.getLogger(__name__)

stream_bp = Blueprint("stream", __name__)

# E-04: generation-keyed shared initial snapshots. The initial snapshot is
# expensive (resolve + merge + dumps) and identical for every client that
# connects within the same data generation, so the built JSON string is
# shared instead of rebuilt per connection. Keyed by sse_mode only (modes
# are 1/2), each entry carrying the generation + market flags it was built
# from. The bg announce path bumps the generation on every data mutation,
# and the flags cover time-based inputs, so a key match implies identical
# content. Only the string is shared; per-client seq ids are still emitted
# individually to preserve replay semantics.
_initial_snapshot_cache: dict[int, tuple[int, bool, bool, bool, str]] = {}
_initial_snapshot_lock = threading.Lock()
_initial_snapshot_log_seqs: dict[int, tuple[str, int]] = {}
_mode2_frame_log_seqs: dict[str, tuple[str, int]] = {}
_sse_frame_dedup_lock = threading.Lock()


_SSE_CAPACITY_ERROR_MARKERS = (
    "too many sse",
    "sse listener limit",
    "too many listeners",
)


def _is_sse_capacity_runtime_error(exc: BaseException) -> bool:
    """Return True only when *exc* reports the SSE listener admission cap.

    ``MessageAnnouncer.listen`` raises ``RuntimeError("too many SSE listeners")``
    when its local guard trips. Classifying by the generic word "limit"
    mislabelled unrelated runtime failures during snapshot assembly (for
    example an upstream "rate limit exceeded") as capacity errors and told the
    client "too many SSE connections" with TOO_MANY_REQUESTS instead of
    INTERNAL_SERVER_ERROR.
    """
    message = str(exc).lower()
    return any(marker in message for marker in _SSE_CAPACITY_ERROR_MARKERS)


def _emit_deduped_initial_snapshot(sse_mode: int, frame: str) -> int:
    """Emit *frame* to ``sse_event_log`` only if the snapshot changed or expired."""
    with _sse_frame_dedup_lock:
        prev = _initial_snapshot_log_seqs.get(sse_mode)
        if prev is not None and prev[0] == frame and sse_event_log.contains(prev[1], sse_mode):
            return prev[1]
        seq = sse_event_log.emit(sse_mode, "frame", frame)
        _initial_snapshot_log_seqs[sse_mode] = (frame, seq)
        return seq


def _emit_deduped_mode2_frame(kind_key: str, frame: str) -> int:
    """Emit a Mode-2 delta frame once across concurrent SSE connections."""
    with _sse_frame_dedup_lock:
        prev = _mode2_frame_log_seqs.get(kind_key)
        if prev is not None and prev[0] == frame and sse_event_log.contains(prev[1], 2):
            return prev[1]
        seq = sse_event_log.emit(2, "frame", frame)
        _mode2_frame_log_seqs[kind_key] = (frame, seq)
        return seq


def _emit_client_sse_frame(
    sse_mode: int, seq: int, frame: str, client_last_seq: int
) -> tuple[int, str]:
    """Ensure per-client SSE event IDs increase strictly even on dedup cache hits."""
    if seq <= client_last_seq:
        seq = sse_event_log.emit(sse_mode, "frame", frame)
    return seq, f"id: {seq}\n{frame}"


def _sse_data_generation() -> int:
    """Return the current SSE payload generation (0 when unavailable)."""
    try:
        import app_bg as app_bg_mod

        return int(getattr(app_bg_mod, "_sse_payload_generation", 0) or 0)
    except Exception:
        return 0


def _initial_snapshot_market_flags() -> tuple[bool, bool]:
    """Return the US/JP market-open flags for an initial snapshot.

    Called before ``sse_data_lock`` is acquired. ``is_market_open`` may perform
    a live Yahoo metadata request on a cache miss; holding the process-wide SSE
    data lock across that network I/O would stall every stock producer and
    every other SSE connection behind it.
    """
    return bool(is_market_open("us")), bool(is_market_open("jp"))


def _build_initial_snapshot_payload(
    sse_mode: int,
    *,
    snapshot_us_open: bool,
    snapshot_jp_open: bool,
) -> str:
    """Serialize the shared initial snapshot for *sse_mode*.

    Must be called while holding ``app_state.cache.sse_data_lock`` so the
    stock/index caches cannot change while the payload is being assembled.
    """
    stocks_payload = resolve_stocks_for_response(
        include_portfolio=False, real_data_only=(sse_mode == 2)
    )
    for market in ("us", "jp", "idx"):
        if market in stocks_payload and isinstance(stocks_payload[market], list):
            for s in stocks_payload[market]:
                if isinstance(s, dict) and "symbol" in s:
                    s["tv_symbol"] = s.get("tv_symbol") or get_tradingview_symbol(
                        s["symbol"], exchange=s.get("exchange")
                    )

    indices_payload = resolve_indices_for_response()
    us_stocks = stocks_payload.get("us")
    jp_stocks = stocks_payload.get("jp")
    all_stocks_list = (us_stocks if isinstance(us_stocks, list) else []) + (
        jp_stocks if isinstance(jp_stocks, list) else []
    )
    tv_ticker_tape = get_tradingview_ticker_tape_symbols(
        indices=indices_payload,
        stocks=all_stocks_list,
    )

    return json.dumps(
        _json_safe(
            {
                "stream_event": "initial_snapshot",
                "sse_mode": sse_mode,
                "stocks": stocks_payload,
                "indices": indices_payload,
                "tv_ticker_tape": tv_ticker_tape,
                "is_us_market_open": snapshot_us_open,
                "is_jp_market_open": snapshot_jp_open,
            }
        ),
        allow_nan=False,
    )


def _initial_snapshot_for_mode(sse_mode: int) -> str:
    """Return a cached or freshly built initial payload for *sse_mode*."""
    # Probe the network-backed market state BEFORE taking the data lock. The
    # resolved stock/index generation is checked under the lock so a payload is
    # only reused for the exact data generation it was built from.
    snapshot_us_open, snapshot_jp_open = _initial_snapshot_market_flags()
    snapshot_yf = bool(app_state.market.is_yf_rate_limited())
    with app_state.cache.sse_data_lock:
        snapshot_gen = _sse_data_generation()
        with _initial_snapshot_lock:
            cached_snapshot = _initial_snapshot_cache.get(sse_mode)
        if cached_snapshot is not None and cached_snapshot[:4] == (
            snapshot_gen,
            snapshot_yf,
            snapshot_us_open,
            snapshot_jp_open,
        ):
            return cached_snapshot[4]

        initial_payload = _build_initial_snapshot_payload(
            sse_mode,
            snapshot_us_open=snapshot_us_open,
            snapshot_jp_open=snapshot_jp_open,
        )
        with _initial_snapshot_lock:
            _initial_snapshot_cache[sse_mode] = (
                snapshot_gen,
                snapshot_yf,
                snapshot_us_open,
                snapshot_jp_open,
                initial_payload,
            )
        return initial_payload


@stream_bp.route("/api/stocks/stream/ticket", methods=["POST"])
@rate_limit(max_requests=30, window_seconds=60)
def api_create_sse_ticket() -> Any:
    """Issue a short-lived SSE connection ticket for browser clients."""
    ok, reason = require_trusted_or_admin(request, require_origin=False)
    if not ok:
        return error_response(ErrorCode.FORBIDDEN, details={"reason": reason}, status_code=403)

    try:
        ticket = create_sse_ticket(request)
    except SseTicketSessionUnavailable as exc:
        current_app.logger.warning("Refused to issue SSE ticket without a session: %s", exc)
        return error_response(
            ErrorCode.FORBIDDEN,
            details={"reason": "session required for SSE ticket"},
            status_code=403,
        )

    resp = ok_response({"ticket": ticket, "expires_in": SSE_TICKET_TTL_SEC})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    _cookie_secure = bool(current_app.config.get("SESSION_COOKIE_SECURE", False))
    resp.set_cookie(
        "sse_ticket",
        ticket,
        max_age=int(SSE_TICKET_TTL_SEC),
        httponly=True,
        secure=_cookie_secure,
        partitioned=_cookie_secure,
        samesite="Strict",
        path="/api/stocks",
    )
    return resp


@stream_bp.route("/api/stocks/stream", methods=["GET"])
@stream_bp.route("/stocks/stream", methods=["GET"])
@rate_limit(max_requests=30, window_seconds=60)
def api_stocks_stream() -> Any:
    """SSEストリームエンドポイント（接続数・モード切替対応）"""
    ok, reason = require_sse_auth(request)
    if not ok:
        return error_response(
            ErrorCode.FORBIDDEN,
            403,
            message=reason or "unauthorized",
            details={"reason": reason or "unauthorized"},
        )

    request_id = getattr(g, "request_id", "-")

    # An explicit but blank ``?mode=`` behaves like an omitted parameter and
    # must keep the same default (mode 2) instead of falling through to mode 1.
    raw_mode = (request.args.get("mode") or "").strip().lower() or "2"
    if raw_mode in ("0", "disabled", "off"):
        restore_sse_ticket(request)
        return ok_response(
            {"status": "disabled", "sse_mode": 0, "message": "SSE streaming disabled by client"}
        )

    sse_mode = 2 if raw_mode in ("2", "tradingview", "tradingview_realtime") else 1

    reservation = app_state.sse_listener_limiter.reserve()
    if reservation is None:
        restore_sse_ticket(request)
        current_app.logger.warning("SSE listener limit exceeded id=%s", request_id)
        return error_response(
            ErrorCode.TOO_MANY_REQUESTS,
            status_code=429,
            details={"reason": "too many SSE connections"},
        )
    clear_consumed_sse_ticket(request)

    announcer = app_state.sse_announcer_mode2 if sse_mode == 2 else app_state.sse_announcer_mode1

    def stream() -> Iterator[str]:
        try:
            with announcer.listener_context(enforce_limit=False) as q:
                rt_ctx: Any
                if sse_mode == 2:
                    rt_ctx = realtime_market_engine.client_context()
                else:
                    rt_ctx = nullcontext(None)

                with rt_ctx as rt_client_id:
                    current_app.logger.info(
                        "SSE Stream client connected id=%s (mode=%d)", request_id, sse_mode
                    )

                    last_event_id = _parse_last_event_id()
                    replay_entries = None
                    replayed_frames_count = 0
                    client_last_seq = 0
                    replay_requires_initial = False
                    if last_event_id > 0:
                        replay_requires_initial = not sse_event_log.contains(
                            last_event_id, sse_mode
                        )
                        if not replay_requires_initial:
                            client_last_seq = last_event_id
                        replay_entries = (
                            []
                            if replay_requires_initial
                            else sse_event_log.replay_after(last_event_id, sse_mode)
                        )
                        if replay_entries is not None:
                            for seq, kind, payload in replay_entries:
                                try:
                                    frame = _replay_frame_for_entry(seq, kind, payload, sse_mode)
                                    if frame is not None:
                                        client_last_seq = max(client_last_seq, seq)
                                        yield frame
                                        replayed_frames_count += 1
                                    else:
                                        replay_requires_initial = True
                                except Exception as exc:
                                    current_app.logger.warning(
                                        "Error processing replay frame seq=%s (mode=%d): %s",
                                        seq,
                                        sse_mode,
                                        exc,
                                    )
                                    replay_requires_initial = True
                            if not replay_requires_initial or replayed_frames_count > 0:
                                current_app.logger.info(
                                    "SSE Stream replayed %d event(s) (%d frame(s)) id=%s (mode=%d, last_event_id=%s)",
                                    len(replay_entries),
                                    replayed_frames_count,
                                    request_id,
                                    sse_mode,
                                    last_event_id,
                                )

                    send_initial = (
                        last_event_id <= 0
                        or replay_entries is None
                        or replay_requires_initial
                        or (len(replay_entries) > 0 and replayed_frames_count == 0)
                    )

                    if send_initial:
                        initial_payload = _initial_snapshot_for_mode(sse_mode)
                        initial_frame = f"retry: 3000\ndata: {initial_payload}\n\n"
                        initial_seq = _emit_deduped_initial_snapshot(sse_mode, initial_frame)
                        if sse_mode == 2:
                            try:
                                realtime_market_engine.get_market_deltas(rt_client_id)
                                realtime_market_engine.get_pts_deltas(rt_client_id)
                            except Exception as purge_exc:
                                current_app.logger.debug(
                                    "Failed to purge initial deltas: %s", purge_exc
                                )
                        initial_seq, initial_wire = _emit_client_sse_frame(
                            sse_mode, initial_seq, initial_frame, client_last_seq
                        )
                        client_last_seq = initial_seq
                        yield initial_wire

                    heartbeat_interval = SSE_HEARTBEAT_INTERVAL
                    last_heartbeat_mono = time.monotonic()
                    last_mode2_full_mono: float | None = (
                        last_heartbeat_mono if send_initial else None
                    )

                    def _queued_frame(item: str | tuple[Any, Any]) -> str:
                        nonlocal client_last_seq
                        if isinstance(item, tuple):
                            seq, msg = item
                            if isinstance(msg, str) and msg.startswith(":"):
                                return msg
                            if isinstance(seq, int):
                                if client_last_seq > 0 and seq <= client_last_seq:
                                    return ""
                                seq, wire = _emit_client_sse_frame(
                                    sse_mode, seq, str(msg), client_last_seq
                                )
                                client_last_seq = seq
                                return wire
                            return f"id: {seq}\n{msg}"
                        msg = item
                        if msg.startswith(":"):
                            return msg
                        seq = sse_event_log.emit(sse_mode, "frame", msg)
                        client_last_seq = max(client_last_seq, seq)
                        return f"id: {seq}\n{msg}"

                    while True:
                        dropped = False
                        while True:
                            try:
                                msg = q.get_nowait()
                                if msg is None:
                                    current_app.logger.info(
                                        "SSE listener dropped due to backpressure id=%s", request_id
                                    )
                                    dropped = True
                                    break
                                wire = _queued_frame(msg)
                                if wire:
                                    yield wire
                            except queue.Empty:
                                break
                        if dropped:
                            break

                        now_mono = time.monotonic()
                        if sse_mode == 2:
                            try:
                                deltas = realtime_market_engine.get_market_deltas(rt_client_id)
                                if deltas:
                                    current_app.logger.debug(
                                        "SSE sending realtime_update to client id=%s with %d symbol(s): %s",
                                        request_id,
                                        len(deltas),
                                        list(deltas.keys()),
                                    )
                                    delta_data = json.dumps(
                                        _json_safe(
                                            {"stream_event": "realtime_update", "deltas": deltas}
                                        ),
                                        allow_nan=False,
                                    )
                                    delta_frame = f"event: realtime_update\ndata: {delta_data}\n\n"
                                    seq = _emit_deduped_mode2_frame("realtime_update", delta_frame)
                                    seq, wire_delta = _emit_client_sse_frame(
                                        2, seq, delta_frame, client_last_seq
                                    )
                                    client_last_seq = seq
                                    yield wire_delta

                                pts_deltas = realtime_market_engine.get_pts_deltas(rt_client_id)
                                if pts_deltas:
                                    pts_data = json.dumps(
                                        _json_safe(
                                            {"stream_event": "pts_update", "deltas": pts_deltas}
                                        ),
                                        allow_nan=False,
                                    )
                                    pts_frame = f"event: pts_update\ndata: {pts_data}\n\n"
                                    seq = _emit_deduped_mode2_frame("pts_update", pts_frame)
                                    seq, wire_pts = _emit_client_sse_frame(
                                        2, seq, pts_frame, client_last_seq
                                    )
                                    client_last_seq = seq
                                    yield wire_pts
                            except Exception as e:
                                current_app.logger.debug(
                                    "Failed fetching realtime engine deltas: %s", e
                                )

                            if (
                                last_mode2_full_mono is None
                                or (now_mono - last_mode2_full_mono)
                                >= SSE_MODE2_FULL_SNAPSHOT_INTERVAL_SEC
                            ):
                                last_mode2_full_mono = now_mono
                                try:
                                    snapshot = realtime_market_engine.get_market_snapshot(
                                        rt_client_id
                                    )
                                    if snapshot:
                                        full_data = json.dumps(
                                            _json_safe(
                                                {
                                                    "stream_event": "realtime_update",
                                                    "deltas": snapshot,
                                                }
                                            ),
                                            allow_nan=False,
                                        )
                                        full_frame = (
                                            f"event: realtime_update\ndata: {full_data}\n\n"
                                        )
                                        # Record the snapshot like every other
                                        # mode-2 frame so the client's
                                        # Last-Event-ID advances past deltas
                                        # already folded into the snapshot;
                                        # otherwise a reconnect replays older
                                        # logged deltas on top of it.
                                        full_seq = _emit_deduped_mode2_frame(
                                            "full_snapshot", full_frame
                                        )
                                        full_seq, wire_full = _emit_client_sse_frame(
                                            2, full_seq, full_frame, client_last_seq
                                        )
                                        client_last_seq = full_seq
                                        yield wire_full
                                except Exception as e:
                                    current_app.logger.debug(
                                        "Failed emitting mode-2 periodic snapshot: %s", e
                                    )

                        if now_mono - last_heartbeat_mono >= heartbeat_interval:
                            heartbeat_data = json.dumps(
                                {"type": "heartbeat", "timestamp": time.time()}
                            )
                            yield f"event: heartbeat\ndata: {heartbeat_data}\n\n"
                            last_heartbeat_mono = now_mono

                        if sse_mode == 2 and rt_client_id is not None:
                            realtime_market_engine.wait_for_updates(rt_client_id, timeout=0.5)
                        else:
                            market_open = is_market_open("us") or is_market_open("jp")
                            wait_msg = None
                            got_msg = False
                            try:
                                wait_msg = q.get(timeout=0.5 if market_open else 2.0)
                                got_msg = True
                            except queue.Empty:
                                pass
                            if got_msg:
                                if wait_msg is None:
                                    current_app.logger.info(
                                        "SSE listener dropped id=%s", request_id
                                    )
                                    break
                                wire = _queued_frame(wait_msg)
                                if wire:
                                    yield wire
                            elif not market_open:
                                yield ": keepalive\n\n"
        except GeneratorExit:
            raise
        except (BrokenPipeError, ConnectionResetError):
            current_app.logger.debug("SSE client disconnected id=%s", request_id)
            return
        except RuntimeError as exc:
            if _is_sse_capacity_runtime_error(exc):
                current_app.logger.warning(
                    "SSE listener limit exceeded concurrently id=%s: %s", request_id, exc
                )
                err_data = json.dumps(
                    {
                        "ok": False,
                        "error": "too many SSE connections",
                        "error_flag": True,
                        "code": str(ErrorCode.TOO_MANY_REQUESTS),
                        "error_code": int(ErrorCode.TOO_MANY_REQUESTS),
                        "message": "too many SSE connections",
                        "details": {"reason": "too many SSE connections"},
                    }
                )
                yield f"event: error\ndata: {err_data}\n\n"
                return
            current_app.logger.exception("SSE stream error id=%s", request_id)
            try:
                err_data = json.dumps(
                    {
                        "ok": False,
                        "error": "stream error",
                        "error_flag": True,
                        "code": str(ErrorCode.INTERNAL_SERVER_ERROR),
                        "error_code": int(ErrorCode.INTERNAL_SERVER_ERROR),
                        "message": "stream error",
                        "details": {"reason": "stream error"},
                    }
                )
                yield f"event: error\ndata: {err_data}\n\n"
            except Exception:
                pass
        except Exception as exc:
            if (
                isinstance(exc, (BrokenPipeError, ConnectionResetError))
                or "broken pipe" in str(exc).lower()
            ):
                current_app.logger.debug("SSE client disconnected id=%s: %s", request_id, exc)
                return
            current_app.logger.exception("SSE stream error id=%s", request_id)
            try:
                err_data = json.dumps(
                    {
                        "ok": False,
                        "error": "stream error",
                        "error_flag": True,
                        "code": str(ErrorCode.INTERNAL_SERVER_ERROR),
                        "error_code": int(ErrorCode.INTERNAL_SERVER_ERROR),
                        "message": "stream error",
                        "details": {"reason": "stream error"},
                    }
                )
                yield f"event: error\ndata: {err_data}\n\n"
            except Exception:
                pass
        finally:
            reservation.release()

    try:
        response = Response(
            stream_with_context(stream()),  # type: ignore[call-overload,no-matching-overload]
            mimetype="text/event-stream",
        )
    except Exception:
        reservation.release()
        raise
    response.call_on_close(reservation.release)
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"
    return response
