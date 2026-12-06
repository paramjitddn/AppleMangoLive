import threading
import logging
import asyncio
import queue
from copy import deepcopy
from datetime import datetime, timezone
from typing import Dict, Any, Optional
from types import MappingProxyType

# --- FIX 1: Ensure these libraries are installed via pip ---
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse

from myQuant.live.server_runner import UnifiedForwardTestRunner
from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.utils.config_helper import validate_and_freeze_config
from myQuant.utils.cloud_artifacts import (
    acknowledge_cloud_run_artifact,
    application_log_capture,
    begin_cloud_run_state,
    finalize_cloud_run_state,
    find_ready_artifact,
    load_latest_cloud_run_state,
    public_artifact_manifest,
    public_cloud_run_state,
    update_cloud_run_status,
    validate_ready_artifact_acknowledgement,
    validate_external_artifact_spool,
)
from myQuant.utils.logger import MarketTimeFormatter, format_lifecycle_banner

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
application_log_capture.start()


def enable_market_time_log_presentation() -> None:
    """Use the already-bound market timezone for cloud log presentation."""
    ws_log_handler.setFormatter(
        MarketTimeFormatter('%(asctime)s - %(levelname)s - %(message)s')
    )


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
            logger.exception("Broadcast Error: %s", e)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(log_broadcast_loop())


# --- GLOBAL STATE ---
class TradingState:
    def __init__(self):
        self.strategy_instance = None
        self.is_running = False
        self.thread: Optional[threading.Thread] = None
        self.runner: Optional[UnifiedForwardTestRunner] = None
        self.current_params = {}
        self.lifecycle_status = "inactive"
        self.stop_requested = False
        self.cloud_run = load_latest_cloud_run_state()
        self.lock = threading.Lock()


state = TradingState()


@app.get("/health")
async def get_health():
    """Report API process health independently of trading lifecycle state."""
    with state.lock:
        lifecycle_status = state.lifecycle_status
        engine_running = state.is_running
    return {
        "status": "ok",
        "service": "panther-cloud",
        "lifecycle_status": lifecycle_status,
        "engine_running": engine_running,
    }


def normalize_cloud_runtime_paths(config: Dict[str, Any]) -> Dict[str, Any]:
    """Replace client-machine storage paths with cloud-owned data paths."""
    normalized = deepcopy(config)
    normalized["regime_detection"]["storage_path"] = str(
        RUNTIME_DATA_DIR
        / "VRmarketRegime"
        / "CallVRdata"
        / "regime_storage.json"
    )
    return normalized


def summarize_strategy_position(strategy: Any) -> tuple[bool, float]:
    """Return a JSON-safe active-position flag and unrealized PnL."""
    position_manager = getattr(strategy, "position_manager", None)
    get_open_positions = getattr(position_manager, "get_open_positions", None)
    if not callable(get_open_positions):
        return False, 0.0

    open_positions = get_open_positions()
    unrealized_pnl = sum(
        float(position.get("unrealized_pnl", 0.0) or 0.0)
        for position in open_positions
    )
    return bool(open_positions), unrealized_pnl


# --- CORE TRADING LOOP WRAPPER ---
def run_strategy_loop(config: MappingProxyType[str, Any]):
    try:
        # NOTE: Config is already validated and frozen before this point.
        # STRICT ACCESS: symbol must exist in validated config
        logger.info(f"Initializing Strategy for {config['instrument']['symbol']}")

        runner = UnifiedForwardTestRunner(config)
        with state.lock:
            state.runner = runner
            state.strategy_instance = runner.trader.strategy
            stop_before_start = state.stop_requested
            state.lifecycle_status = (
                "stopping" if stop_before_start else "running"
            )
            cloud_run = state.cloud_run
        if cloud_run is not None:
            try:
                updated_run = update_cloud_run_status(
                    cloud_run,
                    "stopping" if stop_before_start else "running",
                )
                with state.lock:
                    if state.cloud_run is cloud_run:
                        state.cloud_run = updated_run
            except Exception:
                logger.exception("Unable to persist cloud run status")
        if stop_before_start:
            logger.warning(
                "Stop was requested while the strategy was starting; "
                "the engine will not enter its market loop"
            )
            return
        runner.run()

    except Exception as e:
        with state.lock:
            state.lifecycle_status = "failed"
        logger.exception("Execution Error: %s", e)
    finally:
        # Publish the application log before exposing the stopped state. This
        # prevents the GUI from polling a terminal session before the final
        # log file is visible in the artifact manifest.
        logger.warning(
            format_lifecycle_banner(
                "Cloud Paper Finalization Complete",
                "Trading has stopped.",
                "Publishing the final application log before enabling report download.",
            )
        )
        logger.info("Strategy Loop Terminated after lifecycle finalization")
        application_log_capture.finalize()
        with state.lock:
            terminal_status = (
                "failed" if state.lifecycle_status == "failed" else "stopped"
            )
            cloud_run = state.cloud_run
            runner = state.runner
            finalization_errors = (
                list(runner.trader.finalization_errors)
                if runner is not None
                else []
            )
        manifest = public_artifact_manifest()
        finalized_run = cloud_run
        if cloud_run is not None:
            try:
                finalized_run = finalize_cloud_run_state(
                    cloud_run,
                    status=terminal_status,
                    artifact_manifest=manifest,
                    finalization_errors=finalization_errors,
                )
            except Exception:
                terminal_status = "failed"
                logger.exception(
                    "Cloud run completion state could not be persisted"
                )
        with state.lock:
            state.cloud_run = finalized_run
            state.is_running = False
            state.lifecycle_status = terminal_status
        logger.warning(
            format_lifecycle_banner(
                f"Cloud Paper Status: {terminal_status} - Reports Ready",
                f"Artifacts awaiting verified download: {len(manifest)}",
                "The laptop GUI may now download all available finalized artifacts.",
            )
        )


# --- API ENDPOINTS ---

@app.get("/status")
async def get_status():
    manifest = public_artifact_manifest()
    with state.lock:
        cloud_run = deepcopy(state.cloud_run)
    run_status = public_cloud_run_state(cloud_run, manifest)
    if not state.strategy_instance:
        return {
            "status": state.lifecycle_status,
            "message": "Bot is not yet initialized",
            "artifacts": manifest,
            "cloud_run": run_status,
        }

    runner = state.runner
    trader = runner.trader if runner is not None else None
    broker_status = None
    if trader is not None and trader.config["run_profile"] == "STREAM_LIVE":
        broker_status = trader.broker_account_status(datetime.now(timezone.utc)).summary()
    if broker_status is not None and not broker_status["verified"]:
        active_trade, unrealized_pnl = None, None
    else:
        active_trade, unrealized_pnl = summarize_strategy_position(state.strategy_instance)
        if broker_status is not None:
            active_trade = bool(broker_status["positions"])
    workbook = runner.trader.last_export_path if runner is not None else None
    return {
        "status": state.lifecycle_status,
        "active_trade": active_trade,
        "pnl": unrealized_pnl,
        **({"broker_account": broker_status} if broker_status is not None else {}),
        "daily_risk": deepcopy(runner.trader.position_manager.daily_risk_status) if runner is not None else {},
        "recovery_required": bool(runner.trader._recovery_needs_operator) if runner is not None else False,
        "params": state.current_params,
        "workbook": str(workbook) if workbook else None,
        "artifacts": manifest,
        "cloud_run": run_status,
        "finalization_errors": (
            [str(error) for error in runner.trader.finalization_errors]
            if runner is not None
            else []
        ),
    }


@app.post("/risk/allowance", status_code=202)
async def authorize_daily_allowance(confirmation: Dict[str, Any]):
    from myQuant.core.daily_risk import DailyRisk
    try:
        amount = DailyRisk.positive(confirmation["amount"], "additional allowance")
        request_id = confirmation["request_id"]
        day = confirmation["trading_date"]
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128 or not isinstance(day, str):
            raise ValueError("request_id and trading_date are required")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with state.lock:
        runner = state.runner
        if not state.is_running or runner is None:
            raise HTTPException(status_code=409, detail="No active engine")
        status = runner.trader.position_manager.daily_risk_status
        if not status.get("warning") or status.get("trading_date") != day:
            raise HTTPException(status_code=409, detail="Review the current daily risk warning first")
        runner.trader.request_daily_allowance(amount, request_id, day)
    return {"status": "queued", "request_id": request_id}


@app.post("/recovery/ack", status_code=202)
async def acknowledge_recovery():
    with state.lock:
        runner = state.runner
        if not state.is_running or runner is None:
            raise HTTPException(status_code=409, detail="No active engine")
        if runner.trader.position_manager.risk_recovery_blocked:
            raise HTTPException(status_code=409, detail="Checkpoint ownership remains unresolved")
        runner.trader.request_recovery_acknowledgement()
    return {"status": "queued"}


@app.post("/start")
async def start_bot(config: Dict[str, Any]):
    """Triggers the trading engine in the background."""
    with state.lock:
        if state.is_running:
            raise HTTPException(status_code=400, detail="Bot is already running")

    config_dict = normalize_cloud_runtime_paths(dict(config))
    try:
        frozen_config = validate_and_freeze_config(config_dict)
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    validate_external_artifact_spool()
    application_log_capture.start()
    enable_market_time_log_presentation()
    if not isinstance(frozen_config, MappingProxyType):
        raise TypeError(
            f"freeze_config must return MappingProxyType, got {type(frozen_config)}"
        )

    cloud_run = begin_cloud_run_state(
        symbol=str(frozen_config["instrument"]["symbol"]),
        run_profile=str(frozen_config["run_profile"]),
        baseline_manifest=public_artifact_manifest(),
    )

    # Reserve the single engine slot before starting the background thread.
    with state.lock:
        if state.is_running:
            raise HTTPException(status_code=400, detail="Bot is already running")
        state.current_params = config_dict
        state.runner = None
        state.strategy_instance = None
        state.stop_requested = False
        state.lifecycle_status = "starting"
        state.is_running = True
        state.cloud_run = cloud_run
        state.thread = threading.Thread(
            target=run_strategy_loop,
            args=(frozen_config,),
            name="PantherTradingEngine",
            daemon=True,
        )
        thread = state.thread
    try:
        thread.start()
    except Exception:
        with state.lock:
            state.is_running = False
            state.lifecycle_status = "failed"
        try:
            failed_run = update_cloud_run_status(cloud_run, "failed")
            with state.lock:
                state.cloud_run = failed_run
        except Exception:
            logger.exception("Unable to persist failed cloud run start")
        raise

    symbol = frozen_config["instrument"]["symbol"]
    logger.info(f"API: Start command received for {symbol}")
    return {
        "message": "Panther Engine started successfully",
        "symbol": symbol,
        "run_id": cloud_run["run_id"],
    }


@app.get("/artifacts/{artifact_id}")
async def download_artifact(artifact_id: str):
    artifact = find_ready_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact is not available")
    logger.warning(
        format_lifecycle_banner(
            "Cloud Artifact Download Started",
            f"Type: {artifact.kind}",
            f"File: {artifact.filename}",
            f"Bytes: {artifact.size}",
        )
    )
    return FileResponse(
        artifact.path,
        media_type=artifact.media_type,
        filename=artifact.filename,
    )


@app.post("/artifacts/{artifact_id}/ack")
async def acknowledge_artifact(artifact_id: str, confirmation: Dict[str, Any]):
    try:
        expected_size = int(confirmation["size"])
        expected_sha256 = str(confirmation["sha256"]).strip().lower()
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="Artifact acknowledgement requires size and SHA-256",
        ) from exc
    try:
        artifact = validate_ready_artifact_acknowledgement(
            artifact_id,
            expected_size,
            expected_sha256,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    with state.lock:
        cloud_run = state.cloud_run
    try:
        updated_run = acknowledge_cloud_run_artifact(
            cloud_run,
            artifact.artifact_id,
        )
        with state.lock:
            if updated_run is not None:
                state.cloud_run = updated_run
    except Exception as exc:
        logger.exception(
            "Cloud run acknowledgement could not be persisted; retaining "
            "the EC2 artifact"
        )
        raise HTTPException(
            status_code=500,
            detail="Run acknowledgement failed; EC2 artifact retained",
        ) from exc
    try:
        artifact.path.unlink()
    except FileNotFoundError:
        # Another identical acknowledgement may have completed cleanup.
        pass
    except OSError as exc:
        logger.exception(
            "Cloud run acknowledgement was persisted, but EC2 artifact "
            "cleanup is still pending"
        )
        raise HTTPException(
            status_code=500,
            detail="Run acknowledged; EC2 artifact cleanup remains pending",
        ) from exc
    logger.info(
        "Cloud artifact transferred and deleted | kind=%s | file=%s | "
        "size=%d | sha256=%s",
        artifact.kind,
        artifact.filename,
        artifact.size,
        artifact.sha256,
    )
    logger.warning(
        format_lifecycle_banner(
            "Cloud Artifact Download Verified",
            f"Type: {artifact.kind}",
            f"File: {artifact.filename}",
            f"Bytes verified: {artifact.size}",
            f"SHA-256 verified: {artifact.sha256}",
            "Laptop acknowledgement received; EC2 copy deleted.",
        )
    )
    return {
        "status": "acknowledged",
        "artifact_id": artifact.artifact_id,
    }


@app.post("/stop")
async def stop_bot():
    with state.lock:
        if not state.is_running:
            return {
                "message": "Bot is already idle",
                "status": state.lifecycle_status,
            }
        logger.warning("API: graceful stop signal received")
        state.stop_requested = True
        state.lifecycle_status = "stopping"
        runner = state.runner
        thread = state.thread

    if runner is not None:
        runner.stop(reason="Cloud API Session Exit")
    if thread is not None:
        await asyncio.to_thread(thread.join, 30.0)

    still_running = bool(thread is not None and thread.is_alive())
    return {
        "message": (
            "Graceful exit is still in progress"
            if still_running
            else "Panther Engine stopped and finalized"
        ),
        "status": "stopping" if still_running else state.lifecycle_status,
        "workbook": (
            runner.trader.last_export_path
            if runner is not None and not still_running
            else None
        ),
    }


@app.on_event("shutdown")
async def shutdown_event():
    """Give the trading engine time to flatten and export on service stop."""
    with state.lock:
        runner = state.runner
        thread = state.thread
        active = state.is_running
        if active:
            state.stop_requested = True
            state.lifecycle_status = "stopping"
    if not active:
        application_log_capture.finalize()
        return
    logger.warning("Service shutdown requested; finalizing trading session")
    if runner is not None:
        runner.stop(reason="Cloud Service Shutdown")
    if thread is not None:
        await asyncio.to_thread(thread.join, 30.0)
        if thread.is_alive():
            logger.critical(
                "Service shutdown timeout: engine finalization is still in progress"
            )
    application_log_capture.finalize()


@app.websocket("/logs")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            # FIX 4: Correct grammar for variable name if desired, but 'data' is fine
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)
