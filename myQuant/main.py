import threading
import logging
import asyncio
import queue
from typing import Dict, Any, Optional
from types import MappingProxyType

# --- FIX 1: Ensure these libraries are installed via pip ---
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException

from myQuant.live.server_runner import UnifiedForwardTestRunner
from myQuant.utils.config_helper import validate_and_freeze_config

# Setup Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("PantherCloud")

app = FastAPI(title="Panther Trading Engine")

# --- 1. LOGGING INFRASTRUCTURE (WebSocket Stream) ---
log_queue = queue.Queue()


class WebSocketLogHandler(logging.Handler):
    """Custom handler to intercept logs and push them to the queue."""

    def emit(self, record):
        try:
            msg = self.format(record)
            log_queue.put(msg)
        except Exception:
            self.handleError(record)


ws_log_handler = WebSocketLogHandler()
ws_log_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
logging.getLogger().addHandler(ws_log_handler)


# --- 2. WEBSOCKET MANAGER ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except Exception:
                pass


manager = ConnectionManager()


# --- 3. BACKGROUND BROADCASTER ---
async def log_broadcast_loop():
    while True:
        try:
            log_entry = await asyncio.to_thread(log_queue.get)
            await manager.broadcast(log_entry)
        except Exception as e:
            print(f"Broadcast Error: {e}")


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(log_broadcast_loop())


# --- GLOBAL STATE ---
class TradingState:
    def __init__(self):
        self.strategy_instance = None
        self.is_running = False
        self.thread: Optional[threading.Thread] = None
        self.current_params = {}


state = TradingState()


# --- CORE TRADING LOOP WRAPPER ---
def run_strategy_loop(config: MappingProxyType[str, Any]):
    try:
        # NOTE: Config is already validated and frozen before this point.
        # STRICT ACCESS: symbol must exist in validated config
        logger.info(f"Initializing Strategy for {config['instrument']['symbol']}")

        runner = UnifiedForwardTestRunner(config)
        state.strategy_instance = runner.trader.strategy

        state.is_running = True
        runner.run()

    except Exception as e:
        logger.error(f"Execution Error: {e}")
    finally:
        state.is_running = False
        logger.info("Strategy Loop Terminated")


# --- API ENDPOINTS ---

@app.get("/status")
async def get_status():
    if not state.strategy_instance:
        return {"status": "inactive", "message": "Bot not initialized"}

    # Access PositionManager through the active strategy instance
    pos_summary = state.strategy_instance.position_manager.get_summary() if hasattr(state.strategy_instance,
                                                                                    'position_manager') else {}

    return {
        "status": "running" if state.is_running else "stopped",
        "active_trade": pos_summary.get('has_position', False),
        "pnl": pos_summary.get('unrealized_pnl', 0.0),
        "params": state.current_params
    }


@app.post("/start")
async def start_bot(config: Dict[str, Any]):
    """Triggers the trading engine in the background."""
    if state.is_running:
        raise HTTPException(status_code=400, detail="Bot is already running")

    config_dict = dict(config)
    frozen_config = validate_and_freeze_config(config_dict)
    if not isinstance(frozen_config, MappingProxyType):
        raise TypeError(
            f"freeze_config must return MappingProxyType, got {type(frozen_config)}"
        )

    # Keep a copy of the (mutable) params for status/telemetry display only.
    state.current_params = config_dict

    # Start thread with IMMUTABLE config
    state.thread = threading.Thread(target=run_strategy_loop, args=(frozen_config,))
    state.thread.daemon = True
    state.thread.start()

    symbol = frozen_config["instrument"]["symbol"]
    logger.info(f"API: Start command received for {symbol}")
    return {"message": "Panther Engine started successfully", "symbol": symbol}


@app.post("/stop")
async def stop_bot():
    if not state.is_running:
        return {"message": "Bot is already idle"}

    logger.warning("API: Stop signal received.")

    if state.strategy_instance:
        state.strategy_instance.stop_requested = True

    state.is_running = False
    return {"message": "Stop signal sent to Panther Engine"}


@app.websocket("/logs")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            # FIX 4: Correct grammar for variable name if desired, but 'data' is fine
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)
