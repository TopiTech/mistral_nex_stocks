# services/realtime/tv_client.py
"""TradingView WebSocket client implementing TV message framing (~m~len~m~payload)."""

from __future__ import annotations

import json
import logging
import math
import secrets
import string
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from services.realtime.utils import (
    TickerPayload,
    _get_facade_attr,
    _interruptible_sleep,
    websocket,
)
from utils.normalization import _finite_number, is_bool_like
from utils.text_utils import sanitize_log_text

logger = logging.getLogger(__name__)

_MAX_UPSTREAM_LOG_TEXT = 200


def _safe_upstream_log_text(value: Any, limit: int = _MAX_UPSTREAM_LOG_TEXT) -> str:
    """Bound and sanitize remote-controlled text before it reaches a log sink.

    WebSocket exception text and server close reasons are attacker/proxy
    controlled: raw newlines or ANSI escapes could forge log lines or inject
    terminal sequences. Strips C0/CRLF controls and caps the length.
    """
    text = sanitize_log_text(value).strip()
    return text if len(text) <= limit else text[:limit] + "..."

# A TV frame length token is a short decimal count. Python 3.11+ refuses
# ``int()`` on digit strings longer than ~4300 characters, and a malformed
# upstream frame must never raise out of the websocket receive callback (that
# would tear down the quote loop for every subscribed symbol).
_MAX_TV_FRAME_LENGTH_DIGITS = 20


def _iter_tv_frame_bodies(raw: str) -> Iterator[str]:
    """Yield the body of every complete ``~m~len~m~body`` frame in *raw*.

    The length token is upstream-controlled. It is accepted only when it is a
    short ASCII decimal; oversized or non-numeric tokens are skipped instead of
    raising ``ValueError`` from ``int()``. An incomplete trailing frame stops
    iteration so the transport can wait for the rest of the bytes.
    """
    pos = 0
    raw_len = len(raw)
    while pos < raw_len:
        start_m = raw.find("~m~", pos)
        if start_m == -1:
            break
        end_m = raw.find("~m~", start_m + 3)
        if end_m == -1:
            break
        len_str = raw[start_m + 3 : end_m]
        body_start = end_m + 3
        if (
            not len_str
            or len(len_str) > _MAX_TV_FRAME_LENGTH_DIGITS
            or not len_str.isascii()
            or not len_str.isdigit()
        ):
            pos = end_m
            continue
        try:
            length = int(len_str)
        except (ValueError, OverflowError):
            pos = end_m
            continue
        end_body = body_start + length
        if end_body > raw_len:
            break
        yield raw[body_start:end_body]
        pos = end_body


def _get_rt_attr(name: str, fallback: Any) -> Any:
    return _get_facade_attr(name, fallback)


def _get_logger() -> Any:
    return _get_rt_attr("logger", logger)


class TradingViewWSClient:
    """TradingView WebSocket client implementing TV message framing (~m~len~m~payload)."""

    WS_URL = "wss://data.tradingview.com/socket.io/websocket"
    ORIGIN = "https://data.tradingview.com"
    STOP_JOIN_TIMEOUT_SEC = 2.0

    def __init__(
        self,
        symbols: list[str] | None = None,
        on_update_callback: Callable[[TickerPayload], None] | None = None,
    ) -> None:
        self.symbols: set[str] = set(symbols or [])
        self.on_update_callback = on_update_callback
        self.session_id = "qs_" + "".join(secrets.choice(string.ascii_lowercase) for _ in range(12))
        self.ws: Any = None
        self.running = False
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self._subscriptions_managed = bool(self.symbols)
        self._lifecycle_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._subscription_op_lock = threading.Lock()
        self._worker_epoch = 0
        self._last_quotes: dict[str, TickerPayload] = {}
        self._quotes_received_count = 0
        self.connected = False
        self.last_connected_at = 0.0

    def _safe_send(self, ws: Any, message: str) -> bool:
        """Thread-safely send a message over WebSocket socket."""
        if ws is None:
            return False
        with self._send_lock:
            try:
                ws.send(message)
                return True
            except Exception as exc:
                logger.debug("Failed sending WS frame: %s", exc)
                return False

    def _is_worker_current(self, epoch: int) -> bool:
        with self._lifecycle_lock:
            return self.running and epoch == self._worker_epoch

    @staticmethod
    def format_tv_message(func: str, args: list[Any]) -> str:
        """Wrap payload in ~m~len~m~ TradingView framing."""
        payload = json.dumps({"m": func, "p": args}, separators=(",", ":"))
        return f"~m~{len(payload)}~m~{payload}"

    @staticmethod
    def parse_tv_messages(raw: str) -> list[dict[str, Any]]:
        """Parse concatenated ~m~len~m~json messages from raw WS stream."""
        results = []
        for msg_body in _iter_tv_frame_bodies(raw):
            if msg_body.startswith("~h~"):
                continue
            try:
                results.append(json.loads(msg_body))
            except Exception:
                logger.debug("Failed to parse TV json body: %s", _safe_upstream_log_text(msg_body))
        return results

    def add_symbol(self, symbol: str) -> None:
        with self._subscription_op_lock:
            with self.lock:
                self._subscriptions_managed = True
                if symbol in self.symbols:
                    return
                self.symbols.add(symbol)

            ws_to_send = None
            session_id = None
            can_send = False
            if self._lifecycle_lock.acquire(timeout=1.0):
                try:
                    can_send = self.ws is not None and self.running and self.connected
                    ws_to_send = self.ws
                    session_id = self.session_id
                finally:
                    self._lifecycle_lock.release()
            if can_send and ws_to_send:
                msg = self.format_tv_message("quote_add_symbols", [session_id, symbol])
                self._safe_send(ws_to_send, msg)

    def remove_symbol(self, symbol: str) -> None:
        with self._subscription_op_lock:
            with self.lock:
                self._subscriptions_managed = True
                if symbol not in self.symbols:
                    return
                self.symbols.remove(symbol)
                self._last_quotes.pop(symbol, None)

            ws_to_send = None
            session_id = None
            can_send = False
            if self._lifecycle_lock.acquire(timeout=1.0):
                try:
                    can_send = self.ws is not None and self.running and self.connected
                    ws_to_send = self.ws
                    session_id = self.session_id
                finally:
                    self._lifecycle_lock.release()
            if can_send and ws_to_send:
                msg = self.format_tv_message("quote_remove_symbols", [session_id, symbol])
                self._safe_send(ws_to_send, msg)

    def _on_message(self, ws: Any, message: Any) -> None:
        if isinstance(message, (bytes, bytearray)):
            message = bytes(message).decode("utf-8", errors="replace")
        elif not isinstance(message, str):
            return
        hb_replies: list[str] = []
        parsed_list: list[dict[str, Any]] = []
        if self.parse_tv_messages is _ORIG_PARSE_TV_MESSAGES:
            for msg_body in _iter_tv_frame_bodies(message):
                if msg_body.startswith("~h~"):
                    hb_replies.append(f"~m~{len(msg_body)}~m~{msg_body}")
                    continue
                try:
                    parsed_list.append(json.loads(msg_body))
                except Exception:
                    logger.debug("Failed to parse TV json body: %s", _safe_upstream_log_text(msg_body))
        else:
            for msg_body in _iter_tv_frame_bodies(message):
                if msg_body.startswith("~h~"):
                    hb_replies.append(f"~m~{len(msg_body)}~m~{msg_body}")
            parsed_list = self.parse_tv_messages(message)

        for hb_reply in hb_replies:
            self._safe_send(ws, hb_reply)

        for msg in parsed_list:
            if not isinstance(msg, dict):
                continue
            m_type = msg.get("m")
            p_args = msg.get("p")
            if m_type == "qsd" and isinstance(p_args, list) and len(p_args) >= 2:
                qsd_data = p_args[1]
                if isinstance(qsd_data, dict):
                    symbol = qsd_data.get("n")
                    values = qsd_data.get("v", {})
                    # ``v`` is provider-controlled JSON. Requiring a mapping and
                    # a string symbol here keeps a malformed frame from raising
                    # and discarding the remaining qsd frames in the same batch.
                    if (
                        not isinstance(symbol, str)
                        or not symbol
                        or not isinstance(values, dict)
                        or not values
                        or not any(k in values for k in ("lp", "ch", "chp", "volume"))
                        or not self.on_update_callback
                    ):
                        continue

                    with self.lock:
                        if self._subscriptions_managed and symbol not in self.symbols:
                            continue
                        prev_quote = dict(self._last_quotes.get(symbol, {}))
                    price = prev_quote.get("price")
                    change = prev_quote.get("change", 0.0)
                    change_percent = prev_quote.get("change_percent", 0.0)
                    volume = prev_quote.get("volume", 0)

                    if "lp" in values and values["lp"] is not None:
                        p_val = _finite_number(values["lp"])
                        if p_val is not None and p_val > 0:
                            price = p_val

                    if "ch" in values and values["ch"] is not None:
                        c_val = _finite_number(values["ch"])
                        if c_val is not None:
                            change = c_val

                    if "chp" in values and values["chp"] is not None:
                        cp_val = _finite_number(values["chp"])
                        if cp_val is not None:
                            change_percent = cp_val

                    if "volume" in values and values["volume"] is not None:
                        v_raw = None if is_bool_like(values["volume"]) else _finite_number(values["volume"])
                        if v_raw is not None and v_raw >= 0:
                            volume = int(v_raw)

                    if price is None or not math.isfinite(price) or price <= 0:
                        continue

                    payload: TickerPayload = {
                        "symbol": symbol,
                        "price": price,
                        "change": change,
                        "change_percent": change_percent,
                        "volume": volume,
                        "source": "tradingview",
                        "updated_at": time.time(),
                    }
                    with self.lock:
                        # Re-check the subscription under the same lock that
                        # publishes the quote. A concurrent remove_symbol()
                        # between the read above and this write would otherwise
                        # resurrect the removed symbol in _last_quotes and keep
                        # reporting quotes for a symbol nobody subscribes to.
                        if self._subscriptions_managed and symbol not in self.symbols:
                            continue
                        self._last_quotes[symbol] = payload.copy()
                        self._quotes_received_count = (
                            getattr(self, "_quotes_received_count", 0) + 1
                        )
                    logger.debug(
                        "[TradingView WS] Realtime quote update for %s: price=%.2f, change=%.2f (source=tradingview)",
                        _safe_upstream_log_text(symbol),
                        payload["price"],
                        payload["change"],
                    )
                    try:
                        self.on_update_callback(payload.copy())

                        if ":" in symbol:
                            bare_sym = symbol.split(":")[-1]
                            bare_payload = dict(payload)
                            bare_payload["symbol"] = bare_sym
                            self.on_update_callback(bare_payload)
                            if "." in bare_sym:
                                dash_payload = dict(payload)
                                dash_payload["symbol"] = bare_sym.replace(".", "-")
                                self.on_update_callback(dash_payload)
                    except Exception as cb_exc:
                        # ``symbol``/exception text come from the upstream frame
                        # and callback; strip control characters so they cannot
                        # forge extra log lines.
                        logger.warning(
                            "[TradingView WS] on_update_callback error for %s: %s",
                            _safe_upstream_log_text(symbol),
                            _safe_upstream_log_text(cb_exc),
                        )

    def is_symbol_subscribed(self, symbol: str) -> bool:
        """Return True if *symbol* (or its exchange-prefixed/dot variant) is subscribed."""
        with self.lock:
            if not self._subscriptions_managed:
                return True
            if symbol in self.symbols:
                return True
            dot_sym = symbol.replace("-", ".")
            for sub in self.symbols:
                bare = sub.split(":")[-1] if ":" in sub else sub
                if bare == symbol or bare == dot_sym:
                    return True
            return False

    def _on_ws_error(self, ws: Any, err: Any) -> None:
        lifecycle_lock = getattr(self, "_lifecycle_lock", None)
        if lifecycle_lock is not None:
            with lifecycle_lock:
                self.connected = False
        else:
            self.connected = False
        err_str = str(err)
        safe_err = _safe_upstream_log_text(err)
        if (
            "opcode=8" in err_str
            or "0x03e8" in err_str
            or "goodbye" in err_str.lower()
            or "1000" in err_str
        ):
            _get_logger().info("TradingView WS clean close frame received: %s", safe_err)
        else:
            _get_logger().info("TradingView WS notice: %s", safe_err)

    def _on_ws_close(self, ws: Any, close_status_code: Any, close_msg: Any) -> None:
        lifecycle_lock = getattr(self, "_lifecycle_lock", None)
        if lifecycle_lock is not None:
            with lifecycle_lock:
                self.connected = False
        else:
            self.connected = False
        logger.info(
            "TradingView WS closed (status=%s msg=%s)",
            _safe_upstream_log_text(close_status_code),
            _safe_upstream_log_text(close_msg),
        )

    def _run_ws(self, epoch: int) -> None:
        backoff = 1.0
        worker_thread = threading.current_thread()
        try:
            while self._is_worker_current(epoch):
                from app_state import app_state

                ws_mod = _get_facade_attr("websocket", websocket)
                if ws_mod is None:
                    logger.info("websocket-client not available. TV WS worker sleeping...")
                    sleep_fn = _get_rt_attr("_interruptible_sleep", _interruptible_sleep)
                    sleep_fn(
                        lambda: self._is_worker_current(epoch)
                        and not app_state.execution.shutdown_event.is_set(),
                        10.0,
                        step=0.1,
                    )
                    if app_state.execution.shutdown_event.is_set():
                        break
                    continue

                ws_app: Any = None
                try:
                    session_id = "qs_" + "".join(
                        secrets.choice(string.ascii_lowercase) for _ in range(12)
                    )

                    with self.lock:
                        sym_count = len(self.symbols)
                    logger.info(
                        "Connecting to TradingView WS (%d subscribed symbol(s))...",
                        sym_count,
                    )

                    def _on_message_current(ws: Any, message: Any) -> None:
                        if self._is_worker_current(epoch):
                            self._on_message(ws, message)

                    def _on_error_current(ws: Any, err: Any) -> None:
                        if self._is_worker_current(epoch):
                            self._on_ws_error(ws, err)

                    def _on_close_current(ws: Any, status: Any, message: Any) -> None:
                        if self._is_worker_current(epoch):
                            self._on_ws_close(ws, status, message)

                    ws_app = ws_mod.WebSocketApp(
                        self.WS_URL,
                        header={"Origin": self.ORIGIN},
                        on_message=_on_message_current,
                        on_error=_on_error_current,
                        on_close=_on_close_current,
                    )
                    session_connected_mono: list[float | None] = [None]
                    with self.lock:
                        session_quote_count_start = getattr(self, "_quotes_received_count", 0)

                    def _on_open(
                        ws: Any,
                        current_session_id: str = session_id,
                        connected_slot: list[float | None] = session_connected_mono,
                    ) -> None:
                        with self._lifecycle_lock:
                            is_current = self.running and epoch == self._worker_epoch
                        if not is_current:
                            try:
                                ws.close()
                            except Exception as exc:
                                logger.debug("Failed closing stale TradingView WS: %s", exc)
                            return
                        with self.lock:
                            sym_count = len(self.symbols)
                        logger.info(
                            "TradingView WS connected (session=%s, symbols=%d)",
                            current_session_id,
                            sym_count,
                        )
                        with self._send_lock:
                            for hs_msg in (
                                self.format_tv_message(
                                    "set_auth_token", ["unauthorized_user_token"]
                                ),
                                self.format_tv_message(
                                    "quote_create_session", [current_session_id]
                                ),
                                self.format_tv_message(
                                    "quote_set_fields",
                                    [
                                        current_session_id,
                                        "lp",
                                        "ch",
                                        "chp",
                                        "volume",
                                    ],
                                ),
                            ):
                                try:
                                    ws.send(hs_msg)
                                except Exception as exc:
                                    logger.debug("Failed sending WS handshake frame: %s", exc)
                                    try:
                                        ws.close()
                                    except Exception:
                                        pass
                                    return
                        with self._lifecycle_lock:
                            if not (self.running and epoch == self._worker_epoch):
                                return
                            self.connected = True
                            connected_slot[0] = time.monotonic()
                            self.last_connected_at = time.time()
                        with self.lock:
                            sym_list = list(self.symbols)
                        for sym in sym_list:
                            if not self._is_worker_current(epoch):
                                break
                            with self._subscription_op_lock:
                                with self.lock:
                                    if sym not in self.symbols:
                                        continue
                                self._safe_send(
                                    ws,
                                    self.format_tv_message(
                                        "quote_add_symbols", [current_session_id, sym]
                                    ),
                                )

                    ws_app.on_open = _on_open
                    with self._lifecycle_lock:
                        if not self.running or epoch != self._worker_epoch:
                            return
                        self.session_id = session_id
                        self.ws = ws_app
                    ws_app.run_forever(ping_interval=20, ping_timeout=10)
                    with self.lock:
                        quotes_now = getattr(self, "_quotes_received_count", 0)
                    if session_connected_mono[0] is not None and (
                        (time.monotonic() - session_connected_mono[0]) >= 30.0
                        or quotes_now > session_quote_count_start
                    ):
                        backoff = 1.0
                except Exception as exc:
                    if self._is_worker_current(epoch):
                        logger.info(
                            "TradingView WS Exception: %s",
                            _safe_upstream_log_text(exc),
                        )

                if not self._is_worker_current(epoch):
                    break
                with self._lifecycle_lock:
                    self.connected = False
                    if self.ws is ws_app:
                        self.ws = None
                logger.info("Reconnecting TradingView WS in %.1f seconds...", backoff)
                sleep_fn = _get_rt_attr("_interruptible_sleep", _interruptible_sleep)
                try:
                    from app_state import app_state as _app_state

                    _shutdown_ev = _app_state.execution.shutdown_event
                except Exception:
                    _shutdown_ev = None
                sleep_fn(
                    lambda ev=_shutdown_ev: (
                        self._is_worker_current(epoch)
                        and (ev is None or not ev.is_set())
                    ),
                    backoff,
                )
                if _shutdown_ev is not None and _shutdown_ev.is_set():
                    break
                backoff = min(backoff * 1.5, 10.0)
        finally:
            restart_pending = False
            restart_epoch = 0
            unexpected_exit = False
            try:
                from app_state import app_state

                shutting_down = app_state.execution.shutdown_event.is_set()
            except Exception:
                shutting_down = False
            with self._lifecycle_lock:
                if shutting_down:
                    self.running = False
                unexpected_exit = (
                    self.running and epoch == self._worker_epoch and not shutting_down
                )
                if self.thread is worker_thread and not unexpected_exit:
                    self.thread = None
                if not unexpected_exit:
                    restart_pending = self.running and epoch != self._worker_epoch
                    restart_epoch = self._worker_epoch
                self.connected = False
            if unexpected_exit:
                logger.warning(
                    "TradingView WS worker exited unexpectedly (epoch=%s); "
                    "retaining dead thread reference for watchdog recovery.",
                    epoch,
                )
            if restart_pending:
                replacement: threading.Thread | None = None
                with self._lifecycle_lock:
                    if self.running and self._worker_epoch == restart_epoch and self.thread is None:
                        self._worker_epoch += 1
                        replacement_epoch = self._worker_epoch
                        replacement = threading.Thread(
                            target=self._run_ws,
                            args=(replacement_epoch,),
                            daemon=True,
                            name="TradingViewWSWorker",
                        )
                        self.thread = replacement
                        replacement.start()

    def start(self) -> None:
        with self._lifecycle_lock:
            if self.thread is not None and self.thread.is_alive():
                self.running = True
                return
            self.running = True
            self._worker_epoch += 1
            epoch = self._worker_epoch
            worker = threading.Thread(
                target=self._run_ws,
                args=(epoch,),
                daemon=True,
                name="TradingViewWSWorker",
            )
            self.thread = worker
            worker.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            self.running = False
            self._worker_epoch += 1
            ws_app = self.ws
            worker = self.thread
            self.ws = None
        if ws_app:
            try:
                ws_app.close()
                sock = getattr(ws_app, "sock", None)
                if sock is not None:
                    try:
                        sock.close()
                    except (OSError, AttributeError, ValueError) as exc:
                        logger.debug("Failed closing TradingView WS socket: %s", exc)
            except Exception as exc:
                logger.debug("Failed closing TradingView WS connection: %s", exc)
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=self.STOP_JOIN_TIMEOUT_SEC)
        with self._lifecycle_lock:
            if self.thread is worker and (worker is None or not worker.is_alive()):
                self.thread = None
            self.connected = False


_ORIG_PARSE_TV_MESSAGES = TradingViewWSClient.parse_tv_messages
