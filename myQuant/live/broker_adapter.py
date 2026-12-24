"""
live/broker_adapter.py

Pure SmartAPI broker/tick data adapter for live trading and forward testing.

LIVE TRADING (Primary Function):
- Handles SmartAPI login/session management
- Streams live ticks via WebSocket or polling mode
- Buffers ticks for tick-by-tick processing (NO bar aggregation)
- Never sends real orders in paper trading mode

DATA SOURCES (User-Controlled):
- Live WebSocket/API data (primary)
- User-selected file simulation (optional, GUI-enabled only)
- NO synthetic/fallback data generation
- NO automatic data substitution

FAIL-FAST APPROACH:
- If SmartAPI unavailable and no file selected: STOP
- If file simulation fails: STOP  
- No hidden fallbacks that could mask real issues
"""

import time
import logging
import math
import pandas as pd
import threading
import os
import csv
from pathlib import Path

from datetime import datetime, timedelta
from typing import Dict, List, Mapping, Optional, Any, Callable


from types import MappingProxyType
from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.utils.cloud_artifacts import (
    artifact_output_directory,
    pending_path,
    unique_final_path,
)

_cloud_tick_log_dir = artifact_output_directory("tick_log")
TICK_LOG_DIR = _cloud_tick_log_dir or Path(
    os.environ.get("MYQUANT_TICK_LOG_DIR", str(RUNTIME_DATA_DIR / "LiveTickPrice"))
)

logger = logging.getLogger(__name__)

# Phase 1.5: Pre-convergence instrumentation
_pre_convergence_instrumentor = None

def set_pre_convergence_instrumentor(instrumentor):
    """Set the Phase 1.5 instrumentor for pre-convergence measurements."""
    global _pre_convergence_instrumentor
    _pre_convergence_instrumentor = instrumentor
    logger.info(f"🔬 [BROKER_ADAPTER] Instrumentor SET: {instrumentor is not None}, Type: {type(instrumentor).__name__ if instrumentor else 'None'}")

class BrokerAdapter:
    def __init__(
        self,
        config: MappingProxyType,
        runtime_start: datetime,
    ) -> None:
        """Initialize BrokerAdapter with frozen config from upstream
        
        Args:
            config: Frozen MappingProxyType config from LiveTrader
        """
        if config is None:
            raise ValueError("BrokerAdapter requires frozen config from upstream (LiveTrader)")
        
        if not isinstance(config, MappingProxyType):
            raise TypeError(f"BrokerAdapter requires frozen MappingProxyType, got {type(config)}")
        if not isinstance(runtime_start, datetime) or runtime_start.tzinfo is None:
            raise ValueError("BrokerAdapter requires aware runtime_start")
            
        self.params = config
        self.read_only_rehearsal = False
        
        # Use strict config access - fail immediately if sections missing
        from myQuant.utils.config_helper import ConfigAccessor
        self.config_accessor = ConfigAccessor(config)
        
        if config["data_source"]["kind"] != "BROKER_STREAM":
            raise ValueError(
                "BrokerAdapter is only a BROKER_STREAM market-data source"
            )
        self.market_data_params = config["broker_market_data"]
        self.data_source_params = config["data_source"]
        from myQuant.config.defaults import load_live_trading_credentials
        self.credentials = load_live_trading_credentials()
        self.instrument = config["instrument"]
        self.symbol = self.instrument["symbol"]
        
        # STRICT ACCESS - NO FALLBACKS IN TRADING SYSTEMS
        self.exchange = self.instrument["exchange"]  # Will raise KeyError if missing
        
        # Use SSOT for instrument parameters - STRICT ACCESS ONLY
        self.lot_size = int(str(self.config_accessor.get_current_instrument_param('lot_size')))
        self.tick_size = float(str(self.config_accessor.get_current_instrument_param('tick_size')))
            
        # STRICT ACCESS - NO FALLBACKS IN TRADING SYSTEMS  
        self.product_type = self.instrument["product_type"]  # Will raise KeyError if missing
        
        # instrument_token: Dynamic per option contract, set by user/token cache
        # Will be validated when actually needed for trading operations
        # Data streaming components
        self.df_tick = pd.DataFrame(columns=["timestamp", "price", "volume"])
        self.last_price: Optional[float] = None
        self.connection = None
        self.feed_active = False
        self.session_manager = None
        
        # WebSocket streaming components
        self.ws_streamer = None
        self.streaming_mode = False
        self.last_tick_time = None
        self._feed_wait_started_at: Optional[pd.Timestamp] = None
        self.connection_generation = 0
        self._connection_subscribed = False
        self.heartbeat_threshold = float(
            config["feed_health"]["max_price_staleness_sec_entry"]
        )
        self.stream_status = "disconnected"  # disconnected, connecting, streaming, polling, error
        
        # Transport callbacks only enqueue immutable engine events.
        self.on_tick_callback: Optional[
            Callable[[Dict[str, Any], str], None]
        ] = None
        self.connection_event_callback: Optional[
            Callable[[str, Dict[str, Any]], None]
        ] = None
        
        # Auto-recovery settings
        self.reconnect_attempts = 0
        self.max_reconnect_attempts = 3
        self.last_reconnect_time = None
        self.reconnect_cooldown = 60  # seconds between reconnect attempts
        
        # Rate limiting for polling mode
        self.last_poll_time = None
        self.min_poll_interval = 1.0  # minimum 1 second between polls
        
        # No-tick threshold tracking for feed freeze detection
        self.no_tick_threshold = float(
            config["feed_health"]["max_price_staleness_sec_monitor"]
        )
        self.stale_price_warning_threshold = float(
            config["feed_health"]["max_price_staleness_sec_entry"]
        )
        self.gui_notification_callback = None  # GUI notification callback
        
        # Warning state flags to prevent spam
        self.stale_warning_sent = False
        self.feed_frozen_warning_sent = False
        self.no_tick_count = 0
        self._broker_tick_count = 0
        self._initialize_tick_capture_state()
        
        # Initialize tick CSV log for this session (performance-optimized)
        self._init_tick_logging(config, runtime_start)
        
        # Dynamic imports for SmartAPI
        try:
            from SmartApi import SmartConnect
            self.SmartConnect = SmartConnect
        except ImportError:
            self.SmartConnect = None
            logger.warning("SmartAPI not installed; live data streaming not available.")
            
        # Import WebSocket streamer using relative import (folder-name independent)
        try:
            from .websocket_stream import WebSocketTickStreamer
            self.WebSocketTickStreamer = WebSocketTickStreamer
        except ImportError:
            self.WebSocketTickStreamer = None
            logger.warning("⚠️ WebSocket streaming not available - WebSocketTickStreamer could not be imported!")

    def _init_tick_logging(self, config, runtime_start: datetime):
        """Initialize session-specific CSV tick logging for LIVE data only (no redundancy with historical files)"""
        if not hasattr(self, "tick_capture_complete"):
            self._initialize_tick_capture_state()
        try:
            TICK_LOG_DIR.mkdir(parents=True, exist_ok=True)
            # Generate session-based filename with symbol and session end time
            # STRICT ACCESS: session section is REQUIRED for trading operations
            date = runtime_start.strftime("%Y%m%d")
            session_config = config['session']
            eh = session_config['end_hour']
            em = session_config['end_min']
            symbol_clean = self.symbol.replace('/', '_').replace('\\', '_')  # Clean symbol for filename
            fname = f"livePrice_{symbol_clean}_{date}_{eh:02d}{em:02d}.csv"
            
            # Open file with buffered I/O for performance
            tick_log_path = unique_final_path(TICK_LOG_DIR, fname)
            tick_pending_path = pending_path(tick_log_path)
            self.tick_capture_path = tick_log_path
            self.tick_capture_pending_path = tick_pending_path
            self.tick_file = tick_pending_path.open("w", newline="", encoding="utf-8", buffering=8192)
            self.tick_writer = csv.writer(self.tick_file)
            
            # Persist one canonical, replay-safe price unit. SmartAPI's
            # websocket LTP is paise; the CSV contract is rupees (INR).
            # Symbol is file-level metadata and is already present in the
            # filename, so it is not repeated on every row.
            self.tick_file.write("# panther_tick_format=2\n")
            self.tick_file.write(f"# symbol={self.symbol}\n")
            self.tick_file.write("# price_unit=INR\n")
            self.tick_file.write("# source_price_unit=PAISE\n")
            self.tick_writer.writerow(["timestamp", "price", "volume"])
            
            # Track logging state
            if config.get("run_profile") == "STREAM_PAPER":
                from myQuant.live.paper_exit_capture import MarketRecorder
                self.market_recorder = MarketRecorder(config["logging"]["async_queue_maxsize"], self._close_tick_logging)
                self.market_recorder.csv_status = self.get_tick_capture_status
            self.tick_logging_enabled = True
            logger.info(f"🌐 Live tick logging initialized: {tick_log_path}")
            
        except Exception as e:
            logger.error(f"❌ Failed to initialize tick logging: {e}")
            self.tick_logging_enabled = False
            self.tick_file = None
            self.tick_writer = None
            self._record_tick_capture_failure("initialization", e)

    def _initialize_tick_capture_state(self) -> None:
        """Set the durable capture-health state used by finalization."""
        self.tick_capture_path: Optional[Path] = None
        self.tick_capture_pending_path: Optional[Path] = None
        self.market_recorder = None
        self.tick_capture_complete = True
        self.tick_capture_attempted = 0
        self.tick_capture_written = 0
        self.tick_capture_failures = 0
        self.tick_capture_first_error: Optional[str] = None
        self.tick_capture_last_error: Optional[str] = None

    def _record_tick_capture_failure(self, stage: str, exc: Exception) -> None:
        """Mark capture incomplete and repeatedly surface the non-fatal failure."""
        message = f"{stage}: {type(exc).__name__}: {exc}"
        self.tick_capture_complete = False
        self.tick_capture_failures += 1
        self.tick_capture_first_error = self.tick_capture_first_error or message
        self.tick_capture_last_error = message
        failure_count = self.tick_capture_failures
        if failure_count <= 3 or failure_count in {10, 100} or failure_count % 1000 == 0:
            logger.error(
                "[TICK CAPTURE] INCOMPLETE | stage=%s | failures=%d | "
                "error=%s | streaming continues but finalization will fail",
                stage,
                failure_count,
                message,
            )

    def get_tick_capture_status(self) -> Dict[str, Any]:
        """Return a machine-readable capture outcome after stream shutdown."""
        writer = self.market_recorder
        dropped = writer.csv_dropped if writer else 0
        evidence = writer.evidence_dropped if writer else 0
        errors = writer.failed + int(writer.timed_out) if writer else 0
        return {
            "complete": bool(self.tick_capture_complete and not (dropped or errors or evidence)),
            "csv_complete": bool(self.tick_capture_complete and not dropped and not (writer and writer.timed_out)),
            "dropped_csv": dropped, "dropped_evidence_batches": evidence,
            "path": str(self.tick_capture_path) if self.tick_capture_path else None,
            "attempted": int(self.tick_capture_attempted) + dropped,
            "written": int(self.tick_capture_written),
            "failures": int(self.tick_capture_failures) + dropped + errors + evidence,
            "first_error": self.tick_capture_first_error,
            "last_error": self.tick_capture_last_error or (
                f"csv_dropped={dropped} evidence_dropped={evidence} errors={errors} timeout={writer.timed_out}"
                if dropped or errors or evidence else None),
        }

    @staticmethod
    def normalize_broker_price(raw_price: Any) -> float:
        """Convert SmartAPI's integer paise LTP into canonical rupees."""
        if raw_price is None or raw_price == "":
            raise ValueError("Broker tick is missing raw_price")
        try:
            parsed = float(raw_price)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Broker raw_price is not numeric: {raw_price!r}"
            ) from exc
        if not math.isfinite(parsed) or parsed <= 0:
            raise ValueError(
                f"Broker raw_price must be finite and positive: {raw_price!r}"
            )
        if not math.isclose(parsed, round(parsed), abs_tol=1e-9):
            raise ValueError(
                "Broker raw_price must be expressed as whole paise: "
                f"{raw_price!r}"
            )
        normalized = round(parsed / 100.0, 2)
        if not math.isclose(normalized * 100.0, parsed, abs_tol=1e-7):
            raise ValueError(
                "Broker raw_price failed paise-to-rupee round-trip validation: "
                f"raw={parsed!r}, normalized={normalized!r}"
            )
        return normalized

    def connect(self):
        """Authenticate and establish live SmartAPI session with WebSocket streaming."""
        if not self.SmartConnect:
            error_msg = (
                "🚨 CRITICAL ERROR: SmartAPI package is not installed!\n"
                "💡 SOLUTION: Install SmartAPI package: pip install smartapi-python\n"
                "❌ TRADING SYSTEM CANNOT OPERATE WITHOUT BROKER CONNECTION"
            )
            logger.error(error_msg)
            self.stream_status = "error"
            raise RuntimeError("SmartAPI package missing - cannot establish broker connection")
            
        # FAIL-FAST: Validate minimum credentials for authentication
        live = self.credentials
        
        # Check minimum required credentials (session manager mode)
        min_required = ["api_key", "client_code"]
        missing_min = []
        empty_min = []
        
        for key in min_required:
            if key not in live:
                missing_min.append(key)
            elif not live[key] or live[key].strip() == "":
                empty_min.append(key)
        
        if missing_min or empty_min:
            error_msg = (
                f"[CRITICAL ERROR] Missing essential trading credentials!\n"
                f"Missing credentials: {missing_min}\n" 
                f"Empty credentials: {empty_min}\n"
                f"MINIMUM REQUIRED: api_key, client_code\n"
                f"OPTIONAL: pin, totp_secret (for direct auth mode)\n"
                f"TRADING SYSTEM CANNOT OPERATE WITHOUT VALID CREDENTIALS"
            )
            logger.error(error_msg)
            self.stream_status = "error"
            raise ValueError(f"Invalid minimum credentials: missing {missing_min}, empty {empty_min}")
        
        # Determine authentication mode based on available credentials
        direct_auth_creds = ["pin", "totp_secret"]
        has_direct_auth = all(
            key in live and live[key] and live[key].strip() != "" 
            for key in direct_auth_creds
        )
        
        shared_session = os.environ.get(
            "MYQUANT_SHARED_SESSION_REQUIRED", ""
        ).strip().lower() in {"1", "true", "yes", "on"}

        if shared_session:
            logger.info("🔐 Using SHARED SESSION CONSUMER mode (login disabled)")
        elif has_direct_auth:
            logger.info("🔐 Using DIRECT AUTHENTICATION mode (all credentials provided)")
        else:
            logger.info("🔄 Using SESSION MANAGER mode (will attempt to reuse saved session)")
            logger.info("💡 TIP: Provide PIN/TOTP in config for direct authentication mode")
        
        # Attempt connection with retry logic
        self._connect_with_retry()

    def get_next_tick(self) -> Optional[Dict[str, Any]]:
        """Reject the retired polling path for broker streams."""
        raise RuntimeError(
            "Broker ticks are callback events only; polling is disabled"
        )

    def place_order(self, side: str, price: float, quantity: int, order_type: str = "MARKET") -> str:
        """Simulate all orders by default. Never sends real order in paper/forward test."""
        logger.info(f"Simulated order: {side} {quantity} @ {price} ({order_type})")
        return f"PAPER_{side}_{int(time.time())}"

    def get_last_price(self) -> Optional[float]:
        """Return the last display price, never a fabricated execution price."""
        return self.last_price

    def get_account_connection(self) -> Any:
        """Expose the authenticated session to profile-owned account services."""
        if self.connection is None:
            raise RuntimeError("Broker account session is not connected")
        return self.connection

    def fetch_account_state(self, now: datetime) -> Dict[str, Any]:
        """Fetch broker account facts for explicit engine reconciliation."""
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("Broker reconciliation requires aware engine time")
        connection = self.get_account_connection()
        # Read orders first. An order that fills during these reads may still
        # look open in the earlier response, which conservatively blocks entry.
        orders = self._extract_broker_rows(
            connection.orderBook(),
            "orders",
        )
        positions = self._extract_broker_rows(
            connection.position(),
            "positions",
        )
        try:
            trades = self._extract_broker_rows(connection.tradeBook(), "trades")
        except Exception:
            # An unavailable trade book must not erase confirmed exposure.
            trades = None
        return {
            "as_of": now,
            "account_id": self.credentials["client_code"],
            "positions": positions,
            "orders": orders,
            "trades": trades,
        }

    @staticmethod
    def _extract_broker_rows(
        response: Any,
        label: str,
    ) -> tuple[Mapping[str, Any], ...]:
        if not isinstance(response, Mapping):
            raise RuntimeError(f"Broker {label} response must be a mapping")
        if response.get("status") is not True or response.get("errorcode") not in (None, ""):
            raise RuntimeError(
                f"Broker {label} request failed: "
                f"{response.get('message')} ({response.get('errorcode')})"
            )
        data = response.get("data")
        # Angel One reports a successful empty book with an explicit null.
        # Missing data or an ambiguous/error envelope still remains unknown.
        if ("data" in response and data is None
                and response.get("message") == "SUCCESS"
                and response.get("errorcode") in (None, "")):
            return ()
        if not isinstance(data, list):
            raise RuntimeError(f"Broker {label} data must be an explicit list")
        rows = []
        for index, row in enumerate(data):
            if not isinstance(row, Mapping):
                raise RuntimeError(
                    f"Broker {label} row {index} must be a mapping"
                )
            rows.append(dict(row))
        return tuple(rows)

    def disconnect(self):
        """Graceful cleanup of WebSocket and SmartAPI session."""
        recorder = getattr(self, "market_recorder", None)
        if recorder is None:
            self._close_tick_logging()
        
        # Clean up WebSocket connection first
        if self.ws_streamer:
            try:
                self.ws_streamer.stop_stream()
                self.ws_streamer = None
            except Exception as e:
                logger.warning(f"Error stopping WebSocket stream: {e}")
            
        if recorder is not None:
            recorder.close()

        # Clean up SmartAPI session
        if self.connection:
            try:
                shared_session = os.environ.get(
                    "MYQUANT_SHARED_SESSION_REQUIRED", ""
                ).strip().lower() in {"1", "true", "yes", "on"}
                if shared_session or getattr(self, "read_only_rehearsal", False):
                    logger.info(
                        "SmartAPI session retained; closed only this "
                        "consumer's WebSocket"
                    )
                else:
                    self.connection.terminateSession(
                        self.credentials["client_code"]
                    )
                self.connection = None
            except Exception as e:
                logger.warning(f"Error during SmartAPI logout: {e}")
                
        self.stream_status = "disconnected"
        self.streaming_mode = False
        self.feed_active = False

    # Additional methods would be implemented here for full functionality...
    def _connect_with_retry(self):
        """Establish SmartAPI connection with retry logic for live data streaming"""
        from .login import SmartAPISessionManager
        
        live = self.credentials
        logger.info("🔌 Establishing SmartAPI connection for live data streaming...")
        
        # Validate minimum required credentials
        if not live.get('api_key') or not live.get('client_code'):
            raise ValueError("SmartAPI credentials missing: api_key and client_code required")
        
        try:
            shared_session = os.environ.get(
                "MYQUANT_SHARED_SESSION_REQUIRED", ""
            ).strip().lower() in {"1", "true", "yes", "on"}

            if self.read_only_rehearsal and not shared_session:
                session_manager = SmartAPISessionManager(
                    api_key=live["api_key"], client_code=live["client_code"],
                    pin=live.get("pin", ""), totp_secret=live.get("totp_secret", ""),
                )
                session_manager.get_smartconnect(
                    allow_login=bool(live.get("pin") and live.get("totp_secret")),
                    persist_login=False,
                )
                session_info = session_manager.session_info
            elif shared_session:
                logger.info("🔐 Loading required shared SmartAPI session...")
                session_manager = SmartAPISessionManager(
                    api_key=live['api_key'],
                    client_code=live['client_code'],
                    pin="",
                    totp_secret="",
                )
                session_manager.get_smartconnect(allow_login=False)
                session_info = session_manager.session_info
                logger.info(
                    "✅ Shared SmartAPI session loaded | session_id=%s",
                    session_info.get("session_id"),
                )
            # Try direct authentication if PIN and TOTP are provided
            elif live.get('pin') and live.get('totp_secret'):
                logger.info("🔐 Using direct SmartAPI authentication...")
                session_manager = SmartAPISessionManager(
                    api_key=live['api_key'],
                    client_code=live['client_code'], 
                    pin=live['pin'],
                    totp_secret=live['totp_secret']
                )
                session_info = session_manager.login()
                logger.info("✅ Direct SmartAPI authentication successful")
            else:
                # Try to load saved session
                logger.info("🔄 Attempting to load saved SmartAPI session...")
                session_manager = SmartAPISessionManager(
                    api_key=live['api_key'],
                    client_code=live['client_code'],
                    pin="", 
                    totp_secret=""
                )
                session_info = session_manager.load_session()
                if not session_info:
                    raise RuntimeError("No saved session found and PIN/TOTP not provided. Please provide credentials or run interactive login.")
                logger.info("✅ Saved SmartAPI session loaded successfully")
            
            # Store session for use by streaming components
            self.session_manager = session_manager
            self.connection = session_manager.session  # Use the SmartConnect object, not session_info dict
            self.session_info = session_info  # Store session info separately for WebSocket
            
            # FAIL-FIRST: WebSocket is MANDATORY - no polling fallback
            if not self.WebSocketTickStreamer:
                error_msg = (
                    "🚨 CRITICAL ERROR: WebSocket streaming is MANDATORY but WebSocketTickStreamer not available!\n"
                    "💡 SOLUTION: Check that myQuant/live/websocket_stream.py exists and imports correctly\n"
                    "❌ POLLING MODE IS NOT ALLOWED - MUST USE WEBSOCKET"
                )
                logger.error(error_msg)
                self.stream_status = "error"
                raise RuntimeError("WebSocket streaming required but not available - no polling fallback allowed")
            
            # FAIL-FIRST: Token is MANDATORY for WebSocket streaming
            if not self.instrument.get("token"):
                error_msg = (
                    f"🚨 CRITICAL ERROR: Instrument token is MANDATORY for WebSocket streaming!\n"
                    f"💡 SOLUTION: Add 'token' field to instrument config for {self.instrument.get('symbol', 'UNKNOWN')}\n"
                    f"   Example: \"token\": \"99926000\" for NIFTY 50 index\n"
                    f"❌ CANNOT PROCEED WITHOUT VALID INSTRUMENT TOKEN"
                )
                logger.error(error_msg)
                self.stream_status = "error"
                raise ValueError(f"Instrument token missing for {self.instrument.get('symbol')} - WebSocket requires valid token")
            
            # Initialize WebSocket streaming (MANDATORY path)
            self.stream_status = "connecting"
            self._initialize_websocket_streaming(self.session_info)
            
        except Exception as e:
            logger.error(f"❌ SmartAPI connection failed: {e}")
            self.stream_status = "error"
            raise RuntimeError(f"Failed to establish SmartAPI connection: {e}")
    
    def _initialize_websocket_streaming(
        self,
        session_info: Mapping[str, Any],
        on_tick_callback: Optional[
            Callable[[Dict[str, Any], str], None]
        ] = None,
    ) -> None:
        """Initialize WebSocket transport and its engine-queue callback."""
        try:
            # Store the queue handoff callback without replacing an existing one.
            if on_tick_callback is not None:
                self.on_tick_callback = on_tick_callback
            
            live = self.credentials
            
            # Build symbol tokens with STRICT ACCESS (no fallbacks)
            symbol_tokens = [{
                "symbol": self.instrument["symbol"],  # STRICT: must exist
                "token": self.instrument["token"],
                "exchange": self.exchange
            }]
            
            logger.info(f"📡 Initializing WebSocket for {symbol_tokens[0]['symbol']} (Token: {symbol_tokens[0]['token']})")
            if on_tick_callback:
                logger.info("WebSocket-to-engine event handoff enabled")
            
            self.ws_streamer = self.WebSocketTickStreamer(
                api_key=live['api_key'],
                client_code=live['client_code'],
                feed_token=session_info['feed_token'],
                auth_token=session_info['jwt_token'],  # Add missing auth_token
                symbol_tokens=symbol_tokens,
                feed_type=self.data_source_params["feed_type"],
                on_tick=self._handle_websocket_tick,
                run_profile=self.params["run_profile"],
            )
            
            # Set error callback for fatal error propagation
            self.ws_streamer.error_callback = self.on_ws_fatal_error
            # Set status callback for GUI notifications
            self.ws_streamer.status_callback = self._on_websocket_status
            
            # Start WebSocket in background thread
            self.streaming_mode = True
            logger.info("[BROKER] Starting market-data WebSocket; awaiting subscription")
            self.ws_streamer.start_stream()
            
        except Exception as e:
            logger.error(f"WebSocket initialization failed: {e}")
            self.streaming_mode = False
            raise RuntimeError(
                "WebSocket initialization failed; polling fallback is forbidden"
            ) from e
    
    def _handle_websocket_tick(
        self,
        tick: Dict[str, Any],
        symbol: str,
    ) -> None:
        """Annotate a transport tick and hand it to the engine queue."""
        csv_row = None
        try:
            if not self._connection_subscribed:
                self._connection_subscribed = True
                if self.connection_generation == 0:
                    self.connection_generation = 1
                self._emit_connection_event(
                    "SUBSCRIBED",
                    {"message": "First post-connect tick received"},
                )
            tick["connection_generation"] = int(
                self.connection_generation
            )
            # Reset no-tick count on valid tick
            self.no_tick_count = 0
            self.stale_warning_sent = False
            self.feed_frozen_warning_sent = False
            
            # Phase 1.5: Start broker measurement
            global _pre_convergence_instrumentor
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.start_broker_tick()
            
            # Phase 1.5: Measure counter initialization and logging
            if _pre_convergence_instrumentor:
                with _pre_convergence_instrumentor.measure_broker('tick_counting'):
                    # Track tick reception - initialize counter at broker level
                    self._broker_tick_count += 1
                    
                    # PERFORMANCE: Reduced logging frequency - every 1000 ticks instead of 100
                    # Logging is EXPENSIVE (24ms per call!) - minimize in hot path
                    should_log = self._broker_tick_count == 1 or self._broker_tick_count % 1000 == 0
            else:
                # Track tick reception - initialize counter at broker level
                self._broker_tick_count += 1
                
                # PERFORMANCE: Reduced logging frequency - every 1000 ticks instead of 100
                should_log = self._broker_tick_count == 1 or self._broker_tick_count % 1000 == 0
            
            # Log outside of measurement to avoid polluting metrics
            if should_log:
                try:
                    display_price = (
                        f"₹{self.normalize_broker_price(tick.get('raw_price')):.2f}"
                    )
                except Exception:
                    display_price = "INVALID"
                logger.info(
                    f"🌐 [BROKER] WebSocket tick #{self._broker_tick_count} received, "
                    f"price: {display_price}"
                )
            
            recorder = getattr(self, "market_recorder", None)
            if recorder is None:
                self._log_tick_to_csv(tick, symbol)
            else:
                # Copy three scalars only. Keep the raw CSV even if the
                # engine stops before consuming the last callback.
                csv_row = {key: tick.get(key) for key in ("exchange_timestamp", "raw_price", "raw_volume")}

            # Phase 1.5: Measure callback check and invocation
            if _pre_convergence_instrumentor:
                with _pre_convergence_instrumentor.measure_broker('callback_check'): # type: ignore
                    has_callback = self.on_tick_callback is not None
                    should_log = self._broker_tick_count == 1 or self._broker_tick_count % 100 == 0
            else:
                has_callback = self.on_tick_callback is not None
                should_log = self._broker_tick_count == 1 or self._broker_tick_count % 100 == 0
            
            # The WebSocket thread may only hand the tick to the engine queue.
            if has_callback:
                # PERFORMANCE: Log outside instrumentation + reduced frequency
                # Logging is EXPENSIVE (24ms per call!) - moved outside measurement
                if should_log:
                    logger.info(f"🔗 [BROKER] Calling on_tick_callback for tick #{self._broker_tick_count}")
                
                # Phase 1.5: Measure callback invocation and end broker measurement
                if _pre_convergence_instrumentor:
                    with _pre_convergence_instrumentor.measure_broker('callback_invoke'): # type: ignore
                        _pre_convergence_instrumentor.end_broker_tick() # type: ignore
                        try:
                            if self.on_tick_callback:
                                self.on_tick_callback(tick, symbol)
                        except Exception as e:
                            logger.error(f"🔥 [BROKER] Error in tick callback: {type(e).__name__}: {e}", exc_info=True)
                else:
                    try:
                        if self.on_tick_callback:
                            self.on_tick_callback(tick, symbol)
                    except Exception as e:
                        logger.error(f"🔥 [BROKER] Error in tick callback: {type(e).__name__}: {e}", exc_info=True)
            else:
                # End broker measurement even if no callback
                if _pre_convergence_instrumentor:
                    _pre_convergence_instrumentor.end_broker_tick() # type: ignore
                
                # PERFORMANCE: Log outside instrumentation + reduced frequency (every 1000 ticks)
                if should_log:
                    logger.warning(f"⚠️ [BROKER] on_tick_callback is None! Callback not registered! (tick #{self._broker_tick_count})")
                
        except Exception as e:
            logger.error(f"Error processing WebSocket tick: {e}")
            # Log WebSocket connection status on error
            logger.error(f"WebSocket streaming_mode: {self.streaming_mode}, stream_status: {self.stream_status}")
            
            # End broker measurement on error too
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.end_broker_tick() # type: ignore

        finally:
            # The trading queue gets the tick before even waking the CSV writer.
            if csv_row is not None:
                recorder.submit(self._log_tick_to_csv, csv_row, symbol, csv=True)

    def _log_tick_to_csv(self, tick, symbol):
        """Attempt capture without ever interrupting broker tick delivery."""
        if not hasattr(self, "tick_capture_complete"):
            self._initialize_tick_capture_state()
        self.tick_capture_attempted += 1
        if not self.tick_logging_enabled or self.tick_writer is None:
            self._record_tick_capture_failure(
                "write",
                RuntimeError("tick CSV writer is unavailable"),
            )
            return
        try:
            timestamp = tick.get('exchange_timestamp')
            if timestamp is None:
                raise ValueError("Raw broker tick is missing exchange_timestamp")
            price = self.normalize_broker_price(tick.get('raw_price'))
            volume = tick.get('raw_volume')

            # Write canonical rupee price (buffered, non-blocking).
            self.tick_writer.writerow([timestamp, price, volume])
            self.tick_capture_written += 1
        except Exception as e:
            self._record_tick_capture_failure("write", e)

    def _close_tick_logging(self):
        """Close tick logging file and save session data"""
        if hasattr(self, 'tick_file') and self.tick_file:
            try:
                self.tick_file.flush()  # EXPLICIT FLUSH to ensure buffer is written
                self.tick_file.close()
                self.tick_file = None
                self.tick_writer = None
                self.tick_logging_enabled = False
                if self.tick_capture_pending_path is None or self.tick_capture_path is None:
                    raise RuntimeError("Tick capture publication paths are unavailable")
                writer = getattr(self, "market_recorder", None)
                if writer and (writer.csv_dropped or writer.timed_out or not self.tick_capture_complete):
                    return  # Keep incomplete CSVs as .part, out of replay discovery.
                os.replace(
                    self.tick_capture_pending_path,
                    self.tick_capture_path,
                )
                self.tick_capture_pending_path = None
                logger.info(
                    "📊 Tick log finalized for artifact transfer: %s",
                    self.tick_capture_path,
                )
            except Exception as e:
                self._record_tick_capture_failure("close", e)
    
    def stop_session(self, reason: str):
        """Stop trading session with reason and clean shutdown
        
        Args:
            reason: Reason for stopping (e.g., "Feed loss/no ticks received")
        """
        logger.info(f"Session stopped: {reason}")
        # Add GUI log notification here as well, e.g. call into GUI logging
        self.disconnect()
        # Add any other clean-up needed
    
    def on_ws_fatal_error(self, message: str):
        """Handle fatal WebSocket errors propagated from streamer
        
        Args:
            message: Error message from WebSocket streamer
        """
        logger.error(f"WebSocket fatal error propagated: {message}")
        
        # CRITICAL: Set feed_active immediately
        self.feed_active = False
        self._connection_subscribed = False
        self.connection_generation += 1
        self.stream_status = "error"
        self._emit_connection_event(
            "FAILED",
            {"message": message},
        )

        # Notify GUI if a callback has been set
        if self.gui_notification_callback is not None:
            try:
                self.gui_notification_callback("connection_failed", {
                    "message": f"Trading halted: {message}",
                    "action": "halted"
                })
            except Exception as e:
                logger.warning(f"GUI notification callback failed on fatal error: {e}")
        
        # STREAM_PAPER finalizes data capture and recovery on the engine thread.
        if self.params['run_profile'] != 'STREAM_PAPER':
            self.stop_session(message)
    
    def _emit_connection_event(
        self,
        status: str,
        details: Dict[str, Any],
    ) -> None:
        if self.connection_event_callback is None:
            return
        self.connection_event_callback(
            status,
            {
                **details,
                "connection_generation": int(
                    self.connection_generation
                ),
            },
        )

    def _on_websocket_status(
        self,
        status: str,
        details: Dict[str, Any],
    ) -> None:
        """Handle WebSocket status updates for GUI notifications
        
        Args:
            status: Status type ('connection_lost', 'reconnecting', 'connection_restored', 'connection_failed')
            details: Dictionary with status details
        """
        if status == "invalid_snap_quote_frame":
            self._emit_connection_event("LIVE_BID_INVALID_FRAME", details)
            return
        if status == "connection_lost":
            self.connection_generation += 1
            self.feed_active = False # CRITICAL: Mark feed inactive immediately
            self._connection_subscribed = False
            self.last_tick_time = None
            self._feed_wait_started_at = None
            self.stale_warning_sent = False
            self.feed_frozen_warning_sent = False
            logger.warning(
                "[BROKER] WebSocket connection lost; tick watchdog reset"
            )
            self._emit_connection_event("DISCONNECTED", details)
            if self.gui_notification_callback is not None:
                try:
                    self.gui_notification_callback("connection_lost", {
                        "message": "WebSocket connection lost",
                        "action": "reconnecting",
                        **details
                    })
                except Exception as e:
                    logger.warning(f"GUI notification callback failed on connection lost: {e}")
        
        elif status == "reconnecting":
            self._connection_subscribed = False
            self._emit_connection_event("RECONNECTING", details)
            if self.gui_notification_callback is not None:
                try:
                    self.gui_notification_callback("reconnecting", {
                        "message": f"Reconnecting... (Attempt {details.get('attempt', 0)}/{details.get('max_attempts', 3)})",
                        "action": "reconnecting",
                        **details
                    })
                except Exception as e:
                    logger.warning(f"GUI notification callback failed on reconnecting: {e}")
        
        elif status == "connection_restored":
            self.stream_status = "connected"
            self.feed_active = True # Mark feed active again
            self._connection_subscribed = True
            self.last_tick_time = None
            self._feed_wait_started_at = None
            self.stale_warning_sent = False
            self.feed_frozen_warning_sent = False
            if self.connection_generation == 0:
                self.connection_generation = 1
            logger.info(
                "[BROKER] WebSocket subscription acknowledged; awaiting first market tick"
            )
            self._emit_connection_event("SUBSCRIBED", details)
            self.no_tick_count = 0 # Reset no-tick counter
            if self.gui_notification_callback is not None:
                try:
                    self.gui_notification_callback("connection_restored", {
                        "message": "WebSocket connection restored",
                        "action": "restored"
                    })
                except Exception as e:
                    logger.warning(f"GUI notification callback failed on connection restored: {e}")
        
        elif status == "connection_failed":
            self.feed_active = False
            self._connection_subscribed = False
            self._emit_connection_event("FAILED", details)
            if self.gui_notification_callback is not None:
                self.gui_notification_callback("connection_failed", {"message": details.get("message", "Connection failed"), "action": "halted"})
    
    def record_engine_tick(self, observed_at: datetime) -> None:
        if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
            raise ValueError("record_engine_tick requires aware observed_at")
        self.last_tick_time = pd.Timestamp(observed_at)
        self._feed_wait_started_at = None
        self.stale_warning_sent = False
        self.feed_frozen_warning_sent = False

    def heartbeat(self, now: datetime):
        """Check heartbeat and detect feed freeze (no ticks for threshold duration)"""
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("heartbeat requires one aware engine time")
        now_timestamp = pd.Timestamp(now)
        if self.feed_active:
            # A heartbeat is not a market observation. Keep the first-tick wait
            # separate so last_tick_time remains a truthful tick timestamp.
            if self.last_tick_time is None:
                if self._feed_wait_started_at is None:
                    self._feed_wait_started_at = now_timestamp
                    logger.info(
                        "[BROKER HEARTBEAT] WebSocket subscribed; waiting for first market tick"
                    )
                time_since_tick = (
                    now_timestamp - self._feed_wait_started_at
                ).total_seconds()
            else:
                if self.last_tick_time.tzinfo is None:
                    raise ValueError("last_tick_time must be timezone-aware")
                time_since_tick = (
                    now_timestamp - self.last_tick_time
                ).total_seconds()
            
            # Warn about stale price after threshold (30 seconds)
            if time_since_tick >= self.stale_price_warning_threshold:
                if not self.stale_warning_sent:
                    logger.warning(f"⚠️ No ticks received for {int(time_since_tick)} seconds - price may be stale")
                    if self.gui_notification_callback is not None:
                        self.gui_notification_callback("stale_price_warning", {
                            "message": f"Warning: No new ticks for {int(time_since_tick)} seconds",
                            "action": "warning"
                        })
                    self.stale_warning_sent = True
            
            # Halt trading after threshold (60 seconds)
            if time_since_tick >= self.no_tick_threshold:
                if not self.feed_frozen_warning_sent:
                    logger.error(f"No new ticks received for {int(time_since_tick)} seconds. Trading halted due to feed loss.")
                    self.feed_active = False
                    self._connection_subscribed = False
                    self.connection_generation += 1
                    self._emit_connection_event(
                        "FROZEN",
                        {
                            "message": (
                                "No trusted tick received for "
                                f"{time_since_tick:.1f} seconds"
                            )
                        },
                    )
                    
                    if self.gui_notification_callback is not None:
                        self.gui_notification_callback("feed_frozen", {
                            "message": f"Trading halted: No ticks received for {int(time_since_tick)} seconds",
                            "action": "halted"
                        })
                    self.feed_frozen_warning_sent = True

    # ═══════════════════════════════════════════════════════════════════════════════
    # FEED HEALTH SUPERVISION METHODS (for UnifiedForwardTestRunner)
    # ═══════════════════════════════════════════════════════════════════════════════

    def get_stream_status(self) -> str:
        """Get current stream status.
        
        Returns:
            Stream status: 'disconnected', 'connecting', 'streaming', 
                          'polling', 'error', 'file_simulation'
        """
        return self.stream_status

    def get_last_tick_time(self) -> Optional[pd.Timestamp]:
        """Get timestamp of last received tick.
        
        Returns:
            Timestamp of last tick or None if no ticks received yet
        """
        return self.last_tick_time

    def get_seconds_since_last_tick(self, now: datetime) -> Optional[float]:
        """Calculate seconds elapsed since last tick was received.
        
        Returns:
            Seconds since last tick, or None if no ticks received yet
        """
        if self.last_tick_time is None:
            return None
        
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("get_seconds_since_last_tick requires aware now")
        now_timestamp = pd.Timestamp(now)
        if self.last_tick_time.tzinfo is None:
            raise ValueError("last_tick_time must be timezone-aware")
        time_since_tick = (now_timestamp - self.last_tick_time).total_seconds()
        
        return time_since_tick

    def get_no_tick_threshold(self) -> int:
        """Get the no-tick threshold in seconds (feed freeze detection threshold).
        
        Returns:
            Threshold in seconds after which feed is considered frozen
        """
        return self.no_tick_threshold

    def is_feed_active(self) -> bool:
        """Check if feed is currently active.
        
        Returns:
            True if feed is active and expected to provide ticks, False otherwise
        """
        return self.feed_active

    def get_feed_health_status(self, now: datetime) -> Dict[str, Any]:
        """Get comprehensive feed health status for monitoring.
        
        Returns:
            Dictionary with feed health metrics:
            - stream_status: Current connection status
            - feed_active: Whether feed is active
            - last_tick_time: Timestamp of last tick
            - seconds_since_last_tick: Time elapsed since last tick
            - no_tick_threshold: Threshold for feed freeze detection
            - is_frozen: Whether feed has exceeded no-tick threshold
        """
        seconds_since = self.get_seconds_since_last_tick(now)
        threshold = self.no_tick_threshold
        
        return {
            'stream_status': self.stream_status,
            'feed_active': self.feed_active,
            'last_tick_time': self.last_tick_time,
            'seconds_since_last_tick': seconds_since,
            'no_tick_threshold': threshold,
            'is_frozen': seconds_since is not None and seconds_since >= threshold
        }
