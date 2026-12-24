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
from collections import deque
import math
import pandas as pd
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Dict, Mapping, Optional, Union
from types import MappingProxyType
from myQuant.core.position_manager import PositionManager, RecoveryOutcome
from myQuant.core.apple_observations import AppleObservation
from myQuant.core.zone_observation import paper_observer
from myQuant.core.events import WorkingEntryCheck
from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.tick_gate import (
    ClassifiedTick,
    FeedHealthSnapshot,
    TickClassifier,
)
from myQuant.live.feed_health_monitor import FeedHealthMonitor
from myQuant.live.forward_test_results import ForwardTestResults
from myQuant.live.session_log_capture import SessionLogCapture
from myQuant.live.rules_sheet import capture_enabled_rules
from myQuant.live.runtime_composition import RuntimeComponents
from myQuant.live.execution_contract import (
    AccountObservation, OptionContract, OrderKind, OrderObservation, OrderRequest, OrderStatus, Side, decimal_value,
)
from myQuant.live.paper_executor import PaperExecutor
from myQuant.live.angel_policy import IST
from myQuant.live.profiles.stream_live import BrokerAccountView, BrokerExecutorNotEnabled
from myQuant.live.broker_order_updates import BrokerUpdateEvent
from myQuant.live.broker_execution_reconciliation import apply_broker_executions
from myQuant.live.execution_journal import JournalError
from myQuant.live.execution_updates import ExecutionReconciliationRequired
from myQuant.live.live_bid import LiveBid
from myQuant.live.live_exit_history import publish_confirmed_exit_history
from myQuant.live.live_entry_protection import (
    FlattenCancelDispatchResult, LiveEntryProtection, ProtectiveSellDispatchResult,
)
from myQuant.live.live_risk import LiveRisk
from myQuant.utils.clock import now as runtime_now, to_market_time, trading_date
from myQuant.utils.cloud_artifacts import (
    artifact_output_directory,
    pending_path,
    unique_final_path,
)
from myQuant.utils.logger import format_lifecycle_banner
from myQuant.utils.performance_metrics import PreConvergenceInstrumentor
from myQuant.utils.time_utils import session_exit_cutoff
from myQuant.config.defaults import RUNTIME_DATA_DIR

# Module-level logger
logger = logging.getLogger(__name__)

PAPER_RECOVERY_BLOCKER = "Paper position ownership is unresolved"

# Phase 1.5: Pre-convergence instrumentation
_pre_convergence_instrumentor = None


@dataclass(frozen=True)
class RawTickEngineEvent:
    raw_tick: Mapping[str, Any]
    symbol: str
    transport_timing_ns: Optional[tuple[int, int]] = None


@dataclass(frozen=True)
class ConnectionEngineEvent:
    status: str
    connection_generation: int
    message: str = ""


@dataclass(frozen=True)
class BrokerAccountStatus:
    """The engine's published account observation and execution readiness."""
    revision: int = -1
    observation: BrokerAccountView | None = None
    last_verified: BrokerAccountView | None = None
    blocker: str | None = 'Broker account state is unavailable'

    @property
    def execution_view(self) -> BrokerAccountView | None:
        return self.observation if self.blocker is None else None

    def summary(self) -> dict:
        """Return operator-safe broker facts with their verification status."""
        view = self.observation or self.last_verified
        return {
            'revision': self.revision,
            'observed_at': None if view is None else view.as_of.isoformat(),
            'current': self.observation is not None,
            'verified': self.execution_view is not None,
            'blocker': self.blocker,
            'positions': None if view is None else [
                {'symbol': row.symbol, 'exchange': row.exchange, 'product': row.product,
                 'net_quantity': row.net_quantity}
                for row in view.positions if row.net_quantity
            ],
            'working_orders': None if view is None else [
                {'order_id': row.order_id, 'status': row.status, 'symbol': row.symbol}
                for row in view.orders if not row.terminal
            ],
        }


@dataclass(frozen=True)
class OperatorEngineEvent:
    command: str
    reason: str
    amount: Optional[float] = None
    request_id: str = ""
    trading_date: str = ""


@dataclass
class PaperWorkingOrder:
    order_id: Optional[str]
    position_id: Optional[str]
    stop_distance: Optional[float]
    early_failure_context: Optional[Dict[str, Any]]
    on_first_fill: Optional[Callable[[str], None]]
    exit_all: bool
    last_attempt_tick: Optional[int] = None
    last_attempt_at: Optional[datetime] = None
    entry_request: Optional[OrderRequest] = None
    exit_request: Optional[OrderRequest] = None
    entry_decision_id: Optional[str] = None
    submission_attempted: bool = False
    previous_entry_time: Optional[datetime] = None
    entry_cancel_reason: Optional[str] = None
    entry_cancel_attempted: bool = False
    entry_amendment_price: Optional[Decimal] = None


@dataclass(frozen=True)
class PaperEntryObservationEngineEvent:
    intent_id: str
    order: OrderObservation


@dataclass(frozen=True)
class PaperExitObservationEngineEvent:
    intent_id: str
    order: OrderObservation


EngineEvent = Union[
    RawTickEngineEvent,
    ConnectionEngineEvent,
    OperatorEngineEvent,
    BrokerUpdateEvent,
    ProtectiveSellDispatchResult,
    FlattenCancelDispatchResult,
    PaperEntryObservationEngineEvent,
    PaperExitObservationEngineEvent,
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
        *,
        paper_round_trip_contract: Optional[OptionContract] = None,
        paper_fill_quantity: Optional[Callable[[OrderObservation, Decimal, datetime], int]] = None,
        paper_buy_amend_price: Optional[Callable[[OrderObservation, ClassifiedTick], Optional[Decimal]]] = None,
        paper_buy_amend_ceiling_points: Optional[Decimal] = None,
        intent_journal=None,
        live_risk_contract: Optional[OptionContract] = None,
        results_output_dir: Optional[Path] = None,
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
        if intent_journal is not None:
            from myQuant.live.execution_journal import IntentJournal
            if not isinstance(intent_journal, IntentJournal) or intent_journal.state['run_profile'] != config['run_profile']:
                raise ValueError('Execution journal must match the run profile')
            if config['run_profile'] == 'FILE_PAPER' and paper_round_trip_contract is None:
                raise ValueError('Journal paper tests require the explicit provider round trip')
        self.intent_journal = intent_journal
        self._journal_risk_restored = False
        if paper_round_trip_contract is not None and (
            config["run_profile"] != "FILE_PAPER"
            or not isinstance(components.executor, PaperExecutor)
            or not isinstance(paper_round_trip_contract, OptionContract)
        ):
            raise ValueError("The provider round trip requires FILE_PAPER and an explicit paper contract")
        if paper_fill_quantity is not None and (
            paper_round_trip_contract is None or not callable(paper_fill_quantity)
        ):
            raise ValueError("Paper fill scenarios require the explicit FILE_PAPER contract")
        if paper_buy_amend_price is not None and (
            paper_round_trip_contract is None or not callable(paper_buy_amend_price)
        ):
            raise ValueError("Paper BUY amendment scenarios require the explicit FILE_PAPER contract")
        if paper_buy_amend_ceiling_points is not None:
            if paper_round_trip_contract is None or paper_buy_amend_price is not None:
                raise ValueError("A BUY amendment ceiling requires the explicit FILE_PAPER route and its own price policy")
            paper_buy_amend_ceiling_points = decimal_value(
                paper_buy_amend_ceiling_points, 'paper BUY amendment ceiling in points',
            )
        self.config = config
        self._paper_round_trip_contract = paper_round_trip_contract
        self._paper_fill_quantity = paper_fill_quantity
        self._paper_buy_amend_price = paper_buy_amend_price
        self._paper_buy_amend_ceiling_points = paper_buy_amend_ceiling_points
        self._paper_working: Optional[PaperWorkingOrder] = None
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
            session = config['session']
            logger.info(
                "[SESSION TIMING] exit_cutoff=%s | session_end=%02d:%02d | buffer_minutes=%d | timezone=%s",
                session_exit_cutoff(session).strftime('%H:%M'), session['end_hour'], session['end_min'],
                session['end_buffer_minutes'], session['timezone'],
            )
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
        self._late_market_tick_generation: Optional[int] = None
        self._critical_health_announced = False
        self._stop_after_flatten = False
        # One persistent objective, shared by manual Flatten and Stop. A local
        # position disappearing is not proof that outstanding orders settled.
        self._flatten_reason: Optional[str] = None
        self._flatten_cancel_attempted: set[str] = set()
        self.completion_blockers: tuple[str, ...] = ()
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
        self._broker_state = BrokerAccountStatus()
        self._broker_read_retry_used = False
        self._broker_fill_wait_since = None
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
            # File replay has no broker boundary. Loading the WebSocket SDK
            # here would initiate public IP discovery in an offline study.
            if config["data_source"]["kind"] == "BROKER_STREAM":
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
        self._entry_diagnostic_written = 0
        self._entry_diagnostic_dropped = 0
        self._entry_diagnostic_failed = 0
        self._entry_execution_telemetry_failed = 0
        self._entry_diagnostic_pending = None
        self._entry_avoid_log_cache = {}
        self._f32 = paper_observer(config)
        # C2.1 keeps only references on the existing writer. Compare rules after replay.
        self.c21_audits = [] if config.get("gate_c21") else None
        self._entry_latency_samples = {}
        self._entry_latency_peaks = {}
        permission = getattr(self.strategy, "entry_permission_engine", None)
        if isinstance(permission, EmpiricalEntryPermission):
            permission.defer_rule_audit = True
        self._entry_telemetry_stop = threading.Event()
        self._entry_telemetry_thread = threading.Thread(
            target=self._entry_telemetry_writer,
            name="EntryTelemetryWriter",
            daemon=True,
        )
        
        # Pass frozen config directly to PositionManager with strategy callback
        self.position_manager = PositionManager(
            frozen_cfg=config,
            capital_provider=self.capital,
            strategy_callback=self.strategy.on_position_exit,
            contract_lot_size=contract_lot_size,
            paper_funds=self.executor.funds if paper_round_trip_contract is not None else None,
        )
        self._live_risk = None
        self._live_entry_protection = None
        if live_risk_contract is not None:
            self._attach_live_risk(live_risk_contract)
        self._entry_telemetry_thread.start()
        # Set position_manager reference in strategy for session loss limit checks
        self.strategy.position_manager = self.position_manager
        self.gui_notification_callback = None  # Will be set by GUI
        self._results_gui_instance = None
        
        if not dialog_text:
            logger.warning("ForwardTestResults initialized without configuration review text.")
        
        self._results_dialog_text = dialog_text
        self._results_customfilename = customfilename
        self._results_output_dir = results_output_dir
        self.results_exporter: Optional[ForwardTestResults] = None
        self._run_start_time: Optional[datetime] = None
        self._last_runtime_now: Optional[datetime] = None
        self.is_running = False
        self.active_position_id = None
        self.loss_limit_approval_given = False
        self._daily_risk_notification_key = None
        
        self.tick_count = 0
        self.last_price = None  # Track last seen price for heartbeat logging
        self.last_processed_time = None  # Track last processed tick time for accurate close timestamps
        self._last_no_tick_log = 0  # Initialize to 0 instead of None to prevent TypeError

    def _attach_live_risk(self, contract: OptionContract) -> None:
        from myQuant.live.websocket_stream import _resolve_feed_mode

        if self.config['run_profile'] != 'STREAM_LIVE' or self.intent_journal is None:
            raise ValueError('Live risk requires a live profile and journal')
        if _resolve_feed_mode(self.config['data_source']['feed_type']) != 3:
            raise ValueError('Live risk requires the Angel One SnapQuote subscription')
        if (not isinstance(contract, OptionContract)
                or contract != OptionContract.from_snapshot(
                    self.contract_snapshot, freeze_quantity=contract.freeze_quantity)):
            raise ValueError('Live risk contract must match the verified stream contract')
        self._live_risk = LiveRisk(self, contract)
        self._live_bid = LiveBid(contract, self.config['feed_health']['live_bid_max_age_sec'])
        self._live_capital_event = None

    def _attach_live_entry_protection(
        self, client, *, stop_limit_gap, buy_working_seconds=None, tp1_working_seconds=None,
        tp2_working_seconds=None, automatic_flatten=False, protective_price_floor=None,
        protective_modification_unavailable=None, protective_sell_worker=False, recheck_working_buy=False,
        trailing_and_cts=False, strategy_close=False,
    ) -> None:
        """Compose the reference path for offline tests or the GUI rehearsal."""
        from myQuant.live.rehearsal import RehearsalOrderClient

        rehearsal = isinstance(self.executor, RehearsalOrderClient)
        if (trailing_and_cts or strategy_close) and not isinstance(
                self.executor, BrokerExecutorNotEnabled):
            raise ValueError('Strategy exits require the locked offline reference')
        if getattr(self.intent_journal, 'allow_second_entry', False) and not isinstance(self.executor, BrokerExecutorNotEnabled):
            raise ValueError('Sequential BUYs require the locked offline reference')
        if getattr(self, '_live_risk', None) is None or not (
                isinstance(self.executor, BrokerExecutorNotEnabled)
                or (rehearsal and client is self.executor and protective_price_floor is None
                    and protective_modification_unavailable is None and not recheck_working_buy)):
            raise ValueError('Reference execution requires live risk and a locked or rehearsal executor')
        self._live_entry_protection = LiveEntryProtection(
            self, client, stop_limit_gap=stop_limit_gap, buy_working_seconds=buy_working_seconds,
            tp1_working_seconds=tp1_working_seconds, tp2_working_seconds=tp2_working_seconds,
            automatic_flatten=automatic_flatten,
            protective_price_floor=protective_price_floor,
            protective_modification_unavailable=protective_modification_unavailable,
            protective_sell_clock=(lambda: runtime_now()) if protective_sell_worker else None,
            recheck_working_buy=recheck_working_buy, trailing_and_cts=trailing_and_cts,
            strategy_close=strategy_close,
        )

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
        callback_ns = raw_tick.pop("websocket_callback_ns", None)
        frozen_raw_tick = _freeze_event_value(raw_tick)
        if not isinstance(frozen_raw_tick, Mapping):
            raise TypeError("Frozen raw tick must remain a mapping")
        self._engine_events.put(
            RawTickEngineEvent(
                raw_tick=frozen_raw_tick,
                symbol=str(raw_tick["symbol"]),
                transport_timing_ns=(callback_ns, time.perf_counter_ns())
                if type(callback_ns) is int else None,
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
                message=str(details.get("message") or ""),
            )
        )

    def _enqueue_broker_update(self, event: BrokerUpdateEvent) -> None:
        # Frozen observations only. Socket/REST threads never mutate strategy,
        # risk, journal, or engine completion state.
        self._engine_events.put(event)

    def _invalidate_live_view_if_needed(self, now: datetime) -> None:
        if self.config['run_profile'] != 'STREAM_LIVE':
            return
        status = self.broker_account_status(now)
        if status.observation is None:
            self.feed_health_monitor.record_reconciliation_observation(
                as_of=now, matched=False, reason=status.blocker)

    def _process_broker_update(self, event: BrokerUpdateEvent, now: datetime) -> None:
        if self.config['run_profile'] != 'STREAM_LIVE':
            raise RuntimeError('Broker account events cannot enter paper execution')
        if event.reason == 'BROKER_FUNDS_OBSERVED':
            if self.source.is_broker_connection_current(event.connection_epoch):
                if event.capital is not None:
                    self.feed_health_monitor.record_capital_observation(
                        as_of=event.capital.as_of, available_capital=event.capital.available_capital)
                elif event.capital_error:
                    self.feed_health_monitor.record_capital_observation(
                        as_of=event.at, available_capital=None, error='MARGIN_FETCH_FAILED')
                if getattr(self, '_live_risk', None) is not None:
                    self._live_capital_event = event if event.capital is not None else None
                    self._refresh_attached_live_risk(now)
            return
        previous = self._broker_state
        if event.revision <= previous.revision:
            return
        read_failed = event.reason == 'BROKER_ACCOUNT_READ_FAILED'
        confirmed = (event.account is not None
                     and getattr(self.source, 'broker_updates_active', False)
                     and self.source.is_broker_account_current(event.revision)
                     and event.account.as_of.astimezone(IST).date() == now.astimezone(IST).date()
                     and 0 <= (now - event.account.as_of).total_seconds()
                     <= float(self.config['feed_health']['max_reconciliation_staleness_sec']))
        if confirmed:
            execution_blocker = self._reconcile_live_executions(event)
            blocker = execution_blocker or event.account.trade_reconciliation_blocker()
            self._broker_state = BrokerAccountStatus(event.revision, event.account, previous.last_verified, blocker)
            status = self.broker_account_status(now)
            if status.execution_view is not None:
                self._broker_state = replace(self._broker_state, last_verified=event.account)
                self._broker_read_retry_used = False
        else:
            self._broker_state = BrokerAccountStatus(revision=event.revision, last_verified=previous.last_verified)
            status = self._broker_state
        self.feed_health_monitor.record_reconciliation_observation(
            as_of=status.observation.as_of if status.observation is not None else now,
            matched=status.execution_view is not None, reason=status.blocker)
        if read_failed or (confirmed and event.account.trades is None):
            self._retry_failed_broker_read(status, now)
        if confirmed and status.blocker is not None and status.blocker != previous.blocker:
            logger.warning('[BROKER ACCOUNT] revision=%s blocker=%s', status.revision, status.blocker)
        if not confirmed:
            if event.reason.startswith('ORDER_UPDATES_') or event.reason == 'ORDER_UPDATE_INVALID':
                self.feed_health_monitor.record_capital_observation(
                    as_of=event.at, available_capital=None, error=event.reason)
                self._broker_fill_wait_since = None
            logger.warning('[BROKER UPDATES] %s | entries blocked', event.reason)
            self._refresh_attached_live_risk(now)
            self._advance_live_entry_protection(now)
            return
        self._refresh_attached_live_risk(now)
        self._advance_live_entry_protection(now)
        if self._flatten_reason is not None:
            self._progress_flatten(at=now)
        self._record_live_trade_completion(now)
        self._publish_live_exit_history(now)

    def _retry_failed_broker_read(self, status: BrokerAccountStatus, at: datetime) -> None:
        """Use one expedited retry until a broker view verifies again."""
        if (getattr(self, '_broker_read_retry_used', False)
                or not getattr(self.source, 'broker_updates_active', False)
                or not self.source.is_broker_account_current(status.revision)):
            return

        # Last verified facts and durable intents establish urgency only.
        # A new account view is required before any order write.
        previous = status.last_verified
        needs_settlement = getattr(self, '_flatten_reason', None) is not None or (
            previous is not None and previous.as_of.astimezone(IST).date() == at.astimezone(IST).date()
            and bool(previous.completion_blockers())
        )
        journal = getattr(self, 'intent_journal', None)
        if not needs_settlement and journal is not None:
            state = journal.state
            entry = state['orders'].get(state['entry_claim'])
            active_trade = (entry is not None and 'completed_at' not in entry
                            and (entry['order_id'] is not None or entry['phase'] != 'TERMINAL'))
            needs_settlement = state['flatten'] is not None or active_trade or (
                not journal.fault and bool(journal.blockers())
            )
        if not needs_settlement:
            return

        self.source.request_account_refresh(force=True)
        self._broker_read_retry_used = True

    def _publish_live_exit_history(self, at: datetime) -> None:
        journal = getattr(self, 'intent_journal', None)
        if (journal is None or journal.fault
                or not isinstance(getattr(self, 'executor', None), BrokerExecutorNotEnabled)
                or not hasattr(getattr(self, 'strategy', None), 'record_confirmed_live_exit')):
            return
        view = self.broker_account_view(at)
        if view is not None and view.trades:
            publish_confirmed_exit_history(view, journal.state, self.position_manager, self.strategy)

    def _record_live_trade_completion(self, at: datetime) -> None:
        journal = getattr(self, 'intent_journal', None)
        if journal is None or self._completion_blockers(at):
            return
        try:
            journal.record_live_trade_completion(at, account_view=self.broker_account_view)
        except JournalError as exc:
            logger.error('[LIVE TRADE COMPLETE] completion could not be recorded: %s', exc)

    def _reconcile_live_executions(self, event: BrokerUpdateEvent) -> str | None:
        journal = getattr(self, 'intent_journal', None)
        if journal is None:
            return None
        try:
            unresolved_buy = journal.recover_live_entry(event.account)
            unresolved_sell = journal.recover_live_exit(event.account)
            unresolved_order = unresolved_buy or unresolved_sell
            pending, applied = apply_broker_executions(
                event.account, event.at, journal, self.position_manager)
        except (ExecutionReconciliationRequired, JournalError, KeyError, TypeError, ValueError) as exc:
            logger.warning('[BROKER EXECUTIONS] %s', type(exc).__name__)
            return 'Broker executions need operator review'
        if unresolved_order and unresolved_order != self._broker_state.blocker:
            logger.warning('[BROKER RECOVERY] %s | entries blocked', unresolved_order)
        since = getattr(self, '_broker_fill_wait_since', None)
        if since is None:
            since = event.notification_monotonic
        if applied and event.published_monotonic is not None:
            confirmed_ms = None if since is None else round((event.published_monotonic - since) * 1000, 1)
            applied_ms = round((time.perf_counter() - event.published_monotonic) * 1000, 1)
            read_started = event.read_started_monotonic
            wait_ms = None if read_started is None or since is None else round((read_started - since) * 1000, 1)
            read_ms = None if read_started is None else round((event.published_monotonic - read_started) * 1000, 1)
            logger.info(
                '[BROKER EXECUTIONS] fills=%d | notification_to_confirmation_ms=%s | confirmation_to_application_ms=%s '
                '| revision=%d | notification_to_confirming_read_start_ms=%s | confirming_read_to_publish_ms=%s',
                applied, confirmed_ms, applied_ms, event.revision, wait_ms, read_ms,
            )
        self._broker_fill_wait_since = since if pending else None
        if pending:
            self.source.request_account_refresh(force=True)
        if unresolved_order or pending:
            return unresolved_order or 'Tracked broker executions await reconciliation'
        owned = {order_id for action in journal.state['orders'].values()
                 for order_id in (action['order_id'], action.get('triggered_order_id')) if order_id is not None}
        if any(not row.terminal and row.order_id not in owned for row in event.account.orders):
            return 'Broker reports an untracked working order'
        if any(trade.order_id not in owned and (trade.exchange, trade.product) == ('NFO', 'INTRADAY')
               for trade in event.account.trades or ()):
            return 'Broker reports an untracked intraday execution'
        return None

    def _process_connection_event(
        self,
        event: ConnectionEngineEvent,
        *,
        now: datetime,
    ) -> None:
        if event.status == 'LIVE_BID_INVALID_FRAME':
            if getattr(self, '_live_risk', None) is not None:
                self._live_bid.record_invalid_frame(event.connection_generation)
                self._refresh_attached_live_risk(now)
            return
        self.feed_health_monitor.record_connection_event(
            status=event.status,
            connection_generation=event.connection_generation,
            as_of=now,
        )
        if getattr(self, '_live_risk', None) is not None:
            self._live_bid.connection_changed(event.status.strip().upper(), event.connection_generation)
            self._refresh_attached_live_risk(now)
        if event.status == "FAILED" and self.config["run_profile"] == "STREAM_PAPER":
            failure = event.message or "Market-data WebSocket failed"
            self.finalization_errors.append(f"market_data: {failure}")
            self._begin_graceful_shutdown(
                reason="Market Data Connection Failed", trigger_time=now, detail=failure,
            )
            # The transport has stopped permanently. Finalization reports any
            # unresolved exposure and keeps its checkpoint for recovery.
            self.is_running = False

    def _refresh_attached_live_risk(self, at: datetime) -> None:
        risk = getattr(self, '_live_risk', None)
        if risk is None:
            return
        risk.refresh(at=at, **self._live_risk_inputs(at))

    def _live_risk_inputs(self, at: datetime) -> dict:
        return {
            "capital": self._current_live_capital(),
            "mark": self._live_bid.current(at, self.source.connection_generation, self.feed_health_monitor),
        }

    def _current_live_capital(self):
        funds = self._live_capital_event
        return (funds.capital if funds is not None
                and self.source.is_broker_connection_current(funds.connection_epoch) else None)

    def _advance_live_entry_protection(self, at: datetime, *, settle_targets_only=False,
                                       working_entry: Optional[WorkingEntryCheck] = None,
                                       trailing_tick: Optional[ClassifiedTick] = None) -> None:
        protection = getattr(self, '_live_entry_protection', None)
        if protection is not None:
            protection.advance(at, settle_targets_only=settle_targets_only, working_entry=working_entry,
                               trailing_tick=trailing_tick)

    def _refresh_daily_risk(self, at: datetime, trusted: bool) -> None:
        if self.config.get('run_profile') == 'STREAM_LIVE':
            self._refresh_attached_live_risk(at)
            return
        manager = self.position_manager
        if getattr(manager, "daily_risk", None) is None:
            return
        journal = getattr(self, 'intent_journal', None)
        if journal is not None and not self._journal_risk_restored:
            saved_risk = journal.state['daily_risk']
            if saved_risk is not None and saved_risk['trading_date'] == trading_date(at).isoformat():
                manager.daily_risk.restore(saved_risk, trading_date(at))
            self._journal_risk_restored = True
        tick = self._last_classified_tick
        status = manager.refresh_daily_risk(
            at, tick.price if tick is not None else None, trusted,
        )
        if journal is not None:
            journal.save_daily_risk(manager.daily_risk.state)
        capture = getattr(self, "_paper_exit_capture", None)
        if capture is not None:
            capture.record_risk(at)
        key = (status.get("trading_date"), status.get("paused"), status.get("authorized_limit"))
        if status.get("paused") and key != self._daily_risk_notification_key:
            logger.warning("[DAILY RISK WARNING] %s", status)
            if self.gui_notification_callback is not None:
                self.gui_notification_callback("daily_risk_warning", {
                    "message": status.get("reason"), "action": "daily_risk_warning",
                })
            self._daily_risk_notification_key = key

    def request_daily_allowance(self, amount: float, request_id: str, day: str) -> None:
        from myQuant.core.daily_risk import DailyRisk
        amount = DailyRisk.positive(amount, "additional allowance")
        if not request_id or len(request_id) > 128:
            raise ValueError("A request_id of 1 to 128 characters is required")
        self._engine_events.put(OperatorEngineEvent(
            command="DAILY_ALLOWANCE", reason="User authorized additional daily allowance",
            amount=amount, request_id=request_id, trading_date=day,
        ))

    def _process_clock_event(self, now: datetime) -> None:
        self._last_runtime_now = now
        self._refresh_paper_entry(now)
        self._refresh_paper_exit(now)
        self._refresh_live_account_health(
            now,
            force_reconciliation=False,
        )
        paper = self.config.get('run_profile') != 'STREAM_LIVE'
        if paper and self.active_position_id:
            self.position_manager.process_calendar_exits(now)
        health = self.feed_health_monitor.on_clock(
            now=now,
            has_open_position=bool(self.active_position_id),
        )
        capture = getattr(self, "_paper_exit_capture", None)
        if capture is not None:
            capture.record_feed_health(health, self.active_position_id)
        scheduled_exit = self._scheduled_session_exit(now)
        if (
            paper and self.active_position_id
            and health.price_exit_allowed
            and self._last_classified_tick is not None
            and scheduled_exit is None
            and not self._shutdown_requested
            and self._flatten_reason is None
        ):
            # Cutoff/flatten uses the shared resolver below. Other calendar
            # exits must also post fills through the selected paper provider.
            commit = {}
            if getattr(self, "_paper_round_trip_contract", None) is not None:
                commit["commit_exit"] = self._close_paper_position
            self.position_manager.process_price_exits(
                self._last_classified_tick.to_strategy_mapping(),
                now,
                now,
                **commit,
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

        self._refresh_daily_risk(now, health.price_exit_allowed)
        if scheduled_exit is not None:
            reason, detail = scheduled_exit
            self._begin_graceful_shutdown(reason=reason, trigger_time=now, detail=detail)
            if not paper:
                self._advance_live_entry_protection(now, settle_targets_only=True)
            return
        if self._shutdown_requested or self._flatten_reason is not None:
            if not paper:
                self._advance_live_entry_protection(now, settle_targets_only=True)
            self._progress_flatten(at=now)
            return
        if not paper:
            self._advance_live_entry_protection(now)
            return
        self._cancel_paper_entry_if_needed(now, health)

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
        # Only _progress_flatten may stop after flattening: provider orders or
        # pending execution facts may still exist after this local close.

    def _process_existing_position(
        self,
        tick: ClassifiedTick,
        health: FeedHealthSnapshot,
    ) -> None:
        if not self.active_position_id:
            return
        self.position_manager.process_calendar_exits(tick.ingest_ts)
        if health.price_exit_allowed and tick.exchange_ts is not None:
            commit = {}
            if getattr(self, "_paper_round_trip_contract", None) is not None:
                commit["commit_exit"] = self._close_paper_position
            self.position_manager.process_price_exits(
                tick.to_strategy_mapping(),
                tick.exchange_ts,
                tick.ingest_ts,
                **commit,
            )
        self._finalize_position_if_closed("Risk Management")

    def _resolve_tick_actions(
        self,
        signal: Any,
        tick: ClassifiedTick,
        health: FeedHealthSnapshot,
        *,
        evaluated_position_id: Optional[str],
        live_entry_check: Optional[WorkingEntryCheck] = None,
    ) -> None:
        """Commit one tick on the selected execution path.

        Calendar/price exits precede the previously evaluated strategy signal.
        A partial exit leaves that signal applicable to the same position's
        actual remainder; a final exit consumes it. An exit evaluated for a
        different position must never be redirected to the current position.

        The opt-in file-paper round trip submits here and projects explicit
        simulated fills. The ordinary path keeps its existing commit calls.
        """
        if threading.get_ident() != self._engine_thread_id:
            raise RuntimeError("Tick actions may only be committed by the engine thread")
        if self._shutdown_requested or self._flatten_reason is not None:
            self._progress_flatten(at=tick.ingest_ts)
            return
        if self.config.get('run_profile') == 'STREAM_LIVE':
            if (signal is not None and signal.action == 'CLOSE' and health.price_exit_allowed
                    and evaluated_position_id is not None and self.active_position_id == evaluated_position_id):
                protection = getattr(self, '_live_entry_protection', None)
                if protection is not None:
                    protection.request_strategy_close(signal, evaluated_position_id, tick)
            self._advance_live_entry_protection(
                tick.ingest_ts, working_entry=live_entry_check,
                trailing_tick=tick if health.price_exit_allowed else None,
            )
            if signal is not None and signal.action == 'BUY':
                self._execute_signal(signal, tick, health)
            return
        self._process_existing_position(tick, health)
        if signal is not None and signal.action in {"CLOSE", "CLOSE_PARTIAL"}:
            if self.active_position_id is None:
                return
            if evaluated_position_id != self.active_position_id:
                logger.warning(
                    "[SIGNAL REJECTED] action=%s | stage=resolution | "
                    "reason=EXIT_POSITION_CHANGED | evaluated_position_id=%s | "
                    "active_position_id=%s",
                    signal.action,
                    evaluated_position_id,
                    self.active_position_id,
                )
                return
            # Evaluation precedes price-exit execution. Recheck Option C at
            # commit for both paper routes: TP1 may have completed this tick.
            if (signal.metadata or {}).get("pre_tp1_only"):
                position = self.position_manager.positions[self.active_position_id]
                if position.tp_executed and position.tp_executed[0]:
                    logger.info("[SIGNAL REJECTED] action=%s | reason=TP1_ALREADY_EXECUTED", signal.action)
                    return
        self._execute_signal(signal, tick, health)

    def notify_paper_entry_observation(self, intent_id: str, order: OrderObservation) -> None:
        """Queue an explicitly linked simulator observation; never search a book.

        This FILE_PAPER hook is for controlled execution delivery. It is not a
        live broker identity resolver and cannot enable broker submission.
        """
        if (self.config['run_profile'] != 'FILE_PAPER'
                or self._paper_round_trip_contract is None
                or not isinstance(order, OrderObservation)):
            raise ValueError('Entry observation requires the explicit paper provider route')
        self._engine_events.put(PaperEntryObservationEngineEvent(intent_id, order))

    def _observe_paper_entry(self, intent_id: str, observation: OrderObservation, at: datetime) -> bool:
        working = self._paper_working
        if working is None or working.entry_request is None:
            return False  # Duplicate after completion cannot reactivate an entry.
        request = working.entry_request
        if (intent_id != request.intent_id or not isinstance(observation, OrderObservation)
                or observation.request != request
                or working.order_id not in (None, observation.order_id)):
            logger.warning('[ENTRY OBSERVATION IGNORED] intent=%s | identity mismatch', request.intent_id)
            return False
        try:
            # The queued acknowledgement may be older than fills already known
            # to the provider. Consume its current exact-ID observation instead.
            order = self.executor.get_order(observation.order_id)
            if (order.request != request or order.order_id != observation.order_id
                    or order.observed_at < observation.observed_at or order.observed_at > at):
                raise ValueError('Entry observation is not current or has changed identity')
        except Exception as exc:
            # A failed/missing observation never releases the occupied slot.
            logger.warning('[ENTRY OBSERVATION UNRESOLVED] intent=%s | error=%s',
                           request.intent_id, type(exc).__name__)
            return False
        working.order_id = order.order_id  # Actual paper handle, never an invented broker ID.
        journal = getattr(self, 'intent_journal', None)
        if journal is not None:
            journal.observe_order(order)
        if order.status == OrderStatus.SUBMISSION_UNKNOWN:
            return True
        if not order.working and order.filled_quantity == 0:
            logger.info('[ENTRY RESOLVED] intent=%s | status=%s | filled=0', intent_id, order.status.value)
            self._paper_working = None
            return True
        working.position_id = working.position_id or order.order_id
        self.position_manager.bind_execution_order(
            order, position_id=working.position_id, entry_decision_id=working.entry_decision_id)
        posted = {fill.fill_id for fill in self.position_manager.confirmed_executions
                  if fill.order_id == order.order_id}
        for execution in self.executor.fills():
            if execution.order_id != order.order_id or execution.fill_id in posted:
                continue
            first_buy = not posted
            applied = self.position_manager.apply_confirmed_execution(
                order, execution,
                paper_charge=self.executor.charge_for_fill(order.order_id, execution.fill_id),
                stop_distance=working.stop_distance, early_failure_context=working.early_failure_context)
            posted.add(execution.fill_id)
            if not applied:
                continue
            position = self.position_manager.positions[working.position_id]
            if first_buy:
                self.active_position_id = working.position_id
                working.on_first_fill(working.position_id)
                self.enqueue_executed_entry_telemetry(working.position_id, position.current_quantity)
            else:
                self.strategy.update_confirmed_entry(position)
            logger.info('[PAPER FILL APPLIED] order=%s | fill=%s | side=BUY | position=%s | '
                        'qty=%s | price=%s | charge=%s | outstanding=%s',
                        order.order_id, execution.fill_id, working.position_id, execution.quantity,
                        execution.price, self.executor.charge_for_fill(order.order_id, execution.fill_id),
                        order.remaining_quantity)
        posted_quantity = sum(fill.quantity for fill in self.position_manager.confirmed_executions
                              if fill.order_id == order.order_id)
        if not order.working and posted_quantity == order.filled_quantity:
            self._paper_working = None
        return True

    def _refresh_paper_entry(self, at: datetime) -> None:
        working = getattr(self, '_paper_working', None)
        if working is None or working.entry_request is None or working.order_id is None:
            return
        try:
            observation = self.executor.get_order(working.order_id)
        except Exception as exc:
            logger.warning('[ENTRY OBSERVATION UNAVAILABLE] error=%s', type(exc).__name__)
            return
        self._observe_paper_entry(working.entry_request.intent_id, observation, at)

    def notify_paper_exit_observation(self, intent_id: str, order: OrderObservation) -> None:
        """Queue an explicitly linked paper SELL observation on the engine thread.

        This testable FILE_PAPER hook is not a live broker identity resolver.
        A response or order count alone never creates a simulated fill.
        """
        if (self.config['run_profile'] != 'FILE_PAPER'
                or self._paper_round_trip_contract is None
                or not isinstance(order, OrderObservation)):
            raise ValueError('Exit observation requires the explicit paper provider route')
        self._engine_events.put(PaperExitObservationEngineEvent(intent_id, order))

    def _observe_paper_exit(self, intent_id: str, observation: OrderObservation, at: datetime) -> Optional[OrderObservation]:
        working = self._paper_working
        if working is None or working.exit_request is None:
            return None  # A duplicate cannot recreate a completed exit.
        request = working.exit_request
        if (intent_id != request.intent_id or not isinstance(observation, OrderObservation)
                or observation.request != request
                or working.order_id not in (None, observation.order_id)):
            logger.warning('[EXIT OBSERVATION IGNORED] intent=%s | identity mismatch', request.intent_id)
            return None
        try:
            # An old ACK cannot rewind later executions or a cancellation.
            order = self.executor.get_order(observation.order_id)
            if (order.request != request or order.order_id != observation.order_id
                    or order.observed_at < observation.observed_at or order.observed_at > at):
                raise ValueError('Exit observation is not current or has changed identity')
        except Exception as exc:
            logger.warning('[EXIT OBSERVATION UNRESOLVED] intent=%s | error=%s',
                           request.intent_id, type(exc).__name__)
            return None
        working.order_id = order.order_id  # Paper handle only, not an inferred broker ID.
        journal = getattr(self, 'intent_journal', None)
        if journal is not None:
            journal.observe_order(order)
        if order.status == OrderStatus.SUBMISSION_UNKNOWN:
            return order
        if order.working or order.filled_quantity:
            self.position_manager.bind_execution_order(order, position_id=working.position_id)
            posted = {fill.fill_id for fill in self.position_manager.confirmed_executions
                      if fill.order_id == order.order_id}
            for execution in self.executor.fills():
                if execution.order_id != order.order_id or execution.fill_id in posted:
                    continue
                charge = self.executor.charge_for_fill(order.order_id, execution.fill_id)
                applied = self.position_manager.apply_confirmed_execution(order, execution, paper_charge=charge)
                posted.add(execution.fill_id)
                if applied:
                    logger.info('[PAPER FILL APPLIED] order=%s | fill=%s | side=SELL | position=%s | '
                                'qty=%s | price=%s | charge=%s | outstanding=%s',
                                order.order_id, execution.fill_id, working.position_id,
                                execution.quantity, execution.price, charge, order.remaining_quantity)
        posted_quantity = sum(fill.quantity for fill in self.position_manager.confirmed_executions
                              if fill.order_id == order.order_id)
        if not order.working and posted_quantity == order.filled_quantity:
            # A cancelled/rejected full risk exit is still an objective. Do not
            # convert a partial TP into a full exit or infer a missing fill.
            if (working.exit_all and posted_quantity < request.quantity
                    and not request.reason.startswith('Take Profit ')
                    and working.position_id in self.position_manager.positions):
                self.position_manager.arm_pending_exit_all(request.reason.strip() or 'Paper Exit')
            self._paper_working = None
        return order

    def _refresh_paper_exit(self, at: datetime) -> None:
        working = getattr(self, '_paper_working', None)
        if working is None or working.exit_request is None or working.order_id is None:
            return
        try:
            observation = self.executor.get_order(working.order_id)
        except Exception as exc:
            logger.warning('[EXIT OBSERVATION UNAVAILABLE] error=%s', type(exc).__name__)
            return
        if self._observe_paper_exit(working.exit_request.intent_id, observation, at):
            self._finalize_position_if_closed(working.exit_request.reason)

    def _submit_paper_order(
        self, request: OrderRequest, *, position_id: Optional[str] = None,
        entry_decision_id: Optional[str] = None, stop_distance: Optional[float] = None,
        early_failure_context: Optional[Dict[str, Any]] = None,
        on_first_fill: Optional[Callable[[str], None]] = None, exit_all: bool = False,
    ) -> Optional[str]:
        if self._paper_working is not None:
            raise RuntimeError("Resolve the working paper order before submitting another")
        executor = self.executor
        journal = getattr(self, 'intent_journal', None)
        if request.side == Side.BUY:
            if not entry_decision_id or not callable(on_first_fill):
                raise ValueError('Paper entry requires its approved decision and first-fill callback')
            working = PaperWorkingOrder(
                None, position_id, stop_distance, early_failure_context, on_first_fill, exit_all,
                entry_request=request, entry_decision_id=entry_decision_id,
                previous_entry_time=self.strategy.entry_permission_engine.last_entry_time)
            self._paper_working = working  # Occupy the slot BEFORE dispatch.
            def sending():
                working.submission_attempted = True
            try:
                if journal is None:
                    sending()
                    order = executor.submit(request)
                else:
                    order = journal.submit(executor, request, before_send=sending)
            except Exception as exc:
                if not working.submission_attempted:
                    self._paper_working = None  # Known pre-send refusal, not a lost response.
                    raise
                logger.warning('[ENTRY SUBMISSION UNRESOLVED] intent=%s | error=%s | no automatic resend',
                               request.intent_id, type(exc).__name__)
                return None
            observed = self._observe_paper_entry(request.intent_id, order, request.created_at)
            if not observed or order.status == OrderStatus.SUBMISSION_UNKNOWN:
                logger.warning('[ENTRY SUBMISSION UNRESOLVED] intent=%s | awaiting confirmed outcome', request.intent_id)
            elif order.status not in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
                logger.info('[PAPER ORDER ACCEPTED] order=%s | intent=%s | side=BUY | qty=%s | limit=%s',
                            order.order_id, request.intent_id, request.quantity, request.limit_price)
            if self._paper_working is working and working.order_id is not None:
                self._advance_paper_order(request.limit_price, request.created_at)
            return working.position_id
        if request.side != Side.SELL or not position_id:
            raise ValueError('Paper exit requires a known position and SELL request')
        working = PaperWorkingOrder(
            None, position_id, stop_distance, early_failure_context, on_first_fill, exit_all,
            exit_request=request)
        self._paper_working = working  # Retain the exact exit before dispatch.
        def sending():
            working.submission_attempted = True
        try:
            if journal is None:
                sending()
                order = executor.submit(request)
            else:
                order = journal.submit(executor, request, before_send=sending)
        except Exception as exc:
            if not working.submission_attempted:
                self._paper_working = None
                raise  # A known pre-send refusal is not a lost response.
            logger.warning('[EXIT SUBMISSION UNRESOLVED] intent=%s | error=%s | no automatic resend',
                           request.intent_id, type(exc).__name__)
            return None
        current = self._observe_paper_exit(request.intent_id, order, request.created_at)
        if current is None:
            logger.warning('[EXIT SUBMISSION UNRESOLVED] intent=%s | awaiting confirmed outcome', request.intent_id)
        else:
            # Report the current provider state, not a possibly older response.
            if current.status == OrderStatus.SUBMISSION_UNKNOWN:
                logger.warning('[EXIT SUBMISSION UNRESOLVED] intent=%s | awaiting confirmed outcome', request.intent_id)
            elif current.status == OrderStatus.REJECTED:
                logger.warning('[PAPER ORDER REJECTED] side=SELL | reason=%s', current.reason)
                return None
            else:
                logger.info('[PAPER ORDER OBSERVED] order=%s | intent=%s | side=SELL | status=%s | qty=%s | limit=%s',
                            current.order_id, request.intent_id, current.status.value, request.quantity, request.limit_price)
        if self._paper_working is working and working.order_id is not None:
            self._advance_paper_order(request.limit_price, request.created_at)
        return position_id

    def _request_paper_buy_amendment(
        self, working: PaperWorkingOrder, order: OrderObservation,
        tick: ClassifiedTick, price: Decimal, at: datetime,
    ) -> bool:
        """Evaluate an explicit replay policy on the already authorized tick."""
        ceiling = self._paper_buy_amend_ceiling_points
        if ceiling is not None:
            if not order.active_limit_price < price <= order.request.limit_price + ceiling:
                return False
            proposed = price
        elif self._paper_buy_amend_price is not None:
            proposed = self._paper_buy_amend_price(order, tick)
        else:
            return False
        if proposed is None or proposed == order.active_limit_price:
            return False
        # Record the attempt before dispatch. A timeout needs provider evidence
        # for this exact price before the simulator can resume filling the BUY.
        proposed = decimal_value(proposed, 'paper BUY amendment price', positive=True)
        working.entry_amendment_price = proposed
        logger.info("[PAPER BUY AMENDMENT REQUESTED] order=%s | price=%s", order.order_id, proposed)
        try:
            self.executor.amend_buy_limit(order.order_id, proposed, at)
        except Exception as exc:
            logger.warning("[PAPER BUY AMENDMENT UNRESOLVED] order=%s | error=%s",
                           order.order_id, type(exc).__name__)
        self._refresh_paper_entry(at)
        return True  # Amendment and simulated execution are separate events.

    def _advance_paper_order(
        self, price: Decimal, at: datetime, *, entry_tick: Optional[ClassifiedTick] = None,
    ) -> None:
        working = self._paper_working
        # Clock events can progress an exit without incrementing the tick count.
        # Repeated calls within the same engine event still get one attempt.
        if working is None or working.order_id is None or working.entry_cancel_reason or (
            working.last_attempt_tick == self._engine_tick_count
            and working.last_attempt_at == at
        ):
            return
        executor = self.executor
        try:
            order = executor.get_order(working.order_id)
        except Exception as exc:
            logger.warning('[PAPER ORDER UNAVAILABLE] error=%s', type(exc).__name__)
            return
        request = order.request
        if order.observed_at > at:
            return
        if working.exit_request is not None:
            current = self._observe_paper_exit(request.intent_id, order, at)
            if current is None or self._paper_working is not working:
                return
            order = current  # Re-read may have advanced past the first snapshot.
        if working.entry_request is not None or working.exit_request is not None:
            posted = sum(fill.quantity for fill in self.position_manager.confirmed_executions
                         if fill.order_id == order.order_id)
            if posted != order.filled_quantity:
                return  # Wait for explicit records, never synthesize the missing executions.
        if (order.status not in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)
                or order.cancel_requested or price % request.contract.tick_size):
            return
        if working.entry_request is not None:
            if request != working.entry_request:
                return
            amendment = order.paper_buy_amendment
            if amendment is not None and amendment.accepted is None:
                return
            if working.entry_amendment_price is not None and (
                amendment is None or amendment.price != working.entry_amendment_price
            ):
                return
            if (entry_tick is not None and order.status == OrderStatus.OPEN
                    and amendment is None and working.entry_amendment_price is None
                    and self._request_paper_buy_amendment(working, order, entry_tick, price, at)):
                return
        limit = order.active_limit_price
        if ((request.side == Side.BUY and price > limit)
                or (request.side == Side.SELL and price < limit)):
            return
        working.last_attempt_tick = self._engine_tick_count
        working.last_attempt_at = at
        quantity = (order.remaining_quantity if self._paper_fill_quantity is None
                    else self._paper_fill_quantity(order, price, at))
        if type(quantity) is not int or not 0 <= quantity <= order.remaining_quantity or quantity % request.contract.lot_size:
            raise ValueError("Paper fill scenario must return a lot-aligned quantity within the order remainder")
        if quantity == 0:
            return
        if quantity == order.remaining_quantity:
            order = executor.fill(order.order_id, price, at)
        else:
            order = executor.fill(order.order_id, price, at, quantity=quantity)
        if working.entry_request is not None:
            self._observe_paper_entry(request.intent_id, order, at)
            return
        self._observe_paper_exit(request.intent_id, order, at)

    def _cancel_paper_entry_if_needed(
        self, at: datetime, health: FeedHealthSnapshot, reason: Optional[str] = None,
    ) -> None:
        working = getattr(self, "_paper_working", None)
        if working is None or working.entry_request is None:
            return
        if working.entry_cancel_reason is None:
            if self.position_manager.daily_risk_status.get("paused"):
                reason = "DAILY_RISK_HALT"
            elif self._recovery_needs_operator:
                reason = "RECOVERY_ACKNOWLEDGMENT_REQUIRED"
            elif not health.entry_allowed and (
                health.strategy_ready or not health.entry_streak_ready
                or not health.current_price_trusted or not health.capital_trusted
                or not health.reconciliation_trusted or not health.contract_snapshot_trusted
            ):
                reason = health.entry_reason or "ENTRY_HEALTH_CHANGED"
            if reason is not None:
                working.entry_cancel_reason = reason
                logger.info("[PAPER ENTRY WITHDRAWN] intent=%s | reason=%s",
                            working.entry_request.intent_id, reason)
        if working.entry_cancel_reason is not None:
            self._cancel_working_paper_order(at)

    def _cancel_working_paper_order(self, at: datetime) -> bool:
        self._refresh_paper_entry(at)
        self._refresh_paper_exit(at)
        working = self._paper_working
        if working is None:
            return True
        if working.order_id is None:
            return False
        try:
            order = self.executor.get_order(working.order_id)
        except Exception as exc:
            logger.warning('[PAPER ORDER UNAVAILABLE] error=%s', type(exc).__name__)
            return False
        if order.observed_at > at:
            return False
        if order.working:
            if (order.status not in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)
                    or order.cancel_requested):
                return False
            if working.entry_request is not None:
                if working.entry_cancel_attempted or order.order_id in self._flatten_cancel_attempted:
                    return False
                working.entry_cancel_attempted = True
            # The simulator can explicitly confirm cancellation. A response
            # fixture may leave it pending or add an execution during the call.
            journal = getattr(self, 'intent_journal', None)
            try:
                if journal is None:
                    self.executor.cancel(order.order_id, at)
                else:
                    journal.cancel(self.executor, order.order_id, at)
                order = self.executor.get_order(order.order_id)
                if order.working and order.cancel_requested and order.observed_at <= at:
                    order = self.executor.confirm_cancel(order.order_id, at, filled_quantity=order.filled_quantity)
            except Exception as exc:
                if working.entry_request is None:
                    raise
                logger.warning("[PAPER ENTRY CANCELLATION UNRESOLVED] order=%s | error=%s",
                               order.order_id, type(exc).__name__)
                return False
            if order.observed_at > at:
                return False
            # Apply racing fills before clearing the working order or sizing a SELL.
            if working.entry_request is not None:
                self._refresh_paper_entry(at)
            else:
                self._refresh_paper_exit(at)
            if self._paper_working is None:
                return True
            if order.working:
                return False
            logger.info("[PAPER CANCEL CONFIRMED] order=%s | filled=%s", order.order_id, order.filled_quantity)
        # A later response can resolve cancellation between engine events.
        # Retire its paper intent only after all reported fills are posted.
        posted_quantity = sum(
            fill.quantity for fill in self.position_manager.confirmed_executions
            if fill.order_id == order.order_id
        )
        if posted_quantity != order.filled_quantity:
            return False
        self._paper_working = None
        return True

    def _progress_paper_order(self, tick: ClassifiedTick) -> None:
        working = self._paper_working
        if working is None or working.order_id is None:
            return
        price = Decimal(str(tick.price))
        try:
            order = self.executor.get_order(working.order_id)
        except Exception as exc:
            logger.warning('[PAPER ORDER UNAVAILABLE] error=%s', type(exc).__name__)
            return
        if order.status == OrderStatus.SUBMISSION_UNKNOWN or order.observed_at > tick.ingest_ts:
            return  # Neither acknowledgement nor absence of fill is known yet.
        if (order.request.side == Side.SELL and price < order.request.limit_price
                and (working.exit_all or not order.request.reason.startswith("Take Profit "))):
            self._close_paper_position(working.position_id, tick.price, order.remaining_quantity,
                                       tick.exchange_ts, order.request.reason, tick.ingest_ts, reprice=True)
        else:
            self._advance_paper_order(price, tick.exchange_ts)
        if order.request.side == Side.SELL:
            self._finalize_position_if_closed(order.request.reason)

    def _open_paper_position(
        self, *, symbol: str, entry_price: float, timestamp: datetime, checkpoint_time: datetime,
        lots_override: Optional[int], base_sl_points_override: Optional[float],
        entry_decision_id: Optional[str], early_failure_context: Dict[str, Any],
        on_first_fill: Callable[[str], None],
        sizing_zone: str = "B", apple_c_fraction: Optional[float] = None,
    ) -> Optional[str]:
        if not entry_decision_id:
            raise ValueError("Provider paper entry requires an approved entry decision ID")
        plan = self.position_manager.plan_position_entry(
            entry_price, timestamp, checkpoint_time, lots_override=lots_override,
            base_sl_points_override=base_sl_points_override, entry_decision_id=entry_decision_id,
            sizing_zone=sizing_zone, apple_c_fraction=apple_c_fraction,
        )
        if plan is None:
            return None
        quantity, lot_size, stop_price = plan
        contract = self._paper_round_trip_contract
        if lot_size != contract.lot_size:
            raise ValueError("Replay sizing lot size does not match the explicit paper contract")
        position_id = self._submit_paper_order(
            OrderRequest(f"BUY:{entry_decision_id}", self.executor.account_id, contract, Side.BUY,
                         quantity, OrderKind.LIMIT, timestamp, Decimal(str(entry_price))),
            entry_decision_id=entry_decision_id,
            stop_distance=None if stop_price is None else entry_price - stop_price,
            early_failure_context=early_failure_context,
            on_first_fill=on_first_fill,
        )
        return position_id if position_id in self.position_manager.positions else None

    def _close_paper_position(
        self, position_id: str, price: float, quantity: int, timestamp: datetime,
        reason: str, checkpoint_time: datetime, *, reprice: bool = False, partial_signal: bool = False,
    ) -> bool:
        if timestamp != checkpoint_time:
            raise ValueError("Paper round-trip execution must use the replay tick time")
        self._refresh_paper_exit(timestamp)
        position = self.position_manager.positions.get(position_id)
        if position is None:
            return False
        contract = self._paper_round_trip_contract
        limit = Decimal(str(price))
        if quantity <= 0 or quantity > position.current_quantity or quantity % contract.lot_size or limit % contract.tick_size:
            return False
        exit_all = quantity == position.current_quantity
        working = self._paper_working
        if working is not None:
            if working.entry_request is not None:
                # A valid exit also withdraws permission for the outstanding BUY.
                working.entry_cancel_reason = working.entry_cancel_reason or reason
            else:
                if working.order_id is None:
                    return False
                try:
                    order = self.executor.get_order(working.order_id)
                except Exception as exc:
                    logger.warning('[PAPER ORDER UNAVAILABLE] error=%s', type(exc).__name__)
                    return False
                if order.observed_at > timestamp or order.status == OrderStatus.SUBMISSION_UNKNOWN:
                    return False
                if working.exit_all and exit_all and limit >= order.request.limit_price:
                    self._advance_paper_order(limit, timestamp)
                    # A terminal rejection/cancellation is not a completed exit.
                    return self._paper_working is None and position_id not in self.position_manager.positions
                if not reprice and (
                    not exit_all or (reason.startswith("Take Profit ") and not working.exit_all)
                ):
                    return False
            if not self._cancel_working_paper_order(timestamp):
                return False
            # A racing BUY can increase the holding. Keep a partial exit's
            # planned quantity and use the current holding for a full exit.
            position = self.position_manager.positions.get(position_id)
            if position is None:
                return False
            final_target = f"Take Profit {len(position.tp_levels)}"
            full_exit = exit_all and not partial_signal and (
                not reason.startswith("Take Profit ") or reason == final_target
            )
            quantity = position.current_quantity if full_exit else min(quantity, position.current_quantity)
            exit_all = quantity == position.current_quantity
        before_quantity = position.current_quantity
        accepted = self._submit_paper_order(
            OrderRequest(f"SELL:{position_id}:{reason}:{self._engine_tick_count}:{quantity}",
                         self.executor.account_id, contract, Side.SELL, quantity, OrderKind.LIMIT,
                         timestamp, limit, reason=reason),
            position_id=position_id, exit_all=exit_all,
        )
        # Completion means this requested quantity actually filled, not merely
        # that a rejected/cancelled order became terminal.
        remaining = self.position_manager.positions.get(position_id)
        remaining_quantity = 0 if remaining is None else remaining.current_quantity
        return (accepted is not None and self._paper_working is None
                and before_quantity - remaining_quantity == quantity)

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
            permission = getattr(self.strategy, "entry_permission_engine", None)
            if (getattr(permission, "pending_rule_audit", None) is not None
                    and signal.reason.startswith("Final Entry Permission Blocked")):
                return  # The tick's diagnostic now records this rejection.
            logger.info(
                "[SIGNAL REJECTED] action=HOLD | ts=%s | price=%.2f | reason=%s",
                trade_ts.isoformat(),
                float(signal.price),
                signal.reason,
            )
            return
        if signal.action == "BUY":
            journal = getattr(self, 'intent_journal', None)
            if journal is not None and journal.entry_block_reason():
                self.strategy.cancel_pending_entry('PILOT_ENTRY_BLOCKED')
                logger.warning('[PILOT ENTRY BLOCKED] %s', journal.entry_block_reason())
                return
            if self._shutdown_requested or self._flatten_reason is not None:
                self.strategy.cancel_pending_entry("FLATTEN_IN_PROGRESS")
                return
            blockers = self._completion_blockers(tick.ingest_ts)
            if blockers:
                self.strategy.cancel_pending_entry("EXECUTION_NOT_SETTLED")
                logger.warning("[SIGNAL REJECTED] action=BUY | execution=%s", '; '.join(blockers))
                return
            live = self.config.get('run_profile') == 'STREAM_LIVE'
            live_protection = getattr(self, '_live_entry_protection', None)
            if live and live_protection is None:
                self.strategy.cancel_pending_entry('LIVE_EXECUTION_UNAVAILABLE')
                return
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
            commit = {}
            entry_price = signal.price
            if live or getattr(self, "_paper_round_trip_contract", None) is not None:
                if not tick.price_valid or tick.price is None:
                    self.strategy.cancel_pending_entry("ENTRY_PRICE_UNAVAILABLE")
                    return
                entry_price = tick.price
                commit["commit_entry"] = live_protection.submit if live else self._open_paper_position
            tick_row = self._create_tick_row(
                tick.to_strategy_mapping(),
                entry_price,
                trade_ts,
            )
            self.active_position_id = self.strategy.open_long(
                tick_row,
                trade_ts,
                self.position_manager,
                checkpoint_time=tick.ingest_ts,
                **commit,
            )
            if self.active_position_id and not commit:
                qty = self.position_manager.positions[self.active_position_id].current_quantity
                self.enqueue_executed_entry_telemetry(self.active_position_id, qty)
                logger.info(
                    f"[SIGNAL ACCEPTED] action=BUY | [ENTRY_DECISION] "
                    f"ts={trade_ts.strftime('%Y-%m-%d %H:%M:%S')} | "
                    f"price={float(entry_price):.2f} | qty={qty} | "
                    f"state={getattr(signal, 'state', getattr(self.strategy, 'current_reentry_state', 'UNKNOWN'))} | "
                    f"reason={signal.reason}"
                )
        elif self.config.get('run_profile') == 'STREAM_LIVE':
            return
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
            reduce = self.position_manager.close_position_partial
            kwargs = {}
            if getattr(self, "_paper_round_trip_contract", None) is not None:
                reduce = self._close_paper_position
                kwargs["partial_signal"] = True
            reduce(
                self.active_position_id,
                float(tick.price),
                requested_quantity,
                tick.exchange_ts,
                signal.reason,
                tick.ingest_ts,
                **kwargs,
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

    def _log_late_market_tick(
        self, tick: ClassifiedTick, timing_ns: tuple[int, int, int],
    ) -> None:
        """Report the first late tick in a burst using the existing clock-age limit."""
        if not tick.identity_valid or tick.exchange_ts is None:
            return
        if tick.clock_valid:
            self._late_market_tick_generation = None
            return
        if tick.exchange_ts > tick.ingest_ts:
            return
        if getattr(self, "_late_market_tick_generation", None) == tick.connection_generation:
            return
        callback_ns, queue_ns, engine_ns = timing_ns
        if not callback_ns <= queue_ns <= engine_ns:
            return
        self._late_market_tick_generation = tick.connection_generation

        callback_to_queue_ms = (queue_ns - callback_ns) / 1_000_000
        queue_to_engine_ms = (engine_ns - queue_ns) / 1_000_000
        # Derive the earlier wall times from the engine's existing timestamp.
        # Stage durations use a monotonic clock and survive wall-clock corrections.
        callback_at = tick.ingest_ts - timedelta(microseconds=(engine_ns - callback_ns) / 1_000)
        queue_at = tick.ingest_ts - timedelta(microseconds=(engine_ns - queue_ns) / 1_000)
        logger.warning(
            "[LATE MARKET TICK] symbol=%s generation=%s sequence=%s exchange_at=%s "
            "callback_at_estimate=%s queue_handoff_at_estimate=%s engine_at=%s "
            "exchange_to_callback_ms=%.3f callback_to_queue_ms=%.3f "
            "queue_to_engine_ms=%.3f exchange_to_engine_ms=%.3f",
            tick.symbol, tick.connection_generation, tick.raw.get("sequence_number"),
            tick.exchange_ts.isoformat(), callback_at.isoformat(), queue_at.isoformat(),
            tick.ingest_ts.isoformat(), (callback_at - tick.exchange_ts).total_seconds() * 1000,
            callback_to_queue_ms, queue_to_engine_ms, tick.broker_delta_sec * 1000,
        )

    def _process_raw_tick(
        self,
        raw_tick: Dict[str, Any],
        symbol: str,
        *,
        observed_at: Optional[datetime],
        market_timing_ns: Optional[tuple[int, int, int]] = None,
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

        live_risk_attached = getattr(self, '_live_risk', None) is not None
        if live_risk_attached and raw_tick["connection_generation"] != self.source.connection_generation:
            self._refresh_attached_live_risk(observed_at)
            return
        tick = self.tick_classifier.classify(
            raw_tick,
            connection_generation=int(
                raw_tick["connection_generation"]
            ),
        )
        if market_timing_ns is not None:
            self._log_late_market_tick(tick, market_timing_ns)
        if is_file_source and self.feed_health_monitor.connection_generation == 0:
            if tick.exchange_ts is None:
                return
            self.feed_health_monitor.record_connection_event(
                status="SUBSCRIBED",
                connection_generation=tick.connection_generation,
                as_of=tick.exchange_ts,
            )
        # Queued entry observations are also engine events. Keep replay's
        # current event time advancing so finalization cannot use an older ACK.
        self._last_runtime_now = max(self._last_runtime_now or tick.ingest_ts, tick.ingest_ts)
        self._refresh_paper_entry(tick.ingest_ts)
        self._refresh_paper_exit(tick.ingest_ts)
        self._invalidate_live_view_if_needed(tick.ingest_ts)
        health = self.feed_health_monitor.record_tick(tick)
        capture = getattr(self, "_paper_exit_capture", None)
        if capture is not None:
            capture.record_tick(tick, health, self.active_position_id, market_timing_ns)
        if live_risk_attached:
            self._live_bid.observe(tick)
            self._refresh_attached_live_risk(tick.ingest_ts)
            health = self.feed_health_monitor.get_snapshot()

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
            if capture is not None:
                self.results_exporter.artifact_metadata["paper_session_id"] = capture.session_id
            self.results_exporter.file_output_directory = getattr(self, "_results_output_dir", None)
            if getattr(self, "_f32", None) is not None:
                self.results_exporter.zone_observations = self._f32.rows
            self.results_exporter.session_log_capture = getattr(
                self, "_session_log_capture", None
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

        # In Live Paper, fence even backlogged quotes using the current engine time.
        exit_at = tick.ingest_ts if self.config.get("run_profile") == "STREAM_PAPER" else event_time
        scheduled_exit = self._scheduled_session_exit(exit_at)
        if scheduled_exit is not None:
            reason, detail = scheduled_exit
            self._begin_graceful_shutdown(reason=reason, trigger_time=exit_at, detail=detail)
            if live_risk_attached:
                self._advance_live_entry_protection(tick.ingest_ts, settle_targets_only=True)
            return
        if self._shutdown_requested or self._flatten_reason is not None:
            if live_risk_attached:
                self._advance_live_entry_protection(tick.ingest_ts, settle_targets_only=True)
            self._progress_flatten(at=tick.ingest_ts)
            return

        working = getattr(self, "_paper_working", None)
        pending_buy = working if working is not None and working.entry_request is not None else None
        if (working is not None and pending_buy is None and health.price_exit_allowed
                and tick.exchange_ts is not None and tick.price is not None):
            self._progress_paper_order(tick)
        if not live_risk_attached:
            self._refresh_daily_risk(event_time, health.price_exit_allowed)
        self.strategy.observe_classified_tick(tick)

        strategy_ready, readiness_reasons = (
            self.strategy.get_entry_readiness()
        )
        health = self.feed_health_monitor.record_strategy_readiness(
            as_of=tick.ingest_ts,
            ready=strategy_ready,
            reasons=readiness_reasons,
        )

        evaluated_position_id = self.active_position_id
        entry_check = None
        if pending_buy is not None:
            request = pending_buy.entry_request
            entry_check = WorkingEntryCheck(
                request.quantity // request.contract.lot_size, pending_buy.previous_entry_time,
                allowed=False if pending_buy.entry_cancel_reason else None,
                reason=pending_buy.entry_cancel_reason or "",
            )
        protection = getattr(self, '_live_entry_protection', None) if live_risk_attached else None
        live_entry_check = protection.working_entry_check() if protection is not None else None
        if live_entry_check is not None:
            entry_check = live_entry_check
        permission = getattr(self.strategy, "entry_permission_engine", None)
        deferred = isinstance(permission, EmpiricalEntryPermission) and permission.defer_rule_audit
        if deferred:
            permission.pending_rule_audit = None
            permission.last_permission_duration_ns = None
        signal = None
        if tick.timestamp_valid:
            if entry_check is None:
                signal = self.strategy.evaluate_tick(tick, entry_health=health)
            else:
                signal = self.strategy.evaluate_tick(tick, entry_health=health, working_entry=entry_check)
        audit = permission.pending_rule_audit if deferred else None
        measured = deferred and permission.last_permission_duration_ns is not None
        decision_ready_ns = time.perf_counter_ns() if measured or capture is not None else None
        if capture is not None:
            capture.strategy_ready_ns = decision_ready_ns
            capture.signal_price = signal.price if signal is not None and signal.action == "BUY" else None
        intent_id = None
        if audit is not None:
            self._entry_diagnostic_pending = []
            if pending_buy is not None:
                intent_id = pending_buy.entry_request.intent_id
            elif live_entry_check is not None and protection._working_entry_reference is not None:
                intent_id = protection._working_entry_reference[0]
        try:
            if entry_check is not None:
                if pending_buy is not None:
                    self._cancel_paper_entry_if_needed(
                        tick.ingest_ts, health,
                        (entry_check.reason or "ENTRY_RULE_BLOCKED") if entry_check.allowed is False else None,
                    )
                if signal is not None and signal.action == "BUY":
                    signal = None  # This tick was evaluating the original order.

            self._resolve_tick_actions(
                signal,
                tick,
                health,
                evaluated_position_id=evaluated_position_id,
                live_entry_check=live_entry_check,
            )
            if (pending_buy is not None and entry_check.allowed is True
                    and self._paper_working is pending_buy and pending_buy.entry_cancel_reason is None
                    and health.entry_allowed and tick.price is not None and tick.exchange_ts is not None):
                self._advance_paper_order(Decimal(str(tick.price)), tick.exchange_ts, entry_tick=tick)
        finally:
            if capture is not None and audit is not None:
                capture.record_permission(audit, permission.last_decision, signal)
            if measured:
                self._publish_permission_diagnostic(
                    permission, audit, tick, signal, entry_check, intent_id, decision_ready_ns,
                )
        if not live_risk_attached:
            self._refresh_daily_risk(event_time, health.price_exit_allowed)
        if self.config.get("gate_b33") and (evaluated_position_id or self.active_position_id):
            from myQuant.live.paper_calibration import capture_tp1_indicators
            capture_tp1_indicators(self.position_manager, evaluated_position_id or self.active_position_id,
                                   self.strategy.signal_generator)

    def _process_operator_event(
        self,
        event: OperatorEngineEvent,
    ) -> None:
        if event.command == "FLATTEN":
            if self.config["data_source"]["kind"] != "FILE":
                self._last_runtime_now = runtime_now()
            self._begin_flatten(event.reason)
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
        if event.command == "DAILY_ALLOWANCE":
            at = (self.last_processed_time or self._last_runtime_now
                  if self.config["data_source"]["kind"] == "FILE" else runtime_now())
            try:
                if at is None:
                    raise ValueError("Daily risk has not started")
                if self.config.get("run_profile") == "STREAM_LIVE":
                    if self._live_risk is None:
                        raise JournalError("Live daily allowance requires the broker-backed risk path")
                    self._live_risk.authorize_allowance(
                        event.amount, event.request_id, event.trading_date,
                        at=at, **self._live_risk_inputs(at),
                    )
                    return
                self.position_manager.authorize_daily_allowance(
                    event.amount, event.request_id, event.trading_date, at,
                )
                self._refresh_daily_risk(at, self.feed_health_monitor.get_snapshot().price_exit_allowed)
            except (JournalError, ValueError) as exc:
                logger.warning("Daily allowance rejected date=%s request_id=%s: %s",
                               event.trading_date, event.request_id, exc)
            return
        if event.command == "ACKNOWLEDGE_RECOVERY":
            if getattr(getattr(self, "position_manager", None), "risk_recovery_blocked", False):
                logger.error("Recovery cannot be acknowledged: checkpoint ownership unresolved")
                return
            if self._recovery_needs_operator:
                self._recovery_needs_operator = False
                self.strategy.acknowledge_recovery()
                logger.warning("Operator acknowledged recovered position ownership")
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

    def _scheduled_session_exit(self, at: datetime) -> Optional[tuple[str, str]]:
        detail = self._get_session_exit_detail(at)
        if detail is not None:
            return "Session End", detail
        deadline = getattr(self, "_paper_run_deadline", None)
        if deadline is not None and time.monotonic() >= deadline:
            return "Paper Run Duration Reached", "One-hour Live Paper run limit reached"
        return None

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
        self._begin_flatten(self._shutdown_reason)
        protection = getattr(self, '_live_entry_protection', None)
        if (getattr(self, "is_live_rehearsal", False)
                and (protection is None or not protection.protective_sell_pending)):
            # Continue consuming events until an outstanding transport returns.
            # The finalizer still reports unresolved broker exposure.
            self.is_running = False

    def _progress_graceful_shutdown(self) -> None:
        """Compatibility entry point; Stop and Flatten share completion logic."""
        if not self._shutdown_requested:
            return
        self._progress_flatten()

    def _completion_blockers(self, at: Optional[datetime]) -> tuple[str, ...]:
        """The single flat-and-settled check; unknown state is never flat.

        Migration boundary: PositionManager still owns normal paper trades.
        Provider state is an additional veto, never a replacement empty book,
        and its quantity must not be summed or posted into PositionManager.
        Live adapters must validate broker state before returning this view.
        """
        journal = getattr(self, 'intent_journal', None)
        if self.config["run_profile"] == "STREAM_LIVE":
            status = self.broker_account_status(at)
            reasons = () if status.observation is None else status.observation.completion_blockers()
            if status.blocker is not None and status.blocker not in reasons:
                reasons += (status.blocker,)
            protection = getattr(self, '_live_entry_protection', None)
            if protection is not None and protection.protective_sell_pending:
                reasons += ("A protective broker write is still outstanding",)
            return reasons + (() if journal is None else journal.blockers())
        blockers = []
        if self.active_position_id is not None or self.position_manager.positions:
            blockers.append("Paper position is still open or not finalized")
        if self.position_manager.risk_recovery_blocked:
            blockers.append(PAPER_RECOVERY_BLOCKER)
        if at is None:
            return tuple(blockers + ["Execution observation time is unavailable"])
        try:
            orders = self.executor.orders()
            account = self.executor.account(at)
            if (not isinstance(orders, tuple) or not all(isinstance(o, OrderObservation) for o in orders)
                    or not isinstance(account, AccountObservation) or account.observed_at != at
                    or any(o.request.account_id != account.account_id or o.observed_at > at for o in orders)):
                raise ValueError("Inconsistent or non-current execution observation")
            if journal is not None:
                journal.observe_orders(orders)
            reconciliation_required = self.executor.reconciliation_required
            if type(reconciliation_required) is not bool:
                raise ValueError("Unknown reconciliation state")
            if reconciliation_required:
                blockers.append("Execution reconciliation is required")
            if account.positions:
                blockers.append("Execution provider still reports position exposure")
            paper_order = getattr(self, "_paper_working", None)
            if paper_order is not None and paper_order.order_id is None:
                side = 'Exit' if paper_order.exit_request is not None else 'Entry'
                blockers.append(f'{side} submission outcome is unknown; awaiting exact order identity')
            elif paper_order is not None and not any(
                order.order_id == paper_order.order_id and order.working for order in orders
            ):
                blockers.append("Paper order outcome has not been applied by the resolver")
            for order in orders:
                if not order.working:
                    continue
                if order.cancel_requested:
                    reason = ("Waiting for execution records after cancellation" if
                              order.cancel_confirmed_filled_quantity is not None else
                              "Waiting for cancellation confirmation")
                elif order.status == OrderStatus.SUBMISSION_UNKNOWN:
                    reason = "Submission outcome is unknown"
                elif order.order_id in self._flatten_cancel_attempted:
                    reason = "Cancellation did not settle the order; no automatic retry"
                else:
                    reason = "Order is still outstanding"
                blockers.append(f"{order.order_id}: {reason}")
        except Exception as exc:
            # Do not interpret a failed read, absent capability or stale snapshot
            # as an empty account. No local counter can certify live flatness.
            blockers.append(f"Execution provider state is unavailable ({type(exc).__name__})")
        return tuple(blockers) + (() if journal is None else journal.blockers())

    def _begin_flatten(self, reason: str, *, at: Optional[datetime] = None) -> None:
        """Persist an objective; a blocked close attempt does not consume it."""
        if threading.get_ident() != self._engine_thread_id:
            raise RuntimeError("Only the engine thread may request flattening")
        if self._flatten_reason is None:
            capture = getattr(self, "_paper_exit_capture", None)
            if capture is not None:
                capture.flatten_ready_ns = time.perf_counter_ns()
            self._flatten_reason = str(reason or "Manual Flatten")
            self._flatten_cancel_attempted.clear()
            self.strategy.cancel_pending_entry("FLATTEN_IN_PROGRESS")
        self._progress_flatten(at=at)

    def _progress_flatten(self, *, at: Optional[datetime] = None) -> None:
        """Advance on ticks/clocks; only settled state can complete the objective."""
        if self._flatten_reason is None:
            return
        if threading.get_ident() != self._engine_thread_id:
            raise RuntimeError("Only the engine thread may advance flattening")
        if at is None:
            at = (self._last_runtime_now or self.last_processed_time
                  or self._shutdown_trigger_time or self._run_start_time)
        journal = getattr(self, 'intent_journal', None)
        if journal is not None and at is not None:
            journal.request_flatten(self._flatten_reason, at)
        live = self.config['run_profile'] == 'STREAM_LIVE'
        protection = getattr(self, '_live_entry_protection', None) if live else None
        automatic_flatten = protection is not None and protection.automatic_flatten
        if at is not None:
            try:
                if automatic_flatten:
                    protection.advance_flatten(at)
                elif live:
                    cancellation = getattr(self.executor, 'buy_cancellation', None)
                    if journal is not None and cancellation is not None:
                        journal.cancel_live_entry(
                            cancellation, at=at, account_view=self.broker_account_view,
                            request_refresh=lambda: self.source.request_account_refresh(force=True),
                        )
                else:
                    self._cancel_paper_flatten_entries(at, journal)
            except Exception as exc:
                logger.error("[FLATTEN] broker or provider action could not progress: %s", type(exc).__name__)

        if not live:
            position_id = self.active_position_id
            if (
                position_id
                and position_id not in self.position_manager.positions
            ):
                self._finalize_position_if_closed("Flatten")
                position_id = self.active_position_id

            if position_id:
                self.close_position(self._flatten_reason, timestamp=at)
                self._finalize_position_if_closed("Flatten")
        blockers = self._completion_blockers(at)
        if blockers != self.completion_blockers:
            self.completion_blockers = blockers
            if blockers:
                logger.warning("[FLATTEN] waiting | %s", '; '.join(blockers))
        if blockers:
            if (
                self.is_running
                and self.config["run_profile"] == "STREAM_PAPER"
                and self._shutdown_requested
                and blockers == (PAPER_RECOVERY_BLOCKER,)
            ):
                # No current paper exposure or orders remain. Finalization
                # records the unresolved recovery and preserves the checkpoint.
                logger.warning("[SESSION EXIT] stopping paper capture with recovery unresolved")
                self.is_running = False
            return
        if automatic_flatten:
            protection.finish_flatten()
        if journal is not None:
            journal.clear_flatten()
        capture = getattr(self, "_paper_exit_capture", None)
        if capture is not None:
            capture.flatten_ready_ns = None
        logger.info("[FLATTEN] flat and settled | reason=%s", self._flatten_reason)
        self._flatten_reason = None
        self._flatten_cancel_attempted.clear()
        if self._stop_after_flatten:
            self.is_running = False

    def _cancel_paper_flatten_entries(self, at: datetime, journal) -> None:
        self._refresh_paper_entry(at)
        self._refresh_paper_exit(at)
        paper_order = getattr(self, "_paper_working", None)
        if (paper_order is not None and paper_order.order_id is not None
                and self.executor.get_order(paper_order.order_id).request.side == Side.BUY):
            self._cancel_working_paper_order(at)
        orders = self.executor.orders()
        if (not isinstance(orders, tuple)
                or not all(isinstance(o, OrderObservation) for o in orders)
                or any(o.observed_at > at for o in orders)):
            # A newer view needs the next engine clock, not a write
            # attempt using stale time. Do not consume the attempt yet.
            raise ValueError("Order view is not current for this engine time")
        for order in orders:
            if (order.working and order.request.side == Side.BUY and not order.cancel_requested
                    and order.order_id not in self._flatten_cancel_attempted
                    and not (paper_order is not None and paper_order.order_id == order.order_id
                             and paper_order.entry_cancel_attempted)):
                # Request only. Never fabricate a cancel confirmation or
                # resubmit an entry whose broker outcome is unknown.
                # Mark BEFORE calling: a timeout does not prove that the
                # cancellation was not sent. Repeated Stop is not retry permission.
                self._flatten_cancel_attempted.add(order.order_id)
                if journal is None:
                    self.executor.cancel(order.order_id, at)
                else:
                    journal.cancel(self.executor, order.order_id, at)

    def _process_engine_event(self, event: EngineEvent) -> None:
        if threading.get_ident() != self._engine_thread_id:
            raise RuntimeError(
                "Trading state may only be mutated by the authoritative engine thread"
            )
        if isinstance(event, PaperEntryObservationEngineEvent):
            if self.config['run_profile'] != 'FILE_PAPER' or self._paper_round_trip_contract is None:
                raise RuntimeError('Paper entry observations cannot enter a different execution profile')
            at = max(value for value in (event.order.observed_at, self._last_runtime_now,
                                         self.last_processed_time) if value is not None)
            self._last_runtime_now = at
            self._observe_paper_entry(event.intent_id, event.order, at)
            health = self.feed_health_monitor.on_clock(now=at, has_open_position=bool(self.active_position_id))
            if self._flatten_reason is not None:
                self._progress_flatten(at=at)
            else:
                self._cancel_paper_entry_if_needed(at, health)
            return
        if isinstance(event, PaperExitObservationEngineEvent):
            if self.config['run_profile'] != 'FILE_PAPER' or self._paper_round_trip_contract is None:
                raise RuntimeError('Paper exit observations cannot enter a different execution profile')
            at = max(value for value in (event.order.observed_at, self._last_runtime_now,
                                         self.last_processed_time) if value is not None)
            self._last_runtime_now = at
            if self._observe_paper_exit(event.intent_id, event.order, at):
                self._finalize_position_if_closed(event.order.request.reason)
            self.feed_health_monitor.on_clock(now=at, has_open_position=bool(self.active_position_id))
            if self._flatten_reason is not None:
                self._progress_flatten(at=at)
            return
        if isinstance(event, RawTickEngineEvent):
            observed_at = None
            market_timing_ns = None
            if self.config["data_source"]["kind"] != "FILE":
                observed_at = runtime_now()
                if event.transport_timing_ns is not None:
                    market_timing_ns = (*event.transport_timing_ns, time.perf_counter_ns())
                    callback, queued, picked_up = market_timing_ns
                    if hasattr(self, "_entry_latency_peaks") and callback <= queued <= picked_up:
                        tick_id = self._engine_tick_count + 1
                        self._note_entry_latency("callback_to_queue", queued - callback, tick_id)
                        self._note_entry_latency("queue_to_engine", picked_up - queued, tick_id)
                self._last_runtime_now = observed_at
                if hasattr(self.source, "record_engine_tick"):
                    self.source.record_engine_tick(observed_at)
            elif (self.config.get("gate_b33") or "gate_c13" in self.config
                  or self.config.get("risk", {}).get("zone_sizing", {}).get("enabled")):
                # Stable ordinal even when several CSV ticks share one timestamp.
                self.position_manager.paper_tick_number = self._engine_tick_count + 1
            if self._engine_tick_count == 0:
                logger.info("[ENGINE] Processing first queued market tick")
            capture = getattr(self, "_paper_exit_capture", None)
            if capture is not None:
                capture.record_position(self.active_position_id, observed_at)
                capture.begin_tick()
            try:
                self._process_raw_tick(
                    dict(event.raw_tick),
                    event.symbol,
                    observed_at=observed_at,
                    market_timing_ns=market_timing_ns,
                )
                if capture is not None:
                    capture.record_position(self.active_position_id, observed_at, tick=capture.tick_count)
            finally:
                if capture is not None:
                    capture.finish_tick()
            self._engine_tick_count += 1
            if self._engine_tick_count == 1:
                logger.info("[ENGINE] First queued market tick processed")
            return
        if isinstance(event, (ProtectiveSellDispatchResult, FlattenCancelDispatchResult)):
            at = runtime_now()
            self._live_entry_protection.complete_protective_sell(event, at)
            self._record_live_trade_completion(at)
            self._publish_live_exit_history(at)
            if self._shutdown_requested and getattr(self, "is_live_rehearsal", False):
                self.is_running = False
            return
        if isinstance(event, BrokerUpdateEvent):
            now = runtime_now()
            self._last_runtime_now = now
            self._process_broker_update(event, now)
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
        protection = getattr(self, '_live_entry_protection', None)
        if protection is not None:
            protection.close_protective_sell_worker()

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

        # EOF, run_once, or an exception can reach cleanup without a graceful
        # Stop completing. Cleanup must report unresolved execution, not certify
        # flatness merely because disconnect/export eventually finished.
        self._flatten_reason = self._flatten_reason or f"{final_reason} Finalizer"
        check_time = self._last_runtime_now or end_time
        try:
            self._progress_flatten(at=check_time)
        except Exception as exc:
            self._record_finalization_error("final_flatten", exc)
        self.completion_blockers = self._completion_blockers(check_time)
        if self.completion_blockers:
            error = "execution_unresolved: " + '; '.join(self.completion_blockers)
            self.finalization_errors.append(error)
            logger.critical("[SESSION EXIT] %s", error)

        capture = getattr(self, "_paper_exit_capture", None)
        if capture is not None:
            try:
                capture.record_position(self.active_position_id, check_time)
                capture.record_risk(check_time, stage="end")
                capture.close(
                    at=check_time, reason=final_reason, requested_at=self._shutdown_trigger_time,
                    blockers=self.completion_blockers,
                )
            except Exception as exc:
                self._record_finalization_error("paper_exit_evidence", exc)
            finally:
                self.position_manager.paper_capture = None
                self._paper_exit_capture = None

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
                "STOPPED_UNRESOLVED" if self.completion_blockers else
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
            journal = getattr(self, 'intent_journal', None)
            if journal is not None:
                journal.close()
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
        self._invalidate_live_view_if_needed(now)
        if getattr(self.source, 'broker_updates_active', False):
            self.source.request_account_refresh(force=force_reconciliation)

    def broker_account_status(self, at: datetime | None) -> BrokerAccountStatus:
        """Expose the shared observation, its usability and the last verified facts.

        Angel One is the sole authority for live orders, positions and fills.
        Every live feature must consume the same broker status published by
        the account worker and engine reconciliation. Use broker_account_view
        for execution decisions and route refresh requests through the shared
        worker. The journal tracks intent and ownership, the position manager
        projects fills, and last verified facts are for display only.
        """
        status = self._broker_state
        view = status.observation
        if view is None:
            return status
        if (not getattr(self.source, 'broker_updates_active', False)
                or not self.source.is_broker_account_current(status.revision)):
            return BrokerAccountStatus(revision=status.revision, last_verified=status.last_verified)
        if (at is None or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()
                or not 0 <= (at - view.as_of).total_seconds()
                <= float(self.config["feed_health"]["max_reconciliation_staleness_sec"])):
            return replace(status, observation=None, blocker='Broker account state is stale')
        return status

    def broker_account_view(self, at: datetime) -> Optional[BrokerAccountView]:
        return self.broker_account_status(at).execution_view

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

    def _note_entry_latency(self, stage, duration_ns, tick_id):
        samples = self._entry_latency_samples.get(stage)
        if samples is None:
            samples = self._entry_latency_samples[stage] = deque(maxlen=20_000)
        samples.append(duration_ns)
        peak = self._entry_latency_peaks.get(stage)
        if peak is None or duration_ns > peak[0]:
            self._entry_latency_peaks[stage] = (duration_ns, tick_id)

    def _publish_permission_diagnostic(self, permission, audit, tick, signal, check, intent_id, ready_ns):
        finished_ns = time.perf_counter_ns()
        tick_id = self._engine_tick_count + 1
        self._note_entry_latency("rule_evaluation", permission.last_permission_duration_ns, tick_id)
        self._note_entry_latency("decision_to_workflow_return", finished_ns - ready_ns, tick_id)
        records = self._entry_diagnostic_pending
        self._entry_diagnostic_pending = None
        permission.pending_rule_audit = None
        if audit is None:
            return

        try:
            decision = permission.last_decision
            decision_facts = {
                key: decision.telemetry.get(key)
                for key in (
                    "avoid_rule_ids", "avoid_action", "avoid_reasons", "avoid_unresolved",
                    "avoid_warning_rule_ids", "avoid_warning_reasons", "entry_classification",
                    "matched_entry_rule_id", "permission_source",
                )
            }
            decision_facts.update(
                permission_allowed=decision.allowed, permission_lots=decision.lots,
                permission_bsl_points=decision.bsl_points, permission_size_scalar=decision.size_scalar,
            )
            if "zone_sizing" in decision.telemetry:
                decision_facts["zone_sizing"] = decision.telemetry["zone_sizing"]
            if "parent_protection" in decision.telemetry:
                decision_facts["parent_protection"] = decision.telemetry["parent_protection"]
            if "apple_recovery" in decision.telemetry:
                decision_facts["apple_recovery"] = decision.telemetry["apple_recovery"]
            avoid_funnel = decision.telemetry.get("avoid_rule_funnel") or {}
            if "apple_quality_rule_results" in avoid_funnel:
                decision_facts["apple_quality_rule_results"] = avoid_funnel["apple_quality_rule_results"]
            # These fields are scalars or lists of decision-owned values. The
            # engine never mutates their contents after returning the decision.
            market_window = self.strategy._preentry_market_window
            window = market_window.snapshot()
            warning_rule_ids = decision_facts["avoid_warning_rule_ids"]
            if warning_rule_ids:
                p1_shadow_ema = market_window.p1_shadow_ema_metrics(warning_rule_ids)
                if p1_shadow_ema:
                    decision_facts["p1_shadow_ema"] = p1_shadow_ema
            candidate_metrics = market_window.entry_candidate_metrics(
                audit.matched_entry_rule_id, audit.features.ema_gap_delta_last5,
                audit.features.entry_atr, timestamp=audit.timestamp,
            )
            if candidate_metrics:
                candidate_metrics.update(audit.features.entry_quality_telemetry())
                decision_facts["matched_avoid_rule_ids"] = avoid_funnel.get("matched_rule_ids", [])
                decision_facts["entry_candidate_metrics"] = {
                    **candidate_metrics, "candidate_price": tick.price,
                    "candidate_side": audit.features.side,
                }
            apple_preentry = market_window.apple_metric_aliases(audit.matched_entry_rule_id, candidate_metrics)
            if apple_preentry:
                decision_facts["apple_preentry"] = {
                    **apple_preentry, "candidate_price": tick.price,
                    "candidate_side": audit.features.side,
                }
            # The order workflow has returned. Capture the original permitted
            # entry once, never a working BUY recheck or a later fill tick.
            rules = audit.avoid_rules
            protection = decision.telemetry.get("apple_protection")
            if protection is not None:
                # FILE_PAPER already measured the original tick before permission.
                decision_facts["apple_preentry"].update(protection)
            elif (decision.allowed and check is None and rules and rules.apple_warnings
                    and audit.matched_entry_rule_id == rules.apple_spec["apple_target"]
                    and market_window.last == audit.timestamp):
                observation = AppleObservation.capture(market_window, self.strategy.tick_count, audit)
                decision_facts["_apple_observation"] = observation
                # An immediate fill is already staged here. A delayed fill
                # retains the same audit on the pending entry until execution.
                pending = getattr(self.strategy, "_pending_entry_analysis_event", None)
                for entry in (*(records or ()), pending):
                    if entry and entry.get("_rule_audit") is audit:
                        entry["_apple_observation"] = observation
            if check is None and getattr(self, "_f32", None) is not None:
                try:
                    self._f32.decision(audit, decision, market_window, self.strategy.tick_count,
                                       records, self.strategy._pending_entry_analysis_event)
                except Exception:
                    self._entry_diagnostic_failed += 1
            if decision_facts["permission_source"] == "AVOID_RULE":
                window.update(self.strategy._preentry_market_window.rebound_snapshot())
            self._queue_entry_telemetry(
                "permission", (audit, tick_id, tick.ingest_ts, tick.price, decision.reason,
                               decision_facts, window, check is not None, intent_id,
                               signal.reason if signal is not None and signal.action == "HOLD" else None),
            )
        except Exception:
            # Diagnostics are observational, including snapshot construction.
            self._entry_diagnostic_failed += 1
        finally:
            self._note_entry_latency("diagnostic_handoff", time.perf_counter_ns() - finished_ns, tick_id)
            for event in records or ():
                self.enqueue_entry_telemetry(event)

    def _queue_entry_telemetry(self, kind, event):
        try:
            self.entry_telemetry_queue.put_nowait((kind, time.perf_counter_ns(), event))
        except queue.Full:
            if kind == "permission":
                self._entry_diagnostic_dropped += 1
            else:
                self.entry_telemetry_dropped += 1

    def enqueue_entry_telemetry(self, event: dict) -> None:
        self._queue_entry_telemetry("executed", dict(event))

    def enqueue_executed_entry_telemetry(self, position_id: str, executed_qty: int) -> None:
        event = self.strategy.pop_pending_entry_analysis_event(
            position_id=position_id,
            executed_qty=int(executed_qty),
        )
        if getattr(self, "_f32", None) is not None:
            try:
                self._f32.filled(event, self.position_manager, position_id)
            except Exception:
                self._entry_diagnostic_failed += 1
        if event is None:
            logger.error(
                "[ENTRY_ANALYSIS_MISSING] position=%s | executed_qty=%s",
                position_id,
                executed_qty,
            )
            return
        pending = getattr(self, "_entry_diagnostic_pending", None)
        if pending is not None:
            pending.append(event)
        else:
            self.enqueue_entry_telemetry(event)

    def _write_entry_diagnostic(self, timestamp, source, label, payload):
        capture = getattr(self, "_session_log_capture", None)
        if capture is not None:
            message = (payload if isinstance(payload, str)
                       else json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str))
            capture.append_entry_diagnostic(
                f"{timestamp} [INFO] {source}: [{label}] {message}",
            )

    def _write_permission_diagnostic(self, item):
        audit, tick_id, at, price, reason, facts, window, working, intent_id, rejected = item
        if getattr(self, "c21_audits", None) is not None:
            self.c21_audits.append((audit, tick_id, facts["avoid_action"],
                                    facts["permission_allowed"], facts["avoid_rule_ids"]))
        _, funnel = audit.entry_rules.match_with_funnel(audit.features)
        record = EmpiricalEntryPermission.record_rule_funnel(
            audit.summary, funnel, audit.entry_decision_id, audit.timestamp,
        )
        record.update(
            **{key: facts[key] for key in ("permission_allowed", "permission_lots",
                                          "permission_bsl_points", "permission_size_scalar")},
            reason=reason, engine_tick=tick_id, intent_id=intent_id, working_entry=working,
            config_hash=self.rules_snapshot.get("config_hash"),
            entry_rules_sha256=self.rules_snapshot.get("entry", {}).get("sha256"),
            avoid_rules_sha256=self.rules_snapshot.get("avoid", {}).get("sha256"),
        )
        source = "myQuant.core.empirical_entry_permission"
        if "zone_sizing" in facts:
            record["zone_sizing"] = facts["zone_sizing"]
        timestamp = at.isoformat(timespec="milliseconds")
        decision_at = audit.timestamp or at
        if facts.get("p1_shadow_ema"):
            record["p1_shadow_ema"] = facts["p1_shadow_ema"]
        observation = facts.pop("_apple_observation", None)
        if observation is not None:
            observation.annotate(facts["apple_preentry"], facts)
            record["avoid_warning_rule_ids"] = facts["avoid_warning_rule_ids"] or []
            record["avoid_warning_reasons"] = facts["avoid_warning_reasons"] or []
        if "apple_recovery" in facts:
            record["apple_recovery"] = facts["apple_recovery"]
        if "parent_protection" in facts:
            record["parent_protection"] = facts["parent_protection"]
            record["avoid_rule_ids"] = facts["avoid_rule_ids"] or []
        if facts.get("apple_preentry"):
            record["apple_preentry"] = facts["apple_preentry"]
            record["avoid_rule_ids"] = facts["avoid_rule_ids"] or []
        if facts.get("entry_candidate_metrics"):
            record["entry_candidate_metrics"] = facts["entry_candidate_metrics"]
            record["avoid_rule_ids"] = facts["avoid_rule_ids"] or []
            record["avoid_action"] = facts["avoid_action"]
        if "matched_avoid_rule_ids" in facts:
            record["matched_avoid_rule_ids"] = facts["matched_avoid_rule_ids"]
            record["avoid_unresolved"] = facts["avoid_unresolved"] or []
            record["avoid_warning_rule_ids"] = facts["avoid_warning_rule_ids"] or []
            record["avoid_warning_reasons"] = facts["avoid_warning_reasons"] or []
        if "apple_quality_rule_results" in facts:
            record["apple_quality_rule_results"] = facts["apple_quality_rule_results"]
        self._write_entry_diagnostic(timestamp, source, "EPE_RULE_FUNNEL", record)
        if rejected is not None and facts.get("permission_source") == "AVOID_RULE":
            # Use the decision facts and the frozen feature inputs, including
            # fields older block evidence did not retain for replay.
            snapshot = {**window, **asdict(audit.features)}
            snapshot.update(atr_relative_delta5=audit.features.atr_relative_delta5,
                            session_high_drawdown=audit.features.session_high_drawdown,
                            recent_high_distance_atr=audit.features.recent_high_distance_atr)
            snapshot.update(audit.features.entry_quality_telemetry())
            ids = facts["avoid_rule_ids"] or []
            dedupe_features = {key: value for key, value in snapshot.items() if not key.startswith("rebound_")}
            if self.strategy._avoid_rule_block_is_new(
                decision_at, ids, facts.get("entry_classification"), facts.get("matched_entry_rule_id"),
                dedupe_features, self._entry_avoid_log_cache,
            ):
                self._write_entry_diagnostic(timestamp, "myQuant.core.liveStrategy.analysis",
                    "AVOID_RULE_BLOCK", {
                        **facts, "event": "AVOID_RULE_BLOCK", "schema_version": "AVOID_RULE_BLOCK_V2",
                        "timestamp": decision_at.isoformat(), "entry_decision_id": audit.entry_decision_id,
                        "avoid_rule_id": ids[0] if ids else None, "reason": reason,
                        "canonical_features": snapshot, "engine_tick": tick_id,
                    })
        if rejected is not None:
            self._write_entry_diagnostic(timestamp, __name__, "SIGNAL REJECTED",
                f"action=HOLD | ts={decision_at.isoformat()} | price={price:.2f} | reason={rejected}")

    def _write_entry_shadow_diagnostic(self, event: dict) -> None:
        decision = event["decision_telemetry"]
        execution = event["execution_telemetry"]
        observation = event.pop("_apple_observation", None)
        if observation is not None:
            observation.annotate(event["analysis_telemetry"], decision)
        elif "apple_protection" in decision:
            event["analysis_telemetry"].update(decision["apple_protection"])
        unresolved = decision.get("avoid_unresolved") or []
        unresolved_ids = {item["rule_id"] for item in unresolved}
        matched = [
            rule_id for rule_id in decision.get("avoid_warning_rule_ids") or []
            if rule_id not in unresolved_ids
        ]
        payload = {
            "schema_version": "ENTRY_SHADOW_V1",
            "timestamp": event["timestamp"],
            "entry_decision_id": decision.get("entry_decision_id"),
            "position_id": execution["position_id"],
            "matched_entry_rule_id": decision.get("matched_entry_rule_id"),
            "matched_shadow_rule_ids": matched,
            "avoid_unresolved": unresolved,
        }
        if observation is not None:
            payload.update(observation.result[0])
        elif "apple_protection" in decision:
            payload.update(decision["apple_protection"])
        p1_shadow_ema = event.get("analysis_telemetry", {}).get("p1_shadow_ema")
        if p1_shadow_ema:
            payload["p1_shadow_ema"] = p1_shadow_ema
        self._write_entry_diagnostic(event["timestamp"], __name__, "ENTRY_SHADOW", payload)

    def _entry_telemetry_writer(self) -> None:
        while not self._entry_telemetry_stop.is_set() or not self.entry_telemetry_queue.empty():
            try:
                kind, queued_ns, event = self.entry_telemetry_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            started_ns = time.perf_counter_ns()
            tick_id = event[1] if kind == "permission" else None
            try:
                if kind == "permission":
                    self._write_permission_diagnostic(event)
                    self._entry_diagnostic_written += 1
                else:
                    if "execution_telemetry" in event:
                        self._write_entry_shadow_diagnostic(event)
                        if getattr(self, "_f32", None) is not None:
                            try:
                                self._f32.annotate(event)
                            except Exception:
                                self._entry_diagnostic_failed += 1
                                event["analysis_telemetry"]["f32"] = {"reason": "observation_failed"}
                    audit = event.pop("_rule_audit", None)
                    if audit is not None and getattr(self, "_session_log_capture", None) is not None:
                        telemetry = event["decision_telemetry"]
                        _, telemetry["rule_match_funnel"] = audit.entry_rules.match_with_funnel(audit.features)
                        avoid_funnel = audit.avoid_funnel()
                        if avoid_funnel is not None:
                            telemetry["avoid_rule_funnel"] = avoid_funnel
                    self._write_entry_diagnostic(event["timestamp"], __name__, "ENTRY_ANALYSIS", event)
                    self.entry_telemetry_written += 1
            except Exception:
                if kind == "permission":
                    self._entry_diagnostic_failed += 1
                else:
                    self._entry_execution_telemetry_failed += 1
            finally:
                if tick_id is not None:
                    self._note_entry_latency("writer_queue", started_ns - queued_ns, tick_id)
                    self._note_entry_latency("writer_format_and_write", time.perf_counter_ns() - started_ns, tick_id)
                self.entry_telemetry_queue.task_done()

    def flush_entry_telemetry(self, timeout_seconds: float = 5.0) -> None:
        if self._entry_telemetry_flushed:
            return

        self._entry_telemetry_stop.set()
        # An accelerated study replay can finish with queued diagnostics.
        # Once trading has stopped, allow another interval only while the
        # backlog shrinks. A stalled writer still fails the evidence check.
        drain_batch = (self.config.get("run_profile") == "FILE_PAPER"
                       and ("gate_b33" in self.config or "gate_c13" in self.config)
                       and timeout_seconds > 0)
        pending = self.entry_telemetry_queue.qsize()
        while True:
            self._entry_telemetry_thread.join(timeout=float(timeout_seconds))
            writer_active = self._entry_telemetry_thread.is_alive()
            remaining = self.entry_telemetry_queue.qsize()
            if not drain_batch or not writer_active or remaining >= pending:
                break
            pending = remaining
        self._entry_telemetry_flushed = True

        missing = (self._entry_diagnostic_dropped + self._entry_diagnostic_failed
                   + self.entry_telemetry_dropped + self._entry_execution_telemetry_failed)
        incomplete = writer_active or bool(missing) or bool(remaining)
        capture = getattr(self, "_session_log_capture", None)
        if isinstance(capture, SessionLogCapture):
            capture.entry_diagnostics_complete = not incomplete
        logger.log(logging.WARNING if incomplete else logging.INFO,
            "[ENTRY_DIAGNOSTICS_SUMMARY] complete=%s | candidates=%d | candidate_dropped=%d | "
            "candidate_failed=%d | entries=%d | entry_dropped=%d | entry_failed=%d | "
            "pending=%d | worker_active=%s | workbook_capture=%s",
            capture is not None and not incomplete, self._entry_diagnostic_written, self._entry_diagnostic_dropped,
            self._entry_diagnostic_failed, self.entry_telemetry_written, self.entry_telemetry_dropped,
            self._entry_execution_telemetry_failed, remaining, writer_active,
            capture is not None,
        )
        logger.info("[ENTRY_ANALYSIS_SUMMARY] written=%d | dropped=%d",
                    self.entry_telemetry_written if capture is not None else 0, self.entry_telemetry_dropped)
        permission = getattr(self.strategy, "entry_permission_engine", None)
        if not writer_active and isinstance(permission, EmpiricalEntryPermission) and permission.defer_rule_audit:
            permission.log_rule_funnel_summary()
        stats = {}
        for stage in list(self._entry_latency_samples):
            if writer_active and stage.startswith("writer_"):
                continue
            ordered = sorted(self._entry_latency_samples[stage])
            peak, tick_id = self._entry_latency_peaks[stage]
            stats[stage] = {
                "samples": len(ordered), "max_tick": tick_id, "max_ms": round(peak / 1e6, 3),
                "p50_ms": round(ordered[math.ceil(len(ordered) * .50) - 1] / 1e6, 3),
                "p95_ms": round(ordered[math.ceil(len(ordered) * .95) - 1] / 1e6, 3),
            }
        if stats:
            logger.info("[ENTRY_LATENCY_SUMMARY] %s", json.dumps(stats, separators=(",", ":")))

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
        """Wait for cleanup, not proof of flatness; inspect completion_blockers/errors."""
        return self._shutdown_complete.wait(timeout=timeout)

    def start(
        self,
        run_once: bool = False,
        result_box: Any = None,
        performance_callback: Any = None,
    ) -> None:
        """Run the one authoritative trading-engine event loop."""
        journal = getattr(self, 'intent_journal', None)
        try:
            self.executor.preflight()
        except Exception:
            if journal is not None:
                journal.close()
            raise
        if self.config['run_profile'] == 'STREAM_LIVE' and journal is None:
            raise RuntimeError('Live execution requires an account-scoped intent journal')
        if journal is not None:
            journal.ensure_open()
            if self.config['run_profile'] == 'FILE_PAPER' and journal.state['entry_claim'] is not None:
                known_ids = {action['order_id'] for action in journal.state['orders'].values() if action['order_id']}
                current_ids = {order.order_id for order in self.executor.orders()}
                if not known_ids or not known_ids.issubset(current_ids):
                    journal.close()
                    self.flush_entry_telemetry()
                    raise RuntimeError('Journal recovery needs the original paper provider state; a fresh simulator cannot certify prior execution')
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
        self._flatten_reason = None
        self._flatten_cancel_attempted = set()
        self.completion_blockers = ()
        self.is_running = True
        if journal is not None and journal.state['flatten'] is not None:
            # Restart resumes the saved objective. Broker/provider observations
            # still establish all current orders and exposure independently.
            self._flatten_reason = journal.state['flatten']['reason']
            self._stop_after_flatten = True
            self._shutdown_requested = True
            self._shutdown_reason = 'Recovered Flatten'
        self.performance_callback = performance_callback
        self.nan_streak = 0
        self.nan_threshold = self.config['strategy']['nan_streak_threshold']
        self.nan_recovery_threshold = self.config['strategy']['nan_recovery_threshold']
        self.consecutive_valid_ticks = 0
        self.result_box = result_box
        self.run_once = run_once
        self._session_log_capture = None
        self._paper_run_deadline = None
        if self.config["run_profile"] == "STREAM_PAPER" and self.config.get("paper_one_hour_limit"):
            self._paper_run_deadline = time.monotonic() + 3600
            logger.info("[LIVE PAPER] One-hour run limit enabled from engine startup")
        if not self.skip_excel_export and getattr(self, "capture_workbook_logs", True):
            try:
                self._session_log_capture = SessionLogCapture()
            except OSError:
                logger.exception("Could not start complete workbook log capture")
        try:
            if self.config["run_profile"] == "STREAM_PAPER":
                recovery_now = runtime_now()
                self._last_runtime_now = recovery_now
                recovery = self.position_manager.initialize_recovery(
                    recovery_now
                )
                self._reconcile_recovery(recovery)
                self._refresh_daily_risk(recovery_now, False)

            self.source.on_tick_callback = self._enqueue_raw_tick_event
            self.source.on_connection_event = self._enqueue_connection_event
            if self.config["data_source"]["kind"] == "FILE":
                self.source.connect()
            else:
                connection_now = runtime_now()
                self._last_runtime_now = connection_now
                self.source.connect(connection_now)
                if self.config["run_profile"] == "STREAM_PAPER":
                    self._start_paper_exit_capture()
                if self.config["run_profile"] == "STREAM_LIVE":
                    self.capital.bind_connection(
                        self.source.get_account_connection()
                    )
                    self.source.start_broker_updates(self._enqueue_broker_update, self.capital)
                    self._refresh_live_account_health(
                        connection_now,
                        force_reconciliation=True,
                    )
            logger.info(
                "Trading session started with one authoritative engine loop"
            )
            self._run_engine_loop()
        finally:
            try:
                self._finalize_session()
            finally:
                if self._session_log_capture is not None:
                    self._session_log_capture.detach()
    
    def _start_paper_exit_capture(self) -> None:
        from myQuant.live.paper_exit_capture import PaperExitCapture

        try:
            status_reader = getattr(self.source, "get_tick_capture_status", None)
            tick_capture = status_reader() if callable(status_reader) else None
            path = tick_capture.get("path") if isinstance(tick_capture, Mapping) else None
            if path and self.contract_snapshot is not None:
                self._paper_exit_capture = PaperExitCapture(
                    path, self.config, self.contract_snapshot, self.position_manager,
                    recorder=getattr(self.source, "market_recorder", None), rules=self.rules_snapshot)
                self.position_manager.paper_capture = self._paper_exit_capture
                self._paper_exit_capture.record_risk(self._last_runtime_now, stage="start")
        except (OSError, ValueError, RuntimeError):
            self.finalization_errors.append("paper_exit_evidence: initialization failed")
            logger.exception("[PAPER EXIT CAPTURE] Could not start optional evidence capture")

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
        if getattr(self, "_paper_round_trip_contract", None) is not None:
            # A clock can request an exit after the trusted quote arrived.
            # Preserve that quote's price, but submit/fill at current engine time
            # so a preceding cancellation is never followed by a dated-back sell.
            execution_time = timestamp if timestamp is not None else trusted_tick.ingest_ts
            closed = self._close_paper_position(
                position_id, float(trusted_tick.price),
                self.position_manager.positions[position_id].current_quantity,
                execution_time, reason, execution_time,
            )
        else:
            closed = self.position_manager.close_position_full(
                position_id, float(trusted_tick.price), close_timestamp, reason, trusted_tick.ingest_ts,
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
