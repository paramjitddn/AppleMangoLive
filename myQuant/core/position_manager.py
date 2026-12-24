"""
core/position_manager.py - Unified Position Manager for Backtest & Live Trading

Handles:
- Long-only, intraday-only position management
- F&O support with lot sizes and tick sizes
- Advanced order type simulation
- Tiered take-profits with partial exits
- Trailing stop loss management
- Commission and cost modeling
- Risk management and capital tracking
"""

from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
from typing import Callable, Dict, List, Mapping, Optional, Tuple, Any, cast, Union
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum
import logging
import uuid
from time import perf_counter_ns
import os
from pathlib import Path
from types import MappingProxyType

# Custom JSON Encoder to handle datetime, Enums, and UUIDs
class PantherJSONEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, datetime):
            return obj.isoformat()
        if isinstance(obj, Enum):
            return obj.value
        if isinstance(obj, uuid.UUID):
            return str(obj)
        return super().default(obj)
from myQuant.utils.config_helper import ConfigAccessor, calculate_config_hash
from myQuant.utils.clock import trading_date
from myQuant.core.daily_risk import DailyRisk
from myQuant.core.zone_sizing import zone_policy, size as size_zone
from myQuant.core.transaction_costs import (
    CHARGE_KEYS as PAPER_CHARGE_KEYS, order_costs as paper_order_costs,
    affordable_lots, decimal_rates,
)
from myQuant.utils.time_utils import session_exit_cutoff
from myQuant.live.bsl_protection import tp1_stop_level
from myQuant.live.execution_contract import Fill, FundsObservation, OrderObservation, OrderRequest, OrderStatus, Side, identifier
from myQuant.live.execution_updates import ExecutionReconciliationRequired

logger = logging.getLogger(__name__)

CHECKPOINT_SCHEMA_VERSION = 4
CHECKPOINT_ENABLED_RUN_PROFILES = frozenset({"STREAM_LIVE", "STREAM_PAPER"})


@dataclass(frozen=True)
class RecoveryOutcome:
    recovered_position_ids: Tuple[str, ...] = ()
    needs_operator: bool = False
    reason: Optional[str] = None
    checkpoint_time: Optional[datetime] = None

def compute_number_of_lots(
    cfg_accessor: ConfigAccessor,
    sizing_capital: float,
    entry_price: float,
    stop_loss_price: float,
    lot_size_override: Optional[int] = None,
) -> int:
    """Return affordable lots, applying a per-trade risk cap when configured."""
    try:
        sizing_capital = float(sizing_capital)
        entry_price = float(entry_price)
        stop_loss_price = float(stop_loss_price)
        if sizing_capital <= 0.0 or entry_price <= 0.0:
            return 0
        if entry_price > 10000:
            logger.warning(
                f"Rejecting trade: price={entry_price:,.2f} appears "
                "incorrect for options trading"
            )
            return 0

        units_per_lot_obj = (
            lot_size_override
            if lot_size_override is not None
            else cfg_accessor.get_current_instrument_param("lot_size")
        )
        if units_per_lot_obj is None:
            logger.warning(
                "compute_number_of_lots: lot_size is unavailable"
            )
            return 0
        units_per_lot = int(
            float(cast(Union[int, float, str], units_per_lot_obj))
        )
        margin_per_lot = units_per_lot * entry_price
        stop_distance = entry_price - stop_loss_price
        if margin_per_lot <= 0.0 or stop_distance <= 0.0:
            logger.warning(
                "Risk sizing requires a stop loss below entry price"
            )
            return 0

        risk_per_trade_percent = float(
            cfg_accessor.get_risk_param("risk_per_trade_percent")
        )
        cash = Decimal(str(sizing_capital))
        entry = Decimal(str(entry_price))
        budget = cash * Decimal(str(risk_per_trade_percent)) / 100 if risk_per_trade_percent else None
        return affordable_lots(
            int(cash // (entry * units_per_lot)), units_per_lot, entry, Decimal(str(stop_loss_price)),
            decimal_rates(cfg_accessor.get('risk')), cash=cash, risk_budget=budget,
        )
    except Exception:
        logger.exception("compute_number_of_lots failed")
        return 0


def take_profit_quantity(position, available_quantity, fraction, *, final):
    """Apply the existing whole-lot allocation to a take-profit leg."""
    if final:
        return available_quantity
    total_lots = position.initial_quantity // position.lot_size
    lots_to_exit = max(1, int(total_lots * fraction))
    return min(lots_to_exit, available_quantity // position.lot_size) * position.lot_size


class PositionType(Enum):
    LONG = "LONG"  # Only long supported

class PositionStatus(Enum):
    OPEN = "OPEN"
    PARTIALLY_CLOSED = "PARTIALLY_CLOSED"
    CLOSED = "CLOSED"

class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"
    SL_M = "SL-M"

class ExitReason(Enum):
    TAKE_PROFIT_1 = "Take Profit 1"
    TAKE_PROFIT_2 = "Take Profit 2"
    TAKE_PROFIT_3 = "Take Profit 3"
    TAKE_PROFIT_4 = "Take Profit 4"
    STOP_LOSS = "Base SL"  # Standardized to "Base SL" throughout codebase
    TRAILING_STOP = "Trailing Stop"
    Momentum_Exit = "Momentum Exit"
    SESSION_END = "Session End"
    STRATEGY_EXIT = "Strategy Exit"
    TP2_RATCHET = "TP2 Ratchet"

@dataclass
class Position:
    position_id: str
    symbol: str
    entry_time: datetime
    entry_price: float
    initial_quantity: int
    current_quantity: int
    lot_size: int
    tick_size: float
    entry_decision_id: Optional[str] = None

    stop_loss_price: Optional[float] = None
    base_sl_enabled: bool = True
    tp_levels: List[float] = field(default_factory=list)
    tp_percentages: List[float] = field(default_factory=list)
    tp_executed: List[bool] = field(default_factory=list)
    
    # Cascading CTS (Conditional Trailing Stop) State
    cascading_cts_enabled: bool = False
    cts_timers_seconds: List[int] = field(default_factory=list)
    cts_current_leg_index: int = 0
    cts_leg_start_time: Optional[datetime] = field(default=None)
    cts_leg_expiry_time: Optional[datetime] = field(default=None)

    # Entry-time context and durable state for selective pre-CTS failure
    # management.  Values are JSON-safe so the policy survives checkpoints.
    early_failure_context: Dict[str, Any] = field(default_factory=dict)
    early_failure_stage: int = 0
    early_failure_reduce_applied: bool = False

    trailing_enabled: bool = False
    trailing_activation_points: float = 0.0
    trailing_distance_points: float = 0.0
    trailing_activated: bool = False
    trailing_stop_price: Optional[float] = None
    highest_price: float = 0.0

    status: PositionStatus = PositionStatus.OPEN
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    total_commission: float = 0.0
    entry_cost_total: float = 0.0
    entry_cost_allocated: float = 0.0
    original_reserved_capital: float = 0.0

    exit_transactions: List[Dict] = field(default_factory=list)
    pending_calendar_exit: Optional[str] = None
    # Confirmed execution projection: exact cost basis/gross result are known;
    # net P&L and cash settlement are explicitly deferred, never assumed free.
    execution_managed: bool = False
    confirmed_average_price: Optional[Decimal] = None
    confirmed_realized_gross_pnl: Optional[Decimal] = None
    accounting_pending: bool = False

    def update_unrealized_pnl(self, current_price: float):
        if self.current_quantity > 0:
            self.unrealized_pnl = (current_price - self.entry_price) * self.current_quantity
        else:
            self.unrealized_pnl = 0.0

    def get_total_pnl(self, current_price: float) -> float:
        if self.accounting_pending:
            raise RuntimeError("Confirmed execution cash/charge settlement is pending")
        self.update_unrealized_pnl(current_price)
        return self.realized_pnl + self.unrealized_pnl

    def update_trailing_stop(self, current_price: float) -> bool:
        if not self.trailing_enabled or self.current_quantity == 0:
            return False
        changed = False
        if current_price > self.highest_price:
            self.highest_price = current_price
            changed = True
        if not self.trailing_activated:
            profit_points = current_price - self.entry_price
            if profit_points >= self.trailing_activation_points:
                self.trailing_activated = True
                self.trailing_stop_price = current_price - self.trailing_distance_points
                changed = True
                logger.info(f"Trailing stop activated for {self.position_id} at {self.trailing_stop_price}")
        elif self.trailing_activated:
            new_stop = self.highest_price - self.trailing_distance_points
            if new_stop > (self.trailing_stop_price or 0):
                self.trailing_stop_price = new_stop
                changed = True
        return changed

@dataclass
class Trade:
    trade_id: str
    position_id: str
    symbol: str
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    quantity: int
    gross_pnl: float
    commission: float
    net_pnl: float
    exit_reason: str
    duration_minutes: int
    lot_size: int
    lots_traded: int = 0
    entry_decision_id: Optional[str] = None

    def __post_init__(self):
        if self.lot_size > 0:
            self.lots_traded = self.quantity // self.lot_size
        else:
            self.lots_traded = self.quantity

@dataclass(frozen=True)
class PositionOrderBinding:
    request: OrderRequest
    position_id: str
    entry_decision_id: str


class PositionManager:
    def _extract_safe_int(self, value: Any, param_name: str) -> int:
        """Safely extract int from config with error handling."""
        if value is None:
            raise ValueError(f"{param_name} cannot be None")
        try:
            return int(float(value)) if isinstance(value, (int, float, str)) else int(value)
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid {param_name}: {value}") from e

    def _extract_safe_float(self, value: Any, param_name: str) -> float:
        """Safely extract float from config with error handling."""
        if value is None:
            raise ValueError(f"{param_name} cannot be None")
        try:
            return float(value) if isinstance(value, (int, float, str)) else float(value)
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid {param_name}: {value}") from e

    def _get_cts_leg_entry_anchor(self, position: Position, leg_index: int) -> float:
        """
        Return the anchor price for the currently active CTS leg.

        Leg 0: Entry -> TP1     => anchor = original entry price
        Leg 1: TP1 -> TP2       => anchor = TP1 level
        Leg 2: TP2 -> TP3       => anchor = TP2 level
        ...
        """
        if leg_index <= 0:
            return float(position.entry_price)

        anchor_idx = leg_index - 1
        if 0 <= anchor_idx < len(position.tp_levels):
            return float(position.tp_levels[anchor_idx])

        # Defensive fallback: if TP levels are somehow missing or inconsistent,
        # use original entry as a safe anchor.
        return float(position.entry_price)

    def _classify_cts_timeout_exit_reason(self, position: Position, current_price: float) -> str:
        """
        Classify a CTS timeout into exact normalized labels:
            CTS1 / CTS1-S / CTS1-H
            CTS2 / CTS2-S / CTS2-H

        Logic:
        - plain CTS  : timeout occurred, but adverse drift from leg anchor < soft threshold
        - CTS*-S     : adverse drift >= soft threshold and < hard threshold
        - CTS*-H     : adverse drift >= hard threshold
        """
        leg_index = int(position.cts_current_leg_index)
        leg_num = leg_index + 1
        base_label = f"CTS{leg_num}"

        anchor_price = self._get_cts_leg_entry_anchor(position, leg_index)
        adverse_points = max(0.0, float(anchor_price) - float(current_price))

        if adverse_points >= float(self.cts_hard_threshold_points):
            return f"{base_label}-H"
        if adverse_points >= float(self.cts_soft_threshold_points):
            return f"{base_label}-S"
        return base_label

    def __init__(
        self,
        frozen_cfg: MappingProxyType[str, Any],
        capital_provider: Any,
        strategy_callback=None,
        shadow_mode: bool = False,
        paper_funds: Optional[Callable[[], FundsObservation]] = None,
        **kwargs,
    ):
        # Existing initialization...
        self.config = frozen_cfg
        self.config_accessor = ConfigAccessor(frozen_cfg)
        self.capital_provider = capital_provider
        if paper_funds is not None and frozen_cfg['run_profile'] != 'FILE_PAPER':
            raise ValueError("Provider paper accounting requires FILE_PAPER")
        self._paper_funds = paper_funds
        checkpoint_config = dict(frozen_cfg)
        if frozen_cfg["run_profile"] == "STREAM_PAPER":
            # A paper run limit requests the same Stop as the GUI. It does
            # not change whether the saved position or risk ledger can recover.
            checkpoint_config.pop("paper_one_hour_limit", None)
        # A paper diagnostic must never change open-position recovery compatibility.
        checkpoint_config["risk"] = dict(frozen_cfg["risk"])
        if not zone_policy(frozen_cfg):
            # A disabled allocation policy must not invalidate pre-zone checkpoints.
            checkpoint_config["risk"].pop("zone_sizing", None)
        else:
            policy = dict(frozen_cfg["risk"]["zone_sizing"])
            policy.pop("f32_observation", None)
            checkpoint_config["risk"]["zone_sizing"] = policy
        self.config_hash = calculate_config_hash(checkpoint_config)
        self.strategy_callback = strategy_callback
        self.shadow_mode = shadow_mode
        self.contract_lot_size = kwargs.get("contract_lot_size")
        if self.config["data_source"]["kind"] == "BROKER_STREAM":
            if self.contract_lot_size is not None:
                self.contract_lot_size = self._extract_safe_int(
                    self.contract_lot_size,
                    "broker contract lot_size",
                )
                if self.contract_lot_size <= 0:
                    raise ValueError("broker contract lot_size must be positive")
        try:
            self.reserved_capital = 0.0
            self.base_sl_enabled = self.config_accessor.get_risk_param('base_sl_enabled')
            self.base_sl_points = float(self.config_accessor.get_risk_param('base_sl_points'))

            if not isinstance(self.base_sl_enabled, bool):
                raise ValueError("risk.base_sl_enabled must be bool")

            if self.base_sl_enabled and self.base_sl_points <= 0.0:
                raise ValueError("Base SL enabled requires base_sl_points > 0")

            if (
                self.config["run_profile"] == "STREAM_LIVE"
                and not self.base_sl_enabled
            ):
                raise ValueError("Live Cloud Trading cannot run with Base SL disabled")
            self.tp_points = self.config_accessor.get_risk_param('tp_points')
            self.tp_percentages = self.config_accessor.get_risk_param('tp_percents')
            self.use_trailing_stop = self.config_accessor.get_risk_param('use_trail_stop')
            self.trailing_activation_points = self.config_accessor.get_risk_param('trail_activation_points')
            self.trailing_distance_points = self.config_accessor.get_risk_param('trail_distance_points')
            
            # --- NEW: ASL Ratchet Configuration ---
            self.asl_ratchet_enabled = self.config_accessor.get_risk_param('asl_ratchet_enabled', False)
            self.asl_tp1_risk_reduction_pct = float(self.config_accessor.get_risk_param('asl_tp1_risk_reduction_pct', 50.0))
            self.asl_tp2_breakeven_buffer = float(self.config_accessor.get_risk_param('asl_tp2_breakeven_buffer', 0.5))
            
            # Cascading CTS (Conditional Trailing Stop)
            self.cascading_cts_enabled = self.config_accessor.get_risk_param('cascading_cts_enabled')
            self.cts_timers_seconds = self.config_accessor.get_risk_param('cts_timers_seconds')
            self.cts_soft_threshold_points = self.config_accessor.get_risk_param('cts_soft_threshold_points')
            self.cts_hard_threshold_points = self.config_accessor.get_risk_param('cts_hard_threshold_points')

            # Validation: CTS soft/hard thresholds must be sane
            self.cts_soft_threshold_points = float(self.cts_soft_threshold_points)
            self.cts_hard_threshold_points = float(self.cts_hard_threshold_points)

            if self.cts_soft_threshold_points < 0:
                raise ValueError(
                    f"cts_soft_threshold_points must be >= 0, got {self.cts_soft_threshold_points}"
                )
            if self.cts_hard_threshold_points < 0:
                raise ValueError(
                    f"cts_hard_threshold_points must be >= 0, got {self.cts_hard_threshold_points}"
                )
            if self.cts_hard_threshold_points < self.cts_soft_threshold_points:
                raise ValueError(
                    f"cts_hard_threshold_points must be >= cts_soft_threshold_points, got "
                    f"{self.cts_hard_threshold_points} < {self.cts_soft_threshold_points}"
                )
            
            # Load max lots cap (optional)
            self.max_lots_enabled = self.config_accessor.get_risk_param("max_lots_enabled")
            self.max_lots = self.config_accessor.get_risk_param("max_lots")

            # This is a central sizing safeguard, not an entry-rule setting.
            # It applies to the first position opened on each trading date,
            # including entries that arrive with a permission-layer override.
            self.first_trade_lots = int(
                self.config_accessor.get_risk_param("first_trade_lots", 2)
            )
            if self.first_trade_lots < 1:
                raise ValueError(
                    f"risk.first_trade_lots must be >= 1, got {self.first_trade_lots}"
                )
            
            # Max Lots Cap on Loss (new feature - conditional capping based on negative PnL)
            self.max_lots_cap_on_loss_enabled = self.config_accessor.get_risk_param("max_lots_cap_on_loss_enabled")
            self.max_lots_on_loss = self.config_accessor.get_risk_param("max_lots_on_loss")
            
            # Validation: Fail-fast if configuration is invalid
            if self.max_lots_cap_on_loss_enabled:
                if not isinstance(self.max_lots_on_loss, (int, float)) or self.max_lots_on_loss < 1:
                    raise ValueError(f"max_lots_on_loss must be >= 1, got {self.max_lots_on_loss}")
                logger.info(
                    f"[MAX LOTS CAP ON LOSS] Enabled: When overall PnL is negative, "
                    f"position size capped to {self.max_lots_on_loss} lots"
                )
            
            # Trade Time Limit Configuration
            self.trade_time_limit_enabled = self.config_accessor.get_risk_param('trade_time_limit_enabled')
            self.trade_time_limit_minutes = self.config_accessor.get_risk_param('trade_time_limit_minutes')
            self.trade_time_limit_logging_enabled = self.config_accessor.get_risk_param('trade_time_limit_logging_enabled')

            # Load range from SSOT (defaults.py)
            self.trade_time_limit_min_minutes = int(
                self.config_accessor.get_risk_param('trade_time_limit_min_minutes')
            )
            self.trade_time_limit_max_minutes = int(
                self.config_accessor.get_risk_param('trade_time_limit_max_minutes')
            )

            # Validation (Fail-Fast)
            if self.trade_time_limit_enabled:
                ttl_minutes = int(self.trade_time_limit_minutes)
                
                if not (self.trade_time_limit_min_minutes <= ttl_minutes <= self.trade_time_limit_max_minutes):
                    raise ValueError(
                        f"trade_time_limit_minutes must be {self.trade_time_limit_min_minutes}-"
                        f"{self.trade_time_limit_max_minutes} minutes, got {ttl_minutes}"
                    )
                logger.info(
                    f"[TRADE TIME LIMIT] ENABLED - will close positions after {ttl_minutes} minutes"
                )
            else:
                logger.info("[TRADE TIME LIMIT] Disabled")

        except KeyError as e:
            logger.error(f"PositionManager config error: missing {e}")
            raise

        self.positions: Dict[str, Position] = {}
        self._execution_bindings: Dict[str, PositionOrderBinding] = {}
        self._confirmed_fills: Dict[Tuple[str, str], Fill] = {}
        # Identity/history index, not another active book. positions contains
        # the same records only while quantity is positive. Retain closed
        # identity so late fills cannot silently attach to a newer trade.
        self._confirmed_positions: Dict[str, Position] = {}
        self._confirmed_account_id: Optional[str] = None
        self.completed_trades: List[Trade] = []
        self.daily_pnl = 0.0
        # Paper audit holds scalar facts only. Fee scenarios and formatting
        # run at export, never while deciding whether to enter or exit.
        self.paper_entries = {} if frozen_cfg["run_profile"] == "FILE_PAPER" else None
        self.tp1_study = frozen_cfg.get("gate_b33") if self.paper_entries is not None else None
        sizing = frozen_cfg.get("gate_c13") if self.paper_entries is not None else None
        self.zones = zone_policy(frozen_cfg)
        if self.zones:
            sizing = self.zones
        self._sizing_reserve = Decimal(str(sizing["reserve_points"])) if sizing else Decimal(0)
        self.paper_tick_number = 0
        # Optional STREAM_PAPER timestamps only. No observer controls an action.
        self.paper_capture = None
        self.daily_risk = DailyRisk(frozen_cfg['risk']['daily_loss_limit_percent'])
        self.daily_risk_status = self.daily_risk.snapshot()
        self.risk_recovery_blocked = False
        self.session_config = frozen_cfg['session']
        self._session_exit_cutoff = session_exit_cutoff(self.session_config)
        self.tick_count = 0 # Add tick counter for interval checks
        self.recovery_outcome = RecoveryOutcome()
        if self.config["capital"]["kind"] == "DUMMY":
            logger.info(
                f"PositionManager initialized with Dummy Capital: "
                f"{self.capital_provider.amount():,}"
            )
        else:
            logger.info(
                "PositionManager initialized with broker-derived "
                "Available Capital"
            )

    def _get_checkpoint_path(self) -> Path:
        """Returns the path to the state checkpoint file."""
        # VPS-RESILIENT ABSOLUTE PATH
        # 1. Check environment variable first (most flexible for deployment)
        checkpoint_dir = os.environ.get("MYQUANT_CHECKPOINT_DIR")
        if checkpoint_dir:
            checkpoint_path = Path(checkpoint_dir) / "state_checkpoint.json"
        else:
            # 2. Fallback to user home directory (~/.myQuant/checkpoints/)
            home_dir = Path.home()
            checkpoint_path = home_dir / ".myQuant" / "checkpoints" / "state_checkpoint.json"
        
        # Ensure directory exists
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        
        return checkpoint_path

    def _log_checkpoint_path(self):
        """Log the absolute checkpoint path on startup for verification."""
        path = self._get_checkpoint_path()
        logger.info(f"📁 Checkpoint path: {path.absolute()} (exists: {path.exists()})")

    def _save_checkpoint_legacy(self, checkpoint_time: datetime):
        """Saves current state to JSON to prevent state loss on crash"""
        if self.shadow_mode:
            return
        try:
            positions_dump = {
                pid: {
                    k: v for k, v in pos.__dict__.items()
                    if not k.startswith('_')
                } for pid, pos in self.positions.items()
            }

            state = {
                'run_profile': self.config["run_profile"],
                'config_hash': self.config_hash,
                'pnl': self.daily_pnl,
                'daily_risk': getattr(self, 'daily_risk', None).state if getattr(self, 'daily_risk', None) else None,
                'reserved_capital': self.reserved_capital,
                'positions': positions_dump,
                'timestamp': self._ensure_timezone(checkpoint_time).isoformat(),
            }
            
            with open(self._get_checkpoint_path(), 'w') as f:
                json.dump(state, f, cls=PantherJSONEncoder, indent=4)
            logger.debug("Smart Persistence: Checkpoint saved successfully.")
                
        except Exception as e:
            logger.error(f"Failed to save checkpoint: {e}")

    def _load_checkpoint_legacy(self, now: datetime):
        """
        Smart Recovery: Loads state ONLY if within the same session 
        AND if there were active positions.
        """
        if self.config["run_profile"] != "STREAM_LIVE":
             logger.info("ℹ️ Simulation Mode detected. Skipping recovery to ensure fresh start.")
             return

        path = self._get_checkpoint_path()
        if not path.exists():
            return

        try:
            with open(path, 'r') as f:
                state = json.load(f)

            if "run_profile" not in state:
                logger.warning(
                    "Checkpoint missing run_profile; refusing recovery."
                )
                return
            if state["run_profile"] != self.config["run_profile"]:
                logger.warning(
                    "Checkpoint run_profile mismatch; refusing recovery "
                    "before restoring positions or capital."
                )
                return
            if "config_hash" not in state:
                logger.warning(
                    "Checkpoint missing config_hash; refusing recovery."
                )
                return
            if state["config_hash"] != self.config_hash:
                logger.warning(
                    "Checkpoint config_hash mismatch; refusing recovery."
                )
                return

            # --- CHECK 1: SESSION DATE VALIDITY ---
            saved_time_str = state.get('timestamp')
            if not saved_time_str:
                logger.warning("⚠️ Checkpoint found but missing timestamp. Starting Fresh.")
                return

            saved_time = datetime.fromisoformat(saved_time_str)
            
            # If the checkpoint is not from TODAY, it is stale.
            if trading_date(saved_time) != trading_date(now):
                logger.info(f"ℹ️ Checkpoint is from a previous date ({saved_time.date()}). Starting Fresh.")
                return

            # --- CHECK 2: ACTIVE TRADES EXISTENCE ---
            # If we had 0 positions when we crashed, there is no risk. Start fresh.
            positions_data = state.get('positions', {})
            if len(positions_data) == 0:
                logger.info("ℹ️ Previous session ended with NO open positions. Starting Fresh.")
                return

            # --- RESTORE STATE (Only if we passed checks) ---
            logger.warning(f"🚨 ACTIVE RECOVERY TRIGGERED: Restoring {len(positions_data)} positions from {saved_time.strftime('%H:%M:%S')}")

            self.daily_pnl = state.get('pnl', 0.0)
            self.reserved_capital = state.get('reserved_capital', 0.0)

            # Rebuild Position Objects
            self.positions = {}
            for pid, p_data in positions_data.items():
                p_data['entry_time'] = datetime.fromisoformat(p_data['entry_time'])
                p_data['status'] = PositionStatus(p_data['status'])
                self.positions[pid] = Position(**p_data)

            if self.config["capital"]["kind"] == "DUMMY":
                logger.info(
                    "Recovery complete. Dummy Capital remains %.2f; "
                    "restored positions=%s",
                    self.capital_provider.amount(),
                    len(self.positions),
                )
            else:
                logger.info(
                    "Recovery complete. Available Capital remains "
                    "broker-derived; restored positions=%s",
                    len(self.positions),
                )

        except Exception as e:
            logger.error(f"❌ Failed to load checkpoint: {e}")
            self.positions = {} 

        self._log_checkpoint_path()  # Log path after successful init 

    @staticmethod
    def _require_aware(value: datetime, field_name: str) -> datetime:
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError(f"{field_name} must be a timezone-aware datetime")
        return value

    @classmethod
    def _deserialize_datetime(
        cls,
        value: Any,
        field_name: str,
        *,
        optional: bool = False,
    ) -> Optional[datetime]:
        if value is None and optional:
            return None
        if not isinstance(value, str):
            raise ValueError(f"{field_name} must be an ISO datetime string")
        return cls._require_aware(datetime.fromisoformat(value), field_name)

    def _save_checkpoint(self, checkpoint_time: datetime) -> None:
        """Persist state for a restart-safe streaming session."""
        if (
            self.shadow_mode
            or self.config["run_profile"] not in CHECKPOINT_ENABLED_RUN_PROFILES
        ):
            return
        checkpoint_time = self._require_aware(
            checkpoint_time,
            "checkpoint_time",
        )
        try:
            positions_dump = {
                pid: {
                    key: value
                    for key, value in position.__dict__.items()
                    if not key.startswith('_')
                }
                for pid, position in self.positions.items()
            }
            state = {
                'schema_version': CHECKPOINT_SCHEMA_VERSION,
                'run_profile': self.config["run_profile"],
                'config_hash': self.config_hash,
                'pnl': self.daily_pnl,
                'daily_risk': getattr(self, 'daily_risk', None).state if getattr(self, 'daily_risk', None) else None,
                'reserved_capital': self.reserved_capital,
                'completed_trades': [
                    {
                        key: value
                        for key, value in trade.__dict__.items()
                        if not key.startswith('_')
                    }
                    for trade in self.completed_trades
                ],
                'positions': positions_dump,
                'timestamp': checkpoint_time.astimezone(timezone.utc).isoformat(),
            }

            checkpoint_path = self._get_checkpoint_path()
            temporary_path = checkpoint_path.with_suffix(".json.tmp")
            with open(temporary_path, 'w', encoding='utf-8') as checkpoint_file:
                json.dump(
                    state,
                    checkpoint_file,
                    cls=PantherJSONEncoder,
                    indent=4,
                )
                checkpoint_file.flush()
                os.fsync(checkpoint_file.fileno())
            os.replace(temporary_path, checkpoint_path)
            logger.debug("Smart Persistence: Checkpoint saved successfully.")
        except Exception as exc:
            logger.error("Failed to save checkpoint: %s", exc)
            raise

    def initialize_recovery(self, now: datetime) -> RecoveryOutcome:
        """Initialize recovery for a restart-safe streaming session."""
        if (
            self.shadow_mode
            or self.config["run_profile"] not in CHECKPOINT_ENABLED_RUN_PROFILES
        ):
            self.recovery_outcome = RecoveryOutcome()
            return self.recovery_outcome
        now = self._require_aware(now, "recovery_now")
        self._log_checkpoint_path()
        self.recovery_outcome = self._load_checkpoint(now)
        self.risk_recovery_blocked = bool(
            self.recovery_outcome.needs_operator and not self.recovery_outcome.recovered_position_ids
        )
        return self.recovery_outcome

    def _load_checkpoint(self, now: datetime) -> RecoveryOutcome:
        path = self._get_checkpoint_path()
        if not path.exists():
            return RecoveryOutcome()

        try:
            with open(path, 'r', encoding='utf-8') as checkpoint_file:
                state = json.load(checkpoint_file)

            stale_empty_recovery = self._ignore_stale_empty_checkpoint(
                state,
                now,
            )
            if stale_empty_recovery is not None:
                return stale_empty_recovery

            if state.get('schema_version') != CHECKPOINT_SCHEMA_VERSION:
                logger.critical(
                    "Checkpoint schema mismatch; refusing recovery: %r != %s",
                    state.get('schema_version'),
                    CHECKPOINT_SCHEMA_VERSION,
                )
                return RecoveryOutcome(
                    needs_operator=True,
                    reason="CHECKPOINT_SCHEMA_MISMATCH",
                )
            if state.get('run_profile') != self.config["run_profile"]:
                logger.critical("Checkpoint run_profile mismatch; refusing recovery")
                return RecoveryOutcome(
                    needs_operator=True,
                    reason="CHECKPOINT_RUN_PROFILE_MISMATCH",
                )
            saved_hash = state.get('config_hash')
            config_changed = saved_hash != self.config_hash
            if config_changed:
                # An open position retains its original stop/target state and
                # requires the original config. A flat paper checkpoint can
                # carry forward financial history under a new run config.
                reserved = state.get('reserved_capital')
                if (
                    self.config["run_profile"] != "STREAM_PAPER"
                    or state.get('positions') != {}
                    or type(reserved) not in (float, int)
                    or not math.isclose(reserved, 0.0, abs_tol=1e-6)
                    or not isinstance(saved_hash, str)
                    or re.fullmatch(r"[0-9a-f]{64}", saved_hash) is None
                ):
                    logger.critical("Checkpoint config_hash mismatch; refusing recovery")
                    return RecoveryOutcome(
                        needs_operator=True,
                        reason="CHECKPOINT_CONFIG_HASH_MISMATCH",
                    )

            saved_time = self._deserialize_datetime(
                state.get('timestamp'),
                "checkpoint.timestamp",
            )
            assert saved_time is not None
            if trading_date(saved_time) != trading_date(now):
                logger.warning(
                    "Checkpoint is from a previous market trading date; refusing recovery"
                )
                return RecoveryOutcome(
                    needs_operator=True,
                    reason="CHECKPOINT_PREVIOUS_TRADING_DATE",
                    checkpoint_time=saved_time,
                )

            positions_data = state.get('positions')
            if not isinstance(positions_data, dict):
                raise ValueError("checkpoint.positions must be a dictionary")

            restored_positions: Dict[str, Position] = {}
            for position_id, raw_position in positions_data.items():
                restored = dict(raw_position)
                restored['entry_time'] = self._deserialize_datetime(
                    restored['entry_time'],
                    f"positions.{position_id}.entry_time",
                )
                restored['cts_leg_start_time'] = self._deserialize_datetime(
                    restored.get('cts_leg_start_time'),
                    f"positions.{position_id}.cts_leg_start_time",
                    optional=True,
                )
                restored['cts_leg_expiry_time'] = self._deserialize_datetime(
                    restored.get('cts_leg_expiry_time'),
                    f"positions.{position_id}.cts_leg_expiry_time",
                    optional=True,
                )
                transactions = []
                for index, raw_transaction in enumerate(
                    restored.get('exit_transactions', [])
                ):
                    transaction = dict(raw_transaction)
                    transaction['timestamp'] = self._deserialize_datetime(
                        transaction['timestamp'],
                        f"positions.{position_id}.exit_transactions.{index}.timestamp",
                    )
                    transactions.append(transaction)
                restored['exit_transactions'] = transactions
                restored['status'] = PositionStatus(restored['status'])
                restored_positions[position_id] = Position(**restored)

            saved_pnl = float(state['pnl'])
            completed_trades_data = state.get('completed_trades')
            if not isinstance(completed_trades_data, list):
                raise ValueError("checkpoint.completed_trades must be a list")
            restored_trades: List[Trade] = []
            for index, raw_trade in enumerate(completed_trades_data):
                restored_trade = dict(raw_trade)
                restored_trade['entry_time'] = self._deserialize_datetime(
                    restored_trade['entry_time'],
                    f"completed_trades.{index}.entry_time",
                )
                restored_trade['exit_time'] = self._deserialize_datetime(
                    restored_trade['exit_time'],
                    f"completed_trades.{index}.exit_time",
                )
                restored_trades.append(Trade(**restored_trade))

            if len(restored_positions) > 1:
                raise ValueError("Checkpoint violates the single-open-position rule")
            day = trading_date(now)
            reserved_capital = float(state['reserved_capital'])
            if config_changed:
                realized = sum(
                    float(trade.net_pnl) for trade in restored_trades
                    if trading_date(trade.exit_time) == day
                )
                if not math.isfinite(realized) or not math.isclose(saved_pnl, realized, abs_tol=1e-6):
                    raise ValueError("Flat paper checkpoint P&L does not match its completed trades")
                reserved_capital = 0.0

            if config_changed or hasattr(self, 'daily_risk'):
                self.daily_risk.restore(state.get('daily_risk'), day)
                self.daily_risk_status = self.daily_risk.snapshot()
            self.daily_pnl = saved_pnl
            self.reserved_capital = reserved_capital
            self.positions = restored_positions
            self.completed_trades = restored_trades
            self.rollover_to_trading_date(now)
            if not restored_positions:
                if config_changed:
                    logger.info(
                        "[PAPER RECOVERY] Restored same-day risk and trades from a flat checkpoint "
                        "under the current frozen config | date=%s | realized_pnl=%.2f",
                        day, self.daily_pnl,
                    )
                return RecoveryOutcome(checkpoint_time=saved_time)
            logger.critical(
                "ACTIVE RECOVERY: restored %s open position(s); entries paused",
                len(restored_positions),
            )
            return RecoveryOutcome(
                recovered_position_ids=tuple(restored_positions),
                needs_operator=True,
                reason="RECOVERED_OPEN_POSITION",
                checkpoint_time=saved_time,
            )
        except Exception as exc:
            logger.exception("Failed to load checkpoint: %s", exc)
            self.positions = {}
            return RecoveryOutcome(
                needs_operator=True,
                reason="CHECKPOINT_LOAD_FAILED",
            )

    def _ignore_stale_empty_checkpoint(
        self,
        state: Any,
        now: datetime,
    ) -> Optional[RecoveryOutcome]:
        """Ignore an old checkpoint only when it proves there is no position.

        Intraday sessions must not inherit an empty checkpoint from another
        run profile or an earlier trading date.  This check intentionally runs
        before schema validation so an unrelated empty checkpoint cannot pause
        a fresh session.  Any checkpoint with positions, a missing/invalid
        timestamp, or a current-profile/current-date timestamp continues
        through strict validation and operator review as before.
        """
        if not isinstance(state, dict) or state.get("positions") != {}:
            return None

        checkpoint_profile = state.get("run_profile")
        current_profile = self.config["run_profile"]
        if checkpoint_profile != current_profile:
            logger.warning(
                "Ignoring empty checkpoint from run profile %r; "
                "current run profile is %r",
                checkpoint_profile,
                current_profile,
            )
            return RecoveryOutcome()

        raw_timestamp = state.get("timestamp")
        if not isinstance(raw_timestamp, str):
            return None
        try:
            parsed_timestamp = datetime.fromisoformat(raw_timestamp)
        except ValueError:
            return None

        if parsed_timestamp.tzinfo is None:
            # Legacy checkpoints may contain a naive local timestamp.  Its
            # date is still sufficient for deciding whether an empty file is
            # stale; it is not returned as a recovery timestamp.
            checkpoint_date = parsed_timestamp.date()
            checkpoint_time = None
        else:
            checkpoint_date = trading_date(parsed_timestamp)
            checkpoint_time = parsed_timestamp

        if checkpoint_date == trading_date(now):
            return None

        logger.warning(
            "Ignoring stale empty checkpoint from trading date %s; "
            "current trading date is %s",
            checkpoint_date,
            trading_date(now),
        )
        return RecoveryOutcome(checkpoint_time=checkpoint_time)

    def _ensure_timezone(self, dt: datetime) -> datetime:
        """Compatibility name for strict aware-datetime validation."""
        return self._require_aware(dt, "event_time")

    def _capital_basis(self) -> float:
        """Return Dummy Capital or broker Available Capital by profile."""
        capital_basis = float(self.capital_provider.amount())
        if capital_basis <= 0.0:
            raise ValueError("capital_basis must be greater than zero")
        return capital_basis

    def _sizing_capital(self) -> float:
        """Return capital currently available to size a new position."""
        if self._paper_funds is not None:
            return float(self._paper_funds().available)
        cash = self._capital_basis()
        if self.zones and self.config["capital"]["kind"] == "DUMMY":
            # Ordinary paper has no external funds ledger. Provider paper
            # and broker cash already include the funded reserve.
            cash += self.zones["special_reserve"]
        return max(0.0, cash - self.reserved_capital)

    def zone_entry_size(self, entry_price, stop, at, zone, *, lot_size, available=None,
                        adverse=None, upper=None, first=None, apple_c_fraction=None):
        """One sizing calculation for a proposed BUY and its final admission."""
        if apple_c_fraction is not None:
            policy = self.config.get("file_policy")
            if (not policy or zone != "C" or self.config["run_profile"] != "FILE_PAPER"
                    or type(apple_c_fraction) not in (int, float)
                    or apple_c_fraction not in (self.zones["zone_c_fraction"],
                                                policy["apple_recovery"]["ordinary"],
                                                policy["apple_absent"]["fraction"])):
                raise ValueError("Invalid APPLE Zone C allocation for this frozen policy")
        status = self.daily_risk.state
        if not status or status["trading_date"] != trading_date(at).isoformat():
            raise ValueError("Current daily risk is required for zone sizing")
        if first is None:
            first = self.entries_opened_on(at) == 0
        if available is None:
            available = Decimal(str(self._sizing_capital()))
        ordinary = Decimal(str(status["starting_capital"]))
        if self.config["capital"]["kind"] == "DUMMY":
            ordinary = min(ordinary, Decimal(str(self._capital_basis())))
        percent = Decimal(str(self.config["risk"]["risk_per_trade_percent"]))
        per_trade = min(ordinary, available) * percent / 100 if percent else None
        entry = Decimal(str(entry_price))
        if adverse is None:
            adverse = self._risk_exit(stop)
        if upper is None:
            upper = self._apply_lot_caps(int(available // (entry * lot_size)), entry_price)
        if first:
            upper = min(upper, self.first_trade_lots)
        return size_zone(self.zones, zone=zone, first=first, unit=lot_size, entry=entry,
                         adverse=adverse, rates=decimal_rates(self.config["risk"]),
                         available=available, ordinary=ordinary, per_trade=per_trade,
                         daily=Decimal(str(self.daily_risk.remaining)),
                         opening_limit=Decimal(str(status["original_limit"])), upper=upper,
                         apple_c_fraction=apple_c_fraction)

    @property
    def confirmed_accounting_pending(self) -> bool:
        return any(position.accounting_pending for position in self._confirmed_positions.values())

    @property
    def confirmed_executions(self) -> Tuple[Fill, ...]:
        """Immutable execution facts for the separate cash/charges integration."""
        return tuple(self._confirmed_fills.values())

    @property
    def confirmed_realized_gross_pnl(self) -> Decimal:
        return sum((p.confirmed_realized_gross_pnl for p in self._confirmed_positions.values()), Decimal(0))

    def confirmed_realized_gross_pnl_on(self, at: datetime) -> Decimal:
        day = trading_date(at)
        return sum(
            (transaction['gross_pnl']
             for position in self._confirmed_positions.values()
             for transaction in position.exit_transactions
             if trading_date(transaction['timestamp']) == day),
            Decimal(0),
        )

    def _require_settled_financials(self) -> None:
        if self.confirmed_accounting_pending:
            raise RuntimeError("Confirmed execution cash/charge settlement is pending; net reports unavailable")

    def bind_execution_order(
        self, order: OrderObservation, *, position_id: str, entry_decision_id: Optional[str] = None,
    ) -> None:
        """Bind identity before consuming fills; this is NOT entry permission.

        The resolver/provider owns authorization, risk and the pending slot.
        This method creates no holding and changes no cash or charges. Entry
        authorization belongs to current metrics, not a remembered quote.
        """
        if not isinstance(order, OrderObservation):
            raise ValueError("Expected a provider order observation")
        identifier(position_id, "position_id")
        if order.status == OrderStatus.REJECTED or (not order.working and not order.filled_quantity):
            raise ValueError("An unexecuted terminal order has no position execution to bind")
        if ((self.completed_trades and not self._execution_bindings)
                or any(not p.execution_managed for p in self.positions.values())):
            raise ValueError("Do not mix legacy and confirmed execution ownership in one manager")
        parents = [binding for binding in self._execution_bindings.values()
                   if binding.position_id == position_id and binding.request.side == Side.BUY]
        if parents:
            parent = parents[0]
            if (order.request.account_id != parent.request.account_id
                    or order.request.contract != parent.request.contract
                    or (entry_decision_id is not None and entry_decision_id != parent.entry_decision_id)):
                raise ExecutionReconciliationRequired("Order contradicts its position identity")
            entry_decision_id = parent.entry_decision_id
        elif order.request.side == Side.SELL:
            raise ExecutionReconciliationRequired("Exit has no bound entry position")
        identifier(entry_decision_id, "entry_decision_id")
        if self._confirmed_account_id is not None and order.request.account_id != self._confirmed_account_id:
            raise ExecutionReconciliationRequired("Execution account changed")
        binding = PositionOrderBinding(order.request, position_id, entry_decision_id)
        previous = self._execution_bindings.get(order.order_id)
        if previous is not None and previous != binding:
            raise ExecutionReconciliationRequired("Order identity was rebound to different facts")
        self._execution_bindings[order.order_id] = binding
        self._confirmed_account_id = order.request.account_id

    def confirmed_position(self, position_id: str) -> Optional[Position]:
        """Return the confirmed-fill projection, including completed positions."""
        return self._confirmed_positions.get(position_id)

    def apply_confirmed_execution(
        self, order: OrderObservation, execution: Fill, *,
        paper_charge: Optional[Decimal] = None, stop_distance: Optional[float] = None,
        early_failure_context: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Project one confirmed Fill into existing position records, once.

        No request/ack/tick creates exposure. Do not rerun entry price or metric
        qualification against an executed fact. An authorized exit remains an
        exit when its execution price is adverse; never wait for a better price
        here. Repricing/cancel mechanics belong to the request resolver.

        The FILE_PAPER route supplies the charge already posted by
        the provider. The manager projects it into net reporting and risk.
        Other callers can still project gross facts with settlement pending.
        Caller must serialize this with the engine's other position updates.
        """
        if not isinstance(order, OrderObservation) or not isinstance(execution, Fill):
            raise ValueError("Expected an order observation and confirmed Fill")
        binding = self._execution_bindings.get(execution.order_id)
        if (binding is None or order.order_id != execution.order_id or order.request != binding.request
                or execution.account_id != binding.request.account_id
                or execution.contract != binding.request.contract or execution.side != binding.request.side):
            raise ExecutionReconciliationRequired("Execution does not match its bound order/position")
        key = (execution.order_id, execution.fill_id)
        previous = self._confirmed_fills.get(key)
        if previous is not None:
            if previous != execution:
                raise ExecutionReconciliationRequired("Execution identity reused with changed facts")
            return False
        posted_quantity = sum(fill.quantity for fill in self._confirmed_fills.values()
                              if fill.order_id == execution.order_id)
        earliest = binding.request.created_at
        if self.config["run_profile"] == "STREAM_LIVE":
            # Angel One reports filltime at whole-second resolution.
            earliest = earliest.replace(microsecond=0)
        if (execution.executed_at < earliest or order.observed_at < execution.executed_at
                or order.status == OrderStatus.REJECTED
                or posted_quantity + execution.quantity > order.filled_quantity):
            raise ExecutionReconciliationRequired("Order does not confirm this execution quantity/time")
        position_id = binding.position_id
        if any(pid != position_id for pid in self.positions):
            raise ExecutionReconciliationRequired("A different position already occupies the single slot")
        if any(fill.side != execution.side and fill.executed_at > execution.executed_at
               and self._execution_bindings[fill.order_id].position_id == position_id
               for fill in self._confirmed_fills.values()):
            raise ExecutionReconciliationRequired("Delayed execution would rewind realized cost basis")
        position = self._confirmed_positions.get(position_id)
        settled_paper = self._paper_funds is not None
        if settled_paper:
            if not isinstance(paper_charge, Decimal) or not paper_charge.is_finite() or paper_charge < 0:
                raise ExecutionReconciliationRequired("Paper fill requires a confirmed nonnegative charge")
            if execution.side == Side.BUY and position is not None and position.exit_transactions:
                raise ExecutionReconciliationRequired("Paper entry remainder must be cancelled before selling")
        elif paper_charge is not None:
            raise ExecutionReconciliationRequired("No paper settlement source is bound")
        trade = None
        if execution.side == Side.BUY:
            prior_quantity = 0 if position is None else position.current_quantity
            prior_notional = Decimal(0) if position is None else position.confirmed_average_price * prior_quantity
            quantity = prior_quantity + execution.quantity
            average = (prior_notional + execution.price * execution.quantity) / quantity
            if position is None:
                # Only the settled paper route supplies protection context.
                position = Position(
                    position_id=position_id, symbol=execution.contract.symbol,
                    entry_time=execution.executed_at, entry_price=float(average),
                    initial_quantity=execution.quantity, current_quantity=quantity,
                    lot_size=execution.contract.lot_size, tick_size=float(execution.contract.tick_size),
                    entry_decision_id=binding.entry_decision_id,
                    execution_managed=True, confirmed_average_price=average, accounting_pending=not settled_paper,
                    confirmed_realized_gross_pnl=Decimal(0),
                    highest_price=float(execution.price),
                    **(self._entry_protection(float(average), None if stop_distance is None
                                              else float(average) - stop_distance) if settled_paper
                       else {"base_sl_enabled": False}),
                )
                if settled_paper:
                    position.entry_cost_total = position.total_commission = float(paper_charge)
                    position.early_failure_context = dict(early_failure_context or {})
                    if position.cascading_cts_enabled:
                        self._arm_cts_leg(position, 0, execution.executed_at)
            else:
                position = replace(position, entry_time=min(position.entry_time, execution.executed_at),
                                   entry_price=float(average), confirmed_average_price=average,
                                   initial_quantity=position.initial_quantity + execution.quantity,
                                   current_quantity=quantity, highest_price=max(position.highest_price, float(execution.price)),
                                   status=PositionStatus.PARTIALLY_CLOSED if position.exit_transactions else PositionStatus.OPEN)
                if settled_paper:
                    position.entry_cost_total += float(paper_charge)
                    position.total_commission += float(paper_charge)
                    # Keep CTS timing and trailing state. Rebase entry-relative levels
                    # on the weighted confirmed price while the entry is still filling.
                    position.stop_loss_price = None if stop_distance is None else float(average) - stop_distance
                    position.tp_levels = [float(average) + points for points in self.tp_points]
        else:
            if position is None or execution.quantity > position.current_quantity:
                raise ExecutionReconciliationRequired("Exit execution exceeds its confirmed long exposure")
            quantity = position.current_quantity - execution.quantity
            gross = (execution.price - position.confirmed_average_price) * execution.quantity
            transaction = dict(timestamp=execution.executed_at, price=float(execution.price),
                               quantity=execution.quantity, quantity_before_close=position.current_quantity,
                               quantity_after_close=quantity, reason=binding.request.reason,
                               gross_pnl=gross, pnl=None, accounting_pending=True,
                               order_id=execution.order_id, execution_id=execution.fill_id)
            position = replace(position, current_quantity=quantity,
                               confirmed_realized_gross_pnl=position.confirmed_realized_gross_pnl + gross,
                               status=PositionStatus.CLOSED if quantity == 0 else PositionStatus.PARTIALLY_CLOSED,
                               exit_transactions=[*position.exit_transactions, transaction])
            position.update_unrealized_pnl(float(execution.price))
            if settled_paper:
                unallocated = max(Decimal(0), Decimal(str(position.entry_cost_total))
                                  - Decimal(str(position.entry_cost_allocated)))
                entry_share = unallocated * execution.quantity / (quantity + execution.quantity) if quantity else unallocated
                charges = entry_share + paper_charge
                net = float(gross - charges)
                position.realized_pnl += net
                position.total_commission += float(paper_charge)
                if quantity:
                    position.entry_cost_allocated += float(entry_share)
                else:
                    position.entry_cost_allocated = position.entry_cost_total
                transaction.update(pnl=net, accounting_pending=False,
                                   entry_decision_id=position.entry_decision_id)
                trade = Trade(
                    trade_id=str(uuid.uuid4())[:8], position_id=position_id, symbol=position.symbol,
                    entry_time=position.entry_time, exit_time=execution.executed_at,
                    entry_price=position.entry_price, exit_price=float(execution.price),
                    quantity=execution.quantity, gross_pnl=float(gross), commission=float(charges),
                    net_pnl=net, exit_reason=binding.request.reason,
                    duration_minutes=int((execution.executed_at - position.entry_time).total_seconds() / 60),
                    lot_size=position.lot_size, entry_decision_id=position.entry_decision_id,
                )
        # Commit only after all identity/quantity/cost-basis checks passed.
        self._confirmed_positions[position_id] = position
        if position.current_quantity:
            self.positions[position_id] = position
        else:
            self.positions.pop(position_id, None)
        self._confirmed_fills[key] = execution
        if trade is not None:
            order_completed = posted_quantity + execution.quantity == binding.request.quantity
            if order_completed and trade.exit_reason.startswith("Take Profit "):
                tp_index = int(trade.exit_reason.removeprefix("Take Profit ")) - 1
                self._commit_take_profit_state(position, tp_index, execution.executed_at,
                                               execution.quantity, quantity + execution.quantity,
                                               order.observed_at)
            self.completed_trades.append(trade)
            self.daily_pnl = self.daily_realized_pnl(execution.executed_at)
            self.refresh_daily_risk(execution.executed_at, float(execution.price), trusted=True)
            if self.strategy_callback:
                self.strategy_callback({
                    'position_id': position_id, 'entry_decision_id': trade.entry_decision_id,
                    'exit_reason': trade.exit_reason, 'exit_price': trade.exit_price,
                    'entry_price': trade.entry_price, 'quantity': trade.quantity,
                    'quantity_before': trade.quantity + quantity, 'quantity_after': quantity,
                    'remaining_qty': quantity, 'is_final_exit': quantity == 0,
                    'is_partial_exit': quantity > 0, 'confirmed_execution': True,
                    'exit_order_completed': order_completed,
                    'entry_qty': position.initial_quantity,
                    'pnl': trade.net_pnl, 'timestamp': trade.exit_time,
                })
        return True

    def daily_realized_pnl(self, at: datetime) -> float:
        """Derive realized P&L from the persisted ledger for one market date."""
        at = self._require_aware(at, "daily_pnl_at")
        self._require_settled_financials()
        target_date = trading_date(at)
        return sum(
            float(trade.net_pnl)
            for trade in self.completed_trades
            if trading_date(trade.exit_time) == target_date
        )

    def entries_opened_on(self, at: datetime) -> int:
        """Count unique positions opened on the supplied market trading date."""
        at = self._require_aware(at, "entries_opened_at")
        target_date = trading_date(at)
        position_ids = {
            trade.position_id
            for trade in self.completed_trades
            if trading_date(trade.entry_time) == target_date
        }
        position_ids.update(
            position.position_id
            for position in self.positions.values()
            if trading_date(position.entry_time) == target_date
        )
        position_ids.update(p.position_id for p in self._confirmed_positions.values()
                            if trading_date(p.entry_time) == target_date)
        return len(position_ids)

    def rollover_to_trading_date(self, now: datetime) -> None:
        """Refresh derived session totals without clearing the persisted ledger."""
        now = self._require_aware(now, "rollover_now")
        self.daily_pnl = self.daily_realized_pnl(now)
        target_date = trading_date(now)
        for position in self.positions.values():
            if (
                position.status != PositionStatus.CLOSED
                and trading_date(position.entry_time) != target_date
            ):
                self._arm_pending_calendar_exit(
                    position,
                    "SESSION_ROLLOVER_EXIT",
                )

    def open_paper_costs(self) -> Tuple[float, float]:
        """Open price loss and the part of the BUY fee absent from closed legs."""
        loss, fees = 0.0, 0.0
        for position in self.positions.values():
            loss += min(position.unrealized_pnl, 0.0)
            fees += max(0.0, position.entry_cost_total - position.entry_cost_allocated)
        return loss, fees

    def refresh_daily_risk(self, at: datetime, price: Optional[float] = None,
                           trusted: bool = False) -> Dict[str, Any]:
        if self.confirmed_accounting_pending:
            self.daily_risk_status = {"initialized": False, "paused": True,
                                      "reason": "Confirmed execution cash/charge settlement is pending"}
            return self.daily_risk_status
        if self.risk_recovery_blocked:
            self.daily_risk_status = {"initialized": False, "paused": True,
                                      "reason": "Checkpoint ownership unresolved"}
            return self.daily_risk_status
        at = self._require_aware(at, "daily risk observation")
        changed = self.daily_risk.start(trading_date(at), self._capital_basis())
        if self.positions and trusted and price is not None:
            for position in self.positions.values():
                position.update_unrealized_pnl(price)
        realized = self.daily_realized_pnl(at)
        open_loss, entry_cost = self.open_paper_costs()
        changed = self.daily_risk.assess(realized, open_loss - entry_cost, not self.positions or trusted) or changed
        self.daily_risk_status = self.daily_risk.snapshot()
        if changed:
            logger.warning("[DAILY RISK] %s", self.daily_risk_status)
            self._save_checkpoint(at)
        return self.daily_risk_status

    def authorize_daily_allowance(self, amount: float, request_id: str,
                                  day: str, at: datetime) -> None:
        at = self._require_aware(at, "daily allowance authorization")
        if self.risk_recovery_blocked or trading_date(at).isoformat() != day:
            raise ValueError("Resolve recovery and confirm the current trading date first")
        if self.daily_risk.extend(amount, request_id, day, at):
            self.daily_risk_status = self.daily_risk.snapshot()
            self._save_checkpoint(at)
            logger.warning("[DAILY ALLOWANCE AUTHORIZED] %s", self.daily_risk_status)

    def _apply_lot_caps(
        self,
        lots: int,
        entry_price: float,
    ) -> int:
        if self.max_lots_enabled and self.max_lots > 0:
            if lots > self.max_lots:
                logger.info(
                    "Position sizing capped: %s lots -> %s lots "
                    "(price=%.2f)",
                    lots,
                    self.max_lots,
                    entry_price,
                )
                lots = self.max_lots
        if (
            self.max_lots_cap_on_loss_enabled
            and self.max_lots_on_loss > 0
            and self.daily_pnl < 0
            and lots > self.max_lots_on_loss
        ):
            logger.warning(
                "[MAX LOTS CAP ON LOSS] Position sizing reduced: "
                "%s lots -> %s lots (daily_pnl=%.2f, price=%.2f)",
                lots,
                self.max_lots_on_loss,
                self.daily_pnl,
                entry_price,
            )
            lots = self.max_lots_on_loss
        return int(lots)

    def _apply_first_trade_lot_cap(
        self,
        lots: int,
        timestamp: datetime,
        entry_price: float,
    ) -> int:
        """Limit the first entry of the trading date to the default lot cap."""
        if self.entries_opened_on(timestamp) != 0:
            return int(lots)

        capped_lots = min(int(lots), self.first_trade_lots)
        if capped_lots < int(lots):
            logger.info(
                "[FIRST TRADE LOT CAP] Position sizing reduced: "
                "%s lots -> %s lots (cap=%s, price=%.2f)",
                lots,
                capped_lots,
                self.first_trade_lots,
                entry_price,
            )
        return capped_lots

    def _risk_exit(self, stop_loss_price: float) -> Decimal:
        # C1.3 stresses only the budget. Protection and settlement use the real stop.
        stop = Decimal(str(stop_loss_price))
        return max(Decimal(0), stop - self._sizing_reserve) if self._sizing_reserve else stop

    def _derive_position_size(
        self,
        entry_price: float,
        stop_loss_price: float,
    ) -> Tuple[int, int, int]:
        lot_size_obj = self.config_accessor.get_current_instrument_param(
            "lot_size"
        )
        canonical_lot = self._extract_safe_int(
            lot_size_obj,
            "lot_size",
        )
        if entry_price <= 0.0:
            return 0, 0, canonical_lot
        lots = compute_number_of_lots(
            self.config_accessor,
            self._sizing_capital(),
            entry_price,
            stop_loss_price,
            lot_size_override=(
                self.contract_lot_size
                if self.config["data_source"]["kind"] == "BROKER_STREAM"
                else None
            ),
        )
        if self._sizing_reserve and lots:
            # Retain the normal cash ceiling. Tighten only the risk ceiling,
            # both before permission and when rechecking the approved size.
            percent = self.config["risk"]["risk_per_trade_percent"]
            if percent:
                capital = self._sizing_capital()
                if self.zones and self.daily_risk.state:
                    capital = min(capital, self.daily_risk.state["starting_capital"])
                budget = Decimal(str(capital)) * Decimal(str(percent)) / 100
                lots = affordable_lots(
                    lots, canonical_lot, Decimal(str(entry_price)), self._risk_exit(stop_loss_price),
                    decimal_rates(self.config["risk"]), risk_budget=budget,
                )
        lots = self._apply_lot_caps(lots, entry_price)
        effective_lot = (
            self.contract_lot_size
            if self.config["data_source"]["kind"] == "BROKER_STREAM"
            else canonical_lot
        )
        if effective_lot is None or effective_lot <= 0:
            return 0, 0, 0
        return lots, lots * effective_lot, effective_lot

    def calculate_position_size(self, entry_price: float, stop_loss_price: float) -> int:
        try:
            _, quantity, _ = self._derive_position_size(
                entry_price,
                stop_loss_price,
            )
            return quantity
        except Exception:
            logger.exception("calculate_position_size failed")
            return 0

    def calculate_position_size_in_lots(self, entry_price: float, stop_loss_price: float) -> Tuple[int, int, int]:
        try:
            return self._derive_position_size(
                entry_price,
                stop_loss_price,
            )
        except Exception:
            logger.exception("calculate_position_size_in_lots failed")
            return 0, 0, 0

    def calculate_total_costs(self, price: float, quantity: int, is_buy: bool = True) -> Dict[str, float]:
        if self.config['run_profile'] == 'STREAM_LIVE':
            raise RuntimeError('Live charges must come from broker observations')
        return paper_order_costs(price * quantity, self.config['risk'], is_buy=is_buy)

    # TP2 recovery state tracker removed.
    # PositionManager remains the only owner of lot-to-quantity conversion.

    def _entry_protection(self, price: float, stop_loss_price: Optional[float]) -> Dict[str, Any]:
        return {
            'stop_loss_price': stop_loss_price,
            'base_sl_enabled': self.base_sl_enabled,
            'tp_levels': [price + points for points in self.tp_points],
            'tp_percentages': list(self.tp_percentages),
            'tp_executed': [False] * len(self.tp_points),
            'trailing_enabled': self.use_trailing_stop,
            'trailing_activation_points': self.trailing_activation_points,
            'trailing_distance_points': self.trailing_distance_points,
            'cascading_cts_enabled': self.cascading_cts_enabled,
            'cts_timers_seconds': self.cts_timers_seconds,
        }

    def plan_position_entry(
        self, entry_price: float, timestamp: datetime, checkpoint_time: datetime,
        *, base_sl_points_override: Optional[float] = None,
        lots_override: Optional[int] = None, entry_decision_id: Optional[str] = None,
        sizing_zone: str = "B", apple_c_fraction: Optional[float] = None,
    ) -> Optional[Tuple[int, int, Optional[float]]]:
        # Both paper routes run the same sizing and admission checks before commitment.
        timestamp = self._ensure_timezone(timestamp)
        if self.positions:
            logger.warning("Entry rejected: only one open position is permitted")
            return None
        risk_status = self.refresh_daily_risk(timestamp)
        if risk_status.get('paused', True):
            logger.warning("Entry paused: %s", risk_status.get('reason'))
            return None
        # Slippage is intentionally deferred. It will be modeled only after
        # empirical execution data establishes a defensible method.

        stop_loss_price = None
        if self.base_sl_enabled:
            base_sl = base_sl_points_override if base_sl_points_override is not None else self.base_sl_points
            if base_sl <= 0.0:
                raise ValueError("Base SL enabled but resolved stop points <= 0")
            stop_loss_price = entry_price - base_sl

        if lots_override is not None or base_sl_points_override is not None:
            logger.info(
                f"[OPEN_POSITION OVERRIDE] lots_override={lots_override} | "
                f"base_sl_points_override={base_sl_points_override} | "
                f"entry_decision_id={entry_decision_id}"
            )

        lot_size_obj = (
            self.contract_lot_size
            if self.config["data_source"]["kind"] == "BROKER_STREAM"
            else self.config_accessor.get_current_instrument_param('lot_size')
        )
        if lot_size_obj is None:
            logger.warning(
                "Cannot open position: broker contract lot size is unavailable"
            )
            return None
        lot_size = self._extract_safe_int(lot_size_obj, 'lot_size')

        if self.zones:
            if stop_loss_price is None or not 0 < entry_price <= 10000:
                return None
            plan = self.zone_entry_size(entry_price, stop_loss_price, timestamp, sizing_zone,
                                        lot_size=lot_size, apple_c_fraction=apple_c_fraction)
            lots = plan["zone_lots"]
            if lots_override is not None:
                lots = min(lots, int(lots_override))
            if lots <= 0:
                # Rounding a reduced C allocation to zero is local to this
                # opportunity. Only an unaffordable whole lot can pause the day.
                self.pause_if_daily_lot_unaffordable(entry_price, stop_loss_price, lot_size, checkpoint_time)
                return None
            return lots * lot_size, lot_size, stop_loss_price

        # Use lots_override if provided by the permission layer; otherwise calculate deterministically.
        # Broker/order-facing quantity is always derived here as quantity = lots * lot_size.
        if lots_override is not None:
            try:
                requested_lots = int(lots_override)
            except Exception:
                logger.warning("Invalid lots_override provided to open_position")
                return None

            if requested_lots <= 0:
                logger.info("Entry blocked by authoritative permission controller: lots_override <= 0")
                return None

            risk_lots, _, _ = self.calculate_position_size_in_lots(
                entry_price,
                stop_loss_price if stop_loss_price is not None else 0.0,
            )
            lots = min(requested_lots, risk_lots)
            if lots < requested_lots:
                logger.info(
                    "Entry lots capped by position sizing: "
                    "%s -> %s",
                    requested_lots,
                    lots,
                )

            lots = self._apply_first_trade_lot_cap(
                lots,
                timestamp,
                entry_price,
            )

            quantity = int(lots) * int(lot_size) if int(lot_size) > 0 else int(lots)

            if lots <= 0 or quantity <= 0:
                logger.warning("Cannot open position: invalid lots/quantity calculated from lots_override")
                return None
        else:
            lots, quantity, lot_size_calc = self.calculate_position_size_in_lots(
                entry_price, stop_loss_price if stop_loss_price is not None else 0.0)

            lot_size = lot_size_calc # ensure lot_size is consistent

            lots = self._apply_first_trade_lot_cap(
                lots,
                timestamp,
                entry_price,
            )
            quantity = int(lots) * int(lot_size) if int(lot_size) > 0 else int(lots)

            if lots <= 0 or quantity <= 0:
                logger.warning("Cannot open position: invalid lot size calculated")
                return None

        lots = affordable_lots(
            lots, lot_size, Decimal(str(entry_price)), self._risk_exit(stop_loss_price or 0),
            decimal_rates(self.config['risk']), risk_budget=Decimal(str(self.daily_risk.remaining)),
        )
        quantity = lots * lot_size
        if lots < 1:
            self.daily_risk.pause("Remaining daily allowance cannot cover one lot")
            self.daily_risk_status = self.daily_risk.snapshot()
            self._save_checkpoint(checkpoint_time)
            logger.warning("Entry paused: %s", self.daily_risk_status['reason'])
            return None
        return quantity, lot_size, stop_loss_price

    def pause_if_daily_lot_unaffordable(self, entry, stop, unit, checkpoint_time):
        if not affordable_lots(1, unit, Decimal(str(entry)), self._risk_exit(stop),
                               decimal_rates(self.config["risk"]),
                               risk_budget=Decimal(str(self.daily_risk.remaining))):
            self.daily_risk.pause("Remaining daily allowance cannot cover one lot")
            self.daily_risk_status = self.daily_risk.snapshot()
            self._save_checkpoint(checkpoint_time)

    def open_position(self, symbol: str, entry_price: float, timestamp: datetime,
                      checkpoint_time: datetime,
                      order_type: OrderType = OrderType.MARKET,
                      base_sl_points_override: Optional[float] = None,
                      lots_override: Optional[int] = None,
                      entry_decision_id: Optional[str] = None,
                      early_failure_context: Optional[Dict[str, Any]] = None,
                      sizing_zone: str = "B", apple_c_fraction: Optional[float] = None) -> Optional[str]:
        """
        Open a new long position.

        Args:
            symbol: Trading symbol
            entry_price: Entry price
            timestamp: Entry timestamp
            order_type: Market or limit order
            base_sl_points_override: Optional override for base_sl_points (used by SL Regression)
            lots_override: Optional final lot count from the entry permission controller.
                PositionManager is the only place that converts lots to quantity.

        Returns:
            Position ID if successful, None otherwise
        """
        capture = getattr(self, "paper_capture", None)
        action_ns = perf_counter_ns() if capture is not None else None
        if self._execution_bindings:
            raise RuntimeError("Provider-bound positions must be created by confirmed executions")
        timestamp = self._ensure_timezone(timestamp)
        plan = self.plan_position_entry(
            entry_price, timestamp, checkpoint_time, base_sl_points_override=base_sl_points_override,
            lots_override=lots_override, entry_decision_id=entry_decision_id, sizing_zone=sizing_zone,
            apple_c_fraction=apple_c_fraction,
        )
        if plan is None:
            return None
        quantity, lot_size, stop_loss_price = plan
        lots = quantity // lot_size
        actual_entry_price = entry_price
        position_id = str(uuid.uuid4())[:8]
        entry_costs = self.calculate_total_costs(actual_entry_price, quantity, is_buy=True)
        required_capital = entry_costs['turnover'] + entry_costs['total_costs']
        sizing_capital = self._sizing_capital()
        if required_capital >= sizing_capital:
            capital_label = (
                "Dummy Capital"
                if self.config["capital"]["kind"] == "DUMMY"
                else "Available Capital"
            )
            logger.warning(
                f"Insufficient {capital_label}: required "
                f"{required_capital:,.2f}, "
                f"{sizing_capital:,.2f}"
            )
            return None
        
        # Get tick_size from SSOT and ensure it's a float
        tick_size_obj = self.config_accessor.get_current_instrument_param('tick_size')
        tick_size = self._extract_safe_float(tick_size_obj, 'tick_size')
        
        position = Position(
            position_id=position_id,
            symbol=symbol,
            entry_time=timestamp,
            entry_price=actual_entry_price,
            initial_quantity=quantity,
            current_quantity=quantity,
            lot_size=lot_size,
            tick_size=tick_size,
            entry_decision_id=entry_decision_id,
            highest_price=actual_entry_price,
            total_commission=entry_costs['total_costs'],
            entry_cost_total=entry_costs['total_costs'],
            entry_cost_allocated=0.0,
            original_reserved_capital=required_capital,
            early_failure_context=dict(early_failure_context or {}),
            **self._entry_protection(actual_entry_price, stop_loss_price),
        )
        # EQUITY ACCOUNTING FIX:
        # Do NOT deduct capital on entry. Capital represents "Account Value" (Equity).
        # Sizing validation against Available Capital protects us.
        # Deduction would imply valid capital disappeared, but it's just converted to position value.
        
        self.reserved_capital += required_capital
        self.positions[position_id] = position
        if capture is not None:
            capture.committed(position, action_ns, perf_counter_ns(), requested_lots=lots_override,
                              stop_override=base_sl_points_override)
        if self.paper_entries is not None:
            # plan_position_entry assessed a flat book before accepting this BUY.
            self.paper_entries[position_id] = dict(
                position_id=position_id, entry_decision_id=entry_decision_id,
                entry_time=timestamp, entry_price=actual_entry_price, lot_size=lot_size,
                quantity=quantity, initial_stop=stop_loss_price, cash=sizing_capital,
                daily_net=self.daily_risk_status["assessed_pnl"],
                daily_remaining=self.daily_risk_status["remaining"],
                loss_cap_active=self.max_lots_cap_on_loss_enabled and self.daily_pnl < 0,
                permission_lots=lots_override,
            )
            if "gate_c13" in self.config:
                self.paper_entries[position_id]["entry_tick"] = self.paper_tick_number
            if self.zones:
                self.paper_entries[position_id].update(entry_tick=self.paper_tick_number,
                    zone="FIRST" if self.entries_opened_on(timestamp) == 1 else sizing_zone,
                    zone_risk_basis=self.daily_risk.state["starting_capital"])
            if self.tp1_study:
                self.paper_entries[position_id].update(
                    entry_tick=self.paper_tick_number, low_before_tp1=actual_entry_price,
                )
                if self.tp1_study["policy"] == "first_r0":
                    # Already inserted above. Use the same trading-date ledger
                    # as the first-entry lot cap, before any partial sale.
                    self.paper_entries[position_id]["first_trade"] = self.entries_opened_on(timestamp) == 1
        logger.info("Opened position %s | entry_decision_id=%s", position_id, entry_decision_id)

        # Initialize First CTS Leg if enabled
        if position.cascading_cts_enabled:
             self._arm_cts_leg(position, 0, timestamp)

        self._save_checkpoint(checkpoint_time)
        logger.info("Lots: %s (%s total units)", lots, quantity)
        logger.info("Entry price: %.2f per unit", actual_entry_price)
        if stop_loss_price is not None:
            logger.info("Stop loss: %.2f", stop_loss_price)
        else:
            logger.info("Stop loss: DISABLED")
        logger.info("Take profit levels: %s", [f'{tp:.2f}' for tp in position.tp_levels])
        # Format numeric value with grouping first, then pass as %s to logger to avoid %-format parsing issues.
        logger.info("Position value: %s", f"{quantity * actual_entry_price:,.2f}")
        return position_id

    def close_position_partial(self, position_id: str, exit_price: float,
                               quantity_to_close: int, timestamp: datetime,
                               exit_reason: str,
                               checkpoint_time: datetime) -> bool:
        capture = getattr(self, "paper_capture", None)
        action_ns = perf_counter_ns() if capture is not None else None
        timestamp = self._ensure_timezone(timestamp)
        if position_id not in self.positions:
            logger.error(f"Position {position_id} not found")
            return False
        try:
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            logger.critical(
                "[EXIT REJECTED] position=%s | reason=%s | invalid_price=%r",
                position_id,
                exit_reason,
                exit_price,
            )
            return False
        if not math.isfinite(exit_price) or exit_price <= 0:
            logger.critical(
                "[EXIT REJECTED] position=%s | reason=%s | invalid_price=%r",
                position_id,
                exit_reason,
                exit_price,
            )
            return False
        position = self.positions[position_id]
        if position.execution_managed:
            raise RuntimeError("Provider-bound positions must be reduced by confirmed executions")
        if quantity_to_close <= 0 or quantity_to_close > position.current_quantity:
            logger.error(
                "[EXIT REJECTED] position=%s | reason=%s | requested_qty=%s | "
                "available_qty=%s | lot_size=%s",
                position_id,
                exit_reason,
                quantity_to_close,
                position.current_quantity,
                position.lot_size,
            )
            return False
        quantity_before_close = int(position.current_quantity)
        exit_costs = self.calculate_total_costs(exit_price, quantity_to_close, is_buy=False)
        gross_pnl = (exit_price - position.entry_price) * quantity_to_close
        remaining_entry_cost = max(
            0.0,
            position.entry_cost_total - position.entry_cost_allocated,
        )
        if quantity_to_close == position.current_quantity:
            entry_cost_share = remaining_entry_cost
        else:
            entry_cost_share = min(
                remaining_entry_cost,
                position.entry_cost_total
                * float(quantity_to_close)
                / float(position.initial_quantity),
            )
        position.entry_cost_allocated += entry_cost_share
        exit_commission = exit_costs['total_costs']
        trade_commission = exit_commission + entry_cost_share
        net_pnl = gross_pnl - trade_commission
        proceeds = exit_costs['turnover'] - exit_costs['total_costs']
        # EQUITY ACCOUNTING FIX:
        # Instead of adding back proceeds (which includes principal), we only add/subtract PnL.
        # This prevents capital inflation issues where principal was treated as new money.
        # Since we no longer deduct capital on entry (see open_position), we only adjust for result here.
        # Free reserved margin proportionally for partial closes.
        # This ensures reserved capital is reduced on every exit and
        # prevents the capital ledger from becoming artificially inflated
        # after multiple partial TP exits.
        try:
            if quantity_to_close > 0 and position.initial_quantity > 0:
                proportion_closed = float(quantity_to_close) / float(position.initial_quantity)
                reserved_freed = position.original_reserved_capital * proportion_closed
                # Subtract the proportional reserved amount, but never below zero
                self.reserved_capital = max(0.0, self.reserved_capital - reserved_freed)
                logger.debug(
                    f"[MARGIN] freed={reserved_freed:,.2f} | "
                    f"closed_qty={quantity_to_close} | "
                    f"proportion={proportion_closed:.3f} | "
                    f"reserved_remaining={self.reserved_capital:,.2f}"
                )
        except Exception:
            logger.exception("Error while freeing reserved margin on partial close")
        position.current_quantity -= quantity_to_close
        quantity_after_close = int(position.current_quantity)
        position.realized_pnl += net_pnl
        position.total_commission += exit_commission
        duration = int((timestamp - position.entry_time).total_seconds() / 60)
        lots_closed = quantity_to_close // position.lot_size if position.lot_size > 0 else quantity_to_close
        trade = Trade(
            trade_id=str(uuid.uuid4())[:8],
            position_id=position_id,
            symbol=position.symbol,
            entry_time=position.entry_time,
            exit_time=timestamp,
            entry_price=position.entry_price,
            exit_price=exit_price,
            quantity=quantity_to_close,
            gross_pnl=gross_pnl,
            commission=trade_commission,
            net_pnl=net_pnl,
            exit_reason=exit_reason,
            duration_minutes=duration,
            lot_size=position.lot_size,
            lots_traded=lots_closed,
            entry_decision_id=position.entry_decision_id
        )
        self.completed_trades.append(trade)
        if capture is not None:
            capture.committed(position, action_ns, perf_counter_ns(), trade=trade)
        if self.tp1_study:
            self.paper_entries[position_id]["exit_tick"] = self.paper_tick_number
        position.exit_transactions.append({
            'timestamp': timestamp,
            'price': exit_price,
            'quantity': quantity_to_close,
            'quantity_before_close': quantity_before_close,
            'quantity_after_close': quantity_after_close,
            'reason': exit_reason,
            'pnl': net_pnl,
            'entry_decision_id': position.entry_decision_id
        })
        if position.current_quantity == 0:
            position.status = PositionStatus.CLOSED
            # At this point we've already freed reserved capital proportionally
            # for the closed quantities above. Do not subtract
            # `original_reserved_capital` again (would double-count).
            # Ensure reserved margin is non-negative and remove the position.
            self.reserved_capital = max(0.0, self.reserved_capital)
            del self.positions[position_id]
            logger.info(f"Fully closed position {position_id}")
        else:
            position.status = PositionStatus.PARTIALLY_CLOSED
            logger.info(
                "Partially closed position %s: closed_qty=%s | exit_price=%.2f",
                position_id,
                quantity_to_close,
                exit_price,
            )
        
        position.update_unrealized_pnl(exit_price)
        self.daily_pnl += net_pnl
        if hasattr(self, 'daily_risk') and self.daily_risk.state is not None:
            open_loss, entry_cost = self.open_paper_costs()
            self.daily_risk.assess(self.daily_realized_pnl(timestamp), open_loss - entry_cost, True)
            self.daily_risk_status = self.daily_risk.snapshot()
        self._save_checkpoint(checkpoint_time)
        logger.info(
            "[EXIT EXECUTED] position=%s | reason=%s | requested_qty=%s | "
            "closed_qty=%s | qty_before=%s | remaining_qty=%s | lots_closed=%s | lot_size=%s",
            position_id,
            exit_reason,
            quantity_to_close,
            quantity_to_close,
            quantity_before_close,
            quantity_after_close,
            lots_closed,
            position.lot_size,
        )
        logger.info("Exit price: %.2f per unit", exit_price)
        logger.info("P&L: %.2f (%s)", net_pnl, exit_reason)
        
        # Call strategy callback with exit info (already standardized from ExitReason enum)
        if self.strategy_callback:
            exit_info = {
                'position_id': position_id,
                'entry_decision_id': position.entry_decision_id,
                'exit_reason': exit_reason,  # Already "Base SL", "Trailing Stop", etc.
                'exit_price': exit_price,
                'entry_price': position.entry_price,  # MFP: HWM anchor
                'quantity': quantity_to_close,
                'quantity_before': quantity_before_close,
                'quantity_after': quantity_after_close,
                'remaining_qty': quantity_after_close,
                'is_final_exit': quantity_after_close <= 0,
                'is_partial_exit': quantity_after_close > 0,
                'pnl': net_pnl,
                'timestamp': timestamp
            }
            self.strategy_callback(exit_info)
        
        return True

    def update_early_failure_state(
        self,
        position_id: str,
        *,
        stage: Optional[int] = None,
        reduce_applied: Optional[bool] = None,
        checkpoint_time: Optional[datetime] = None,
    ) -> bool:
        """Persist the durable state of the pre-CTS failure policy."""
        position = self.positions.get(position_id)
        if position is None:
            return False
        if stage is not None:
            position.early_failure_stage = max(
                int(position.early_failure_stage),
                int(stage),
            )
        if reduce_applied is not None:
            position.early_failure_reduce_applied = bool(reduce_applied)
        if checkpoint_time is not None:
            self._save_checkpoint(checkpoint_time)
        return True

    def close_position_full(self, position_id: str, exit_price: float,
                            timestamp: datetime, exit_reason: str,
                            checkpoint_time: datetime) -> bool:
        if position_id not in self.positions:
            return False
        
        position = self.positions[position_id]
        return self.close_position_partial(
            position_id,
            exit_price,
            position.current_quantity,
            timestamp,
            exit_reason,
            checkpoint_time,
        )

    def check_exit_conditions(
        self,
        position_id: str,
        current_price: float,
        timestamp: datetime,
        checkpoint_time: datetime,
    ) -> List[Tuple[int, str]]:
        if position_id not in self.positions:
            return []
        position = self.positions[position_id]
        exits = []
        if position.execution_managed and position.accounting_pending:
            raise RuntimeError("Confirmed positions require provider exit/protection routing")
        
        # Update trailing stop
        if position.update_trailing_stop(current_price):
            self._save_checkpoint(checkpoint_time)
        
        # Check Base SL only when explicitly enabled.
        if (
            position.base_sl_enabled
            and position.stop_loss_price is not None
            and current_price <= position.stop_loss_price
        ):
            logger.info(
                f"🛑 STOP LOSS triggered: price={current_price:.2f} <= stop_loss={position.stop_loss_price:.2f}"
            )
            exits.append((position.current_quantity, ExitReason.STOP_LOSS.value))
            return exits
        
        # Check Trailing Stop (simple comparison)
        if (position.trailing_activated and position.trailing_stop_price and 
            current_price <= position.trailing_stop_price):
            logger.info(
                f"🔄 TRAILING STOP triggered: price={current_price:.2f} <= trailing_stop={position.trailing_stop_price:.2f}"
            )
            exits.append((position.current_quantity, ExitReason.TRAILING_STOP.value))
            return exits
        
        # Check Take Profit levels.
        #
        # Same-tick multi-TP rule:
        # - position.current_quantity is not reduced until process_positions()
        #   executes the queued exits.
        # - queued_quantity tracks units already committed to exit in THIS
        #   tick's batch.
        # - each subsequent TP level must calculate against available_quantity,
        #   not the original position.current_quantity.
        queued_quantity = 0
        for i, (tp_level, tp_percentage, tp_executed) in enumerate(zip(position.tp_levels, position.tp_percentages, position.tp_executed)):
            if not tp_executed and current_price >= tp_level:
                logger.info(
                    f"🎯 TAKE PROFIT {i+1} triggered: price={current_price:.2f} >= TP{i+1}={tp_level:.2f}"
                )
                # What will remain after earlier TP exits already queued in
                # this same tick are accounted for.
                available_quantity = position.current_quantity - queued_quantity
                if available_quantity <= 0:
                    logger.info(
                        "[TP EXIT SKIPPED] position=%s | tp=%s | reason=no_available_quantity | "
                        "current_qty=%s | queued_qty=%s",
                        position.position_id,
                        i + 1,
                        position.current_quantity,
                        queued_quantity,
                    )
                    break

                # --- Lot-Aligned TP Exit Calculation ---
                exit_quantity = take_profit_quantity(
                    position, available_quantity, tp_percentage, final=i == len(position.tp_levels) - 1,
                )
                
                # Logging for verification
                exit_lots = exit_quantity // position.lot_size if position.lot_size > 0 else exit_quantity
                logger.info(
                    "[TP EXIT PLAN] position=%s | tp=%s | price=%.2f | tp_level=%.2f | "
                    "available_qty=%s | queued_before=%s | requested_qty=%s | "
                    "remaining_after_request=%s | lots=%s",
                    position.position_id,
                    i + 1,
                    current_price,
                    tp_level,
                    available_quantity,
                    queued_quantity,
                    exit_quantity,
                    available_quantity - exit_quantity,
                    exit_lots,
                )

                # --- Exit Queuing ---
                if exit_quantity > 0:
                    reason = f"Take Profit {i+1}"
                    exits.append((exit_quantity, reason))
                    # Accumulate so the next TP in this same tick sees the correct
                    # available quantity and does not over-request units.
                    queued_quantity += exit_quantity

        # CTS is a timeout fallback. Evaluate it only after protective exits
        # and TP exits have had the first chance to classify the tick.
        if not exits and position.cascading_cts_enabled:
            cts_exit = self._check_cascading_cts(position, current_price, timestamp)
            if cts_exit:
                logger.info(
                    f"[CTS EXIT] position={position.position_id} | "
                    f"reason={cts_exit['exit_reason']} | qty={cts_exit['quantity']}"
                )
                exits.append((cts_exit['quantity'], cts_exit['exit_reason']))
        return exits

    def _arm_cts_leg(self, position: Position, leg_index: int, timestamp: datetime):
        """
        Arms a specific Cascading CTS leg.
        """
        if not position.cascading_cts_enabled or leg_index >= len(position.cts_timers_seconds):
            position.cts_leg_start_time = None
            position.cts_leg_expiry_time = None
            return

        duration = position.cts_timers_seconds[leg_index]
        if duration <= 0:
            position.cts_leg_start_time = None
            position.cts_leg_expiry_time = None
            return

        position.cts_current_leg_index = leg_index
        position.cts_leg_start_time = timestamp
        position.cts_leg_expiry_time = timestamp + timedelta(seconds=duration)
        
        leg_label = "Entry -> TP1" if leg_index == 0 else f"TP{leg_index} -> TP{leg_index+1}"
        logger.info(
            f"[CTS] Armed {leg_label} for position {position.position_id}: "
            f"duration={duration}s, expiry={position.cts_leg_expiry_time.strftime('%H:%M:%S')}"
        )

    def _check_cascading_cts(self, position: Position, current_price: float, timestamp: datetime) -> Optional[Dict]:
        """
        Checks if the current CTS leg has timed out.
        Returns exit_info if timeout occurred, else None.
        """
        if not position.cascading_cts_enabled or not position.cts_leg_expiry_time:
            return None

        if timestamp >= position.cts_leg_expiry_time:
            leg_index = position.cts_current_leg_index
            leg_label = "Entry -> TP1" if leg_index == 0 else f"TP{leg_index} -> TP{leg_index+1}"
            anchor_price = self._get_cts_leg_entry_anchor(position, leg_index)
            adverse_points = max(0.0, float(anchor_price) - float(current_price))
            classified_exit_reason = self._classify_cts_timeout_exit_reason(position, current_price)

            logger.info(
                f"[CTS] Timeout for position {position.position_id} on leg {leg_label}: "
                f"now={timestamp.strftime('%H:%M:%S')} expiry={position.cts_leg_expiry_time.strftime('%H:%M:%S')} | "
                f"anchor={anchor_price:.2f} | current={current_price:.2f} | "
                f"adverse_points={adverse_points:.2f} | classified={classified_exit_reason}"
            )

            # Full exit of remaining quantity on CTS timeout
            return {
                'quantity': position.current_quantity,
                'exit_reason': classified_exit_reason
            }
            
        return None

    def _check_trade_time_limits(self, position_id: str, current_time: datetime) -> Optional[str]:
        """
        Check if position has exceeded trade time limit.
        
        Args:
            position_id: ID of position to check
            current_time: Current timestamp
            
        Returns:
            Reason string ("Time Limit") if limit exceeded, None otherwise
        """
        if not self.trade_time_limit_enabled:
            return None
        
        if position_id not in self.positions:
            return None
        
        position = self.positions[position_id]
        
        # Calculate elapsed time
        elapsed = current_time - position.entry_time
        elapsed_minutes = elapsed.total_seconds() / 60.0
        
        # Check if time limit exceeded
        limit_minutes = float(self.trade_time_limit_minutes)
        
        if elapsed_minutes >= limit_minutes:
            if self.trade_time_limit_logging_enabled:
                logger.warning(
                    f"[TIME LIMIT] Position {position_id} exceeded {limit_minutes:.0f}min limit. "
                    f"Elapsed: {elapsed_minutes:.2f}min. Closing position."
                )
            return "Time Limit"
        
        return None

    def _arm_pending_calendar_exit(
        self,
        position: Position,
        reason: str,
    ) -> None:
        if position.pending_calendar_exit is None:
            position.pending_calendar_exit = reason
            if getattr(self, "paper_capture", None) is not None:
                self.paper_capture.calendar_ready_ns = perf_counter_ns()

    def arm_pending_exit_all(self, reason: str) -> None:
        normalized_reason = str(reason).strip()
        if not normalized_reason:
            raise ValueError("Pending exit reason must be non-empty")
        for position in self.positions.values():
            if position.status != PositionStatus.CLOSED:
                self._arm_pending_calendar_exit(
                    position,
                    normalized_reason,
                )

    def _commit_take_profit_state(
        self,
        position: Position,
        tp_index: int,
        timestamp: datetime,
        exit_quantity: int,
        quantity_before_close: int,
        checkpoint_time: datetime,
    ) -> None:
        if tp_index < 0 or tp_index >= len(position.tp_executed):
            raise ValueError(f"Invalid take-profit index: {tp_index}")
        position.tp_executed[tp_index] = True

        if self.asl_ratchet_enabled and position.stop_loss_price is not None:
            if tp_index == 0:
                reduction = self.asl_tp1_risk_reduction_pct
                # Offline TP1 studies. The frozen percentage sets the maximum
                # allowance. Tighten to R0 unless the committed sale qualifies.
                # Never wait for another tick or consult post-TP1 observations.
                study = getattr(self, "tp1_study", None)
                if study:
                    audit = self.paper_entries[position.position_id]
                    elapsed = (timestamp - position.entry_time).total_seconds()
                    dip = round(position.entry_price - audit["low_before_tp1"], 10)
                    qualifies = (elapsed > study["ce_after_seconds"] if study["side"] == "CE"
                                 else dip >= study["pe_dip_points"])
                    policy = study["policy"]
                    if policy in ("conditional", "first_r0", "conditional_075"):
                        if not qualifies or (policy == "first_r0" and audit["first_trade"]):
                            reduction = 100.0
                    audit.update(tp1_tick=self.paper_tick_number, seconds_to_tp1=elapsed,
                                 dip_before_tp1=dip, qualifies_r1=qualifies)
                position.stop_loss_price = tp1_stop_level(
                    position.entry_price, position.stop_loss_price, reduction,
                )
            elif tp_index == 1:
                new_sl = (
                    position.entry_price
                    + self.asl_tp2_breakeven_buffer
                )
                if new_sl > position.stop_loss_price:
                    position.stop_loss_price = new_sl
            elif tp_index == 2 and position.tp_levels:
                new_sl = position.tp_levels[0]
                if new_sl > position.stop_loss_price:
                    position.stop_loss_price = new_sl

        if (
            exit_quantity < quantity_before_close
            and position.cascading_cts_enabled
        ):
            self._arm_cts_leg(position, tp_index + 1, timestamp)

        if position.position_id in self.positions:
            self._save_checkpoint(checkpoint_time)

        paper_entries = getattr(self, "paper_entries", None)
        if tp_index == 0 and paper_entries and position.position_id in paper_entries:
            # Only a committed paper sale counts. A one-lot TP1 may already be flat.
            left = quantity_before_close - exit_quantity
            self.paper_entries[position.position_id]["tp1"] = dict(
                time=timestamp, price=position.exit_transactions[-1]["price"],
                sold=exit_quantity, remaining=left,
                stop=position.stop_loss_price if left else None,
                expiry=position.cts_leg_expiry_time if left else None,
            )

    def process_calendar_exits(
        self,
        timestamp: datetime,
    ) -> None:
        """Arm pending CTS, time-limit, and session-end exits without pricing them."""
        timestamp = self._ensure_timezone(timestamp)

        session_exit_due = self.should_exit_for_session_end(timestamp)
        for position_id in list(self.positions.keys()):
            position = self.positions.get(position_id)
            if not position or position.status == PositionStatus.CLOSED:
                continue

            if session_exit_due:
                self._arm_pending_calendar_exit(
                    position,
                    ExitReason.SESSION_END.value,
                )
                continue

            time_limit_reason = self._check_trade_time_limits(position_id, timestamp)
            if time_limit_reason:
                self._arm_pending_calendar_exit(position, time_limit_reason)
                continue

            if (
                position.cascading_cts_enabled
                and position.cts_leg_expiry_time is not None
                and timestamp >= position.cts_leg_expiry_time
            ):
                self._arm_pending_calendar_exit(position, "CTS_TIMEOUT")

    def process_price_exits(
        self,
        row: Mapping[str, Any],
        timestamp: datetime,
        checkpoint_time: datetime,
        *,
        commit_exit: Optional[Callable[[str, float, int, datetime, str, datetime], bool]] = None,
    ) -> None:
        """Evaluate SL, TP, trailing and momentum using a trusted current price."""
        current_price = row['close']
        reduce = commit_exit if commit_exit is not None else self.close_position_partial
        self.tick_count += 1
        timestamp = self._ensure_timezone(timestamp)

        for position_id in list(self.positions.keys()):
            position = self.positions.get(position_id)
            if not position or position.status == PositionStatus.CLOSED:
                continue

            if self.tp1_study and not position.tp_executed[0]:
                # Only prices admitted by the existing health gate count.
                audit = self.paper_entries[position_id]
                audit["low_before_tp1"] = min(audit["low_before_tp1"], float(current_price))
            if position.pending_calendar_exit is not None:
                pending_reason = position.pending_calendar_exit
                if pending_reason == "CTS_TIMEOUT":
                    pending_reason = self._classify_cts_timeout_exit_reason(
                        position,
                        float(current_price),
                    )
                closed = reduce(
                    position_id,
                    float(current_price),
                    position.current_quantity,
                    timestamp,
                    pending_reason,
                    checkpoint_time,
                )
                if closed and commit_exit is None:
                    position.pending_calendar_exit = None
                continue

            exits = self.check_exit_conditions(
                position_id,
                float(current_price),
                timestamp,
                checkpoint_time,
            )
            if exits and getattr(self, "paper_capture", None) is not None:
                self.paper_capture.price_ready_ns = perf_counter_ns()
            for exit_quantity, exit_reason in exits:
                if exit_quantity > 0:
                    current_position = self.positions.get(position_id)
                    if current_position is None:
                        break
                    logger.info(
                        "[EXIT REQUEST] position=%s | reason=%s | requested_qty=%s | "
                        "available_qty=%s | price=%.2f",
                        position_id,
                        exit_reason,
                        exit_quantity,
                        current_position.current_quantity,
                        current_price,
                    )
                    quantity_before_close = (
                        current_position.current_quantity
                    )
                    closed = reduce(
                        position_id,
                        float(current_price),
                        exit_quantity,
                        timestamp,
                        exit_reason,
                        checkpoint_time,
                    )
                    if not closed:
                        break
                    if commit_exit is None and exit_reason.startswith("Take Profit "):
                        tp_index = int(
                            exit_reason.removeprefix("Take Profit ")
                        ) - 1
                        self._commit_take_profit_state(
                            position,
                            tp_index,
                            timestamp,
                            exit_quantity,
                            quantity_before_close,
                            checkpoint_time,
                        )
                if position_id not in self.positions:
                    break

            if position_id not in self.positions:
                continue

            if self.strategy_callback and hasattr(self.strategy_callback, 'check_momentum_exit_filter'):
                if self.tick_count % self.config_accessor.get_risk_param("momentum_exit_check_interval") == 0:
                    current_atr = row.get('atr')
                    if not self.strategy_callback.check_momentum_exit_filter(
                        current_price=float(current_price),
                        current_atr=current_atr,
                    ):
                        reduce(
                            position_id,
                            float(current_price),
                            self.positions[position_id].current_quantity,
                            timestamp,
                            "Momentum Exit",
                            checkpoint_time,
                        )
                        break

    def process_positions(
        self,
        row: Mapping[str, Any],
        timestamp: datetime,
        session_config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        raise RuntimeError(
            "Legacy combined position workflow is disabled; "
            "the engine must call calendar and trusted-price exits explicitly"
        )

    def get_portfolio_value(self, current_price: float) -> float:
        self._require_settled_financials()
        if self._paper_funds is not None:
            for position in self.positions.values():
                position.update_unrealized_pnl(current_price)
            return float(self._paper_funds().cash) + sum(
                p.current_quantity * current_price for p in self.positions.values()
            )
        total_value = self._capital_basis()
        if self.zones and self.config["capital"]["kind"] == "DUMMY":
            total_value += self.zones["special_reserve"]
        for position in self.positions.values():
            if position.status != PositionStatus.CLOSED:
                position.update_unrealized_pnl(current_price)
                total_value += position.unrealized_pnl
        return total_value

    def has_open_position(self) -> bool:
        """Check if any positions are currently open."""
        return len(self.positions) > 0

    def get_open_positions(self) -> List[Dict[str, Any]]:
        open_positions = []
        for position in self.positions.values():
            if position.status != PositionStatus.CLOSED:
                row = {
                    'id': position.position_id,
                    'symbol': position.symbol,
                    'type': 'long',
                    'quantity': position.current_quantity,
                    'entry_price': position.entry_price,
                    'entry_time': position.entry_time,
                    'stop_loss': position.stop_loss_price,
                    'take_profits': position.tp_levels,
                    'trailing_active': position.trailing_activated,
                    'trailing_stop': position.trailing_stop_price,
                    'unrealized_pnl': position.unrealized_pnl
                }
                if position.execution_managed:
                    row.update(accounting_pending=position.accounting_pending,
                               realized_gross_pnl=float(position.confirmed_realized_gross_pnl))
                    if position.accounting_pending:
                        row.update(net_pnl=None, unrealized_pnl=None)
                open_positions.append(row)
        return open_positions

    def get_trade_history(self) -> List[Dict[str, Any]]:
        self._require_settled_financials()
        trades = []
        for trade in self.completed_trades:
            trades.append({
                'trade_id': trade.trade_id,
                'position_id': trade.position_id,
                'entry_decision_id': trade.entry_decision_id,
                'symbol': trade.symbol,
                'entry_time': trade.entry_time,
                'exit_time': trade.exit_time,
                'entry_price': trade.entry_price,
                'exit_price': trade.exit_price,
                'quantity': trade.quantity,
                'gross_pnl': trade.gross_pnl,
                'commission': trade.commission,
                'net_pnl': trade.net_pnl,
                'exit_reason': trade.exit_reason,
                'duration_minutes': trade.duration_minutes,
                'return_percent': (trade.net_pnl / (trade.entry_price * trade.quantity)) * 100 if trade.entry_price > 0 and trade.quantity > 0 else 0
            })
        return trades

    def get_performance_summary(self) -> Dict[str, Any]:
        self._require_settled_financials()
        if not self.completed_trades:
            return {
                'total_trades': 0,
                'winning_trades': 0,
                'losing_trades': 0,
                'win_rate': 0.0,
                'total_pnl': 0.0,
                'avg_win': 0.0,
                'avg_loss': 0.0,
                'profit_factor': 0.0,
                'max_win': 0.0,
                'max_loss': 0.0,
                'total_commission': 0.0                
            }
        winning_trades = [t for t in self.completed_trades if t.net_pnl > 0]
        losing_trades = [t for t in self.completed_trades if t.net_pnl < 0]
        total_pnl = sum(t.net_pnl for t in self.completed_trades)
        total_commission = sum(t.commission for t in self.completed_trades)
        gross_profit = sum(t.net_pnl for t in winning_trades)
        gross_loss = abs(sum(t.net_pnl for t in losing_trades))
        return {
            'total_trades': len(self.completed_trades),
            'winning_trades': len(winning_trades),
            'losing_trades': len(losing_trades),
            'win_rate': (len(winning_trades) / len(self.completed_trades)) * 100 if len(self.completed_trades) > 0 else 0,
            'total_pnl': total_pnl,
            'avg_win': gross_profit / len(winning_trades) if winning_trades else 0,
            'avg_loss': gross_loss / len(losing_trades) if losing_trades else 0,
            'profit_factor': gross_profit / gross_loss if gross_loss > 0 else 0,
            'max_win': max(t.net_pnl for t in self.completed_trades),
            'max_loss': min(t.net_pnl for t in self.completed_trades),
            'total_commission': total_commission
        }

    def reset(self) -> None:
        if self._execution_bindings:
            raise RuntimeError("Do not erase a provider-bound session; reconcile/rebuild its execution history")
        self.reserved_capital = 0.0
        self.daily_pnl = 0.0
        self.positions.clear()
        self.completed_trades.clear()
        if self.config["capital"]["kind"] == "DUMMY":
            logger.info(
                f"Position Manager reset with Dummy Capital: "
                f"{self.capital_provider.amount():,}"
            )
        else:
            logger.info(
                "Position Manager reset; Available Capital remains "
                "broker-derived"
            )

    # Explicit rejection surfaces for retired alternate workflows.
    def enter_position(self, side: str, price: float, timestamp: datetime,
                       **kwargs: Any) -> Optional[str]:
        raise RuntimeError(
            "Legacy PositionManager entry workflow is disabled; "
            "entries require engine Feed Health authorization"
        )
    
    def exit_position(
        self,
        position_id: str,
        price: float,
        timestamp: datetime,
        reason: str,
    ) -> None:
        raise RuntimeError(
            "Legacy PositionManager exit workflow is disabled; "
            "exits require an engine-trusted price"
        )

    def can_enter_position(self) -> bool:
        try:
            return len(self.positions) < self.config_accessor.get_strategy_param('max_positions_per_day')
        except KeyError as e:
            logger.error(f"PositionManager config error: missing {e}")
            raise

    def should_exit_for_session_end(self, current_time: datetime) -> bool:
        """Check the cutoff derived from the frozen session settings."""
        return current_time.time() >= self._session_exit_cutoff

# Configuration conventions should live in the module docstring at the top or in README.
