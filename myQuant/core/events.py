"""
events.py - Canonical Data Structures
Decoupled events used across Signal, State, and Execution layers.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Any, Optional


@dataclass
class TradingSignal:
    symbol: str = ""
    action: str = "HOLD"
    state: str = "UNKNOWN"
    price: float = 0.0
    timestamp: Optional[datetime] = None
    confidence: float = 1.0
    momentum_score: float = 0.0   # Added for downstream sizing
    reason: str = ""
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExitPatternEvent:
    trade_id: str = ""
    exit_time: Optional[datetime] = None
    exit_reason: str = ""
    exit_type: str = ""
    pnl: Optional[float] = 0.0
    duration_mins: float = 0.0
    # Backward-compatible fields currently consumed by liveStrategy
    raw_exit_reason: str = ""
    normalized_outcome: str = "UNKNOWN"
    normalized_family: str = "OTHER"
    exit_price: Optional[float] = None
    entry_price: Optional[float] = None
    loss_points: float = 0.0
    cts_leg: Optional[int] = None
    severity_tier: Optional[str] = None
    was_adverse: bool = False
    was_severe: bool = False
    position_id: Optional[str] = None
    is_final_exit: Optional[bool] = None
    quantity: Optional[int] = None
    remaining_quantity: Optional[int] = None
    gross_pnl: Optional[float] = None
    broker_order_ids: tuple[str, ...] = ()
    flatten_requested_reason: Optional[str] = None


@dataclass(frozen=True)
class EntryContext:
    """
    Observer -> Decider boundary.
    Carries factual runtime context only.
    """
    timestamp: datetime
    current_price: float
    momentum_quality: float = 0.0
    ema_positive_streak: int = 0
    ema_positive: bool = False
    cooldown_active: bool = False
    cooldown_cleared: bool = True
    reclaim_ok: bool = True
    danger_sequence: bool = False
    daily_trades: int = 0
    last_failed_entry_price: Optional[float] = None
    last_failed_exit_price: Optional[float] = None
    last_bsl_entry_price: Optional[float] = None
    last_bsl_exit_time: Optional[datetime] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EntryDecision:
    """
    Decider -> Executor boundary.
    Single authoritative decision object for entry permission.

    state is intentionally a string so permission engines can expose
    allocation labels such as LOAD, STANDARD, SIZE_DOWN, PROBE, BLOCK,
    or DISABLED without changing this canonical contract.
    """
    allowed: bool
    lots: int
    bsl_points: Optional[float]
    state: str
    reason: str
    telemetry: Dict[str, Any] = field(default_factory=dict)
    size_scalar: float = 1.0


@dataclass
class WorkingEntryCheck:
    """Current tick's permission to continue one already approved BUY."""

    lots: int
    previous_entry_time: Optional[datetime]
    allowed: Optional[bool] = None  # None means the evidence was unavailable.
    reason: str = ""


def normalize_exit_outcome(reason_str: str) -> str:
    """
    Canonical normalizer.
    Dynamically extracts TP levels and strictly aligns with FSM state buckets.
    """
    if not reason_str:
        return "UNKNOWN"
    r = reason_str.upper().strip()

    # Ratchet must be checked before TP parsing so labels like
    # "TP2 Ratchet" are not misread as normal TP2.
    if "RATCHET" in r:
        return "TP2_RATCHET"

    # Preserve already-normalized TP labels such as "TP1", "TP2", "TP3".
    direct_tp_match = re.fullmatch(r"TP\s*(\d+)", r.replace("_", " "))
    if direct_tp_match:
        return f"TP{direct_tp_match.group(1)}"

    # Dynamic Take Profit parsing (e.g., "TAKE PROFIT 3" -> "TP3")
    tp_match = re.search(r"TAKE\s*PROFIT\s*(\d+)", r)
    if tp_match:
        return f"TP{tp_match.group(1)}"

    # Standard exits
    if "BASE SL" in r or "BASE STOP" in r or "MAX LOSS" in r:
        return "BSL"
    if "TRAILING STOP" in r or "TSL" in r:
        return "TSL"
    if "TR" in r.split():
        return "TR"
    if "MEX" in r or "MOMENTUM EXIT" in r:
        return "MEX"
    if "TL" in r or "TIME LIMIT" in r:
        return "TL"

    # CTS exits
    if "CTS1-S" in r:
        return "CTS1-S"
    if "CTS1-H" in r:
        return "CTS1-H"
    if "CTS2-S" in r:
        return "CTS2-S"
    if "CTS2-H" in r:
        return "CTS2-H"
    if "CTS1" in r:
        return "CTS1"
    if "CTS2" in r:
        return "CTS2"

    # Session / technical exits
    if (
        "SESSION CLOSE" in r
        or "SESSION END" in r
        or "SQUARE OFF" in r
        or "END OF DAY" in r
    ):
        return "SESSION_CLOSE"

    return "UNKNOWN"
