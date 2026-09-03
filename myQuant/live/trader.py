"""
live/trader.py

Unified forward-test/live simulation runner.
- Loads configuration and strategy logic.
- Connects to SmartAPI for live tick data (or mock data if in simulation).
- Processes incoming bar/tick data with your core strategy and position manager.
- Simulates all trades: never sends real orders.
"""

import time
import logging
import importlib
import json
import os
import queue
import threading
from collections import defaultdict
import pandas as pd
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional, Union
from types import MappingProxyType
from myQuant.core.position_manager import PositionManager, RecoveryOutcome
from myQuant.core.tick_gate import (
    ClassifiedTick,
    FeedHealthSnapshot,
    TickClassifier,
)
from myQuant.live.feed_health_monitor import FeedHealthMonitor
from myQuant.live.forward_test_results import ForwardTestResults
from myQuant.live.rules_sheet import capture_enabled_rules
from myQuant.live.runtime_composition import RuntimeComponents
from myQuant.utils.clock import now as runtime_now, to_market_time
from myQuant.utils.cloud_artifacts import (
    artifact_output_directory,
    pending_path,
    unique_final_path,
)
from myQuant.utils.logger import format_lifecycle_banner
from myQuant.utils.performance_metrics import PreConvergenceInstrumentor
from myQuant.config.defaults import RUNTIME_DATA_DIR

# Module-level logger
logger = logging.getLogger(__name__)

# Phase 1.5: Pre-convergence instrumentation
_pre_convergence_instrumentor = None


@dataclass(frozen=True)
class RawTickEngineEvent:
    raw_tick: Mapping[str, Any]
    symbol: str


@dataclass(frozen=True)
class ConnectionEngineEvent:
    status: str
    connection_generation: int


@dataclass(frozen=True)
class OperatorEngineEvent:
    command: str
    reason: str


EngineEvent = Union[
    RawTickEngineEvent,
    ConnectionEngineEvent,
    OperatorEngineEvent,
]


def _freeze_event_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {
                key: _freeze_event_value(item)
                for key, item in value.items()
            }
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_event_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(
            _freeze_event_value(item) for item in value
        )
    return value


def set_pre_convergence_instrumentor(instrumentor):
    """Set the Phase 1.5 instrumentor for pre-convergence measurements."""
    global _pre_convergence_instrumentor
    _pre_convergence_instrumentor = instrumentor
    logger.info(f"🔬 [TRADER] Instrumentor SET: {instrumentor is not None}, Type: {type(instrumentor).__name__ if instrumentor else 'None'}")

def get_strategy(config):
    """Get strategy instance with frozen MappingProxyType config - strict validation"""
    if not isinstance(config, MappingProxyType):
        raise TypeError(f"get_strategy requires frozen MappingProxyType config, got {type(config)}")
    
    # Use package-aware relative imports so module resolution is independent of root folder name
    strat_module = importlib.import_module('.liveStrategy', package='myQuant.core')
    ind_mod = importlib.import_module('.indicators', package='myQuant.core')
    return strat_module.ModularIntradayStrategy(config, ind_mod)

class LiveTrader:
    def __init__(
        self,
        frozen_config: MappingProxyType,
        components: RuntimeComponents,
        dialog_text: Optional[str] = None,
        customfilename: Optional[str] = None,
    ) -> None:
        if not isinstance(frozen_config, MappingProxyType):
            raise TypeError(
                "frozen_config must be the MappingProxyType returned by "
                "validate_and_freeze_config"
            )
        if components.profile.value != frozen_config["run_profile"]:
            raise ValueError(
                "Runtime component profile does not match frozen run_profile: "
                f"{components.profile.value} != {frozen_config['run_profile']}"
            )

        config = frozen_config
        self.config = config
        # Snapshot the exact enabled rule rows before ticks advance.  Result
        # workbooks use this immutable copy even if a CSV is edited mid-session.
        self.rules_snapshot = capture_enabled_rules(config)
        self.source = components.source
        self.executor = components.executor
        self.capital = components.capital
        self.tick_classifier = TickClassifier(config)
        self.feed_health_monitor = FeedHealthMonitor(config)
        self.contract_snapshot = getattr(
            self.source,
            "contract_snapshot_status",
            None,
        )
        contract_lot_size = None
        if config["data_source"]["kind"] == "BROKER_STREAM":
            if self.contract_snapshot is None:
                raise RuntimeError(
                    "Broker stream did not provide a contract snapshot"
                )
            self.feed_health_monitor.record_contract_snapshot_observation(
                as_of=self.contract_snapshot.master_as_of,
                trusted=True,
            )
            contract_lot_size = self.contract_snapshot.lot_size
            logger.info(
                "[CONTRACT SNAPSHOT] symbol=%s | token=%s | exchange=%s | "
                "lot_size=%s | master_as_of=%s | row_sha256=%s",
                self.contract_snapshot.symbol,
                self.contract_snapshot.token,
                self.contract_snapshot.exchange,
                self.contract_snapshot.lot_size,
                self.contract_snapshot.master_as_of.isoformat(),
                self.contract_snapshot.source_row_sha256,
            )
        self._engine_events: queue.SimpleQueue[EngineEvent] = (
            queue.SimpleQueue()
        )
        self._engine_thread_id: Optional[int] = None
        self._engine_tick_count = 0
        self._last_engine_heartbeat_log_at: Optional[datetime] = None
        self._last_classified_tick: Optional[ClassifiedTick] = None
        self._critical_health_announced = False
        self._stop_after_flatten = False
        self._shutdown_requested = False
        self._shutdown_reason = ""
        self._shutdown_detail = ""
        self._shutdown_trigger_time: Optional[datetime] = None
        self._shutdown_complete = threading.Event()
        self._finalization_started = False
        self.last_export_path: Optional[str] = None
        self.finalization_errors: list[str] = []
        self._recovery_needs_operator = False
        self._recovery_notification_pending = False
        self._recovery_notification_message = ""
        self._last_reconciliation_at: Optional[datetime] = None
        self.skip_excel_export = False
        
        # Pass complete frozen config to strategy (not partial params)
        self.strategy = get_strategy(config)

        # Phase 1.5 uses its own instrumentor contract for the pre-convergence
        # WebSocket/broker/trader boundary. It must not reuse the strategy's
        # PerformanceInstrumentor, whose API is intentionally different.
        self.pre_convergence_instrumentor = None
        if self.strategy.instrumentation_enabled:
            window_size = int(
                self.config["performance"]["instrumentation_window_size"]
            )
            self.pre_convergence_instrumentor = PreConvergenceInstrumentor(
                window_size=window_size
            )
            set_pre_convergence_instrumentor(self.pre_convergence_instrumentor)
            from myQuant.live.broker_adapter import (
                set_pre_convergence_instrumentor as set_broker_instrumentor,
            )
            from myQuant.live.websocket_stream import (
                set_pre_convergence_instrumentor as set_websocket_instrumentor,
            )

            set_broker_instrumentor(self.pre_convergence_instrumentor)
            set_websocket_instrumentor(self.pre_convergence_instrumentor)

        self.entry_telemetry_queue = queue.Queue(
            maxsize=int(self.config["logging"]["async_queue_maxsize"])
        )
        self.entry_telemetry_dropped = 0
        self.entry_telemetry_written = 0
        self._entry_telemetry_flushed = False
        self._entry_telemetry_stop = threading.Event()
        self._entry_telemetry_thread = threading.Thread(
            target=self._entry_telemetry_writer,
            name="EntryTelemetryWriter",
            daemon=True,
        )
        self._entry_telemetry_thread.start()
        
        # Pass frozen config directly to PositionManager with strategy callback
        self.position_manager = PositionManager(
            frozen_cfg=config,
            capital_provider=self.capital,
            strategy_callback=self.strategy.on_position_exit,
            contract_lot_size=contract_lot_size,
        )
        # Set position_manager reference in strategy for session loss limit checks
        self.strategy.position_manager = self.position_manager
        self.gui_notification_callback = None  # Will be set by GUI
        self._results_gui_instance = None
        
        if not dialog_text:
            logger.warning("ForwardTestResults initialized without configuration review text.")
        
        self._results_dialog_text = dialog_text
        self._results_customfilename = customfilename
        self.results_exporter: Optional[ForwardTestResults] = None
        self._run_start_time: Optional[datetime] = None
        self._last_runtime_now: Optional[datetime] = None
        self.is_running = False
        self.active_position_id = None
        self.loss_limit_approval_given = False
        
        self.tick_count = 0
        self.last_price = None  # Track last seen price for heartbeat logging
        self.last_processed_time = None  # Track last processed tick time for accurate close timestamps
        self._last_no_tick_log = 0  # Initialize to 0 instead of None to prevent TypeError

    def _build_raw_tick(
        self,
        tick: Mapping[str, Any],
        symbol: str,
    ) -> Dict[str, Any]:
        if "raw_price" in tick or "exchange_timestamp" in tick:
            raw_tick = dict(tick)
            tick_symbol = str(raw_tick.get("symbol") or "").strip()
            configured_symbol = str(symbol or "").strip()
            raw_tick["symbol"] = tick_symbol or configured_symbol
            return raw_tick
        exchange_ts = tick.get("timestamp")
        tick_symbol = str(tick.get("symbol") or "").strip()
        configured_symbol = str(
            symbol or self.config["instrument"]["symbol"] or ""
        ).strip()
        raw_tick = {
            "source": str(self.config["data_source"]["kind"]),
            "exchange_timestamp": exchange_ts,
            "raw_price": tick.get("price", tick.get("close")),
            "raw_volume": tick.get("volume"),
            "symbol": tick_symbol or configured_symbol,
            "exchange": tick.get("exchange", self.config["instrument"]["exchange"]),
            "raw": dict(tick),
        }
        if self.config["data_source"]["kind"] == "FILE":
            raw_tick["ingest_ts"] = exchange_ts
        return raw_tick

    def _enqueue_raw_tick_event(
        self,
        tick: Mapping[str, Any],
        symbol: str,
    ) -> None:
        raw_tick = self._build_raw_tick(tick, symbol)
        if "connection_generation" not in raw_tick:
            raw_tick["connection_generation"] = int(
                self.source.connection_generation
            )
        frozen_raw_tick = _freeze_event_value(raw_tick)
        if not isinstance(frozen_raw_tick, Mapping):
            raise TypeError("Frozen raw tick must remain a mapping")
        self._engine_events.put(
            RawTickEngineEvent(
                raw_tick=frozen_raw_tick,
                symbol=str(raw_tick["symbol"]),
            )
        )

    def _enqueue_connection_event(
        self,
        status: str,
        details: Mapping[str, Any],
    ) -> None:
        self._engine_events.put(
            ConnectionEngineEvent(
                status=str(status),
                connection_generation=int(
                    details["connection_generation"]
                ),
            )
        )

    def _process_connection_event(
        self,
        event: ConnectionEngineEvent,
        *,
        now: datetime,
    ) -> None:
        self.feed_health_monitor.record_connection_event(
            status=event.status,
            connection_generation=event.connection_generation,
            as_of=now,
        )

    def _process_clock_event(self, now: datetime) -> None:
        self._refresh_live_account_health(
            now,
            force_reconciliation=False,
        )
        if self.active_position_id:
            self.position_manager.process_calendar_exits(now)
        health = self.feed_health_monitor.on_clock(
            now=now,
            has_open_position=bool(self.active_position_id),
        )
        if (
            self.active_position_id
            and health.price_exit_allowed
            and self._last_classified_tick is not None
        ):
            self.position_manager.process_price_exits(
                self._last_classified_tick.to_strategy_mapping(),
                now,
                now,
            )
            self._finalize_position_if_closed(
                "Calendar or risk management"
            )
        if health.operator_critical and not self._critical_health_announced:
            logger.critical(
                "Operator action required: %s",
                health.critical_reason,
            )
            if self.gui_notification_callback is not None:
                self.gui_notification_callback(
                    "operator_critical",
                    {
                        "message": health.critical_reason,
                        "action": "operator_required",
                    },
                )
            self._critical_health_announced = True
        elif not health.operator_critical:
            self._critical_health_announced = False

        session_exit_detail = self._get_session_exit_detail(now)
        if session_exit_detail is not None:
            self._begin_graceful_shutdown(
                reason="Session End",
                trigger_time=now,
                detail=session_exit_detail,
            )
            return
        if self._shutdown_requested:
            self._progress_graceful_shutdown()
            return

        # Keep the authoritative engine visibly alive while stream ticks are
        # arriving. The supplied engine time is the only clock used here.
        if (
            self._last_engine_heartbeat_log_at is None
            or (
                now - self._last_engine_heartbeat_log_at
            ).total_seconds() >= 10.0
        ):
            try:
                signal_generator = self.strategy.signal_generator
                momentum_quality = float(
                    signal_generator.get_momentum_quality()
                )
                current_atr = signal_generator.get_current_atr()
                gate_audit = getattr(signal_generator, "_signal_gate_audit", {})
                enabled_gate_metrics = []
                for config_attr, audit_key in (
                    ("momentum_entry_filter_enabled", "momentum_failed"),
                    ("use_ema_crossover", "ema_failed"),
                    ("entry_ema_separation_enabled", "ema_separation_failed"),
                    ("use_vwap", "vwap_failed"),
                    ("use_macd", "macd_failed"),
                    ("use_htf_trend", "htf_failed"),
                    ("use_rsi_filter", "rsi_failed"),
                    ("use_bollinger_bands", "bb_failed"),
                ):
                    if bool(getattr(signal_generator, config_attr, False)):
                        enabled_gate_metrics.append(
                            f"{audit_key}={int(gate_audit.get(audit_key, 0) or 0)}"
                        )
            except Exception:
                momentum_quality = None
                current_atr = None
                gate_audit = {}
                enabled_gate_metrics = []
            logger.info(
                "[ENGINE HEARTBEAT] loop active | processed_ticks=%d | "
                "last_price=%s | feed_entry=%s | strategy_ticks=%d | "
                "streak=%d/%d | health_reason=%s | momentum=%s | atr=%s",
                self._engine_tick_count,
                self.last_price if self.last_price is not None else "N/A",
                health.entry_allowed,
                int(getattr(self.strategy, "tick_count", 0) or 0),
                health.consecutive_healthy_ticks,
                health.required_healthy_ticks,
                health.entry_reason or "NONE",
                momentum_quality if momentum_quality is not None else "N/A",
                current_atr if current_atr is not None else "N/A",
            )
            logger.info(
                "[SIGNAL METRICS] raw_gate=%s | generator_calls=%d | "
                "triggered=%d | enabled_gates=%s",
                "EVALUATED"
                if int(gate_audit.get("generator_calls", 0) or 0) > 0
                else "NOT_REACHED",
                int(gate_audit.get("generator_calls", 0) or 0),
                int(gate_audit.get("triggered", 0) or 0),
                " | ".join(enabled_gate_metrics) or "none",
            )
            self._last_engine_heartbeat_log_at = now

    def _finalize_position_if_closed(self, context: str) -> None:
        position_id = self.active_position_id
        if (
            not position_id
            or position_id in self.position_manager.positions
        ):
            return
        logger.info("Position closed by %s.", context)
        if self.last_price is not None:
            self._update_result_box(
                self.result_box,
                f"Risk CLOSE: @ {self.last_price:.2f}",
            )
        try:
            self.strategy.on_position_closed(position_id, context)
        except Exception as exc:
            logger.warning(
                "Strategy notification failed: %s",
                exc,
            )
        self.active_position_id = None
        if self._stop_after_flatten:
            self.is_running = False

    def _process_existing_position(
        self,
        tick: ClassifiedTick,
        health: FeedHealthSnapshot,
    ) -> None:
        if not self.active_position_id:
            return
        self.position_manager.process_calendar_exits(tick.ingest_ts)
        if health.price_exit_allowed and tick.exchange_ts is not None:
            self.position_manager.process_price_exits(
                tick.to_strategy_mapping(),
                tick.exchange_ts,
                tick.ingest_ts,
            )
        self._finalize_position_if_closed("Risk Management")

    def _execute_signal(
        self,
        signal: Any,
        tick: ClassifiedTick,
        health: FeedHealthSnapshot,
    ) -> None:
        if signal is None:
            return
        trade_ts = tick.exchange_ts if tick.exchange_ts is not None else tick.ingest_ts
        if signal.action == "HOLD":
            logger.info(
                "[SIGNAL REJECTED] action=HOLD | ts=%s | price=%.2f | reason=%s",
                trade_ts.isoformat(),
                float(signal.price),
                signal.reason,
            )
            return
        if signal.action == "BUY":
            if self._recovery_needs_operator:
                self.strategy.cancel_pending_entry(
                    "RECOVERY_ACKNOWLEDGMENT_REQUIRED"
                )
                logger.warning(
                    "[SIGNAL REJECTED] action=BUY | stage=recovery_ack | "
                    "reason=RECOVERY_ACKNOWLEDGMENT_REQUIRED"
                )
                return
            current_health = self.feed_health_monitor.get_snapshot()
            signal_health_sequence = signal.metadata[
                "health_snapshot_sequence"
            ]
            signal_generation = signal.metadata[
                "connection_generation"
            ]
            if (
                not current_health.entry_allowed
                or not current_health.entry_streak_ready
                or current_health.connection_generation != tick.connection_generation
                or signal_generation
                != current_health.connection_generation
                or signal_health_sequence
                != current_health.snapshot_sequence
            ):
                self.strategy.cancel_pending_entry(
                    current_health.entry_reason or "ENTRY_HEALTH_CHANGED"
                )
                logger.warning(
                    "[SIGNAL REJECTED] action=BUY | stage=commitment | "
                    "reason=%s | streak=%d/%d | generation=%d | snapshot=%d",
                    current_health.entry_reason or "ENTRY_HEALTH_CHANGED",
                    current_health.consecutive_healthy_ticks,
                    current_health.required_healthy_ticks,
                    current_health.connection_generation,
                    current_health.snapshot_sequence,
                )
                return
            if self.active_position_id:
                logger.info(
                    "[SIGNAL REJECTED] action=BUY | stage=commitment | "
                    "reason=POSITION_ALREADY_OPEN"
                )
                return
            tick_row = self._create_tick_row(
                tick.to_strategy_mapping(),
                signal.price,
                trade_ts,
            )
            self.active_position_id = self.strategy.open_long(
                tick_row,
                trade_ts,
                self.position_manager,
                checkpoint_time=tick.ingest_ts,
            )
            if self.active_position_id:
                qty = self.position_manager.positions[self.active_position_id].current_quantity
                self.enqueue_executed_entry_telemetry(self.active_position_id, qty)
                logger.info(
                    f"[SIGNAL ACCEPTED] action=BUY | [ENTRY_DECISION] "
                    f"ts={trade_ts.strftime('%Y-%m-%d %H:%M:%S')} | "
                    f"price={float(signal.price):.2f} | qty={qty} | "
                    f"state={getattr(signal, 'state', getattr(self.strategy, 'current_reentry_state', 'UNKNOWN'))} | "
                    f"reason={signal.reason}"
                )
        elif signal.action == "CLOSE_PARTIAL" and self.active_position_id:
            current_health = self.feed_health_monitor.get_snapshot()
            if (
                not current_health.price_exit_allowed
                or current_health.snapshot_sequence
                != health.snapshot_sequence
                or tick.price is None
                or tick.exchange_ts is None
                or tick.connection_generation
                != current_health.connection_generation
            ):
                logger.critical(
                    "Price-dependent partial CLOSE withheld: %s",
                    current_health.entry_reason,
                )
                logger.warning(
                    "[SIGNAL REJECTED] action=CLOSE_PARTIAL | stage=commitment | "
                    "reason=%s",
                    current_health.entry_reason or "EXIT_HEALTH_CHANGED",
                )
                return

            position = self.position_manager.positions.get(
                self.active_position_id
            )
            if position is None:
                return
            try:
                close_fraction = float(
                    (signal.metadata or {}).get("close_fraction", 0.5)
                )
            except (TypeError, ValueError):
                close_fraction = 0.5
            close_fraction = max(0.0, min(1.0, close_fraction))
            available_quantity = int(position.current_quantity)
            lot_size = max(1, int(position.lot_size))
            available_lots = available_quantity // lot_size
            requested_lots = max(
                1,
                int(available_lots * close_fraction),
            )
            requested_quantity = min(
                available_quantity,
                requested_lots * lot_size,
            )
            logger.info(
                "[SIGNAL ACCEPTED] action=CLOSE_PARTIAL | ts=%s | "
                "price=%s | qty=%s/%s | fraction=%.3f | reason=%s",
                trade_ts.isoformat(),
                tick.price,
                requested_quantity,
                available_quantity,
                close_fraction,
                signal.reason,
            )
            self.position_manager.close_position_partial(
                self.active_position_id,
                float(tick.price),
                requested_quantity,
                tick.exchange_ts,
                signal.reason,
                tick.ingest_ts,
            )
            self._finalize_position_if_closed(
                "Early CTS failure management"
            )
        elif signal.action == "CLOSE" and self.active_position_id:
            current_health = self.feed_health_monitor.get_snapshot()
            if (
                not current_health.price_exit_allowed
                or current_health.snapshot_sequence
                != health.snapshot_sequence
            ):
                logger.critical(
                    "Price-dependent CLOSE withheld: %s",
                    current_health.entry_reason,
                )
                logger.warning(
                    "[SIGNAL REJECTED] action=CLOSE | stage=commitment | "
                    "reason=%s",
                    current_health.entry_reason or "EXIT_HEALTH_CHANGED",
                )
                return
            logger.info(
                "[SIGNAL ACCEPTED] action=CLOSE | ts=%s | price=%.2f | reason=%s",
                trade_ts.isoformat(),
                float(signal.price),
                signal.reason,
            )
            self.close_position(signal.reason, timestamp=trade_ts)

    def _process_raw_tick(
        self,
        raw_tick: Dict[str, Any],
        symbol: str,
        *,
        observed_at: Optional[datetime],
    ) -> None:
        is_file_source = self.config["data_source"]["kind"] == "FILE"
        if is_file_source:
            if observed_at is not None:
                raise ValueError("FILE_PAPER must not receive runtime observed_at")
            if raw_tick.get("ingest_ts") is None:
                raw_tick["ingest_ts"] = raw_tick.get("exchange_timestamp")
        else:
            if observed_at is None or observed_at.tzinfo is None:
                raise ValueError("Stream ticks require one aware engine observed_at")
            raw_tick["ingest_ts"] = observed_at

        tick = self.tick_classifier.classify(
            raw_tick,
            connection_generation=int(
                raw_tick["connection_generation"]
            ),
        )
        if is_file_source and self.feed_health_monitor.connection_generation == 0:
            if tick.exchange_ts is None:
                return
            self.feed_health_monitor.record_connection_event(
                status="SUBSCRIBED",
                connection_generation=tick.connection_generation,
                as_of=tick.exchange_ts,
            )
        health = self.feed_health_monitor.record_tick(tick)

        event_time = tick.exchange_ts if tick.exchange_ts is not None else tick.ingest_ts
        if self._run_start_time is None:
            self._run_start_time = event_time
            self.results_exporter = ForwardTestResults(
                self.config,
                self.position_manager,
                event_time,
                dialog_text=self._results_dialog_text,
                customfilename=self._results_customfilename,
                rules_snapshot=self.rules_snapshot,
            )
            if self._results_gui_instance is not None:
                self.results_exporter.gui_instance = self._results_gui_instance
                self._results_gui_instance.forward_test_results = (
                    self.results_exporter
                )

        self.last_processed_time = tick.exchange_ts if tick.exchange_ts is not None else tick.ingest_ts
        if tick.price_valid and tick.price is not None:
            self.last_price = tick.price
        if health.price_exit_allowed:
            self._last_classified_tick = tick

        session_exit_detail = self._get_session_exit_detail(event_time)
        if session_exit_detail is not None:
            self._begin_graceful_shutdown(
                reason="Session End",
                trigger_time=event_time,
                detail=session_exit_detail,
            )
            return
        if self._shutdown_requested:
            self._progress_graceful_shutdown()
            return

        self.strategy.observe_classified_tick(tick)

        strategy_ready, readiness_reasons = (
            self.strategy.get_entry_readiness()
        )
        health = self.feed_health_monitor.record_strategy_readiness(
            as_of=tick.ingest_ts,
            ready=strategy_ready,
            reasons=readiness_reasons,
        )

        if tick.timestamp_valid:
            signal = self.strategy.evaluate_tick(
                tick,
                entry_health=health,
            )
        else:
            signal = None

        self._process_existing_position(tick, health)
        self._execute_signal(signal, tick, health)

    def _process_operator_event(
        self,
        event: OperatorEngineEvent,
    ) -> None:
        if event.command == "FLATTEN":
            self.close_position(event.reason)
            return
        if event.command == "STOP":
            trigger_time = (
                self.last_processed_time
                or self._last_runtime_now
            )
            if (
                trigger_time is None
                and self.config["data_source"]["kind"] != "FILE"
            ):
                trigger_time = runtime_now()
                self._last_runtime_now = trigger_time
            self._begin_graceful_shutdown(
                reason=event.reason,
                trigger_time=trigger_time,
                detail="Operator or lifecycle stop request",
            )
            return
        if event.command == "ACKNOWLEDGE_RECOVERY":
            if self._recovery_needs_operator:
                self._recovery_needs_operator = False
                self.strategy.acknowledge_recovery()
                logger.warning(
                    "Operator acknowledged recovered position ownership; "
                    "entry pause cleared"
                )
            return
        if event.command == "FORCE_RECONCILIATION":
            self._refresh_live_account_health(
                self._require_engine_now(),
                force_reconciliation=True,
            )
            return
        raise ValueError(f"Unknown operator command: {event.command}")

    def _get_session_exit_detail(self, at: datetime) -> Optional[str]:
        """Return an explanation once the configured end buffer is reached."""
        market_time = to_market_time(at)
        _, effective_end = self.strategy.get_effective_session_times()
        if market_time.time() < effective_end:
            return None
        should_exit, detail = self.strategy.should_exit_for_session(
            market_time
        )
        if should_exit:
            return detail or (
                "Configured session cutoff reached at "
                f"{effective_end.strftime('%H:%M')}"
            )
        return (
            "Configured session cutoff reached at "
            f"{effective_end.strftime('%H:%M')}"
        )

    def _begin_graceful_shutdown(
        self,
        *,
        reason: str,
        trigger_time: Optional[datetime],
        detail: str = "",
    ) -> None:
        """Block new entries, flatten safely, and stop the engine loop."""
        if not self._shutdown_requested:
            self._shutdown_requested = True
            self._shutdown_reason = str(reason or "Session Exit")
            self._shutdown_detail = str(detail or "")
            self._shutdown_trigger_time = trigger_time
            self._stop_after_flatten = True
            logger.warning(
                format_lifecycle_banner(
                    "Cloud Paper Stopping"
                    if self.config["run_profile"] == "STREAM_PAPER"
                    else "Trading Session Stopping",
                    f"Reason: {self._shutdown_reason}",
                    "No new entries will be accepted.",
                    "Flattening any open position, closing the tick log, "
                    "and generating reports.",
                )
            )
            logger.warning(
                "[SESSION EXIT] requested | profile=%s | reason=%s | "
                "trigger_time=%s | active_position_id=%s | detail=%s",
                self.config["run_profile"],
                self._shutdown_reason,
                trigger_time.isoformat() if trigger_time is not None else "NONE",
                self.active_position_id,
                self._shutdown_detail or "NONE",
            )
        self._progress_graceful_shutdown()

    def _progress_graceful_shutdown(self) -> None:
        """Advance a previously requested shutdown using engine-owned state."""
        if not self._shutdown_requested:
            return

        position_id = self.active_position_id
        if (
            position_id
            and position_id not in self.position_manager.positions
        ):
            self._finalize_position_if_closed("Session Exit")
            position_id = self.active_position_id

        if position_id:
            if not self.close_position(
                self._shutdown_reason,
                timestamp=self._shutdown_trigger_time,
            ):
                logger.critical(
                    "[SESSION EXIT] waiting for a trusted price to flatten | "
                    "reason=%s | active_position_id=%s",
                    self._shutdown_reason,
                    self.active_position_id,
                )
                return

        self.is_running = False
        logger.info(
            "[SESSION EXIT] engine loop stopping | reason=%s | "
            "positions_flat=%s",
            self._shutdown_reason,
            not bool(self.active_position_id),
        )

    def _process_engine_event(self, event: EngineEvent) -> None:
        if threading.get_ident() != self._engine_thread_id:
            raise RuntimeError(
                "Trading state may only be mutated by the authoritative engine thread"
            )
        if isinstance(event, RawTickEngineEvent):
            observed_at = None
            if self.config["data_source"]["kind"] != "FILE":
                observed_at = runtime_now()
                self._last_runtime_now = observed_at
                if hasattr(self.source, "record_engine_tick"):
                    self.source.record_engine_tick(observed_at)
            if self._engine_tick_count == 0:
                logger.info("[ENGINE] Processing first queued market tick")
            self._process_raw_tick(
                dict(event.raw_tick),
                event.symbol,
                observed_at=observed_at,
            )
            self._engine_tick_count += 1
            if self._engine_tick_count == 1:
                logger.info("[ENGINE] First queued market tick processed")
            return
        if isinstance(event, ConnectionEngineEvent):
            now = runtime_now()
            self._last_runtime_now = now
            self._process_connection_event(event, now=now)
            return
        if isinstance(event, OperatorEngineEvent):
            if (
                event.command == "FORCE_RECONCILIATION"
                and self.config["run_profile"] == "STREAM_LIVE"
            ):
                self._last_runtime_now = runtime_now()
            self._process_operator_event(event)
            return
        raise TypeError(f"Unknown engine event type: {type(event).__name__}")

    def _run_engine_loop(self) -> None:
        is_file_source = (
            self.config["data_source"]["kind"] == "FILE"
        )
        clock_interval = float(
            self.config["runtime"]["engine_clock_interval_seconds"]
        )
        processed_raw_ticks = 0
        next_clock_deadline = time.monotonic() + clock_interval

        try:
            while self.is_running:
                if is_file_source and self._engine_events.empty():
                    tick = self.source.get_next_tick()
                    if tick is None:
                        break
                    self._enqueue_raw_tick_event(
                        tick,
                        str(self.config["instrument"]["symbol"]),
                    )

                try:
                    timeout = max(
                        0.0,
                        next_clock_deadline - time.monotonic(),
                    )
                    event = self._engine_events.get(
                        timeout=timeout
                    )
                except queue.Empty:
                    if not is_file_source:
                        now = runtime_now()
                        self._last_runtime_now = now
                        self.source.heartbeat(now)
                        self._process_clock_event(now)
                    next_clock_deadline = (
                        time.monotonic() + clock_interval
                    )
                    continue

                self._process_engine_event(event)
                if (
                    not is_file_source
                    and time.monotonic() >= next_clock_deadline
                ):
                    now = runtime_now()
                    self._last_runtime_now = now
                    self.source.heartbeat(now)
                    self._process_clock_event(now)
                    next_clock_deadline = (
                        time.monotonic() + clock_interval
                    )
                if isinstance(event, RawTickEngineEvent):
                    processed_raw_ticks += 1
                    if self.run_once and processed_raw_ticks >= 1:
                        self.is_running = False
        finally:
            self._finalize_session()

    def _record_finalization_error(
        self,
        stage: str,
        exc: Exception,
    ) -> None:
        message = f"{stage}: {exc}"
        self.finalization_errors.append(message)
        logger.exception(
            "[SESSION EXIT] finalization stage failed | stage=%s | error=%s",
            stage,
            exc,
        )

    def _record_incomplete_tick_capture(self) -> None:
        """Turn a broker capture defect into an explicit session failure."""
        get_status = getattr(self.source, "get_tick_capture_status", None)
        if not callable(get_status):
            return
        status = get_status()
        if status is None or bool(status.get("complete", True)):
            return
        error = (
            "tick_capture: incomplete "
            f"(attempted={status.get('attempted', 0)}, "
            f"written={status.get('written', 0)}, "
            f"failures={status.get('failures', 0)}, "
            f"last_error={status.get('last_error') or 'unknown'})"
        )
        self.finalization_errors.append(error)
        logger.critical("[SESSION EXIT] %s", error)

    def _finalize_session(self) -> None:
        """Run the exactly-once, best-effort session finalization pipeline."""
        if self._finalization_started:
            return
        self._finalization_started = True
        self.is_running = False

        end_time = (
            self.last_processed_time
            or self._last_runtime_now
            or self._shutdown_trigger_time
            or self._run_start_time
        )
        final_reason = self._shutdown_reason or "Engine Loop Ended"
        logger.info(
            "[SESSION EXIT] finalization started | reason=%s | end_time=%s",
            final_reason,
            end_time.isoformat() if end_time is not None else "NONE",
        )

        if self.active_position_id:
            logger.warning(
                "[SESSION EXIT] finalizer found an open position; "
                "attempting one last trusted-price flatten | position=%s",
                self.active_position_id,
            )
            try:
                if not self.close_position(
                    f"{final_reason} Finalizer",
                    timestamp=end_time,
                ):
                    error = (
                        "final_flatten: no trusted price was available; "
                        f"position {self.active_position_id} remains unresolved"
                    )
                    self.finalization_errors.append(error)
                    logger.critical("[SESSION EXIT] %s", error)
            except Exception as exc:
                self._record_finalization_error("final_flatten", exc)

        try:
            self.source.disconnect()
            logger.info("[SESSION EXIT] market data connection closed")
        except Exception as exc:
            self._record_finalization_error("disconnect", exc)

        try:
            self._record_incomplete_tick_capture()
        except Exception as exc:
            self._record_finalization_error("tick_capture_status", exc)

        try:
            if end_time is not None and hasattr(self.strategy, "on_session_end"):
                self.strategy.on_session_end(end_time)
            elif hasattr(self.strategy, "log_entry_funnel"):
                self.strategy.log_entry_funnel()
        except Exception as exc:
            self._record_finalization_error("strategy_session_end", exc)

        try:
            if hasattr(self.strategy, "log_entry_source_audit"):
                self.strategy.log_entry_source_audit()
        except Exception as exc:
            self._record_finalization_error("entry_source_audit", exc)

        try:
            self.flush_entry_telemetry(timeout_seconds=5.0)
        except Exception as exc:
            self._record_finalization_error("entry_telemetry_flush", exc)

        try:
            self._generate_performance_report()
        except Exception as exc:
            self._record_finalization_error("performance_report", exc)

        try:
            self._log_export_trade_summary(
                stage="engine_finally_pre_export"
            )
        except Exception as exc:
            self._record_finalization_error("export_summary", exc)

        if self.results_exporter is None:
            logger.warning(
                "[SESSION EXIT] no workbook generated because the session "
                "ended before the first timed market event"
            )
        else:
            if end_time is not None:
                try:
                    self.results_exporter.finalize(end_time)
                except Exception as exc:
                    self._record_finalization_error(
                        "results_finalize",
                        exc,
                    )
            else:
                self.finalization_errors.append(
                    "results_finalize: no aware session end time"
                )
                logger.error(
                    "[SESSION EXIT] results cannot be finalized without "
                    "an aware session end time"
                )

            if not self.skip_excel_export:
                try:
                    self.last_export_path = (
                        self.results_exporter.export_to_excel()
                    )
                    logger.info(
                        "[SESSION EXIT] workbook exported | path=%s",
                        self.last_export_path,
                    )
                except Exception as exc:
                    self._record_finalization_error(
                        "workbook_export",
                        exc,
                    )
            else:
                logger.info(
                    "[SESSION EXIT] workbook export skipped by configuration"
                )

        try:
            finalization_status = (
                "COMPLETED" if not self.finalization_errors else "COMPLETED_WITH_ERRORS"
            )
            logger.info(
                "[SESSION EXIT] finalization %s | reason=%s | "
                "workbook=%s | errors=%d",
                finalization_status,
                final_reason,
                self.last_export_path or "NONE",
                len(self.finalization_errors),
            )
            logger.warning(
                format_lifecycle_banner(
                    "Trading Engine Stopped - Finalization Complete",
                    f"Result: {finalization_status}",
                    f"Workbook: {self.last_export_path or 'NOT GENERATED'}",
                    f"Finalization errors: {len(self.finalization_errors)}",
                    "Cloud artifacts are being published for laptop download.",
                )
            )
        finally:
            self._shutdown_complete.set()

    def request_flatten(self, reason: str = "Manual") -> None:
        self._engine_events.put(
            OperatorEngineEvent(
                command="FLATTEN",
                reason=str(reason),
            )
        )

    def request_recovery_acknowledgement(self) -> None:
        self._engine_events.put(
            OperatorEngineEvent(
                command="ACKNOWLEDGE_RECOVERY",
                reason="Operator acknowledged recovery",
            )
        )

    def request_force_reconciliation(self) -> None:
        self._engine_events.put(
            OperatorEngineEvent(
                command="FORCE_RECONCILIATION",
                reason="Operator requested broker reconciliation",
            )
        )

    def _require_engine_now(self) -> datetime:
        if self._last_runtime_now is None:
            raise ValueError("Broker reconciliation has no engine time")
        return self._last_runtime_now

    def _refresh_live_account_health(
        self,
        now: datetime,
        *,
        force_reconciliation: bool,
    ) -> None:
        """Refresh live account feeds into the FeedHealthMonitor SSOT."""
        if self.config["run_profile"] != "STREAM_LIVE":
            return
        try:
            observation = self.capital.refresh(
                now,
                force=force_reconciliation,
            )
            self.feed_health_monitor.record_capital_observation(
                as_of=observation.as_of,
                available_capital=observation.available_capital,
            )
        except Exception as exc:
            self.feed_health_monitor.record_capital_observation(
                as_of=now,
                available_capital=None,
                error=f"MARGIN_FETCH_FAILED:{exc}",
            )

        interval = float(
            self.config["feed_health"]["reconciliation_interval_sec"]
        )
        reconciliation_due = (
            force_reconciliation
            or self._last_reconciliation_at is None
            or (now - self._last_reconciliation_at).total_seconds()
            >= interval
        )
        if not reconciliation_due:
            return
        try:
            account_state = self.source.fetch_account_state(now)
            matched, reason = self._compare_broker_account_state(
                account_state
            )
            self.feed_health_monitor.record_reconciliation_observation(
                as_of=account_state["as_of"],
                matched=matched,
                reason=reason,
            )
            self._last_reconciliation_at = account_state["as_of"]
            if not matched and self.gui_notification_callback is not None:
                self.gui_notification_callback(
                    "operator_critical",
                    {
                        "message": reason,
                        "action": "operator_required",
                    },
                )
        except Exception as exc:
            reason = f"BROKER_RECONCILIATION_FAILED:{exc}"
            self.feed_health_monitor.record_reconciliation_observation(
                as_of=now,
                matched=False,
                reason=reason,
            )
            self._last_reconciliation_at = now

    def _compare_broker_account_state(
        self,
        account_state: Mapping[str, Any],
    ) -> tuple[bool, Optional[str]]:
        expected: defaultdict[str, int] = defaultdict(int)
        for position in self.position_manager.positions.values():
            expected[str(position.symbol)] += int(position.current_quantity)

        observed: defaultdict[str, int] = defaultdict(int)
        for row in account_state["positions"]:
            symbol = str(
                row.get("tradingsymbol", row.get("symbol", ""))
            ).strip()
            if not symbol:
                raise ValueError("Broker position has no symbol")
            raw_quantity = row.get("netqty", row.get("net_quantity"))
            if raw_quantity is None:
                raise ValueError(f"Broker position {symbol} has no net quantity")
            quantity = int(float(raw_quantity))
            if quantity != 0:
                observed[symbol] += quantity

        terminal_statuses = {
            "COMPLETE",
            "COMPLETED",
            "CANCELLED",
            "REJECTED",
        }
        nonterminal_orders = []
        for order in account_state["orders"]:
            status = str(order.get("status", "")).strip().upper()
            if status not in terminal_statuses:
                nonterminal_orders.append(
                    str(order.get("orderid", order.get("uniqueorderid", "UNKNOWN")))
                )

        if dict(expected) != dict(observed):
            return (
                False,
                "BROKER_POSITION_MISMATCH:"
                f"expected={dict(expected)},observed={dict(observed)}",
            )
        if nonterminal_orders:
            return (
                False,
                "BROKER_NONTERMINAL_ORDERS:"
                + ",".join(nonterminal_orders),
            )
        return True, None

    def _reconcile_recovery(self, outcome: RecoveryOutcome) -> None:
        recovered_ids = tuple(outcome.recovered_position_ids)
        if not recovered_ids:
            if outcome.needs_operator:
                self.strategy.pause_entries_for_recovery()
                self._recovery_needs_operator = True
                self._recovery_notification_pending = True
                self._recovery_notification_message = (
                    "Checkpoint ownership could not be established "
                    f"({outcome.reason}). New entries remain paused until "
                    "the operator reviews and acknowledges recovery."
                )
                self._emit_recovery_notification_if_ready()
            return
        if len(recovered_ids) != 1:
            self._recovery_needs_operator = True
            raise RuntimeError(
                "Recovery requires exactly one open position; "
                f"checkpoint contained {len(recovered_ids)}"
            )
        position_id = recovered_ids[0]
        position = self.position_manager.positions[position_id]
        self.active_position_id = position_id
        self.strategy.adopt_recovered_position(position)
        self.strategy.pause_entries_for_recovery()
        self._recovery_needs_operator = True
        self._recovery_notification_pending = True
        self._recovery_notification_message = (
            "Recovered position is supervised. New entries remain paused "
            "until ownership is acknowledged."
        )
        self._emit_recovery_notification_if_ready()

    def _emit_recovery_notification_if_ready(self) -> None:
        if (
            not self._recovery_notification_pending
            or self.gui_notification_callback is None
        ):
            return
        self.gui_notification_callback(
            "recovery_ack_required",
            {
                "message": self._recovery_notification_message,
                "action": "recovery_ack_required",
            },
        )
        self._recovery_notification_pending = False

    @staticmethod
    def _round_floats(obj, decimals=2):
        """Recursively round floats in dict/list to given decimals."""
        if isinstance(obj, float):
            return round(obj, decimals)
        if isinstance(obj, dict):
            return {k: LiveTrader._round_floats(v, decimals) for k, v in obj.items()}
        if isinstance(obj, list):
            return [LiveTrader._round_floats(item, decimals) for item in obj]
        return obj

    def set_gui_notification_callback(
        self,
        callback: Callable[[str, Mapping[str, Any]], None],
    ) -> None:
        """Set the callback that queues notifications for the GUI owner."""
        self.gui_notification_callback = callback
        self._emit_recovery_notification_if_ready()
        if self.source:
            self.source.gui_notification_callback = callback
            # Also set for WebSocket streamer if available
            if hasattr(self.source, 'ws_streamer') and self.source.ws_streamer:
                self.source.ws_streamer.status_callback = self.source._on_websocket_status

    def set_results_gui_instance(self, gui_instance: Any) -> None:
        self._results_gui_instance = gui_instance
        if self.results_exporter is not None:
            self.results_exporter.gui_instance = gui_instance

    def enqueue_entry_telemetry(self, event: dict) -> None:
        try:
            self.entry_telemetry_queue.put_nowait(dict(event))
        except queue.Full:
            self.entry_telemetry_dropped += 1
            if self.entry_telemetry_dropped == 1 or self.entry_telemetry_dropped % 100 == 0:
                logger.warning(
                    "[ENTRY_ANALYSIS_DROP] reason=queue_full | dropped=%d | maxsize=%d",
                    self.entry_telemetry_dropped,
                    self.entry_telemetry_queue.maxsize,
                )

    def enqueue_executed_entry_telemetry(self, position_id: str, executed_qty: int) -> None:
        event = self.strategy.pop_pending_entry_analysis_event(
            position_id=position_id,
            executed_qty=int(executed_qty),
        )
        if event is None:
            logger.error(
                "[ENTRY_ANALYSIS_MISSING] position=%s | executed_qty=%s",
                position_id,
                executed_qty,
            )
            return
        self.enqueue_entry_telemetry(event)

    def _entry_telemetry_writer(self) -> None:
        while not self._entry_telemetry_stop.is_set() or not self.entry_telemetry_queue.empty():
            try:
                event = self.entry_telemetry_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                # ENTRY_ANALYSIS is an exact machine-readable audit record.
                # Preserve the original runtime float values; display rounding
                # belongs only in downstream reports or human-readable logs.
                logger.info(
                    "[ENTRY_ANALYSIS] %s",
                    json.dumps(event, sort_keys=True, separators=(",", ":"), default=str),
                )
                self.entry_telemetry_written += 1
            finally:
                self.entry_telemetry_queue.task_done()

    def flush_entry_telemetry(self, timeout_seconds: float = 5.0) -> None:
        if self._entry_telemetry_flushed:
            return

        self._entry_telemetry_stop.set()
        self._entry_telemetry_thread.join(timeout=float(timeout_seconds))
        self._entry_telemetry_flushed = True

        if self.entry_telemetry_queue.empty():
            logger.info(
                "[ENTRY_ANALYSIS_SUMMARY] written=%d | dropped=%d",
                self.entry_telemetry_written,
                self.entry_telemetry_dropped,
            )
        else:
            logger.warning(
                "[ENTRY_ANALYSIS_FLUSH_INCOMPLETE] remaining=%d | written=%d | dropped=%d",
                self.entry_telemetry_queue.qsize(),
                self.entry_telemetry_written,
                self.entry_telemetry_dropped,
            )

    def _generate_performance_report(self):
        """Generate and display baseline performance report if instrumentation enabled."""
        if not hasattr(self.strategy, 'instrumentation_enabled') or not self.strategy.instrumentation_enabled:
            return
        
        logger = logging.getLogger(__name__)
        try:
            report = self.strategy.instrumentor.get_baseline_report()
            if 'error' in report:
                logger.warning(f"Performance report error: {report.get('error')}")
                return
            
            logger.info("=" * 80)
            logger.info("📊 PHASE 1 BASELINE PERFORMANCE REPORT")
            logger.info("=" * 80)
            
            # Display summary
            latency = report.get('latency_summary', {})
            window = report.get('measurement_window', {})
            logger.info(f"Total Ticks: {window.get('total_ticks', 0)}")
            logger.info(f"Avg Tick Latency: {latency.get('avg_tick_ms', 0):.3f}ms")
            logger.info(f"Min Tick Latency: {latency.get('min_tick_ms', 0):.3f}ms")
            logger.info(f"Max Tick Latency: {latency.get('max_tick_ms', 0):.3f}ms")
            
            # Calculate P95/P99 from tick metrics if available
            if hasattr(self.strategy.instrumentor, 'tick_metrics') and self.strategy.instrumentor.tick_metrics:
                total_times = sorted([m.total_ms for m in self.strategy.instrumentor.tick_metrics])
                if total_times:
                    p95_idx = int(len(total_times) * 0.95)
                    p99_idx = int(len(total_times) * 0.99)
                    logger.info(f"P95 Latency: {total_times[p95_idx]:.3f}ms")
                    logger.info(f"P99 Latency: {total_times[p99_idx]:.3f}ms")
            
            # Display component breakdown
            breakdown = report.get('component_breakdown', {})
            if breakdown:
                logger.info("\nComponent Breakdown:")
                for name, stats in sorted(breakdown.items(), key=lambda x: x[1].get('percent_of_total', 0), reverse=True)[:10]:
                    logger.info(f"  {name}: {stats.get('avg_time_ms', 0):.3f}ms avg ({stats.get('percent_of_total', 0):.1f}%)")
            
            # Display logging-specific recommendations
            recommendations = report.get('recommendations', [])
            for rec in recommendations:
                if rec.get('name') == 'Async Logging':
                    logger.info("\n" + "=" * 80)
                    logger.info("🔍 LOGGING OVERHEAD ANALYSIS")
                    logger.info("=" * 80)
                    logger.info(f"Recommendation: {rec.get('reason', 'N/A')}")
                    logger.info(f"Priority: {rec.get('priority', 'N/A')}")
                    logger.info(f"Implement Async Logging: {rec.get('implement', False)}")
                    if 'logging_overhead_pct' in rec:
                        logger.info(f"Logging Overhead: {rec['logging_overhead_pct']:.1f}%")
                    if 'p99_logging_ms' in rec:
                        logger.info(f"P99 Logging Latency: {rec['p99_logging_ms']:.2f}ms")
                    logger.info("=" * 80)
            
            # Save detailed metrics CSV
            try:
                import os
                stamp_source = self.last_processed_time or self._run_start_time
                if stamp_source is None:
                    raise ValueError("Performance export requires explicit event time")
                filename = (
                    "baseline_metrics_"
                    f"{stamp_source.strftime('%Y%m%d_%H%M%S')}.csv"
                )
                cloud_metrics_dir = artifact_output_directory(
                    "performance_metrics"
                )
                if cloud_metrics_dir is not None:
                    final_path = unique_final_path(cloud_metrics_dir, filename)
                    working_path = pending_path(final_path)
                    self.strategy.instrumentor.save_detailed_metrics(
                        str(working_path)
                    )
                    os.replace(working_path, final_path)
                    csv_path = str(final_path)
                else:
                    csv_path = str(
                        RUNTIME_DATA_DIR / "Documentation" / filename
                    )
                    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
                    self.strategy.instrumentor.save_detailed_metrics(csv_path)
                logger.info(f"📁 Detailed metrics saved to: {csv_path}")
            except Exception as e:
                logger.warning(f"Failed to save detailed metrics: {e}")
        except Exception as e:
            logger.error(f"Failed to generate performance report: {e}", exc_info=True)

    def _log_export_trade_summary(self, stage: str) -> None:
        """
        Emit final trade counts immediately before export/finalization.
        """
        try:
            completed = getattr(self.position_manager, "completed_trades", []) or []
            total_trades = len(completed)
        except Exception:
            total_trades = -1

        logger.info(
            "[EXPORT SUMMARY] stage=%s | real_completed_trades=%d | active_position_id=%s",
            stage,
            total_trades,
            self.active_position_id,
        )

    def stop(self, reason: str = "Manual Session Exit") -> bool:
        """Enqueue a graceful stop; only the engine thread mutates state."""
        if self._shutdown_complete.is_set():
            return False
        self._engine_events.put(
            OperatorEngineEvent(
                command="STOP",
                reason=str(reason),
            )
        )
        logger.info(
            "[SESSION EXIT] stop command queued | reason=%s",
            reason,
        )
        return True

    def wait_until_stopped(self, timeout: Optional[float] = None) -> bool:
        """Wait for disconnect, telemetry flush, and workbook finalization."""
        return self._shutdown_complete.wait(timeout=timeout)

    def start(
        self,
        run_once: bool = False,
        result_box: Any = None,
        performance_callback: Any = None,
    ) -> None:
        """Run the one authoritative trading-engine event loop."""
        self.executor.preflight()
        self._engine_thread_id = threading.get_ident()
        self._shutdown_requested = False
        self._shutdown_reason = ""
        self._shutdown_detail = ""
        self._shutdown_trigger_time = None
        self._shutdown_complete.clear()
        self._finalization_started = False
        self.last_export_path = None
        self.finalization_errors.clear()
        self._stop_after_flatten = False
        self.is_running = True
        self.performance_callback = performance_callback
        self.nan_streak = 0
        self.nan_threshold = self.config['strategy']['nan_streak_threshold']
        self.nan_recovery_threshold = self.config['strategy']['nan_recovery_threshold']
        self.consecutive_valid_ticks = 0
        self.result_box = result_box
        self.run_once = run_once
        try:
            if self.config["run_profile"] in {"STREAM_LIVE", "STREAM_PAPER"}:
                recovery_now = runtime_now()
                self._last_runtime_now = recovery_now
                recovery = self.position_manager.initialize_recovery(
                    recovery_now
                )
                self._reconcile_recovery(recovery)

            self.source.on_tick_callback = self._enqueue_raw_tick_event
            self.source.on_connection_event = self._enqueue_connection_event
            if self.config["data_source"]["kind"] == "FILE":
                self.source.connect()
            else:
                connection_now = runtime_now()
                self._last_runtime_now = connection_now
                self.source.connect(connection_now)
                if self.config["run_profile"] == "STREAM_LIVE":
                    self.capital.bind_connection(
                        self.source.get_account_connection()
                    )
                    self._refresh_live_account_health(
                        connection_now,
                        force_reconciliation=True,
                    )
            logger.info(
                "Trading session started with one authoritative engine loop"
            )
            self._run_engine_loop()
        finally:
            self._finalize_session()
    
    def _run_polling_loop(
        self,
        run_once: bool,
        result_box: Any,
        performance_callback: Any,
    ) -> None:
        """Original polling-based trading loop (backwards compatible)"""
        raise RuntimeError(
            "Legacy polling workflow is disabled; use the authoritative engine loop"
        )
        logger = logging.getLogger(__name__)
        nan_streak = 0
        nan_threshold = self.nan_threshold
        nan_recovery_threshold = self.nan_recovery_threshold
        consecutive_valid_ticks = 0
        tick_count = 0
        
        try:
            while self.is_running:
                # STEP 1: Get individual tick (no bar aggregation)
                tick = self.source.get_next_tick()
                if not tick:
                    # Check if file simulation is complete
                    if hasattr(self.source, 'file_simulator') and self.source.file_simulator:
                        if hasattr(self.source.file_simulator, 'completed') and self.source.file_simulator.completed:
                            logger.info("File simulation completed - ending trading session")
                            break
                    
                    # Intelligent sleep based on data source
                    if hasattr(self.source, 'streaming_mode') and self.source.streaming_mode:
                        # WebSocket mode: shorter sleep as ticks arrive asynchronously
                        time.sleep(0.05)  # 50ms for WebSocket
                        # Debug: Log every 200 empty tick cycles but throttle to max once per 30 seconds
                        if tick_count % 200 == 0:
                            current_time = time.time()
                            # Initialize _last_no_tick_log if not present
                            if not hasattr(self, '_last_no_tick_log'):
                                self._last_no_tick_log = current_time
                            # Log if enough time has passed since last log
                            if (current_time - self._last_no_tick_log) >= 30:
                                logger.info(f"[DEBUG] WebSocket active but no ticks received (cycle {tick_count})")
                                self._last_no_tick_log = current_time
                    else:
                        # Polling mode: longer sleep to respect rate limits
                        time.sleep(1.0)   # 1 second for polling
                    continue
                
                # Check stop condition more frequently during processing
                if not self.is_running:
                    logger.info("Stop requested during tick processing")
                    break
                
                # GUI responsiveness: Brief yield every 100 ticks to keep GUI responsive
                tick_count += 1
                # Heartbeat and no-tick threshold check
                if hasattr(self.source, 'heartbeat'):
                    heartbeat_now = self._last_runtime_now
                    if heartbeat_now is None:
                        raise ValueError("Legacy polling heartbeat has no engine time")
                    self.source.heartbeat(heartbeat_now)
                if tick_count % 500 == 0:
                    time.sleep(0.001)  # Minimal yield to allow GUI updates
                    # Heartbeat logging every 100 ticks
                    logger.info(f"[HEARTBEAT] Trading loop active - tick count: {tick_count}, position: {self.active_position_id is not None}")
                    # Check stop condition during GUI yield
                    if not self.is_running:
                        logger.info("Stop requested during GUI yield - exiting immediately")
                        break

                
                raw_tick = self._build_raw_tick(
                    tick,
                    tick.get("symbol", self.config["instrument"]["symbol"]),
                )
                now = raw_tick.get('exchange_timestamp') or raw_tick.get('ingest_ts')
                if now is None:
                    raise ValueError("Legacy polling tick is missing explicit time")
                self.last_processed_time = now  # Update tracker
                
                # STEP 2: Session end enforcement (before processing)
                if hasattr(self.strategy, "should_exit_for_session"):
                    should_exit, exit_reason = self.strategy.should_exit_for_session(now)
                    if should_exit:
                        self.close_position("Session End", timestamp=now)
                        logger.info(f"🛑 Session ended - stopping trading: {exit_reason}")
                        logger.info("All positions flattened (if any).")
                        break
                
                # Check for loss limit approval dialog
                if self.strategy.session_loss_limit_enabled:
                    self.show_loss_limit_dialog()
                
                # STEP 3: TRUE TICK-BY-TICK PROCESSING - Use on_tick() directly
                try:
                    self._process_raw_tick(
                        raw_tick,
                        raw_tick["symbol"],
                        observed_at=None,
                    )
                    
                    # Reset NaN streak on successful processing
                    nan_streak = 0
                    consecutive_valid_ticks += 1
                    
                except Exception as e:
                    # NaN threshold implementation
                    nan_streak += 1
                    consecutive_valid_ticks = 0
                    logger.warning(f"Tick processing failed (streak: {nan_streak}/{nan_threshold}): {e}")
                    
                    if nan_streak >= nan_threshold:
                        logger.error(f"NaN streak threshold ({nan_threshold}) exceeded. Stopping trading.")
                        self.close_position("NaN Threshold Exceeded")
                        break
                    continue
                
                # Check stop condition before position processing
                if not self.is_running:
                    logger.info("Stop requested before position processing - exiting")
                    break
                
                # STEP 6: Check for single-run mode
                if run_once:
                    self.is_running = False
        except KeyboardInterrupt:
            logger.info("Forward test interrupted by user.")
            self.close_position("Keyboard Interrupt")
        except Exception as e:
            logger.exception(f"Error in trading loop: {e}")
            self.close_position("Error Occurred")
        finally:
            self.source.disconnect()
            logger.info("Session ended, data connection closed.")
            
            # Phase 1: Generate baseline performance report if instrumentation enabled
            self._generate_performance_report()

            self.flush_entry_telemetry(timeout_seconds=5.0)
            
            # Finalize and export results automatically
            self._log_export_trade_summary(stage="run_finally_pre_export")
            if self.results_exporter is not None:
                if self.last_processed_time is None:
                    raise ValueError("Cannot finalize results without processed event time")
                self.results_exporter.finalize(self.last_processed_time)
            if not self.skip_excel_export:
                try:
                    filename = self.results_exporter.export_to_excel()
                    logger.info(f"Forward test results automatically exported to: {filename}")
                except Exception as e:
                    logger.error(f"Failed to export results: {e}")
            else:
                logger.info("Excel export skipped because skip_excel_export=True")

    
    def _run_callback_loop(self) -> None:
        """Wind-style callback-driven trading loop (high performance)
        
        LIVE WEBSTREAM (PRIMARY): Ticks processed via _on_tick_direct callback
        FILE SIMULATION (TESTING): Delegates to separate simulation loop
        
        Expected performance: ~50ms latency (vs ~70ms with polling)
        """
        raise RuntimeError(
            "Legacy callback workflow is disabled; use the authoritative engine loop"
        )
        logger = logging.getLogger(__name__)
        
        # CRITICAL: Check if file simulation (completely separate workflow)
        if hasattr(self.source, 'file_simulator') and self.source.file_simulator:
            logger.info("📁 File simulation detected - using dedicated simulation loop")
            self._run_file_simulation_callback_mode()
            return
        
        # LIVE WEBSTREAM CALLBACK LOOP (SACROSANCT - NO SIMULATION INTERFERENCE)
        logger.info("🔥 Callback mode active - ticks processed directly as they arrive")
        
        # Check if WebSocket is available
        has_websocket = hasattr(self.source, 'streaming_mode') and self.source.streaming_mode
        
        try:
            while self.is_running:
                # If no WebSocket, manually poll and trigger callback
                if not has_websocket:
                    tick = self.source.get_next_tick()
                    if tick:
                        symbol = self.config['instrument']['symbol']
                        self._on_tick_direct(tick, symbol)
                    else:
                        time.sleep(0.1)  # Brief sleep when no tick available
                
                # Heartbeat logging and no-tick threshold check
                self.tick_count += 1
                if hasattr(self.source, 'heartbeat'):
                    heartbeat_now = self._last_runtime_now
                    if heartbeat_now is None:
                        raise ValueError("Legacy callback heartbeat has no engine time")
                    self.source.heartbeat(heartbeat_now)
                if self.tick_count % 100 == 0:
                    last_price = self.source.get_last_price()
                    price_str = f"{last_price:.2f}" if last_price > 0 else "N/A"
                    logger.info(f"[HEARTBEAT] Callback mode - {self.tick_count} cycles, position: {self.active_position_id is not None}, price: {price_str}")
                
                # Update GUI performance display
                if self.performance_callback and self.tick_count % 50 == 0:
                    try:
                        self.performance_callback(self)
                    except Exception as e:
                        logger.warning(f"Performance callback error: {e}")
                
                # Check for session end (use tick timestamp when available)
                if hasattr(self.strategy, "should_exit_for_session"):
                    # For live trading, tick timestamp = system time anyway
                    # For file simulation, this method delegates to _run_file_simulation_callback_mode
                    check_time = self._last_runtime_now
                    if check_time is None:
                        raise ValueError("Legacy callback loop has no engine time")
                    should_exit, exit_reason = self.strategy.should_exit_for_session(check_time)
                    if should_exit:
                        self.close_position("Session End", timestamp=check_time)
                        logger.info(f"🛑 Session ended - stopping trading: {exit_reason}")
                        logger.info("All positions flattened (if any).")
                        break
                
                # Check for single-run mode
                if self.run_once and self.tick_count > 100:
                    logger.info("Single-run mode - exiting after initial processing")
                    self.is_running = False
                
                # Minimal sleep - just for heartbeat (ticks arrive via callback)
                time.sleep(0.1)  # 100ms heartbeat interval
                
        except KeyboardInterrupt:
            logger.info("Callback mode interrupted by user")
            self.close_position("Keyboard Interrupt")
        except Exception as e:
            logger.exception(f"Error in callback loop: {e}")
            self.close_position("Error Occurred")
        finally:
            self.source.disconnect()
            logger.info("Callback mode session ended, data connection closed.")
            
            # Finalize and export results
            self._log_export_trade_summary(stage="run_finally_pre_export")
            if self.results_exporter is not None:
                end_time = self._last_runtime_now or self.last_processed_time
                if end_time is None:
                    raise ValueError("Cannot finalize results without engine time")
                self.results_exporter.finalize(end_time)
                        
            if not self.skip_excel_export:
                try:
                    filename = self.results_exporter.export_to_excel()
                    logger.info(f"Forward test results automatically exported to: {filename}")
                except Exception as e:
                    logger.error(f"Failed to export results: {e}")
            else:
                    logger.info("Excel export skipped because skip_excel_export=True")



    
    def _run_file_simulation_callback_mode(self) -> None:
        """Dedicated file simulation loop for callback mode testing
        
        ISOLATED from live WebStream workflow - zero interference.
        Polls data simulator and processes ticks to test callback logic.
        """
        raise RuntimeError(
            "Legacy file-callback workflow is disabled; use the authoritative engine loop"
        )
        logger = logging.getLogger(__name__)
        logger.info("📁 File simulation callback mode - testing callback logic with file data")
        
        try:
            while self.is_running:
                # Poll data simulator for next tick
                tick = self.source.get_next_tick()
                
                if tick:
                    # CRITICAL: Session end check using tick timestamp (not system time)
                    if hasattr(self.strategy, "should_exit_for_session"):
                        # Use tick timestamp for session check (file simulation)
                        check_time = tick.get('timestamp')
                        if check_time is None:
                            raise ValueError("FILE_PAPER tick is missing input timestamp")
                        self.last_processed_time = check_time
                        should_exit, exit_reason = self.strategy.should_exit_for_session(check_time)
                        if should_exit:
                            self.close_position("Session End", timestamp=check_time)
                            logger.info(f"🛑 Session ended - stopping trading: {exit_reason}")
                            logger.info("All positions flattened (if any).")
                            break
                    
                    # Process tick through callback handler (testing callback logic)
                    self._on_tick_direct(tick, "FILE_SIM")
                    self.tick_count += 1
                    
                    # Periodic progress logging
                    if self.tick_count % 1000 == 0:
                        logger.info(f"[FILE SIM] Processed {self.tick_count} ticks, position: {self.active_position_id is not None}")
                    
                    # Update GUI performance display
                    if self.performance_callback and self.tick_count % 50 == 0:
                        try:
                            self.performance_callback(self)
                        except Exception as e:
                            logger.warning(f"Performance callback error: {e}")
                    
                    # CRITICAL: Yield to GUI thread to prevent freezing
                    # Small sleep simulates realistic tick timing and allows GUI updates
                    time.sleep(0.001)  # 1ms delay = ~1000 ticks/sec max
                else:
                    # Simulation complete
                    logger.info("📋 File simulation completed - all data processed")
                    break
                
                # Check for single-run mode
                if self.run_once and self.tick_count > 100:
                    logger.info("Single-run mode - exiting after initial processing")
                    self.is_running = False
                    break
                
        except KeyboardInterrupt:
            logger.info("File simulation interrupted by user")
            self.close_position("Keyboard Interrupt")
        except Exception as e:
            logger.exception(f"Error in file simulation callback loop: {e}")
            self.close_position("Error Occurred")
        finally:
            # self.source.disconnect() is called in stop() or at the end of the main loop.
            logger.info("File simulation session ended")
            
            # Phase 1: Generate baseline performance report if instrumentation enabled
            self._generate_performance_report()

            self.flush_entry_telemetry(timeout_seconds=5.0)
            
            # Finalize and export results
            try:
                self._log_export_trade_summary(stage="file_sim_callback_finally_pre_export")
                filename = self.results_exporter.export_to_excel()
                logger.info(f"Forward test results automatically exported to: {filename}")
            except Exception as e:
                logger.error(f"Failed to export results: {e}")
    
    def _on_tick_direct(
        self,
        tick: Dict[str, Any],
        symbol: str,
    ) -> None:
        """Copy a transport tick into the authoritative engine event queue."""
        self._enqueue_raw_tick_event(tick, symbol)
        return

        logger = logging.getLogger(__name__)
        
        try:
            # Phase 1.5: Start trader measurement
            global _pre_convergence_instrumentor
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.start_trader_tick()
            
            # Track actual tick count (separate from heartbeat)
            if not hasattr(self, '_callback_tick_count'):
                self._callback_tick_count = 0
                logger.info("🔧 [CALLBACK] Initialized _callback_tick_count counter")
            
            self._callback_tick_count += 1
            
            # Log FIRST tick and every 100 ticks to verify callback is receiving ticks
            if self._callback_tick_count == 1 or self._callback_tick_count % 100 == 0:
                logger.info(
                    f"🔍 [CALLBACK] Processing tick #{self._callback_tick_count}, "
                    f"price={tick.get('price', 'N/A')}, keys={list(tick.keys())}"
                )
            raw_tick = self._build_raw_tick(
                tick,
                symbol or tick.get("symbol", self.config["instrument"]["symbol"]),
            )
            now = raw_tick.get("exchange_timestamp") or raw_tick["ingest_ts"]
            self.last_processed_time = now  # Update tracker
            
            # Phase 1.5: Measure session checks
            if _pre_convergence_instrumentor:
                with _pre_convergence_instrumentor.measure_trader('session_check'):
                    # Session end check
                    if hasattr(self.strategy, "should_exit_for_session"):
                        should_exit, exit_reason = self.strategy.should_exit_for_session(now)
                        if should_exit:
                            self.close_position("Session End")
                            logger.info(f"🛑 Session ended - stopping trading: {exit_reason}")
                            logger.info("All positions flattened (if any).")
                            self.is_running = False  # Stop processing further ticks
                            _pre_convergence_instrumentor.end_trader_tick()
                            return
                    
                    # Check for loss limit approval dialog
                    if self.strategy.session_loss_limit_enabled:
                        self.show_loss_limit_dialog()
            else:
                # Session end check
                if hasattr(self.strategy, "should_exit_for_session"):
                    should_exit, exit_reason = self.strategy.should_exit_for_session(now)
                    if should_exit:
                        self.close_position("Session End")
                        logger.info(f"🛑 Session ended - stopping trading: {exit_reason}")
                        logger.info("All positions flattened (if any).")
                        self.is_running = False  # Stop processing further ticks
                        return
                
                # Check for loss limit approval dialog
                if self.strategy.session_loss_limit_enabled:
                    self.show_loss_limit_dialog()
            
            # Phase 1.5: Measure signal handling preparation
            if _pre_convergence_instrumentor:
                with _pre_convergence_instrumentor.measure_trader('signal_prep'):
                    # Log strategy call
                    if self._callback_tick_count == 1 or self._callback_tick_count % 300 == 0:
                        logger.info(f"📊 [CALLBACK] Calling strategy.on_tick() for tick #{self._callback_tick_count}")
            else:
                # Log strategy call
                if self._callback_tick_count == 1 or self._callback_tick_count % 300 == 0:
                    logger.info(f"📊 [CALLBACK] Calling strategy.on_tick() for tick #{self._callback_tick_count}")
            
            # Process tick through strategy (KEEP MEASURING - this is part of pre-convergence)
            try:
                # Phase 1.5: Measure strategy call overhead (NOT strategy internals)
                if _pre_convergence_instrumentor:
                    with _pre_convergence_instrumentor.measure_trader('strategy_call'):
                        self._process_raw_tick(
                            raw_tick,
                            raw_tick["symbol"],
                            observed_at=None,
                        )
                else:
                    self._process_raw_tick(
                        raw_tick,
                        raw_tick["symbol"],
                        observed_at=None,
                    )
                
                # Reset NaN streak on success
                self.nan_streak = 0
                self.consecutive_valid_ticks += 1
                
            except Exception as e:
                # NaN threshold implementation
                self.nan_streak += 1
                self.consecutive_valid_ticks = 0
                logger.warning(f"Tick processing failed (streak: {self.nan_streak}/{self.nan_threshold}): {e}")
                
                if self.nan_streak >= self.nan_threshold:
                    logger.error(f"NaN streak threshold ({self.nan_threshold}) exceeded. Stopping trading.")
                    self.close_position("NaN Threshold Exceeded")
                    self.is_running = False
                
                # Phase 1.5: End trader measurement on error
                if _pre_convergence_instrumentor:
                    _pre_convergence_instrumentor.end_trader_tick()
                return
            
            # Phase 1.5: End trader measurement (normal completion)
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.end_trader_tick()
                    
        except Exception as e:
            logger.error(f"Error in direct callback handler: {e}")
            logger.exception("Direct callback exception details:")
            
            # End trader measurement on exception too
            if _pre_convergence_instrumentor:
                _pre_convergence_instrumentor.end_trader_tick()

    def close_position(
        self,
        reason: str = "Manual",
        timestamp: Optional[datetime] = None,
    ) -> bool:
        if threading.get_ident() != self._engine_thread_id:
            raise RuntimeError(
                "External threads must use request_flatten(); "
                "only the engine thread may close positions"
            )
        position_id = self.active_position_id
        if not position_id or position_id not in self.position_manager.positions:
            return False

        health = self.feed_health_monitor.get_snapshot()
        trusted_tick = self._last_classified_tick
        if (
            not health.price_exit_allowed
            or trusted_tick is None
            or trusted_tick.price is None
            or trusted_tick.exchange_ts is None
            or trusted_tick.connection_generation
            != health.connection_generation
        ):
            self.position_manager.arm_pending_exit_all(reason)
            logger.critical(
                "Close armed but not priced: reason=%s | health=%s",
                reason,
                health.entry_reason,
            )
            return False

        close_timestamp = trusted_tick.exchange_ts
        if timestamp is not None and timestamp != close_timestamp:
            logger.info(
                "Close trigger time recorded separately from trusted price time: "
                "trigger=%s | price_time=%s",
                timestamp,
                close_timestamp,
            )
        closed = self.position_manager.close_position_full(
            position_id,
            float(trusted_tick.price),
            close_timestamp,
            reason,
            trusted_tick.ingest_ts,
        )
        if not closed:
            return False

        logger.info(
            "[SIM] Position closed at %.2f for reason: %s",
            trusted_tick.price,
            reason,
        )
        self.active_position_id = None
        try:
            self.strategy.on_position_closed(position_id, reason)
        except Exception as exc:
            logger.warning(
                "Strategy close notification failed after position %s "
                "was flattened: %s",
                position_id,
                exc,
            )

        if self.performance_callback:
            try:
                self.performance_callback(self)
            except Exception as exc:
                logger.warning(
                    "Failed to update performance callback: %s",
                    exc,
                )
        return True

    def show_loss_limit_dialog(self) -> None:
        """Resolve a session-loss-limit decision safely in GUI or headless mode."""
        if not self.strategy.session_loss_limit_enabled:
            return
        
        # Only show once per trigger
        if not (self.strategy.loss_limit_blocked and not self.loss_limit_approval_given):
            return
        
        # Get current loss and limit
        session_loss = abs(self.strategy.position_manager.daily_pnl)
        limit = self.strategy.session_loss_limit
        
        message = (
            f"Session Loss Limit Triggered\n\n"
            f"Current Loss: {session_loss:,.2f}\n"
            f"Limit: {limit:,.2f}\n\n"
            f"Continue trading?"
        )

        headless = os.environ.get("MYQUANT_HEADLESS", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if headless:
            logger.critical(
                "Session loss limit reached in headless mode; "
                "blocking new activity and requesting flatten. loss=%.2f limit=%.2f",
                session_loss,
                limit,
            )
            self._stop_after_flatten = True
            if self.active_position_id:
                self.request_flatten("Session Loss Limit")
            else:
                self.is_running = False
            return

        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            result = messagebox.askyesno("Loss Limit Exceeded", message)
            root.destroy()
        except Exception as exc:
            logger.critical(
                "Loss-limit approval UI is unavailable; requesting safe flatten: %s",
                exc,
            )
            self._stop_after_flatten = True
            if self.active_position_id:
                self.request_flatten("Session Loss Limit UI Unavailable")
            else:
                self.is_running = False
            return
        
        if result:  # Continue
            logger.info(f"User approved trading despite loss limit. Loss: {session_loss:,.2f}")
            self.loss_limit_approval_given = True
        else:  # Stop
            logger.info(f"User stopped session due to loss limit. Loss: {session_loss:,.2f}")
            self._stop_after_flatten = True
            if self.active_position_id:
                self.request_flatten("Session Loss Limit")
            else:
                self.is_running = False

    def _create_tick_row(
        self,
        tick: Mapping[str, Any],
        price: float,
        timestamp: datetime,
    ) -> pd.Series:
        """Create standardized tick row for position manager compatibility."""
        return pd.Series({
            'close': price,
            'high': price,
            'low': price,
            'open': price,
            'volume': tick.get('volume'),
            'timestamp': timestamp
        })
    
    def _update_result_box(self, result_box, message: str):
        """Update result box with thread-safe GUI operations."""
        if result_box:
            try:
                result_box.config(state="normal")
                result_box.insert("end", f"{message}\n")
                result_box.see("end")
                result_box.config(state="disabled")
            except Exception as e:
                # GUI updates can fail in threading context
                logging.getLogger(__name__).warning(f"Result box update failed: {e}")

if __name__ == "__main__":
    import argparse
    import logging
    from myQuant.live.runtime_composition import (
        PRODUCTION_FACTORIES,
        build_runtime_components,
    )
    from myQuant.utils.config_helper import (
        RunProfile,
        create_config_from_defaults,
        validate_and_freeze_config,
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Unified Forward Test Runner (Paper Trading)")
    parser.add_argument(
        "--profile",
        required=True,
        choices=[profile.value for profile in RunProfile],
    )
    args = parser.parse_args()

    raw_config = create_config_from_defaults(RunProfile(args.profile))
    frozen = validate_and_freeze_config(raw_config)
    runtime_components = build_runtime_components(
        frozen,
        PRODUCTION_FACTORIES,
    )
    bot = LiveTrader(frozen, runtime_components)
    bot.start()
