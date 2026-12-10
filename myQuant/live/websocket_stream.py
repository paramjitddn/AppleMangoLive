"""
live/websocket_stream.py

SmartAPI WebSocket streaming module for unified trading system.

Features:
- Multiple instrument streams (up to 3 per SmartAPI account)
- User-selectable feed type: LTP, Quote, SnapQuote
- Event-driven tick delivery to tick buffer and OHLC aggregator
- Robust reconnect and error handling
- Integration with GUI controls and manual refresh
- Angel One compatible exchange type mapping

Usage:
- Import and call `start_stream()` from the live runner or GUI.
- All ticks passed safely for simulation; never to live order endpoints.
"""

import logging
import ssl
import threading
import time
import json
from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional

import requests
from websocket import (
    ABNF, WebSocket, WebSocketBadStatusException, WebSocketException, WebSocketTimeoutException,
)

try:
    from SmartApi.smartWebSocketV2 import SmartWebSocketV2  # Capital 'A' - correct package name
except ImportError:
    # Allow graceful failure if SmartAPI is not installed
    # The calling module (BrokerAdapter) will handle this.
    SmartWebSocketV2 = None  # Install with pip install smartapi-python

# Import Angel One exchange type mapper
from myQuant.utils.exchange_mapper import map_to_angel_exchange_type

logger = logging.getLogger(__name__)

_MARKET_DATA_URL = "wss://smartapisocket.angelone.in/smart-stream"
_MARKET_TLS_FAILURE = "Angel One market-data TLS certificate verification failed"
_MARKET_CONNECTION_LIMIT = (
    "Angel One refused the market-data WebSocket (HTTP 429). "
    "Check the account's concurrent stream limit and close an unused stream before retrying."
)

_FEED_TYPE_MODES = {
    "LTP": 1,
    "QUOTE": 2,
    "SNAPQUOTE": 3,
    "SNAP_QUOTE": 3,
    "20DEPTH": 4,
}


def _resolve_feed_mode(feed_type: str) -> int:
    """Resolve a configured feed label to SmartWebSocketV2's numeric mode."""
    normalized = str(feed_type).strip().replace("-", "_").replace(" ", "_").upper()
    try:
        return _FEED_TYPE_MODES[normalized]
    except KeyError as exc:
        supported = ", ".join(sorted(_FEED_TYPE_MODES))
        raise ValueError(
            f"Unsupported WebSocket feed_type: {feed_type!r}; "
            f"expected one of {supported}"
        ) from exc


# Suppress known SmartAPI WebSocket callback signature mismatch
class SmartAPIWebSocketFilter(logging.Filter):
    """Filter out known SmartAPI library bugs that don't affect functionality."""
    def filter(self, record):
        # Suppress: SmartWebSocketV2._on_close() takes 2 positional arguments but 4 were given
        if "SmartWebSocketV2._on_close()" in record.getMessage() and "positional arguments" in record.getMessage():
            return False
        return True

# Apply filter to websocket logger
logging.getLogger('websocket').addFilter(SmartAPIWebSocketFilter())

# Phase 1.5: Pre-convergence instrumentation
_pre_convergence_instrumentor = None

def set_pre_convergence_instrumentor(instrumentor):
    """Set the Phase 1.5 instrumentor for pre-convergence measurements."""
    global _pre_convergence_instrumentor
    import sys
    _pre_convergence_instrumentor = instrumentor
    logger.info(f"🔬 [WEBSOCKET_STREAM] Instrumentor SET: {instrumentor is not None}, Type: {type(instrumentor).__name__ if instrumentor else 'None'}")
    logger.info(f"🔬 [WEBSOCKET_STREAM] Module ID when SET: {id(sys.modules[__name__])}")
    logger.info(f"🔬 [WEBSOCKET_STREAM] Variable ID when SET: {id(_pre_convergence_instrumentor)}")

class WebSocketTickStreamer:
    def __init__(
        self,
        api_key: str,
        client_code: str,
        feed_token: str,
        symbol_tokens: list[Mapping[str, Any]],
        feed_type: str = "Quote",
        on_tick: Optional[
            Callable[[Dict[str, Any], str], None]
        ] = None,
        auth_token: Optional[str] = None,
        error_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[
            Callable[[str, Dict[str, Any]], None]
        ] = None,
        *,
        run_profile: Optional[str] = None,
    ) -> None:
        """
        api_key: SmartAPI API key
        client_code: User/Account code
        feed_token: Obtained from SmartAPI session
        auth_token: JWT token for authentication (required for SmartWebSocketV2)
        symbol_tokens: list of dicts [{"symbol": ..., "token": ..., "exchange": ...}]
        feed_type: 'LTP', 'Quote', or 'SnapQuote'
        on_tick: callback(tick_dict, symbol) called when new tick arrives
        error_callback: Optional callback for fatal errors
        status_callback: Optional callback for GUI status notifications
        """
        if SmartWebSocketV2 is None:
            raise ImportError("SmartWebSocketV2 (smartapi) package not available.")
        self.api_key = api_key
        self.auth_token = auth_token
        self.client_code = client_code
        self.feed_token = feed_token
        self.symbol_tokens = symbol_tokens[:3]  # SmartAPI allows max 3
        self.feed_type = str(feed_type).strip()
        # Validate before starting a background WebSocket thread so an invalid
        # configuration cannot trigger an endless library reconnect loop.
        self.feed_mode = _resolve_feed_mode(self.feed_type)
        self._verify_market_tls = run_profile in ("STREAM_PAPER", "STREAM_LIVE")
        if on_tick is None:
            raise ValueError(
                "WebSocketTickStreamer requires an engine-queue tick callback"
            )
        self.on_tick = on_tick
        self.ws: Optional["SmartWebSocketV2"] = None
        self.running = False
        self._stop_requested = False
        self.thread = None
        # Robustness priority: Always allow auto-reconnection
        # User must explicitly confirm stop via GUI dialog
        
        # Reconnect tracking for error propagation
        self.reconnect_attempts = 0
        self.max_reconnect_attempts = 3  # Changeable
        self.error_callback = error_callback
        self.status_callback = status_callback
        self.reconnect_delay = 1  # Start with 1 second delay
        self.max_reconnect_delay = 30  # Max 30 seconds between attempts

    def _on_open(self, ws: Any) -> None:
        assert self.ws is not None, "WebSocket object must be initialized before _on_open is called."
        if self._stop_requested:
            logger.info("Ignoring WebSocket connection opened after stream stop")
            self.ws.close_connection()
            return
        logger.info("WebSocket connection OPEN")
        # Reset reconnect attempts and delay on successful connection
        self.reconnect_attempts = 0
        self.reconnect_delay = 1  # Reset to initial delay
        
        # SmartWebSocketV2.subscribe() expects:
        # subscribe(correlation_id, mode, token_list)
        # mode: 1=LTP, 2=Quote, 3=SnapQuote, 4=20Depth
        mode = self.feed_mode
        
        # Build token list with exchange type mapping
        token_list = []
        for s in self.symbol_tokens:
            try:
                # Convert exchange code to Angel One exchange_type integer
                angel_exchange_type = map_to_angel_exchange_type(s['exchange'])
                token_entry = {
                    "exchangeType": angel_exchange_type,  # Use Angel One integer format
                    "tokens": [s['token']]
                }
                token_list.append(token_entry)
                logger.info(f"Mapped {s['exchange']} -> exchange_type={angel_exchange_type} for {s['symbol']}")
            except ValueError as e:
                logger.error(f"Exchange mapping failed for {s['symbol']}: {e}")
                continue
        
        if token_list:
            # SmartWebSocketV2.subscribe() canonical signature.
            correlation_id = "myQuant_stream"
            self.ws.subscribe(correlation_id, mode, token_list)
            logger.info(f"Subscribed to {len(token_list)} stream(s): {[s['symbol'] for s in self.symbol_tokens]} [mode={mode}, feed_type={self.feed_type}]")
            if self.status_callback is not None:
                self.status_callback("connection_restored", {
                    "message": "WebSocket subscription restored"
                })
        else:
            raise RuntimeError(
                "No valid exchange mappings found; subscription failed"
            )

    def _resolve_symbol(self, data: Mapping[str, Any]) -> str:
        broker_symbol = data.get("tradingsymbol", data.get("symbol"))
        if broker_symbol:
            return str(broker_symbol)

        raw_token = data.get("token")
        if raw_token is None:
            return ""
        token_text = str(raw_token)
        for subscription in self.symbol_tokens:
            if str(subscription["token"]) == token_text:
                return str(subscription["symbol"])
        return ""

    def _on_data(
        self, ws: Any, message: Any, *, callback_ns: Optional[int] = None,
    ) -> None:
        if callback_ns is None:
            callback_ns = time.perf_counter_ns()
        # Robustness priority: Process all ticks, always allow reconnection
        # Stop only when user explicitly confirms via GUI dialog
        if self._stop_requested:
            return
        if (self.feed_mode == _FEED_TYPE_MODES["SNAP_QUOTE"]
                and (self.ws is None or ws is not self.ws.wsapp)):
            # A late callback from a retired socket must not inherit the new generation.
            return
        try:
            # Phase 1.5: Start pre-convergence measurement
            global _pre_convergence_instrumentor
            
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.start_websocket_tick()
            
            # Handle both JSON string and dict object from SmartAPI
            if isinstance(message, str):
                # Phase 1.5: Measure JSON parsing
                if _pre_convergence_instrumentor:
                    with _pre_convergence_instrumentor.measure_websocket('json_parse'):
                        data = json.loads(message)
                else:
                    data = json.loads(message)
            else:
                data = message
            if not isinstance(data, Mapping):
                raise TypeError(
                    "WebSocket message must decode to a mapping"
                )
            
            raw_tick = {
                "source": "BROKER_STREAM",
                "instrument_token": str(data.get("token", "") or ""),
                "exchange_timestamp": data.get("exchange_timestamp"),
                "raw_price": data.get("ltp", data.get("last_traded_price")),
                "raw_volume": data.get(
                    "volume",
                    data.get("volume_trade_for_the_day"),
                ),
                "symbol": self._resolve_symbol(data),
                "exchange": data.get("exchange", ""),
                "raw": data,
                "websocket_callback_ns": callback_ns,
            }

            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.set_websocket_event_timestamp(
                    raw_tick["exchange_timestamp"]
                )

            if self.on_tick:
                # Phase 1.5: End websocket measurement before callback
                if _pre_convergence_instrumentor:
                    _pre_convergence_instrumentor.end_websocket_tick()
                
                self.on_tick(raw_tick, raw_tick['symbol'])
            else:
                # End measurement even if no callback
                if _pre_convergence_instrumentor:
                    _pre_convergence_instrumentor.end_websocket_tick()
                    
        except Exception as e:
            logger.error(f"Error in streamed tick: {e}")
            # End measurement on error too
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.end_websocket_tick()

    def _on_snap_quote_frame(self, ws, frame, data_type, _continue_flag):
        """Contain an isolated malformed binary frame before the SDK error handler."""
        callback_ns = time.perf_counter_ns()
        sdk = self.ws
        if self._stop_requested or sdk is None or ws is not sdk.wsapp or data_type != 2:
            return
        # The SnapQuote wire packet is fixed size in the pinned SDK.
        if not isinstance(frame, (bytes, bytearray)) or len(frame) != 379 or frame[0] != 3:
            if self.status_callback is not None:
                self.status_callback("invalid_snap_quote_frame", {})
            return
        self._on_data(ws, sdk._parse_binary_data(frame), callback_ns=callback_ns)

    def _on_error(self, ws, error):
        if self._stop_requested:
            logger.info("Ignoring WebSocket error after intentional stream stop: %s", error)
            return
        logger.error(f"WebSocket error: {error}")
        if self.error_callback is not None:
            self.error_callback(str(error))

    def _on_close(self, ws, close_status_code=None, close_msg=None):
        """Handle WebSocket closure with immediate notification and smart reconnection."""
        was_running = self.running
        self.running = False
        
        # CRITICAL: Notify immediately on connection loss
        if was_running and self.status_callback is not None:
            self.status_callback("connection_lost", {
                "message": "WebSocket connection lost",
                "code": close_status_code,
                "msg": close_msg
            })
        
        if was_running and not self._stop_requested:
            # Connection lost - attempt auto-reconnect with threshold tracking
            logger.warning(f"WebSocket connection LOST (code={close_status_code}, msg={close_msg}) - auto-reconnect ENABLED")
            self.reconnect_attempts += 1
            
            if self.reconnect_attempts <= self.max_reconnect_attempts:
                # Exponential backoff: 1s, 2s, 4s, 8s, 16s, 30s (capped)
                delay = min(self.reconnect_delay * (2 ** (self.reconnect_attempts - 1)), self.max_reconnect_delay)
                logger.info(f"Attempting auto-reconnect #{self.reconnect_attempts} after {delay}s delay")
                
                if self.status_callback is not None:
                    self.status_callback("reconnecting", {
                        "attempt": self.reconnect_attempts,
                        "max_attempts": self.max_reconnect_attempts,
                        "delay": delay
                    })
                
                # Schedule reconnection with delay
                def delayed_reconnect():
                    time.sleep(delay)
                    if not self._stop_requested and not self.running:
                        self.start_stream()
                
                threading.Thread(target=delayed_reconnect, daemon=True).start()
            else:
                logger.error("Maximum reconnect attempts reached. Trading halted.")
                if self.status_callback is not None:
                    self.status_callback("connection_failed", {
                        "message": "Maximum reconnect attempts reached. Trading halted."
                    })
                if self.error_callback is not None:
                    self.error_callback("WebSocket feed lost/failure after max auto-reconnect attempts.")
        else:
            logger.info(f"WebSocket connection closed (code: {close_status_code})")

    def _run_verified_market_socket(self, sdk) -> None:
        """Open broker market data with one owner for TLS and reconnects."""
        socket = None
        terminal_failure = None
        try:
            if self._stop_requested or sdk is not self.ws:
                return
            socket = WebSocket(sslopt={
                "cert_reqs": ssl.CERT_REQUIRED,
                "check_hostname": True,
                "ca_certs": requests.certs.where(),
            })
            sdk.wsapp = socket  # The pinned SDK sends subscriptions through this socket.
            socket.connect(
                _MARKET_DATA_URL,
                header={"Authorization": self.auth_token, "x-api-key": self.api_key,
                        "x-client-code": self.client_code, "x-feed-token": self.feed_token},
                timeout=10,
                redirect_limit=0,
            )
            if socket.getstatus() != 101:
                raise WebSocketException("Angel One market-data upgrade rejected")
            if self._stop_requested or sdk is not self.ws:
                return
            self._on_open(socket)
            self._receive_verified_frames(sdk, socket)
        except ssl.SSLCertVerificationError:
            terminal_failure = _MARKET_TLS_FAILURE
        except WebSocketBadStatusException as error:
            if error.status_code == 429:
                terminal_failure = _MARKET_CONNECTION_LIMIT
            elif not self._stop_requested and sdk is self.ws:
                logger.warning("[LIVE MARKET DATA] upgrade rejected status=%s", error.status_code)
        except Exception as error:
            if not self._stop_requested and sdk is self.ws:
                logger.warning("[LIVE MARKET DATA] transport error=%s", type(error).__name__)
        finally:
            if socket is not None:
                try:
                    socket.shutdown()
                except OSError:
                    logger.warning("[LIVE MARKET DATA] socket cleanup failed")
            if sdk is self.ws and not self._stop_requested:
                if terminal_failure is not None:
                    self.running = False
                    self._stop_requested = True
                    logger.error("[LIVE MARKET DATA] %s", terminal_failure)
                    if self.error_callback is not None:
                        self.error_callback(terminal_failure)
                    elif self.status_callback is not None:
                        self.status_callback("connection_failed", {"message": terminal_failure})
                else:
                    self._on_close(socket)

    def _receive_verified_frames(self, sdk, socket) -> None:
        # Preserve the SDK's existing WebSocket heartbeat interval.
        next_ping = time.monotonic() + sdk.HEART_BEAT_INTERVAL
        while not self._stop_requested and sdk is self.ws:
            now = time.monotonic()
            if now >= next_ping:
                socket.ping()
                next_ping = now + sdk.HEART_BEAT_INTERVAL
            socket.settimeout(next_ping - now)
            try:
                opcode, payload = socket.recv_data(control_frame=True)
            except WebSocketTimeoutException:
                continue
            if opcode == ABNF.OPCODE_CLOSE:
                return
            if opcode == ABNF.OPCODE_BINARY and not self._stop_requested and sdk is self.ws:
                sdk._on_data(socket, payload, opcode, True)

    def start_stream(self):
        if self._stop_requested:
            logger.info("WebSocket start ignored after stream stop")
            return
        if self.running:
            logger.info("WebSocket stream already running.")
            return
        
        assert SmartWebSocketV2 is not None, "SmartWebSocketV2 is not available, cannot start stream."

        self.running = True
        self.ws = SmartWebSocketV2(
            auth_token=self.auth_token,
            api_key=self.api_key,
            client_code=self.client_code,
            feed_token=self.feed_token
        )
        assert self.ws is not None
        self.ws.on_open = self._on_open
        self.ws.on_data = self._on_data
        if self.feed_mode == _FEED_TYPE_MODES["SNAP_QUOTE"]:
            self.ws._on_data = self._on_snap_quote_frame
        self.ws.on_error = self._on_error
        self.ws.on_close = self._on_close
        if self._verify_market_tls:
            self.ws.input_request_dict = {}
            self.thread = threading.Thread(target=self._run_verified_market_socket, args=(self.ws,))
        else:
            self.thread = threading.Thread(target=self.ws.connect)
        self.thread.daemon = True
        self.thread.start()
        logger.info("WebSocket thread started.")

    def stop_stream(self):
        """Stop WebSocket stream - user must confirm via GUI dialog before calling."""
        self._stop_requested = True
        self.running = False
        
        if self.ws is not None:
            if getattr(self, "_verify_market_tls", False):
                transport = self.ws.wsapp
                if transport is not None:
                    try:
                        transport.abort()
                    except OSError:
                        pass  # The verified worker owns cleanup.
                return
            try:
                # SmartWebSocketV2 has its own retry loop in addition to this
                # wrapper's reconnect policy. Disable the library retry before
                # an intentional close so shutdown cannot reopen the socket.
                self.ws.MAX_RETRY_ATTEMPT = 0
                self.ws.close_connection()  # Correct method for SmartWebSocketV2
                logger.warning("⚠️ WebSocket stream stopped; auto-reconnect disabled")
            except Exception as e:
                logger.warning(f"Error during WebSocket close: {e}")

# Example usage for integration testing (not run in production as-is)
if __name__ == "__main__":
    import os
    import time
    # Load session info from external auth token file
    session_path = r"C:\Users\user\projects\angelalgo\auth_token.json"
    if not os.path.exists(session_path):
        print("External auth token file missing—run smartapi login first.")
        exit(1)
    with open(session_path, "r") as f:
        token_data = json.load(f)
        # Convert external format to internal format for test
        session = {
            "jwt_token": token_data["data"]["auth_token"],
            "client_code": token_data["data"]["client_id"],
            "feed_token": None  # Will need to be set properly in real usage
        }
    api_key = session["profile"]["api_key"]
    client_code = session["client_code"]
    feed_token = session["feed_token"]
    # Load three sample tokens from symbol cache
    from ..utils.cache_manager import load_symbol_cache
    symbols = load_symbol_cache()
    test_tokens = [v for (k, v) in list(symbols.items())[:3]]
    def print_tick(tick, symbol):
        print(f"[{tick['timestamp']}] {symbol}: â‚¹{tick['price']} Vol:{tick['volume']}")
    streamer = WebSocketTickStreamer(
        api_key, client_code, feed_token,
        test_tokens, feed_type="Quote", on_tick=print_tick
    )
    streamer.start_stream()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        streamer.stop_stream()
