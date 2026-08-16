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

from datetime import datetime, time, timedelta, timezone
import json
import math
import os
from typing import Dict, List, Mapping, Optional, Tuple, Any, cast, Union
from dataclasses import dataclass, field
from enum import Enum
import logging
import uuid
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
from myQuant.utils.time_utils import apply_buffer_to_time

logger = logging.getLogger(__name__)

CHECKPOINT_SCHEMA_VERSION = 3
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
    """Return the lower of risk-limited and margin-affordable lots."""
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
        risk_budget = (
            sizing_capital * risk_per_trade_percent / 100.0
        )
        risk_per_lot = units_per_lot * stop_distance
        risk_limited_lots = int(risk_budget // risk_per_lot)
        margin_limited_lots = int(
            sizing_capital // margin_per_lot
        )
        return max(0, min(risk_limited_lots, margin_limited_lots))
    except Exception:
        logger.exception("compute_number_of_lots failed")
        return 0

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

    def update_unrealized_pnl(self, current_price: float):
        if self.current_quantity > 0:
            self.unrealized_pnl = (current_price - self.entry_price) * self.current_quantity
        else:
            self.unrealized_pnl = 0.0

    def get_total_pnl(self, current_price: float) -> float:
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
        **kwargs,
    ):
        # Existing initialization...
        self.config = frozen_cfg
        self.config_accessor = ConfigAccessor(frozen_cfg)
        self.capital_provider = capital_provider
        self.config_hash = calculate_config_hash(frozen_cfg)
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
            self.commission_percent = self.config_accessor.get_risk_param('commission_percent')
            self.commission_per_trade = self.config_accessor.get_risk_param('commission_per_trade')
            self.stt_percent = self.config_accessor.get_risk_param('stt_percent')
            self.exchange_charges_percent = self.config_accessor.get_risk_param('exchange_charges_percent')
            self.gst_percent = self.config_accessor.get_risk_param('gst_percent')
            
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
                self.config_accessor.get_risk_param("first_trade_lots", 6)
            )
            if self.first_trade_lots < 6:
                raise ValueError(
                    f"risk.first_trade_lots must be >= 6, got {self.first_trade_lots}"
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
        self.completed_trades: List[Trade] = []
        self.daily_pnl = 0.0
        self.session_config = frozen_cfg['session']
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
            if state.get('config_hash') != self.config_hash:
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

            self.daily_pnl = float(state['pnl'])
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

            self.reserved_capital = float(state['reserved_capital'])
            self.positions = restored_positions
            self.completed_trades = restored_trades
            self.rollover_to_trading_date(now)
            if not restored_positions:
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
        return max(0.0, self._capital_basis() - self.reserved_capital)

    def daily_realized_pnl(self, at: datetime) -> float:
        """Derive realized P&L from the persisted ledger for one market date."""
        at = self._require_aware(at, "daily_pnl_at")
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
        turnover = price * quantity
        commission = max(self.commission_per_trade, turnover * (self.commission_percent / 100))
        stt = turnover * (self.stt_percent / 100) if not is_buy else 0.0
        exchange_charges = turnover * (self.exchange_charges_percent / 100)
        taxable_amount = commission + exchange_charges
        gst = taxable_amount * (self.gst_percent / 100)
        total_costs = commission + stt + exchange_charges + gst
        return {
            'commission': commission,
            'stt': stt,
            'exchange_charges': exchange_charges,
            'gst': gst,
            'total_costs': total_costs,
            'turnover': turnover
        }

    # TP2 recovery state tracker removed.
    # PositionManager remains the only owner of lot-to-quantity conversion.

    def open_position(self, symbol: str, entry_price: float, timestamp: datetime,
                      checkpoint_time: datetime,
                      order_type: OrderType = OrderType.MARKET,
                      base_sl_points_override: Optional[float] = None,
                      lots_override: Optional[int] = None,
                      entry_decision_id: Optional[str] = None,
                      early_failure_context: Optional[Dict[str, Any]] = None) -> Optional[str]:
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
        timestamp = self._ensure_timezone(timestamp)
        # Slippage is intentionally deferred. It will be modeled only after
        # empirical execution data establishes a defensible method.
        actual_entry_price = entry_price
    
        stop_loss_price = None
        if self.base_sl_enabled:
            base_sl = base_sl_points_override if base_sl_points_override is not None else self.base_sl_points
            if base_sl <= 0.0:
                raise ValueError("Base SL enabled but resolved stop points <= 0")
            stop_loss_price = actual_entry_price - base_sl

        if lots_override is not None or base_sl_points_override is not None:
            logger.info(
                f"[OPEN_POSITION OVERRIDE] lots_override={lots_override} | "
                f"base_sl_points_override={base_sl_points_override} | "
                f"entry_decision_id={entry_decision_id}"
            )

        position_id = str(uuid.uuid4())[:8]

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
                actual_entry_price,
                stop_loss_price if stop_loss_price is not None else 0.0,
            )
            lots = min(requested_lots, risk_lots)
            if lots < requested_lots:
                logger.info(
                    "Entry lots capped by risk_per_trade_percent: "
                    "%s -> %s",
                    requested_lots,
                    lots,
                )

            lots = self._apply_first_trade_lot_cap(
                lots,
                timestamp,
                actual_entry_price,
            )

            quantity = int(lots) * int(lot_size) if int(lot_size) > 0 else int(lots)

            if lots <= 0 or quantity <= 0:
                logger.warning("Cannot open position: invalid lots/quantity calculated from lots_override")
                return None
        else:
            lots, quantity, lot_size_calc = self.calculate_position_size_in_lots(
                actual_entry_price, stop_loss_price if stop_loss_price is not None else 0.0)
            
            lot_size = lot_size_calc # ensure lot_size is consistent

            lots = self._apply_first_trade_lot_cap(
                lots,
                timestamp,
                actual_entry_price,
            )
            quantity = int(lots) * int(lot_size) if int(lot_size) > 0 else int(lots)

            if lots <= 0 or quantity <= 0:
                logger.warning("Cannot open position: invalid lot size calculated")
                return None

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
        tp_levels = [actual_entry_price + tp for tp in self.tp_points]
        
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
            stop_loss_price=stop_loss_price,
            base_sl_enabled=self.base_sl_enabled,
            tp_levels=tp_levels,
            tp_percentages=list(self.tp_percentages),
            tp_executed=[False] * len(self.tp_points),
            trailing_enabled=self.use_trailing_stop,
            trailing_activation_points=self.trailing_activation_points,
            trailing_distance_points=self.trailing_distance_points,
            highest_price=actual_entry_price,
            total_commission=entry_costs['total_costs'],
            entry_cost_total=entry_costs['total_costs'],
            entry_cost_allocated=0.0,
            original_reserved_capital=required_capital,
            cascading_cts_enabled=self.cascading_cts_enabled,
            cts_timers_seconds=self.cts_timers_seconds,
            early_failure_context=dict(early_failure_context or {}),
        )
        # EQUITY ACCOUNTING FIX:
        # Do NOT deduct capital on entry. Capital represents "Account Value" (Equity).
        # Sizing validation against Available Capital protects us.
        # Deduction would imply valid capital disappeared, but it's just converted to position value.
        
        self.reserved_capital += required_capital
        self.positions[position_id] = position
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
        logger.info("Take profit levels: %s", [f'{tp:.2f}' for tp in tp_levels])
        # Format numeric value with grouping first, then pass as %s to logger to avoid %-format parsing issues.
        logger.info("Position value: %s", f"{quantity * actual_entry_price:,.2f}")
        return position_id

    def close_position_partial(self, position_id: str, exit_price: float,
                               quantity_to_close: int, timestamp: datetime,
                               exit_reason: str,
                               checkpoint_time: datetime) -> bool:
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
        
        self.daily_pnl += net_pnl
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
                if i < len(position.tp_levels) - 1:
                    total_lots = position.initial_quantity // position.lot_size
                    lots_to_exit = max(1, int(total_lots * tp_percentage))
                    remaining_lots = available_quantity // position.lot_size
                    if lots_to_exit > remaining_lots:
                        lots_to_exit = remaining_lots
                    exit_quantity = lots_to_exit * position.lot_size
                else:
                    exit_quantity = available_quantity  # Last TP: exit all truly remaining
                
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
                original_risk = (
                    position.entry_price - position.stop_loss_price
                )
                reduction_factor = (
                    self.asl_tp1_risk_reduction_pct / 100.0
                )
                new_sl = (
                    position.stop_loss_price
                    + (original_risk * reduction_factor)
                )
                if new_sl > position.stop_loss_price:
                    position.stop_loss_price = new_sl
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
    ) -> None:
        """Evaluate SL, TP, trailing and momentum using a trusted current price."""
        current_price = row['close']
        self.tick_count += 1
        timestamp = self._ensure_timezone(timestamp)

        for position_id in list(self.positions.keys()):
            position = self.positions.get(position_id)
            if not position or position.status == PositionStatus.CLOSED:
                continue

            if position.pending_calendar_exit is not None:
                pending_reason = position.pending_calendar_exit
                if pending_reason == "CTS_TIMEOUT":
                    pending_reason = self._classify_cts_timeout_exit_reason(
                        position,
                        float(current_price),
                    )
                closed = self.close_position_full(
                    position_id,
                    float(current_price),
                    timestamp,
                    pending_reason,
                    checkpoint_time,
                )
                if closed:
                    position.pending_calendar_exit = None
                continue

            exits = self.check_exit_conditions(
                position_id,
                float(current_price),
                timestamp,
                checkpoint_time,
            )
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
                    closed = self.close_position_partial(
                        position_id,
                        float(current_price),
                        exit_quantity,
                        timestamp,
                        exit_reason,
                        checkpoint_time,
                    )
                    if not closed:
                        break
                    if exit_reason.startswith("Take Profit "):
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
                        self.close_position_full(
                            position_id,
                            float(current_price),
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
        total_value = self._capital_basis()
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
                open_positions.append({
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
                })
        return open_positions

    def get_trade_history(self) -> List[Dict[str, Any]]:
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
        """
        Check if position should exit based on user-defined session end and buffer
        """
        # Get session configuration if not already cached
        if not hasattr(self, '_cached_session_end') or not hasattr(self, '_cached_end_buffer'):
            # Use session_config which is already initialized in the constructor
            self.session_end = time(
                self.session_config['end_hour'],
                self.session_config['end_min']
            )
            self.end_buffer = self.session_config['end_buffer_minutes']
            
            # Cache these values to avoid recalculation
            self._cached_session_end = self.session_end
            self._cached_end_buffer = self.end_buffer
        else:
            # Use cached values
            self.session_end = self._cached_session_end
            self.end_buffer = self._cached_end_buffer
        
        # Calculate effective end time with buffer
        effective_end = apply_buffer_to_time(
            self.session_end, self.end_buffer, is_start=False)
        
        # Simple comparison
        return current_time.time() >= effective_end

# Configuration conventions should live in the module docstring at the top or in README.
